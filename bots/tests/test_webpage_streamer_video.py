import numpy as np
from aiortc import rtp
from aiortc.codecs.vpx import Vp8Decoder, vp8_depayload
from aiortc.jitterbuffer import JitterFrame
from aiortc.mediastreams import VIDEO_CLOCK_RATE, VIDEO_TIME_BASE
from av import AudioFrame, VideoFrame
from django.test import SimpleTestCase

# Keep a reference to aiortc's own function, because importing the webpage streamer replaces it
original_compute_audio_level_dbov = rtp.compute_audio_level_dbov

from bots.webpage_streamer import aiortc_tuning
from bots.webpage_streamer.webpage_streamer import GstVideoStreamTrack

SECOND_NS = 1_000_000_000


class UnchangedFramesTest(SimpleTestCase):
    def sent_frames(self, frames, framerate=15):
        track = GstVideoStreamTrack(sink=None, width=2, height=2)
        return [i for i, data in enumerate(frames) if track._is_needed(data, i * SECOND_NS // framerate)]

    def test_every_changed_frame_is_sent(self):
        self.assertEqual(self.sent_frames([bytes([i]) for i in range(100)]), list(range(100)))

    def test_unchanged_frames_are_sent_once_per_second_after_a_few_repeats(self):
        sent = self.sent_frames([b"a"] * 60)
        self.assertEqual(sent[:6], [0, 1, 2, 3, 4, 5])
        self.assertEqual(sent[6:], [20, 35, 50])

    def test_change_after_unchanged_frames_is_sent_immediately(self):
        sent = self.sent_frames([b"a"] * 30 + [b"b"] * 10)
        self.assertEqual([i for i in sent if i >= 30], [30, 31, 32, 33, 34, 35])


class AiortcTuningTest(SimpleTestCase):
    def test_audio_level_is_the_same_as_aiortcs(self):
        random = np.random.default_rng(0)
        for layout, channels in (("mono", 1), ("stereo", 2)):
            for amplitude in (0, 1, 30, 1000, 40000):
                samples = random.normal(0, 1, 960 * channels) * amplitude
                frame = AudioFrame(format="s16", layout=layout, samples=960)
                frame.planes[0].update(samples.clip(-32768, 32767).astype(np.int16).tobytes())
                self.assertEqual(aiortc_tuning.compute_audio_level_dbov(frame), original_compute_audio_level_dbov(frame))

    def test_low_bandwidth_estimate_is_ignored(self):
        encoder = aiortc_tuning.WebpageVp8Encoder()
        encoder.target_bitrate = 250_000
        self.encode(encoder, 0)
        self.assertEqual(encoder.cfg.rc_target_bitrate, aiortc_tuning.VIDEO_BITRATE // 1000)

    def test_bitrate_stays_near_the_limit(self):
        encoder = aiortc_tuning.WebpageVp8Encoder()
        random = np.random.default_rng(0)
        sizes = [sum(map(len, self.encode(encoder, i, noise=random.integers(0, 64, (240, 320)))[1])) for i in range(45)]
        self.assertLess(sum(sizes[15:]) * 8 / 2, aiortc_tuning.VIDEO_BITRATE * 1.2)

    def test_encoded_video_looks_like_the_webpage(self):
        encoder = aiortc_tuning.WebpageVp8Encoder()
        decoder = Vp8Decoder()
        for i in range(10):
            frame, payloads = self.encode(encoder, i)
            decoded = decoder.decode(JitterFrame(data=b"".join(vp8_depayload(p) for p in payloads), timestamp=i))[0]
            mean_squared_error = np.mean((self.luma(frame) - self.luma(decoded)) ** 2)
            self.assertGreater(10 * np.log10(255**2 / mean_squared_error), 45)

    def luma(self, frame):
        return np.frombuffer(frame.planes[0], np.uint8).reshape(frame.height, -1)[:, : frame.width].astype(np.int32)

    def encode(self, encoder, i, width=320, height=240, noise=0):
        # A moving gradient with sharp edges
        y, x = np.mgrid[0:height, 0:width]
        luma = ((x + y + i * 3) % 128 + 64 * ((x // 20 + i) % 2) + noise).astype(np.uint8)
        frame = VideoFrame(format="yuv420p", width=width, height=height)
        for plane, data in zip(frame.planes, (luma, np.full((height // 2, width // 2), 128, np.uint8), np.full((height // 2, width // 2), 90, np.uint8))):
            padded = np.zeros((plane.height, plane.line_size), np.uint8)
            padded[:, : plane.width] = data
            plane.update(padded.tobytes())
        frame.pts = i * VIDEO_CLOCK_RATE // 15
        frame.time_base = VIDEO_TIME_BASE
        return frame, encoder.encode(frame)[0]
