"""
Tests for async transcription using Assembly AI (grouped utterances route).

These tests verify the end-to-end flow for async transcription with Assembly AI,
which uses the grouped utterances approach rather than individual utterance processing.
"""

import hashlib
import hmac
import json
import os
import time
from unittest import mock

from django.test import Client, override_settings
from django.test.testcases import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from bots.models import (
    ApiKey,
    AsyncTranscription,
    AsyncTranscriptionStates,
    AudioChunk,
    Bot,
    BotStates,
    Credentials,
    Organization,
    Participant,
    Project,
    Recording,
    RecordingStates,
    RecordingTypes,
    ThirdPartyTranscriptionJob,
    ThirdPartyTranscriptionJobStates,
    TranscriptionFailureReasons,
    TranscriptionProviders,
    TranscriptionTypes,
    Utterance,
    WebhookDeliveryAttempt,
    WebhookSecret,
    WebhookSubscription,
    WebhookTriggerTypes,
)
from bots.tasks.process_async_transcription_task import (
    check_for_transcription_completion,
    create_utterances_for_transcription_using_groups,
    process_async_transcription,
)
from bots.tasks.process_utterance_group_for_async_transcription_task import process_utterance_group_for_async_transcription
from bots.tasks.process_utterance_group_for_async_transcription_upon_third_party_job_termination_task import process_utterance_group_for_async_transcription_upon_third_party_job_termination
from bots.transcription_utils import should_create_third_party_transcription_job_for_utterance_group, split_transcription_by_utterance


