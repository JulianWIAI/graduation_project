"""
rt_offline_renderer.py -- Offline renderer for SFZ, DS, and WAV instrument tracks.
====================================================================================
Provides RtTrackRenderInfo and render_rt_track() used by both ExportWorker (simple
export) and ProjectRenderPipeline (master export) to include real-time-player
tracks — SFZ, Decent Sampler, and WAV instruments — in the final exported mix.

Each call creates a *fresh*, self-contained engine instance loaded from the
instrument file on disk.  The live GlobalAudioMixer stream is never touched so
export and live playback cannot interfere with each other.

Render order per track
----------------------
1. Build sorted note events; apply humanizer to note-on velocity when present.
2. Drive note_on / note_off + engine.render() block by block (BLOCK=1024 frames).
3. Apply RtEffectProcessor (EQ → Reverb → Chorus) if an EffectChain is attached.
4. Apply equal-power gain + pan (matching the live mixer-strip behaviour).
5. Return (2, n_frames) float32 array.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

BLOCK = 1024    # Must match GlobalAudioMixer block size for consistent DSP state.


# ─────────────────────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class RtTrackRenderInfo:
    """
    All data needed to offline-render one SFZ / DS / WAV instrument track.

    Fields
    ------
    channel         : MIDI channel 0-15 (used only for display / automation).
    name            : Human-readable track label (used in log messages).
    notes           : List of MidiNote-like objects with start_beat, duration,
                      pitch, velocity attributes.
    instrument_type : "sfz" | "ds" | "wav"
    instrument_path : Absolute path to the .sfz, .dspreset, or .wav file.
    volume          : Linear gain from the mixer strip (0.0–1.0).
    pan             : Stereo pan -1.0 (L) … 0.0 (C) … +1.0 (R).
    humanizer       : Optional VelocityHumanizer instance; applied to note-on
                      velocity before each event is sent to the engine.
    fx_chain        : Optional EffectChain object (the same live object used
                      during playback).  A fresh RtEffectProcessor is built
                      from it so the offline render does not share state with
                      the live processor.
    automation      : Reserved for future volume/pan automation playback.
    """
    channel:         int
    name:            str
    notes:           list                           # list[MidiNote]
    instrument_type: str                            # "sfz" | "ds" | "wav"
    instrument_path: str
    volume:          float = 1.0
    pan:             float = 0.0
    humanizer:       object = None                  # VelocityHumanizer | None
    fx_chain:        object = None                  # EffectChain | None
    automation:      list  = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def render_rt_track(
    track_info: RtTrackRenderInfo,
    n_frames:   int,
    bpm:        float,
    sr:         int = 44100,
) -> Optional[np.ndarray]:
    """
    Render one SFZ / DS / WAV track offline to a (2, n_frames) float32 array.

    Returns None if the instrument file cannot be loaded or the engine type
    is unknown.  Any errors during block rendering are logged at DEBUG level
    so a single bad track does not abort the entire export.
    """
    itype = track_info.instrument_type
    path  = track_info.instrument_path

    if not path:
        logger.warning("render_rt_track: no instrument path for '%s'", track_info.name)
        return None

    if not os.path.isfile(path):
        logger.warning("render_rt_track: file not found: %s", path)
        return None

    if itype == "sfz":
        return _render_sfz(track_info, n_frames, bpm, sr)
    if itype == "ds":
        return _render_ds(track_info, n_frames, bpm, sr)
    if itype == "wav":
        return _render_wav(track_info, n_frames, bpm, sr)

    logger.warning("render_rt_track: unknown instrument type '%s'", itype)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _build_events(
    track_info: RtTrackRenderInfo,
    bpm: float,
    sr:  int,
) -> List[Tuple[int, bool, int, int]]:
    """
    Convert the note list to a sorted list of (frame, is_on, pitch, velocity).

    Humanizer is applied to note-on events when present so the exported audio
    matches the live mix as closely as possible.
    """
    spb    = 60.0 / max(1.0, bpm)
    events: List[Tuple[int, bool, int, int]] = []
    for note in track_info.notes:
        on_f  = int(note.start_beat * spb * sr)
        off_f = int((note.start_beat + note.duration) * spb * sr)
        vel   = note.velocity
        if track_info.humanizer is not None and vel > 0:
            try:
                vel = track_info.humanizer.humanize(vel, note.start_beat)
            except Exception:
                pass
        events.append((on_f,  True,  note.pitch, max(1, min(127, int(vel)))))
        events.append((off_f, False, note.pitch, 0))
    events.sort(key=lambda e: e[0])
    return events


def _apply_gain_pan(
    out_L:  np.ndarray,
    out_R:  np.ndarray,
    volume: float,
    pan:    float,
) -> Tuple[np.ndarray, np.ndarray]:
    """Equal-power gain + pan — identical to the live render path."""
    if volume == 1.0 and pan == 0.0:
        return out_L, out_R
    angle      = (pan + 1.0) * (math.pi / 4.0)
    left_gain  = volume * math.cos(angle)
    right_gain = volume * math.sin(angle)
    return (out_L * left_gain).astype(np.float32), (out_R * right_gain).astype(np.float32)


def _apply_fx(
    out_L:    np.ndarray,
    out_R:    np.ndarray,
    fx_chain: object,
    sr:       int,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Run the full buffer through a fresh RtEffectProcessor built from fx_chain.

    Processing is done in BLOCK-sized chunks so the stateful DSP filters (IIR,
    reverb delay lines, chorus buffer) build up state exactly as they would
    during live playback.
    """
    if fx_chain is None:
        return out_L, out_R
    try:
        from .rt_effect_processor import RtEffectProcessor
        proc = RtEffectProcessor(sr)
        proc.set_chain(fx_chain)
        n        = len(out_L)
        result_l = np.empty(n, dtype=np.float32)
        result_r = np.empty(n, dtype=np.float32)
        for start in range(0, n, BLOCK):
            end = min(start + BLOCK, n)
            bl, br = proc.process(out_L[start:end], out_R[start:end])
            result_l[start:end] = bl
            result_r[start:end] = br
        return result_l, result_r
    except Exception as exc:
        logger.debug("_apply_fx error: %s", exc)
        return out_L, out_R


