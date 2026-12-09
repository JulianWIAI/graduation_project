"""
rt_effect_processor.py -- Audio-domain EQ, Reverb, and Chorus for real-time players.
======================================================================================
SFZ, DS, and WAV instruments render audio directly into GlobalAudioMixer and
therefore bypass FluidSynth's CC-based effect infrastructure.  This module
provides equivalent DSP that is applied to the rendered stereo buffers.

Effects:
    EQ      — 5-band parametric biquad (low shelf / 3× peaking / high shelf)
               via scipy.signal.sosfilt with persistent block-to-block state.
    Reverb  — Freeverb-style comb + allpass network, fully vectorised with NumPy.
               8 parallel feedback comb filters + 4 series allpass diffusers.
    Chorus  — LFO-modulated delay line, vectorised read-then-write.

Design goals:
    • No Python per-sample loops — all DSP uses NumPy / scipy C kernels.
    • Stateful: filter / delay-line state persists across audio blocks for
      smooth, continuous sound (no pops or resets between blocks).
    • Thread-safe: set_chain() can be called from the GUI thread while
      process() runs on the audio callback thread.
"""

from __future__ import annotations

import math
import threading
from typing import Optional

import numpy as np
from scipy.signal import sosfilt, sosfilt_zi, lfilter

SAMPLE_RATE = 44100


# ── EQ filter-design helpers ──────────────────────────────────────────────────

def _peaking_sos(freq: float, gain_db: float, q: float, sr: int) -> np.ndarray:
    """Return a single 2nd-order peaking EQ section as a (1, 6) SOS array."""
    if abs(gain_db) < 0.05:
        # Unity gain — return passthrough section so the cascade still works.
        return np.array([[1.0, 0.0, 0.0, 1.0, 0.0, 0.0]])
    w0    = 2.0 * math.pi * freq / sr
    A     = 10.0 ** (gain_db / 40.0)      # amplitude ratio for the shelf/peak
    alpha = math.sin(w0) / (2.0 * q)
    b0 = 1.0 + alpha * A
    b1 = -2.0 * math.cos(w0)
    b2 = 1.0 - alpha * A
    a0 = 1.0 + alpha / A
    a1 = -2.0 * math.cos(w0)
    a2 = 1.0 - alpha / A
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]])


def _low_shelf_sos(freq: float, gain_db: float, sr: int) -> np.ndarray:
    """Return a 2nd-order low-shelf section as a (1, 6) SOS array (slope = 1)."""
    if abs(gain_db) < 0.05:
        return np.array([[1.0, 0.0, 0.0, 1.0, 0.0, 0.0]])
    w0    = 2.0 * math.pi * freq / sr
    A     = 10.0 ** (gain_db / 40.0)
    alpha = math.sin(w0) * math.sqrt(2.0) / 2.0   # shelf slope S = 1
    sq_A  = math.sqrt(A)
    cw    = math.cos(w0)
    b0 =  A * ((A + 1) - (A - 1) * cw + 2 * sq_A * alpha)
    b1 = 2 * A * ((A - 1) - (A + 1) * cw)
    b2 =  A * ((A + 1) - (A - 1) * cw - 2 * sq_A * alpha)
    a0 =       (A + 1) + (A - 1) * cw + 2 * sq_A * alpha
    a1 =    -2 * ((A - 1) + (A + 1) * cw)
    a2 =       (A + 1) + (A - 1) * cw - 2 * sq_A * alpha
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]])


def _high_shelf_sos(freq: float, gain_db: float, sr: int) -> np.ndarray:
    """Return a 2nd-order high-shelf section as a (1, 6) SOS array (slope = 1)."""
    if abs(gain_db) < 0.05:
        return np.array([[1.0, 0.0, 0.0, 1.0, 0.0, 0.0]])
    w0    = 2.0 * math.pi * freq / sr
    A     = 10.0 ** (gain_db / 40.0)
    alpha = math.sin(w0) * math.sqrt(2.0) / 2.0
    sq_A  = math.sqrt(A)
    cw    = math.cos(w0)
    b0 =  A * ((A + 1) + (A - 1) * cw + 2 * sq_A * alpha)
    b1 = -2 * A * ((A - 1) + (A + 1) * cw)
    b2 =  A * ((A + 1) + (A - 1) * cw - 2 * sq_A * alpha)
    a0 =       (A + 1) - (A - 1) * cw + 2 * sq_A * alpha
    a1 =     2 * ((A - 1) - (A + 1) * cw)
    a2 =       (A + 1) - (A - 1) * cw - 2 * sq_A * alpha
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]])


