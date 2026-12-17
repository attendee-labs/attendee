import base64
import json
import logging
import os
from dataclasses import asdict

from django.conf import settings

logger = logging.getLogger(__name__)

import jsonschema
from dateutil.relativedelta import relativedelta
from django.utils import timezone
from drf_spectacular.utils import (
    OpenApiExample,
    extend_schema_field,
    extend_schema_serializer,
)
from rest_framework import serializers

from .automatic_leave_configuration import AutomaticLeaveConfiguration
from .bot_launchers import primary_launcher
from .bot_pod_creator.bot_pod_creator import fetch_bot_pod_spec
from .models import (
    AsyncTranscription,
    AsyncTranscriptionStates,
    Bot,
    BotChatMessageReactionActions,
    BotChatMessageToOptions,
    BotEventSubTypes,
    BotEventTypes,
    BotStates,
    Calendar,
    CalendarEvent,
    CalendarPlatform,
    CalendarStates,
    ChatMessageToOptions,
    MediaBlob,
    MeetingTypes,
    ParticipantEventTypes,
    Recording,
    RecordingFormats,
    RecordingResolutions,
    RecordingStates,
    RecordingTranscriptionStates,
    RecordingViews,
    TranscriptionProviders,
    ZoomOAuthConnection,
    ZoomOAuthConnectionStates,
)


def url_is_allowed_for_voice_agent(url):
    # If url is empty, allow it
    if not url:
        return True

    # If the environment variable is not set, allow all URLs
    if not os.getenv("VOICE_AGENT_URL_PREFIX_ALLOWLIST"):
        return True

    voice_agent_url_prefix_allowlist = os.getenv("VOICE_AGENT_URL_PREFIX_ALLOWLIST").split(",")
    return any(url.startswith(prefix) for prefix in voice_agent_url_prefix_allowlist)


def get_openai_model_enum():
    """Get allowed OpenAI models including custom env var if set"""
    default_models = ["gpt-4o-transcribe", "gpt-4o-mini-transcribe", "gpt-4o-transcribe-diarize", "gpt-transcribe"]
    custom_model = os.getenv("OPENAI_MODEL_NAME")
    if custom_model and custom_model not in default_models:
        return default_models + [custom_model]
    return default_models


def get_elevenlabs_language_codes():
    return [
        "afr",
        "amh",
        "ara",
        "asm",
        "ast",
        "aze",
        "bak",
        "bas",
        "bel",
        "ben",
        "bhr",
        "bod",
        "bos",
        "bre",
        "bul",
        "cat",
        "ceb",
        "ces",
        "chv",
        "ckb",
        "cnh",
        "cre",
        "cym",
        "dan",
        "dav",
        "deu",
        "div",
        "dyu",
        "ell",
        "eng",
        "epo",
        "est",
        "eus",
        "fao",
        "fas",
        "fil",
        "fin",
        "fra",
        "fry",
        "ful",
        "gla",
        "gle",
        "glg",
        "guj",
        "hat",
        "hau",
        "heb",
        "hin",
        "hrv",
        "hsb",
        "hun",
        "hye",
        "ibo",
        "ina",
        "ind",
        "isl",
        "ita",
        "jav",
        "jpn",
        "kab",
        "kan",
        "kas",
        "kat",
        "kaz",
        "kea",
        "khm",
        "kin",
        "kir",
        "kln",
        "kmr",
        "kor",
        "kur",
        "lao",
        "lat",
        "lav",
        "lij",
        "lin",
        "lit",
        "ltg",
        "ltz",
        "lug",
        "luo",
        "mal",
        "mar",
        "mdf",
        "mhr",
        "mkd",
        "mlg",
        "mlt",
        "mon",
        "mri",
        "mrj",
        "msa",
        "mya",
        "myv",
        "nan",
        "nep",
        "nhi",
        "nld",
        "nor",
        "nso",
        "nya",
        "oci",
        "ori",
        "orm",
        "oss",
        "pan",
        "pol",
        "por",
        "pus",
        "quy",
        "roh",
        "ron",
        "rus",
        "sah",
        "san",
        "sat",
        "sin",
        "skr",
        "slk",
        "slv",
        "smo",
        "sna",
        "snd",
        "som",
        "sot",
        "spa",
        "sqi",
        "srd",
        "srp",
        "sun",
        "swa",
        "swe",
        "tam",
        "tat",
        "tel",
        "tgk",
        "tha",
        "tig",
        "tir",
        "tok",
        "ton",
        "tsn",
        "tuk",
        "tur",
        "twi",
        "uig",
        "ukr",
        "umb",
        "urd",
        "uzb",
        "vie",
        "vot",
        "vro",
        "wol",
        "xho",
        "yid",
        "yor",
        "yue",
        "zgh",
        "zho",
        "zul",
        "zza",
    ]


from .meeting_url_utils import meeting_type_from_url, normalize_meeting_url
from .utils import is_valid_image, transcription_provider_from_bot_creation_data

# Define the schema once
BOT_IMAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["image/png", "image/jpeg"]},
        "data": {
            "type": "string",
        },
    },
    "required": ["type", "data"],
    "additionalProperties": False,
}

