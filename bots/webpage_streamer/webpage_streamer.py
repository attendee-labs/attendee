import logging

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.service import Service

logger = logging.getLogger(__name__)

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import gi
import numpy as np
import requests
from aiohttp import web
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay
from av import AudioFrame, VideoFrame
from pyvirtualdisplay import Display

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
from gi.repository import Gst, GstApp

Gst.init(None)

os.environ["PULSE_LATENCY_MSEC"] = "20"


class GstVideoStreamTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self, sink, width, height, framerate=15, executor=None):
        super().__init__()
        self._sink = sink
        self._executor = executor
        self._width = width
        self._height = height
        self._framerate = framerate
        self._base_pts_ns = None

    def _pull_sample(self):
        return self._sink.emit("pull-sample")

    async def recv(self) -> VideoFrame:
        loop = asyncio.get_running_loop()
        sample = await loop.run_in_executor(self._executor, self._pull_sample)
        if sample is None:
            raise asyncio.CancelledError("Video pipeline ended")

        buffer = sample.get_buffer()
        pts_ns = buffer.pts

        ok, mapinfo = buffer.map(Gst.MapFlags.READ)
        if not ok:
            raise RuntimeError("Could not map video buffer")

        try:
            data = memoryview(mapinfo.data)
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
        finally:
            buffer.unmap(mapinfo)

        if self._base_pts_ns is None:
            self._base_pts_ns = pts_ns

        rel_ns = pts_ns - self._base_pts_ns

        # Reuse the same μs time base as audio for nice alignment
        frame.time_base = Fraction(1, 1_000_000)
        frame.pts = rel_ns // 1_000

        return frame


class GstAudioStreamTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(
        self,
        sink: GstApp.AppSink,
        sample_rate: int = 16000,
        channels: int = 2,
    ):
        super().__init__()
        self._sink = sink
        self._sample_rate = sample_rate
        self._channels = channels
        self._base_pts_ns = None

    def _pull_sample(self):
        return self._sink.emit("pull-sample")

    async def recv(self) -> AudioFrame:
        loop = asyncio.get_running_loop()
        sample = await loop.run_in_executor(None, self._pull_sample)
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


def video_capture_pipeline_desc(display_var, video_frame_size, framerate=15):
    width, height = video_frame_size
    return f"""
            ximagesrc display-name={display_var} use-damage=0 show-pointer=false
                ! video/x-raw,framerate={framerate}/1,width={width},height={height}
                ! videoconvert
                ! video/x-raw,format=I420,width={width},height={height}
                ! queue max-size-buffers=5 max-size-time=0 leaky=downstream
                ! appsink name=video_sink emit-signals=false max-buffers=1 drop=true
    """


def create_webpage_driver(video_frame_size, remote_debugging_port, env=None, page_load_strategy="normal"):
    """Launch a Chrome that shows a webpage fullscreen and gives it the meeting audio as its microphone.
    If env is given, chromedriver and Chrome run with that environment instead of this process's."""
    options = webdriver.ChromeOptions()
    options.page_load_strategy = page_load_strategy

    options.add_argument("--autoplay-policy=no-user-gesture-required")
    options.add_argument("--use-fake-device-for-media-stream")
    # options.add_argument("--use-fake-ui-for-media-stream")
    options.add_argument(f"--window-size={video_frame_size[0]},{video_frame_size[1]}")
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

    driver = webdriver.Chrome(options=options, service=Service(executable_path="/usr/local/bin/chromedriver", env=env))
    logger.info(f"web driver server initialized at port {driver.service.port}")

    with open("bots/webpage_streamer/webpage_streamer_payload.js", "r") as file:
        payload_code = file.read()

    combined_code = f"""
            {payload_code}
        """

    # Add the combined script to execute on new document
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": combined_code})

    return driver


