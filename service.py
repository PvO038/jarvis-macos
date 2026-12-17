#!/usr/bin/env python3
"""Jarvis backend service.

The service keeps one persistent DSH session alive. It accepts JSON-line
commands on stdin and emits JSON-line events on stdout. Voice input, typed
input, microphone control and approvals are handled by this single process so
the native macOS front-end does not need to parse backend logs.

Commands:
  {"command":"start_listening"}
  {"command":"stop_listening"}
  {"command":"listen_once"}
  {"command":"ask","text":"...","speak":false}
  {"command":"status"}
  {"command":"quit"}

Events:
  {"event":"ready"}
  {"event":"state","state":"listening|follow_up|recording|thinking|acting|speaking|idle|waiting_permission|error"}
  {"event":"transcript","text":"..."}
  {"event":"activity","name":"...","arguments":"..."}
  {"event":"response","text":"..."}
  {"event":"error","message":"..."}
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel
from openwakeword.model import Model
from openwakeword.vad import VAD as SileroVAD

from fastpath import try_fast_path
from deepseek_harness import (
    DeepSeekHarness,
    UserQuestionAnswer,
    UserQuestionAnswerItem,
    UserQuestionRequest,
)

HOME = Path.home()
WORKSPACE = Path(
    os.environ.get(
        "JARVIS_WORKSPACE",
        str(HOME / "Library/Application Support/Jarvis/Workspace"),
    )
).expanduser()
WORKSPACE.mkdir(parents=True, exist_ok=True)

DSH_BIN = os.environ.get(
    "JARVIS_DSH_BIN",
    "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",
)
DSH_HOME = Path(os.environ.get("JARVIS_DSH_HOME", str(HOME / ".dsh"))).expanduser()
WHISPER_MODELS = Path(
    os.environ.get(
        "JARVIS_WHISPER_MODELS",
        str(HOME / ".dsh/speech-to-text/whisper/models"),
    )
).expanduser()
PATCH = Path(__file__).resolve().with_name("jarvis-tools.patch.yml")
WAKE_WORD = "hey_jarvis_v0.1"
CHUNK_SAMPLES = 1280
SAMPLE_RATE = 16000
WAKE_THRESHOLD = 0.5
SPEECH_START_TIMEOUT = 4.0
SILENCE_END = 1.2
MAX_COMMAND_SECONDS = 20.0
FOLLOW_UP_WINDOW = 6.0
VAD_SPEECH_THRESHOLD = 0.5
VAD_SILENCE_THRESHOLD = 0.35
VAD_SPEECH_BLOCKS = 2
VAD_SILENCE_END = 0.9
WHISPER_PROMPT = (
    "Spraakopdrachten voor een Nederlandse Mac-assistent. "
    "Veelvoorkomende woorden: lampen, verlichting, woonkamer, keuken, "
    "Home Assistant, Safari, rekenmachine, computer use, applicatie, scherm, aan, uit."
)
WHISPER_ANSWER_PROMPT = "Korte antwoorden op een toestemmingsvraag: ja of nee."
SILENT_RESPONSE = "[[SILENT]]"


def rms(block: np.ndarray) -> float:
    values = block.astype(np.float64)
    return float(np.sqrt(np.mean(values * values)))


def plain_text(text: str) -> str:
    import re

    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"[*_#]+", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def visible_response(text: str) -> str:
    """Return the speakable answer, or "" for the model's silent sentinel."""
    if not isinstance(text, str):
        return ""
    stripped = plain_text(text).strip().strip("\"'").strip(" .!?").upper().strip("[]")
    if stripped == "SILENT":
        return ""
    return text.strip()


def pcm_to_float(samples: np.ndarray) -> np.ndarray:
    return samples.astype(np.float32) / 32768.0


