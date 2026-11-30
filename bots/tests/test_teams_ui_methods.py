from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from selenium.common.exceptions import NoSuchElementException

from bots.teams_bot_adapter.teams_ui_methods import TeamsUIMethods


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
