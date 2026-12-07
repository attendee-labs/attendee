from types import SimpleNamespace

from django.test import SimpleTestCase

from bots.web_bot_adapter.web_bot_adapter import WebBotAdapter


class HandleCaptionUpdateTest(SimpleTestCase):
    def make_adapter(self):
        received = []
        adapter = SimpleNamespace(
            recording_paused=False,
            last_audio_message_processed_time=None,
            upsert_caption_callback=received.append,
            mask_transcript_if_required=lambda json_data: json_data,
        )
        return adapter, received

    def test_forwards_caption_with_device_id(self):
        adapter, received = self.make_adapter()
        caption = {"deviceId": "spaces/abc/devices/1", "captionId": 5, "version": 1, "isFinal": 1, "text": "Hello"}

        WebBotAdapter.handle_caption_update(adapter, {"type": "CaptionUpdate", "caption": caption})

        self.assertEqual(received, [caption])
        self.assertIsNotNone(adapter.last_audio_message_processed_time)

    def test_skips_caption_without_device_id(self):
        # Google Meet emits an empty placeholder caption without a deviceId. Forwarding it raised
        # KeyError('deviceId') in the caption manager, which killed the websocket handler.
        adapter, received = self.make_adapter()

        WebBotAdapter.handle_caption_update(adapter, {"type": "CaptionUpdate", "caption": {"captionId": 4, "version": 4, "isFinal": 0, "text": ""}})

        self.assertEqual(received, [])
        self.assertIsNone(adapter.last_audio_message_processed_time)

    def test_ignores_captions_while_recording_paused(self):
        adapter, received = self.make_adapter()
        adapter.recording_paused = True

        WebBotAdapter.handle_caption_update(adapter, {"type": "CaptionUpdate", "caption": {"deviceId": "d", "captionId": 1, "text": "x"}})

        self.assertEqual(received, [])
