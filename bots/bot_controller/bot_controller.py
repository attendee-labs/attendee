import json
import logging
import os
import signal
import threading
import time
import traceback
from base64 import b64decode
from datetime import timedelta

import gi
import redis
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import InterfaceError, OperationalError, connection
from django.utils import timezone

from bots.automatic_leave_configuration import AutomaticLeaveConfiguration
from bots.bot_adapter import BotAdapter
from bots.bot_controller.bot_websocket_client_manager import BotWebsocketClientManager
from bots.bot_controller.main_thread_executor import MainThreadExecutor
from bots.bot_launchers import launcher_for_this_bot
from bots.bot_sso_utils import create_google_meet_sign_in_session
from bots.bots_api_utils import BotCreationSource
from bots.external_callback_utils import get_zoom_tokens
from bots.meeting_url_utils import meeting_type_from_url, parse_zoom_registrant_token
from bots.models import (
    AudioChunk,
    Bot,
    BotChatMessageReactionRequestManager,
    BotChatMessageRequestManager,
    BotChatMessageRequestStates,
    BotDebugScreenshot,
    BotEventManager,
    BotEventSubTypes,
    BotEventTypes,
    BotLogEntryLevels,
    BotLogEntryTypes,
    BotLoginGroup,
    BotLoginPlatform,
    BotLogManager,
    BotMediaRequestManager,
    BotMediaRequestMediaTypes,
    BotMediaRequestStates,
    BotStates,
    ChatMessage,
    ChatMessageToOptions,
    Credentials,
    MeetingTypes,
    Participant,
    ParticipantEvent,
    ParticipantEventTypes,
    RealtimeTriggerTypes,
    Recording,
    RecordingFormats,
    RecordingManager,
    RecordingTypes,
    TranscriptionProviders,
    Utterance,
    WebhookTriggerTypes,
)
from bots.per_participant_realtime_video_configuration import (
    PerParticipantRealtimeVideoConfiguration,
    PerParticipantRealtimeVideoSourceConfiguration,
)
from bots.per_participant_video_snapshot_store import PerParticipantVideoSnapshotStore
from bots.webhook_payloads import chat_message_webhook_payload, participant_event_webhook_payload, utterance_webhook_payload
from bots.webhook_utils import trigger_webhook
from bots.websocket_payloads import mixed_audio_websocket_payload, per_participant_audio_websocket_payload, per_participant_video_websocket_payload
from bots.zoom_oauth_connections_utils import get_zoom_tokens_via_zoom_oauth_app
from bots.zoom_rtms_adapter.rtms_gstreamer_pipeline import RTMSGstreamerPipeline

from .audio_chunk_uploader import AudioChunkUploader
from .audio_output_manager import AudioOutputManager
from .azure_file_uploader import AzureFileUploader
from .bot_resource_snapshot_taker import BotResourceSnapshotTaker
from .closed_caption_manager import ClosedCaptionManager
from .grouped_closed_caption_manager import GroupedClosedCaptionManager
from .gstreamer_pipeline import GstreamerPipeline
from .media_capture_health_monitor import CaptionsWithoutPerParticipantAudioCheck, MediaCaptureHealthMonitor, MediaCaptureIssue, MediaCaptureIssueType
from .per_participant_non_streaming_audio_input_manager import PerParticipantNonStreamingAudioInputManager
from .per_participant_streaming_audio_input_manager import PerParticipantStreamingAudioInputManager
from .pipeline_configuration import PipelineConfiguration
from .realtime_audio_output_manager import RealtimeAudioOutputManager
from .rtmp_client import RTMPClient
from .s3_file_uploader import S3FileUploader
from .screen_and_audio_recorder import ScreenAndAudioRecorder
from .video_output_manager import VideoOutputManager
from .webpage_streamer_manager import WebpageStreamerManager

gi.require_version("GLib", "2.0")
from gi.repository import GLib

logger = logging.getLogger(__name__)

# How long the bot keeps retrying after losing its database connection before it gives up.
DB_CONNECTION_LOST_GRACE_SECONDS = 30


