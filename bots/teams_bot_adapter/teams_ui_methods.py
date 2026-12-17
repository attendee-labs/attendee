import logging
import os
import random
import threading
import time

from django.conf import settings
from selenium.common.exceptions import ElementClickInterceptedException, ElementNotInteractableException, InvalidSessionIdException, NoSuchElementException, StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from bots.models import RecordingViews
from bots.utils import homoglyphize_keywords_in_string, remove_characters_from_string, truncate_string_with_ellipsis
from bots.web_bot_adapter.ui_methods import UiBlockedByCaptchaException, UiCouldNotClickElementException, UiCouldNotJoinMeetingWaitingRoomTimeoutException, UiCouldNotLocateElementException, UiLoginAttemptFailedException, UiLoginRequiredException, UiMeetingNotFoundException, UiRequestToJoinDeniedException, UiRetryableException, UiRetryableExpectedException, UiUnsupportedMeetingTypeException

logger = logging.getLogger(__name__)


class UiTeamsBlockingUsException(UiRetryableExpectedException):
    def __init__(self, message, step=None, inner_exception=None):
        super().__init__(message, step, inner_exception)


# Meeting types where the bot does not get the normal meeting UI, so it cannot record them. Values of callManager.getMeetingType() in the chromedriver payload.
TEAMS_UNSUPPORTED_MEETING_TYPES = ("town_hall", "live_event")

# Meeting type reported when Teams refuses the join because the meeting is streaming enabled, but has not told the bot which
# kind of meeting it is. Town halls are streaming enabled meetings.
TEAMS_STREAMING_MEETING_TYPE = "streaming_meeting"

# Teams can fill in the meeting details, which tell us the meeting type, a moment after it refuses the join. How long to wait for them.
TEAMS_MEETING_TYPE_AFTER_JOIN_REFUSAL_WAIT_SECONDS = 3

# How long the meeting must have been seen as an unsupported type, without the meeting UI appearing, before we give up.
# A bot that joins one of these as a presenter gets the normal meeting UI, and this gives that UI time to load.
TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS = 10


class UiWaitingRoomTransitionFailedException(UiRetryableException):
    def __init__(self, message, step=None, inner_exception=None):
        super().__init__(message, step, inner_exception)


