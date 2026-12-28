import uuid
from unittest.mock import PropertyMock, patch

from django.core.files.base import ContentFile
from django.db import connection
from django.test import Client, TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from rest_framework import status

from bots.models import ApiKey, AudioChunk, Bot, BotChatMessageRequest, BotChatMessageToOptions, BotDebugScreenshot, BotEvent, BotEventTypes, BotStates, ChatMessage, ChatMessageToOptions, Organization, Participant, ParticipantEvent, ParticipantEventTypes, Project, Recording, RecordingStates, Utterance, WebhookDeliveryAttempt, WebhookSubscription, WebhookTriggerTypes


def mock_file_field_delete_sets_name_to_none(instance, save=True):
    """
    A side_effect function for mocking FieldFile.delete.
    Sets the FieldFile's name to None and saves the parent model instance.
    """
    # 'instance' here is the FieldFile instance being deleted
    instance.name = None
    if save:
        # instance.instance refers to the model instance (e.g., Recording)
        # that owns this FieldFile.
        instance.instance.save()


def mock_file_field_save(instance, name, content, save=True):
    """
    A side_effect function for mocking FieldFile.save.
    Sets the FieldFile's name to the provided name and saves the parent model instance.
    """
    # 'instance' here is the FieldFile instance being saved
    instance.name = name
    if save:
        # instance.instance refers to the model instance (e.g., Recording)
        # that owns this FieldFile.
        instance.instance.save()


