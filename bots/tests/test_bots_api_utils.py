from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Organization
from bots.bot_controller import BotController
from bots.bots_api_utils import BotCreationSource, build_internal_site_url, build_site_url, create_bot, create_webhook_subscription, patch_bot, patch_bot_voice_agent_settings, validate_bot_concurrency_limit, validate_meeting_url_and_credentials
from bots.calendars_api_utils import create_calendar
from bots.models import Bot, BotEventManager, BotEventTypes, BotLoginGroup, BotLoginPlatform, BotStates, CalendarEvent, CalendarPlatform, Project, TranscriptionProviders, TranscriptionTypes, WebhookSubscription, WebhookTriggerTypes, ZoomOAuthApp
from bots.serializers import CreateAsyncTranscriptionSerializer


class TestBuildSiteUrl(TestCase):
    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {}, clear=True)
    def test_build_site_url_with_localhost(self, mock_settings):
        """Test that localhost domains use http protocol."""
        mock_settings.SITE_DOMAIN = "localhost:8000"
        result = build_site_url("/test/path")
        self.assertEqual(result, "http://localhost:8000/test/path")

    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {}, clear=True)
    def test_build_site_url_with_production_domain(self, mock_settings):
        """Test that non-localhost domains use https protocol."""
        mock_settings.SITE_DOMAIN = "example.com"
        result = build_site_url("/api/webhook")
        self.assertEqual(result, "https://example.com/api/webhook")

    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {"EXTERNAL_WEBHOOK_SITE_DOMAIN": "external.example.com"}, clear=True)
    def test_build_site_url_uses_external_webhook_domain_when_set(self, mock_settings):
        """Test that EXTERNAL_WEBHOOK_SITE_DOMAIN takes priority over SITE_DOMAIN."""
        mock_settings.SITE_DOMAIN = "internal.example.com"
        result = build_site_url("/webhook")
        self.assertEqual(result, "https://external.example.com/webhook")

    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {"EXTERNAL_WEBHOOK_SITE_DOMAIN": "localhost:9000"}, clear=True)
    def test_build_site_url_external_domain_localhost_uses_http(self, mock_settings):
        """Test that localhost external webhook domain uses http protocol."""
        mock_settings.SITE_DOMAIN = "production.example.com"
        result = build_site_url("/callback")
        self.assertEqual(result, "http://localhost:9000/callback")

    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {}, clear=True)
    def test_build_internal_site_url_uses_internal_domain_over_http(self, mock_settings):
        """Test that internal callbacks target INTERNAL_SITE_DOMAIN over http."""
        mock_settings.SITE_DOMAIN = "production.example.com"
        mock_settings.INTERNAL_SITE_DOMAIN = "attendee-app.ai.svc.cluster.local:8000"
        result = build_internal_site_url("/cookie")
        self.assertEqual(result, "http://attendee-app.ai.svc.cluster.local:8000/cookie")

    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {"EXTERNAL_WEBHOOK_SITE_DOMAIN": "external.example.com"}, clear=True)
    def test_build_site_url_external_ignores_internal_domain(self, mock_settings):
        """Test that external (default) URLs are unaffected by INTERNAL_SITE_DOMAIN."""
        mock_settings.SITE_DOMAIN = "production.example.com"
        mock_settings.INTERNAL_SITE_DOMAIN = "attendee-app.ai.svc.cluster.local:8000"
        result = build_site_url("/webhook")
        self.assertEqual(result, "https://external.example.com/webhook")

    @patch("bots.bots_api_utils.settings")
    @patch.dict("os.environ", {"EXTERNAL_WEBHOOK_SITE_DOMAIN": "external.example.com"}, clear=True)
    def test_build_internal_site_url_falls_back_to_external_domain_when_unset(self, mock_settings):
        """Test that internal callbacks fall back to the external domain when INTERNAL_SITE_DOMAIN is unset."""
        mock_settings.SITE_DOMAIN = "production.example.com"
        mock_settings.INTERNAL_SITE_DOMAIN = None
        result = build_internal_site_url("/cookie")
        self.assertEqual(result, "https://external.example.com/cookie")


class TestValidateMeetingUrlAndCredentials(TestCase):
    def setUp(self):
        # Create organization first since it's required for Project
        organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def test_validate_google_meet_url(self):
        """Test Google Meet URL validation"""
        # Valid Google Meet URL
        error = validate_meeting_url_and_credentials("https://meet.google.com/abc-defg-hij", self.project)
        self.assertIsNone(error)

    def test_validate_zoom_url_and_credentials(self):
        """Test Zoom URL and credentials validation"""
        # Test Zoom URL without credentials
        error = validate_meeting_url_and_credentials("https://zoom.us/j/123456789", self.project)
        self.assertEqual(error, {"error": f"Zoom App credentials are required to create a Zoom bot. Please add Zoom credentials at http://localhost:8000/projects/{self.project.object_id}/credentials"})

    def test_validate_teams_url(self):
        """Test Teams URL validation"""
        # Teams URLs don't require specific validation
        error = validate_meeting_url_and_credentials("https://teams.microsoft.com/meeting/123", self.project)
        self.assertIsNone(error)


