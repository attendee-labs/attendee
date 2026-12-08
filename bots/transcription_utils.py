import io
import json
import logging
import os
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Sequence

import requests

from bots.models import Credentials, Recording, ThirdPartyTranscriptionJob, ThirdPartyTranscriptionJobStates, TranscriptionFailureReasons, TranscriptionProviders, TranscriptionSettings, Utterance

logger = logging.getLogger(__name__)


def is_retryable_failure(failure_data):
    return failure_data.get("reason") in [
        TranscriptionFailureReasons.AUDIO_UPLOAD_FAILED,
        TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED,
        TranscriptionFailureReasons.TIMED_OUT,
        TranscriptionFailureReasons.RATE_LIMIT_EXCEEDED,
        TranscriptionFailureReasons.INTERNAL_ERROR,
    ]


def get_empty_transcript_for_utterance_group(utterances):
    # Forms a dict that maps utterance id to empty transcript
    return {utterance.id: {"transcript": "", "words": []} for utterance in utterances}


def get_mp3_for_utterance_group(
    utterances: Sequence[Utterance],
    *,
    silence_seconds: float = 3.0,
    channels: int = 1,
    sample_rate: int,
    sample_width_bytes: int = 2,  # 2 => 16-bit PCM (s16le)
    bitrate_kbps: int = 128,
    io_chunk_bytes: int = 256 * 1024,
) -> bytes:
    """
    Given an array of Utterance instances whose audio blobs are ALWAYS RAW PCM,
    returns an MP3 (as bytes) containing each utterance concatenated with `silence_seconds`
    of silence between them.

    Streaming properties:
      - PCM is streamed into ffmpeg stdin in chunks (no concatenation of PCM in memory).
      - Silence is streamed as zero-bytes in chunks.
      - MP3 is read from ffmpeg stdout in chunks.

    Important note:
      - Returning `bytes` inherently means the final MP3 is fully held in memory at the end.
        Its size is roughly (bitrate_kbps / 8) * duration_seconds (plus small overhead).

    Assumptions:
      - PCM is signed 16-bit little-endian (s16le). If yours differs (e.g. float32), change -f/-sample_width_bytes.
      - All utterances share the same sample rate (enforced), unless `sample_rate` is provided.

    Raises:
      - ValueError / RuntimeError on invalid inputs or ffmpeg failure.
    """
    if not utterances:
        raise ValueError("No utterances provided.")

    target_sr = sample_rate

    bytes_per_second = target_sr * int(channels) * int(sample_width_bytes)
    total_silence_bytes = int(round(float(silence_seconds) * bytes_per_second))

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        # input: raw pcm from stdin
        "-f",
        "s16le",
        "-ar",
        str(target_sr),
        "-ac",
        str(int(channels)),
        "-i",
        "pipe:0",
        # output: mp3 to stdout
        "-c:a",
        "libmp3lame",
        "-b:a",
        f"{int(bitrate_kbps)}k",
        "-f",
        "mp3",
        "pipe:1",
    ]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,  # unbuffered pipes
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    writer_exc: list[BaseException] = []

    def _write_pcm_and_silence() -> None:
        try:
            zero_chunk = b"\x00" * min(io_chunk_bytes, 256 * 1024)

            def write_buf(buf: memoryview) -> None:
                for off in range(0, len(buf), io_chunk_bytes):
                    proc.stdin.write(buf[off : off + io_chunk_bytes])

            def write_silence(nbytes: int) -> None:
                remaining = nbytes
                while remaining > 0:
                    take = min(len(zero_chunk), remaining)
                    proc.stdin.write(zero_chunk[:take])
                    remaining -= take

            for utterance_index, utterance in enumerate(utterances):
                if utterance.get_sample_rate() != target_sr:
                    raise ValueError(f"Sample rate mismatch: utterance {utterance.id} has {utterance.get_sample_rate()}, expected {target_sr}.")

                if utterance_index > 0:
                    write_silence(total_silence_bytes)

                blob = utterance.get_audio_blob()
                if blob is None:
                    raise ValueError(f"Utterance {utterance.id} has no audio_blob.")
                write_buf(memoryview(blob))

        except BaseException as e:
            writer_exc.append(e)
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    t = threading.Thread(target=_write_pcm_and_silence, name="ffmpeg_pcm_writer", daemon=True)
    t.start()

    # Read MP3 output while writer thread feeds stdin (prevents deadlocks on full stdout buffers).
    out = io.BytesIO()
    try:
        while True:
            chunk = proc.stdout.read(io_chunk_bytes)
            if not chunk:
                break
            out.write(chunk)

        rc = proc.wait()
        t.join()

        if writer_exc:
            # Prefer writer error (sample-rate mismatch, missing blob, etc.)
            raise writer_exc[0]

        if rc != 0:
            err = (proc.stderr.read() or b"").decode("utf-8", errors="replace")
            raise RuntimeError(f"ffmpeg failed (exit {rc}). stderr:\n{err}")

        return out.getvalue()

    finally:
        try:
            proc.kill()
        except Exception:
            pass


