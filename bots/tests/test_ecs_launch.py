import os
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from bots.ecs_utils import ecs_bot_task_started_by, run_bot_task, stop_bot_task

ECS_ENV = {
    "LAUNCH_BOT_METHOD": "ecs",
    "ECS_CLUSTER": "attendee",
    "ECS_BOT_TASK_DEFINITION": "attendee-bot:3",
    "ECS_BOT_SUBNETS": "subnet-a, subnet-b",
    "ECS_BOT_SECURITY_GROUPS": "sg-1",
    "ECS_BOT_TASK_CPU": "2048",
}


def fake_bot():
    bot = MagicMock()
    bot.id = 42
    bot.object_id = "bot_abc"
    bot.k8s_pod_cmd.return_value = ["python", "manage.py", "run_bot", "--botid", "42"]
    return bot


@patch.dict(os.environ, ECS_ENV, clear=False)
class EcsLaunchTest(TestCase):
    @patch("bots.ecs_utils._ecs_client")
    def test_run_bot_task_runs_one_task_with_the_bot_command(self, ecs_client):
        ecs_client.return_value.run_task.return_value = {"tasks": [{"taskArn": "arn:task/1"}]}

        result = run_bot_task(fake_bot())

        self.assertEqual(result, {"created": True, "task_arn": "arn:task/1"})
        params = ecs_client.return_value.run_task.call_args.kwargs
        self.assertEqual(params["cluster"], "attendee")
        self.assertEqual(params["taskDefinition"], "attendee-bot:3")
        self.assertEqual(params["launchType"], "FARGATE")
        self.assertEqual(params["startedBy"], "attendee-bot-42")
        self.assertEqual(params["overrides"]["cpu"], "2048")
        container = params["overrides"]["containerOverrides"][0]
        self.assertEqual(container["name"], "bot")
        self.assertEqual(container["command"], ["python", "manage.py", "run_bot", "--botid", "42"])
        self.assertIn({"name": "IS_A_BOT_POD", "value": "true"}, container["environment"])
        self.assertEqual(params["networkConfiguration"]["awsvpcConfiguration"]["subnets"], ["subnet-a", "subnet-b"])

    @patch("bots.ecs_utils._ecs_client")
    def test_run_bot_task_reports_failures(self, ecs_client):
        ecs_client.return_value.run_task.return_value = {"tasks": [], "failures": [{"reason": "RESOURCE:MEMORY"}]}

        result = run_bot_task(fake_bot())

        self.assertEqual(result, {"created": False, "failures": [{"reason": "RESOURCE:MEMORY"}]})

    @patch("bots.ecs_utils._ecs_client")
    def test_stop_bot_task_stops_the_bots_tasks(self, ecs_client):
        ecs_client.return_value.list_tasks.return_value = {"taskArns": ["arn:task/1"]}

        stopped = stop_bot_task(fake_bot(), reason="heartbeat timeout")

        self.assertEqual(stopped, ["arn:task/1"])
        ecs_client.return_value.list_tasks.assert_called_once_with(cluster="attendee", startedBy="attendee-bot-42")
        ecs_client.return_value.stop_task.assert_called_once_with(cluster="attendee", task="arn:task/1", reason="heartbeat timeout")

    def test_started_by_fits_ecs_limit(self):
        bot = fake_bot()
        bot.id = 10**40
        self.assertLessEqual(len(ecs_bot_task_started_by(bot)), 36)

    @override_settings(LAUNCH_BOT_METHOD="ecs")
    @patch("bots.launch_bot_utils.BotEventManager")
    @patch("bots.ecs_utils.run_bot_task", return_value={"created": False, "error": "AccessDenied"})
    def test_launch_bot_records_fatal_error_when_ecs_fails(self, _run_bot_task, bot_event_manager):
        from bots.launch_bot_utils import launch_bot

        launch_bot(fake_bot())

        bot_event_manager.create_event.assert_called_once()
