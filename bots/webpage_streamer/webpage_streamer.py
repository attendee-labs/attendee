import logging

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.service import Service

logger = logging.getLogger(__name__)

import asyncio
import itertools
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import gi
import numpy as np
import requests
from aiohttp import web
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay
from aiortc.mediastreams import VIDEO_CLOCK_RATE, VIDEO_TIME_BASE
from av import AudioFrame, VideoFrame
from pyvirtualdisplay import Display

from bots.webpage_streamer import aiortc_tuning

aiortc_tuning.apply()

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
from gi.repository import Gst, GstApp

Gst.init(None)

os.environ["PULSE_LATENCY_MSEC"] = "20"


class GstVideoStreamTrack(MediaStreamTrack):
    kind = "video"

    # A webpage often doesn't change for a while. Encoding the same frame again and again uses a lot of CPU and doesn't make it
    # look better, so after a few repeats, unchanged frames are only sent this often. They can't be left out entirely, because
    # the receiver may have missed a frame.
    UNCHANGED_FRAMES_TO_SEND = 5
    UNCHANGED_FRAME_INTERVAL_NS = 1_000_000_000

    def __init__(self, sink, width, height, framerate=15, executor=None):
        super().__init__()
        self._sink = sink
        self._executor = executor
        self._width = width
        self._height = height
        self._framerate = framerate
        self._base_pts_ns = None
        self._last_data = None
        self._last_pts_ns = None
        self._unchanged_frames_sent = 0

    def _is_needed(self, data, pts_ns):
        if data != self._last_data:
            self._unchanged_frames_sent = 0
        elif self._unchanged_frames_sent < self.UNCHANGED_FRAMES_TO_SEND:
            self._unchanged_frames_sent += 1
        elif pts_ns - self._last_pts_ns < self.UNCHANGED_FRAME_INTERVAL_NS:
            return False
        self._last_data = data
        self._last_pts_ns = pts_ns
        return True

    def _pull_needed_frame(self):
        """Wait for the next frame that has to be sent. Returns its data and timestamp, or None if the pipeline ended."""
        while True:
            sample = self._sink.emit("pull-sample")
            if sample is None:
                return None

            buffer = sample.get_buffer()
            ok, mapinfo = buffer.map(Gst.MapFlags.READ)
            if not ok:
                raise RuntimeError("Could not map video buffer")
            try:
                data = bytes(mapinfo.data)
            finally:
                buffer.unmap(mapinfo)

            if self._is_needed(data, buffer.pts):
                return data, buffer.pts

    async def recv(self) -> VideoFrame:
        loop = asyncio.get_running_loop()
        needed_frame = await loop.run_in_executor(self._executor, self._pull_needed_frame)
        if needed_frame is None:
            raise asyncio.CancelledError("Video pipeline ended")
        data, pts_ns = needed_frame

        data = memoryview(data)
        w, h = self._width, self._height

        # I420 layout: Y (W*H), U (W/2*H/2), V (W/2*H/2)
        y_size = w * h
        uv_size = y_size // 4

        y_plane = data[0:y_size]
        u_plane = data[y_size : y_size + uv_size]
        v_plane = data[y_size + uv_size : y_size + 2 * uv_size]

        frame = VideoFrame(format="yuv420p", width=w, height=h)
        frame.planes[0].update(y_plane)
        frame.planes[1].update(u_plane)
        frame.planes[2].update(v_plane)

        if self._base_pts_ns is None:
            self._base_pts_ns = pts_ns

        rel_ns = pts_ns - self._base_pts_ns

        # aiortc's encoder assumes this time base. With any other, it sends several times more than its target bitrate.
        frame.time_base = VIDEO_TIME_BASE
        frame.pts = rel_ns * VIDEO_CLOCK_RATE // 1_000_000_000

        return frame


class GstAudioStreamTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(
        self,
        sink: GstApp.AppSink,
        sample_rate: int = 16000,
        channels: int = 2,
        executor=None,
    ):
        super().__init__()
        self._sink = sink
        self._executor = executor
        self._sample_rate = sample_rate
        self._channels = channels
        self._base_pts_ns = None

    def _pull_sample(self):
        return self._sink.emit("pull-sample")

    async def recv(self) -> AudioFrame:
        loop = asyncio.get_running_loop()
        sample = await loop.run_in_executor(self._executor, self._pull_sample)
        if sample is None:
            raise asyncio.CancelledError("Audio pipeline ended")

        buffer = sample.get_buffer()
        pts_ns = buffer.pts

        ok, mapinfo = buffer.map(Gst.MapFlags.READ)
        if not ok:
            raise RuntimeError("Could not map audio buffer")

        try:
            data = mapinfo.data
            # S16LE: 2 bytes per sample per channel
            num_samples = len(data) // (2 * self._channels)
            if num_samples <= 0:
                raise RuntimeError("Empty audio buffer")
            pcm = np.frombuffer(data, dtype=np.int16).reshape(num_samples, self._channels)
        finally:
            buffer.unmap(mapinfo)

        layout = "stereo" if self._channels == 2 else "mono"
        frame = AudioFrame(format="s16", layout=layout, samples=num_samples)
        frame.planes[0].update(pcm.tobytes())
        frame.sample_rate = self._sample_rate

        if self._base_pts_ns is None:
            self._base_pts_ns = pts_ns

        rel_ns = pts_ns - self._base_pts_ns

        # Reuse the same μs time base as audio for nice alignment
        frame.time_base = Fraction(1, 1_000_000)
        frame.pts = rel_ns // 1_000

        return frame


def video_capture_caps(video_frame_size, framerate):
    width, height = video_frame_size
    return f"video/x-raw,framerate={framerate}/1,width={width},height={height}"


def video_capture_pipeline_desc(display_var, video_frame_size, framerate):
    width, height = video_frame_size
    return f"""
            ximagesrc display-name={display_var} use-damage=0 show-pointer=false
                ! capsfilter name=video_caps caps={video_capture_caps(video_frame_size, framerate)}
                ! videoconvert
                ! video/x-raw,format=I420,width={width},height={height}
                ! queue max-size-buffers=5 max-size-time=0 leaky=downstream
                ! appsink name=video_sink emit-signals=false max-buffers=1 drop=true
    """


# Audio is read in 20 ms chunks, the size of an audio packet. Smaller ones make the audio fall behind when the CPU is busy.
AUDIO_CAPTURE_PIPELINE_DESC = """
            alsasrc device=default latency-time=20000
                ! audio/x-raw,format=S16LE,channels=1,rate=16000
                ! audioconvert
                ! audioresample
                ! queue max-size-buffers=8000 leaky=downstream
                ! appsink name=audio_sink emit-signals=false max-buffers=8000 drop=true
"""


display_mode_ids = itertools.count(1)


def set_display_refresh_rate(display_var, size, refresh_rate):
    """Set the refresh rate that a virtual display reports. Chrome draws webpages at this rate."""
    width, height = size
    # A running Chrome only notices the change if the mode is new, so modes are never reused
    mode = f"mode_{next(display_mode_ids)}"
    pixel_clock_mhz = width * height * refresh_rate / 1_000_000
    timings = [str(value) for value in [width] * 4 + [height] * 4]
    for args in (["--newmode", mode, f"{pixel_clock_mhz:.6f}", *timings], ["--addmode", "screen", mode], ["--output", "screen", "--mode", mode]):
        subprocess.run(["xrandr", "--display", display_var, *args], capture_output=True, check=True, timeout=5)