def split_transcription_by_utterance(
    transcription_result: Dict[str, Any],
    utterances: Sequence[Utterance],
    *,
    silence_seconds: float = 3.0,
) -> Dict[int, Dict[str, Any]]:
    """
    Split transcription result from a combined MP3 back into per-utterance results.

    Assumes:
      - utterances were concatenated in THIS order
      - each utterance contributes duration_ms / 1000.0 seconds of audio
      - exactly `silence_seconds` of silence was inserted between utterances

    Returns:
      { utterance_id: {"transcript": str, "words": [...], "language": str|None} }
    """
    if not utterances:
        return {}

    language = transcription_result.get("language")
    words = transcription_result.get("words") or []

    # Build utterance time windows in the combined audio.
    windows: List[tuple[int, float, float]] = []
    t = 0.0
    for u in utterances:
        dur_s = u.duration_ms / 1000.0
        start = t
        end = start + dur_s
        windows.append((u.id, start, end))
        t = end + silence_seconds

    output = {utterance.id: {"transcript": "", "words": [], "language": language} for utterance in utterances}

    # Assign each word to the first window it overlaps with.
    word_index = 0
    for window_index, (utterance_id, start, end) in enumerate(windows):
        utterance_words = []
        next_start = windows[window_index + 1][1] if window_index + 1 < len(windows) else None

        while word_index < len(words):
            w = words[word_index]
            # If word starts at or after window end, stop (no overlap with this window)
            if w["start"] >= end:
                break
            # If word ends after window start, it overlaps
            if w["end"] > start:
                # Check that word doesn't also overlap with next window (unexpected)
                if next_start is not None and w["end"] > next_start:
                    logger.warning(f"Word overlaps with subsequent window, skipping: {w}")
                else:
                    # Create a new word object with the start and end times adjusted to the current window
                    word_adjusted = dict(w)
                    word_adjusted["start"] = word_adjusted["start"] - start
                    word_adjusted["end"] = word_adjusted["end"] - start
                    utterance_words.append(word_adjusted)
            word_index += 1

        output[utterance_id]["words"] = utterance_words
        output[utterance_id]["transcript"] = " ".join(w["word"] for w in utterance_words)

    return output


def get_transcription_for_utterance_group(utterances):
    try:
        first_utterance = utterances[0]
        total_duration_ms = sum(utterance.duration_ms for utterance in utterances)

        transcription_provider = first_utterance.transcription_provider

        if transcription_provider == TranscriptionProviders.ASSEMBLY_AI:
            get_transcription_from_mp3_method = get_transcription_via_assemblyai_from_mp3
        elif transcription_provider == TranscriptionProviders.DEEPGRAM:
            get_transcription_from_mp3_method = get_transcription_via_deepgram_from_mp3
        elif transcription_provider == TranscriptionProviders.ELEVENLABS:
            get_transcription_from_mp3_method = get_transcription_via_elevenlabs_from_mp3
        else:
            raise Exception(f"Unknown or unsupported transcription provider: {transcription_provider}")

        transcription, error = get_transcription_from_mp3_method(
            retrieve_mp3_data_callback=lambda: get_mp3_for_utterance_group(utterances, sample_rate=first_utterance.get_sample_rate()),
            duration_ms=total_duration_ms,
            identifier=f"utterances {[utterance.id for utterance in utterances]}",
            transcription_settings=first_utterance.transcription_settings,
            recording=first_utterance.recording,
        )

        if error:
            return None, error

        return split_transcription_by_utterance(transcription, utterances), None
    except Exception as e:
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": str(e)}


