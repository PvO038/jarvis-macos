#!/usr/bin/env python3
"""Handsfree Jarvis voice loop: wake word, Whisper, DSH session, TTS.

The daemon listens locally for a wake word, records one spoken command, sends
the transcript to a persistent DSH session, and speaks the final answer. The
microphone is closed while the assistant thinks and talks, which avoids the
assistant triggering itself.

Run with the Whisper environment:

    ~/.dsh/speech-to-text/whisper/venv2/bin/python jarvis/daemon.py
    ~/.dsh/speech-to-text/whisper/venv2/bin/python jarvis/daemon.py --audio test.wav --no-speak
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel
from openwakeword.model import Model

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
CHUNK_SAMPLES = 1280  # 80 ms at 16 kHz
SAMPLE_RATE = 16000
WAKE_THRESHOLD = 0.5
SPEECH_START_TIMEOUT = 4.0
SILENCE_END = 1.2
MAX_COMMAND_SECONDS = 20.0
WHISPER_PROMPT = (
    "Spraakopdrachten voor een Nederlandse Mac-assistent. "
    "Veelvoorkomende woorden: lampen, verlichting, woonkamer, keuken, "
    "Home Assistant, Safari, rekenmachine, computer use, applicatie, scherm, aan, uit."
)


def rms(block: np.ndarray) -> float:
    values = block.astype(np.float64)
    return float(np.sqrt(np.mean(values * values)))


def plain_text(text: str) -> str:
    """Make assistant output suitable for spoken delivery."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"[*_#]+", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def pcm_to_float(samples: np.ndarray) -> np.ndarray:
    return samples.astype(np.float32) / 32768.0


class FileSource:
    def __init__(self, path: Path) -> None:
        with wave.open(str(path), "rb") as wav:
            if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth()) != (1, SAMPLE_RATE, 2):
                raise ValueError(f"{path}: expected 16 kHz mono PCM16 WAV")
            self.samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
        self._offset = 0

    def read_block(self) -> np.ndarray | None:
        if self._offset >= len(self.samples):
            return None
        block = self.samples[self._offset : self._offset + CHUNK_SAMPLES]
        self._offset += CHUNK_SAMPLES
        if len(block) < CHUNK_SAMPLES:
            block = np.pad(block, (0, CHUNK_SAMPLES - len(block)))
        return block


