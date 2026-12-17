from unittest.mock import MagicMock, patch

from django.test import TestCase

from bots.bot_adapter import BotAdapter
from bots.bot_controller.bot_controller import BotController
from bots.bot_launchers.celery_bot_launcher import CeleryBotLauncher
from bots.bot_launchers.kubernetes_bot_launcher import KubernetesBotLauncher
from bots.models import Bot, BotEventManager, BotEventTypes, BotStates, Organization, Project, Recording, RecordingTypes, TranscriptionProviders, TranscriptionTypes


class RelaunchAfterBlockedByPlatformTest(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org")
        project = Project.objects.create(name="Test Project", organization=organization)
        self.bot = Bot.objects.create(
            name="Test Meet Bot",
            meeting_url="https://meet.google.com/abc-defg-hij",
            state=BotStates.READY,
            project=project,
        )
        Recording.objects.create(
            bot=self.bot,
            recording_type=RecordingTypes.AUDIO_AND_VIDEO,
            transcription_type=TranscriptionTypes.NON_REALTIME,
            transcription_provider=TranscriptionProviders.DEEPGRAM,
            is_default_recording=True,
        )
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)
        self.bot.refresh_from_db()

    def build_controller(self, launcher):
        controller = BotController(self.bot.id)
        controller.bot_launcher = launcher
        controller.gstreamer_pipeline = MagicMock()
        controller.rtmp_client = None
        controller.room_sync_client = None
        controller.adapter = MagicMock()
        controller.realtime_audio_output_manager = MagicMock()
        controller.webpage_streamer_manager = None
        controller.websocket_client_manager = None
        controller.main_loop = None
        return controller

    @patch("bots.tasks.restart_bot_pod_task.restart_bot_pod.apply_async")
    def test_celery_bot_releases_its_browser_and_display_and_is_relaunched(self, mock_restart_bot_pod_apply_async):
        controller = self.build_controller(CeleryBotLauncher())

        controller.take_action_based_on_message_from_adapter({"message": BotAdapter.Messages.BLOCKED_BY_PLATFORM_REPEATEDLY})

        mock_restart_bot_pod_apply_async.assert_called_once()
        controller.gstreamer_pipeline.cleanup.assert_called_once()
        controller.adapter.cleanup.assert_called_once()
        controller.adapter.display.stop.assert_called_once()
        controller.realtime_audio_output_manager.cleanup.assert_called_once()
        self.bot.refresh_from_db()
        self.assertNotEqual(self.bot.state, BotStates.FATAL_ERROR)

    @patch("bots.tasks.restart_bot_pod_task.restart_bot_pod.apply_async")
    def test_kubernetes_bot_leaves_its_resources_to_the_new_pod(self, mock_restart_bot_pod_apply_async):
        controller = self.build_controller(KubernetesBotLauncher())

        controller.take_action_based_on_message_from_adapter({"message": BotAdapter.Messages.BLOCKED_BY_PLATFORM_REPEATEDLY})

        mock_restart_bot_pod_apply_async.assert_called_once()
        controller.adapter.cleanup.assert_not_called()
        controller.gstreamer_pipeline.cleanup.assert_not_called()