def should_create_third_party_transcription_job_for_utterance_group(utterances):
    transcription_provider = utterances[0].transcription_provider
    if transcription_provider == TranscriptionProviders.ELEVENLABS:
        return os.getenv("USE_THIRD_PARTY_TRANSCRIPTION_JOBS_FOR_ELEVENLABS_ASYNC_TRANSCRIPTION", "false") == "true"
    return False


# Submits the utterance group to a provider that transcribes it in the background and returns
# {"provider_job_id": ..., "provider_job_data": {...}} describing the provider's job.
# The result is retrieved later by get_transcription_for_utterance_group_from_terminated_third_party_job
def create_third_party_transcription_job_for_utterance_group(utterances):
    try:
        first_utterance = utterances[0]
        total_duration_ms = sum(utterance.duration_ms for utterance in utterances)

        transcription_provider = first_utterance.transcription_provider

        if transcription_provider == TranscriptionProviders.ELEVENLABS:
            create_third_party_transcription_job_from_mp3_method = create_third_party_transcription_job_via_elevenlabs_from_mp3
        else:
            raise Exception(f"Unknown or unsupported transcription provider for third party transcription jobs: {transcription_provider}")

        return create_third_party_transcription_job_from_mp3_method(
            retrieve_mp3_data_callback=lambda: get_mp3_for_utterance_group(utterances, sample_rate=first_utterance.get_sample_rate()),
            duration_ms=total_duration_ms,
            identifier=f"utterances {[utterance.id for utterance in utterances]}",
            transcription_settings=first_utterance.transcription_settings,
            recording=first_utterance.recording,
        )
    except Exception as e:
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": str(e)}


# This will get a transcription result from a thrid party job that has either completed or failed
def get_transcription_for_utterance_group_from_terminated_third_party_job(third_party_transcription_job, utterances):
    try:
        first_utterance = utterances[0]

        transcription_provider = third_party_transcription_job.provider

        if transcription_provider == TranscriptionProviders.ELEVENLABS:
            get_transcription_from_terminated_third_party_job_method = get_transcription_via_elevenlabs_from_terminated_third_party_job
        else:
            raise Exception(f"Unknown or unsupported transcription provider for third party transcription jobs: {transcription_provider}")

        transcription, error = get_transcription_from_terminated_third_party_job_method(
            third_party_transcription_job=third_party_transcription_job,
            identifier=f"utterances {[utterance.id for utterance in utterances]} (third party transcription job {third_party_transcription_job.id})",
            transcription_settings=first_utterance.transcription_settings,
            recording=first_utterance.recording,
        )

        if error:
            return None, error

        return split_transcription_by_utterance(transcription, utterances), None
    except Exception as e:
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": str(e)}


