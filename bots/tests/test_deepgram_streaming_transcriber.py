from unittest import TestCase, mock

from bots.transcription_providers.deepgram import deepgram_streaming_transcriber as module
from bots.transcription_providers.deepgram.deepgram_streaming_transcriber import DeepgramStreamingTranscriber


class DeepgramStreamingTranscriberTest(TestCase):
    """The streaming path must honor the same MIP opt-out and base URL as the pre-recorded path."""

    def _create(self, **kwargs):
        with mock.patch.object(module, "DeepgramClient") as client_cls, mock.patch.object(module, "DeepgramClientOptions") as options_cls:
            DeepgramStreamingTranscriber(
                deepgram_api_key="dg_key",
                interim_results=True,
                language="de",
                model="nova-3",
                sample_rate=16000,
                metadata=None,
                callback=None,
                **kwargs,
            )
        connection = client_cls.return_value.listen.websocket.v.return_value
        return options_cls, client_cls, connection

    def test_mip_opt_out_is_sent_as_addon(self):
        _, _, connection = self._create(mip_opt_out=True)

        connection.start.assert_called_once()
        self.assertEqual(connection.start.call_args.kwargs["addons"], {"mip_opt_out": "true"})

    def test_no_addon_without_mip_opt_out(self):
        _, _, connection = self._create(mip_opt_out=False)

        self.assertIsNone(connection.start.call_args.kwargs["addons"])

    def test_base_url_is_used_for_client(self):
        options_cls, client_cls, _ = self._create(base_url="https://api.eu.deepgram.com")

        options_cls.assert_called_once_with(options={"keepalive": "true"}, url="https://api.eu.deepgram.com")
        client_cls.assert_called_once_with("dg_key", options_cls.return_value)

    def test_default_url_without_base_url(self):
        options_cls, _, _ = self._create()

        options_cls.assert_called_once_with(options={"keepalive": "true"})


class DeepgramSdkWebsocketUrlTest(TestCase):
    """Guards the SDK behavior the transcriber relies on: base URL and addons end up in the websocket URL."""

    def test_eu_base_url_and_addon_build_eu_websocket_url(self):
        from deepgram.clients.common.v1.helpers import append_query_params, convert_to_websocket_url

        url = convert_to_websocket_url("https://api.eu.deepgram.com", "/v1/listen")
        url = append_query_params(url, {"model": "nova-3", "mip_opt_out": "true"})

        self.assertTrue(url.startswith("wss://api.eu.deepgram.com/v1/listen?"))
        self.assertIn("mip_opt_out=true", url)