# Define the schema once
TRANSCRIPTION_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "enabled": {
            "type": "boolean",
            "description": "Set to false to disable transcription. Defaults to true.",
        },
        "deepgram": {
            "type": "object",
            "properties": {
                "callback": {"description": "The URL to send the transcriptions to. If used, the transcriptions will be sent directly from Deepgram to your server so you will not be able to access them via the Attendee API. See here for details: https://developers.deepgram.com/docs/callback", "type": "string"},
                "detect_language": {"description": "Whether to automatically detect the spoken language. Can only detect a single language for the entire audio. This is only supported for an older model and is not recommended. Please use language='multi' instead.", "type": "boolean"},
                "keyterms": {"description": "Improve recall of key terms or phrases in the transcript. This feature is only available for the nova-3 model in english, so you must set the language to 'en'. See here for details: https://developers.deepgram.com/docs/keyterm", "items": {"type": "string"}, "type": "array"},
                "keywords": {"description": "Improve recall of key terms or phrases in the transcript. This feature is only available for the nova-2 model. See here for details: https://developers.deepgram.com/docs/keywords", "items": {"type": "string"}, "type": "array"},
                "language": {"description": "The language code for transcription. Defaults to 'multi' if not specified, which selects the language automatically and can change the detected language in the middle of the audio. See here for available languages: https://developers.deepgram.com/docs/models-languages-overview.", "type": "string"},
                "model": {"description": "The model to use for transcription. Defaults to 'nova-3' if not specified, which is the recommended model for most use cases. See here for details: https://developers.deepgram.com/docs/models-languages-overview", "type": "string"},
                "redact": {"type": "array", "items": {"type": "string", "enum": ["pci", "pii", "numbers"]}, "uniqueItems": True, "description": "Array of redaction types to apply to transcription. Automatically removes or masks sensitive information like PII, PCI data, and numbers from transcripts. See here for details: https://developers.deepgram.com/docs/redaction"},
                "replace": {"type": "array", "items": {"type": "string"}, "description": "Array of terms to find and replace in the transcript. Each string should be in the format 'term_to_find:replacement_term' (e.g., 'kpis:Key Performance Indicators'). See here for details: https://developers.deepgram.com/docs/find-and-replace"},
                "use_eu_server": {"type": "boolean", "description": "Whether to use the EU server for transcription. Defaults to false."},
            },
            "additionalProperties": False,
        },
        "gladia": {
            "type": "object",
            "properties": {
                "language_config": {
                    "type": "object",
                    "properties": {
                        "languages": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "ISO 639-1 codes of the languages expected in the audio. If one language is passed, it's used as the transcription language. If empty, the language is detected among all supported languages. See here for available languages: https://docs.gladia.io/chapters/language/supported-languages",
                        },
                        "code_switching": {
                            "type": "boolean",
                            "description": "Whether the language can change between utterances. If false, the language is detected once at the start of the audio. Defaults to false. See details: https://docs.gladia.io/chapters/language/code-switching",
                        },
                    },
                    "additionalProperties": False,
                    "description": "Sent to Gladia as language_config. See details: https://docs.gladia.io/api-reference/v2/pre-recorded/init",
                },
                "model": {
                    "type": "string",
                    "enum": ["solaria-1", "solaria-3", "solaria-fusion"],
                    "description": "The Gladia model to use for transcription. Defaults to solaria-1. solaria-3 only supports English, French, German, Spanish and Italian, and does not support code switching. See details: https://docs.gladia.io/chapters/introduction/models",
                },
                "custom_vocabulary": {
                    "type": "boolean",
                    "description": "Whether to favor the words and phrases in custom_vocabulary_config in the transcript. See details: https://docs.gladia.io/chapters/audio-intelligence/custom-vocabulary",
                },
                "custom_vocabulary_config": {
                    "type": "object",
                    "properties": {
                        "vocabulary": {
                            "type": "array",
                            "items": {
                                "oneOf": [
                                    {"type": "string"},
                                    {
                                        "type": "object",
                                        "properties": {
                                            "value": {"type": "string", "description": "The word or phrase to favor in the transcript."},
                                            "intensity": {"type": "number", "minimum": 0, "maximum": 1, "description": "How readily the word replaces similar-sounding words. Overrides default_intensity."},
                                            "pronunciations": {"type": "array", "items": {"type": "string"}, "description": "Other ways the word can be pronounced."},
                                            "language": {"type": "string", "description": "ISO 639-1 code of the language the word is pronounced in."},
                                        },
                                        "required": ["value"],
                                        "additionalProperties": False,
                                    },
                                ]
                            },
                            "description": "The words or phrases to favor. Each item is a string or an object with value and optional intensity, pronunciations and language.",
                        },
                        "default_intensity": {"type": "number", "minimum": 0, "maximum": 1, "description": "Intensity for vocabulary items that don't set their own."},
                    },
                    "required": ["vocabulary"],
                    "additionalProperties": False,
                    "description": "Sent to Gladia as custom_vocabulary_config. Only used if custom_vocabulary is true. See details: https://docs.gladia.io/api-reference/v2/pre-recorded/init",
                },
                "custom_spelling": {
                    "type": "boolean",
                    "description": "Whether to apply the spellings in custom_spelling_config to the transcript. See details: https://docs.gladia.io/chapters/audio-intelligence/custom-spelling",
                },
                "custom_spelling_config": {
                    "type": "object",
                    "properties": {
                        "spelling_dictionary": {
                            "type": "object",
                            "additionalProperties": {"type": "array", "items": {"type": "string"}},
                            "description": 'Maps each spelling to write (case-sensitive) to the variants to replace (case-insensitive), e.g. {"SQL": ["sequel"]}.',
                        },
                    },
                    "required": ["spelling_dictionary"],
                    "additionalProperties": False,
                    "description": "Sent to Gladia as custom_spelling_config. Only used if custom_spelling is true. See details: https://docs.gladia.io/api-reference/v2/pre-recorded/init",
                },
                "code_switching_languages": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Deprecated, use language_config instead. The languages to transcribe the meeting in when using code switching. Ignored if language_config is set. See here for available languages: https://docs.gladia.io/chapters/language/supported-languages",
                },
                "enable_code_switching": {
                    "type": "boolean",
                    "description": "Deprecated, use language_config instead. Whether to use code switching to transcribe the meeting in multiple languages. Ignored if language_config is set.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        "openai": {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "enum": get_openai_model_enum(),
                    "description": "The OpenAI model to use for transcription",
                },
                "prompt": {
                    "type": "string",
                    "description": "Optional prompt to use for the OpenAI transcription",
                },
                "language": {
                    "type": "string",
                    "description": "The language to use for transcription. See here in the 'Set 1' column for available language codes: https://en.wikipedia.org/wiki/List_of_ISO_639_language_codes. This parameter is optional but if you know the language in advance, setting it will improve accuracy.",
                },
                "response_format": {
                    "type": "string",
                    "enum": ["json", "diarized_json"],
                    "description": "The format of the transcription response. Only applicable for gpt-4o-transcribe-diarize model. Defaults to diarized_json.",
                },
                "chunking_strategy": {
                    "oneOf": [
                        {"type": "string", "enum": ["auto"]},
                        {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": ["server_vad"], "description": "Must be set to server_vad to enable manual chunking using server side VAD."},
                                "prefix_padding_ms": {"type": "integer", "description": "Amount of audio to include before the VAD detected speech (in milliseconds). Defaults to 300."},
                                "silence_duration_ms": {"type": "integer", "description": "Duration of silence to detect speech stop (in milliseconds). With shorter values the model will respond more quickly, but may jump in on short pauses from the user. Defaults to 200."},
                                "threshold": {"type": "number", "description": "Sensitivity threshold (0.0 to 1.0) for voice activity detection. A higher threshold will require louder audio to activate the model, and thus might perform better in noisy environments. Defaults to 0.5."},
                            },
                            "required": ["type"],
                            "additionalProperties": False,
                        },
                    ],
                    "description": "The chunking strategy for transcription. Only applicable for gpt-4o-transcribe-diarize model. Defaults to auto. Can be 'auto' or a server_vad object with optional prefix_padding_ms, silence_duration_ms, and threshold parameters.",
                },
            },
            "required": ["model"],
            "additionalProperties": False,
        },
        "assembly_ai": {
            "type": "object",
            "properties": {
                "language_code": {
                    "type": "string",
                    "description": "The language code to use for transcription. See here for available languages: https://www.assemblyai.com/docs/speech-to-text/pre-recorded-audio/supported-languages",
                },
                "language_codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The languages spoken in the multi-language audio. Cannot be combined with language_code or language_detection. See details: https://www.assemblyai.com/docs/pre-recorded-audio/set-language-manually",
                },
                "language_detection": {
                    "type": "boolean",
                    "description": "Whether to automatically detect the spoken language.",
                },
                "language_confidence_threshold": {"type": "number", "minimum": 0, "maximum": 1, "description": "Fail if the confidence is below the threshold. Only used with language_detection. See details: https://www.assemblyai.com/docs/pre-recorded-audio/language-detection"},
                "keyterms_prompt": {"type": "array", "items": {"type": "string"}, "description": "List of words or phrases to boost in the transcript. Only supported for when using the 'slam-1' speech model. See AssemblyAI docs for details."},
                "custom_spelling": {"type": "array", "items": {"type": "object", "properties": {"from": {"type": "array", "items": {"type": "string"}}, "to": {"type": "string"}}, "required": ["from", "to"], "additionalProperties": False}, "description": "List of {from: [...], to: ...} entries that deterministically replace known misspellings with the correct spelling at the engine level, preserving word-level timestamps. See AssemblyAI docs for details."},
                "prompt": {"type": "string", "description": "Natural language prompt of up to 1500 words providing contextual information (e.g. meeting topic, participant names, domain terms) to bias transcription. Only supported for the 'universal-3-5-pro' speech model; ignored otherwise. See AssemblyAI docs for details."},
                "speech_model": {"type": "string", "description": "The speech model to use for transcription. See AssemblyAI docs for details. This parameter is deprecated, use the speech_models param instead."},
                "speech_models": {"type": "array", "items": {"type": "string"}, "uniqueItems": True, "description": "The speech models to use for transcription in order of preference. Defaults to ['universal-3-5-pro', 'universal-2']. See AssemblyAI docs for details."},
                "speaker_labels": {"type": "boolean", "description": "Whether to enable AssemblyAI's ML-based diarization. Only needed if multiple people are speaking into a single microphone. Defaults to false."},
                "use_eu_server": {"type": "boolean", "description": "Whether to use the EU server for transcription. Defaults to false."},
                "language_detection_options": {
                    "type": "object",
                    "properties": {"expected_languages": {"type": "array", "items": {"type": "string"}}, "fallback_language": {"type": "string"}, "code_switching": {"type": "boolean"}, "code_switching_confidence_threshold": {"type": "number", "minimum": 0, "maximum": 1}},
                    "description": "Options for controlling the automatic language detection. See AssemblyAI docs for details.",
                    "additionalProperties": False,
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        "meeting_closed_captions": {
            "type": "object",
            "properties": {
                "google_meet_language": {
                    "type": "string",
                    "enum": ["af-ZA", "sq-AL", "am-ET", "ar-EG", "ar-x-LEVANT", "ar-x-MAGHREBI", "ar-x-GULF", "ar-AE", "hy-AM", "az-AZ", "eu-ES", "bn-BD", "bg-BG", "my-MM", "ca-ES", "cmn-Hans-CN", "cmn-Hant-TW", "cs-CZ", "nl-NL", "en-US", "en-AU", "en-IN", "en-PH", "en-GB", "et-EE", "fil-PH", "fi-FI", "fr-FR", "fr-CA", "gl-ES", "ka-GE", "de-DE", "el-GR", "gu-IN", "iw-IL", "hi-IN", "hu-HU", "is-IS", "id-ID", "it-IT", "ja-JP", "jv-ID", "kn-IN", "kk-KZ", "km-KH", "rw-RW", "ko-KR", "lo-LA", "lv-LV", "lt-LT", "mk-MK", "ms-MY", "ml-IN", "mr-IN", "mn-MN", "ne-NP", "nso-ZA", "nb-NO", "fa-IR", "pl-PL", "pt-BR", "pt-PT", "ro-RO", "ru-RU", "sr-RS", "st-ZA", "si-LK", "sk-SK", "sl-SI", "es-MX", "es-ES", "su-ID", "sw", "ss-latn-ZA", "sv-SE", "ta-IN", "te-IN", "th-TH", "ve-ZA", "tn-latn-ZA", "tr-TR", "uk-UA", "ur-PK", "uz-UZ", "vi-VN", "xh-ZA", "ts-ZA", "zu-ZA"],
                    "description": "The language code for Google Meet closed captions (e.g. 'en-US'). See here for available languages and codes: https://docs.google.com/spreadsheets/d/1MN44lRrEBaosmVI9rtTzKMii86zGgDwEwg4LSj-SjiE",
                },
                "teams_language": {
                    "type": "string",
                    "enum": ["ar-sa", "ar-ae", "bg-bg", "ca-es", "zh-cn", "zh-hk", "zh-tw", "hr-hr", "cs-cz", "da-dk", "nl-be", "nl-nl", "en-au", "en-ca", "en-in", "en-nz", "en-gb", "en-us", "et-ee", "fi-fi", "fr-ca", "fr-fr", "de-de", "de-ch", "el-gr", "he-il", "hi-in", "hu-hu", "id-id", "it-it", "ja-jp", "ko-kr", "lv-lv", "lt-lt", "nb-no", "pl-pl", "pt-br", "pt-pt", "ro-ro", "ru-ru", "sr-rs", "sk-sk", "sl-si", "es-mx", "es-es", "sv-se", "th-th", "tr-tr", "uk-ua", "vi-vn", "cy-gb"],
                    "description": "The language code for Teams closed captions (e.g. 'en-us'). This will change the closed captions language for everyone in the meeting, not just the bot. See here for available languages and codes: https://docs.google.com/spreadsheets/d/1F-1iLJ_4btUZJkZcD2m5sF3loqGbB0vTzgOubwQTb5o/edit?usp=sharing",
                },
                "teams_language_enforcement_duration_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Number of seconds after the bot sets the Teams closed captions language during which it will change the language back if another participant changes it. This is needed because in Teams the closed captions language is a single setting shared by everyone in the meeting rather than set per participant, so any participant can change the language the bot is transcribing in. Only relevant if teams_language is set. Defaults to 0, meaning the language is never changed back.",
                },
                "zoom_language": {
                    "type": "string",
                    "enum": ["Arabic", "Cantonese", "Chinese (Simplified)", "Czech", "Danish", "Dutch", "English", "Estonian", "Finnish", "French", "French (Canada)", "German", "Hebrew", "Hindi", "Hungarian", "Indonesian", "Italian", "Japanese", "Korean", "Malay", "Persian", "Polish", "Portuguese", "Romanian", "Russian", "Spanish", "Swedish", "Tagalog", "Tamil", "Telugu", "Thai", "Turkish", "Ukrainian", "Vietnamese"],
                    "description": "The language to use for Zoom closed captions. (e.g. 'Spanish'). This will change the closed captions language for everyone in the meeting, not just the bot.",
                },
                "merge_consecutive_captions": {"type": "boolean", "description": "The captions from Google Meet can end in the middle of a sentence, which is not ideal. This setting deals with that by merging consecutive captions for a given speaker that occur close together in time. Turned off by default."},
            },
            "required": [],
            "additionalProperties": False,
        },
        "sarvam": {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "description": "The Sarvam model to use for transcription",
                },
                "language_code": {
                    "type": "string",
                    "enum": ["unknown", "hi-IN", "bn-IN", "kn-IN", "ml-IN", "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN", "en-IN", "gu-IN"],
                    "description": "The language code to use for transcription",
                },
                "mode": {"type": "string", "enum": ["transcribe", "translate", "verbatim", "translit", "codemix"], "description": "Mode of operation."},
            },
            "required": [],
            "additionalProperties": False,
        },
        "elevenlabs": {
            "type": "object",
            "properties": {
                "model_id": {"type": "string", "description": "The ElevenLabs model to use for transcription", "enum": ["scribe_v1", "scribe_v1_experimental", "scribe_v2"]},
                "language_code": {
                    "type": "string",
                    "description": "An ISO-639-1 or ISO-639-3 language_code corresponding to the language of the audio file.",
                    "enum": get_elevenlabs_language_codes(),
                },
                "tag_audio_events": {"type": "boolean", "description": "Whether to tag audio events like 'laughter' in the transcription. Audio events are not included in the transcript's words."},
                "keyterms": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 49, "pattern": "^\\s*[^<>{}\\[\\]\\\\\\s]+(\\s+[^<>{}\\[\\]\\\\\\s]+){0,4}\\s*$"},
                    "maxItems": 1000,
                    "description": "A list of keyterms to bias the transcription towards. At most 1000 keyterms, each less than 50 characters and at most 5 words, without the characters < > { } [ ] \\. Supported by Scribe v2 models. ElevenLabs charges extra for keyterms. See here for details: https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/batch/keyterm-prompting",
                },
                "diarize": {"type": "boolean", "description": "Whether to annotate which speaker is currently talking in the uploaded file. Only needed if multiple people are speaking into a single microphone."},
                "num_speakers": {"type": "integer", "minimum": 1, "maximum": 32, "description": "The maximum amount of speakers talking in the uploaded file. Can help with predicting who speaks when. Defaults to the maximum the model supports."},
                "diarization_threshold": {"type": "number", "minimum": 0.1, "maximum": 0.4, "description": "Diarization threshold to apply during speaker diarization. A higher value predicts fewer speakers. Can only be set when diarize is true and num_speakers is not set. Defaults to a model-based threshold (usually 0.22)."},
                "use_eu_server": {"type": "boolean", "description": "Whether to use ElevenLabs' EU data residency server (api.eu.residency.elevenlabs.io). This is an ElevenLabs Enterprise feature and needs an API key from the EU workspace. Defaults to false."},
            },
            "required": ["model_id"],
            "dependentSchemas": {"diarization_threshold": {"properties": {"diarize": {"const": True}}, "required": ["diarize"], "not": {"required": ["num_speakers"]}}},
            "additionalProperties": False,
        },
        "kyutai": {
            "type": "object",
            "properties": {
                "server_url": {
                    "type": "string",
                    "description": ("The WebSocket URL of the Kyutai STT server (e.g., 'wss://your-domain.com/api/asr-streaming'). Must start with ws:// or wss://. If not provided, will use the server_url from project credentials."),
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        "custom_async": {
            "type": "object",
            "description": "Custom self-hosted transcription service with async processing. Additional properties will be sent as form data in the request. Only supported if self-hosting Attendee.",
            "required": [],
            "additionalProperties": True,
        },
        "custom_async_v2": {
            "type": "object",
            "properties": {
                "headers": {
                    "type": "object",
                    "description": "Key-value pairs to be sent as headers in the request to the custom transcription service.",
                    "additionalProperties": {"type": "string"},
                },
                "form_data": {
                    "type": "object",
                    "description": "Key-value pairs to be sent as form data in the request to the custom transcription service.",
                },
            },
            "description": "Custom self-hosted transcription service with async processing. Use `headers` for HTTP request headers (e.g. auth tokens) and `form_data` for multipart form fields sent alongside the audio file. Only supported if self-hosting Attendee.",
            "required": [],
            "additionalProperties": True,
        },
    },
    "required": [],
    "additionalProperties": False,
}


def _validate_metadata_attribute(value):
    if value is None:
        return value

    # Check if it's a dict
    if not isinstance(value, dict):
        raise serializers.ValidationError("Metadata must be an object not an array or other type")

    # Make sure there is at least one key
    if not value:
        raise serializers.ValidationError("Metadata must have at least one key")

    # Check if all values are strings
    if settings.REQUIRE_STRING_VALUES_IN_METADATA:
        for key, val in value.items():
            if not isinstance(val, str):
                raise serializers.ValidationError(f"Value for key '{key}' must be a string")

    # Check if all keys are strings
    for key in value.keys():
        if not isinstance(key, str):
            raise serializers.ValidationError("All keys in metadata must be strings")

    # Make sure the total length of the stringified metadata is less than MAX_METADATA_LENGTH characters
    if len(json.dumps(value)) > settings.MAX_METADATA_LENGTH:
        raise serializers.ValidationError(f"Metadata must be less than {settings.MAX_METADATA_LENGTH} characters")

    return value


class BotValidationMixin:
    """Mixin class providing validation for common attributes used in both patching and creating bots."""

    def validate_bot_name(self, value):
        if value is not None and value:
            for char in value:
                if ord(char) > 0xFFFF:
                    raise serializers.ValidationError("Bot name cannot contain emojis or rare script characters.")
        return value

    def validate_meeting_url(self, value):
        meeting_type, normalized_url = normalize_meeting_url(value)
        if meeting_type is None:
            logger.error(f"Invalid meeting URL: {value}")
            raise serializers.ValidationError("Invalid meeting URL")

        if normalized_url != value:
            logger.info(f"Normalized Meeting URL: {normalized_url} from {value}")
        return normalized_url

    def validate_join_at(self, value):
        """Validate that join_at cannot be in the past."""
        if value is None:
            return value

        if value < timezone.now():
            raise serializers.ValidationError("join_at cannot be in the past")

        if value > timezone.now() + relativedelta(years=3):
            raise serializers.ValidationError("join_at cannot be more than 3 years in the future")

        return value

    def validate_recording_settings(self, value):
        if value is None:
            return value

        # Define defaults
        try:
            jsonschema.validate(instance=value, schema=BOT_RECORDING_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # If at least one attribute is provided, apply defaults for any missing attributes
        if value:
            for key, default_value in BOT_RECORDING_SETTINGS_DEFAULT_VALUES.items():
                if key not in value:
                    value[key] = default_value

        # Validate format if provided
        format = value.get("format")
        if format not in [RecordingFormats.MP4, RecordingFormats.MP3, RecordingFormats.NONE, None]:
            raise serializers.ValidationError({"format": "Format must be mp4 or mp3 or 'none'"})

        # Validate view if provided
        view = value.get("view")
        if view not in [RecordingViews.SPEAKER_VIEW, RecordingViews.GALLERY_VIEW, RecordingViews.SPEAKER_VIEW_NO_SIDEBAR, None]:
            raise serializers.ValidationError({"view": "View must be speaker_view or gallery_view or speaker_view_no_sidebar"})

        # You can only reserve additional storage if the bot's launcher supports it
        if value.get("reserve_additional_storage") and not primary_launcher().supports_additional_storage:
            raise serializers.ValidationError({"reserve_additional_storage": "Not supported unless using Kubernetes"})

        return value


@extend_schema_field(BOT_IMAGE_SCHEMA)
class ImageJSONField(serializers.JSONField):
    """Field for images with validation"""

    pass


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Valid PNG image",
            value={
                "type": "image/png",
                "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
            },
            description="An image of a red pixel encoded in base64 in PNG format",
        ),
        OpenApiExample(
            "Valid JPEG image",
            value={
                "type": "image/jpeg",
                "data": "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDABcQERQRDhcUEhQaGBcbIjklIh8fIkYyNSk5UkhXVVFIUE5bZoNvW2F8Yk5QcptzfIeLkpSSWG2grJ+OqoOPko3/2wBDARgaGiIeIkMlJUONXlBejY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY3/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDoqKKK+UNz/9k=",
            },
            description="An image of a single pixel encoded in base64 in JPEG format",
        ),
    ]
)
class BotImageSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=[ct[0] for ct in MediaBlob.VALID_IMAGE_CONTENT_TYPES], help_text="Image content type. Supported formats: PNG and JPEG.")
    data = serializers.CharField(help_text="Base64 encoded image data.")

    def validate_type(self, value):
        """Validate the content type"""
        if value not in [ct[0] for ct in MediaBlob.VALID_IMAGE_CONTENT_TYPES]:
            raise serializers.ValidationError("Invalid image content type")
        return value

    def validate(self, data):
        """Validate the entire image data"""
        try:
            image_data = base64.b64decode(data.get("data", ""))
        except Exception:
            raise serializers.ValidationError("Invalid base64 encoded data")

        content_type = data.get("type", "")
        if not is_valid_image(image_data, content_type):
            humanized_content_type = content_type.split("/")[1] if len(content_type.split("/")) > 1 else content_type
            raise serializers.ValidationError(f"Data is not a valid {humanized_content_type} image.")

        data["decoded_data"] = image_data
        return data