class TestCreateBot(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def test_create_bot(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNotNone(bot.recordings.first())
        self.assertIsNone(error)

    def test_create_zoom_bot_with_default_settings(self):
        ZoomOAuthApp.objects.create(project=self.project, client_id="123")
        bot, error = create_bot(data={"meeting_url": "https://zoom.us/j/123456789", "bot_name": "Test Bot"}, source=BotCreationSource.API, project=self.project)
        print("error", error)
        self.assertIsNotNone(bot)
        self.assertIsNotNone(bot.recordings.first())
        self.assertIsNone(error)
        self.assertEqual(bot.recordings.first().transcription_provider, TranscriptionProviders.DEEPGRAM)
        self.assertEqual(bot.recordings.first().transcription_type, TranscriptionTypes.NON_REALTIME)
        self.assertEqual(bot.use_zoom_web_adapter(), False)

    def test_create_zoom_native_bot_with_transcription_disabled(self):
        ZoomOAuthApp.objects.create(project=self.project, client_id="123")
        bot, error = create_bot(
            data={
                "meeting_url": "https://zoom.us/j/123456789",
                "bot_name": "Test Bot",
                "recording_settings": {"format": "none"},
                "websocket_settings": {"audio": {"url": "wss://example.com/audio"}},
                "zoom_settings": {"sdk": "native"},
                "transcription_settings": {"enabled": False},
            },
            source=BotCreationSource.API,
            project=self.project,
        )

        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.settings["transcription_settings"], {"enabled": False})
        self.assertEqual(bot.recordings.first().transcription_provider, TranscriptionProviders.NO_TRANSCRIPTION)
        self.assertEqual(bot.recordings.first().transcription_type, TranscriptionTypes.NON_REALTIME)

        controller = BotController(bot.id)
        self.assertFalse(controller.should_capture_audio_chunks())
        self.assertIsNone(controller.get_per_participant_audio_chunk_callback())

        controller.get_zoom_oauth_credentials_and_tokens = lambda: ({"client_id": "123", "client_secret": "secret"}, {})
        controller.gstreamer_pipeline = None
        with patch("bots.zoom_bot_adapter.ZoomBotAdapter") as zoom_bot_adapter:
            controller.get_zoom_bot_adapter()

        adapter_kwargs = zoom_bot_adapter.call_args.kwargs
        self.assertIsNone(adapter_kwargs["add_audio_chunk_callback"])
        self.assertTrue(adapter_kwargs["use_mixed_audio"])
        self.assertIsNotNone(adapter_kwargs["add_mixed_audio_chunk_callback"])

        with patch("bots.zoom_rtms_adapter.ZoomRTMSAdapter") as zoom_rtms_adapter:
            controller.get_zoom_rtms_adapter()

        rtms_adapter_kwargs = zoom_rtms_adapter.call_args.kwargs
        self.assertIsNone(rtms_adapter_kwargs["add_audio_chunk_callback"])
        self.assertIsNone(rtms_adapter_kwargs["upsert_caption_callback"])

    def test_zoom_native_audio_activity_is_tracked_without_transcription_callback(self):
        from bots.zoom_bot_adapter import ZoomBotAdapter

        adapter = object.__new__(ZoomBotAdapter)
        adapter.my_participant_id = None
        adapter.recording_is_paused = False
        adapter.last_audio_received_at = None
        adapter.add_audio_chunk_callback = None
        audio_data = MagicMock()

        with patch("bots.zoom_bot_adapter.zoom_bot_adapter.time.time", return_value=123.0):
            adapter.on_one_way_audio_raw_data_received_callback(audio_data, node_id=456)

        self.assertEqual(adapter.last_audio_received_at, 123.0)
        audio_data.GetBuffer.assert_not_called()

    def test_create_zoom_native_bot_with_transcription_enabled_uses_explicit_provider(self):
        ZoomOAuthApp.objects.create(project=self.project, client_id="123")
        bot, error = create_bot(
            data={
                "meeting_url": "https://zoom.us/j/123456789",
                "bot_name": "Test Bot",
                "transcription_settings": {"enabled": True, "deepgram": {"language": "en"}},
                "zoom_settings": {"sdk": "native"},
            },
            source=BotCreationSource.API,
            project=self.project,
        )

        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.recordings.first().transcription_provider, TranscriptionProviders.DEEPGRAM)
        self.assertEqual(bot.recordings.first().transcription_type, TranscriptionTypes.NON_REALTIME)

    def test_create_google_meet_bot_with_transcription_disabled(self):
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "bot_name": "Test Bot",
                "transcription_settings": {"enabled": False},
            },
            source=BotCreationSource.API,
            project=self.project,
        )

        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.recordings.first().transcription_provider, TranscriptionProviders.NO_TRANSCRIPTION)
        self.assertEqual(bot.recordings.first().transcription_type, TranscriptionTypes.NON_REALTIME)

    def test_async_transcription_rejects_disabled_transcription(self):
        serializer = CreateAsyncTranscriptionSerializer(data={"transcription_settings": {"enabled": False}})

        self.assertFalse(serializer.is_valid())
        self.assertIn("transcription_settings", serializer.errors)

    def test_create_zoom_bot_with_default_settings_and_web_adapter(self):
        ZoomOAuthApp.objects.create(project=self.project, client_id="123")
        bot, error = create_bot(data={"meeting_url": "https://zoom.us/j/123456789", "bot_name": "Test Bot", "zoom_settings": {"sdk": "web"}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNotNone(bot.recordings.first())
        self.assertIsNone(error)
        self.assertEqual(bot.recordings.first().transcription_provider, TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM)
        self.assertEqual(bot.use_zoom_web_adapter(), True)

    def test_create_teams_bot_with_bracket_in_the_url(self):
        teams_url_with_trailing_carat = "https://teams.microsoft.com/l/meetup-join/19%3ameeting_ttttttttttttttttttttttcqqqqqqqqqqqqqqqqqqqqqqqqq%40thread.v2/0?context=%7b%22Tid%22%3a%22b8291b4b-f793-49bc-1111-111111111111%22%2c%22Oid%22%3a%22216d2e11-ffff-ffff-1111-ffffffffffff%22%7d>"
        bot, error = create_bot(data={"meeting_url": teams_url_with_trailing_carat, "bot_name": "Test Bot"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        teams_url_normalized = 'https://teams.microsoft.com/l/meetup-join/19:meeting_ttttttttttttttttttttttcqqqqqqqqqqqqqqqqqqqqqqqqq@thread.v2/0?context={"Tid":"b8291b4b-f793-49bc-1111-111111111111","Oid":"216d2e11-ffff-ffff-1111-ffffffffffff"}'
        self.assertEqual(bot.meeting_url, teams_url_normalized)
        self.assertIsNone(error)

    def test_create_teams_bot_with_login_group_name(self):
        BotLoginGroup.objects.create(project=self.project, platform=BotLoginPlatform.TEAMS, name="Acme Teams")
        bot, error = create_bot(data={"meeting_url": "https://teams.microsoft.com/meet/123?p=123", "bot_name": "Test Bot", "teams_settings": {"use_login": True, "login_group_name": "Acme Teams"}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.settings["teams_settings"]["login_group_name"], "Acme Teams")

    def test_create_bot_with_login_group_name(self):
        BotLoginGroup.objects.create(project=self.project, platform=BotLoginPlatform.GOOGLE_MEET, name="Acme Support")
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "google_meet_settings": {"use_login": True, "login_group_name": "Acme Support"}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.settings["google_meet_settings"]["login_group_name"], "Acme Support")

    def test_create_bot_with_explicit_transcription_settings(self):
        """Test creating bots with explicit transcription settings for different providers and meeting types"""

        # Test Google Meet bot with Assembly AI transcription settings
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "transcription_settings": {"assembly_ai": {"language_code": "en", "speech_model": "best"}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNotNone(bot.recordings.first())
        self.assertIsNone(error)
        self.assertEqual(bot.recordings.first().transcription_provider, TranscriptionProviders.ASSEMBLY_AI)

        # Test Zoom bot with explicit closed captions (requires credentials and web SDK)
        ZoomOAuthApp.objects.create(project=self.project, client_id="123")
        bot2, error2 = create_bot(data={"meeting_url": "https://zoom.us/j/987654321", "bot_name": "Zoom CC Test Bot", "zoom_settings": {"sdk": "web"}, "transcription_settings": {"meeting_closed_captions": {"zoom_language": "Spanish"}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot2)
        self.assertIsNotNone(bot2.recordings.first())
        self.assertIsNone(error2)
        self.assertEqual(bot2.recordings.first().transcription_provider, TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM)
        self.assertEqual(bot2.use_zoom_web_adapter(), True)

    def test_create_bot_with_image(self):
        bot, error = create_bot(data={"meeting_url": "https://teams.microsoft.com/meet/123?p=123", "bot_name": "Test Bot", "bot_image": {"type": "image/png", "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNotNone(bot.recordings.first())
        self.assertIsNotNone(bot.media_requests.first())
        self.assertIsNone(error)
        events = bot.bot_events
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.first().metadata["source"], BotCreationSource.API)
        self.assertEqual(events.first().event_type, BotEventTypes.JOIN_REQUESTED)

    def test_create_bot_with_jpeg_image(self):
        jpeg_b64 = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDi6KKK+ZP3E//Z"
        bot, error = create_bot(data={"meeting_url": "https://teams.microsoft.com/meet/123?p=123", "bot_name": "Test Bot JPEG", "bot_image": {"type": "image/jpeg", "data": jpeg_b64}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNotNone(bot.recordings.first())
        self.assertIsNotNone(bot.media_requests.first())
        self.assertIsNone(error)
        self.assertEqual(bot.media_requests.first().media_blob.content_type, "image/jpeg")

    def test_create_bot_with_valid_redaction_settings(self):
        """Test creating a bot with valid redaction settings."""
        # Test with single redaction type
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot with PII Redaction", "transcription_settings": {"deepgram": {"redact": ["pii"]}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.transcription_settings.deepgram_redaction_settings(), ["pii"])

        # Test with multiple redaction types
        bot2, error2 = create_bot(data={"meeting_url": "https://meet.google.com/xyz-uvw-rst", "bot_name": "Test Bot with Multiple Redaction", "transcription_settings": {"deepgram": {"redact": ["pii", "pci", "numbers"]}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot2)
        self.assertIsNone(error2)
        self.assertEqual(bot2.transcription_settings.deepgram_redaction_settings(), ["pii", "pci", "numbers"])

    def test_create_bot_with_empty_redaction_settings(self):
        """Test creating a bot with empty redaction settings."""
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/empty-redact-test", "bot_name": "Test Bot with Empty Redaction", "transcription_settings": {"deepgram": {"redact": []}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.transcription_settings.deepgram_redaction_settings(), [])

    def test_create_bot_with_invalid_redaction_type_returns_error(self):
        """Test that creating a bot with invalid redaction type returns validation error."""
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/invalid-redact-test", "bot_name": "Test Bot with Invalid Redaction", "transcription_settings": {"deepgram": {"redact": ["invalid_redaction_type"]}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertIsNotNone(error)
        self.assertIn("transcription_settings", error)

    def test_create_bot_with_duplicate_redaction_types_returns_error(self):
        """Test that creating a bot with duplicate redaction types returns validation error."""
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/duplicate-redact-test",
                "bot_name": "Test Bot with Duplicate Redaction",
                "transcription_settings": {
                    "deepgram": {
                        "redact": ["pii", "pci", "pii"]  # Duplicate "pii"
                    }
                },
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNone(bot)
        self.assertIsNotNone(error)
        self.assertIn("transcription_settings", error)

    def test_create_bot_with_null_redaction_settings_handled_correctly(self):
        """Test that creating a bot with null redaction settings is handled correctly."""
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/null-redact-test",
                "bot_name": "Test Bot with Null Redaction",
                "transcription_settings": {
                    "deepgram": {
                        "language": "en-US",
                        "model": "nova-3",
                        # No redact property
                    }
                },
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.transcription_settings.deepgram_redaction_settings(), [])

    def test_create_bot_redaction_settings_combined_with_other_deepgram_settings(self):
        """Test creating a bot with redaction settings combined with other Deepgram settings."""
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/combined-settings-test", "bot_name": "Test Bot with Combined Settings", "transcription_settings": {"deepgram": {"language": "en-US", "model": "nova-2", "redact": ["pii", "numbers"], "keywords": ["meeting", "agenda"]}}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNone(error)

        # Verify redaction settings
        self.assertEqual(bot.transcription_settings.deepgram_redaction_settings(), ["pii", "numbers"])

        # Verify other settings are preserved
        deepgram_settings = bot.settings["transcription_settings"]["deepgram"]
        self.assertEqual(deepgram_settings["language"], "en-US")
        self.assertEqual(deepgram_settings["model"], "nova-2")
        self.assertEqual(deepgram_settings["keywords"], ["meeting", "agenda"])

    def test_create_bot_with_sarvam_saaras_v3_and_mode(self):
        """Test creating a bot with valid Sarvam saaras:v3 model and mode."""
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/sarvam-v3-test", "bot_name": "Test Bot", "transcription_settings": {"sarvam": {"model": "saaras:v3", "mode": "translate"}}},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.transcription_settings.sarvam_model(), "saaras:v3")
        self.assertEqual(bot.transcription_settings.sarvam_mode(), "translate")

    def test_create_bot_with_sarvam_saarika_and_mode_succeeds(self):
        """Test that creating a bot with Sarvam Saarika model and mode succeeds (validation removed)."""
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/sarvam-saarika-test", "bot_name": "Test Bot", "transcription_settings": {"sarvam": {"model": "saarika:v2.5", "mode": "translate"}}},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)

    def test_create_bot_with_sarvam_mode_without_model_succeeds(self):
        """Test that creating a bot with Sarvam mode but no model succeeds (validation removed)."""
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/sarvam-no-model-test", "bot_name": "Test Bot", "transcription_settings": {"sarvam": {"mode": "translate"}}},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)

    def test_create_bot_with_google_meet_url_with_http(self):
        bot, error = create_bot(data={"meeting_url": "http://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"}, source=BotCreationSource.DASHBOARD, project=self.project)
        self.assertIsNotNone(bot)
        self.assertEqual(Bot.objects.count(), 1)
        self.assertIsNone(error)
        self.assertEqual(bot.meeting_url, "https://meet.google.com/abc-defg-hij")

    def test_create_scheduled_bot(self):
        """Test creating a bot with join_at timestamp"""
        future_time = timezone.now() + timedelta(hours=1)
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Scheduled Test Bot", "join_at": future_time.isoformat()}, source=BotCreationSource.API, project=self.project)

        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.SCHEDULED)
        self.assertIsNotNone(bot.join_at)
        self.assertEqual(bot.join_at.replace(microsecond=0), future_time.replace(microsecond=0))
        self.assertIsNotNone(bot.recordings.first())

        # Verify no events are created for scheduled bots
        events = bot.bot_events
        self.assertEqual(events.count(), 0)

    def test_create_bot_with_invalid_image(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "bot_image": {"type": "image/png", "data": "iVBORAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertIsNotNone(error)
        bot_image_errors = error["bot_image"]["non_field_errors"]
        error_message = str(bot_image_errors[0])
        self.assertEqual(error_message, "Data is not a valid png image.")

    def test_create_bot_with_invalid_jpeg_image(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "bot_image": {"type": "image/jpeg", "data": "iVBORw0KGgoAAAANSUhEUgAAAAE="}}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertIsNotNone(error)
        bot_image_errors = error["bot_image"]["non_field_errors"]
        error_message = str(bot_image_errors[0])
        self.assertEqual(error_message, "Data is not a valid jpeg image.")

    def test_with_too_many_webhooks(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "webhooks": [{"url": "https://example.com", "triggers": ["bot.state_change"]}, {"url": "https://example2.com", "triggers": ["bot.state_change"]}, {"url": "https://example3.com", "triggers": ["bot.state_change"]}]}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertIsNotNone(error)
        self.assertEqual(error, {"error": "You have reached the maximum number of webhooks for a single bot"})

    def test_with_invalid_webhook_trigger(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "webhooks": [{"url": "https://example.com", "triggers": ["invalid_trigger"]}]}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertIsNotNone(error)
        self.assertIn("webhooks", error)
        self.assertIsInstance(error["webhooks"], list)
        self.assertIn("'invalid_trigger' is not one of", str(error["webhooks"][0]))

    def test_with_invalid_webhook_url(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "webhooks": [{"url": "http://example.com", "triggers": ["bot.state_change"]}]}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertIsNotNone(error)
        self.assertIn("webhooks", error)
        self.assertIsInstance(error["webhooks"], list)
        self.assertIn("does not match '^https://.*'", str(error["webhooks"][0]))

    def test_with_duplicate_webhook_url(self):
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "webhooks": [{"url": "https://example.com", "triggers": ["bot.state_change"]}, {"url": "https://example.com", "triggers": ["bot.state_change"]}]}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertIsNotNone(error)
        self.assertEqual(error, {"error": "URL already subscribed for this bot"})

    def test_create_bot_with_duplicate_deduplication_key(self):
        """Test creating a bot with a duplicate deduplication key in the same project."""
        deduplication_key = "test-key-123"
        # First bot creation should succeed
        bot1, error1 = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 1", "deduplication_key": deduplication_key},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot1)
        self.assertIsNone(error1)
        self.assertEqual(bot1.recordings.first().transcription_provider, TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM)

        # Second bot creation with the same key should fail
        bot2, error2 = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 2", "deduplication_key": deduplication_key},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNone(bot2)
        self.assertIsNotNone(error2)
        self.assertEqual(error2, {"error": "Deduplication key already in use. A bot in a non-terminal state with this deduplication key already exists. Please use a different deduplication key or wait for that bot to terminate."})

    def test_create_bot_with_duplicate_deduplication_key_different_projects(self):
        """Test that duplicate deduplication keys are allowed in different projects."""
        deduplication_key = "test-key-456"
        organization = Organization.objects.create(name="Test Organization 2")
        project2 = Project.objects.create(name="Test Project 2", organization=organization)

        # First bot creation should succeed
        bot1, error1 = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 1", "deduplication_key": deduplication_key},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot1)
        self.assertIsNone(error1)

        # Second bot creation in a different project with the same key should also succeed
        bot2, error2 = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 2", "deduplication_key": deduplication_key},
            source=BotCreationSource.API,
            project=project2,
        )
        self.assertIsNotNone(bot2)
        self.assertIsNone(error2)
        self.assertEqual(Bot.objects.count(), 2)

    def test_create_bot_with_duplicate_deduplication_key_bot_in_terminal_state(self):
        """Test that a new bot can be created with a deduplication key if the existing bot is in a terminal state."""
        deduplication_key = "test-key-789"

        # First bot creation should succeed
        bot1, error1 = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 1", "deduplication_key": deduplication_key},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot1)
        self.assertIsNone(error1)

        # Move the first bot to a terminal state
        bot1.state = BotStates.ENDED
        bot1.save()

        # Second bot creation with the same key should now succeed
        bot2, error2 = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 2", "deduplication_key": deduplication_key},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot2)
        self.assertIsNone(error2)
        self.assertEqual(Bot.objects.count(), 2)

    def test_create_bot_without_deduplication_key(self):
        """Test that multiple bots can be created without a deduplication key."""
        # First bot creation should succeed
        bot1, error1 = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 1"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot1)
        self.assertIsNone(error1)

        # Second bot creation without a key should also succeed
        bot2, error2 = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 2"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot2)
        self.assertIsNone(error2)
        self.assertEqual(Bot.objects.count(), 2)


class TestCreateBotWhenOutOfCredits(TestCase):
    OUT_OF_CREDITS_ERROR = {"error": "Organization has run out of credits. Please add more credits in the Account -> Billing page."}

    def setUp(self):
        self.organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=self.organization)

    def test_create_bot_out_of_credits_without_autopay(self):
        """Test that an organization without autopay is rejected once its balance drops below -1 credit."""
        self.organization.centicredits = -200
        self.organization.save()
        self.assertFalse(self.organization.has_working_autopay())
        self.assertTrue(self.organization.out_of_credits())

        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 0)
        self.assertEqual(error, self.OUT_OF_CREDITS_ERROR)

    def test_create_bot_out_of_credits_with_autopay(self):
        """Test that an organization with working autopay gets extra leeway, but is still rejected below -25 credits."""
        self.organization.autopay_enabled = True
        self.organization.autopay_stripe_customer_id = "cus_test123"
        self.organization.centicredits = -200
        self.organization.save()
        self.assertTrue(self.organization.has_working_autopay())
        self.assertFalse(self.organization.out_of_credits())

        # Within the autopay leeway, so bot creation still succeeds
        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNotNone(bot)
        self.assertIsNone(error)

        # Past the autopay leeway, so bot creation is rejected
        self.organization.centicredits = -3000
        self.organization.save()
        self.assertTrue(self.organization.out_of_credits())

        bot, error = create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot 2"}, source=BotCreationSource.API, project=self.project)
        self.assertIsNone(bot)
        self.assertEqual(Bot.objects.count(), 1)
        self.assertEqual(error, self.OUT_OF_CREDITS_ERROR)


class TestCalendarIntegration(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def test_create_bot_with_calendar_event_id(self):
        """Test creating a bot using a calendar event ID."""
        # First create a calendar
        calendar_data = {"platform": CalendarPlatform.GOOGLE, "client_id": "test_client_id", "client_secret": "test_client_secret", "refresh_token": "test_refresh_token"}
        calendar, error = create_calendar(calendar_data, self.project)
        self.assertIsNotNone(calendar)
        self.assertIsNone(error)

        # Create a calendar event
        future_time = timezone.now() + timedelta(hours=1)
        calendar_event = CalendarEvent.objects.create(calendar=calendar, platform_uuid="test_event_123", meeting_url="https://meet.google.com/calendar-event-test", start_time=future_time, end_time=future_time + timedelta(hours=1), raw={"event": "data"})

        # Create bot using calendar event ID
        bot_data = {"calendar_event_id": calendar_event.object_id, "bot_name": "Calendar Test Bot"}
        bot, error = create_bot(data=bot_data, source=BotCreationSource.API, project=self.project)

        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.meeting_url, calendar_event.meeting_url)
        self.assertEqual(bot.join_at, calendar_event.start_time)
        self.assertEqual(bot.calendar_event, calendar_event)
        self.assertEqual(bot.state, BotStates.SCHEDULED)

    def test_create_bot_with_invalid_calendar_event_id(self):
        """Test creating a bot with a non-existent calendar event ID."""
        bot_data = {"calendar_event_id": "evt_nonexistent123456", "bot_name": "Test Bot"}
        bot, error = create_bot(data=bot_data, source=BotCreationSource.API, project=self.project)

        self.assertIsNone(bot)
        self.assertIsNotNone(error)
        self.assertIn("Calendar event with id evt_nonexistent123456 does not exist", error["error"])

    def test_create_bot_with_calendar_event_validation_errors(self):
        """Test validation errors when using calendar event ID with conflicting data."""
        # Create a calendar and event
        calendar_data = {"platform": CalendarPlatform.GOOGLE, "client_id": "test_client_id", "client_secret": "test_client_secret", "refresh_token": "test_refresh_token"}
        calendar, error = create_calendar(calendar_data, self.project)
        self.assertIsNotNone(calendar)

        future_time = timezone.now() + timedelta(hours=1)
        calendar_event = CalendarEvent.objects.create(calendar=calendar, platform_uuid="test_event_456", meeting_url="https://meet.google.com/calendar-validation-test", start_time=future_time, end_time=future_time + timedelta(hours=1), raw={"event": "data"})

        # Test: providing both calendar_event_id and meeting_url should fail
        bot_data = {"calendar_event_id": calendar_event.object_id, "meeting_url": "https://meet.google.com/conflicting-url", "bot_name": "Test Bot"}
        bot, error = create_bot(data=bot_data, source=BotCreationSource.API, project=self.project)

        self.assertIsNone(bot)
        self.assertIsNotNone(error)
        self.assertIn("meeting_url should not be provided when calendar_event_id is specified", error["error"])

        # Test: providing both calendar_event_id and join_at should fail
        bot_data = {"calendar_event_id": calendar_event.object_id, "join_at": (timezone.now() + timedelta(hours=2)).isoformat(), "bot_name": "Test Bot"}
        bot, error = create_bot(data=bot_data, source=BotCreationSource.API, project=self.project)

        self.assertIsNone(bot)
        self.assertIsNotNone(error)
        self.assertIn("join_at should not be provided when calendar_event_id is specified", error["error"])


class TestCreateWebhookSubscription(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def test_create_webhook_subscription(self):
        self.assertEqual(WebhookSubscription.objects.count(), 0)
        create_webhook_subscription("https://example.com", ["bot.state_change"], self.project)
        webhook_subscription = WebhookSubscription.objects.get(url="https://example.com")
        self.assertEqual(webhook_subscription.triggers, [WebhookTriggerTypes.BOT_STATE_CHANGE])
        self.assertEqual(webhook_subscription.project, self.project)
        self.assertIsNone(webhook_subscription.bot)
        self.assertEqual(webhook_subscription.is_active, True)
        self.assertEqual(WebhookSubscription.objects.count(), 1)

    def test_create_webhook_subscription_with_invalid_url(self):
        with self.assertRaises(ValidationError):
            create_webhook_subscription("http://example.com", ["bot.state_change"], self.project)

    def test_create_webhook_subscription_with_invalid_triggers(self):
        with self.assertRaises(ValidationError):
            create_webhook_subscription("https://example.com", ["invalid_trigger"], self.project)

    def test_create_webhook_subscription_with_duplicate_url(self):
        create_webhook_subscription("https://example.com", ["bot.state_change"], self.project)
        with self.assertRaises(ValidationError):
            create_webhook_subscription("https://example.com", ["bot.state_change"], self.project)

    def test_create_webhook_subscription_with_too_many_webhooks(self):
        for i in range(2):
            create_webhook_subscription(f"https://example{i}.com", ["bot.state_change"], self.project)
        with self.assertRaises(ValidationError):
            create_webhook_subscription("https://example3.com", ["bot.state_change"], self.project)

    @override_settings(REQUIRE_HTTPS_WEBHOOKS=False)
    def test_create_webhook_subscription_allows_http_when_https_not_required(self):
        create_webhook_subscription("http://example.com", ["bot.state_change"], self.project)
        self.assertTrue(WebhookSubscription.objects.filter(url="http://example.com").exists())

    @override_settings(REQUIRE_HTTPS_WEBHOOKS=True)
    def test_create_webhook_subscription_rejects_http_when_https_required(self):
        with self.assertRaises(ValidationError):
            create_webhook_subscription("http://example.com", ["bot.state_change"], self.project)


class TestPatchBot(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def test_patch_scheduled_bot_both_fields(self):
        """Test successfully patching both join_at and meeting_url of a scheduled bot."""
        from bots.bots_api_utils import patch_bot

        # Create a scheduled bot
        future_time = timezone.now() + timedelta(hours=1)
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "join_at": future_time.isoformat()},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertEqual(bot.state, BotStates.SCHEDULED)

        # Update both fields
        new_join_time = timezone.now() + timedelta(hours=3)
        new_meeting_url = "https://meet.google.com/new-meeting-url"
        updated_bot, patch_error = patch_bot(bot, {"join_at": new_join_time.isoformat(), "meeting_url": new_meeting_url})

        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.join_at.replace(microsecond=0), new_join_time.replace(microsecond=0))
        self.assertEqual(updated_bot.meeting_url, new_meeting_url)

    def test_patch_bot_join_at_not_in_scheduled_state(self):
        """Test that patching a bot not in scheduled state fails."""
        from bots.bots_api_utils import patch_bot

        # Create a ready bot (not scheduled)
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.JOINING)  # Should be in JOINING state after creation

        # Try to patch the bot
        future_time = timezone.now() + timedelta(hours=1)
        updated_bot, patch_error = patch_bot(bot, {"join_at": future_time.isoformat()})

        self.assertIsNone(updated_bot)
        self.assertIsNotNone(patch_error)
        self.assertEqual(patch_error["error"], "Bot is in state joining but join_at, meeting_url, bot_name, bot_image and recording_settings can only be updated when in the scheduled state")

    def test_patch_bot_meeting_url_not_in_scheduled_state(self):
        """Test that patching a bot not in scheduled state fails."""
        from bots.bots_api_utils import patch_bot

        # Create a scheduled bot
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.JOINING)  # Should be in JOINING state after creation

        # Try to patch the bot
        updated_bot, patch_error = patch_bot(bot, {"meeting_url": "https://meet.google.com/new-meeting-url"})
        self.assertIsNone(updated_bot)
        self.assertIsNotNone(patch_error)

    def test_patch_bot_metadata_not_in_scheduled_state(self):
        """Test that patching a bot not in scheduled state succeeds."""
        from bots.bots_api_utils import patch_bot

        # Create a scheduled bot
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.JOINING)  # Should be in JOINING state after creation

        # Try to patch the bot
        updated_bot, patch_error = patch_bot(bot, {"metadata": {"test": "test"}})
        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.metadata, {"test": "test"})

    def test_patch_bot_with_invalid_join_at(self):
        """Test that patching with invalid join_at fails validation."""
        from bots.bots_api_utils import patch_bot

        # Create a scheduled bot
        future_time = timezone.now() + timedelta(hours=1)
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "join_at": future_time.isoformat()},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertEqual(bot.state, BotStates.SCHEDULED)

        # Try to patch with a join_at time in the past
        past_time = timezone.now() - timedelta(hours=1)
        updated_bot, patch_error = patch_bot(bot, {"join_at": past_time.isoformat()})

        self.assertIsNone(updated_bot)
        self.assertIsNotNone(patch_error)
        self.assertIn("join_at", patch_error)
        self.assertIn("cannot be in the past", str(patch_error["join_at"]))

    def test_patch_bot_with_invalid_meeting_url(self):
        """Test that patching with invalid meeting_url fails validation."""
        from bots.bots_api_utils import patch_bot

        # Create a scheduled bot
        future_time = timezone.now() + timedelta(hours=1)
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "join_at": future_time.isoformat()},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertEqual(bot.state, BotStates.SCHEDULED)

        # Try to patch with an invalid meeting URL (http instead of https for Google Meet)
        updated_bot, patch_error = patch_bot(bot, {"meeting_url": "http://meet.google.com/xx-xx-xx"})

        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.meeting_url, "https://meet.google.com/xx-xx-xx")

        # Try to patch with an invalid meeting URL (http instead of https for Google Meet)
        updated_bot, patch_error = patch_bot(bot, {"meeting_url": "http://meet.googlec.com/xx-xx-xx"})

        self.assertIsNone(updated_bot)
        self.assertIsNotNone(patch_error)
        self.assertEqual(patch_error["meeting_url"], ["Invalid meeting URL"])

    def test_patch_bot_with_empty_data(self):
        """Test that patching with empty data works (no changes made)."""
        from bots.bots_api_utils import patch_bot

        # Create a scheduled bot
        future_time = timezone.now() + timedelta(hours=1)
        original_meeting_url = "https://meet.google.com/abc-defg-hij"
        bot, error = create_bot(
            data={"meeting_url": original_meeting_url, "bot_name": "Test Bot", "join_at": future_time.isoformat()},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertEqual(bot.state, BotStates.SCHEDULED)
        original_join_at = bot.join_at

        # Patch with empty data
        updated_bot, patch_error = patch_bot(bot, {})

        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.join_at, original_join_at)
        self.assertEqual(updated_bot.meeting_url, original_meeting_url)

    def test_patch_bot_name_and_image(self):
        """Test patching bot_name and bot_image when bot is scheduled."""
        from bots.bots_api_utils import patch_bot
        from bots.models import BotMediaRequestMediaTypes

        # Create a scheduled bot
        future_time = timezone.now() + timedelta(hours=1)
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "bot_name": "Original Name",
                "join_at": future_time.isoformat(),
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertEqual(bot.state, BotStates.SCHEDULED)
        self.assertEqual(bot.name, "Original Name")

        # Patch only bot_name
        updated_bot, patch_error = patch_bot(bot, {"bot_name": "Updated Bot Name"})
        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.name, "Updated Bot Name")

        # Patch with bot_image (same format as POST /api/v1/bots)
        red_pixel_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        updated_bot, patch_error = patch_bot(
            bot,
            {"bot_image": {"type": "image/png", "data": red_pixel_png_b64}},
        )
        self.assertIsNone(patch_error)
        self.assertIsNotNone(updated_bot)
        self.assertTrue(
            updated_bot.media_requests.filter(media_type=BotMediaRequestMediaTypes.IMAGE).exists(),
            "BotMediaRequest for image should have been created",
        )

    def test_patch_bot_with_invalid_image_preserves_existing_image_and_other_fields(self):
        """Test that patching with an invalid bot_image preserves the existing image and doesn't apply other updates."""
        from bots.bots_api_utils import patch_bot
        from bots.models import BotMediaRequestMediaTypes, BotMediaRequestStates

        # Create a scheduled bot with an existing valid image
        future_time = timezone.now() + timedelta(hours=1)
        valid_red_pixel_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "bot_name": "Original Name",
                "join_at": future_time.isoformat(),
                "bot_image": {"type": "image/png", "data": valid_red_pixel_png_b64},
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.SCHEDULED)
        self.assertEqual(bot.name, "Original Name")

        # Verify the original image request exists
        original_image_request = bot.media_requests.filter(
            media_type=BotMediaRequestMediaTypes.IMAGE,
            state=BotMediaRequestStates.ENQUEUED,
        ).first()
        self.assertIsNotNone(original_image_request, "Original image request should exist")
        original_image_request_id = original_image_request.id

        # Attempt to patch with an invalid bot_image AND a new bot_name
        invalid_png_b64 = "iVBORAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        updated_bot, patch_error = patch_bot(
            bot,
            {
                "bot_name": "Should Not Be Applied",
                "bot_image": {"type": "image/png", "data": invalid_png_b64},
            },
        )

        # Verify the patch failed
        self.assertIsNone(updated_bot)
        self.assertIsNotNone(patch_error)
        self.assertIn("bot_image", patch_error)

        # Refresh the bot from the database
        bot.refresh_from_db()

        # Verify the bot_name was NOT updated
        self.assertEqual(bot.name, "Original Name", "Bot name should not have been updated")

        # Verify the original image request still exists
        self.assertTrue(
            bot.media_requests.filter(
                id=original_image_request_id,
                media_type=BotMediaRequestMediaTypes.IMAGE,
                state=BotMediaRequestStates.ENQUEUED,
            ).exists(),
            "Original image request should still exist after failed patch",
        )

        # Verify there's still exactly one image request
        image_request_count = bot.media_requests.filter(
            media_type=BotMediaRequestMediaTypes.IMAGE,
        ).count()
        self.assertEqual(image_request_count, 1, "Should still have exactly one image request")

    def test_patch_bot_with_valid_image_deletes_existing_image(self):
        """Test that patching with a valid new bot_image deletes the existing image."""
        from bots.bots_api_utils import patch_bot
        from bots.models import BotMediaRequestMediaTypes, BotMediaRequestStates

        # Create a scheduled bot with an existing valid image
        future_time = timezone.now() + timedelta(hours=1)
        valid_red_pixel_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "bot_name": "Original Name",
                "join_at": future_time.isoformat(),
                "bot_image": {"type": "image/png", "data": valid_red_pixel_png_b64},
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)

        # Verify the original image request exists
        original_image_request = bot.media_requests.filter(
            media_type=BotMediaRequestMediaTypes.IMAGE,
            state=BotMediaRequestStates.ENQUEUED,
        ).first()
        self.assertIsNotNone(original_image_request, "Original image request should exist")
        original_image_request_id = original_image_request.id

        # Patch with a different valid image (blue pixel instead of red)
        valid_blue_pixel_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPj/HwADBwIAMCbHYQAAAABJRU5ErkJggg=="
        updated_bot, patch_error = patch_bot(
            bot,
            {"bot_image": {"type": "image/png", "data": valid_blue_pixel_png_b64}},
        )

        # Verify the patch succeeded
        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)

        # Verify the original image request was deleted
        self.assertFalse(
            bot.media_requests.filter(id=original_image_request_id).exists(),
            "Original image request should have been deleted",
        )

        # Verify there's exactly one image request (the new one)
        image_requests = bot.media_requests.filter(
            media_type=BotMediaRequestMediaTypes.IMAGE,
            state=BotMediaRequestStates.ENQUEUED,
        )
        self.assertEqual(image_requests.count(), 1, "Should have exactly one image request")

        # Verify it's a new image request (different ID)
        new_image_request = image_requests.first()
        self.assertNotEqual(
            new_image_request.id,
            original_image_request_id,
            "New image request should have a different ID than the original",
        )

    def test_patch_bot_with_jpeg_image(self):
        """Test that patching with a JPEG bot_image works."""
        from bots.bots_api_utils import patch_bot
        from bots.models import BotMediaRequestMediaTypes

        future_time = timezone.now() + timedelta(hours=1)
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "bot_name": "Original Name",
                "join_at": future_time.isoformat(),
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)

        jpeg_b64 = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDi6KKK+ZP3E//Z"
        updated_bot, patch_error = patch_bot(
            bot,
            {"bot_image": {"type": "image/jpeg", "data": jpeg_b64}},
        )
        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertTrue(
            updated_bot.media_requests.filter(media_type=BotMediaRequestMediaTypes.IMAGE).exists(),
        )
        self.assertEqual(updated_bot.media_requests.filter(media_type=BotMediaRequestMediaTypes.IMAGE).first().media_blob.content_type, "image/jpeg")

    def _create_scheduled_bot_with_image(self):
        future_time = timezone.now() + timedelta(hours=1)
        valid_red_pixel_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        bot, error = create_bot(
            data={
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "bot_name": "Original Name",
                "join_at": future_time.isoformat(),
                "bot_image": {"type": "image/png", "data": valid_red_pixel_png_b64},
            },
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        return bot

    def test_patch_bot_with_null_image_clears_image(self):
        """Test that patching with bot_image=null removes the existing image."""
        from bots.models import BotMediaRequestMediaTypes, BotMediaRequestStates

        bot = self._create_scheduled_bot_with_image()
        self.assertTrue(bot.media_requests.filter(media_type=BotMediaRequestMediaTypes.IMAGE, state=BotMediaRequestStates.ENQUEUED).exists())

        updated_bot, patch_error = patch_bot(bot, {"bot_image": None})

        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertFalse(updated_bot.media_requests.filter(media_type=BotMediaRequestMediaTypes.IMAGE).exists())
        self.assertEqual(updated_bot.name, "Original Name")

    def test_patch_bot_without_image_preserves_image(self):
        """Test that patching without bot_image keeps the existing image."""
        from bots.models import BotMediaRequestMediaTypes, BotMediaRequestStates

        bot = self._create_scheduled_bot_with_image()

        updated_bot, patch_error = patch_bot(bot, {"bot_name": "Updated Name"})

        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.media_requests.filter(media_type=BotMediaRequestMediaTypes.IMAGE, state=BotMediaRequestStates.ENQUEUED).count(), 1)

    def test_patch_bot_with_null_image_not_in_scheduled_state(self):
        """Test that clearing the image of a bot not in scheduled state fails."""
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot"},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertEqual(bot.state, BotStates.JOINING)

        updated_bot, patch_error = patch_bot(bot, {"bot_image": None})

        self.assertIsNone(updated_bot)
        self.assertEqual(patch_error["error"], "Bot is in state joining but join_at, meeting_url, bot_name, bot_image and recording_settings can only be updated when in the scheduled state")

    def test_patch_bot_without_recording_settings_preserves_them(self):
        """Test that patching a bot without specifying recording_settings does NOT change any of its recording settings."""
        future_time = timezone.now() + timedelta(hours=1)
        custom_recording_settings = {
            "format": "mp3",
            "view": "gallery_view",
            "resolution": "720p",
            "record_chat_messages_when_paused": True,
            "record_async_transcription_audio_chunks": False,
            "reserve_additional_storage": False,
        }
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "join_at": future_time.isoformat(), "recording_settings": custom_recording_settings},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.SCHEDULED)

        # Patch only metadata and bot_name — do NOT include recording_settings
        updated_bot, patch_error = patch_bot(bot, {"metadata": {"key": "value"}, "bot_name": "Updated Bot Name"})
        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.settings["recording_settings"], custom_recording_settings)
        self.assertEqual(updated_bot.metadata, {"key": "value"})
        self.assertEqual(updated_bot.name, "Updated Bot Name")

    def test_patch_bot_with_recording_settings_updates_them(self):
        """Test that patching a bot with recording_settings updates the recording settings."""
        from bots.serializers import BOT_RECORDING_SETTINGS_DEFAULT_VALUES

        future_time = timezone.now() + timedelta(hours=1)
        custom_recording_settings = {
            "format": "mp3",
            "view": "gallery_view",
            "resolution": "720p",
            "record_chat_messages_when_paused": True,
            "record_async_transcription_audio_chunks": False,
            "reserve_additional_storage": False,
        }
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "join_at": future_time.isoformat(), "recording_settings": custom_recording_settings},
            source=BotCreationSource.API,
            project=self.project,
        )
        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        self.assertEqual(bot.state, BotStates.SCHEDULED)

        updated_bot, patch_error = patch_bot(bot, {"recording_settings": {"record_async_transcription_audio_chunks": True}})
        self.assertIsNotNone(updated_bot)
        self.assertIsNone(patch_error)
        self.assertEqual(updated_bot.settings["recording_settings"], {**BOT_RECORDING_SETTINGS_DEFAULT_VALUES, "record_async_transcription_audio_chunks": True})


