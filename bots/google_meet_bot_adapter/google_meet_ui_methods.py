import hashlib
import json
import logging
import os
import random
import subprocess
import time
from urllib.parse import quote, urlparse

import redis
import requests
from django.conf import settings
from selenium.common.exceptions import ElementNotInteractableException, NoSuchElementException, StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from bots.bot_sso_utils import GOOGLE_MEET_SIGN_IN_SESSION_COOKIE_NAME, get_bot_login_for_google_meet_sign_in_session, get_google_meet_set_cookie_url, get_google_meet_sign_in_session_cookie_cdp_params
from bots.google_meet_bot_adapter.okta_authenticator import OktaAuthenticator, OktaSessionError
from bots.models import RecordingViews
from bots.utils import mask_url_query_param_values
from bots.web_bot_adapter.ui_methods import UiCouldNotClickElementException, UiCouldNotJoinMeetingWaitingForHostException, UiCouldNotJoinMeetingWaitingRoomTimeoutException, UiCouldNotLocateElementException, UiLoginAttemptFailedException, UiLoginRequiredException, UiMeetingNotFoundException, UiRequestToJoinDeniedException, UiRetryableExpectedException

from .mocap_manager import MocapManager

logger = logging.getLogger(__name__)


class UiGoogleBlockingUsException(UiRetryableExpectedException):
    def __init__(self, message, step=None, inner_exception=None):
        super().__init__(message, step, inner_exception)


class UiGoogleWrongAudioConfigurationException(UiRetryableExpectedException):
    def __init__(self, message, step=None, inner_exception=None):
        super().__init__(message, step, inner_exception)


class UiMocapSequenceNotAvailableException(UiRetryableExpectedException):
    def __init__(self, message, step=None, inner_exception=None):
        super().__init__(message, step, inner_exception)