@extend_schema_field(TRANSCRIPTION_SETTINGS_SCHEMA)
class TranscriptionSettingsJSONField(serializers.JSONField):
    pass


# Define a subset schema for updating transcription settings (currently only Teams closed captions language)
PATCH_BOT_TRANSCRIPTION_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "meeting_closed_captions": {
            "type": "object",
            "properties": {
                "teams_language": TRANSCRIPTION_SETTINGS_SCHEMA["properties"]["meeting_closed_captions"]["properties"]["teams_language"],
                "google_meet_language": TRANSCRIPTION_SETTINGS_SCHEMA["properties"]["meeting_closed_captions"]["properties"]["google_meet_language"],
            },
            "oneOf": [
                {"required": ["teams_language"]},
                {"required": ["google_meet_language"]},
            ],
            "additionalProperties": False,
        },
    },
    "required": ["meeting_closed_captions"],
    "additionalProperties": False,
}


@extend_schema_field(PATCH_BOT_TRANSCRIPTION_SETTINGS_SCHEMA)
class PatchBotTranscriptionSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "destination_url": {
                "type": "string",
                "description": "The URL of the RTMP server to send the stream to",
            },
            "stream_key": {
                "type": "string",
                "description": "The stream key to use for the RTMP server",
            },
        },
        "required": ["destination_url", "stream_key"],
    }
)
class RTMPSettingsJSONField(serializers.JSONField):
    pass


BOT_RECORDING_SETTINGS_DEFAULT_VALUES = {
    "format": RecordingFormats.MP4,
    "view": RecordingViews.SPEAKER_VIEW,
    "resolution": RecordingResolutions.HD_1080P,
    "record_chat_messages_when_paused": False,
    "record_async_transcription_audio_chunks": False,
    "record_participant_speech_start_stop_events": False,
    "reserve_additional_storage": False,
}
BOT_RECORDING_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "format": {
            "type": "string",
            "description": "The format of the recording to save. The supported formats are 'mp4', 'mp3' and 'none'. Defaults to 'mp4'.",
        },
        "view": {
            "type": "string",
            "description": "The view to use for the recording. The supported views are 'speaker_view', 'gallery_view' and 'speaker_view_no_sidebar'.",
        },
        "resolution": {
            "type": "string",
            "description": "The resolution to use for the recording. The supported resolutions are '1080p' and '720p'. Defaults to '1080p'.",
            "enum": RecordingResolutions.values,
        },
        "record_chat_messages_when_paused": {
            "type": "boolean",
            "description": "Whether to record chat messages even when the recording is paused. Defaults to false.",
            "default": False,
        },
        "record_async_transcription_audio_chunks": {
            "type": "boolean",
            "description": "Whether to record additional audio data which is needed for creating async (post-meeting) transcriptions. Defaults to false.",
            "default": False,
        },
        "record_participant_speech_start_stop_events": {
            "type": "boolean",
            "description": "Whether to record participant speech start and stop events. Defaults to false.",
            "default": False,
        },
        "reserve_additional_storage": {
            "type": "boolean",
            "description": "Whether to reserve extra space to store the recording. Only needed when the bot will record video for longer than 6 hours. Defaults to false.",
            "default": False,
        },
    },
    "additionalProperties": False,
    "required": [],
}


@extend_schema_field(BOT_RECORDING_SETTINGS_SCHEMA)
class RecordingSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "create_debug_recording": {
                "type": "boolean",
                "description": "Whether to generate a recording of the attempt to join the meeting. Used for debugging.",
            },
        },
        "required": [],
    }
)
class DebugSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field({"type": "object", "description": "JSON object containing metadata to associate with the bot", "example": {"client_id": "abc123", "user": "john_doe", "purpose": "Weekly team meeting"}})
class MetadataJSONField(serializers.JSONField):
    pass


GOOGLE_MEET_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "use_login": {
            "type": "boolean",
            "description": "Whether to use Google Meet bot login credentials to sign in before joining the meeting. Requires Google Meet bot login credentials to be set for the project.",
            "default": False,
        },
        "login_mode": {
            "type": "string",
            "enum": ["always", "only_if_required"],
            "description": "The mode to use for the Google Meet bot login. 'always' means the bot will always login, 'only_if_required' means the bot will only login if the meeting requires authentication.",
            "default": "always",
        },
        "ui_interaction_mode": {
            "type": "string",
            "enum": ["robotic", "humanized"],
            "description": "The UI interaction mode for the Google Meet bot. 'humanized' performs more human-like interactions to evade bot detection, but the bot will take about 10 seconds longer to join the meeting.",
            "default": "humanized",
        },
        "login_group_name": {
            "type": ["string", "null"],
            "description": "Optional bot login group name to use for Google Meet signed-in bot selection. If no group is specified, the oldest Google Meet group will be selected.",
            "default": None,
        },
    },
    "required": [],
    "additionalProperties": False,
}


@extend_schema_field(GOOGLE_MEET_SETTINGS_SCHEMA)
class GoogleMeetSettingsJSONField(serializers.JSONField):
    pass


TEAMS_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "use_login": {
            "type": "boolean",
            "description": "Whether to use Teams bot login credentials to sign in before joining the meeting. Requires Teams bot login credentials to be set for the project.",
            "default": False,
        },
        "login_mode": {
            "type": "string",
            "enum": ["always", "only_if_required"],
            "description": "The mode to use for the Teams bot login. 'always' means the bot will always login, 'only_if_required' means the bot will only login if the meeting requires authentication.",
            "default": "always",
        },
        "login_group_name": {
            "type": ["string", "null"],
            "description": "Optional bot login group name to use for Teams signed-in bot selection. If no group is specified, the oldest Teams group will be selected.",
            "default": None,
        },
    },
    "required": [],
    "additionalProperties": False,
}


@extend_schema_field(TEAMS_SETTINGS_SCHEMA)
class TeamsSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "sdk": {
                "type": "string",
                "enum": ["web", "native"],
                "description": "The Zoom SDK to use for the bot. Use 'web' when you need closed caption based transcription.",
                "default": "native",
            },
            "meeting_settings": {
                "type": "object",
                "properties": {
                    "allow_participants_to_unmute_self": {"type": "boolean"},
                    "allow_participants_to_share_whiteboard": {"type": "boolean"},
                    "allow_participants_to_request_cloud_recording": {"type": "boolean"},
                    "allow_participants_to_request_local_recording": {"type": "boolean"},
                    "allow_participants_to_share_screen": {"type": "boolean"},
                    "allow_participants_to_chat": {"type": "boolean"},
                    "enable_focus_mode": {"type": "boolean"},
                },
                "required": [],
                "additionalProperties": False,
                "description": "Settings for various aspects of the Zoom Meeting. To use these settings, the bot must have host privileges.",
            },
            "onbehalf_token": {
                "type": "object",
                "properties": {
                    "zoom_oauth_connection_user_id": {"type": "string"},
                },
                "required": ["zoom_oauth_connection_user_id"],
                "additionalProperties": False,
                "description": "The user ID of the Zoom OAuth Connection to use for the onbehalf token.",
            },
            "webinar_user_email": {
                "type": "string",
                "description": "The email address to use when joining a Zoom webinar. When this is set, the bot joins using the webinar flow (accepting a promotion to panelist if the host offers one). Leave unset for regular meetings.",
            },
        },
        "required": [],
        "additionalProperties": False,
    }
)
class ZoomSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "silence_timeout_seconds": {
                "type": "integer",
                "description": "Number of seconds of continuous silence after which the bot should leave",
                "default": 600,
            },
            "silence_activate_after_seconds": {
                "type": "integer",
                "description": "Number of seconds to wait before activating the silence timeout",
                "default": 1200,
            },
            "silence_activate_after_participant_count": {
                "type": "integer",
                "description": "Activate the silence timeout once this many participants (excluding bots) are in the meeting at the same time. Silence detection activates when either this or silence_activate_after_seconds is met, whichever comes first. Disabled by default.",
                "default": None,
            },
            "silence_pending_log_after_seconds": {
                "type": "integer",
                "description": "Number of seconds of continuous silence after which the bot creates an auto_leave_silence_pending log entry (delivered by the bot_logs.update webhook), ahead of leaving at silence_timeout_seconds. Must be less than silence_timeout_seconds. Disabled by default.",
                "default": None,
            },
            "only_participant_in_meeting_timeout_seconds": {
                "type": "integer",
                "description": "Number of seconds to wait before leaving if bot becomes the only participant in the meeting because everyone else left.",
                "default": 60,
            },
            "wait_for_host_to_start_meeting_timeout_seconds": {
                "type": "integer",
                "description": "Number of seconds to wait for the host to start the meeting",
                "default": 600,
            },
            "waiting_room_timeout_seconds": {
                "type": "integer",
                "description": "Number of seconds to wait before leaving if the bot is in the waiting room",
                "default": 900,
            },
            "max_uptime_seconds": {
                "type": "integer",
                "description": "Maximum number of seconds that the bot should be running before automatically leaving (infinity by default)",
                "default": None,
            },
            "enable_closed_captions_timeout_seconds": {
                "type": "integer",
                "description": "Number of seconds to wait before leaving if bot could not enable closed captions (infinity by default). Only relevant if the bot is transcribing via closed captions. Currently only supports leaving immediately.",
                "default": None,
            },
            "authorized_user_not_in_meeting_timeout_seconds": {
                "type": "integer",
                "description": "Number of seconds to wait before leaving if the authorized user is not in the meeting. Only relevant if this is a Zoom bot using the on behalf of token.",
                "default": 600,
            },
            "bot_keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of keywords to identify bot participants. A participant is considered a bot if any word in their name matches a keyword. Words are found by splitting on spaces, hyphens, and underscores, and the comparison is case-insensitive. Bot participants are excluded when determining if the bot is the only participant in the meeting.",
                "default": None,
            },
        },
        "required": [],
        "additionalProperties": False,
    }
)
class AutomaticLeaveSettingsJSONField(serializers.JSONField):
    pass