def _build_eq_sos(chain, sr: int) -> np.ndarray:
    """Stack the 5 EQ band sections into a single (5, 6) SOS cascade."""
    return np.vstack([
        _low_shelf_sos  (   32.0, chain.eq_32,  sr),
        _peaking_sos    (  250.0, chain.eq_250, 1.4, sr),
        _peaking_sos    ( 1000.0, chain.eq_1k,  1.4, sr),
        _peaking_sos    ( 4000.0, chain.eq_4k,  1.4, sr),
        _high_shelf_sos (16000.0, chain.eq_16k, sr),
    ])


# ── 5-Band EQ ─────────────────────────────────────────────────────────────────

class _EQ:
    """Stateful 5-band parametric biquad EQ using scipy sosfilt."""

    def __init__(self, sr: int) -> None:
        self._sr  = sr
        self._sos: Optional[np.ndarray] = None
        self._zi_l: Optional[np.ndarray] = None
        self._zi_r: Optional[np.ndarray] = None

    def update(self, chain) -> None:
        """Rebuild the SOS cascade from the chain's current EQ parameters.

        Called when the user moves an EQ slider.  The filter state is reset,
        which produces a brief click on rapid changes — acceptable trade-off
        for implementation simplicity.
        """
        sos = _build_eq_sos(chain, self._sr)
        self._sos  = sos
        # sosfilt_zi: initial conditions for step response = 0 (no DC transient).
        zi         = sosfilt_zi(sos)         # shape: (n_sections, 2)
        self._zi_l = zi.copy()
        self._zi_r = zi.copy()

    def process(self, left: np.ndarray, right: np.ndarray) -> tuple:
        if self._sos is None or self._zi_l is None:
            return left, right
        out_l, self._zi_l = sosfilt(self._sos, left,  zi=self._zi_l)
        out_r, self._zi_r = sosfilt(self._sos, right, zi=self._zi_r)
        return out_l.astype(np.float32), out_r.astype(np.float32)


# ── Reverb (Freeverb-style comb + allpass network) ───────────────────────────

class _DelayLine:
    """
    Fixed-length circular delay line optimised for block_size ≤ length.

    When the block size is smaller than or equal to the delay length,
    all reads are from previous blocks and the entire block can be
    computed with vectorised NumPy slices — no per-sample Python loops.
    """
    __slots__ = ('_buf', '_ptr', '_len')

    def __init__(self, length: int) -> None:
        self._buf = np.zeros(length, dtype=np.float32)
        self._ptr = 0
        self._len = length

    def read(self, n: int) -> np.ndarray:
        """Return n oldest samples (a copy, safe to modify)."""
        p, L = self._ptr, self._len
        if p + n <= L:
            return self._buf[p:p + n].copy()
        n1 = L - p
        return np.concatenate([self._buf[p:], self._buf[:n - n1]])

    def write(self, data: np.ndarray) -> None:
        """Overwrite the n oldest entries and advance the pointer."""
        n, p, L = len(data), self._ptr, self._len
        if p + n <= L:
            self._buf[p:p + n] = data
        else:
            n1 = L - p
            self._buf[p:]      = data[:n1]
            self._buf[:n - n1] = data[n1:]
        self._ptr = (p + n) % L

    def reset(self) -> None:
        self._buf[:] = 0.0
        self._ptr    = 0


def _comb_block(dl: _DelayLine, zi: np.ndarray,
                x: np.ndarray, feedback: float,
                damp_b: np.ndarray, damp_a: np.ndarray) -> tuple:
    """
    One block of a feedback comb filter with a one-pole lowpass in the loop.

    The one-pole lowpass (`damp_b`, `damp_a`) models air absorption
    (high frequencies decay faster).  Its state `zi` persists between blocks.

    Returns (output, new_zi).  `output` is the unfiltered delay-line read
    (what goes into the reverb mix).
    """
    # Read M-samples-ago content (all from previous blocks → vectorisable).
    old = dl.read(len(x))
    # One-pole lowpass on the feedback path: H(z) = (1-d)/(1 - d*z⁻¹)
    filtered, new_zi = lfilter(damp_b, damp_a, old.astype(np.float64), zi=zi)
    # Store: input + lowpass-filtered-feedback in the delay line.
    dl.write((x + filtered.astype(np.float32) * feedback).astype(np.float32))
    return old, new_zi


