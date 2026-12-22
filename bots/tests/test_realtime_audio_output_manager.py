import threading

import numpy as np
from django.test import SimpleTestCase

from bots.bot_controller.realtime_audio_output_manager import RealtimeAudioOutputManager


def pcm_chunk(sample_rate, duration_seconds=0.1):
    return np.arange(int(sample_rate * duration_seconds), dtype=np.int16).tobytes()


class TestRealtimeAudioOutputManager(SimpleTestCase):
    def test_upsample_returns_bytes_when_sample_rates_match(self):
        manager = RealtimeAudioOutputManager(play_raw_audio_callback=None, sleep_time_between_chunks_seconds=0, output_sample_rate=48000)
        chunk = pcm_chunk(48000)

        upsampled = manager.upsample_chunk_to_output_sample_rate(chunk, 48000)
        self.assertIsInstance(upsampled, bytes)
        self.assertEqual(upsampled, chunk)

    def test_audio_at_the_output_sample_rate_is_played(self):
        played = []
        done = threading.Event()

        def play_raw_audio(bytes, sample_rate):
            played.append((bytes, sample_rate))
            done.set()

        manager = RealtimeAudioOutputManager(play_raw_audio_callback=play_raw_audio, sleep_time_between_chunks_seconds=0, output_sample_rate=48000)
        chunk = pcm_chunk(48000)
        manager.add_chunk(chunk, 48000)

        self.assertTrue(done.wait(timeout=5))
        manager.cleanup()
        self.assertEqual(len(played), 1)
        played_bytes, played_sample_rate = played[0]
        self.assertIsInstance(played_bytes, bytes)
        self.assertEqual(played_bytes, chunk)
        self.assertEqual(played_sample_rate, 48000)