class AdditionalScreensharePage:
    """A second webpage, shown through the bot's screenshare while the main webpage is shown through its webcam.

    It has its own Chrome and virtual display, which only exist while it is being shown. Only its video is captured here.
    Both Chromes play into the same audio device, so the main page's audio track already carries this page's sound.
    """

    PAGE_LOAD_TIMEOUT_SECONDS = 10
    # Two pages at 15 fps need so much CPU that the main page's audio falls behind when CPU is short
    FRAMERATE = 5

    def __init__(self, video_frame_size):
        self.video_frame_size = video_frame_size
        self.display = None
        self.driver = None
        self.gst_pipeline = None
        self.video_track = None
        # Has its own threads so that blocking calls for this page never delay the main page's media
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="additional-screenshare")

    def start(self, url):
        # manage_global_env=False because the main page's DISPLAY must not change
        self.display = Display(visible=0, size=self.video_frame_size, manage_global_env=False)
        self.display.start()

        self.driver = create_webpage_driver(
            self.video_frame_size,
            remote_debugging_port=9223,
            env={**os.environ, "DISPLAY": self.display.new_display_var},
            # The bot waits for the page to load, so don't also wait for its images and other subresources
            page_load_strategy="eager",
        )
        self.driver.set_page_load_timeout(self.PAGE_LOAD_TIMEOUT_SECONDS)
        self.load_url(url)

        self.gst_pipeline = Gst.parse_launch(video_capture_pipeline_desc(self.display.new_display_var, self.video_frame_size, self.FRAMERATE))
        if self.gst_pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Failed to start GStreamer pipeline for additional screenshare page")

        width, height = self.video_frame_size
        self.video_track = GstVideoStreamTrack(sink=self.gst_pipeline.get_by_name("video_sink"), width=width, height=height, framerate=self.FRAMERATE, executor=self.executor)

    def load_url(self, url):
        try:
            self.driver.get(url)
        except TimeoutException:
            # The bot waits for this call, so show a slow page while it is still loading instead of holding up the bot
            logger.warning(f"Additional screenshare page did not finish loading in {self.PAGE_LOAD_TIMEOUT_SECONDS} seconds. Showing it anyway.")

    def stop(self):
        def stop_pipeline():
            if self.gst_pipeline:
                self.gst_pipeline.set_state(Gst.State.NULL)

        def stop_driver():
            if self.driver:
                self.driver.quit()

        def stop_display():
            if self.display:
                self.display.stop()

        # One failing must not leave the others running, or the page could still be heard in the meeting
        for stop_step in (stop_pipeline, stop_driver, stop_display):
            try:
                stop_step()
            except Exception as e:
                logger.warning(f"Error in {stop_step.__name__} for additional screenshare page: {e}")
        self.executor.shutdown(wait=False)


