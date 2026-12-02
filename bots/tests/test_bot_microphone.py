import json
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase

from accounts.models import Organization
from bots.bot_controller.bot_controller import BotController
from bots.models import ApiKey, Bot, BotStates, Project
from bots.zoom_web_bot_adapter.zoom_web_bot_adapter import ZoomWebBotAdapter


class BotMicrophoneTest(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Org", centicredits=10000)
        self.project = Project.objects.create(name="Test Project", organization=self.organization)
        self.api_key, self.api_key_plain = ApiKey.create(project=self.project, name="Test API Key")
        self.bot = Bot.objects.create(
            project=self.project,
            name="Test Bot",
            meeting_url="https://meet.google.com/abc-defg-hij",
            state=BotStates.JOINED_RECORDING,
        )
        self.client = Client()

    def _post(self, data):
        return self.client.post(
            f"/api/v1/bots/{self.bot.object_id}/microphone",
            data=json.dumps(data),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.api_key_plain}",
        )

    def test_mute_and_unmute_send_commands(self):
        for muted, command in [(True, "mute_microphone"), (False, "unmute_microphone")]:
            with self.subTest(muted=muted), patch("bots.bots_api_views.send_sync_command") as mock_send_sync_command:
                response = self._post({"muted": muted})

                self.assertEqual(response.status_code, 200, response.content)
                mock_send_sync_command.assert_called_once_with(self.bot, command)

    def test_muted_must_be_a_boolean(self):
        with patch("bots.bots_api_views.send_sync_command") as mock_send_sync_command:
            response = self._post({"muted": "yes"})

        self.assertEqual(response.status_code, 400)
        mock_send_sync_command.assert_not_called()

    def test_bot_not_in_meeting_is_rejected(self):
        self.bot.state = BotStates.ENDED
        self.bot.save()

        with patch("bots.bots_api_views.send_sync_command") as mock_send_sync_command:
            response = self._post({"muted": True})

        self.assertEqual(response.status_code, 400)
        mock_send_sync_command.assert_not_called()

    def test_bot_controller_sets_the_adapter_microphone(self):
        controller = BotController(self.bot.id)
        controller.adapter = MagicMock()

        controller.set_microphone_muted(muted=True)

        controller.adapter.set_microphone_muted.assert_called_once_with(True)

    def test_web_adapter_sets_the_page_microphone(self):
        # Skip __init__, which sets up the browser; set_microphone_muted only needs the driver
        adapter = ZoomWebBotAdapter.__new__(ZoomWebBotAdapter)
        adapter.driver = MagicMock()

        adapter.set_microphone_muted(False)

        adapter.driver.execute_script.assert_called_once_with("window.botOutputManager?.setMicrophoneMuted(arguments[0]);", False)
