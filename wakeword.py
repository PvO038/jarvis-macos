#!/usr/bin/env python3
"""Offline wake-word detection for the Jarvis prototype.

Requires the local runtime at ~/.dsh/speech-to-text/whisper/venv2 with
`openwakeword` installed. Run from the default workspace with:

    ~/.dsh/speech-to-text/whisper/venv2/bin/python jarvis/wakeword.py audio.wav
"""

from __future__ import annotations

import argparse
import wave
from pathlib import Path

import numpy as np
from openwakeword.model import Model

WAKE_WORD = "hey_jarvis_v0.1"
CHUNK_SAMPLES = 1280  # 80 ms at 16 kHz


def load_model() -> Model:
    """Load the pre-trained Hey Jarvis ONNX model."""
    return Model(wakeword_models=[WAKE_WORD], inference_framework="onnx")


def score_wav(model: Model, path: str | Path) -> list[float]:
    """Return the per-80ms wake-word scores for one 16 kHz mono PCM16 WAV."""
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth()) != (1, 16000, 2):
            raise ValueError(f"{path}: expected 16 kHz mono PCM16 WAV")
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)

    scores: list[float] = []
    for start in range(0, len(samples), CHUNK_SAMPLES):
        chunk = samples[start : start + CHUNK_SAMPLES]
        if len(chunk) < CHUNK_SAMPLES:
            chunk = np.pad(chunk, (0, CHUNK_SAMPLES - len(chunk)))
        prediction = model.predict(chunk)
        scores.append(float(prediction.get(WAKE_WORD, 0.0)))
    return scores


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("audio", nargs="+", help="16 kHz mono PCM16 WAV file(s)")
    args = parser.parse_args()

    model = load_model()
    for path in args.audio:
        scores = score_wav(model, path)
        print(f"{path}: max={max(scores, default=0.0):.3f} chunks={len(scores)}")
        model.reset()


if __name__ == "__main__":
    main()
