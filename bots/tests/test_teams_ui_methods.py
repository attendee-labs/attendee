from pathlib import Path
from unittest import skipUnless
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from django.test import SimpleTestCase, override_settings
from selenium import webdriver
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By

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


@skipUnless(Path("/usr/local/bin/chromedriver").exists(), "requires chromedriver")
class TestTeamsComputerAudio(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        options = webdriver.ChromeOptions()
        for arg in ("--headless", "--no-sandbox", "--disable-dev-shm-usage"):
            options.add_argument(arg)
        cls.driver = webdriver.Chrome(options=options, service=Service("/usr/local/bin/chromedriver"))
        cls.addClassCleanup(cls.driver.quit)

    def load_page(self, markup):
        self.driver.get("data:text/html," + quote(markup))
        return TeamsUIMethods(self.driver, self.driver.current_url, "Test Bot")

    def test_selects_computer_audio_before_muting_inputs(self):
        ui = self.load_page("""
            <input id="computer" name="audio" type="radio" onchange="mic.dataset.tid='toggle-mute'; mic.checked=true">
            <label for="computer"><span data-tid="calling-prejoin-v2-computer-audio-renderer-test">Computer audio</span></label>
            <input name="audio" type="radio" checked>
            <input id="mic" type="checkbox">
            <input id="camera" data-tid="toggle-video" type="checkbox" checked>
        """)
        ui.turn_off_media_inputs()
        self.assertTrue(self.driver.find_element(By.ID, "computer").is_selected())
        self.assertFalse(self.driver.find_element(By.ID, "mic").is_selected())
        self.assertFalse(self.driver.find_element(By.ID, "camera").is_selected())

    def test_enables_only_the_speaker_and_closes_audio_options(self):
        for initially_on, closes_on_click in [(False, True), (False, False), (True, False)]:
            with self.subTest(initially_on=initially_on, closes_on_click=closes_on_click):
                # Teams may replace the toolbar button when it closes the menu.
                on_toggle = "audio.hidePopover(); optionsButton.replaceWith(optionsButton.cloneNode(true))" if closes_on_click else ""
                ui = self.load_page(f"""
                    <button id="audio-button-configure" popovertarget="audio">Audio options</button>
                    <script>const optionsButton = document.getElementById("audio-button-configure")</script>
                    <input type="checkbox" id="mic">
                    <div popover id="audio">
                        <button id="speaker" title="Speaker is {"on" if initially_on else "off"}"
                            onclick="this.title=this.title.endsWith('off')?'Speaker is on':'Speaker is off';
                                     {on_toggle}">Speaker</button>
                    </div>
                """)
                with self.assertNoLogs("bots.teams_bot_adapter.teams_ui_methods", level="WARNING"):
                    ui.ensure_speaker_is_on()
                self.assertEqual(self.driver.find_element(By.ID, "speaker").get_attribute("title"), "Speaker is on")
                self.assertFalse(self.driver.find_element(By.ID, "audio").is_displayed())
                self.assertFalse(self.driver.find_element(By.ID, "mic").is_selected())

    def test_refused_speaker_toggle_leaves_meeting_controls_usable(self):
        ui = self.load_page("""
            <button id="audio-button-configure" popovertarget="audio">Audio options</button>
            <input id="mic" type="checkbox">
            <div popover id="audio"><button title="Speaker is off">Speaker</button></div>
        """)
        with self.assertLogs("bots.teams_bot_adapter.teams_ui_methods", level="WARNING") as logs:
            ui.ensure_speaker_is_on()
        self.assertIn("Could not verify Teams speaker", logs.output[0])
        self.assertFalse(self.driver.find_element(By.ID, "audio").is_displayed())
        self.assertFalse(self.driver.find_element(By.ID, "mic").is_selected())
