import threading
from unittest.mock import MagicMock, call, patch

from django.test import TestCase

from bots.bot_controller.webpage_streamer_manager import WebpageStreamerManager


class TestWebpageStreamerManagerInit(TestCase):
    """Tests for WebpageStreamerManager initialization."""

    def test_init_sets_callbacks_and_defaults(self):
        """Test that __init__ properly sets all callbacks and default values."""
        is_ready_callback = MagicMock()
        get_offer_callback = MagicMock()
        start_pc_callback = MagicMock()
        play_media_callback = MagicMock()
        stop_media_callback = MagicMock()
        on_can_start_callback = MagicMock()

        manager = WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=is_ready_callback,
            get_peer_connection_offer_callback=get_offer_callback,
            start_peer_connection_callback=start_pc_callback,
            play_bot_output_media_stream_callback=play_media_callback,
            stop_bot_output_media_stream_callback=stop_media_callback,
            on_message_that_webpage_streamer_connection_can_start_callback=on_can_start_callback,
            webpage_streamer_service_hostname="test-hostname",
        )

        self.assertIsNone(manager.primary_stream.url)
        self.assertIsNone(manager.primary_stream.last_non_empty_url)
        self.assertIsNone(manager.primary_stream.output_destination)
        self.assertEqual(manager.get_peer_connection_offer_callback, get_offer_callback)
        self.assertEqual(manager.start_peer_connection_callback, start_pc_callback)
        self.assertFalse(manager.cleaned_up)
        self.assertEqual(manager.webpage_streamer_service_hostname, "test-hostname")
        self.assertEqual(manager.is_bot_ready_for_webpage_streamer_callback, is_ready_callback)
        self.assertEqual(manager.play_bot_output_media_stream_callback, play_media_callback)
        self.assertEqual(manager.stop_bot_output_media_stream_callback, stop_media_callback)
        self.assertEqual(manager.on_message_that_webpage_streamer_connection_can_start_callback, on_can_start_callback)
        self.assertFalse(manager.primary_stream.webrtc_connection_started)
        self.assertIsNone(manager.keepalive_task)
        self.assertFalse(manager.webpage_streamer_connection_can_start)


class TestWebpageStreamerManagerStreamingServiceHostname(TestCase):
    """Tests for streaming_service_hostname method. The hostname for each launch method is tested in test_bot_launchers."""

    def test_returns_hostname_it_was_given(self):
        manager = WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(),
            get_peer_connection_offer_callback=MagicMock(),
            start_peer_connection_callback=MagicMock(),
            play_bot_output_media_stream_callback=MagicMock(),
            stop_bot_output_media_stream_callback=MagicMock(),
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="k8s-service-hostname",
        )
        self.assertEqual(manager.streaming_service_hostname(), "k8s-service-hostname")


