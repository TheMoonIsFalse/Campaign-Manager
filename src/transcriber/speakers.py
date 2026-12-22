"""Work out who speaks when. Voices are only told apart, never identified.

1. In five-minute blocks, find the moments where the voice changes (pyannote segmentation).
2. Describe each stretch of speech as a list of numbers (CAM++ voice model).
3. Group all stretches of the whole recording by similarity (spectral clustering).

Blocks keep memory flat for recordings of many hours. The voice descriptions are kept in `cache`,
so an interrupted job continues and trying another number of people takes seconds."""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import sherpa_onnx

from .engine import RATE, decode, louder

BLOCK = 300         # seconds
SHORTEST = 0.5      # seconds; shorter sounds say too little about a voice
SAMPLE = 1500       # stretches used to find the groups; the rest join the nearest one
MOST_GUESSED = 10


def _models(folder: Path):
    threads = max(1, min(4, (os.cpu_count() or 2) - 1))
    voice = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(folder / "voice.onnx"), num_threads=threads)
    changes = sherpa_onnx.OfflineSpeakerDiarization(sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(folder / "segmentation.onnx"), window_shift_ratio=0.25), num_threads=threads),
        embedding=voice,
        # A strict threshold: here only the change points matter, grouping happens later.
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.3),
        min_duration_on=0.3, min_duration_off=0.5))
    return changes, sherpa_onnx.SpeakerEmbeddingExtractor(voice)


def _describe(extractor, samples):
    s = extractor.create_stream()
    s.accept_waveform(RATE, samples)
    s.input_finished()
    e = np.array(extractor.compute(s), dtype=np.float32)
    return e / max(float(np.linalg.norm(e)), 1e-9)


def _blocks(path: Path):
    source = decode(path)
    yield next(source)
    parts, have = [], 0
    for b in source:
        parts.append(louder(b))
        have += len(b)
        if have >= BLOCK * RATE:
            yield np.concatenate(parts)
            parts, have = [], 0
    if parts:
        yield np.concatenate(parts)


def _unit(x):
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-9)


def _merge(points, count):
    """Average-linkage clustering down to `count` groups; a steady starting point for k-means."""
    n = len(points)
    sim = points @ points.T
    np.fill_diagonal(sim, -9)
    size, label = np.ones(n), np.arange(n)
    for _ in range(n - count):
        i, j = divmod(int(sim.argmax()), n)
        sim[i] = (sim[i] * size[i] + sim[j] * size[j]) / (size[i] + size[j])
        sim[:, i] = sim[i]
        sim[i, i] = sim[j] = sim[:, j] = -9
        size[i] += size[j]
        label[label == j] = i
    return np.unique(label, return_inverse=True)[1]


def group(voices, weight, people: int | None):
    """A group number for every voice description. `people` None means: work it out."""
    voices, weight = _unit(np.asarray(voices, dtype=np.float64)), np.asarray(weight, dtype=np.float64)
    if len(voices) < 2 or people == 1:
        return np.zeros(len(voices), int)
    chosen = np.sort(np.argsort(-weight)[:SAMPLE])
    x, w = voices[chosen], weight[chosen]
    n = len(x)
    sim = np.clip(x @ x.T, 0, 1)
    near = np.argsort(-sim, 1)[:, :max(6, int(n * 0.15))]       # keep only each one's closest relatives
    links = np.zeros_like(sim)
    np.put_along_axis(links, near, np.take_along_axis(sim, near, 1), 1)
    links = (links + links.T) / 2
    d = np.maximum(links.sum(1), 1e-9) ** -0.5
    values, vectors = np.linalg.eigh(np.eye(n) - d[:, None] * links * d)
    if people is None:
        people = int(np.diff(values[:MOST_GUESSED + 1]).argmax()) + 1
        if people == 1:
            return np.zeros(len(voices), int)
    people = min(people, n)
    points = _unit(vectors[:, :people])
    label = _merge(points, people)
    for _ in range(50):
        centre = _unit(np.array([(points[label == k] * w[label == k, None]).sum(0) for k in range(people)]))
        new = (points @ centre.T).argmax(1)
        if (new == label).all() or len(np.unique(new)) < people:
            break
        label = new
    centre = _unit(np.array([(x[label == k] * w[label == k, None]).sum(0) for k in range(people)]))
    out = (voices @ centre.T).argmax(1)
    out[chosen] = label
    return out


def find(path: Path, folder: Path, cache: Path, people: int | None, say) -> None:
    """say(position=) as work completes, then say(turns=[[start, end, speaker number], ...])."""
    done, spans, voices = 0, [], []
    if cache.is_file():
        try:
            with np.load(cache) as old:
                done, spans, voices = int(old["done"]), old["spans"].tolist(), list(old["voices"])
        except (OSError, ValueError, KeyError, EOFError):
            pass
    blocks = _blocks(path)
    say(duration=next(blocks), position=done / RATE)
    changes, extractor = _models(folder)
    seen = 0
    for block in blocks:
        here, seen = seen, seen + len(block)
        if seen <= done:
            continue
        for t in changes.process(block).sort_by_start_time():
            part = block[int(t.start * RATE):int(t.end * RATE)]
            if len(part) >= SHORTEST * RATE:
                spans.append([here / RATE + t.start, here / RATE + t.end])
                voices.append(_describe(extractor, part[:20 * RATE]))
        cache.parent.mkdir(parents=True, exist_ok=True)
        part_file = cache.with_suffix(".part")
        with open(part_file, "wb") as f:
            np.savez(f, done=seen, spans=np.array(spans), voices=np.array(voices))
        os.replace(part_file, cache)
        say(position=seen / RATE)
    label = group(voices, [b - a for a, b in spans], people) if spans else []
    order: dict[int, int] = {}      # number people in the order they first speak
    turns = sorted((a, b, int(k)) for (a, b), k in zip(spans, label))
    say(turns=[[round(a, 2), round(b, 2), order.setdefault(k, len(order) + 1)] for a, b, k in turns])
