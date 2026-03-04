"""Wyoming protocol TTS tool for gptme.

Sends Synthesize requests to a Wyoming TTS server and plays the returned
audio chunks locally. Uses gptme's built-in sound utility for playback
and reuses the same text-cleaning / sentence-splitting logic from the
built-in TTS tool.
"""

import asyncio
import io
import logging
import os
import queue
import re
import struct
import threading

from gptme.tools.base import ToolSpec
from gptme.util.sound import is_audio_available, play_audio_data, stop_audio
from gptme.util.sound import set_volume as set_audio_volume

log = logging.getLogger(__name__)

# Wyoming server defaults (wyoming-xtts on Unraid GPU 0)
WYOMING_HOST = os.getenv("WYOMING_TTS_HOST", "10.2.0.123")
WYOMING_PORT = int(os.getenv("WYOMING_TTS_PORT", "10200"))

# TTS state
tts_request_queue: queue.Queue[str | None] = queue.Queue()
tts_processor_thread: threading.Thread | None = None
current_speed = 1.0

# --- Text cleaning (adapted from gptme.tools.tts) ---

re_thinking = re.compile(r"<think(ing)?>.*?(\n</think(ing)?>|$)", flags=re.DOTALL)
re_tool_use = re.compile(r"```[\w\. ~/\-]+\n(.*?)(\n```|$)", flags=re.DOTALL)
re_markdown_header = re.compile(r"^(#+)\s+(.*?)$", flags=re.MULTILINE)
emoji_pattern = re.compile(
    "["
    "\U0001f600-\U0001f64f"
    "\U0001f300-\U0001f5ff"
    "\U0001f680-\U0001f6ff"
    "\U0001f1e0-\U0001f1ff"
    "\U0001f900-\U0001f9ff"
    "\u2705\U0001f916\u2728"
    "]+",
    flags=re.UNICODE,
)


def clean_for_speech(content: str) -> str:
    """Remove markup, code blocks, emojis, etc. for spoken output."""
    content = re_thinking.sub("", content)
    content = re_tool_use.sub("", content)
    content = re_markdown_header.sub(r"\2", content)
    content = re.sub(r"\*\*(.*?)\*\*", r"\1", content)
    content = re.sub(r"\(.*?\)", "", content)
    content = emoji_pattern.sub("", content)
    return content.strip()


def split_text(text: str) -> list[str]:
    """Split text into sentence-sized chunks for streaming TTS."""
    sentence_end = re.compile(r"([.!?])(?:\s+|$)")
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    result = []

    for paragraph in paragraphs:
        for line in paragraph.split("\n"):
            line = line.strip()
            if not line:
                continue
            # Protect decimal numbers
            protected = re.sub(r"(\d+)\.(\d+)", r"\1@\2", line)
            parts = sentence_end.split(protected)
            i = 0
            while i < len(parts):
                part = parts[i].strip()
                if not part:
                    i += 1
                    continue
                part = part.replace("@", ".")
                if i + 1 < len(parts):
                    result.append(part + parts[i + 1])
                    i += 2
                else:
                    result.append(part)
                    i += 1

    return [s for s in result if s.strip()]


def join_short_sentences(sentences: list[str], max_length: int = 300) -> list[str]:
    """Combine short sentences to reduce TTS round-trips."""
    result = []
    current = ""
    for sentence in sentences:
        if not sentence.strip():
            if current:
                result.append(current)
                current = ""
            continue
        if not current:
            current = sentence
        else:
            combined = f"{current} {sentence.lstrip()}"
            if len(combined) <= max_length:
                current = combined
            else:
                result.append(current)
                current = sentence
    if current:
        result.append(current)
    return result


# --- Wyoming protocol communication ---


def _build_wav(pcm_data: bytes, rate: int, width: int, channels: int) -> bytes:
    """Wrap raw PCM bytes in a WAV header."""
    data_size = len(pcm_data)
    # RIFF header + fmt chunk + data chunk
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,  # fmt chunk size
        1,  # PCM format
        channels,
        rate,
        rate * channels * width,  # byte rate
        channels * width,  # block align
        width * 8,  # bits per sample
        b"data",
        data_size,
    )
    return header + pcm_data