def get_transcription_via_assemblyai_from_mp3(
    retrieve_mp3_data_callback: Callable[[], bytes],
    duration_ms: int,
    identifier: str,
    transcription_settings: TranscriptionSettings,
    recording: Recording,
):
    assemblyai_credentials_record = recording.bot.project.credentials.filter(credential_type=Credentials.CredentialTypes.ASSEMBLY_AI).first()
    if not assemblyai_credentials_record:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND}

    assemblyai_credentials = assemblyai_credentials_record.get_credentials()
    if not assemblyai_credentials:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND}

    api_key = assemblyai_credentials.get("api_key")
    if not api_key:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND, "error": "api_key not in credentials"}

    # If the audio blob is less than 175ms in duration, just return an empty transcription
    # Audio clips this short are almost never generated, it almost certainly didn't have any speech
    # and if we send it to the assemblyai api, the upload will fail
    if duration_ms < 175:
        logger.info(f"AssemblyAI transcription skipped for {identifier} because it's less than 175ms in duration")
        return {"transcript": "", "words": []}, None

    headers = {"authorization": api_key}
    base_url = transcription_settings.assemblyai_base_url()

    mp3_data = retrieve_mp3_data_callback()
    upload_response = requests.post(f"{base_url}/upload", headers=headers, data=mp3_data)

    if upload_response.status_code == 401:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_INVALID}

    if upload_response.status_code != 200:
        return None, {"reason": TranscriptionFailureReasons.AUDIO_UPLOAD_FAILED, "status_code": upload_response.status_code, "text": upload_response.text}

    upload_url = upload_response.json()["upload_url"]

    data = {
        "audio_url": upload_url,
        "speech_models": ["universal-3-5-pro", "universal-2"],
    }

    if transcription_settings.assembly_ai_language_detection():
        data["language_detection"] = True
    elif transcription_settings.assembly_ai_language_codes():
        data["language_codes"] = transcription_settings.assembly_ai_language_codes()
    elif transcription_settings.assembly_ai_language_code():
        data["language_code"] = transcription_settings.assembly_ai_language_code()

    # Add keyterms_prompt and speech_model if set
    keyterms_prompt = transcription_settings.assemblyai_keyterms_prompt()
    if keyterms_prompt:
        data["keyterms_prompt"] = keyterms_prompt
    custom_spelling = transcription_settings.assemblyai_custom_spelling()
    if custom_spelling:
        data["custom_spelling"] = custom_spelling
    prompt = transcription_settings.assemblyai_prompt()
    if prompt:
        data["prompt"] = prompt
    speech_model = transcription_settings.assemblyai_speech_model()
    if speech_model:
        if "speech_models" in data:
            del data["speech_models"]
        data["speech_model"] = speech_model
    speech_models = transcription_settings.assemblyai_speech_models()
    if speech_models:
        if "speech_model" in data:
            del data["speech_model"]
        data["speech_models"] = speech_models

    if transcription_settings.assemblyai_speaker_labels():
        data["speaker_labels"] = True

    language_detection_options = transcription_settings.assemblyai_language_detection_options()
    if language_detection_options:
        data["language_detection_options"] = language_detection_options

    language_confidence_threshold = transcription_settings.assemblyai_language_confidence_threshold()
    if language_confidence_threshold is not None:
        data["language_confidence_threshold"] = language_confidence_threshold

    url = f"{base_url}/transcript"
    response = requests.post(url, json=data, headers=headers)

    if response.status_code != 200:
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "status_code": response.status_code, "text": response.text}

    transcript_id = response.json()["id"]
    polling_endpoint = f"{base_url}/transcript/{transcript_id}"
    logger.info(f"AssemblyAI transcription polling endpoint: {polling_endpoint} for utterance {identifier}")

    # Poll the result_url until we get a completed transcription
    max_retries = int(os.getenv("TRANSCRIPTION_POLLING_TIMEOUT_SECONDS", 120))  # Maximum number of retries (2 minutes with 1s sleep)
    retry_count = 0

    while retry_count < max_retries:
        polling_response = requests.get(polling_endpoint, headers=headers)

        if polling_response.status_code != 200:
            logger.error(f"AssemblyAI result fetch failed with status code {polling_response.status_code}")
            time.sleep(10)
            retry_count += 10
            continue

        transcription_result = polling_response.json()

        if transcription_result["status"] == "completed":
            logger.info("AssemblyAI transcription completed successfully, now deleting from AssemblyAI.")

            # Delete the transcript from AssemblyAI
            delete_response = requests.delete(polling_endpoint, headers=headers)
            if delete_response.status_code != 200:
                logger.error(f"AssemblyAI delete failed with status code {delete_response.status_code}: {delete_response.text}")
            else:
                logger.info("AssemblyAI delete successful")

            transcript_text = transcription_result.get("text", "")
            words = transcription_result.get("words", [])

            formatted_words = []
            if words:
                for word in words:
                    formatted_word = {
                        "word": word["text"],
                        "start": word["start"] / 1000.0,
                        "end": word["end"] / 1000.0,
                        "confidence": word["confidence"],
                    }
                    if "speaker" in word:
                        formatted_word["speaker"] = word["speaker"]

                    formatted_words.append(formatted_word)

            transcription = {"transcript": transcript_text, "words": formatted_words, "language": transcription_result.get("language_code", None)}
            return transcription, None

        elif transcription_result["status"] == "error":
            error = transcription_result.get("error")

            if error and "language_detection cannot be performed on files with no spoken audio" in error:
                logger.info(f"AssemblyAI transcription skipped for {identifier} because it did not have any spoken audio and we tried to detect language")
                return {"transcript": "", "words": []}, None

            return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "step": "transcribe_result_poll", "error": error}

        else:  # queued, processing
            logger.info(f"AssemblyAI transcription status: {transcription_result['status']}, waiting...")
            time.sleep(1)
            retry_count += 1

    # If we've reached here, we've timed out
    return None, {"reason": TranscriptionFailureReasons.TIMED_OUT, "step": "transcribe_result_poll"}