def create_webpage_driver(video_frame_size, remote_debugging_port, display_var, page_load_strategy="normal"):
    """Launch a Chrome that shows a webpage fullscreen on the given display and gives it the meeting audio as its microphone."""
    options = webdriver.ChromeOptions()
    options.page_load_strategy = page_load_strategy

    options.add_argument("--autoplay-policy=no-user-gesture-required")
    options.add_argument("--use-fake-device-for-media-stream")
    # options.add_argument("--use-fake-ui-for-media-stream")
    options.add_argument(f"--window-size={video_frame_size[0]},{video_frame_size[1]}")
    # Without this, Chrome places the window 10 pixels away from the top left corner, and the other edges are cut off
    options.add_argument("--window-position=0,0")
    options.add_argument("--start-fullscreen")

    # options.add_argument('--headless=new')
    options.add_argument("--disable-gpu")
    # options.add_argument("--mute-audio")
    options.add_argument("--disable-application-cache")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--enable-blink-features=WebCodecs,WebRTC-InsertableStreams,-AutomationControlled")
    options.add_argument(f"--remote-debugging-port={remote_debugging_port}")

    if os.getenv("ENABLE_CHROME_SANDBOX_FOR_WEBPAGE_STREAMER", "true").lower() != "true":
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-setuid-sandbox")
        logger.info("Chrome sandboxing is disabled")
    else:
        logger.info("Chrome sandboxing is enabled")
    logger.info(f"Video frame size: {video_frame_size}")

    options.add_experimental_option("excludeSwitches", ["enable-automation"])

    options.add_experimental_option(
        "prefs",
        {
            "profile.default_content_setting_values.media_stream_mic": 1,  # 1 = allow, 2 = block
            "profile.default_content_setting_values.media_stream_camera": 2,  # 1 = allow, 2 = block
        },
    )

    driver = webdriver.Chrome(options=options, service=Service(executable_path="/usr/local/bin/chromedriver", env={**os.environ, "DISPLAY": display_var}))
    logger.info(f"web driver server initialized at port {driver.service.port}")

    with open("bots/webpage_streamer/webpage_streamer_payload.js", "r") as file:
        payload_code = file.read()

    combined_code = f"""
            {payload_code}
        """

    # Add the combined script to execute on new document
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": combined_code})

    return driver


class WebpageStream:
    """A webpage in its own Chrome and virtual display, captured and sent to the bot over its own peer connection.

    All streams' Chromes play into the same audio device, so there is only one audio capture and it contains the sound of
    every page. The stream with carries_audio=True sends it, the others only send video.
    """

    # Drawing slower than this would delay what is shown
    MIN_DRAW_RATE = 10

    def __init__(self, video_frame_size, carries_audio, remote_debugging_port, page_load_strategy="normal", page_load_timeout_seconds=None, display_var=None):
        self.video_frame_size = video_frame_size
        self.carries_audio = carries_audio
        self.framerate = 15
        self.remote_debugging_port = remote_debugging_port
        self.page_load_strategy = page_load_strategy
        self.page_load_timeout_seconds = page_load_timeout_seconds
        # The display to use. If it's None, the stream creates a virtual one.
        self.existing_display_var = display_var

        self.display = None
        self.display_var = None
        self.driver = None
        self.gst_pipeline = None
        self.video_track = None
        self.audio_track = None
        self.peer_connection = None

        # Only one request per stream is handled at a time. The bot may have given up on an earlier one that is still running.
        self.lock = asyncio.Lock()
        # Each stream has its own threads, so that blocking calls for one page never delay the other page's media
        self.executor = ThreadPoolExecutor(max_workers=6)

    def start_browser(self):
        if self.driver:
            return

        self.display_var = self.existing_display_var
        if not self.display_var:
            # manage_global_env=False because each stream has its own display
            # -noreset keeps the refresh rate that is set before Chrome connects to the display
            self.display = Display(visible=0, size=self.video_frame_size, manage_global_env=False, extra_args=["-noreset"])
            self.display.start()
            self.display_var = self.display.new_display_var
            self.update_draw_rate()

        self.driver = create_webpage_driver(self.video_frame_size, self.remote_debugging_port, self.display_var, self.page_load_strategy)
        if self.page_load_timeout_seconds:
            self.driver.set_page_load_timeout(self.page_load_timeout_seconds)

    def load_url(self, url):
        try:
            self.driver.get(url)
        except TimeoutException:
            # The bot waits for this call, so show a slow page while it is still loading instead of holding up the bot
            logger.warning("Webpage took too long to finish loading. Showing it anyway.")

    def start_capture(self):
        if self.gst_pipeline:
            return

        logger.info("Starting GStreamer capture pipeline")
        pipeline_desc = video_capture_pipeline_desc(self.display_var, self.video_frame_size, self.framerate)
        if self.carries_audio:
            pipeline_desc += AUDIO_CAPTURE_PIPELINE_DESC
        gst_pipeline = Gst.parse_launch(pipeline_desc)

        if gst_pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            gst_pipeline.set_state(Gst.State.NULL)
            raise RuntimeError("Failed to start GStreamer pipeline")
        logger.info("GStreamer capture pipeline is PLAYING")

        self.gst_pipeline = gst_pipeline
        width, height = self.video_frame_size
        self.video_track = GstVideoStreamTrack(sink=gst_pipeline.get_by_name("video_sink"), width=width, height=height, framerate=self.framerate, executor=self.executor)
        if self.carries_audio:
            self.audio_track = GstAudioStreamTrack(sink=gst_pipeline.get_by_name("audio_sink"), sample_rate=16000, channels=1, executor=self.executor)

    def update_draw_rate(self):
        """Chrome would draw the webpage 60 times per second, which uses a lot of CPU. Don't draw more frames than are captured."""
        display_var = self.display_var
        if not display_var:
            return
        try:
            set_display_refresh_rate(display_var, self.video_frame_size, max(self.framerate, self.MIN_DRAW_RATE))
        except Exception:
            logger.exception("Could not limit how often the webpage is drawn")

    def set_framerate(self, framerate):
        self.framerate = framerate
        if self.display:
            self.update_draw_rate()
            # A busy Chrome sometimes misses the change, so repeat it
            timer = threading.Timer(0.5, self.update_draw_rate)
            timer.daemon = True
            timer.start()
        if self.gst_pipeline:
            caps = Gst.Caps.from_string(video_capture_caps(self.video_frame_size, framerate))
            self.gst_pipeline.get_by_name("video_caps").set_property("caps", caps)

    def stop(self):
        """Stop the capture and close the browser. The stream can be started again afterwards."""
        gst_pipeline, driver, display = self.gst_pipeline, self.driver, self.display
        self.gst_pipeline = self.video_track = self.audio_track = self.driver = self.display = self.display_var = None

        # One failing must not leave the others running, or the page could still be heard in the meeting
        for name, stop_step in (
            ("capture pipeline", gst_pipeline and (lambda: gst_pipeline.set_state(Gst.State.NULL))),
            ("driver", driver and driver.quit),
            ("display", display and display.stop),
        ):
            try:
                if stop_step:
                    stop_step()
            except Exception as e:
                logger.warning(f"Error stopping {name} of webpage stream: {e}")