class _Reverb:
    """
    Freeverb-style stereo reverb.

    Architecture (per channel):
        8 parallel feedback comb filters  (delay > 1024 → vectorisable)
        4 series allpass diffusers         (delay > 1024 → vectorisable)

    The allpass delays are intentionally set above 1024 samples so that
    all delay-line reads come from previous audio blocks, enabling pure
    NumPy vectorisation without any Python per-sample loop.
    """

    # Standard Freeverb comb delays at 44100 Hz.
    _COMB_L = [1557, 1617, 1491, 1422, 1277, 1356, 1188, 1116]
    _COMB_R = [d + 23 for d in _COMB_L]   # +23 samples = stereo spread

    # Allpass delays set above 1024 (the mixer block size) for vectorisability.
    _AP_L   = [1300, 1500, 1750, 2000]
    _AP_R   = [d + 23 for d in _AP_L]

    _G_AP   = 0.5     # allpass feedback coefficient
    _SCALE  = 0.015   # prevents clipping when 8 combs sum

    def __init__(self, sr: int = 44100) -> None:
        ratio = sr / 44100
        # Scale delay lengths to actual sample rate.
        def _dl(delays):
            return [_DelayLine(max(2, round(d * ratio))) for d in delays]

        self._comb_l = _dl(self._COMB_L)
        self._comb_r = _dl(self._COMB_R)
        self._ap_l   = _dl(self._AP_L)
        self._ap_r   = _dl(self._AP_R)
        # Input delay lines for the allpass diffusers (need M-ago input AND output).
        self._ap_x_l = _dl(self._AP_L)
        self._ap_x_r = _dl(self._AP_R)

        # scipy lfilter state for the one-pole lowpass inside each comb filter.
        # Shape (1, 1) matches lfilter's zi expectation for a 1st-order filter.
        self._zi_l = [np.zeros((1, 1)) for _ in range(8)]
        self._zi_r = [np.zeros((1, 1)) for _ in range(8)]

    def process(self, left: np.ndarray, right: np.ndarray, chain) -> tuple:
        room  = float(chain.reverb_room)
        damp  = float(chain.reverb_damp) * 0.4   # 0–1 → 0–0.4 (mild damping)
        width = float(chain.reverb_width)
        level = float(chain.reverb_level)

        feedback = 0.70 + room * 0.28            # 0.70–0.98 as room increases
        wet1     = level * (0.5 + width / 2.0)   # stereo width coefficients
        wet2     = level * (0.5 - width / 2.0)

        # Mono sum of L+R scaled to prevent internal clipping in the comb bank.
        mono = ((left + right) * 0.5 * self._SCALE).astype(np.float32)
        n    = len(left)

        rev_l = np.zeros(n, dtype=np.float32)
        rev_r = np.zeros(n, dtype=np.float32)

        # Pre-compute one-pole lowpass coefficients once per block.
        b_damp = np.array([1.0 - damp])
        a_damp = np.array([1.0, -damp])

        # 8 parallel comb filters (fully vectorised).
        for i in range(8):
            old_l, self._zi_l[i] = _comb_block(
                self._comb_l[i], self._zi_l[i], mono, feedback, b_damp, a_damp)
            old_r, self._zi_r[i] = _comb_block(
                self._comb_r[i], self._zi_r[i], mono, feedback, b_damp, a_damp)
            rev_l += old_l
            rev_r += old_r

        # 4 series allpass diffusers (vectorised via dual delay-line trick).
        # y[n] = -g*x[n] + x[n-M] + g*y[n-M]
        # With delay M > block_size, x[n-M] and y[n-M] come from previous
        # blocks → all three terms are known upfront → pure NumPy arithmetic.
        g = self._G_AP
        for i in range(4):
            x_delayed_l = self._ap_x_l[i].read(n)   # input M steps ago
            y_delayed_l = self._ap_l[i].read(n)      # output M steps ago
            new_y_l     = (-g * rev_l + x_delayed_l + g * y_delayed_l).astype(np.float32)
            self._ap_x_l[i].write(rev_l)
            self._ap_l[i].write(new_y_l)
            rev_l = new_y_l

            x_delayed_r = self._ap_x_r[i].read(n)
            y_delayed_r = self._ap_r[i].read(n)
            new_y_r     = (-g * rev_r + x_delayed_r + g * y_delayed_r).astype(np.float32)
            self._ap_x_r[i].write(rev_r)
            self._ap_r[i].write(new_y_r)
            rev_r = new_y_r

        # Cross-mix for stereo width, then add to dry signal.
        out_l = left  + (rev_l * wet1 + rev_r * wet2).astype(np.float32)
        out_r = right + (rev_r * wet1 + rev_l * wet2).astype(np.float32)
        return out_l, out_r


# ── Chorus ────────────────────────────────────────────────────────────────────