@mock.patch.dict(os.environ, {"AWS_RECORDING_STORAGE_BUCKET_NAME": "test-bucket", "CHARGE_CREDITS_FOR_BOTS": "false"})
class AsyncTranscriptionTestCase(TransactionTestCase):
    """Base test case with common setup for Assembly AI async transcription tests."""

    def setUp(self):
        # Create organization and project
        self.organization = Organization.objects.create(
            name="Test Org",
            centicredits=10000,
            is_async_transcription_enabled=True,
        )
        self.project = Project.objects.create(name="Test Project", organization=self.organization)

        # Create a bot
        self.bot = Bot.objects.create(
            project=self.project,
            name="Test Bot",
            meeting_url="https://meet.google.com/abc-defg-hij",
            state=BotStates.ENDED,
            settings={"recording_settings": {"record_async_transcription_audio_chunks": True}},
        )

        # Create default recording with Assembly AI as the transcription provider
        self.recording = Recording.objects.create(
            bot=self.bot,
            recording_type=RecordingTypes.AUDIO_AND_VIDEO,
            transcription_type=TranscriptionTypes.NON_REALTIME,
            transcription_provider=TranscriptionProviders.ASSEMBLY_AI,
            is_default_recording=True,
            state=RecordingStates.COMPLETE,
        )

        # Create Assembly AI credentials
        self.assemblyai_credentials = Credentials.objects.create(
            project=self.project,
            credential_type=Credentials.CredentialTypes.ASSEMBLY_AI,
        )
        self.assemblyai_credentials.set_credentials({"api_key": "test_assemblyai_api_key"})

        # Create a participant for utterances
        self.participant = Participant.objects.create(
            bot=self.bot,
            uuid="participant-1",
            full_name="Test User",
        )

        # Create webhook subscription
        self.webhook_secret = WebhookSecret.objects.create(project=self.project)
        self.webhook_subscription = WebhookSubscription.objects.create(
            project=self.project,
            url="https://example.com/webhook",
            triggers=[WebhookTriggerTypes.ASYNC_TRANSCRIPTION_STATE_CHANGE],
            is_active=True,
        )

    def _create_audio_chunks(self, count=3, duration_ms=1000, sample_rate=16000):
        """Helper to create audio chunks for testing."""
        chunks = []
        for i in range(count):
            # Create minimal PCM audio data (silence)
            audio_data = b"\x00\x00" * (sample_rate * duration_ms // 1000)
            chunk = AudioChunk.objects.create(
                recording=self.recording,
                participant=self.participant,
                audio_blob=audio_data,
                timestamp_ms=i * duration_ms,
                duration_ms=duration_ms,
                sample_rate=sample_rate,
            )
            chunks.append(chunk)
        return chunks


class TestAsyncTranscriptionUsesGroupedUtterances(AsyncTranscriptionTestCase):
    """Tests that Assembly AI async transcription uses grouped utterances."""

    def test_assembly_ai_transcription_uses_grouped_utterances(self):
        """Verify that AsyncTranscription with Assembly AI uses grouped utterances."""
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        self.assertEqual(async_transcription.transcription_provider, TranscriptionProviders.ASSEMBLY_AI)
        self.assertTrue(async_transcription.use_grouped_utterances)

    def test_gladia_transcription_does_not_use_grouped_utterances(self):
        """Verify that other providers do NOT use grouped utterances."""
        # Create a recording with Gladia
        gladia_recording = Recording.objects.create(
            bot=self.bot,
            recording_type=RecordingTypes.AUDIO_AND_VIDEO,
            transcription_type=TranscriptionTypes.NON_REALTIME,
            transcription_provider=TranscriptionProviders.GLADIA,
            is_default_recording=False,
            state=RecordingStates.COMPLETE,
        )

        async_transcription = AsyncTranscription.objects.create(
            recording=gladia_recording,
            settings={"transcription_settings": {"gladia": {}}},
        )

        self.assertEqual(async_transcription.transcription_provider, TranscriptionProviders.GLADIA)
        self.assertFalse(async_transcription.use_grouped_utterances)


class TestUtteranceGrouping(AsyncTranscriptionTestCase):
    """Tests for the utterance grouping logic."""

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    def test_utterances_are_grouped_by_duration(self, mock_deliver_webhook):
        """Verify that utterances are grouped into evenly-sized groups based on duration."""
        mock_deliver_webhook.return_value = None

        # Create audio chunks with varying durations (total 40 minutes worth, should create 2 groups)
        # 30 minutes is the max group duration
        chunks = []
        for i in range(8):
            # 5 minutes each = 40 minutes total
            duration_ms = 5 * 60 * 1000
            audio_data = b"\x00\x00" * 1000  # minimal data
            chunk = AudioChunk.objects.create(
                recording=self.recording,
                participant=self.participant,
                audio_blob=audio_data,
                timestamp_ms=i * duration_ms,
                duration_ms=duration_ms,
                sample_rate=16000,
            )
            chunks.append(chunk)

        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        # Count utterances before
        self.assertEqual(Utterance.objects.filter(async_transcription=async_transcription).count(), 0)

        # Use mock to track how groups are created
        with mock.patch("bots.tasks.process_async_transcription_task.process_utterance_group_for_async_transcription") as mock_group_task:
            mock_group_task.apply_async = mock.MagicMock()

            create_utterances_for_transcription_using_groups(async_transcription)

            # Should have created utterances
            utterances = Utterance.objects.filter(async_transcription=async_transcription)
            self.assertEqual(utterances.count(), 8)

            # Should have created 2 groups (40 min / 30 min max = ceil(1.33) = 2 groups)
            self.assertEqual(mock_group_task.apply_async.call_count, 2)

            # Verify each group has 4 utterances (evenly split)
            for call in mock_group_task.apply_async.call_args_list:
                utterance_ids = call.kwargs["args"][0]
                self.assertEqual(len(utterance_ids), 4)

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    def test_single_group_for_short_meetings(self, mock_deliver_webhook):
        """Verify that short meetings (< 30 min) result in a single group."""
        mock_deliver_webhook.return_value = None

        # Create audio chunks totaling 10 minutes
        chunks = []
        for i in range(10):
            # 1 minute each = 10 minutes total
            duration_ms = 60 * 1000
            audio_data = b"\x00\x00" * 1000
            chunk = AudioChunk.objects.create(
                recording=self.recording,
                participant=self.participant,
                audio_blob=audio_data,
                timestamp_ms=i * duration_ms,
                duration_ms=duration_ms,
                sample_rate=16000,
            )
            chunks.append(chunk)

        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        with mock.patch("bots.tasks.process_async_transcription_task.process_utterance_group_for_async_transcription") as mock_group_task:
            mock_group_task.apply_async = mock.MagicMock()

            create_utterances_for_transcription_using_groups(async_transcription)

            # Should create only 1 group for < 30 minutes
            self.assertEqual(mock_group_task.apply_async.call_count, 1)

            # Verify all 10 utterance IDs are in the single group
            call_args = mock_group_task.apply_async.call_args
            utterance_ids = call_args.kwargs["args"][0]
            self.assertEqual(len(utterance_ids), 10)


class TestSplitTranscriptionByUtterance(AsyncTranscriptionTestCase):
    """Tests for the split_transcription_by_utterance function."""

    def test_splits_transcription_correctly(self):
        """Verify transcription is correctly split back into per-utterance results."""
        # Create audio chunks
        chunks = self._create_audio_chunks(count=3, duration_ms=2000)

        # Create utterances
        utterances = []
        for chunk in chunks:
            utterance = Utterance.objects.create(
                recording=self.recording,
                participant=self.participant,
                audio_chunk=chunk,
                timestamp_ms=chunk.timestamp_ms,
                duration_ms=chunk.duration_ms,
            )
            utterances.append(utterance)

        # Simulate a combined transcription result with words spread across utterances
        # Utterance 0: 0-2s, Utterance 1: 5-7s (with 3s silence), Utterance 2: 10-12s
        transcription_result = {
            "transcript": "hello world how are you doing today",
            "language": "en",
            "words": [
                # Words in first utterance (0-2s)
                {"word": "hello", "start": 0.0, "end": 0.5},
                {"word": "world", "start": 0.6, "end": 1.0},
                # Words in second utterance (5-7s)
                {"word": "how", "start": 5.0, "end": 5.3},
                {"word": "are", "start": 5.4, "end": 5.6},
                {"word": "you", "start": 5.7, "end": 5.9},
                # Words in third utterance (10-12s)
                {"word": "doing", "start": 10.0, "end": 10.5},
                {"word": "today", "start": 10.6, "end": 11.0},
            ],
        }

        result = split_transcription_by_utterance(transcription_result, utterances, silence_seconds=3.0)

        # Verify each utterance got its words
        self.assertEqual(len(result), 3)

        # First utterance
        self.assertEqual(result[utterances[0].id]["transcript"], "hello world")
        self.assertEqual(len(result[utterances[0].id]["words"]), 2)
        self.assertEqual(result[utterances[0].id]["language"], "en")

        # Second utterance
        self.assertEqual(result[utterances[1].id]["transcript"], "how are you")
        self.assertEqual(len(result[utterances[1].id]["words"]), 3)

        # Third utterance
        self.assertEqual(result[utterances[2].id]["transcript"], "doing today")
        self.assertEqual(len(result[utterances[2].id]["words"]), 2)

    def test_handles_empty_utterances(self):
        """Verify empty utterance list returns empty dict."""
        result = split_transcription_by_utterance({"words": []}, [])
        self.assertEqual(result, {})

    def test_word_timestamps_adjusted_to_utterance_start(self):
        """Verify word timestamps are adjusted relative to utterance start."""
        chunks = self._create_audio_chunks(count=2, duration_ms=1000)

        utterances = []
        for chunk in chunks:
            utterance = Utterance.objects.create(
                recording=self.recording,
                participant=self.participant,
                audio_chunk=chunk,
                timestamp_ms=chunk.timestamp_ms,
                duration_ms=chunk.duration_ms,
            )
            utterances.append(utterance)

        transcription_result = {
            "words": [
                # Words in second utterance (starts at 4s with 3s silence)
                {"word": "test", "start": 4.2, "end": 4.8},
            ],
        }

        result = split_transcription_by_utterance(transcription_result, utterances, silence_seconds=3.0)

        # The word should have its timestamp adjusted to be relative to utterance start (4.0s)
        second_utterance_words = result[utterances[1].id]["words"]
        self.assertEqual(len(second_utterance_words), 1)
        # 4.2 - 4.0 = 0.2
        self.assertAlmostEqual(second_utterance_words[0]["start"], 0.2, places=2)
        # 4.8 - 4.0 = 0.8
        self.assertAlmostEqual(second_utterance_words[0]["end"], 0.8, places=2)

    def test_word_overlapping_multiple_windows_is_skipped(self):
        """Verify that a word overlapping with both current and next window is skipped."""
        chunks = self._create_audio_chunks(count=2, duration_ms=2000)

        utterances = []
        for chunk in chunks:
            utterance = Utterance.objects.create(
                recording=self.recording,
                participant=self.participant,
                audio_chunk=chunk,
                timestamp_ms=chunk.timestamp_ms,
                duration_ms=chunk.duration_ms,
            )
            utterances.append(utterance)

        # With silence_seconds=3.0:
        # Utterance 0: 0-2s
        # Utterance 1: 5-7s (0+2+3=5)
        # A word spanning from 1.0 to 6.0 overlaps both windows and should be skipped
        transcription_result = {
            "words": [
                {"word": "normal", "start": 0.0, "end": 0.5},  # Only in first window
                {"word": "spanning", "start": 1.0, "end": 6.0},  # Overlaps both, should be skipped
                {"word": "test", "start": 5.5, "end": 6.5},  # Only in second window
            ],
        }

        with self.assertLogs("bots.transcription_utils", level="WARNING") as log:
            result = split_transcription_by_utterance(transcription_result, utterances, silence_seconds=3.0)

        # Verify warning was logged
        self.assertTrue(any("overlaps with subsequent window" in msg for msg in log.output))

        # First utterance should only have "normal", not "spanning"
        self.assertEqual(result[utterances[0].id]["transcript"], "normal")
        self.assertEqual(len(result[utterances[0].id]["words"]), 1)
        self.assertEqual(result[utterances[0].id]["words"][0]["word"], "normal")

        # Second utterance should only have "test"
        self.assertEqual(result[utterances[1].id]["transcript"], "test")
        self.assertEqual(len(result[utterances[1].id]["words"]), 1)
        self.assertEqual(result[utterances[1].id]["words"][0]["word"], "test")


class TestProcessUtteranceGroup(AsyncTranscriptionTestCase):
    """Tests for the process_utterance_group_for_async_transcription task."""

    @mock.patch("bots.tasks.process_utterance_group_for_async_transcription_task.get_transcription_for_utterance_group")
    def test_successful_transcription_writes_to_all_utterances(self, mock_get_transcription):
        """Verify successful transcription writes results to all utterances in the group."""
        chunks = self._create_audio_chunks(count=3, duration_ms=1000)

        utterances = []
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        for chunk in chunks:
            utterance = Utterance.objects.create(
                recording=self.recording,
                async_transcription=async_transcription,
                participant=self.participant,
                audio_chunk=chunk,
                timestamp_ms=chunk.timestamp_ms,
                duration_ms=chunk.duration_ms,
            )
            utterances.append(utterance)

        # Mock successful transcription
        mock_transcriptions = {
            utterances[0].id: {"transcript": "hello", "words": [{"word": "hello", "start": 0.0, "end": 0.5}]},
            utterances[1].id: {"transcript": "world", "words": [{"word": "world", "start": 0.0, "end": 0.5}]},
            utterances[2].id: {"transcript": "test", "words": [{"word": "test", "start": 0.0, "end": 0.5}]},
        }
        mock_get_transcription.return_value = (mock_transcriptions, None)

        # Process the group
        utterance_ids = [u.id for u in utterances]
        process_utterance_group_for_async_transcription(utterance_ids)

        # Verify all utterances have transcriptions
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNotNone(utterance.transcription)
            self.assertIsNone(utterance.failure_data)

        # Verify the correct transcription was assigned
        utterances[0].refresh_from_db()
        self.assertEqual(utterances[0].transcription["transcript"], "hello")

    @mock.patch("bots.tasks.process_utterance_group_for_async_transcription_task.get_transcription_for_utterance_group")
    def test_failed_transcription_marks_all_utterances_failed(self, mock_get_transcription):
        """Verify failed transcription marks all utterances in the group as failed."""
        chunks = self._create_audio_chunks(count=2, duration_ms=1000)

        utterances = []
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        for chunk in chunks:
            utterance = Utterance.objects.create(
                recording=self.recording,
                async_transcription=async_transcription,
                participant=self.participant,
                audio_chunk=chunk,
                timestamp_ms=chunk.timestamp_ms,
                duration_ms=chunk.duration_ms,
                transcription_attempt_count=5,  # Already at max retries
            )
            utterances.append(utterance)

        # Mock failed transcription (non-retryable)
        failure_data = {"reason": TranscriptionFailureReasons.CREDENTIALS_INVALID}
        mock_get_transcription.return_value = (None, failure_data)

        # Process the group
        utterance_ids = [u.id for u in utterances]
        process_utterance_group_for_async_transcription(utterance_ids)

        # Verify all utterances have failure_data
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertIsNotNone(utterance.failure_data)
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.CREDENTIALS_INVALID)

    def test_empty_utterance_ids_does_not_fail(self):
        """Verify empty utterance IDs list is handled gracefully."""
        # Should not raise
        process_utterance_group_for_async_transcription([])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class TestEndToEndAsyncTranscriptionAssemblyAI(AsyncTranscriptionTestCase):
    """End-to-end tests for async transcription with Assembly AI."""

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    @mock.patch("bots.transcription_utils.requests.delete")
    @mock.patch("bots.transcription_utils.requests.get")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_complete_async_transcription_flow(
        self,
        mock_get_mp3,
        mock_post,
        mock_get,
        mock_delete,
        mock_deliver_webhook,
    ):
        """Test complete async transcription flow from creation to completion."""
        mock_deliver_webhook.return_value = None

        # Create audio chunks
        self._create_audio_chunks(count=3, duration_ms=1000)

        # Create async transcription
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        self.assertEqual(async_transcription.state, AsyncTranscriptionStates.NOT_STARTED)

        # Mock MP3 generation
        mock_get_mp3.return_value = b"fake-mp3-data"

        # Mock upload response
        upload_response = mock.Mock()
        upload_response.status_code = 200
        upload_response.json.return_value = {"upload_url": "https://assemblyai.com/upload/123"}

        # Mock transcription request response
        transcribe_response = mock.Mock()
        transcribe_response.status_code = 200
        transcribe_response.json.return_value = {"id": "transcript-123"}

        mock_post.side_effect = [upload_response, transcribe_response]

        # Mock polling response (completed)
        poll_response = mock.Mock()
        poll_response.status_code = 200
        poll_response.json.return_value = {
            "status": "completed",
            "text": "hello world test",
            "language_code": "en",
            "words": [
                {"text": "hello", "start": 0, "end": 500, "confidence": 0.99},
                {"text": "world", "start": 4000, "end": 4500, "confidence": 0.98},
                {"text": "test", "start": 8000, "end": 8500, "confidence": 0.97},
            ],
        }
        mock_get.return_value = poll_response

        # Mock delete response
        delete_response = mock.Mock()
        delete_response.status_code = 200
        mock_delete.return_value = delete_response

        # Process the async transcription
        process_async_transcription.delay(async_transcription.id)

        # Refresh and verify state
        async_transcription.refresh_from_db()

        self.assertEqual(async_transcription.state, AsyncTranscriptionStates.COMPLETE)
        self.assertIsNotNone(async_transcription.completed_at)
        self.assertIsNotNone(async_transcription.started_at)
        self.assertIsNone(async_transcription.failure_data)

        # Verify utterances were created and transcribed
        utterances = Utterance.objects.filter(async_transcription=async_transcription)
        self.assertEqual(utterances.count(), 3)

        for utterance in utterances:
            self.assertIsNotNone(utterance.transcription)
            self.assertIsNone(utterance.failure_data)

        # Verify webhook delivery attempts were created
        webhook_attempts = WebhookDeliveryAttempt.objects.filter(
            bot=self.bot,
            webhook_trigger_type=WebhookTriggerTypes.ASYNC_TRANSCRIPTION_STATE_CHANGE,
        )
        self.assertEqual(webhook_attempts.count(), 2)  # IN_PROGRESS and COMPLETE

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    @mock.patch("bots.transcription_utils.requests.delete")
    @mock.patch("bots.transcription_utils.requests.get")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_prompt_is_forwarded_to_transcribe_request(
        self,
        mock_get_mp3,
        mock_post,
        mock_get,
        mock_delete,
        mock_deliver_webhook,
    ):
        """The assembly_ai.prompt setting is forwarded to the transcribe request body."""
        mock_deliver_webhook.return_value = None

        self._create_audio_chunks(count=1, duration_ms=1000)

        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {"prompt": "Q3 planning for the Acme logistics platform; participants discuss the Helsinki rollout."}}},
        )

        mock_get_mp3.return_value = b"fake-mp3-data"

        upload_response = mock.Mock()
        upload_response.status_code = 200
        upload_response.json.return_value = {"upload_url": "https://assemblyai.com/upload/123"}

        transcribe_response = mock.Mock()
        transcribe_response.status_code = 200
        transcribe_response.json.return_value = {"id": "transcript-123"}

        mock_post.side_effect = [upload_response, transcribe_response]

        poll_response = mock.Mock()
        poll_response.status_code = 200
        poll_response.json.return_value = {
            "status": "completed",
            "text": "hello world test",
            "language_code": "en",
            "words": [{"text": "hello", "start": 0, "end": 500, "confidence": 0.99}],
        }
        mock_get.return_value = poll_response

        delete_response = mock.Mock()
        delete_response.status_code = 200
        mock_delete.return_value = delete_response

        process_async_transcription.delay(async_transcription.id)

        # The second POST is the /transcript request carrying the settings.
        transcribe_call = mock_post.call_args_list[1]
        self.assertEqual(
            transcribe_call.kwargs["json"]["prompt"],
            "Q3 planning for the Acme logistics platform; participants discuss the Helsinki rollout.",
        )

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    @mock.patch("bots.transcription_utils.requests.delete")
    @mock.patch("bots.transcription_utils.requests.get")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_language_codes_are_forwarded_to_transcribe_request(
        self,
        mock_get_mp3,
        mock_post,
        mock_get,
        mock_delete,
        mock_deliver_webhook,
    ):
        """The assembly_ai.language_codes setting is forwarded to the transcribe request body."""
        mock_deliver_webhook.return_value = None

        self._create_audio_chunks(count=1, duration_ms=1000)

        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {"language_codes": ["en", "es"]}}},
        )

        mock_get_mp3.return_value = b"fake-mp3-data"

        upload_response = mock.Mock()
        upload_response.status_code = 200
        upload_response.json.return_value = {"upload_url": "https://assemblyai.com/upload/123"}

        transcribe_response = mock.Mock()
        transcribe_response.status_code = 200
        transcribe_response.json.return_value = {"id": "transcript-123"}

        mock_post.side_effect = [upload_response, transcribe_response]

        poll_response = mock.Mock()
        poll_response.status_code = 200
        poll_response.json.return_value = {
            "status": "completed",
            "text": "hello world test",
            "language_code": "en",
            "words": [{"text": "hello", "start": 0, "end": 500, "confidence": 0.99}],
        }
        mock_get.return_value = poll_response

        delete_response = mock.Mock()
        delete_response.status_code = 200
        mock_delete.return_value = delete_response

        process_async_transcription.delay(async_transcription.id)

        # The second POST is the /transcript request carrying the settings.
        transcribe_call = mock_post.call_args_list[1]
        self.assertEqual(transcribe_call.kwargs["json"]["language_codes"], ["en", "es"])
        self.assertNotIn("language_code", transcribe_call.kwargs["json"])
        self.assertNotIn("language_detection", transcribe_call.kwargs["json"])

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    @mock.patch("bots.transcription_utils.requests.delete")
    @mock.patch("bots.transcription_utils.requests.get")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_code_switching_options_are_forwarded_to_transcribe_request(
        self,
        mock_get_mp3,
        mock_post,
        mock_get,
        mock_delete,
        mock_deliver_webhook,
    ):
        """The code switching language detection options are forwarded to the transcribe request body."""
        mock_deliver_webhook.return_value = None

        self._create_audio_chunks(count=1, duration_ms=1000)

        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {"speech_models": ["universal-2"], "language_detection": True, "language_detection_options": {"code_switching": True, "code_switching_confidence_threshold": 0.5}}}},
        )

        mock_get_mp3.return_value = b"fake-mp3-data"

        upload_response = mock.Mock()
        upload_response.status_code = 200
        upload_response.json.return_value = {"upload_url": "https://assemblyai.com/upload/123"}

        transcribe_response = mock.Mock()
        transcribe_response.status_code = 200
        transcribe_response.json.return_value = {"id": "transcript-123"}

        mock_post.side_effect = [upload_response, transcribe_response]

        poll_response = mock.Mock()
        poll_response.status_code = 200
        poll_response.json.return_value = {
            "status": "completed",
            "text": "hello world test",
            "language_code": "en",
            "words": [{"text": "hello", "start": 0, "end": 500, "confidence": 0.99}],
        }
        mock_get.return_value = poll_response

        delete_response = mock.Mock()
        delete_response.status_code = 200
        mock_delete.return_value = delete_response

        process_async_transcription.delay(async_transcription.id)

        # The second POST is the /transcript request carrying the settings.
        transcribe_call = mock_post.call_args_list[1]
        self.assertEqual(
            transcribe_call.kwargs["json"]["language_detection_options"],
            {"expected_languages": ["all"], "fallback_language": "auto", "code_switching": True, "code_switching_confidence_threshold": 0.5},
        )

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    @mock.patch("bots.transcription_utils.requests.delete")
    @mock.patch("bots.transcription_utils.requests.get")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_language_confidence_threshold_is_forwarded_to_transcribe_request(
        self,
        mock_get_mp3,
        mock_post,
        mock_get,
        mock_delete,
        mock_deliver_webhook,
    ):
        """The assembly_ai.language_confidence_threshold setting is forwarded to the transcribe request body."""
        mock_deliver_webhook.return_value = None

        self._create_audio_chunks(count=1, duration_ms=1000)

        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {"language_detection": True, "language_confidence_threshold": 0.4}}},
        )

        mock_get_mp3.return_value = b"fake-mp3-data"

        upload_response = mock.Mock()
        upload_response.status_code = 200
        upload_response.json.return_value = {"upload_url": "https://assemblyai.com/upload/123"}

        transcribe_response = mock.Mock()
        transcribe_response.status_code = 200
        transcribe_response.json.return_value = {"id": "transcript-123"}

        mock_post.side_effect = [upload_response, transcribe_response]

        poll_response = mock.Mock()
        poll_response.status_code = 200
        poll_response.json.return_value = {
            "status": "completed",
            "text": "hello world test",
            "language_code": "en",
            "words": [{"text": "hello", "start": 0, "end": 500, "confidence": 0.99}],
        }
        mock_get.return_value = poll_response

        delete_response = mock.Mock()
        delete_response.status_code = 200
        mock_delete.return_value = delete_response

        process_async_transcription.delay(async_transcription.id)

        # The second POST is the /transcript request carrying the settings.
        transcribe_call = mock_post.call_args_list[1]
        self.assertEqual(transcribe_call.kwargs["json"]["language_confidence_threshold"], 0.4)

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_async_transcription_fails_with_invalid_credentials(
        self,
        mock_get_mp3,
        mock_post,
        mock_deliver_webhook,
    ):
        """Test async transcription fails properly when credentials are invalid."""
        mock_deliver_webhook.return_value = None

        # Create audio chunks
        self._create_audio_chunks(count=2, duration_ms=500)

        # Create async transcription
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        # Mock MP3 generation
        mock_get_mp3.return_value = b"fake-mp3-data"

        # Mock 401 unauthorized response (simulates invalid API key)
        upload_response = mock.Mock()
        upload_response.status_code = 401
        mock_post.return_value = upload_response

        # Process the async transcription
        process_async_transcription.delay(async_transcription.id)

        # Refresh and verify state
        async_transcription.refresh_from_db()

        self.assertEqual(async_transcription.state, AsyncTranscriptionStates.FAILED)
        self.assertIsNotNone(async_transcription.failed_at)
        self.assertIsNotNone(async_transcription.failure_data)

        # Verify all utterances have failure data
        utterances = Utterance.objects.filter(async_transcription=async_transcription)
        for utterance in utterances:
            self.assertIsNotNone(utterance.failure_data)

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook")
    def test_async_transcription_fails_without_credentials(self, mock_deliver_webhook):
        """Test async transcription fails when no credentials exist."""
        mock_deliver_webhook.return_value = None

        # Delete credentials
        self.assemblyai_credentials.delete()

        # Create audio chunks
        self._create_audio_chunks(count=2, duration_ms=500)

        # Create async transcription
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
        )

        # Process the async transcription
        process_async_transcription.delay(async_transcription.id)

        # Refresh and verify state
        async_transcription.refresh_from_db()

        self.assertEqual(async_transcription.state, AsyncTranscriptionStates.FAILED)
        self.assertIsNotNone(async_transcription.failure_data)
        self.assertIn(TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND, async_transcription.failure_data.get("failure_reasons", []))


