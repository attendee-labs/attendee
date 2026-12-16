from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from selenium.common.exceptions import NoSuchElementException

from bots.teams_bot_adapter.teams_ui_methods import TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS, TeamsUIMethods
from bots.web_bot_adapter.ui_methods import UiCouldNotLocateElementException, UiUnsupportedMeetingTypeException


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class TestTeamsClickShowMoreButton(SimpleTestCase):
    def setUp(self):
        self.show_more_button = MagicMock()
        self.driver = MagicMock()
        self.ui_methods = TeamsUIMethods(self.driver, "https://teams.microsoft.com/meet/123", "Test Bot")
        self.ui_methods.automatic_leave_configuration = MagicMock(waiting_room_timeout_seconds=600)
        self.ui_methods.participants_info = {}
        self.ui_methods.sent_bot_put_in_waiting_room_message = False

        # Stub out the checks that run while the show more button is not present
        for check in [
            "look_for_sign_in_required_element",
            "check_if_blocked_by_captcha",
            "look_for_denied_your_request_element",
            "look_for_we_could_not_connect_you_element",
            "check_if_meeting_ended_but_we_should_retry",
            "check_if_meeting_type_is_unsupported",
            "check_if_in_waiting_room",
            "check_if_waiting_room_timeout_exceeded",
            "check_if_waiting_room_connection_failed",
        ]:
            setattr(self.ui_methods, check, MagicMock())

        self.clock = FakeClock()
        time_patcher = patch("bots.teams_bot_adapter.teams_ui_methods.time", self.clock)
        time_patcher.start()
        self.addCleanup(time_patcher.stop)

    def set_button_presence(self, presence_sequence):
        # Each call to find_element consumes one entry. The last entry repeats forever.
        presence_sequence = list(presence_sequence)
        self.button_presence_samples = []

        def find_element(*args, **kwargs):
            is_present = presence_sequence.pop(0) if len(presence_sequence) > 1 else presence_sequence[0]
            self.button_presence_samples.append((self.clock.now, is_present))
            if is_present:
                return self.show_more_button
            raise NoSuchElementException()

        self.driver.find_element.side_effect = find_element

    @override_settings(TEAMS_ADMISSION_CONFIRMATION_SECONDS=0)
    def test_clicks_immediately_when_confirmation_disabled(self):
        self.set_button_presence([True])

        self.ui_methods.click_show_more_button()

        self.show_more_button.click.assert_called_once()
        self.assertEqual(self.clock.now, 1000.0)
        self.assertEqual(len(self.button_presence_samples), 1)

    @override_settings(TEAMS_ADMISSION_CONFIRMATION_SECONDS=3)
    def test_waits_for_button_to_be_present_for_confirmation_period_before_clicking(self):
        self.set_button_presence([True])

        self.ui_methods.click_show_more_button()

        self.show_more_button.click.assert_called_once()
        self.assertGreaterEqual(self.clock.now - 1000.0, 3)
        self.assertLess(self.clock.now - 1000.0, 4)
        self.ui_methods.look_for_denied_your_request_element.assert_not_called()

    @override_settings(TEAMS_ADMISSION_CONFIRMATION_SECONDS=3)
    def test_button_disappearing_resets_confirmation_timer(self):
        # Seen at t=0, still present at t=0.5 and t=1.0, then gone at t=1.5. It comes back right after, and stays.
        self.set_button_presence([True, True, True, False, True])

        self.ui_methods.click_show_more_button()

        self.show_more_button.click.assert_called_once()
        # Disappearing sends us back through the normal waiting checks
        self.ui_methods.look_for_denied_your_request_element.assert_called_once()
        # The timer restarts at t=1.5, so the click happens at least 3 seconds after that
        self.assertGreaterEqual(self.clock.now - 1000.0, 4.5)
        self.assertLess(self.clock.now - 1000.0, 5.5)

    @override_settings(TEAMS_ADMISSION_CONFIRMATION_SECONDS=3)
    def test_clicks_immediately_when_bot_was_in_the_lobby(self):
        self.ui_methods.sent_bot_put_in_waiting_room_message = True
        self.set_button_presence([True])

        self.ui_methods.click_show_more_button()

        self.show_more_button.click.assert_called_once()
        self.assertEqual(self.clock.now, 1000.0)
        self.assertEqual(len(self.button_presence_samples), 1)


