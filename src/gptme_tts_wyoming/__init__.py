"""gptme TTS plugin using Wyoming protocol.

Connects to a Wyoming-compatible TTS server (e.g. wyoming-xtts, wyoming-piper)
and plays synthesized speech locally. Drop-in replacement for gptme's built-in
Kokoro TTS tool.

Environment variables:
    WYOMING_TTS_HOST: Wyoming TTS server hostname (default: 10.2.0.117)
    WYOMING_TTS_PORT: Wyoming TTS server port (default: 10200)
    GPTME_TTS_VOICE: Voice name to request (optional)
    GPTME_TTS_SPEED: Speech speed 0.5-2.0 (default: 1.0)
    GPTME_VOICE_FINISH: If "true"/"1", wait for speech before session exit
"""

from .tool import tool

__all__ = ["tool"]