def get_webhook_trigger_enum():
    """Get available webhook trigger types from models"""
    from .models import WebhookTriggerTypes

    return list(WebhookTriggerTypes._get_mapping().values())


def build_webhook_url_regexp():
    """Regexp for webhook URLs. Allow http:// when REQUIRE_HTTPS_WEBHOOKS is disabled."""
    return "^https://.*" if settings.REQUIRE_HTTPS_WEBHOOKS else "^https?://.*"


@extend_schema_field(
    {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "The webhook URL (must be HTTPS)",
                },
                "triggers": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": get_webhook_trigger_enum(),
                    },
                    "description": "List of webhook trigger types",
                    "uniqueItems": True,
                },
            },
            "required": ["url", "triggers"],
            "additionalProperties": False,
        },
        "description": "List of webhook subscriptions for this bot",
    }
)
class WebhooksJSONField(serializers.JSONField):
    """Field for webhook subscriptions with validation"""

    pass


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Chat message",
            value={
                "to": "everyone",
                "message": "Hello everyone, I'm here to record and summarize this meeting.",
            },
            description="An example of a chat message to send to everyone in the meeting",
        ),
        OpenApiExample(
            "Chat message to specific user",
            value={
                "to": "specific_user",
                "to_user_uuid": "123e4567-e89b-12d3-a456-426614174000",
                "message": "Hello Bob, I'm here to record and summarize this meeting.",
            },
            description="An example of a chat message to send to a specific user in the meeting",
        ),
    ]
)
class BotChatMessageRequestSerializer(serializers.Serializer):
    to_user_uuid = serializers.CharField(
        max_length=255,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="The UUID of the user to send the message to. Required if 'to' is 'specific_user'.",
    )
    to = serializers.ChoiceField(choices=BotChatMessageToOptions.values, help_text="Who to send the message to.", default=BotChatMessageToOptions.EVERYONE)
    message = serializers.CharField(help_text="The message text to send. For Microsoft Teams, you can use basic HTML tags to format the message including <p>, <br>, <b>, <i>, and <a>. Mentions are supported for Zoom Web bots only. To mention a participant, write @{participant_uuid}, using the uuid from the participants endpoint.")
    thread_id = serializers.CharField(
        max_length=255,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="The ID of the thread to reply in, taken from additional_data.thread_id on the chat message object. Only supported for Zoom.",
    )

    def validate(self, data):
        to_value = data.get("to")
        to_user_uuid = data.get("to_user_uuid")

        if to_value == BotChatMessageToOptions.SPECIFIC_USER and not to_user_uuid:
            raise serializers.ValidationError({"to_user_uuid": "This field is required when the 'to' value is 'specific_user'."})
        if to_value != BotChatMessageToOptions.SPECIFIC_USER and to_user_uuid:
            raise serializers.ValidationError({"to_user_uuid": "This field should only be provided when the 'to' value is 'specific_user'."})

        return data

    def validate_message(self, value):
        if len(value) > 10000:
            raise serializers.ValidationError("Message must be less than 10000 characters")
        return value


PER_PARTICIPANT_VIDEO_RESOLUTION_CHOICES = ["none", "360p", "720p", "1080p"]


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Current screenshare frame",
            value={
                "screenshare_resolution": "1080p",
            },
            description="Capture the current screenshare frame at 1080p. Webcams are not captured.",
        ),
        OpenApiExample(
            "Webcams and screenshare",
            value={
                "webcam_resolution": "360p",
                "screenshare_resolution": "720p",
            },
            description="Capture the current frame of every participant's webcam and screenshare",
        ),
    ]
)
class PerParticipantVideoSnapshotRequestSerializer(serializers.Serializer):
    webcam_resolution = serializers.ChoiceField(
        choices=PER_PARTICIPANT_VIDEO_RESOLUTION_CHOICES,
        default="none",
        help_text="Resolution for per-participant webcam frames. 'none' skips webcams. JPEG quality is determined by resolution: 360p (quality 70), 720p (quality 60), 1080p (quality 50). Defaults to 'none'.",
    )
    screenshare_resolution = serializers.ChoiceField(
        choices=PER_PARTICIPANT_VIDEO_RESOLUTION_CHOICES,
        default="360p",
        help_text="Resolution for per-participant screenshare frames. 'none' skips screenshares. JPEG quality is determined by resolution: 360p (quality 70), 720p (quality 60), 1080p (quality 50). Defaults to '360p'.",
    )

    def validate(self, data):
        if data.get("webcam_resolution") == "none" and data.get("screenshare_resolution") == "none":
            raise serializers.ValidationError("At least one of webcam_resolution or screenshare_resolution must be set to a non-none value.")
        return data


class PerParticipantVideoFrameSerializer(serializers.Serializer):
    participant_uuid = serializers.CharField(help_text="The UUID of the participant whose video this frame is from")
    participant_user_uuid = serializers.CharField(allow_null=True, help_text="The user UUID of the participant, if available")
    participant_name = serializers.CharField(allow_null=True, help_text="The name of the participant, if available")
    source = serializers.ChoiceField(choices=["webcam", "screenshare"], help_text="Whether the frame is from the participant's webcam or screenshare")
    frame = serializers.CharField(help_text="The base64-encoded image")
    format = serializers.CharField(help_text="The image format of the frame. Always 'jpeg'.")
    width = serializers.IntegerField(help_text="Width of the frame in pixels. The video is letterboxed to fit the requested resolution.")
    height = serializers.IntegerField(help_text="Height of the frame in pixels")
    timestamp_ms = serializers.IntegerField(help_text="When the frame was captured, in milliseconds since the Unix epoch")


class PerParticipantVideoSnapshotSerializer(serializers.Serializer):
    frames = PerParticipantVideoFrameSerializer(many=True, help_text="One frame per participant video source that was visible to the bot when the snapshot was taken. Empty if nothing matching the request was visible.")


# The exact strings Zoom's emoji picker sends (mostly fully qualified), so a bot's reaction and a participant's
# land on the same count. Emoji missing from Zoom's emoji data show as a blank reaction, so they aren't listed.
ALLOWED_CHAT_MESSAGE_REACTION_EMOJIS = (
    "😂",
    "❤️",
    "🤣",
    "👍",
    "😭",
    "🙏",
    "😘",
    "🥰",
    "😍",
    "😊",
    "🎉",
    "😁",
    "💕",
    "🥺",
    "😅",
    "🔥",
    "☺️",
    "🤦",
    "♥️",
    "🤷",
    "🙄",
    "😆",
    "🤗",
    "😉",
    "🎂",
    "🤔",
    "👏",
    "🙂",
    "😳",
    "🥳",
    "😎",
    "👌",
    "💜",
    "😔",
    "💪",
    "✨",
    "💖",
    "👀",
    "😋",
    "😏",
    "😢",
    "👉",
    "💗",
    "😩",
    "💯",
    "💙",
    "😃",
    "✅",
    "😮",
    "👎",
    "🚀",
    "🙌",
    "💡",
    "📈",
    "🤯",
    "🧠",
    "🤝",
    "💰",
    "🐐",
    "⚡",
    # Status and workflow reactions bots use to show progress on a request
    "❌",
    "⏹️",
    "⏳",
    "🔄",
    "⚠️",
    "🛑",
    "🚧",
    "🏁",
    "📌",
    "📝",
    "🔍",
    "🐛",
    "🛠️",
    "🤖",
    "👋",
    "🙋",
    "✋",
    "🤞",
    "⭐",
    "🧐",
    "😬",
    "\U0001f575",  # 🕵 without U+FE0F, as Zoom's picker sends it
    "👆",
    "👇",
)

# The only reactions a meeting that limits chat reactions allows
LIMITED_CHAT_MESSAGE_REACTION_EMOJIS = ("👏", "👍", "😂", "😮", "❤️", "🎉")


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Add a reaction",
            value={"message_id": "msg_xxxxxxxxxxxxxxxx", "emoji": "👀"},
            description="React to a chat message with 👀",
        ),
        OpenApiExample(
            "Remove a reaction",
            value={"message_id": "msg_xxxxxxxxxxxxxxxx", "emoji": "👀", "action": "remove"},
            description="Remove the bot's 👀 reaction from a chat message",
        ),
    ]
)
class BotChatMessageReactionRequestSerializer(serializers.Serializer):
    message_id = serializers.CharField(
        max_length=32,
        help_text="The id of the chat message to react to.",
    )
    emoji = serializers.CharField(
        max_length=100,
        trim_whitespace=True,
        help_text="A single Unicode emoji, for example 👀 or ✅.",
    )
    action = serializers.ChoiceField(
        choices=BotChatMessageReactionActions.values,
        default=BotChatMessageReactionActions.ADD,
        help_text="Whether to add the reaction or remove a reaction the bot added earlier.",
    )
    fallback_emoji = serializers.CharField(
        max_length=100,
        required=False,
        allow_null=True,
        trim_whitespace=True,
        help_text=f"Zoom only. The reaction to use instead of emoji in meetings that limit chat reactions to {' '.join(LIMITED_CHAT_MESSAGE_REACTION_EMOJIS)}, when emoji isn't one of them. Must be one of those. Pass the same value when removing the reaction, so whichever one the bot put up is removed.",
    )

    def validate_emoji(self, value):
        if value not in ALLOWED_CHAT_MESSAGE_REACTION_EMOJIS:
            raise serializers.ValidationError(f"Unsupported emoji. Must be one of: {' '.join(ALLOWED_CHAT_MESSAGE_REACTION_EMOJIS)}")
        return value

    def validate_fallback_emoji(self, value):
        if value is not None and value not in LIMITED_CHAT_MESSAGE_REACTION_EMOJIS:
            raise serializers.ValidationError(f"Unsupported fallback emoji. Must be one of: {' '.join(LIMITED_CHAT_MESSAGE_REACTION_EMOJIS)}")
        return value


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Video output request",
            value={"url": "https://example.com/video.mp4", "loop": True, "mute_video": False},
            description="Example of a looping mp4 video output request. Set loop to false or omit for a non-looping request. Set mute_video to true to suppress the video's audio track.",
        ),
    ]
)
class OutputVideoRequestSerializer(serializers.Serializer):
    url = serializers.URLField(
        help_text="URL of the video to output. Must be a valid URL to an mp4 file and start with https://.",
    )
    loop = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Whether to loop the video. Defaults to false.",
    )
    mute_video = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Whether to mute the video's audio track. Main purpose is to play a video as the bot's webcam while keeping the bot's microphone muted. Defaults to false.",
    )

    def validate_url(self, value: str) -> str:
        if not value.startswith("https://"):
            raise serializers.ValidationError("URL must start with https://")
        if not value.endswith(".mp4"):
            raise serializers.ValidationError("URL must end with .mp4")
        return value


