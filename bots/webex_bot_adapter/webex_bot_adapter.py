import json
import logging
from typing import Callable

from django.conf import settings

from bots.web_bot_adapter import WebBotAdapter
from bots.web_bot_adapter.ui_methods import UiInfinitelyRetryableException
from bots.webex_bot_adapter.webex_guest_token import WebexAuthError
from bots.webex_bot_adapter.webex_ui_methods import WebexUIMethods

logger = logging.getLogger(__name__)

# The hosts the page contacts to load the SDK, to join the meeting and to receive captions and participants. Webex serves all of
# them from its own domains. A domain also allows its subdomains.
WEBEX_DOMAIN_ALLOWLIST = ["webex.com", "ciscospark.com", "wbx2.com", "unpkg.com", "127.0.0.1"]


class UiWebexAuthorizationFailedException(UiInfinitelyRetryableException):
    pass


class WebexBotAdapter(WebBotAdapter, WebexUIMethods):
    def __init__(self, *args, create_guest_token_callback: Callable[[], str], **kwargs):
        super().__init__(*args, **kwargs)
        # Doing it via callback so we don't keep the Service App credentials in memory
        self.create_guest_token_callback = create_guest_token_callback
        self.failed_to_join_reason = None
        self.sent_authorization_failed_message = False

    def get_chromedriver_payload_file_names(self):
        return ["webex_bot_adapter/webex_chromedriver_payload.js"]

    def get_websocket_port(self):
        return 8099

    def get_staged_bot_join_delay_seconds(self):
        return 5

    def subclass_specific_initial_data_code(self):
        return f"""
            window.webexInitialData = {{
                guestToken: {json.dumps(self.create_guest_token())},
                meetingUrl: {json.dumps(self.meeting_url)},
                botName: {json.dumps(self.display_name)},
                perParticipantAudioUtteranceDelayMs: {json.dumps(self.get_per_participant_audio_utterance_delay_ms())},
                disableIncomingVideo: {json.dumps(self.disable_incoming_video)},
            }}
        """

    def create_guest_token(self):
        try:
            guest_token = self.create_guest_token_callback()
            logger.info("Created a Webex guest token")
            return guest_token
        except WebexAuthError as e:
            logger.error(f"Could not create a Webex guest token: {e}")
            # The controller cleans the bot up once it has the message, which ends the retries of this exception
            if not self.sent_authorization_failed_message:
                self.sent_authorization_failed_message = True
                self.send_message_callback({"message": self.Messages.COULD_NOT_CONNECT_TO_MEETING})
            raise UiWebexAuthorizationFailedException("Could not create a Webex guest token") from e

    def subclass_specific_domain_allowlist(self):
        return list(WEBEX_DOMAIN_ALLOWLIST)

    def subclass_specific_chrome_policies(self):
        if not settings.ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME:
            return {}

        return {
            "URLBlocklist": ["*"],
            "URLAllowlist": self.subclass_specific_domain_allowlist(),
        }

    def is_sent_video_still_playing(self):
        result = self.driver.execute_script("return window.botOutputManager.isVideoPlaying();")
        logger.info(f"is_sent_video_still_playing result = {result}")
        return result

    def send_video(self, video_url, loop=False, mute_video=False):
        logger.info(f"send_video called with video_url = {video_url}, loop = {loop}, mute_video = {mute_video}")
        self.driver.execute_script(f"window.botOutputManager.playVideo({json.dumps(video_url)}, {json.dumps(loop)}, {json.dumps(mute_video)})")

    def get_per_participant_audio_utterance_delay_ms(self):
        if self.room_sync_source_participant_configuration:
            return 750
        return 2000

    def add_subclass_specific_chrome_options(self, options):
        # The bot page is served from 127.0.0.1, but Webex's chat backend services (meeting-container and
        # conversation) only return CORS headers to *.webex.com origins, so the browser blocks the SDK's chat
        # requests from our origin (the web client avoids this by running on webex.com). This bot's browser is
        # ours and ephemeral, so relax the same-origin policy for it. It does not affect the meeting media.
        options.add_argument("--disable-web-security")

    def send_chat_message(self, text, to_user_uuid=None, thread_id=None):
        # The page posts to the meeting's group chat (everyone). Direct messages and threads aren't supported,
        # and chat only works when the bot joined as a guest with conversation access; it fails silently otherwise.
        self.driver.execute_script("window.sendWebexChatMessage(arguments[0]);", text)

    def subclass_specific_after_bot_joined_meeting(self):
        self.after_bot_can_record_meeting()

    def subclass_specific_handle_failed_to_join(self, reason):
        # attempt_to_join_meeting turns this into the exception that reports it to the controller
        self.failed_to_join_reason = reason