class BotController:
    # Default wait time for utterance termination (5 minutes)
    UTTERANCE_TERMINATION_WAIT_TIME_SECONDS = 300

    def use_streaming_transcription(self):
        provider = self.get_recording_transcription_provider()
        if provider == TranscriptionProviders.KYUTAI:
            return True
        if provider == TranscriptionProviders.DEEPGRAM:
            return self.bot_in_db.transcription_settings.deepgram_use_streaming()
        return False

    def per_participant_audio_input_manager(self):
        # Use streaming manager for providers that support streaming
        if self.use_streaming_transcription():
            return self.per_participant_streaming_audio_input_manager
        else:
            return self.per_participant_non_streaming_audio_input_manager

    def save_utterances_for_individual_audio_chunks(self):
        return self.get_recording_transcription_provider() not in (TranscriptionProviders.NO_TRANSCRIPTION, TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM)

    def save_utterances_for_closed_captions(self):
        return self.get_recording_transcription_provider() == TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM

    def should_capture_audio_chunks(self):
        return self.save_utterances_for_individual_audio_chunks() or self.bot_in_db.record_async_transcription_audio_chunks()

    def disable_incoming_video_for_web_bots(self):
        return not (self.pipeline_configuration.record_video or self.pipeline_configuration.rtmp_stream_video or self.pipeline_configuration.websocket_stream_per_participant_video)

    def should_modify_dom_for_video_recording_for_web_bots(self):
        return self.pipeline_configuration.record_video or self.pipeline_configuration.rtmp_stream_video

    # Constructs the callback we'll use to receive per-participant audio chunks
    # A single chunk can be routed to multiple sinks at once:
    #   - the per-participant audio input manager, which transcribes it and stores the audio chunks for post-meeting transcription
    #   - the websocket client, when per-participant audio is being streamed via websocket
    #   - the room sync client, when per-participant audio is being mirrored into a LiveKit room
    def get_per_participant_audio_chunk_sinks(self):
        sinks = []

        if self.should_capture_audio_chunks():
            sinks.append(("per-participant audio input manager", self.per_participant_audio_input_manager().add_chunk))
        if self.pipeline_configuration.websocket_stream_per_participant_audio:
            sinks.append(("websocket client", self.send_per_participant_audio_chunk_to_websocket_client))
        if self.pipeline_configuration.room_sync_stream_per_participant_audio:
            sinks.append(("room sync client", self.send_per_participant_audio_chunk_to_room_sync_client))

        return sinks

    def get_per_participant_audio_chunk_callback(self):
        sinks = self.get_per_participant_audio_chunk_sinks()

        if not sinks:
            return None

        logger.info(f"In get_per_participant_audio_chunk_callback, passing per-participant audio chunk to: {', '.join(name for name, _ in sinks)}")

        if len(sinks) == 1:
            return sinks[0][1]

        callbacks = [callback for _, callback in sinks]

        def send_to_all(speaker_id, chunk_time, chunk_bytes):
            for callback in callbacks:
                callback(speaker_id, chunk_time, chunk_bytes)

        return send_to_all

    def send_per_participant_audio_chunk_to_websocket_client(self, speaker_id, chunk_time, chunk_bytes):
        if not self.websocket_client_manager:
            return

        payload = per_participant_audio_websocket_payload(
            participant_uuid=speaker_id,
            chunk=chunk_bytes,
            input_sample_rate=self.get_per_participant_audio_sample_rate(),
            output_sample_rate=self.bot_in_db.websocket_per_participant_audio_sample_rate(),
            bot_object_id=self.bot_in_db.object_id,
        )

        self.websocket_client_manager.send_per_participant_audio(payload)

    def send_per_participant_audio_chunk_to_room_sync_client(self, speaker_id, chunk_time, chunk_bytes):
        if not self.room_sync_client:
            return

        self.room_sync_client.send_audio_chunk(speaker_id, chunk_bytes)

    def create_google_meet_bot_login_session(self):
        if not self.bot_in_db.google_meet_use_bot_login():
            return None
        # LRU for least recently used in the group
        lru_google_meet_bot_login = BotLoginGroup.first_available_login(project=self.bot_in_db.project, platform=BotLoginPlatform.GOOGLE_MEET, group_name=self.bot_in_db.google_meet_login_group_name())
        if not lru_google_meet_bot_login:
            return None
        lru_google_meet_bot_login.last_used_at = timezone.now()
        lru_google_meet_bot_login.save(update_fields=["last_used_at"])
        session_id = create_google_meet_sign_in_session(self.bot_in_db, lru_google_meet_bot_login)
        return {
            "session_id": session_id,
            "login_email": lru_google_meet_bot_login.email,
            "login_domain": lru_google_meet_bot_login.workspace_domain,
        }

    def google_meet_bot_login_is_available(self):
        return self.bot_in_db.google_meet_use_bot_login() and BotLoginGroup.first_available_login(project=self.bot_in_db.project, platform=BotLoginPlatform.GOOGLE_MEET, group_name=self.bot_in_db.google_meet_login_group_name()) is not None

    def get_google_meet_bot_adapter(self):
        from bots.google_meet_bot_adapter import GoogleMeetBotAdapter

        return GoogleMeetBotAdapter(
            display_name=self.bot_in_db.name,
            bot_media_device_state_changed_by_other_participant_callback=self.on_bot_media_device_state_changed_by_other_participant,
            send_message_callback=self.on_message_from_adapter,
            add_audio_chunk_callback=self.get_per_participant_audio_chunk_callback(),
            meeting_url=self.bot_in_db.meeting_url,
            add_video_frame_callback=None,
            wants_any_video_frames_callback=None,
            add_mixed_audio_chunk_callback=self.add_mixed_audio_chunk_callback if self.pipeline_configuration.websocket_stream_audio else None,
            add_per_participant_video_frame_callback=self.add_per_participant_video_frame_callback if self.pipeline_configuration.websocket_stream_per_participant_video else None,
            upsert_caption_callback=self.closed_caption_manager.upsert_caption if self.save_utterances_for_closed_captions() else None,
            upsert_chat_message_callback=self.on_new_chat_message,
            add_participant_event_callback=self.on_new_participant_event,
            automatic_leave_configuration=self.automatic_leave_configuration,
            per_participant_realtime_video_configuration=self.per_participant_realtime_video_configuration,
            room_sync_source_participant_configuration=self.get_room_sync_source_participant_configuration(),
            add_encoded_mp4_chunk_callback=None,
            recording_view=self.bot_in_db.recording_view(),
            google_meet_closed_captions_language=self.bot_in_db.transcription_settings.google_meet_closed_captions_language(),
            should_create_debug_recording=self.bot_in_db.create_debug_recording(),
            start_recording_screen_callback=self.screen_and_audio_recorder.start_recording if self.screen_and_audio_recorder else None,
            stop_recording_screen_callback=self.screen_and_audio_recorder.stop_recording if self.screen_and_audio_recorder else None,
            video_frame_size=self.bot_in_db.recording_dimensions(),
            record_chat_messages_when_paused=self.bot_in_db.record_chat_messages_when_paused(),
            disable_incoming_video=self.disable_incoming_video_for_web_bots(),
            record_participant_speech_start_stop_events=self.bot_in_db.record_participant_speech_start_stop_events(),
            modify_dom_for_video_recording=self.should_modify_dom_for_video_recording_for_web_bots(),
            google_meet_bot_login_is_available=self.google_meet_bot_login_is_available(),
            google_meet_bot_login_should_be_used=self.bot_in_db.google_meet_login_mode_is_always(),
            # Guarantees db query is run on main thread, so no extra sql connection is added
            create_google_meet_bot_login_session_callback=self.main_thread_executor.wraps(
                self.create_google_meet_bot_login_session,
            ),
            ui_interaction_mode=self.bot_in_db.google_meet_ui_interaction_mode(),
            media_capture_health_signal_callback=self.on_media_capture_health_signal,
        )

    def retrieve_teams_bot_login_credentials(self):
        if not self.bot_in_db.teams_use_bot_login():
            return None
        # LRU for least recently used in the group
        lru_teams_bot_login = BotLoginGroup.first_available_login(project=self.bot_in_db.project, platform=BotLoginPlatform.TEAMS, group_name=self.bot_in_db.teams_login_group_name())
        if not lru_teams_bot_login:
            return None
        lru_teams_bot_login.last_used_at = timezone.now()
        lru_teams_bot_login.save(update_fields=["last_used_at"])
        return {
            "username": lru_teams_bot_login.email,
            "password": lru_teams_bot_login.get_credentials().get("password"),
        }

    def teams_bot_login_is_available(self):
        return self.bot_in_db.teams_use_bot_login() and BotLoginGroup.first_available_login(project=self.bot_in_db.project, platform=BotLoginPlatform.TEAMS, group_name=self.bot_in_db.teams_login_group_name()) is not None

    def get_teams_bot_identification_credentials(self):
        teams_bot_identification_credentials = self.bot_in_db.project.credentials.filter(credential_type=Credentials.CredentialTypes.TEAMS_BOT_IDENTIFICATION_CREDENTIALS).first()
        if not teams_bot_identification_credentials:
            return None

        # These credentials are optional, so a failure to read them should not prevent the bot from joining
        try:
            credentials = teams_bot_identification_credentials.get_credentials()
        except Exception as e:
            logger.warning(f"Failed to read Teams bot identification credentials: {e}")
            return None

        if not credentials:
            logger.warning("Teams bot identification credentials record exists but has no data")
            return None

        return credentials

    def get_teams_bot_adapter(self):
        from bots.teams_bot_adapter import TeamsBotAdapter

        return TeamsBotAdapter(
            display_name=self.bot_in_db.name,
            bot_media_device_state_changed_by_other_participant_callback=self.on_bot_media_device_state_changed_by_other_participant,
            send_message_callback=self.on_message_from_adapter,
            add_audio_chunk_callback=self.get_per_participant_audio_chunk_callback(),
            meeting_url=self.bot_in_db.meeting_url,
            add_video_frame_callback=None,
            wants_any_video_frames_callback=None,
            add_mixed_audio_chunk_callback=self.add_mixed_audio_chunk_callback if self.pipeline_configuration.websocket_stream_audio else None,
            add_per_participant_video_frame_callback=self.add_per_participant_video_frame_callback if self.pipeline_configuration.websocket_stream_per_participant_video else None,
            upsert_caption_callback=self.closed_caption_manager.upsert_caption if self.save_utterances_for_closed_captions() else None,
            upsert_chat_message_callback=self.on_new_chat_message,
            add_participant_event_callback=self.on_new_participant_event,
            automatic_leave_configuration=self.automatic_leave_configuration,
            per_participant_realtime_video_configuration=self.per_participant_realtime_video_configuration,
            room_sync_source_participant_configuration=self.get_room_sync_source_participant_configuration(),
            add_encoded_mp4_chunk_callback=None,
            recording_view=self.bot_in_db.recording_view(),
            teams_closed_captions_language=self.bot_in_db.transcription_settings.teams_closed_captions_language(),
            teams_closed_captions_language_enforcement_duration_seconds=self.bot_in_db.transcription_settings.teams_closed_captions_language_enforcement_duration_seconds(),
            should_create_debug_recording=self.bot_in_db.create_debug_recording(),
            start_recording_screen_callback=self.screen_and_audio_recorder.start_recording if self.screen_and_audio_recorder else None,
            stop_recording_screen_callback=self.screen_and_audio_recorder.stop_recording if self.screen_and_audio_recorder else None,
            video_frame_size=self.bot_in_db.recording_dimensions(),
            teams_bot_login_is_available=self.teams_bot_login_is_available(),
            teams_bot_login_should_be_used=self.bot_in_db.teams_login_mode_is_always(),
            # Guarantees db query is run on main thread, so no extra sql connection is added
            fetch_teams_bot_login_credentials_callback=self.main_thread_executor.wraps(
                self.retrieve_teams_bot_login_credentials,
            ),
            record_chat_messages_when_paused=self.bot_in_db.record_chat_messages_when_paused(),
            record_participant_speech_start_stop_events=self.bot_in_db.record_participant_speech_start_stop_events(),
            disable_incoming_video=self.disable_incoming_video_for_web_bots(),
            modify_dom_for_video_recording=self.should_modify_dom_for_video_recording_for_web_bots(),
            teams_bot_identification_credentials=self.get_teams_bot_identification_credentials(),
            media_capture_health_signal_callback=self.on_media_capture_health_signal,
        )

    def get_webex_service_app(self):
        return self.bot_in_db.project.webex_service_apps.first()

    def create_webex_guest_token(self):
        from bots.webex_bot_adapter.webex_guest_token import WebexAuthError, create_guest_token_from_refresh_token

        # The Service App is read on the main thread so no extra sql connection is added, and the requests to Webex stay on the adapter's thread
        webex_service_app = self.main_thread_executor.run(self.get_webex_service_app)
        if not webex_service_app or not webex_service_app.refresh_token:
            raise WebexAuthError("Authorized Webex Service App not found")

        return create_guest_token_from_refresh_token(
            webex_service_app.client_id,
            webex_service_app.client_secret,
            webex_service_app.refresh_token,
            subject=f"attendee-{self.bot_in_db.object_id}",
            display_name=self.bot_in_db.name,
        )

    def get_webex_bot_adapter(self):
        from bots.webex_bot_adapter import WebexBotAdapter

        return WebexBotAdapter(
            display_name=self.bot_in_db.name,
            bot_media_device_state_changed_by_other_participant_callback=self.on_bot_media_device_state_changed_by_other_participant,
            send_message_callback=self.on_message_from_adapter,
            add_audio_chunk_callback=self.get_per_participant_audio_chunk_callback(),
            meeting_url=self.bot_in_db.meeting_url,
            add_video_frame_callback=None,
            wants_any_video_frames_callback=None,
            add_mixed_audio_chunk_callback=self.add_mixed_audio_chunk_callback if self.pipeline_configuration.websocket_stream_audio else None,
            add_per_participant_video_frame_callback=self.add_per_participant_video_frame_callback if self.pipeline_configuration.websocket_stream_per_participant_video else None,
            upsert_caption_callback=self.closed_caption_manager.upsert_caption if self.save_utterances_for_closed_captions() else None,
            upsert_chat_message_callback=self.on_new_chat_message,
            add_participant_event_callback=self.on_new_participant_event,
            automatic_leave_configuration=self.automatic_leave_configuration,
            per_participant_realtime_video_configuration=self.per_participant_realtime_video_configuration,
            room_sync_source_participant_configuration=self.get_room_sync_source_participant_configuration(),
            add_encoded_mp4_chunk_callback=None,
            recording_view=self.bot_in_db.recording_view(),
            should_create_debug_recording=self.bot_in_db.create_debug_recording(),
            start_recording_screen_callback=self.screen_and_audio_recorder.start_recording if self.screen_and_audio_recorder else None,
            stop_recording_screen_callback=self.screen_and_audio_recorder.stop_recording if self.screen_and_audio_recorder else None,
            video_frame_size=self.bot_in_db.recording_dimensions(),
            record_chat_messages_when_paused=self.bot_in_db.record_chat_messages_when_paused(),
            disable_incoming_video=self.disable_incoming_video_for_web_bots(),
            record_participant_speech_start_stop_events=self.bot_in_db.record_participant_speech_start_stop_events(),
            create_guest_token_callback=self.create_webex_guest_token,
            media_capture_health_signal_callback=self.on_media_capture_health_signal,
        )

    def get_zoom_oauth_credentials_via_credentials_record(self):
        zoom_oauth_credentials_record = self.bot_in_db.project.credentials.filter(credential_type=Credentials.CredentialTypes.ZOOM_OAUTH).first()
        if not zoom_oauth_credentials_record:
            raise Exception("Zoom OAuth credentials not found")

        zoom_oauth_credentials = zoom_oauth_credentials_record.get_credentials()
        if not zoom_oauth_credentials:
            raise Exception("Zoom OAuth credentials data not found")

        return zoom_oauth_credentials

    def get_zoom_oauth_credentials_via_zoom_oauth_app(self):
        zoom_oauth_app = self.bot_in_db.project.zoom_oauth_apps.first()
        if not zoom_oauth_app:
            return

        return {"client_id": zoom_oauth_app.client_id, "client_secret": zoom_oauth_app.client_secret}

    def get_zoom_oauth_credentials(self):
        return self.get_zoom_oauth_credentials_via_zoom_oauth_app() or self.get_zoom_oauth_credentials_via_credentials_record()

    def get_zoom_tokens(self):
        zoom_tokens = {}
        if self.bot_in_db.zoom_tokens_callback_url():
            zoom_tokens = get_zoom_tokens(self.bot_in_db)
        else:
            zoom_tokens = get_zoom_tokens_via_zoom_oauth_app(self.bot_in_db)

        # Add registrant token if it exists, for meetings or webinars that require registration
        registrant_token = parse_zoom_registrant_token(self.bot_in_db.meeting_url)
        if registrant_token:
            zoom_tokens["registrant_token"] = registrant_token

        return zoom_tokens

    def get_zoom_oauth_credentials_and_tokens(self):
        return self.get_zoom_oauth_credentials(), self.get_zoom_tokens()

    def get_zoom_web_bot_adapter(self):
        from bots.zoom_web_bot_adapter import ZoomWebBotAdapter

        zoom_tokens = self.get_zoom_tokens()

        return ZoomWebBotAdapter(
            display_name=self.bot_in_db.name,
            bot_media_device_state_changed_by_other_participant_callback=self.on_bot_media_device_state_changed_by_other_participant,
            send_message_callback=self.on_message_from_adapter,
            add_audio_chunk_callback=self.get_per_participant_audio_chunk_callback(),
            meeting_url=self.bot_in_db.meeting_url,
            add_video_frame_callback=None,
            wants_any_video_frames_callback=None,
            add_mixed_audio_chunk_callback=self.add_mixed_audio_chunk_callback if self.pipeline_configuration.websocket_stream_audio else None,
            add_per_participant_video_frame_callback=self.add_per_participant_video_frame_callback if self.pipeline_configuration.websocket_stream_per_participant_video else None,
            upsert_caption_callback=self.closed_caption_manager.upsert_caption if self.save_utterances_for_closed_captions() else None,
            upsert_chat_message_callback=self.on_new_chat_message,
            add_participant_event_callback=self.on_new_participant_event,
            automatic_leave_configuration=self.automatic_leave_configuration,
            per_participant_realtime_video_configuration=self.per_participant_realtime_video_configuration,
            room_sync_source_participant_configuration=self.get_room_sync_source_participant_configuration(),
            add_encoded_mp4_chunk_callback=None,
            recording_view=self.bot_in_db.recording_view(),
            should_create_debug_recording=self.bot_in_db.create_debug_recording(),
            start_recording_screen_callback=self.screen_and_audio_recorder.start_recording if self.screen_and_audio_recorder else None,
            stop_recording_screen_callback=self.screen_and_audio_recorder.stop_recording if self.screen_and_audio_recorder else None,
            video_frame_size=self.bot_in_db.recording_dimensions(),
            zoom_oauth_credentials_callback=self.get_zoom_oauth_credentials,
            zoom_closed_captions_language=self.bot_in_db.transcription_settings.zoom_closed_captions_language(),
            webinar_user_email=self.bot_in_db.zoom_webinar_user_email(),
            should_ask_for_recording_permission=self.pipeline_configuration.record_audio or self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.websocket_stream_audio or self.pipeline_configuration.record_video or self.pipeline_configuration.rtmp_stream_video,
            record_chat_messages_when_paused=self.bot_in_db.record_chat_messages_when_paused(),
            disable_incoming_video=self.disable_incoming_video_for_web_bots(),
            modify_dom_for_video_recording=self.should_modify_dom_for_video_recording_for_web_bots(),
            record_participant_speech_start_stop_events=self.bot_in_db.record_participant_speech_start_stop_events(),
            zoom_tokens=zoom_tokens,
            add_per_participant_video_snapshot_callback=self.add_per_participant_video_snapshot_callback,
            media_capture_health_signal_callback=self.on_media_capture_health_signal,
        )

    def get_zoom_bot_adapter(self):
        from bots.zoom_bot_adapter import ZoomBotAdapter

        zoom_oauth_credentials, zoom_tokens = self.get_zoom_oauth_credentials_and_tokens()

        return ZoomBotAdapter(
            use_mixed_audio=self.pipeline_configuration.record_audio or self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.websocket_stream_audio,
            use_video=self.pipeline_configuration.record_video or self.pipeline_configuration.rtmp_stream_video,
            display_name=self.bot_in_db.name,
            send_message_callback=self.on_message_from_adapter,
            add_audio_chunk_callback=self.get_per_participant_audio_chunk_callback(),
            zoom_client_id=zoom_oauth_credentials["client_id"],
            zoom_client_secret=zoom_oauth_credentials["client_secret"],
            meeting_url=self.bot_in_db.meeting_url,
            add_video_frame_callback=self.gstreamer_pipeline.on_new_video_frame if self.gstreamer_pipeline else None,
            wants_any_video_frames_callback=self.gstreamer_pipeline.wants_any_video_frames if self.gstreamer_pipeline else lambda: False,
            add_mixed_audio_chunk_callback=self.add_mixed_audio_chunk_callback,
            add_per_participant_video_frame_callback=self.add_per_participant_video_frame_callback if self.pipeline_configuration.websocket_stream_per_participant_video else None,
            upsert_chat_message_callback=self.on_new_chat_message,
            add_participant_event_callback=self.on_new_participant_event,
            automatic_leave_configuration=self.automatic_leave_configuration,
            per_participant_realtime_video_configuration=self.per_participant_realtime_video_configuration,
            video_frame_size=self.bot_in_db.recording_dimensions(),
            zoom_tokens=zoom_tokens,
            zoom_meeting_settings=self.bot_in_db.zoom_meeting_settings(),
            record_chat_messages_when_paused=self.bot_in_db.record_chat_messages_when_paused(),
            record_participant_speech_start_stop_events=self.bot_in_db.record_participant_speech_start_stop_events(),
        )

    def get_zoom_rtms_adapter(self):
        from bots.zoom_rtms_adapter import ZoomRTMSAdapter

        zoom_oauth_credentials, zoom_tokens = self.get_zoom_oauth_credentials_and_tokens()

        return ZoomRTMSAdapter(
            use_mixed_audio=self.pipeline_configuration.record_audio or self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.websocket_stream_audio,
            use_video=self.pipeline_configuration.record_video or self.pipeline_configuration.rtmp_stream_video,
            send_message_callback=self.on_message_from_adapter,
            add_audio_chunk_callback=self.get_per_participant_audio_chunk_callback(),
            upsert_caption_callback=self.closed_caption_manager.upsert_caption if self.save_utterances_for_closed_captions() else None,
            zoom_client_id=zoom_oauth_credentials["client_id"],
            zoom_client_secret=zoom_oauth_credentials["client_secret"],
            zoom_rtms=self.bot_in_db.zoom_rtms(),
            add_video_frame_callback=self.gstreamer_pipeline.on_new_video_frame if self.gstreamer_pipeline else None,
            wants_any_video_frames_callback=self.gstreamer_pipeline.wants_any_video_frames if self.gstreamer_pipeline else lambda: False,
            add_mixed_audio_chunk_callback=self.add_mixed_audio_chunk_callback,
            upsert_chat_message_callback=self.on_new_chat_message,
            add_participant_event_callback=self.on_new_participant_event,
            video_frame_size=self.bot_in_db.recording_dimensions(),
        )

    def add_per_participant_video_frame_callback(self, frame: bytes, participant_uuid: str, source: str):
        if not self.websocket_client_manager:
            return

        payload = per_participant_video_websocket_payload(
            frame=frame,
            bot_object_id=self.bot_in_db.object_id,
            participant_uuid=participant_uuid,
            source=source,
        )

        self.websocket_client_manager.send_per_participant_video(payload)

    def add_mixed_audio_chunk_callback(self, chunk: bytes):
        if self.gstreamer_pipeline:
            self.gstreamer_pipeline.on_mixed_audio_raw_data_received_callback(chunk)

        if not self.websocket_client_manager:
            return

        payload = mixed_audio_websocket_payload(
            chunk=chunk,
            input_sample_rate=self.mixed_audio_sample_rate(),
            output_sample_rate=self.bot_in_db.websocket_audio_sample_rate(),
            bot_object_id=self.bot_in_db.object_id,
        )

        self.websocket_client_manager.send_mixed_audio(payload)

    def is_using_rtms(self):
        return self.bot_in_db.zoom_rtms_stream_id is not None

    def get_meeting_type(self):
        if self.is_using_rtms():
            return MeetingTypes.ZOOM

        meeting_type = meeting_type_from_url(self.bot_in_db.meeting_url)
        if meeting_type is None:
            raise Exception(f"Could not determine meeting type for meeting url {self.bot_in_db.meeting_url}")
        return meeting_type

    def get_per_participant_audio_utterance_delay_ms(self):
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.TEAMS:
            return self.adapter.get_per_participant_audio_utterance_delay_ms()
        elif meeting_type == MeetingTypes.WEBEX:
            return self.adapter.get_per_participant_audio_utterance_delay_ms()
        return 0

    def get_per_participant_audio_sample_rate(self):
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.ZOOM:
            if self.is_using_rtms():
                return 16000
            elif self.bot_in_db.use_zoom_web_adapter():
                return 48000
            else:
                return 32000
        elif meeting_type == MeetingTypes.GOOGLE_MEET:
            return 48000
        elif meeting_type == MeetingTypes.TEAMS:
            return 48000
        elif meeting_type == MeetingTypes.WEBEX:
            return 48000

    def mixed_audio_sample_rate(self):
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.ZOOM:
            if self.is_using_rtms():
                return 16000
            elif self.bot_in_db.use_zoom_web_adapter():
                return 48000
            else:
                return 32000
        elif meeting_type == MeetingTypes.GOOGLE_MEET:
            return 48000
        elif meeting_type == MeetingTypes.TEAMS:
            return 48000
        elif meeting_type == MeetingTypes.WEBEX:
            return 48000

    def get_audio_format(self):
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.ZOOM:
            if self.is_using_rtms():
                return RTMSGstreamerPipeline.AUDIO_FORMAT_PCM_16KHZ
            elif self.bot_in_db.use_zoom_web_adapter():
                return GstreamerPipeline.AUDIO_FORMAT_FLOAT
            else:
                return GstreamerPipeline.AUDIO_FORMAT_PCM
        elif meeting_type == MeetingTypes.GOOGLE_MEET:
            return GstreamerPipeline.AUDIO_FORMAT_FLOAT
        elif meeting_type == MeetingTypes.TEAMS:
            return GstreamerPipeline.AUDIO_FORMAT_FLOAT
        elif meeting_type == MeetingTypes.WEBEX:
            return GstreamerPipeline.AUDIO_FORMAT_FLOAT

    def get_sleep_time_between_audio_output_chunks_seconds(self):
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.ZOOM:
            return 0.9
        return 0.1

    def get_room_sync_client(self):
        if not self.bot_in_db.should_use_room_sync():
            return None

        from bots.bot_controller.livekit_room_sync_client import LivekitRoomSyncClient

        # LiveKit is the only supported room sync provider for now

        livekit_credentials_record = Credentials.objects.filter(project=self.bot_in_db.project, credential_type=Credentials.CredentialTypes.LIVEKIT).first()
        if livekit_credentials_record is None:
            logger.error("Room sync is enabled but no LiveKit credentials are configured for this project")
            return None

        livekit_credentials = livekit_credentials_record.get_credentials()
        if not livekit_credentials or not livekit_credentials.get("url") or not livekit_credentials.get("api_key") or not livekit_credentials.get("api_secret"):
            logger.error("Room sync is enabled but the configured LiveKit credentials are missing a url, api_key or api_secret")
            return None

        return LivekitRoomSyncClient(
            room=self.bot_in_db.room_sync_livekit_room_name(),
            source_participant=self.bot_in_db.room_sync_livekit_source_participant(),
            credentials=livekit_credentials,
            sample_rate=self.get_per_participant_audio_sample_rate(),
            sync_to_room=self.bot_in_db.room_sync_sync_to_room(),
        )

    def get_room_sync_source_participant_configuration(self):
        if not self.room_sync_client:
            return None

        return self.room_sync_client.build_source_participant_configuration()

    def cleanup_room_sync_client(self):
        if not self.room_sync_client:
            return

        logger.info("Telling room sync client to shutdown...")
        self.room_sync_client.cleanup()

    def create_media_capture_health_monitor(self):
        checks = []
        # Per-participant audio is only collected when it's used for transcription, websocket streaming or room sync. Otherwise there is never any audio, so this check would always fire.
        if self.get_per_participant_audio_chunk_sinks():
            checks.append(CaptionsWithoutPerParticipantAudioCheck())

        logger.info(f"Creating media capture health monitor with checks: {[type(check).__name__ for check in checks]}")
        return MediaCaptureHealthMonitor(checks=checks, on_issue_detected=self.on_media_capture_issue_detected)

    def on_media_capture_health_signal(self, signal):
        GLib.idle_add(lambda: self.media_capture_health_monitor.record_signal(signal))

    def on_media_capture_issue_detected(self, issue: MediaCaptureIssue):
        logger.error(f"Media capture issue detected: {issue.message}")
        log_entry_type = {
            MediaCaptureIssueType.CAPTIONS_WITHOUT_PER_PARTICIPANT_AUDIO: BotLogEntryTypes.PER_PARTICIPANT_AUDIO_CAPTURE_FAILURE,
        }[issue.issue_type]
        BotLogManager.create_bot_log_entry(bot=self.bot_in_db, level=BotLogEntryLevels.ERROR, entry_type=log_entry_type, message=issue.message)

    def get_bot_adapter(self):
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.ZOOM:
            if self.is_using_rtms():
                return self.get_zoom_rtms_adapter()
            elif self.bot_in_db.use_zoom_web_adapter():
                return self.get_zoom_web_bot_adapter()
            else:
                return self.get_zoom_bot_adapter()
        elif meeting_type == MeetingTypes.GOOGLE_MEET:
            return self.get_google_meet_bot_adapter()
        elif meeting_type == MeetingTypes.TEAMS:
            return self.get_teams_bot_adapter()
        elif meeting_type == MeetingTypes.WEBEX:
            return self.get_webex_bot_adapter()

    def get_first_buffer_timestamp_ms(self):
        if self.screen_and_audio_recorder:
            return self.adapter.get_first_buffer_timestamp_ms()

        if self.gstreamer_pipeline:
            if self.gstreamer_pipeline.start_time_ns is None:
                return None
            return int(self.gstreamer_pipeline.start_time_ns / 1_000_000) + self.adapter.get_first_buffer_timestamp_ms_offset()

    def recording_file_saved(self, s3_storage_key):
        recording = Recording.objects.get(bot=self.bot_in_db, is_default_recording=True)
        recording.file = s3_storage_key
        recording.first_buffer_timestamp_ms = self.get_first_buffer_timestamp_ms()
        recording.save()

    def get_recording_transcription_provider(self):
        recording = Recording.objects.get(bot=self.bot_in_db, is_default_recording=True)
        return recording.transcription_provider

    def generate_audio_blob_remote_filename(self, audio_chunk: AudioChunk, recording: Recording):
        return f"audio-blobs/{self.bot_in_db.object_id}-{recording.object_id}/audio-chunk-{audio_chunk.id}.pcm"

    def get_recording_filename(self):
        recording = Recording.objects.get(bot=self.bot_in_db, is_default_recording=True)
        return f"{self.bot_in_db.object_id}-{recording.object_id}.{self.bot_in_db.recording_format()}"

    def on_rtmp_connection_failed(self):
        logger.info("RTMP connection failed")
        BotEventManager.create_event(
            bot=self.bot_in_db,
            event_type=BotEventTypes.FATAL_ERROR,
            event_sub_type=BotEventSubTypes.FATAL_ERROR_RTMP_CONNECTION_FAILED,
            event_metadata={"rtmp_destination_url": self.bot_in_db.rtmp_destination_url()},
        )
        self.cleanup()

    def on_new_sample_from_gstreamer_pipeline(self, data):
        # For now, we'll assume that if rtmp streaming is enabled, we don't need to upload to s3
        if self.rtmp_client:
            write_succeeded = self.rtmp_client.write_data(data)
            if not write_succeeded:
                GLib.idle_add(lambda: self.on_rtmp_connection_failed())
        else:
            raise Exception("No rtmp client found")

    def upload_recording_to_external_media_storage_if_enabled(self):
        if not self.bot_in_db.external_media_storage_bucket_name():
            return

        external_media_storage_credentials_record = self.bot_in_db.project.credentials.filter(credential_type=Credentials.CredentialTypes.EXTERNAL_MEDIA_STORAGE).first()
        if not external_media_storage_credentials_record:
            logger.error(f"No external media storage credentials found for bot {self.bot_in_db.id}")
            return

        external_media_storage_credentials = external_media_storage_credentials_record.get_credentials()
        if not external_media_storage_credentials:
            logger.error(f"External media storage credentials data not found for bot {self.bot_in_db.id}")
            return

        try:
            logger.info(f"Uploading recording to external media storage bucket {self.bot_in_db.external_media_storage_bucket_name()}")
            file_uploader = S3FileUploader(
                bucket=self.bot_in_db.external_media_storage_bucket_name(),
                filename=self.bot_in_db.external_media_storage_recording_file_name() or self.get_recording_filename(),
                endpoint_url=external_media_storage_credentials.get("endpoint_url") or None,
                region_name=external_media_storage_credentials.get("region_name"),
                access_key_id=external_media_storage_credentials.get("access_key_id"),
                access_key_secret=external_media_storage_credentials.get("access_key_secret"),
                ignore_configured_endpoint_urls=True,
            )
            file_uploader.upload_file(self.get_recording_file_location())
            file_uploader.wait_for_upload()
            logger.info(f"File uploader finished uploading file to external media storage bucket {self.bot_in_db.external_media_storage_bucket_name()}")
        except Exception as e:
            logger.exception(f"Error uploading recording to external media storage bucket {self.bot_in_db.external_media_storage_bucket_name()}: {e}")

    def get_file_uploader(self):
        if settings.STORAGE_PROTOCOL == "azure":
            return AzureFileUploader(
                container=settings.AZURE_RECORDING_STORAGE_CONTAINER_NAME,
                filename=self.get_recording_filename(),
                connection_string=settings.RECORDING_STORAGE_BACKEND.get("OPTIONS").get("connection_string"),
                account_key=settings.RECORDING_STORAGE_BACKEND.get("OPTIONS").get("account_key"),
                account_name=settings.RECORDING_STORAGE_BACKEND.get("OPTIONS").get("account_name"),
            )

        return S3FileUploader(
            bucket=settings.AWS_RECORDING_STORAGE_BUCKET_NAME,
            filename=self.get_recording_filename(),
            endpoint_url=settings.RECORDING_STORAGE_BACKEND.get("OPTIONS").get("endpoint_url"),
        )

    def cleanup(self):
        if self.cleanup_called:
            logger.info("Cleanup already called, exiting")
            return
        self.cleanup_called = True

        normal_quitting_process_worked = False
        import threading

        def terminate_worker():
            import time

            time.sleep(600)
            if normal_quitting_process_worked:
                logger.info("Normal quitting process worked, not force terminating worker")
                return
            logger.info("Terminating worker with hard timeout...")
            os.kill(os.getpid(), signal.SIGKILL)  # Force terminate the worker process

        termination_thread = threading.Thread(target=terminate_worker, daemon=True)
        termination_thread.start()

        if self.gstreamer_pipeline:
            logger.info("Telling gstreamer pipeline to cleanup...")
            self.gstreamer_pipeline.cleanup()

        if self.rtmp_client:
            logger.info("Telling rtmp client to cleanup...")
            self.rtmp_client.stop()

        self.cleanup_room_sync_client()

        if self.adapter:
            logger.info("Telling adapter to leave meeting...")
            self.adapter.leave()
            logger.info("Telling adapter to cleanup...")
            self.adapter.cleanup()

        if self.main_loop and self.main_loop.is_running():
            self.main_loop.quit()

        if self.screen_and_audio_recorder:
            logger.info("Telling media recorder receiver to cleanup...")
            self.screen_and_audio_recorder.cleanup()

        if self.realtime_audio_output_manager:
            logger.info("Telling realtime audio output manager to cleanup...")
            self.realtime_audio_output_manager.cleanup()

        if self.webpage_streamer_manager:
            logger.info("Telling webpage streamer manager to cleanup...")
            self.webpage_streamer_manager.cleanup()

        if self.websocket_client_manager:
            logger.info("Telling websocket client manager to cleanup...")
            self.websocket_client_manager.cleanup()

        if self.get_recording_file_location():
            self.upload_recording_to_external_media_storage_if_enabled()

            logger.info("Telling file uploader to upload recording file...")
            file_uploader = self.get_file_uploader()
            file_uploader.upload_file(self.get_recording_file_location())
            file_uploader.wait_for_upload()
            logger.info("File uploader finished uploading file")
            file_uploader.delete_file(self.get_recording_file_location())
            logger.info("File uploader deleted file from local filesystem")
            self.recording_file_saved(file_uploader.filename)

        if self.bot_in_db.create_debug_recording():
            self.save_debug_recording()

        if self.audio_chunk_uploader:
            self.audio_chunk_uploader.shutdown()

        self.save_bot_pod_logs()

        if self.bot_in_db.state == BotStates.POST_PROCESSING:
            self.wait_until_all_utterances_are_terminated()
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.POST_PROCESSING_COMPLETED)

        normal_quitting_process_worked = True

    # We're going to wait until all utterances are transcribed or have failed. If there are still
    # in progress utterances, after 5 minutes, then we'll consider them failed and mark them as timed out.
    def wait_until_all_utterances_are_terminated(self):
        default_recording = self.bot_in_db.recordings.get(is_default_recording=True)

        start_time = time.time()
        wait_time_seconds = self.UTTERANCE_TERMINATION_WAIT_TIME_SECONDS
        while time.time() - start_time < wait_time_seconds:
            in_progress_utterances = default_recording.utterances.filter(transcription__isnull=True, failure_data__isnull=True)
            # If no more in progress utterances, then we're done
            if not in_progress_utterances.exists():
                logger.info(f"All utterances are terminated for bot {self.bot_in_db.id}")
                return

            logger.info(f"Waiting for {len(in_progress_utterances)} utterances to terminate. It has been {time.time() - start_time} seconds. We will wait {wait_time_seconds} seconds.")
            time.sleep(5)

        logger.info(f"Timed out in post-processing waiting for utterances to terminate for bot {self.bot_in_db.id}. Transcription will be marked as failed because recording terminated.")

    def __init__(self, bot_id):
        self.bot_in_db = Bot.objects.get(id=bot_id)
        self.bot_launcher = launcher_for_this_bot()
        self.cleanup_called = False
        self.run_called = False

        self.redis_client = None
        self.pubsub = None
        self.pubsub_channel = f"bot_{self.bot_in_db.id}"

        self.last_handled_per_participant_video_snapshot_request_id = None

        self.automatic_leave_configuration = AutomaticLeaveConfiguration(**self.bot_in_db.automatic_leave_settings())

        self.per_participant_realtime_video_configuration = PerParticipantRealtimeVideoConfiguration(
            webcam_configuration=PerParticipantRealtimeVideoSourceConfiguration(resolution=self.bot_in_db.websocket_per_participant_video_webcam_resolution()),
            screenshare_configuration=PerParticipantRealtimeVideoSourceConfiguration(resolution=self.bot_in_db.websocket_per_participant_video_screenshare_resolution()),
        )

        self.pipeline_configuration = self.get_pipeline_configuration()

        self.main_thread_executor = MainThreadExecutor()

        self.media_capture_health_monitor = None

    def get_pipeline_configuration(self):
        if self.bot_in_db.rtmp_destination_url():
            return PipelineConfiguration.rtmp_streaming_bot()

        optional_add_ons_kwargs = dict(
            websocket_stream_audio=bool(self.bot_in_db.websocket_audio_url()),
            websocket_stream_per_participant_audio=bool(self.bot_in_db.websocket_per_participant_audio_url()),
            websocket_stream_per_participant_video=bool(self.bot_in_db.websocket_per_participant_video_url()),
            room_sync_stream_per_participant_audio=self.bot_in_db.should_use_room_sync() and self.bot_in_db.room_sync_sync_to_room(),
        )

        if self.bot_in_db.recording_type() == RecordingTypes.AUDIO_ONLY:
            return PipelineConfiguration.audio_recorder_bot(**optional_add_ons_kwargs)

        if self.bot_in_db.recording_type() == RecordingTypes.NO_RECORDING:
            return PipelineConfiguration.pure_transcription_bot(**optional_add_ons_kwargs)

        return PipelineConfiguration.recorder_bot(**optional_add_ons_kwargs)

    def get_gstreamer_sink_type(self):
        if self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.rtmp_stream_video:
            return GstreamerPipeline.SINK_TYPE_APPSINK
        else:
            return GstreamerPipeline.SINK_TYPE_FILE

    def get_gstreamer_output_format(self):
        if self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.rtmp_stream_video:
            return GstreamerPipeline.OUTPUT_FORMAT_FLV

        if self.bot_in_db.recording_format() == RecordingFormats.WEBM:
            return GstreamerPipeline.OUTPUT_FORMAT_WEBM
        elif self.bot_in_db.recording_format() == RecordingFormats.MP3:
            return GstreamerPipeline.OUTPUT_FORMAT_MP3
        else:
            return GstreamerPipeline.OUTPUT_FORMAT_MP4

    def get_recording_file_location(self):
        if self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.rtmp_stream_video:
            return None
        elif not self.pipeline_configuration.record_audio and not self.pipeline_configuration.record_video:
            return None
        else:
            return os.path.join(self.get_recording_storage_directory(), self.get_recording_filename())

    def get_recording_storage_directory(self):
        if self.bot_in_db.reserve_additional_storage():
            return "/bot-persistent-storage"
        else:
            return "/tmp"

    def should_create_gstreamer_pipeline(self):
        # if we're not recording audio or video and not doing rtmp streaming, then we don't need to create a gstreamer pipeline
        if not self.pipeline_configuration.record_audio and not self.pipeline_configuration.record_video and not self.pipeline_configuration.rtmp_stream_audio and not self.pipeline_configuration.rtmp_stream_video:
            return False

        # For google meet / teams, we're doing a media recorder based recording technique that does the video processing in the browser
        # so we don't need to create a gstreamer pipeline here
        meeting_type = self.get_meeting_type()
        if meeting_type == MeetingTypes.ZOOM:
            if self.is_using_rtms():
                return True
            elif self.bot_in_db.use_zoom_web_adapter():
                return False
            else:
                return True
        elif meeting_type == MeetingTypes.GOOGLE_MEET:
            return False
        elif meeting_type == MeetingTypes.TEAMS:
            return False
        elif meeting_type == MeetingTypes.WEBEX:
            return False

    def should_create_websocket_client_manager(self):
        return self.pipeline_configuration.websocket_stream_audio or self.pipeline_configuration.websocket_stream_per_participant_audio or self.pipeline_configuration.websocket_stream_per_participant_video

    def should_create_screen_and_audio_recorder(self):
        # if we're not recording audio or video and not doing rtmp streaming, then we don't need to create a screen and audio recorder
        if not self.pipeline_configuration.record_audio and not self.pipeline_configuration.record_video and not self.pipeline_configuration.rtmp_stream_audio and not self.pipeline_configuration.rtmp_stream_video:
            return False

        return not self.should_create_gstreamer_pipeline()

    def connect_to_redis(self):
        # Close both pubsub and client if they exist
        if self.pubsub:
            self.pubsub.close()
        if self.redis_client:
            self.redis_client.close()

        self.redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
        self.pubsub = self.redis_client.pubsub()
        self.pubsub.subscribe(self.pubsub_channel)
        logger.info(f"Redis connection established for bot {self.bot_in_db.id}")

    # Sarvam has this 30 second limit on audio clips, so we need to change the max utterance duration to 30 seconds
    # and make the silence duration lower so it generates a bunch of small clips
    def non_streaming_audio_utterance_size_limit(self):
        if self.get_recording_transcription_provider() == TranscriptionProviders.SARVAM:
            return 1920000  # 30 seconds of audio at 32kHz
        else:
            return 19200000  # 19.2 MB / 2 bytes per sample / 32,000 samples per second = 300 seconds of continuous audio

    def non_streaming_audio_silence_duration_limit(self):
        if self.get_recording_transcription_provider() == TranscriptionProviders.SARVAM:
            return 1  # seconds
        else:
            return 3  # seconds

    def run(self):
        if self.run_called:
            raise Exception("Run already called, exiting")
        self.run_called = True

        self.connect_to_redis()

        # Initialize core objects
        # Only used for adapters that can provide per-participant audio

        self.per_participant_non_streaming_audio_input_manager = PerParticipantNonStreamingAudioInputManager(
            save_audio_chunk_callback=self.process_individual_audio_chunk,
            get_participant_callback=self.get_participant,
            sample_rate=self.get_per_participant_audio_sample_rate(),
            utterance_size_limit=self.non_streaming_audio_utterance_size_limit(),
            silence_duration_limit=self.non_streaming_audio_silence_duration_limit(),
            should_print_diagnostic_info=self.should_capture_audio_chunks(),
        )

        self.per_participant_streaming_audio_input_manager = PerParticipantStreamingAudioInputManager(
            get_participant_callback=self.get_participant,
            sample_rate=self.get_per_participant_audio_sample_rate(),
            transcription_provider=self.get_recording_transcription_provider(),
            bot=self.bot_in_db,
        )

        # Only used for adapters that can provide closed captions
        if self.bot_in_db.transcription_settings.meeting_closed_captions_merge_consecutive_captions():
            self.closed_caption_manager = GroupedClosedCaptionManager(
                save_utterance_callback=self.save_closed_caption_utterance,
                get_participant_callback=self.get_participant,
            )
        else:
            self.closed_caption_manager = ClosedCaptionManager(
                save_utterance_callback=self.save_closed_caption_utterance,
                get_participant_callback=self.get_participant,
            )

        self.rtmp_client = None
        if self.pipeline_configuration.rtmp_stream_audio or self.pipeline_configuration.rtmp_stream_video:
            self.rtmp_client = RTMPClient(rtmp_url=self.bot_in_db.rtmp_destination_url())
            self.rtmp_client.start()

        self.gstreamer_pipeline = None
        if self.should_create_gstreamer_pipeline():
            gstreamer_pipeline_class = RTMSGstreamerPipeline if self.is_using_rtms() else GstreamerPipeline
            self.gstreamer_pipeline = gstreamer_pipeline_class(
                on_new_sample_callback=self.on_new_sample_from_gstreamer_pipeline,
                video_frame_size=self.bot_in_db.recording_dimensions(),
                audio_format=self.get_audio_format(),
                output_format=self.get_gstreamer_output_format(),
                sink_type=self.get_gstreamer_sink_type(),
                file_location=self.get_recording_file_location(),
            )
            self.gstreamer_pipeline.setup()

        self.screen_and_audio_recorder = None
        if self.should_create_screen_and_audio_recorder():
            self.screen_and_audio_recorder = ScreenAndAudioRecorder(
                file_location=self.get_recording_file_location(),
                recording_dimensions=self.bot_in_db.recording_dimensions(),
                audio_only=not (self.pipeline_configuration.record_video or self.pipeline_configuration.rtmp_stream_video),
            )

        self.websocket_client_manager = None
        if self.should_create_websocket_client_manager():
            self.websocket_client_manager = BotWebsocketClientManager(
                mixed_audio_url=self.bot_in_db.websocket_audio_url(),
                per_participant_audio_url=self.bot_in_db.websocket_per_participant_audio_url(),
                per_participant_video_url=self.bot_in_db.websocket_per_participant_video_url(),
                on_message_callback=self.on_message_from_websocket_audio,
            )

        self.room_sync_client = self.get_room_sync_client()

        self.media_capture_health_monitor = self.create_media_capture_health_monitor()

        self.adapter = self.get_bot_adapter()

        self.audio_output_manager = AudioOutputManager(
            currently_playing_audio_media_request_finished_callback=self.currently_playing_audio_media_request_finished,
            play_raw_audio_callback=self.adapter.send_raw_audio,
            sleep_time_between_chunks_seconds=self.get_sleep_time_between_audio_output_chunks_seconds(),
        )

        self.realtime_audio_output_manager = RealtimeAudioOutputManager(
            play_raw_audio_callback=self.adapter.send_raw_audio,
            sleep_time_between_chunks_seconds=self.get_sleep_time_between_audio_output_chunks_seconds(),
            output_sample_rate=self.mixed_audio_sample_rate(),
        )

        self.video_output_manager = VideoOutputManager(
            currently_playing_video_media_request_finished_callback=self.currently_playing_video_media_request_finished,
            check_if_currently_playing_video_media_request_is_still_playing_callback=self.adapter.is_sent_video_still_playing,
            play_video_callback=self.adapter.send_video,
        )

        self.webpage_streamer_manager = None
        if self.bot_in_db.should_launch_webpage_streamer():
            self.webpage_streamer_manager = WebpageStreamerManager(
                is_bot_ready_for_webpage_streamer_callback=self.adapter.is_bot_ready_for_webpage_streamer,
                get_peer_connection_offer_callback=self.adapter.webpage_streamer_get_peer_connection_offer,
                start_peer_connection_callback=self.adapter.webpage_streamer_start_peer_connection,
                play_bot_output_media_stream_callback=self.adapter.webpage_streamer_play_bot_output_media_stream,
                stop_bot_output_media_stream_callback=self.adapter.webpage_streamer_stop_bot_output_media_stream,
                on_message_that_webpage_streamer_connection_can_start_callback=self.on_message_that_webpage_streamer_connection_can_start,
                webpage_streamer_service_hostname=self.bot_launcher.webpage_streamer_hostname(self.bot_in_db),
            )
            self.webpage_streamer_manager.init()

        self.bot_resource_snapshot_taker = BotResourceSnapshotTaker(self.bot_in_db)

        self.audio_chunk_uploader = None
        if settings.USE_REMOTE_STORAGE_FOR_AUDIO_CHUNKS:
            self.audio_chunk_uploader = AudioChunkUploader(
                on_success=self.on_audio_chunk_upload_success,
                on_error=self.on_audio_chunk_upload_error,
            )

        # Create GLib main loop
        self.main_loop = GLib.MainLoop()

        def repeatedly_try_to_reconnect_to_redis():
            reconnect_delay_seconds = 1
            num_attempts = 0
            while True:
                try:
                    self.connect_to_redis()
                    break
                except Exception as e:
                    logger.warning(f"Error reconnecting to Redis: {e} Attempt {num_attempts} / 30.")
                    time.sleep(reconnect_delay_seconds)
                    num_attempts += 1
                    if num_attempts > 30:
                        raise Exception("Failed to reconnect to Redis after 30 attempts")

        def redis_listener():
            while True:
                try:
                    message = self.pubsub.get_message(timeout=1.0)
                    if message:
                        # Schedule Redis message handling in the main GLib loop
                        GLib.idle_add(self.handle_redis_message, message)
                except Exception as e:
                    # If this is a certain type of exception, we can attempt to reconnect
                    if isinstance(e, redis.exceptions.ConnectionError) and "Connection closed by server." in str(e):
                        logger.info("Redis connection closed by server. Attempting to reconnect...")
                        repeatedly_try_to_reconnect_to_redis()

                    else:
                        # log the type of exception
                        logger.warning(f"Error in Redis listener: {type(e)} {e}")
                        break

        redis_thread = threading.Thread(target=redis_listener, daemon=True)
        redis_thread.start()

        # Add timeout just for audio processing
        self.first_timeout_call = True
        self.db_connection_lost_at = None
        GLib.timeout_add(100, self.on_main_loop_timeout)

        # Add signal handlers so that when we get a SIGTERM or SIGINT, we can clean up the bot
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, self.handle_glib_shutdown)
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, self.handle_glib_shutdown)

        # Run the main loop
        try:
            self.main_loop.run()
        except Exception as e:
            logger.warning(f"Error in bot {self.bot_in_db.id}: {str(e)}")
            self.cleanup()
        finally:
            # Clean up Redis subscription
            self.pubsub.unsubscribe(self.pubsub_channel)
            self.pubsub.close()

    def take_action_based_on_bot_in_db(self):
        if self.bot_in_db.state == BotStates.JOINING:
            logger.info("take_action_based_on_bot_in_db - JOINING")
            BotEventManager.set_requested_bot_action_taken_at(self.bot_in_db)
            self.adapter.init()
        if self.bot_in_db.state == BotStates.LEAVING:
            logger.info("take_action_based_on_bot_in_db - LEAVING")
            BotEventManager.set_requested_bot_action_taken_at(self.bot_in_db)
            self.cleanup_room_sync_client()
            self.adapter.leave()
        if self.bot_in_db.state == BotStates.STAGED:
            logger.info(f"take_action_based_on_bot_in_db - STAGED. For now, this is a no-op. join_at = {self.bot_in_db.join_at.isoformat()}")

        # App session states
        if self.bot_in_db.state == BotStates.CONNECTING:
            logger.info("take_action_based_on_bot_in_db - CONNECTING")
            BotEventManager.set_requested_bot_action_taken_at(self.bot_in_db)
            self.adapter.init()
        if self.bot_in_db.state == BotStates.DISCONNECTING:
            logger.info("take_action_based_on_bot_in_db - DISCONNECTING")
            BotEventManager.set_requested_bot_action_taken_at(self.bot_in_db)
            self.adapter.disconnect()

    def join_if_staged_and_time_to_join(self):
        if self.bot_in_db.state != BotStates.STAGED:
            return
        if self.bot_in_db.join_at > timezone.now() + timedelta(seconds=self.adapter.get_staged_bot_join_delay_seconds()):
            return

        # Transition to JOINING
        logger.info(f"Joining bot {self.bot_in_db.id} ({self.bot_in_db.object_id}) because join_at is {self.bot_in_db.join_at.isoformat()} and current time is {timezone.now().isoformat()}")
        BotEventManager.create_event(
            bot=self.bot_in_db,
            event_type=BotEventTypes.JOIN_REQUESTED,
            event_metadata={"source": BotCreationSource.SCHEDULER},
        )
        self.take_action_based_on_bot_in_db()

    def get_participant(self, participant_id):
        return self.adapter.get_participant(participant_id)

    def currently_playing_audio_media_request_finished(self, audio_media_request):
        logger.info("currently_playing_audio_media_request_finished called")
        BotMediaRequestManager.set_media_request_finished(audio_media_request)
        self.take_action_based_on_audio_media_requests_in_db()

    def currently_playing_video_media_request_finished(self, video_media_request):
        logger.info("currently_playing_video_media_request_finished called")
        BotMediaRequestManager.set_media_request_finished(video_media_request)
        self.take_action_based_on_video_media_requests_in_db()

    def take_action_based_on_audio_media_requests_in_db(self):
        media_type = BotMediaRequestMediaTypes.AUDIO
        oldest_enqueued_media_request = self.bot_in_db.media_requests.filter(state=BotMediaRequestStates.ENQUEUED, media_type=media_type).order_by("created_at").first()
        if not oldest_enqueued_media_request:
            return
        currently_playing_media_request = self.bot_in_db.media_requests.filter(state=BotMediaRequestStates.PLAYING, media_type=media_type).first()
        if currently_playing_media_request:
            logger.info(f"Currently playing media request {currently_playing_media_request.id} so cannot play another media request")
            return

        try:
            BotMediaRequestManager.set_media_request_playing(oldest_enqueued_media_request)
            self.audio_output_manager.start_playing_audio_media_request(oldest_enqueued_media_request)
        except Exception as e:
            logger.warning(f"Error sending raw audio: {e}")
            BotMediaRequestManager.set_media_request_failed_to_play(oldest_enqueued_media_request)

    def take_action_based_on_image_media_requests_in_db(self):
        media_type = BotMediaRequestMediaTypes.IMAGE

        # Get all enqueued image media requests for this bot, ordered by creation time
        enqueued_requests = self.bot_in_db.media_requests.filter(state=BotMediaRequestStates.ENQUEUED, media_type=media_type).order_by("created_at")

        if not enqueued_requests.exists():
            return

        # Get the most recently created request
        most_recent_request = enqueued_requests.last()

        # Mark the most recent request as FINISHED
        try:
            BotMediaRequestManager.set_media_request_playing(most_recent_request)
            self.adapter.send_raw_image(most_recent_request.media_blob.blob)
            BotMediaRequestManager.set_media_request_finished(most_recent_request)
        except Exception as e:
            logger.warning(f"Error sending raw image: {e}")
            BotMediaRequestManager.set_media_request_failed_to_play(most_recent_request)

        # Mark all other enqueued requests as DROPPED
        for request in enqueued_requests.exclude(id=most_recent_request.id):
            BotMediaRequestManager.set_media_request_dropped(request)

    def take_action_based_on_video_media_requests_in_db(self):
        media_type = BotMediaRequestMediaTypes.VIDEO
        oldest_enqueued_media_request = self.bot_in_db.media_requests.filter(state=BotMediaRequestStates.ENQUEUED, media_type=media_type).order_by("created_at").first()
        if not oldest_enqueued_media_request:
            return
        currently_playing_media_request = self.bot_in_db.media_requests.filter(state=BotMediaRequestStates.PLAYING, media_type=media_type).first()
        if currently_playing_media_request:
            logger.info(f"Currently playing video media request {currently_playing_media_request.id} so cannot play another video media request")
            return

        try:
            BotMediaRequestManager.set_media_request_playing(oldest_enqueued_media_request)
            self.video_output_manager.start_playing_video_media_request(oldest_enqueued_media_request)
        except Exception as e:
            logger.warning(f"Error playing video media request: {e}")
            BotMediaRequestManager.set_media_request_failed_to_play(oldest_enqueued_media_request)

    def take_action_based_on_chat_message_requests_in_db(self):
        if not self.adapter.is_ready_to_send_chat_messages():
            logger.info("Bot adapter is not ready to send chat messages, so not sending chat message requests")
            return

        chat_message_requests = self.bot_in_db.chat_message_requests.filter(state=BotChatMessageRequestStates.ENQUEUED).order_by("created_at", "id")
        for chat_message_request in chat_message_requests:
            self.adapter.send_chat_message(
                text=chat_message_request.message,
                to_user_uuid=chat_message_request.to_user_uuid,
                thread_id=chat_message_request.thread_id,
            )
            BotChatMessageRequestManager.set_chat_message_request_sent(chat_message_request)

    def take_action_based_on_per_participant_video_snapshot_request(self):
        with PerParticipantVideoSnapshotStore() as snapshot_store:
            snapshot_request = snapshot_store.get_request(self.bot_in_db.id)
            # A repeated sync command for a request we've already started on shouldn't capture again
            if not snapshot_request or snapshot_request.id == self.last_handled_per_participant_video_snapshot_request_id:
                return
            self.last_handled_per_participant_video_snapshot_request_id = snapshot_request.id

            if not BotEventManager.is_state_that_can_capture_per_participant_video_snapshot(self.bot_in_db.state):
                snapshot_store.set_result(snapshot_request.id, error=f"Bot is in state {BotStates.state_to_api_code(self.bot_in_db.state)} and cannot capture per participant video frames")
                return

        logger.info(f"Capturing per participant video snapshot for request {snapshot_request.id}")
        self.adapter.capture_per_participant_video_snapshot(
            request_id=snapshot_request.id,
            per_participant_realtime_video_configuration=PerParticipantRealtimeVideoConfiguration(
                webcam_configuration=PerParticipantRealtimeVideoSourceConfiguration(resolution=snapshot_request.webcam_resolution),
                screenshare_configuration=PerParticipantRealtimeVideoSourceConfiguration(resolution=snapshot_request.screenshare_resolution),
            ),
        )

    def add_per_participant_video_snapshot_callback(self, request_id: str, frames: list, error: str | None):
        # Called from the adapter's websocket thread, which also carries the meeting audio and video,
        # so the Redis write happens on the main loop instead
        GLib.idle_add(lambda: self.save_per_participant_video_snapshot_result(request_id, frames, error))

    def save_per_participant_video_snapshot_result(self, request_id: str, frames: list, error: str | None):
        if error:
            logger.warning(f"Failed to capture per participant video snapshot for request {request_id}: {error}")
        else:
            logger.info(f"Captured per participant video snapshot for request {request_id} with {len(frames)} frames")

        # If the web server already stopped waiting, the result just expires unread.
        # If the write fails, the web server times out waiting for this snapshot; nothing else is affected.
        try:
            # The timeout bounds how long the main loop can be held up by this write
            with PerParticipantVideoSnapshotStore(socket_timeout_seconds=2) as snapshot_store:
                snapshot_store.set_result(request_id, frames=frames, error=error)
        except Exception as e:
            logger.warning(f"Failed to save per participant video snapshot result for request {request_id}: {e}")

    def take_action_based_on_chat_message_reaction_requests_in_db(self):
        if not self.adapter.is_ready_to_send_chat_messages():
            logger.info("Bot adapter is not ready to send chat messages, so not sending chat message reaction requests")
            return

        reaction_requests = self.bot_in_db.chat_message_reaction_requests.filter(state=BotChatMessageRequestStates.ENQUEUED).select_related("chat_message").order_by("created_at", "id")
        for reaction_request in reaction_requests:
            self.adapter.send_chat_message_reaction(
                message_uuid=reaction_request.chat_message.platform_message_uuid,
                emoji=reaction_request.emoji,
                fallback_emoji=reaction_request.fallback_emoji,
                action=reaction_request.action,
            )
            BotChatMessageReactionRequestManager.set_chat_message_reaction_request_sent(reaction_request)

    def take_action_based_on_voice_agent_settings_in_db(self):
        if self.bot_in_db.should_launch_webpage_streamer():
            self.webpage_streamer_manager.update(webcam_url=self.bot_in_db.voice_agent_webcam_url(), screenshare_url=self.bot_in_db.voice_agent_screenshare_url())
        else:
            logger.info("Bot should not launch webpage streamer, so not starting webpage streamer manager")

    def take_action_based_on_media_requests_in_db(self):
        self.take_action_based_on_audio_media_requests_in_db()
        self.take_action_based_on_image_media_requests_in_db()
        self.take_action_based_on_video_media_requests_in_db()

    def take_action_based_on_transcription_settings_in_db(self):
        # If it is not a teams bot, do nothing
        meeting_type = meeting_type_from_url(self.bot_in_db.meeting_url)
        if meeting_type != MeetingTypes.TEAMS and meeting_type != MeetingTypes.GOOGLE_MEET:
            logger.info(f"Bot {self.bot_in_db.object_id} is not a teams or google meet bot, so cannot update closed captions language")
            return

        # If it not using closed caption from platform, do nothing
        if self.get_recording_transcription_provider() != TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM:
            logger.info(f"Bot {self.bot_in_db.object_id} is not using closed caption from platform, so cannot update closed captions language")
            return

        # If it is a teams or google meet bot using closed caption from platform, we need to update the transcription settings
        if meeting_type == MeetingTypes.TEAMS:
            self.adapter.update_closed_captions_language(self.bot_in_db.transcription_settings.teams_closed_captions_language())
        if meeting_type == MeetingTypes.GOOGLE_MEET:
            self.adapter.update_closed_captions_language(self.bot_in_db.transcription_settings.google_meet_closed_captions_language())

    def handle_glib_shutdown(self):
        logger.info("handle_glib_shutdown called")

        if self.bot_was_restarted_instead_of_terminated():
            return False

        try:
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.FATAL_ERROR,
                event_sub_type=BotEventSubTypes.FATAL_ERROR_PROCESS_TERMINATED,
            )
        except Exception as e:
            logger.warning(f"Error creating FATAL_ERROR event: {e}")

        self.cleanup()
        return False

    def bot_was_restarted_instead_of_terminated(self):
        # Only relevant for bots whose launcher can relaunch them
        if not self.bot_launcher.supports_relaunch:
            return False

        if os.getenv("RESTART_PREJOIN_TERMINATED_BOTS", "false") != "true":
            return False

        # If the bot is still staged or joining (e.g. the pod was terminated early),
        # restart the pod to recover instead of failing.
        self.bot_in_db.refresh_from_db()
        if self.bot_in_db.state not in [BotStates.STAGED, BotStates.JOINING]:
            return False

        # If bot never got a heartbeat, terminate normally.
        if self.bot_in_db.last_heartbeat_timestamp is None:
            logger.info("Bot never got a heartbeat, so terminating normally instead of restarting the bot pod")
            return False

        # Don't bother restarting if the bot is too old.
        bot_start_time = self.bot_in_db.join_at or self.bot_in_db.created_at
        if bot_start_time < timezone.now() - timedelta(minutes=15):
            logger.info("Bot is still staged / joining but was created more than 15 minutes ago, so not restarting the bot pod")
            return False

        logger.info("Bot is still staged / joining, so restarting the bot pod instead of creating a fatal error event")
        from bots.tasks.restart_bot_pod_task import restart_bot_pod

        restart_bot_pod.apply_async(args=[self.bot_in_db.id], countdown=60)
        # Don't do the normal cleanup tasks because we'll be restarting the pod
        if self.main_loop and self.main_loop.is_running():
            logger.info("Quitting main loop")
            self.main_loop.quit()
        return True

    def handle_redis_message(self, message):
        if message and message["type"] == "message":
            data = json.loads(message["data"].decode("utf-8"))
            command = data.get("command")

            if command == "sync":
                logger.info(f"Syncing bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_bot_in_db()
            elif command == "sync_media_requests":
                logger.info(f"Syncing media requests for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_media_requests_in_db()
            elif command == "sync_voice_agent_settings":
                logger.info(f"Syncing voice agent settings for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_voice_agent_settings_in_db()
            elif command == "sync_transcription_settings":
                logger.info(f"Syncing transcription settings for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_transcription_settings_in_db()
            elif command == "sync_chat_message_requests":
                logger.info(f"Syncing chat message requests for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_chat_message_requests_in_db()
            elif command == "sync_per_participant_video_snapshot_requests":
                logger.info(f"Syncing per participant video snapshot requests for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_per_participant_video_snapshot_request()
            elif command == "sync_chat_message_reaction_requests":
                logger.info(f"Syncing chat message reaction requests for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_chat_message_reaction_requests_in_db()
            elif command == "pause_recording":
                logger.info(f"Pausing recording for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.pause_recording()
            elif command == "resume_recording":
                logger.info(f"Resuming recording for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.resume_recording()
            elif command == "admit_from_waiting_room":
                logger.info(f"Admitting from waiting room for bot {self.bot_in_db.object_id}")
                self.bot_in_db.refresh_from_db()
                self.admit_from_waiting_room()
            elif command == "change_gallery_view_page_next" or command == "change_gallery_view_page_previous":
                logger.info(f"Changing gallery view page for bot {self.bot_in_db.object_id}. Command: {command}")
                self.bot_in_db.refresh_from_db()
                self.change_gallery_view_page(next_page=(command == "change_gallery_view_page_next"))
            else:
                logger.info(f"Unknown command: {command}")

    def admit_from_waiting_room(self):
        if not BotEventManager.is_state_that_can_admit_from_waiting_room(self.bot_in_db.state):
            logger.info(f"Bot {self.bot_in_db.object_id} is in state {BotStates.state_to_api_code(self.bot_in_db.state)} and cannot admit from waiting room")
            return
        self.adapter.admit_from_waiting_room()

    def change_gallery_view_page(self, next_page: bool):
        if not BotEventManager.is_state_that_can_change_gallery_view_page(self.bot_in_db.state):
            logger.info(f"Bot {self.bot_in_db.object_id} is in state {BotStates.state_to_api_code(self.bot_in_db.state)} and cannot change gallery view pagination")
            return
        self.adapter.change_gallery_view_page(next_page)

    def pause_recording_for_pipeline_objects(self):
        pause_recording_success = self.screen_and_audio_recorder.pause_recording() if self.screen_and_audio_recorder else True
        if not pause_recording_success:
            return False
        if self.gstreamer_pipeline:
            self.gstreamer_pipeline.pause_recording()
        self.adapter.pause_recording()
        return True

    def pause_recording_for_pipeline_objects_raise_on_failure(self):
        pause_recording_for_pipeline_objects_success = self.pause_recording_for_pipeline_objects()
        if not pause_recording_for_pipeline_objects_success:
            raise Exception(f"Failed to pause recording for bot {self.bot_in_db.object_id}")

    def pause_recording(self):
        if not BotEventManager.is_state_that_can_pause_recording(self.bot_in_db.state):
            logger.info(f"Bot {self.bot_in_db.object_id} is in state {BotStates.state_to_api_code(self.bot_in_db.state)} and cannot pause recording")
            return
        pause_recording_for_pipeline_objects_success = self.pause_recording_for_pipeline_objects()
        if not pause_recording_for_pipeline_objects_success:
            logger.error(f"Failed to pause recording for bot {self.bot_in_db.object_id}")
            return
        BotEventManager.create_event(
            bot=self.bot_in_db,
            event_type=BotEventTypes.RECORDING_PAUSED,
        )

    def start_or_resume_recording_for_pipeline_objects(self):
        resume_recording_success = self.screen_and_audio_recorder.resume_recording() if self.screen_and_audio_recorder else True
        if not resume_recording_success:
            logger.error(f"Failed to resume recording for bot {self.bot_in_db.object_id}")
            return False
        if self.gstreamer_pipeline:
            self.gstreamer_pipeline.resume_recording()
        self.adapter.start_or_resume_recording()
        return True

    def start_or_resume_recording_for_pipeline_objects_raise_on_failure(self):
        start_or_resume_recording_for_pipeline_objects_success = self.start_or_resume_recording_for_pipeline_objects()
        if not start_or_resume_recording_for_pipeline_objects_success:
            raise Exception(f"Failed to resume recording for bot {self.bot_in_db.object_id}")

    def resume_recording(self):
        if not BotEventManager.is_state_that_can_resume_recording(self.bot_in_db.state):
            logger.info(f"Bot {self.bot_in_db.object_id} is in state {BotStates.state_to_api_code(self.bot_in_db.state)} and cannot resume recording")
            return
        start_or_resume_recording_for_pipeline_objects_success = self.start_or_resume_recording_for_pipeline_objects()
        if not start_or_resume_recording_for_pipeline_objects_success:
            logger.error(f"Failed to resume recording for bot {self.bot_in_db.object_id}")
            return
        BotEventManager.create_event(
            bot=self.bot_in_db,
            event_type=BotEventTypes.RECORDING_RESUMED,
        )

    def set_bot_heartbeat(self):
        if self.bot_in_db.last_heartbeat_timestamp is None or self.bot_in_db.last_heartbeat_timestamp <= int(timezone.now().timestamp()) - 60:
            self.bot_in_db.set_heartbeat()

    def on_main_loop_timeout(self):
        try:
            if self.first_timeout_call:
                logger.info("First timeout call - taking initial action")
                self.bot_in_db.refresh_from_db()
                self.take_action_based_on_bot_in_db()
                self.first_timeout_call = False

            # Set heartbeat
            self.set_bot_heartbeat()

            # Process audio chunks
            self.per_participant_non_streaming_audio_input_manager.process_chunks()

            # Degrade video recording if file size exceeds limit
            if self.screen_and_audio_recorder:
                self.screen_and_audio_recorder.degrade_recording_if_file_size_exceeded(
                    max_file_size_bytes=settings.BOT_RECORDING_VIDEO_DEGRADE_THRESHOLD_BYTES,
                )

            # Process completed audio chunk uploads
            if self.audio_chunk_uploader:
                self.audio_chunk_uploader.process_uploads()

            # Monitor transcription
            self.per_participant_streaming_audio_input_manager.monitor_transcription()

            # Process captions
            self.closed_caption_manager.process_captions()

            # Check that media is being captured
            self.media_capture_health_monitor.evaluate()

            # Check if auto-leave conditions are met
            self.adapter.check_auto_leave_conditions()

            # Process audio output
            self.audio_output_manager.monitor_currently_playing_audio_media_request()

            # Process video output
            self.video_output_manager.monitor_currently_playing_video_media_request()

            # For staged bots, check if its time to join
            self.join_if_staged_and_time_to_join()

            # Take a resource snapshot if needed
            self.bot_resource_snapshot_taker.save_snapshot_if_needed()

            self.db_connection_lost_at = None
            return True

        except (OperationalError, InterfaceError) as e:
            if self.should_retry_after_db_connection_error(e):
                return True
            logger.warning(f"Database unreachable for over {DB_CONNECTION_LOST_GRACE_SECONDS}s in timeout callback: {e}")
            self.handle_exception_in_timeout_callback(e)
            return False

        except Exception as e:
            logger.warning(f"Error in timeout callback: {e}")
            logger.info("Traceback:")
            logger.info(traceback.format_exc())
            self.handle_exception_in_timeout_callback(e)
            return False

    def should_retry_after_db_connection_error(self, e):
        # A dropped connection (a network blip between the bot node and Postgres) used to
        # end the recording on the spot. Close it so the next tick reconnects, and only give
        # up once the database has been unreachable for DB_CONNECTION_LOST_GRACE_SECONDS.
        now = time.time()
        if self.db_connection_lost_at is None:
            self.db_connection_lost_at = now
        try:
            connection.close()
        except Exception as close_error:
            logger.info(f"Error closing broken database connection: {close_error}")
        if now - self.db_connection_lost_at > DB_CONNECTION_LOST_GRACE_SECONDS:
            return False
        logger.warning(f"Database connection error in timeout callback, reconnecting on the next tick: {e}")
        return True

    def handle_exception_in_timeout_callback(self, e):
        try:
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.FATAL_ERROR,
                event_sub_type=BotEventSubTypes.FATAL_ERROR_ATTENDEE_INTERNAL_ERROR,
                event_metadata={"error": str(e)},
            )
        except Exception as e:
            logger.warning(f"Error in handle_exception_in_timeout_callback: {e}")
            logger.info("Traceback:")
            logger.info(traceback.format_exc())
        self.cleanup()

    def get_recording_in_progress(self):
        return RecordingManager.get_recording_in_progress(self.bot_in_db)

    def save_closed_caption_utterance(self, message):
        participant, _ = Participant.objects.get_or_create(
            bot=self.bot_in_db,
            uuid=message["participant_uuid"],
            defaults={
                "user_uuid": message["participant_user_uuid"],
                "full_name": message["participant_full_name"],
                "is_the_bot": message["participant_is_the_bot"],
                "is_host": message["participant_is_host"],
            },
        )

        # Create new utterance record
        recording_in_progress = self.get_recording_in_progress()
        if recording_in_progress is None:
            logger.warning(f"Warning: No recording in progress found so cannot save closed caption utterance. Message: {message}")
            return
        source_uuid = f"{recording_in_progress.object_id}-{message['source_uuid_suffix']}"
        utterance, _ = Utterance.objects.update_or_create(
            recording=recording_in_progress,
            source_uuid=source_uuid,
            defaults={
                "source": Utterance.Sources.CLOSED_CAPTION_FROM_PLATFORM,
                "participant": participant,
                "transcription": {"transcript": message["text"]},
                "timestamp_ms": message["timestamp_ms"],
                "duration_ms": message["duration_ms"],
                "sample_rate": None,
            },
        )

        # Create webhook event
        trigger_webhook(
            webhook_trigger_type=WebhookTriggerTypes.TRANSCRIPT_UPDATE,
            bot=self.bot_in_db,
            payload=utterance_webhook_payload(utterance),
        )

        RecordingManager.set_recording_transcription_in_progress(recording_in_progress)

    def process_individual_audio_chunk(self, message):
        logger.info("Received message that new individual audio chunk was detected")

        # Create participant record if it doesn't exist
        participant, _ = Participant.objects.get_or_create(
            bot=self.bot_in_db,
            uuid=message["participant_uuid"],
            defaults={
                "user_uuid": message["participant_user_uuid"],
                "full_name": message["participant_full_name"],
                "is_the_bot": message["participant_is_the_bot"],
                "is_host": message["participant_is_host"],
            },
        )

        recording_in_progress = self.get_recording_in_progress()
        if recording_in_progress is None:
            logger.warning("Warning: No recording in progress found so cannot save individual audio utterance.")
            return

        if settings.USE_REMOTE_STORAGE_FOR_AUDIO_CHUNKS:
            audio_chunk_storage_attributes = {
                "is_blob_stored_remotely": True,
            }
        else:
            audio_chunk_storage_attributes = {
                "is_blob_stored_remotely": False,
                "audio_blob": message["audio_data"],
            }

        audio_chunk = AudioChunk.objects.create(
            recording=recording_in_progress,
            audio_format=AudioChunk.AudioFormat.PCM,
            timestamp_ms=message["timestamp_ms"] - self.get_per_participant_audio_utterance_delay_ms(),
            duration_ms=len(message["audio_data"]) / ((message["sample_rate"] / 1000) * 2),
            sample_rate=message["sample_rate"],
            source=AudioChunk.Sources.PER_PARTICIPANT_AUDIO,
            participant=participant,
            **audio_chunk_storage_attributes,
        )

        # If audio chunks are being stored remotely, we need to upload them async. The utterance
        # will be created later when process_uploads is called from the main loop and calls on_audio_chunk_upload_success
        if settings.USE_REMOTE_STORAGE_FOR_AUDIO_CHUNKS:
            self.audio_chunk_uploader.upload(
                audio_chunk_id=audio_chunk.id,
                filename=self.generate_audio_blob_remote_filename(audio_chunk=audio_chunk, recording=recording_in_progress),
                data=message["audio_data"],
            )
            return

        # If audio chunks are being stored in the DB, we can take the follow up actions immediately
        self.create_utterance_from_audio_chunk(audio_chunk=audio_chunk, participant=participant, recording_in_progress=recording_in_progress)

    def create_utterance_from_audio_chunk(self, audio_chunk: AudioChunk, participant: Participant, recording_in_progress: Recording):
        from bots.tasks.process_utterance_task import process_utterance

        if not self.save_utterances_for_individual_audio_chunks():
            return

        # Create new utterance record
        utterance = Utterance.objects.create(
            source=Utterance.Sources.PER_PARTICIPANT_AUDIO,
            async_transcription=None,  # This utterance is created during the meeting, so it's not associated with an async transcription
            recording=recording_in_progress,
            participant=participant,
            audio_chunk=audio_chunk,
            timestamp_ms=audio_chunk.timestamp_ms,
            duration_ms=audio_chunk.duration_ms,
        )

        # Set the recording transcription in progress
        RecordingManager.set_recording_transcription_in_progress(recording_in_progress)

        # Process the utterance immediately
        process_utterance.delay(utterance.id)
        return

    def on_audio_chunk_upload_success(self, audio_chunk_id: int, stored_name: str):
        """
        Callback for when an audio chunk upload completes successfully.
        Called from the main thread via process_uploads.
        """
        audio_chunk = AudioChunk.objects.get(id=audio_chunk_id)
        audio_chunk.audio_blob_remote_file = stored_name
        audio_chunk.save()
        participant = audio_chunk.participant
        recording = audio_chunk.recording
        self.create_utterance_from_audio_chunk(audio_chunk, participant, recording)

    def on_audio_chunk_upload_error(self, audio_chunk_id: int, exception: Exception, data: bytes):
        """
        Callback for when an audio chunk upload fails.
        Called from the main thread via process_uploads.
        """

        if settings.FALLBACK_TO_DB_STORAGE_FOR_AUDIO_CHUNKS_IF_REMOTE_STORAGE_FAILS:
            self.on_audio_chunk_upload_error_with_fallback_to_db(audio_chunk_id, exception, data)
            return

        audio_chunk = AudioChunk.objects.get(id=audio_chunk_id)
        audio_chunk.blob_upload_failure_data = {
            "error": str(exception),
            "exception_type": exception.__class__.__name__,
        }
        audio_chunk.save()

    def on_audio_chunk_upload_error_with_fallback_to_db(self, audio_chunk_id: int, exception: Exception, data: bytes):
        """
        Callback for when an audio chunk upload fails and we want to fallback to DB storage.
        Saves the failure data, stores the audio in the database, and proceeds as normal.
        """
        logger.warning(f"Audio chunk {audio_chunk_id} upload failed, falling back to DB storage: {exception}")

        audio_chunk = AudioChunk.objects.get(id=audio_chunk_id)

        # Save the failure data
        audio_chunk.blob_upload_failure_data = {
            "error": str(exception),
            "exception_type": exception.__class__.__name__,
        }

        # Store the audio data in the database
        audio_chunk.audio_blob = data
        audio_chunk.is_blob_stored_remotely = False
        audio_chunk.save()

        # Proceed as if the upload succeeded - create the utterance
        participant = audio_chunk.participant
        recording = audio_chunk.recording
        self.create_utterance_from_audio_chunk(audio_chunk, participant, recording)

    def on_new_chat_message(self, chat_message):
        GLib.idle_add(lambda: self.upsert_chat_message(chat_message))

    def on_bot_media_device_state_changed_by_other_participant(self, event):
        GLib.idle_add(lambda: self.handle_bot_media_device_state_changed_by_other_participant(event))

    def handle_bot_media_device_state_changed_by_other_participant(self, event):
        if self.room_sync_client is None:
            return

        self.room_sync_client.handle_bot_media_device_state_changed_by_other_participant(event)

    def on_message_that_webpage_streamer_connection_can_start(self):
        GLib.idle_add(lambda: self.take_action_based_on_voice_agent_settings_in_db())

    def on_new_participant_event(self, event):
        GLib.idle_add(lambda: self.add_participant_event(event))

    def add_participant_event(self, event):
        logger.info(f"Adding participant event: {event}")

        participant = self.adapter.get_participant(event["participant_uuid"])

        if participant is None:
            logger.warning(f"Warning: No participant found for participant event: {event}")
            return

        # Mirror participant joins/leaves into the LiveKit room if room sync is enabled
        if self.room_sync_client is not None:
            self.room_sync_client.handle_participant_event(event, participant=participant)

        # Create participant record if it doesn't exist
        participant, _ = Participant.objects.get_or_create(
            bot=self.bot_in_db,
            uuid=participant["participant_uuid"],
            defaults={
                "user_uuid": participant["participant_user_uuid"],
                "full_name": participant["participant_full_name"],
                "is_the_bot": participant["participant_is_the_bot"],
                "is_host": participant["participant_is_host"],
            },
        )

        if event["event_type"] == ParticipantEventTypes.UPDATE:
            if "isHost" in event["event_data"]:
                participant.is_host = event["event_data"]["isHost"]["after"]
                participant.save()
                logger.info(f"Updated participant {participant.object_id} is host to {participant.is_host}")
            # Don't save this event type in the database for now.
            return

        participant_event = ParticipantEvent.objects.create(
            participant=participant,
            event_type=event["event_type"],
            event_data=event["event_data"],
            timestamp_ms=event["timestamp_ms"],
        )

        # Don't send webhook for the bot itself
        if participant.is_the_bot:
            return

        # Set the trigger type based on the event type
        if participant_event.event_type == ParticipantEventTypes.JOIN or participant_event.event_type == ParticipantEventTypes.LEAVE:
            webhook_trigger_type = WebhookTriggerTypes.PARTICIPANT_EVENTS_JOIN_LEAVE
        elif participant_event.event_type == ParticipantEventTypes.SPEECH_START or participant_event.event_type == ParticipantEventTypes.SPEECH_STOP:
            webhook_trigger_type = WebhookTriggerTypes.PARTICIPANT_EVENTS_SPEECH_START_STOP
        elif participant_event.event_type == ParticipantEventTypes.SCREENSHARE_START or participant_event.event_type == ParticipantEventTypes.SCREENSHARE_STOP:
            webhook_trigger_type = WebhookTriggerTypes.PARTICIPANT_EVENTS_SCREENSHARE_START_STOP
        else:
            logger.warning(f"Warning: Unknown participant event type: {participant_event.event_type}")
            return

        trigger_webhook(
            webhook_trigger_type=webhook_trigger_type,
            bot=self.bot_in_db,
            payload=participant_event_webhook_payload(participant_event),
        )

        return

    def upsert_chat_message(self, chat_message):
        logger.info(f"Upserting chat message: {chat_message}")

        participant = self.adapter.get_participant(chat_message["participant_uuid"])

        if participant is None:
            logger.warning(f"Warning: No participant found for chat message: {chat_message}")
            return

        # Mirror participant chat messages into the LiveKit room if room sync is enabled
        # Don't mirror messages sent by the bot itself
        if self.room_sync_client is not None and not participant["participant_is_the_bot"]:
            self.room_sync_client.handle_chat_message(chat_message)

        participant, _ = Participant.objects.get_or_create(
            bot=self.bot_in_db,
            uuid=participant["participant_uuid"],
            defaults={
                "user_uuid": participant["participant_user_uuid"],
                "full_name": participant["participant_full_name"],
                "is_the_bot": participant["participant_is_the_bot"],
                "is_host": participant["participant_is_host"],
            },
        )

        recording_in_progress = self.get_recording_in_progress()
        if recording_in_progress is None:
            logger.warning(f"Warning: No recording in progress found so cannot save chat message. Message: {chat_message}")
            return

        chat_message_in_db, _ = ChatMessage.objects.update_or_create(
            bot=self.bot_in_db,
            source_uuid=f"{recording_in_progress.object_id}-{chat_message['message_uuid']}",
            defaults={
                "timestamp": chat_message["timestamp"],
                "to": ChatMessageToOptions.ONLY_BOT if chat_message.get("to_bot") else ChatMessageToOptions.EVERYONE,
                "text": chat_message["text"],
                "participant": participant,
                "additional_data": chat_message.get("additional_data", {}),
            },
        )

        # Create webhook event
        trigger_webhook(
            webhook_trigger_type=WebhookTriggerTypes.CHAT_MESSAGES_UPDATE,
            bot=self.bot_in_db,
            payload=chat_message_webhook_payload(chat_message_in_db),
        )

        return

    def on_message_from_adapter(self, message):
        GLib.idle_add(lambda: self.take_action_based_on_message_from_adapter(message))

    def flush_utterances(self):
        try:
            self.flush_utterances_with_no_error_handling()
        except Exception:
            logger.exception("Error flushing utterances")

    def flush_utterances_with_no_error_handling(self):
        if self.per_participant_non_streaming_audio_input_manager:
            logger.info("Flushing utterances...")
            self.per_participant_non_streaming_audio_input_manager.flush_utterances()
        if self.closed_caption_manager:
            logger.info("Flushing captions...")
            self.closed_caption_manager.flush_captions()
        if self.audio_chunk_uploader:
            logger.info("Flushing audio chunk uploads...")
            self.audio_chunk_uploader.wait_for_uploads()

    def save_debug_recording(self):
        try:
            self.save_debug_recording_with_no_error_handling()
        except Exception:
            logger.exception("Error saving debug recording")

    def save_debug_recording_with_no_error_handling(self):
        # Only save if the file exists
        if not os.path.exists(BotAdapter.DEBUG_RECORDING_FILE_PATH):
            logger.info(f"Debug recording file at {BotAdapter.DEBUG_RECORDING_FILE_PATH} does not exist, not saving")
            return

        # Find the bot's last event
        last_bot_event = self.bot_in_db.last_bot_event()
        if last_bot_event:
            debug_screenshot = BotDebugScreenshot.objects.create(bot_event=last_bot_event)

            # Save the file directly from the file path
            with open(BotAdapter.DEBUG_RECORDING_FILE_PATH, "rb") as f:
                debug_screenshot.file.save(f"debug_screen_recording_{debug_screenshot.object_id}.mp4", f, save=True)
            logger.info(f"Saved debug recording with ID {debug_screenshot.object_id}")

    def save_bot_pod_logs(self):
        try:
            self.save_bot_pod_logs_with_no_error_handling()
        except Exception:
            logger.exception("Error saving bot pod logs")

    def save_bot_pod_logs_with_no_error_handling(self):
        if not self.bot_launcher.supports_saving_bot_logs_to_dashboard:
            return

        if not settings.SAVE_BOT_LOGS_TO_DASHBOARD:
            logger.info("Bot pod logs are not being saved to dashboard, not saving")
            return

        for handler in logging.getLogger().handlers:
            handler.flush()

        log_file_path = settings.BOT_POD_LOG_FILE_PATH
        # The rotated file holds the older half of the logs once the size cap has been hit.
        log_file_paths_in_order = [path for path in [f"{log_file_path}.1", log_file_path] if os.path.exists(path)]
        if not log_file_paths_in_order:
            logger.info(f"Bot pod log file at {log_file_path} does not exist, not saving")
            return

        last_bot_event = self.bot_in_db.last_bot_event()
        if not last_bot_event:
            logger.info("Bot has no events, not saving bot pod logs")
            return

        for part_number, path in enumerate(log_file_paths_in_order, start=1):
            debug_screenshot = BotDebugScreenshot.objects.create(bot_event=last_bot_event)
            with open(path, "rb") as f:
                debug_screenshot.file.save(f"bot_logs_part_{part_number}_{debug_screenshot.object_id}.log", f, save=True)
            logger.info(f"Saved bot pod logs from {path} with ID {debug_screenshot.object_id}")

    def on_message_from_websocket_audio(self, message_json: str):
        try:
            message = json.loads(message_json)
            if message["trigger"] == RealtimeTriggerTypes.type_to_api_code(RealtimeTriggerTypes.BOT_OUTPUT_AUDIO_CHUNK):
                chunk = b64decode(message["data"]["chunk"])
                sample_rate = message["data"]["sample_rate"]
                self.realtime_audio_output_manager.add_chunk(chunk, sample_rate)
            else:
                if not hasattr(self, "websocket_audio_error_ticker"):
                    self.websocket_audio_error_ticker = 0

                if self.websocket_audio_error_ticker % 1000 == 0:
                    logger.error("Received unknown message from websocket: %s", message)
                self.websocket_audio_error_ticker += 1
        except Exception as e:
            # Set the ticker to zero if its not an attribute
            if not hasattr(self, "websocket_audio_error_ticker"):
                self.websocket_audio_error_ticker = 0

            if self.websocket_audio_error_ticker % 1000 == 0:
                logger.error(f"Error processing message from websocket: {e}")
            self.websocket_audio_error_ticker += 1

    def save_debug_artifacts(self, message, new_bot_event):
        try:
            self.save_debug_artifacts_with_no_error_handling(message, new_bot_event)
        except Exception:
            logger.exception("Error saving debug artifacts")

    def save_debug_artifacts_with_no_error_handling(self, message, new_bot_event):
        screenshot_available = message.get("screenshot_path") is not None
        mhtml_file_available = message.get("mhtml_file_path") is not None

        if screenshot_available:
            if not os.path.exists(message.get("screenshot_path")):
                logger.warning(f"Warning: Screenshot file at {message.get('screenshot_path')} does not exist, not saving")
                return

            # Create debug screenshot
            debug_screenshot = BotDebugScreenshot.objects.create(bot_event=new_bot_event)

            # Read the file content from the path
            with open(message.get("screenshot_path"), "rb") as f:
                screenshot_content = f.read()
                debug_screenshot.file.save(
                    f"debug_screenshot_{debug_screenshot.object_id}.png",
                    ContentFile(screenshot_content),
                    save=True,
                )

        if mhtml_file_available:
            if not os.path.exists(message.get("mhtml_file_path")):
                logger.warning(f"Warning: MHTML file at {message.get('mhtml_file_path')} does not exist, not saving")
                return

            # Create debug screenshot
            mhtml_debug_screenshot = BotDebugScreenshot.objects.create(bot_event=new_bot_event)

            with open(message.get("mhtml_file_path"), "rb") as f:
                mhtml_content = f.read()
                mhtml_debug_screenshot.file.save(
                    f"debug_screenshot_{mhtml_debug_screenshot.object_id}.mhtml",
                    ContentFile(mhtml_content),
                    save=True,
                )

    def get_remover_metadata(self, message):
        """Event metadata naming the participant who removed the bot, when the meeting told us who it was."""
        remover = message.get("remover")
        if not remover:
            return None

        # Ensure minimal attributes are present
        if not remover.get("name") or not remover.get("uuid"):
            logger.warning(f"Warning: Remover metadata is missing name or uuid: {remover}")
            return None

        # The bot has no record of the participant when it never saw the meeting's roster, as when it is denied from the lobby.
        participant = Participant.objects.filter(bot=self.bot_in_db, uuid=remover["uuid"]).first()
        if participant is None:
            return {"remover_name": remover["name"], "remover_uuid": remover["uuid"], "remover_user_uuid": None, "remover_is_host": None}

        return {"remover_name": participant.full_name, "remover_uuid": participant.uuid, "remover_user_uuid": participant.user_uuid, "remover_is_host": participant.is_host}

    def take_action_based_on_message_from_adapter(self, message):
        if message.get("message") == BotAdapter.Messages.SAVE_SCREENSHOT_AND_MHTML_FILE:
            logger.info("Received message to save screenshot and mhtml file")
            self.save_debug_artifacts(message, self.bot_in_db.last_bot_event())
            return

        if message.get("message") == BotAdapter.Messages.JOINING_BREAKOUT_ROOM:
            logger.info("Received message that bot is joining breakout room")
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_BEGAN_JOINING_BREAKOUT_ROOM)
            return

        if message.get("message") == BotAdapter.Messages.LEAVING_BREAKOUT_ROOM:
            logger.info("Received message that bot is leaving breakout room")
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_BEGAN_LEAVING_BREAKOUT_ROOM)
            return

        if message.get("message") == BotAdapter.Messages.REQUEST_TO_JOIN_DENIED:
            logger.info("Received message that request to join was denied")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_REQUEST_TO_JOIN_DENIED,
                event_metadata=self.get_remover_metadata(message),
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.COULD_NOT_CONNECT_TO_MEETING:
            logger.info("Received message that could not connect to meeting")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_UNABLE_TO_CONNECT_TO_MEETING,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.BLOCKED_BY_CAPTCHA:
            logger.info("Received message that captcha/verification is required to join")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_BLOCKED_BY_CAPTCHA,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.MEETING_NOT_FOUND:
            logger.info("Received message that meeting not found")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_MEETING_NOT_FOUND,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.LOGIN_REQUIRED:
            logger.info("Received message that login required")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_LOGIN_REQUIRED,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.AUTHORIZED_USER_NOT_IN_MEETING_TIMEOUT_EXCEEDED:
            logger.info("Received message that authorized user not in meeting timeout exceeded")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_AUTHORIZED_USER_NOT_IN_MEETING_TIMEOUT_EXCEEDED,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.LOGIN_ATTEMPT_FAILED:
            logger.info("Received message that login attempt failed")
            new_bot_event = BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_BOT_LOGIN_ATTEMPT_FAILED,
            )

            self.save_debug_artifacts(message, new_bot_event)

            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.BLOCKED_BY_PLATFORM_REPEATEDLY:
            from bots.tasks.restart_bot_pod_task import restart_bot_pod

            bot_start_time = self.bot_in_db.join_at or self.bot_in_db.created_at
            if bot_start_time < timezone.now() - timedelta(minutes=15):
                logger.info("Received message that we were blocked by platform repeatedly but bot was created more than 15 minutes ago, so not recreating pod")

                new_bot_event = BotEventManager.create_event(
                    bot=self.bot_in_db,
                    event_type=BotEventTypes.FATAL_ERROR,
                    event_sub_type=BotEventSubTypes.FATAL_ERROR_UI_ELEMENT_NOT_FOUND,
                    event_metadata={
                        "bot_restarts_exceeded_max_retries": True,
                    },
                )
                self.cleanup()
                return

            # restart_bot_pod only recreates pods for bots whose last event is JOIN_REQUESTED or STAGED,
            # so a bot in the waiting room would be left without a running pod.
            if self.bot_in_db.state == BotStates.WAITING_ROOM:
                logger.info("Received message that we were blocked by platform repeatedly but bot is in the waiting room, so not recreating pod")

                new_bot_event = BotEventManager.create_event(
                    bot=self.bot_in_db,
                    event_type=BotEventTypes.FATAL_ERROR,
                    event_sub_type=BotEventSubTypes.FATAL_ERROR_UI_ELEMENT_NOT_FOUND,
                    event_metadata={
                        "blocked_by_platform_while_in_waiting_room": True,
                    },
                )
                self.cleanup()
                return

            if not self.bot_launcher.supports_relaunch:
                BotEventManager.create_event(
                    bot=self.bot_in_db,
                    event_type=BotEventTypes.FATAL_ERROR,
                    event_sub_type=BotEventSubTypes.FATAL_ERROR_UI_ELEMENT_NOT_FOUND,
                    event_metadata={
                        "blocked_by_platform_repeatedly": True,
                        "launch_bot_method": self.bot_launcher.method,
                    },
                )
                self.cleanup()
                return

            logger.info("Received message that we were blocked by platform repeatedly, so recreating pod")
            restart_bot_pod.apply_async(args=[self.bot_in_db.id], countdown=settings.BLOCKED_BY_PLATFORM_POD_RESTART_DELAY_SECONDS)
            # Don't do the normal cleanup tasks because we'll be restarting the pod
            if self.main_loop and self.main_loop.is_running():
                logger.info("Quitting main loop")
                self.main_loop.quit()
            return

        if message.get("message") == BotAdapter.Messages.UI_ELEMENT_NOT_FOUND:
            logger.info(f"Received message that UI element not found at {message.get('current_time')}")

            screenshot_available = message.get("screenshot_path") is not None
            mhtml_file_available = message.get("mhtml_file_path") is not None

            new_bot_event = BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.FATAL_ERROR,
                event_sub_type=BotEventSubTypes.FATAL_ERROR_UI_ELEMENT_NOT_FOUND,
                event_metadata={
                    "step": message.get("step"),
                    "current_time": message.get("current_time").isoformat(),
                    "exception_type": message.get("exception_type"),
                    "inner_exception_type": message.get("inner_exception_type"),
                },
            )

            logger.info(f"Created bot event for #{self.bot_in_db.object_id} for UI element not found. Exception info: {message}")

            if screenshot_available:
                # Create debug screenshot
                debug_screenshot = BotDebugScreenshot.objects.create(bot_event=new_bot_event)

                # Read the file content from the path
                with open(message.get("screenshot_path"), "rb") as f:
                    screenshot_content = f.read()
                    debug_screenshot.file.save(
                        f"debug_screenshot_{debug_screenshot.object_id}.png",
                        ContentFile(screenshot_content),
                        save=True,
                    )

            if mhtml_file_available:
                # Create debug screenshot
                mhtml_debug_screenshot = BotDebugScreenshot.objects.create(bot_event=new_bot_event)

                with open(message.get("mhtml_file_path"), "rb") as f:
                    mhtml_content = f.read()
                    mhtml_debug_screenshot.file.save(
                        f"debug_screenshot_{mhtml_debug_screenshot.object_id}.mhtml",
                        ContentFile(mhtml_content),
                        save=True,
                    )

            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.ADAPTER_REQUESTED_BOT_LEAVE_MEETING:
            logger.info(f"Received message that adapter requested bot leave meeting reason={message.get('leave_reason')}")

            event_sub_type_for_reason = {
                BotAdapter.LEAVE_REASON.AUTO_LEAVE_SILENCE: BotEventSubTypes.LEAVE_REQUESTED_AUTO_LEAVE_SILENCE,
                BotAdapter.LEAVE_REASON.AUTO_LEAVE_ONLY_PARTICIPANT_IN_MEETING: BotEventSubTypes.LEAVE_REQUESTED_AUTO_LEAVE_ONLY_PARTICIPANT_IN_MEETING,
                BotAdapter.LEAVE_REASON.AUTO_LEAVE_MAX_UPTIME: BotEventSubTypes.LEAVE_REQUESTED_AUTO_LEAVE_MAX_UPTIME_EXCEEDED,
                BotAdapter.LEAVE_REASON.AUTO_LEAVE_COULD_NOT_ENABLE_CLOSED_CAPTIONS: BotEventSubTypes.LEAVE_REQUESTED_AUTO_LEAVE_COULD_NOT_ENABLE_CLOSED_CAPTIONS,
            }[message.get("leave_reason")]

            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.LEAVE_REQUESTED, event_sub_type=event_sub_type_for_reason)
            BotEventManager.set_requested_bot_action_taken_at(self.bot_in_db)
            self.cleanup_room_sync_client()
            self.adapter.leave()
            return

        if message.get("message") == BotAdapter.Messages.MEETING_ENDED:
            logger.info("Received message that meeting ended")
            self.flush_utterances()
            if self.bot_in_db.state == BotStates.LEAVING:
                last_bot_event = self.bot_in_db.last_bot_event()
                state_when_leave_requested = last_bot_event.old_state if last_bot_event else None
                bot_was_staged_when_leave_requested = state_when_leave_requested == BotStates.STAGED
                bot_was_running_but_had_not_joined_when_leave_requested = state_when_leave_requested in BotStates.running_but_has_not_joined_states() if settings.PREJOIN_LEAVE_OR_MEETING_END_IS_FATAL_ERROR else False
                if bot_was_staged_when_leave_requested or bot_was_running_but_had_not_joined_when_leave_requested:
                    new_bot_event = BotEventManager.create_event(
                        bot=self.bot_in_db,
                        event_type=BotEventTypes.COULD_NOT_JOIN,
                        event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_LEAVE_REQUESTED_BEFORE_BOT_JOINED,
                        event_metadata={
                            "state_when_leave_requested": BotStates.state_to_api_code(state_when_leave_requested),
                        },
                    )
                else:
                    new_bot_event = BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_LEFT_MEETING)
            else:
                bot_was_running_but_had_not_joined_when_meeting_ended = self.bot_in_db.state in BotStates.running_but_has_not_joined_states() if settings.PREJOIN_LEAVE_OR_MEETING_END_IS_FATAL_ERROR else False
                if bot_was_running_but_had_not_joined_when_meeting_ended:
                    new_bot_event = BotEventManager.create_event(
                        bot=self.bot_in_db,
                        event_type=BotEventTypes.COULD_NOT_JOIN,
                        event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_MEETING_ENDED_BEFORE_BOT_JOINED,
                    )
                else:
                    new_bot_event = BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.MEETING_ENDED, event_metadata=self.get_remover_metadata(message))

            self.save_debug_artifacts(message, new_bot_event)

            self.cleanup()

            return

        if message.get("message") == BotAdapter.Messages.ZOOM_MEETING_STATUS_FAILED_UNABLE_TO_JOIN_EXTERNAL_MEETING:
            logger.info(f"Received message that meeting status failed unable to join external meeting with zoom_result_code={message.get('zoom_result_code')}")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_UNPUBLISHED_ZOOM_APP,
                event_metadata={"zoom_result_code": str(message.get("zoom_result_code"))},
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.ZOOM_MEETING_STATUS_FAILED_APP_CAN_NOT_ANONYMOUS_JOIN_MEETING:
            logger.info(f"Received message that meeting status failed app can not anonymous join meeting with zoom_result_code={message.get('zoom_result_code')}")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_ZOOM_APP_CANNOT_JOIN_ANONYMOUSLY,
                event_metadata={"zoom_result_code": str(message.get("zoom_result_code"))},
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.ZOOM_MEETING_STATUS_FAILED:
            logger.info(f"Received message that meeting status failed with zoom_result_code={message.get('zoom_result_code')}")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_ZOOM_MEETING_STATUS_FAILED,
                event_metadata={"zoom_result_code": str(message.get("zoom_result_code"))},
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.ZOOM_AUTHORIZATION_FAILED:
            logger.info(f"Received message that authorization failed with zoom_result_code={message.get('zoom_result_code')}")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_ZOOM_AUTHORIZATION_FAILED,
                event_metadata={"zoom_result_code": str(message.get("zoom_result_code"))},
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.ZOOM_SDK_INTERNAL_ERROR:
            logger.info(f"Received message that SDK internal error with zoom_result_code={message.get('zoom_result_code')}")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_ZOOM_SDK_INTERNAL_ERROR,
                event_metadata={"zoom_result_code": str(message.get("zoom_result_code"))},
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.LEAVE_MEETING_WAITING_ROOM_TIMEOUT_EXCEEDED:
            logger.info("Received message to leave meeting because waiting room timeout exceeded")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_WAITING_ROOM_TIMEOUT_EXCEEDED,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.LEAVE_MEETING_WAITING_FOR_HOST:
            logger.info("Received message to Leave meeting because received waiting for host status")
            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.COULD_NOT_JOIN,
                event_sub_type=BotEventSubTypes.COULD_NOT_JOIN_MEETING_NOT_STARTED_WAITING_FOR_HOST,
            )
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.BOT_PUT_IN_WAITING_ROOM:
            logger.info("Received message to put bot in waiting room")
            # Being put in the waiting room is a "cosmetic" event. so it's okay if it fails to record.
            try:
                BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_PUT_IN_WAITING_ROOM)
            except Exception:
                logger.exception("Could not record the bot as put in waiting room, continuing")
            return

        if message.get("message") == BotAdapter.Messages.BOT_JOINED_MEETING:
            if self.bot_in_db.state == BotStates.JOINING_BREAKOUT_ROOM:
                logger.info("Received message that bot joined breakout room")
                BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_JOINED_BREAKOUT_ROOM)
                return

            if self.bot_in_db.state == BotStates.LEAVING_BREAKOUT_ROOM:
                logger.info("Received message that bot left breakout room")
                BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_LEFT_BREAKOUT_ROOM)
                return

            logger.info("Received message that bot joined meeting")
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.BOT_JOINED_MEETING)
            return

        if message.get("message") == BotAdapter.Messages.READY_TO_SEND_CHAT_MESSAGE:
            logger.info("Received message that bot is ready to send chat message")
            self.take_action_based_on_chat_message_requests_in_db()
            self.take_action_based_on_chat_message_reaction_requests_in_db()
            return

        if message.get("message") == BotAdapter.Messages.READY_TO_SHOW_BOT_IMAGE:
            logger.info("Received message that bot is ready to show image")
            # If there are any image media requests, this will start playing them
            # For now the only type of media request is an image, so this will start showing the bot's image
            self.take_action_based_on_image_media_requests_in_db()
            return

        if message.get("message") == BotAdapter.Messages.RESET_IMAGE_MEDIA_REQUEST:
            logger.info("Received message to reset image media request")
            finished_image_request = self.bot_in_db.media_requests.filter(state=BotMediaRequestStates.FINISHED, media_type=BotMediaRequestMediaTypes.IMAGE).order_by("created_at").last()
            if finished_image_request:
                BotMediaRequestManager.set_media_request_enqueued(finished_image_request)
            return

        if message.get("message") == BotAdapter.Messages.BOT_RECORDING_PERMISSION_GRANTED:
            logger.info("Received message that bot recording permission granted")

            # The internal pipeline needs to start or resume recording.
            self.start_or_resume_recording_for_pipeline_objects_raise_on_failure()

            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.BOT_RECORDING_PERMISSION_GRANTED,
            )
            return

        if message.get("message") == BotAdapter.Messages.BOT_RECORDING_PERMISSION_DENIED:
            logger.info("Received message that bot recording permission denied")

            # The internal pipeline needs to stop recording.
            self.pause_recording_for_pipeline_objects_raise_on_failure()

            if message.get("denied_reason") == BotAdapter.BOT_RECORDING_PERMISSION_DENIED_REASON.HOST_DENIED_PERMISSION:
                event_sub_type_for_permission_denied = BotEventSubTypes.BOT_RECORDING_PERMISSION_DENIED_HOST_DENIED_PERMISSION
            elif message.get("denied_reason") == BotAdapter.BOT_RECORDING_PERMISSION_DENIED_REASON.REQUEST_TIMED_OUT:
                event_sub_type_for_permission_denied = BotEventSubTypes.BOT_RECORDING_PERMISSION_DENIED_REQUEST_TIMED_OUT
            elif message.get("denied_reason") == BotAdapter.BOT_RECORDING_PERMISSION_DENIED_REASON.HOST_CLIENT_CANNOT_GRANT_PERMISSION:
                event_sub_type_for_permission_denied = BotEventSubTypes.BOT_RECORDING_PERMISSION_DENIED_HOST_CLIENT_CANNOT_GRANT_PERMISSION
            elif message.get("denied_reason") == BotAdapter.BOT_RECORDING_PERMISSION_DENIED_REASON.WEBINAR_ATTENDEE_NEEDS_PANELIST_PROMOTION:
                event_sub_type_for_permission_denied = BotEventSubTypes.BOT_RECORDING_PERMISSION_DENIED_WEBINAR_ATTENDEE_NEEDS_PANELIST_PROMOTION
            else:
                raise Exception(f"Received unexpected denied reason from bot adapter: {message.get('denied_reason')}")

            BotEventManager.create_event(
                bot=self.bot_in_db,
                event_type=BotEventTypes.BOT_RECORDING_PERMISSION_DENIED,
                event_sub_type=event_sub_type_for_permission_denied,
            )
            return

        # App session messages
        if message.get("message") == BotAdapter.Messages.APP_SESSION_CONNECTED:
            logger.info("Received message that app session connected")
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.APP_SESSION_CONNECTED)
            return

        if message.get("message") == BotAdapter.Messages.APP_SESSION_DISCONNECT_REQUESTED:
            logger.info("Received message that app session disconnect requested")
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.APP_SESSION_DISCONNECT_REQUESTED)
            BotEventManager.set_requested_bot_action_taken_at(self.bot_in_db)
            self.adapter.disconnect()
            return

        if message.get("message") == BotAdapter.Messages.APP_SESSION_DISCONNECTED:
            logger.info("Received message that app session disconnected")
            self.flush_utterances()
            BotEventManager.create_event(bot=self.bot_in_db, event_type=BotEventTypes.APP_SESSION_DISCONNECTED)
            self.cleanup()
            return

        if message.get("message") == BotAdapter.Messages.COULD_NOT_ENABLE_CLOSED_CAPTIONS:
            logger.info("Received message that bot could not enable closed captions")
            BotLogManager.create_bot_log_entry(bot=self.bot_in_db, level=BotLogEntryLevels.WARNING, entry_type=BotLogEntryTypes.COULD_NOT_ENABLE_CLOSED_CAPTIONS, message="Bot could not enable closed captions")
            return

        if message.get("message") == BotAdapter.Messages.WEBINAR_BOT_PROMOTED_TO_PANELIST:
            logger.info("Received message that webinar bot was promoted to panelist")
            BotLogManager.create_bot_log_entry(bot=self.bot_in_db, level=BotLogEntryLevels.INFO, entry_type=BotLogEntryTypes.WEBINAR_PANELIST_PROMOTION, message="Bot was promoted to panelist in webinar")
            return

        if message.get("message") == BotAdapter.Messages.AUTO_LEAVE_SILENCE_PENDING:
            logger.info("Received message that bot will leave soon due to silence")
            # Info level, not warning: leaving due to silence is expected behavior, not a problem
            BotLogManager.create_bot_log_entry(bot=self.bot_in_db, level=BotLogEntryLevels.INFO, entry_type=BotLogEntryTypes.AUTO_LEAVE_SILENCE_PENDING, message=f"No audio detected for {message['seconds_of_silence']} seconds. Bot will leave the meeting in {message['seconds_until_leave']} seconds if no audio is detected.")
            return

        raise Exception(f"Received unexpected message from bot adapter: {message}")