class TestWebpageStreamerManagerUpdate(TestCase):
    """Tests for the update method."""

    def _create_manager(self):
        """Helper to create a manager with mock callbacks."""
        manager = WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(),
            get_peer_connection_offer_callback=MagicMock(),
            start_peer_connection_callback=MagicMock(),
            play_bot_output_media_stream_callback=MagicMock(),
            stop_bot_output_media_stream_callback=MagicMock(),
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="test-hostname",
        )
        return manager

    def test_update_does_nothing_when_connection_cannot_start(self):
        """Test that update does nothing when webpage_streamer_connection_can_start is False."""
        manager = self._create_manager()
        manager.webpage_streamer_connection_can_start = False

        manager.update("http://example.com", None)

        # Should not update any values
        self.assertIsNone(manager.primary_stream.url)
        self.assertIsNone(manager.primary_stream.output_destination)
        manager.play_bot_output_media_stream_callback.assert_not_called()

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_update_starts_connection_with_new_url(self, mock_post):
        """Test that update starts a WebRTC connection when url is set."""
        manager = self._create_manager()
        manager.webpage_streamer_connection_can_start = True
        manager.get_peer_connection_offer_callback.return_value = {"sdp": "test-sdp", "type": "offer"}

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"sdp": "answer-sdp", "type": "answer"}
        mock_post.return_value = mock_response

        manager.update("http://example.com", None)

        self.assertEqual(manager.primary_stream.url, "http://example.com")
        self.assertEqual(manager.primary_stream.output_destination, "webcam")
        self.assertEqual(manager.primary_stream.last_non_empty_url, "http://example.com")
        manager.play_bot_output_media_stream_callback.assert_called_once_with("primary", "webcam")

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_update_stops_stream_when_url_becomes_empty(self, mock_post):
        """Test that update stops the media stream when url becomes empty."""
        manager = self._create_manager()
        manager.webpage_streamer_connection_can_start = True
        manager.primary_stream.url = "http://example.com"
        manager.primary_stream.output_destination = "webcam"

        manager.update("", None)

        manager.stop_bot_output_media_stream_callback.assert_called_once()
        self.assertIsNone(manager.primary_stream.url)

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    @patch("bots.bot_controller.webpage_streamer_manager.time.sleep")
    def test_update_stops_and_replays_when_output_destination_changes(self, mock_sleep, mock_post):
        """Test that update stops and replays stream when output destination changes."""
        manager = self._create_manager()
        manager.webpage_streamer_connection_can_start = True
        manager.primary_stream.webrtc_connection_started = True
        manager.primary_stream.url = "http://example.com"
        manager.primary_stream.last_non_empty_url = "http://example.com"
        manager.primary_stream.output_destination = "webcam"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        manager.update(None, "http://example.com")

        manager.stop_bot_output_media_stream_callback.assert_called_once()
        manager.play_bot_output_media_stream_callback.assert_called_once_with("primary", "screenshare")
        mock_sleep.assert_called_once_with(1)

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_update_only_changes_url_without_replaying(self, mock_post):
        """Test that changing only the URL doesn't stop/replay the stream."""
        manager = self._create_manager()
        manager.webpage_streamer_connection_can_start = True
        manager.primary_stream.webrtc_connection_started = True
        manager.primary_stream.url = "http://example.com"
        manager.primary_stream.last_non_empty_url = "http://example.com"
        manager.primary_stream.output_destination = "webcam"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        manager.update("http://example2.com", None)

        # Should not call play_bot_output_media_stream_callback since output_destination unchanged
        manager.play_bot_output_media_stream_callback.assert_not_called()
        manager.stop_bot_output_media_stream_callback.assert_not_called()
        self.assertEqual(manager.primary_stream.url, "http://example2.com")


class TestWebpageStreamerManagerStartOrUpdateWebrtcConnection(TestCase):
    """Tests for start_or_update_webrtc_connection method."""

    def _create_manager(self):
        """Helper to create a manager with mock callbacks."""
        return WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(),
            get_peer_connection_offer_callback=MagicMock(),
            start_peer_connection_callback=MagicMock(),
            play_bot_output_media_stream_callback=MagicMock(),
            stop_bot_output_media_stream_callback=MagicMock(),
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="test-hostname",
        )

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_start_webrtc_connection_success(self, mock_post):
        """Test successful WebRTC connection start."""
        manager = self._create_manager()
        manager.get_peer_connection_offer_callback.return_value = {"sdp": "offer-sdp", "type": "offer"}

        mock_offer_response = MagicMock()
        mock_offer_response.json.return_value = {"sdp": "answer-sdp", "type": "answer"}

        mock_start_response = MagicMock()
        mock_start_response.status_code = 200

        mock_post.side_effect = [mock_offer_response, mock_start_response]

        manager.start_or_update_webrtc_connection(manager.primary_stream, "http://example.com")

        self.assertTrue(manager.primary_stream.webrtc_connection_started)
        manager.start_peer_connection_callback.assert_called_once_with("primary", {"sdp": "answer-sdp", "type": "answer"})
        self.assertEqual(mock_post.call_count, 2)

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_start_webrtc_connection_fails_on_offer_error(self, mock_post):
        """Test that WebRTC connection doesn't start when offer has an error."""
        manager = self._create_manager()
        manager.get_peer_connection_offer_callback.return_value = {"error": "Failed to create offer"}

        manager.start_or_update_webrtc_connection(manager.primary_stream, "http://example.com")

        self.assertFalse(manager.primary_stream.webrtc_connection_started)
        mock_post.assert_not_called()

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_start_webrtc_connection_fails_on_streaming_error(self, mock_post):
        """Test that webrtc_connection_started stays False when streaming fails."""
        manager = self._create_manager()
        manager.get_peer_connection_offer_callback.return_value = {"sdp": "offer-sdp", "type": "offer"}

        mock_offer_response = MagicMock()
        mock_offer_response.json.return_value = {"sdp": "answer-sdp", "type": "answer"}

        mock_start_response = MagicMock()
        mock_start_response.status_code = 500

        mock_post.side_effect = [mock_offer_response, mock_start_response]

        manager.start_or_update_webrtc_connection(manager.primary_stream, "http://example.com")

        self.assertFalse(manager.primary_stream.webrtc_connection_started)

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_update_webrtc_connection_when_already_started(self, mock_post):
        """Test that update is called when connection is already started."""
        manager = self._create_manager()
        manager.primary_stream.webrtc_connection_started = True

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        manager.start_or_update_webrtc_connection(manager.primary_stream, "http://newurl.com")

        # Should only call start_streaming, not offer
        mock_post.assert_called_once()
        call_args = mock_post.call_args
        self.assertIn("start_streaming", call_args[0][0])


