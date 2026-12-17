# Jarvis for macOS

A native, menu-bar voice assistant for macOS that keeps wake-word detection,
speech recognition and speech synthesis local to the Mac. It uses DeepSeek
Harness (DSH) for the agent runtime and connects that agent to Home Assistant,
Safari and macOS apps through tool integrations.

The interface and spoken responses are in Dutch by default. The code and this
documentation are in English.

## Features

- **Menu-bar app** with a compact HUD for transcript, answer, live activity,
  status, stop/start, text input and permission buttons.
- **Global shortcut** (Control+Space) to start listening immediately, plus the
  local wake word **“Hey Jarvis”** (`hey_jarvis_v0.1` via openWakeWord).
- **Local speech recognition** with faster-whisper (`small`, Dutch). Apple MPS
  is used when available, with a CPU `int8` fallback.
- **Voice activity detection** for recording start/end and a six-second
  follow-up window for conversational follow-up questions.
- **Local speech output** with the macOS `say` command (default voice:
  `Xander`).
- **Typed input** as an alternative to voice, with onboarding for microphone
  permission and a text-only mode.
- **Persistent DSH session** with live tool-activity events, spoken/clickable
  approval prompts, and automatic backend restart after an unexpected exit.
- **Fast path** for simple Home Assistant conversation commands, arithmetic and
  opening a small set of known macOS apps. Complex or risky requests stay with
  DSH.
- **Optional login item** via `SMAppService`.

## Architecture

```text
Jarvis.app (SwiftUI / AppKit)
  menu bar, HUD, shortcut, onboarding, text input, approval buttons
                 │
        JSON lines on stdin/stdout
                 │
jarvis/service.py (Python)
  wake word, VAD, Whisper, TTS, approvals, fast path, DSH SDK
                 │
        persistent DSH session
                 │
     Home Assistant MCP · Safari MCP · Computer Use
```

The Swift process starts and supervises the Python service. The Python service
keeps one DSH session alive, processes turns sequentially, emits JSON events and
closes the microphone while the agent is working. `daemon.py` is the earlier
standalone terminal vocal loop; the native app uses `service.py`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the command/event protocol
and the internal state flow.

## Requirements

- macOS 14 or newer, with the Swift compiler / Command Line Tools.
- Python 3.12 with the packages in [requirements.txt](requirements.txt).
  PortAudio is needed by `sounddevice` (for example `brew install portaudio`).
- A DeepSeek Harness installation with the Python SDK and a DSH profile named
  `jarvis`. The defaults in `service.py` use provider `deepseek-account`, model
  `deepseek-flash` and reasoning effort `high`; adjust these for your setup.
- Home Assistant with the MCP endpoint enabled, if you want the Home Assistant
  tools and fast path. The HA MCP URL, token store and fast-path URL are
  configured separately (see below).
- Safari and Computer Use tools are provided by DSH; macOS Accessibility and
  Screen Recording permissions are required for those optional features.

The default DSH executable path is
`/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`.
Set `JARVIS_DSH_BIN` if it is installed elsewhere.

## Installation

1. Create a Python environment. The app looks for this default path when it is
   launched from Finder:

   ```sh
   python3.12 -m venv "$HOME/.dsh/speech-to-text/whisper/venv2"
   "$HOME/.dsh/speech-to-text/whisper/venv2/bin/pip" install -r requirements.txt
   ```

   If your environment is elsewhere, set `JARVIS_PYTHON` to its Python
   executable and set `JARVIS_SERVICE_PATH` when running the app unbundled.

2. Create a DSH profile called `jarvis` (for example from the SDK template)
   and verify that `dsh` can open a session with it. The service passes
   `jarvis-tools.patch.yml` to the SDK at launch.

3. Edit `jarvis-tools.patch.yml` and set the Home Assistant MCP URL in its
   `mcp-home-assistant` block. The default is a local placeholder:

   ```yaml
   url: http://homeassistant.local:8123/api/mcp
   ```

   The patch reads the Home Assistant token from the macOS Keychain. Store a
   long-lived access token under the service name `jarvis.home-assistant`:

   ```sh
   security add-generic-password -s jarvis.home-assistant -a "$USER" -w
   ```

   The fast path reads the same token. It calls the conversation API at
   `http://homeassistant.local:8123/api/conversation/process` by default.
   Override it with `JARVIS_HA_URL` and, if needed, the Keychain service name
   with `JARVIS_HA_TOKEN_SERVICE`.