WEBSOCKET_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "audio": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "The URL of the websocket to use for receiving meeting audio in real time and having the bot output audio in real time. It must start with wss://. See https://docs.attendee.dev/guides/realtimeaudio for details on how to receive and send audio through the websocket connection.",
                },
                "sample_rate": {
                    "type": "integer",
                    "enum": [8000, 16000, 24000],
                    "default": 16000,
                    "description": "The sample rate of the audio to send. Can be 8000, 16000, or 24000. Defaults to 16000.",
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        "per_participant_audio": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "The URL of the websocket to use for receiving per participant meeting audio in real time. It must start with wss://. See https://docs.attendee.dev/guides/realtimeaudio#per-participant-audio-streaming for details on how to receive per participant audio through the websocket connection.",
                },
                "sample_rate": {
                    "type": "integer",
                    "enum": [8000, 16000],
                    "default": 16000,
                    "description": "The sample rate of the per participant audio to send. Can be 8000, 16000. Defaults to 16000.",
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        "per_participant_video": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "The URL of the websocket to use for receiving per-participant video and screenshare in real time. It must start with wss://. See https://docs.attendee.dev/guides/realtimevideo for details on how to receive video through the websocket connection.",
                },
                "webcam_resolution": {
                    "type": "string",
                    "enum": PER_PARTICIPANT_VIDEO_RESOLUTION_CHOICES,
                    "default": "360p",
                    "description": "Resolution for per-participant webcam video. 'none' disables webcam streaming. Framerate and JPEG quality are determined by resolution: 360p (2fps, quality 70), 720p (1fps, quality 60), 1080p (1fps, quality 50). Defaults to '360p'.",
                },
                "screenshare_resolution": {
                    "type": "string",
                    "enum": PER_PARTICIPANT_VIDEO_RESOLUTION_CHOICES,
                    "default": "360p",
                    "description": "Resolution for per-participant screenshare video. 'none' disables screenshare streaming. Framerate and JPEG quality are determined by resolution: 360p (2fps, quality 70), 720p (1fps, quality 60), 1080p (1fps, quality 50). Defaults to '360p'.",
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    "required": [],
    "additionalProperties": False,
}


@extend_schema_field(WEBSOCKET_SETTINGS_SCHEMA)
class WebsocketSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "zoom_tokens_url": {
                "type": "string",
                "description": 'URL of an endpoint on your server that returns Zoom authentication tokens the bot will use when it joins the meeting. Our server will make a POST request to this URL with information about the bot and expects a JSON response with the format: {"zak_token": "<zak_token>", "join_token": "<join_token>", "app_privilege_token": "<app_privilege_token>", "onbehalf_token": "<onbehalf_token>"}. Not every token needs to be provided, i.e. you can reply with {"zak_token": "<zak_token>"}. For the onbehalf_token attribute, you can send a comma separated list of tokens which will be tried one by one, if the previous one failed.',
            },
        },
        "required": [],
        "additionalProperties": False,
    }
)
class CallbackSettingsJSONField(serializers.JSONField):
    pass


VOICE_AGENT_SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "url": {
            "type": "string",
            "description": "URL of a website containing a voice agent that gets the user's responses from the microphone. The bot will load this website and stream its video and audio to the meeting. The audio from the meeting will be sent to website via the microphone. See https://docs.attendee.dev/guides/voiceagents for further details. The video will be displayed through the bot's webcam. To display the video through screenshare, use the screenshare_url parameter instead.",
        },
        "screenshare_url": {
            "type": "string",
            "description": "Behaves the same as url, but the video will be displayed through screenshare instead of the bot's webcam. Currently, you cannot provide both url and screenshare_url.",
        },
        "reserve_resources": {
            "type": "boolean",
            "description": "If you want to start a voice agent or stream a webpage mid-meeting, but not at the start of the meeting, set this to true. This will reserve resources for the voice agent. You cannot start a voice agent mid-meeting if this is not set to true.",
            "default": False,
        },
    },
    "additionalProperties": False,
}


@extend_schema_field(VOICE_AGENT_SETTINGS_SCHEMA)
class VoiceAgentSettingsJSONField(serializers.JSONField):
    pass


ROOM_SYNC_SETTINGS_SCHEMA = {
    "type": "object",
    "description": "Settings for syncing meeting media and participants with an external real-time room. Currently only LiveKit is supported.",
    "properties": {
        "livekit": {
            "type": "object",
            "description": "LiveKit connection details. The LiveKit server URL is configured as part of the project's LiveKit credentials.",
            "properties": {
                "room_name": {
                    "type": "string",
                    "description": "The name of the LiveKit room the bot should join.",
                },
                "source_participant": {
                    "type": "object",
                    "description": "Identifies the LiveKit participant whose audio and video the bot should stream into the meeting. If omitted, no media will be streamed into the meeting. At least one of 'identity' or 'publish_on_behalf' must be provided. When both are provided, tracks matched by 'publish_on_behalf' are preferred, and tracks matched by 'identity' are streamed whenever no 'publish_on_behalf' track is available.",
                    "properties": {
                        "identity": {
                            "type": "string",
                            "description": "The identity of the LiveKit participant to stream from.",
                        },
                        "publish_on_behalf": {
                            "type": "string",
                            "description": "The bot streams tracks from participants whose 'lk.publish_on_behalf' attribute equals this value, which is how a LiveKit agent or avatar publishes on behalf of another participant.",
                        },
                    },
                    "anyOf": [
                        {"required": ["identity"]},
                        {"required": ["publish_on_behalf"]},
                    ],
                    "additionalProperties": False,
                },
            },
            "required": ["room_name"],
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


@extend_schema_field(ROOM_SYNC_SETTINGS_SCHEMA)
class RoomSyncSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "bucket_name": {
                "type": "string",
                "description": "The name of the external storage bucket to use for media files.",
            },
            "recording_file_name": {
                "type": "string",
                "description": "Optional custom name for the recording file",
            },
        },
        "required": ["bucket_name"],
        "additionalProperties": False,
    }
)
class ExternalMediaStorageSettingsJSONField(serializers.JSONField):
    pass


class KubernetesSettingsJSONField(serializers.JSONField):
    pass


