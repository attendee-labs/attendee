import datetime
import json
import os
import subprocess
import sys
from unittest.mock import patch

import boto3
from botocore.exceptions import NoCredentialsError, ReadTimeoutError
from botocore.stub import ANY, Stubber
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings, tag

from bots.bot_launchers import launcher_for_this_bot
from bots.bot_launchers.bot_launcher import BotTerminationError
from bots.bot_launchers.ecs_bot_launcher import EcsBotLauncher
from bots.launch_bot_utils import launch_bot
from bots.models import Bot, BotEventManager, BotEventSubTypes, BotEventTypes, BotStates, Organization, Project
from bots.tasks.restart_bot_pod_task import restart_bot_pod

CLUSTER = "attendee-bots"
TASK_ARN = "arn:aws:ecs:us-east-1:123456789012:task/attendee-bots/0123456789abcdef"
OTHER_TASK_ARN = "arn:aws:ecs:us-east-1:123456789012:task/attendee-bots/fedcba9876543210"
RUNNER_TASK_ARN = "arn:aws:ecs:us-east-1:123456789012:task/attendee-bots/1111111111111111"
IDLE_RUNNER_TASK_ARN = "arn:aws:ecs:us-east-1:123456789012:task/attendee-bots/2222222222222222"

ECS_ENV = {
    "ECS_CLUSTER": CLUSTER,
    "ECS_TASK_DEFINITION": "attendee-bot:7",
    "ECS_SUBNETS": "subnet-a, subnet-b",
    "ECS_SECURITY_GROUPS": "sg-a",
    "ECS_ASSIGN_PUBLIC_IP": "true",
}


