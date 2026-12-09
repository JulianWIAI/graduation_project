"""
wav_instrument_engine.py -- Shared polyphonic engine for WAV instrument tracks.
================================================================================
One instance of this class is created by MainWindow and kept alive for the
entire session.  It holds one PythonSampler per registered MIDI channel and
implements the render(frames) interface expected by GlobalAudioMixer.

Because it registers with GlobalAudioMixer instead of opening its own
sounddevice stream, all WAV channels are mixed together in the single shared
audio callback — no competing streams, no GIL fights.
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Dict, Optional, Tuple

import numpy as np

from .rt_effect_processor import RtEffectProcessor

logger = logging.getLogger(__name__)

# Sample rate must match GlobalAudioMixer so the shared callback runs in sync.
SAMPLE_RATE = 44100


class WavInstrumentEngine:
    """
    Manages one PythonSampler per MIDI channel for WAV-backed instrument tracks.

    Registered with GlobalAudioMixer — no own sounddevice stream is opened.
    Every call to render() is made from the shared audio callback thread.
    """

    def __init__(self, mixer: object) -> None:
        # channel (int) → PythonSampler instance
        self._samplers: Dict[int, object] = {}

        # Per-channel mixer strip values (gain and pan).
        # Applied post-render so fader and pan knob work dynamically.
        self._gains: Dict[int, float] = {}   # 0.0 silence … 1.0 unity
        self._pans:  Dict[int, float] = {}   # -1.0 hard-left … +1.0 hard-right

        # Per-channel audio-domain effect processors (EQ, reverb, chorus).
        self._fx_procs: Dict[int, RtEffectProcessor] = {}

        # Protects _samplers / _gains / _pans from concurrent access.
        self._lock = threading.Lock()

        # Register with the shared mixer so render() is called each block.
        mixer.register("wav_instruments", self)
        logger.debug("WavInstrumentEngine: registered with GlobalAudioMixer.")

    # ── render() — called by GlobalAudioMixer on every audio block ─────────────

    def render(self, frames: int) -> Tuple[np.ndarray, np.ndarray]:
        """
        Mix all active channel samplers and return stereo float32 (L, R).
        Called from the audio thread — keep allocations minimal.
        """
        mixed_l = np.zeros(frames, dtype=np.float32)
        mixed_r = np.zeros(frames, dtype=np.float32)

        # Snapshot sampler list and per-channel mixer values together so the
        # audio callback never sees a partial update from the main thread.
        with self._lock:
            channels_snapshot = list(self._samplers.items())
            gains = dict(self._gains)
            pans  = dict(self._pans)

        for channel, sampler in channels_snapshot:
            try:
                l, r = sampler.process_block(
                    np.zeros(frames, dtype=np.float32),
                    np.zeros(frames, dtype=np.float32),
                )

                # Apply EQ, reverb, and chorus if an effect chain is set for this channel.
                fx = self._fx_procs.get(channel)
                if fx is not None:
                    l, r = fx.process(l, r)

                # Apply per-channel gain and equal-power pan before mixing so
                # the mixer fader and pan knob affect WAV instruments in real time.
                gain  = gains.get(channel, 1.0)
                pan   = pans.get(channel, 0.0)
                angle = (pan + 1.0) * (math.pi / 4.0)
                mixed_l += l * (gain * math.cos(angle))
                mixed_r += r * (gain * math.sin(angle))
            except Exception as exc:
                logger.debug("WavInstrumentEngine.render: sampler error: %s", exc)

        return mixed_l, mixed_r

    # ── Sample management ──────────────────────────────────────────────────────

    def load_wav(self, channel: int, path: str) -> Optional["WavChannelHandle"]:
        """
        Load an audio file for `channel` and return a WavChannelHandle.

        Any previously loaded sample on the same channel is replaced.
        Returns None if the file could not be read.
        """
        from .fx_plugins_sampler import _load_audio   # audio file → flat float32
        from .sampler_python import PythonSampler      # polyphonic pitch-shifting sampler

        flat, sr, ch_count = _load_audio(path)
        if flat is None:
            logger.warning("WavInstrumentEngine: could not load '%s'", path)
            return None

        # Build a new PythonSampler at the DAW's sample rate and load the audio.
        sampler = PythonSampler(float(SAMPLE_RATE))
        sampler.load_sample(flat, float(sr), int(ch_count))

        with self._lock:
            self._samplers[channel] = sampler

        logger.debug("WavInstrumentEngine: CH %d loaded '%s' (%d Hz, %d ch)",
                     channel, path, int(sr), ch_count)

        # Return a lightweight handle that the AudioEngine routing table can hold.
        from .wav_realtime_player import WavChannelHandle
        return WavChannelHandle(self, channel)

    def set_gain(self, channel: int, gain: float) -> None:
        """Set the output gain (0.0–1.0) for a channel. Thread-safe."""
        with self._lock:
            self._gains[channel] = max(0.0, min(1.0, float(gain)))

    def set_pan(self, channel: int, pan: float) -> None:
        """Set the stereo pan (-1.0 left … +1.0 right) for a channel. Thread-safe."""
        with self._lock:
            self._pans[channel] = max(-1.0, min(1.0, float(pan)))

    def set_effect_chain(self, channel: int, chain) -> None:
        """Forward a new EffectChain to the channel's audio-domain effect processor."""
        fx = self._fx_procs.get(channel)
        if fx is None:
            fx = RtEffectProcessor(SAMPLE_RATE)
            self._fx_procs[channel] = fx
        fx.set_chain(chain)

    def remove_channel(self, channel: int) -> None:
        """
        Unregister a channel and silence its playing voices immediately.
        Safe to call from any thread.
        """
        with self._lock:
            sampler = self._samplers.pop(channel, None)
            self._gains.pop(channel, None)
            self._pans.pop(channel, None)
            self._fx_procs.pop(channel, None)

        if sampler is not None:
            # Release all 128 possible notes so voices enter their release phase
            # and fade out cleanly instead of cutting off abruptly.
            try:
                for note in range(128):
                    sampler.note_off(note)
            except Exception:
                pass

    # ── Per-note MIDI interface ────────────────────────────────────────────────

    def note_on(self, channel: int, pitch: int, velocity_0_127: int) -> None:
        """Trigger a note on `channel` at `pitch` with 0-127 velocity."""
        with self._lock:
            sampler = self._samplers.get(channel)
        if sampler is not None:
            # PythonSampler expects velocity in the 0.0-1.0 range.
            sampler.note_on(int(pitch), velocity_0_127 / 127.0)

    def note_off(self, channel: int, pitch: int) -> None:
        """Start the release phase for `pitch` on `channel`."""
        with self._lock:
            sampler = self._samplers.get(channel)
        if sampler is not None:
            sampler.note_off(int(pitch))

    def set_root_note(self, channel: int, note: int) -> None:
        """
        Update the root MIDI note used for pitch-shifting on `channel`.
        Notes above root play faster (higher pitch), below play slower (lower pitch).
        """
        with self._lock:
            sampler = self._samplers.get(channel)
        if sampler is not None:
            sampler.set_root_note(int(note))
