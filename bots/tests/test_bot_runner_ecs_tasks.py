import itertools
import os
import threading
from unittest.mock import patch

import boto3
import redis
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.stub import ANY, Stubber
from django.conf import settings
from django.test import TestCase, override_settings

from bots.bot_launchers.bot_runner_ecs_task_assigner import WEBPAGE_STREAMER_BOT_RUNNER_POOL, BotRunnerEcsTaskAssigner, assignment_key, idle_runners_key, register_idle_runner
from bots.bot_launchers.bot_runner_pool_launch_counts import BOT_RUNNER_POOL_LAUNCH_COUNTS_REDIS_KEY, DEFAULT_BOT_RUNNER_POOL, bot_runner_pool_launch_counts_redis_key, get_bot_runner_pool_launch_counts
from bots.bot_launchers.bot_runner_pool_manager import BotRunnerPoolSizer
from bots.bot_launchers.ecs_bot_launcher import EcsBotLauncher
from bots.launch_bot_utils import launch_bot
from bots.management.commands.create_bot_runner_ecs_tasks import Command as CreateBotRunnerEcsTasksCommand
from bots.management.commands.wait_for_bot_runner_ecs_task_assignment import Command as WaitForBotRunnerEcsTaskAssignmentCommand
from bots.models import Bot, Organization, Project

CLUSTER = "attendee-bots"
FAMILY = "attendee-bot"
STREAMER_FAMILY = "attendee-bot-with-streamer"
TASK_DEFINITION_ARN_PREFIX = "arn:aws:ecs:us-east-1:123456789012:task-definition/"

ECS_ENV = {
    "ECS_CLUSTER": CLUSTER,
    "ECS_TASK_DEFINITION": FAMILY,
    "ECS_WEBPAGE_STREAMER_TASK_DEFINITION": f"{STREAMER_FAMILY}:3",
    "ECS_SUBNETS": "subnet-a",
    "ECS_SECURITY_GROUPS": "sg-a",
    "USE_BOT_RUNNER_POOL": "true",
}


class FakeEcsClient:
    """Just enough of the ECS API for the bot runner pool: tasks start RUNNING and stop at once."""

    def __init__(self, latest_revision=7):
        self.latest_revision = latest_revision
        self.tasks = {}
        self._task_ids = itertools.count(1)
        self.tag_resource_error = None

    def _resolve_task_definition(self, task_definition):
        family, _, revision = task_definition.removeprefix(TASK_DEFINITION_ARN_PREFIX).partition(":")
        revision = int(revision) if revision else self.latest_revision
        return {"taskDefinitionArn": f"{TASK_DEFINITION_ARN_PREFIX}{family}:{revision}", "family": family, "revision": revision}

    def describe_task_definition(self, taskDefinition):
        return {"taskDefinition": self._resolve_task_definition(taskDefinition)}

    def run_task(self, *, cluster, taskDefinition, startedBy, count=1, overrides, **kwargs):
        task_definition_arn = self._resolve_task_definition(taskDefinition)["taskDefinitionArn"]
        tasks = []
        for _ in range(count):
            task_arn = f"arn:aws:ecs:us-east-1:123456789012:task/{cluster}/{next(self._task_ids):032x}"
            self.tasks[task_arn] = {
                "taskArn": task_arn,
                "taskDefinitionArn": task_definition_arn,
                "startedBy": startedBy,
                "lastStatus": "RUNNING",
                "desiredStatus": "RUNNING",
                "tags": [],
                "command": overrides["containerOverrides"][0]["command"],
            }
            tasks.append({"taskArn": task_arn})
        return {"tasks": tasks, "failures": []}

    def get_paginator(self, operation_name):
        assert operation_name == "list_tasks"
        return self

    def paginate(self, *, cluster, startedBy, desiredStatus):
        yield {"taskArns": [task["taskArn"] for task in self.tasks.values() if task["startedBy"] == startedBy and task["desiredStatus"] == desiredStatus]}

    def describe_tasks(self, *, cluster, tasks, include=()):
        found = [dict(self.tasks[task_arn]) for task_arn in tasks if task_arn in self.tasks]
        if "TAGS" not in include:
            for task in found:
                task.pop("tags")
        return {"tasks": found, "failures": []}

    def tag_resource(self, *, resourceArn, tags):
        if self.tag_resource_error:
            raise self.tag_resource_error
        self.tasks[resourceArn]["tags"] += tags

    def stop_task(self, *, cluster, task, reason):
        self.tasks[task].update(lastStatus="STOPPED", desiredStatus="STOPPED")
        return {"task": {"taskArn": task}}

    def runner_tasks(self, *, desired_status="RUNNING"):
        return [task for task in self.tasks.values() if task["startedBy"] == "attendee-bot-runner" and task["desiredStatus"] == desired_status]


