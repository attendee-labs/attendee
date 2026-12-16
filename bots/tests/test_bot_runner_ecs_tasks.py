import itertools
import json
import os
import threading
from unittest.mock import patch

import boto3
import redis
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.stub import ANY, Stubber
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings

from bots.bot_launchers.bot_runner_ecs_task_assigner import BotRunnerEcsTaskAssigner, assignment_key, idle_runners_key, register_idle_runner
from bots.bot_launchers.bot_runner_pool_launch_counts import bot_runner_pool_launch_counts_redis_key, get_bot_runner_pool_launch_counts
from bots.bot_launchers.bot_runner_pool_manager import BotRunnerPoolSizer
from bots.bot_launchers.ecs_bot_launcher import EcsBotLauncher
from bots.bot_launchers.ecs_utils import task_tag
from bots.launch_bot_utils import launch_bot
from bots.management.commands.create_bot_runner_ecs_tasks import Command as CreateBotRunnerEcsTasksCommand
from bots.management.commands.wait_for_bot_runner_ecs_task_assignment import Command as WaitForBotRunnerEcsTaskAssignmentCommand
from bots.models import Bot, Organization, Project

CLUSTER = "attendee-bots"
FAMILY = "attendee-bot"
STREAMER_FAMILY = "attendee-bot-with-streamer"
SMALL_FAMILY = "attendee-bot-small"
TASK_DEFINITION_ARN_PREFIX = "arn:aws:ecs:us-east-1:123456789012:task-definition/"

ECS_ENV = {
    "ECS_CLUSTER": CLUSTER,
    "ECS_TASK_DEFINITION": FAMILY,
    "ECS_TASK_DEFINITION_WEBPAGE_STREAMER": f"{STREAMER_FAMILY}:3",
    "ECS_SUBNETS": "subnet-a",
    "ECS_SECURITY_GROUPS": "sg-a",
}

# A pool of runners from ECS_TASK_DEFINITION, for bots that aren't scheduled and have no webpage streamer
POOL = "main"
POOL_ENV = {
    **ECS_ENV,
    "BOT_LAUNCH_RULES": json.dumps(
        [
            {"match": {"has_webpage_streamer": False, "is_scheduled": False}, "bot_runner_pool": POOL},
            {"match": {"has_webpage_streamer": True}, "ecs_task_definition": "webpage_streamer"},
            {"match": {}, "ecs_task_definition": "default"},
        ]
    ),
    "BOT_RUNNER_POOL_NAMES": POOL,
    "BOT_RUNNER_POOL_MAIN_ECS_TASK_DEFINITION": "default",
}

