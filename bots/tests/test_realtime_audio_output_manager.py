import numpy as np
from django.test import SimpleTestCase

from bots.bot_controller.realtime_audio_output_manager import RealtimeAudioOutputManager


class TestRealtimeAudioOutputManager(SimpleTestCase):
    def test_upsample_returns_bytes_when_sample_rates_match(self):
        manager = RealtimeAudioOutputManager(play_raw_audio_callback=None, sleep_time_between_chunks_seconds=0, output_sample_rate=48000)
        chunk = np.arange(4800, dtype=np.int16).tobytes()

        upsampled = manager.upsample_chunk_to_output_sample_rate(chunk, 48000)
        self.assertIsInstance(upsampled, bytes)
        self.assertEqual(upsampled, chunk)
