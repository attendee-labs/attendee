import base64
import json
import logging
import os
import tempfile
import threading
import time
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch
from urllib.parse import urlparse

from django.conf import settings
from django.core.files.storage import InMemoryStorage
from django.db import connection
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from selenium.common.exceptions import TimeoutException
from websockets.sync.client import connect as ws_connect

from bots.bot_adapter import BotAdapter
from bots.bot_controller.bot_controller import BotController
from bots.bots_api_views import send_sync_command
from bots.models import Bot, BotChatMessageRequest, BotChatMessageRequestStates, BotChatMessageToOptions, BotDebugScreenshot, BotEventManager, BotEventSubTypes, BotEventTypes, BotLogin, BotLoginGroup, BotLoginPlatform, BotMediaRequest, BotMediaRequestMediaTypes, BotMediaRequestStates, BotStates, ChatMessage, ChatMessageToOptions, Credentials, MediaBlob, Organization, Participant, ParticipantEvent, ParticipantEventTypes, Project, Recording, RecordingStates, RecordingTypes, TranscriptionProviders, TranscriptionTypes, WebhookDeliveryAttempt, WebhookSecret, WebhookSubscription, WebhookTriggerTypes
from bots.teams_bot_adapter.teams_ui_methods import TeamsUIMethods, UiTeamsBlockingUsException, UiWaitingRoomTransitionFailedException
from bots.web_bot_adapter.ui_methods import UiLoginRequiredException
from bots.web_bot_adapter.web_bot_adapter import WebBotAdapter


# Helper functions for creating mocks
def create_mock_file_uploader():
    mock_file_uploader = MagicMock()
    mock_file_uploader.upload_file.return_value = None
    mock_file_uploader.wait_for_upload.return_value = None
    mock_file_uploader.delete_file.return_value = None
    mock_file_uploader.filename = "test-recording-key"
    return mock_file_uploader


def create_mock_teams_driver():
    mock_driver = MagicMock()
    mock_driver.execute_script.return_value = "test_result"
    return mock_driver


def send_json_websocket_message(websocket, message):
    """Send a message to the adapter's websocket server the way the chromedriver payload does:
    the message type as 4 little-endian bytes, where 1 means JSON, followed by the JSON itself."""
    websocket.send((1).to_bytes(4, byteorder="little") + json.dumps(message).encode("utf-8"))