class TestAsyncTranscriptionTimeout(AsyncTranscriptionTestCase):
    """Tests for how long an async transcription is allowed to run before it is terminated."""

    def _create_in_progress_async_transcription(self, seconds_ago, utterance_count=1):
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
            state=AsyncTranscriptionStates.IN_PROGRESS,
            started_at=timezone.now() - timezone.timedelta(seconds=seconds_ago),
        )
        # Utterances that were queued for transcription and have not come back yet.
        Utterance.objects.bulk_create(
            [
                Utterance(
                    source=Utterance.Sources.PER_PARTICIPANT_AUDIO,
                    recording=self.recording,
                    async_transcription=async_transcription,
                    participant=self.participant,
                    timestamp_ms=i * 1000,
                    duration_ms=1000,
                )
                for i in range(utterance_count)
            ]
        )
        return async_transcription

    def _check_for_completion(self, async_transcription):
        """Runs the timeout check and reports whether the transcription was terminated."""
        with mock.patch("bots.tasks.process_async_transcription_task.process_async_transcription") as mock_task:
            mock_task.apply_async = mock.MagicMock()
            check_for_transcription_completion(async_transcription)

        async_transcription.refresh_from_db()
        return async_transcription.state == AsyncTranscriptionStates.FAILED

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook", mock.MagicMock())
    def test_transcription_is_terminated_after_the_default_timeout_of_30_minutes(self):
        self.assertFalse(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=1799)))
        self.assertTrue(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=1801)))

    @mock.patch.dict(os.environ, {"ASYNC_TRANSCRIPTION_TIMEOUT_SECONDS": "7200"})
    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook", mock.MagicMock())
    def test_the_timeout_can_be_raised_with_an_env_var(self):
        self.assertFalse(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=7199)))
        self.assertTrue(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=7201)))

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook", mock.MagicMock())
    def test_the_timeout_grows_by_three_seconds_per_utterance_by_default(self):
        # 700 utterances buy 2100 seconds, which is more than the 1800 second floor.
        self.assertFalse(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=2099, utterance_count=700)))
        self.assertTrue(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=2101, utterance_count=700)))

    @mock.patch.dict(os.environ, {"ASYNC_TRANSCRIPTION_TIMEOUT_SECONDS_PER_UTTERANCE": "60"})
    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook", mock.MagicMock())
    def test_the_seconds_per_utterance_can_be_raised_with_an_env_var(self):
        # 100 utterances at 60 seconds each buy 6000 seconds.
        self.assertFalse(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=5999, utterance_count=100)))
        self.assertTrue(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=6001, utterance_count=100)))

    @mock.patch.dict(os.environ, {"ASYNC_TRANSCRIPTION_TIMEOUT_SECONDS": "600", "ASYNC_TRANSCRIPTION_TIMEOUT_SECONDS_PER_UTTERANCE": "1"})
    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook", mock.MagicMock())
    def test_the_timeout_is_the_floor_when_the_utterances_do_not_reach_it(self):
        # 100 utterances at 1 second each buy 100 seconds, so the 600 second floor wins.
        self.assertFalse(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=599, utterance_count=100)))
        self.assertTrue(self._check_for_completion(self._create_in_progress_async_transcription(seconds_ago=601, utterance_count=100)))

    @mock.patch("bots.tasks.deliver_webhook_task.deliver_webhook", mock.MagicMock())
    def test_a_terminated_transcription_records_that_utterances_were_still_in_progress(self):
        async_transcription = self._create_in_progress_async_transcription(seconds_ago=1801)

        self.assertTrue(self._check_for_completion(async_transcription))
        self.assertIn(
            TranscriptionFailureReasons.UTTERANCES_STILL_IN_PROGRESS_WHEN_TRANSCRIPTION_TERMINATED,
            async_transcription.failure_data.get("failure_reasons", []),
        )


