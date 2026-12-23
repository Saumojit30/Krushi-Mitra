"""
Tests for per-turn latency measurement (src/latency.py).

Uses the real LiveKit SDK metrics models so a field rename in the SDK
fails here instead of silently producing empty summaries on a live call.
"""

from livekit.agents.metrics import EOUMetrics, LLMMetrics, TTSMetrics

from latency import LatencyCollector, attach_latency_collector


def eou(speech_id, delay=0.35, transcription=0.05):
    return EOUMetrics(
        timestamp=0.0,
        end_of_utterance_delay=delay,
        transcription_delay=transcription,
        on_user_turn_completed_delay=0.0,
        speech_id=speech_id,
    )


def llm(speech_id, ttft=0.25, cancelled=False):
    return LLMMetrics(
        label="groq",
        request_id="r1",
        timestamp=0.0,
        duration=1.0,
        ttft=ttft,
        cancelled=cancelled,
        completion_tokens=10,
        prompt_tokens=100,
        prompt_cached_tokens=0,
        total_tokens=110,
        tokens_per_second=50.0,
        speech_id=speech_id,
    )


def tts(speech_id, ttfb=0.15, cancelled=False):
    return TTSMetrics(
        label="murf",
        request_id="r1",
        timestamp=0.0,
        ttfb=ttfb,
        duration=1.0,
        audio_duration=1.0,
        cancelled=cancelled,
        characters_count=10,
        streamed=True,
        speech_id=speech_id,
    )


class TestLatencyCollector:
    def test_turn_estimate_sums_components(self):
        c = LatencyCollector()
        c.record(eou("s1", delay=0.35))
        c.record(llm("s1", ttft=0.25))
        c.record(tts("s1", ttfb=0.15))
        assert c.turn_estimates_ms() == [750.0]

    def test_tool_followup_llm_call_does_not_replace_first(self):
        c = LatencyCollector()
        c.record(eou("s1"))
        c.record(llm("s1", ttft=0.20))
        c.record(llm("s1", ttft=0.90))  # after tool result
        c.record(tts("s1"))
        summary = c.summary()
        assert summary["llm_ttft"]["n"] == 2
        # Turn estimate uses the first LLM call: 350 + 200 + 150
        assert c.turn_estimates_ms() == [700.0]

    def test_cancelled_metrics_ignored(self):
        c = LatencyCollector()
        c.record(llm("s1", cancelled=True))
        c.record(tts("s1", cancelled=True))
        summary = c.summary()
        assert summary["llm_ttft"] == {"n": 0, "p50_ms": None, "p95_ms": None}
        assert summary["tts_ttfb"]["n"] == 0

    def test_incomplete_turn_excluded_from_estimate(self):
        c = LatencyCollector()
        c.record(eou("s1"))
        c.record(llm("s1"))
        assert c.turn_estimates_ms() == []
        assert c.summary()["eou_delay"]["n"] == 1

    def test_percentiles_nearest_rank(self):
        c = LatencyCollector()
        for i in range(1, 21):  # ttft 100ms .. 2000ms
            c.record(llm(f"s{i}", ttft=i / 10))
        stats = c.summary()["llm_ttft"]
        assert stats["n"] == 20
        assert stats["p50_ms"] == 1000.0
        assert stats["p95_ms"] == 1900.0

    def test_empty_summary(self):
        summary = LatencyCollector().summary()
        assert summary["turn_ttfa_estimate"]["n"] == 0
        assert summary["turn_ttfa_estimate"]["p50_ms"] is None


class FakeSession:
    def __init__(self):
        self.handlers = {}

    def on(self, event):
        def register(fn):
            self.handlers[event] = fn
            return fn

        return register


class FakeEvent:
    def __init__(self, metrics):
        self.metrics = metrics


class TestAttach:
    def test_attach_wires_metrics_and_close(self, caplog):
        session = FakeSession()
        collector = attach_latency_collector(session)
        assert set(session.handlers) == {"metrics_collected", "close"}

        session.handlers["metrics_collected"](FakeEvent(eou("s1")))
        session.handlers["metrics_collected"](FakeEvent(llm("s1")))
        session.handlers["metrics_collected"](FakeEvent(tts("s1")))
        assert collector.turn_estimates_ms() == [750.0]

        with caplog.at_level("INFO", logger="krushi_mitra.latency"):
            session.handlers["close"](FakeEvent(None))
        assert "LATENCY_SUMMARY" in caplog.text
        assert "turn_ttfa_estimate" in caplog.text
