import html
import json
import logging
import re
import subprocess
from typing import Callable

import requests
from django.conf import settings
from selenium.webdriver.common.keys import Keys

from bots.models import RecordingResolutions
from bots.teams_bot_adapter.teams_light_meetings_url import teams_light_meetings_launch_url
from bots.teams_bot_adapter.teams_ui_methods import (
    TeamsUIMethods,
)
from bots.web_bot_adapter import WebBotAdapter
from bots.web_bot_adapter.chrome_prewarmer import ChromePrewarmConfig, build_web_bot_chrome_options
from bots.web_bot_adapter.navigation_config import get_platform_domain_allowlist

logger = logging.getLogger(__name__)

TEAMS_NAVIGATION_CONFIG_FILENAME = "teams.json"
# Loading a meeting link with a made-up meeting code goes through the same pages as a real one, up to the prejoin
# screen, so it fills the caches with the Teams web client without joining anything.
TEAMS_CHROME_PREWARM_URL = teams_light_meetings_launch_url("https://teams.microsoft.com/meet/1000000000000?p=AttendeePrewarm")
TEAMS_PREJOIN_DISPLAY_NAME_INPUT_SELECTOR = '[data-tid="prejoin-display-name-input"]'


def _contains_characters_outside_bmp(text: str) -> bool:
    # Characters outside the Basic Multilingual Plane include most emoji
    return any(ord(char) > 0xFFFF for char in text)


def _html_fragment_for_clipboard(text: str) -> str:
    # Convert newlines to <br>
    result = text.replace("\n", "<br>")

    # Convert spaces outside of HTML tags to &#32;
    # Parse through the text and only replace spaces that are not inside tags
    parts = []
    i = 0
    while i < len(result):
        if result[i] == "<":
            # Find the end of the tag
            tag_end = result.find(">", i)
            if tag_end != -1:
                # Keep the tag as-is
                parts.append(result[i : tag_end + 1])
                i = tag_end + 1
            else:
                # Malformed tag, treat as text
                parts.append("&#32;" if result[i] == " " else result[i])
                i += 1
        elif result[i] == " ":
            parts.append("&#32;")
            i += 1
        else:
            parts.append(result[i])
            i += 1

    return "".join(parts)