class TestGetTranscriptForAsyncTranscription(AsyncTranscriptionTestCase):
    """Tests for reading the transcript of an async transcription over the API."""

    def setUp(self):
        super().setUp()
        self.api_key, self.api_key_plain = ApiKey.create(project=self.project, name="Test API Key")
        self.client = Client()

    def _create_async_transcription(self, state, failure_data=None):
        async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"assembly_ai": {}}},
            state=state,
            failure_data=failure_data,
        )
        # One utterance came back from the provider and one never did.
        Utterance.objects.create(
            source=Utterance.Sources.PER_PARTICIPANT_AUDIO,
            recording=self.recording,
            async_transcription=async_transcription,
            participant=self.participant,
            timestamp_ms=0,
            duration_ms=1000,
            transcription={"transcript": "Partial transcript"},
        )
        Utterance.objects.create(
            source=Utterance.Sources.PER_PARTICIPANT_AUDIO,
            recording=self.recording,
            async_transcription=async_transcription,
            participant=self.participant,
            timestamp_ms=1000,
            duration_ms=1000,
        )
        return async_transcription

    def _get_transcript(self, async_transcription):
        return self.client.get(
            f"/api/v1/bots/{self.bot.object_id}/transcript?async_transcription_id={async_transcription.object_id}",
            HTTP_AUTHORIZATION=f"Token {self.api_key_plain}",
        )

    def test_returns_the_transcript_when_the_transcription_is_complete(self):
        response = self._get_transcript(self._create_async_transcription(AsyncTranscriptionStates.COMPLETE))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([utterance["transcription"]["transcript"] for utterance in response.json()], ["Partial transcript"])

    def test_returns_the_partial_transcript_when_the_transcription_failed(self):
        async_transcription = self._create_async_transcription(
            AsyncTranscriptionStates.FAILED,
            failure_data={"failure_reasons": [TranscriptionFailureReasons.UTTERANCES_STILL_IN_PROGRESS_WHEN_TRANSCRIPTION_TERMINATED]},
        )

        response = self._get_transcript(async_transcription)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([utterance["transcription"]["transcript"] for utterance in response.json()], ["Partial transcript"])

    def test_returns_an_error_when_the_transcription_has_not_finished(self):
        for state in [AsyncTranscriptionStates.NOT_STARTED, AsyncTranscriptionStates.IN_PROGRESS]:
            with self.subTest(state=state):
                response = self._get_transcript(self._create_async_transcription(state))

                self.assertEqual(response.status_code, 400)
                self.assertIn("is not complete or failed", response.json()["error"])
                self.assertIn(AsyncTranscriptionStates.state_to_api_code(state), response.json()["error"])