async def _synthesize_async(text: str) -> tuple[bytes, int, int, int] | None:
    """Send a Synthesize request to the Wyoming server, return (pcm, rate, width, channels)."""
    from wyoming.audio import AudioChunk, AudioStart, AudioStop
    from wyoming.client import AsyncTcpClient
    from wyoming.tts import Synthesize, SynthesizeVoice

    voice_name = os.getenv("GPTME_TTS_VOICE")
    voice = SynthesizeVoice(name=voice_name) if voice_name else None

    try:
        async with AsyncTcpClient(WYOMING_HOST, WYOMING_PORT) as client:
            # Send synthesis request
            synth = Synthesize(text=text, voice=voice)
            await client.write_event(synth.event())

            # Collect audio response
            audio_rate = 22050
            audio_width = 2
            audio_channels = 1
            pcm_chunks: list[bytes] = []

            while True:
                event = await asyncio.wait_for(client.read_event(), timeout=30.0)
                if event is None:
                    break

                if AudioStart.is_type(event.type):
                    audio_info = AudioStart.from_event(event)
                    audio_rate = audio_info.rate
                    audio_width = audio_info.width
                    audio_channels = audio_info.channels

                elif AudioChunk.is_type(event.type):
                    chunk = AudioChunk.from_event(event)
                    pcm_chunks.append(chunk.audio)

                elif AudioStop.is_type(event.type):
                    break

            if not pcm_chunks:
                log.warning("Wyoming TTS returned no audio data")
                return None

            return b"".join(pcm_chunks), audio_rate, audio_width, audio_channels

    except asyncio.TimeoutError:
        log.error(f"Wyoming TTS timed out for: {text[:60]}...")
        return None
    except (OSError, ConnectionError) as e:
        log.error(f"Wyoming TTS connection failed ({WYOMING_HOST}:{WYOMING_PORT}): {e}")
        return None


