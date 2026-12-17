# Architecture

## Processes

`Jarvis.app` is a menu-bar-only SwiftUI/AppKit application (`LSUIElement`). It
owns the HUD, onboarding, global hotkey and menu. It launches one Python
`service.py` process with three pipes. Commands and events are JSON objects,
one per line.

The Python process keeps a persistent DSH session, owns the microphone, and
handles speech recognition, TTS, approvals and the fast path. It is the only
component that talks to DSH.

```text
Swift app ── stdin/stdout JSON lines ── Python service ── DSH SDK
                                             │
                          SQLite/model files, audio devices, Keychain
```

## JSON-line protocol

Commands from the app:

| command | fields | effect |
|---|---|---|
| `start_listening` | — | enable wake-word listening |
| `stop_listening` | — | disable listening and close the mic |
| `listen_once` | — | record one command immediately |
| `ask` | `text`, optional `speak` | run a typed command |
| `status` | — | emit current state |
| `answer_question` | `question_id`, `decision` (`approve`/`reject`) | resolve a pending approval |
| `quit` | — | close the service |

Events from the service include:

- `ready`
- `state`: `listening`, `recording`, `thinking`, `acting`, `speaking`,
  `follow_up`, `idle`, `waiting_permission` or `error`
- `transcript`, `response`, `error`
- `activity`
- `question` and `question_closed`

`answer_question` is handled by the stdin-reading thread so it can resolve an
approval while the main turn is still blocked in a DSH run.

## Audio flow

1. `openWakeWord` scores 80-ms int16 blocks at 16 kHz. Two consecutive scores
   above the threshold start recording.
2. Silero VAD (via `openwakeword.vad`) detects speech start and the end of the
   command. A one-shot `listen_once` recording follows the same VAD path.
3. Whisper runs on the local audio. The service tries MPS `float16` first and
   falls back to CPU `int8`; its Dutch prompt is deliberately generic.
4. A successful spoken answer may open a six-second `follow_up` window in which
   further speech starts a new recording without a wake word.
5. TTS uses `say`. The speech lock prevents the spoken approval prompt and the
   final answer from overlapping.

The microphone is closed while DSH is running and while its answer is spoken,
to avoid self-triggering.

## Fast path

`fastpath.py` is intentionally narrow:

- Short, single-intent Dutch smart-home requests go to Home Assistant's
  conversation API and return the HA speech response. Multi-intent wording and
  locks, doors and alarms do not use this path.
- Simple arithmetic expressions are evaluated with a restricted AST evaluator.
- A small mapping of common macOS apps can be opened by bundle identifier.
- Everything else returns `None` and is handled by DSH.

## Permissions and approvals

DSH's `on_user_question` callback can block a run while the user decides.
For approval questions the service emits a `question` event, shows the HUD
through the Swift app, and waits for either a HUD button or a voice yes/no
answer. A voice worker runs concurrently so a mistimed voice prompt does not
stop the button flow. Cancellation sets an event that interrupts both TTS and
listening.

## Recovery and lifecycle

The Swift controller tracks whether the backend was stopped manually. An
unexpected exit triggers up to three automatic restarts, each after two
seconds. `Stop` sends `quit` and kills a lingering process after five seconds.
Onboarding, microphone authorization and the login-item toggle are all
coordinated in the Swift layer.

## Build

`macos/build.sh` compiles `main.swift` with `swiftc` and copies the Python
backend, persona and tool patch into `Jarvis.app/Contents/Resources/backend/`.
Signing defaults to an ad-hoc signature; set `JARVIS_CODESIGN_IDENTITY` for a
stable identity. Build output belongs under `macos/build/` and is gitignored.