4. Build and launch the app:

   ```sh
   bash macos/build.sh
   open macos/build/Jarvis.app
   ```

   On first launch the onboarding window asks for microphone access. For the
   Computer Use tools, grant Accessibility and Screen Recording to the DSH
   computer-use helper. Computer-use app approvals are requested by DSH and can
   be answered in the HUD or by voice.

For a stable microphone permission across rebuilds, sign the bundle with a
stable local code-signing certificate instead of an ad-hoc signature:

```sh
JARVIS_CODESIGN_IDENTITY="My Jarvis Signing Certificate" bash macos/build.sh
```

### Environment variables

| Variable | Used by | Purpose |
|---|---|---|
| `JARVIS_PYTHON` | Swift | Python executable used to start the backend |
| `JARVIS_SERVICE_PATH` | Swift | Backend path when running the app unbundled |
| `JARVIS_WORKSPACE` | Swift, Python | Agent workspace directory |
| `JARVIS_DSH_BIN` | Python | Path to the DSH CLI |
| `JARVIS_DSH_HOME` | Python | DSH home directory (default `~/.dsh`) |
| `JARVIS_WHISPER_MODELS` | Python | Whisper model cache directory |
| `JARVIS_HA_URL` | Python fast path | Home Assistant conversation endpoint |
| `JARVIS_HA_TOKEN_SERVICE` | Python and DSH patch | Keychain service for the HA token |
| `JARVIS_CODESIGN_IDENTITY` | `macos/build.sh` | Code-signing identity at build time |

Apps launched from Finder do not inherit a shell's environment. The defaults
are chosen to work with the DSH layout; for other paths or URLs, launch the
app from a shell or set the environment for its launch context.

## Using Jarvis

- Say **“Hey Jarvis”**, or press **Control+Space**, then speak.
- Or type an instruction in the HUD and press Return.
- After a spoken answer, the service listens for up to six seconds for a
  follow-up without another wake word.
- Stop/start and text-only mode are available in the menu-bar menu.
- When DSH asks for approval, the HUD shows **Toestaan** / **Weiger** buttons.
  Voice answers such as “ja” or “nee” also work.
- The **Stop** button in the HUD stops the backend. DSH's SDK does not expose
  per-turn cancellation, so stopping a running turn requires the runtime to be
  restarted; the app automatically restarts the backend in normal operation.

Useful development flags: `--text-only`, `--start`, `--show-hud`,
`--show-onboarding`, `--skip-onboarding`, and `--dev-ask <text>`.

## Privacy and security

- Audio capture, wake-word detection, VAD and Whisper transcription happen on
  the Mac. Audio is not uploaded by this project.
- When a turn is sent to DSH, its transcript and tool context go to the model
  provider configured in DSH. Simple fast-path commands are sent directly to
  Home Assistant instead.
- Home Assistant tokens are read from the macOS Keychain at runtime; no token
  belongs in this repository.
- The HUD shows permission requests and does not approve them automatically.
  High-impact actions should be confirmed explicitly.
- No Home Assistant configuration, user data, logs, model files or build
  artefacts are part of this repository.

## Limitations

- The app is Dutch-first and some UI strings and prompts are in Dutch.
- The fast path recognizes only short, single-intent commands and deliberately
  falls back to DSH for complex or risky actions.
- The follow-up window can pick up nearby conversation in a noisy room.
- Automatic startup and the menu-bar login item rely on settings already
  granted to the app; the microphone still requires its normal macOS permission.
- DSH and its tools remain separate dependencies. Without them, only the Swift
  app and the local speech tooling are present.

## Project layout

```text
service.py                  persistent Python backend and JSON-line protocol
fastpath.py                 local fast actions and HA conversation fast path
daemon.py                   legacy standalone voice loop
wakeword.py                 offline wake-word scoring utility
jarvis-tools.patch.yml      DSH tool patch for HA, Safari and Computer Use
AGENTS.md                   voice persona / safety instructions for the agent
macos/main.swift            SwiftUI/AppKit menu-bar app, HUD and onboarding
macos/build.sh              builds and signs Jarvis.app
macos/Info.plist            bundle metadata
requirements.txt            Python dependencies
LICENSE                     MIT license
docs/ARCHITECTURE.md         internals and protocol
```

## License

MIT License. See [LICENSE](LICENSE).