class TestWebpageStreamerManagerCleanup(TestCase):
    """Tests for cleanup method."""

    def _create_manager(self):
        """Helper to create a manager with mock callbacks."""
        return WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(),
            get_peer_connection_offer_callback=MagicMock(),
            start_peer_connection_callback=MagicMock(),
            play_bot_output_media_stream_callback=MagicMock(),
            stop_bot_output_media_stream_callback=MagicMock(),
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="test-hostname",
        )

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_cleanup_sends_shutdown_request(self, mock_post):
        """Test that cleanup sends a shutdown request."""
        manager = self._create_manager()

        mock_response = MagicMock()
        mock_response.json.return_value = {"status": "ok"}
        mock_post.return_value = mock_response

        manager.cleanup()

        self.assertTrue(manager.cleaned_up)
        mock_post.assert_called_once()
        call_args = mock_post.call_args
        self.assertIn("shutdown", call_args[0][0])

    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_cleanup_handles_shutdown_exception(self, mock_post):
        """Test that cleanup handles exceptions gracefully."""
        manager = self._create_manager()

        mock_post.side_effect = Exception("Connection refused")

        # Should not raise exception
        manager.cleanup()

        self.assertTrue(manager.cleaned_up)


class TestWebpageStreamerManagerInitMethod(TestCase):
    """Tests for init() method that starts keepalive thread."""

    def _create_manager(self):
        """Helper to create a manager with mock callbacks."""
        return WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(),
            get_peer_connection_offer_callback=MagicMock(),
            start_peer_connection_callback=MagicMock(),
            play_bot_output_media_stream_callback=MagicMock(),
            stop_bot_output_media_stream_callback=MagicMock(),
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="test-hostname",
        )

    def test_init_starts_keepalive_thread(self):
        """Test that init() starts a keepalive thread."""
        manager = self._create_manager()
        manager.cleaned_up = True  # Prevent the thread from running forever

        manager.init()

        self.assertIsNotNone(manager.keepalive_task)
        self.assertIsInstance(manager.keepalive_task, threading.Thread)
        self.assertTrue(manager.keepalive_task.daemon)

    def test_init_does_not_start_second_thread(self):
        """Test that init() doesn't start a second thread if already running."""
        manager = self._create_manager()
        manager.cleaned_up = True  # Prevent the thread from running forever

        manager.init()
        first_task = manager.keepalive_task

        manager.init()

        self.assertEqual(manager.keepalive_task, first_task)


