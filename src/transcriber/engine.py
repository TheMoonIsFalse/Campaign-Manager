"""Turn an audio file into timed lines. Works through the file as a stream, so a
six-hour recording needs no more memory than a short one."""
from __future__ import annotations

import os
from pathlib import Path

import av
import numpy as np
import sherpa_onnx

RATE = 16000
WINDOW = 512            # samples per speech-detector step
LEAD_IN = 0.35          # seconds kept before detected speech, so first words are not clipped
LONGEST = 20            # seconds; longer speech is split


class AudioError(Exception):
    """The message is written for the end user."""


def decode(path: Path):
    """Yield (duration or None), then mono 16 kHz float blocks of about half a minute."""
    try:
        with av.open(str(path)) as c:
            if not c.streams.audio:
                raise AudioError("This file has no sound in it.")
            stream = c.streams.audio[0]
            yield c.duration / av.time_base if c.duration else None
            to_mono = av.AudioResampler(format="flt", layout="mono", rate=RATE)
            parts, have = [], 0

            def frames():
                for packet in c.demux(stream):
                    try:
                        yield from packet.decode()
                    except av.error.InvalidDataError:
                        continue        # a damaged moment must not lose the evening
                yield None              # flush
            for frame in frames():
                for out in to_mono.resample(frame):
                    block = out.to_ndarray()[0]
                    parts.append(block)
                    have += len(block)
                if have >= RATE * 30:
                    yield np.concatenate(parts)
                    parts, have = [], 0
            if parts:
                yield np.concatenate(parts)
    except av.error.FFmpegError as e:
        raise AudioError(f"This does not look like a sound file that can be read ({e.strerror}).") from e


def louder(block):
    """A phone in the middle of a table records quietly. Raise quiet stretches, never lower loud ones."""
    level = float(np.percentile(np.abs(block), 99)) if len(block) else 0
    return np.clip(block * min(15.0, max(1.0, 0.3 / max(level, 1e-4))), -1, 1).astype(np.float32)


def transcribe(path: Path, model: Path, start: float, say) -> None:
    """Call say(duration=), then say(position=, lines=[[start, end, text, word times], ...]) as work completes.
    Everything before `position` is finished, so passing it back as `start` resumes the job."""
    blocks = decode(path)
    say(duration=next(blocks))
    threads = max(1, min(8, (os.cpu_count() or 2) - 1))
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(model / "encoder.int8.onnx"), decoder=str(model / "decoder.int8.onnx"),
        joiner=str(model / "joiner.int8.onnx"), tokens=str(model / "tokens.txt"),
        num_threads=threads, model_type="nemo_transducer")
    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(model / "silero_vad.onnx")
    config.silero_vad.threshold = 0.4
    config.silero_vad.min_silence_duration = 0.4
    config.silero_vad.max_speech_duration = LONGEST
    config.sample_rate = RATE
    vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=LONGEST * 3)

    skip = int(start * RATE)        # samples already handled in an earlier run
    base = skip                     # position in the file of the detector's sample 0
    seen = 0                        # samples decoded so far
    history, history_start = np.zeros(0, np.float32), skip
    rest = np.zeros(0, np.float32)
    last_end = skip

    def finished_speech():
        nonlocal last_end
        lines = []
        while not vad.empty():
            seg = vad.front
            first = base + seg.start
            end = first + len(seg.samples)
            begin = max(first - int(LEAD_IN * RATE), last_end, history_start)
            lead = history[begin - history_start:first - history_start]
            vad_samples = np.asarray(seg.samples, dtype=np.float32)
            vad.pop()
            s = recognizer.create_stream()
            s.accept_waveform(RATE, np.concatenate([lead, vad_samples]))
            recognizer.decode_stream(s)
            text = s.result.text.strip()
            if text:
                times = [round(begin / RATE + t, 2) for w, t in zip(s.result.tokens, s.result.timestamps) if w[:1] in " \u2581"]
                lines.append([round(begin / RATE, 2), round(end / RATE, 2), text, times])
            last_end = end
        return lines

    for block in blocks:
        here, seen = seen, seen + len(block)
        if seen <= skip:
            continue
        block = louder(block[max(0, skip - here):])
        history = np.concatenate([history, block])
        data = np.concatenate([rest, block])
        whole = len(data) // WINDOW * WINDOW
        for i in range(0, whole, WINDOW):
            vad.accept_waveform(data[i:i + WINDOW])
            if not vad.empty():
                if lines := finished_speech():
                    say(position=last_end / RATE, lines=lines)
        rest = data[whole:]
        if not vad.is_speech_detected():
            say(position=max(last_end, seen - len(rest) - RATE) / RATE, lines=[])
        keep = RATE * (LONGEST * 2 + 5)
        if len(history) > keep:
            history_start += len(history) - keep
            history = history[-keep:]
    if len(rest):
        vad.accept_waveform(np.concatenate([rest, np.zeros(WINDOW - len(rest), np.float32)]))
    vad.flush()
    say(position=seen / RATE, lines=finished_speech())
    if not seen:
        raise AudioError("No sound could be read from this file.")
