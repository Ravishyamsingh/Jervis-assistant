# JARVIS Assistant

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![PyQt6](https://img.shields.io/badge/UI-PyQt6-41CD52?logo=qt&logoColor=white)
![Gemini](https://img.shields.io/badge/LLM-Google%20Gemini-8E75B2?logo=googlegemini&logoColor=white)
![Ollama](https://img.shields.io/badge/Local%20LLM-Ollama-black?logo=ollama&logoColor=white)
![Whisper](https://img.shields.io/badge/STT-Whisper-412991?logo=openai&logoColor=white)
![Piper](https://img.shields.io/badge/Local%20TTS-Piper-0F766E)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![Playwright](https://img.shields.io/badge/Automation-Playwright-2EAD33?logo=playwright&logoColor=white)
![OpenWakeWord](https://img.shields.io/badge/Wake%20word-openWakeWord-FF6F00)
![SoundDevice](https://img.shields.io/badge/Audio-sounddevice-4B5563)
![Windows](https://img.shields.io/badge/OS-Windows-0078D4?logo=windows&logoColor=white)
![macOS](https://img.shields.io/badge/OS-macOS-000000?logo=apple&logoColor=white)
![Linux](https://img.shields.io/badge/OS-Linux-FCC624?logo=linux&logoColor=black)

<a href="https://hits.sh/github.com/Ravishyamsingh/Jervis-assistant/"><img alt="Hits" src="https://hits.sh/github.com/Ravishyamsingh/Jervis-assistant.svg?label=Viewer%20Count&color=355C7D&labelColor=4083e9"/></a>

JARVIS is a cross-platform desktop voice assistant that can hear, see, speak, control the computer, manage files, search the web, and run extensible actions.

## Features

- Real-time voice conversation with Gemini Live.
- Optional local or hosted STT → LLM → TTS pipeline.
- Local `faster-whisper` speech recognition and Piper neural voices.
- Optional “Hey Jarvis” wake word using `openwakeword`.
- Screen and webcam vision through the active language model.
- Desktop, application, browser, file, system, reminder, and media controls.
- Persistent personal memory stored locally in JSON.
- Auto-discovered actions and drop-in Python plugins.
- Phone dashboard with QR pairing, HTTP/WebSocket control, and phone audio.
- Web search, YouTube tools, Google Flights lookup, weather search, and messaging automation.

## Architecture

- `main.py` — application runtime, Gemini Live session, audio loops, tool dispatch, and reconnect logic.
- `ui.py` — PyQt6 HUD, avatar, settings, logs, and control panels.
- `core/` — voice, wake word, memory helpers, action/plugin loaders, prompts, and Gemini client logic.
- `providers/` — optional STT, LLM, TTS, and pipeline implementations.
- `actions/` — built-in self-describing tools discovered from `TOOL` declarations.
- `plugins/` — drop-in extensions discovered from `PLUGIN` declarations.
- `memory/` — JSON memory and configuration management.
- `dashboard/` — local FastAPI/Uvicorn remote-control server.

## AI and Voice Engines

### Default mode

- Remote Google Gemini Live API.
- Default live model: `gemini-3.1-flash-live-preview`.
- 16 kHz mono microphone input and 24 kHz mono generated audio output.
- Gemini provides the default speech recognition and voice synthesis.

### Optional provider mode

- STT: local `faster-whisper`, OpenAI Whisper API, or Groq Whisper.
- LLM: Ollama, LM Studio, llama.cpp, vLLM, Jan, OpenAI-compatible APIs, and supported hosted providers.
- TTS: Piper, Windows SAPI, macOS `say`, Linux `espeak`, or ElevenLabs.
- The provider pipeline can be configured from the application settings.

## Requirements

- Python 3.11 or newer.
- A working microphone and audio output device.
- A Gemini API key for the default cloud engine.
- Optional dependencies are installed only for the features you use.

## Installation

```bash
git clone https://github.com/Ravishyamsingh/Jervis-assistant.git
cd Jervis-assistant
python -m venv .venv

# Windows
.venv\\Scripts\\activate

# macOS/Linux
# source .venv/bin/activate

python setup.py
python main.py
```

On first launch, enter the Gemini API key when prompted. The key is stored in `config/api_keys.json`, which is ignored by Git.

## Configuration

- Use the application settings panel to select voices, audio devices, wake word, push-to-talk, providers, and dashboard options.
- Enable the local wake word from the `WAKE WORD` settings section.
- Choose local providers when audio and model requests must remain on your machine.
- Install optional provider packages from the settings panel or with `pip` as required.

## Privacy and Storage

- Gemini mode sends microphone audio to Google while a live session is active.
- A fully local provider pipeline can keep audio, transcripts, and model requests on the local network or device.
- Long-term memory is stored in `memory/long_term.json`.
- API keys and personal runtime data are excluded from version control by `.gitignore`.

## License and Attribution

Licensed under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/). Commercial use is not permitted. See [LICENSE](LICENSE).

## Developer

![Developer: Ravi Shyam Singh](https://img.shields.io/badge/Developer-Ravi%20Shyam%20Singh-355C7D?style=for-the-badge)

LinkedIn: [Ravi Shyam Singh](https://www.linkedin.com/in/ravi-shyam-singh-790273367/)