@tag("others_1_tests")
class EcsBotLauncherTest(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org")
        project = Project.objects.create(name="Test Project", organization=organization)
        self.bot = Bot.objects.create(project=project, meeting_url="https://meet.google.com/abc-defg-hij")

        env_patcher = patch.dict(os.environ, ECS_ENV)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        # A real client, stubbed, so that every request is checked against the ECS API's shapes
        self.ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.stubber = Stubber(self.ecs)
        self.stubber.activate()
        self.addCleanup(self.stubber.deactivate)
        client_patcher = patch.object(EcsBotLauncher, "_client", return_value=self.ecs)
        client_patcher.start()
        self.addCleanup(client_patcher.stop)

        self.launcher = EcsBotLauncher()

    def _expect_run_task(self, task_definition="attendee-bot:7", response=None, placement=None):
        self.stubber.add_response(
            "run_task",
            response if response is not None else {"tasks": [{"taskArn": TASK_ARN}], "failures": []},
            {
                **(placement or {"launchType": "FARGATE"}),
                "cluster": CLUSTER,
                "taskDefinition": task_definition,
                "count": 1,
                "startedBy": self.bot.object_id,
                "tags": [{"key": "attendee-bot-id", "value": self.bot.object_id}],
                "propagateTags": "TASK_DEFINITION",
                "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-a", "subnet-b"], "securityGroups": ["sg-a"], "assignPublicIp": "ENABLED"}},
                "overrides": {
                    "containerOverrides": [
                        {
                            "name": "bot",
                            "command": self.bot.k8s_pod_cmd(),
                            "environment": [
                                {"name": "LAUNCH_BOT_METHOD_FOR_THIS_BOT", "value": "ecs"},
                            ],
                        }
                    ]
                },
            },
        )

    def _expect_find_tasks(self, running_arns=(), stopped_arns=(), tasks=(), runner_tasks=()):
        for desired_status, arns in (("RUNNING", running_arns), ("STOPPED", stopped_arns)):
            self.stubber.add_response("list_tasks", {"taskArns": list(arns)}, {"cluster": CLUSTER, "startedBy": self.bot.object_id, "desiredStatus": desired_status})
        if tasks:
            self.stubber.add_response("describe_tasks", {"tasks": list(tasks)}, {"cluster": CLUSTER, "tasks": [task["taskArn"] for task in tasks]})
        # Then bot runner tasks, to find any that were assigned to this bot
        for desired_status in ("RUNNING", "STOPPED"):
            arns = [task["taskArn"] for task in runner_tasks if task["desiredStatus"] == desired_status]
            self.stubber.add_response("list_tasks", {"taskArns": arns}, {"cluster": CLUSTER, "startedBy": "attendee-bot-runner", "desiredStatus": desired_status})
        if runner_tasks:
            self.stubber.add_response("describe_tasks", {"tasks": list(runner_tasks)}, {"cluster": CLUSTER, "tasks": [task["taskArn"] for task in runner_tasks], "include": ["TAGS"]})

    def test_launch_runs_fargate_task_started_by_bot(self):
        self._expect_run_task()

        result = self.launcher.launch(self.bot)

        self.stubber.assert_no_pending_responses()
        self.assertEqual(result.outcome, result.LAUNCHED)
        self.assertEqual(result.details, {"task_arns": [TASK_ARN]})

    def test_bot_with_webpage_streamer_reaches_the_sidecar_at_localhost(self):
        self.bot.settings = {"voice_agent_settings": {"url": "https://example.com/agent", "reserve_resources": True}}
        self.bot.save()
        self._expect_run_task()

        self.assertEqual(self.launcher.launch(self.bot).outcome, "launched")
        self.assertEqual(self.launcher.webpage_streamer_hostname(self.bot), "localhost")

    def test_first_matching_launch_rule_picks_the_task_definition(self):
        self.bot.settings = {"recording_settings": {"format": "mp3"}}
        self.bot.save()
        rules = '[{"match": {"recording_format": "webm"}, "ecs_task_definition": "default"}, {"match": {"recording_type": "audio_only"}, "ecs_task_definition": "Audio_Only"}, {"match": {}, "ecs_task_definition": "default"}]'
        self._expect_run_task(task_definition="attendee-bot-small:2")

        with patch.dict(os.environ, {"BOT_LAUNCH_RULES": rules, "ECS_TASK_DEFINITION_AUDIO_ONLY": "attendee-bot-small:2"}):
            self.assertEqual(self.launcher.launch(self.bot).outcome, "launched")

            # Only the bots that reach a rule whose task definition isn't set fail
            with patch.dict(os.environ, {"ECS_TASK_DEFINITION_AUDIO_ONLY": ""}):
                self.assertEqual(self.launcher.launch(self.bot).details, {"run_task_error": "ECS_TASK_DEFINITION_AUDIO_ONLY is not set"})

        self.stubber.assert_no_pending_responses()

    def test_launch_fails_if_no_rule_launches_the_bot(self):
        with patch.dict(os.environ, {"BOT_LAUNCH_RULES": '[{"match": {"recording_format": "mp3"}, "ecs_task_definition": "default"}]'}):
            result = self.launcher.launch(self.bot)

        self.assertTrue(result.is_failed)
        self.stubber.assert_no_pending_responses()

    @override_settings(LAUNCH_BOT_METHOD="ecs")
    def test_configuration_errors_fail_the_launch_and_are_recorded_on_the_bot(self):
        cases = {
            "invalid rules": {"BOT_LAUNCH_RULES": '[{"match": {}, "bot_runner_pool": "audio"}]'},
            "no cluster": {"ECS_CLUSTER": ""},
        }
        for case, env in cases.items():
            with self.subTest(case=case), patch.dict(os.environ, env):
                bot = Bot.objects.create(project=self.bot.project, meeting_url=self.bot.meeting_url)
                BotEventManager.create_event(bot, BotEventTypes.JOIN_REQUESTED)

                result = launch_bot(bot)

                self.assertIn("configuration_error", result.details)
                bot.refresh_from_db()
                self.assertEqual(bot.state, BotStates.FATAL_ERROR)
                self.assertEqual(bot.bot_events.get(event_type=BotEventTypes.FATAL_ERROR).event_sub_type, BotEventSubTypes.FATAL_ERROR_BOT_NOT_LAUNCHED)
        self.stubber.assert_no_pending_responses()

    def test_configuration_is_validated_at_startup_except_in_bot_containers(self):
        def load_settings(**env):
            env = {**{key: value for key, value in os.environ.items() if key not in ("LAUNCH_BOT_METHOD_FOR_THIS_BOT", "IS_A_BOT_POD")}, "LAUNCH_BOT_METHOD": "ecs", **ECS_ENV, **env}
            return subprocess.run([sys.executable, "-c", "import attendee.settings.base"], env=env, capture_output=True, text=True)

        self.assertEqual(load_settings().returncode, 0)
        cases = {
            "invalid rules": {"BOT_LAUNCH_RULES": "[]"},
            "no cluster": {"ECS_CLUSTER": ""},
            "pool without its task definition": {"BOT_RUNNER_POOLS": '[{"name": "audio", "ecs_task_definition": "audio_only"}]'},
        }
        for case, env in cases.items():
            with self.subTest(case=case):
                result = load_settings(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ImproperlyConfigured", result.stderr)
                # A bot container doesn't check it
                self.assertEqual(load_settings(LAUNCH_BOT_METHOD_FOR_THIS_BOT="ecs", **env).returncode, 0)

    @override_settings(LAUNCH_BOT_METHOD="ecs", STORE_INFRASTRUCTURE_INFORMATION_IN_BOT_EVENT_METADATA=True)
    def test_launch_bot_records_run_task_failures(self):
        failures = [{"arn": "arn:aws:ecs:us-east-1:123456789012:container-instance/x", "reason": "ATTRIBUTE"}]
        self._expect_run_task(response={"tasks": [], "failures": failures})
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)

        result = launch_bot(self.bot)

        self.assertTrue(result.is_failed)
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
        event = self.bot.bot_events.get(event_type=BotEventTypes.FATAL_ERROR)
        self.assertEqual(event.event_sub_type, BotEventSubTypes.FATAL_ERROR_BOT_NOT_LAUNCHED)
        self.assertEqual(json.loads(event.metadata["run_task_failures"]), failures)

    @patch("bots.bot_launchers.ecs_bot_launcher.time.sleep")
    def test_launch_retries_capacity_shortages(self, sleep):
        no_capacity = {"tasks": [], "failures": [{"arn": "arn:aws:ecs:us-east-1:123456789012:task-definition/attendee-bot:7", "reason": "Capacity is unavailable at this time. Please try again later or in a different availability zone"}]}
        no_memory = {"tasks": [], "failures": [{"arn": "arn:aws:ecs:us-east-1:123456789012:container-instance/x", "reason": "RESOURCE:MEMORY"}]}
        self._expect_run_task(response=no_capacity)
        self._expect_run_task(response=no_memory)
        self._expect_run_task()

        result = self.launcher.launch(self.bot)

        self.assertEqual(result.outcome, result.LAUNCHED)
        self.stubber.assert_no_pending_responses()
        self.assertEqual(sleep.call_count, 2)
        # Exponential backoff, with up to a second of jitter
        self.assertTrue(1 <= sleep.call_args_list[0].args[0] <= 2 and 2 <= sleep.call_args_list[1].args[0] <= 3)

    @patch("bots.bot_launchers.ecs_bot_launcher.time.sleep")
    def test_launch_fails_if_capacity_stays_short(self, sleep):
        failures = [{"arn": "arn:aws:ecs:us-east-1:123456789012:container-instance/x", "reason": "RESOURCE:CPU"}]
        for _ in range(4):
            self._expect_run_task(response={"tasks": [], "failures": failures})

        result = self.launcher.launch(self.bot)

        self.assertTrue(result.is_failed)
        self.assertEqual(result.details, {"run_task_failures": failures})
        self.stubber.assert_no_pending_responses()
        self.assertEqual(sleep.call_count, 3)

    @patch("bots.bot_launchers.ecs_bot_launcher.time.sleep")
    def test_launch_does_not_retry_other_placement_failures(self, sleep):
        # A mix of a capacity shortage and something retrying won't fix
        failures = [{"reason": "RESOURCE:CPU"}, {"reason": "ATTRIBUTE"}]
        self._expect_run_task(response={"tasks": [], "failures": failures})

        self.assertTrue(self.launcher.launch(self.bot).is_failed)
        self.stubber.assert_no_pending_responses()
        sleep.assert_not_called()

    def test_tasks_can_run_on_ec2_or_a_capacity_provider(self):
        cases = [
            ({"ECS_LAUNCH_TYPE": "ec2"}, {"launchType": "EC2"}),
            ({"ECS_CAPACITY_PROVIDER": "FARGATE_SPOT"}, {"capacityProviderStrategy": [{"capacityProvider": "FARGATE_SPOT", "weight": 1}]}),
        ]
        for env, placement in cases:
            with self.subTest(env=env), patch.dict(os.environ, env):
                self._expect_run_task(placement=placement)
                self.assertEqual(self.launcher.launch(self.bot).outcome, "launched")
                self.stubber.assert_no_pending_responses()

    def test_invalid_task_placement_is_a_configuration_error(self):
        for env in ({"ECS_LAUNCH_TYPE": "EXTERNAL"}, {"ECS_LAUNCH_TYPE": "EC2", "ECS_CAPACITY_PROVIDER": "FARGATE_SPOT"}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                with self.assertRaises(ImproperlyConfigured):
                    self.launcher.validate_configuration()
                # Nothing is sent to ECS
                self.assertIn("configuration_error", self.launcher.launch(self.bot).details)

    def test_launch_refused_by_ecs_fails(self):
        self.stubber.add_client_error("run_task", service_error_code="InvalidParameterException", service_message="No Fargate configuration exists")

        result = self.launcher.launch(self.bot)

        self.assertTrue(result.is_failed)
        self.assertIn("InvalidParameterException", result.details["run_task_error"])

    def test_launch_without_credentials_fails(self):
        with patch.object(self.ecs, "run_task", side_effect=NoCredentialsError()):
            self.assertTrue(self.launcher.launch(self.bot).is_failed)

    def test_launch_without_answer_from_ecs_has_unknown_outcome(self):
        with patch.object(self.ecs, "run_task", side_effect=ReadTimeoutError(endpoint_url="https://ecs.us-east-1.amazonaws.com")):
            result = self.launcher.launch(self.bot)

        self.assertEqual(result.outcome, result.OUTCOME_UNKNOWN)

    def test_is_running(self):
        cases = [
            ([], [], [], False),
            ([TASK_ARN], [], [{"taskArn": TASK_ARN, "lastStatus": "PROVISIONING", "desiredStatus": "RUNNING"}], True),
            # Being stopped: still counts until it has stopped
            ([], [TASK_ARN], [{"taskArn": TASK_ARN, "lastStatus": "DEACTIVATING", "desiredStatus": "STOPPED"}], True),
            ([], [TASK_ARN], [{"taskArn": TASK_ARN, "lastStatus": "STOPPED", "desiredStatus": "STOPPED"}], False),
        ]
        for running_arns, stopped_arns, tasks, expected in cases:
            with self.subTest(tasks=tasks):
                self._expect_find_tasks(running_arns, stopped_arns, tasks)
                self.assertEqual(self.launcher.is_running(self.bot), expected)
                self.stubber.assert_no_pending_responses()

    def test_terminate_stops_tasks_that_have_not_stopped(self):
        self._expect_find_tasks(
            running_arns=[TASK_ARN],
            stopped_arns=[OTHER_TASK_ARN],
            tasks=[
                {"taskArn": TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING"},
                {"taskArn": OTHER_TASK_ARN, "lastStatus": "STOPPED", "desiredStatus": "STOPPED"},
            ],
        )
        self.stubber.add_response("stop_task", {"task": {"taskArn": TASK_ARN}}, {"cluster": CLUSTER, "task": TASK_ARN, "reason": ANY})

        self.launcher.terminate(self.bot, graceful=True)

        self.stubber.assert_no_pending_responses()

    @override_settings(LAUNCH_BOT_METHOD="ecs", ALTERNATE_LAUNCH_BOT_METHOD=None)
    @patch("bots.tasks.restart_bot_pod_task.time.sleep")
    def test_restart_waits_for_the_old_task_to_stop_then_launches_a_new_one(self, sleep):
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)
        self._expect_find_tasks(running_arns=[TASK_ARN], tasks=[{"taskArn": TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING"}])
        self.stubber.add_response("stop_task", {"task": {"taskArn": TASK_ARN}}, {"cluster": CLUSTER, "task": TASK_ARN, "reason": ANY})
        # Once stopped, the old task only shows up under desired status STOPPED while it shuts down
        self._expect_find_tasks(stopped_arns=[TASK_ARN], tasks=[{"taskArn": TASK_ARN, "lastStatus": "DEACTIVATING", "desiredStatus": "STOPPED"}])
        self._expect_find_tasks(stopped_arns=[TASK_ARN], tasks=[{"taskArn": TASK_ARN, "lastStatus": "STOPPED", "desiredStatus": "STOPPED"}])
        self._expect_run_task()

        restart_bot_pod(self.bot.id)

        self.stubber.assert_no_pending_responses()
        sleep.assert_called_once()

    def test_finds_the_bot_runner_task_assigned_to_the_bot(self):
        runner_tasks = [
            {"taskArn": RUNNER_TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING", "tags": [{"key": "attendee-bot-id", "value": self.bot.object_id}]},
            # Idle, and assigned to another bot
            {"taskArn": IDLE_RUNNER_TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING", "tags": []},
            {"taskArn": OTHER_TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING", "tags": [{"key": "attendee-bot-id", "value": "bot_someoneelse"}]},
        ]
        self._expect_find_tasks(runner_tasks=runner_tasks)
        self.assertTrue(self.launcher.is_running(self.bot))

        self._expect_find_tasks(runner_tasks=runner_tasks)
        self.stubber.add_response("stop_task", {"task": {"taskArn": RUNNER_TASK_ARN}}, {"cluster": CLUSTER, "task": RUNNER_TASK_ARN, "reason": ANY})
        self.launcher.terminate(self.bot)

        self._expect_find_tasks(runner_tasks=runner_tasks)
        self.assertEqual([task["task_arn"] for task in self.launcher.diagnostics(self.bot)["tasks"]], [RUNNER_TASK_ARN])

        self.stubber.assert_no_pending_responses()

    def test_terminate_tries_every_task_then_raises_if_any_failed(self):
        self._expect_find_tasks(
            running_arns=[TASK_ARN, OTHER_TASK_ARN],
            tasks=[
                {"taskArn": TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING"},
                {"taskArn": OTHER_TASK_ARN, "lastStatus": "RUNNING", "desiredStatus": "RUNNING"},
            ],
        )
        self.stubber.add_client_error("stop_task", service_error_code="ServerException", http_status_code=500)
        self.stubber.add_response("stop_task", {"task": {"taskArn": OTHER_TASK_ARN}}, {"cluster": CLUSTER, "task": OTHER_TASK_ARN, "reason": ANY})

        with self.assertRaises(BotTerminationError):
            self.launcher.terminate(self.bot)

        self.stubber.assert_no_pending_responses()

    def test_terminate_raises_if_tasks_cannot_be_looked_up(self):
        self.stubber.add_client_error("list_tasks", service_error_code="ServerException", http_status_code=500)

        with self.assertRaises(BotTerminationError):
            self.launcher.terminate(self.bot)

    def test_terminate_when_nothing_is_running_is_fine(self):
        self._expect_find_tasks()

        self.launcher.terminate(self.bot)

        self.stubber.assert_no_pending_responses()

    def test_diagnostics_are_json_serializable(self):
        stopped_at = datetime.datetime(2026, 12, 14, 12, 0, tzinfo=datetime.timezone.utc)
        self._expect_find_tasks(
            stopped_arns=[TASK_ARN],
            tasks=[
                {
                    "taskArn": TASK_ARN,
                    "lastStatus": "STOPPED",
                    "desiredStatus": "STOPPED",
                    "stopCode": "TaskFailedToStart",
                    "stoppedReason": "CannotPullContainerError",
                    "stoppedAt": stopped_at,
                    "containers": [{"name": "bot", "lastStatus": "STOPPED", "reason": "CannotPullContainerError"}],
                }
            ],
        )

        diagnostics = self.launcher.diagnostics(self.bot)

        self.assertEqual(json.loads(json.dumps(diagnostics)), diagnostics)
        self.assertEqual(diagnostics["started_by"], self.bot.object_id)
        (task,) = diagnostics["tasks"]
        self.assertEqual(task["stop_code"], "TaskFailedToStart")
        self.assertEqual(task["containers"][0]["reason"], "CannotPullContainerError")
        self.assertEqual(task["stopped_at"], str(stopped_at))

    def test_diagnostics_never_raise(self):
        self.stubber.add_client_error("list_tasks", service_error_code="AccessDeniedException")

        self.assertIsNone(self.launcher.diagnostics(self.bot))

    @override_settings(LAUNCH_BOT_METHOD="kubernetes", LAUNCH_BOT_METHOD_FOR_THIS_BOT="ecs")
    def test_bot_process_uses_ecs_launcher_when_launched_by_it(self):
        launcher = launcher_for_this_bot()

        self.assertIsInstance(launcher, EcsBotLauncher)
        self.assertTrue(launcher.supports_saving_bot_logs_to_dashboard)
        self.assertTrue(launcher.supports_conserving_redis_connections)
        self.assertFalse(launcher.shuts_down_static_file_servers_after_an_hour)
        self.assertTrue(launcher.supports_relaunch)
        self.assertFalse(launcher.supports_additional_storage)