class TeamsUIMethods:
    def __init__(self, driver, meeting_url, display_name):
        self.driver = driver
        self.meeting_url = meeting_url
        self.display_name = display_name

    def locate_element(self, step, condition, wait_time_seconds=60):
        try:
            element = WebDriverWait(self.driver, wait_time_seconds).until(condition)
            return element
        except Exception as e:
            logger.info(f"Exception raised in locate_element for {step}")
            raise UiCouldNotLocateElementException(f"Exception raised in locate_element for {step}", step, e)

    def find_element_by_selector(self, selector_type, selector):
        try:
            return self.driver.find_element(selector_type, selector)
        except NoSuchElementException:
            return None
        except Exception as e:
            logger.info(f"Unknown error occurred in find_element_by_selector. Exception type = {type(e)}")
            return None

    def click_element(self, element, step):
        try:
            element.click()
        except Exception as e:
            logger.warning(f"Error occurred when clicking element {step}, will retry. Error: {e}")
            raise UiCouldNotClickElementException("Error occurred when clicking element", step, e)

    def look_for_waiting_to_be_admitted_element(self, step):
        waiting_element = self.find_element_by_selector(By.XPATH, '//*[contains(text(), "Someone will let you in soon")]')
        if waiting_element:
            # Check if we've been waiting too long
            logger.info("Still waiting to be admitted to the meeting after waiting period expired. Raising UiRequestToJoinDeniedException")
            raise UiRequestToJoinDeniedException("Bot was not let in after waiting period expired", step)

    def check_if_in_waiting_room(self):
        if self.sent_bot_put_in_waiting_room_message:
            return

        if self.is_call_state_in_lobby():
            self.send_bot_put_in_waiting_room_message()

    def is_call_state_in_lobby(self):
        # Callers run inside join loops that turn any exception into a failed join, so this must not raise.
        try:
            call_state = self.driver.execute_script("return window.callManager?.getCallState();")
        except Exception as e:
            logger.info(f"Unknown error occurred in is_call_state_in_lobby. Exception type = {type(e)}")
            return False

        # Values of callManager.getCallState() in the chromedriver payload: InLobby, NegotiatingEncryptionLobby.
        teams_lobby_call_states = (10, 15)
        return call_state in teams_lobby_call_states

    def turn_off_media_inputs(self):
        logger.info("Waiting for the microphone button...")
        microphone_button = self.locate_element(step="turn_off_microphone_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, '[data-tid="toggle-mute"]')), wait_time_seconds=60)
        logger.info("Clicking the microphone button...")
        if microphone_button.get_attribute("aria-checked") == "true" or microphone_button.get_attribute("checked") == "true":
            self.click_element(microphone_button, "turn_off_microphone_button")
        else:
            logger.info("Microphone button is already off, not clicking it")

        logger.info("Waiting for the camera button...")
        camera_button = self.locate_element(step="turn_off_camera_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, '[data-tid="toggle-video"]')), wait_time_seconds=6)
        logger.info("Clicking the camera button...")
        # if the aria-checked attribute of the element is true, then click the element
        if camera_button.get_attribute("aria-checked") == "true" or camera_button.get_attribute("checked") == "true":
            self.click_element(camera_button, "turn_off_camera_button")
        else:
            logger.info("Camera button is already off, not clicking it")

    def join_now_button_is_present(self):
        join_button = self.find_element_by_selector(By.CSS_SELECTOR, '[data-tid="prejoin-join-button"]')
        if join_button:
            return True
        return False

    def sleep_for_random_amount_of_time(self):
        time_to_sleep_for = int(random.uniform(1, 90))
        logger.info(f"Sleeping for {time_to_sleep_for} seconds.")
        time.sleep(time_to_sleep_for)

    def ensure_x11_input(self):
        if not hasattr(self, "x11_input"):
            from bots.web_bot_adapter.x11_input import X11Input

            self.x11_input = X11Input()

    # Wiggle mouse to defeat bot detection
    def wiggle_mouse(self):
        try:
            self.ensure_x11_input()

            # The root window geometry matches the (virtual) screen size, so we
            # can pick random in-bounds targets to move the OS cursor to.
            geometry = self.x11_input.root.get_geometry()
            screen_width = max(1, geometry.width)
            screen_height = max(1, geometry.height)

            # Start from the center of the screen before wiggling around.
            self.x11_input.move_abs(screen_width // 2, screen_height // 2)
            time.sleep(random.uniform(0.1, 0.4))

            num_movements = 10
            logger.info(f"Wiggling mouse at OS level with {num_movements} movements")
            for _ in range(num_movements):
                target_x = random.randint(0, screen_width - 1)
                target_y = random.randint(0, screen_height - 1)
                self.x11_input.move_abs(target_x, target_y)
                time.sleep(0.1)
        except Exception as e:
            # Mouse wiggling is best-effort anti-bot-detection; never let it
            # break the join flow.
            logger.warning(f"Error wiggling mouse at OS level: {e}")

    def set_display_name_to_allow(self, display_name):
        # Tell the injected payload to allow this exact display name through Teams' validation regex.
        self.driver.execute_script("return window.setDisplayNameToAllowForTeamsNameValidationBypass?.(arguments[0]);", display_name)

    def install_join_shield_bypass(self):
        if self.teams_bot_login_is_available and self.teams_bot_login_should_be_used:
            logger.info("Not installing JoinShield bypass because we are signed in")
            return

        if self.driver.execute_script("return window.installJoinShieldBypass?.();"):
            logger.info("Installed JoinShield bypass")
        else:
            logger.warning("Could not install JoinShield bypass")

    def fill_out_name_input(self):
        num_attempts = 60
        logger.info("Waiting for the name input field...")
        for attempt_index in range(num_attempts):
            try:
                name_input = WebDriverWait(self.driver, 1).until(EC.presence_of_element_located((By.CSS_SELECTOR, '[data-tid="prejoin-display-name-input"]')))
                logger.info("Name input found")
                display_name_homoglyphized = homoglyphize_keywords_in_string(
                    self.display_name,
                    keywords=["notetaker"],
                )
                display_name_homoglyphized_and_characters_removed = remove_characters_from_string(display_name_homoglyphized, characters="()")
                display_name_homoglyphized_and_characters_removed_and_truncated = truncate_string_with_ellipsis(display_name_homoglyphized_and_characters_removed, max_length=50)
                self.set_display_name_to_allow(display_name_homoglyphized_and_characters_removed_and_truncated)
                name_input.send_keys(display_name_homoglyphized_and_characters_removed_and_truncated)
                return
            except TimeoutException as e:
                self.raise_if_streaming_meeting_join_refused("name_input")
                self.look_for_microsoft_login_form_element("name_input")
                self.look_for_invalid_url_element("name_input")

                if self.teams_bot_login_is_available and self.teams_bot_login_should_be_used and self.join_now_button_is_present():
                    logger.info("Join now button is present. Assuming name input is not present because we don't need to fill it out, so returning.")
                    return

                last_check_timed_out = attempt_index == num_attempts - 1
                if last_check_timed_out:
                    logger.info("Could not find name input. Timed out. Raising UiCouldNotLocateElementException")
                    self.sleep_for_random_amount_of_time()
                    raise UiCouldNotLocateElementException("Could not find name input. Timed out.", "name_input", e)
            except Exception as e:
                logger.info(f"Could not find name input. Unknown error {e} of type {type(e)}. Raising UiCouldNotLocateElementException")
                raise UiCouldNotLocateElementException("Could not find name input. Unknown error.", "name_input", e)

    def click_captions_button(self):
        logger.info("Enabling closed captions programatically...")
        closed_caption_enable_result = self.driver.execute_script("return window.callManager?.enableClosedCaptions()")
        if closed_caption_enable_result:
            logger.info("Closed captions enabled programatically")

            if self.teams_closed_captions_language:
                closed_caption_set_language_result = self.driver.execute_script("return window.callManager?.setClosedCaptionsLanguage(arguments[0]);", self.teams_closed_captions_language)
                if closed_caption_set_language_result:
                    logger.info("Closed captions language set programatically")
                else:
                    logger.error("Failed to set closed captions language programatically")

            return

        logger.info("Failed to enable closed captions programatically. Waiting for the Language and Speech button...")
        try:
            language_and_speech_button = self.locate_element(step="language_and_speech_button", condition=EC.presence_of_element_located((By.ID, "LanguageSpeechMenuControl-id")), wait_time_seconds=4)
            logger.info("Clicking the language and speech button...")
            self.click_element(language_and_speech_button, "language_and_speech_button")
        except Exception:
            logger.info("Unable to find language and speech button. Exception will be caught because the caption button may be directly visible instead.")

        logger.info("Waiting for the closed captions button...")
        closed_captions_button = self.locate_element(step="closed_captions_button", condition=EC.presence_of_element_located((By.ID, "closed-captions-button")), wait_time_seconds=10)
        logger.info("Clicking the closed captions button...")
        self.click_element(closed_captions_button, "closed_captions_button")

    def check_if_waiting_room_connection_failed(self, waiting_room_timeout_started_at, step):
        if os.getenv("CHECK_IF_TEAMS_WAITING_ROOM_CONNECTION_FAILED", "false") == "false":
            return

        try:
            # If it has been less than 30 seconds since the waiting room timeout started, then we should not assume that the connection failed
            if time.time() - waiting_room_timeout_started_at < 30:
                return

            # If it has been more than 300 seconds, then we should also return
            if time.time() - waiting_room_timeout_started_at > 300:
                return

            # If the join button is present but it is NOT disabled, then we should assume the connection failed and things were reset.
            join_button = self.find_element_by_selector(By.CSS_SELECTOR, '[data-tid="prejoin-join-button"]')
            issue_detected = join_button and join_button.is_enabled()
            should_raise_exception = os.getenv("RAISE_IF_TEAMS_WAITING_ROOM_CONNECTION_FAILED", "false") == "true"
            should_click_join_button = os.getenv("CLICK_JOIN_BUTTON_IF_TEAMS_WAITING_ROOM_CONNECTION_FAILED", "false") == "true"

            if issue_detected:
                # When bot retries joining the meeting, this will cause it to log network requests from the start
                self.should_log_network_requests = True

            if issue_detected and should_raise_exception and not should_click_join_button:
                logger.info("Join button is present but it is NOT disabled after entering waiting room. Assuming waiting room connection failed. Raising UiTeamsBlockingUsException")
                raise UiTeamsBlockingUsException("Waiting room connection failed.", step)

            if issue_detected and not should_raise_exception and should_click_join_button:
                last_join_button_click_at = getattr(self, "_last_join_button_click_at", None)
                if last_join_button_click_at is not None and time.time() - last_join_button_click_at < 5:
                    return
                logger.info("Join button is present but it is NOT disabled after entering waiting room. Assuming waiting room connection failed. Turning off media inputs and clicking join button.")
                self.turn_off_media_inputs()
                logger.info("Clicking join button...")
                join_button_inner = self.find_element_by_selector(By.CSS_SELECTOR, '[data-tid="prejoin-join-button"]')
                if not join_button_inner.is_enabled():
                    logger.info("Join button is not enabled after turning off media inputs. Assuming waiting room connection failed. Not clicking join button.")
                    return
                self.click_element(join_button_inner, "join_button")
                self._last_join_button_click_at = time.time()
                return

            if issue_detected and not should_raise_exception and not should_click_join_button:
                if not getattr(self, "_waiting_room_connection_failed_logged", False):
                    logger.info("Join button is present but it is NOT disabled after entering waiting room. Assuming waiting room connection failed. Not raising exception.")
                    self._waiting_room_connection_failed_logged = True
                return

        except UiTeamsBlockingUsException:
            raise
        except Exception as e:
            logger.info(f"Unknown error occurred in check_if_waiting_room_connection_failed. Exception type = {type(e)}")
            return

    def monitor_for_disable_light_experience_redirect(self):
        # Capture the driver this thread was started for. If a retry replaces self.driver
        # with a new instance, this thread is stale and should exit instead of polling the
        # new driver (which has its own monitor thread).
        thread_id = threading.get_ident()
        logger.info(f"monitor_for_disable_light_experience_redirect thread started (thread_id={thread_id})")
        driver = self.driver

        # Polling driver.current_url from this thread while the main thread is also
        # issuing webdriver commands overflows selenium's urllib3 connection pool
        # (size 1), which spams "Connection pool is full, discarding connection".
        # Temporarily raise the urllib3 connectionpool log level for as long as this
        # thread runs, then restore it when the thread leaves.
        urllib3_logger = logging.getLogger("urllib3.connectionpool")
        previous_level = urllib3_logger.level
        urllib3_logger.setLevel(logging.ERROR)
        try:
            while not self.had_disable_light_experience_redirect and not self.joined_at and self.driver is driver:
                try:
                    current_url = driver.current_url
                except InvalidSessionIdException:
                    logger.info(f"Driver session has expired. monitor_for_disable_light_experience_redirect thread exiting (thread_id={thread_id})")
                    return
                if "lightExperience=false" in current_url:
                    logger.info(f"Disable light experience redirect occurred (lightExperience=false is in the url). Current page url: {current_url}. Quitting driver to trigger retry.")
                    self.had_disable_light_experience_redirect = True
                    # Since we're on a separate thread, we can't just raise an exception, we need to quit the driver to trigger the retry.
                    driver.quit()
                time.sleep(0.5)
            logger.info(f"monitor_for_disable_light_experience_redirect thread leaving (thread_id={thread_id})")
        finally:
            urllib3_logger.setLevel(previous_level)

    def check_if_waiting_room_timeout_exceeded(self, waiting_room_timeout_started_at, step):
        waiting_room_timeout_exceeded = time.time() - waiting_room_timeout_started_at > self.automatic_leave_configuration.waiting_room_timeout_seconds
        if waiting_room_timeout_exceeded:
            # If there is more than one participant in the meeting, then the bot was just let in and we should not timeout
            if len(self.participants_info) > 1:
                waiting_room_timeout_exceeded_by_more_than_three_minutes = time.time() - waiting_room_timeout_started_at > self.automatic_leave_configuration.waiting_room_timeout_seconds + 180
                if not waiting_room_timeout_exceeded_by_more_than_three_minutes:
                    logger.info("Waiting room timeout exceeded, but there is more than one participant in the meeting and it has not been more than three minutes since the timeout was exceeded. Not aborting join attempt.")
                    return

                # If the call state says we're still in the lobby, the Teams client is leaking participants to lobby users, so treat this as a normal waiting room timeout.
                if self.is_call_state_in_lobby():
                    logger.warning("Waiting room timeout exceeded by more than three minutes and there is more than one participant in the meeting, but the call state shows we are in the lobby. Assuming the Teams client is leaking participants while in the lobby. Treating as a normal waiting room timeout.")
                else:
                    logger.warning("Waiting room timeout exceeded, but there is more than one participant in the meeting. More than three minutes have passed since the timeout started. This is unexpected, throwing exception.")
                    raise UiWaitingRoomTransitionFailedException("Waiting room timeout exceeded, but there is more than one participant in the meeting. More than three minutes have passed since the timeout started. This is unexpected.", step)

            # Take a screenshot to confirm that we are in the waiting room
            self.send_screenshot_and_mhtml_file_message()

            try:
                self.click_cancel_join_button()
            except Exception:
                logger.info("Error clicking cancel join button, but not a fatal error")

            self.abort_join_attempt()
            logger.info("Waiting room timeout exceeded. Raising UiCouldNotJoinMeetingWaitingRoomTimeoutException")
            raise UiCouldNotJoinMeetingWaitingRoomTimeoutException("Waiting room timeout exceeded", step)

    def check_if_meeting_ended_but_we_should_retry(self, step):
        did_meeting_end_but_we_should_retry = self.driver.execute_script("return window.connectionStateManager?.getDidMeetingEndButShouldRetryJoin()")
        if did_meeting_end_but_we_should_retry:
            logger.info("Meeting ended but we should retry. Resetting self.meeting_uuid and raising UiTeamsBlockingUsException")
            self.meeting_uuid = None
            raise UiTeamsBlockingUsException("Meeting ended but we should retry", step)

    def get_meeting_type(self):
        # Callers run inside join loops that turn any exception into a failed join, so this must not raise.
        try:
            return self.driver.execute_script("return window.callManager?.getMeetingType();")
        except Exception as e:
            logger.info(f"Unknown error occurred in get_meeting_type. Exception type = {type(e)}")
            return None

    def get_streaming_meeting_join_refusal(self):
        # Set by the adapter when the chromedriver payload gets a conversation end message saying Teams refused the join
        reason = getattr(self, "failed_to_join_reason", None)
        if isinstance(reason, dict) and reason.get("method") == "streaming_meeting_join_refused":
            return reason

        # Teams does not always send that message, so also look at the result of the join request in the call's telemetry.
        # Callers run inside join loops that turn any exception into a failed join, so this must not raise.
        try:
            join_failure = self.driver.execute_script("return window.callManager?.getJoinFailure();")
        except Exception as e:
            logger.info(f"Unknown error occurred in get_streaming_meeting_join_refusal. Exception type = {type(e)}")
            return None

        if not isinstance(join_failure, dict):
            return None

        # Log each join failure once, so failures we don't handle can be looked into
        if join_failure != getattr(self, "last_logged_join_failure", None):
            self.last_logged_join_failure = join_failure
            logger.info(f"Teams join failed: code {join_failure.get('code')}, sub code {join_failure.get('subCode')}, phrase {join_failure.get('phrase')}")

        if not join_failure.get("isStreamingMeetingJoinRefused"):
            return None
        return join_failure

    def raise_if_streaming_meeting_join_refused(self, step):
        # Teams refused the join because the meeting is streaming enabled. The call is over, so there is nothing to wait for.
        reason = self.get_streaming_meeting_join_refusal()
        if not reason:
            return

        meeting_type = self.get_meeting_type()
        waited_since = time.time()
        while meeting_type not in TEAMS_UNSUPPORTED_MEETING_TYPES and time.time() - waited_since < TEAMS_MEETING_TYPE_AFTER_JOIN_REFUSAL_WAIT_SECONDS:
            time.sleep(0.5)
            meeting_type = self.get_meeting_type()
        if meeting_type not in TEAMS_UNSUPPORTED_MEETING_TYPES:
            meeting_type = TEAMS_STREAMING_MEETING_TYPE
        logger.info(f"Teams refused the join with sub code {reason.get('subCode')} ({reason.get('phrase')}). Meeting type is {meeting_type}, which is not supported.")
        self.leave_unsupported_meeting(meeting_type, reason.get("subCode"), step, call_has_ended=True)

    def check_if_meeting_type_is_unsupported(self, step):
        # Town halls and live events show attendees a different UI than a normal meeting, or refuse anonymous joins
        # outright. The elements we wait for never appear, so stop here instead of waiting for them until we time out.
        self.raise_if_streaming_meeting_join_refused(step)

        meeting_type = self.get_meeting_type()
        if meeting_type not in TEAMS_UNSUPPORTED_MEETING_TYPES:
            self.unsupported_meeting_type_first_seen_at = None
            return

        # A presenter can be held in the lobby, and is let into the normal meeting UI from there
        if self.is_call_state_in_lobby():
            return

        first_seen_at = getattr(self, "unsupported_meeting_type_first_seen_at", None)
        if first_seen_at is None:
            logger.info(f"Meeting type is {meeting_type}, which is not supported. Waiting {TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS} seconds to see if the meeting UI appears anyway...")
            self.unsupported_meeting_type_first_seen_at = time.time()
            return

        if time.time() - first_seen_at < TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS:
            return

        self.leave_unsupported_meeting(meeting_type, None, step, call_has_ended=self.is_call_state_disconnected())

    def is_call_state_disconnected(self):
        # Callers run inside join loops that turn any exception into a failed join, so this must not raise.
        try:
            # Value of callManager.getCallState() in the chromedriver payload: Disconnected.
            return self.driver.execute_script("return window.callManager?.getCallState();") == 7
        except Exception as e:
            logger.info(f"Unknown error occurred in is_call_state_disconnected. Exception type = {type(e)}")
            return False

    def leave_unsupported_meeting(self, meeting_type, join_failure_sub_code, step, call_has_ended):
        # Take a screenshot to show what the bot saw instead of the meeting UI
        self.send_screenshot_and_mhtml_file_message()

        # There is no leave button once the call has ended
        if not call_has_ended:
            try:
                self.click_leave_button()
            except Exception:
                logger.info("Error clicking leave button, but not a fatal error")

        self.abort_join_attempt()
        logger.info(f"Meeting type is {meeting_type}, which is not supported. Raising UiUnsupportedMeetingTypeException")
        raise UiUnsupportedMeetingTypeException(f"Meeting type {meeting_type} is not supported", step, meeting_type=meeting_type, join_failure_sub_code=join_failure_sub_code)

    def disable_retry_join_on_meeting_end(self):
        self.driver.execute_script("window.connectionStateManager?.disableRetryJoinOnMeetingEnd()")

    def confirm_admission_with_show_more_button(self):
        # The show more button can appear before the bot is actually admitted. If TEAMS_ADMISSION_CONFIRMATION_SECONDS is set,
        # the button must stay present for that many consecutive seconds before we treat the bot as admitted.
        # This is only done if the bot went straight into the meeting without being seen in the lobby.
        # Raises TimeoutException if the button is not there or disappears first, so the caller goes back to waiting for it.
        admission_confirmation_seconds = settings.TEAMS_ADMISSION_CONFIRMATION_SECONDS
        if admission_confirmation_seconds <= 0 or self.sent_bot_put_in_waiting_room_message:
            return

        # Wait for the button the same way the caller does, so the caller's loop keeps its pace while the button isn't there yet
        WebDriverWait(self.driver, 1).until(EC.presence_of_element_located((By.ID, "callingButtons-showMoreBtn")))

        logger.info(f"Show more button found. Waiting for it to stay present for {admission_confirmation_seconds} seconds to confirm the bot was admitted...")
        first_seen_at = time.time()
        while time.time() - first_seen_at < admission_confirmation_seconds:
            time.sleep(0.5)
            # Check without waiting, so that any disappearance of the button counts
            if not self.find_element_by_selector(By.ID, "callingButtons-showMoreBtn"):
                logger.info(f"Show more button disappeared {time.time() - first_seen_at:.1f} seconds after it was found. Bot admission not confirmed.")
                raise TimeoutException("Show more button disappeared before admission was confirmed")

        logger.info(f"Show more button stayed present for {admission_confirmation_seconds} seconds. Bot admission confirmed.")

    def click_show_more_button(self):
        waiting_room_timeout_started_at = time.time()
        num_attempts = self.automatic_leave_configuration.waiting_room_timeout_seconds * 10
        logger.info("Waiting for the show more button...")
        for attempt_index in range(num_attempts):
            try:
                self.confirm_admission_with_show_more_button()
                show_more_button = WebDriverWait(self.driver, 1).until(EC.presence_of_element_located((By.ID, "callingButtons-showMoreBtn")))
                logger.info("Clicking the show more button...")
                self.click_element(show_more_button, "click_show_more_button")
                self.disable_retry_join_on_meeting_end()
                return
            except TimeoutException:
                self.look_for_sign_in_required_element("click_show_more_button")
                self.check_if_blocked_by_captcha("click_show_more_button")
                self.look_for_denied_your_request_element("click_show_more_button")
                self.look_for_we_could_not_connect_you_element("click_show_more_button")
                self.check_if_meeting_ended_but_we_should_retry("click_show_more_button")
                self.check_if_meeting_type_is_unsupported("click_show_more_button")

                self.check_if_in_waiting_room()
                self.check_if_waiting_room_timeout_exceeded(waiting_room_timeout_started_at, "click_show_more_button")
                self.check_if_waiting_room_connection_failed(waiting_room_timeout_started_at, "click_show_more_button")

            except Exception as e:
                logger.info("Exception raised in locate_element for show_more_button")
                raise UiCouldNotLocateElementException("Exception raised in locate_element for click_show_more_button", "click_show_more_button", e)

    def look_for_sign_in_required_element(self, step):
        sign_in_required_messages = [
            "Please enter the email address that received the meeting invite.",
            "We need to verify your info before you can join",
            "To join, sign in or use Teams on the web",
            "You need to be signed in to Teams to access this meeting. Sign in with a work or school account and try joining again.",
            "If you're not signed in to a Teams (work or school) account, sign in and try joining again. If you still can't join, contact the organizer.",
            "Sign in to Teams to join, or contact the meeting organizer",
            "To join this Teams meeting, you need to be signed in to an account.",
            "To join this meeting, sign in again or select another account.",
            "Due to org policy, you need to sign in or use Teams on the web to join this meeting.",
            "External participants are not permitted to join before the event begins. Please join after the event has started.",
        ]
        xpath_conditions = " or ".join([f'contains(text(), "{msg}")' for msg in sign_in_required_messages])
        xpath_selector = f"//*[{xpath_conditions}]"
        sign_in_required_element = self.find_element_by_selector(By.XPATH, xpath_selector)

        if sign_in_required_element:
            logger.info("Sign in required. Raising UiLoginRequiredException")
            raise UiLoginRequiredException("Sign in required", step)

    def check_if_blocked_by_captcha(self, step):
        captcha_element = self.find_element_by_selector(By.XPATH, '//*[contains(text(), "Verify you\'re a real person")]')
        if captcha_element:
            # The captcha may be being shown because we need to login.
            # If a login is available, but we aren't using it, we should login and retry and see if the captcha goes away.
            if self.teams_bot_login_is_available and not self.teams_bot_login_should_be_used:
                logger.info("Captcha detected. Teams bot login is available and not being used, so we will retry by logging in")
                raise UiLoginRequiredException("Sign in required", step)

            logger.info("Captcha detected. Raising UiBlockedByCaptchaException")
            raise UiBlockedByCaptchaException("Captcha detected", step)

    def look_for_invalid_url_element(self, step):
        invalid_url_element = self.find_element_by_selector(By.XPATH, '//*[contains(text(), "Looks like the meeting URL is incorrect. Please check the URL and try again.")]')
        if invalid_url_element:
            logger.info("Invalid URL detected. Raising UiMeetingNotFoundException")
            raise UiMeetingNotFoundException("Invalid URL detected", step)

    def look_for_microsoft_login_form_element(self, step):
        # Check for Microsoft login form (email input)
        microsoft_login_element = self.find_element_by_selector(By.CSS_SELECTOR, 'input[name="loginfmt"][type="email"]')
        if microsoft_login_element:
            logger.info("Microsoft login form detected. Raising UiMeetingNotFoundException")
            raise UiMeetingNotFoundException("Microsoft login form detected", step)

    def look_for_we_could_not_connect_you_element(self, step):
        we_could_not_connect_you_element = self.find_element_by_selector(By.XPATH, '//*[contains(text(), "we couldn\'t connect you")]')
        if we_could_not_connect_you_element:
            logger.info("Teams is blocking us for whatever reason, but we can retry. Raising UiTeamsBlockingUsException")
            raise UiTeamsBlockingUsException("Teams is blocking us for whatever reason, but we can retry", step)

    def look_for_denied_your_request_element(self, step):
        denied_your_request_element = self.find_element_by_selector(
            By.XPATH,
            '//*[contains(text(), "but you were denied access to the meeting") or contains(text(), "Your request to join was declined")]',
        )

        if denied_your_request_element:
            logger.info("Someone in the call denied our request to join. Raising UiRequestToJoinDeniedException")
            dismiss_button = self.locate_element(step="closed_captions_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, '[data-tid="calling-retry-cancelbutton"]')), wait_time_seconds=2)
            if dismiss_button:
                logger.info("Clicking the dismiss button...")
                self.click_element(dismiss_button, "dismiss_button")
            raise UiRequestToJoinDeniedException("Someone in the call denied your request to join", step)

    def set_layout(self, layout_to_select):
        logger.info("Waiting for the view button...")
        view_button = self.locate_element(step="view_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, "#view-mode-button, #custom-view-button")), wait_time_seconds=60)
        logger.info("Clicking the view button...")
        self.click_element(view_button, "view_button")

        if layout_to_select == "speaker":
            logger.info("Waiting for the speaker view button...")
            speaker_view_button = self.locate_element(step="speaker_view_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, "#custom-view-button-SpeakerViewButton, #SpeakerView-button")), wait_time_seconds=10)
            logger.info("Clicking the speaker view button...")
            self.click_element(speaker_view_button, "speaker_view_button")

        if layout_to_select == "gallery":
            logger.info("Waiting for the gallery view button...")
            gallery_view_button = self.locate_element(step="gallery_view_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, "#custom-view-button-MixedGridButton, #MixedGrid-button, #MixedGridView-button")), wait_time_seconds=10)
            logger.info("Clicking the gallery view button...")
            self.click_element(gallery_view_button, "gallery_view_button")

    def get_layout_to_select(self):
        if self.recording_view == RecordingViews.SPEAKER_VIEW:
            return "speaker"
        elif self.recording_view == RecordingViews.GALLERY_VIEW:
            return "gallery"
        elif self.recording_view == RecordingViews.SPEAKER_VIEW_NO_SIDEBAR:
            return "speaker"
        else:
            return "speaker"

    def meeting_url_with_identification_token(self):
        token = self.get_teams_bot_identification_token()
        if not token:
            return self.meeting_url

        # The token is attached to the URL as a fragment, e.g.
        # https://teams.microsoft.com/meet/1234?p=abc#token=<TOKEN>
        # Preserve any existing fragment that may already be on the URL.
        base_url, separator, existing_fragment = self.meeting_url.partition("#")
        token_fragment = f"token={token}"
        if existing_fragment:
            new_fragment = f"{existing_fragment}&{token_fragment}"
        else:
            new_fragment = token_fragment

        obfuscated_token = f"{(token or '')[:6]}...{(token or '')[-6:]}"
        if existing_fragment:
            obfuscated_fragment = f"{existing_fragment}&token={obfuscated_token}"
        else:
            obfuscated_fragment = f"token={obfuscated_token}"

        logger.info(f"Attaching Teams bot identification token to meeting URL: {self.meeting_url} -> {base_url}#{obfuscated_fragment}")
        return f"{base_url}#{new_fragment}"

    def wait_for_page_url_to_stabilize(self):
        # We only do this if a disable light experience redirect occurred in the previous join attempt
        # We wait for the page url to stabilize because the disable light experience redirect may have caused the page to reload
        # If we don't wait then the reload may occur in the middle of our UI navigation which breaks things.
        if not self.had_disable_light_experience_redirect:
            return

        stable_period_seconds = 10
        max_wait_seconds = 60
        poll_interval_seconds = 1

        start_time = time.time()
        last_url = self.driver.current_url
        last_change_time = start_time
        logger.info(f"Waiting for page url to stabilize. Current url: {last_url}")

        while True:
            time.sleep(poll_interval_seconds)

            current_url = self.driver.current_url
            now = time.time()

            if current_url != last_url:
                logger.info(f"Page url changed: {last_url} -> {current_url}")
                last_url = current_url
                last_change_time = now

            if now - last_change_time >= stable_period_seconds:
                logger.info(f"Page url has been stable for {stable_period_seconds} seconds: {last_url}")
                return

            if now - start_time >= max_wait_seconds:
                logger.info(f"Page url did not stabilize within {max_wait_seconds} seconds. Proceeding with url: {last_url}")
                return

    # Returns nothing if succeeded, raises an exception if failed
    def attempt_to_join_meeting(self):
        self.failed_to_join_reason = None
        try:
            self.join_meeting()
        except UiUnsupportedMeetingTypeException:
            raise
        except Exception:
            # Teams can refuse the join while the bot is still in the pre-join screen, and then a later step fails.
            # Report the refusal instead of the step that failed.
            self.raise_if_streaming_meeting_join_refused("attempt_to_join_meeting")
            raise

    def join_meeting(self):
        threading.Thread(target=self.monitor_for_disable_light_experience_redirect, daemon=True).start()

        if self.teams_bot_login_is_available and self.teams_bot_login_should_be_used:
            self.login_to_microsoft_account_with_retries()

        self.driver.get(self.meeting_url_with_identification_token())

        self.driver.execute_cdp_cmd(
            "Browser.grantPermissions",
            {
                "origin": self.meeting_url,
                "permissions": [
                    "geolocation",
                    "audioCapture",
                    "displayCapture",
                    "videoCapture",
                ],
            },
        )

        self.wait_for_page_url_to_stabilize()

        self.fill_out_name_input()

        self.wiggle_mouse()

        self.turn_off_media_inputs()

        self.disable_video_effects()

        # Start polling the call state, purely for logging purposes
        self.start_call_state_poller()

        logger.info("Waiting for the Join now button...")
        join_button = self.locate_element(step="join_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, '[data-tid="prejoin-join-button"]')), wait_time_seconds=10)
        logger.info("Clicking the Join now button...")
        self.install_join_shield_bypass()
        self.click_element(join_button, "join_button")

        # Start polling participants
        self.start_participants_poller()

        # Wait for meeting to load and enable captions
        self.click_show_more_button()

        # Click the captions button
        self.click_captions_button()

        if not self.disable_incoming_video:
            self.set_layout(self.get_layout_to_select())

        if self.disable_incoming_video:
            self.disable_incoming_video_programatically_with_fallback_to_ui()

        self.ready_to_show_bot_image()

    def start_participants_poller(self):
        self.driver.execute_script("window.participantsPoller.start()")

    def start_call_state_poller(self):
        try:
            self.driver.execute_script("window.callStatePoller.start()")
        except Exception as e:
            logger.warning(f"Error starting call state poller: {e}")

    def disable_video_effects(self):
        if not (self.teams_bot_login_is_available and self.teams_bot_login_should_be_used):
            logger.info("Not disabling video effects because teams bot is not logged in.")
            return

        logger.info("Disabling video effects...")
        disable_video_effects_result = self.driver.execute_script("return window.callManager?.disableVideoEffects()")
        if disable_video_effects_result:
            logger.info("Video effects disabled programmatically")
        else:
            logger.error("Failed to disable video effects programmatically")

    def disable_incoming_video_programatically_with_fallback_to_ui(self):
        """Stop incoming video via window.callManager.disableIncomingVideo in the chromedriver payload,
        which uses the callTogglingService for signed-in bots and the callingScreenLayout context for
        anonymous bots, instead of clicking through the View menu.

        If the call fails or the state can't be verified, we fall back to driving the UI.
        """
        logger.info("Disabling incoming video programmatically")

        try:
            result = self.driver.execute_async_script(
                """
                const callback = arguments[arguments.length - 1];
                if (!window.callManager?.disableIncomingVideo) {
                    callback({ ok: false, error: 'window.callManager.disableIncomingVideo not available' });
                    return;
                }
                window.callManager.disableIncomingVideo()
                    .then(callback)
                    .catch((e) => callback({ ok: false, error: (e && e.message) ? e.message : String(e) }));
                """
            )
        except Exception as e:
            logger.warning(f"Error running disableIncomingVideo: {e}. Falling back to the UI.")
            self.disable_incoming_video_in_ui()
            return

        if not result or not result.get("ok"):
            logger.warning(f"Failed to disable incoming video programmatically: {result.get('error') if result else 'no result'}. Steps: {result.get('steps') if result else None}. Falling back to the UI.")
            self.disable_incoming_video_in_ui()
            return

        logger.info(f"Programmatic disable incoming video succeeded. Steps: {result.get('steps')}")

    def disable_incoming_video_in_ui(self):
        logger.info("Waiting for the view button...")
        view_button = self.locate_element(step="view_button", condition=EC.element_to_be_clickable((By.CSS_SELECTOR, "#view-mode-button, #custom-view-button")), wait_time_seconds=60)
        logger.info("Clicking the view button...")
        self.click_element(view_button, "disable_incoming_video:view_button")

        # Try to click the turn off incoming video button
        # If we can't find it, then look for the more options button and click it to reveal the turn off incoming video button
        num_attempts = 10
        logger.info("Waiting for the turn off incoming video button...")
        for attempt_index in range(num_attempts):
            try:
                turn_off_incoming_video_button = WebDriverWait(self.driver, 1).until(EC.element_to_be_clickable((By.CSS_SELECTOR, '#incoming-video-button, #toggle-incoming-video-button, [data-track-module-name="incomingVideoButton"]')))
                logger.info("Turn off incoming video button found")
                turn_off_incoming_video_button.click()
                return

            except (StaleElementReferenceException, ElementClickInterceptedException, ElementNotInteractableException, NoSuchElementException) as e:
                last_attempt_failed = attempt_index == num_attempts - 1
                if last_attempt_failed:
                    logger.error("Turn off incoming video button was unclickable with error {e} of type {type(e)}. Timed out. Raising UiCouldNotLocateElementException")
                    raise UiCouldNotLocateElementException("Turn off incoming video button was unclickable with error {e} of type {type(e)}. Timed out.", "disable_incoming_video:turn_off_incoming_video_button")

                logger.warning(f"Turn off incoming video button was unclickable with error {e} of type {type(e)}. Retrying. Attempt #{attempt_index}...")

            except TimeoutException as e:
                more_options_button = self.find_element_by_selector(By.CSS_SELECTOR, "#ViewModeMoreOptionsMenuControl-id")
                if more_options_button:
                    logger.info("Clicking the more options button...")
                    self.click_element(more_options_button, "disable_incoming_video:more_options_button")

                last_check_timed_out = attempt_index == num_attempts - 1
                if last_check_timed_out:
                    logger.info("Could not find turn off incoming video button. Timed out. Raising UiCouldNotLocateElementException")
                    raise UiCouldNotLocateElementException("Could not find turn off incoming video button. Timed out.", "disable_incoming_video:turn_off_incoming_video_button", e)
            except Exception as e:
                logger.info(f"Could not click turn off incoming video button. Unknown error {e} of type {type(e)}. Raising UiCouldNotLocateElementException")
                raise UiCouldNotLocateElementException("Could not click turn off incoming video button. Unknown error.", "disable_incoming_video:turn_off_incoming_video_button", e)

    def click_leave_button(self):
        logger.info("Waiting for the leave button")
        leave_button = WebDriverWait(self.driver, 6).until(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    '[data-inp="hangup-button"], #hangup-button',
                )
            )
        )

        logger.info("Clicking the leave button")
        leave_button.click()

    def click_cancel_join_button(self):
        logger.info("Waiting for the cancel button...")
        cancel_button = self.locate_element(step="cancel_button", condition=EC.presence_of_element_located((By.CSS_SELECTOR, '[data-tid="prejoin-cancel-button"]')), wait_time_seconds=10)
        logger.info("Clicking the cancel button...")
        self.click_element(cancel_button, "cancel_button")
        # You need to wait a bit after canceling because we close the browser immediately after this.
        # If you close the browser immediately, then teams will not show them as leaving
        time.sleep(1)

    def login_to_microsoft_account_with_retries(self):
        # Blanket guard against transient errors on Microsoft's side
        num_attempts = int(os.getenv("MAX_RETRIES_FOR_BOT_MICROSOFT_LOGIN", "3"))
        for attempt_index in range(num_attempts):
            try:
                self.login_to_microsoft_account()
                return
            except UiLoginAttemptFailedException as e:
                last_attempt = attempt_index == num_attempts - 1
                if last_attempt:
                    raise e
                logger.warning(f"Error logging in to Microsoft account. Clearing cookies and retrying... Attempts remaining: {num_attempts - attempt_index - 1}")
                self.driver.delete_all_cookies()

    def login_to_microsoft_account(self):
        credentials = self.fetch_teams_bot_login_credentials_callback()

        if not credentials:
            raise UiLoginAttemptFailedException("Teams bot login credentials are not available", "login_to_microsoft_account")

        logger.info("Navigate to login screen")
        self.driver.get("https://www.office.com/login")

        logger.info("Waiting for the username input...")
        username_input = self.locate_element(step="username_input", condition=EC.presence_of_element_located((By.CSS_SELECTOR, 'input[name="loginfmt"]')), wait_time_seconds=10)
        logger.info("Filling in the username...")
        username_input.send_keys(credentials["username"])

        time.sleep(1)

        logger.info("Looking for next button...")
        next_button = self.locate_element(step="next_button", condition=EC.element_to_be_clickable((By.CSS_SELECTOR, 'input[type="submit"]')), wait_time_seconds=10)
        logger.info("Clicking the next button...")
        self.click_element(next_button, "next_button")

        time.sleep(1)

        logger.info("Waiting for the password input...")
        # Verify that the password input is filled in. If it is not, try again several times
        num_password_attempts = 5
        password_filled_in = False
        for password_attempt_index in range(num_password_attempts):
            try:
                password_input = self.locate_element(step="password_input", condition=EC.element_to_be_clickable((By.CSS_SELECTOR, 'input[name="passwd"]')), wait_time_seconds=10)
            except UiCouldNotLocateElementException as e:
                # If we see the incorrect username error, then we should raise a more specific exception
                if self.find_element_by_selector(By.ID, "usernameError"):
                    logger.info("Incorrect username element found. Raising UiLoginAttemptFailedException")
                    raise UiLoginAttemptFailedException("Incorrect username", "login_to_microsoft_account")
                raise e

            logger.info(f"Filling in the password (attempt {password_attempt_index + 1}/{num_password_attempts})...")
            password_input.send_keys(credentials["password"])
            time.sleep(1)
            filled_value = password_input.get_attribute("value") or ""
            if filled_value == credentials["password"]:
                logger.info("Password input filled in successfully")
                password_filled_in = True
                break

            logger.warning(f"Password input was not filled in correctly (got {len(filled_value)} characters, expected {len(credentials['password'])}). Retrying...")
            try:
                password_input.clear()
            except Exception as e:
                logger.warning(f"Error clearing password input: {e}")
            time.sleep(1)

        if not password_filled_in:
            logger.warning("Failed to fill in the password input after multiple attempts.")

        time.sleep(1)

        logger.info("Looking for sign in button...")
        signin_button = self.locate_element(step="signin_button", condition=EC.element_to_be_clickable((By.CSS_SELECTOR, 'input[type="submit"]')), wait_time_seconds=10)
        logger.info("Clicking the sign in button...")
        # Get the current page url
        url_before_signin = self.driver.current_url
        self.click_element(signin_button, "signin_button")

        logger.info("Login attempted, waiting for redirect...")
        ## Wait until the url changes to something other than the login page or too much time has passed
        start_waiting_at = time.time()
        while self.driver.current_url == url_before_signin:
            time.sleep(1)
            if time.time() - start_waiting_at > 60:
                logger.info("Login timed out, redirecting to meeting page")
                # TODO Replace with error message for login failed
                break

        logger.info(f"Redirected to {self.driver.current_url}")

        # If we see the incorrect password error, then we should raise an exception
        incorrect_password_element = self.find_element_by_selector(By.XPATH, '//*[contains(text(), "Your account or password is incorrect")]')
        if incorrect_password_element:
            logger.info("Incorrect password. Raising UiLoginAttemptFailedException")
            raise UiLoginAttemptFailedException("Incorrect password", "login_to_microsoft_account")

        logger.info("Login completed, redirecting to meeting page")
