import logging
import time

from deepgram import (
    DeepgramClient,
    DeepgramClientOptions,
    LiveOptions,
    LiveTranscriptionEvents,
)

logger = logging.getLogger(__name__)


class DeepgramStreamingTranscriber:
    def __init__(self, *, deepgram_api_key, interim_results, language, model, sample_rate, metadata, callback, redaction_settings=None, replace_settings=None, mip_opt_out=None, base_url=None):
        # Configure the DeepgramClientOptions to enable KeepAlive for maintaining the WebSocket connection (only if necessary to your scenario)
        # A base_url (e.g. https://api.eu.deepgram.com) also applies to the websocket endpoint;
        # the SDK converts the scheme to wss://.
        client_options_kwargs = {"options": {"keepalive": "true"}}
        if base_url:
            client_options_kwargs["url"] = base_url
        config = DeepgramClientOptions(**client_options_kwargs)

        self.last_send_time = time.time()

        # Create a websocket connection using the DEEPGRAM_API_KEY from environment variables
        self.deepgram = DeepgramClient(deepgram_api_key, config)

        # Use the listen.live class to create the websocket connection
        self.dg_connection = self.deepgram.listen.websocket.v("1")

        def on_message(self, result, **kwargs):
            sentence = result.channel.alternatives[0].transcript
            if len(sentence) == 0:
                return
            logger.info(f"Transcription: {sentence}")

        self.dg_connection.on(LiveTranscriptionEvents.Transcript, on_message)

        def on_error(self, error, **kwargs):
            logger.error(f"Error in Deepgram streaming transcription: {error}")

        self.dg_connection.on(LiveTranscriptionEvents.Error, on_error)

        options = LiveOptions(
            model=model,
            smart_format=True,
            language=language,
            encoding="linear16",
            sample_rate=sample_rate,
            interim_results=interim_results,
            extra=metadata,
            callback=callback,
            redact=redaction_settings,
            replace=replace_settings,
        )
        # LiveOptions has no mip_opt_out field, but addons are appended to the websocket URL as query params.
        addons = {"mip_opt_out": "true"} if mip_opt_out else None

        self.dg_connection.start(options, addons=addons)

    def send(self, data):
        self.dg_connection.send(data)
        self.last_send_time = time.time()

    def finish(self):
        self.dg_connection.finish()