def _synthesize(text: str) -> tuple[bytes, int, int, int] | None:
    """Synchronous wrapper around async Wyoming synthesis."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # We're inside an existing event loop — use a new thread
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(
                    lambda: asyncio.run(_synthesize_async(text))
                ).result(timeout=60)
        else:
            return loop.run_until_complete(_synthesize_async(text))
    except RuntimeError:
        return asyncio.run(_synthesize_async(text))


# --- TTS processor thread ---


def _tts_processor_thread_fn():
    """Background thread: dequeue text, synthesize via Wyoming, play audio."""
    log.debug("Wyoming TTS processor ready")
    while True:
        try:
            chunk = tts_request_queue.get()
            if chunk is None:
                break

            result = _synthesize(chunk)
            if result is None:
                tts_request_queue.task_done()
                continue

            pcm_data, rate, width, channels = result

            # Convert PCM to WAV so scipy can parse it for playback
            wav_bytes = _build_wav(pcm_data, rate, width, channels)

            import scipy.io.wavfile as wavfile

            audio_buf = io.BytesIO(wav_bytes)
            sample_rate, data = wavfile.read(audio_buf)
            play_audio_data(data, sample_rate, block=False)

            tts_request_queue.task_done()

        except Exception as e:
            log.error(f"Wyoming TTS processing error: {e}")
            tts_request_queue.task_done()


def ensure_tts_thread():
    """Start the TTS processor thread if not running."""
    global tts_processor_thread
    if tts_processor_thread is None or not tts_processor_thread.is_alive():
        tts_processor_thread = threading.Thread(target=_tts_processor_thread_fn, daemon=True)
        tts_processor_thread.start()


# --- Public API (matches gptme TTS tool interface) ---


def is_available() -> bool:
    """Check if Wyoming TTS server is reachable."""
    if not is_audio_available():
        return False
    import socket

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2)
        result = sock.connect_ex((WYOMING_HOST, WYOMING_PORT))
        sock.close()
        return result == 0
    except (OSError, socket.timeout):
        return False


def init() -> "ToolSpec":
    """Initialize the Wyoming TTS tool."""
    global current_speed
    if speed_env := os.getenv("GPTME_TTS_SPEED"):
        try:
            speed = float(speed_env)
            if 0.5 <= speed <= 2.0:
                current_speed = speed
        except ValueError:
            pass

    if is_available():
        log.info(f"Wyoming TTS available at {WYOMING_HOST}:{WYOMING_PORT}")
    else:
        log.warning(f"Wyoming TTS not available at {WYOMING_HOST}:{WYOMING_PORT}")
    return tool


def speak(text, block=False, interrupt=True, clean=True):
    """Speak text via Wyoming TTS server.

    Args:
        text: Text to speak
        block: Wait for audio to finish
        interrupt: Stop current speech first
        clean: Remove markup/code before speaking
    """
    if clean:
        text = clean_for_speech(text).strip()
    if not text:
        return

    log.info(f"Speaking ({len(text)} chars) via Wyoming TTS")

    if interrupt:
        stop()

    try:
        chunks = join_short_sentences(split_text(text))
        ensure_tts_thread()
        for chunk in chunks:
            if chunk.strip():
                tts_request_queue.put(chunk)
        if block:
            tts_request_queue.join()
    except Exception as e:
        log.error(f"Failed to queue text for speech: {e}")


def set_speed(speed):
    """Set speaking speed (0.5 to 2.0)."""
    global current_speed
    current_speed = max(0.5, min(2.0, speed))


def set_volume(volume):
    """Set playback volume (0.0 to 1.0)."""
    set_audio_volume(max(0.0, min(1.0, volume)))


def stop():
    """Stop current speech and clear queue."""
    stop_audio()
    with tts_request_queue.mutex:
        tts_request_queue.queue.clear()
        tts_request_queue.all_tasks_done.notify_all()
    global tts_processor_thread
    if tts_processor_thread and tts_processor_thread.is_alive():
        tts_request_queue.put(None)
        try:
            tts_processor_thread.join(timeout=1)
        except RuntimeError:
            pass


# --- Hooks ---


def speak_on_generation(message, workspace=None, **kwargs):
    """Hook: auto-speak assistant messages.

    Skips messages that are just completion-loop acknowledgments
    (short responses to gptme's 'did you mean to finish?' prompt).
    """
    if message.role != "assistant":
        return

    # Clean the content to see what would actually be spoken
    cleaned = clean_for_speech(message.content).strip()

    # Skip empty messages or messages that are just complete tool calls
    if not cleaned:
        yield
        return

    # Skip short meta-responses in the auto-reply loop (e.g. "I've already said hello",
    # "Got it — no tool call needed", "I'm done here", etc.)
    # These are typically under 100 chars and follow a system auto-reply prompt
    completion_phrases = [
        "already", "done", "complete", "finished", "no tool", "nothing more",
        "no further", "that's it", "that's all",
    ]
    if len(cleaned) < 100 and any(p in cleaned.lower() for p in completion_phrases):
        log.debug(f"Skipping completion-loop message: {cleaned[:60]}...")
        yield
        return

    speak(message.content)
    yield


def wait_on_session_end(manager, **kwargs):
    """Hook: wait for TTS to finish before exit."""
    if os.environ.get("GPTME_VOICE_FINISH", "").lower() not in ["1", "true"]:
        return
    log.info("Waiting for Wyoming TTS to finish...")
    try:
        tts_request_queue.join()
        from gptme.util.sound import wait_for_audio

        wait_for_audio()
    except KeyboardInterrupt:
        stop()
    yield


# --- ToolSpec registration ---

tool = ToolSpec(
    "tts_wyoming",
    desc="Text-to-speech via Wyoming protocol (XTTS/Piper/etc.)",
    instructions="Speaks assistant responses aloud using a Wyoming TTS server. "
    "Code blocks and markup are stripped. The assistant cannot hear the output.",
    available=is_available,
    functions=[speak, set_speed, set_volume, stop],
    init=init,
    hooks={
        "speak_on_generation": (
            "generation_post",
            speak_on_generation,
            0,
        ),
        "wait_on_session_end": (
            "session_end",
            wait_on_session_end,
            0,
        ),
    },
)