class WebpageStreamer:
    def __init__(
        self,
        video_frame_size,
    ):
        self.last_keepalive_time = None
        self.web_app = None

        # The bot decides which webpage each stream shows, and whether it's displayed through the webcam or screenshare
        self.streams = {
            # Always running. Uses the real display if there is one.
            "primary": WebpageStream(video_frame_size, carries_audio=True, remote_debugging_port=9222, display_var=os.environ.get("DISPLAY")),
            # Only runs when a second webpage is displayed. It must not hold up the bot for long, so it doesn't wait for images
            # and other subresources, or for slow pages.
            "secondary": WebpageStream(video_frame_size, carries_audio=False, remote_debugging_port=9223, page_load_strategy="eager", page_load_timeout_seconds=10),
        }

    def run(self):
        self.streams["primary"].start_browser()

        self.load_webapp()

    # This is a workaround to avoid chrome blocking requests to localhost
    # We constantly check to see if the browser process has set the window.__attendeeUpstreamAudioRequest object.
    # If it has, we make the request to the /offer_meeting_audio endpoint.
    # Previously, the browser made this request directly.
    async def bridge_upstream_audio_requests(self, stream):
        while True:
            await asyncio.sleep(0.1)

            driver = stream.driver
            if not driver:
                continue

            try:
                req = await asyncio.get_running_loop().run_in_executor(
                    stream.executor,
                    lambda: driver.execute_script("return window.__attendeeUpstreamAudioRequest || null;"),
                )
            except Exception:
                continue

            if not req or req.get("status") != "pending" or not req.get("offer"):
                continue

            logger.info(f"Upstream audio request: {req}")

            try:
                response = await asyncio.get_running_loop().run_in_executor(
                    stream.executor,
                    lambda: requests.post(
                        "http://localhost:8000/offer_meeting_audio",
                        json=req["offer"],
                        timeout=10,
                    ),
                )

                if not response.ok:
                    error_text = response.text
                    await asyncio.get_running_loop().run_in_executor(
                        stream.executor,
                        lambda: driver.execute_script(
                            """
                            if (window.__attendeeUpstreamAudioRequest &&
                                window.__attendeeUpstreamAudioRequest.status === "pending") {
                                window.__attendeeUpstreamAudioRequest.status = "error";
                                window.__attendeeUpstreamAudioRequest.error = arguments[0];
                            }
                            """,
                            f"Upstream audio error: {response.status_code} {error_text}",
                        ),
                    )
                    logger.error(f"Upstream audio error: {response.status_code} {error_text}")
                    continue

                answer = response.json()

                await asyncio.get_running_loop().run_in_executor(
                    stream.executor,
                    lambda: driver.execute_script(
                        """
                        if (window.__attendeeUpstreamAudioRequest &&
                            window.__attendeeUpstreamAudioRequest.status === "pending") {
                            window.__attendeeUpstreamAudioRequest.status = "done";
                            window.__attendeeUpstreamAudioRequest.answer = arguments[0];
                        }
                        """,
                        answer,
                    ),
                )
                logger.info(f"Upstream audio answer: {answer}")
            except Exception as e:
                await asyncio.get_running_loop().run_in_executor(
                    stream.executor,
                    lambda: driver.execute_script(
                        """
                        if (window.__attendeeUpstreamAudioRequest &&
                            window.__attendeeUpstreamAudioRequest.status === "pending") {
                            window.__attendeeUpstreamAudioRequest.status = "error";
                            window.__attendeeUpstreamAudioRequest.error = arguments[0];
                        }
                        """,
                        "Unknown upstream audio error",
                    ),
                )
                logger.error(f"Unknown upstream audio error: {e}")

    async def keepalive_monitor(self):
        """Monitor keepalive status and shutdown if no keepalive received in the last 15 minutes."""

        self.last_keepalive_time = time.time()

        while True:
            await asyncio.sleep(60)  # Check every minute

            current_time = time.time()
            time_since_last_keepalive = current_time - self.last_keepalive_time

            if time_since_last_keepalive > 900:  # More than 15 minutes since last keepalive
                logger.warning(f"No keepalive received in {time_since_last_keepalive:.1f} seconds. Shutting down process.")
                await self.shutdown_process()
                break

    async def shutdown_process(self):
        """Gracefully shutdown the process."""
        try:
            for stream in self.streams.values():
                stream.stop()
            if self.web_app:
                await self.web_app.shutdown()
            logger.info("Process shutting down")
        except Exception as e:
            logger.error(f"Error during shutdown: {e}")
        finally:
            os._exit(0)

    def load_webapp(self):
        pcs = set()

        # will hold the *original* upstream AudioStreamTrack
        # from the first client that posts to /offer
        # The MediaRelay is necessary because it creates a small buffer. Without it audio quality is degraded.
        UPSTREAM_AUDIO_RELAY = MediaRelay()
        UPSTREAM_AUDIO_TRACK_KEY = "upstream_audio_track"

        async def offer_meeting_audio(req):
            """
            POST /offer_meeting_audio
            Return an SDP answer that *sends* the upstream audio (if present)
            to this new peer connection (listen-only client).
            """
            params = await req.json()
            offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

            # Do we have an upstream audio yet?
            upstream = req.app.get(UPSTREAM_AUDIO_TRACK_KEY)
            if upstream is None:
                return web.Response(status=409, text="No upstream audio has been published yet.")

            pc = RTCPeerConnection()
            pcs.add(pc)

            # Re-broadcast using the relay so multiple listeners are OK
            rebroadcast_track = UPSTREAM_AUDIO_RELAY.subscribe(upstream)
            pc.addTrack(rebroadcast_track)

            @pc.on("connectionstatechange")
            async def _on_state():
                if pc.connectionState in ("failed", "closed", "disconnected"):
                    await pc.close()
                    pcs.discard(pc)

            await pc.setRemoteDescription(offer)
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return web.json_response({"sdp": pc.localDescription.sdp, "type": pc.localDescription.type})

        def stream_endpoint(handler):
            """For endpoints that act on one of the streams. The request says which one."""

            async def handle(req):
                stream = self.streams[(await req.json()).get("stream", "primary")]
                async with stream.lock:
                    return await handler(req, stream)

            return handle

        async def run_blocking(stream, function, *args):
            # Must not block the event loop, because the other stream's media is being sent from it
            return await asyncio.get_running_loop().run_in_executor(stream.executor, function, *args)

        async def offer(req, stream):
            """Start the stream's browser and capture if they aren't running, and return an SDP answer that sends them."""
            params = await req.json()
            offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

            # Lazy-start capture so we don't accumulate latency before WebRTC is up
            await run_blocking(stream, stream.start_browser)
            await run_blocking(stream, stream.start_capture)

            pc = RTCPeerConnection()
            pcs.add(pc)
            stream.peer_connection = pc

            # --- server-to-client: send GStreamer-captured video/audio ---
            for track in (stream.video_track, stream.audio_track):
                if track is not None:
                    pc.addTrack(track)

            @pc.on("track")
            def on_track(track):
                if track.kind == "audio":
                    # store the ORIGINAL upstream track for rebroadcast
                    req.app[UPSTREAM_AUDIO_TRACK_KEY] = track
                    logger.info("Upstream audio track set for rebroadcast.")

            @pc.on("connectionstatechange")
            async def _on_state():
                if pc.connectionState in ("failed", "closed", "disconnected"):
                    await pc.close()
                    pcs.discard(pc)

            await pc.setRemoteDescription(offer)
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return web.json_response({"sdp": pc.localDescription.sdp, "type": pc.localDescription.type})

        async def start_streaming(req, stream):
            """Load a url in the stream's browser."""
            data = await req.json()
            webpage_url = data.get("url")
            if not webpage_url:
                return web.json_response({"error": "URL is required"}, status=400)

            logger.info(f"Starting streaming to {webpage_url}")
            await run_blocking(stream, stream.load_url, webpage_url)

            return web.json_response({"status": "success"})

        async def set_framerate(req, stream):
            """Change the framerate of the stream's video. Can be used before the stream is started."""
            data = await req.json()
            await run_blocking(stream, stream.set_framerate, int(data["framerate"]))
            return web.json_response({"status": "success"})

        async def stop_streaming(req, stream):
            """Close the stream's peer connection and browser."""
            if stream.peer_connection:
                await stream.peer_connection.close()
                pcs.discard(stream.peer_connection)
                stream.peer_connection = None
            await run_blocking(stream, stream.stop)
            return web.json_response({"status": "success"})

        async def keepalive(req):
            """Keepalive endpoint to reset the timeout timer."""
            self.last_keepalive_time = time.time()
            logger.info("Keepalive received")
            return web.json_response({"status": "alive", "timestamp": self.last_keepalive_time})

        async def shutdown(req):
            """Shutdown endpoint to gracefully shutdown the process."""
            logger.info("Shutting down process via API endpoint")
            await self.shutdown_process()
            return web.json_response({"status": "success"})

        port = 8000

        app = web.Application()
        self.web_app = app

        # Start keepalive monitoring task
        async def init_keepalive_monitor(app):
            """Initialize keepalive monitoring when the app starts"""
            logger.info("Starting keepalive monitoring task")
            asyncio.create_task(self.keepalive_monitor())
            logger.info("Started keepalive monitoring task")

        async def init_upstream_audio_bridge(app):
            """Initialize upstream audio bridge when the app starts"""
            logger.info("Starting upstream audio bridge task")
            for stream in self.streams.values():
                asyncio.create_task(self.bridge_upstream_audio_requests(stream))
            logger.info("Started upstream audio bridge task")

        app.on_startup.append(init_keepalive_monitor)
        app.on_startup.append(init_upstream_audio_bridge)

        # Add CORS handling for preflight requests
        async def handle_cors_preflight(request):
            """Handle CORS preflight requests"""
            return web.Response(
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type",
                    "Access-Control-Max-Age": "86400",
                }
            )

        # Add CORS headers to all responses
        @web.middleware
        async def add_cors_headers(request, handler):
            """Add CORS headers to all responses"""
            response = await handler(request)
            response.headers.update(
                {
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type",
                }
            )
            return response

        app.middlewares.append(add_cors_headers)

        app.router.add_post("/start_streaming", stream_endpoint(start_streaming))
        app.router.add_post("/set_framerate", stream_endpoint(set_framerate))
        app.router.add_post("/stop_streaming", stream_endpoint(stop_streaming))

        app.router.add_post("/keepalive", keepalive)
        app.router.add_options("/keepalive", handle_cors_preflight)

        app.router.add_post("/shutdown", shutdown)
        app.router.add_options("/shutdown", handle_cors_preflight)

        app.router.add_post("/offer", stream_endpoint(offer))
        app.router.add_options("/offer", handle_cors_preflight)

        app.router.add_post("/offer_meeting_audio", offer_meeting_audio)  # SDP exchange
        app.router.add_options("/offer_meeting_audio", handle_cors_preflight)

        web.run_app(app, host="0.0.0.0", port=port)