class TestTeamsCheckIfMeetingTypeIsUnsupported(SimpleTestCase):
    def setUp(self):
        self.driver = MagicMock()
        self.ui_methods = TeamsUIMethods(self.driver, "https://teams.microsoft.com/meet/123", "Test Bot")

        # Stub out what the bot does on its way out of the meeting
        for method in ["send_screenshot_and_mhtml_file_message", "click_leave_button", "abort_join_attempt"]:
            setattr(self.ui_methods, method, MagicMock())

        self.meeting_type = "meeting"
        self.call_state = 3  # Connected
        self.join_refusal_in_telemetry = None

        def execute_script(script, *args):
            if "getMeetingType" in script:
                if isinstance(self.meeting_type, Exception):
                    raise self.meeting_type
                return self.meeting_type
            if "getJoinFailure" in script:
                if isinstance(self.join_refusal_in_telemetry, Exception):
                    raise self.join_refusal_in_telemetry
                return self.join_refusal_in_telemetry
            if "getCallState" in script:
                return self.call_state
            return None

        self.driver.execute_script.side_effect = execute_script

        self.clock = FakeClock()
        time_patcher = patch("bots.teams_bot_adapter.teams_ui_methods.time", self.clock)
        time_patcher.start()
        self.addCleanup(time_patcher.stop)

    def check_once_a_second_for(self, seconds):
        for _ in range(seconds):
            self.ui_methods.check_if_meeting_type_is_unsupported("click_show_more_button")
            self.clock.sleep(1)

    def test_does_not_raise_for_supported_meeting_types(self):
        # None is what we get before the call exists
        for meeting_type in ["meeting", "webinar", "immersive_event", None]:
            self.meeting_type = meeting_type
            self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_raises_for_town_hall_once_grace_period_has_passed(self):
        self.meeting_type = "town_hall"

        # No exception while the meeting UI still has time to appear
        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS)
        self.ui_methods.abort_join_attempt.assert_not_called()

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.ui_methods.check_if_meeting_type_is_unsupported("click_show_more_button")

        self.assertEqual(raised.exception.meeting_type, "town_hall")
        self.assertIsNone(raised.exception.join_failure_sub_code)
        self.assertEqual(raised.exception.step, "click_show_more_button")
        self.ui_methods.send_screenshot_and_mhtml_file_message.assert_called_once()
        self.ui_methods.click_leave_button.assert_called_once()
        self.ui_methods.abort_join_attempt.assert_called_once()

    def test_does_not_click_leave_button_when_call_has_ended(self):
        self.meeting_type = "town_hall"
        self.call_state = 7  # Disconnected

        with self.assertRaises(UiUnsupportedMeetingTypeException):
            self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS + 1)

        self.ui_methods.click_leave_button.assert_not_called()
        self.ui_methods.abort_join_attempt.assert_called_once()

    def refuse_join(self, sub_code):
        # What the adapter stores when the chromedriver payload reports that Teams refused the join
        self.ui_methods.failed_to_join_reason = {"method": "streaming_meeting_join_refused", "subCode": sub_code, "phrase": "Refused"}

    def test_raises_at_once_when_teams_refuses_join_to_streaming_meeting(self):
        # A town hall that does not allow anonymous users: Teams refuses the join before it tells us the meeting type
        self.meeting_type = "meeting"
        self.call_state = 7  # Disconnected
        self.refuse_join(5120)

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.ui_methods.check_if_meeting_type_is_unsupported("click_show_more_button")

        self.assertEqual(raised.exception.meeting_type, "streaming_meeting")
        self.assertEqual(raised.exception.join_failure_sub_code, 5120)
        self.ui_methods.send_screenshot_and_mhtml_file_message.assert_called_once()
        self.ui_methods.click_leave_button.assert_not_called()
        self.ui_methods.abort_join_attempt.assert_called_once()

    def test_join_refusal_waits_for_meeting_type(self):
        # Teams fills in the meeting details a moment after it refuses the join
        self.call_state = 7  # Disconnected
        self.refuse_join(5134)
        meeting_types = iter(["meeting", "meeting", "town_hall"])
        self.meeting_type = None

        original_side_effect = self.driver.execute_script.side_effect

        def execute_script(script, *args):
            if "getMeetingType" in script:
                return next(meeting_types, "town_hall")
            return original_side_effect(script, *args)

        self.driver.execute_script.side_effect = execute_script

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.ui_methods.check_if_meeting_type_is_unsupported("click_show_more_button")

        self.assertEqual(raised.exception.meeting_type, "town_hall")
        self.assertLess(self.clock.now - 1000.0, 3)

    def test_join_refusal_keeps_known_meeting_type(self):
        # A town hall that allows anonymous users, when Teams refuses the join anyway
        self.meeting_type = "town_hall"
        self.call_state = 7  # Disconnected
        self.refuse_join(5134)

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.ui_methods.check_if_meeting_type_is_unsupported("click_show_more_button")

        self.assertEqual(raised.exception.meeting_type, "town_hall")
        self.assertEqual(raised.exception.join_failure_sub_code, 5134)

    def test_raises_when_join_refusal_is_only_in_telemetry(self):
        # Teams sent no conversation end message, but the join request's result is in the call's telemetry
        self.call_state = 7  # Disconnected
        self.join_refusal_in_telemetry = {"isStreamingMeetingJoinRefused": True, "code": 403, "subCode": 5120, "phrase": "Refused"}

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.ui_methods.check_if_meeting_type_is_unsupported("click_show_more_button")

        self.assertEqual(raised.exception.meeting_type, "streaming_meeting")
        self.assertEqual(raised.exception.join_failure_sub_code, 5120)

    def test_does_not_raise_for_other_join_failures_in_telemetry(self):
        self.call_state = 7  # Disconnected
        self.join_refusal_in_telemetry = {"isStreamingMeetingJoinRefused": False, "code": 403, "subCode": 5854, "phrase": "Denied"}

        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_does_not_raise_when_telemetry_cannot_be_read(self):
        self.join_refusal_in_telemetry = Exception("Driver went away")

        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_does_not_raise_when_telemetry_is_not_an_object(self):
        self.join_refusal_in_telemetry = "unexpected"

        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_other_failed_to_join_reasons_are_ignored(self):
        self.ui_methods.failed_to_join_reason = {"method": "something_else"}

        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_join_refusal_replaces_a_failed_join_step(self):
        # Teams refused the join while the bot was in the pre-join screen, so the Join now button never appeared
        def join_meeting():
            self.refuse_join(5120)
            raise UiCouldNotLocateElementException("Could not find join button", "join_button")

        self.ui_methods.join_meeting = join_meeting

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.ui_methods.attempt_to_join_meeting()

        self.assertEqual(raised.exception.meeting_type, "streaming_meeting")
        self.assertEqual(raised.exception.join_failure_sub_code, 5120)

    def test_failed_join_step_is_raised_as_is_without_join_refusal(self):
        def join_meeting():
            raise UiCouldNotLocateElementException("Could not find join button", "join_button")

        self.ui_methods.join_meeting = join_meeting

        with self.assertRaises(UiCouldNotLocateElementException):
            self.ui_methods.attempt_to_join_meeting()

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_join_refusal_from_a_previous_attempt_is_cleared(self):
        self.refuse_join(5120)
        self.ui_methods.join_meeting = MagicMock()

        self.ui_methods.attempt_to_join_meeting()

        self.assertIsNone(self.ui_methods.failed_to_join_reason)

    def test_raises_for_live_event(self):
        self.meeting_type = "live_event"

        with self.assertRaises(UiUnsupportedMeetingTypeException) as raised:
            self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS + 1)

        self.assertEqual(raised.exception.meeting_type, "live_event")

    def test_still_raises_when_leave_button_cannot_be_clicked(self):
        self.meeting_type = "town_hall"
        self.ui_methods.click_leave_button.side_effect = Exception("No leave button")

        with self.assertRaises(UiUnsupportedMeetingTypeException):
            self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS + 1)

        self.ui_methods.abort_join_attempt.assert_called_once()

    def test_does_not_raise_while_in_lobby(self):
        self.meeting_type = "town_hall"
        self.call_state = 10  # InLobby

        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_grace_period_restarts_when_meeting_type_stops_being_unsupported(self):
        self.meeting_type = "town_hall"
        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS)

        self.meeting_type = "meeting"
        self.check_once_a_second_for(1)

        self.meeting_type = "town_hall"
        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS)

        self.ui_methods.abort_join_attempt.assert_not_called()

    def test_does_not_raise_when_meeting_type_cannot_be_read(self):
        self.meeting_type = Exception("Driver went away")

        self.check_once_a_second_for(TEAMS_UNSUPPORTED_MEETING_TYPE_GRACE_SECONDS * 2)

        self.ui_methods.abort_join_attempt.assert_not_called()
