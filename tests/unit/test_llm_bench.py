"""Unit tests for the LLM benchmark harness stats (scripts/benchmark)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "benchmark"))

import argparse
import io
import json
import urllib.error

import llm_bench
import pytest
from llm_bench import (
    RequestResult,
    Shape,
    aggregate,
    cache_hit_rate,
    calibrate_words,
    cost_per_mtok,
    describe_error,
    finish_level,
    meets_slo,
    parse_concurrency,
    parse_shapes,
    percentile,
    request_headers,
    requests_for,
    synthetic_prompt,
    to_markdown,
)


def sse(*chunks: dict, done: bool = True) -> io.BytesIO:
    """A streamed chat-completion body as vLLM sends it."""
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    if done:
        lines.append("data: [DONE]\n\n")
    return io.BytesIO("".join(lines).encode())


def content(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}}]}


def usage(prompt_tokens: int, completion_tokens: int) -> dict:
    return {
        "choices": [],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def serve(monkeypatch: pytest.MonkeyPatch, body: io.BytesIO) -> dict:
    """Make urlopen return `body`; the returned dict records the request sent."""
    seen: dict = {}

    def fake_urlopen(req, timeout):
        seen["auth"] = req.get_header("Authorization")
        seen["payload"] = json.loads(req.data)
        return body

    monkeypatch.setattr(llm_bench.urllib.request, "urlopen", fake_urlopen)
    return seen


class TestPercentile:
    def test_empty_is_zero(self):
        assert percentile([], 95) == 0.0

    def test_single_value(self):
        assert percentile([2.5], 50) == 2.5
        assert percentile([2.5], 95) == 2.5

    def test_p50_is_the_median_for_an_even_count(self):
        assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5

    def test_interpolates_between_ranks(self):
        # 24 samples 1..24: p95 sits 0.85 of the way from the 22nd to the 23rd.
        assert percentile([float(i) for i in range(1, 25)], 95) == pytest.approx(22.85)

    def test_p50_and_p95_ordering(self):
        values = [float(i) for i in range(1, 101)]
        assert percentile(values, 50) <= percentile(values, 95)
        assert percentile(values, 95) >= 90.0


class TestAggregate:
    def test_errors_counted_and_excluded_from_stats(self):
        results = [
            RequestResult(ttft_s=0.1, total_s=1.0, output_tokens=100, ok=True),
            RequestResult(ttft_s=0.0, total_s=5.0, output_tokens=0, ok=False, error="boom"),
        ]
        agg = aggregate(results, wall_s=5.0)
        assert agg["ok"] == 1
        assert agg["errors"] == 1
        assert agg["total_output_tokens"] == 100
        assert agg["aggregate_tokens_per_s"] == 20.0

    def test_zero_wall_clock_is_safe(self):
        agg = aggregate([], wall_s=0.0)
        assert agg["aggregate_tokens_per_s"] == 0.0


class TestCostPerMtok:
    def test_basic_math(self):
        # 1000 tok/s = 3.6M tok/hr; at $0.72/hr -> $0.20/Mtok
        assert cost_per_mtok(1000.0, 0.72) == 0.2

    def test_zero_throughput_is_safe(self):
        assert cost_per_mtok(0.0, 0.77) == 0.0


class TestMarkdown:
    def test_report_renders_all_levels(self):
        run = {
            "model": "qwen25-7b",
            "base_url": "http://localhost:8080",
            "max_tokens": 256,
            "requests_per_level": 24,
            "gpu": "g5.xlarge (A10G 24GB)",
            "gpu_hourly_usd": 0.77,
            "date": "2026-07-14",
            "levels": [
                {
                    "concurrency": 1,
                    "ok": 24,
                    "errors": 0,
                    "ttft_p50_s": 0.09,
                    "ttft_p95_s": 0.15,
                    "latency_p50_s": 3.1,
                    "latency_p95_s": 3.4,
                    "per_request_tokens_per_s_median": 82.0,
                    "aggregate_tokens_per_s": 80.5,
                    "cost_per_mtok_usd": 2.657,
                }
            ],
        }
        md = to_markdown(run)
        assert "qwen25-7b" in md
        assert "| 1 | 24/0 |" in md
        assert "$/Mtok" in md


class TestRequestHeaders:
    def test_no_key_sends_no_authorization(self):
        assert request_headers(None) == {"Content-Type": "application/json"}
        assert "Authorization" not in request_headers("")

    def test_key_sends_bearer_token(self):
        assert request_headers("s3cret")["Authorization"] == "Bearer s3cret"

    def test_one_request_sends_the_token(self, monkeypatch):
        seen = serve(monkeypatch, sse(content("hi"), usage(9, 3)))
        result = llm_bench.one_request("http://x", "m", "hi", 8, api_key="s3cret")
        assert seen["auth"] == "Bearer s3cret"
        assert result.ok and result.output_tokens == 3 and result.prompt_tokens == 9


class TestOneRequest:
    def test_ignore_eos_is_sent_only_when_asked(self, monkeypatch):
        seen = serve(monkeypatch, sse(content("a"), usage(5, 8)))
        assert llm_bench.one_request("http://x", "m", "p", 8, ignore_eos=True).ok
        assert seen["payload"]["ignore_eos"] is True
        seen = serve(monkeypatch, sse(content("a"), usage(5, 8)))
        llm_bench.one_request("http://x", "m", "p", 8)
        assert "ignore_eos" not in seen["payload"]

    def test_role_only_first_chunk_is_not_the_first_token(self, monkeypatch):
        role = {"choices": [{"delta": {"role": "assistant", "content": ""}}]}
        serve(monkeypatch, sse(role, content("a"), usage(5, 2)))
        result = llm_bench.one_request("http://x", "m", "p", 8)
        assert result.ok and 0 < result.ttft_s <= result.total_s

    def test_error_chunk_on_a_200_stream_is_a_failure(self, monkeypatch):
        serve(monkeypatch, sse(content("a"), {"error": {"message": "CUDA out of memory"}}))
        result = llm_bench.one_request("http://x", "m", "p", 8)
        assert not result.ok and "CUDA out of memory" in result.error
        assert not meets_slo(result, 10.0, 10.0)

    def test_stream_without_usage_is_a_failure(self, monkeypatch):
        serve(monkeypatch, sse(content("a"), done=False))
        result = llm_bench.one_request("http://x", "m", "p", 8)
        assert not result.ok and "usage" in result.error

    def test_zero_output_tokens_is_a_failure(self, monkeypatch):
        serve(monkeypatch, sse(usage(5, 0)))
        assert not llm_bench.one_request("http://x", "m", "p", 8).ok

    def test_short_reply_under_ignore_eos_is_a_failure(self, monkeypatch):
        serve(monkeypatch, sse(content("a"), usage(5, 6)))
        result = llm_bench.one_request("http://x", "m", "p", 8, ignore_eos=True)
        assert not result.ok and result.error == "expected 8 output tokens, got 6"

    def test_http_error_keeps_the_servers_message(self, monkeypatch):
        def refuse(req, timeout):
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"message": "context too long"}')
            )

        monkeypatch.setattr(llm_bench.urllib.request, "urlopen", refuse)
        result = llm_bench.one_request("http://x", "m", "p", 8)
        assert not result.ok
        assert (
            result.error.startswith("HTTP 400 Bad Request") and "context too long" in result.error
        )


class TestLoadShape:
    @pytest.mark.parametrize(
        "concurrency, requested, expected",
        [(1, 24, 24), (4, 24, 24), (8, 24, 24), (16, 24, 48), (16, 100, 112), (32, 1, 96)],
    )
    def test_levels_send_whole_rounds_and_at_least_three(self, concurrency, requested, expected):
        n = requests_for(concurrency, requested)
        assert n == expected
        assert n % concurrency == 0 and n >= 3 * concurrency and n >= requested

    def test_concurrency_list(self):
        assert parse_concurrency("1, 4,16") == [1, 4, 16]

    @pytest.mark.parametrize("spec", ["0", "1,,4", "a", "-2", ""])
    def test_bad_concurrency_is_rejected(self, spec):
        with pytest.raises(ValueError, match="positive integer"):
            parse_concurrency(spec)


class TestPrefixCache:
    METRICS = (
        "# HELP vllm:prefix_cache_queries_total Prefix cache queries.\n"
        'vllm:prefix_cache_queries_total{engine="0",model_name="m"} 1000.0\n'
        'vllm:prefix_cache_hits_total{engine="0",model_name="m"} 250.0\n'
        'vllm:prefix_cache_hits_created{engine="0",model_name="m"} 1.7e+09\n'
    )

    def test_counters_are_read_from_metrics(self, monkeypatch):
        monkeypatch.setattr(
            llm_bench.urllib.request,
            "urlopen",
            lambda url, timeout: io.BytesIO(self.METRICS.encode()),
        )
        assert llm_bench.prefix_cache_counters("http://x") == {"hits": 250.0, "queries": 1000.0}

    def test_an_endpoint_without_the_counters_gives_none(self, monkeypatch):
        monkeypatch.setattr(
            llm_bench.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"up 1\n")
        )
        assert llm_bench.prefix_cache_counters("http://x") is None

    def test_hit_rate_is_the_share_of_prompt_tokens_between_readings(self):
        before = {"hits": 250.0, "queries": 1000.0}
        after = {"hits": 310.0, "queries": 3000.0}
        assert cache_hit_rate(before, after) == 0.03

    def test_hit_rate_is_unknown_without_readings_or_traffic(self):
        reading = {"hits": 1.0, "queries": 2.0}
        assert cache_hit_rate(None, reading) is None
        assert cache_hit_rate(reading, reading) is None


class TestErrors:
    def test_describe_error_reads_the_http_body(self):
        err = urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, io.BytesIO(b"bad key"))
        assert describe_error(err) == "HTTP 401 Unauthorized: bad key"

    def test_describe_error_falls_back_to_the_exception_text(self):
        assert describe_error(TimeoutError("timed out")) == "timed out"

    def test_a_shape_larger_than_the_context_stops_the_run(self):
        with pytest.raises(SystemExit, match="does not fit the model's context of 8192"):
            llm_bench.prepare_shape("http://x", "m", Shape(8000, 256), None, 8192, 1, True)

    def test_a_failed_calibration_stops_the_run_with_the_reason(self, monkeypatch):
        def unauthorised(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        monkeypatch.setattr(llm_bench.urllib.request, "urlopen", unauthorised)
        with pytest.raises(SystemExit, match="shape 128:64: could not size the prompt.*401"):
            llm_bench.prepare_shape("http://x", "m", Shape(128, 64), None, None, 1, True)

    def test_a_failed_warmup_stops_the_run(self, monkeypatch):
        monkeypatch.setattr(llm_bench, "calibrate_words", lambda *a, **k: (90, 128))
        monkeypatch.setattr(
            llm_bench,
            "one_request",
            lambda *a, **k: RequestResult(0.0, 0.1, 0, ok=False, error="HTTP 400 Bad Request"),
        )
        with pytest.raises(SystemExit, match="warm-up request failed: HTTP 400"):
            llm_bench.prepare_shape("http://x", "m", Shape(128, 64), None, None, 1, True)


class TestShapes:
    def test_parses_input_and_output_lengths(self):
        assert parse_shapes("128:128, 2048:256") == [Shape(128, 128), Shape(2048, 256)]

    @pytest.mark.parametrize("spec", ["128", "128x64", "0:64", "128:-1", "a:b", "128:64,"])
    def test_rejects_malformed_shapes(self, spec):
        with pytest.raises(ValueError, match="ISL:OSL"):
            parse_shapes(spec)

    def test_the_tag_is_the_first_thing_in_the_prompt(self):
        a = synthetic_prompt(50, "0123456789ab")
        b = synthetic_prompt(50, "ba9876543210")
        assert a.startswith("0123456789ab ") and b.startswith("ba9876543210 ")
        # Everything after the tag is identical, so the tag has to come first
        # for two prompts to share no user text.
        assert a[13:] == b[13:]

    def test_tags_are_random_and_fixed_width(self):
        tags = {llm_bench.new_tag() for _ in range(50)}
        assert len(tags) == 50
        assert {len(t) for t in tags} == {12}

    def test_prompt_length_follows_the_word_count(self):
        short = synthetic_prompt(10, "t").split()
        long = synthetic_prompt(400, "t").split()
        assert len(long) - len(short) == 390


class TestCalibration:
    @staticmethod
    def _counter(tokens_per_word: float, overhead: int):
        calls = []

        def count(base_url, model, prompt, api_key=None):
            calls.append(prompt)
            filler = prompt.split(" ", 1)[1].split("\n\n")[0].split()
            return int(len(filler) * tokens_per_word) + overhead

        return count, calls

    @pytest.mark.parametrize("target", [128, 512, 2048])
    def test_converges_on_the_target(self, monkeypatch, target):
        count, calls = self._counter(tokens_per_word=1.31, overhead=34)
        monkeypatch.setattr(llm_bench, "count_prompt_tokens", count)
        words, measured = calibrate_words("http://x", "m", target)
        assert abs(measured - target) <= max(1, int(target * 0.02))
        assert len(calls) <= 6

    def test_returned_token_count_belongs_to_the_returned_word_count(self, monkeypatch):
        # A counter that never lands inside the tolerance: the probes run out.
        count, calls = self._counter(tokens_per_word=7.0, overhead=3)
        monkeypatch.setattr(llm_bench, "count_prompt_tokens", count)
        words, measured = calibrate_words("http://x", "m", 64, tolerance=0.0, max_probes=3)
        assert measured == int(words * 7.0) + 3
        assert len(calls) == 3

    def test_every_probe_uses_a_fresh_tag(self, monkeypatch):
        count, calls = self._counter(tokens_per_word=1.31, overhead=34)
        monkeypatch.setattr(llm_bench, "count_prompt_tokens", count)
        calibrate_words("http://x", "m", 2048)
        tags = [prompt.split(" ", 1)[0] for prompt in calls]
        assert len(calls) > 1 and len(set(tags)) == len(tags)

    def test_target_below_the_template_overhead_reports_what_it_got(self, monkeypatch):
        count, _ = self._counter(tokens_per_word=1.0, overhead=40)
        monkeypatch.setattr(llm_bench, "count_prompt_tokens", count)
        words, measured = calibrate_words("http://x", "m", 16)
        assert words == 1
        assert measured == 41

    def test_count_prompt_tokens_reads_usage(self, monkeypatch):
        body = io.BytesIO(b'{"usage": {"prompt_tokens": 137, "completion_tokens": 1}}')
        seen = serve(monkeypatch, body)
        assert llm_bench.count_prompt_tokens("http://x", "m", "hello", "s3cret") == 137
        assert seen["payload"]["max_tokens"] == 1 and "stream" not in seen["payload"]
        assert seen["auth"] == "Bearer s3cret"

    def test_count_prompt_tokens_fails_without_usage(self, monkeypatch):
        serve(monkeypatch, io.BytesIO(b"{}"))
        with pytest.raises(RuntimeError, match="prompt_tokens"):
            llm_bench.count_prompt_tokens("http://x", "m", "hello")


class TestTpotAndGoodput:
    def test_tpot_excludes_the_first_token(self):
        r = RequestResult(ttft_s=0.5, total_s=2.5, output_tokens=101, ok=True)
        assert r.tpot_s == pytest.approx(0.02)

    def test_tpot_is_undefined_for_one_token_or_a_failure(self):
        assert RequestResult(ttft_s=0.5, total_s=0.5, output_tokens=1, ok=True).tpot_s is None
        assert RequestResult(ttft_s=0.0, total_s=1.0, output_tokens=0, ok=False).tpot_s is None

    def test_meets_slo_needs_both_targets(self):
        fast = RequestResult(ttft_s=0.2, total_s=1.2, output_tokens=101, ok=True)
        slow_first = RequestResult(ttft_s=1.5, total_s=2.5, output_tokens=101, ok=True)
        slow_stream = RequestResult(ttft_s=0.2, total_s=30.2, output_tokens=101, ok=True)
        failed = RequestResult(ttft_s=0.0, total_s=0.1, output_tokens=0, ok=False)
        assert meets_slo(fast, 1.0, 0.1)
        assert not meets_slo(slow_first, 1.0, 0.1)
        assert not meets_slo(slow_stream, 1.0, 0.1)
        assert not meets_slo(failed, 1.0, 0.1)

    def test_aggregate_reports_input_tokens_tpot_and_goodput(self):
        results = [
            RequestResult(ttft_s=0.2, total_s=1.2, output_tokens=101, ok=True, prompt_tokens=500),
            RequestResult(ttft_s=2.0, total_s=3.0, output_tokens=101, ok=True, prompt_tokens=500),
            RequestResult(ttft_s=0.0, total_s=4.0, output_tokens=0, ok=False, error="boom"),
        ]
        agg = aggregate(results, wall_s=4.0, slo_ttft_s=1.0, slo_tpot_s=0.1)
        assert agg["total_input_tokens"] == 1000
        assert agg["aggregate_input_tokens_per_s"] == 250.0
        assert agg["mean_input_tokens"] == 500.0
        assert agg["tpot_p50_ms"] == 10.0
        assert agg["requests_per_s"] == 0.5
        # One of three requests met both targets, over 4 seconds.
        assert agg["goodput_requests_per_s"] == 0.25
        assert agg["slo_attainment"] == 0.333

    def test_goodput_is_absent_without_targets(self):
        agg = aggregate([RequestResult(ttft_s=0.1, total_s=1.0, output_tokens=10, ok=True)], 1.0)
        assert "goodput_requests_per_s" not in agg


class TestCostWithInputTokens:
    def test_blended_price_counts_input_and_output(self):
        level = {"aggregate_tokens_per_s": 250.0, "aggregate_input_tokens_per_s": 750.0}
        finish_level(level, gpu_hourly_usd=0.72)
        # 250 tok/s out = 0.9M/hr -> $0.80; 1000 tok/s in+out = 3.6M/hr -> $0.20
        assert level["cost_per_mtok_usd"] == 0.8
        assert level["cost_per_mtok_blended_usd"] == 0.2

    def test_a_level_with_no_successes_has_no_price(self):
        failed = [RequestResult(0.0, 1.0, 0, ok=False, error="HTTP 400")] * 3
        level = finish_level(aggregate(failed, 3.0, 1.0, 0.1), gpu_hourly_usd=0.77)
        assert level["cost_per_mtok_usd"] is None
        assert level["cost_per_mtok_blended_usd"] is None
        level["concurrency"] = 4
        run = {
            "model": "m",
            "base_url": "http://x",
            "max_tokens": 256,
            "requests_per_level": 24,
            "gpu": "g5.xlarge",
            "gpu_hourly_usd": 0.77,
            "date": "2026-11-28",
            "levels": [level],
        }
        row = to_markdown(run).strip().splitlines()[-1]
        assert row.startswith("| 4 | 0/3 |") and row.endswith("| - | - |")


class TestSweepMarkdown:
    def test_sweep_table_has_shape_columns_and_measured_lengths(self):
        level = {
            "concurrency": 8,
            "ok": 24,
            "errors": 0,
            "ttft_p50_s": 0.21,
            "ttft_p95_s": 0.4,
            "tpot_p50_ms": 18.2,
            "tpot_p95_ms": 22.0,
            "latency_p50_s": 4.9,
            "latency_p95_s": 5.3,
            "per_request_tokens_per_s_median": 52.0,
            "aggregate_tokens_per_s": 400.0,
            "aggregate_input_tokens_per_s": 800.0,
            "goodput_requests_per_s": 1.5,
            "mean_input_tokens": 514.0,
            "mean_output_tokens": 256.0,
            "input_len": 512,
            "output_len": 256,
            "cost_per_mtok_usd": 0.535,
            "cost_per_mtok_blended_usd": 0.178,
            "requests_per_s": 1.6,
            "prefix_cache_hit_rate": 0.0312,
        }
        run = {
            "model": "qwen25-7b",
            "base_url": "http://localhost:8080",
            "max_tokens": 256,
            "requests_per_level": 24,
            "gpu": "g5.xlarge (A10G 24GB)",
            "gpu_hourly_usd": 0.77,
            "date": "2026-11-28",
            "ignore_eos": True,
            "slo": {"ttft_ms": 1000.0, "tpot_ms": 100.0},
            "health_rtt_ms": 4.2,
            "levels": [level],
        }
        md = to_markdown(run)
        header, divider, row = md.strip().splitlines()[-3:]
        assert header.startswith("| ISL | OSL | conc |")
        assert header.count("|") == divider.count("|") == row.count("|")
        assert row.startswith("| 514 | 256 | 8 | 24/0 |")
        assert "$/Mtok blended" in header and row.rstrip(" |").endswith("0.178")
        assert "| 1.5 | 3.1% |" in row
        assert "GET /health round trip 4.2 ms" in md
        assert "TTFT <= 1000 ms and TPOT <= 100 ms" in md
        assert "forced with ignore_eos" in md
        assert "max_tokens" not in md

    def test_sweep_table_without_targets_or_cache_metrics(self):
        level = {
            "concurrency": 1,
            "ok": 3,
            "errors": 0,
            "ttft_p50_s": 0.2,
            "ttft_p95_s": 0.3,
            "latency_p50_s": 1.0,
            "latency_p95_s": 1.1,
            "per_request_tokens_per_s_median": 60.0,
            "aggregate_tokens_per_s": 60.0,
            "prefix_cache_hit_rate": None,
            "input_len": 128,
            "output_len": 64,
            "cost_per_mtok_usd": 3.565,
        }
        run = {
            "model": "m",
            "base_url": "http://x",
            "max_tokens": 256,
            "requests_per_level": 3,
            "gpu": "g5.xlarge",
            "gpu_hourly_usd": 0.77,
            "date": "2026-11-28",
            "levels": [level],
        }
        header, divider, row = to_markdown(run).strip().splitlines()[-3:]
        assert "goodput" not in header and "cache hit" not in header
        assert header.count("|") == divider.count("|") == row.count("|")
        assert row.startswith("| 128 | 64 | 1 | 3/0 | 0.2s | 0.3s | - | - |")


class TestMain:
    def _run(self, monkeypatch, tmp_path, argv):
        sent = []

        def fake_one_request(base_url, model, prompt, max_tokens, api_key=None, ignore_eos=False):
            sent.append({"prompt": prompt, "max_tokens": max_tokens, "ignore_eos": ignore_eos})
            return RequestResult(0.1, 1.1, max_tokens, ok=True, prompt_tokens=130)

        monkeypatch.setattr(llm_bench, "one_request", fake_one_request)
        monkeypatch.setattr(llm_bench, "calibrate_words", lambda *a, **k: (90, 130))
        monkeypatch.setattr(llm_bench, "max_context_tokens", lambda *a, **k: 8192)
        monkeypatch.setattr(llm_bench, "health_round_trip_ms", lambda *a, **k: 3.0)
        monkeypatch.setattr(llm_bench, "prefix_cache_counters", lambda *a, **k: None)
        out = tmp_path / "run.json"
        monkeypatch.setattr(
            "sys.argv",
            ["llm_bench.py", "--base-url", "http://x", "--model", "m", "--output-json", str(out)]
            + argv,
        )
        llm_bench.main()
        return sent, json.loads(out.read_text())

    def test_sweep_sends_unique_prompts_in_whole_rounds_with_ignore_eos(
        self, monkeypatch, tmp_path
    ):
        sent, run = self._run(
            monkeypatch,
            tmp_path,
            ["--shapes", "128:64", "--concurrency", "4,16", "--requests-per-level", "24"],
        )
        timed = sent[1:]  # the first request is the warm-up
        assert [lv["requests"] for lv in run["levels"]] == [24, 48]
        assert len(timed) == 72 and len({r["prompt"] for r in sent}) == 73
        assert all(r["ignore_eos"] and r["max_tokens"] == 64 for r in sent)
        assert run["ignore_eos"] is True and run["shapes"] == ["128:64"]
        assert run["levels"][0]["input_len"] == 128
        assert "cost_per_mtok_blended_usd" in run["levels"][0]

    def test_without_shapes_the_fixed_prompts_cycle_and_eos_is_respected(
        self, monkeypatch, tmp_path
    ):
        sent, run = self._run(monkeypatch, tmp_path, ["--concurrency", "2", "--max-tokens", "32"])
        assert len(sent) == 24 and {r["prompt"] for r in sent} == set(llm_bench.PROMPTS)
        assert not any(r["ignore_eos"] for r in sent)
        assert run["ignore_eos"] is False and "input_len" not in run["levels"][0]

    def test_no_ignore_eos_overrides_the_sweep_default(self, monkeypatch, tmp_path):
        sent, run = self._run(
            monkeypatch, tmp_path, ["--shapes", "128:64", "--concurrency", "1", "--no-ignore-eos"]
        )
        assert run["ignore_eos"] is False and not any(r["ignore_eos"] for r in sent)

    def test_results_survive_a_failure_later_in_the_sweep(self, monkeypatch, tmp_path):
        def calibrate(base_url, model, target, api_key=None):
            if target == 2048:
                raise RuntimeError("could not size the prompt: HTTP 400 Bad Request")
            return 90, 130

        out = tmp_path / "run.json"
        monkeypatch.setattr(
            llm_bench,
            "one_request",
            lambda *a, **k: RequestResult(0.1, 1.1, 64, ok=True, prompt_tokens=130),
        )
        monkeypatch.setattr(llm_bench, "calibrate_words", calibrate)
        monkeypatch.setattr(llm_bench, "max_context_tokens", lambda *a, **k: None)
        monkeypatch.setattr(llm_bench, "health_round_trip_ms", lambda *a, **k: None)
        monkeypatch.setattr(llm_bench, "prefix_cache_counters", lambda *a, **k: None)
        monkeypatch.setattr(
            "sys.argv",
            ["llm_bench.py", "--base-url", "http://x", "--model", "m", "--concurrency", "1,4"]
            + ["--shapes", "128:64,2048:64", "--output-json", str(out)],
        )
        with pytest.raises(SystemExit, match="shape 2048:64: could not size the prompt"):
            llm_bench.main()
        saved = json.loads(out.read_text())
        assert [(lv["input_len"], lv["concurrency"]) for lv in saved["levels"]] == [
            (128, 1),
            (128, 4),
        ]

    def test_a_level_where_everything_fails_stops_the_sweep(self, monkeypatch, tmp_path):
        out = tmp_path / "run.json"
        monkeypatch.setattr(
            llm_bench,
            "one_request",
            lambda *a, **k: RequestResult(0.0, 0.1, 0, ok=False, error="Connection refused"),
        )
        monkeypatch.setattr(llm_bench, "health_round_trip_ms", lambda *a, **k: None)
        monkeypatch.setattr(llm_bench, "prefix_cache_counters", lambda *a, **k: None)
        monkeypatch.setattr(
            "sys.argv",
            ["llm_bench.py", "--base-url", "http://x", "--model", "m", "--concurrency", "1,4"]
            + ["--output-json", str(out)],
        )
        with pytest.raises(SystemExit, match="concurrency 1; stopping.*Connection refused"):
            llm_bench.main()
        saved = json.loads(out.read_text())
        assert len(saved["levels"]) == 1 and saved["levels"][0]["cost_per_mtok_usd"] is None

    def test_a_bad_shape_is_a_usage_error(self, monkeypatch, tmp_path, capsys):
        with pytest.raises(SystemExit) as exit_info:
            self._run(monkeypatch, tmp_path, ["--shapes", "128x64"])
        assert exit_info.value.code == 2
        assert "is not ISL:OSL" in capsys.readouterr().err


class TestEndpointProbes:
    def test_context_length_comes_from_the_models_listing(self, monkeypatch):
        listing = {
            "data": [{"id": "other", "max_model_len": 4096}, {"id": "m", "max_model_len": 8192}]
        }
        seen = {}

        def fake_urlopen(req, timeout):
            seen["url"] = req.full_url
            seen["auth"] = req.get_header("Authorization")
            return io.BytesIO(json.dumps(listing).encode())

        monkeypatch.setattr(llm_bench.urllib.request, "urlopen", fake_urlopen)
        assert llm_bench.max_context_tokens("http://x", "m", "s3cret") == 8192
        assert seen == {"url": "http://x/v1/models", "auth": "Bearer s3cret"}

    def test_context_length_is_unknown_for_a_server_that_does_not_report_it(self, monkeypatch):
        monkeypatch.setattr(
            llm_bench.urllib.request,
            "urlopen",
            lambda req, timeout: io.BytesIO(b'{"data": [{"id": "m"}]}'),
        )
        assert llm_bench.max_context_tokens("http://x", "m") is None

    def test_health_round_trip_is_none_when_health_fails(self, monkeypatch):
        def refuse(url, timeout):
            raise urllib.error.URLError("Connection refused")

        monkeypatch.setattr(llm_bench.urllib.request, "urlopen", refuse)
        assert llm_bench.health_round_trip_ms("http://x") is None

    def test_health_round_trip_is_a_small_positive_number(self, monkeypatch):
        monkeypatch.setattr(
            llm_bench.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"")
        )
        rtt = llm_bench.health_round_trip_ms("http://x")
        assert rtt is not None and 0 <= rtt < 1000


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://host/x", "localhost:8080", ""])
def test_base_url_must_be_http(url: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        llm_bench.http_url(url)


def test_base_url_keeps_http_and_drops_the_trailing_slash() -> None:
    assert llm_bench.http_url("http://svc.mlops.svc.cluster.local/") == (
        "http://svc.mlops.svc.cluster.local"
    )
    assert llm_bench.http_url("https://example.test:8443") == "https://example.test:8443"


class TestOpenLoop:
    """--arrival-rate: requests go out on a schedule, not when the last one returns."""

    def test_rates_parse(self):
        assert llm_bench.parse_rates("2, 4,0.5") == [2.0, 4.0, 0.5]

    @pytest.mark.parametrize("spec", ["0", "-1", "a", "2,,4", "", "inf", "nan"])
    def test_bad_rates_are_rejected(self, spec):
        with pytest.raises(ValueError, match="positive number"):
            llm_bench.parse_rates(spec)

    def test_schedule_is_poisson_at_the_rate_and_repeats_with_the_seed(self):
        import random

        offsets = llm_bench.arrival_offsets(10.0, 100.0, random.Random(1))
        assert offsets == llm_bench.arrival_offsets(10.0, 100.0, random.Random(1))
        assert offsets != llm_bench.arrival_offsets(10.0, 100.0, random.Random(2))
        assert offsets == sorted(offsets) and 0 < offsets[0] and offsets[-1] < 100.0
        # 1,000 expected; a Poisson count is within 4 standard deviations (~126).
        assert 874 <= len(offsets) <= 1126
        gaps = [b - a for a, b in zip(offsets, offsets[1:], strict=False)]
        mean = sum(gaps) / len(gaps)
        # Exponential gaps: the standard deviation equals the mean. Evenly
        # spaced arrivals would give a deviation of zero.
        deviation = (sum((g - mean) ** 2 for g in gaps) / len(gaps)) ** 0.5
        assert 0.8 < deviation / mean < 1.2

    def _slow(self, monkeypatch, seconds):
        import time

        def fake_one_request(base_url, model, prompt, max_tokens, api_key=None, ignore_eos=False):
            time.sleep(seconds)
            return RequestResult(0.05, seconds, max_tokens, ok=True, prompt_tokens=100)

        monkeypatch.setattr(llm_bench, "one_request", fake_one_request)

    def test_a_request_is_sent_before_the_previous_one_returns(self, monkeypatch):
        # Six arrivals 20 ms apart, each reply takes 600 ms. A closed loop of
        # one worker would need 3.6 s; an open loop has all six open at once.
        self._slow(monkeypatch, 0.6)
        offsets = [0.02 * i for i in range(1, 7)]
        level = llm_bench.run_open_level(
            "http://x", "m", 50.0, offsets, 0.2, 8, [f"p{i}" for i in range(6)]
        )
        assert level["ok"] == 6 and level["errors"] == 0
        assert level["max_in_flight"] == 6 and level["in_flight_at_window_end"] == 6
        assert level["wall_clock_s"] < 2.0
        assert level["arrival_rate"] == 50.0 and level["offered_requests_per_s"] == 30.0
        assert level["sent_requests_per_s"] == 30.0
        assert level["not_sent"] == 0 and "concurrency" not in level
        assert level["dispatch_lag_max_ms"] >= level["dispatch_lag_p95_ms"] >= 0

    def test_arrivals_past_the_in_flight_limit_are_not_sent_and_the_row_says_so(self, monkeypatch):
        self._slow(monkeypatch, 0.6)
        offsets = [0.02 * i for i in range(1, 7)]
        level = llm_bench.run_open_level(
            "http://x", "m", 50.0, offsets, 0.2, 8, ["p"] * 6, max_in_flight=2
        )
        assert level["ok"] == 2 and level["errors"] == 4 and level["not_sent"] == 4
        assert level["max_in_flight"] == 2
        assert "--max-in-flight" in level["first_error"]
        # What was scheduled and what went out are different numbers.
        assert level["offered_requests_per_s"] == 30.0
        assert level["sent_requests_per_s"] == 10.0
        run = {
            "model": "m", "base_url": "http://x", "max_tokens": 8, "requests_per_level": 24,
            "gpu": "g", "gpu_hourly_usd": 0.7, "date": "d", "load": "open",
            "duration_s": 0.2, "seed": 1,
            "levels": [llm_bench.finish_level(level, 0.7)],
        }  # fmt: skip
        md = to_markdown(run)
        row = md.splitlines()[-1].split(" | ")
        assert md.splitlines()[-3].startswith("| rate req/s | sent req/s | not sent |")
        assert row[1:3] == ["10", "4"]

    def test_a_service_that_keeps_up_has_nothing_in_flight_when_arrivals_stop(self, monkeypatch):
        self._slow(monkeypatch, 0.01)
        level = llm_bench.run_open_level("http://x", "m", 10.0, [0.05, 0.1], 0.5, 8, ["p", "p"])
        assert level["ok"] == 2 and level["in_flight_at_window_end"] == 0
        assert level["returned_in_window"] == 2

    def test_rates_count_replies_inside_the_window_so_one_stalled_request_costs_only_itself(
        self, monkeypatch
    ):
        import time

        def fake_one_request(base_url, model, prompt, max_tokens, api_key=None, ignore_eos=False):
            time.sleep(1.2 if prompt == "stall" else 0.01)
            return RequestResult(0.005, 0.01, 10, ok=True, prompt_tokens=100)

        monkeypatch.setattr(llm_bench, "one_request", fake_one_request)
        offsets = [0.05, 0.1, 0.15, 0.2]
        level = llm_bench.run_open_level(
            "http://x",
            "m",
            8.0,
            offsets,
            0.5,
            10,
            ["p", "stall", "p", "p"],
            slo_ttft_s=1.0,
            slo_tpot_s=0.1,
        )
        assert level["ok"] == 4 and level["returned_in_window"] == 3
        assert level["wall_clock_s"] >= 1.2
        # Three replies of ten tokens inside a 0.5 s window, whatever the stall did.
        assert level["aggregate_tokens_per_s"] == 60.0
        assert level["requests_per_s"] == 6.0 and level["goodput_requests_per_s"] == 6.0
        # The stalled request is still in the totals.
        assert level["total_output_tokens"] == 40 and level["in_flight_at_window_end"] == 1

    def test_a_request_the_harness_loses_is_counted_as_failed(self, monkeypatch):
        def fake_one_request(base_url, model, prompt, max_tokens, api_key=None, ignore_eos=False):
            if prompt == "boom":
                raise RuntimeError("worker died")
            return RequestResult(0.005, 0.01, 10, ok=True, prompt_tokens=100)

        monkeypatch.setattr(llm_bench, "one_request", fake_one_request)
        level = llm_bench.run_open_level(
            "http://x", "m", 10.0, [0.01, 0.02, 0.03], 0.2, 10, ["p", "boom", "p"]
        )
        assert level["requests"] == 3 and level["ok"] == 2 and level["errors"] == 1
        assert "harness error" in level["first_error"] and "worker died" in level["first_error"]

    def test_a_rate_has_the_same_schedule_whatever_ran_before_it(self):
        first = llm_bench.level_schedule(7, 4.0, 60.0)
        assert first == llm_bench.level_schedule(7, 4.0, 60.0)
        assert first != llm_bench.level_schedule(8, 4.0, 60.0)
        assert first != llm_bench.level_schedule(7, 2.0, 60.0)

    def _main(self, monkeypatch, tmp_path, argv):
        monkeypatch.setattr(
            llm_bench,
            "one_request",
            lambda *a, **k: RequestResult(0.01, 0.02, 64, ok=True, prompt_tokens=130),
        )
        monkeypatch.setattr(llm_bench, "calibrate_words", lambda *a, **k: (90, 130))
        monkeypatch.setattr(llm_bench, "max_context_tokens", lambda *a, **k: 8192)
        monkeypatch.setattr(llm_bench, "health_round_trip_ms", lambda *a, **k: 3.0)
        monkeypatch.setattr(llm_bench, "prefix_cache_counters", lambda *a, **k: None)
        out, md = tmp_path / "run.json", tmp_path / "run.md"
        monkeypatch.setattr(
            "sys.argv",
            ["llm_bench.py", "--base-url", "http://x", "--model", "m"]
            + ["--output-json", str(out), "--output-md", str(md)]
            + argv,
        )
        llm_bench.main()
        return json.loads(out.read_text()), md.read_text()

    def test_main_runs_one_level_per_rate_and_reports_them_as_rates(self, monkeypatch, tmp_path):
        run, md = self._main(
            monkeypatch,
            tmp_path,
            ["--shapes", "128:64", "--arrival-rate", "40,80", "--duration-s", "0.25"],
        )
        assert run["load"] == "open" and run["arrival_rates"] == [40.0, 80.0]
        assert run["duration_s"] == 0.25 and run["seed"] == 1 and run["in_flight_limit"] == 256
        assert [lv["arrival_rate"] for lv in run["levels"]] == [40.0, 80.0]
        assert all("concurrency" not in lv and lv["ok"] == lv["requests"] for lv in run["levels"])
        assert all("cost_per_mtok_usd" in lv and lv["input_len"] == 128 for lv in run["levels"])
        assert "open loop, Poisson arrivals for 0.25 s per level (seed 1)" in md
        assert "priced at each level's own throughput" in md and "busy all hour" not in md
        header = next(line for line in md.splitlines() if line.startswith("| ISL"))
        assert (
            "| rate req/s | sent req/s | not sent | in flight max | in flight end | ok/err |"
            in header
        )
        assert "conc" not in header

    def test_every_shape_gets_the_same_schedule_for_a_rate(self, monkeypatch, tmp_path):
        run, _ = self._main(
            monkeypatch,
            tmp_path,
            ["--shapes", "128:64,512:64", "--arrival-rate", "60,120", "--duration-s", "0.25"],
        )
        counts = [(lv["input_len"], lv["arrival_rate"], lv["requests"]) for lv in run["levels"]]
        assert counts[0][2] == counts[2][2] > 0 and counts[1][2] == counts[3][2] > 0

    def test_a_closed_loop_run_document_is_unchanged(self, monkeypatch, tmp_path):
        run, md = self._main(monkeypatch, tmp_path, ["--concurrency", "2", "--max-tokens", "64"])
        assert "load" not in run and "arrival_rates" not in run
        assert run["levels"][0]["concurrency"] == 2 and "arrival_rate" not in run["levels"][0]
        assert "| conc | ok/err |" in md and "open loop" not in md
        assert "assumed busy all hour" in md

    @pytest.mark.parametrize("name", ["bf16", "awq", "1p5b"])
    def test_the_committed_closed_loop_reports_still_render_byte_for_byte(self, name):
        results = Path(__file__).resolve().parents[2] / "examples/llm-inference/results"
        run = json.loads((results / f"{name}.json").read_text())
        assert to_markdown(run) == (results / f"{name}.md").read_text()

    @pytest.mark.parametrize("name", ["bf16", "awq", "bf16-open", "awq-open"])
    def test_the_second_session_reports_render_and_match_the_captures(self, name):
        """results/2026-12-31/ holds copies of the session's captures: each
        report is what the harness draws from its JSON, and both files are
        the ones under docs/evidence (closed-*, open-*)."""
        root = Path(__file__).resolve().parents[2]
        results = root / "examples/llm-inference/results/2026-12-31"
        run = json.loads((results / f"{name}.json").read_text())
        assert to_markdown(run) == (results / f"{name}.md").read_text()
        model, _, kind = name.partition("-")
        capture = root / "docs/evidence/session-2026-12-31" / f"{kind or 'closed'}-{model}"
        for suffix in (".json", ".md"):
            assert (results / f"{name}{suffix}").read_text() == capture.with_name(
                capture.name + suffix
            ).read_text()

    def test_the_second_session_copies_of_other_captures_have_not_drifted(self):
        """The cross-check outputs are the captured files, and each
        autoscaling document is the JSON its Job printed."""
        root = Path(__file__).resolve().parents[2]
        results = root / "examples/llm-inference/results/2026-12-31"
        evidence = root / "docs/evidence/session-2026-12-31"
        for model in ("bf16", "awq"):
            assert (results / f"{model}-vllm-bench-crosscheck.txt").read_text() == (
                evidence / f"vllm-bench-serve-{model}.txt"
            ).read_text()
        for run in ("below-target", "scale-out", "two-replicas", "scale-in"):
            log = (evidence / f"llm-bench-{run}.txt").read_text().splitlines()
            lines = [line.partition(" ")[2] for line in log]  # drop the timestamps
            printed = json.loads("\n".join(lines[lines.index("--- run.json ---") + 1 :]))
            assert json.loads((results / f"autoscaling-{run}.json").read_text()) == printed
        assert sorted(p.name for p in results.iterdir()) == sorted(
            [
                f"autoscaling-{r}.json"
                for r in ("below-target", "scale-out", "two-replicas", "scale-in")
            ]
            + [
                f"{m}{k}{ext}"
                for m in ("bf16", "awq")
                for k in ("", "-open")
                for ext in (".json", ".md")
            ]
            + [f"{m}-vllm-bench-crosscheck.txt" for m in ("bf16", "awq")]
        ), "a file here that no test compares with a capture"

    @pytest.mark.parametrize(
        "argv, message",
        [
            (["--arrival-rate", "2", "--concurrency", "4"], "do not combine"),
            (["--arrival-rate", "0"], "positive number"),
            (["--arrival-rate", ""], "positive number"),
            (["--concurrency", ""], "positive integer"),
            (["--arrival-rate", "2", "--duration-s", "0"], "--duration-s"),
            (["--arrival-rate", "2", "--max-in-flight", "0"], "--max-in-flight"),
        ],
    )
    def test_bad_open_loop_arguments_are_refused(
        self, monkeypatch, tmp_path, capsys, argv, message
    ):
        with pytest.raises(SystemExit):
            self._main(monkeypatch, tmp_path, argv)
        assert message in capsys.readouterr().err

    def test_a_rate_too_low_to_schedule_a_request_stops_with_a_message(self, monkeypatch, tmp_path):
        with pytest.raises(SystemExit, match="scheduled no request"):
            self._main(monkeypatch, tmp_path, ["--arrival-rate", "0.001", "--duration-s", "0.01"])