def get_elevenlabs_speech_to_text_request(transcription_settings: TranscriptionSettings):
    """Returns the URL and multipart form fields for ElevenLabs' speech-to-text endpoint. Settings that aren't set aren't sent."""
    url = f"{transcription_settings.elevenlabs_base_url()}/v1/speech-to-text"
    data = {
        "model_id": transcription_settings.elevenlabs_model_id(),
        "language_code": transcription_settings.elevenlabs_language_code(),
        "tag_audio_events": transcription_settings.elevenlabs_tag_audio_events(),
        # A list is sent as a repeated form field, like ElevenLabs' own SDK does
        "keyterms": transcription_settings.elevenlabs_keyterms(),
        "diarize": transcription_settings.elevenlabs_diarize(),
        "num_speakers": transcription_settings.elevenlabs_num_speakers(),
        "diarization_threshold": transcription_settings.elevenlabs_diarization_threshold(),
    }
    return url, {key: value for key, value in data.items() if value is not None}


def get_words_from_elevenlabs_response(result: dict):
    """Keeps only the spoken words from ElevenLabs' response; drops its spacing and audio_event entries. Times are in seconds."""
    words = []
    for word in result.get("words", []):
        if word.get("type", "word") != "word":
            continue
        formatted_word = {"word": word.get("text"), "start": word.get("start"), "end": word.get("end")}
        if word.get("speaker_id") is not None:
            formatted_word["speaker"] = word["speaker_id"]
        words.append(formatted_word)
    return words


def get_elevenlabs_api_key(recording: Recording):
    elevenlabs_credentials_record = recording.bot.project.credentials.filter(credential_type=Credentials.CredentialTypes.ELEVENLABS).first()
    if not elevenlabs_credentials_record:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND}

    elevenlabs_credentials = elevenlabs_credentials_record.get_credentials()
    if not elevenlabs_credentials:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND}

    api_key = elevenlabs_credentials.get("api_key")
    if not api_key:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND, "error": "api_key not in credentials"}

    return api_key, None


def create_third_party_transcription_job_via_elevenlabs_from_mp3(
    retrieve_mp3_data_callback: Callable[[], bytes],
    duration_ms: int,
    identifier: str,
    transcription_settings: TranscriptionSettings,
    recording: Recording,
):
    api_key, error = get_elevenlabs_api_key(recording)
    if error:
        return None, error

    url, data = get_elevenlabs_speech_to_text_request(transcription_settings)
    # The request returns early and the transcription is delivered to the speech-to-text webhooks configured in ElevenLabs
    data["webhook"] = True
    # Without a webhook_id, ElevenLabs sends the transcription to every speech-to-text webhook configured in the workspace
    if transcription_settings.elevenlabs_webhook_id():
        data["webhook_id"] = transcription_settings.elevenlabs_webhook_id()
    headers = {
        "xi-api-key": api_key,
    }
    files = {"file": ("audio.mp3", retrieve_mp3_data_callback(), "audio/mpeg")}

    try:
        response = requests.post(url, headers=headers, files=files, data=data)

        if response.status_code == 401:
            return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_INVALID}

        if response.status_code == 429:
            return None, {"reason": TranscriptionFailureReasons.RATE_LIMIT_EXCEEDED, "status_code": response.status_code}

        if response.status_code not in (200, 202):
            logger.error(f"ElevenLabs third party transcription job creation failed for {identifier} with status code {response.status_code}: {response.text}")
            return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "status_code": response.status_code, "response_text": response.text}

        # The webhook payload identifies the job by request_id, but the transcript can only be fetched by transcription_id
        result = response.json()
        request_id = result.get("request_id")
        transcription_id = result.get("transcription_id")
        if not request_id or not transcription_id:
            logger.error(f"ElevenLabs third party transcription job creation response for {identifier} was missing request_id or transcription_id: {response.text}")
            return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "status_code": response.status_code, "response_text": response.text}

        logger.info(f"ElevenLabs third party transcription job {request_id} created for {identifier}")
        return {"provider_job_id": request_id, "provider_job_data": {"transcription_id": transcription_id}}, None

    except requests.exceptions.RequestException as e:
        logger.error(f"ElevenLabs third party transcription job creation request failed for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error": str(e)}
    except json.JSONDecodeError as e:
        logger.error(f"ElevenLabs third party transcription job creation response parsing failed for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error": f"Invalid JSON response: {str(e)}"}
    except Exception as e:
        logger.error(f"ElevenLabs third party transcription job creation unexpected error for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": str(e)}