@patch.dict("os.environ", {"ENABLE_VOICE_AGENTS": "true"})
class TestVoiceAgentSettings(TestCase):
    WEBCAM_URL = "https://example.com/agent"
    SCREENSHARE_URL = "https://example.com/slides"

    def setUp(self):
        organization = Organization.objects.create(name="Test Organization", centicredits=10000)
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def _create_bot(self, voice_agent_settings):
        return create_bot(data={"meeting_url": "https://meet.google.com/abc-defg-hij", "bot_name": "Test Bot", "voice_agent_settings": voice_agent_settings}, source=BotCreationSource.API, project=self.project)

    def _assert_shown(self, bot, url, output_destination, additional_screenshare_url):
        bot.refresh_from_db()
        self.assertEqual((bot.voice_agent_url() or None, bot.voice_agent_video_output_destination(), bot.voice_agent_additional_screenshare_url() or None), (url, output_destination, additional_screenshare_url))

    def test_create_bot(self):
        for voice_agent_settings, shown in (
            ({"url": self.WEBCAM_URL}, (self.WEBCAM_URL, "webcam", None)),
            ({"screenshare_url": self.SCREENSHARE_URL}, (self.SCREENSHARE_URL, "screenshare", None)),
            ({"url": self.WEBCAM_URL, "screenshare_url": self.SCREENSHARE_URL}, (self.WEBCAM_URL, "webcam", self.SCREENSHARE_URL)),
            ({"reserve_resources": True}, (None, None, None)),
        ):
            with self.subTest(voice_agent_settings=voice_agent_settings):
                bot, error = self._create_bot(voice_agent_settings)
                self.assertIsNone(error)
                self.assertTrue(bot.should_launch_webpage_streamer())
                self._assert_shown(bot, *shown)

    def test_create_bot_validates_each_url_when_both_are_provided(self):
        for field in ("url", "screenshare_url"):
            with self.subTest(field=field):
                bot, error = self._create_bot({"url": self.WEBCAM_URL, "screenshare_url": self.SCREENSHARE_URL, field: "http://example.com"})
                self.assertIsNone(bot)
                self.assertIn(field, error["voice_agent_settings"])

    def test_patch(self):
        bot, _ = self._create_bot({"reserve_resources": True})
        bot.state = BotStates.JOINED_RECORDING
        bot.save()

        for data, shown in (
            ({"url": self.WEBCAM_URL, "screenshare_url": self.SCREENSHARE_URL}, (self.WEBCAM_URL, "webcam", self.SCREENSHARE_URL)),
            # An empty request changes nothing
            ({}, (self.WEBCAM_URL, "webcam", self.SCREENSHARE_URL)),
            # Providing only one of them turns off the other one
            ({"screenshare_url": self.SCREENSHARE_URL}, (self.SCREENSHARE_URL, "screenshare", None)),
            ({"url": self.WEBCAM_URL}, (self.WEBCAM_URL, "webcam", None)),
            # An empty string turns it off, whether or not the other one is provided
            ({"url": self.WEBCAM_URL, "screenshare_url": ""}, (self.WEBCAM_URL, "webcam", None)),
            ({"url": "", "screenshare_url": self.SCREENSHARE_URL}, (self.SCREENSHARE_URL, "screenshare", None)),
            ({"screenshare_url": ""}, (None, None, None)),
            # keep_existing leaves the one that isn't provided as it is
            ({"url": self.WEBCAM_URL, "keep_existing": True}, (self.WEBCAM_URL, "webcam", None)),
            ({"screenshare_url": self.SCREENSHARE_URL, "keep_existing": True}, (self.WEBCAM_URL, "webcam", self.SCREENSHARE_URL)),
            ({"keep_existing": True}, (self.WEBCAM_URL, "webcam", self.SCREENSHARE_URL)),
            ({"url": "", "keep_existing": True}, (self.SCREENSHARE_URL, "screenshare", None)),
            ({"url": self.WEBCAM_URL, "keep_existing": True}, (self.WEBCAM_URL, "webcam", self.SCREENSHARE_URL)),
            ({"screenshare_url": "", "keep_existing": True}, (self.WEBCAM_URL, "webcam", None)),
            ({"screenshare_url": self.SCREENSHARE_URL, "keep_existing": False}, (self.SCREENSHARE_URL, "screenshare", None)),
        ):
            with self.subTest(data=data):
                _, error = patch_bot_voice_agent_settings(bot, data)
                self.assertIsNone(error)
                self._assert_shown(bot, *shown)
                self.assertNotIn("keep_existing", bot.settings["voice_agent_settings"])