class _Chorus:
    """
    LFO-modulated stereo delay (chorus / flanger effect).

    Strategy: read-then-write.  All n read positions for the current block
    are computed upfront from the buffer state *before* the block is written.
    Because center_delay (25 ms ≈ 1103 samples) > block_size (1024), every
    read position lies strictly before the write range — no feedback loop,
    no per-sample Python iteration required.
    """

    _CENTER_MS = 25.0        # centre of the LFO modulation in milliseconds
    _BUF_MS    = 150.0       # pre-allocated delay buffer length in milliseconds

    def __init__(self, sr: int = 44100) -> None:
        self._sr  = sr
        buf_len   = int(self._BUF_MS * sr / 1000)
        self._buf_l   = np.zeros(buf_len, dtype=np.float32)
        self._buf_r   = np.zeros(buf_len, dtype=np.float32)
        self._write_ptr = 0
        self._lfo_phase = 0.0   # LFO phase in radians, persists across blocks

    def process(self, left: np.ndarray, right: np.ndarray, chain) -> tuple:
        speed    = float(chain.chorus_speed)    # Hz
        depth_ms = float(chain.chorus_depth)    # ms
        level    = float(chain.chorus_level)    # 0–1 wet level

        sr       = self._sr
        n        = len(left)
        buf_len  = len(self._buf_l)
        ptr      = self._write_ptr

        center   = int(self._CENTER_MS * sr / 1000)
        depth    = depth_ms * sr / 1000.0       # fractional sample depth

        # Advance LFO phase for all n samples at once.
        step    = 2.0 * math.pi * speed / sr
        phases  = self._lfo_phase + np.arange(n, dtype=np.float64) * step
        self._lfo_phase = float((self._lfo_phase + n * step) % (2.0 * math.pi))

        # Fractional delay per sample (centre ± depth).
        delay_f = center + depth * np.sin(phases)   # float64, (n,)
        delay_i = delay_f.astype(np.int64)
        frac    = (delay_f - delay_i).astype(np.float32)

        # Read positions: sample s reads from ptr+s minus its delay.
        # Because center > block_size, all reads come from before this block.
        idx0 = (ptr + np.arange(n, dtype=np.int64) - delay_i)     % buf_len
        idx1 = (ptr + np.arange(n, dtype=np.int64) - delay_i - 1) % buf_len

        # Linear interpolation between adjacent delay-line samples.
        chorus_l = self._buf_l[idx0] * (1.0 - frac) + self._buf_l[idx1] * frac
        chorus_r = self._buf_r[idx0] * (1.0 - frac) + self._buf_r[idx1] * frac

        # Write the input block to the delay line (after reading).
        if ptr + n <= buf_len:
            self._buf_l[ptr:ptr + n] = left
            self._buf_r[ptr:ptr + n] = right
        else:
            n1 = buf_len - ptr
            self._buf_l[ptr:] = left[:n1];  self._buf_l[:n - n1] = left[n1:]
            self._buf_r[ptr:] = right[:n1]; self._buf_r[:n - n1] = right[n1:]
        self._write_ptr = (ptr + n) % buf_len

        dry = 1.0 - level
        return (left  * dry + chorus_l * level).astype(np.float32), \
               (right * dry + chorus_r * level).astype(np.float32)


# ── Main processor ────────────────────────────────────────────────────────────

class RtEffectProcessor:
    """
    Applies EQ, Reverb, and Chorus to a rendered stereo buffer.

    One instance is held by each real-time player channel (SFZ, DS, or WAV).
    set_chain() is called from the GUI thread whenever the user adjusts any
    effect knob; process() is called from the audio callback thread on every
    block.  Thread safety is ensured by a lightweight lock that only protects
    the chain reference swap.
    """

    def __init__(self, sr: int = SAMPLE_RATE) -> None:
        self._sr    = sr
        self._chain = None
        self._lock  = threading.Lock()

        self._eq     = _EQ(sr)
        self._reverb = _Reverb(sr)
        self._chorus = _Chorus(sr)

        # Remember last EQ key so we only rebuild the SOS cascade when needed.
        self._last_eq_key: Optional[tuple] = None

    def set_chain(self, chain) -> None:
        """
        Update the effect-chain reference.  Called from the GUI (main) thread.

        The EQ SOS is rebuilt immediately if the EQ parameters differ from the
        previous call; Reverb and Chorus read their parameters on every block.
        """
        with self._lock:
            self._chain = chain
            if chain is not None and chain.eq_enabled:
                # Only rebuild (and reset filter state) if the EQ values changed.
                eq_key = (chain.eq_32, chain.eq_250, chain.eq_1k,
                          chain.eq_4k, chain.eq_16k)
                if eq_key != self._last_eq_key:
                    self._eq.update(chain)
                    self._last_eq_key = eq_key

    def process(self, left: np.ndarray, right: np.ndarray) -> tuple:
        """
        Apply all enabled effects to (left, right) float32 arrays.
        Called from the GlobalAudioMixer audio callback — keep allocations low.
        """
        # Grab the chain reference outside the lock to minimise hold time.
        with self._lock:
            chain = self._chain

        if chain is None:
            return left, right

        try:
            if chain.eq_enabled:
                left, right = self._eq.process(left, right)
            if chain.reverb_enabled:
                left, right = self._reverb.process(left, right, chain)
            if chain.chorus_enabled:
                left, right = self._chorus.process(left, right, chain)
        except Exception:
            # Never let an effect error crash the audio callback.
            pass

        return left, right