class WebpageStreamer:
    def __init__(
        self,
        video_frame_size,
    ):
        self.driver = None
        self.video_frame_size = video_frame_size
        self.display_var_for_recording = None
        self.display = None
        self.last_keepalive_time = None
        self.web_app = None

        # GStreamer-related
        self._gst_pipeline = None
        self._gst_video_sink = None
        self._gst_audio_sink = None
        self._video_track = None
        self._audio_track = None

        # Set while a second webpage is being shown through the bot's screenshare
        self._additional_screenshare_page = None

    def _start_gstreamer_capture(self):
        if self._gst_pipeline:
            return

        width, height = self.video_frame_size
        display_var = self.display_var_for_recording

        pipeline_desc = f"""
            {video_capture_pipeline_desc(display_var, self.video_frame_size)}

            alsasrc device=default
                ! audio/x-raw,format=S16LE,channels=1,rate=16000
                ! audioconvert
                ! audioresample
                ! queue max-size-buffers=8000 leaky=downstream
                ! appsink name=audio_sink emit-signals=false max-buffers=8000 drop=true
        """

        logger.info("Starting GStreamer capture pipeline")
        self._gst_pipeline = Gst.parse_launch(pipeline_desc)

        self._gst_video_sink = self._gst_pipeline.get_by_name("video_sink")
        self._gst_audio_sink = self._gst_pipeline.get_by_name("audio_sink")

        if not self._gst_video_sink or not self._gst_audio_sink:
            raise RuntimeError("Failed to get GStreamer appsinks for audio/video")

        ret = self._gst_pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self._gst_pipeline.set_state(Gst.State.NULL)
            raise RuntimeError("Failed to start GStreamer pipeline")

        logger.info("GStreamer capture pipeline is PLAYING")

        self._video_track = GstVideoStreamTrack(
            sink=self._gst_video_sink,
            width=width,
            height=height,
            framerate=15,
        )
        self._audio_track = GstAudioStreamTrack(
            sink=self._gst_audio_sink,
            sample_rate=16000,
            channels=1,
        )

    def _stop_gstreamer_capture(self):
        if self._gst_pipeline:
            logger.info("Stopping GStreamer capture pipeline")
            self._gst_pipeline.set_state(Gst.State.NULL)
            self._gst_pipeline = None
            self._gst_video_sink = None
            self._gst_audio_sink = None
            self._video_track = None
            self._audio_track = None

    def run(self):
        self.display_var_for_recording = os.environ.get("DISPLAY")
        if os.environ.get("DISPLAY") is None:
            # Create virtual display only if no real display is available
            self.display = Display(visible=0, size=self.video_frame_size)
            self.display.start()
            self.display_var_for_recording = self.display.new_display_var

        self.driver = create_webpage_driver(self.video_frame_size, remote_debugging_port=9222)

        self.load_webapp()

    # This is a workaround to avoid chrome blocking requests to localhost
    # We constantly check to see if the browser process has set the window.__attendeeUpstreamAudioRequest object.
    # If it has, we make the request to the /offer_meeting_audio endpoint.
    # Previously, the browser made this request directly.
    async def bridge_upstream_audio_requests(self, driver, executor=None):
        while True:
            await asyncio.sleep(0.1)

            try:
                req = await asyncio.get_running_loop().run_in_executor(
                    executor,
                    lambda: driver.execute_script("return window.__attendeeUpstreamAudioRequest || null;"),
                )
            except Exception:
                continue

            if not req or req.get("status") != "pending" or not req.get("offer"):
                continue

            logger.info(f"Upstream audio request: {req}")

            try:
                response = await asyncio.get_running_loop().run_in_executor(
                    executor,
                    lambda: requests.post(
                        "http://localhost:8000/offer_meeting_audio",
                        json=req["offer"],
                        timeout=10,
                    ),
                )

                if not response.ok:
                    error_text = response.text
                    await asyncio.get_running_loop().run_in_executor(
                        executor,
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
                    executor,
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
                    executor,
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
            self._stop_gstreamer_capture()
            if self._additional_screenshare_page:
                self._additional_screenshare_page.stop()
            if self.driver:
                self.driver.quit()
            if self.display:
                self.display.stop()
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

        async def offer(req):
            params = await req.json()
            offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

            # Lazy-start capture so we don't accumulate latency before WebRTC is up
            if self._gst_pipeline is None:
                self._start_gstreamer_capture()

            pc = RTCPeerConnection()
            pcs.add(pc)

            # --- server-to-client: send GStreamer-captured video/audio ---
            v_track = self._video_track
            a_track = self._audio_track

            if v_track is not None:
                pc.addTrack(v_track)

            if a_track is not None:
                pc.addTrack(a_track)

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

        async def start_streaming(req):
            data = await req.json()
            webpage_url = data.get("url")
            if not webpage_url:
                return web.json_response({"error": "URL is required"}, status=400)

            print(f"Starting streaming to {webpage_url}")
            self.driver.get(webpage_url)

            return web.json_response({"status": "success"})

        # Only one additional screenshare request is handled at a time. The bot may have given up on an earlier one that is still running.
        additional_screenshare_lock = asyncio.Lock()
        additional_screenshare_pc = None
        additional_screenshare_audio_bridge_task = None

        async def close_additional_screenshare():
            nonlocal additional_screenshare_pc, additional_screenshare_audio_bridge_task
            page = self._additional_screenshare_page
            self._additional_screenshare_page = None
            if additional_screenshare_audio_bridge_task:
                additional_screenshare_audio_bridge_task.cancel()
                additional_screenshare_audio_bridge_task = None
            if additional_screenshare_pc:
                await additional_screenshare_pc.close()
                pcs.discard(additional_screenshare_pc)
                additional_screenshare_pc = None
            if page:
                await asyncio.get_running_loop().run_in_executor(None, page.stop)

        async def start_additional_screenshare(req):
            """Load a second webpage and return an SDP answer that sends its video."""
            nonlocal additional_screenshare_pc, additional_screenshare_audio_bridge_task
            data = await req.json()
            async with additional_screenshare_lock:
                await close_additional_screenshare()
                page = AdditionalScreensharePage(self.video_frame_size)
                self._additional_screenshare_page = page
                try:
                    # Loading must not block the event loop, because the main page is being streamed from it
                    await asyncio.get_running_loop().run_in_executor(page.executor, page.start, data["url"])
                    additional_screenshare_audio_bridge_task = asyncio.create_task(self.bridge_upstream_audio_requests(page.driver, page.executor))

                    pc = RTCPeerConnection()
                    pcs.add(pc)
                    additional_screenshare_pc = pc
                    pc.addTrack(page.video_track)
                    await pc.setRemoteDescription(RTCSessionDescription(sdp=data["sdp"], type=data["type"]))
                    await pc.setLocalDescription(await pc.createAnswer())
                except Exception as e:
                    logger.exception("Failed to start additional screenshare")
                    await close_additional_screenshare()
                    return web.json_response({"error": str(e)}, status=500)
                return web.json_response({"sdp": pc.localDescription.sdp, "type": pc.localDescription.type})

        async def update_additional_screenshare(req):
            """Load a different url in the second webpage. Its stream carries on."""
            data = await req.json()
            async with additional_screenshare_lock:
                page = self._additional_screenshare_page
                if page is None:
                    return web.json_response({"error": "Additional screenshare is not running"}, status=409)
                await asyncio.get_running_loop().run_in_executor(page.executor, page.load_url, data["url"])
                return web.json_response({"status": "success"})

        async def stop_additional_screenshare(req):
            async with additional_screenshare_lock:
                await close_additional_screenshare()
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
            asyncio.create_task(self.bridge_upstream_audio_requests(self.driver))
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

        app.router.add_post("/start_streaming", start_streaming)

        app.router.add_post("/start_additional_screenshare", start_additional_screenshare)
        app.router.add_post("/update_additional_screenshare", update_additional_screenshare)
        app.router.add_post("/stop_additional_screenshare", stop_additional_screenshare)

        app.router.add_post("/keepalive", keepalive)
        app.router.add_options("/keepalive", handle_cors_preflight)

        app.router.add_post("/shutdown", shutdown)
        app.router.add_options("/shutdown", handle_cors_preflight)

        app.router.add_post("/offer", offer)
        app.router.add_options("/offer", handle_cors_preflight)

        app.router.add_post("/offer_meeting_audio", offer_meeting_audio)  # SDP exchange
        app.router.add_options("/offer_meeting_audio", handle_cors_preflight)

        web.run_app(app, host="0.0.0.0", port=port)