class TestWebpageStreamerManagerKeepalive(TestCase):
    """Tests for keepalive functionality."""

    def _create_manager(self):
        """Helper to create a manager with mock callbacks."""
        return WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(return_value=True),
            get_peer_connection_offer_callback=MagicMock(),
            start_peer_connection_callback=MagicMock(),
            play_bot_output_media_stream_callback=MagicMock(),
            stop_bot_output_media_stream_callback=MagicMock(),
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="test-hostname",
        )

    @patch("bots.bot_controller.webpage_streamer_manager.time.sleep")
    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_keepalive_sets_connection_can_start_on_success(self, mock_post, mock_sleep):
        """Test that keepalive sets webpage_streamer_connection_can_start when service responds."""
        manager = self._create_manager()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        # Make sleep set cleaned_up on the second call to break the loop after first iteration completes
        sleep_call_count = [0]

        def sleep_side_effect(duration):
            sleep_call_count[0] += 1
            if sleep_call_count[0] >= 2:
                manager.cleaned_up = True

        mock_sleep.side_effect = sleep_side_effect

        manager.send_webpage_streamer_keepalive_periodically()

        self.assertTrue(manager.webpage_streamer_connection_can_start)
        manager.on_message_that_webpage_streamer_connection_can_start_callback.assert_called_once()

    @patch("bots.bot_controller.webpage_streamer_manager.time.sleep")
    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_keepalive_does_not_notify_if_bot_not_ready(self, mock_post, mock_sleep):
        """Test that keepalive doesn't notify when bot is not ready."""
        manager = self._create_manager()
        manager.is_bot_ready_for_webpage_streamer_callback.return_value = False

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        # Make sleep set cleaned_up on the second call to break the loop after first iteration completes
        sleep_call_count = [0]

        def sleep_side_effect(duration):
            sleep_call_count[0] += 1
            if sleep_call_count[0] >= 2:
                manager.cleaned_up = True

        mock_sleep.side_effect = sleep_side_effect

        manager.send_webpage_streamer_keepalive_periodically()

        self.assertFalse(manager.webpage_streamer_connection_can_start)
        manager.on_message_that_webpage_streamer_connection_can_start_callback.assert_not_called()

    @patch("bots.bot_controller.webpage_streamer_manager.time.sleep")
    @patch("bots.bot_controller.webpage_streamer_manager.requests.post")
    def test_keepalive_handles_request_exception(self, mock_post, mock_sleep):
        """Test that keepalive continues after request exception."""
        manager = self._create_manager()

        call_count = [0]

        def post_side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise Exception("Connection refused")
            mock_response = MagicMock()
            mock_response.status_code = 200
            return mock_response

        mock_post.side_effect = post_side_effect

        # Make sleep set cleaned_up to break the loop after second iteration
        sleep_call_count = [0]

        times_to_try = 3

        def sleep_side_effect(duration):
            sleep_call_count[0] += 1
            if sleep_call_count[0] > times_to_try:
                manager.cleaned_up = True

        mock_sleep.side_effect = sleep_side_effect

        # Should not raise exception
        manager.send_webpage_streamer_keepalive_periodically()

        # Should have tried twice
        self.assertEqual(mock_post.call_count, times_to_try)


