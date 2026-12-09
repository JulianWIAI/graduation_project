"""
sfz_realtime_player.py -- Real-time audio output for SFZ instruments.
=======================================================================
Routes MIDI note events to a SfizzEngine and contributes rendered audio
to the GlobalAudioMixer (shared stream) instead of opening its own stream.

The public API mirrors DsRealTimePlayer so AudioEngine can treat both uniformly.
"""

from __future__ import annotations

import logging
import threading
from typing import List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)


def _ensure_pygame_mixer(sample_rate: int = 44100) -> bool:
    """
    Initialise pygame.mixer at `sample_rate` if it has not been started yet.
    Used only by the Python fallback path (SfizzEnginePython) which relies on
    pygame for audio output instead of the shared sounddevice stream.
    """
    try:
        import pygame.mixer as pgm
        if not pgm.get_init():
            pgm.init(frequency=sample_rate, size=-16, channels=2, buffer=512)
        return True
    except Exception as exc:
        logger.warning("SfzRealTimePlayer: pygame.mixer unavailable: %s", exc)
        return False


class SfzRealTimePlayer:
    """
    Wraps a SfizzEngine (C++ or Python) for real-time note-on/off and audio output.

    Strategy by engine type
    -----------------------
    C++ SfizzEngine:
        Registers with GlobalAudioMixer.  render(frames) is called by the shared
        callback: drains pending MIDI events, calls engine.render(), returns stereo
        float32 buffers to be mixed with DS and WAV players.

    SfizzEnginePython (fallback):
        pygame.mixer handles its own audio thread.  Events are delivered directly;
        no mixer registration is needed.
    """

    SAMPLE_RATE: int = 44100
    # Block size must match GlobalAudioMixer so render() always receives the
    # expected frame count.
    BLOCK_SIZE:  int = 1024

    def __init__(self, engine: object, mixer: object = None) -> None:
        self._engine = engine
        # Mixer reference used for registration / deregistration.
        self._mixer  = mixer

        # Identify fallback engine — the two paths differ in event delivery.
        from .sfz_engine_python import SfizzEnginePython
        self._is_python: bool = isinstance(engine, SfizzEnginePython)

        # Thread-safe queue of (kind, note, velocity) tuples.
        # Main thread appends; audio callback drains in render().
        self._pending: List[Tuple[str, int, int]] = []
        self._lock    = threading.Lock()

        # Unique key used in the mixer's renderer registry.
        self._mixer_key: Optional[object] = None

        # Mixer strip values applied post-render (not via MIDI CC).
        # gain: 0.0 = silence, 1.0 = unity.  pan: -1.0 = hard left, +1.0 = hard right.
        self._gain: float = 1.0
        self._pan:  float = 0.0

        # Audio-domain effect chain (EQ, reverb, chorus) applied post-render.
        from .rt_effect_processor import RtEffectProcessor
        self._fx = RtEffectProcessor(self.SAMPLE_RATE)

        # Optional telemetry sink set by TelemetryManager after start().
        # Receives a mono float32 array each audio block for spectrum analysis.
        self._telemetry_push = None

    # ── Public API ─────────────────────────────────────────────────────────────

    def note_on(self, pitch: int, velocity: int = 100) -> None:
        """
        Trigger a note-on (MIDI note 0-127, velocity 0-127).

        C++ engine: queued for sample-accurate delivery in render().
        Python fallback: forwarded to pygame immediately.
        """
        pitch    = max(0, min(127, pitch))
        velocity = max(0, min(127, velocity))
        if self._is_python:
            # pygame handles scheduling — call directly.
            self._engine.note_on(0, pitch, velocity)
        else:
            # Queue for the audio callback.
            with self._lock:
                self._pending.append(("on", pitch, velocity))

    def set_gain(self, gain: float) -> None:
        """Update the output gain (0.0–1.0). Applied post-render each block."""
        self._gain = max(0.0, min(1.0, float(gain)))

    def set_pan(self, pan: float) -> None:
        """Update stereo pan (-1.0 left … 0.0 centre … +1.0 right). Applied post-render."""
        self._pan = max(-1.0, min(1.0, float(pan)))

    def set_effect_chain(self, chain) -> None:
        """Forward a new EffectChain to the audio-domain effect processor."""
        self._fx.set_chain(chain)

    def note_off(self, pitch: int) -> None:
        """
        Release a held note.
        Same two-path strategy as note_on — see that method for details.
        """
        pitch = max(0, min(127, pitch))
        if self._is_python:
            self._engine.note_off(0, pitch, 0)
        else:
            with self._lock:
                self._pending.append(("off", pitch, 0))

    # ── render() — called by GlobalAudioMixer on every audio block ─────────────

    def render(self, frames: int) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
        """
        Called from the GlobalAudioMixer audio thread on every block.

        Steps:
          1. Drain the MIDI event queue accumulated since the last block.
          2. Forward events to the C++ engine.
          3. Ask the engine to render `frames` stereo samples.
          4. Push a mono mix to the telemetry analyzer (if attached).
          5. Return (left, right) float32 arrays of length `frames`.
        """
        # Atomically swap the pending list to minimise lock hold time.
        with self._lock:
            events = list(self._pending)
            self._pending.clear()

        try:
            # Deliver queued events before rendering so they land at the correct
            # sample offset within this block.
            for kind, note, vel in events:
                if kind == "on":
                    self._engine.note_on(0, note, vel)
                else:
                    self._engine.note_off(0, note, 0)

            left, right = self._engine.render(frames)

            # C++ engine returns None when no voices are active.
            if left is None:
                return None, None

            left  = np.asarray(left,  dtype=np.float32)
            right = np.asarray(right, dtype=np.float32)
            n = min(len(left), len(right), frames)

            # Pad with silence if the engine returned fewer samples than requested.
            if n < frames:
                out_l = np.zeros(frames, dtype=np.float32)
                out_r = np.zeros(frames, dtype=np.float32)
                out_l[:n] = left[:n]
                out_r[:n] = right[:n]
                left, right = out_l, out_r
            else:
                left  = left[:frames]
                right = right[:frames]

            # Apply EQ, reverb, and chorus via the audio-domain effect processor.
            left, right = self._fx.process(left, right)

            # Apply gain and equal-power pan so the mixer fader and pan knob
            # take effect dynamically, including while notes are sustaining.
            if self._gain != 1.0 or self._pan != 0.0:
                import math
                angle      = (self._pan + 1.0) * (math.pi / 4.0)
                left_gain  = self._gain * math.cos(angle)
                right_gain = self._gain * math.sin(angle)
                left  = left  * left_gain
                right = right * right_gain

            # Feed a mono mix (L+R averaged) to the telemetry analyzer so the
            # spectrum view updates in real time for SFZ instruments.
            if self._telemetry_push is not None:
                try:
                    self._telemetry_push((left + right) * 0.5)
                except Exception:
                    pass

            return left, right

        except Exception as exc:
            logger.debug("SfzRealTimePlayer.render error: %s", exc)
            # Return silence on error so the mixer can continue without crashing.
            return np.zeros(frames, np.float32), np.zeros(frames, np.float32)

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> bool:
        """
        Activate this player.

        C++ engine: register with GlobalAudioMixer.
        Python fallback: ensure pygame.mixer is running.
        Returns True on success.
        """
        if self._is_python:
            return _ensure_pygame_mixer(self.SAMPLE_RATE)

        if self._mixer is not None:
            # Use id(self) as a unique key so multiple SFZ players can coexist.
            self._mixer_key = id(self)
            self._mixer.register(self._mixer_key, self)
            logger.debug("SfzRealTimePlayer: registered with GlobalAudioMixer.")
            return True

        logger.warning("SfzRealTimePlayer: no mixer provided — audio will be silent.")
        return False

    def stop(self) -> None:
        """
        Deactivate this player: silence held notes and unregister from the mixer.
        The GlobalAudioMixer stream itself keeps running for other players.
        """
        # Silence any voices still playing in the engine.
        try:
            self._engine.all_notes_off(0)
        except Exception:
            pass

        # Unregister so render() is no longer called by the shared callback.
        if self._mixer is not None and self._mixer_key is not None:
            self._mixer.unregister(self._mixer_key)
            self._mixer_key = None
