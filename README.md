# gptme-tts-wyoming

A [gptme](https://github.com/gptme/gptme) TTS plugin that speaks assistant responses via the [Wyoming protocol](https://github.com/OHF-Voice/wyoming). Works with any Wyoming-compatible TTS server — wyoming-xtts, wyoming-piper, etc.

## Why

gptme's built-in TTS requires running a separate Kokoro server. If you already have a Wyoming TTS server (e.g. for Home Assistant voice pipelines), this plugin lets gptme use it directly. One TTS engine, two consumers.

## Install

```bash
pip install gptme-tts-wyoming
# or from source
pip install git+https://github.com/snowmirage/gptme-tts-wyoming.git
```

## Configure

In your gptme config (`~/.config/gptme/config.toml` or `gptme.toml`):

```toml
[env]
# Point at your Wyoming TTS server
WYOMING_TTS_HOST = "10.2.0.117"
WYOMING_TTS_PORT = "10200"

# Load this plugin's tool module and disable the built-in TTS
TOOL_MODULES = "gptme.tools,gptme_tts_wyoming"
TOOL_ALLOWLIST = "save,patch,shell,python,tts"  # include tts

# Optional
GPTME_TTS_VOICE = "jarvis"
GPTME_TTS_SPEED = "1.0"
GPTME_VOICE_FINISH = "true"
```

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `WYOMING_TTS_HOST` | `10.2.0.117` | Wyoming TTS server host |
| `WYOMING_TTS_PORT` | `10200` | Wyoming TTS server port |
| `GPTME_TTS_VOICE` | *(none)* | Voice name to request |
| `GPTME_TTS_SPEED` | `1.0` | Speech speed (0.5-2.0) |
| `GPTME_VOICE_FINISH` | *(off)* | Wait for speech before session exit |

## How it works

1. gptme generates a response
2. The `speak_on_generation` hook fires
3. Text is cleaned (code blocks, markdown, emojis stripped)
4. Chunks are sent as `Synthesize` events via Wyoming TCP protocol
5. Audio chunks are received and played locally via gptme's sound system

## License

MIT
