"""Makes aiortc use less CPU for streaming webpages. It has no options for these, so its internals are replaced."""

import math

import numpy as np
from aiortc import codecs, rtcrtpsender
from aiortc.codecs import vpx
from aiortc.codecs._vpx import ffi, lib

# aiortc sends every packet from Python's main thread, so a higher bitrate can make the audio fall behind
VIDEO_BITRATE = 3_000_000


class WebpageVp8Encoder(vpx.Vp8Encoder):
    # aiortc's settings are meant for cameras. Its noise reduction uses a lot of CPU and blurs webpages, which have no noise.
    CODEC_CONTROLS = {
        "VP8E_SET_NOISE_SENSITIVITY": 0,
        # Skip blocks that barely changed. This is the recommended value for screen sharing.
        "VP8E_SET_STATIC_THRESHOLD": 100,
        "VP8E_SET_CPUUSED": -12,
    }

    # The receiver's bandwidth estimate follows what is sent, so it drops while a webpage doesn't change, and the video would
    # look bad when the webpage starts moving again. The bot is in the same cluster, so there's always enough bandwidth.
    @property
    def target_bitrate(self):
        return VIDEO_BITRATE

    @target_bitrate.setter
    def target_bitrate(self, bitrate):
        pass

    def __init__(self):
        super().__init__()
        vpx.Vp8Encoder.target_bitrate.fset(self, VIDEO_BITRATE)

    def encode(self, frame, force_keyframe=False):
        previous_codec = self.codec
        result = super().encode(frame, force_keyframe)
        # The codec is created when the first frame is encoded, and again when the frame size changes
        if self.codec is not previous_codec:
            for control, value in self.CODEC_CONTROLS.items():
                lib.vpx_codec_control_(self.codec, getattr(lib, control), ffi.cast("int", value))
        return result


def number_of_threads(pixels, cpus):
    # Encoder threads busy-wait for each other, so more of them use more CPU for the same frame
    return 1 if pixels <= 1280 * 720 else 2


def compute_audio_level_dbov(frame):
    """Same result as aiortc's function, which loops over the samples in Python."""
    samples = np.frombuffer(bytes(frame.planes[0]), dtype=np.int16).astype(np.float64)
    rms = math.sqrt(np.dot(samples, samples) / (frame.samples * 32767 * 32767))
    return round(max(-127, min(0, 20 * math.log10(rms)))) if rms > 0 else -127


def apply():
    vpx.MAX_BITRATE = VIDEO_BITRATE
    codecs.Vp8Encoder = WebpageVp8Encoder
    vpx.number_of_threads = number_of_threads
    rtcrtpsender.rtp.compute_audio_level_dbov = compute_audio_level_dbov