def _mock_response(status_code, json_data=None, text=""):
    response = mock.Mock()
    response.status_code = status_code
    response.json.return_value = json_data
    response.text = text
    return response


class ElevenLabsAsyncTranscriptionTestCase(AsyncTranscriptionTestCase):
    """Base test case for async transcription with ElevenLabs."""

    def setUp(self):
        super().setUp()
        self.elevenlabs_credentials = Credentials.objects.create(
            project=self.project,
            credential_type=Credentials.CredentialTypes.ELEVENLABS,
        )
        self.elevenlabs_credentials.set_credentials({"api_key": "test_elevenlabs_api_key"})

        self.async_transcription = AsyncTranscription.objects.create(
            recording=self.recording,
            settings={"transcription_settings": {"elevenlabs": {}}},
            state=AsyncTranscriptionStates.IN_PROGRESS,
            started_at=timezone.now(),
        )

    def _create_utterances(self, count=2, duration_ms=1000, transcription_attempt_count=0):
        chunks = self._create_audio_chunks(count=count, duration_ms=duration_ms)
        return [
            Utterance.objects.create(
                recording=self.recording,
                async_transcription=self.async_transcription,
                participant=self.participant,
                audio_chunk=chunk,
                timestamp_ms=chunk.timestamp_ms,
                duration_ms=chunk.duration_ms,
                transcription_attempt_count=transcription_attempt_count,
            )
            for chunk in chunks
        ]

    def _create_third_party_transcription_job(self, utterances, state=ThirdPartyTranscriptionJobStates.PENDING, failure_data=None, provider_job_id="request-123"):
        third_party_transcription_job = ThirdPartyTranscriptionJob.objects.create(
            recording=self.recording,
            provider=TranscriptionProviders.ELEVENLABS,
            provider_job_id=provider_job_id,
            provider_job_data={"transcription_id": "transcription-456"},
            state=state,
            failure_data=failure_data,
        )
        third_party_transcription_job.utterances.set(utterances)
        return third_party_transcription_job

    def _elevenlabs_transcript_response_json(self):
        # With two 1 second utterances and 3 seconds of silence between them, the second utterance starts at 4 seconds
        return {
            "text": "hello world",
            "language_code": "en",
            "language_probability": 0.98,
            "words": [
                {"text": "hello", "start": 0.1, "end": 0.5, "type": "word", "speaker_id": "speaker_0"},
                {"text": " ", "start": 0.5, "end": 4.2, "type": "spacing"},
                {"text": "world", "start": 4.2, "end": 4.6, "type": "word", "speaker_id": "speaker_0"},
            ],
        }


class TestElevenLabsUsesGroupedUtterances(ElevenLabsAsyncTranscriptionTestCase):
    def test_elevenlabs_transcription_uses_grouped_utterances(self):
        self.assertEqual(self.async_transcription.transcription_provider, TranscriptionProviders.ELEVENLABS)
        self.assertTrue(self.async_transcription.use_grouped_utterances)

    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_utterance_group_is_transcribed_synchronously_by_default(self, mock_get_mp3, mock_post):
        utterances = self._create_utterances(count=2)
        mock_get_mp3.return_value = b"fake-mp3-data"
        mock_post.return_value = _mock_response(200, self._elevenlabs_transcript_response_json())

        process_utterance_group_for_async_transcription([u.id for u in utterances])

        self.assertNotIn("webhook", mock_post.call_args.kwargs["data"])
        self.assertEqual(mock_post.call_args.kwargs["headers"]["xi-api-key"], "test_elevenlabs_api_key")
        self.assertFalse(ThirdPartyTranscriptionJob.objects.exists())

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.failure_data)
        self.assertEqual(utterances[0].transcription["transcript"], "hello")
        self.assertEqual(utterances[1].transcription["transcript"], "world")
        self.assertAlmostEqual(utterances[1].transcription["words"][0]["start"], 0.2, places=2)


class TestShouldCreateThirdPartyTranscriptionJob(ElevenLabsAsyncTranscriptionTestCase):
    def test_disabled_by_default_for_elevenlabs(self):
        utterances = self._create_utterances(count=1)
        self.assertFalse(should_create_third_party_transcription_job_for_utterance_group(utterances))

    @mock.patch.dict(os.environ, {"USE_THIRD_PARTY_TRANSCRIPTION_JOBS_FOR_ELEVENLABS_ASYNC_TRANSCRIPTION": "true"})
    def test_enabled_with_env_var_for_elevenlabs(self):
        utterances = self._create_utterances(count=1)
        self.assertTrue(should_create_third_party_transcription_job_for_utterance_group(utterances))

    @mock.patch.dict(os.environ, {"USE_THIRD_PARTY_TRANSCRIPTION_JOBS_FOR_ELEVENLABS_ASYNC_TRANSCRIPTION": "true"})
    def test_never_enabled_for_other_providers(self):
        self.async_transcription.settings = {"transcription_settings": {"assembly_ai": {}}}
        self.async_transcription.save()
        utterances = self._create_utterances(count=1)
        self.assertFalse(should_create_third_party_transcription_job_for_utterance_group(utterances))