class CreateAsyncTranscriptionSerializer(serializers.Serializer):
    transcription_settings = TranscriptionSettingsJSONField(help_text="The transcription settings to use for the async transcription.", required=True)

    def validate_transcription_settings(self, value):
        try:
            jsonschema.validate(instance=value, schema=TRANSCRIPTION_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        if "enabled" in value:
            raise serializers.ValidationError({"transcription_settings": "The enabled field is not applicable to an async transcription request."})

        if "meeting_closed_captions" in value:
            raise serializers.ValidationError({"transcription_settings": "Meeting closed captions are not available for async transcription."})

        if value.get("deepgram", {}).get("callback"):
            raise serializers.ValidationError({"transcription_settings": "Deepgram callback is not available for async transcription."})

        if ("custom_async" in value or "custom_async_v2" in value) and not os.getenv("CUSTOM_ASYNC_TRANSCRIPTION_URL"):
            raise serializers.ValidationError({"transcription_settings": "CUSTOM_ASYNC_TRANSCRIPTION_URL environment variable is not set. Please set the CUSTOM_ASYNC_TRANSCRIPTION_URL environment variable to the URL of your custom async transcription service."})

        if not value:
            raise serializers.ValidationError({"transcription_settings": "Please specify a transcription provider."})

        return value


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Valid meeting URL",
            value={
                "meeting_url": "https://zoom.us/j/123?pwd=456",
                "bot_name": "My Bot",
            },
            description="Example of a valid Zoom meeting URL",
        )
    ]
)
class CreateBotSerializer(BotValidationMixin, serializers.Serializer):
    meeting_url = serializers.CharField(help_text="The URL of the meeting to join, e.g. https://zoom.us/j/123?pwd=456")
    bot_name = serializers.CharField(help_text="The name of the bot to create, e.g. 'My Bot'")
    bot_image = BotImageSerializer(help_text="The image for the bot", required=False, default=None)
    metadata = MetadataJSONField(help_text="JSON object containing metadata to associate with the bot", required=False, default=None)
    bot_chat_message = BotChatMessageRequestSerializer(help_text="The chat message the bot sends after it joins the meeting", required=False, default=None)
    join_at = serializers.DateTimeField(help_text="The time the bot should join the meeting. ISO 8601 format, e.g. 2025-06-13T12:00:00Z", required=False, default=None)
    calendar_event_id = serializers.CharField(help_text="The ID of the calendar event the bot should join.", required=False, default=None)
    deduplication_key = serializers.CharField(help_text="Optional key for deduplicating bots. If a bot with this key already exists in a non-terminal state, the new bot will not be created and an error will be returned.", required=False, default=None)
    webhooks = WebhooksJSONField(
        help_text="List of webhook subscriptions to create for this bot. Each item should have 'url' and 'triggers' fields.",
        required=False,
        default=None,
    )

    callback_settings = CallbackSettingsJSONField(
        help_text="Callback urls for the bot to call when it needs to fetch certain data.",
        required=False,
        default=None,
    )

    external_media_storage_settings = ExternalMediaStorageSettingsJSONField(
        help_text="Settings that allow Attendee to upload the recording to an external storage bucket controlled by you. This relieves you from needing to download the recording from Attendee and then upload it to your own storage. To use this feature you must add credentials to your project that provide access to the external storage.",
        required=False,
        default=None,
    )

    voice_agent_settings = VoiceAgentSettingsJSONField(
        help_text="Settings for the voice agent that the bot should load.",
        required=False,
        default=None,
    )

    room_sync_settings = RoomSyncSettingsJSONField(
        help_text="Settings for syncing meeting media and participants with an external real-time room. Currently only LiveKit is supported.",
        required=False,
        default=None,
    )

    WEBHOOKS_SCHEMA = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "pattern": build_webhook_url_regexp(),
                },
                "triggers": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": get_webhook_trigger_enum(),
                    },
                    "minItems": 1,
                    "uniqueItems": True,
                },
            },
            "required": ["url", "triggers"],
            "additionalProperties": False,
        },
    }

    def validate_webhooks(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=self.WEBHOOKS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        return value

    CALLBACK_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "zoom_tokens_url": {
                "type": "string",
                "pattern": "^https://.*",
            },
        },
        "required": [],
        "additionalProperties": False,
    }

    def validate_callback_settings(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=self.CALLBACK_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # Validate that zoom_tokens_url is a proper HTTPS URL
        zoom_tokens_url = value.get("zoom_tokens_url")
        if zoom_tokens_url and not zoom_tokens_url.lower().startswith("https://"):
            raise serializers.ValidationError({"zoom_tokens_url": "URL must start with https://"})

        return value

    EXTERNAL_MEDIA_STORAGE_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "bucket_name": {
                "type": "string",
            },
            "recording_file_name": {
                "type": "string",
            },
        },
        "required": ["bucket_name"],
        "additionalProperties": False,
    }

    def validate_external_media_storage_settings(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=self.EXTERNAL_MEDIA_STORAGE_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        return value

    def validate_voice_agent_settings(self, value):
        if value is None:
            return value

        if os.getenv("ENABLE_VOICE_AGENTS", "false").lower() != "true":
            raise serializers.ValidationError("Voice agents are not enabled. Please set the ENABLE_VOICE_AGENTS environment variable to true to use voice agents.")

        try:
            jsonschema.validate(instance=value, schema=VOICE_AGENT_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # Set reserve resources to true if url or screenshare_url is provided
        if value.get("url") or value.get("screenshare_url"):
            value["reserve_resources"] = True

        if value.get("url") and value.get("screenshare_url"):
            raise serializers.ValidationError({"url": "You cannot provide both url and screenshare_url."})

        # Validate that url is a proper URL
        url = value.get("url")
        if url and not url.lower().startswith("https://"):
            raise serializers.ValidationError({"url": "URL must start with https://"})

        # Validate that screenshare_url is a proper URL
        screenshare_url = value.get("screenshare_url")
        if screenshare_url and not screenshare_url.lower().startswith("https://"):
            raise serializers.ValidationError({"screenshare_url": "URL must start with https://"})

        if not url_is_allowed_for_voice_agent(url):
            raise serializers.ValidationError({"url": "URL is not allowed for voice agent. Please set the VOICE_AGENT_URL_PREFIX_ALLOWLIST environment variable to the comma-separated list of allowed URL prefixes."})
        if not url_is_allowed_for_voice_agent(screenshare_url):
            raise serializers.ValidationError({"screenshare_url": "URL is not allowed for voice agent. Please set the VOICE_AGENT_URL_PREFIX_ALLOWLIST environment variable to the comma-separated list of allowed URL prefixes."})

        if value.get("reserve_resources"):
            meeting_url = self.initial_data.get("meeting_url")
            meeting_type = meeting_type_from_url(meeting_url)
            use_zoom_web_adapter = self.initial_data.get("zoom_settings", {}).get("sdk", "native") == "web"

            if meeting_type == MeetingTypes.ZOOM and not use_zoom_web_adapter:
                raise serializers.ValidationError("Voice agent is not supported for Zoom when using the native SDK. Please set 'zoom_settings.sdk' to 'web' in the bot creation request.")

        return value

    def validate_room_sync_settings(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=ROOM_SYNC_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        if value:
            meeting_url = self.initial_data.get("meeting_url")
            meeting_type = meeting_type_from_url(meeting_url)
            use_zoom_web_adapter = self.initial_data.get("zoom_settings", {}).get("sdk", "native") == "web"

            if meeting_type == MeetingTypes.ZOOM and not use_zoom_web_adapter:
                raise serializers.ValidationError("Room sync is not supported for Zoom when using the native SDK. Please set 'zoom_settings.sdk' to 'web' in the bot creation request.")

        return value

    transcription_settings = TranscriptionSettingsJSONField(
        help_text="The transcription settings for the bot, e.g. {'deepgram': {'language': 'en'}}",
        required=False,
        default=None,
    )

    def validate_transcription_settings(self, value):
        meeting_url = self.initial_data.get("meeting_url")
        meeting_type = meeting_type_from_url(meeting_url)
        use_zoom_web_adapter = self.initial_data.get("zoom_settings", {}).get("sdk", "native") == "web"

        # Set a default transcription_settings value if nothing given
        if value is None:
            if meeting_type == MeetingTypes.ZOOM:
                if use_zoom_web_adapter:
                    value = {"meeting_closed_captions": {}}
                else:
                    value = {"deepgram": {"language": "multi"}}
            elif meeting_type == MeetingTypes.GOOGLE_MEET:
                value = {"meeting_closed_captions": {}}
            elif meeting_type == MeetingTypes.TEAMS:
                value = {"meeting_closed_captions": {}}
            elif meeting_type == MeetingTypes.WEBEX:
                value = {"meeting_closed_captions": {}}
            else:
                return None

        try:
            jsonschema.validate(instance=value, schema=TRANSCRIPTION_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # If deepgram key is specified but language is not, set to "multi"
        if "deepgram" in value and ("language" not in value["deepgram"] or value["deepgram"]["language"] is None):
            value["deepgram"]["language"] = "multi"

        initial_data_with_value = {**self.initial_data, "transcription_settings": value}

        if meeting_type == MeetingTypes.ZOOM and not use_zoom_web_adapter:
            if transcription_provider_from_bot_creation_data(initial_data_with_value) == TranscriptionProviders.CLOSED_CAPTION_FROM_PLATFORM:
                raise serializers.ValidationError({"transcription_settings": "Closed caption based transcription is not supported for Zoom when using the native SDK. Please set 'zoom_settings.sdk' to 'web' in the bot creation request."})

        if value.get("deepgram", {}).get("callback") and value.get("deepgram", {}).get("detect_language"):
            raise serializers.ValidationError({"transcription_settings": "Language detection is not supported for streaming transcription. Please pass language='multi' instead of detect_language=true."})

        if ("custom_async" in value or "custom_async_v2" in value) and not os.getenv("CUSTOM_ASYNC_TRANSCRIPTION_URL"):
            raise serializers.ValidationError({"transcription_settings": "CUSTOM_ASYNC_TRANSCRIPTION_URL environment variable is not set. Please set the CUSTOM_ASYNC_TRANSCRIPTION_URL environment variable to the URL of your custom async transcription service."})

        return value

    websocket_settings = WebsocketSettingsJSONField(help_text="The websocket settings for the bot, e.g. {'audio': {'url': 'wss://example.com/audio', 'sample_rate': 16000}}", required=False, default=None)

    def validate_websocket_settings(self, value):
        if value is None:
            return value

        # Set default sample rates before validation
        for audio_type in ["audio", "per_participant_audio"]:
            if audio_type in value and value.get(audio_type) and isinstance(value[audio_type], dict):
                if "sample_rate" not in value[audio_type]:
                    value[audio_type]["sample_rate"] = 16000

        try:
            jsonschema.validate(instance=value, schema=WEBSOCKET_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # Validate websocket URL format if provided
        for audio_type in ["audio", "per_participant_audio", "per_participant_video"]:
            if audio_type in value and value.get(audio_type):
                audio_url = value.get(audio_type, {}).get("url")
                if audio_url:
                    if not audio_url.lower().startswith("wss://"):
                        raise serializers.ValidationError({audio_type: {"url": "URL must start with wss://"}})

        # Make sure we haven't hit the case where both webcam and screenshare are disabled
        if value.get("per_participant_video", {}).get("url") and value.get("per_participant_video", {}).get("webcam_resolution") == "none" and value.get("per_participant_video", {}).get("screenshare_resolution") == "none":
            raise serializers.ValidationError({"per_participant_video": "At least one of webcam_resolution or screenshare_resolution must be set to a non-none value."})

        return value

    rtmp_settings = RTMPSettingsJSONField(
        help_text="RTMP server to stream to, e.g. {'destination_url': 'rtmp://global-live.mux.com:5222/app', 'stream_key': 'xxxx'}.",
        required=False,
        default=None,
    )

    RTMP_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "destination_url": {"type": "string"},
            "stream_key": {"type": "string"},
        },
        "required": ["destination_url", "stream_key"],
    }

    def validate_rtmp_settings(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=self.RTMP_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # Validate RTMP URL format
        destination_url = value.get("destination_url", "")
        if not (destination_url.lower().startswith("rtmp://") or destination_url.lower().startswith("rtmps://")):
            raise serializers.ValidationError({"destination_url": "URL must start with rtmp:// or rtmps://"})

        return value

    recording_settings = RecordingSettingsJSONField(
        help_text="The settings for the bot's recording.",
        required=False,
        default=BOT_RECORDING_SETTINGS_DEFAULT_VALUES,
    )

    google_meet_settings = GoogleMeetSettingsJSONField(
        help_text="The Google Meet-specific settings for the bot.",
        required=False,
        default={"use_login": False, "login_mode": "always", "ui_interaction_mode": "humanized", "login_group_name": None},
    )

    def validate_google_meet_settings(self, value):
        if value is None:
            return value

        # Define defaults
        defaults = {"use_login": False, "login_mode": "always", "ui_interaction_mode": "humanized", "login_group_name": None}

        # If use_login is set to true and login mode is always, then ui_interaction_mode should default to "robotic" (when not
        # explicitly provided), because in this case humanized motion is not needed.
        if value.get("use_login") and value.get("login_mode", "always") == "always":
            defaults["ui_interaction_mode"] = "robotic"

        try:
            jsonschema.validate(instance=value, schema=GOOGLE_MEET_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # If at least one attribute is provided, apply defaults for any missing attributes
        if value:
            for key, default_value in defaults.items():
                if key not in value:
                    value[key] = default_value

        if value and os.getenv("FORCE_GOOGLE_MEET_HUMANIZED_UI_INTERACTION_MODE", "false") == "true":
            value["ui_interaction_mode"] = "humanized"

        return value

    teams_settings = TeamsSettingsJSONField(
        help_text="The Microsoft Teams-specific settings for the bot.",
        required=False,
        default={"use_login": False, "login_mode": "always", "login_group_name": None},
    )

    def validate_teams_settings(self, value):
        if value is None:
            return value

        # Define defaults
        defaults = {"use_login": False, "login_mode": "always", "login_group_name": None}

        try:
            jsonschema.validate(instance=value, schema=TEAMS_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # If at least one attribute is provided, apply defaults for any missing attributes
        if value:
            for key, default_value in defaults.items():
                if key not in value:
                    value[key] = default_value

        return value

    zoom_settings = ZoomSettingsJSONField(
        help_text="The Zoom-specific settings for the bot.",
        required=False,
        default={"sdk": "native"},
    )

    ZOOM_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "sdk": {"type": "string", "enum": ["web", "native"]},
            "meeting_settings": {
                "type": "object",
                "properties": {
                    "allow_participants_to_unmute_self": {"type": "boolean"},
                    "allow_participants_to_share_whiteboard": {"type": "boolean"},
                    "allow_participants_to_request_cloud_recording": {"type": "boolean"},
                    "allow_participants_to_request_local_recording": {"type": "boolean"},
                    "allow_participants_to_share_screen": {"type": "boolean"},
                    "allow_participants_to_chat": {"type": "boolean"},
                    "enable_focus_mode": {"type": "boolean"},
                },
                "required": [],
                "additionalProperties": False,
            },
            "onbehalf_token": {
                "type": "object",
                "properties": {
                    "zoom_oauth_connection_user_id": {"type": "string"},
                },
                "required": ["zoom_oauth_connection_user_id"],
                "additionalProperties": False,
                "description": "The user ID of the Zoom OAuth Connection to use for the onbehalf token.",
            },
            "webinar_user_email": {"type": "string"},
        },
        "required": [],
        "additionalProperties": False,
    }

    def validate_zoom_settings(self, value):
        if value is None:
            return value

        # Define defaults
        defaults = {"sdk": "native"}

        try:
            jsonschema.validate(instance=value, schema=self.ZOOM_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # If at least one attribute is provided, apply defaults for any missing attributes
        if value:
            for key, default_value in defaults.items():
                if key not in value:
                    value[key] = default_value

        return value

    debug_settings = DebugSettingsJSONField(
        help_text="The debug settings for the bot, e.g. {'create_debug_recording': True}.",
        required=False,
        default={"create_debug_recording": False},
    )

    DEBUG_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "create_debug_recording": {"type": "boolean"},
        },
        "required": [],
        "additionalProperties": False,
    }

    def validate_debug_settings(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=self.DEBUG_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        return value

    def validate_metadata(self, value):
        return _validate_metadata_attribute(value)

    automatic_leave_settings = AutomaticLeaveSettingsJSONField(default=dict, required=False)

    def validate_automatic_leave_settings(self, value):
        # Set default values if not provided
        defaults = asdict(AutomaticLeaveConfiguration())

        # Validate that an unexpected key is not provided
        for key in value.keys():
            if key not in defaults.keys():
                raise serializers.ValidationError(f"Unexpected attribute: {key}")

        # Validate bot_keywords separately (it's a list, not an int)
        if "bot_keywords" in value and value["bot_keywords"] is not None:
            if not isinstance(value["bot_keywords"], list):
                raise serializers.ValidationError("bot_keywords must be a list of strings or null")
            if not all(isinstance(k, str) for k in value["bot_keywords"]):
                raise serializers.ValidationError("Each keyword in bot_keywords must be a string")

        # Validate that all other values are positive integers
        non_integer_parameters = ["bot_keywords"]
        for param, default in defaults.items():
            if param in value and param not in non_integer_parameters and (not isinstance(value[param], int) or value[param] <= 0):
                raise serializers.ValidationError(f"{param} must be a positive integer")
            # Set default if not provided
            if param not in value:
                value[param] = default

        if value["silence_pending_log_after_seconds"] is not None and value["silence_pending_log_after_seconds"] >= value["silence_timeout_seconds"]:
            raise serializers.ValidationError("silence_pending_log_after_seconds must be less than silence_timeout_seconds")

        return value

    kubernetes_settings = KubernetesSettingsJSONField(
        help_text="Kubernetes-specific settings for the bot pod, e.g. {'bot_pod_spec_type': 'HIGH_MEMORY'}. Only available when self-hosting Attendee.",
        required=False,
        default=None,
    )

    KUBERNETES_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "bot_pod_spec_type": {
                "type": "string",
                "pattern": "^[A-Z]+$",
            },
        },
        "required": ["bot_pod_spec_type"],
        "additionalProperties": False,
    }

    def validate_kubernetes_settings(self, value):
        if value is None:
            return value

        try:
            jsonschema.validate(instance=value, schema=self.KUBERNETES_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # Validate that the bot pod spec type is in the allowlist
        bot_pod_spec_type = value.get("bot_pod_spec_type", None)
        if bot_pod_spec_type and bot_pod_spec_type not in settings.CUSTOM_BOT_POD_SPEC_TYPES:
            if settings.CUSTOM_BOT_POD_SPEC_TYPES:
                raise serializers.ValidationError(f"Invalid bot pod spec type: {bot_pod_spec_type}. Allowed types are: {', '.join(settings.CUSTOM_BOT_POD_SPEC_TYPES)}")
            else:
                raise serializers.ValidationError("Custom bot pod spec types are not allowed.")

        if not fetch_bot_pod_spec(bot_pod_spec_type):
            raise serializers.ValidationError(f"Invalid bot pod spec type: {bot_pod_spec_type}. Bot pod spec type not found in environment variables.")

        return value

    def validate(self, data):
        """Validate that no unexpected fields are provided."""
        # Get all the field names defined in this serializer
        expected_fields = set(self.fields.keys())

        # Get all the fields provided in the input data
        provided_fields = set(self.initial_data.keys())

        # Check for unexpected fields
        unexpected_fields = provided_fields - expected_fields

        if unexpected_fields:
            raise serializers.ValidationError(f"Unexpected field(s): {', '.join(sorted(unexpected_fields))}. Allowed fields are: {', '.join(sorted(expected_fields))}")

        return data


class BotSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source="object_id")
    metadata = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()
    events = serializers.SerializerMethodField()
    transcription_state = serializers.SerializerMethodField()
    recording_state = serializers.SerializerMethodField()
    join_at = serializers.DateTimeField()
    deduplication_key = serializers.CharField()

    @extend_schema_field(
        {
            "type": "string",
            "enum": [BotStates.state_to_api_code(state.value) for state in BotStates],
        }
    )
    def get_state(self, obj):
        return BotStates.state_to_api_code(obj.state)

    @extend_schema_field({"type": "object", "description": "Metadata associated with the bot"})
    def get_metadata(self, obj):
        return obj.metadata

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "sub_type": {"type": "string", "nullable": True},
                    "created_at": {"type": "string", "format": "date-time"},
                },
            },
        }
    )
    def get_events(self, obj):
        events = []
        for event in obj.bot_events.all():
            event_type = BotEventTypes.type_to_api_code(event.event_type)
            event_data = {"type": event_type, "created_at": event.created_at}

            if event.event_sub_type:
                event_data["sub_type"] = BotEventSubTypes.sub_type_to_api_code(event.event_sub_type)

            events.append(event_data)
        return events

    @extend_schema_field(
        {
            "type": "string",
            "enum": [RecordingTranscriptionStates.state_to_api_code(state.value) for state in RecordingTranscriptionStates],
        }
    )
    def get_transcription_state(self, obj):
        default_recording = Recording.objects.filter(bot=obj, is_default_recording=True).first()
        if not default_recording:
            return None

        return RecordingTranscriptionStates.state_to_api_code(default_recording.transcription_state)

    @extend_schema_field(
        {
            "type": "string",
            "enum": [RecordingStates.state_to_api_code(state.value) for state in RecordingStates],
        }
    )
    def get_recording_state(self, obj):
        default_recording = Recording.objects.filter(bot=obj, is_default_recording=True).first()
        if not default_recording:
            return None

        return RecordingStates.state_to_api_code(default_recording.state)

    class Meta:
        model = Bot
        fields = [
            "id",
            "metadata",
            "meeting_url",
            "state",
            "events",
            "transcription_state",
            "recording_state",
            "join_at",
            "deduplication_key",
        ]
        read_only_fields = fields