class GoogleMeetUIMethods:
    def locate_element(self, step, condition, wait_time_seconds=60):
        try:
            element = WebDriverWait(self.driver, wait_time_seconds).until(condition)
            return element
        except Exception as e:
            # Take screenshot when any exception occurs
            logger.warning(f"Exception raised in locate_element for {step}. Exception type = {type(e)}")
            raise UiCouldNotLocateElementException(f"Exception raised in locate_element for {step}", step, e)

    def find_element_by_selector(self, selector_type, selector):
        try:
            return self.driver.find_element(selector_type, selector)
        except NoSuchElementException:
            return None
        except Exception as e:
            logger.warning(f"Unknown error occurred in find_element_by_selector. Exception type = {type(e)}")
            return None

    def click_element_and_handle_blocking_elements(self, element, step):
        num_attempts = 30

        for attempt_index in range(num_attempts):
            try:
                self.click_element(element, step)
                return
            except UiCouldNotClickElementException as e:
                logger.warning(f"Error occurred when clicking element for step {step}, will click any blocking elements and retry the click")
                self.click_others_may_see_your_meeting_differently_button(step)
                last_attempt = attempt_index == num_attempts - 1
                if last_attempt:
                    raise e

    # Do it via javascript to avoid the element not being interactable exception
    def click_element_forcefully(self, element, step):
        try:
            self.driver.execute_script("arguments[0].click();", element)
        except Exception as e:
            logger.warning(f"Error occurred when forcefully clicking element for step {step}, will retry")
            raise UiCouldNotClickElementException("Error occurred when forcefully clicking element", step, e)

    def click_element(self, element, step):
        try:
            element.click()
        except Exception as e:
            logger.warning(f"Error occurred when clicking element for step {step}, will retry. Exception class name was {e.__class__.__name__}")
            raise UiCouldNotClickElementException("Error occurred when clicking element", step, e)

    def click_element_with_fallback_to_forceful_click(self, element, step):
        try:
            self.click_element(element, step)
        except UiCouldNotClickElementException as e:
            if isinstance(e.inner_exception, ElementNotInteractableException):
                logger.warning(f"Element was not interactable for step {step}, falling back to forceful click")
                self.click_element_forcefully(element, step)
            else:
                raise

    # If the meeting you're about to join is being recorded, gmeet makes you click an additional button after you're admitted to the meeting
    def click_this_meeting_is_being_recorded_join_now_button(self, step):
        this_meeting_is_being_recorded_join_now_button = self.find_element_by_selector(By.XPATH, '//button[.//span[text()="Join now"]]')
        if this_meeting_is_being_recorded_join_now_button:
            logger.info("Clicking this_meeting_is_being_recorded_join_now_button")
            self.click_element(this_meeting_is_being_recorded_join_now_button, step)
            return

        this_meeting_is_being_captured_join_button = self.find_element_by_selector(By.XPATH, '//div[@role="alertdialog"]//button[@data-mdc-dialog-action="ok"][.//span[text()="Join"]]')
        if this_meeting_is_being_captured_join_button:
            logger.info("Clicking this_meeting_is_being_captured_join_button")
            self.click_element_forcefully(this_meeting_is_being_captured_join_button, step)

    # Some modal that google put up
    def click_others_may_see_your_meeting_differently_button(self, step):
        others_may_see_your_meeting_differently_button = self.find_element_by_selector(By.XPATH, '//button[.//span[text()="Got it"]]')
        if others_may_see_your_meeting_differently_button:
            logger.info("Clicking others_may_see_your_meeting_differently_button")
            self.click_element_forcefully(others_may_see_your_meeting_differently_button, step)

    def find_blocked_element(self):
        return self.find_element_by_selector(By.XPATH, '//*[contains(text(), "You can\'t join this video call") or contains(text(), "There is a problem connecting to this video call")]')

    # Some meetings show a "Continue as guest" / "Sign in with Google" screen before the name input
    def look_for_continue_as_guest_button(self, step):
        continue_as_guest_button = self.find_element_by_selector(By.XPATH, '//button[contains(., "Continue as guest")] | //div[@role="button"][contains(., "Continue as guest")]')
        if not continue_as_guest_button:
            return

        if not hasattr(self, "continue_as_guest_button_last_clicked_at"):
            self.continue_as_guest_button_last_clicked_at = None

        # The page takes a moment to transition after clicking, so don't click again while that's happening
        if self.continue_as_guest_button_last_clicked_at and time.time() - self.continue_as_guest_button_last_clicked_at < 10:
            return

        logger.info("Clicking continue_as_guest_button")
        if self.ui_interaction_mode == "humanized":
            self.humanized_navigate_to_and_click_element(continue_as_guest_button)
        else:
            self.click_element_with_fallback_to_forceful_click(continue_as_guest_button, step)
        self.continue_as_guest_button_last_clicked_at = time.time()

    def look_for_blocked_element(self, step):
        cannot_join_element = self.find_blocked_element()
        if cannot_join_element:
            # This means google is blocking us for whatever reason, but we can retry
            element_text = cannot_join_element.text

            # We need to track how many times this has happened so far.
            self.number_of_times_blocked_by_google += 1

            # If we have the ability to login, but we aren't using it, then we should raise an error that login is required.
            # Logging in will get us unblocked.
            if self.google_meet_bot_login_is_available and not self.google_meet_bot_login_should_be_used:
                if self.number_of_times_blocked_by_google > 1:
                    logger.warning("Google is blocking us for whatever reason and we have the ability to login but we aren't using it, so we should raise a UiLoginRequiredException. Logging in will get us unblocked.")
                    raise UiLoginRequiredException("Login required to get around blocking", step)
                logger.warning(f"Google is blocking us for whatever reason and we have the ability to login. So far it has only happened {self.number_of_times_blocked_by_google} times, so we will simply retry.")

            logger.warning(f"Google is blocking us for whatever reason, but we can retry. Element text: '{element_text}'. Raising UiGoogleBlockingUsException")
            raise UiGoogleBlockingUsException("You can't join this video call", step)

    def look_for_login_required_element(self, step):
        login_required_element = self.find_element_by_selector(By.XPATH, '//h1[contains(., "Sign in")]/parent::*[.//*[contains(text(), "your Google Account")]]')
        if login_required_element:
            logger.warning("Login required. Raising UiLoginRequiredException")
            raise UiLoginRequiredException("Login required", step)

    def look_for_denied_your_request_element(self, step):
        # Google Meet inconsistently uses "in the call" / "on the call" and "denied" / "has denied",
        # so we match against every combination.
        actively_denied_texts = [f"Someone {preposition} the call {verb} your request to join" for preposition in ("in", "on") for verb in ("denied", "has denied")]
        no_one_responded_texts = [f"No one {verb} to your request to join the call" for verb in ("responded", "has responded")]
        left_meeting_texts = ["You left the meeting"]

        all_texts = actively_denied_texts + no_one_responded_texts + left_meeting_texts
        denied_your_request_element = self.find_element_by_selector(
            By.XPATH,
            "//*[" + " or ".join(f'contains(text(), "{text}")' for text in all_texts) + "]",
        )
        if not denied_your_request_element:
            return

        element_text = denied_your_request_element.text

        if any(text in element_text for text in actively_denied_texts):
            logger.warning("Someone in the call actively denied our request to join. Raising UiRequestToJoinDeniedException")
            raise UiRequestToJoinDeniedException("Someone in the call denied your request to join", step)
        elif any(text in element_text for text in no_one_responded_texts):
            logger.warning("No one responded to our request to join (timeout). Raising UiRequestToJoinDeniedException")
            raise UiRequestToJoinDeniedException("No one responded to your request to join the call", step)
        else:  # "You left the meeting"
            logger.warning("Saw 'You left the meeting' element. Happens if someone actively denied our request to join. Raising UiRequestToJoinDeniedException")
            raise UiRequestToJoinDeniedException("You left the meeting", step)

    def look_for_asking_to_be_let_in_element_after_waiting_period_expired(self, step):
        asking_to_be_let_in_element = self.find_element_by_selector(
            By.XPATH,
            '//*[contains(text(), "Asking to be let in")]',
        )
        if asking_to_be_let_in_element:
            logger.warning("Bot was not let in after waiting period expired. Raising UiRequestToJoinDeniedException")
            raise UiRequestToJoinDeniedException("Bot was not let in after waiting period expired", step)

    def check_if_in_waiting_room(self, step):
        if self.sent_bot_put_in_waiting_room_message:
            return

        try:
            in_waiting_room = self.driver.execute_script("return window.userManager?.currentUserIsInWaitingRoom() ?? false;")
        except Exception as e:
            logger.info(f"Could not check participant roster for waiting room status: {e}")
            return

        if in_waiting_room:
            self.send_bot_put_in_waiting_room_message()

    def check_if_waiting_room_timeout_exceeded(self, waiting_room_timeout_started_at, step):
        waiting_room_timeout_exceeded = time.time() - waiting_room_timeout_started_at > self.automatic_leave_configuration.waiting_room_timeout_seconds
        if waiting_room_timeout_exceeded:
            # If there is more than one participant in the meeting, then the bot was just let in and we should not timeout
            if len(self.participants_info) > 1:
                logger.warning("Waiting room timeout exceeded, but there is more than one participant in the meeting. Not aborting join attempt.")
                return
            self.abort_join_attempt()
            logger.warning("Waiting room timeout exceeded. Raising UiCouldNotJoinMeetingWaitingRoomTimeoutException")
            raise UiCouldNotJoinMeetingWaitingRoomTimeoutException("Waiting room timeout exceeded", step)

    def turn_off_media_inputs(self):
        logger.info("Waiting for the microphone button...")
        MICROPHONE_BUTTON_SELECTOR = 'div[aria-label="Turn off microphone"], button[aria-label="Turn off microphone"]'
        MICROPHONE_BUTTON_ON_SELECTOR = 'div[aria-label="Turn on microphone"], button[aria-label="Turn on microphone"]'

        CAMERA_BUTTON_SELECTOR = 'div[aria-label="Turn off camera"], button[aria-label="Turn off camera"]'
        CAMERA_BUTTON_ON_SELECTOR = 'div[aria-label="Turn on camera"], button[aria-label="Turn on camera"]'

        for attempt in range(5):
            microphone_button = self.locate_element(
                step="turn_off_microphone_button",
                condition=EC.element_to_be_clickable((By.CSS_SELECTOR, MICROPHONE_BUTTON_SELECTOR)),
                wait_time_seconds=6,
            )
            logger.info("Clicking the microphone button...")
            if self.ui_interaction_mode == "humanized":
                self.humanized_navigate_to_and_click_element(microphone_button)
            else:
                self.click_element(microphone_button, "turn_off_microphone_button")

            # Wait for confirmation that microphone is off
            try:
                self.locate_element(
                    step="wait_for_microphone_to_be_off",
                    condition=EC.element_to_be_clickable((By.CSS_SELECTOR, MICROPHONE_BUTTON_ON_SELECTOR)),
                    wait_time_seconds=2,
                )
                break
            except:
                logger.warning("Microphone button did not seem to be turned off. Retrying...")

        for attempt in range(5):
            logger.info("Waiting for the camera button...")
            camera_button = self.locate_element(
                step="turn_off_camera_button",
                condition=EC.element_to_be_clickable((By.CSS_SELECTOR, CAMERA_BUTTON_SELECTOR)),
                wait_time_seconds=6,
            )
            logger.info("Clicking the camera button...")
            if self.ui_interaction_mode == "humanized":
                self.humanized_navigate_to_and_click_element(camera_button)
            else:
                self.click_element(camera_button, "turn_off_camera_button")

            # Wait for confirmation that camera is off
            try:
                self.locate_element(
                    step="wait_for_camera_to_be_off",
                    condition=EC.element_to_be_clickable((By.CSS_SELECTOR, CAMERA_BUTTON_ON_SELECTOR)),
                    wait_time_seconds=2,
                )
                break
            except:
                logger.warning("Camera button did not seem to be turned off. Retrying...")

    def join_now_button_selector(self):
        return '//button[.//span[text()="Ask to join" or text()="Ask to join anyway" or text()="Join now" or text()="Join the call now" or text()="Join anyway" or text()="Join here too"]]'

    def check_for_failed_logged_in_bot_attempt(self):
        if not self.google_meet_bot_login_session:
            return
        logger.warning("Bot attempted to login, but name input is present, so the bot was not logged in. Raising UiLoginAttemptFailedException")
        raise UiLoginAttemptFailedException("Bot attempted to login, but name input is present, so the bot was not logged in.", "name_input")

    def join_now_button_is_present(self):
        join_button = self.find_element_by_selector(By.XPATH, self.join_now_button_selector())
        if join_button:
            return True
        return False

    def retrieve_name_input_element(self):
        return WebDriverWait(self.driver, 1).until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'input[type="text"][aria-label="Your name"], input[type="text"][aria-label="Enter your name"]')))

    UNSHIFTED_PUNCTUATION = {
        "-": "minus",
        "=": "equal",
        "[": "bracketleft",
        "]": "bracketright",
        "\\": "backslash",
        ";": "semicolon",
        "'": "apostrophe",
        ",": "comma",
        ".": "period",
        "/": "slash",
        "`": "grave",
    }

    SHIFTED_PUNCTUATION = {
        "~": "grave",
        "!": "1",
        "@": "2",
        "#": "3",
        "$": "4",
        "%": "5",
        "^": "6",
        "&": "7",
        "*": "8",
        "(": "9",
        ")": "0",
        "_": "minus",
        "+": "equal",
        "{": "bracketleft",
        "}": "bracketright",
        "|": "backslash",
        ":": "semicolon",
        '"': "apostrophe",
        "<": "comma",
        ">": "period",
        "?": "slash",
    }

    def _x11_type_char(self, char):
        needs_shift = char.isupper() or char in self.SHIFTED_PUNCTUATION

        if char in self.SHIFTED_PUNCTUATION:
            base = self.SHIFTED_PUNCTUATION[char]
        elif char in self.UNSHIFTED_PUNCTUATION:
            base = self.UNSHIFTED_PUNCTUATION[char]
        elif char.isupper():
            base = char.lower()
        else:
            base = char

        if needs_shift:
            self.x11_input.key_press("Shift")
        self.x11_input.key_press(base)
        self.x11_input.key_release(base)
        if needs_shift:
            self.x11_input.key_release("Shift")

    def human_type(self, text):
        self.ensure_x11_input()

        for i, char in enumerate(text):
            if i == 0:
                time.sleep(random.uniform(0.15, 0.35))

            self._x11_type_char(char)

            time.sleep(random.uniform(0.24, 0.48))

    def human_copy_and_paste(self, text):
        self.ensure_x11_input()

        subprocess.run(
            ["xclip", "-selection", "clipboard"],
            input=text.encode("utf-8"),
            check=True,
        )

        time.sleep(random.uniform(0.15, 0.35))

        self.x11_input.key_press("Control")
        self.x11_input.key_press("v")
        self.x11_input.key_release("v")
        self.x11_input.key_release("Control")

    def ensure_x11_input(self):
        if not hasattr(self, "x11_input"):
            from bots.web_bot_adapter.x11_input import X11Input

            self.x11_input = X11Input()

    def ensure_mocap_manager(self):
        if not hasattr(self, "mocap_manager"):
            self.mocap_manager = MocapManager(video_frame_size=self.video_frame_size)

    def _measure_clickable_rect(self, element):
        metrics = self.driver.execute_script(
            """
            const el = arguments[0];
            const r = el.getBoundingClientRect();
            return {
                left: r.left,
                top: r.top,
                width: r.width,
                height: r.height,
                screenX: window.screenX,
                screenY: window.screenY,
                dpr: window.devicePixelRatio || 1
            };
            """,
            element,
        )

        if not metrics:
            raise RuntimeError("No metrics returned from execute_script")

        left = float(metrics["left"])
        top = float(metrics["top"])
        width = float(metrics["width"])
        height = float(metrics["height"])
        screen_x = float(metrics["screenX"])
        screen_y = float(metrics["screenY"])
        dpr = float(metrics["dpr"])

        if width <= 0 or height <= 0:
            logger.warning(f"Element has invalid size: {width}x{height}")
            return None

        # Clickable rect: half the width and half the height, centered
        inset_x = 0
        inset_y = 0
        clickable_css_left = left + inset_x
        clickable_css_right = left + width - inset_x
        clickable_css_top = top + inset_y
        clickable_css_bottom = top + height - inset_y

        rect_left = int(round((screen_x + clickable_css_left) * dpr))
        rect_top = int(round((screen_y + clickable_css_top) * dpr))
        rect_right = int(round((screen_x + clickable_css_right) * dpr))
        rect_bottom = int(round((screen_y + clickable_css_bottom) * dpr))

        return rect_left, rect_top, rect_right, rect_bottom, screen_x, screen_y, dpr

    def _is_element_at_monitor_point(self, element, monitor_x, monitor_y, screen_x, screen_y, dpr):
        return self.driver.execute_script(
            """
            var el = document.elementFromPoint(arguments[0], arguments[1]);
            var expected = arguments[2];
            return !!el && (el === expected || expected.contains(el));
            """,
            monitor_x / dpr - screen_x,
            monitor_y / dpr - screen_y,
            element,
        )

    def _get_pointer_position(self):
        ptr = self.x11_input.root.query_pointer()._data
        return int(ptr["root_x"]), int(ptr["root_y"])

    def humanized_navigate_to_and_click_element(self, element, fallback_to_forceful_click_for_zero_size_element=False, verify_element_under_mouse_before_click=False):
        self.ensure_x11_input()
        self.ensure_mocap_manager()

        seq = None
        num_seq_attempts = 10
        for attempt in range(num_seq_attempts):
            # The mouse may have moved in a previous attempt, so re-read its position each time
            current_x, current_y = self._get_pointer_position()

            # The element can move between attempts (e.g. while the page is still transitioning), so re-measure it each time
            clickable_rect = self._measure_clickable_rect(element)
            if clickable_rect is None:
                if fallback_to_forceful_click_for_zero_size_element:
                    logger.warning("Element has zero size. Falling back to forceful click.")
                    self.click_element_forcefully(element, "humanized_navigate_to_and_click_element:zero_size_fallback")
                    return
                raise RuntimeError("Element has invalid size")
            rect_left, rect_top, rect_right, rect_bottom, screen_x, screen_y, dpr = clickable_rect
            logger.info(f"humanized interaction: mouse at ({current_x},{current_y}), clickable rect [({rect_left},{rect_top})-({rect_right},{rect_bottom})]")

            seq = self.mocap_manager.find_random_sequence_landing_in_rect(current_x, current_y, rect_left, rect_top, rect_right, rect_bottom)

            # If we have hit dead ends 2 times in the past, we will stretch the mocap path to fit the desired endpoint
            if self.number_of_times_mocap_sequence_not_available > 1 and seq is None:
                logger.warning(f"No mocap sequence lands inside clickable rect from ({current_x},{current_y}) to [({rect_left},{rect_top})-({rect_right},{rect_bottom})]. Stretching and rotating the mocap path to fit the desired endpoint.")
                seq = self.mocap_manager.find_random_sequence_landing_in_rect_with_stretch_and_rotation_allowed(current_x, current_y, rect_left, rect_top, rect_right, rect_bottom)

            if seq is None:
                self.number_of_times_mocap_sequence_not_available += 1
                # This will trigger a retry
                raise UiMocapSequenceNotAvailableException(f"No mocap sequence lands inside clickable rect from ({current_x},{current_y}) to [({rect_left},{rect_top})-({rect_right},{rect_bottom})]")

            endpoint_monitor_x = current_x + seq.total_dx
            endpoint_monitor_y = current_y + seq.total_dy

            if not self._is_element_at_monitor_point(element, endpoint_monitor_x, endpoint_monitor_y, screen_x, screen_y, dpr):
                logger.info(f"humanized interaction: predicted endpoint ({endpoint_monitor_x},{endpoint_monitor_y}) not on target element, retrying (attempt {attempt + 1}/{num_seq_attempts})")
                continue

            logger.info(f"humanized interaction: selected sequence with {len(seq.movements)} movements, total_dx={seq.total_dx}, total_dy={seq.total_dy}")

            for move in seq.movements:
                dt = move.get("dt", 0)
                if dt > 0:
                    time.sleep(dt)
                dx = move.get("dx", 0)
                dy = move.get("dy", 0)
                if dx or dy:
                    self.x11_input.move_rel(dx, dy)

            if seq.click_down_dt > 0:
                time.sleep(seq.click_down_dt)

            if not verify_element_under_mouse_before_click:
                break

            # The page can change while the mouse is moving (layout shift, overlay appearing), and the mouse may not
            # end up exactly where predicted. So right before clicking, confirm the element is under the actual mouse position.
            actual_x, actual_y = self._get_pointer_position()
            if self._is_element_at_monitor_point(element, actual_x, actual_y, screen_x, screen_y, dpr):
                break

            logger.info(f"humanized interaction: after moving, mouse at ({actual_x},{actual_y}) is not on target element, retrying (attempt {attempt + 1}/{num_seq_attempts})")
        else:
            self.send_screenshot_and_mhtml_file_message()
            raise RuntimeError(f"Could not land mouse on target element after {num_seq_attempts} attempts")

        self.x11_input.button_press("left")

        if seq.click_up_dt > 0:
            time.sleep(seq.click_up_dt)
        self.x11_input.button_release("left")

    def fill_out_name_input(self):
        num_attempts_to_look_for_name_input = 30
        logger.info("Waiting for the name input field...")
        for attempt_to_look_for_name_input_index in range(num_attempts_to_look_for_name_input):
            try:
                name_input = self.retrieve_name_input_element()
                self.check_for_failed_logged_in_bot_attempt()
                logger.info("name input found")
                if self.ui_interaction_mode == "humanized":
                    self.humanized_navigate_to_and_click_element(name_input, verify_element_under_mouse_before_click=True)
                    logger.info("Name input clicked")
                    self.human_copy_and_paste(self.display_name)
                    logger.info("Name input filled out")
                else:
                    name_input.send_keys(self.display_name)
                return
            except TimeoutException as e:
                last_check_timed_out = attempt_to_look_for_name_input_index == num_attempts_to_look_for_name_input - 1

                if not self.google_meet_bot_login_session and not last_check_timed_out and self.find_blocked_element():
                    logger.warning("Google is blocking us at the name input step and the bot is not signed in. Reloading the meeting URL.")
                    self.driver.get(self.meeting_url)
                    continue

                self.look_for_blocked_element("name_input")
                self.look_for_login_required_element("name_input")
                self.look_for_continue_as_guest_button("name_input")
                self.check_if_meeting_is_found()

                if self.google_meet_bot_login_session and self.join_now_button_is_present():
                    logger.info("This is a signed in bot and name input is not present but the join now button is present. Assuming name input is not present because we don't need to fill it out, so returning.")
                    return

                if last_check_timed_out:
                    logger.warning("Could not find name input. Timed out. Raising UiCouldNotLocateElementException")
                    raise UiCouldNotLocateElementException("Could not find name input. Timed out.", "name_input", e)

            except (ElementNotInteractableException, StaleElementReferenceException) as e:
                logger.warning(f"Name input is not interactable or stale. Exception type: {type(e)}. Going to try again.")
                last_check_non_interactable_or_stale = attempt_to_look_for_name_input_index == num_attempts_to_look_for_name_input - 1
                if last_check_non_interactable_or_stale:
                    logger.warning(f"Could not find name input. Non interactable or stale. Exception type: {type(e)}. Raising UiCouldNotLocateElementException")
                    raise UiCouldNotLocateElementException("Could not find name input. Non interactable or stale.", "name_input", e)

            except UiLoginAttemptFailedException as e:
                raise e

            except Exception as e:
                logger.warning(f"Could not find name input. Unknown error {e} of type {type(e)}. Raising UiCouldNotLocateElementException")
                raise UiCouldNotLocateElementException("Could not find name input. Unknown error.", "name_input", e)

    def enable_captions_via_keyboard_shortcut(self, captions_button):
        if captions_button.get_attribute("aria-pressed") == "true":
            logger.info("Captions and translation button is already pressed, captions are already enabled")
            return
        logger.info("Found 'Captions and translation' variant of captions button. Pressing 'c' to enable captions...")
        self.ensure_x11_input()
        num_attempts = 2
        wait_seconds_per_attempt = 15
        for attempt_index in range(num_attempts):
            logger.info(f"Pressing 'c' to enable captions (attempt {attempt_index + 1} of {num_attempts})...")
            self.x11_input.key_press("c")
            self.x11_input.key_release("c")
            logger.info("Waiting for captions to be enabled...")
            try:
                WebDriverWait(self.driver, wait_seconds_per_attempt).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'button[aria-label="Captions and translation"][aria-pressed="true"]')))
                logger.info("Confirmed captions were enabled")
                return
            except TimeoutException as e:
                if attempt_index == num_attempts - 1:
                    logger.warning(f"Captions were not enabled within {wait_seconds_per_attempt} seconds after pressing 'c' {num_attempts} times. Raising UiCouldNotLocateElementException")
                    raise UiCouldNotLocateElementException(f"Captions were not enabled after pressing 'c' {num_attempts} times.", "enable_captions_via_keyboard_shortcut", e)
                logger.warning(f"Captions were not enabled within {wait_seconds_per_attempt} seconds after pressing 'c'. Trying again...")

    def click_captions_button(self):
        num_attempts_to_look_for_captions_button = self.automatic_leave_configuration.waiting_room_timeout_seconds * 2
        logger.info("Waiting for captions button...")
        waiting_room_timeout_started_at = time.time()
        for attempt_to_look_for_captions_button_index in range(num_attempts_to_look_for_captions_button):
            try:
                captions_button = WebDriverWait(self.driver, 1).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'button[aria-label="Turn on captions"], button[aria-label="Captions and translation"]')))
                logger.info("Captions button found")
                if captions_button.get_attribute("aria-label") == "Captions and translation":
                    self.enable_captions_via_keyboard_shortcut(captions_button)
                    return
                self.click_element(captions_button, "click_captions_button")
                logger.info("Waiting for captions to be enabled...")
                WebDriverWait(self.driver, 5).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'button[aria-label="Turn off captions"]')))
                logger.info("Confirmed captions were enabled")
                return
            except UiCouldNotClickElementException as e:
                self.click_this_meeting_is_being_recorded_join_now_button("click_captions_button")
                self.click_others_may_see_your_meeting_differently_button("click_captions_button")
                last_check_could_not_click_element = attempt_to_look_for_captions_button_index == num_attempts_to_look_for_captions_button - 1
                if last_check_could_not_click_element:
                    logger.warning("Could not click captions button. Raising UiCouldNotClickElementException")
                    raise e
            except TimeoutException as e:
                self.look_for_blocked_element("click_captions_button")
                self.look_for_denied_your_request_element("click_captions_button")
                self.click_this_meeting_is_being_recorded_join_now_button("click_captions_button")
                self.click_others_may_see_your_meeting_differently_button("click_captions_button")
                self.check_if_in_waiting_room("click_captions_button")
                self.check_if_waiting_room_timeout_exceeded(waiting_room_timeout_started_at, "click_captions_button")

                last_check_timed_out = attempt_to_look_for_captions_button_index == num_attempts_to_look_for_captions_button - 1
                if last_check_timed_out:
                    self.look_for_asking_to_be_let_in_element_after_waiting_period_expired("click_captions_button")

                    logger.warning("Could not find captions button. Timed out. Raising UiCouldNotLocateElementException")
                    raise UiCouldNotLocateElementException(
                        "Could not find captions button. Timed out.",
                        "click_captions_button",
                        e,
                    )

            except Exception as e:
                logger.warning(f"Could not find captions button. Unknown error {e} of type {type(e)}. Raising UiCouldNotLocateElementException")
                raise UiCouldNotLocateElementException(
                    "Could not find captions button. Unknown error.",
                    "click_captions_button",
                    e,
                )

    def check_if_meeting_is_found(self):
        meeting_not_found_texts = [
            "Check your meeting code",
            "Invalid video call name",
            "Your meeting code has expired",
            "The meeting code you entered doesn’t work",
            "The meeting code that you entered doesn’t work",
        ]
        meeting_not_found_xpath = "//*[" + " or ".join(f'contains(text(), "{text}")' for text in meeting_not_found_texts) + "]"
        meeting_not_found_element = self.find_element_by_selector(By.XPATH, meeting_not_found_xpath)
        if meeting_not_found_element:
            logger.warning("Meeting not found. Raising UiMeetingNotFoundException")
            raise UiMeetingNotFoundException("Meeting not found", "check_if_meeting_is_found")

    def wait_for_host_if_needed(self):
        host_element = self.find_element_by_selector(By.XPATH, '//*[contains(text(), "Waiting for the host to join")]')
        if host_element:
            # Wait for up to n seconds for the host to join
            wait_time_seconds = self.automatic_leave_configuration.wait_for_host_to_start_meeting_timeout_seconds
            logger.info(f"We must wait for the host to join before we can join the meeting. Waiting for {wait_time_seconds} seconds...")
            try:
                WebDriverWait(self.driver, wait_time_seconds).until(EC.invisibility_of_element_located((By.XPATH, '//*[contains(text(), "Waiting for the host to join")]')))
            except TimeoutException:
                logger.warning("Host did not join the meeting in time. Raising UiCouldNotJoinMeetingWaitingForHostException")
                raise UiCouldNotJoinMeetingWaitingForHostException("Host did not join the meeting in time", "wait_for_host_if_needed")

    def get_layout_to_select(self):
        if self.recording_view == RecordingViews.SPEAKER_VIEW:
            return "sidebar"
        elif self.recording_view == RecordingViews.GALLERY_VIEW:
            return "tiled"
        elif self.recording_view == RecordingViews.SPEAKER_VIEW_NO_SIDEBAR:
            return "spotlight"
        else:
            return "sidebar"

    def turn_off_reactions(self):
        try:
            self.attempt_to_turn_off_reactions()
        except Exception as e:
            logger.warning(f"Error turning off reactions: {e}")

    def attempt_to_turn_off_reactions(self):
        logger.info("Attempting to turn off reactions")
        logger.info("Waiting for the more options button...")
        MORE_OPTIONS_BUTTON_SELECTOR = 'button[jsname="NakZHc"][aria-label="More options"]'
        more_options_button = self.locate_element(
            step="more_options_button_for_language_selection",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, MORE_OPTIONS_BUTTON_SELECTOR)),
            wait_time_seconds=6,
        )
        logger.info("Clicking the more options button...")
        self.click_element(more_options_button, "more_options_button")

        logger.info("Waiting for the settings list item...")
        settings_list_item = self.locate_element(
            step="settings_list_item",
            condition=EC.presence_of_element_located((By.XPATH, '//li[.//span[text()="Settings"]]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the settings list item...")
        self.click_element(settings_list_item, "settings_list_item")

        logger.info("Waiting for the reactions tab...")
        self.locate_element(
            step="reactions_tab",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, 'button[aria-label="Reactions"]')),
            wait_time_seconds=6,
        )

        # Use javascript to click the reactions button
        self.driver.execute_script("document.querySelector('button[aria-label=\"Show reactions from others\"]').click();")

        logger.info("Waiting for the close button")
        close_button = self.locate_element(
            step="close_button_for_language_selection",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, 'button[aria-label="Close dialog"], button[aria-label="Close dialogue"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the close button")
        self.click_element(close_button, "close_button")

    def start_incoming_video_disabled_notice_watcher(self):
        if not self.disable_incoming_video:
            return
        self.driver.execute_script("window.incomingVideoDisabledNoticeWatcher?.start();")

    def stop_incoming_video_disabled_notice_watcher(self):
        self.driver.execute_script("window.incomingVideoDisabledNoticeWatcher?.stop();")

    def incoming_video_disabled_notice_was_found(self):
        num_attempts = 7
        poll_interval_seconds = 0.5
        for attempt in range(num_attempts):
            if self.driver.execute_script("return window.incomingVideoDisabledNoticeWatcher?.foundNotice() ?? false;") is True:
                return True
            if attempt < num_attempts - 1:
                time.sleep(poll_interval_seconds)
        return False

    def disable_incoming_video_in_ui(self):
        # First check if incoming video is already disabled. This is what we expect because
        # we are disabling it via setting localstorage.
        notice_found = self.incoming_video_disabled_notice_was_found()
        self.stop_incoming_video_disabled_notice_watcher()

        if notice_found:
            logger.info("No need to disable incoming video via the UI. It is already disabled.")
            return

        logger.info("Disabling incoming video")
        logger.info("Waiting for the more options button...")
        MORE_OPTIONS_BUTTON_SELECTOR = 'button[jsname="NakZHc"][aria-label="More options"]'
        more_options_button = self.locate_element(
            step="disable_incoming_video:more_options_button",
            condition=EC.element_to_be_clickable((By.CSS_SELECTOR, MORE_OPTIONS_BUTTON_SELECTOR)),
            wait_time_seconds=6,
        )
        logger.info("Forcefully clicking the more options button...")
        self.click_element_forcefully(more_options_button, "disable_incoming_video:more_options_button")

        logger.info("Waiting for the settings list item...")
        settings_list_item = self.locate_element(
            step="disable_incoming_video:settings_list_item",
            condition=EC.element_to_be_clickable((By.XPATH, '//li[.//span[text()="Settings"]]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the settings list item...")
        self.click_element(settings_list_item, "disable_incoming_video:settings_list_item")

        logger.info("Waiting for the video button...")
        video_button = self.locate_element(
            step="video_button",
            condition=EC.element_to_be_clickable((By.CSS_SELECTOR, 'button[aria-label="Video"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the video button...")
        self.click_element(video_button, "disable_incoming_video:video_button")

        # After clicking the video button, select "Audio only" option
        logger.info("Waiting for the Audio only option...")
        audio_only_option = self.locate_element(
            step="audio_only_option",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, 'li[aria-label="Audio only"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the Audio only option...")
        # Click the option using javascript
        self.driver.execute_script("arguments[0].click();", audio_only_option)

        logger.info("Waiting for the close button")
        close_button = self.locate_element(
            step="close_button",
            condition=EC.element_to_be_clickable((By.CSS_SELECTOR, '[aria-modal="true"] button[aria-label="Close dialog"], [aria-modal="true"] button[aria-label="Close dialogue"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the close button")
        self.click_element(close_button, "disable_incoming_video:close_button")

        logger.info("Incoming video disabled")

    def set_layout(self, layout_to_select):
        num_attempts = 3
        for attempt_index in range(num_attempts):
            try:
                self.attempt_to_set_layout(layout_to_select)
                return
            except Exception as e:
                last_attempt = attempt_index == num_attempts - 1
                if last_attempt:
                    raise e
                logger.warning(f"Error setting layout: {e}. Retrying. Attempt #{attempt_index}...")

                self.reset_attempt_to_set_layout()

    def reset_attempt_to_set_layout(self):
        # Check if there is a modal with a close button. If so click it.

        logger.info("Looking for a modal with a close button")
        close_button_selector = '[aria-modal="true"] button[aria-label="Close"]'
        for attempt in range(5):
            try:
                close_button = WebDriverWait(self.driver, 1).until(EC.element_to_be_clickable((By.CSS_SELECTOR, close_button_selector)))
                logger.info("Found it. Clicking the close button")
                close_button.click()
                break
            except ElementNotInteractableException as e:
                logger.warning(f"Modal close button not interactable (attempt {attempt + 1}/5): {e}. Retrying...")
            except Exception as e:
                logger.warning(f"No modal with a close button found: {e}. Continuing...")
                break

        logger.info("Sending a click to the body element to close any menus")
        try:
            body_element = self.locate_element(
                step="body_element",
                condition=EC.presence_of_element_located((By.TAG_NAME, "body")),
                wait_time_seconds=1,
            )
            self.click_element(body_element, "body_element")
        except Exception as e:
            logger.warning(f"Error sending a click to the body element to close any menus: {e}. Continuing...")

    def attempt_to_set_layout(self, layout_to_select):
        logger.info("Begin setting layout. Waiting for the more options button...")
        MORE_OPTIONS_BUTTON_SELECTOR = 'button[jsname="NakZHc"][aria-label="More options"]'
        more_options_button = self.locate_element(
            step="more_options_button",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, MORE_OPTIONS_BUTTON_SELECTOR)),
            wait_time_seconds=6,
        )
        logger.info("Clicking the more options button....")
        self.click_element_and_handle_blocking_elements(more_options_button, "more_options_button")

        logger.info("Waiting for the 'Change layout' list item...")
        change_layout_list_item = self.locate_element(
            step="change_layout_item",
            condition=EC.presence_of_element_located((By.XPATH, '//li[.//span[text()="Change layout" or text()="Adjust view"] or @jsname="WZerud"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the 'Change layout' list item....")
        self.click_element_and_handle_blocking_elements(change_layout_list_item, "change_layout_list_item")

        if layout_to_select == "spotlight":
            logger.info("Waiting for the 'Spotlight' label element")
            spotlight_label = self.locate_element(
                step="spotlight_label",
                condition=EC.presence_of_element_located((By.XPATH, '//label[.//span[text()="Spotlight"]]')),
                wait_time_seconds=6,
            )
            logger.info("Clicking the 'Spotlight' label element")
            self.click_element(spotlight_label, "spotlight_label")

        if layout_to_select == "sidebar":
            logger.info("Waiting for the 'Sidebar' label element")
            sidebar_label = self.locate_element(
                step="sidebar_label",
                condition=EC.element_to_be_clickable((By.XPATH, '//label[.//span[text()="Sidebar"]]')),
                wait_time_seconds=6,
            )
            logger.info("Clicking the 'Sidebar' label element")
            self.click_element(sidebar_label, "sidebar_label")

        if layout_to_select == "tiled":
            logger.info("Waiting for the 'Tiled' label element")
            tiled_label = self.locate_element(
                step="tiled_label",
                condition=EC.presence_of_element_located((By.XPATH, '//label[.//span[@class="xo15nd" and contains(text(), "Tiled")]]')),
                wait_time_seconds=6,
            )
            logger.info("Clicking the 'Tiled' label element")
            self.click_element(tiled_label, "tiled_label")

            logger.info("Waiting for the tile selector element")
            tile_selector = self.locate_element(
                step="tile_selector",
                condition=EC.presence_of_element_located((By.CSS_SELECTOR, ".ByPkaf")),
                wait_time_seconds=6,
            )

            logger.info("Finding all tile options")
            tile_options = tile_selector.find_elements(By.CSS_SELECTOR, ".gyG0mb-zD2WHb-SYOSDb-OWXEXe-mt1Mkb")

            if tile_options:
                logger.info("Clicking the last tile option (49 tiles)")
                last_tile_option = tile_options[-1]
                self.click_element(last_tile_option, "last_tile_option")
            else:
                logger.warning("No tile options found")

        logger.info("Waiting for the close button")
        close_button = self.locate_element(
            step="close_button",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, '[aria-modal="true"] button[aria-label="Close"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the close button")
        self.click_element(close_button, "close_button")

    def wait_until_url_has_stopped_changing(self, stable_for: float = 1.0, timeout: float = 30.0, poll: float = 0.1) -> bool:
        """
        Wait until the browser URL remains unchanged for at least `stable_for` seconds.
        Returns True if stability was achieved before `timeout`, else False.
        """
        last_url = self.driver.current_url
        last_change = time.monotonic()
        deadline = last_change + timeout

        while time.monotonic() < deadline:
            current_url = self.driver.current_url
            if current_url != last_url:
                # URL changed; reset the stability timer
                last_url = current_url
                last_change = time.monotonic()

            # Has the URL been stable long enough?
            if (time.monotonic() - last_change) >= stable_for:
                logger.info("URL has not changed for %.2f seconds, returning (url=%s)", stable_for, current_url)
                return True

            time.sleep(poll)

        logger.info("Timed out waiting for URL stability (>%.2fs). Last URL: %s", stable_for, last_url)
        return False

    def login_to_google_meet_account_with_retries(self):
        # Blanket guard against transient errors on Google's side
        num_attempts = 3
        for attempt_index in range(num_attempts):
            try:
                self.login_to_google_meet_account()
                return
            except UiLoginAttemptFailedException as e:
                last_attempt = attempt_index == num_attempts - 1
                if last_attempt:
                    raise e
                logger.warning(f"Error logging in to Google Meet account. Clearing cookies and retrying... Attempts remaining: {num_attempts - attempt_index - 1}")
                self.driver.delete_all_cookies()

    def sign_in_to_gsuite_with_specific_email(self):
        logger.info("Signing in to GSuite with specific email")
        logger.info("Navigating to http://accounts.google.com/")
        self.driver.get("http://accounts.google.com/")

        # Then you need to fill in the email input
        logger.info("Filling in the email input...")
        # Look for input type = email and fill it in
        session_email = self.google_meet_bot_login_session.get("login_email")
        email_input = self.locate_element(step="email_input_for_google_account_sign_in", condition=EC.element_to_be_clickable((By.CSS_SELECTOR, 'input[type="email"], input[aria-label="Email or phone"], input#identifierId')), wait_time_seconds=10)
        email_input.send_keys(session_email)

        # Press the enter key to submit the email input
        email_input.send_keys(Keys.ENTER)

        logger.info("Login attempted, waiting for redirect...")
        logger.info(f"Current URL: {self.driver.current_url}")

    # This is safer because it prevents the browser from navigating to an untrusted url.
    # It is a bit less robust though and requires SITE_DOMAIN to be set correctly.
    # So not making it the default, as self-hosters don't need it.
    def safely_navigate_to_gmail_domain_url(self):
        gmail_service_url = f"https://www.google.com/a/{self.google_meet_bot_login_session.get('login_domain')}/ServiceLogin?service=mail"
        # Make a request to this url and get the redirect header
        logger.info(f"Making request to gmail service url: {gmail_service_url}")
        response = requests.get(gmail_service_url, allow_redirects=False)
        redirect_url_from_google = response.headers.get("Location")

        # If the redirect url's host is not SITE_DOMAIN, the login failed
        redirect_url_from_google_host = None
        try:
            redirect_url_from_google_host = urlparse(redirect_url_from_google).hostname
        except Exception:
            pass

        if redirect_url_from_google_host != settings.SITE_DOMAIN:
            logger.error(f"Redirect url's host is not SITE_DOMAIN. Redirect url: {redirect_url_from_google}. Redirect url's host: {redirect_url_from_google_host}. SITE_DOMAIN: {settings.SITE_DOMAIN}")
            raise UiLoginAttemptFailedException("Redirect url's host is not SITE_DOMAIN", "safe_navigate_to_gmail_domain_url")

        logger.info(f"redirect_url_from_google_host = {redirect_url_from_google_host}")

        self.driver.get(redirect_url_from_google)

    def navigate_to_gmail_domain_url(self):
        if os.getenv("USE_SAFE_NAVIGATION_FOR_SIGNED_IN_GOOGLE_MEET_BOTS", "false") == "true":
            self.safely_navigate_to_gmail_domain_url()
            return

        gmail_domain_url = f"https://mail.google.com/a/{self.google_meet_bot_login_session.get('login_domain')}"
        logger.info(f"Navigating to gmail domain url: {gmail_domain_url}")
        self.driver.get(gmail_domain_url)

    def login_to_google_meet_account_with_okta(self):
        self.establish_okta_session()

        google_login_url = f"https://www.google.com/a/{os.getenv('OKTA_BOT_LOGIN_GOOGLE_DOMAIN')}/ServiceLogin?service=mail"
        logger.info(f"Navigating to domain-specific Google ServiceLogin: {google_login_url}")
        self.driver.get(google_login_url)

        # Wait for cookies indicating that we have logged in successfully
        start_waiting_at = time.time()
        saml_continue_clicked = False
        while not self.has_google_cookies_that_indicate_logged_in(self.driver):
            time.sleep(1)
            logger.info(f"Waiting for Google auth cookies. Current URL: {self.driver.current_url}")

            # Google shows a SAML "confirm account" speedbump that requires clicking "Continue"
            if "speedbump/samlconfirmaccount" in self.driver.current_url and not saml_continue_clicked:
                try:
                    continue_button = WebDriverWait(self.driver, 10).until(EC.element_to_be_clickable((By.XPATH, "//button[contains(., 'Continue')] | //input[@type='submit'] | //div[@role='button'][contains(., 'Continue')]")))
                    continue_button.click()
                    saml_continue_clicked = True
                    logger.info("Clicked SAML confirm account Continue button")
                except Exception as e:
                    logger.warning(f"Could not click SAML Continue button: {e}")

            if time.time() - start_waiting_at > 60:
                logger.warning(f"Login timed out after 60s. Current URL: {self.driver.current_url}")
                # The cached Okta session may be invalid (e.g. revoked server-side). Evict it
                # so the next attempt regenerates instead of reusing a likely-bad cookie.
                self._clear_cached_okta_session()
                # Save a screenshot so we can see why the login failed
                self.send_screenshot_and_mhtml_file_message()
                raise UiLoginAttemptFailedException("No Google auth cookies were present", "login_to_google_meet_account_with_okta")

        logger.info(f"Google login complete. URL: {self.driver.current_url}")

        # Set login session so we skip name input downstream
        self.google_meet_bot_login_session = {"login_type": "okta"}

    def _okta_session_redis_key(self):
        domain = settings.OKTA_BOT_LOGIN_DOMAIN or ""
        username = os.getenv("OKTA_BOT_LOGIN_USERNAME", "")
        totp_secret = os.getenv("OKTA_BOT_LOGIN_TOTP_SECRET", "")
        fingerprint = hashlib.sha256(f"{domain}|{username}|{totp_secret}".encode()).hexdigest()
        return f"okta_session_cookie:{fingerprint}"

    def _clear_cached_okta_session(self, redis_client=None):
        """Remove the cached Okta session cookie and its usage counter from redis."""
        try:
            if redis_client is None:
                redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
            cookie_key = self._okta_session_redis_key()
            redis_client.delete(cookie_key, f"{cookie_key}:uses")
        except Exception as e:
            logger.warning(f"Failed to clear cached Okta session from redis: {e}")

    def establish_okta_session(self):
        """Sets the Okta sid cookie. First looks in redis to see if one has already been set or is being set. If not, creates one.

        Cached cookies are also expired after being used MAX_OKTA_SESSION_USES times to limit the blast radius if Okta invalidates the session early.
        """
        redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
        cookie_key = self._okta_session_redis_key()
        usage_key = f"{cookie_key}:uses"
        lock_key = f"{cookie_key}:lock"

        okta_domain = settings.OKTA_BOT_LOGIN_DOMAIN
        # Lock TTL must comfortably exceed the worst-case TOTP+navigation flow.
        lock_ttl_seconds = 120
        # Total time to wait for another bot to finish before giving up.
        max_wait_seconds = 180
        poll_interval_seconds = 3
        max_okta_session_uses = int(os.getenv("OKTA_BOT_LOGIN_MAX_SESSION_USES", "20"))
        deadline = time.time() + max_wait_seconds

        while True:
            cookie_data_raw = redis_client.get(cookie_key)
            # If cookie is in redis, inject it into the driver
            if cookie_data_raw:
                # Atomically increment the usage counter so concurrent bots agree on use count.
                use_count = redis_client.incr(usage_key)
                if use_count > max_okta_session_uses:
                    logger.info(f"Cached Okta session cookie has been used {use_count - 1} times (limit {max_okta_session_uses}). Discarding and regenerating.")
                    self._clear_cached_okta_session(redis_client)
                    continue

                try:
                    cookie_data = json.loads(cookie_data_raw)
                    logger.info(f"Found Okta session cookie in redis (use {use_count}/{max_okta_session_uses}). Injecting into driver.")
                    self.driver.get(f"https://{okta_domain}/")
                    self.driver.add_cookie(
                        {
                            "name": "sid",
                            "value": cookie_data["value"],
                            "domain": okta_domain,
                            "path": "/",
                            "secure": True,
                        },
                    )
                    return
                except Exception as e:
                    logger.warning(f"Failed to use cached Okta cookie from redis ({e}). Will regenerate.")
                    self._clear_cached_okta_session(redis_client)

            # If no cookie in redis, acquire a lock to generate one.
            lock_acquired = redis_client.set(lock_key, "1", nx=True, ex=lock_ttl_seconds)
            if lock_acquired:
                try:
                    logger.info("Acquired lock to generate Okta session. Running TOTP flow.")
                    self.save_valid_okta_session_token_in_redis()
                    return
                finally:
                    redis_client.delete(lock_key)

            if time.time() >= deadline:
                raise OktaSessionError(f"Timed out after {max_wait_seconds}s waiting for another bot to generate the Okta session.")

            logger.info(f"Another bot is generating the Okta session. Waiting {poll_interval_seconds}s before retrying.")
            time.sleep(poll_interval_seconds)

    def save_valid_okta_session_token_in_redis(self):
        okta_domain = settings.OKTA_BOT_LOGIN_DOMAIN
        okta_authenticator = OktaAuthenticator(
            okta_domain=okta_domain,
            username=os.getenv("OKTA_BOT_LOGIN_USERNAME"),
            password=os.getenv("OKTA_BOT_LOGIN_PASSWORD"),
            totp_secret=os.getenv("OKTA_BOT_LOGIN_TOTP_SECRET"),
        )
        session_token = okta_authenticator.authenticate()

        redirect_url = quote(f"https://{okta_domain}", safe="")
        url = f"https://{okta_domain}/login/sessionCookieRedirect?token={session_token}&redirectUrl={redirect_url}"

        logger.info("Navigating to Okta sessionCookieRedirect")
        self.driver.get(url)

        # Wait for the sid cookie to appear
        start = time.time()
        timeout = 30
        while True:
            cookies = self.driver.get_cookies()
            cookie_names = {c.get("name") for c in cookies if c.get("name")}
            if "sid" in cookie_names:
                logger.info("Okta session cookie (sid) established")
                sid_cookie = next((c for c in cookies if c.get("name") == "sid"), None)
                if not sid_cookie:
                    raise OktaSessionError("Okta 'sid' cookie was reported present but could not be retrieved from the driver.")
                try:
                    redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS)
                    cookie_key = self._okta_session_redis_key()
                    # Cache for 30 minutes; well below typical Okta session lifetime so we never serve a stale cookie.
                    redis_client.setex(cookie_key, 60 * 30, json.dumps(sid_cookie))
                    # Reset the usage counter so it tracks uses of this freshly minted cookie only.
                    redis_client.delete(f"{cookie_key}:uses")
                    logger.info("Okta session cookie cached in redis")
                except Exception as e:
                    raise OktaSessionError(f"Failed to cache Okta session cookie in redis: {e}") from e
                return
            if time.time() - start > timeout:
                logger.error(f"Okta session cookie not found after {timeout}s. Cookies present: {cookie_names}")
                raise OktaSessionError(f"Failed to establish Okta browser session. No 'sid' cookie after {timeout}s. Ensure {okta_domain} is a trusted origin in Okta Admin.")
            time.sleep(1)

    # The cookie identifies this bot's session when Google redirects the browser to GoogleMeetSignInView.
    # Failures are logged rather than raised; the login then times out waiting for Google auth cookies.
    def set_google_meet_sign_in_session_cookie(self, session_id):
        if not session_id:
            logger.warning("Could not set Google Meet sign in session cookie: session_id is missing")
            return

        try:
            if not get_bot_login_for_google_meet_sign_in_session(session_id):
                logger.warning("Could not set Google Meet sign in session cookie: no bot login found for session_id")
                return
        except Exception:
            logger.exception("Could not set Google Meet sign in session cookie: failed to look up bot login for session_id")
            return

        if self.set_google_meet_sign_in_session_cookie_via_cdp(session_id):
            return

        logger.warning("Falling back to navigating to the Google Meet set cookie URL")
        self.set_google_meet_sign_in_session_cookie_via_navigation(session_id)

    def set_google_meet_sign_in_session_cookie_via_cdp(self, session_id):
        cookie_params = get_google_meet_sign_in_session_cookie_cdp_params(session_id)
        try:
            self.driver.execute_cdp_cmd("Network.setCookie", cookie_params)
            cookie_is_present = self.google_meet_sign_in_session_cookie_is_present(session_id, cookie_params["url"])
        except Exception:
            logger.exception("Could not set Google Meet sign in session cookie via CDP")
            return False

        if not cookie_is_present:
            logger.warning(f"Google Meet sign in session cookie was not found after setting it via CDP. url: {cookie_params['url']}, secure: {cookie_params['secure']}")
            return False

        logger.info(f"Set Google Meet sign in session cookie via CDP for {cookie_params['url']}")
        return True

    def set_google_meet_sign_in_session_cookie_via_navigation(self, session_id):
        google_meet_set_cookie_url = get_google_meet_set_cookie_url(session_id)
        logger.info(f"Navigating to Google Meet set cookie URL: {mask_url_query_param_values(google_meet_set_cookie_url)}")
        try:
            self.driver.get(google_meet_set_cookie_url)
            cookie_is_present = self.google_meet_sign_in_session_cookie_is_present(session_id, google_meet_set_cookie_url)
        except Exception:
            logger.exception("Could not set Google Meet sign in session cookie via navigation")
            return

        if not cookie_is_present:
            logger.warning("Google Meet sign in session cookie was not found after navigating to the set cookie URL")
            return

        logger.info("Set Google Meet sign in session cookie via navigation")

    # Network.getCookies only returns cookies Chrome would send to the url, so this also catches e.g. a Secure cookie on an http url.
    def google_meet_sign_in_session_cookie_is_present(self, session_id, url):
        cookies = self.driver.execute_cdp_cmd("Network.getCookies", {"urls": [url]}).get("cookies", [])
        return any(c.get("name") == GOOGLE_MEET_SIGN_IN_SESSION_COOKIE_NAME and c.get("value") == session_id for c in cookies)

    def login_to_google_meet_account(self):
        if settings.USE_OKTA_LOGIN_FOR_SIGNED_IN_GOOGLE_MEET_BOTS:
            try:
                self.login_to_google_meet_account_with_okta()
                return
            except Exception:
                logger.exception("Error logging in to Google Meet account with Okta. Continuing with regular login flow.")

        self.google_meet_bot_login_session = self.create_google_meet_bot_login_session_callback()
        logger.info("Logging in to Google Meet account")
        session_id = self.google_meet_bot_login_session.get("session_id")
        self.set_google_meet_sign_in_session_cookie(session_id)

        # There's two ways you can login to Google. You can type in a specific email or you can go to this
        # special url for the whole domain
        # The two ways have different tradeoffs, for now we'll decide which one to use based on an env var
        if os.getenv("USE_SPECIFIC_EMAIL_FOR_SIGNED_IN_GOOGLE_MEET_BOTS", "false") == "true":
            self.sign_in_to_gsuite_with_specific_email()
        else:
            self.navigate_to_gmail_domain_url()

        # Wait for cookies indicating that we have logged in successfully
        start_waiting_at = time.time()
        while not self.has_google_cookies_that_indicate_logged_in(self.driver):
            time.sleep(1)
            logger.info(f"Waiting for cookies indicating that we have logged in successfully. Current URL: {self.driver.current_url}")
            if time.time() - start_waiting_at > 30:
                # We'll raise an exception if it's not logged in after 30 seconds
                logger.warning(f"Login timed out, after 30 seconds, no Google auth cookies were present. Current URL: {self.driver.current_url}")
                raise UiLoginAttemptFailedException("No Google auth cookies were present", "login_to_google_meet_account")

        logger.info(f"After waiting, URL is {self.driver.current_url}")

    def has_google_cookies_that_indicate_logged_in(self, driver) -> bool:
        google_auth_cookie_names = {
            "SID",
            "HSID",
            "SSID",
            "APISID",
            "SAPISID",
            "__Secure-1PSID",
            "__Secure-3PSID",
            "__Secure-1PAPISID",
            "__Secure-3PAPISID",
            "SIDCC",
        }

        cookies = driver.get_cookies()
        names = {c.get("name") for c in cookies if c.get("name")}
        any_google_auth_cookies_present = bool(names & google_auth_cookie_names)
        logger.warning(f"Cookie names: {names}. Any Google auth cookies present: {any_google_auth_cookies_present}.")
        return any_google_auth_cookies_present

    def position_mouse_for_humanized_interaction(self):
        self.ensure_x11_input()
        self.ensure_mocap_manager()

        position = self.mocap_manager.get_initial_mouse_position()
        if position is None:
            return

        self.x11_input.move_abs(*position)
        logger.info(f"Positioned mouse at {position}")

    # returns nothing if succeeded, raises an exception if failed
    def attempt_to_join_meeting(self):
        if self.google_meet_bot_login_is_available and self.google_meet_bot_login_should_be_used:
            self.login_to_google_meet_account_with_retries()

        layout_to_select = self.get_layout_to_select()

        if self.ui_interaction_mode == "humanized":
            self.position_mouse_for_humanized_interaction()

        self.driver.get(self.meeting_url)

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

        self.check_if_meeting_is_found()

        self.fill_out_name_input()

        self.turn_off_media_inputs()

        self.verify_expected_audio_configuration()

        self.start_incoming_video_disabled_notice_watcher()

        logger.info("Waiting for the 'Ask to join' or 'Join now' button...")
        join_button = self.locate_element(
            step="join_button",
            condition=EC.presence_of_element_located((By.XPATH, self.join_now_button_selector())),
            wait_time_seconds=60,
        )
        logger.info("Clicking the join button...")
        if self.ui_interaction_mode == "humanized":
            self.humanized_navigate_to_and_click_element(join_button, fallback_to_forceful_click_for_zero_size_element=True)
        else:
            self.click_element_with_fallback_to_forceful_click(join_button, "join_button")

        self.click_captions_button()

        self.wait_for_host_if_needed()

        if not self.disable_incoming_video:
            self.set_layout(layout_to_select)

        if self.disable_incoming_video:
            self.disable_incoming_video_in_ui()

        if self.google_meet_closed_captions_language:
            self.select_language(self.google_meet_closed_captions_language)

        if os.getenv("DO_NOT_RECORD_MEETING_REACTIONS") == "true":
            self.turn_off_reactions()

        self.ready_to_show_bot_image()

    def verify_expected_audio_configuration(self):
        # Just in case we don't want to run this check anymore, we'll have an env var to bypass it.
        if os.getenv("VERIFY_EXPECTED_AUDIO_CONFIGURATION_FOR_GOOGLE_MEET_BOT", "true") == "false":
            return

        audio_elements = self.driver.find_elements(By.CSS_SELECTOR, "audio")
        logger.info(f"{len(audio_elements)} audio elements are present")

        # Google Meet is testing an alternate way of orchestrating audio. If no audio elements are present
        # then we've hit this case and should raise an exception, so that we retry. We will most likely get the
        # standard configuration after a retry, it's a random ab test.
        if len(audio_elements) == 0:
            logger.info("audio elements are not present. Raising UiGoogleWrongAudioConfigurationException")
            raise UiGoogleWrongAudioConfigurationException("audio elements are not present", "verify_audio_elements_are_present")

    def scroll_element_into_view(self, element, step):
        try:
            actions = ActionChains(self.driver)
            actions.move_to_element(element).perform()
            logger.info(f"Scrolled element into view for {step}")
        except Exception as e:
            logger.warning(f"Error scrolling element into view for {step}")
            raise UiCouldNotLocateElementException(
                "Error scrolling element into view",
                step,
                e,
            )

    def select_language(self, language):
        logger.info(f"Selecting language: {language}")
        logger.info("Waiting for the more options button...")
        MORE_OPTIONS_BUTTON_SELECTOR = 'button[jsname="NakZHc"][aria-label="More options"]'
        more_options_button = self.locate_element(
            step="more_options_button_for_language_selection",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, MORE_OPTIONS_BUTTON_SELECTOR)),
            wait_time_seconds=6,
        )
        logger.info("Clicking the more options button...")
        self.click_element(more_options_button, "more_options_button")

        logger.info("Waiting for the settings list item...")
        settings_list_item = self.locate_element(
            step="settings_list_item",
            condition=EC.presence_of_element_located((By.XPATH, '//li[.//span[text()="Settings"]]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the settings list item...")
        self.click_element(settings_list_item, "settings_list_item")

        logger.info("Waiting for the captions button")
        self.locate_element(
            step="captions_button",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, 'button[jsname="z4Tpl"][aria-label="Captions"]')),
            wait_time_seconds=6,
        )

        # Uses javascript to select the language, bypassing the need for the dropdown to be visible
        click_language_option_result = self.driver.execute_script("return clickLanguageOption(arguments[0]);", language)
        logger.info(f"click_language_option_result: {click_language_option_result}")
        if not click_language_option_result:
            raise UiCouldNotLocateElementException(f"Could not find language option {language}", "language_option")

        logger.info("Waiting for the close button")
        close_button = self.locate_element(
            step="close_button_for_language_selection",
            condition=EC.presence_of_element_located((By.CSS_SELECTOR, 'button[aria-label="Close dialog"], button[aria-label="Close dialogue"]')),
            wait_time_seconds=6,
        )
        logger.info("Clicking the close button")
        self.click_element(close_button, "close_button")

    def click_leave_button(self):
        logger.info("Waiting for the leave button")
        num_attempts = 5
        for attempt_index in range(num_attempts):
            leave_button = WebDriverWait(self.driver, 16).until(
                EC.presence_of_element_located(
                    (
                        By.CSS_SELECTOR,
                        'button[jsname="CQylAd"][aria-label="Leave call"]',
                    )
                )
            )
            logger.info("Clicking the leave button")
            try:
                self.click_element_forcefully(leave_button, "click_leave_button")
                return
            except Exception as e:
                last_attempt = attempt_index == num_attempts - 1
                if last_attempt:
                    raise e
                logger.warning("Error clicking leave button. Retrying...")