class TeamsBotAdapter(WebBotAdapter, TeamsUIMethods):
    def __init__(
        self,
        *args,
        teams_closed_captions_language: str | None,
        teams_closed_captions_language_enforcement_duration_seconds: int,
        teams_bot_login_is_available: bool,
        teams_bot_login_should_be_used: bool,
        fetch_teams_bot_login_credentials_callback: Callable[[], dict],
        modify_dom_for_video_recording: bool,
        teams_bot_identification_credentials: dict | None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.teams_closed_captions_language = teams_closed_captions_language
        self.teams_closed_captions_language_enforcement_duration_seconds = teams_closed_captions_language_enforcement_duration_seconds
        self.teams_bot_login_is_available = teams_bot_login_is_available
        self.teams_bot_login_should_be_used = teams_bot_login_should_be_used and teams_bot_login_is_available
        self.fetch_teams_bot_login_credentials_callback = fetch_teams_bot_login_credentials_callback
        self.modify_dom_for_video_recording = modify_dom_for_video_recording
        self.teams_bot_identification_credentials = teams_bot_identification_credentials
        self.should_log_network_requests = False
        self.had_disable_light_experience_redirect = False

    def should_retry_joining_meeting_that_requires_login_by_logging_in(self):
        # If we don't have the ability to login, we can't retry
        if not self.teams_bot_login_is_available:
            logger.info("Meeting requires login, but Teams bot login credentials are not available, so we can't retry")
            return False

        # If we already tried to login, we can't retry
        if self.teams_bot_login_should_be_used:
            logger.info("Meeting requires login, but we already tried to login, so we can't retry")
            return False

        # Activate the flag that says, we are going to login this time and then retry
        self.teams_bot_login_should_be_used = True
        logger.info("Meeting requires login and Teams bot login credentials are available, so we will retry by logging in")
        return True

    def get_chromedriver_payload_file_names(self):
        return ["teams_bot_adapter/teams_chromedriver_payload.js"]

    def get_websocket_port(self):
        return 8097

    def is_sent_video_still_playing(self):
        result = self.driver.execute_script("return window.botOutputManager.isVideoPlaying();")
        logger.info(f"is_sent_video_still_playing result = {result}")
        return result

    def send_video(self, video_url, loop=False, mute_video=False):
        logger.info(f"send_video called with video_url = {video_url}, loop = {loop}, mute_video = {mute_video}")
        self.driver.execute_script(f"window.botOutputManager.playVideoWithBlobUrl({json.dumps(video_url)}, {json.dumps(loop)}, {json.dumps(mute_video)})")

    def send_chat_message(self, text, to_user_uuid, thread_id=None):
        text_contains_html = bool(re.search(r"<\s*(?:p|br|a|b|i)(?:\s|>|/)", text, flags=re.IGNORECASE))

        if settings.TEAMS_SEND_CHAT_MESSAGES_PROGRAMMATICALLY:
            if self.deliver_chat_message_programmatically(text, text_contains_html):
                logger.info("Chat message sent programmatically.")
                return
            logger.warning("Failed to send chat message programmatically. Falling back to the UI.")

        chatInput = self.driver.execute_script('return document.querySelector(\'[aria-label="Type a message"], [placeholder="Type a message"]\')')

        if not chatInput:
            logger.error("Could not find chat input")
            return

        if text_contains_html:
            self.deliver_chat_message_via_xclip(chatInput, text)
        elif _contains_characters_outside_bmp(text):
            # ChromeDriver's send_keys can only type characters in the Basic Multilingual Plane, so
            # text with emoji is pasted from the clipboard instead, escaped as HTML.
            self.deliver_chat_message_via_xclip(chatInput, html.escape(text, quote=False))
        else:
            self.deliver_chat_message_via_keys(chatInput, text)

    def deliver_chat_message_programmatically(self, text, text_contains_html):
        if text_contains_html:
            content = text
        else:
            content = html.escape(text, quote=False).replace("\t", "    ")
            # Leading spaces and all but the first space in a run would collapse when rendered as HTML
            content = re.sub(r"^ |(?<= ) ", "&nbsp;", content, flags=re.MULTILINE)
        content = content.replace("\n", "<br>")
        try:
            result = self.driver.execute_async_script(
                """
                const [content, callback] = arguments;
                if (!window.sendTeamsChatMessage) {
                    callback({ ok: false, error: 'window.sendTeamsChatMessage not available' });
                    return;
                }
                window.sendTeamsChatMessage(content, { html: true })
                    .then((response) => callback({ ok: !response?.errors?.length, error: response?.errors ? JSON.stringify(response.errors) : null }))
                    .catch((e) => callback({ ok: false, error: (e && e.message) ? e.message : String(e) }));
                """,
                content,
            )
        except Exception as e:
            logger.warning(f"Error running sendTeamsChatMessage: {e}")
            return False

        if not result or not result.get("ok"):
            logger.warning(f"sendTeamsChatMessage failed: {result.get('error') if result else 'no result'}")
            return False

        return True

    def deliver_chat_message_via_xclip(self, chatInput, text):
        try:
            html_fragment = _html_fragment_for_clipboard(text)

            # Add the html fragment to the clipboard
            subprocess.run(
                ["xclip", "-selection", "clipboard", "-t", "text/html", "-i"],
                input=html_fragment.encode("utf-8"),
                check=True,
            )

            # Paste the html fragment into the chat input
            chatInput.send_keys(Keys.CONTROL, "v")
            chatInput.send_keys(Keys.ENTER)
        except Exception as e:
            logger.error(f"Error sending chat message via xclip HTML paste: {e}")

    def deliver_chat_message_via_keys(self, chatInput, text):
        try:
            chatInput.send_keys(text)
            chatInput.send_keys(Keys.ENTER)
        except Exception as e:
            logger.error(f"Error sending chat message: {e}")
            return

    def update_closed_captions_language(self, language):
        if self.teams_closed_captions_language == language:
            logger.info(f"In update_closed_captions_language, closed captions language is already set to {language}. Doing nothing.")
            return

        if not language:
            logger.info("In update_closed_captions_language, new language is None. Doing nothing.")
            return

        self.teams_closed_captions_language = language
        closed_caption_set_language_result = self.driver.execute_script("return window.callManager?.setClosedCaptionsLanguage(arguments[0]);", self.teams_closed_captions_language)
        if closed_caption_set_language_result:
            logger.info("In update_closed_captions_language, closed captions language set programatically")
        else:
            logger.error("In update_closed_captions_language, failed to set closed captions language programatically")

    def bot_is_signed_in(self):
        return self.teams_bot_login_should_be_used and self.teams_bot_login_is_available

    def get_staged_bot_join_delay_seconds(self):
        if self.bot_is_signed_in():
            return 35
        return 15

    def subclass_specific_after_bot_joined_meeting(self):
        self.after_bot_can_record_meeting()

    def subclass_specific_initial_data_code(self):
        return f"""
            window.teamsInitialData = {{
                shouldLogNetworkRequests: {"true" if self.should_log_network_requests else "false"},
                modifyDomForVideoRecording: {"true" if self.modify_dom_for_video_recording else "false"},
                botIsSignedIn: {"true" if self.bot_is_signed_in() else "false"},
                teamsClosedCaptionsLanguageEnforcementDurationSeconds: {json.dumps(self.teams_closed_captions_language_enforcement_duration_seconds)},
                perParticipantAudioUtteranceDelayMs: {json.dumps(self.get_per_participant_audio_utterance_delay_ms())}
            }}
        """

    def subclass_specific_navigation_config_filename(self):
        return TEAMS_NAVIGATION_CONFIG_FILENAME

    def subclass_specific_domain_allowlist(self):
        return self.navigation_config_domain_allowlist()

    def subclass_specific_chrome_policies(self):
        return self.teams_chrome_policies()

    @staticmethod
    def teams_chrome_policies():
        if not settings.ENFORCE_DOMAIN_ALLOWLIST_IN_CHROME:
            return {}

        return {
            "URLBlocklist": ["*"],
            "URLAllowlist": get_platform_domain_allowlist(TEAMS_NAVIGATION_CONFIG_FILENAME),
        }

    def chrome_prewarm_platform(self):
        return "teams"

    @classmethod
    def chrome_prewarm_config(cls):
        # Chrome as init_driver launches it for a Teams bot with the default recording resolution. A bot whose
        # options differ (e.g. another resolution) launches its own Chrome instead.
        return ChromePrewarmConfig(
            platform="teams",
            options=build_web_bot_chrome_options(
                video_frame_size=RecordingResolutions.get_dimensions(RecordingResolutions.HD_1080P),
                disable_gpu=True,
                websocket_host=None,
            ),
            policies=cls.teams_chrome_policies(),
            warm_url=TEAMS_CHROME_PREWARM_URL,
            warm_ready_css_selector=TEAMS_PREJOIN_DISPLAY_NAME_INPUT_SELECTOR,
        )

    def get_teams_bot_identification_token(self):
        credentials = self.teams_bot_identification_credentials
        if not credentials:
            return None

        tenant_id = credentials.get("tenant_id")
        client_id = credentials.get("client_id")
        client_secret = credentials.get("client_secret")
        if not all([tenant_id, client_id, client_secret]):
            logger.warning("Teams bot identification credentials are missing tenant_id, client_id, or client_secret")
            return None

        # The token is only valid for ~1 hour, so it must be minted right before the bot joins.
        try:
            response = requests.post(
                f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "scope": "https://ic3.teams.office.com/.default",
                    "grant_type": "client_credentials",
                },
                timeout=30,
            )
            response.raise_for_status()
        except Exception as e:
            logger.error(f"Failed to fetch Teams bot identification token: {e}")
            return None

        token = response.json().get("access_token")
        if not token:
            logger.error("Teams bot identification token response did not contain an access_token")
            return None

        logger.info("Successfully fetched Teams bot identification token")
        return token

    def get_per_participant_audio_utterance_delay_ms(self):
        if self.room_sync_source_participant_configuration:
            return 750
        return 2000