class TranscriptUtteranceSerializer(serializers.Serializer):
    speaker_name = serializers.CharField()
    speaker_uuid = serializers.CharField()
    speaker_user_uuid = serializers.CharField(allow_null=True)
    speaker_is_host = serializers.BooleanField()
    timestamp_ms = serializers.IntegerField()
    duration_ms = serializers.IntegerField()
    transcription = serializers.JSONField()


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Recording Upload",
            value={
                "url": "https://attendee-short-term-storage-production.s3.amazonaws.com/e4da3b7fbbce2345d7772b0674a318d5.mp4?...",
                "start_timestamp_ms": 1733114771000,
            },
        )
    ]
)
class RecordingSerializer(serializers.ModelSerializer):
    start_timestamp_ms = serializers.IntegerField(source="first_buffer_timestamp_ms")

    class Meta:
        model = Recording
        fields = ["url", "start_timestamp_ms"]


@extend_schema_field(
    {
        "oneOf": [
            {
                "type": "object",
                "properties": {
                    "google": {
                        "type": "object",
                        "properties": {
                            "voice_language_code": {
                                "type": "string",
                                "description": "The voice language code (e.g. 'en-US'). See https://cloud.google.com/text-to-speech/docs/voices for a list of available language codes and voices.",
                            },
                            "voice_name": {
                                "type": "string",
                                "description": "The name of the voice to use (e.g. 'en-US-Casual-K')",
                            },
                        },
                        "required": ["voice_language_code", "voice_name"],
                        "additionalProperties": False,
                    }
                },
                "required": ["google"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    "elevenlabs": {
                        "type": "object",
                        "properties": {
                            "voice_language_code": {
                                "type": "string",
                                "description": "The voice language code (e.g. 'en'). See https://elevenlabs.io/docs/api-reference/text-to-speech/convert for supported ISO 639-1 language codes.",
                            },
                            "voice_id": {
                                "type": "string",
                                "description": "The ElevenLabs voice ID to use.",
                            },
                        },
                        "required": ["voice_language_code", "voice_id"],
                        "additionalProperties": False,
                    }
                },
                "required": ["elevenlabs"],
                "additionalProperties": False,
            },
        ]
    }
)
class TextToSpeechSettingsJSONField(serializers.JSONField):
    pass


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Valid Google speech request",
            value={
                "text": "Hello, this is a bot speaking text.",
                "text_to_speech_settings": {
                    "google": {
                        "voice_language_code": "en-US",
                        "voice_name": "en-US-Casual-K",
                    }
                },
            },
            description="Example of a valid Google text-to-speech request",
        ),
        OpenApiExample(
            "Valid ElevenLabs speech request",
            value={
                "text": "Hello, this is a bot speaking text.",
                "text_to_speech_settings": {
                    "elevenlabs": {
                        "voice_language_code": "en",
                        "voice_id": "some-id",
                    }
                },
            },
            description="Example of a valid ElevenLabs text-to-speech request",
        )
    ]
)
class SpeechSerializer(serializers.Serializer):
    text = serializers.CharField()
    text_to_speech_settings = TextToSpeechSettingsJSONField()

    GOOGLE_TEXT_TO_SPEECH_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "voice_language_code": {"type": "string"},
            "voice_name": {"type": "string"},
        },
        "required": ["voice_language_code", "voice_name"],
        "additionalProperties": False,
    }
    ELEVENLABS_TEXT_TO_SPEECH_SETTINGS_SCHEMA = {
        "type": "object",
        "properties": {
            "voice_language_code": {"type": "string"},
            "voice_id": {"type": "string"},
        },
        "required": ["voice_language_code", "voice_id"],
        "additionalProperties": False,
    }
    TEXT_TO_SPEECH_PROVIDER_SCHEMAS = {
        "google": GOOGLE_TEXT_TO_SPEECH_SETTINGS_SCHEMA,
        "elevenlabs": ELEVENLABS_TEXT_TO_SPEECH_SETTINGS_SCHEMA,
    }

    def validate_text_to_speech_settings(self, value):
        if value is None:
            return None

        if not isinstance(value, dict):
            raise serializers.ValidationError("text_to_speech_settings must be an object.")

        providers = list(value.keys())
        if len(providers) != 1 or providers[0] not in self.TEXT_TO_SPEECH_PROVIDER_SCHEMAS:
            raise serializers.ValidationError("Exactly one text-to-speech provider must be specified. Supported providers are 'google' and 'elevenlabs'.")

        try:
            provider = providers[0]
            jsonschema.validate(instance=value[provider], schema=self.TEXT_TO_SPEECH_PROVIDER_SCHEMAS[provider])
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        return value


class ChatMessageSerializer(serializers.Serializer):
    id = serializers.CharField(source="object_id")
    text = serializers.CharField()
    timestamp_ms = serializers.SerializerMethodField()
    timestamp = serializers.IntegerField()
    to = serializers.SerializerMethodField()
    sender_name = serializers.CharField(source="participant.full_name")
    sender_uuid = serializers.CharField(source="participant.uuid")
    sender_user_uuid = serializers.CharField(source="participant.user_uuid", allow_null=True)
    additional_data = serializers.JSONField()

    def get_to(self, obj):
        return ChatMessageToOptions.choices[obj.to - 1][1]

    def get_timestamp_ms(self, obj):
        return obj.timestamp * 1000


class ParticipantSerializer(serializers.Serializer):
    id = serializers.CharField(source="object_id")
    name = serializers.CharField(source="full_name")
    uuid = serializers.CharField()
    user_uuid = serializers.CharField(allow_null=True)
    is_host = serializers.BooleanField()


class ParticipantEventSerializer(serializers.Serializer):
    id = serializers.CharField(source="object_id")
    participant_name = serializers.CharField(source="participant.full_name")
    participant_uuid = serializers.CharField(source="participant.uuid")
    participant_user_uuid = serializers.CharField(source="participant.user_uuid", allow_null=True)
    participant_is_host = serializers.BooleanField(source="participant.is_host")
    event_type = serializers.SerializerMethodField()
    event_data = serializers.JSONField()
    timestamp_ms = serializers.IntegerField()

    def get_event_type(self, obj):
        return ParticipantEventTypes.type_to_api_code(obj.event_type)


class PatchBotVoiceAgentSettingsSerializer(serializers.Serializer):
    url = serializers.CharField(required=False, allow_null=False, allow_blank=True, help_text="URL of a website containing a voice agent that gets the user's responses from the microphone. The bot will load this website and stream its video and audio to the meeting. The audio from the meeting will be sent to website via the microphone. See https://docs.attendee.dev/guides/voiceagents for further details. The video will be displayed through the bot's webcam. To display the video through screenshare, use the screenshare_url parameter instead. Set to \"\" to turn off.")
    screenshare_url = serializers.CharField(required=False, allow_null=False, allow_blank=True, help_text='Behaves the same as url, but the video will be displayed through screenshare instead of the bot\'s webcam. Currently, you cannot provide both url and screenshare_url. Set to "" to turn off.')

    def validate_url(self, value):
        """Validate that url starts with https://"""
        if value and not value.lower().startswith("https://"):
            raise serializers.ValidationError("URL must start with https://")
        return value

    def validate_screenshare_url(self, value):
        """Validate that screenshare_url starts with https://"""
        if value and not value.lower().startswith("https://"):
            raise serializers.ValidationError("URL must start with https://")
        return value

    def validate(self, data):
        """Validate that no unexpected fields are provided."""
        # Get all the field names defined in this serializer
        expected_fields = set(self.fields.keys())

        # Get all the fields provided in the input data
        provided_fields = set(self.initial_data.keys())

        # Check for unexpected fields
        unexpected_fields = provided_fields - expected_fields

        if unexpected_fields:
            raise serializers.ValidationError(f"Unexpected field(s): {', '.join(sorted(unexpected_fields))}. Allowed fields are: {', '.join(sorted(expected_fields))}")

        """Validate that both url and screenshare_url are not provided with non-empty values"""
        url = data.get("url")
        screenshare_url = data.get("screenshare_url")

        # Check if both have non-empty values
        if url and screenshare_url:
            raise serializers.ValidationError("Cannot provide both url and screenshare_url. Please specify only one.")

        if not url_is_allowed_for_voice_agent(url):
            raise serializers.ValidationError({"url": "URL is not allowed for voice agent. Please set the VOICE_AGENT_URL_PREFIX_ALLOWLIST environment variable to the comma-separated list of allowed URL prefixes."})
        if not url_is_allowed_for_voice_agent(screenshare_url):
            raise serializers.ValidationError({"screenshare_url": "URL is not allowed for voice agent. Please set the VOICE_AGENT_URL_PREFIX_ALLOWLIST environment variable to the comma-separated list of allowed URL prefixes."})

        return data