@tag("teams_tests")
class TestTeamsBot(TransactionTestCase):
    def setUp(self):
        # Recreate organization and project for each test
        self.organization = Organization.objects.create(name="Test Org")
        self.project = Project.objects.create(name="Test Project", organization=self.organization)

        # Create a bot for each test
        self.bot = Bot.objects.create(
            name="Test Teams Bot",
            meeting_url="https://teams.microsoft.com/meet/123123213?p=123123213",
            state=BotStates.READY,
            project=self.project,
        )

        # Create default recording
        self.recording = Recording.objects.create(
            bot=self.bot,
            recording_type=RecordingTypes.AUDIO_AND_VIDEO,
            transcription_type=TranscriptionTypes.NON_REALTIME,
            transcription_provider=TranscriptionProviders.DEEPGRAM,
            is_default_recording=True,
        )

        # Try to transition the state from READY to JOINING
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    @patch("bots.teams_bot_adapter.teams_bot_adapter.settings.ENABLE_IMMEDIATE_WEB_BOT_IMAGE_DISPLAY", True)
    def test_join_retry_on_failure(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        test_png_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAYAAABWKLW/AAAAEklEQVR42mNk+P+/ngEKGHFyAK2mB3vQeaNWAAAAAElFTkSuQmCC")
        image_blob = MediaBlob.get_or_create_from_blob(project=self.bot.project, blob=test_png_bytes, content_type="image/png")
        image_request = BotMediaRequest.objects.create(bot=self.bot, media_blob=image_blob, media_type=BotMediaRequestMediaTypes.IMAGE)

        # Create bot controller
        controller = BotController(self.bot.id)

        # The first attempt shows the bot image before failing, so the retry must show it again in the new driver
        def attempt_to_join_meeting_side_effect():
            controller.adapter.ready_to_show_bot_image()
            if mock_attempt_to_join.call_count == 1:
                raise UiTeamsBlockingUsException("Teams is blocking us for whatever reason", "test_step")

        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join, patch.object(WebBotAdapter, "send_raw_image") as mock_send_raw_image:
            mock_attempt_to_join.side_effect = attempt_to_join_meeting_side_effect

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Allow time for the retry logic to run
            time.sleep(5)

            # Simulate meeting ending to trigger cleanup
            controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
            time.sleep(4)

            # Verify the attempt_to_join_meeting method was called twice
            self.assertEqual(mock_attempt_to_join.call_count, 2, "attempt_to_join_meeting should be called twice - once for the initial failure and once for the retry")

            # Verify joining succeeded after retry by checking that these methods were called
            self.assertTrue(mock_driver.execute_script.called, "execute_script should be called after successful retry")

            # Verify the image request was reset to enqueued on retry, so the image was shown once per attempt
            self.assertEqual(mock_send_raw_image.call_count, 2, "send_raw_image should be called once for each join attempt")
            for call in mock_send_raw_image.call_args_list:
                self.assertEqual(bytes(call.args[0]), test_png_bytes)
            image_request.refresh_from_db()
            self.assertEqual(image_request.state, BotMediaRequestStates.FINISHED)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)  # Give it time to clean up

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_handle_unexpected_exception_on_join(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create bot controller
        controller = BotController(self.bot.id)

        # Set up a side effect that raises an exception on first attempt, then succeeds on second attempt
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.side_effect = Exception("random exception")

            def save_screenshot_mock(path):
                with open(path, "w"):
                    pass

            mock_driver.save_screenshot.side_effect = save_screenshot_mock

            # Mock the send_slack_alert task to verify it gets called
            with patch("bots.tasks.send_slack_alert_task.send_slack_alert.delay") as mock_send_slack_alert:
                # Mock the environment variable to enable Slack alerts
                with patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://hooks.slack.com/test"}):
                    # Run the bot in a separate thread since it has an event loop
                    bot_thread = threading.Thread(target=controller.run)
                    bot_thread.daemon = True
                    bot_thread.start()

                    # Allow time for the retry logic to run
                    time.sleep(10)

                    # Verify the attempt_to_join_meeting method was called four times
                    self.assertEqual(mock_attempt_to_join.call_count, 4, "attempt_to_join_meeting should be called four times")

                    # Now wait for the thread to finish naturally
                    bot_thread.join(timeout=5)  # Give it time to clean up

                    # If thread is still running after timeout, that's a problem to report
                    if bot_thread.is_alive():
                        print("WARNING: Bot thread did not terminate properly after cleanup")

                    # Close the database connection since we're in a thread
                    connection.close()

                    # Test that the last bot event is a FATAL_ERROR
                    self.bot.refresh_from_db()
                    last_bot_event = self.bot.bot_events.last()
                    self.assertEqual(last_bot_event.event_type, BotEventTypes.FATAL_ERROR)
                    self.assertEqual(last_bot_event.event_sub_type, BotEventSubTypes.FATAL_ERROR_UI_ELEMENT_NOT_FOUND)
                    self.assertEqual(last_bot_event.metadata.get("step"), "unknown")
                    self.assertEqual(last_bot_event.metadata.get("exception_type"), "Exception")
                    self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
                    print("last_bot_event", last_bot_event.__dict__)

                    # Verify that send_slack_alert task was enqueued
                    self.assertEqual(mock_send_slack_alert.call_count, 1, "send_slack_alert should be called once")
                    # Verify the message contains the bot object_id and error information
                    call_args = mock_send_slack_alert.call_args
                    message = call_args[0][0]
                    self.assertIn(self.bot.object_id, message, "Message should contain bot object_id")
                    self.assertIn("fatal error", message.lower(), "Message should mention fatal error")

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_attendee_internal_error_in_main_loop(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the bot to be in JOINING state and simulate successful join
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Mock one of the methods called in the main loop timeout to raise an exception
            # This will trigger the attendee internal error handling
            with patch.object(controller, "set_bot_heartbeat") as mock_set_heartbeat:
                mock_set_heartbeat.side_effect = Exception("Internal error during main loop processing")

                # Run the bot in a separate thread since it has an event loop
                bot_thread = threading.Thread(target=controller.run)
                bot_thread.daemon = True
                bot_thread.start()

                # Allow time for the bot to join and then hit the exception in the main loop
                time.sleep(10)

                # Now wait for the thread to finish naturally
                bot_thread.join(timeout=5)

                # If thread is still running after timeout, that's a problem to report
                if bot_thread.is_alive():
                    print("WARNING: Bot thread did not terminate properly after cleanup")

                # Close the database connection since we're in a thread
                connection.close()

                # Test that the last bot event is a FATAL_ERROR with ATTENDEE_INTERNAL_ERROR sub-type
                self.bot.refresh_from_db()
                last_bot_event = self.bot.bot_events.last()
                self.assertEqual(last_bot_event.event_type, BotEventTypes.FATAL_ERROR)
                self.assertEqual(last_bot_event.event_sub_type, BotEventSubTypes.FATAL_ERROR_ATTENDEE_INTERNAL_ERROR)
                self.assertEqual(last_bot_event.metadata.get("error"), "Internal error during main loop processing")
                self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
                print("last_bot_event for attendee internal error", last_bot_event.__dict__)

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_glib_shutdown_creates_process_terminated_fatal_error(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        """Test that receiving a SIGTERM/SIGINT (via the GLib shutdown handler) after the bot
        has joined creates a FATAL_ERROR / PROCESS_TERMINATED event and cleans the bot up.

        This exercises the real handle_glib_shutdown() path registered with
        GLib.unix_signal_add for SIGTERM/SIGINT. Because LAUNCH_BOT_METHOD is not "kubernetes"
        in the test environment, bot_was_restarted_instead_of_terminated() returns False, so the
        handler creates the fatal error event and runs cleanup rather than restarting the pod.

        Flow:
        1. Bot joins the meeting successfully.
        2. The process is "terminated" by invoking the GLib shutdown handler directly, which is
           what GLib does when the pod receives SIGTERM/SIGINT.
        3. A FATAL_ERROR event with the PROCESS_TERMINATED sub-type is created.
        4. cleanup() runs, finishing the recording and leaving the bot in the FATAL_ERROR state.
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join
            time.sleep(3)

            # Simulate the pod receiving SIGTERM/SIGINT - GLib invokes this handler
            return_value = controller.handle_glib_shutdown()

            # The handler must return False so GLib removes the signal source
            self.assertFalse(return_value, "handle_glib_shutdown should return False")

            # Give cleanup time to run
            time.sleep(1)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

            # Test that the last bot event is a FATAL_ERROR with the PROCESS_TERMINATED sub-type
            self.bot.refresh_from_db()
            last_bot_event = self.bot.bot_events.last()
            self.assertEqual(last_bot_event.event_type, BotEventTypes.FATAL_ERROR)
            self.assertEqual(last_bot_event.event_sub_type, BotEventSubTypes.FATAL_ERROR_PROCESS_TERMINATED)
            self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)

            # Verify that cleanup terminated the recording (a fatal error fails the recording
            # rather than completing it normally)
            self.recording.refresh_from_db()
            self.assertEqual(self.recording.state, RecordingStates.FAILED)

    @override_settings(LAUNCH_BOT_METHOD="kubernetes", LAUNCH_BOT_METHOD_FOR_THIS_BOT="kubernetes")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    @patch.dict("os.environ", {"RESTART_PREJOIN_TERMINATED_BOTS": "true"})
    def test_glib_shutdown_restarts_pod_when_bot_still_staged(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        """Test that receiving a SIGTERM/SIGINT while a Kubernetes-launched bot is still STAGED
        restarts the bot pod instead of creating a fatal error event.

        When a bot is still STAGED, it never started joining (e.g. the pod was terminated early),
        so handle_glib_shutdown() -> bot_was_restarted_instead_of_terminated() schedules a pod
        restart and quits the main loop rather than failing the bot. This only happens for
        Kubernetes-launched bots, so the bot is treated as launched via "kubernetes".

        Flow:
        1. A STAGED bot with a join_at an hour in the future runs, staying STAGED (a main-loop
           no-op) because it isn't time to join yet.
        2. The process is "terminated" by invoking the GLib shutdown handler directly.
        3. Because the bot is still STAGED (and recently created), restart_bot_pod is scheduled
           and the main loop is quit.
        4. No FATAL_ERROR event is created and cleanup() is NOT run, since the pod is restarting.
        """
        # A staged bot with a future join_at stays STAGED (main loop no-op) until it's time to join
        staged_bot = Bot.objects.create(
            name="Test Teams Bot Staged",
            meeting_url="https://teams.microsoft.com/meet/789789789?p=789789789",
            state=BotStates.STAGED,
            join_at=timezone.now() + timedelta(hours=1),
            project=self.project,
        )
        Recording.objects.create(
            bot=staged_bot,
            recording_type=RecordingTypes.AUDIO_AND_VIDEO,
            transcription_type=TranscriptionTypes.NON_REALTIME,
            transcription_provider=TranscriptionProviders.DEEPGRAM,
            is_default_recording=True,
        )

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create bot controller
        controller = BotController(staged_bot.id)

        # Spy on cleanup to prove the restart path skips the normal shutdown cleanup, and mock the
        # restart_bot_pod task so no real Kubernetes call is made.
        with (
            patch.object(controller, "cleanup") as mock_cleanup,
            patch("bots.tasks.restart_bot_pod_task.restart_bot_pod.apply_async") as mock_restart_apply_async,
        ):
            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to initialize; it stays STAGED because join_at is in the future
            time.sleep(3)

            # Confirm the bot is still staged before we terminate it
            staged_bot.refresh_from_db()
            self.assertEqual(staged_bot.state, BotStates.STAGED, "Bot should still be STAGED before termination")

            # Simulate the pod receiving SIGTERM/SIGINT - GLib invokes this handler
            return_value = controller.handle_glib_shutdown()

            # The handler must return False so GLib removes the signal source
            self.assertFalse(return_value, "handle_glib_shutdown should return False")

            # Now wait for the thread to finish (the main loop was quit by the restart path)
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

            # A pod restart should have been scheduled with a countdown
            mock_restart_apply_async.assert_called_once_with(args=[staged_bot.id], countdown=60)

            # The normal shutdown cleanup should NOT run, since the pod is being restarted
            mock_cleanup.assert_not_called()

            # The bot should remain STAGED with no fatal error event
            staged_bot.refresh_from_db()
            self.assertEqual(staged_bot.state, BotStates.STAGED, "Bot should remain STAGED after the restart path runs")
            self.assertFalse(
                staged_bot.bot_events.filter(event_type=BotEventTypes.FATAL_ERROR).exists(),
                "No FATAL_ERROR event should be created when the pod is restarted",
            )

    @override_settings(PREJOIN_LEAVE_OR_MEETING_END_IS_FATAL_ERROR=True)
    @patch("bots.bot_launchers.kubernetes_bot_launcher.BotPodCreator")
    @patch("kubernetes.client.CoreV1Api")
    @patch("kubernetes.config.load_incluster_config")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_restart_bot_pod_when_leave_requested_while_pod_was_down(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        mock_load_incluster_config,
        MockCoreV1Api,
        MockBotPodCreator,
    ):
        """Test that a leave requested while a joining bot's pod was down still ends the bot.

        Flow:
        1. The bot is JOINING and its pod has gone away, so restart_bot_pod has been scheduled.
        2. Before the task runs, the user asks the bot to leave, moving it to LEAVING. No pod receives the sync command.
        3. restart_bot_pod still recreates the pod.
        4. The restarted bot controller starts in LEAVING, leaves without having joined, and ends the bot
           with a COULD_NOT_JOIN / leave requested before bot joined event.
        """
        from kubernetes import client as k8s_client

        from bots.tasks.restart_bot_pod_task import restart_bot_pod

        MockCoreV1Api.return_value.read_namespaced_pod.side_effect = k8s_client.ApiException(status=404)
        MockCoreV1Api.return_value.list_namespaced_pod.return_value = SimpleNamespace(items=[])
        MockBotPodCreator.return_value.create_bot_pod.return_value = {"created": True}

        BotEventManager.create_event(self.bot, BotEventTypes.LEAVE_REQUESTED, event_sub_type=BotEventSubTypes.LEAVE_REQUESTED_USER_REQUESTED)
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.LEAVING)

        with override_settings(LAUNCH_BOT_METHOD="kubernetes"):
            restart_bot_pod(self.bot.id)

        MockBotPodCreator.return_value.create_bot_pod.assert_called_once()

        MockFileUploader.return_value = create_mock_file_uploader()
        MockChromeDriver.return_value = create_mock_teams_driver()
        MockDisplay.return_value = MagicMock()

        controller = BotController(self.bot.id)
        bot_thread = threading.Thread(target=controller.run)
        bot_thread.daemon = True
        bot_thread.start()
        bot_thread.join(timeout=15)
        self.assertFalse(bot_thread.is_alive(), "Restarted bot controller should finish after leaving")

        connection.close()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
        could_not_join_event = self.bot.bot_events.order_by("created_at").last()
        self.assertEqual(could_not_join_event.event_type, BotEventTypes.COULD_NOT_JOIN)
        self.assertEqual(could_not_join_event.event_sub_type, BotEventSubTypes.COULD_NOT_JOIN_MEETING_LEAVE_REQUESTED_BEFORE_BOT_JOINED)
        self.assertEqual(could_not_join_event.metadata["state_when_leave_requested"], BotStates.state_to_api_code(BotStates.JOINING))

        leave_requested_event = self.bot.bot_events.get(event_type=BotEventTypes.LEAVE_REQUESTED)
        self.assertEqual(len(leave_requested_event.metadata["pod_recreations"]), 1)

    @override_settings(LAUNCH_BOT_METHOD="kubernetes")
    @patch("bots.bot_launchers.kubernetes_bot_launcher.BotPodCreator")
    @patch("kubernetes.client.CoreV1Api")
    def test_restart_bot_pod_skipped_when_leave_requested_after_bot_joined(self, MockCoreV1Api, MockBotPodCreator):
        """Test that restart_bot_pod does not recreate the pod of a bot that joined the meeting and was then asked to leave,
        since that bot's own pod is handling the leave."""
        from bots.tasks.restart_bot_pod_task import restart_bot_pod

        BotEventManager.create_event(self.bot, BotEventTypes.BOT_JOINED_MEETING)
        BotEventManager.create_event(self.bot, BotEventTypes.LEAVE_REQUESTED, event_sub_type=BotEventSubTypes.LEAVE_REQUESTED_USER_REQUESTED)

        restart_bot_pod(self.bot.id)

        MockCoreV1Api.assert_not_called()
        MockBotPodCreator.return_value.create_bot_pod.assert_not_called()

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_chat_message_delayed_until_adapter_ready(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        """
        Test that a chat message request is not sent immediately if the adapter is not ready,
        but is sent once the adapter becomes ready.
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create a chat message request in the ENQUEUED state
        chat_message_request = BotChatMessageRequest.objects.create(
            bot=self.bot,
            message="Test message",
            to=BotChatMessageToOptions.EVERYONE,
        )

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join
            time.sleep(3)

            # Mock send_chat_message to track calls
            with patch.object(controller.adapter, "send_chat_message") as mock_send_chat_message:
                # Initially, the adapter is not ready to send chat messages
                controller.adapter.ready_to_send_chat_messages = False

                # Trigger sync_chat_message_requests
                controller.take_action_based_on_chat_message_requests_in_db()

                # Verify that send_chat_message was NOT called because adapter is not ready
                self.assertEqual(mock_send_chat_message.call_count, 0, "send_chat_message should not be called when adapter is not ready")

                # Verify that the chat message request is still in ENQUEUED state
                chat_message_request.refresh_from_db()
                self.assertEqual(chat_message_request.state, BotChatMessageRequestStates.ENQUEUED, "Chat message should remain in ENQUEUED state when adapter is not ready")

                # Wait 2 seconds
                time.sleep(2)

                # Now simulate the adapter becoming ready
                controller.adapter.ready_to_send_chat_messages = True

                # Simulate the READY_TO_SEND_CHAT_MESSAGE callback
                controller.adapter.send_message_callback({"message": controller.adapter.Messages.READY_TO_SEND_CHAT_MESSAGE})

                # Wait for the message to be processed
                time.sleep(1)

                # Verify that send_chat_message WAS called after adapter became ready
                self.assertEqual(mock_send_chat_message.call_count, 1, "send_chat_message should be called once after adapter becomes ready")

                # Verify the arguments passed to send_chat_message
                call_args = mock_send_chat_message.call_args
                self.assertEqual(call_args.kwargs["text"], "Test message")
                self.assertEqual(call_args.kwargs["to_user_uuid"], None)

                # Verify utterance delay is 2000ms
                self.assertEqual(controller.adapter.get_per_participant_audio_utterance_delay_ms(), 2000, "Utterance delay should be 2000ms")

                # Verify that the chat message request is now in SENT state
                chat_message_request.refresh_from_db()
                self.assertEqual(chat_message_request.state, BotChatMessageRequestStates.SENT, "Chat message should be in SENT state after being sent")

            # Clean up: simulate meeting ending to trigger cleanup
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(2)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.web_bot_adapter.web_bot_adapter.connect")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    @patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    def test_chat_message_from_someone_outside_the_meeting_lazily_inserts_them(
        self,
        mock_deliver_webhook,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockBiDiConnect,
    ):
        """
        In Teams someone can send a chat message into the meeting without being in it. The adapter
        lazily inserts that sender as an inactive participant so their message can still be saved,
        and when they later join the meeting the real participant data takes over their record.

        The messages are sent over the adapter's websocket server, the way the chromedriver payload
        sends them, so the whole path from a websocket message to the saved records runs.

        Flow:
        1. The bot joins the meeting and starts recording.
        2. Someone the bot has never seen sends a chat message, and is lazily inserted as inactive.
        3. A chat message whose sender may not be lazily inserted is dropped.
        4. The sender joins the meeting as the host, which updates their record to say they are a host.
        5. Someone the bot has never seen joins as a host, which is not an update to whether they are a host.
        """
        mock_deliver_webhook.return_value = None

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        mock_driver.capabilities = {"webSocketUrl": "ws://localhost:9222/session/test-session"}
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Stub the BiDi websocket the domain allow list listener connects to, so it
        # sees a successful session.subscribe response and then an empty message stream
        mock_bidi_socket = MagicMock()
        mock_bidi_socket.recv.return_value = json.dumps({"id": 1, "type": "success", "result": {}})
        MockBiDiConnect.return_value = mock_bidi_socket

        # Subscribe to the webhooks the saved records should trigger
        WebhookSubscription.objects.create(
            project=self.project,
            url="https://example.com/webhook",
            triggers=[WebhookTriggerTypes.CHAT_MESSAGES_UPDATE, WebhookTriggerTypes.PARTICIPANT_EVENTS_JOIN_LEAVE],
            is_active=True,
        )

        chatter_uuid = "8:orgid:00000000-0000-0000-0000-000000000006"
        lurker_uuid = "8:orgid:00000000-0000-0000-0000-000000000007"
        host_uuid = "8:orgid:00000000-0000-0000-0000-000000000008"
        message_timestamp = int(time.time())

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join, start recording and start its websocket server
            time.sleep(3)
            self.assertIsNotNone(controller.adapter.websocket_port, "The adapter should have started its websocket server by now")

            # Update events are not saved in the database, so record what the adapter emits
            emitted_participant_events = []
            emit_participant_event = controller.adapter.add_participant_event_callback

            def record_participant_event(event):
                emitted_participant_events.append(event)
                return emit_participant_event(event)

            controller.adapter.add_participant_event_callback = record_participant_event

            def emitted_event_types_for(participant_uuid):
                return [event["event_type"] for event in emitted_participant_events if event["participant_uuid"] == participant_uuid]

            with ws_connect(f"ws://localhost:{controller.adapter.websocket_port}") as websocket:
                # Someone who is not in the meeting sends a chat message
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "ChatMessage",
                        "message_uuid": "msg-from-outside-the-meeting",
                        "participant_uuid": chatter_uuid,
                        "participant_full_name": "Chatty Person",
                        "can_lazily_insert_participant": True,
                        "timestamp": message_timestamp,
                        "text": "Running late, please start without me",
                    },
                )

                # Wait for the message to be processed by the main loop
                time.sleep(1)

                # The sender was lazily inserted, so their message is saved and attributed to them
                participant = Participant.objects.get(bot=self.bot, uuid=chatter_uuid)
                self.assertEqual(participant.full_name, "Chatty Person")
                self.assertFalse(participant.is_the_bot)
                self.assertFalse(participant.is_host, "The sender should not be a host until the meeting says they are")

                chat_message = ChatMessage.objects.get(bot=self.bot, participant=participant)
                self.assertEqual(chat_message.text, "Running late, please start without me")
                self.assertEqual(chat_message.timestamp, message_timestamp)
                self.assertEqual(chat_message.to, ChatMessageToOptions.EVERYONE)
                self.assertEqual(chat_message.source_uuid, f"{self.recording.object_id}-msg-from-outside-the-meeting")

                chat_message_webhook = WebhookDeliveryAttempt.objects.get(bot=self.bot, webhook_trigger_type=WebhookTriggerTypes.CHAT_MESSAGES_UPDATE)
                self.assertEqual(chat_message_webhook.payload["text"], "Running late, please start without me")
                self.assertEqual(chat_message_webhook.payload["sender_name"], "Chatty Person")
                self.assertEqual(chat_message_webhook.payload["sender_uuid"], chatter_uuid)

                # The sender was never in the meeting, so nothing should report them as having joined
                self.assertFalse(ParticipantEvent.objects.filter(participant=participant).exists(), "A lazy insert is not a join, so it should not be saved as a participant event")
                self.assertEqual(controller.adapter.number_of_participants_ever_in_meeting_excluding_other_bots(), 0, "A lazily inserted sender was never in the meeting, so they should not be counted")

                # A sender the adapter may not lazily insert stays unknown, so their message is dropped
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "ChatMessage",
                        "message_uuid": "msg-from-a-sender-we-cannot-insert",
                        "participant_uuid": lurker_uuid,
                        "participant_full_name": "Unknown Person",
                        "timestamp": message_timestamp,
                        "text": "Nobody knows who I am",
                    },
                )

                time.sleep(1)

                self.assertFalse(Participant.objects.filter(bot=self.bot, uuid=lurker_uuid).exists(), "No participant should be created for a sender without can_lazily_insert_participant")
                self.assertEqual(ChatMessage.objects.filter(bot=self.bot).count(), 1, "Only the message from the lazily inserted sender should be saved")

                # The sender now joins the meeting, as the host
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "UsersUpdate",
                        "newUsers": [
                            {
                                "deviceId": chatter_uuid,
                                "displayName": "Chatty Person",
                                "fullName": "Chatty Person",
                                "status": "active",
                                "humanized_status": "in_meeting",
                                "isCurrentUser": False,
                                "isHost": True,
                                "meetingId": "meeting-123",
                            }
                        ],
                        "removedUsers": [],
                        "updatedUsers": [],
                    },
                )

                time.sleep(1)

            # The record created for their chat message is updated, not duplicated
            self.assertEqual(Participant.objects.filter(bot=self.bot, uuid=chatter_uuid).count(), 1)
            participant.refresh_from_db()
            self.assertTrue(participant.is_host, "The sender should be a host once they join the meeting as one")
            self.assertEqual(controller.adapter.number_of_participants_ever_in_meeting_excluding_other_bots(), 1, "The sender should be counted once they actually join the meeting")
            self.assertEqual(emitted_event_types_for(chatter_uuid), [ParticipantEventTypes.JOIN, ParticipantEventTypes.UPDATE], "The sender was not a host when they were lazily inserted, so becoming one is an update")

            # Their message stays attributed to the same record, which now says they are a host
            chat_message.refresh_from_db()
            self.assertEqual(chat_message.participant, participant)

            # Joining the meeting is saved as a join event, and reported as one
            join_event = ParticipantEvent.objects.get(participant=participant, event_type=ParticipantEventTypes.JOIN)
            join_webhook = WebhookDeliveryAttempt.objects.get(bot=self.bot, webhook_trigger_type=WebhookTriggerTypes.PARTICIPANT_EVENTS_JOIN_LEAVE)
            self.assertEqual(join_webhook.payload["event_type"], "join")
            self.assertEqual(join_webhook.payload["participant_uuid"], chatter_uuid)
            self.assertEqual(join_webhook.payload["id"], join_event.object_id)

            # Someone the bot has never seen joins the meeting as a host, the normal way a host joins
            with ws_connect(f"ws://localhost:{controller.adapter.websocket_port}") as websocket:
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "UsersUpdate",
                        "newUsers": [
                            {
                                "deviceId": host_uuid,
                                "displayName": "Host Person",
                                "fullName": "Host Person",
                                "status": "active",
                                "humanized_status": "in_meeting",
                                "isCurrentUser": False,
                                "isHost": True,
                                "meetingId": "meeting-123",
                            }
                        ],
                        "removedUsers": [],
                        "updatedUsers": [],
                    },
                )

                time.sleep(1)

            # They were a host the first time the bot saw them, so nothing about them changed when
            # they joined and only their join should be reported
            host_participant = Participant.objects.get(bot=self.bot, uuid=host_uuid)
            self.assertTrue(host_participant.is_host, "A host who joins normally should be recorded as a host from the moment they join")
            self.assertEqual(emitted_event_types_for(host_uuid), [ParticipantEventTypes.JOIN], "Being a host is not a change for someone who was already a host when the bot first saw them")

            # Clean up: simulate meeting ending to trigger cleanup
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(2)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # The records should survive the meeting ending, with the sender still a single
            # participant who is a host
            self.assertTrue(self.bot.bot_events.filter(event_type=BotEventTypes.MEETING_ENDED).exists())
            self.assertEqual(ChatMessage.objects.filter(bot=self.bot).count(), 1)
            self.assertEqual(Participant.objects.filter(bot=self.bot, uuid=chatter_uuid, is_host=True).count(), 1)

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    def test_audio_request_processed_after_chat_message(
        self,
        MockSaveDebugRecording,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        """
        Regression test for the Redis lambda closure bug.

        When two Redis messages are delivered before GLib processes any callbacks,
        we still expect both:
        - chat message sync, and
        - media request sync
        to be handled exactly once.
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create test audio blob
        test_mp3_bytes = base64.b64decode("SUQzBAAAAAAAI1RTU0UAAAAPAAADTGF2ZjU2LjM2LjEwMAAAAAAAAAAAAAAA//OEAAAAAAAAAAAAAAAAAAAAAAAASW5mbwAAAA8AAAAEAAABIADAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDV1dXV1dXV1dXV1dXV1dXV1dXV1dXV1dXV6urq6urq6urq6urq6urq6urq6urq6urq6v////////////////////////////////8AAAAATGF2YzU2LjQxAAAAAAAAAAAAAAAAJAAAAAAAAAAAASDs90hvAAAAAAAAAAAAAAAAAAAA//MUZAAAAAFkAAAAAAAAA0gAAAAATEFN//MUZAMAAAGkAAAAAAAAA0gAAAAARTMu//MUZAYAAAGkAAAAAAAAA0gAAAAAOTku//MUZAkAAAGkAAAAAAAAA0gAAAAANVVV")
        audio_blob = MediaBlob.get_or_create_from_blob(project=self.bot.project, blob=test_mp3_bytes, content_type="audio/mp3")

        # ---- GLib.idle_add patching setup ----
        deferred_callbacks = []
        pause_idle = False
        two_redis_callbacks_scheduled = threading.Event()

        def fake_idle_add(callback, *args, **kwargs):
            """
            Replacement for GLib.idle_add used in this test.

            - When pause_idle is True, we *buffer* callbacks instead of executing them.
            - When pause_idle is False, we immediately run the callback (simpler for test).
            """
            nonlocal deferred_callbacks, pause_idle
            if pause_idle:
                deferred_callbacks.append((callback, args, kwargs))
                # When redis_listener schedules two callbacks, this event will fire.
                if len(deferred_callbacks) >= 2:
                    two_redis_callbacks_scheduled.set()
            else:
                # For test purposes we just execute immediately.
                callback(*args)
            # GLib.idle_add normally returns an int source id; any int is fine here.
            return 1

        with patch("bots.bot_controller.bot_controller.GLib.idle_add", side_effect=fake_idle_add):
            # Create bot controller AFTER patching idle_add so run() uses this behavior.
            controller = BotController(self.bot.id)

            # Mock the attempt_to_join_meeting to succeed immediately
            with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
                mock_attempt_to_join.return_value = None  # Successful join

                # Run the bot in a separate thread since it has an event loop
                bot_thread = threading.Thread(target=controller.run)
                bot_thread.daemon = True
                bot_thread.start()

                # Wait for the bot to initialize and join
                time.sleep(2)

                # Spy on adapter methods
                with patch.object(controller.adapter, "send_chat_message") as mock_send_chat_message:
                    # Make the adapter ready to send chat messages and play audio
                    controller.adapter.ready_to_send_chat_messages = True
                    controller.adapter.ready_to_play_audio = True

                    # Simulate the adapter becoming ready (this will go through GLib.idle_add as well)
                    controller.adapter.send_message_callback({"message": controller.adapter.Messages.READY_TO_SEND_CHAT_MESSAGE})

                    # Let that READY message be processed immediately (pause_idle is False here)
                    time.sleep(0.5)

                    # Create chat message request
                    chat_message_request = BotChatMessageRequest.objects.create(
                        bot=self.bot,
                        message="Test message before audio",
                        to=BotChatMessageToOptions.EVERYONE,
                    )

                    # Immediately create audio media request
                    audio_request = BotMediaRequest.objects.create(
                        bot=self.bot,
                        media_blob=audio_blob,
                        media_type=BotMediaRequestMediaTypes.AUDIO,
                    )

                    # --- THIS IS THE CRITICAL WINDOW: pause GLib, then send both Redis messages ---

                    # Start buffering idle callbacks
                    pause_idle = True

                    # Send Redis commands back-to-back
                    send_sync_command(self.bot, "sync_chat_message_requests")
                    send_sync_command(self.bot, "sync_media_requests")

                    # Wait until we know two idle callbacks were scheduled
                    assert two_redis_callbacks_scheduled.wait(timeout=5), "Timed out waiting for two Redis idle callbacks to be scheduled"

                    # Now "resume" GLib: run the buffered callbacks
                    pause_idle = False
                    for cb, args, kwargs in deferred_callbacks:
                        cb(*args, **kwargs)

                    # Give a small bit of time for any follow-up logic
                    time.sleep(0.5)

                    # Refresh from DB
                    audio_request.refresh_from_db()
                    chat_message_request.refresh_from_db()

                    # ---- Assertions ----

                    # Audio request should not be stuck in ENQUEUED
                    self.assertNotEqual(
                        audio_request.state,
                        BotMediaRequestStates.ENQUEUED,
                        f"Audio request should not be ENQUEUED; got {audio_request.state}",
                    )

                    # Audio should be either PLAYING or FINISHED
                    self.assertIn(
                        audio_request.state,
                        [BotMediaRequestStates.PLAYING, BotMediaRequestStates.FINISHED],
                        f"Audio request should be PLAYING or FINISHED; got {audio_request.state}",
                    )

                    # Chat message should have been actually sent
                    self.assertGreater(
                        mock_send_chat_message.call_count,
                        0,
                        "send_chat_message should be called at least once",
                    )
                    self.assertEqual(
                        chat_message_request.state,
                        BotChatMessageRequestStates.SENT,
                        f"Chat message should be SENT; got {chat_message_request.state}",
                    )

                # Clean up: simulate meeting ending to trigger cleanup
                controller.adapter.left_meeting = True
                controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
                time.sleep(0.5)

                # Now wait for the thread to finish naturally
                bot_thread.join(timeout=2)

                if bot_thread.is_alive():
                    print("WARNING: Bot thread did not terminate properly after cleanup")

                # Close the database connection since we're in a thread
                connection.close()

    def _run_teams_signed_in_bot_with_only_if_required_mode(
        self,
        exception_to_raise,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Helper that tests the only_if_required login mode with a configurable exception.

        Args:
            exception_to_raise: The exception instance to raise on first join attempt
        """
        # Set up Teams bot login credentials
        teams_bot_login_group, _ = BotLoginGroup.objects.get_or_create(
            project=self.project,
            platform=BotLoginPlatform.TEAMS,
            defaults={"name": "Teams Bot Login Group"},
        )
        teams_bot_login, _ = BotLogin.objects.get_or_create(
            group=teams_bot_login_group,
            email="testbot@example.com",
        )
        teams_bot_login.set_credentials(
            {
                "password": "testpassword123",
            }
        )

        # Configure bot to use login with only_if_required mode
        self.bot.settings = {
            "teams_settings": {
                "use_login": True,
                "login_mode": "only_if_required",
            },
            "recording_settings": {"format": "none"},
        }
        self.bot.save()

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Track calls to fill_out_name_input to control when login is required
        fill_out_name_input_call_count = [0]  # Use list to allow mutation in nested function

        def mock_fill_out_name_input(*args, **kwargs):
            """Mock that raises an exception only on first join attempt.

            When teams_bot_login_is_available is True and teams_bot_login_should_be_used is False,
            attempt_to_join_meeting() wraps this and converts ANY exception to UiLoginRequiredException.
            """
            fill_out_name_input_call_count[0] += 1

            # First join attempt: raise the configured exception
            if fill_out_name_input_call_count[0] <= 1:
                raise exception_to_raise

            # Second join attempt: succeed
            return None

        # Mock lower-level methods to allow actual attempt_to_join_meeting_implementation logic to run
        # but let login_to_microsoft_account be called (we mock it to track calls but not change behavior)
        with (
            patch.object(TeamsUIMethods, "fill_out_name_input", side_effect=mock_fill_out_name_input),
            patch.object(TeamsUIMethods, "turn_off_media_inputs", return_value=None),
            patch.object(TeamsUIMethods, "locate_element", return_value=MagicMock()),
            patch.object(TeamsUIMethods, "click_element", return_value=None),
            patch.object(TeamsUIMethods, "click_show_more_button", return_value=None),
            patch.object(TeamsUIMethods, "click_captions_button", return_value=None),
            patch.object(TeamsUIMethods, "set_layout", return_value=None),
            patch.object(TeamsUIMethods, "disable_incoming_video_in_ui", return_value=None),
            patch("bots.web_bot_adapter.web_bot_adapter.WebBotAdapter.ready_to_show_bot_image", return_value=None),
            patch.object(TeamsUIMethods, "login_to_microsoft_account", return_value=None) as mock_login,
        ):
            # Create bot controller
            controller = BotController(self.bot.id)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            def simulate_join_flow():
                # Sleep to allow initialization and join attempts
                time.sleep(1)

                # Add participants to keep the bot in the meeting
                controller.adapter.participants_info["user1"] = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}

                # Let the bot run for a bit to "record"
                time.sleep(1)

                # Trigger auto-leave
                controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
                time.sleep(1)

                # Clean up connections in thread
                connection.close()

            # Run join flow simulation after a short delay
            threading.Timer(2, simulate_join_flow).start()

            # Give the bot some time to process
            bot_thread.join(timeout=20)

            time.sleep(1.25)

            # Refresh the bot from the database
            self.bot.refresh_from_db()

            # Assert that the bot is in the ENDED state
            self.assertEqual(self.bot.state, BotStates.ENDED)

            # Verify that fill_out_name_input was called twice
            # First call fails (triggers login), second call succeeds
            self.assertEqual(fill_out_name_input_call_count[0], 2, "Expected fill_out_name_input to be called twice - once for the initial failure and once for the retry")

            # Verify that login was attempted (should be called once on the retry)
            self.assertEqual(mock_login.call_count, 1, "Expected login_to_microsoft_account to be called once during retry")

            # Verify that teams_bot_login_should_be_used was set to True after the first failed attempt
            self.assertTrue(controller.adapter.teams_bot_login_should_be_used, "Expected teams_bot_login_should_be_used to be True after retry")

            # Verify that the recording was finished
            self.recording.refresh_from_db()
            self.assertEqual(self.recording.state, RecordingStates.COMPLETE)

            # Cleanup
            controller.cleanup()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_teams_signed_in_bot_with_only_if_required_mode(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Test that a bot with login_mode='only_if_required' first tries without login,
        then retries with login when meeting requires sign in (UiLoginRequiredException).

        This test exercises the actual retry logic in repeatedly_attempt_to_join_meeting(),
        attempt_to_join_meeting(), and look_for_sign_in_required_element() by mocking at a low level
        (look_for_sign_in_required_element raises exception on first attempt only).

        Flow:
        1. First join attempt: look_for_sign_in_required_element raises UiLoginRequiredException
        2. Exception caught in repeatedly_attempt_to_join_meeting
        3. should_retry_joining_meeting_that_requires_login_by_logging_in() returns True
        4. teams_bot_login_should_be_used flag is set to True
        5. Second join attempt: login_to_microsoft_account is called, join succeeds
        """
        self._run_teams_signed_in_bot_with_only_if_required_mode(
            exception_to_raise=UiLoginRequiredException("Sign in required", "mock_fill_out_name_input"),
            MockFileUploader=MockFileUploader,
            MockChromeDriver=MockChromeDriver,
            MockDisplay=MockDisplay,
            MockSaveDebugRecording=MockSaveDebugRecording,
        )

    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_captcha_triggers_login_retry_in_only_if_required_mode(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Test that a bot with login_mode='only_if_required' retries with login
        when a captcha is detected during the show-more-button / waiting room phase.

        This exercises the real check_if_blocked_by_captcha() logic that raises
        UiLoginRequiredException instead of UiBlockedByCaptchaException when
        login credentials are available but not yet being used. The real
        click_show_more_button loop, look_for_sign_in_required_element, and
        check_if_blocked_by_captcha methods all run unmocked — only
        find_element_by_selector and WebDriverWait are controlled.

        Flow:
        1. First join attempt: WebDriverWait times out in click_show_more_button
        2. look_for_sign_in_required_element runs — find_element_by_selector returns None
        3. check_if_blocked_by_captcha runs — find_element_by_selector returns a captcha element
        4. Credentials available + login not active → raises UiLoginRequiredException
        5. Exception caught in repeatedly_attempt_to_join_meeting
        6. should_retry_joining_meeting_that_requires_login_by_logging_in() returns True
        7. teams_bot_login_should_be_used flag is set to True
        8. Second join attempt: login_to_microsoft_account is called,
           WebDriverWait finds the show-more button, join succeeds
        """
        # Set up Teams bot login credentials
        teams_bot_login_group, _ = BotLoginGroup.objects.get_or_create(
            project=self.project,
            platform=BotLoginPlatform.TEAMS,
            defaults={"name": "Teams Bot Login Group"},
        )
        teams_bot_login, _ = BotLogin.objects.get_or_create(
            group=teams_bot_login_group,
            email="testbot@example.com",
        )
        teams_bot_login.set_credentials(
            {
                "password": "testpassword123",
            }
        )

        # Configure bot to use login with only_if_required mode
        self.bot.settings = {
            "teams_settings": {
                "use_login": True,
                "login_mode": "only_if_required",
            },
            "recording_settings": {"format": "none"},
        }
        self.bot.save()

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Control WebDriverWait.until: first call (first join attempt) times out so the
        # captcha check path runs; second call (retry after login) finds the button.
        webdriverwait_until_call_count = [0]

        def create_mock_webdriverwait(*args, **kwargs):
            mock_wait = MagicMock()

            def mock_until(*args, **kwargs):
                webdriverwait_until_call_count[0] += 1
                if webdriverwait_until_call_count[0] <= 1:
                    raise TimeoutException("Mocked timeout")
                return MagicMock()

            mock_wait.until = mock_until
            return mock_wait

        def mock_find_element_by_selector(by, selector):
            """Return a truthy element only for the captcha XPath so that
            check_if_blocked_by_captcha's real logic fires while
            look_for_sign_in_required_element sees nothing.
            """
            if "Verify you're a real person" in selector:
                return MagicMock()
            return None

        with (
            patch.object(TeamsUIMethods, "fill_out_name_input", return_value=None),
            patch.object(TeamsUIMethods, "turn_off_media_inputs", return_value=None),
            patch.object(TeamsUIMethods, "locate_element", return_value=MagicMock()),
            patch.object(TeamsUIMethods, "click_element", return_value=None),
            patch("bots.teams_bot_adapter.teams_ui_methods.WebDriverWait", side_effect=create_mock_webdriverwait),
            patch.object(TeamsUIMethods, "find_element_by_selector", side_effect=mock_find_element_by_selector),
            patch.object(TeamsUIMethods, "click_captions_button", return_value=None),
            patch.object(TeamsUIMethods, "set_layout", return_value=None),
            patch.object(TeamsUIMethods, "disable_incoming_video_in_ui", return_value=None),
            patch("bots.web_bot_adapter.web_bot_adapter.WebBotAdapter.ready_to_show_bot_image", return_value=None),
            patch.object(TeamsUIMethods, "login_to_microsoft_account", return_value=None) as mock_login,
        ):
            # Create bot controller
            controller = BotController(self.bot.id)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            def simulate_join_flow():
                # Sleep to allow initialization and join attempts
                time.sleep(1)

                # Add participants to keep the bot in the meeting
                controller.adapter.participants_info["user1"] = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}

                # Let the bot run for a bit to "record"
                time.sleep(1)

                # Trigger auto-leave
                controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
                time.sleep(1)

                # Clean up connections in thread
                connection.close()

            # Run join flow simulation after a short delay
            threading.Timer(2, simulate_join_flow).start()

            # Give the bot some time to process
            bot_thread.join(timeout=20)

            time.sleep(1.25)

            # Refresh the bot from the database
            self.bot.refresh_from_db()

            # Assert that the bot is in the ENDED state
            self.assertEqual(self.bot.state, BotStates.ENDED)

            # Verify that login was attempted (should be called once on the retry)
            self.assertEqual(mock_login.call_count, 1, "Expected login_to_microsoft_account to be called once during retry")

            # Verify that teams_bot_login_should_be_used was set to True after the first failed attempt
            self.assertTrue(controller.adapter.teams_bot_login_should_be_used, "Expected teams_bot_login_should_be_used to be True after retry")

            # Verify that the recording was finished
            self.recording.refresh_from_db()
            self.assertEqual(self.recording.state, RecordingStates.COMPLETE)

            # Cleanup
            controller.cleanup()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_meeting_ended_but_should_retry_triggers_join_retry(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Test that when the Teams page signals "meeting ended but should retry join" while
        waiting for the show more button, check_if_meeting_ended_but_we_should_retry raises
        UiTeamsBlockingUsException and the bot retries joining.

        The real click_show_more_button loop and check_if_meeting_ended_but_we_should_retry
        run unmocked — only WebDriverWait, find_element_by_selector and the value returned
        by connectionStateManager.getDidMeetingEndButShouldRetryJoin are controlled.

        Flow:
        1. First join attempt: WebDriverWait times out in click_show_more_button
        2. getDidMeetingEndButShouldRetryJoin returns False -> no exception
        3. WebDriverWait times out again
        4. getDidMeetingEndButShouldRetryJoin returns True -> UiTeamsBlockingUsException
        5. Exception caught in repeatedly_attempt_to_join_meeting, which retries
        6. Second join attempt: WebDriverWait finds the show more button, join succeeds,
           and disableRetryJoinOnMeetingEnd is called exactly once
        """
        self.bot.settings = {"recording_settings": {"format": "none"}}
        self.bot.save()

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        did_meeting_end_but_should_retry_values = [False, True]
        did_meeting_end_but_should_retry_queries = []
        disable_retry_join_on_meeting_end_calls = []

        def mock_execute_script(script, *args):
            if "getDidMeetingEndButShouldRetryJoin" in script:
                did_meeting_end_but_should_retry_queries.append(script)
                if did_meeting_end_but_should_retry_values:
                    return did_meeting_end_but_should_retry_values.pop(0)
                return False
            if "disableRetryJoinOnMeetingEnd" in script:
                disable_retry_join_on_meeting_end_calls.append(script)
                return None
            return "test_result"

        mock_driver.execute_script.side_effect = mock_execute_script

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # The first two WebDriverWait.until calls (both in the first join attempt) time out so
        # the meeting ended check runs; the next call (in the retry) finds the show more button.
        webdriverwait_until_call_count = [0]

        def create_mock_webdriverwait(*args, **kwargs):
            mock_wait = MagicMock()

            def mock_until(*args, **kwargs):
                webdriverwait_until_call_count[0] += 1
                if webdriverwait_until_call_count[0] <= 2:
                    raise TimeoutException("Mocked timeout")
                return MagicMock()

            mock_wait.until = mock_until
            return mock_wait

        with (
            patch.object(TeamsUIMethods, "attempt_to_join_meeting", autospec=True, side_effect=TeamsUIMethods.attempt_to_join_meeting) as mock_attempt_to_join,
            patch.object(TeamsUIMethods, "check_if_meeting_ended_but_we_should_retry", autospec=True, side_effect=TeamsUIMethods.check_if_meeting_ended_but_we_should_retry) as mock_check_meeting_ended,
            patch.object(TeamsUIMethods, "fill_out_name_input", return_value=None),
            patch.object(TeamsUIMethods, "wiggle_mouse", return_value=None),
            patch.object(TeamsUIMethods, "turn_off_media_inputs", return_value=None),
            patch.object(TeamsUIMethods, "locate_element", return_value=MagicMock()),
            patch.object(TeamsUIMethods, "click_element", return_value=None),
            patch("bots.teams_bot_adapter.teams_ui_methods.WebDriverWait", side_effect=create_mock_webdriverwait),
            patch.object(TeamsUIMethods, "find_element_by_selector", return_value=None),
            patch.object(TeamsUIMethods, "click_captions_button", return_value=None),
            patch.object(TeamsUIMethods, "set_layout", return_value=None),
            patch.object(TeamsUIMethods, "disable_incoming_video_in_ui", return_value=None),
            patch("bots.web_bot_adapter.web_bot_adapter.WebBotAdapter.ready_to_show_bot_image", return_value=None),
        ):
            # Create bot controller
            controller = BotController(self.bot.id)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            def simulate_join_flow():
                # Sleep to allow initialization and join attempts
                time.sleep(1)

                # Add participants to keep the bot in the meeting
                controller.adapter.participants_info["user1"] = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}

                # Let the bot run for a bit to "record"
                time.sleep(1)

                # Trigger auto-leave
                controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
                time.sleep(1)

                # Clean up connections in thread
                connection.close()

            # Run join flow simulation after a short delay
            threading.Timer(3, simulate_join_flow).start()

            # Give the bot some time to process
            bot_thread.join(timeout=20)

            time.sleep(1.25)

            # The meeting ended check ran twice during the first attempt: once before the retry was signaled, once after
            self.assertEqual(mock_check_meeting_ended.call_count, 2)
            self.assertEqual(len(did_meeting_end_but_should_retry_queries), 2)
            # Only the successful second attempt disables the retry (the first attempt exited via the retry exception)
            self.assertEqual(len(disable_retry_join_on_meeting_end_calls), 1)
            for call in mock_check_meeting_ended.call_args_list:
                self.assertEqual(call.args[1], "click_show_more_button")

            # The UiTeamsBlockingUsException caused exactly one retry, which succeeded
            self.assertEqual(mock_attempt_to_join.call_count, 2, "attempt_to_join_meeting should be called twice - once for the meeting ended failure and once for the retry")

            # Refresh the bot from the database
            self.bot.refresh_from_db()

            # Assert that the bot joined and then ended normally
            self.assertEqual(self.bot.state, BotStates.ENDED)
            self.assertTrue(self.bot.bot_events.filter(event_type=BotEventTypes.BOT_JOINED_MEETING).exists())
            self.assertFalse(self.bot.bot_events.filter(event_type=BotEventTypes.FATAL_ERROR).exists())

            # Cleanup
            controller.cleanup()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    @override_settings(ENABLE_WAITING_ROOM_STATE_FOR_WEB_BOTS=True, MONITOR_DOMAIN_ALLOWLIST_IN_CHROME=False, ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME=False)
    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_bot_put_in_waiting_room_then_admitted(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Test that a bot which lands in the Teams lobby records a BOT_PUT_IN_WAITING_ROOM event
        and then joins normally once it is admitted.

        The real click_show_more_button loop and check_if_in_waiting_room run unmocked — only
        WebDriverWait, find_element_by_selector and the value returned by
        callManager.getCallState are controlled.

        Flow:
        1. WebDriverWait times out in click_show_more_button while the bot is in the lobby
        2. getCallState returns InLobby (10) -> BOT_PUT_IN_WAITING_ROOM is sent exactly once
        3. Subsequent timeouts do not resend the waiting room message
        4. The bot is admitted: WebDriverWait finds the show more button and the join succeeds
        5. The bot transitions WAITING_ROOM -> JOINED and later ends normally
        """
        self.bot.settings = {"recording_settings": {"format": "none"}}
        self.bot.save()

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        teams_in_lobby_call_state = 10
        get_call_state_queries = []

        def mock_execute_script(script, *args):
            if "getCallState" in script:
                get_call_state_queries.append(script)
                return teams_in_lobby_call_state
            if "getDidMeetingEndButShouldRetryJoin" in script:
                return False
            if "disableRetryJoinOnMeetingEnd" in script:
                return None
            return "test_result"

        mock_driver.execute_script.side_effect = mock_execute_script

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # The first three WebDriverWait.until calls time out while the bot sits in the lobby;
        # the next call finds the show more button, meaning the bot was admitted.
        webdriverwait_until_call_count = [0]

        def create_mock_webdriverwait(*args, **kwargs):
            mock_wait = MagicMock()

            def mock_until(*args, **kwargs):
                webdriverwait_until_call_count[0] += 1
                if webdriverwait_until_call_count[0] <= 3:
                    raise TimeoutException("Mocked timeout")
                return MagicMock()

            mock_wait.until = mock_until
            return mock_wait

        with (
            patch.object(TeamsUIMethods, "attempt_to_join_meeting", autospec=True, side_effect=TeamsUIMethods.attempt_to_join_meeting) as mock_attempt_to_join,
            patch.object(WebBotAdapter, "send_bot_put_in_waiting_room_message", autospec=True, side_effect=WebBotAdapter.send_bot_put_in_waiting_room_message) as mock_send_waiting_room_message,
            patch.object(TeamsUIMethods, "fill_out_name_input", return_value=None),
            patch.object(TeamsUIMethods, "wiggle_mouse", return_value=None),
            patch.object(TeamsUIMethods, "turn_off_media_inputs", return_value=None),
            patch.object(TeamsUIMethods, "locate_element", return_value=MagicMock()),
            patch.object(TeamsUIMethods, "click_element", return_value=None),
            patch("bots.teams_bot_adapter.teams_ui_methods.WebDriverWait", side_effect=create_mock_webdriverwait),
            patch.object(TeamsUIMethods, "find_element_by_selector", return_value=None),
            patch.object(TeamsUIMethods, "click_captions_button", return_value=None),
            patch.object(TeamsUIMethods, "set_layout", return_value=None),
            patch.object(TeamsUIMethods, "disable_incoming_video_in_ui", return_value=None),
            patch("bots.web_bot_adapter.web_bot_adapter.WebBotAdapter.ready_to_show_bot_image", return_value=None),
        ):
            # Create bot controller
            controller = BotController(self.bot.id)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            def simulate_join_flow():
                # Sleep to allow initialization and join attempts
                time.sleep(1)

                # Add participants to keep the bot in the meeting
                controller.adapter.participants_info["user1"] = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}

                # Let the bot run for a bit to "record"
                time.sleep(1)

                # Trigger auto-leave
                controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
                time.sleep(1)

                # Clean up connections in thread
                connection.close()

            # Run join flow simulation after a short delay
            threading.Timer(3, simulate_join_flow).start()

            # Give the bot some time to process
            bot_thread.join(timeout=20)

            time.sleep(1.25)

            # The call state is only queried until the waiting room message has been sent
            self.assertEqual(len(get_call_state_queries), 1)
            self.assertEqual(mock_send_waiting_room_message.call_count, 1)
            self.assertTrue(controller.adapter.sent_bot_put_in_waiting_room_message)

            # Being admitted from the waiting room does not require a retry
            self.assertEqual(mock_attempt_to_join.call_count, 1)

            # Refresh the bot from the database
            self.bot.refresh_from_db()

            # The bot entered the waiting room, was admitted, and then ended normally
            self.assertEqual(self.bot.state, BotStates.ENDED)
            event_types = list(self.bot.bot_events.order_by("created_at").values_list("event_type", flat=True))
            self.assertEqual(event_types[:3], [BotEventTypes.JOIN_REQUESTED, BotEventTypes.BOT_PUT_IN_WAITING_ROOM, BotEventTypes.BOT_JOINED_MEETING])
            self.assertEqual(event_types.count(BotEventTypes.BOT_PUT_IN_WAITING_ROOM), 1)
            self.assertFalse(self.bot.bot_events.filter(event_type=BotEventTypes.FATAL_ERROR).exists())
            self.assertFalse(self.bot.bot_events.filter(event_type=BotEventTypes.COULD_NOT_JOIN).exists())

            waiting_room_event = self.bot.bot_events.get(event_type=BotEventTypes.BOT_PUT_IN_WAITING_ROOM)
            self.assertEqual(waiting_room_event.old_state, BotStates.JOINING)
            self.assertEqual(waiting_room_event.new_state, BotStates.WAITING_ROOM)

            joined_event = self.bot.bot_events.get(event_type=BotEventTypes.BOT_JOINED_MEETING)
            self.assertEqual(joined_event.old_state, BotStates.WAITING_ROOM)

            # Cleanup
            controller.cleanup()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    @override_settings(ENABLE_WAITING_ROOM_STATE_FOR_WEB_BOTS=True, MONITOR_DOMAIN_ALLOWLIST_IN_CHROME=False, ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME=False)
    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_waiting_room_timeout_with_participants_leaked_to_lobby_is_treated_as_normal_timeout(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Test that when the Teams client leaks meeting participants to a bot that is still in the lobby,
        exceeding the waiting room timeout by more than three minutes is treated as a normal waiting room
        timeout instead of a failed transition out of the waiting room.

        The real click_show_more_button loop, check_if_in_waiting_room and check_if_waiting_room_timeout_exceeded
        run unmocked — only WebDriverWait, find_element_by_selector, the value returned by callManager.getCallState
        and the time the waiting room timeout started are controlled.

        Flow:
        1. WebDriverWait always times out in click_show_more_button because the bot is never admitted
        2. getCallState returns InLobby (10) -> BOT_PUT_IN_WAITING_ROOM is sent
        3. The Teams client reports another participant while the bot is still in the lobby
        4. The waiting room timeout was exceeded by more than three minutes, but the call state is still InLobby
           -> UiCouldNotJoinMeetingWaitingRoomTimeoutException instead of UiWaitingRoomTransitionFailedException
        5. The bot gives up without retrying and records COULD_NOT_JOIN with the waiting room timeout subtype
        """
        self.bot.settings = {"recording_settings": {"format": "none"}}
        self.bot.save()

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        teams_in_lobby_call_state = 10
        get_call_state_queries = []

        def mock_execute_script(script, *args):
            if "getCallState" in script:
                get_call_state_queries.append(script)
                return teams_in_lobby_call_state
            if "getDidMeetingEndButShouldRetryJoin" in script:
                return False
            if "disableRetryJoinOnMeetingEnd" in script:
                return None
            return "test_result"

        mock_driver.execute_script.side_effect = mock_execute_script

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # The bot is never admitted, so the show more button never appears
        def create_mock_webdriverwait(*args, **kwargs):
            mock_wait = MagicMock()
            mock_wait.until.side_effect = TimeoutException("Mocked timeout")
            return mock_wait

        # Simulate the Teams client leaking participants to the lobby, and the waiting room timeout
        # having started long enough ago that it was exceeded by more than three minutes
        real_check_if_waiting_room_timeout_exceeded = TeamsUIMethods.check_if_waiting_room_timeout_exceeded

        def check_if_waiting_room_timeout_exceeded_with_leaked_participants(ui_methods, waiting_room_timeout_started_at, step):
            ui_methods.participants_info["bot"] = {"deviceId": "bot", "fullName": "Test Teams Bot", "active": True, "isCurrentUser": True}
            ui_methods.participants_info["user1"] = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}
            seconds_past_timeout_and_grace_period = ui_methods.automatic_leave_configuration.waiting_room_timeout_seconds + 180 + 1
            return real_check_if_waiting_room_timeout_exceeded(ui_methods, waiting_room_timeout_started_at - seconds_past_timeout_and_grace_period, step)

        with (
            patch.object(TeamsUIMethods, "attempt_to_join_meeting", autospec=True, side_effect=TeamsUIMethods.attempt_to_join_meeting) as mock_attempt_to_join,
            patch.object(TeamsUIMethods, "check_if_waiting_room_timeout_exceeded", autospec=True, side_effect=check_if_waiting_room_timeout_exceeded_with_leaked_participants) as mock_check_waiting_room_timeout,
            patch.object(TeamsUIMethods, "fill_out_name_input", return_value=None),
            patch.object(TeamsUIMethods, "wiggle_mouse", return_value=None),
            patch.object(TeamsUIMethods, "turn_off_media_inputs", return_value=None),
            patch.object(TeamsUIMethods, "locate_element", return_value=MagicMock()),
            patch.object(TeamsUIMethods, "click_element", return_value=None),
            patch("bots.teams_bot_adapter.teams_ui_methods.WebDriverWait", side_effect=create_mock_webdriverwait),
            patch.object(TeamsUIMethods, "find_element_by_selector", return_value=None),
            patch("bots.web_bot_adapter.web_bot_adapter.WebBotAdapter.ready_to_show_bot_image", return_value=None),
            self.assertLogs("bots.teams_bot_adapter.teams_ui_methods", level="WARNING") as teams_ui_logs,
        ):
            # Create bot controller
            controller = BotController(self.bot.id)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Give the bot some time to process
            bot_thread.join(timeout=10)

            # The lobby call state was checked when deciding how to handle the leaked participants
            self.assertGreaterEqual(len(get_call_state_queries), 2)
            self.assertEqual(mock_check_waiting_room_timeout.call_count, 1)
            self.assertTrue(
                any("Assuming the Teams client is leaking participants while in the lobby" in line for line in teams_ui_logs.output),
                "The leaked participants should be attributed to the Teams client while the call state shows we are in the lobby",
            )
            self.assertFalse(
                any("This is unexpected, throwing exception" in line for line in teams_ui_logs.output),
                "A failed waiting room transition should not be reported while the call state shows we are in the lobby",
            )

            # A waiting room timeout gives up on joining instead of retrying
            self.assertEqual(mock_attempt_to_join.call_count, 1)

            # Refresh the bot from the database
            self.bot.refresh_from_db()

            # The bot entered the waiting room, was never admitted, and could not join due to the waiting room timeout
            self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
            self.assertTrue(self.bot.bot_events.filter(event_type=BotEventTypes.BOT_PUT_IN_WAITING_ROOM).exists())
            self.assertFalse(self.bot.bot_events.filter(event_type=BotEventTypes.BOT_JOINED_MEETING).exists())

            could_not_join_event = self.bot.bot_events.get(event_type=BotEventTypes.COULD_NOT_JOIN)
            self.assertEqual(could_not_join_event.event_sub_type, BotEventSubTypes.COULD_NOT_JOIN_MEETING_WAITING_ROOM_TIMEOUT_EXCEEDED)
            self.assertEqual(could_not_join_event.old_state, BotStates.WAITING_ROOM)

            # Cleanup
            controller.cleanup()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    def test_get_teams_signed_in_bot_uses_named_login_group(self):
        first_group = BotLoginGroup.objects.create(project=self.project, platform=BotLoginPlatform.TEAMS, name="Primary Group")
        first_group_login = BotLogin.objects.create(group=first_group, email="primary@example.com")
        first_group_login.set_credentials({"password": "primary-password"})

        named_group = BotLoginGroup.objects.create(project=self.project, platform=BotLoginPlatform.TEAMS, name="Named Group")
        named_group_login = BotLogin.objects.create(group=named_group, email="named@example.com")
        named_group_login.set_credentials({"password": "named-group-password"})

        self.bot.settings = {
            "teams_settings": {
                "use_login": True,
                "login_mode": "always",
                "login_group_name": "Named Group",
            },
            "recording_settings": {"format": "none"},
        }
        self.bot.save()

        controller = BotController(self.bot.id)
        controller.per_participant_non_streaming_audio_input_manager = MagicMock()
        controller.closed_caption_manager = MagicMock()
        controller.screen_and_audio_recorder = None
        controller.room_sync_client = None
        adapter = controller.get_teams_bot_adapter()

        self.assertTrue(adapter.teams_bot_login_is_available)
        self.assertTrue(adapter.teams_bot_login_should_be_used)
        self.assertEqual(
            adapter.fetch_teams_bot_login_credentials_callback(),
            {"username": "named@example.com", "password": "named-group-password"},
        )

    def test_url_violates_domain_allow_list(self):
        controller = BotController(self.bot.id)
        controller.per_participant_non_streaming_audio_input_manager = MagicMock()
        controller.closed_caption_manager = MagicMock()
        controller.screen_and_audio_recorder = None
        controller.room_sync_client = None
        adapter = controller.get_teams_bot_adapter()

        # Allowed domains and their subdomains pass, look-alike domains do not
        self.assertFalse(adapter.url_violates_domain_allow_list("https://teams.microsoft.com/meet/123"))
        self.assertFalse(adapter.url_violates_domain_allow_list("https://sub.teams.microsoft.com/meet/123"))
        self.assertFalse(adapter.url_violates_domain_allow_list("http://WWW.Office.com/mail"))
        self.assertTrue(adapter.url_violates_domain_allow_list("https://badmicrosoft.com/some-path"))
        self.assertTrue(adapter.url_violates_domain_allow_list("https://teams.microsoft.com.evil.com/some-path"))

        # A fully qualified hostname's trailing dot is normalized away
        self.assertFalse(adapter.url_violates_domain_allow_list("https://teams.microsoft.com./meet/123"))

        # Non http(s) URLs are not subject to the allow list
        self.assertFalse(adapter.url_violates_domain_allow_list("about:blank"))
        self.assertFalse(adapter.url_violates_domain_allow_list("chrome-error://chromewebdata/"))
        self.assertFalse(adapter.url_violates_domain_allow_list(""))

        # A leading dot disables subdomain matching, mirroring Chrome's filter format
        with patch.object(adapter, "subclass_specific_domain_allowlist", return_value=[".teams.microsoft.com"]):
            self.assertFalse(adapter.url_violates_domain_allow_list("https://teams.microsoft.com/meet/123"))
            self.assertTrue(adapter.url_violates_domain_allow_list("https://sub.teams.microsoft.com/meet/123"))

        # "*" allows everything
        with patch.object(adapter, "subclass_specific_domain_allowlist", return_value=["*"]):
            self.assertFalse(adapter.url_violates_domain_allow_list("https://badmicrosoft.com/some-path"))

        # A port in the URL does not interfere with matching
        with patch.object(adapter, "subclass_specific_domain_allowlist", return_value=["127.0.0.1"]):
            self.assertFalse(adapter.url_violates_domain_allow_list("http://127.0.0.1:46812/some-path"))

        # An empty allow list produces no violations
        with patch.object(adapter, "subclass_specific_domain_allowlist", return_value=[]):
            self.assertFalse(adapter.url_violates_domain_allow_list("https://badmicrosoft.com/some-path"))

    @patch("bots.bot_controller.bot_controller.BotController.save_debug_recording", return_value=None)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_disable_light_experience_redirect_triggers_join_retry(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockSaveDebugRecording,
    ):
        """Test that a 'lightExperience=false' redirect during the first join attempt
        causes the bot to quit the driver, retry, and successfully join on the second attempt.

        This exercises the real retry logic in repeatedly_attempt_to_join_meeting(),
        attempt_to_join_meeting(), and the real monitor_for_disable_light_experience_redirect()
        background thread by mocking at a low level (the individual UI navigation steps).

        Because the real attempt_to_join_meeting() runs twice, this also exercises the real
        get_teams_bot_identification_token() / meeting_url_with_identification_token() logic:
        a Teams bot identification token is minted from the project credentials and attached
        to the meeting URL as a fragment before each join attempt.

        Flow:
        1. First join attempt: a fresh identification token is minted and attached to the
           meeting URL that is passed to driver.get(), and driver.current_url contains
           'lightExperience=false'
        2. The real monitor_for_disable_light_experience_redirect thread detects it,
           sets had_disable_light_experience_redirect=True, and quits the driver
        3. fill_out_name_input observes the quit (redirect flag) and raises a retryable exception
           (simulating the join failing because the driver was quit)
        4. Exception caught in repeatedly_attempt_to_join_meeting -> retry
        5. wait_for_page_url_to_stabilize runs on the retry because the redirect flag is set
        6. Second join attempt mints a second identification token, then runs the real
           fill_out_name_input (against a stubbed name input element) and succeeds, and the
           bot records until auto-leave
        """
        # Use a "none" recording format to keep the test lightweight. The bot name contains
        # "Notetaker" so the real fill_out_name_input has a keyword to homoglyphize.
        self.bot.name = "Test Notetaker Bot"
        self.bot.settings = {"recording_settings": {"format": "none"}}
        self.bot.save()

        # Teams bot identification credentials, so the real get_teams_bot_identification_token()
        # mints a token instead of returning None
        teams_bot_identification_credentials = Credentials.objects.create(
            project=self.project,
            credential_type=Credentials.CredentialTypes.TEAMS_BOT_IDENTIFICATION_CREDENTIALS,
        )
        teams_bot_identification_credentials.set_credentials(
            {
                "tenant_id": "test-tenant-id",
                "client_id": "test-client-id",
                "client_secret": "test-client-secret",
            }
        )

        # Record the token requests the adapter makes and hand back a distinct token each
        # time, so we can verify a fresh token is minted per join attempt.
        identification_token_requests = []

        def mock_identification_token_post(*args, **kwargs):
            url = args[0] if args else kwargs.get("url")
            mock_response = MagicMock()
            hostname = urlparse(url).hostname.lower() if url and urlparse(url).hostname else None
            if hostname and (hostname == "login.microsoftonline.com" or hostname.endswith(".login.microsoftonline.com")):
                identification_token_requests.append({"url": url, "data": kwargs.get("data")})
                mock_response.json.return_value = {"access_token": f"test-identification-token-{len(identification_token_requests)}"}
            return mock_response

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver. The URL contains lightExperience=false so the real
        # monitor thread detects the redirect on the first join attempt.
        mock_driver = create_mock_teams_driver()
        mock_driver.current_url = "https://teams.microsoft.com/meet/123123213?p=123123213&lightExperience=false"
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Track calls to fill_out_name_input to control which join attempt we're on
        fill_out_name_input_call_count = [0]

        # The real fill_out_name_input runs on the successful retry so we can inspect the
        # name it types into this stubbed name input element.
        real_fill_out_name_input = TeamsUIMethods.fill_out_name_input
        mock_name_input = MagicMock()

        def mock_fill_out_name_input(*args, **kwargs):
            """Fail the first join attempt once the redirect is detected, succeed thereafter.

            On the first attempt, we wait for the real monitor thread to detect the
            lightExperience=false redirect (which sets had_disable_light_experience_redirect
            and quits the driver), then raise a retryable exception to simulate the join
            failing because the driver was quit out from under us.
            """
            fill_out_name_input_call_count[0] += 1

            if fill_out_name_input_call_count[0] <= 1:
                # Wait for the monitor thread to detect the redirect and quit the driver
                deadline = time.time() + 5
                while time.time() < deadline and not controller.adapter.had_disable_light_experience_redirect:
                    time.sleep(0.05)
                raise UiWaitingRoomTransitionFailedException("Driver was quit due to light experience redirect", "fill_out_name_input")

            # Second attempt: the driver has been reinitialized, so run the real
            # implementation with the name input lookup stubbed out
            with patch("bots.teams_bot_adapter.teams_ui_methods.WebDriverWait") as mock_name_input_wait:
                mock_name_input_wait.return_value.until.return_value = mock_name_input
                return real_fill_out_name_input(controller.adapter)

        # Spy on wait_for_page_url_to_stabilize so we can verify it runs on the retry
        # (and to avoid its real multi-second stabilization polling loop).
        with (
            patch.object(TeamsUIMethods, "fill_out_name_input", side_effect=mock_fill_out_name_input),
            patch.object(TeamsUIMethods, "wait_for_page_url_to_stabilize", return_value=None) as mock_wait_for_page_url_to_stabilize,
            patch.object(TeamsUIMethods, "turn_off_media_inputs", return_value=None),
            patch.object(TeamsUIMethods, "locate_element", return_value=MagicMock()),
            patch.object(TeamsUIMethods, "click_element", return_value=None),
            patch.object(TeamsUIMethods, "click_show_more_button", return_value=None),
            patch.object(TeamsUIMethods, "click_captions_button", return_value=None),
            patch.object(TeamsUIMethods, "set_layout", return_value=None),
            patch.object(TeamsUIMethods, "disable_incoming_video_in_ui", return_value=None),
            patch("bots.web_bot_adapter.web_bot_adapter.WebBotAdapter.ready_to_show_bot_image", return_value=None),
            patch("bots.teams_bot_adapter.teams_bot_adapter.requests.post", side_effect=mock_identification_token_post),
        ):
            # Create bot controller
            controller = BotController(self.bot.id)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            def simulate_join_flow():
                # Sleep to allow initialization and join attempts
                time.sleep(1)

                # Add participants to keep the bot in the meeting
                controller.adapter.participants_info["user1"] = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}

                # Let the bot run for a bit to "record"
                time.sleep(1)

                # Trigger auto-leave
                controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
                time.sleep(1)

                # Clean up connections in thread
                connection.close()

            # Run join flow simulation after a short delay
            threading.Timer(2, simulate_join_flow).start()

            # Give the bot some time to process
            bot_thread.join(timeout=20)

            time.sleep(1.25)

            # Refresh the bot from the database
            self.bot.refresh_from_db()

            # Assert that the bot is in the ENDED state
            self.assertEqual(self.bot.state, BotStates.ENDED)

            # Verify the identification credentials were read from the project and passed to the adapter
            self.assertEqual(
                controller.adapter.teams_bot_identification_credentials,
                {"tenant_id": "test-tenant-id", "client_id": "test-client-id", "client_secret": "test-client-secret"},
            )

            # Verify a token was minted once per join attempt, since a token is only valid for
            # about an hour and must be fetched right before the bot joins
            self.assertEqual(len(identification_token_requests), 2, "Expected an identification token to be minted once per join attempt")
            for identification_token_request in identification_token_requests:
                self.assertEqual(identification_token_request["url"], "https://login.microsoftonline.com/test-tenant-id/oauth2/v2.0/token")
                self.assertEqual(
                    identification_token_request["data"],
                    {
                        "client_id": "test-client-id",
                        "client_secret": "test-client-secret",
                        "scope": "https://ic3.teams.office.com/.default",
                        "grant_type": "client_credentials",
                    },
                )

            # Verify each join attempt navigated to the meeting URL with its own token attached
            navigated_urls = [call.args[0] for call in mock_driver.get.call_args_list]
            self.assertEqual(
                navigated_urls,
                [
                    f"{self.bot.meeting_url}#token=test-identification-token-1",
                    f"{self.bot.meeting_url}#token=test-identification-token-2",
                ],
            )

            # Verify that the redirect was detected and recorded by the monitor thread
            self.assertTrue(controller.adapter.had_disable_light_experience_redirect, "Expected had_disable_light_experience_redirect to be True after the redirect was detected")

            # Verify the monitor quit the driver to trigger the retry
            self.assertTrue(mock_driver.quit.called, "Expected the driver to be quit after the light experience redirect was detected")

            # Verify fill_out_name_input was called twice - once for the failed first
            # attempt and once for the successful retry
            self.assertEqual(fill_out_name_input_call_count[0], 2, "Expected fill_out_name_input to be called twice - once for the initial failure and once for the retry")

            # Verify wait_for_page_url_to_stabilize ran on the retry (once per join attempt)
            self.assertEqual(mock_wait_for_page_url_to_stabilize.call_count, 2, "Expected wait_for_page_url_to_stabilize to be called once per join attempt")

            # Verify the name typed into the prejoin name input had the "notetaker" keyword
            # homoglyphized, with the rest of the display name left alone
            mock_name_input.send_keys.assert_called_once_with("Test \ua4e0\u043et\u0435t\u0430k\u0435r Bot")
            typed_name = mock_name_input.send_keys.call_args[0][0]
            self.assertNotEqual(typed_name, self.bot.name, "Expected the typed display name to differ from the raw bot name")
            self.assertNotIn("notetaker", typed_name.lower(), "Expected the typed display name to no longer match a 'notetaker' keyword search")

            # Verify that the recording was finished
            self.recording.refresh_from_db()
            self.assertEqual(self.recording.state, RecordingStates.COMPLETE)

            # Cleanup
            controller.cleanup()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.web_bot_adapter.web_bot_adapter.settings.MONITOR_DOMAIN_ALLOWLIST_IN_CHROME", True)
    @patch("bots.teams_bot_adapter.teams_bot_adapter.settings.MONITOR_DOMAIN_ALLOWLIST_IN_CHROME", True)
    @patch("bots.web_bot_adapter.web_bot_adapter.settings.ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME", True)
    @patch("bots.teams_bot_adapter.teams_bot_adapter.settings.ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME", True)
    @patch("bots.web_bot_adapter.web_bot_adapter.connect")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_domain_allow_list_violation_raises_error(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockBiDiConnect,
    ):
        """Test that navigating to a URL not in the allow list raises an exception.

        Chrome's URLBlocklist policy blocks every URL that isn't in URLAllowlist and
        replaces the page with an interstitial that says the organization doesn't allow
        viewing the site. check_domain_allow_list_violation() detects that interstitial
        on the top level page and raises an exception.

        Also verifies that the Chrome policy file would be written with the correct
        URLBlocklist/URLAllowlist configuration for Teams.
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        mock_driver.capabilities = {"webSocketUrl": "ws://localhost:9222/session/test-session"}
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Stub the BiDi websocket the domain allow list listener connects to, so it
        # sees a successful session.subscribe response and then an empty message stream
        mock_bidi_socket = MagicMock()
        mock_bidi_socket.recv.return_value = json.dumps({"id": 1, "type": "success", "result": {}})
        MockBiDiConnect.return_value = mock_bidi_socket

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to stay in the joining phase until allowed to finish
        allow_join = threading.Event()
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.side_effect = lambda *args, **kwargs: allow_join.wait(timeout=30)

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the adapter to be created and start joining
            time.sleep(3)
            self.assertIsNone(controller.adapter.joined_at)

            # Verify the listener subscribed over the driver's BiDi websocket
            self.assertEqual(MockBiDiConnect.call_args[0][0], mock_driver.capabilities["webSocketUrl"])
            subscribe_message = json.loads(mock_bidi_socket.send.call_args[0][0])
            self.assertEqual(subscribe_message["method"], "session.subscribe")

            # --- Verify the Chrome policy file would be written correctly ---
            # Mock os.path.islink to return True so policy file writing code runs
            # and mock open() to capture what would be written without touching filesystem
            m = mock_open()
            with patch("bots.web_bot_adapter.web_bot_adapter.os.path.islink", return_value=True):
                with patch("bots.web_bot_adapter.web_bot_adapter.open", m, create=True):
                    controller.adapter.write_chrome_policies_file()

            # Verify open was called with the correct path
            m.assert_called_once_with("/tmp/attendee-chrome-policies.json", "w")

            # Get the data that would have been written via json.dump
            # json.dump calls write() on the file handle, so we get what was written
            write_calls = m().write.call_args_list
            written_data = "".join(call[0][0] for call in write_calls)
            policy = json.loads(written_data)

            # Verify every URL is blocked by default
            self.assertEqual(policy.get("URLBlocklist"), ["*"], "URLBlocklist should block all URLs by default")

            # Verify the URL allow list contains the expected domains
            url_allowlist = policy.get("URLAllowlist", [])
            for allowed_domain in [
                "teams.microsoft.com",
                "teams.live.com",
                "login.live.com",
                "teams.microsoft.us",
                "m365.cloud.microsoft",
                "static.microsoft",
                "login.microsoftonline.com",
                "www.office.com",
            ]:
                self.assertIn(allowed_domain, url_allowlist, f"{allowed_domain} should be allowed")

            # --- Now test the domain allow list violation detection ---

            # Sanity check the allow list matching that backs the history and iframe checks:
            # allowed domains and their subdomains pass, look-alike domains do not
            blocked_url = "https://badmicrosoft.com/some-path"
            self.assertFalse(controller.adapter.url_violates_domain_allow_list("https://teams.microsoft.com/meet/123"))
            self.assertFalse(controller.adapter.url_violates_domain_allow_list("https://www.office.com/mail"))
            self.assertTrue(controller.adapter.url_violates_domain_allow_list(blocked_url))

            # Simulate Chrome replacing the top level page with the URLBlocklist
            # interstitial, whose message is exposed via window.loadTimeDataRaw
            mock_driver.current_url = blocked_url

            def execute_cdp_cmd_side_effect(cmd, params):
                if cmd == "Runtime.evaluate":
                    return {"result": {"value": "Your organization doesn\u2019t allow you to view this site"}}
                if cmd == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"url": blocked_url}, "childFrames": []}}
                return {}

            mock_driver.execute_cdp_cmd.side_effect = execute_cdp_cmd_side_effect

            # Reset the last check time so the check runs immediately
            controller.adapter.last_domain_allow_list_violation_check_time = 0

            # While the bot is still joining, check_domain_allow_list_violation raises an exception
            with self.assertRaises(Exception) as context:
                controller.adapter.check_domain_allow_list_violation()

            # Verify the exception message contains the blocked domain
            self.assertIn("Domain allow list violation detected", str(context.exception))
            self.assertIn("badmicrosoft.com", str(context.exception))

            # Stop simulating the interstitial so cleanup isn't affected by it
            mock_driver.execute_cdp_cmd.side_effect = None
            mock_driver.execute_cdp_cmd.return_value = {}

            # Cleanup
            controller.cleanup()
            allow_join.set()
            bot_thread.join(timeout=5)

            # Close the database connection since we're in a thread
            connection.close()

    @patch.dict("os.environ", {"MONITOR_DOMAIN_ALLOWLIST_IN_CHROME": "true", "ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME": "false"})
    @patch("bots.web_bot_adapter.web_bot_adapter.settings.MONITOR_DOMAIN_ALLOWLIST_IN_CHROME", True)
    @patch("bots.web_bot_adapter.web_bot_adapter.settings.ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME", False)
    @patch("bots.teams_bot_adapter.teams_bot_adapter.settings.ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME", False)
    @patch("bots.web_bot_adapter.web_bot_adapter.connect")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_domain_allow_list_violation_only_monitored_when_enforcement_is_off(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockBiDiConnect,
    ):
        """Test that with monitoring on but enforcement off, allow list violations are
        observed and recorded but never block the bot.

        In monitor-only mode Chrome gets no URLBlocklist/URLAllowlist policy, so nothing is
        actually blocked, but the BiDi listener still runs and records which domains were
        navigated to and which of them were outside the allow list. Even when the top level
        page looks like the blocked-site interstitial, check_domain_allow_list_violation()
        must not raise.
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        mock_driver.capabilities = {"webSocketUrl": "ws://localhost:9222/session/test-session"}
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        blocked_url = "https://badmicrosoft.com/some-path"
        allowed_url = "https://teams.microsoft.com/meet/123"

        # Stub the BiDi websocket so the listener sees a successful session.subscribe
        # response and then a navigation to an allowed domain followed by a failed
        # navigation to a domain outside the allow list
        mock_bidi_socket = MagicMock()
        mock_bidi_socket.recv.return_value = json.dumps({"id": 1, "type": "success", "result": {}})
        mock_bidi_socket.__iter__.return_value = iter(
            [
                json.dumps({"method": "browsingContext.navigationStarted", "params": {"url": allowed_url}}),
                json.dumps({"method": "browsingContext.navigationFailed", "params": {"url": blocked_url}}),
            ]
        )
        MockBiDiConnect.return_value = mock_bidi_socket

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join and adapter to be created
            time.sleep(3)

            # Verify Chrome was launched with the BiDi websocket capability the listener needs
            chrome_options = MockChromeDriver.call_args.kwargs["options"]
            self.assertTrue(chrome_options.to_capabilities().get("webSocketUrl"), "webSocketUrl capability should be requested when monitoring is enabled")

            # Verify the listener subscribed over the driver's BiDi websocket
            self.assertEqual(MockBiDiConnect.call_args[0][0], mock_driver.capabilities["webSocketUrl"])
            subscribe_message = json.loads(mock_bidi_socket.send.call_args[0][0])
            self.assertEqual(subscribe_message["method"], "session.subscribe")

            # --- Verify Chrome is not given a blocking policy when enforcement is off ---
            m = mock_open()
            with patch("bots.web_bot_adapter.web_bot_adapter.os.path.islink", return_value=True):
                with patch("builtins.open", m):
                    controller.adapter.write_chrome_policies_file()

            m.assert_called_once_with("/tmp/attendee-chrome-policies.json", "w")
            write_calls = m().write.call_args_list
            written_data = "".join(call[0][0] for call in write_calls)
            policy = json.loads(written_data)

            self.assertEqual(policy, {}, "No Chrome policies should be written when enforcement is off")
            self.assertNotIn("URLBlocklist", policy, "URLs should not be blocked when enforcement is off")
            self.assertNotIn("URLAllowlist", policy, "No URL allow list should be applied when enforcement is off")

            # --- Verify the listener still recorded what it saw ---
            self.assertEqual(
                controller.adapter.domains_seen_by_domain_allow_list_listener,
                {"teams.microsoft.com", "badmicrosoft.com"},
                "Every navigated domain should be recorded while monitoring",
            )
            self.assertEqual(
                controller.adapter.domains_seen_by_domain_allow_list_listener_where_navigation_failed,
                {"badmicrosoft.com"},
                "Only the failed navigation's domain should be recorded as failed",
            )
            self.assertEqual(
                controller.adapter.domains_seen_by_domain_allow_list_listener_where_domain_was_not_in_allow_list,
                {"badmicrosoft.com"},
                "Only the domain outside the allow list should be recorded as a violation",
            )

            # The allow list is still evaluated even though it isn't enforced
            self.assertFalse(controller.adapter.url_violates_domain_allow_list(allowed_url))
            self.assertTrue(controller.adapter.url_violates_domain_allow_list(blocked_url))

            # --- Verify a violation does not stop the bot ---

            # Simulate the bot having joined and being in the meeting
            controller.adapter.joined_at = time.time()

            # Simulate the top level page showing the blocked-site interstitial, which is
            # what would happen if the policy were being enforced
            mock_driver.current_url = blocked_url

            def execute_cdp_cmd_side_effect(cmd, params):
                if cmd == "Runtime.evaluate":
                    return {"result": {"value": "Your organization doesn\u2019t allow you to view this site"}}
                if cmd == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"url": blocked_url}, "childFrames": []}}
                return {}

            mock_driver.execute_cdp_cmd.side_effect = execute_cdp_cmd_side_effect

            # Reset the last check time so the check runs immediately
            controller.adapter.last_domain_allow_list_violation_check_time = 0

            # The check should be a no-op rather than raising
            self.assertIsNone(controller.adapter.check_domain_allow_list_violation())

            # Let the main loop tick with the interstitial in place to confirm the bot
            # keeps running instead of failing
            time.sleep(1)
            self.bot.refresh_from_db()
            self.assertNotEqual(self.bot.state, BotStates.FATAL_ERROR, "The bot should not fail when a violation is only monitored")

            # Stop simulating the interstitial so cleanup isn't affected by it
            mock_driver.execute_cdp_cmd.side_effect = None
            mock_driver.execute_cdp_cmd.return_value = {}

            # Clean up: simulate meeting ending to trigger cleanup
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(1)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.bot_controller.bot_controller.settings.BOT_RECORDING_VIDEO_DEGRADE_THRESHOLD_BYTES", 100)
    @patch("bots.bot_controller.screen_and_audio_recorder.subprocess.Popen")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_recording_video_degraded_when_file_size_exceeds_threshold(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockRecorderPopen,
    ):
        """Test that the main loop degrades the video recording once the recording file
        size exceeds BOT_RECORDING_VIDEO_DEGRADE_THRESHOLD_BYTES.

        This exercises the real degrade_recording_if_file_size_exceeded() logic that is
        invoked from on_main_loop_timeout(). subprocess.Popen inside the recorder is mocked
        so no real ffmpeg/xterm processes are spawned, and the recording file is written
        directly so we control its size.

        Flow:
        1. Bot joins meeting and a ScreenAndAudioRecorder is created.
        2. A recording file larger than the (patched, small) threshold is written to disk.
        3. The file-size check throttle is reset so the check runs on the next main loop tick.
        4. The main loop detects the oversized file and degrades the recording, covering the
           screen with a black xterm and setting video_degraded=True (permanently).
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # subprocess.Popen inside the recorder is mocked so ffmpeg (start_recording) and the
        # degradation xterm are never actually spawned.
        MockRecorderPopen.return_value = MagicMock()

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join and the screen/audio recorder to be created
            time.sleep(3)

            recorder = controller.screen_and_audio_recorder
            self.assertIsNotNone(recorder, "A screen and audio recorder should be created for an audio+video recording")

            # The recording should not be degraded yet
            self.assertFalse(recorder.video_degraded, "Recording should not be degraded before the file exceeds the threshold")

            # Write a recording file larger than the patched threshold (100 bytes)
            with open(recorder.file_location, "wb") as recording_file:
                recording_file.write(b"\x00" * 1000)

            # Reset the check throttle so the size check runs on the next main loop tick
            # (degrade_recording_if_file_size_exceeded only checks once every 60 seconds)
            recorder.last_recording_file_size_check_time = time.time() - 61

            # Give the main loop (runs every 100ms) time to detect the oversized file
            time.sleep(1)

            # Verify the recording was degraded
            self.assertTrue(recorder.video_degraded, "Recording should be degraded after the file exceeds the threshold")
            self.assertIsNotNone(recorder.video_degradation_xterm_proc, "A black xterm process should be spawned to degrade the video")

            # Clean up: simulate meeting ending to trigger cleanup
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(1)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

    @patch.dict("os.environ", {"USE_REMOTE_STORAGE_FOR_AUDIO_CHUNKS": "true", "FALLBACK_TO_DB_STORAGE_FOR_AUDIO_CHUNKS_IF_REMOTE_STORAGE_FAILS": "true"})
    @patch("bots.bot_controller.bot_controller.settings.USE_REMOTE_STORAGE_FOR_AUDIO_CHUNKS", True)
    @patch("bots.bot_controller.bot_controller.settings.FALLBACK_TO_DB_STORAGE_FOR_AUDIO_CHUNKS_IF_REMOTE_STORAGE_FAILS", True)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_audio_chunk_remote_storage_with_fallback_to_db(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        """
        Test that audio chunks can be uploaded to remote storage, and if an upload fails,
        the system falls back to DB storage when FALLBACK_TO_DB_STORAGE_FOR_AUDIO_CHUNKS_IF_REMOTE_STORAGE_FAILS is enabled.

        Flow:
        1. Bot joins meeting with remote audio chunk storage enabled
        2. First audio chunk upload fails (simulated error)
        3. System falls back to storing audio in database
        4. Utterance is still created and processed successfully
        5. Second audio chunk upload succeeds
        6. Verify both chunks result in processed utterances
        """
        from bots.models import AudioChunk, Participant, Utterance

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Create bot controller
        controller = BotController(self.bot.id)

        # Track upload attempts
        upload_attempt_count = [0]

        def mock_upload_one(filename: str, data: bytes) -> str:
            """Mock upload that fails on first attempt, succeeds on second."""
            upload_attempt_count[0] += 1
            if upload_attempt_count[0] == 1:
                # First upload fails
                raise Exception("Simulated S3 upload failure")
            # Subsequent uploads succeed
            return filename

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join
            time.sleep(2)

            # Mock the audio chunk uploader's _upload_one method
            with patch.object(controller.audio_chunk_uploader, "_upload_one", side_effect=mock_upload_one):
                # Simulate two audio chunks being received
                test_audio_data_1 = b"\x00\x01\x02\x03" * 1000  # 4KB of test audio data
                test_audio_data_2 = b"\x04\x05\x06\x07" * 1000  # Different test audio data

                # Send first audio chunk (this will fail to upload)
                # The process_individual_audio_chunk will create the participant automatically
                controller.process_individual_audio_chunk(
                    {
                        "audio_data": test_audio_data_1,
                        "timestamp_ms": 1000,
                        "duration_ms": 500,
                        "sample_rate": 16000,
                        "participant_uuid": "test_device_123",
                        "participant_user_uuid": None,
                        "participant_full_name": "Test Participant",
                        "participant_is_the_bot": False,
                        "participant_is_host": False,
                    }
                )

                # Give time for the upload to be queued and fail
                time.sleep(0.5)

                # Process uploads to trigger the failure callback
                controller.audio_chunk_uploader.process_uploads()

                # Wait for fallback processing
                time.sleep(0.5)

                # Get the participant that was created by process_individual_audio_chunk
                participant = Participant.objects.get(bot=self.bot, uuid="test_device_123")

                # Verify first audio chunk fallback to DB
                first_audio_chunk = AudioChunk.objects.filter(participant=participant).first()
                self.assertIsNotNone(first_audio_chunk, "First audio chunk should be created")
                self.assertFalse(first_audio_chunk.is_blob_stored_remotely, "First chunk should not be stored remotely")
                self.assertIsNotNone(first_audio_chunk.blob_upload_failure_data, "First chunk should have failure data")
                self.assertEqual(first_audio_chunk.blob_upload_failure_data.get("exception_type"), "Exception")
                self.assertIn("Simulated S3 upload failure", first_audio_chunk.blob_upload_failure_data.get("error"))
                self.assertEqual(bytes(first_audio_chunk.audio_blob), test_audio_data_1, "First chunk audio should be stored in DB")

                # Verify that an utterance was created for the first chunk despite the upload failure
                first_utterance = Utterance.objects.filter(audio_chunk=first_audio_chunk).first()
                self.assertIsNotNone(first_utterance, "Utterance should be created for first chunk despite upload failure")
                self.assertEqual(first_utterance.participant, participant)

                # Send second audio chunk (this will succeed)
                controller.process_individual_audio_chunk(
                    {
                        "audio_data": test_audio_data_2,
                        "timestamp_ms": 2000,
                        "duration_ms": 500,
                        "sample_rate": 16000,
                        "participant_uuid": "test_device_123",
                        "participant_user_uuid": None,
                        "participant_full_name": "Test Participant",
                        "participant_is_the_bot": False,
                        "participant_is_host": False,
                    }
                )

                # Give time for the upload to complete
                time.sleep(0.5)

                # Process uploads to trigger the success callback
                controller.audio_chunk_uploader.process_uploads()

                # Wait for processing
                time.sleep(0.5)

                # Verify second audio chunk was uploaded successfully
                second_audio_chunk = AudioChunk.objects.filter(participant=participant).order_by("created_at").last()
                self.assertIsNotNone(second_audio_chunk, "Second audio chunk should be created")
                self.assertTrue(second_audio_chunk.is_blob_stored_remotely, "Second chunk should be stored remotely")
                self.assertIsNone(second_audio_chunk.blob_upload_failure_data, "Second chunk should not have failure data")
                self.assertTrue(second_audio_chunk.audio_blob_remote_file, "Second chunk should have remote file reference")

                # Verify that an utterance was created for the second chunk
                second_utterance = Utterance.objects.filter(audio_chunk=second_audio_chunk).first()
                self.assertIsNotNone(second_utterance, "Utterance should be created for second chunk")
                self.assertEqual(second_utterance.participant, participant)

                # Verify that both uploads were attempted
                self.assertEqual(upload_attempt_count[0], 2, "Should have attempted two uploads")

                # Verify total audio chunks and utterances
                total_chunks = AudioChunk.objects.filter(participant=participant).count()
                self.assertEqual(total_chunks, 2, "Should have exactly two audio chunks")

                total_utterances = Utterance.objects.filter(participant=participant).count()
                self.assertEqual(total_utterances, 2, "Should have exactly two utterances")

            # Clean up: simulate meeting ending to trigger cleanup
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(1)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    def test_bot_pod_logs_are_attached_to_last_bot_event(
        self,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
    ):
        """
        Test that when SAVE_BOT_LOGS_TO_DASHBOARD is enabled on a bot pod, the logs the bot
        writes while it runs are attached to its last event as a debug file.

        The rotating file handler is added to the root logger here rather than through
        settings.LOGGING, because logging config is only applied at process startup.

        Flow:
        1. The root logger writes to a temp file, like a bot pod with log saving enabled.
        2. The bot joins the meeting, then the meeting ends and cleanup runs.
        3. Cleanup flushes the log handlers and attaches the log file to the bot's last event.
        4. The attached file contains the logs the bot emitted during the run.
        """
        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        log_file_path = os.path.join(temp_dir.name, "bot_pod_logs.log")

        # Same handler a bot pod gets from settings.LOG_HANDLERS["bot_pod_log_file"]
        log_file_handler = RotatingFileHandler(log_file_path, maxBytes=settings.BOT_POD_LOG_FILE_MAX_BYTES // 2, backupCount=1)
        root_logger = logging.getLogger()
        root_logger.addHandler(log_file_handler)
        self.addCleanup(log_file_handler.close)
        self.addCleanup(root_logger.removeHandler, log_file_handler)

        # Create bot controller
        controller = BotController(self.bot.id)

        with (
            patch.object(controller.bot_launcher, "supports_saving_bot_logs_to_dashboard", True),
            patch("bots.bot_controller.bot_controller.settings.SAVE_BOT_LOGS_TO_DASHBOARD", True),
            patch("bots.bot_controller.bot_controller.settings.BOT_POD_LOG_FILE_PATH", log_file_path),
            # Keep the debug file in memory so the test doesn't upload to the real storage backend
            patch.object(BotDebugScreenshot._meta.get_field("file"), "storage", InMemoryStorage()),
            patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting", return_value=None),
        ):
            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join and log its startup messages
            time.sleep(3)

            # Simulate meeting ending to trigger cleanup, which is what saves the logs
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(1)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=10)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()

            self.assertTrue(os.path.exists(log_file_path), "The bot pod should have written its logs to the log file")

            saved_log_files = list(BotDebugScreenshot.objects.filter(bot_event__bot=self.bot, file__startswith="bot_logs_part_").order_by("created_at"))
            self.assertEqual(len(saved_log_files), 1, "The bot pod's logs should be saved as a single debug file")

            saved_log_file = saved_log_files[0]
            self.assertIn("bot_logs_part_1_", saved_log_file.file.name)

            with saved_log_file.file.open("rb") as f:
                saved_logs = f.read().decode()

            self.assertIn("take_action_based_on_bot_in_db - JOINING", saved_logs, "The saved logs should contain the messages logged while the bot was joining")
            self.assertIn("Telling adapter to leave meeting...", saved_logs, "The saved logs should contain the messages logged during cleanup")

    def test_remover_metadata_for_a_participant_in_the_meeting(self):
        """A participant the bot saw is reported with every attribute we hold for them."""
        participant = Participant.objects.create(
            bot=self.bot,
            uuid="8:orgid:00000000-0000-0000-0000-000000000001",
            full_name="Test User",
            is_host=True,
        )

        controller = BotController(self.bot.id)
        metadata = controller.get_remover_metadata({"remover": {"uuid": participant.uuid, "name": "Test User"}})

        self.assertEqual(
            metadata,
            {
                "remover_name": "Test User",
                "remover_uuid": participant.uuid,
                "remover_user_uuid": None,
                "remover_is_host": True,
            },
        )

    def test_unsupported_meeting_type_records_specific_event_subtype(self):
        """When the adapter reports a meeting type the bot cannot record, like a town hall, the bot ends with a dedicated could not join sub type."""
        controller = BotController(self.bot.id)

        # Prevent expensive cleanup behavior (uploads, process-kill watchdog, etc.)
        controller.cleanup = MagicMock()

        controller.take_action_based_on_message_from_adapter(
            {
                "message": BotAdapter.Messages.UNSUPPORTED_MEETING_TYPE,
                "meeting_type": "town_hall",
            }
        )

        self.bot.refresh_from_db()
        last_event = self.bot.bot_events.order_by("-created_at").first()
        self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
        self.assertEqual(last_event.event_type, BotEventTypes.COULD_NOT_JOIN)
        self.assertEqual(last_event.event_sub_type, BotEventSubTypes.COULD_NOT_JOIN_MEETING_UNSUPPORTED_MEETING_TYPE)
        self.assertEqual(last_event.metadata.get("meeting_type"), "town_hall")
        self.assertNotIn("join_failure_sub_code", last_event.metadata)
        controller.cleanup.assert_called_once()

    def test_unsupported_meeting_type_event_includes_join_failure_sub_code(self):
        """When Teams refused the join, its sub code is kept so API users can see why."""
        controller = BotController(self.bot.id)
        controller.cleanup = MagicMock()

        controller.take_action_based_on_message_from_adapter(
            {
                "message": BotAdapter.Messages.UNSUPPORTED_MEETING_TYPE,
                "meeting_type": "streaming_meeting",
                "join_failure_sub_code": 5120,
            }
        )

        last_event = self.bot.bot_events.order_by("-created_at").first()
        self.assertEqual(last_event.event_sub_type, BotEventSubTypes.COULD_NOT_JOIN_MEETING_UNSUPPORTED_MEETING_TYPE)
        self.assertEqual(last_event.metadata.get("meeting_type"), "streaming_meeting")
        self.assertEqual(last_event.metadata.get("join_failure_sub_code"), 5120)

    def test_remover_metadata_for_a_participant_the_bot_never_saw(self):
        """A participant with no record, as when the bot is denied from the lobby, reports what the meeting told us and nulls for the rest."""
        controller = BotController(self.bot.id)
        metadata = controller.get_remover_metadata({"remover": {"uuid": "8:orgid:00000000-0000-0000-0000-000000000002", "name": "Test User"}})

        self.assertEqual(
            metadata,
            {
                "remover_name": "Test User",
                "remover_uuid": "8:orgid:00000000-0000-0000-0000-000000000002",
                "remover_user_uuid": None,
                "remover_is_host": None,
            },
        )

    def test_remover_metadata_is_none_when_nobody_removed_the_bot(self):
        """A message with no remover adds no metadata, leaving create_event with its default."""
        controller = BotController(self.bot.id)

        self.assertIsNone(controller.get_remover_metadata({}))
        self.assertIsNone(controller.get_remover_metadata({"remover": None}))

    def test_remover_metadata_ignores_a_participant_of_another_bot(self):
        """Participants are looked up per bot, so another bot's participant is not reported as a record we have."""
        other_bot = Bot.objects.create(
            name="Test Teams Bot Two",
            meeting_url="https://teams.microsoft.com/meet/456456456?p=456456456",
            state=BotStates.READY,
            project=self.project,
        )
        Participant.objects.create(
            bot=other_bot,
            uuid="8:orgid:00000000-0000-0000-0000-000000000003",
            full_name="Test User",
            is_host=True,
        )

        controller = BotController(self.bot.id)
        metadata = controller.get_remover_metadata({"remover": {"uuid": "8:orgid:00000000-0000-0000-0000-000000000003", "name": "Test User"}})

        self.assertIsNone(metadata["remover_is_host"])

    @patch.object(BotController, "cleanup")
    @patch.object(BotController, "save_debug_artifacts")
    @patch.object(BotController, "flush_utterances")
    def test_participant_who_removed_the_bot_is_reported_in_the_meeting_ended_event(
        self,
        mock_flush_utterances,
        mock_save_debug_artifacts,
        mock_cleanup,
    ):
        """When a participant removes the bot, the meeting ended event names them."""
        participant = Participant.objects.create(
            bot=self.bot,
            uuid="8:orgid:00000000-0000-0000-0000-000000000004",
            full_name="Test User",
            is_host=True,
        )

        controller = BotController(self.bot.id)

        # The adapter passes on the participant the meeting named when it told the bot it was gone.
        controller.take_action_based_on_message_from_adapter({"message": BotAdapter.Messages.MEETING_ENDED, "remover": {"uuid": participant.uuid, "name": "Test User"}})

        meeting_ended_event = self.bot.bot_events.get(event_type=BotEventTypes.MEETING_ENDED)
        self.assertEqual(
            meeting_ended_event.metadata,
            {
                "remover_name": "Test User",
                "remover_uuid": participant.uuid,
                "remover_user_uuid": None,
                "remover_is_host": True,
            },
        )

    @patch.object(BotController, "cleanup")
    @patch.object(BotController, "save_debug_artifacts")
    @patch.object(BotController, "flush_utterances")
    def test_bot_that_left_on_its_own_reports_no_remover(
        self,
        mock_flush_utterances,
        mock_save_debug_artifacts,
        mock_cleanup,
    ):
        """A bot already leaving decided to leave on its own, so its left meeting event names nobody."""
        participant = Participant.objects.create(
            bot=self.bot,
            uuid="8:orgid:00000000-0000-0000-0000-000000000005",
            full_name="Test User",
            is_host=True,
        )
        self.bot.state = BotStates.LEAVING
        self.bot.save()

        controller = BotController(self.bot.id)
        controller.take_action_based_on_message_from_adapter({"message": BotAdapter.Messages.MEETING_ENDED, "remover": {"uuid": participant.uuid, "name": "Test User"}})

        bot_left_meeting_event = self.bot.bot_events.get(event_type=BotEventTypes.BOT_LEFT_MEETING)
        self.assertNotIn("remover_name", bot_left_meeting_event.metadata or {})

    @patch("bots.models.Bot.create_debug_recording", return_value=False)
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    @patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting", return_value=None)
    @patch("time.time")
    @patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    def test_bot_sends_screenshare_start_stop_participant_event_webhooks(
        self,
        mock_deliver_webhook,
        mock_time,
        mock_attempt_to_join,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        mock_create_debug_recording,
    ):
        mock_deliver_webhook.return_value = None

        WebhookSecret.objects.create(project=self.project)
        WebhookSubscription.objects.create(
            project=self.project,
            url="https://example.com/webhook",
            triggers=[
                WebhookTriggerTypes.BOT_STATE_CHANGE,
                WebhookTriggerTypes.PARTICIPANT_EVENTS_JOIN_LEAVE,
                WebhookTriggerTypes.PARTICIPANT_EVENTS_SCREENSHARE_START_STOP,
            ],
            is_active=True,
        )

        current_time = 1000.0
        mock_time.return_value = current_time

        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        mock_driver = create_mock_teams_driver()
        MockChromeDriver.return_value = mock_driver

        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        controller = BotController(self.bot.id)

        bot_thread = threading.Thread(target=controller.run)
        bot_thread.daemon = True
        bot_thread.start()

        def simulate_join_flow():
            nonlocal current_time

            # Simulate participants joining
            bot_participant_data = {"deviceId": "bot1", "fullName": "Test Teams Bot", "active": True, "isCurrentUser": True}
            controller.adapter.handle_participant_update(bot_participant_data)

            participant_data = {"deviceId": "user1", "fullName": "Test User", "active": True, "isCurrentUser": False}
            controller.adapter.handle_participant_update(participant_data)

            controller.adapter.last_audio_message_processed_time = current_time

            time.sleep(3)

            # Simulate screenshare start event for the user participant
            controller.adapter.handle_screenshare_start_stop_event(
                {
                    "participantId": "user1",
                    "isScreenshareStart": True,
                    "timestamp": int(current_time * 1000),
                }
            )

            time.sleep(0.5)

            # Simulate screenshare stop event for the user participant
            controller.adapter.handle_screenshare_start_stop_event(
                {
                    "participantId": "user1",
                    "isScreenshareStart": False,
                    "timestamp": int(current_time * 1000) + 30000,
                }
            )

            # Also simulate a screenshare event for the bot (should NOT produce a webhook)
            controller.adapter.handle_screenshare_start_stop_event(
                {
                    "participantId": "bot1",
                    "isScreenshareStart": True,
                    "timestamp": int(current_time * 1000) + 31000,
                }
            )

            time.sleep(1)

            # Simulate participant leaving
            participant_data = {"deviceId": "user1", "fullName": "Test User", "active": False, "isCurrentUser": False}
            controller.adapter.handle_participant_update(participant_data)

            # Trigger auto-leave
            controller.adapter.only_one_participant_in_meeting_at = time.time() - 10000000000
            time.sleep(4)

            connection.close()

        threading.Timer(2, simulate_join_flow).start()

        bot_thread.join(timeout=15)

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.ENDED)

        # Verify ParticipantEvent records for screenshare start/stop were created for the user
        user_participant_events = ParticipantEvent.objects.filter(participant__bot=self.bot, participant__uuid="user1")
        screenshare_start_event = user_participant_events.filter(event_type=ParticipantEventTypes.SCREENSHARE_START).first()
        self.assertIsNotNone(screenshare_start_event, "Expected a SCREENSHARE_START participant event for the user")
        self.assertEqual(screenshare_start_event.participant.full_name, "Test User")
        self.assertEqual(screenshare_start_event.timestamp_ms, int(current_time * 1000))

        screenshare_stop_event = user_participant_events.filter(event_type=ParticipantEventTypes.SCREENSHARE_STOP).first()
        self.assertIsNotNone(screenshare_stop_event, "Expected a SCREENSHARE_STOP participant event for the user")
        self.assertEqual(screenshare_stop_event.participant.full_name, "Test User")
        self.assertEqual(screenshare_stop_event.timestamp_ms, int(current_time * 1000) + 30000)

        # Verify that a SCREENSHARE_START event was also created for the bot participant
        bot_screenshare_events = ParticipantEvent.objects.filter(participant__bot=self.bot, participant__uuid="bot1", event_type=ParticipantEventTypes.SCREENSHARE_START)
        self.assertEqual(bot_screenshare_events.count(), 1, "Expected a SCREENSHARE_START event for the bot participant")

        # Verify webhook delivery attempts for screenshare start/stop
        screenshare_webhook_attempts = WebhookDeliveryAttempt.objects.filter(
            bot=self.bot,
            webhook_trigger_type=WebhookTriggerTypes.PARTICIPANT_EVENTS_SCREENSHARE_START_STOP,
        )
        # Only user events should trigger webhooks (bot events are suppressed)
        self.assertEqual(screenshare_webhook_attempts.count(), 2, "Expected exactly 2 screenshare webhook delivery attempts (start and stop for the user)")

        screenshare_start_webhook = screenshare_webhook_attempts.filter(payload__event_type="screenshare_start").first()
        self.assertIsNotNone(screenshare_start_webhook)
        self.assertEqual(screenshare_start_webhook.payload["participant_name"], "Test User")
        self.assertEqual(screenshare_start_webhook.payload["participant_uuid"], "user1")
        self.assertEqual(screenshare_start_webhook.payload["timestamp_ms"], int(current_time * 1000))

        screenshare_stop_webhook = screenshare_webhook_attempts.filter(payload__event_type="screenshare_stop").first()
        self.assertIsNotNone(screenshare_stop_webhook)
        self.assertEqual(screenshare_stop_webhook.payload["participant_name"], "Test User")
        self.assertEqual(screenshare_stop_webhook.payload["participant_uuid"], "user1")
        self.assertEqual(screenshare_stop_webhook.payload["timestamp_ms"], int(current_time * 1000) + 30000)

        # Verify that no screenshare webhook was created for the bot participant
        bot_screenshare_webhooks = screenshare_webhook_attempts.filter(payload__participant_uuid="bot1")
        self.assertEqual(bot_screenshare_webhooks.count(), 0, "Expected no screenshare webhooks for the bot participant")

        # Verify join/leave webhooks were also created (ensuring screenshare events don't interfere)
        join_leave_webhook_attempts = WebhookDeliveryAttempt.objects.filter(
            bot=self.bot,
            webhook_trigger_type=WebhookTriggerTypes.PARTICIPANT_EVENTS_JOIN_LEAVE,
        )
        self.assertGreater(join_leave_webhook_attempts.count(), 0, "Expected join/leave webhook delivery attempts")

        controller.cleanup()
        bot_thread.join(timeout=5)

        connection.close()

    @patch("bots.web_bot_adapter.web_bot_adapter.connect")
    @patch("bots.web_bot_adapter.web_bot_adapter.Display")
    @patch("bots.web_bot_adapter.web_bot_adapter.webdriver.Chrome")
    @patch("bots.bot_controller.bot_controller.S3FileUploader")
    @patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    def test_meeting_id_change_after_being_admitted_from_lobby_keeps_participants_in_sync(
        self,
        mock_deliver_webhook,
        MockFileUploader,
        MockChromeDriver,
        MockDisplay,
        MockBiDiConnect,
    ):
        """
        Teams can give the call a new id partway through, for example when an anonymous bot is
        admitted from the lobby. The bot's own participant record arrives first with the lobby
        call id, which becomes the meeting id, and everything after carries the new call id.
        Before the payload reported the change, every later participant update was rejected
        as a meeting id mismatch, so no joins or leaves were recorded and the bot never noticed
        it was alone in the meeting.

        The messages are sent over the adapter's websocket server, the way the chromedriver payload
        sends them, so the whole path from a websocket message to the saved records runs.

        Flow:
        1. The bot joins and its own record arrives with the lobby call id, which becomes the meeting id.
        2. A change whose previous id is not the current meeting id is ignored.
        3. The payload reports the change from the lobby call id to the meeting call id.
        4. Participants arriving with the new call id are accepted and their join is saved.
        5. A participant leaving with the new call id is saved, and the bot sees it is alone.
        """
        mock_deliver_webhook.return_value = None

        # Configure the mock uploader
        mock_uploader = create_mock_file_uploader()
        MockFileUploader.return_value = mock_uploader

        # Mock the Chrome driver
        mock_driver = create_mock_teams_driver()
        mock_driver.capabilities = {"webSocketUrl": "ws://localhost:9222/session/test-session"}
        MockChromeDriver.return_value = mock_driver

        # Mock virtual display
        mock_display = MagicMock()
        MockDisplay.return_value = mock_display

        # Stub the BiDi websocket the domain allow list listener connects to, so it
        # sees a successful session.subscribe response and then an empty message stream
        mock_bidi_socket = MagicMock()
        mock_bidi_socket.recv.return_value = json.dumps({"id": 1, "type": "success", "result": {}})
        MockBiDiConnect.return_value = mock_bidi_socket

        lobby_call_id = "d3a0d419-0fad-4ea9-ad3f-33bf0b6f0c6b"
        meeting_call_id = "1b8e5a22-bdfc-42ad-b45c-02620b4a322a"
        bot_uuid = "8:teamsvisitor:f0bde8c7ab9b458388aa0439e759cc25"
        attendee_uuid = "8:orgid:00000000-0000-0000-0000-000000000009"

        def user_record(device_id, full_name, is_current_user, meeting_id):
            return {
                "deviceId": device_id,
                "displayName": full_name,
                "fullName": full_name,
                "status": "active",
                "humanized_status": "in_meeting",
                "isCurrentUser": is_current_user,
                "isHost": False,
                "meetingId": meeting_id,
            }

        # Create bot controller
        controller = BotController(self.bot.id)

        # Mock the attempt_to_join_meeting to succeed immediately
        with patch("bots.teams_bot_adapter.teams_ui_methods.TeamsUIMethods.attempt_to_join_meeting") as mock_attempt_to_join:
            mock_attempt_to_join.return_value = None  # Successful join

            # Run the bot in a separate thread since it has an event loop
            bot_thread = threading.Thread(target=controller.run)
            bot_thread.daemon = True
            bot_thread.start()

            # Wait for the bot to join, start recording and start its websocket server
            time.sleep(3)
            self.assertIsNotNone(controller.adapter.websocket_port, "The adapter should have started its websocket server by now")

            # Update events are not saved in the database, so record what the adapter emits
            emitted_participant_events = []
            emit_participant_event = controller.adapter.add_participant_event_callback

            def record_participant_event(event):
                emitted_participant_events.append(event)
                return emit_participant_event(event)

            controller.adapter.add_participant_event_callback = record_participant_event

            def emitted_event_types_for(participant_uuid):
                return [event["event_type"] for event in emitted_participant_events if event["participant_uuid"] == participant_uuid]

            with ws_connect(f"ws://localhost:{controller.adapter.websocket_port}") as websocket:
                # While the bot is in the lobby, its own record arrives with the lobby call id
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "UsersUpdate",
                        "newUsers": [user_record(bot_uuid, "Test Teams Bot", True, lobby_call_id)],
                        "removedUsers": [],
                        "updatedUsers": [],
                    },
                )

                time.sleep(1)

                self.assertEqual(controller.adapter.meeting_uuid, lobby_call_id, "The first participant record should set the meeting id")

                # A change that does not start from the current meeting id is stale, so it is ignored
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "MeetingIdChange",
                        "previousMeetingId": "some-other-call-id",
                        "newMeetingId": "yet-another-call-id",
                    },
                )

                time.sleep(1)

                self.assertEqual(controller.adapter.meeting_uuid, lobby_call_id, "A change from a meeting id the adapter does not have should be ignored")

                # The bot is admitted and the call id changes. The payload reports the change before
                # it sends any participants with the new call id
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "MeetingIdChange",
                        "previousMeetingId": lobby_call_id,
                        "newMeetingId": meeting_call_id,
                    },
                )
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "UsersUpdate",
                        "newUsers": [user_record(attendee_uuid, "Gabe White", False, meeting_call_id)],
                        "removedUsers": [],
                        "updatedUsers": [user_record(bot_uuid, "Test Teams Bot", True, meeting_call_id)],
                    },
                )

                time.sleep(1)

                self.assertEqual(controller.adapter.meeting_uuid, meeting_call_id, "The meeting id should follow the call id change")

                # The participant who arrived with the new call id was accepted and their join was saved
                attendee_participant = Participant.objects.get(bot=self.bot, uuid=attendee_uuid)
                self.assertEqual(attendee_participant.full_name, "Gabe White")
                self.assertTrue(ParticipantEvent.objects.filter(participant=attendee_participant, event_type=ParticipantEventTypes.JOIN).exists(), "A participant with the new call id should not be rejected as a meeting id mismatch")
                self.assertTrue(controller.adapter.participants_info[attendee_uuid]["active"])
                self.assertIsNone(controller.adapter.only_one_participant_in_meeting_at, "The bot is not alone while another participant is in the meeting")

                # The bot's own record moving to the new call id is not another join, or a leave
                self.assertEqual(emitted_event_types_for(bot_uuid), [ParticipantEventTypes.JOIN], "The bot's record changing call id should not emit any participant events beyond its original join")

                # The participant leaves, still with the new call id
                send_json_websocket_message(
                    websocket,
                    {
                        "type": "UsersUpdate",
                        "newUsers": [],
                        "removedUsers": [user_record(attendee_uuid, "Gabe White", False, meeting_call_id)],
                        "updatedUsers": [],
                    },
                )

                time.sleep(1)

            # The leave was accepted, so it is saved and the bot knows it is alone in the meeting
            self.assertEqual(emitted_event_types_for(attendee_uuid), [ParticipantEventTypes.JOIN, ParticipantEventTypes.LEAVE])
            self.assertTrue(ParticipantEvent.objects.filter(participant=attendee_participant, event_type=ParticipantEventTypes.LEAVE).exists(), "A leave with the new call id should not be rejected as a meeting id mismatch")
            self.assertFalse(controller.adapter.participants_info[attendee_uuid]["active"])
            self.assertIsNotNone(controller.adapter.only_one_participant_in_meeting_at, "The bot should notice it is the only participant left, so it can auto-leave")

            # Clean up: simulate meeting ending to trigger cleanup
            controller.adapter.left_meeting = True
            controller.adapter.send_message_callback({"message": controller.adapter.Messages.MEETING_ENDED})
            time.sleep(2)

            # Now wait for the thread to finish naturally
            bot_thread.join(timeout=5)

            # If thread is still running after timeout, that's a problem to report
            if bot_thread.is_alive():
                print("WARNING: Bot thread did not terminate properly after cleanup")

            # Close the database connection since we're in a thread
            connection.close()