class TestBotDataDeletion(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings_override = override_settings(AWS_RECORDING_STORAGE_BUCKET_NAME="test-bucket")
        cls.settings_override.enable()

    def setUp(self):
        # Setup patches
        self.bucket_mock_patch = patch("storages.backends.s3boto3.S3Boto3Storage.bucket", new_callable=PropertyMock)
        self.delete_patch = patch("django.db.models.fields.files.FieldFile.delete", autospec=True)
        self.save_patch = patch("django.db.models.fields.files.FieldFile.save", autospec=True)

        # Start patches
        self.bucket_mock = self.bucket_mock_patch.start()
        self.delete_mock = self.delete_patch.start()
        self.save_mock = self.save_patch.start()

        # Set side effects
        self.deleted_file_names = []

        def track_deleted_file_names(instance, save=True):
            self.deleted_file_names.append(instance.name)
            mock_file_field_delete_sets_name_to_none(instance, save=save)

        self.delete_mock.side_effect = track_deleted_file_names
        self.save_mock.side_effect = mock_file_field_save

        # Create test organization
        self.organization = Organization.objects.create(name="Test Org")

        # Create test project
        self.project = Project.objects.create(organization=self.organization, name="Test Project")

        # Create two test bots
        self.bot1 = Bot.objects.create(project=self.project, name="Bot One", meeting_url="https://test.com/meeting1", state=BotStates.ENDED)

        self.bot2 = Bot.objects.create(project=self.project, name="Bot Two", meeting_url="https://test.com/meeting2", state=BotStates.ENDED)

        # Create participants for each bot
        self.participant1 = Participant.objects.create(bot=self.bot1, uuid="participant1", full_name="Test Participant 1")

        self.participant2 = Participant.objects.create(bot=self.bot2, uuid="participant2", full_name="Test Participant 2")

        # Create webhook subscriptions for each bot
        self.webhook_subscription1 = WebhookSubscription.objects.create(project=self.project, bot=self.bot1, url="https://test.com/webhook1", triggers=[WebhookTriggerTypes.BOT_STATE_CHANGE])
        self.webhook_subscription2 = WebhookSubscription.objects.create(project=self.project, bot=self.bot2, url="https://test.com/webhook2", triggers=[WebhookTriggerTypes.BOT_STATE_CHANGE])
        self.project_webhook_subscription = WebhookSubscription.objects.create(project=self.project, url="https://test.com/project_webhook", triggers=[WebhookTriggerTypes.BOT_STATE_CHANGE])

        # Create webhook delivery attempts for each bot
        self.webhook_delivery_attempt1 = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE, idempotency_key=uuid.uuid4(), webhook_subscription=self.webhook_subscription1, bot=self.bot1, payload={"test": "test"})
        self.webhook_delivery_attempt2 = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE, idempotency_key=uuid.uuid4(), webhook_subscription=self.webhook_subscription2, bot=self.bot2, payload={"test": "test"})
        self.sensitive_webhook_delivery_attempt1 = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE, idempotency_key=uuid.uuid4(), webhook_subscription=self.webhook_subscription1, bot=self.bot1, payload={"test": "test"})
        self.sensitive_webhook_delivery_attempt2 = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE, idempotency_key=uuid.uuid4(), webhook_subscription=self.webhook_subscription2, bot=self.bot2, payload={"test": "test"})

        self.project_webhook_delivery_attempt = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE, idempotency_key=uuid.uuid4(), webhook_subscription=self.project_webhook_subscription, bot=self.bot1, payload={"test": "test"})
        self.project_webhook_delivery_attempt2 = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE, idempotency_key=uuid.uuid4(), webhook_subscription=self.project_webhook_subscription, bot=self.bot2, payload={"test": "test"})
        self.project_sensitive_webhook_delivery_attempt = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE, idempotency_key=uuid.uuid4(), webhook_subscription=self.project_webhook_subscription, bot=self.bot1, payload={"test": "test"})
        self.project_sensitive_webhook_delivery_attempt2 = WebhookDeliveryAttempt.objects.create(webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE, idempotency_key=uuid.uuid4(), webhook_subscription=self.project_webhook_subscription, bot=self.bot2, payload={"test": "test"})

        # Create participant events for each participant
        self.participant_event1 = ParticipantEvent.objects.create(participant=self.participant1, event_type=ParticipantEventTypes.JOIN, timestamp_ms=1000)
        self.participant_event2 = ParticipantEvent.objects.create(participant=self.participant2, event_type=ParticipantEventTypes.JOIN, timestamp_ms=1000)
        self.participant_event3 = ParticipantEvent.objects.create(participant=self.participant1, event_type=ParticipantEventTypes.LEAVE, timestamp_ms=1000)
        self.participant_event4 = ParticipantEvent.objects.create(participant=self.participant2, event_type=ParticipantEventTypes.LEAVE, timestamp_ms=1000)

        # Create recordings for each bot
        self.recording1 = Recording.objects.create(bot=self.bot1, recording_type=1, transcription_type=1, state=RecordingStates.COMPLETE)
        # Add a file to the recording
        self.recording1.file.save("test1.mp4", ContentFile(b"test content 1"))

        self.recording2 = Recording.objects.create(bot=self.bot2, recording_type=1, transcription_type=1, state=RecordingStates.COMPLETE)
        # Add a file to the recording
        self.recording2.file.save("test2.mp4", ContentFile(b"test content 2"))

        # Create audio chunks and utterances for each recording
        self.audio_chunk1 = AudioChunk.objects.create(recording=self.recording1, participant=self.participant1, audio_blob=b"test audio 1", timestamp_ms=1000, duration_ms=500, sample_rate=16000)
        self.audio_chunk2 = AudioChunk.objects.create(recording=self.recording2, participant=self.participant2, audio_blob=b"test audio 2", timestamp_ms=1000, duration_ms=500, sample_rate=16000)
        self.utterance1 = Utterance.objects.create(recording=self.recording1, participant=self.participant1, audio_chunk=self.audio_chunk1, timestamp_ms=1000, duration_ms=500)
        self.utterance2 = Utterance.objects.create(recording=self.recording2, participant=self.participant2, audio_chunk=self.audio_chunk2, timestamp_ms=1000, duration_ms=500)

        # Create chat messages for each bot
        self.chat_message1 = ChatMessage.objects.create(bot=self.bot1, to=ChatMessageToOptions.ONLY_BOT, participant=self.participant1, text="Hello, world!", timestamp=1000)
        self.chat_message2 = ChatMessage.objects.create(bot=self.bot2, to=ChatMessageToOptions.EVERYONE, participant=self.participant2, text="Hello, world!", timestamp=1000)

        # Create chat message requests for each bot
        self.chat_message_request1 = BotChatMessageRequest.objects.create(bot=self.bot1, to=BotChatMessageToOptions.SPECIFIC_USER, to_user_uuid="participant1", message="Hello, participant 1!")
        self.chat_message_request2 = BotChatMessageRequest.objects.create(bot=self.bot2, to=BotChatMessageToOptions.SPECIFIC_USER, to_user_uuid="participant2", message="Hello, participant 2!")

        # Create bot events and debug screenshots for each bot
        self.event1 = BotEvent.objects.create(bot=self.bot1, old_state=BotStates.ENDED, new_state=BotStates.ENDED, event_type=BotEventTypes.BOT_JOINED_MEETING)
        self.event2 = BotEvent.objects.create(bot=self.bot2, old_state=BotStates.ENDED, new_state=BotStates.ENDED, event_type=BotEventTypes.BOT_JOINED_MEETING)

        # Create debug screenshots for each event
        self.screenshot1 = BotDebugScreenshot.objects.create(bot_event=self.event1)
        self.screenshot1.file.save("test1.png", ContentFile(b"test screenshot 1"))

        self.screenshot2 = BotDebugScreenshot.objects.create(bot_event=self.event2)
        self.screenshot2.file.save("test2.png", ContentFile(b"test screenshot 2"))

    def tearDown(self):
        # Stop all patches
        self.save_patch.stop()
        self.delete_patch.stop()
        self.bucket_mock_patch.stop()

    def test_delete_data_deletes_specific_bot_data_only(self):
        """Test that deleting data for one bot doesn't affect other bots"""
        # Verify initial state
        self.assertEqual(Bot.objects.count(), 2)
        self.assertEqual(Participant.objects.count(), 2)
        self.assertEqual(Recording.objects.count(), 2)
        self.assertEqual(AudioChunk.objects.count(), 2)
        self.assertEqual(Utterance.objects.count(), 2)
        self.assertEqual(BotDebugScreenshot.objects.count(), 2)
        self.assertEqual(WebhookSubscription.objects.count(), 3)
        self.assertEqual(WebhookDeliveryAttempt.objects.count(), 8)
        self.assertEqual(WebhookDeliveryAttempt.objects.filter(bot=self.bot1, webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE).count(), 2)

        # Delete data for bot1
        self.bot1.delete_data()

        # Verify bot1's data is deleted
        self.assertEqual(Participant.objects.filter(bot=self.bot1).count(), 0)
        self.assertEqual(AudioChunk.objects.filter(recording__bot=self.bot1).count(), 0)
        self.assertEqual(Utterance.objects.filter(recording__bot=self.bot1).count(), 0)
        self.assertEqual(ChatMessage.objects.filter(bot=self.bot1).count(), 0)
        self.assertEqual(BotChatMessageRequest.objects.filter(bot=self.bot1).count(), 0)
        self.assertEqual(BotDebugScreenshot.objects.filter(bot_event__bot=self.bot1).count(), 0)
        self.assertIn(self.screenshot1.file.name, self.deleted_file_names)
        self.assertNotIn(self.screenshot2.file.name, self.deleted_file_names)
        self.assertEqual(ParticipantEvent.objects.filter(participant__bot=self.bot1).count(), 0)
        self.assertEqual(WebhookDeliveryAttempt.objects.filter(bot=self.bot1, webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE).count(), 3)
        self.assertEqual(WebhookDeliveryAttempt.objects.filter(bot=self.bot1, webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE).count(), 0)

        # Verify project level webhook subscription still exists
        self.assertEqual(WebhookSubscription.objects.filter(project=self.project, bot__isnull=True).count(), 1)

        # Verify bot1's webhook subscription still exists
        self.assertEqual(WebhookSubscription.objects.filter(bot=self.bot1).count(), 1)

        # Verify bot2's data is still intact
        self.assertEqual(Participant.objects.filter(bot=self.bot2).count(), 1)
        self.assertEqual(Recording.objects.filter(bot=self.bot2).count(), 1)
        self.assertEqual(AudioChunk.objects.filter(recording__bot=self.bot2).count(), 1)
        self.assertEqual(Utterance.objects.filter(recording__bot=self.bot2).count(), 1)
        self.assertEqual(ChatMessage.objects.filter(bot=self.bot2).count(), 1)
        self.assertEqual(BotChatMessageRequest.objects.filter(bot=self.bot2).count(), 1)
        self.assertEqual(BotDebugScreenshot.objects.filter(bot_event__bot=self.bot2).count(), 1)
        self.assertEqual(ParticipantEvent.objects.filter(participant__bot=self.bot2).count(), 2)
        self.assertEqual(WebhookSubscription.objects.filter(bot=self.bot2).count(), 1)
        self.assertEqual(WebhookDeliveryAttempt.objects.filter(bot=self.bot2, webhook_trigger_type=WebhookTriggerTypes.BOT_STATE_CHANGE).count(), 2)
        self.assertEqual(WebhookDeliveryAttempt.objects.filter(bot=self.bot2, webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE).count(), 2)

        # Verify bot2's state is still ENDED
        self.bot2.refresh_from_db()
        self.assertEqual(self.bot2.state, BotStates.ENDED)

        # Verify bot1's state changed to DATA_DELETED
        self.bot1.refresh_from_db()
        self.assertEqual(self.bot1.state, BotStates.DATA_DELETED)

        # Verify event was created
        event = self.bot1.bot_events.filter(event_type=BotEventTypes.DATA_DELETED).first()
        self.assertIsNotNone(event)
        self.assertEqual(event.old_state, BotStates.ENDED)
        self.assertEqual(event.new_state, BotStates.DATA_DELETED)

    def test_delete_data_wipes_sensitive_metadata_from_bot_events_and_state_change_webhooks(self):
        """Test that data deletion strips personal data from the records it keeps"""
        sensitive_metadata = {
            "remover_name": "Test Participant 1",
            "remover_uuid": "participant1",
            "remover_user_uuid": "user1",
            "remover_is_host": True,
            "not_sensitive": "keep me",
        }

        self.event1.metadata = sensitive_metadata
        self.event1.save()
        self.event2.metadata = sensitive_metadata
        self.event2.save()

        self.webhook_delivery_attempt1.payload = {"event_type": "bot.state_change", "event_metadata": sensitive_metadata}
        self.webhook_delivery_attempt1.save()
        self.webhook_delivery_attempt2.payload = {"event_type": "bot.state_change", "event_metadata": sensitive_metadata}
        self.webhook_delivery_attempt2.save()

        self.bot1.delete_data()

        # Verify bot1's sensitive metadata is gone but the rest of the metadata is kept
        self.event1.refresh_from_db()
        self.assertEqual(self.event1.metadata, {"not_sensitive": "keep me"})

        self.webhook_delivery_attempt1.refresh_from_db()
        self.assertEqual(self.webhook_delivery_attempt1.payload, {"event_type": "bot.state_change", "event_metadata": {"not_sensitive": "keep me"}})

        # Verify bot2's metadata is untouched
        self.event2.refresh_from_db()
        self.assertEqual(self.event2.metadata, sensitive_metadata)

        self.webhook_delivery_attempt2.refresh_from_db()
        self.assertEqual(self.webhook_delivery_attempt2.payload, {"event_type": "bot.state_change", "event_metadata": sensitive_metadata})

    def test_delete_data_leaves_webhook_payloads_without_event_metadata_alone(self):
        """Test that a payload that isn't shaped like a bot state change payload survives data deletion unchanged"""
        self.bot1.delete_data()

        self.webhook_delivery_attempt1.refresh_from_db()
        self.assertEqual(self.webhook_delivery_attempt1.payload, {"test": "test"})

    def test_delete_data_invalid_state(self):
        """Test that delete_data raises an error if bot is not in a valid state"""
        # Change bot state to one that's not valid for data deletion
        self.bot1.state = BotStates.JOINED_RECORDING
        self.bot1.save()

        # Verify delete_data raises ValueError
        with self.assertRaises(ValueError):
            self.bot1.delete_data()

        # Verify no data was deleted
        self.assertEqual(Participant.objects.filter(bot=self.bot1).count(), 1)
        self.assertEqual(AudioChunk.objects.filter(recording__bot=self.bot1).count(), 1)
        self.assertEqual(Utterance.objects.filter(recording__bot=self.bot1).count(), 1)

    def test_delete_data_multiple_recordings(self):
        """Test that delete_data deletes data from multiple recordings"""
        # Create another recording for bot1
        recording1b = Recording.objects.create(bot=self.bot1, recording_type=1, transcription_type=1, state=RecordingStates.COMPLETE)
        recording1b.file.save("test1b.mp4", ContentFile(b"test content 1b"))

        # Create utterance for the new recording
        audio_chunk1b = AudioChunk.objects.create(recording=recording1b, participant=self.participant1, audio_blob=b"test audio 1b", timestamp_ms=2000, duration_ms=500, sample_rate=16000)
        Utterance.objects.create(recording=recording1b, participant=self.participant1, audio_chunk=audio_chunk1b, timestamp_ms=2000, duration_ms=500)

        # Initial count
        self.assertEqual(Recording.objects.filter(bot=self.bot1).count(), 2)
        self.assertEqual(AudioChunk.objects.filter(recording__bot=self.bot1).count(), 2)
        self.assertEqual(Utterance.objects.filter(recording__bot=self.bot1).count(), 2)
        self.assertEqual(AudioChunk.objects.filter(participant__bot=self.bot1).count(), 2)

        # Delete data for bot1
        self.bot1.delete_data()

        # Verify all of bot1's data is deleted
        self.assertEqual(AudioChunk.objects.filter(recording__bot=self.bot1).count(), 0)
        self.assertEqual(Utterance.objects.filter(recording__bot=self.bot1).count(), 0)
        self.assertEqual(AudioChunk.objects.filter(participant__bot=self.bot1).count(), 0)

        # Verify recording files are deleted but records still exist
        self.bot1.refresh_from_db()
        self.assertEqual(Recording.objects.filter(bot=self.bot1).count(), 2)

        # Check files are deleted
        for recording in Recording.objects.filter(bot=self.bot1):
            self.assertFalse(recording.file)

    def test_delete_data_does_not_load_audio_blobs(self):
        """Test that deleting a bot's data never selects the audio chunk audio_blob column"""
        for i in range(5):
            audio_chunk = AudioChunk.objects.create(recording=self.recording1, participant=self.participant1, audio_blob=b"test audio", timestamp_ms=2000 + i, duration_ms=500, sample_rate=16000)
            Utterance.objects.create(recording=self.recording1, participant=self.participant1, audio_chunk=audio_chunk, timestamp_ms=2000 + i, duration_ms=500)

        with CaptureQueriesContext(connection) as captured_queries:
            self.bot1.delete_data()

        self.assertEqual(AudioChunk.objects.filter(recording=self.recording1).count(), 0)
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording2).count(), 1)
        for query in captured_queries.captured_queries:
            self.assertNotIn('"bots_audiochunk"."audio_blob"', query["sql"])

    def test_fatal_error_to_data_deleted_transition(self):
        """Test that a bot in FATAL_ERROR state can transition to DATA_DELETED"""
        # Change bot state to FATAL_ERROR
        self.bot1.state = BotStates.FATAL_ERROR
        self.bot1.save()

        # Delete data
        self.bot1.delete_data()

        # Verify state changed to DATA_DELETED
        self.bot1.refresh_from_db()
        self.assertEqual(self.bot1.state, BotStates.DATA_DELETED)

    def test_delete_transcript_deletes_specific_bot_utterances_only(self):
        """Test that DELETE /transcript only deletes utterances for the specified bot"""
        # Create API key for the project
        api_key, api_key_plain = ApiKey.create(project=self.project, name="Test API Key", created_by=None)

        # Set recordings as default recordings (required by the endpoint)
        self.recording1.is_default_recording = True
        self.recording1.save()
        self.recording2.is_default_recording = True
        self.recording2.save()

        # Add transcriptions to utterances so they are considered transcript entries
        self.utterance1.transcription = {"transcript": "Hello from bot 1"}
        self.utterance1.save()
        self.utterance2.transcription = {"transcript": "Hello from bot 2"}
        self.utterance2.save()

        # Verify initial state
        self.assertEqual(Utterance.objects.filter(recording=self.recording1).count(), 1)
        self.assertEqual(Utterance.objects.filter(recording=self.recording2).count(), 1)

        # Make DELETE request for bot1's transcript
        client = Client()
        response = client.delete(
            f"/api/v1/bots/{self.bot1.object_id}/transcript",
            HTTP_AUTHORIZATION=f"Token {api_key_plain}",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify bot1's utterances are deleted
        self.assertEqual(Utterance.objects.filter(recording=self.recording1).count(), 0)

        # Verify bot2's utterances are NOT deleted
        self.assertEqual(Utterance.objects.filter(recording=self.recording2).count(), 1)
        self.assertEqual(Utterance.objects.filter(recording=self.recording2).first().transcription, {"transcript": "Hello from bot 2"})

    def _set_default_recordings(self):
        self.recording1.is_default_recording = True
        self.recording1.save()
        self.recording2.is_default_recording = True
        self.recording2.save()

    def _delete_audio_chunks(self, bot, api_key_plain):
        return Client().delete(
            f"/api/v1/bots/{bot.object_id}/audio_chunks",
            HTTP_AUTHORIZATION=f"Token {api_key_plain}",
        )

    def test_delete_audio_chunks_deletes_specific_bot_audio_chunks_only(self):
        """Test that DELETE /audio_chunks only deletes audio chunks for the specified bot"""
        _, api_key_plain = ApiKey.create(project=self.project, name="Test API Key", created_by=None)
        self._set_default_recordings()

        response = self._delete_audio_chunks(self.bot1, api_key_plain)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Bot1's audio chunks are deleted, and its utterances are kept with the audio chunk link nulled out
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording1).count(), 0)
        self.assertEqual(Utterance.objects.filter(recording=self.recording1).count(), 1)
        self.utterance1.refresh_from_db()
        self.assertIsNone(self.utterance1.audio_chunk_id)

        # Bot2's audio chunks are untouched
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording2).count(), 1)
        self.utterance2.refresh_from_db()
        self.assertEqual(self.utterance2.audio_chunk_id, self.audio_chunk2.id)

        self.bot1.refresh_from_db()
        self.assertEqual(self.bot1.state, BotStates.ENDED)

    def test_delete_audio_chunks_does_not_delete_remote_files(self):
        """Test that DELETE /audio_chunks deletes remotely stored chunk rows without deleting the files, like delete_data does"""
        _, api_key_plain = ApiKey.create(project=self.project, name="Test API Key", created_by=None)
        self._set_default_recordings()

        AudioChunk.objects.create(recording=self.recording1, participant=self.participant1, audio_blob=b"", is_blob_stored_remotely=True, audio_blob_remote_file="audio_chunks/bot1_chunk.pcm", timestamp_ms=2000, duration_ms=500, sample_rate=16000)

        response = self._delete_audio_chunks(self.bot1, api_key_plain)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording1).count(), 0)
        self.assertEqual(self.deleted_file_names, [])

    def test_delete_audio_chunks_does_not_load_audio_blobs(self):
        """Test that DELETE /audio_chunks never selects the audio chunk audio_blob column"""
        _, api_key_plain = ApiKey.create(project=self.project, name="Test API Key", created_by=None)
        self._set_default_recordings()

        for i in range(5):
            AudioChunk.objects.create(recording=self.recording1, participant=self.participant1, audio_blob=b"test audio", timestamp_ms=2000 + i, duration_ms=500, sample_rate=16000)

        with CaptureQueriesContext(connection) as captured_queries:
            response = self._delete_audio_chunks(self.bot1, api_key_plain)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording1).count(), 0)
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording2).count(), 1)
        for query in captured_queries.captured_queries:
            self.assertNotIn('"bots_audiochunk"."audio_blob"', query["sql"])

    def test_delete_audio_chunks_without_default_recording_returns_404(self):
        """Test that DELETE /audio_chunks returns 404 if the bot has no default recording"""
        _, api_key_plain = ApiKey.create(project=self.project, name="Test API Key", created_by=None)

        response = self._delete_audio_chunks(self.bot1, api_key_plain)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording1).count(), 1)

    def test_delete_audio_chunks_for_other_project_bot_returns_404(self):
        """Test that DELETE /audio_chunks returns 404 for a bot in another project"""
        other_project = Project.objects.create(organization=self.organization, name="Other Project")
        _, other_api_key_plain = ApiKey.create(project=other_project, name="Other API Key", created_by=None)
        self._set_default_recordings()

        response = self._delete_audio_chunks(self.bot1, other_api_key_plain)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(AudioChunk.objects.filter(recording=self.recording1).count(), 1)