class TestConcurrentBotLimit(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Organization")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    @patch("bots.models.Project.concurrent_bots_limit")
    def test_validate_bot_concurrency_limit_under_limit(self, mock_limit):
        """Test that validation passes when under the concurrent bot limit."""
        mock_limit.return_value = 5

        # Create a few bots in in-meeting states (under the mocked limit)
        for i in range(4):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/test-{i}",
                name=f"Test Bot {i}",
                state=BotStates.JOINED_RECORDING,
            )

        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNone(error)
        mock_limit.assert_called_once()

    @patch("bots.models.Project.concurrent_bots_limit")
    def test_validate_bot_concurrency_limit_at_limit(self, mock_limit):
        """Test that validation fails when at the concurrent bot limit."""
        mock_limit.return_value = 3

        # Create bots equal to the mocked limit
        for i in range(3):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/test-{i}",
                name=f"Test Bot {i}",
                state=BotStates.JOINED_RECORDING,
            )

        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNotNone(error)
        self.assertEqual(error["error"], "You have exceeded the maximum number of concurrent bots (3) for your account. Please reach out to customer support to increase the limit.")
        mock_limit.assert_called_once()

    @patch("bots.models.Project.concurrent_bots_limit")
    def test_only_in_meeting_bots_count_toward_limit(self, mock_limit):
        """Test that only bots in in-meeting states count toward the concurrent limit."""
        mock_limit.return_value = 5

        # Create 3 bots in in-meeting states
        in_meeting_states = [
            BotStates.JOINING,
            BotStates.JOINED_NOT_RECORDING,
            BotStates.JOINED_RECORDING,
        ]

        for i, state in enumerate(in_meeting_states):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/in-meeting-{i}",
                name=f"In Meeting Bot {i}",
                state=state,
            )

        # Create 3 bots in pre-meeting states (should not count)
        pre_meeting_states = [BotStates.READY, BotStates.SCHEDULED, BotStates.STAGED]
        for i, state in enumerate(pre_meeting_states):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/pre-meeting-{i}",
                name=f"Pre Meeting Bot {i}",
                state=state,
            )

        # Create 3 bots in post-meeting states (should not count)
        post_meeting_states = [BotStates.FATAL_ERROR, BotStates.ENDED, BotStates.DATA_DELETED]
        for i, state in enumerate(post_meeting_states):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/post-meeting-{i}",
                name=f"Post Meeting Bot {i}",
                state=state,
            )

        # Should pass validation because only 3 bots are in in-meeting states (under limit of 5)
        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNone(error)

        # Verify the counts
        active_bots_count = Bot.objects.filter(project=self.project).filter(BotEventManager.get_in_meeting_states_q_filter()).count()
        self.assertEqual(active_bots_count, 3)

        total_bots_count = Bot.objects.filter(project=self.project).count()
        self.assertEqual(total_bots_count, 9)
        mock_limit.assert_called_once()

    @patch("bots.models.Project.concurrent_bots_limit")
    def test_scheduled_bots_dont_count_toward_limit(self, mock_limit):
        """Test that scheduled bots specifically don't count toward the limit."""
        mock_limit.return_value = 3

        # Create 5 scheduled bots (more than the limit)
        future_time = timezone.now() + timedelta(hours=1)
        for i in range(5):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/scheduled-{i}",
                name=f"Scheduled Bot {i}",
                state=BotStates.SCHEDULED,
                join_at=future_time,
            )

        # Should pass validation because scheduled bots don't count
        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNone(error)

        # Add 2 bots in in-meeting states - should still pass (under limit of 3)
        for i in range(2):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/active-bot-{i}",
                name=f"Active Bot {i}",
                state=BotStates.JOINED_RECORDING,
            )

        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNone(error)
        mock_limit.assert_called()

    @patch("bots.models.Project.concurrent_bots_limit")
    def test_different_projects_have_separate_limits(self, mock_limit):
        """Test that different projects have separate concurrent bot limits."""
        mock_limit.return_value = 2

        # Create a second project
        organization2 = Organization.objects.create(name="Test Organization 2")
        project2 = Project.objects.create(name="Test Project 2", organization=organization2)

        # Fill up the first project to the limit
        for i in range(2):
            Bot.objects.create(
                project=self.project,
                meeting_url=f"https://meet.google.com/project1-{i}",
                name=f"Project 1 Bot {i}",
                state=BotStates.JOINED_RECORDING,
            )

        # First project should be at limit
        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNotNone(error)

        # Second project should still allow bots (no bots created yet)
        error = validate_bot_concurrency_limit(project2)
        self.assertIsNone(error)

        # Create a bot in the second project - should succeed
        bot, error = create_bot(
            data={"meeting_url": "https://meet.google.com/project2-bot", "bot_name": "Project 2 Bot"},
            source=BotCreationSource.API,
            project=project2,
        )

        self.assertIsNotNone(bot)
        self.assertIsNone(error)
        mock_limit.assert_called()

    @override_settings(CONCURRENT_BOTS_LIMIT=7)
    def test_concurrent_bots_limit_falls_back_to_setting_when_override_is_null(self):
        """When the per-project override is null, the global setting is used."""
        self.assertIsNone(self.project.concurrent_bots_limit_override)
        self.assertEqual(self.project.concurrent_bots_limit(), 7)

    @override_settings(CONCURRENT_BOTS_LIMIT=7)
    def test_concurrent_bots_limit_uses_override_when_set(self):
        """When the per-project override is set, it takes precedence over the setting."""
        self.project.concurrent_bots_limit_override = 2
        self.project.save()
        self.assertEqual(self.project.concurrent_bots_limit(), 2)

    @override_settings(CONCURRENT_BOTS_LIMIT=100)
    def test_validate_bot_concurrency_limit_uses_project_override(self):
        """Validation should enforce the per-project override rather than the global setting."""
        self.project.concurrent_bots_limit_override = 2
        self.project.save()

        # Under the override limit of 2 -> passes
        Bot.objects.create(
            project=self.project,
            meeting_url="https://meet.google.com/override-0",
            name="Override Bot 0",
            state=BotStates.JOINED_RECORDING,
        )
        self.assertIsNone(validate_bot_concurrency_limit(self.project))

        # At the override limit of 2 -> fails (even though global setting is 100)
        Bot.objects.create(
            project=self.project,
            meeting_url="https://meet.google.com/override-1",
            name="Override Bot 1",
            state=BotStates.JOINED_RECORDING,
        )
        error = validate_bot_concurrency_limit(self.project)
        self.assertIsNotNone(error)
        self.assertEqual(error["error"], "You have exceeded the maximum number of concurrent bots (2) for your account. Please reach out to customer support to increase the limit.")