# ─────────────────────────────────────────────────────────────────────────────
# Per-type render functions
# ─────────────────────────────────────────────────────────────────────────────

def _render_sfz(
    track_info: RtTrackRenderInfo,
    n_frames:   int,
    bpm:        float,
    sr:         int,
) -> Optional[np.ndarray]:
    """Offline render using the SFZ engine (C++ or Python fallback)."""
    try:
        from .sfz_engine_python import get_sfz_engine
    except ImportError as exc:
        logger.warning("render_rt_track(sfz): engine unavailable: %s", exc)
        return None

    try:
        engine = get_sfz_engine(float(sr), BLOCK)
        ok = engine.load_sfz(track_info.instrument_path)
        if ok is False:   # C++ engine returns bool; Python engine may return None
            raise RuntimeError("load_sfz returned False")
    except Exception as exc:
        logger.warning("render_rt_track: SFZ load failed '%s': %s",
                       track_info.instrument_path, exc)
        return None

    events = _build_events(track_info, bpm, sr)
    out_L  = np.zeros(n_frames, dtype=np.float32)
    out_R  = np.zeros(n_frames, dtype=np.float32)
    ev_idx = 0
    n_ev   = len(events)

    for frame_start in range(0, n_frames, BLOCK):
        frame_end  = min(frame_start + BLOCK, n_frames)
        block_size = frame_end - frame_start

        # Fire all events whose frame position falls within this block.
        while ev_idx < n_ev and events[ev_idx][0] < frame_end:
            _, is_on, pitch, vel = events[ev_idx]
            try:
                if is_on:
                    engine.note_on(0, pitch, vel)   # delay=0
                else:
                    engine.note_off(0, pitch, 0)    # delay=0, vel=0
            except Exception:
                pass
            ev_idx += 1

        try:
            left, right = engine.render(BLOCK)
            if left is None:
                continue
            left   = np.asarray(left,  dtype=np.float32)
            right  = np.asarray(right, dtype=np.float32)
            actual = min(block_size, len(left), len(right))
            out_L[frame_start : frame_start + actual] += left[:actual]
            out_R[frame_start : frame_start + actual] += right[:actual]
        except Exception as exc:
            logger.debug("SFZ render block error at frame %d: %s", frame_start, exc)

    try:
        engine.all_notes_off(0)
    except Exception:
        pass

    out_L, out_R = _apply_fx(out_L, out_R, track_info.fx_chain, sr)
    out_L, out_R = _apply_gain_pan(out_L, out_R, track_info.volume, track_info.pan)
    return np.vstack([out_L, out_R])