class PatchBotTranscriptionSettingsSerializer(serializers.Serializer):
    """Serializer for updating transcription settings. Currently supports only updating Teams closed captions language."""

    transcription_settings = PatchBotTranscriptionSettingsJSONField(help_text="Transcription settings to update. Currently supports only updating Teams closed captions language, e.g. {'meeting_closed_captions': {'teams_language': 'en-us'}}", required=True)

    def validate_transcription_settings(self, value):
        """Validate the transcription settings against the schema."""
        try:
            jsonschema.validate(instance=value, schema=PATCH_BOT_TRANSCRIPTION_SETTINGS_SCHEMA)
        except jsonschema.exceptions.ValidationError as e:
            raise serializers.ValidationError(e.message)

        # Ensure at least one field is provided
        if not value or not value.get("meeting_closed_captions"):
            raise serializers.ValidationError("At least one transcription setting must be provided")

        return value


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Update join_at",
            value={
                "join_at": "2025-06-13T12:00:00Z",
            },
            description="Example of updating the join_at time for a scheduled bot",
        ),
        OpenApiExample(
            "Update name and image",
            value={
                "bot_name": "My Updated Bot",
                "bot_image": {"type": "image/png", "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="},
            },
            description="Example of updating the bot name and/or image (supports PNG and JPEG)",
        ),
    ]
)
class PatchBotSerializer(BotValidationMixin, serializers.Serializer):
    join_at = serializers.DateTimeField(help_text="The time the bot should join the meeting. ISO 8601 format, e.g. 2025-06-13T12:00:00Z", required=False)
    meeting_url = serializers.CharField(help_text="The URL of the meeting to join, e.g. https://zoom.us/j/123?pwd=456", required=False)
    metadata = serializers.JSONField(help_text="JSON object containing metadata to associate with the bot", required=False)
    bot_name = serializers.CharField(help_text="The name of the bot, e.g. 'My Bot'", required=False, allow_blank=False)
    bot_image = BotImageSerializer(help_text="The image for the bot. Set to null to remove the image.", required=False, allow_null=True)
    recording_settings = RecordingSettingsJSONField(
        help_text="The settings for the bot's recording. The settings specified here will completely replace the existing settings.",
        required=False,
        default=None,
    )

    def validate_metadata(self, value):
        return _validate_metadata_attribute(value)


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Create Google Calendar",
            value={"client_id": "123456789-abcdefghijklmnopqrstuvwxyz.apps.googleusercontent.com", "client_secret": "GOCSPX-abcdefghijklmnopqrstuvwxyz", "refresh_token": "1//04abcdefghijklmnopqrstuvwxyz", "platform": "google", "metadata": {"tenant_id": "1234567890"}, "deduplication_key": "user-abcd"},
            description="Example of creating a Google calendar connection",
        ),
    ]
)
class CreateCalendarSerializer(serializers.Serializer):
    platform_uuid = serializers.CharField(help_text="The UUID of the calendar on the calendar platform. Specify only for non-primary calendars.", required=False, default=None)
    client_id = serializers.CharField(help_text="The client ID for the calendar platform authentication")
    client_secret = serializers.CharField(help_text="The client secret for the calendar platform authentication")
    refresh_token = serializers.CharField(help_text="The refresh token for accessing the calendar platform")
    platform = serializers.ChoiceField(choices=CalendarPlatform.choices, help_text="The calendar platform (google or microsoft)")
    metadata = serializers.JSONField(help_text="JSON object containing metadata to associate with the calendar", required=False, default=None)
    deduplication_key = serializers.CharField(help_text="Optional key for deduplicating calendars. If a calendar with this key already exists in the project, the new calendar will not be created and an error will be returned.", required=False, default=None)

    def validate_metadata(self, value):
        return _validate_metadata_attribute(value)

    def validate_deduplication_key(self, value):
        if value is not None and len(value.strip()) == 0:
            raise serializers.ValidationError("Deduplication key cannot be empty")
        return value

    def validate_client_id(self, value):
        if not value or len(value.strip()) == 0:
            raise serializers.ValidationError("Client ID cannot be empty")
        return value.strip()

    def validate_client_secret(self, value):
        if not value or len(value.strip()) == 0:
            raise serializers.ValidationError("Client secret cannot be empty")
        return value.strip()

    def validate_refresh_token(self, value):
        if not value or len(value.strip()) == 0:
            raise serializers.ValidationError("Refresh token cannot be empty")
        return value.strip()

    def validate(self, data):
        """Validate that no unexpected fields are provided."""
        # Get all the field names defined in this serializer
        expected_fields = set(self.fields.keys())

        # Get all the fields provided in the input data
        provided_fields = set(self.initial_data.keys())

        # Check for unexpected fields
        unexpected_fields = provided_fields - expected_fields

        if unexpected_fields:
            raise serializers.ValidationError(f"Unexpected field(s): {', '.join(sorted(unexpected_fields))}. Allowed fields are: {', '.join(sorted(expected_fields))}")

        return data


class CalendarSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source="object_id")
    state = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()

    @extend_schema_field(
        {
            "type": "string",
            "enum": ["connected", "disconnected"],
        }
    )
    def get_state(self, obj):
        """Convert calendar state to API code"""
        mapping = {
            CalendarStates.CONNECTED: "connected",
            CalendarStates.DISCONNECTED: "disconnected",
        }
        return mapping.get(obj.state)

    @extend_schema_field({"type": "object", "description": "Metadata associated with the calendar"})
    def get_metadata(self, obj):
        return obj.metadata

    class Meta:
        model = Calendar
        fields = [
            "id",
            "platform",
            "client_id",
            "platform_uuid",
            "state",
            "metadata",
            "deduplication_key",
            "connection_failure_data",
            "created_at",
            "updated_at",
            "last_successful_sync_at",
            "last_attempted_sync_at",
        ]
        read_only_fields = fields


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Update credentials",
            value={"client_secret": "GOCSPX-NewClientSecret123", "refresh_token": "1//05o3zfluegTFVCgYICGHGAUSNgF-L9Ir23dcclPCJW7KmzPhsQaNFcAzNwQkV6uM1gIGID8nBelYDPtbIr123"},
            description="Example of updating calendar credentials",
        ),
        OpenApiExample(
            "Update metadata only",
            value={"metadata": {"department": "sales", "team": "frontend", "updated": "true"}},
            description="Example of updating only the calendar metadata",
        ),
        OpenApiExample(
            "Update refresh token only",
            value={"refresh_token": "1//05NewRefreshTokenHere"},
            description="Example of updating only the refresh token",
        ),
    ]
)
class PatchCalendarSerializer(serializers.Serializer):
    client_secret = serializers.CharField(help_text="The client secret for the calendar platform authentication", required=False)
    refresh_token = serializers.CharField(help_text="The refresh token for accessing the calendar platform", required=False)
    metadata = serializers.JSONField(help_text="JSON object containing metadata to associate with the calendar", required=False)

    def validate_client_secret(self, value):
        if value is not None:
            if not value or len(value.strip()) == 0:
                raise serializers.ValidationError("Client secret cannot be empty")
            return value.strip()
        return value

    def validate_refresh_token(self, value):
        if value is not None:
            if not value or len(value.strip()) == 0:
                raise serializers.ValidationError("Refresh token cannot be empty")
            return value.strip()
        return value

    def validate_metadata(self, value):
        return _validate_metadata_attribute(value)

    def validate(self, data):
        """Validate that no unexpected fields are provided."""
        # Get all the field names defined in this serializer
        expected_fields = set(self.fields.keys())

        # Get all the fields provided in the input data
        provided_fields = set(self.initial_data.keys())

        # Check for unexpected fields
        unexpected_fields = provided_fields - expected_fields

        if unexpected_fields:
            raise serializers.ValidationError(f"Unexpected field(s): {', '.join(sorted(unexpected_fields))}. Allowed fields are: {', '.join(sorted(expected_fields))}")

        return data


@extend_schema_serializer(
    examples=[
        OpenApiExample(
            "Calendar Event",
            value={
                "id": "evt_abcdef1234567890",
                "calendar_id": "cal_abcdef1234567890",
                "platform_uuid": "google_event_123456789",
                "meeting_url": "https://meet.google.com/abc-defg-hij",
                "name": "Event Name",
                "start_time": "2025-01-15T14:00:00Z",
                "end_time": "2025-01-15T15:00:00Z",
                "is_deleted": False,
                "attendees": [{"email": "user1@example.com", "name": "John Doe"}, {"email": "user2@example.com", "name": "Jane Smith"}],
                "raw": {"google_event_data": "..."},
                "bots": [{"id": "bot_abcdef1234567890", "metadata": {"customer_id": "abc123"}, "meeting_url": "https://meet.google.com/abc-defg-hij", "state": "joined_recording", "events": [], "transcription_state": "complete", "recording_state": "complete", "join_at": "2025-01-15T14:00:00Z"}],
                "created_at": "2025-01-13T10:30:00.123456Z",
                "updated_at": "2025-01-13T10:30:00.123456Z",
            },
            description="Example of a calendar event with associated bots",
        )
    ]
)
class CalendarEventSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source="object_id")
    calendar_id = serializers.CharField(source="calendar.object_id")
    bots = serializers.SerializerMethodField()

    @extend_schema_field(BotSerializer(many=True))
    def get_bots(self, obj):
        """Get associated bots for this calendar event"""
        return BotSerializer(obj.bots.all(), many=True).data

    class Meta:
        model = CalendarEvent
        fields = [
            "id",
            "calendar_id",
            "platform_uuid",
            "meeting_url",
            "start_time",
            "end_time",
            "is_deleted",
            "attendees",
            "ical_uid",
            "name",
            "raw",
            "bots",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class AsyncTranscriptionSerializer(serializers.ModelSerializer):
    bot_id = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()
    id = serializers.CharField(source="object_id")

    class Meta:
        model = AsyncTranscription
        fields = ["bot_id", "id", "created_at", "updated_at", "state", "failure_data"]
        read_only_fields = fields

    def get_bot_id(self, obj):
        """Return the bot's object_id from the related recording"""
        return obj.recording.bot.object_id

    def get_state(self, obj):
        """Return the state as an API code"""
        return AsyncTranscriptionStates.state_to_api_code(obj.state)


class CreateZoomOAuthConnectionSerializer(serializers.Serializer):
    zoom_oauth_app_id = serializers.CharField(help_text="The Zoom Oauth App the connection is for", required=False, default=None)
    authorization_code = serializers.CharField(help_text="The authorization code received from Zoom during the OAuth flow")
    redirect_uri = serializers.CharField(help_text="The redirect URI used to obtain the authorization code")
    is_local_recording_token_supported = serializers.BooleanField(help_text="Whether the Zoom OAuth Connection supports generating local recording tokens", required=False, default=True)
    is_onbehalf_token_supported = serializers.BooleanField(help_text="Whether the Zoom OAuth Connection supports generating onbehalf tokens", required=False, default=False)

    metadata = serializers.JSONField(help_text="JSON object containing metadata to associate with the Zoom OAuth Connection", required=False, default=None)

    def validate_metadata(self, value):
        return _validate_metadata_attribute(value)

    def validate(self, data):
        """Validate that no unexpected fields are provided."""
        # Get all the field names defined in this serializer
        expected_fields = set(self.fields.keys())

        # Get all the fields provided in the input data
        provided_fields = set(self.initial_data.keys())

        # Check for unexpected fields
        unexpected_fields = provided_fields - expected_fields

        if unexpected_fields:
            raise serializers.ValidationError(f"Unexpected field(s): {', '.join(sorted(unexpected_fields))}. Allowed fields are: {', '.join(sorted(expected_fields))}")

        if not data.get("is_local_recording_token_supported") and not data.get("is_onbehalf_token_supported"):
            raise serializers.ValidationError("At least one of is_local_recording_token_supported or is_onbehalf_token_supported must be true")

        return data


class ZoomOAuthConnectionSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source="object_id")
    state = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()
    zoom_oauth_app_id = serializers.CharField(source="zoom_oauth_app.object_id")
    is_local_recording_token_supported = serializers.BooleanField()
    is_onbehalf_token_supported = serializers.BooleanField()

    @extend_schema_field(
        {
            "type": "string",
            "enum": ["connected", "disconnected"],
        }
    )
    def get_state(self, obj):
        """Convert zoom oauth connection state to API code"""
        mapping = {
            ZoomOAuthConnectionStates.CONNECTED: "connected",
            ZoomOAuthConnectionStates.DISCONNECTED: "disconnected",
        }
        return mapping.get(obj.state)

    @extend_schema_field({"type": "object", "description": "Metadata associated with the zoom oauth connection"})
    def get_metadata(self, obj):
        return obj.metadata

    class Meta:
        model = ZoomOAuthConnection
        fields = [
            "id",
            "zoom_oauth_app_id",
            "user_id",
            "account_id",
            "state",
            "metadata",
            "is_local_recording_token_supported",
            "is_onbehalf_token_supported",
            "connection_failure_data",
            "created_at",
            "updated_at",
            "last_successful_sync_at",
            "last_attempted_sync_at",
        ]
        read_only_fields = fields
