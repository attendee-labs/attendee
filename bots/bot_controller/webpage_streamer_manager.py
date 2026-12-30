import logging
import threading
import time

import requests

logger = logging.getLogger(__name__)

BLANK_PAGE_URL = "about:blank"
# Output destination of a stream whose video isn't shown
AUDIO_ONLY = "audio_only"


class WebpageStream:
    """The state of one of the webpage streamer's streams. A stream shows one webpage, through the webcam or screenshare."""

    def __init__(self, id, carries_audio):
        self.id = id
        # The audio contains the sound of the webpages of all streams, so only one stream carries it
        self.carries_audio = carries_audio
        # The webpage streamer starts with this framerate too
        self.framerate = 15
        self.reset()

    def reset(self):
        self.url = None
        self.last_non_empty_url = None
        self.output_destination = None
        self.webrtc_connection_started = False


class WebpageStreamerManager:
    def __init__(
        self,
        is_bot_ready_for_webpage_streamer_callback,
        get_peer_connection_offer_callback,
        start_peer_connection_callback,
        play_bot_output_media_stream_callback,
        stop_bot_output_media_stream_callback,
        on_message_that_webpage_streamer_connection_can_start_callback,
        webpage_streamer_service_hostname,
    ):
        self.primary_stream = WebpageStream("primary", carries_audio=True)
        self.secondary_stream = WebpageStream("secondary", carries_audio=False)
        self.get_peer_connection_offer_callback = get_peer_connection_offer_callback
        self.start_peer_connection_callback = start_peer_connection_callback
        self.cleaned_up = False
        self.webpage_streamer_service_hostname = webpage_streamer_service_hostname
        self.is_bot_ready_for_webpage_streamer_callback = is_bot_ready_for_webpage_streamer_callback
        self.play_bot_output_media_stream_callback = play_bot_output_media_stream_callback
        self.stop_bot_output_media_stream_callback = stop_bot_output_media_stream_callback
        self.on_message_that_webpage_streamer_connection_can_start_callback = on_message_that_webpage_streamer_connection_can_start_callback
        self.keepalive_task = None
        self.webpage_streamer_connection_can_start = False

    def init(self):
        if self.keepalive_task is not None:
            return

        self.keepalive_task = threading.Thread(target=self.send_webpage_streamer_keepalive_periodically, daemon=True)
        self.keepalive_task.start()

    # Show webcam_url through the bot's webcam and screenshare_url through its screenshare. Either can be empty.
    def update(self, webcam_url, screenshare_url):
        if not self.webpage_streamer_connection_can_start:
            logger.info("In WebpageStreamerManager.update, Webpage streamer connection can not start yet. Not updating.")
            return

        urls = {output_destination: url for output_destination, url in (("webcam", webcam_url), ("screenshare", screenshare_url)) if url}

        # A webpage that is already shown stays in its stream, so that changing the other one doesn't reload it
        if self.secondary_stream.url and self.secondary_stream.output_destination not in urls:
            self.close_stream(self.secondary_stream)
        if self.secondary_stream.url:
            secondary_destination = self.secondary_stream.output_destination
        elif len(urls) == 2:
            secondary_destination = "webcam" if self.primary_stream.output_destination == "screenshare" else "screenshare"
        else:
            secondary_destination = None
        primary_destination = next((output_destination for output_destination in urls if output_destination != secondary_destination), None)

        self.update_framerates(primary_destination, secondary_destination)

        if secondary_destination and not primary_destination:
            self.play_only_audio(self.primary_stream)
        else:
            self.update_stream(self.primary_stream, urls.get(primary_destination), primary_destination)
        if secondary_destination:
            self.update_secondary_stream(urls[secondary_destination], secondary_destination)

    def update_framerates(self, primary_destination, secondary_destination):
        # Two webpages at 15 fps need so much CPU that the audio falls behind when CPU is short, so while both are shown the
        # screenshare has a lower framerate
        both_are_shown = primary_destination and secondary_destination
        for stream, output_destination in ((self.primary_stream, primary_destination), (self.secondary_stream, secondary_destination)):
            if output_destination:
                self.set_framerate(stream, 5 if both_are_shown and output_destination == "screenshare" else 15)
            elif secondary_destination:
                # Only the primary stream's audio is used
                self.set_framerate(stream, 1)

    def set_framerate(self, stream, framerate):
        if framerate == stream.framerate:
            return
        try:
            self.post_to_webpage_streamer("set_framerate", stream, framerate=framerate).raise_for_status()
            stream.framerate = framerate
        except Exception as e:
            logger.error(f"Failed to set framerate of {stream.id} stream: {e}")

    # The secondary stream's sound is part of the primary stream's audio, so the primary stream has to keep playing after its
    # own webpage is turned off. The webpage is replaced with a blank one, so that it can't be heard and stops running.
    def play_only_audio(self, stream):
        if stream.output_destination == AUDIO_ONLY:
            return
        logger.info(f"Playing only the audio of {stream.id} stream")
        self.play_bot_output_media_stream_callback(stream.id, AUDIO_ONLY)
        self.update_webrtc_connection(stream, BLANK_PAGE_URL)
        stream.url = None
        stream.last_non_empty_url = BLANK_PAGE_URL
        stream.output_destination = AUDIO_ONLY

    def update_secondary_stream(self, url, output_destination):
        # Failing to show the second webpage must not affect the first one. Closing the stream makes the next update try again.
        try:
            self.update_stream(self.secondary_stream, url, output_destination)
        except Exception as e:
            logger.error(f"Failed to update secondary webpage stream: {e}")
            self.close_stream(self.secondary_stream)

    # Possible cases:
    # 1. Streaming has not started yet.
    # 2. Streaming has started. URL has changed.
    # 3. Streaming has started. Output destination has changed.
    # 4. Streaming has started. URL and output destination have changed.
    def update_stream(self, stream, url, output_destination):
        sleep_before_playing_bot_output_media_stream = False
        if url != stream.url or output_destination != stream.output_destination:
            if url:
                if url != stream.url:
                    url_was_loaded = self.start_or_update_webrtc_connection(stream, url)
                    if not url_was_loaded and not stream.carries_audio:
                        raise Exception(f"Could not load {url}")
                    # If we are shifting to a new output destination AND the page is set to a different url, then let's pause for a second
                    # Otherwise it will display the old page for a bit
                    if output_destination != stream.output_destination and stream.last_non_empty_url and stream.last_non_empty_url != url:
                        sleep_before_playing_bot_output_media_stream = True
                if output_destination != stream.output_destination and stream.output_destination not in (None, AUDIO_ONLY):
                    logger.info(f"Stopping bot output media stream for {stream.id} stream")
                    self.stop_bot_output_media_stream_callback(stream.id)
                    sleep_before_playing_bot_output_media_stream = True  # Seems like there's sometimes a DOM glitch if we don't wait a bit. Not ideal.
                # Tell the adapter to start rendering the bot output media stream in the webcam / screenshare
                if sleep_before_playing_bot_output_media_stream:
                    time.sleep(1)
                only_change_was_url = url != stream.url and output_destination == stream.output_destination
                if not only_change_was_url:
                    logger.info(f"Playing bot output media stream for {stream.id} stream to {output_destination}")
                    self.play_bot_output_media_stream_callback(stream.id, output_destination)
            if not url:
                logger.info(f"Stopping bot output media stream for {stream.id} stream because url is empty")
                self.stop_bot_output_media_stream_callback(stream.id)

        stream.url = url
        stream.output_destination = output_destination
        if url:
            stream.last_non_empty_url = url

    # Stops showing the stream and closes its browser. A webpage's sound is always part of the primary stream's audio, so
    # as long as the browser of another stream is open, it can be heard.
    def close_stream(self, stream):
        stream.reset()
        # Stop both ends even if one of them fails
        try:
            self.stop_bot_output_media_stream_callback(stream.id)
        except Exception as e:
            logger.error(f"Failed to stop bot output media stream for {stream.id} stream: {e}")
        try:
            self.post_to_webpage_streamer("stop_streaming", stream)
        except Exception as e:
            logger.error(f"Failed to stop {stream.id} stream in webpage streamer: {e}")

    def post_to_webpage_streamer(self, endpoint, stream, **payload):
        # The bot can do without a stream that doesn't carry the audio, so don't let it wait for that one forever
        timeout = None if stream.carries_audio else 30
        return requests.post(f"http://{self.streaming_service_hostname()}:8000/{endpoint}", json={"stream": stream.id, **payload}, timeout=timeout)

    def cleanup(self):
        try:
            self.send_webpage_streamer_shutdown_request()
        except Exception as e:
            logger.warning(f"Error sending webpage streamer shutdown request: {e}")
        self.cleaned_up = True

    def streaming_service_hostname(self):
        # Where the streaming service runs depends on how the bot was launched, so the bot controller resolves this via its launcher
        return self.webpage_streamer_service_hostname

    # Returns whether the url was loaded
    def update_webrtc_connection(self, stream, url):
        # Start and update do the same thing, so we can use the same endpoint
        update_streaming_response = self.post_to_webpage_streamer("start_streaming", stream, url=url)
        logger.info(f"Update streaming response: {update_streaming_response}")

        if update_streaming_response.status_code != 200:
            logger.info(f"Failed to update streaming. Response: {update_streaming_response.status_code}")
            return False

        return True

    # Returns whether the url was loaded
    def start_or_update_webrtc_connection(self, stream, url):
        if stream.webrtc_connection_started:
            return self.update_webrtc_connection(stream, url)

        logger.info(f"Open webpage streaming connection for {stream.id} stream. Settings are url={url}")
        peerConnectionOffer = self.get_peer_connection_offer_callback(stream.id)
        logger.info(f"Peer connection offer: {peerConnectionOffer}")
        if peerConnectionOffer.get("error"):
            logger.error(f"Error getting peer connection offer: {peerConnectionOffer.get('error')}, returning")
            return False

        offer_response = self.post_to_webpage_streamer("offer", stream, sdp=peerConnectionOffer["sdp"], type=peerConnectionOffer["type"])
        logger.info(f"Offer response: {offer_response.json()}")
        self.start_peer_connection_callback(stream.id, offer_response.json())

        start_streaming_response = self.post_to_webpage_streamer("start_streaming", stream, url=url)
        logger.info(f"Start streaming response: {start_streaming_response}")

        if start_streaming_response.status_code != 200:
            logger.info(f"Failed to start streaming, not starting webpage streamer keepalive task. Response: {start_streaming_response.status_code}")
            return False

        stream.webrtc_connection_started = True
        return True

    def send_webpage_streamer_keepalive_periodically(self):
        """Send keepalive requests to the streaming service periodically."""
        while not self.cleaned_up:
            try:
                if not self.webpage_streamer_connection_can_start:
                    time.sleep(1)
                else:
                    time.sleep(60)  # Wait 60 seconds between keepalive requests if we know it's started

                if self.cleaned_up:
                    break

                response = requests.post(f"http://{self.streaming_service_hostname()}:8000/keepalive", json={})
                logger.info(f"Webpage streamer keepalive response: {response.status_code}")
                if response.status_code == 200 and not self.webpage_streamer_connection_can_start:
                    bot_is_ready_for_webpage_streamer = self.is_bot_ready_for_webpage_streamer_callback()
                    if bot_is_ready_for_webpage_streamer:
                        logger.info("Webpage streamer has started and bot is ready for webpage streamer. Notifying bot controller.")
                        self.webpage_streamer_connection_can_start = True
                        self.on_message_that_webpage_streamer_connection_can_start_callback()
                    else:
                        logger.info("Webpage streamer has started but bot is not ready for webpage streamer. Not notifying bot controller.")

            except Exception as e:
                logger.info(f"Failed to send webpage streamer keepalive: {e}")
                # Continue the loop even if a single keepalive fails

        logger.info("Webpage streamer keepalive task stopped")

    def send_webpage_streamer_shutdown_request(self):
        try:
            response = requests.post(f"http://{self.streaming_service_hostname()}:8000/shutdown", json={})
            logger.info(f"Webpage streamer shutdown response: {response.json()}")
        except Exception as e:
            logger.info(f"Webpage streamer shutdown response: {e}")