class TestWebpageStreamerManagerWebcamAndScreenshare(TestCase):
    """Tests for showing one webpage through the webcam and another through screenshare."""

    WEBCAM_URL = "https://example.com/agent"
    SCREENSHARE_URL = "https://example.com/slides"
    OTHER_URL = "https://example.com/other"

    def setUp(self):
        self.calls = MagicMock()
        self.calls.get_offer.return_value = {"sdp": "offer", "type": "offer"}
        self.failing_requests = set()
        self.calls.post.side_effect = self._post
        self.manager = WebpageStreamerManager(
            is_bot_ready_for_webpage_streamer_callback=MagicMock(),
            get_peer_connection_offer_callback=self.calls.get_offer,
            start_peer_connection_callback=self.calls.start_peer_connection,
            play_bot_output_media_stream_callback=self.calls.play,
            stop_bot_output_media_stream_callback=self.calls.stop,
            on_message_that_webpage_streamer_connection_can_start_callback=MagicMock(),
            webpage_streamer_service_hostname="test-hostname",
        )
        self.manager.webpage_streamer_connection_can_start = True
        for target, replacement in (("requests.post", self.calls.post), ("time.sleep", MagicMock())):
            patcher = patch(f"bots.bot_controller.webpage_streamer_manager.{target}", replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, url, json, timeout):
        endpoint = url.rsplit("/", 1)[1]
        response = MagicMock(status_code=200)
        if (endpoint, json["stream"]) in self.failing_requests:
            response.status_code = 500
            response.raise_for_status.side_effect = Exception("500 error")
        response.json.return_value = {"sdp": f"{json['stream']}-answer", "type": "answer"}
        return response

    def _events(self):
        """The calls made since the last time this was called. Requests to the webpage streamer are (endpoint, stream), with the url or framerate if they have one."""
        events = []
        for name, args, kwargs in self.calls.mock_calls:
            if name == "post":
                payload = kwargs["json"]
                events.append((args[0].rsplit("/", 1)[1], payload["stream"], *(payload[key] for key in ("url", "framerate") if key in payload)))
            elif name in ("play", "stop"):
                events.append((name, *args))
        self.calls.reset_mock()
        return events

    def _show_both(self):
        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)
        self._events()

    def test_starts_both(self):
        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)

        self.assertEqual(self.calls.start_peer_connection.mock_calls, [call(stream, {"sdp": f"{stream}-answer", "type": "answer"}) for stream in ("primary", "secondary")])
        self.assertEqual(
            self._events(),
            [
                ("set_framerate", "secondary", 5),
                ("offer", "primary"),
                ("start_streaming", "primary", self.WEBCAM_URL),
                ("play", "primary", "webcam"),
                ("offer", "secondary"),
                ("start_streaming", "secondary", self.SCREENSHARE_URL),
                ("play", "secondary", "screenshare"),
            ],
        )

    def test_single_url_never_uses_the_secondary_stream(self):
        self.manager.update(self.WEBCAM_URL, None)
        self.manager.update(None, self.SCREENSHARE_URL)
        self.manager.update("", "")

        self.assertEqual({event[1] for event in self._events()}, {"primary"})

    def test_adding_changing_and_removing_screenshare_does_not_touch_webcam(self):
        self.manager.update(self.WEBCAM_URL, None)
        self._events()

        # The webpage streamer remembers the framerate, so it's only set the first time
        for framerate_events in ([("set_framerate", "secondary", 5)], []):
            self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)
            self.assertEqual(self._events(), framerate_events + [("offer", "secondary"), ("start_streaming", "secondary", self.SCREENSHARE_URL), ("play", "secondary", "screenshare")])

            self.manager.update(self.WEBCAM_URL, self.OTHER_URL)
            self.assertEqual(self._events(), [("start_streaming", "secondary", self.OTHER_URL)])

            self.manager.update(self.WEBCAM_URL, self.OTHER_URL)
            self.assertEqual(self._events(), [])

            self.manager.update(self.WEBCAM_URL, None)
            self.assertEqual(self._events(), [("stop", "secondary"), ("stop_streaming", "secondary")])

    def test_changing_webcam_url_does_not_touch_screenshare(self):
        self._show_both()

        self.manager.update(self.OTHER_URL, self.SCREENSHARE_URL)

        self.assertEqual(self._events(), [("start_streaming", "primary", self.OTHER_URL)])

    def test_removing_webcam_does_not_touch_screenshare(self):
        self._show_both()

        self.manager.update(None, self.SCREENSHARE_URL)
        # The primary stream keeps playing audio, because it has the sound of the screenshare
        self.assertEqual(self._events(), [("set_framerate", "primary", 1), ("set_framerate", "secondary", 15), ("play", "primary", "audio_only"), ("start_streaming", "primary", "about:blank")])

        self.manager.update(None, self.SCREENSHARE_URL)
        self.assertEqual(self._events(), [])

        self.manager.update(None, self.OTHER_URL)
        self.assertEqual(self._events(), [("start_streaming", "secondary", self.OTHER_URL)])

        # Adding it back doesn't interrupt the audio, so there is no stop
        self.manager.update(self.WEBCAM_URL, self.OTHER_URL)
        self.assertEqual(self._events(), [("set_framerate", "primary", 15), ("set_framerate", "secondary", 5), ("start_streaming", "primary", self.WEBCAM_URL), ("play", "primary", "webcam")])

    def test_adding_and_removing_webcam_does_not_touch_screenshare_that_was_shown_first(self):
        self.manager.update(None, self.SCREENSHARE_URL)
        self._events()

        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)
        self.assertEqual(self._events(), [("set_framerate", "primary", 5), ("offer", "secondary"), ("start_streaming", "secondary", self.WEBCAM_URL), ("play", "secondary", "webcam")])

        self.manager.update(None, self.SCREENSHARE_URL)
        self.assertEqual(self._events(), [("stop", "secondary"), ("stop_streaming", "secondary"), ("set_framerate", "primary", 15)])

    def test_removing_screenshare_that_was_shown_first_does_not_touch_webcam(self):
        self.manager.update(None, self.SCREENSHARE_URL)
        self._show_both()

        self.manager.update(self.WEBCAM_URL, None)

        self.assertEqual(self._events(), [("set_framerate", "primary", 1), ("play", "primary", "audio_only"), ("start_streaming", "primary", "about:blank")])

    def test_replacing_the_only_webpage_after_the_other_one_was_removed(self):
        self._show_both()
        self.manager.update(None, self.SCREENSHARE_URL)
        self._events()

        self.manager.update(self.WEBCAM_URL, None)

        self.assertEqual(self._events(), [("stop", "secondary"), ("stop_streaming", "secondary"), ("set_framerate", "primary", 15), ("start_streaming", "primary", self.WEBCAM_URL), ("play", "primary", "webcam")])

    def test_turning_everything_off_after_removing_webcam(self):
        self._show_both()
        self.manager.update(None, self.SCREENSHARE_URL)
        self._events()

        self.manager.update("", "")
        self.assertEqual(self._events(), [("stop", "secondary"), ("stop_streaming", "secondary"), ("stop", "primary")])

        self.manager.update("", "")
        self.assertEqual(self._events(), [])

    def test_failure_to_set_framerate_is_contained(self):
        self.failing_requests = {("set_framerate", "secondary")}

        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)

        self.assertIn(("play", "secondary", "screenshare"), self._events())
        self.assertEqual(self.manager.secondary_stream.framerate, 15)

    def test_turning_everything_off(self):
        self._show_both()

        self.manager.update("", "")

        self.assertEqual(self._events(), [("stop", "secondary"), ("stop_streaming", "secondary"), ("stop", "primary")])

    def test_failure_leaves_the_webcam_running_and_is_retried_on_the_next_update(self):
        self.failing_requests = {("start_streaming", "secondary")}
        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)
        self.assertEqual(self._events()[-4:], [("offer", "secondary"), ("start_streaming", "secondary", self.SCREENSHARE_URL), ("stop", "secondary"), ("stop_streaming", "secondary")])
        self.assertEqual(self.manager.primary_stream.url, self.WEBCAM_URL)
        self.assertIsNone(self.manager.secondary_stream.url)

        self.failing_requests = set()
        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)

        self.assertEqual(self._events(), [("offer", "secondary"), ("start_streaming", "secondary", self.SCREENSHARE_URL), ("play", "secondary", "screenshare")])
        self.assertEqual(self.manager.secondary_stream.url, self.SCREENSHARE_URL)

    def test_failure_to_get_offer_is_contained(self):
        self.calls.get_offer.side_effect = lambda stream: {"error": "no peer connection"} if stream == "secondary" else {"sdp": "offer", "type": "offer"}

        self.manager.update(self.WEBCAM_URL, self.SCREENSHARE_URL)

        self.assertIn(("play", "primary", "webcam"), self._events())
        self.assertIsNone(self.manager.secondary_stream.url)