class Jarvis:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.wake_model = Model(
            wakeword_models=[WAKE_WORD],
            inference_framework="onnx",
        )
        self.whisper = WhisperModel(
            args.whisper_model,
            device="cpu",
            compute_type="int8",
            download_root=str(WHISPER_MODELS),
        )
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
            print(f"DSH-sessie {args.session_id} hervat.", file=sys.stderr, flush=True)
        except Exception:
            self.session = self.harness.start_session(args.session_id)
            print(f"DSH-sessie {args.session_id} nieuw.", file=sys.stderr, flush=True)
        print("Jarvis is gestart. Wachttijd op wake word.", file=sys.stderr, flush=True)

    def close(self) -> None:
        self.harness.close()

    def wait_for_wake(self, source: FileSource | object) -> float | None:
        self.wake_model.reset()
        history: deque[float] = deque(maxlen=100)
        consecutive = 0
        while True:
            block = source.read_block()
            if block is None:
                return None
            score = float(self.wake_model.predict(block).get(WAKE_WORD, 0.0))
            history.append(rms(block))
            if score >= self.args.wake_threshold:
                consecutive += 1
            else:
                consecutive = 0
            if consecutive >= 2:
                self.wake_model.reset()
                floor = float(np.percentile(list(history) or [0.0], 20))
                return floor

    def record_command(
        self,
        source: FileSource | object,
        noise_floor: float,
        start_timeout: float = SPEECH_START_TIMEOUT,
    ) -> np.ndarray | None:
        threshold = max(150.0, noise_floor * 4.0)
        blocks: list[np.ndarray] = []
        speech_started = False
        silence = 0
        started = time.monotonic()
        while True:
            block = source.read_block()
            if block is None:
                break
            level = rms(block)
            if not speech_started:
                if level >= threshold:
                    speech_started = True
                    blocks.append(block)
                elif time.monotonic() - started >= start_timeout:
                    return None
            else:
                blocks.append(block)
                if level < threshold:
                    silence += 1
                else:
                    silence = 0
                if silence * (CHUNK_SAMPLES / SAMPLE_RATE) >= SILENCE_END:
                    break
                if (time.monotonic() - started) >= MAX_COMMAND_SECONDS:
                    break
        if not speech_started:
            return None
        return np.concatenate(blocks)

    def transcribe(self, audio: np.ndarray) -> str:
        segments, _info = self.whisper.transcribe(
            pcm_to_float(audio),
            language="nl",
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=WHISPER_PROMPT,
        )
        return "".join(segment.text for segment in segments).strip()

    def ask(self, text: str) -> str:
        result = self.session.run(text)
        for event in result.events:
            if event.get("type") == "tool/call":
                data = event.get("data", {})
                print(f"[tool] {data.get('name')} {data.get('arguments')}", file=sys.stderr, flush=True)
        return result.final_response

    def speak(self, text: str) -> None:
        if self.args.no_speak:
            return
        plain = plain_text(text)
        if plain:
            subprocess.run(["say", "-v", self.args.voice, plain], check=False)

    @staticmethod
    def _is_yes(text: str) -> bool:
        normalized = text.lower()
        if re.search(r"\b(nee|niet|no|nooit|weiger)\b", normalized):
            return False
        return bool(re.search(r"\b(ja|já|yes|akkoord)\b", normalized))

    def _listen_for_answer(self) -> str:
        try:
            import sounddevice as sd
        except Exception:
            return ""
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=CHUNK_SAMPLES,
        ) as stream:
            class MicSource:
                def read_block(self):
                    block, _overflow = stream.read(CHUNK_SAMPLES)
                    return block[:, 0].copy()

            audio = self.record_command(MicSource(), noise_floor=50.0, start_timeout=8.0)
        if audio is None:
            return ""
        return self.transcribe(audio)

    def _on_user_question(self, request: UserQuestionRequest, cancelled: threading.Event):
        """Answer permission questions by voice. Anything unclear is denied."""
        if self.args.audio is not None:
            print("Toestemmingsvraag in bestandsmodus; geweigerd.", file=sys.stderr, flush=True)
            return {"cancelled": True}

        answers: list[UserQuestionAnswerItem] = []
        for question in request.questions:
            if cancelled.is_set():
                return {"cancelled": True}
            intent = question.get("intent") or {}
            if intent.get("kind") != "approval":
                print(
                    f"Niet-ondersteunde vraag: {str(question.get('question', ''))[:200]}",
                    file=sys.stderr,
                    flush=True,
                )
                return {"cancelled": True}
            approve = intent.get("approve")
            reject = intent.get("reject")
            if not isinstance(approve, str) or not isinstance(reject, str):
                return {"cancelled": True}
            self.speak(
                f"De assistent vraagt toestemming. {question.get('question', '')} "
                "Zeg ja of nee."
            )
            try:
                print("TOESTEMMING_LUISTEREN", file=sys.stderr, flush=True)
                answer = self._listen_for_answer()
            except Exception as exc:
                print(f"Toestemmingsvraag mislukt: {exc}", file=sys.stderr, flush=True)
                return {"cancelled": True}
            if cancelled.is_set():
                return {"cancelled": True}
            selected = approve if self._is_yes(answer) else reject
            print(
                f"TOESTEMMING: {'ja' if selected == approve else 'nee'}",
                file=sys.stderr,
                flush=True,
            )
            answers.append(UserQuestionAnswerItem(id=str(question["id"]), selected=[selected]))
        return UserQuestionAnswer(answers=answers)

    def capture_command(self, source: FileSource | object, label: str) -> np.ndarray | None:
        floor = self.wait_for_wake(source)
        if floor is None:
            print(f"{label}: geen wake word gevonden", file=sys.stderr, flush=True)
            return None
        print(f"{label}: wake word gedetecteerd", file=sys.stderr, flush=True)
        audio = self.record_command(source, floor)
        if audio is None:
            print(f"{label}: geen spraakopdracht opgenomen", file=sys.stderr, flush=True)
        return audio

    def process_audio(self, audio: np.ndarray) -> None:
        heard = self.transcribe(audio)
        print(f"GEHOORD: {heard}", file=sys.stderr, flush=True)
        if not heard:
            self.speak("Ik heb niets verstaan. Probeer het nog eens.")
            return
        answer = self.ask(heard)
        print(f"ANTWOORD: {answer}", flush=True)
        self.speak(answer)

    def handle_source(self, source: FileSource | object, label: str) -> None:
        audio = self.capture_command(source, label)
        if audio is not None:
            self.process_audio(audio)

    def run_file(self, path: Path) -> None:
        self.handle_source(FileSource(path), path.name)

    def run_microphone(self) -> None:
        try:
            import sounddevice as sd
        except Exception as exc:
            print(f"Microfoon niet beschikbaar: {exc}", file=sys.stderr, flush=True)
            return
        while True:
            with sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=CHUNK_SAMPLES,
            ) as stream:
                print("MICROFOON_LUISTEREN", file=sys.stderr, flush=True)
                class MicSource:
                    def read_block(self):
                        block, _overflow = stream.read(CHUNK_SAMPLES)
                        return block[:, 0].copy()

                audio = self.capture_command(MicSource(), "microfoon")
            if audio is not None:
                self.process_audio(audio)
            if self.args.once:
                return
            time.sleep(0.2)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--audio", type=Path, help="process one 16 kHz mono PCM16 WAV instead of the microphone")
    parser.add_argument("--no-speak", action="store_true")
    parser.add_argument("--once", action="store_true", help="process one microphone interaction and exit")
    parser.add_argument("--voice", default="Xander")
    parser.add_argument("--session-id", default="jarvis-desktop")
    parser.add_argument("--whisper-model", default="small")
    parser.add_argument("--wake-threshold", type=float, default=WAKE_THRESHOLD)
    parser.add_argument("--permission-mode", default="workspace-write")
    parser.add_argument("--request-timeout", type=float, default=300.0)
    args = parser.parse_args()

    assistant = Jarvis(args)
    try:
        if args.audio is not None:
            assistant.run_file(args.audio)
        else:
            assistant.run_microphone()
    except KeyboardInterrupt:
        pass
    finally:
        assistant.close()


if __name__ == "__main__":
    main()