class JarvisService:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.stdout_lock = threading.Lock()
        self.speech_lock = threading.Lock()
        self.commands: queue.Queue[dict] = queue.Queue()
        self.audio: queue.Queue[np.ndarray] = queue.Queue()
        self.quitting = False
        self.listening_wanted = False
        self.stream = None
        self.state = "idle"

        self._install_workspace_instructions()
        self.wake_model = Model(wakeword_models=[WAKE_WORD], inference_framework="onnx")
        self.vad = SileroVAD()
        whisper_root = str(WHISPER_MODELS)
        try:
            self.whisper = WhisperModel(
                args.whisper_model,
                device="mps",
                compute_type="float16",
                download_root=whisper_root,
            )
            self.log("Whisper op MPS (float16).")
        except Exception as exc:
            self.whisper = WhisperModel(
                args.whisper_model,
                device="cpu",
                compute_type="int8",
                download_root=whisper_root,
            )
            self.log(f"Whisper MPS niet beschikbaar ({exc}); CPU int8 gebruikt.")

        self.harness = DeepSeekHarness(
            dsh_bin=DSH_BIN,
            profile="jarvis",
            patches=(str(PATCH),),
            dsh_home=str(DSH_HOME),
            cwd=str(WORKSPACE),
            provider="deepseek-account",
            model="deepseek-flash",
            reasoning_effort="high",
            env={"DSH_PERMISSION_MODE": args.permission_mode},
            initialize_timeout_seconds=60.0,
            request_timeout_seconds=args.request_timeout,
            on_user_question=self._on_user_question,
        )
        self.harness.start()
        try:
            self.session = self.harness.resume_session(args.session_id)
            self.log(f"DSH-sessie {args.session_id} hervat.")
        except Exception:
            self.session = self.harness.start_session(args.session_id)
            self.log(f"DSH-sessie {args.session_id} nieuw.")

        self.wake_history: deque[float] = deque(maxlen=100)
        self.wake_consecutive = 0
        self.recording_audio: list[np.ndarray] = []
        self.recording = False
        self.recording_speech_started = False
        self.recording_silence = 0
        self.recording_started = 0.0
        self.recording_floor = 0.0
        self.recording_speech_blocks = 0
        self.one_shot_active = False
        self.one_shot_previous_listening = False
        self.follow_up_active = False
        self.follow_up_deadline = 0.0
        self.follow_up_blocks: deque[np.ndarray] = deque(maxlen=6)
        self.follow_up_above = 0
        self.fast_history: deque[tuple[str, str]] = deque(maxlen=6)
        self.question_lock = threading.Lock()
        self.pending_question: dict | None = None
        self.ambient_floor = 0.0

        threading.Thread(target=self._stdin_reader, name="jarvis-stdin", daemon=True).start()
        self.emit({"event": "ready"})
        self.log("Jarvis-service gestart.")

    def _install_workspace_instructions(self) -> None:
        template = Path(__file__).resolve().with_name("AGENTS.md")
        target = WORKSPACE / "AGENTS.md"
        if template.exists() and not target.exists():
            target.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")

    def log(self, message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    def emit(self, event: dict) -> None:
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self.stdout_lock:
            print(line, file=sys.stdout, flush=True)

    def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.emit({"event": "state", "state": state})

    def _stdin_reader(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except Exception as exc:
                self.emit({"event": "error", "message": f"Ongeldige opdracht: {exc}"})
                continue
            if isinstance(command, dict):
                if command.get("command") == "answer_question":
                    self._accept_question_answer(command)
                else:
                    self.commands.put(command)
        self.commands.put({"command": "quit"})

    def _accept_question_answer(self, command: dict) -> None:
        decision = command.get("decision")
        question_id = command.get("question_id")
        if decision not in ("approve", "reject"):
            return
        with self.question_lock:
            pending = self.pending_question
            if not pending or pending.get("id") != question_id:
                return
            pending["ui_decision"] = decision
            pending["ui_event"].set()

    def _audio_callback(self, indata, frames, time_info, status) -> None:
        if status:
            self.log(f"audio status: {status}")
        self.audio.put(indata[:, 0].copy())

    def _open_mic(self) -> bool:
        if self.stream is not None:
            return True
        try:
            import sounddevice as sd

            self.wake_model.reset()
            self.wake_history.clear()
            self.wake_consecutive = 0
            self.recording = False
            self.recording_audio = []
            self._flush_audio()
            self.stream = sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=CHUNK_SAMPLES,
                callback=self._audio_callback,
            )
            self.stream.start()
            return True
        except Exception as exc:
            self.stream = None
            self.listening_wanted = False
            self.emit({"event": "error", "message": f"Microfoon niet beschikbaar: {exc}"})
            self.set_state("error")
            return False

    def _close_mic(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self.recording = False
        self.recording_audio = []
        self._flush_audio()

    def _flush_audio(self) -> None:
        while True:
            try:
                self.audio.get_nowait()
            except queue.Empty:
                break

    def _start_listening(self) -> None:
        self._clear_follow_up()
        if not self.listening_wanted:
            self.listening_wanted = True
        if self._open_mic():
            self.set_state("listening")

    def _stop_listening(self) -> None:
        self._clear_follow_up()
        self.listening_wanted = False
        self._close_mic()
        self.set_state("idle")

    def _clear_follow_up(self) -> None:
        self.follow_up_active = False
        self.follow_up_deadline = 0.0
        self.follow_up_above = 0
        self.follow_up_blocks.clear()

    def _start_listen_once(self) -> None:
        """Record one command now, without waiting for the wake word."""
        self._clear_follow_up()
        if self.one_shot_active or self.recording:
            return
        previous = self.listening_wanted
        self.one_shot_active = True
        self.one_shot_previous_listening = previous
        self.listening_wanted = True
        if not self._open_mic():
            self.one_shot_active = False
            self.one_shot_previous_listening = previous
            self.listening_wanted = previous
            if previous:
                self._open_mic()
            return
        self.wake_model.reset()
        self._flush_audio()
        self._begin_recording()

    def _handle_command(self, command: dict) -> None:
        name = command.get("command")
        if name == "start_listening":
            self._start_listening()
        elif name == "stop_listening":
            self._stop_listening()
        elif name == "listen_once":
            self._start_listen_once()
        elif name == "ask":
            text = command.get("text")
            if not isinstance(text, str) or not text.strip():
                self.emit({"event": "error", "message": "Lege tekstinvoer."})
                return
            self._run_text_turn(text.strip(), bool(command.get("speak", False)))
        elif name == "status":
            self.emit(
                {
                    "event": "status",
                    "state": self.state,
                    "listening": self.listening_wanted,
                }
            )
        elif name == "quit":
            self.quitting = True
        else:
            self.emit({"event": "error", "message": f"Onbekende opdracht: {name}"})

    @staticmethod
    def _friendly_tool(name: str) -> str:
        if name.startswith("mcp__ha__"):
            tail = name.split("__")[-1]
            labels = {
                "GetLiveContext": "actuele status ophalen",
                "render_template": "status controleren",
                "call_action": "actie uitvoeren",
                "search_actions": "acties zoeken",
                "get_history": "geschiedenis ophalen",
                "get_config": "configuratie bekijken",
                "get_preferences": "voorkeuren bekijken",
            }
            return "Home Assistant: " + labels.get(tail, tail.replace("_", " "))
        if name.startswith("mcp__safari__"):
            tail = name.split("__")[-1]
            labels = {
                "browser_navigate": "pagina openen",
                "browser_get_page_content": "pagina lezen",
                "browser_screenshot": "scherm vastleggen",
                "browser_click": "klikken",
                "browser_type": "typen",
                "browser_evaluate_javascript": "pagina aansturen",
            }
            return "Safari: " + labels.get(tail, tail.replace("_", " "))
        if name.startswith("mcp__"):
            parts = name.split("__")
            tail = parts[-1].replace("_", " ")
            server = parts[1].title() if len(parts) > 2 else "Tool"
            return f"{server}: {tail}"
        labels = {
            "bash": "Mac: opdracht uitvoeren",
            "read": "Bestand lezen",
            "write": "Bestand opslaan",
            "edit": "Bestand aanpassen",
            "grep": "Bestanden doorzoeken",
            "glob": "Bestanden zoeken",
            "web_search": "Web: zoeken",
            "web_fetch": "Web: pagina ophalen",
            "todo_write": "Plan bijwerken",
            "subagent": "Deeltaak uitvoeren",
            "skill": "Instructie laden",
        }
        if name in labels:
            return labels[name]
        if name.startswith("computer") or name.startswith("cua"):
            return "Mac: app bedienen"
        return name.replace("_", " ").strip().capitalize() or "Bezig"

    def _on_dsh_notification(self, notification) -> None:
        try:
            if getattr(notification, "method", "") != "session.event":
                return
            payload = getattr(notification, "payload", {}) or {}
            if not isinstance(payload, dict):
                return
            if payload.get("sessionId") != self.session.id:
                return
            event = payload.get("event")
            if not isinstance(event, dict) or event.get("type") != "tool/call":
                return
            data = event.get("data")
            if not isinstance(data, dict):
                return
            name = data.get("name")
            if not isinstance(name, str) or not name:
                return
            self.emit({"event": "activity", "name": self._friendly_tool(name)})
            self.set_state("acting")
        except Exception as exc:
            self.log(f"live voortgang verwerken mislukt: {exc}")

    def _ask_dsh(self, text: str) -> str:
        prompt = text
        if self.fast_history:
            context = "\n".join(
                f"- Gebruiker: {user!r}; Jarvis: {answer!r}"
                for user, answer in self.fast_history
            )
            prompt = (
                "Eerder afgehandelde snelle opdrachten (alleen als context; "
                "voer deze opdrachten niet opnieuw uit):\n"
                f"{context}\n\nNieuwe opdracht: {text}"
            )
        result = self.session.run(prompt, on_notification=self._on_dsh_notification)
        self.fast_history.clear()
        return result.final_response

    def _fast_result(self, text: str):
        try:
            return try_fast_path(text)
        except Exception as exc:
            self.log(f"snelle route mislukt: {exc}")
            return None

    def _remember_fast(self, user_text: str, answer: str) -> None:
        self.fast_history.append((user_text, answer))

    def _run_fast_result(self, user_text: str, result, speak: bool, follow_up: bool) -> None:
        self.emit({"event": "activity", "name": result.activity})
        self.set_state("acting")
        self._remember_fast(user_text, result.text)
        self.emit({"event": "activity", "name": "Klaar"})
        self.emit({"event": "response", "text": result.text})
        if speak and getattr(result, "should_speak", True):
            self.set_state("speaking")
            self._speak(result.text)
        self._resume_or_idle(follow_up=follow_up)

    def _speak(self, text: str, cancel_event: threading.Event | None = None) -> None:
        if self.args.no_speak:
            return
        plain = plain_text(text)
        if not plain or (cancel_event is not None and cancel_event.is_set()):
            return
        with self.speech_lock:
            if cancel_event is not None and cancel_event.is_set():
                return
            process = subprocess.Popen(["say", "-v", self.args.voice, plain])
            try:
                while process.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        process.terminate()
                        break
                    time.sleep(0.05)
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    process.kill()

    def _resume_or_idle(self, follow_up: bool = False) -> None:
        if self.one_shot_active:
            self.one_shot_active = False
            self.listening_wanted = self.one_shot_previous_listening
        if self.listening_wanted:
            if self._open_mic():
                if follow_up:
                    self._enter_follow_up()
                else:
                    self._clear_follow_up()
                    self.set_state("listening")
        else:
            self._clear_follow_up()
            if self.stream is not None:
                self._close_mic()
            self.set_state("idle")

    def _enter_follow_up(self) -> None:
        self._clear_follow_up()
        self.follow_up_active = True
        self.follow_up_deadline = time.monotonic() + FOLLOW_UP_WINDOW
        self.recording = False
        self.vad.reset_states()
        self.wake_model.reset()
        self.set_state("follow_up")

    def _leave_follow_up(self) -> None:
        if not self.follow_up_active:
            return
        self._clear_follow_up()
        self.wake_model.reset()
        self.set_state("listening")

    def _begin_recording(self, pre_roll: list[np.ndarray] | None = None, speech_started: bool = False) -> None:
        self.recording = True
        self.recording_audio = list(pre_roll or [])
        self.recording_speech_started = speech_started
        self.recording_speech_blocks = 0
        self.recording_silence = 0
        self.recording_started = time.monotonic()
        self.recording_floor = self.ambient_floor
        self.vad.reset_states()
        self.set_state("recording")

    def _vad_score(self, block: np.ndarray) -> float:
        try:
            return float(self.vad.predict(block, frame_size=640))
        except Exception:
            return 1.0 if rms(block) >= 150.0 else 0.0

    def _handle_follow_up_audio(self, block: np.ndarray) -> None:
        if time.monotonic() >= self.follow_up_deadline:
            self._leave_follow_up()
            return
        self.follow_up_blocks.append(block)
        if self._vad_score(block) >= VAD_SPEECH_THRESHOLD:
            self.follow_up_above += 1
            if self.follow_up_above >= VAD_SPEECH_BLOCKS:
                pre_roll = list(self.follow_up_blocks)
                self._clear_follow_up()
                self._begin_recording(pre_roll=pre_roll, speech_started=True)
        else:
            self.follow_up_above = 0

    def _run_text_turn(self, text: str, speak: bool) -> None:
        self._close_mic()
        self.emit({"event": "transcript", "text": text})
        self.set_state("thinking")
        fast = self._fast_result(text)
        if fast is not None:
            self._run_fast_result(text, fast, speak=speak, follow_up=False)
            return
        try:
            response = visible_response(self._ask_dsh(text))
            self.emit({"event": "activity", "name": "Klaar"})
            self.emit({"event": "response", "text": response})
            if speak and response:
                self.set_state("speaking")
                self._speak(response)
        except Exception as exc:
            self.emit({"event": "error", "message": str(exc)})
        self._resume_or_idle()

    def _run_voice_turn(self, audio: np.ndarray) -> None:
        self._close_mic()
        self.set_state("thinking")
        try:
            segments, _info = self.whisper.transcribe(
                pcm_to_float(audio),
                language="nl",
                beam_size=5,
                vad_filter=True,
                condition_on_previous_text=False,
                initial_prompt=WHISPER_PROMPT,
            )
            heard = "".join(segment.text for segment in segments).strip()
            self.emit({"event": "transcript", "text": heard})
            if not heard:
                self.emit({"event": "error", "message": "Ik heb niets verstaan."})
                self._speak("Ik heb niets verstaan. Probeer het nog eens.")
                self._resume_or_idle()
                return
            fast = self._fast_result(heard)
            if fast is not None:
                self._run_fast_result(heard, fast, speak=True, follow_up=True)
                return
            response = visible_response(self._ask_dsh(heard))
            self.emit({"event": "activity", "name": "Klaar"})
            self.emit({"event": "response", "text": response})
            if response:
                self.set_state("speaking")
                self._speak(response)
        except Exception as exc:
            self.emit({"event": "error", "message": str(exc)})
            self._resume_or_idle()
            return
        self._resume_or_idle(follow_up=True)

    def _handle_recording_audio(self, block: np.ndarray) -> None:
        self.recording_audio.append(block)
        score = self._vad_score(block)
        if not self.recording_speech_started:
            if score >= VAD_SPEECH_THRESHOLD:
                self.recording_speech_blocks += 1
                if self.recording_speech_blocks >= VAD_SPEECH_BLOCKS:
                    self.recording_speech_started = True
                    self.recording_silence = 0
            else:
                self.recording_speech_blocks = 0
            if not self.recording_speech_started and time.monotonic() - self.recording_started >= SPEECH_START_TIMEOUT:
                self.recording = False
                self.recording_audio = []
                self.vad.reset_states()
                self._resume_or_idle()
            return

        if score >= VAD_SILENCE_THRESHOLD:
            self.recording_silence = 0
        else:
            self.recording_silence += 1
        silence_seconds = self.recording_silence * (CHUNK_SAMPLES / SAMPLE_RATE)
        duration = time.monotonic() - self.recording_started
        if silence_seconds >= VAD_SILENCE_END or duration >= MAX_COMMAND_SECONDS:
            audio = np.concatenate(self.recording_audio)
            self.recording = False
            self.recording_audio = []
            self.vad.reset_states()
            self._run_voice_turn(audio)

    def _handle_audio(self, block: np.ndarray) -> None:
        if not self.listening_wanted:
            return
        if self.recording:
            self._handle_recording_audio(block)
            return
        if self.follow_up_active:
            self._handle_follow_up_audio(block)
            return
        score = float(self.wake_model.predict(block).get(WAKE_WORD, 0.0))
        self.wake_history.append(rms(block))
        self.wake_consecutive = self.wake_consecutive + 1 if score >= self.args.wake_threshold else 0
        if self.wake_consecutive >= 2:
            self.wake_consecutive = 0
            self.wake_model.reset()
            self._begin_recording()
        return

    @staticmethod
    def _is_yes(text: str) -> bool:
        import re

        normalized = text.lower()
        if re.search(r"\b(nee|niet|no|nooit|weiger)\b", normalized):
            return False
        return bool(re.search(r"\b(ja|já|yes|akkoord)\b", normalized))

    def _listen_for_answer(self, stop_event: threading.Event | None = None) -> str:
        if stop_event is not None and stop_event.is_set():
            return ""
        try:
            import sounddevice as sd
        except Exception:
            return ""
        try:
            with sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=CHUNK_SAMPLES,
            ) as stream:
                threshold = 200.0
                blocks: list[np.ndarray] = []
                speech_started = False
                silence = 0
                started = time.monotonic()
                while True:
                    if stop_event is not None and stop_event.is_set():
                        return ""
                    block = stream.read(CHUNK_SAMPLES)[0][:, 0].copy()
                    level = rms(block)
                    if not speech_started:
                        if level >= threshold:
                            speech_started = True
                            blocks.append(block)
                        elif time.monotonic() - started >= 8.0:
                            break
                    else:
                        blocks.append(block)
                        silence = silence + 1 if level < threshold else 0
                        if silence * (CHUNK_SAMPLES / SAMPLE_RATE) >= SILENCE_END:
                            break
                if not speech_started or (stop_event is not None and stop_event.is_set()):
                    return ""
                segments, _info = self.whisper.transcribe(
                    pcm_to_float(np.concatenate(blocks)),
                    language="nl",
                    beam_size=5,
                    vad_filter=True,
                    condition_on_previous_text=False,
                    initial_prompt=WHISPER_ANSWER_PROMPT,
                )
                return "".join(segment.text for segment in segments).strip()
        except Exception as exc:
            self.log(f"antwoord opnemen mislukt: {exc}")
            return ""

    def _ask_approval(self, question: dict, approve: str, reject: str, cancelled: threading.Event) -> str | None:
        qid = str(question.get("id"))
        text = str(question.get("question") or "")
        ui_event = threading.Event()
        voice_event = threading.Event()
        stop_voice = threading.Event()
        pending = {
            "id": qid,
            "ui_event": ui_event,
            "ui_decision": None,
            "voice_answer": None,
        }
        with self.question_lock:
            self.pending_question = pending
        self.set_state("waiting_permission")
        self.emit({"event": "question", "id": qid, "text": text})
        prompt = f"De assistent vraagt toestemming. {text} Zeg ja of nee."
        if not self.args.no_speak:
            def voice_worker() -> None:
                try:
                    self._speak(prompt, cancel_event=stop_voice)
                    if stop_voice.is_set() or cancelled.is_set():
                        return
                    answer = self._listen_for_answer(stop_event=stop_voice)
                except Exception as exc:
                    self.log(f"toestemmingsvraag afspelen mislukt: {exc}")
                    return
                if not stop_voice.is_set() and not cancelled.is_set():
                    pending["voice_answer"] = answer
                    voice_event.set()

            threading.Thread(target=voice_worker, name="jarvis-approval", daemon=True).start()
        deadline = time.monotonic() + 60.0
        try:
            while time.monotonic() < deadline:
                if cancelled.is_set() or ui_event.is_set() or voice_event.is_set():
                    break
                ui_event.wait(0.05)
        finally:
            stop_voice.set()
        selected: str | None = reject
        if cancelled.is_set():
            selected = None
        elif ui_event.is_set() and pending.get("ui_decision") in ("approve", "reject"):
            selected = approve if pending["ui_decision"] == "approve" else reject
        elif voice_event.is_set():
            selected = approve if self._is_yes(str(pending.get("voice_answer") or "")) else reject
        with self.question_lock:
            self.pending_question = None
        self.emit({"event": "question_closed", "id": qid})
        return selected

    def _on_user_question(self, request: UserQuestionRequest, cancelled: threading.Event):
        answers: list[UserQuestionAnswerItem] = []
        for question in request.questions:
            if cancelled.is_set():
                return {"cancelled": True}
            intent = question.get("intent") or {}
            if intent.get("kind") != "approval":
                self.emit({"event": "error", "message": "Niet-ondersteunde toestemmingsvraag."})
                return {"cancelled": True}
            approve = intent.get("approve")
            reject = intent.get("reject")
            if not isinstance(approve, str) or not isinstance(reject, str):
                return {"cancelled": True}
            selected = self._ask_approval(question, approve, reject, cancelled)
            if selected is None or cancelled.is_set():
                return {"cancelled": True}
            answers.append(UserQuestionAnswerItem(id=str(question["id"]), selected=[selected]))
            self.set_state("thinking")
        return UserQuestionAnswer(answers=answers)

    def run(self) -> None:
        try:
            while not self.quitting:
                while not self.quitting:
                    try:
                        command = self.commands.get_nowait()
                    except queue.Empty:
                        break
                    self._handle_command(command)
                if self.quitting:
                    break
                if self.listening_wanted and self.stream is not None:
                    try:
                        block = self.audio.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    self._handle_audio(block)
                elif self.listening_wanted:
                    if not self._open_mic():
                        time.sleep(0.2)
                else:
                    try:
                        command = self.commands.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    self._handle_command(command)
        finally:
            self.close()

    def close(self) -> None:
        self._close_mic()
        try:
            self.harness.close()
        except Exception:
            pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-id", default="jarvis-desktop")
    parser.add_argument("--whisper-model", default="small")
    parser.add_argument("--voice", default="Xander")
    parser.add_argument("--wake-threshold", type=float, default=WAKE_THRESHOLD)
    parser.add_argument("--permission-mode", default="workspace-write")
    parser.add_argument("--request-timeout", type=float, default=300.0)
    parser.add_argument("--no-speak", action="store_true")
    args = parser.parse_args()

    service = JarvisService(args)
    service.run()


if __name__ == "__main__":
    main()