@mock.patch.dict(os.environ, {"USE_THIRD_PARTY_TRANSCRIPTION_JOBS_FOR_ELEVENLABS_ASYNC_TRANSCRIPTION": "true"})
class TestCreateThirdPartyTranscriptionJob(ElevenLabsAsyncTranscriptionTestCase):
    """Tests for submitting an utterance group to ElevenLabs as a third party transcription job."""

    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_creates_a_pending_job_without_writing_transcriptions(self, mock_get_mp3, mock_post):
        utterances = self._create_utterances(count=3)
        mock_get_mp3.return_value = b"fake-mp3-data"
        mock_post.return_value = _mock_response(202, {"request_id": "request-abc", "transcription_id": "transcription-def"})

        process_utterance_group_for_async_transcription([u.id for u in utterances])

        self.assertTrue(mock_post.call_args.kwargs["data"]["webhook"])
        self.assertEqual(mock_post.call_args.args[0], "https://api.elevenlabs.io/v1/speech-to-text")

        third_party_transcription_job = ThirdPartyTranscriptionJob.objects.get()
        self.assertEqual(third_party_transcription_job.recording, self.recording)
        self.assertEqual(third_party_transcription_job.provider, TranscriptionProviders.ELEVENLABS)
        self.assertEqual(third_party_transcription_job.provider_job_id, "request-abc")
        self.assertEqual(third_party_transcription_job.provider_job_data, {"transcription_id": "transcription-def"})
        self.assertEqual(third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.PENDING)
        self.assertEqual(set(third_party_transcription_job.utterances.values_list("id", flat=True)), {u.id for u in utterances})

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertIsNone(utterance.failure_data)

    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_invalid_credentials_marks_all_utterances_failed(self, mock_get_mp3, mock_post):
        utterances = self._create_utterances(count=2)
        mock_get_mp3.return_value = b"fake-mp3-data"
        mock_post.return_value = _mock_response(401)

        process_utterance_group_for_async_transcription([u.id for u in utterances])

        self.assertFalse(ThirdPartyTranscriptionJob.objects.exists())
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.CREDENTIALS_INVALID)

    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_missing_credentials_marks_all_utterances_failed(self, mock_get_mp3, mock_post):
        self.elevenlabs_credentials.delete()
        utterances = self._create_utterances(count=2)

        process_utterance_group_for_async_transcription([u.id for u in utterances])

        mock_post.assert_not_called()
        self.assertFalse(ThirdPartyTranscriptionJob.objects.exists())
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND)

    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_response_missing_transcription_id_is_retried(self, mock_get_mp3, mock_post):
        utterances = self._create_utterances(count=2)
        mock_get_mp3.return_value = b"fake-mp3-data"
        mock_post.return_value = _mock_response(202, {"request_id": "request-abc"})

        with self.assertRaises(Exception):
            process_utterance_group_for_async_transcription([u.id for u in utterances])

        self.assertFalse(ThirdPartyTranscriptionJob.objects.exists())
        utterances[0].refresh_from_db()
        self.assertEqual(utterances[0].transcription_attempt_count, 1)
        self.assertIsNone(utterances[0].failure_data)

    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_retryable_failure_after_max_attempts_marks_all_utterances_failed(self, mock_get_mp3, mock_post):
        utterances = self._create_utterances(count=2, transcription_attempt_count=5)
        mock_get_mp3.return_value = b"fake-mp3-data"
        mock_post.return_value = _mock_response(500, text="server error")

        process_utterance_group_for_async_transcription([u.id for u in utterances])

        self.assertFalse(ThirdPartyTranscriptionJob.objects.exists())
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED)
            self.assertEqual(utterance.failure_data["status_code"], 500)