def get_transcription_from_elevenlabs_response(result: dict, identifier: str):
    if result.get("language_probability", 0.0) < 0.5:
        logger.info(f"ElevenLabs transcription skipped for {identifier} because the language probability was less than 0.5")
        return {"transcript": "", "words": []}

    return {"transcript": result.get("text", ""), "words": get_words_from_elevenlabs_response(result), "language": result.get("language_code", None)}


def get_transcription_via_elevenlabs_from_terminated_third_party_job(
    third_party_transcription_job: ThirdPartyTranscriptionJob,
    identifier: str,
    transcription_settings: TranscriptionSettings,
    recording: Recording,
):
    if third_party_transcription_job.state == ThirdPartyTranscriptionJobStates.FAILED:
        logger.error(f"ElevenLabs third party transcription job failed for {identifier}: {third_party_transcription_job.failure_data}")
        return None, {"reason": TranscriptionFailureReasons.THIRD_PARTY_TRANSCRIPTION_JOB_FAILED, "provider_failure_data": third_party_transcription_job.failure_data}

    api_key, error = get_elevenlabs_api_key(recording)
    if error:
        return None, error

    transcription_id = third_party_transcription_job.provider_job_data.get("transcription_id")
    if not transcription_id:
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": "transcription_id not in provider_job_data"}

    url = f"{transcription_settings.elevenlabs_base_url()}/v1/speech-to-text/transcripts/{transcription_id}"
    headers = {
        "xi-api-key": api_key,
    }

    try:
        response = requests.get(url, headers=headers)

        if response.status_code == 401:
            return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_INVALID}

        if response.status_code == 429:
            return None, {"reason": TranscriptionFailureReasons.RATE_LIMIT_EXCEEDED, "status_code": response.status_code}

        if response.status_code != 200:
            logger.error(f"ElevenLabs transcript retrieval failed for {identifier} with status code {response.status_code}: {response.text}")
            return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "status_code": response.status_code, "response_text": response.text}

        result = response.json()
        logger.info(f"ElevenLabs transcript retrieved successfully for {identifier}")

        return get_transcription_from_elevenlabs_response(result, identifier), None

    except requests.exceptions.RequestException as e:
        logger.error(f"ElevenLabs transcript retrieval request failed for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error": str(e)}
    except json.JSONDecodeError as e:
        logger.error(f"ElevenLabs transcript retrieval response parsing failed for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error": f"Invalid JSON response: {str(e)}"}
    except Exception as e:
        logger.error(f"ElevenLabs transcript retrieval unexpected error for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": str(e)}


def get_transcription_via_elevenlabs_from_mp3(
    retrieve_mp3_data_callback: Callable[[], bytes],
    duration_ms: int,
    identifier: str,
    transcription_settings: TranscriptionSettings,
    recording: Recording,
):
    api_key, error = get_elevenlabs_api_key(recording)
    if error:
        return None, error

    url, data = get_elevenlabs_speech_to_text_request(transcription_settings)
    headers = {
        "xi-api-key": api_key,
    }
    files = {"file": ("audio.mp3", retrieve_mp3_data_callback(), "audio/mpeg")}

    try:
        response = requests.post(url, headers=headers, files=files, data=data)

        if response.status_code == 401:
            return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_INVALID}

        if response.status_code == 429:
            return None, {"reason": TranscriptionFailureReasons.RATE_LIMIT_EXCEEDED, "status_code": response.status_code}

        if response.status_code != 200:
            logger.error(f"ElevenLabs transcription failed for {identifier} with status code {response.status_code}: {response.text}")
            return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "status_code": response.status_code, "response_text": response.text}

        result = response.json()
        logger.info(f"ElevenLabs transcription completed successfully for {identifier}")

        return get_transcription_from_elevenlabs_response(result, identifier), None

    except requests.exceptions.RequestException as e:
        logger.error(f"ElevenLabs transcription request failed for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error": str(e)}
    except json.JSONDecodeError as e:
        logger.error(f"ElevenLabs transcription response parsing failed for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error": f"Invalid JSON response: {str(e)}"}
    except Exception as e:
        logger.error(f"ElevenLabs transcription unexpected error for {identifier}: {str(e)}")
        return None, {"reason": TranscriptionFailureReasons.INTERNAL_ERROR, "error": str(e)}