@override_settings(LAUNCH_BOT_METHOD="ecs")
class BotRunnerEcsTaskPoolTest(TestCase):
    """
    Exercises the ECS bot runner pool against a fake ECS API and the test Redis: the pool manager starts runner tasks,
    the runners join the idle set, launch_bot claims one and sends it the bot, and the runner runs the bot.
    """

    def setUp(self):
        organization = Organization.objects.create(name="Test Org")
        project = Project.objects.create(name="Test Project", organization=organization)
        self.bot = Bot.objects.create(project=project, meeting_url="https://meet.google.com/abc-defg-hij")

        env_patcher = patch.dict(os.environ, ECS_ENV)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        self.ecs = FakeEcsClient()
        client_patcher = patch("bots.bot_launchers.ecs_utils.boto3.client", return_value=self.ecs)
        client_patcher.start()
        self.addCleanup(client_patcher.stop)

        self.redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
        self.addCleanup(self.redis_client.close)
        self._delete_redis_keys()
        self.addCleanup(self._delete_redis_keys)

        run_bot_patcher = patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.run_bot")
        self.mock_run_bot = run_bot_patcher.start()
        self.addCleanup(run_bot_patcher.stop)

    def _delete_redis_keys(self):
        keys = list(self.redis_client.scan_iter("bot_runner_ecs_tasks:*")) + [BOT_RUNNER_POOL_LAUNCH_COUNTS_REDIS_KEY, bot_runner_pool_launch_counts_redis_key(WEBPAGE_STREAMER_BOT_RUNNER_POOL)]
        self.redis_client.delete(*keys)

    def _maintain_pool(self, desired_count, pool=DEFAULT_BOT_RUNNER_POOL):
        CreateBotRunnerEcsTasksCommand()._maintain_bot_runner_pool(pool, desired_count)

    def _register(self, task, revision=7):
        register_idle_runner(self.redis_client, idle_runners_key(FAMILY, revision), task["taskArn"])

    def _start_registered_runners(self, count):
        self._maintain_pool(count)
        runners = self.ecs.runner_tasks()
        for task in runners:
            self._register(task)
        return runners

    def _task_metadata(self, task):
        family, _, revision = task["taskDefinitionArn"].rsplit("/", 1)[1].rpartition(":")
        return {"task_arn": task["taskArn"], "family": family, "revision": revision}

    def test_pool_manager_starts_runner_tasks(self):
        self._maintain_pool(3)

        runners = self.ecs.runner_tasks()
        self.assertEqual(len(runners), 3)
        self.assertEqual({task["taskDefinitionArn"] for task in runners}, {f"{TASK_DEFINITION_ARN_PREFIX}{FAMILY}:7"})
        self.assertEqual(runners[0]["command"], ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment"])

        # Already at the desired size
        self._maintain_pool(3)
        self.assertEqual(len(self.ecs.runner_tasks()), 3)

    def test_launch_assigns_bot_to_idle_runner_which_runs_it(self):
        (runner,) = self._start_registered_runners(1)

        # The runner waits for its assignment as it would in its own task
        waiter = WaitForBotRunnerEcsTaskAssignmentCommand()
        assigned = {}
        thread = threading.Thread(target=lambda: assigned.update(bot_object_id=waiter._wait_for_assignment(redis.from_url(settings.REDIS_URL_WITH_PARAMS), idle_runners_key(FAMILY, 7), runner["taskArn"])))
        thread.start()
        self.addCleanup(setattr, waiter, "_keep_running", False)

        result = launch_bot(self.bot)

        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.outcome, result.LAUNCHED)
        self.assertEqual(result.details["assign_result"]["task_arn"], runner["taskArn"])
        self.assertEqual(assigned["bot_object_id"], self.bot.object_id)
        self.assertEqual(self.ecs.tasks[runner["taskArn"]]["tags"], [{"key": "attendee-bot-id", "value": self.bot.object_id}])
        self.assertEqual(get_bot_runner_pool_launch_counts(), {"assigned": 1})

        # The launcher finds the bot's runner task by its tag
        self.assertTrue(EcsBotLauncher().is_running(self.bot))
        EcsBotLauncher().terminate(self.bot)
        self.assertEqual(self.ecs.tasks[runner["taskArn"]]["desiredStatus"], "STOPPED")

    def test_runner_runs_the_bot_it_is_sent(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.rpush(assignment_key(runner["taskArn"]), self.bot.object_id)

        with (
            patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.read_task_metadata", return_value=self._task_metadata(runner)),
            patch("signal.signal"),
        ):
            WaitForBotRunnerEcsTaskAssignmentCommand().handle()

        self.mock_run_bot.run.assert_called_once_with(self.bot.id)

    def test_launch_falls_back_to_a_dedicated_task_when_no_runner_is_idle(self):
        # Started, but not in the idle set yet
        self._maintain_pool(1)

        result = launch_bot(self.bot)

        self.assertEqual(result.outcome, result.LAUNCHED)
        self.assertEqual(len(result.details["task_arns"]), 1)
        self.assertEqual(self.ecs.tasks[result.details["task_arns"][0]]["startedBy"], self.bot.object_id)
        self.assertEqual(get_bot_runner_pool_launch_counts(), {"not_assigned": 1})

    def test_bots_that_need_a_dedicated_task_skip_the_pool(self):
        self._start_registered_runners(1)
        scheduled_bot = Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url, join_at="2026-12-15T12:00:00Z")

        self.assertIn("task_arns", launch_bot(scheduled_bot).details)

        # Restarts always get a dedicated task
        result = EcsBotLauncher().launch(self.bot, allow_bot_runner_pool=False)
        self.assertIn("task_arns", result.details)

        with patch.dict(os.environ, {"USE_BOT_RUNNER_POOL": "false"}):
            self.assertIn("task_arns", launch_bot(self.bot).details)

        self.assertEqual(len(self.redis_client.zrange(idle_runners_key(FAMILY, 7), 0, -1)), 1)

    def _streamer_bot(self):
        return Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url, settings={"voice_agent_settings": {"url": "https://example.com/agent", "reserve_resources": True}})

    def test_bots_with_a_webpage_streamer_use_their_own_pool(self):
        (default_runner,) = self._start_registered_runners(1)
        self._maintain_pool(1, pool=WEBPAGE_STREAMER_BOT_RUNNER_POOL)
        (streamer_runner,) = [task for task in self.ecs.runner_tasks() if task["taskArn"] != default_runner["taskArn"]]
        self.assertEqual(streamer_runner["taskDefinitionArn"], f"{TASK_DEFINITION_ARN_PREFIX}{STREAMER_FAMILY}:3")
        self.assertEqual(streamer_runner["command"], ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment", "--keep-webpage-streamer-alive"])
        register_idle_runner(self.redis_client, idle_runners_key(STREAMER_FAMILY, 3), streamer_runner["taskArn"])
        streamer_bot = self._streamer_bot()

        streamer_result = launch_bot(streamer_bot)
        result = launch_bot(self.bot)

        self.assertEqual(streamer_result.details["assign_result"]["task_arn"], streamer_runner["taskArn"])
        self.assertEqual(result.details["assign_result"]["task_arn"], default_runner["taskArn"])
        # Each pool is sized from its own launches
        self.assertEqual(get_bot_runner_pool_launch_counts(DEFAULT_BOT_RUNNER_POOL), {"assigned": 1})
        self.assertEqual(get_bot_runner_pool_launch_counts(WEBPAGE_STREAMER_BOT_RUNNER_POOL), {"assigned": 1})

    def test_bots_with_a_webpage_streamer_never_get_a_runner_without_one(self):
        self._start_registered_runners(1)

        result = launch_bot(self._streamer_bot())

        self.assertEqual(self.ecs.tasks[result.details["task_arns"][0]]["taskDefinitionArn"], f"{TASK_DEFINITION_ARN_PREFIX}{STREAMER_FAMILY}:3")
        self.assertEqual(self.redis_client.zcard(idle_runners_key(FAMILY, 7)), 1)
        self.assertEqual(get_bot_runner_pool_launch_counts(WEBPAGE_STREAMER_BOT_RUNNER_POOL), {"not_assigned": 1})

    def test_pools_are_sized_separately(self):
        sizers = {pool: BotRunnerPoolSizer(pool, min_size=0, max_size=10, peak_launch_multiplier=2, peak_launch_lookback_cycles=3, hold_max_size_seconds=0) for pool in (DEFAULT_BOT_RUNNER_POOL, WEBPAGE_STREAMER_BOT_RUNNER_POOL)}
        for sizer in sizers.values():
            sizer.desired_pool_size()

        launch_bot(self._streamer_bot())

        self.assertEqual(sizers[DEFAULT_BOT_RUNNER_POOL].desired_pool_size(), 0)
        self.assertEqual(sizers[WEBPAGE_STREAMER_BOT_RUNNER_POOL].desired_pool_size(), 2)

    def test_webpage_streamer_pool_sizes_default_to_zero(self):
        command = CreateBotRunnerEcsTasksCommand()
        opts = {"desired_count": None, "min_size": None, "max_size": None}
        self.assertEqual(command._pool_size_limits(WEBPAGE_STREAMER_BOT_RUNNER_POOL, opts), (0, 0))
        self.assertEqual(command._pool_size_limits(DEFAULT_BOT_RUNNER_POOL, opts), (1, 5))

        with patch.dict(os.environ, {"BOT_RUNNER_POOL_WEBPAGE_STREAMER_MIN_SIZE": "2", "BOT_RUNNER_POOL_WEBPAGE_STREAMER_MAX_SIZE": "8"}):
            self.assertEqual(command._pool_size_limits(WEBPAGE_STREAMER_BOT_RUNNER_POOL, opts), (2, 8))

    def test_pool_manager_skips_the_webpage_streamer_pool_when_it_has_no_task_definition(self):
        with patch.dict(os.environ, {"ECS_WEBPAGE_STREAMER_TASK_DEFINITION": ""}):
            self._maintain_pool(1, pool=WEBPAGE_STREAMER_BOT_RUNNER_POOL)

        self.assertEqual(self.ecs.runner_tasks(), [])

    def test_pool_manager_refuses_two_pools_with_the_same_family(self):
        command = CreateBotRunnerEcsTasksCommand()

        with patch.dict(os.environ, {"ECS_WEBPAGE_STREAMER_TASK_DEFINITION": FAMILY}):
            command._maintain_bot_runner_pool(DEFAULT_BOT_RUNNER_POOL, 1)
            command._maintain_bot_runner_pool(WEBPAGE_STREAMER_BOT_RUNNER_POOL, 1)

        self.assertEqual(len(self.ecs.runner_tasks()), 1)

    def test_idle_runner_keeps_its_webpage_streamer_alive(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.rpush(assignment_key(runner["taskArn"]), self.bot.object_id)
        waiter = WaitForBotRunnerEcsTaskAssignmentCommand()
        waiter.keep_webpage_streamer_alive = True

        with patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.requests.post") as mock_post:
            self.assertEqual(waiter._wait_for_assignment(self.redis_client, idle_runners_key(FAMILY, 7), runner["taskArn"]), self.bot.object_id)

        mock_post.assert_called_once_with("http://localhost:8000/keepalive", json={}, timeout=5)

    def test_runners_that_stopped_checking_in_are_not_offered(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.zadd(idle_runners_key(FAMILY, 7), {runner["taskArn"]: 0})

        result = launch_bot(self.bot)

        self.assertIn("task_arns", result.details)
        self.assertEqual(self.redis_client.zcard(idle_runners_key(FAMILY, 7)), 0)

    def test_launch_moves_on_from_a_claimed_runner_that_is_stopping(self):
        stopping, running = self._start_registered_runners(2)
        self.ecs.tasks[stopping["taskArn"]]["desiredStatus"] = "STOPPED"
        # Make sure the stopping runner is claimed first
        self.redis_client.zadd(idle_runners_key(FAMILY, 7), {stopping["taskArn"]: int(self.redis_client.time()[0]) - 5})

        result = launch_bot(self.bot)

        self.assertEqual(result.details["assign_result"]["task_arn"], running["taskArn"])

    def test_launch_only_claims_runners_on_the_current_revision(self):
        (runner,) = self._start_registered_runners(1)
        self.ecs.latest_revision = 8

        result = launch_bot(self.bot)

        self.assertIn("task_arns", result.details)
        self.assertEqual(self.redis_client.zrange(idle_runners_key(FAMILY, 7), 0, -1), [runner["taskArn"].encode()])

    def test_tagging_failure_falls_back_to_a_dedicated_task(self):
        (runner,) = self._start_registered_runners(1)
        self.ecs.tag_resource_error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "TagResource")

        result = launch_bot(self.bot)

        self.assertIn("task_arns", result.details)
        # The runner wasn't sent the bot, and isn't offered again: it exits on its own
        self.assertIsNone(self.redis_client.lpop(assignment_key(runner["taskArn"])))
        self.assertEqual(self.redis_client.zcard(idle_runners_key(FAMILY, 7)), 0)

    def test_failing_to_look_up_the_task_definition_falls_back_to_a_dedicated_task(self):
        self._start_registered_runners(1)

        with patch.object(self.ecs, "describe_task_definition", side_effect=ReadTimeoutError(endpoint_url="https://ecs.us-east-1.amazonaws.com")):
            result = EcsBotLauncher().launch(self.bot)

        self.assertIn("task_arns", result.details)
        self.assertEqual(self.redis_client.zcard(idle_runners_key(FAMILY, 7)), 1)

    def test_failing_to_send_the_bot_has_an_unknown_outcome(self):
        self._start_registered_runners(1)

        with patch("redis.client.Pipeline.execute", side_effect=redis.ConnectionError("redis went away")):
            result = launch_bot(self.bot)

        self.assertEqual(result.outcome, result.OUTCOME_UNKNOWN)
        self.assertEqual(len(self.ecs.tasks), 1)
        self.assertEqual(get_bot_runner_pool_launch_counts(), {"outcome_unknown": 1})

    @patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.RUNNER_ASSIGNMENT_GRACE_SECONDS", 0)
    @patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.RUNNER_CHECK_IN_INTERVAL_SECONDS", 0.1)
    def test_runner_exits_when_removed_from_idle_set_and_not_sent_a_bot(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.zrem(idle_runners_key(FAMILY, 7), runner["taskArn"])

        bot_object_id = WaitForBotRunnerEcsTaskAssignmentCommand()._wait_for_assignment(self.redis_client, idle_runners_key(FAMILY, 7), runner["taskArn"])

        self.assertIsNone(bot_object_id)

    def test_runner_leaves_idle_set_when_stopped(self):
        (runner,) = self._start_registered_runners(1)
        waiter = WaitForBotRunnerEcsTaskAssignmentCommand()
        waiter._keep_running = False

        self.assertIsNone(waiter._wait_for_assignment(self.redis_client, idle_runners_key(FAMILY, 7), runner["taskArn"]))
        self.assertEqual(self.redis_client.zcard(idle_runners_key(FAMILY, 7)), 0)

    def test_pool_manager_only_stops_idle_runners_when_shrinking(self):
        idle, starting, assigned = self._start_registered_runners(3)
        self.redis_client.zrem(idle_runners_key(FAMILY, 7), starting["taskArn"])
        self.ecs.tasks[assigned["taskArn"]]["tags"] = [{"key": "attendee-bot-id", "value": self.bot.object_id}]

        self._maintain_pool(0)

        self.assertEqual(self.ecs.tasks[idle["taskArn"]]["desiredStatus"], "STOPPED")
        self.assertEqual(self.ecs.tasks[starting["taskArn"]]["desiredStatus"], "RUNNING")
        self.assertEqual(self.ecs.tasks[assigned["taskArn"]]["desiredStatus"], "RUNNING")

    def test_pool_manager_replaces_idle_runners_on_old_revisions(self):
        old_idle, old_assigned = self._start_registered_runners(2)
        self.ecs.tasks[old_assigned["taskArn"]]["tags"] = [{"key": "attendee-bot-id", "value": self.bot.object_id}]
        self.ecs.latest_revision = 8

        self._maintain_pool(1)

        self.assertEqual(self.ecs.tasks[old_idle["taskArn"]]["desiredStatus"], "STOPPED")
        self.assertEqual(self.ecs.tasks[old_assigned["taskArn"]]["desiredStatus"], "RUNNING")
        (new_runner,) = [task for task in self.ecs.runner_tasks() if task["tags"] == []]
        self.assertTrue(new_runner["taskDefinitionArn"].endswith(f"{FAMILY}:8"))

    def test_pool_manager_ignores_runners_from_other_task_definition_families(self):
        # Another deployment's runners in the same cluster
        self.ecs.run_task(cluster=CLUSTER, taskDefinition="staging-attendee-bot", startedBy="attendee-bot-runner", overrides={"containerOverrides": [{"command": []}]})

        self._maintain_pool(0)
        self._maintain_pool(1)

        self.assertEqual(len(self.ecs.runner_tasks()), 2)


class BotRunnerEcsTaskRequestShapesTest(TestCase):
    """Checks the requests the assigner and the pool manager send against the ECS API's shapes."""

    def setUp(self):
        env_patcher = patch.dict(os.environ, ECS_ENV)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        self.ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.stubber = Stubber(self.ecs)
        self.stubber.activate()
        self.addCleanup(self.stubber.deactivate)

        self.redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
        self.addCleanup(self.redis_client.close)
        self.idle_key = idle_runners_key(FAMILY, 7)
        self.task_arn = "arn:aws:ecs:us-east-1:123456789012:task/attendee-bots/0123456789abcdef"
        for key in (self.idle_key, assignment_key(self.task_arn), BOT_RUNNER_POOL_LAUNCH_COUNTS_REDIS_KEY):
            self.redis_client.delete(key)
            self.addCleanup(self.redis_client.delete, key)

    def _expect_describe_task_definition(self):
        self.stubber.add_response(
            "describe_task_definition",
            {"taskDefinition": {"taskDefinitionArn": f"{TASK_DEFINITION_ARN_PREFIX}{FAMILY}:7", "family": FAMILY, "revision": 7}},
            {"taskDefinition": FAMILY},
        )

    def test_assignment_requests(self):
        register_idle_runner(self.redis_client, self.idle_key, self.task_arn)
        self._expect_describe_task_definition()
        self.stubber.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn, "lastStatus": "RUNNING", "desiredStatus": "RUNNING"}]}, {"cluster": CLUSTER, "tasks": [self.task_arn]})
        self.stubber.add_response("tag_resource", {}, {"resourceArn": self.task_arn, "tags": [{"key": "attendee-bot-id", "value": "bot_abc"}]})

        result = BotRunnerEcsTaskAssigner(self.ecs).assign_bot("bot_abc")

        self.stubber.assert_no_pending_responses()
        self.assertEqual(result, {"assigned": True, "task_arn": self.task_arn})
        self.assertEqual(self.redis_client.lpop(assignment_key(self.task_arn)), b"bot_abc")

    def test_pool_manager_requests(self):
        self._expect_describe_task_definition()
        self.stubber.add_response("list_tasks", {"taskArns": []}, {"cluster": CLUSTER, "startedBy": "attendee-bot-runner", "desiredStatus": "RUNNING"})
        self.stubber.add_response(
            "run_task",
            {"tasks": [{"taskArn": self.task_arn}], "failures": []},
            {
                "cluster": CLUSTER,
                "taskDefinition": f"{TASK_DEFINITION_ARN_PREFIX}{FAMILY}:7",
                "launchType": "FARGATE",
                "count": 2,
                "startedBy": "attendee-bot-runner",
                "networkConfiguration": ANY,
                "overrides": {"containerOverrides": [{"name": "bot", "command": ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment"], "environment": [{"name": "LAUNCH_BOT_METHOD_FOR_THIS_BOT", "value": "ecs"}]}]},
            },
        )

        with patch("bots.bot_launchers.ecs_utils.boto3.client", return_value=self.ecs):
            CreateBotRunnerEcsTasksCommand()._maintain_bot_runner_pool(DEFAULT_BOT_RUNNER_POOL, 2)

        self.stubber.assert_no_pending_responses()