class TestElevenLabsWebhook(ElevenLabsAsyncTranscriptionTestCase):
    """Tests for the ElevenLabs speech-to-text webhook endpoint."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.utterances = self._create_utterances(count=2)
        self.third_party_transcription_job = self._create_third_party_transcription_job(self.utterances)

        patcher = mock.patch("bots.external_webhooks_views.process_utterance_group_for_async_transcription_upon_third_party_job_termination")
        self.mock_termination_task = patcher.start()
        self.addCleanup(patcher.stop)

    def _post_webhook(self, payload):
        body = payload if isinstance(payload, str) else json.dumps(payload)
        return self.client.post("/external_webhooks/elevenlabs", data=body, content_type="application/json")

    def test_transcription_event_completes_job_and_launches_termination_task(self):
        response = self._post_webhook({"type": "speech_to_text_transcription", "data": {"request_id": "request-123"}})

        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.COMPLETE)
        self.assertIsNone(self.third_party_transcription_job.failure_data)
        self.mock_termination_task.delay.assert_called_once_with(self.third_party_transcription_job.id)

    def test_error_event_fails_job_and_launches_termination_task(self):
        response = self._post_webhook({"type": "webhook_error", "request_id": "request-123", "error_message": "Audio could not be decoded"})

        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.FAILED)
        self.assertEqual(self.third_party_transcription_job.failure_data, {"error_message": "Audio could not be decoded"})
        self.mock_termination_task.delay.assert_called_once_with(self.third_party_transcription_job.id)

    def test_duplicate_event_does_not_launch_termination_task_twice(self):
        payload = {"type": "speech_to_text_transcription", "data": {"request_id": "request-123"}}

        self.assertEqual(self._post_webhook(payload).status_code, 200)
        self.assertEqual(self._post_webhook(payload).status_code, 200)

        self.mock_termination_task.delay.assert_called_once_with(self.third_party_transcription_job.id)

    def test_error_event_after_completion_does_not_change_job(self):
        self._post_webhook({"type": "speech_to_text_transcription", "data": {"request_id": "request-123"}})
        self._post_webhook({"type": "webhook_error", "request_id": "request-123", "error_message": "late error"})

        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.COMPLETE)
        self.assertIsNone(self.third_party_transcription_job.failure_data)
        self.mock_termination_task.delay.assert_called_once()

    def test_unknown_request_id_is_ignored(self):
        response = self._post_webhook({"type": "speech_to_text_transcription", "data": {"request_id": "unknown-request"}})

        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.PENDING)
        self.mock_termination_task.delay.assert_not_called()

    def test_job_from_another_provider_with_same_id_is_ignored(self):
        self.third_party_transcription_job.provider = TranscriptionProviders.ASSEMBLY_AI
        self.third_party_transcription_job.save()

        response = self._post_webhook({"type": "speech_to_text_transcription", "data": {"request_id": "request-123"}})

        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.PENDING)
        self.mock_termination_task.delay.assert_not_called()

    def test_unhandled_event_type_is_ignored(self):
        response = self._post_webhook({"type": "some_other_event", "data": {"request_id": "request-123"}})

        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.PENDING)
        self.mock_termination_task.delay.assert_not_called()

    def test_invalid_json_returns_400(self):
        response = self._post_webhook("not json")

        self.assertEqual(response.status_code, 400)
        self.mock_termination_task.delay.assert_not_called()


class TestElevenLabsProjectWebhook(ElevenLabsAsyncTranscriptionTestCase):
    """Tests for the per-project ElevenLabs speech-to-text webhook endpoint, which verifies the signature of every event."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.elevenlabs_credentials.set_credentials({"api_key": "test_elevenlabs_api_key", "webhook_secret": "wsec_test_secret"})
        self.utterances = self._create_utterances(count=2)
        self.third_party_transcription_job = self._create_third_party_transcription_job(self.utterances)
        self.body = json.dumps({"type": "speech_to_text_transcription", "data": {"request_id": "request-123"}})

        patcher = mock.patch("bots.external_webhooks_views.process_utterance_group_for_async_transcription_upon_third_party_job_termination")
        self.mock_termination_task = patcher.start()
        self.addCleanup(patcher.stop)

    def _signature_header(self, body, secret="wsec_test_secret", timestamp=None):
        timestamp = int(time.time()) if timestamp is None else timestamp
        signature = hmac.new(secret.encode("utf-8"), f"{timestamp}.{body}".encode("utf-8"), hashlib.sha256).hexdigest()
        return f"t={timestamp},v0={signature}"

    def _post_webhook(self, body, signature_header=None, project=None):
        headers = {"ElevenLabs-Signature": signature_header} if signature_header is not None else {}
        return self.client.post(f"/external_webhooks/elevenlabs/projects/{(project or self.project).object_id}", data=body, content_type="application/json", headers=headers)

    def _assert_job_is_untouched(self):
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.PENDING)
        self.mock_termination_task.delay.assert_not_called()

    def _assert_rejected(self, response):
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.content, b"")
        self._assert_job_is_untouched()

    def _assert_accepted(self, response):
        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.COMPLETE)
        self.mock_termination_task.delay.assert_called_once_with(self.third_party_transcription_job.id)

    def test_valid_signature_is_accepted(self):
        self._assert_accepted(self._post_webhook(self.body, self._signature_header(self.body)))

    def test_error_event_with_valid_signature_fails_job(self):
        body = json.dumps({"type": "webhook_error", "request_id": "request-123", "error_message": "Audio could not be decoded"})

        response = self._post_webhook(body, self._signature_header(body))

        self.assertEqual(response.status_code, 200)
        self.third_party_transcription_job.refresh_from_db()
        self.assertEqual(self.third_party_transcription_job.state, ThirdPartyTranscriptionJobStates.FAILED)
        self.mock_termination_task.delay.assert_called_once_with(self.third_party_transcription_job.id)

    def test_signature_from_another_secret_is_rejected(self):
        self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, secret="wsec_other_secret")))

    def test_signature_for_another_body_is_rejected(self):
        other_body = json.dumps({"type": "speech_to_text_transcription", "data": {"request_id": "request-456"}})
        self._assert_rejected(self._post_webhook(self.body, self._signature_header(other_body)))

    def test_missing_signature_is_rejected(self):
        self._assert_rejected(self._post_webhook(self.body))

    def test_malformed_signature_is_rejected(self):
        for signature_header in ["", "garbage", "t=,v0=", "t=abc,v0=abc", f"t={int(time.time())}", "v0=abc", f"t={int(time.time())},v0=é"]:
            with self.subTest(signature_header=signature_header):
                self._assert_rejected(self._post_webhook(self.body, signature_header))

    def test_oversized_timestamp_is_rejected(self):
        for timestamp in ["9" * 13, "9" * 309, "9" * 5000]:
            with self.subTest(timestamp_length=len(timestamp)):
                self._assert_rejected(self._post_webhook(self.body, f"t={timestamp},v0=abc"))
                self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, timestamp=timestamp)))

    def test_stale_timestamp_is_rejected(self):
        stale_timestamp = int(time.time()) - 31 * 60
        self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, timestamp=stale_timestamp)))

    def test_timestamp_within_tolerance_is_accepted(self):
        recent_timestamp = int(time.time()) - 29 * 60
        self._assert_accepted(self._post_webhook(self.body, self._signature_header(self.body, timestamp=recent_timestamp)))

    def test_timestamp_far_in_the_future_is_rejected(self):
        future_timestamp = int(time.time()) + 31 * 60
        self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, timestamp=future_timestamp)))

    def test_invalid_signature_is_rejected_before_the_payload_is_parsed(self):
        self._assert_rejected(self._post_webhook("not json", self._signature_header("not json", secret="wsec_other_secret")))

    def test_invalid_json_with_valid_signature_returns_400(self):
        self._assert_rejected(self._post_webhook("not json", self._signature_header("not json")))

    def test_project_without_webhook_secret_rejects_everything(self):
        for credentials in [{"api_key": "test_elevenlabs_api_key"}, {"api_key": "test_elevenlabs_api_key", "webhook_secret": ""}]:
            with self.subTest(credentials=credentials):
                self.elevenlabs_credentials.set_credentials(credentials)
                self._assert_rejected(self._post_webhook(self.body))
                self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body)))
                self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, secret="")))

    def test_project_without_elevenlabs_credentials_rejects_everything(self):
        self.elevenlabs_credentials.delete()
        self._assert_rejected(self._post_webhook(self.body))
        self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, secret="")))

    def test_unknown_project_is_rejected(self):
        response = self.client.post("/external_webhooks/elevenlabs/projects/proj_doesnotexist", data=self.body, content_type="application/json", headers={"ElevenLabs-Signature": self._signature_header(self.body)})
        self._assert_rejected(response)

    def test_job_of_another_project_is_ignored(self):
        # Projects that share an ElevenLabs workspace receive each other's events, signed with their own webhook's secret
        other_project = Project.objects.create(name="Other Project", organization=self.organization)
        other_credentials = Credentials.objects.create(project=other_project, credential_type=Credentials.CredentialTypes.ELEVENLABS)
        other_credentials.set_credentials({"api_key": "other_api_key", "webhook_secret": "wsec_other_secret"})

        response = self._post_webhook(self.body, self._signature_header(self.body, secret="wsec_other_secret"), project=other_project)

        self.assertEqual(response.status_code, 200)
        self._assert_job_is_untouched()

    def test_secret_of_another_project_is_rejected(self):
        other_project = Project.objects.create(name="Other Project", organization=self.organization)
        other_credentials = Credentials.objects.create(project=other_project, credential_type=Credentials.CredentialTypes.ELEVENLABS)
        other_credentials.set_credentials({"api_key": "other_api_key", "webhook_secret": "wsec_other_secret"})

        self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body, secret="wsec_other_secret")))

    def test_global_endpoint_ignores_jobs_of_projects_with_a_webhook_secret(self):
        for signature_header in [None, self._signature_header(self.body)]:
            with self.subTest(signature_header=signature_header):
                headers = {"ElevenLabs-Signature": signature_header} if signature_header else {}
                response = self.client.post("/external_webhooks/elevenlabs", data=self.body, content_type="application/json", headers=headers)

                self.assertEqual(response.status_code, 200)
                self._assert_job_is_untouched()

    def _make_credentials_unreadable(self):
        # Like a record that is still encrypted with a key this process no longer has
        Credentials.objects.filter(id=self.elevenlabs_credentials.id).update(_encrypted_data=b"not-a-valid-fernet-token")

    def _event_bodies(self):
        return [self.body, json.dumps({"type": "webhook_error", "request_id": "request-123", "error_message": "Audio could not be decoded"})]

    def test_project_endpoint_rejects_everything_when_credentials_are_unreadable(self):
        self._make_credentials_unreadable()
        for body in self._event_bodies():
            for signature_header in [None, self._signature_header(body), self._signature_header(body, secret="")]:
                with self.subTest(body=body, signature_header=signature_header):
                    self._assert_rejected(self._post_webhook(body, signature_header))

    def test_global_endpoint_ignores_jobs_of_projects_with_unreadable_credentials(self):
        self._make_credentials_unreadable()
        for body in self._event_bodies():
            with self.subTest(body=body):
                response = self.client.post("/external_webhooks/elevenlabs", data=body, content_type="application/json")

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"")
                self._assert_job_is_untouched()

    def test_credentials_that_are_not_valid_json_are_treated_as_unreadable(self):
        with mock.patch("bots.models.decrypt_credentials", return_value=b"not json"):
            self._assert_rejected(self._post_webhook(self.body, self._signature_header(self.body)))
            response = self.client.post("/external_webhooks/elevenlabs", data=self.body, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self._assert_job_is_untouched()

    def test_global_endpoint_accepts_jobs_of_projects_without_a_webhook_secret(self):
        self.elevenlabs_credentials.set_credentials({"api_key": "test_elevenlabs_api_key"})

        self._assert_accepted(self.client.post("/external_webhooks/elevenlabs", data=self.body, content_type="application/json"))


class TestElevenLabsCredentialsWebhookSecret(ElevenLabsAsyncTranscriptionTestCase):
    """Tests for saving the webhook secret with the ElevenLabs credentials in the dashboard."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="admin", email="admin@example.com", password="testpassword123", role=UserRole.ADMIN)
        self.user.organization = self.organization
        self.user.save()
        self.client = Client()
        self.client.force_login(self.user)

    def _save_credentials(self, data):
        return self.client.post(reverse("projects:create-credentials", kwargs={"object_id": self.project.object_id}), data={"credential_type": Credentials.CredentialTypes.ELEVENLABS, **data})

    def test_webhook_secret_is_saved_and_webhook_url_is_shown(self):
        response = self._save_credentials({"api_key": "new_api_key", "webhook_secret": " wsec_new_secret "})

        self.assertEqual(response.status_code, 200)
        self.elevenlabs_credentials.refresh_from_db()
        self.assertEqual(self.elevenlabs_credentials.get_credentials(), {"api_key": "new_api_key", "webhook_secret": "wsec_new_secret"})
        self.assertContains(response, f"/external_webhooks/elevenlabs/projects/{self.project.object_id}")
        self.assertNotContains(response, "wsec_new_secret")

    def test_webhook_secret_is_optional(self):
        for data in [{"api_key": "new_api_key"}, {"api_key": "new_api_key", "webhook_secret": "  "}]:
            with self.subTest(data=data):
                response = self._save_credentials(data)

                self.assertEqual(response.status_code, 200)
                self.elevenlabs_credentials.refresh_from_db()
                self.assertEqual(self.elevenlabs_credentials.get_credentials(), {"api_key": "new_api_key"})
                self.assertContains(response, "Webhook Secret: not set")

    def test_api_key_is_still_required(self):
        response = self._save_credentials({"webhook_secret": "wsec_new_secret"})

        self.assertEqual(response.status_code, 400)
        self.elevenlabs_credentials.refresh_from_db()
        self.assertEqual(self.elevenlabs_credentials.get_credentials(), {"api_key": "test_elevenlabs_api_key"})


class TestProcessUtteranceGroupUponThirdPartyJobTermination(ElevenLabsAsyncTranscriptionTestCase):
    """Tests for the process_utterance_group_for_async_transcription_upon_third_party_job_termination task."""

    @mock.patch("bots.transcription_utils.requests.get")
    def test_completed_job_fetches_transcript_and_splits_it_across_utterances(self, mock_get):
        utterances = self._create_utterances(count=2)
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.COMPLETE)
        mock_get.return_value = _mock_response(200, self._elevenlabs_transcript_response_json())

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        mock_get.assert_called_once()
        self.assertEqual(mock_get.call_args.args[0], "https://api.elevenlabs.io/v1/speech-to-text/transcripts/transcription-456")
        self.assertEqual(mock_get.call_args.kwargs["headers"]["xi-api-key"], "test_elevenlabs_api_key")

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.failure_data)
            self.assertEqual(utterance.transcription["language"], "en")

        self.assertEqual(utterances[0].transcription["transcript"], "hello")
        self.assertEqual(utterances[0].transcription["words"], [{"word": "hello", "start": 0.1, "end": 0.5, "speaker": "speaker_0"}])
        self.assertEqual(utterances[1].transcription["transcript"], "world")
        self.assertAlmostEqual(utterances[1].transcription["words"][0]["start"], 0.2, places=2)
        self.assertAlmostEqual(utterances[1].transcription["words"][0]["end"], 0.6, places=2)
        self.assertEqual(utterances[0].transcription_attempt_count, 1)

    @mock.patch("bots.transcription_utils.requests.get")
    def test_low_language_probability_writes_empty_transcripts(self, mock_get):
        utterances = self._create_utterances(count=2)
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.COMPLETE)
        mock_get.return_value = _mock_response(200, {**self._elevenlabs_transcript_response_json(), "language_probability": 0.2})

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.failure_data)
            self.assertEqual(utterance.transcription["transcript"], "")
            self.assertEqual(utterance.transcription["words"], [])

    @mock.patch("bots.transcription_utils.requests.get")
    def test_failed_job_marks_all_utterances_failed_without_fetching_transcript(self, mock_get):
        utterances = self._create_utterances(count=2)
        third_party_transcription_job = self._create_third_party_transcription_job(
            utterances,
            state=ThirdPartyTranscriptionJobStates.FAILED,
            failure_data={"error_message": "Audio could not be decoded"},
        )

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        mock_get.assert_not_called()
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.THIRD_PARTY_TRANSCRIPTION_JOB_FAILED)
            self.assertEqual(utterance.failure_data["provider_failure_data"], {"error_message": "Audio could not be decoded"})

    @mock.patch("bots.transcription_utils.requests.get")
    def test_pending_job_is_skipped(self, mock_get):
        utterances = self._create_utterances(count=2)
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.PENDING)

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        mock_get.assert_not_called()
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertIsNone(utterance.failure_data)
            self.assertEqual(utterance.transcription_attempt_count, 0)

    @mock.patch("bots.transcription_utils.requests.get")
    def test_missing_job_is_skipped(self, mock_get):
        process_utterance_group_for_async_transcription_upon_third_party_job_termination(999999)

        mock_get.assert_not_called()

    @mock.patch("bots.transcription_utils.requests.get")
    def test_already_transcribed_utterances_are_not_fetched_again(self, mock_get):
        utterances = self._create_utterances(count=2)
        utterances[0].transcription = {"transcript": "already done", "words": []}
        utterances[0].save()
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.COMPLETE)

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        mock_get.assert_not_called()
        utterances[0].refresh_from_db()
        self.assertEqual(utterances[0].transcription["transcript"], "already done")

    @mock.patch("bots.transcription_utils.requests.get")
    def test_retryable_transcript_retrieval_failure_is_retried(self, mock_get):
        utterances = self._create_utterances(count=2)
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.COMPLETE)
        mock_get.return_value = _mock_response(500, text="server error")

        with self.assertRaises(Exception):
            process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertIsNone(utterance.failure_data)
        self.assertEqual(utterances[0].transcription_attempt_count, 1)

    @mock.patch("bots.transcription_utils.requests.get")
    def test_retryable_failure_after_max_attempts_marks_all_utterances_failed(self, mock_get):
        utterances = self._create_utterances(count=2, transcription_attempt_count=5)
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.COMPLETE)
        mock_get.return_value = _mock_response(429)

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.RATE_LIMIT_EXCEEDED)

    @mock.patch("bots.transcription_utils.requests.get")
    def test_invalid_credentials_marks_all_utterances_failed(self, mock_get):
        utterances = self._create_utterances(count=2)
        third_party_transcription_job = self._create_third_party_transcription_job(utterances, state=ThirdPartyTranscriptionJobStates.COMPLETE)
        mock_get.return_value = _mock_response(401)

        process_utterance_group_for_async_transcription_upon_third_party_job_termination(third_party_transcription_job.id)

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertEqual(utterance.failure_data["reason"], TranscriptionFailureReasons.CREDENTIALS_INVALID)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
@mock.patch.dict(os.environ, {"USE_THIRD_PARTY_TRANSCRIPTION_JOBS_FOR_ELEVENLABS_ASYNC_TRANSCRIPTION": "true"})
class TestEndToEndElevenLabsThirdPartyTranscriptionJob(ElevenLabsAsyncTranscriptionTestCase):
    """Submitting the group, receiving the ElevenLabs webhook and writing the transcriptions."""

    @mock.patch("bots.transcription_utils.requests.get")
    @mock.patch("bots.transcription_utils.requests.post")
    @mock.patch("bots.transcription_utils.get_mp3_for_utterance_group")
    def test_webhook_triggers_transcriptions_to_be_written(self, mock_get_mp3, mock_post, mock_get):
        utterances = self._create_utterances(count=2)
        mock_get_mp3.return_value = b"fake-mp3-data"
        mock_post.return_value = _mock_response(202, {"request_id": "request-abc", "transcription_id": "transcription-456"})
        mock_get.return_value = _mock_response(200, self._elevenlabs_transcript_response_json())

        process_utterance_group_for_async_transcription([u.id for u in utterances])

        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.transcription)
        mock_get.assert_not_called()

        response = Client().post(
            "/external_webhooks/elevenlabs",
            data=json.dumps({"type": "speech_to_text_transcription", "data": {"request_id": "request-abc"}}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        self.assertEqual(ThirdPartyTranscriptionJob.objects.get().state, ThirdPartyTranscriptionJobStates.COMPLETE)
        for utterance in utterances:
            utterance.refresh_from_db()
            self.assertIsNone(utterance.failure_data)
        self.assertEqual(utterances[0].transcription["transcript"], "hello")
        self.assertEqual(utterances[1].transcription["transcript"], "world")