# Voice agents and audio-only bots each have a pool and a task definition. Audio-only bots fall through to the main pool.
RULES_ENV = {
    "ECS_TASK_DEFINITION_VOICE_AGENT": f"{STREAMER_FAMILY}:3",
    "ECS_TASK_DEFINITION_AUDIO_ONLY": f"{SMALL_FAMILY}:2",
    "BOT_LAUNCH_RULES": json.dumps(
        [
            {"match": {"has_webpage_streamer": True}, "bot_runner_pool": "voice"},
            {"match": {"has_webpage_streamer": True}, "ecs_task_definition": "voice_agent"},
            {"match": {"recording_type": ["audio_only", "no_recording"]}, "bot_runner_pool": "audio"},
            {"match": {}, "bot_runner_pool": "main"},
            {"match": {}, "ecs_task_definition": "default"},
        ]
    ),
    "BOT_RUNNER_POOL_NAMES": "voice,audio,main",
    "BOT_RUNNER_POOL_VOICE_ECS_TASK_DEFINITION": "voice_agent",
    "BOT_RUNNER_POOL_AUDIO_ECS_TASK_DEFINITION": "audio_only",
    "BOT_RUNNER_POOL_MAIN_ECS_TASK_DEFINITION": "default",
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

    def run_task(self, *, cluster, taskDefinition, startedBy, count=1, overrides, tags=(), **kwargs):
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
                "tags": list(tags),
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

        env_patcher = patch.dict(os.environ, POOL_ENV)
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
        keys = list(self.redis_client.scan_iter("bot_runner_ecs_tasks:*")) + [bot_runner_pool_launch_counts_redis_key(pool) for pool in ("voice", "audio", POOL)]
        self.redis_client.delete(*keys)

    def _maintain_pool(self, desired_count, pool=POOL):
        CreateBotRunnerEcsTasksCommand()._maintain_bot_runner_pool(pool, desired_count)

    def _register(self, task, revision=7):
        register_idle_runner(self.redis_client, idle_runners_key(POOL, FAMILY, revision), task["taskArn"])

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
        self.assertEqual(runners[0]["command"], ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment", "--pool", POOL])
        self.assertEqual(task_tag(runners[0], "attendee-bot-runner-pool"), POOL)

        # Already at the desired size
        self._maintain_pool(3)
        self.assertEqual(len(self.ecs.runner_tasks()), 3)

    def test_launch_assigns_bot_to_idle_runner_which_runs_it(self):
        (runner,) = self._start_registered_runners(1)

        # The runner waits for its assignment as it would in its own task
        waiter = WaitForBotRunnerEcsTaskAssignmentCommand()
        assigned = {}
        thread = threading.Thread(target=lambda: assigned.update(bot_object_id=waiter._wait_for_assignment(redis.from_url(settings.REDIS_URL_WITH_PARAMS), idle_runners_key(POOL, FAMILY, 7), runner["taskArn"])))
        thread.start()
        self.addCleanup(setattr, waiter, "_keep_running", False)

        result = launch_bot(self.bot)

        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.outcome, result.LAUNCHED)
        self.assertEqual(result.details["assign_result"]["task_arn"], runner["taskArn"])
        self.assertEqual(assigned["bot_object_id"], self.bot.object_id)
        self.assertEqual(task_tag(self.ecs.tasks[runner["taskArn"]], "attendee-bot-id"), self.bot.object_id)
        self.assertEqual(get_bot_runner_pool_launch_counts(POOL), {"assigned": 1})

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
            WaitForBotRunnerEcsTaskAssignmentCommand().handle(pool=POOL)

        self.mock_run_bot.run.assert_called_once_with(self.bot.id)

    def test_launch_falls_back_to_a_dedicated_task_when_no_runner_is_idle(self):
        # Started, but not in the idle set yet
        self._maintain_pool(1)

        result = launch_bot(self.bot)

        self.assertEqual(result.outcome, result.LAUNCHED)
        self.assertEqual(len(result.details["task_arns"]), 1)
        self.assertEqual(self.ecs.tasks[result.details["task_arns"][0]]["startedBy"], self.bot.object_id)
        self.assertEqual(get_bot_runner_pool_launch_counts(POOL), {"not_assigned": 1})

    def test_bots_that_need_a_dedicated_task_skip_the_pool(self):
        self._start_registered_runners(1)
        scheduled_bot = Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url, join_at="2026-12-15T12:00:00Z")

        # The rules keep scheduled bots out of the pool
        self.assertIn("task_arns", launch_bot(scheduled_bot).details)

        # Restarts always get a dedicated task
        result = EcsBotLauncher().launch(self.bot, allow_bot_runner_pool=False)
        self.assertIn("task_arns", result.details)

        # Without BOT_LAUNCH_RULES there are no pools
        with patch.dict(os.environ, {"BOT_LAUNCH_RULES": "", "BOT_RUNNER_POOL_NAMES": ""}):
            self.assertIn("task_arns", launch_bot(self.bot).details)
            self.assertEqual(CreateBotRunnerEcsTasksCommand()._bot_runner_pools(), [])

        self.assertEqual(len(self.redis_client.zrange(idle_runners_key(POOL, FAMILY, 7), 0, -1)), 1)

    def _streamer_bot(self):
        return Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url, settings={"voice_agent_settings": {"url": "https://example.com/agent", "reserve_resources": True}})

    def _audio_only_bot(self):
        return Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url, settings={"recording_settings": {"format": "mp3"}})

    def _use_rules(self, **extra_env):
        env_patcher = patch.dict(os.environ, {**RULES_ENV, **extra_env})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def _start_runner(self, pool, family, revision):
        self._maintain_pool(1, pool=pool)
        (runner,) = [task for task in self.ecs.runner_tasks() if task_tag(task, "attendee-bot-runner-pool") == pool]
        register_idle_runner(self.redis_client, idle_runners_key(pool, family, revision), runner["taskArn"])
        return runner

    def _task_definition_of(self, result):
        return self.ecs.tasks[result.details["task_arns"][0]]["taskDefinitionArn"].removeprefix(TASK_DEFINITION_ARN_PREFIX)

    def test_rules_send_bots_to_their_pools(self):
        self._use_rules()
        runners = {}
        for pool, family, revision in (("voice", STREAMER_FAMILY, 3), ("audio", SMALL_FAMILY, 2), ("main", FAMILY, 7)):
            runners[pool] = self._start_runner(pool, family, revision)
            self.assertEqual(runners[pool]["taskDefinitionArn"], f"{TASK_DEFINITION_ARN_PREFIX}{family}:{revision}")
            self.assertEqual(runners[pool]["command"], ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment", "--pool", pool])

        bots = {"voice": self._streamer_bot(), "audio": self._audio_only_bot(), "main": self.bot}
        for pool, bot in bots.items():
            with self.subTest(pool=pool):
                result = launch_bot(bot)
                self.assertEqual(result.details["assign_result"]["task_arn"], runners[pool]["taskArn"])
                # Each pool is sized from its own launches
                self.assertEqual(get_bot_runner_pool_launch_counts(pool), {"assigned": 1})

    def test_bot_falls_through_to_the_next_rule_when_its_pool_is_empty(self):
        self._use_rules()
        main_runner = self._start_runner("main", FAMILY, 7)

        result = launch_bot(self._audio_only_bot())
        self.assertEqual(result.details["assign_result"]["task_arn"], main_runner["taskArn"])
        self.assertEqual(get_bot_runner_pool_launch_counts("audio"), {"not_assigned": 1})

        # With both pools empty, it reaches the last rule
        result = launch_bot(self._audio_only_bot())
        self.assertEqual(self._task_definition_of(result), f"{FAMILY}:7")
        self.assertEqual(get_bot_runner_pool_launch_counts("main"), {"assigned": 1, "not_assigned": 1})

    def test_rules_can_send_scheduled_bots_to_a_pool(self):
        self._use_rules()
        main_runner = self._start_runner("main", FAMILY, 7)
        scheduled_bot = Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url, join_at="2026-12-15T12:00:00Z")

        result = launch_bot(scheduled_bot)

        self.assertEqual(result.details["assign_result"]["task_arn"], main_runner["taskArn"])

    def test_bot_gets_a_dedicated_task_from_the_first_task_definition_rule_it_reaches(self):
        self._use_rules()
        self._start_runner("main", FAMILY, 7)

        result = launch_bot(self._streamer_bot())

        self.assertEqual(self._task_definition_of(result), f"{STREAMER_FAMILY}:3")
        self.assertEqual(get_bot_runner_pool_launch_counts("voice"), {"not_assigned": 1})
        self.assertEqual(get_bot_runner_pool_launch_counts("main"), {})

    def test_invalid_bot_runner_pools_are_errors(self):
        self._use_rules()
        cases = {
            "no task definition": {"BOT_RUNNER_POOL_AUDIO_ECS_TASK_DEFINITION": ""},
            "used but not declared": {"BOT_RUNNER_POOL_NAMES": "voice,main"},
            "duplicate name": {"BOT_RUNNER_POOL_NAMES": "voice,audio,main,audio"},
            "reserved name": {"BOT_RUNNER_POOL_NAMES": "voice,audio,main,default", "BOT_RUNNER_POOL_DEFAULT_ECS_TASK_DEFINITION": "default"},
            "invalid name": {"BOT_RUNNER_POOL_NAMES": "voice,audio,main,spare-pool"},
        }
        for case, env in cases.items():
            with self.subTest(case=case), patch.dict(os.environ, env), self.assertRaises(ImproperlyConfigured):
                CreateBotRunnerEcsTasksCommand()._bot_runner_pools()

    def test_bots_with_a_webpage_streamer_get_a_dedicated_task(self):
        self._start_registered_runners(1)

        result = launch_bot(self._streamer_bot())

        self.assertEqual(self._task_definition_of(result), f"{STREAMER_FAMILY}:3")
        self.assertEqual(self.redis_client.zcard(idle_runners_key(POOL, FAMILY, 7)), 1)
        self.assertEqual(get_bot_runner_pool_launch_counts(POOL), {})

    def test_pools_are_sized_separately(self):
        self._use_rules()
        sizers = {pool: BotRunnerPoolSizer(pool, min_size=0, max_size=10, peak_launch_multiplier=2, peak_launch_lookback_cycles=3, hold_max_size_seconds=0) for pool in ("voice", "audio", "main")}
        for sizer in sizers.values():
            sizer.desired_pool_size()

        launch_bot(self._audio_only_bot())

        # The bot asked both pools it fell through
        self.assertEqual({pool: sizer.desired_pool_size() for pool, sizer in sizers.items()}, {"voice": 0, "audio": 2, "main": 2})

    def test_pool_manager_keeps_the_declared_pools(self):
        command = CreateBotRunnerEcsTasksCommand()
        opts = {"desired_count": None, "min_size": None, "max_size": None}
        self.assertEqual(command._bot_runner_pools(), [POOL])

        self._use_rules(BOT_RUNNER_POOL_AUDIO_MIN_SIZE="2", BOT_RUNNER_POOL_AUDIO_MAX_SIZE="8")
        self.assertEqual(command._bot_runner_pools(), ["voice", "audio", "main"])
        # Off until they are sized
        self.assertEqual(command._pool_size_limits("voice", opts), (0, 0))
        self.assertEqual(command._pool_size_limits("audio", opts), (2, 8))

        # Even one that no rule uses, e.g. while its rule is taken out
        rules_without_audio = json.dumps([rule for rule in json.loads(RULES_ENV["BOT_LAUNCH_RULES"]) if rule.get("bot_runner_pool") != "audio"])
        with patch.dict(os.environ, {"BOT_LAUNCH_RULES": rules_without_audio}):
            self.assertEqual(command._bot_runner_pools(), ["voice", "audio", "main"])

    def test_pools_with_the_same_task_definition_keep_their_runners_apart(self):
        self._use_rules(BOT_RUNNER_POOL_VOICE_ECS_TASK_DEFINITION="audio_only")
        command = CreateBotRunnerEcsTasksCommand()

        for _ in range(2):
            command._maintain_bot_runner_pool("voice", 1)
            command._maintain_bot_runner_pool("audio", 2)

        pools = [task_tag(task, "attendee-bot-runner-pool") for task in self.ecs.runner_tasks()]
        self.assertEqual(sorted(pools), ["audio", "audio", "voice"])

    def test_pool_manager_stops_idle_runners_of_removed_pools(self):
        self._use_rules()
        self._maintain_pool(2, pool="audio")
        idle, starting = self.ecs.runner_tasks()
        register_idle_runner(self.redis_client, idle_runners_key("audio", SMALL_FAMILY, 2), idle["taskArn"])

        rules_without_audio = json.dumps([rule for rule in json.loads(RULES_ENV["BOT_LAUNCH_RULES"]) if rule.get("bot_runner_pool") != "audio"])
        with patch.dict(os.environ, {"BOT_LAUNCH_RULES": rules_without_audio, "BOT_RUNNER_POOL_NAMES": "voice,main"}):
            command = CreateBotRunnerEcsTasksCommand()
            command._clean_up_removed_bot_runner_pools(command._bot_runner_pools())

        self.assertEqual(self.ecs.tasks[idle["taskArn"]]["desiredStatus"], "STOPPED")
        # Not idle in our sets, so it may be about to be claimed, or belong to another deployment
        self.assertEqual(self.ecs.tasks[starting["taskArn"]]["desiredStatus"], "RUNNING")

    def test_idle_runner_keeps_a_webpage_streamer_alive(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.rpush(assignment_key(runner["taskArn"]), self.bot.object_id)
        waiter = WaitForBotRunnerEcsTaskAssignmentCommand()

        with patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.requests.post") as mock_post:
            self.assertEqual(waiter._wait_for_assignment(self.redis_client, idle_runners_key(POOL, FAMILY, 7), runner["taskArn"]), self.bot.object_id)

        mock_post.assert_called_once_with("http://localhost:8000/keepalive", json={}, timeout=5)

    def test_runners_that_stopped_checking_in_are_not_offered(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.zadd(idle_runners_key(POOL, FAMILY, 7), {runner["taskArn"]: 0})

        result = launch_bot(self.bot)

        self.assertIn("task_arns", result.details)
        self.assertEqual(self.redis_client.zcard(idle_runners_key(POOL, FAMILY, 7)), 0)

    def test_launch_moves_on_from_a_claimed_runner_that_is_stopping(self):
        stopping, running = self._start_registered_runners(2)
        self.ecs.tasks[stopping["taskArn"]]["desiredStatus"] = "STOPPED"
        # Make sure the stopping runner is claimed first
        self.redis_client.zadd(idle_runners_key(POOL, FAMILY, 7), {stopping["taskArn"]: int(self.redis_client.time()[0]) - 5})

        result = launch_bot(self.bot)

        self.assertEqual(result.details["assign_result"]["task_arn"], running["taskArn"])

    def test_launch_only_claims_runners_on_the_current_revision(self):
        (runner,) = self._start_registered_runners(1)
        self.ecs.latest_revision = 8

        result = launch_bot(self.bot)

        self.assertIn("task_arns", result.details)
        self.assertEqual(self.redis_client.zrange(idle_runners_key(POOL, FAMILY, 7), 0, -1), [runner["taskArn"].encode()])

    def test_tagging_failure_falls_back_to_a_dedicated_task(self):
        (runner,) = self._start_registered_runners(1)
        self.ecs.tag_resource_error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "TagResource")

        result = launch_bot(self.bot)

        self.assertIn("task_arns", result.details)
        # The runner wasn't sent the bot, and isn't offered again: it exits on its own
        self.assertIsNone(self.redis_client.lpop(assignment_key(runner["taskArn"])))
        self.assertEqual(self.redis_client.zcard(idle_runners_key(POOL, FAMILY, 7)), 0)

    def test_failing_to_look_up_the_task_definition_falls_back_to_a_dedicated_task(self):
        self._start_registered_runners(1)

        with patch.object(self.ecs, "describe_task_definition", side_effect=ReadTimeoutError(endpoint_url="https://ecs.us-east-1.amazonaws.com")):
            result = EcsBotLauncher().launch(self.bot)

        self.assertIn("task_arns", result.details)
        self.assertEqual(self.redis_client.zcard(idle_runners_key(POOL, FAMILY, 7)), 1)

    def test_failing_to_send_the_bot_has_an_unknown_outcome(self):
        self._start_registered_runners(1)

        with patch("redis.client.Pipeline.execute", side_effect=redis.ConnectionError("redis went away")):
            result = launch_bot(self.bot)

        self.assertEqual(result.outcome, result.OUTCOME_UNKNOWN)
        self.assertEqual(len(self.ecs.tasks), 1)
        self.assertEqual(get_bot_runner_pool_launch_counts(POOL), {"outcome_unknown": 1})

    @patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.RUNNER_ASSIGNMENT_GRACE_SECONDS", 0)
    @patch("bots.management.commands.wait_for_bot_runner_ecs_task_assignment.RUNNER_CHECK_IN_INTERVAL_SECONDS", 0.1)
    def test_runner_exits_when_removed_from_idle_set_and_not_sent_a_bot(self):
        (runner,) = self._start_registered_runners(1)
        self.redis_client.zrem(idle_runners_key(POOL, FAMILY, 7), runner["taskArn"])

        bot_object_id = WaitForBotRunnerEcsTaskAssignmentCommand()._wait_for_assignment(self.redis_client, idle_runners_key(POOL, FAMILY, 7), runner["taskArn"])

        self.assertIsNone(bot_object_id)

    def test_runner_leaves_idle_set_when_stopped(self):
        (runner,) = self._start_registered_runners(1)
        waiter = WaitForBotRunnerEcsTaskAssignmentCommand()
        waiter._keep_running = False

        self.assertIsNone(waiter._wait_for_assignment(self.redis_client, idle_runners_key(POOL, FAMILY, 7), runner["taskArn"]))
        self.assertEqual(self.redis_client.zcard(idle_runners_key(POOL, FAMILY, 7)), 0)

    def test_pool_manager_only_stops_idle_runners_when_shrinking(self):
        idle, starting, assigned = self._start_registered_runners(3)
        self.redis_client.zrem(idle_runners_key(POOL, FAMILY, 7), starting["taskArn"])
        self.ecs.tasks[assigned["taskArn"]]["tags"].append({"key": "attendee-bot-id", "value": self.bot.object_id})

        self._maintain_pool(0)

        self.assertEqual(self.ecs.tasks[idle["taskArn"]]["desiredStatus"], "STOPPED")
        self.assertEqual(self.ecs.tasks[starting["taskArn"]]["desiredStatus"], "RUNNING")
        self.assertEqual(self.ecs.tasks[assigned["taskArn"]]["desiredStatus"], "RUNNING")

    def test_pool_manager_replaces_idle_runners_on_old_revisions(self):
        old_idle, old_assigned = self._start_registered_runners(2)
        self.ecs.tasks[old_assigned["taskArn"]]["tags"].append({"key": "attendee-bot-id", "value": self.bot.object_id})
        self.ecs.latest_revision = 8

        self._maintain_pool(1)

        self.assertEqual(self.ecs.tasks[old_idle["taskArn"]]["desiredStatus"], "STOPPED")
        self.assertEqual(self.ecs.tasks[old_assigned["taskArn"]]["desiredStatus"], "RUNNING")
        (new_runner,) = [task for task in self.ecs.runner_tasks() if task_tag(task, "attendee-bot-id") is None]
        self.assertTrue(new_runner["taskDefinitionArn"].endswith(f"{FAMILY}:8"))

    def test_pool_manager_replaces_idle_runners_when_the_pools_task_definition_family_changes(self):
        self._use_rules()
        self._maintain_pool(2, pool="audio")
        old_idle, old_starting = self.ecs.runner_tasks()
        register_idle_runner(self.redis_client, idle_runners_key("audio", SMALL_FAMILY, 2), old_idle["taskArn"])

        with patch.dict(os.environ, {"BOT_RUNNER_POOL_AUDIO_ECS_TASK_DEFINITION": "voice_agent"}):
            self._maintain_pool(2, pool="audio")
            # The one that was starting stops once it joins its idle set
            register_idle_runner(self.redis_client, idle_runners_key("audio", SMALL_FAMILY, 2), old_starting["taskArn"])
            self._maintain_pool(2, pool="audio")

        self.assertEqual(self.ecs.tasks[old_idle["taskArn"]]["desiredStatus"], "STOPPED")
        self.assertEqual(self.ecs.tasks[old_starting["taskArn"]]["desiredStatus"], "STOPPED")
        new_runners = [task for task in self.ecs.runner_tasks() if task["desiredStatus"] == "RUNNING"]
        self.assertEqual([task["taskDefinitionArn"] for task in new_runners], [f"{TASK_DEFINITION_ARN_PREFIX}{STREAMER_FAMILY}:3"] * 2)

    def test_pool_manager_leaves_runners_that_are_not_in_its_idle_sets(self):
        # Another deployment's runners in the same cluster, with a pool of the same name
        self.ecs.run_task(cluster=CLUSTER, taskDefinition="staging-attendee-bot", startedBy="attendee-bot-runner", overrides={"containerOverrides": [{"command": []}]}, tags=[{"key": "attendee-bot-runner-pool", "value": POOL}])

        self._maintain_pool(0)
        self._maintain_pool(1)

        self.assertEqual(len(self.ecs.runner_tasks()), 2)


class BotRunnerEcsTaskRequestShapesTest(TestCase):
    """Checks the requests the assigner and the pool manager send against the ECS API's shapes."""

    def setUp(self):
        env_patcher = patch.dict(os.environ, POOL_ENV)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        self.ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.stubber = Stubber(self.ecs)
        self.stubber.activate()
        self.addCleanup(self.stubber.deactivate)

        self.redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
        self.addCleanup(self.redis_client.close)
        self.idle_key = idle_runners_key(POOL, FAMILY, 7)
        self.task_arn = "arn:aws:ecs:us-east-1:123456789012:task/attendee-bots/0123456789abcdef"
        for key in (self.idle_key, assignment_key(self.task_arn), bot_runner_pool_launch_counts_redis_key(POOL)):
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

        result = BotRunnerEcsTaskAssigner(self.ecs).assign_bot("bot_abc", POOL)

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
                "overrides": {"containerOverrides": [{"name": "bot", "command": ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment", "--pool", POOL], "environment": [{"name": "LAUNCH_BOT_METHOD_FOR_THIS_BOT", "value": "ecs"}]}]},
                "tags": [{"key": "attendee-bot-runner-pool", "value": POOL}],
            },
        )

        with patch("bots.bot_launchers.ecs_utils.boto3.client", return_value=self.ecs):
            CreateBotRunnerEcsTasksCommand()._maintain_bot_runner_pool(POOL, 2)

        self.stubber.assert_no_pending_responses()
