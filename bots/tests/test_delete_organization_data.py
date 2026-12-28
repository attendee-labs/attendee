from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from accounts.models import Organization, User
from bots.models import ApiKey, AsyncTranscription, Bot, BotChatMessageRequest, BotChatMessageToOptions, BotEvent, BotEventTypes, BotMediaRequest, BotMediaRequestMediaTypes, BotStates, Calendar, Credentials, Project, Recording, RecordingStates, ThirdPartyTranscriptionJob, TranscriptionProviders, WebhookSubscription


class DeleteOrganizationDataCommandTestCase(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Org")
        self.project = Project.objects.create(organization=self.organization, name="Test Project")
        self.bot = Bot.objects.create(project=self.project, name="Test Bot", meeting_url="https://test.com/meeting", state=BotStates.ENDED)
        Credentials.objects.create(project=self.project, credential_type=Credentials.CredentialTypes.DEEPGRAM)
        WebhookSubscription.objects.create(project=self.project, url="https://example.com/webhook")
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password", first_name="Test", last_name="User", organization=self.organization)
        ApiKey.create(project=self.project, name="Test Key", created_by=self.user)
        EmailAddress.objects.create(user=self.user, email="test@example.com", verified=True, primary=True)
        SocialAccount.objects.create(user=self.user, provider="google", uid="google-uid")

    def test_deletes_organization_data(self):
        call_command("delete_organization_data", self.organization.id)

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.DATA_DELETED)
        self.assertFalse(ApiKey.objects.filter(project=self.project).exists())
        self.assertFalse(Credentials.objects.filter(project=self.project).exists())
        self.assertFalse(WebhookSubscription.objects.filter(project=self.project).exists())

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")
        self.assertEqual(self.user.last_name, "")
        self.assertRegex(self.user.email, r"^deleted-[0-9a-f-]{36}@example\.invalid$")
        self.assertFalse(self.user.is_active)
        self.assertFalse(self.user.has_usable_password())
        self.assertFalse(EmailAddress.objects.filter(user=self.user).exists())
        self.assertFalse(SocialAccount.objects.filter(user=self.user).exists())

        self.organization.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.organization.name, f"Deleted organization {self.organization.id}")
        self.assertEqual(self.project.name, f"Deleted project {self.project.id}")

    def test_strips_identifying_bot_data(self):
        self.bot.meeting_uuid = "meeting-uuid"
        self.bot.metadata = {"customer": "acme"}
        self.bot.settings = {"recording_settings": {"format": "mp4"}}
        self.bot.deduplication_key = "dedupe-key"
        self.bot.first_heartbeat_timestamp = 1000
        self.bot.last_heartbeat_timestamp = 4600
        self.bot.save()
        already_deleted_bot = Bot.objects.create(project=self.project, name="Old Bot", meeting_url="https://test.com/old", metadata={"customer": "acme"}, state=BotStates.DATA_DELETED)

        BotMediaRequest.objects.create(bot=self.bot, text_to_speak="Hello everyone", media_type=BotMediaRequestMediaTypes.AUDIO)
        BotChatMessageRequest.objects.create(bot=already_deleted_bot, to=BotChatMessageToOptions.SPECIFIC_USER, to_user_uuid="participant1", message="Hello!")
        recording = Recording.objects.create(bot=already_deleted_bot, recording_type=1, transcription_type=1, state=RecordingStates.COMPLETE)
        AsyncTranscription.objects.create(recording=recording, settings={"transcription_settings": {"deepgram": {"keyterms": ["Alice"]}}})
        ThirdPartyTranscriptionJob.objects.create(recording=recording, provider=TranscriptionProviders.ELEVENLABS, provider_job_id="job-123", provider_job_data={"transcription_id": "transcription-456"})
        event = BotEvent.objects.create(
            bot=self.bot,
            old_state=BotStates.LEAVING,
            new_state=BotStates.ENDED,
            event_type=BotEventTypes.BOT_LEFT_MEETING,
            metadata={"bot_duration_seconds": 3600, "credits_consumed": 1.0, "rtmp_destination_url": "rtmp://example.com/live/secret-key", "remover_name": "Alice", "error": "Something about Alice"},
        )
        old_event = BotEvent.objects.create(bot=already_deleted_bot, old_state=BotStates.READY, new_state=BotStates.JOINING, event_type=BotEventTypes.JOIN_REQUESTED, metadata={"source": "api", "error": "Something"})

        call_command("delete_organization_data", self.organization.id)

        for bot in (self.bot, already_deleted_bot):
            bot.refresh_from_db()
            self.assertEqual(bot.state, BotStates.DATA_DELETED)
            self.assertEqual(bot.name, "")
            self.assertEqual(bot.meeting_url, "")
            self.assertIsNone(bot.meeting_uuid)
            self.assertIsNone(bot.metadata)
            self.assertEqual(bot.settings, {})
            self.assertIsNone(bot.deduplication_key)

        self.assertEqual(self.bot.bot_duration_seconds(), 3600)
        self.assertFalse(BotMediaRequest.objects.filter(bot__project=self.project).exists())
        self.assertFalse(BotChatMessageRequest.objects.filter(bot__project=self.project).exists())
        self.assertFalse(AsyncTranscription.objects.filter(recording=recording).exists())
        self.assertFalse(ThirdPartyTranscriptionJob.objects.filter(recording=recording).exists())

        event.refresh_from_db()
        self.assertEqual(event.metadata, {})
        self.assertEqual(event.new_state, BotStates.ENDED)
        old_event.refresh_from_db()
        self.assertEqual(old_event.metadata, {})

    def test_leaves_other_organizations_untouched(self):
        other_organization = Organization.objects.create(name="Other Org")
        other_project = Project.objects.create(organization=other_organization, name="Other Project")
        other_bot = Bot.objects.create(project=other_project, name="Other Bot", meeting_url="https://test.com/other", metadata={"customer": "other"}, state=BotStates.ENDED)
        other_event = BotEvent.objects.create(bot=other_bot, old_state=BotStates.READY, new_state=BotStates.JOINING, event_type=BotEventTypes.JOIN_REQUESTED, metadata={"source": "api"})
        BotMediaRequest.objects.create(bot=other_bot, text_to_speak="Hello everyone", media_type=BotMediaRequestMediaTypes.AUDIO)
        BotChatMessageRequest.objects.create(bot=other_bot, to=BotChatMessageToOptions.SPECIFIC_USER, to_user_uuid="participant1", message="Hello!")
        other_recording = Recording.objects.create(bot=other_bot, recording_type=1, transcription_type=1, state=RecordingStates.COMPLETE)
        AsyncTranscription.objects.create(recording=other_recording)
        ThirdPartyTranscriptionJob.objects.create(recording=other_recording, provider=TranscriptionProviders.ELEVENLABS, provider_job_id="other-job")
        Credentials.objects.create(project=other_project, credential_type=Credentials.CredentialTypes.DEEPGRAM)
        WebhookSubscription.objects.create(project=other_project, url="https://example.com/other-webhook")
        other_user = User.objects.create_user(username="otheruser", email="other@example.com", password="password", first_name="Other", last_name="User", organization=other_organization)
        ApiKey.create(project=other_project, name="Other Key", created_by=other_user)
        EmailAddress.objects.create(user=other_user, email="other@example.com", verified=True, primary=True)
        SocialAccount.objects.create(user=other_user, provider="google", uid="other-google-uid")

        call_command("delete_organization_data", self.organization.id)

        other_bot.refresh_from_db()
        self.assertEqual(other_bot.state, BotStates.ENDED)
        self.assertEqual(other_bot.name, "Other Bot")
        self.assertEqual(other_bot.meeting_url, "https://test.com/other")
        self.assertEqual(other_bot.metadata, {"customer": "other"})
        other_event.refresh_from_db()
        self.assertEqual(other_event.metadata, {"source": "api"})
        self.assertTrue(BotMediaRequest.objects.filter(bot=other_bot).exists())
        self.assertTrue(BotChatMessageRequest.objects.filter(bot=other_bot).exists())
        self.assertTrue(AsyncTranscription.objects.filter(recording=other_recording).exists())
        self.assertTrue(ThirdPartyTranscriptionJob.objects.filter(recording=other_recording).exists())
        self.assertTrue(ApiKey.objects.filter(project=other_project).exists())
        self.assertTrue(Credentials.objects.filter(project=other_project).exists())
        self.assertTrue(WebhookSubscription.objects.filter(project=other_project).exists())

        other_user.refresh_from_db()
        self.assertEqual(other_user.email, "other@example.com")
        self.assertTrue(other_user.is_active)
        self.assertTrue(EmailAddress.objects.filter(user=other_user).exists())
        self.assertTrue(SocialAccount.objects.filter(user=other_user).exists())

        other_organization.refresh_from_db()
        other_project.refresh_from_db()
        self.assertEqual(other_organization.name, "Other Org")
        self.assertEqual(other_project.name, "Other Project")

    def test_dry_run_makes_no_changes(self):
        call_command("delete_organization_data", self.organization.id, "--dry-run")

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.ENDED)
        self.assertTrue(ApiKey.objects.filter(project=self.project).exists())
        self.assertTrue(Credentials.objects.filter(project=self.project).exists())
        self.assertTrue(WebhookSubscription.objects.filter(project=self.project).exists())

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Test")
        self.assertEqual(self.user.last_name, "User")
        self.assertEqual(self.user.email, "test@example.com")
        self.assertTrue(self.user.is_active)
        self.assertTrue(self.user.check_password("password"))
        self.assertTrue(EmailAddress.objects.filter(user=self.user).exists())
        self.assertTrue(SocialAccount.objects.filter(user=self.user).exists())

        self.organization.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.organization.name, "Test Org")
        self.assertEqual(self.project.name, "Test Project")

    def test_raises_if_bot_is_still_running(self):
        self.bot.state = BotStates.JOINED_RECORDING
        self.bot.save()

        with self.assertRaises(CommandError):
            call_command("delete_organization_data", self.organization.id)

        self.assertTrue(ApiKey.objects.filter(project=self.project).exists())

    def test_raises_if_project_has_unsupported_data(self):
        Calendar.objects.create(project=self.project, platform="google", client_id="client_id")

        with self.assertRaises(CommandError):
            call_command("delete_organization_data", self.organization.id)

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.ENDED)
