"""
wav_realtime_player.py -- Per-channel handle for WAV instrument tracks.
========================================================================
WavChannelHandle is the lightweight per-channel object stored in
AudioEngine._wav_players.  It delegates all note events to the shared
WavInstrumentEngine so the AudioEngine routing code (note_on / note_off)
requires no changes — same interface as DsRealTimePlayer / SfzRealTimePlayer.

The heavy lifting (sample loading, mixing, rendering) lives in
wav_instrument_engine.py which is registered with GlobalAudioMixer.
"""

from __future__ import annotations

from .wav_instrument_engine import WavInstrumentEngine   # noqa: F401 — re-exported


class WavChannelHandle:
    """
    Thin per-channel façade stored in AudioEngine._wav_players.

    Keeps the same note_on / note_off / stop interface as DsRealTimePlayer
    and SfzRealTimePlayer so AudioEngine can route to any instrument type
    uniformly without knowing which backend is active.
    """

    def __init__(self, engine: WavInstrumentEngine, channel: int) -> None:
        # Reference to the shared engine that owns the PythonSampler for this channel.
        self._engine  = engine
        self._channel = channel

    def note_on(self, pitch: int, velocity: int = 100) -> None:
        """Forward a note-on event to the shared engine for this channel."""
        self._engine.note_on(self._channel, pitch, velocity)

    def note_off(self, pitch: int) -> None:
        """Forward a note-off (release) event to the shared engine."""
        self._engine.note_off(self._channel, pitch)

    def set_gain(self, gain: float) -> None:
        """Forward a gain change to the shared engine for this channel."""
        self._engine.set_gain(self._channel, gain)

    def set_pan(self, pan: float) -> None:
        """Forward a pan change to the shared engine for this channel."""
        self._engine.set_pan(self._channel, pan)

    def set_effect_chain(self, chain) -> None:
        """Forward an EffectChain to the shared engine for this channel."""
        self._engine.set_effect_chain(self._channel, chain)

    def stop(self) -> None:
        """Remove this channel from the shared engine (stream keeps running)."""
        self._engine.remove_channel(self._channel)