def get_transcription_via_deepgram_from_mp3(
    retrieve_mp3_data_callback: Callable[[], bytes],
    duration_ms: int,
    identifier: str,
    transcription_settings: TranscriptionSettings,
    recording: Recording,
):
    return get_transcription_via_deepgram_from_audio_data(identifier=identifier, transcription_settings=transcription_settings, recording=recording, retrieve_mp3_data_callback=retrieve_mp3_data_callback)


def get_transcription_via_deepgram_from_audio_data(
    identifier: str,
    transcription_settings: TranscriptionSettings,
    recording: Recording,
    retrieve_mp3_data_callback: Callable[[], bytes] | None = None,
    retrieve_pcm_data_callback: Callable[[], tuple[bytes, Dict[str, Any]]] | None = None,
):
    """
    Transcribe audio with Deepgram.

    Exactly one of the following callbacks must be provided:
      - retrieve_mp3_data_callback: returns MP3 bytes. Deepgram auto-detects the
        container/encoding, so no extra audio options are passed.
      - retrieve_pcm_data_callback: returns a tuple of (raw PCM bytes, audio_options),
        where audio_options is a dict of extra PrerecordedOptions kwargs describing the
        PCM data (e.g. {"encoding": "linear16", "sample_rate": 16000}).
    """
    if (retrieve_mp3_data_callback is None) == (retrieve_pcm_data_callback is None):
        raise ValueError("Exactly one of retrieve_mp3_data_callback or retrieve_pcm_data_callback must be provided.")

    from deepgram import (
        DeepgramApiError,
        DeepgramClient,
        DeepgramClientOptions,
        FileSource,
        PrerecordedOptions,
    )

    deepgram_credentials_record = recording.bot.project.credentials.filter(credential_type=Credentials.CredentialTypes.DEEPGRAM).first()
    if not deepgram_credentials_record:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND}

    deepgram_credentials = deepgram_credentials_record.get_credentials()
    if not deepgram_credentials:
        return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_NOT_FOUND}

    deepgram_model = transcription_settings.deepgram_model()

    if retrieve_pcm_data_callback is not None:
        buffer, audio_options = retrieve_pcm_data_callback()
    else:
        buffer = retrieve_mp3_data_callback()
        audio_options = {}

    payload: FileSource = {
        "buffer": buffer,
    }

    options = PrerecordedOptions(
        model=deepgram_model,
        smart_format=True,
        language=transcription_settings.deepgram_language(),
        detect_language=transcription_settings.deepgram_detect_language(),
        keyterm=transcription_settings.deepgram_keyterms(),
        keywords=transcription_settings.deepgram_keywords(),
        redact=transcription_settings.deepgram_redaction_settings(),
        replace=transcription_settings.deepgram_replace_settings(),
        **audio_options,
    )

    addons = {}
    if transcription_settings.deepgram_mip_opt_out():
        addons["mip_opt_out"] = "true"

    deepgram_base_url = transcription_settings.deepgram_base_url()
    if deepgram_base_url:
        logger.info(f"Using Deepgram base URL {deepgram_base_url} for transcription")
        config = DeepgramClientOptions(url=deepgram_base_url)
        deepgram = DeepgramClient(deepgram_credentials["api_key"], config)
    else:
        deepgram = DeepgramClient(deepgram_credentials["api_key"])

    try:
        response = deepgram.listen.rest.v("1").transcribe_file(payload, options, addons or None)
    except DeepgramApiError as e:
        original_error_json = json.loads(e.original_error)
        if original_error_json.get("err_code") == "INVALID_AUTH":
            return None, {"reason": TranscriptionFailureReasons.CREDENTIALS_INVALID}
        return None, {"reason": TranscriptionFailureReasons.TRANSCRIPTION_REQUEST_FAILED, "error_code": original_error_json.get("err_code"), "error_json": original_error_json}

    logger.info(f"Deepgram transcription complete for {identifier} with model {deepgram_model}")
    alternatives = response.results.channels[0].alternatives
    if len(alternatives) == 0:
        logger.info(f"Deepgram transcription for {identifier} with model {deepgram_model} had no alternatives, returning empty transcription")
        return {"transcript": "", "words": []}, None
    return json.loads(alternatives[0].to_json()), None