def _render_ds(
    track_info: RtTrackRenderInfo,
    n_frames:   int,
    bpm:        float,
    sr:         int,
) -> Optional[np.ndarray]:
    """Offline render using the Decent Sampler engine (C++ or Python fallback)."""
    try:
        from .dspreset_engine import get_ds_engine, parse_dspreset, load_preset_into_engine
    except ImportError as exc:
        logger.warning("render_rt_track(ds): DS engine unavailable: %s", exc)
        return None

    try:
        engine = get_ds_engine(sr, BLOCK)
        info   = parse_dspreset(track_info.instrument_path)
        ok     = load_preset_into_engine(engine, info)
        if ok is False:
            raise RuntimeError("load_preset_into_engine returned False")
    except Exception as exc:
        logger.warning("render_rt_track: DS load failed '%s': %s",
                       track_info.instrument_path, exc)
        return None

    events = _build_events(track_info, bpm, sr)
    out_L  = np.zeros(n_frames, dtype=np.float32)
    out_R  = np.zeros(n_frames, dtype=np.float32)
    ev_idx = 0
    n_ev   = len(events)

    for frame_start in range(0, n_frames, BLOCK):
        frame_end  = min(frame_start + BLOCK, n_frames)
        block_size = frame_end - frame_start

        while ev_idx < n_ev and events[ev_idx][0] < frame_end:
            _, is_on, pitch, vel = events[ev_idx]
            try:
                if is_on:
                    engine.note_on(0, pitch, vel)
                else:
                    engine.note_off(0, pitch, 0)
            except Exception:
                pass
            ev_idx += 1

        try:
            left, right = engine.render(BLOCK)
            if left is None:
                continue
            left   = np.asarray(left,  dtype=np.float32)
            right  = np.asarray(right, dtype=np.float32)
            actual = min(block_size, len(left), len(right))
            out_L[frame_start : frame_start + actual] += left[:actual]
            out_R[frame_start : frame_start + actual] += right[:actual]
        except Exception as exc:
            logger.debug("DS render block error at frame %d: %s", frame_start, exc)

    try:
        engine.all_notes_off(0)
    except Exception:
        pass

    out_L, out_R = _apply_fx(out_L, out_R, track_info.fx_chain, sr)
    out_L, out_R = _apply_gain_pan(out_L, out_R, track_info.volume, track_info.pan)
    return np.vstack([out_L, out_R])


def _render_wav(
    track_info: RtTrackRenderInfo,
    n_frames:   int,
    bpm:        float,
    sr:         int,
) -> Optional[np.ndarray]:
    """Offline render using PythonSampler — same engine used by WavInstrumentEngine."""
    try:
        from .fx_plugins_sampler import _load_audio
        from .sampler_python import PythonSampler
    except ImportError as exc:
        logger.warning("render_rt_track(wav): sampler unavailable: %s", exc)
        return None

    try:
        flat, file_sr, ch_count = _load_audio(track_info.instrument_path)
        if flat is None:
            raise ValueError("_load_audio returned None")
        sampler = PythonSampler(float(sr))
        sampler.load_sample(flat, float(file_sr), int(ch_count))
    except Exception as exc:
        logger.warning("render_rt_track: WAV load failed '%s': %s",
                       track_info.instrument_path, exc)
        return None

    events = _build_events(track_info, bpm, sr)
    out_L  = np.zeros(n_frames, dtype=np.float32)
    out_R  = np.zeros(n_frames, dtype=np.float32)
    ev_idx = 0
    n_ev   = len(events)

    for frame_start in range(0, n_frames, BLOCK):
        frame_end  = min(frame_start + BLOCK, n_frames)
        block_size = frame_end - frame_start

        while ev_idx < n_ev and events[ev_idx][0] < frame_end:
            _, is_on, pitch, vel = events[ev_idx]
            try:
                if is_on:
                    # PythonSampler expects velocity in 0.0–1.0 range.
                    sampler.note_on(int(pitch), vel / 127.0)
                else:
                    sampler.note_off(int(pitch))
            except Exception:
                pass
            ev_idx += 1

        try:
            left, right = sampler.process_block(
                np.zeros(BLOCK, dtype=np.float32),
                np.zeros(BLOCK, dtype=np.float32),
            )
            left   = np.asarray(left,  dtype=np.float32)
            right  = np.asarray(right, dtype=np.float32)
            actual = min(block_size, len(left), len(right))
            out_L[frame_start : frame_start + actual] += left[:actual]
            out_R[frame_start : frame_start + actual] += right[:actual]
        except Exception as exc:
            logger.debug("WAV render block error at frame %d: %s", frame_start, exc)

    # Release all notes so the sampler can enter its release phase.
    try:
        for note_num in range(128):
            sampler.note_off(note_num)
    except Exception:
        pass

    out_L, out_R = _apply_fx(out_L, out_R, track_info.fx_chain, sr)
    out_L, out_R = _apply_gain_pan(out_L, out_R, track_info.volume, track_info.pan)
    return np.vstack([out_L, out_R])
