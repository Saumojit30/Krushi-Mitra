"""
Krushi Mitra — per-turn latency measurement.

Wires LiveKit Agents' built-in ``metrics_collected`` session events into a
per-call summary: end-of-utterance delay, LLM time-to-first-token and TTS
time-to-first-byte, each reported as p50/p95 across the turns of one call,
plus an estimated end-to-end time-to-first-audio per turn.

The turn estimate is ``eou_delay + first llm ttft + first tts ttfb`` for the
same ``speech_id``. With preemptive generation the LLM may start before the
end-of-utterance delay fully elapses, so the sum is an upper-bound estimate
of perceived latency, not an exact wall-clock measurement. Component numbers
are measured directly by the SDK.
"""

import logging
import math
from typing import Any, Optional

logger = logging.getLogger("krushi_mitra.latency")


def _percentile(values: list[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile; None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


class LatencyCollector:
    """Collects LiveKit metrics events for one call and summarises them."""

    def __init__(self) -> None:
        self._eou_ms: list[float] = []
        self._transcription_ms: list[float] = []
        self._llm_ttft_ms: list[float] = []
        self._tts_ttfb_ms: list[float] = []
        # speech_id -> partial turn components, for the TTFA estimate
        self._turns: dict[str, dict[str, float]] = {}

    def record(self, metrics: Any) -> None:
        """Record one SDK metrics object (duck-typed on its ``type``)."""
        kind = getattr(metrics, "type", None)
        speech_id = getattr(metrics, "speech_id", None)

        if kind == "eou_metrics":
            eou = metrics.end_of_utterance_delay * 1000
            self._eou_ms.append(eou)
            self._transcription_ms.append(metrics.transcription_delay * 1000)
            if speech_id:
                self._turns.setdefault(speech_id, {})["eou"] = eou
        elif kind == "llm_metrics":
            if getattr(metrics, "cancelled", False):
                return
            ttft = metrics.ttft * 1000
            self._llm_ttft_ms.append(ttft)
            if speech_id:
                # First LLM call of the turn drives time-to-first-audio;
                # later calls are tool-result follow-ups.
                self._turns.setdefault(speech_id, {}).setdefault("llm", ttft)
        elif kind == "tts_metrics":
            if getattr(metrics, "cancelled", False):
                return
            ttfb = metrics.ttfb * 1000
            self._tts_ttfb_ms.append(ttfb)
            if speech_id:
                self._turns.setdefault(speech_id, {}).setdefault("tts", ttfb)
        # stt/vad/realtime metrics carry no per-turn latency we report.

    def turn_estimates_ms(self) -> list[float]:
        """Estimated time-to-first-audio for turns with all 3 components."""
        return [
            parts["eou"] + parts["llm"] + parts["tts"]
            for parts in self._turns.values()
            if {"eou", "llm", "tts"} <= parts.keys()
        ]

    def summary(self) -> dict[str, Any]:
        def stats(values: list[float]) -> dict[str, Any]:
            return {
                "n": len(values),
                "p50_ms": _round(_percentile(values, 50)),
                "p95_ms": _round(_percentile(values, 95)),
            }

        return {
            "eou_delay": stats(self._eou_ms),
            "transcription_delay": stats(self._transcription_ms),
            "llm_ttft": stats(self._llm_ttft_ms),
            "tts_ttfb": stats(self._tts_ttfb_ms),
            "turn_ttfa_estimate": stats(self.turn_estimates_ms()),
        }

    def log_summary(self) -> dict[str, Any]:
        """Log one grep-able summary line; returns the summary dict."""
        summary = self.summary()
        logger.info("LATENCY_SUMMARY %s", summary)
        return summary


def _round(value: Optional[float]) -> Optional[float]:
    return round(value, 1) if value is not None else None


def attach_latency_collector(session: Any) -> LatencyCollector:
    """Subscribe a collector to a session's metrics and close events.

    Logs ``LATENCY_SUMMARY {...}`` when the session closes, so one real call
    produces the p50/p95 numbers published in the README.
    """
    collector = LatencyCollector()

    @session.on("metrics_collected")
    def _on_metrics(event: Any) -> None:
        collector.record(event.metrics)

    @session.on("close")
    def _on_close(event: Any) -> None:
        collector.log_summary()

    return collector
