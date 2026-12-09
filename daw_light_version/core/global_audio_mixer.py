"""
global_audio_mixer.py -- Single shared sounddevice stream for all Python instruments.
======================================================================================
Problem solved:
  DS, SFZ, and WAV players each opening their own sounddevice.OutputStream compete
  for the audio device and fight the Python GIL in separate OS threads.  The result
  is crackling, buffer underruns, and the "looping/freezing" glitch heard when
  multiple instruments play simultaneously.

Fix:
  One stream, one audio callback, all renderers mixed together.

Usage:
  Renderers register themselves and must implement:
      render(frames: int) -> (left: np.ndarray, right: np.ndarray)

  mixer = GlobalAudioMixer()
  mixer.register("wav",   wav_engine)
  mixer.register("ds_0",  ds_player)
  mixer.unregister("ds_0")
  mixer.stop()          # on application exit
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 44100
BLOCK_SIZE  = 1024   # Larger blocks → more tolerance for GC pauses and GIL handoff


class GlobalAudioMixer:
    """
    Owns one sounddevice.OutputStream.  Every registered renderer contributes
    via render(frames) → (L, R) in the single callback.

    Thread-safety: register/unregister are safe from any thread.  render() is
    called only from the audio callback thread.
    """

    def __init__(self, device=None) -> None:
        self._renderers: Dict[Any, Any] = {}
        self._lock      = threading.Lock()
        self._stream    = None
        # The sounddevice device ID/name to output to.  None = OS default.
        self._device    = device
        # Pre-allocated mix buffers — avoids per-callback heap allocation that
        # triggers Python GC and causes intermittent crackling.
        self._mix_l: np.ndarray = np.zeros(BLOCK_SIZE, dtype=np.float32)
        self._mix_r: np.ndarray = np.zeros(BLOCK_SIZE, dtype=np.float32)
        self._tmp_l: np.ndarray = np.zeros(BLOCK_SIZE, dtype=np.float32)
        self._tmp_r: np.ndarray = np.zeros(BLOCK_SIZE, dtype=np.float32)
        self._start_stream()

    # ── Stream ─────────────────────────────────────────────────────────────────

    def _start_stream(self) -> None:
        try:
            import sounddevice as sd
            self._stream = sd.OutputStream(
                samplerate = SAMPLE_RATE,
                channels   = 2,
                dtype      = "float32",
                blocksize  = BLOCK_SIZE,
                latency    = "high",        # generous OS buffer → absorbs GC pauses
                device     = self._device,  # None = OS default; int/str = specific device
                callback   = self._audio_callback,
            )
            self._stream.start()
            logger.info(
                "GlobalAudioMixer: shared stream started — "
                "%d Hz, blocksize=%d, latency=high, device=%s.",
                SAMPLE_RATE, BLOCK_SIZE, self._device)
        except Exception as exc:
            logger.warning("GlobalAudioMixer: sounddevice unavailable — %s.", exc)

    # ── Registration ───────────────────────────────────────────────────────────

    def register(self, key: Any, renderer: Any) -> None:
        """Add a renderer.  renderer.render(frames) must return (L, R) float32 arrays."""
        with self._lock:
            self._renderers[key] = renderer
        logger.debug("GlobalAudioMixer: registered '%s'.", key)

    def unregister(self, key: Any) -> None:
        """Remove a renderer.  Safe to call even if the key was never registered."""
        with self._lock:
            self._renderers.pop(key, None)
        logger.debug("GlobalAudioMixer: unregistered '%s'.", key)

    # ── Audio callback ─────────────────────────────────────────────────────────

    def _audio_callback(self, outdata: np.ndarray, frames: int, time, status) -> None:
        # Grow pre-allocated buffers only if the block size changed (rare).
        if len(self._mix_l) != frames:
            self._mix_l = np.zeros(frames, dtype=np.float32)
            self._mix_r = np.zeros(frames, dtype=np.float32)
            self._tmp_l = np.zeros(frames, dtype=np.float32)
            self._tmp_r = np.zeros(frames, dtype=np.float32)

        self._mix_l.fill(0.0)
        self._mix_r.fill(0.0)

        # Snapshot renderer list outside the loop so we don't hold the lock
        # across render() calls (which may themselves acquire per-sampler locks).
        with self._lock:
            renderers = list(self._renderers.values())

        for renderer in renderers:
            try:
                L, R = renderer.render(frames)
                if L is not None and R is not None:
                    # Add into mix — np.add with out= avoids temporary allocation.
                    np.add(self._mix_l, np.asarray(L, dtype=np.float32),
                           out=self._mix_l)
                    np.add(self._mix_r, np.asarray(R, dtype=np.float32),
                           out=self._mix_r)
            except Exception as exc:
                logger.debug("GlobalAudioMixer: renderer error: %s", exc)

        # Soft clip — prevents distortion when several instruments play together.
        np.clip(self._mix_l, -1.0, 1.0, out=self._mix_l)
        np.clip(self._mix_r, -1.0, 1.0, out=self._mix_r)
        outdata[:, 0] = self._mix_l
        outdata[:, 1] = self._mix_r

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def set_device(self, device) -> None:
        """
        Switch the audio output device without losing registered renderers.

        Closes the current stream, stores the new device ID/name, and reopens
        the stream.  All registered renderers keep playing seamlessly.
        `device` can be a sounddevice device index (int), name substring (str),
        or None to revert to the OS default.
        """
        self._device = device
        # Close the existing stream before reopening on the new device.
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        # Reopen on the chosen device — renderers are still registered.
        self._start_stream()
        logger.info("GlobalAudioMixer: switched to device %s.", device)

    def stop(self) -> None:
        """Close the shared stream.  Call on application exit."""
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
            logger.info("GlobalAudioMixer: stream closed.")
