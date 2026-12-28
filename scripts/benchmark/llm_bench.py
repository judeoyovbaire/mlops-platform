"""LLM serving benchmark against an OpenAI-compatible endpoint (JDH-376).

Measures what actually matters for serving economics, per configuration
and concurrency level:

- TTFT (time to first token) p50/p95 - the interactivity number
- TPOT (time per output token after the first) p50/p95 - the streaming speed
- End-to-end request latency p50/p95
- Output tokens/second per request (decode speed)
- Aggregate throughput (output and input tokens/s across the run) - the
  continuous-batching payoff and the denominator of $/Mtok
- Goodput: requests per second that met the TTFT and TPOT targets
- $/Mtok twice: per million output tokens (the headline), and blended over
  input plus output tokens. Both assume the GPU is busy at that concurrency
  for the whole hour: a floor, not a serving bill.

With --shapes the run sweeps input/output lengths (ISL:OSL in tokens). Each
prompt is synthetic, sized against the endpoint's own token count, and starts
with a random tag, so only the chat-template preamble in front of the user
text can come from the prefix cache. On vLLM the report shows the measured
cache hit rate per level.

Load model, closed loop (the default): each of N workers sends its next
request when the previous one returns, and every level sends a whole number
of rounds (at least three), so no part of a level runs below its stated
concurrency. Workers start together, so TTFT is the TTFT of a burst of N
arrivals.

Load model, open loop (--arrival-rate): requests are sent at Poisson arrival
times at a set rate for --duration-s, whether or not earlier ones have
returned, the way independent users arrive. Each level is one rate. The
schedule comes from --seed and the rate, so a rerun sends at the same
moments. Latencies cover every successful request. Rates (tokens/s,
requests/s, goodput, $/Mtok) count the requests that returned inside the
arrival window, over the window: below saturation that is a little under the
offered load, because the window opens with no reply yet, and past it it is
what the service delivered. A service that cannot keep up shows it as far
more requests in flight when arrivals stop than rate times latency ("in
flight end" in the report); past --max-in-flight the harness stops sending
and counts those arrivals as failed ("not sent"), and such a level is not a
measurement of the service.

Stdlib only (urllib + threads): runs anywhere, no dependencies to drift.
Results are written as JSON (machine) and Markdown (repo evidence).

Usage:
  kubectl port-forward -n mlops svc/<predictor-svc> 8080:80 &
  python llm_bench.py --base-url http://localhost:8080 --model qwen25-7b \
      --concurrency 1,4,8,16 --requests-per-level 24 \
      --shapes 128:128,512:256,2048:256 \
      --output-json results-bf16.json --output-md results-bf16.md \
      --gpu-hourly-usd 0.77

  # open loop: 2, 4 and 8 requests per second, one minute each
  python llm_bench.py --base-url http://localhost:8080 --model qwen25-7b \
      --arrival-rate 2,4,8 --duration-s 60 --shapes 512:256 \
      --output-json results-open.json --output-md results-open.md
"""

import argparse
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

PROMPTS = [
    "Explain the difference between a Deployment and a StatefulSet in Kubernetes.",
    "Summarize the tradeoffs between spot and on-demand cloud instances.",
    "Write a short function in Python that parses ISO-8601 timestamps.",
    "What is continuous batching in LLM inference and why does it matter?",
    "Describe how a model registry fits into an MLOps platform.",
    "Explain what a service mesh does, in three sentences.",
    "What are the failure modes of distributed consensus systems?",
    "Compare quantization approaches AWQ and GPTQ briefly.",
]

# Filler for synthetic prompts. Plain words: about one token each for most
# tokenizers, and calibrate_words() corrects whatever the ratio turns out to be.
FILLER_WORDS = (
    "the cluster schedules each pod onto a node that has enough memory and "
    "compute while the controller watches the desired state and reconciles "
    "what is running against what was declared in the manifest file"
).split()
PROMPT_TASK = "Summarise the text above in detail."

# Every level sends at least this many full rounds of `concurrency` requests.
MIN_ROUNDS = 3

# vLLM's prefix-cache counters (tokens), as prometheus_client exposes them.
CACHE_COUNTERS = {
    "hits": re.compile(r"^vllm:prefix_cache_hits_total(?:\{[^}]*\})?\s+(\S+)", re.M),
    "queries": re.compile(r"^vllm:prefix_cache_queries_total(?:\{[^}]*\})?\s+(\S+)", re.M),
}


@dataclass(frozen=True)
class Shape:
    """One input/output length point of the sweep, in tokens."""

    input_len: int
    output_len: int


@dataclass
class RequestResult:
    ttft_s: float
    total_s: float
    output_tokens: int
    ok: bool
    error: str | None = None
    prompt_tokens: int = 0

    @property
    def tpot_s(self) -> float | None:
        """Mean time per output token after the first; None with under two tokens."""
        if not self.ok or self.output_tokens < 2:
            return None
        return (self.total_s - self.ttft_s) / (self.output_tokens - 1)


def parse_shapes(spec: str) -> list[Shape]:
    """Parse "128:128,512:256" into Shapes (input tokens:output tokens)."""
    shapes = []
    for item in spec.split(","):
        isl, sep, osl = item.strip().partition(":")
        if not sep or not isl.isdigit() or not osl.isdigit() or int(isl) < 1 or int(osl) < 1:
            raise ValueError(f"shape {item!r} is not ISL:OSL in positive tokens, e.g. 512:256")
        shapes.append(Shape(int(isl), int(osl)))
    return shapes


def parse_concurrency(spec: str) -> list[int]:
    """Parse "1,4,8,16" into concurrency levels."""
    levels = []
    for item in spec.split(","):
        if not item.strip().isdigit() or int(item) < 1:
            raise ValueError(f"concurrency {item!r} is not a positive integer")
        levels.append(int(item))
    return levels


def parse_rates(spec: str) -> list[float]:
    """Parse "2,4,8" into arrival rates in requests per second."""
    rates = []
    for item in spec.split(","):
        try:
            rate = float(item)
        except ValueError:
            rate = 0.0
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError(f"arrival rate {item!r} is not a positive number of requests/s")
        rates.append(rate)
    return rates


def arrival_offsets(rate: float, duration_s: float, rng: random.Random) -> list[float]:
    """Poisson arrival times in seconds from the start of a level.

    Gaps between arrivals are exponential with mean 1/rate, which is what
    independent users sending at an average rate look like. The count is
    random: about rate * duration_s.
    """
    offsets = []
    t = rng.expovariate(rate)
    while t < duration_s:
        offsets.append(t)
        t += rng.expovariate(rate)
    return offsets


def level_schedule(seed: int, rate: float, duration_s: float) -> list[float]:
    """The arrival schedule of one level.

    Seeded by (seed, rate), not drawn from one generator across the run: the
    same rate then gets the same schedule for every shape and whatever levels
    ran before it, so shapes are compared at the same offered load.
    """
    rng = random.Random(f"{seed}:{rate!r}")  # nosec B311 - a load schedule, not a secret
    return arrival_offsets(rate, duration_s, rng)


def requests_for(concurrency: int, requested: int) -> int:
    """Requests to send at one concurrency: whole rounds, at least MIN_ROUNDS.

    With equal-length replies the workers finish in rounds. A partial last
    round (24 requests at concurrency 16 is one round of 16, then 8) would
    spend part of the level at a lower concurrency and under-report throughput.
    """
    rounds = max(MIN_ROUNDS, math.ceil(requested / concurrency))
    return rounds * concurrency


def new_tag() -> str:
    """A random fixed-width tag: twelve hex characters."""
    return uuid.uuid4().hex[:12]


def synthetic_prompt(n_words: int, tag: str) -> str:
    """A prompt of n_words filler words behind a tag.

    The tag is the first thing in the user message, so two prompts with
    different tags share no user text. What they still share is whatever the
    chat template puts in front of the user message.
    """
    words = [FILLER_WORDS[i % len(FILLER_WORDS)] for i in range(max(n_words, 1))]
    return f"{tag} " + " ".join(words) + "\n\n" + PROMPT_TASK


def request_headers(api_key: str | None) -> dict[str, str]:
    """JSON headers, plus a Bearer token when the endpoint runs with --api-key."""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def describe_error(error: Exception) -> str:
    """One line for a failed request, with the server's own message for an HTTP error."""
    if isinstance(error, urllib.error.HTTPError):
        detail = error.read()[:300].decode("utf-8", errors="replace").strip()
        return f"HTTP {error.code} {error.reason}: {detail}" if detail else str(error)
    return str(error)


def count_prompt_tokens(base_url: str, model: str, prompt: str, api_key: str | None = None) -> int:
    """Prompt tokens as the endpoint counts them (chat template included).

    One non-streamed completion capped at a single output token: the standard
    OpenAI `usage` block, so no server-specific tokenize route is needed.
    """
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1,
            "temperature": 0.0,
        }
    ).encode()
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions", data=body, headers=request_headers(api_key)
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:  # nosec B310
            usage = json.loads(resp.read()).get("usage") or {}
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise RuntimeError(f"could not size the prompt: {describe_error(e)}") from e
    tokens = usage.get("prompt_tokens")
    if not isinstance(tokens, int) or tokens < 1:
        raise RuntimeError("endpoint returned no usage.prompt_tokens; cannot size prompts")
    return tokens


def calibrate_words(
    base_url: str,
    model: str,
    target_tokens: int,
    api_key: str | None = None,
    tolerance: float = 0.02,
    max_probes: int = 6,
) -> tuple[int, int]:
    """Find the filler word count whose prompt is target_tokens long.

    Returns (words, prompt tokens measured for exactly that word count). The
    count includes the tag and the chat template, so a target below that
    overhead settles on a one-word prompt; the caller compares the measured
    value with the target.
    """
    allowed = max(1, int(target_tokens * tolerance))
    words = max(1, int(target_tokens * 0.8))
    measured = count_prompt_tokens(base_url, model, synthetic_prompt(words, new_tag()), api_key)
    for _ in range(max_probes - 1):
        if abs(measured - target_tokens) <= allowed:
            break
        adjusted = max(1, round(words * target_tokens / measured))
        if adjusted == words:
            adjusted = max(1, words + (1 if measured < target_tokens else -1))
        if adjusted == words:
            break
        words = adjusted
        measured = count_prompt_tokens(base_url, model, synthetic_prompt(words, new_tag()), api_key)
    return words, measured


def max_context_tokens(base_url: str, model: str, api_key: str | None = None) -> int | None:
    """The model's context length from /v1/models (vLLM's max_model_len), if offered."""
    req = urllib.request.Request(f"{base_url}/v1/models", headers=request_headers(api_key))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
            models = json.loads(resp.read()).get("data") or []
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    for entry in models:
        if entry.get("id") == model and isinstance(entry.get("max_model_len"), int):
            return int(entry["max_model_len"])
    return None


def health_round_trip_ms(base_url: str, samples: int = 5) -> float | None:
    """Median round trip of GET /health: the client-to-server hop (port-forward
    included) that every TTFT in the report contains. None if /health fails."""
    times = []
    for _ in range(samples):
        start = time.monotonic()
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=10) as resp:  # nosec B310
                resp.read()
        except (urllib.error.URLError, TimeoutError):
            return None
        times.append(time.monotonic() - start)
    return round(percentile(times, 50) * 1000, 1)


def prefix_cache_counters(base_url: str) -> dict[str, float] | None:
    """vLLM's prefix-cache hit and query token counters from /metrics, summed
    over engines. None when the endpoint has no such metrics."""
    try:
        with urllib.request.urlopen(f"{base_url}/metrics", timeout=10) as resp:  # nosec B310
            text = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError):
        return None
    totals = {}
    for name, pattern in CACHE_COUNTERS.items():
        values = pattern.findall(text)
        if not values:
            return None
        totals[name] = sum(float(v) for v in values)
    return totals


def cache_hit_rate(before: dict[str, float] | None, after: dict[str, float] | None) -> float | None:
    """Share of prompt tokens served from the prefix cache between two readings."""
    if before is None or after is None:
        return None
    queries = after["queries"] - before["queries"]
    if queries <= 0:
        return None
    return round((after["hits"] - before["hits"]) / queries, 4)


def one_request(
    base_url: str,
    model: str,
    prompt: str,
    max_tokens: int,
    api_key: str | None = None,
    ignore_eos: bool = False,
) -> RequestResult:
    """Streamed chat completion; TTFT = first SSE data chunk with content.

    ignore_eos is a vLLM extension: generation runs to max_tokens instead of
    stopping at the end-of-sequence token, which fixes the output length.

    A request only counts as ok when the stream carried no error, ended with a
    usage block and produced tokens (exactly max_tokens under ignore_eos).
    vLLM reports a mid-stream failure as an `error` chunk on an HTTP 200.
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if ignore_eos:
        payload["ignore_eos"] = True
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=body,
        headers=request_headers(api_key),
    )
    start = time.monotonic()
    ttft = None
    usage: dict[str, Any] | None = None
    stream_error: str | None = None
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:  # nosec B310
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if chunk.get("error"):
                    stream_error = f"error in stream: {json.dumps(chunk['error'])[:300]}"
                    break
                if chunk.get("usage"):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if ttft is None and choices and choices[0].get("delta", {}).get("content"):
                    ttft = time.monotonic() - start
        total = time.monotonic() - start
    except Exception as e:  # noqa: BLE001 - benchmark records, never crashes
        return RequestResult(
            ttft_s=0.0,
            total_s=time.monotonic() - start,
            output_tokens=0,
            ok=False,
            error=describe_error(e),
        )

    output_tokens = int((usage or {}).get("completion_tokens") or 0)
    prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
    if stream_error is None:
        if usage is None:
            stream_error = "stream ended without a usage block (truncated?)"
        elif output_tokens == 0:
            stream_error = "no output tokens"
        elif ignore_eos and output_tokens != max_tokens:
            stream_error = f"expected {max_tokens} output tokens, got {output_tokens}"
    if stream_error is not None:
        return RequestResult(
            ttft_s=0.0, total_s=total, output_tokens=0, ok=False, error=stream_error
        )
    return RequestResult(
        # No content chunk at all (every token decoded to an empty string):
        # the first token cannot be timed, so the whole request stands in.
        ttft_s=ttft if ttft is not None else total,
        total_s=total,
        output_tokens=output_tokens,
        ok=True,
        prompt_tokens=prompt_tokens,
    )


def percentile(values: list[float], pct: float) -> float:
    """Percentile with linear interpolation between ranks (numpy's default,
    which `vllm bench` uses); 0.0 for no values. With few samples a high
    percentile is close to the worst one: p95 of 24 is near the second-worst."""
    if not values:
        return 0.0
    ordered = sorted(values)
    position = pct / 100 * (len(ordered) - 1)
    lower = math.floor(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def meets_slo(result: RequestResult, slo_ttft_s: float, slo_tpot_s: float) -> bool:
    """A good request: succeeded, first token in time, and streamed fast enough.

    A reply of one token has no TPOT and is judged on TTFT alone.
    """
    if not result.ok or result.ttft_s > slo_ttft_s:
        return False
    tpot = result.tpot_s
    return tpot is None or tpot <= slo_tpot_s


def aggregate(
    results: list[RequestResult],
    wall_s: float,
    slo_ttft_s: float | None = None,
    slo_tpot_s: float | None = None,
) -> dict:
    """Reduce one concurrency level's results to the reported metrics.

    Goodput is reported only when both targets are given.
    """
    ok = [r for r in results if r.ok]
    ttfts = [r.ttft_s for r in ok]
    totals = [r.total_s for r in ok]
    tpots = [t for t in (r.tpot_s for r in ok) if t is not None]
    decode_rates = [r.output_tokens / r.total_s for r in ok if r.total_s > 0 and r.output_tokens]
    total_tokens = sum(r.output_tokens for r in ok)
    total_input = sum(r.prompt_tokens for r in ok)

    def per_second(count: float) -> float:
        return count / wall_s if wall_s > 0 else 0.0

    level = {
        "requests": len(results),
        "ok": len(ok),
        "errors": len(results) - len(ok),
        "ttft_p50_s": round(percentile(ttfts, 50), 3),
        "ttft_p95_s": round(percentile(ttfts, 95), 3),
        "tpot_p50_ms": round(percentile(tpots, 50) * 1000, 1),
        "tpot_p95_ms": round(percentile(tpots, 95) * 1000, 1),
        "latency_p50_s": round(percentile(totals, 50), 3),
        "latency_p95_s": round(percentile(totals, 95), 3),
        "per_request_tokens_per_s_median": round(percentile(decode_rates, 50), 1),
        "aggregate_tokens_per_s": round(per_second(total_tokens), 1),
        "aggregate_input_tokens_per_s": round(per_second(total_input), 1),
        "requests_per_s": round(per_second(len(ok)), 3),
        "total_output_tokens": total_tokens,
        "total_input_tokens": total_input,
        "mean_input_tokens": round(total_input / len(ok), 1) if ok else 0.0,
        "mean_output_tokens": round(total_tokens / len(ok), 1) if ok else 0.0,
        "wall_clock_s": round(wall_s, 1),
    }
    if slo_ttft_s is not None and slo_tpot_s is not None:
        good = sum(1 for r in results if meets_slo(r, slo_ttft_s, slo_tpot_s))
        level["goodput_requests_per_s"] = round(per_second(good), 3)
        level["slo_attainment"] = round(good / len(results), 3) if results else 0.0
    return level


def cost_per_mtok(aggregate_tokens_per_s: float, gpu_hourly_usd: float) -> float:
    """USD per million tokens at this throughput on this GPU.

    Pass output tokens/s for the output price, or input plus output tokens/s
    for the blended price. The GPU is assumed busy at this rate all hour.
    """
    if aggregate_tokens_per_s <= 0:
        return 0.0
    tokens_per_hour = aggregate_tokens_per_s * 3600
    return round(gpu_hourly_usd / (tokens_per_hour / 1_000_000), 3)


def finish_level(level: dict, gpu_hourly_usd: float) -> dict:
    """Add both $/Mtok figures to an aggregated level (None when nothing succeeded:
    no throughput is not a free GPU)."""
    out_rate = level["aggregate_tokens_per_s"]
    in_rate = level.get("aggregate_input_tokens_per_s", 0.0)
    level["cost_per_mtok_usd"] = cost_per_mtok(out_rate, gpu_hourly_usd) if out_rate > 0 else None
    level["cost_per_mtok_blended_usd"] = (
        cost_per_mtok(out_rate + in_rate, gpu_hourly_usd) if out_rate > 0 else None
    )
    return level


def run_level(
    base_url: str,
    model: str,
    concurrency: int,
    n_requests: int,
    max_tokens: int,
    api_key: str | None = None,
    prompts: list[str] | None = None,
    ignore_eos: bool = False,
    slo_ttft_s: float | None = None,
    slo_tpot_s: float | None = None,
) -> dict:
    """Run one concurrency level, closed loop: a worker sends its next request
    when the previous one finishes.

    With `prompts` those are sent (n_requests is not used). Without, the fixed
    PROMPTS cycle n_requests times, and the prefix cache serves the repeats.
    """
    if prompts is None:
        prompts = [PROMPTS[i % len(PROMPTS)] for i in range(n_requests)]
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(
            pool.map(
                lambda p: one_request(base_url, model, p, max_tokens, api_key, ignore_eos),
                prompts,
            )
        )
    wall = time.monotonic() - start
    level = aggregate(results, wall, slo_ttft_s, slo_tpot_s)
    level["concurrency"] = concurrency
    errors = [r.error for r in results if r.error]
    if errors:
        level["first_error"] = errors[0][:300]
    return level


def run_open_level(
    base_url: str,
    model: str,
    rate: float,
    offsets: list[float],
    duration_s: float,
    max_tokens: int,
    prompts: list[str],
    api_key: str | None = None,
    ignore_eos: bool = False,
    slo_ttft_s: float | None = None,
    slo_tpot_s: float | None = None,
    max_in_flight: int = 256,
) -> dict:
    """Run one arrival rate, open loop: request i is sent `offsets[i]` seconds
    after the start, on its own thread, whether or not earlier ones returned.

    An arrival that finds max_in_flight requests already open is not sent and
    counts as failed: past that point the client, not the service, would set
    the pace. The level ends when every sent request has returned.

    Latencies cover every request that succeeded, including those that
    returned after arrivals stopped: under overload those are the ones that
    waited longest. Rates (tokens/s, requests/s, goodput) count only the
    requests that returned inside the arrival window, over the window. One
    stalled request then costs its own tokens and nothing else; over the time
    to the last reply it would drag every rate of the level down with it.
    """
    n = len(offsets)
    results: list[RequestResult | None] = [None] * n
    finished: list[float | None] = [None] * n
    lags: list[float] = [0.0] * n
    lock = threading.Lock()
    in_flight = 0
    peak = 0
    not_sent = 0
    start = time.monotonic()

    def fire(i: int) -> None:
        nonlocal in_flight
        # Taken on the request's own thread, so starting the thread counts.
        lags[i] = max(0.0, time.monotonic() - (start + offsets[i]))
        try:
            results[i] = one_request(base_url, model, prompts[i], max_tokens, api_key, ignore_eos)
        except Exception as e:  # noqa: BLE001 - a lost request must still be counted
            results[i] = RequestResult(0.0, 0.0, 0, ok=False, error=f"harness error: {e!r}")
        finally:
            finished[i] = time.monotonic() - start
            with lock:
                in_flight -= 1

    threads = []
    for i, offset in enumerate(offsets):
        delay = start + offset - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        with lock:
            full = in_flight >= max_in_flight
            if not full:
                in_flight += 1
                peak = max(peak, in_flight)
        if full:
            not_sent += 1
            lags[i] = max(0.0, time.monotonic() - (start + offset))
            results[i] = RequestResult(
                ttft_s=0.0,
                total_s=0.0,
                output_tokens=0,
                ok=False,
                error=f"not sent: {max_in_flight} requests already in flight (--max-in-flight)",
            )
            continue
        thread = threading.Thread(target=fire, args=(i,), daemon=True)
        thread.start()
        threads.append(thread)
    # The schedule's last arrival is before duration_s; wait the window out so
    # "in flight end" is read at the same moment in every level.
    remaining = start + duration_s - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)
    with lock:
        at_window_end = in_flight
    for thread in threads:
        thread.join()
    wall = time.monotonic() - start

    done = [
        r
        if r is not None
        else RequestResult(0.0, 0.0, 0, ok=False, error="harness error: no result recorded")
        for r in results
    ]
    level = aggregate(done, wall, slo_ttft_s, slo_tpot_s)
    in_window = [
        r for r, t in zip(done, finished, strict=True) if t is not None and t <= duration_s
    ]
    window = aggregate(in_window, duration_s, slo_ttft_s, slo_tpot_s)
    for key in (
        "aggregate_tokens_per_s",
        "aggregate_input_tokens_per_s",
        "requests_per_s",
        "goodput_requests_per_s",
    ):
        if key in window:
            level[key] = window[key]
    level["returned_in_window"] = window["ok"]
    level["arrival_rate"] = rate
    level["arrival_window_s"] = duration_s
    level["offered_requests_per_s"] = round(n / duration_s, 3)
    level["sent_requests_per_s"] = round((n - not_sent) / duration_s, 3)
    level["not_sent"] = not_sent
    level["max_in_flight"] = peak
    level["in_flight_at_window_end"] = at_window_end
    # How late the client itself was in sending: if this is not small next to
    # TTFT, the load generator was the bottleneck and the level is not valid.
    level["dispatch_lag_p95_ms"] = round(percentile(lags, 95) * 1000, 1)
    level["dispatch_lag_max_ms"] = round(max(lags, default=0.0) * 1000, 1)
    errors = [r.error for r in done if r.error]
    if errors:
        level["first_error"] = errors[0][:300]
    return level


def _cell(value: Any, suffix: str = "") -> str:
    return "-" if value is None else f"{value}{suffix}"


def to_markdown(run: dict) -> str:
    """Render a run as the Markdown table committed under results/."""
    swept = any("input_len" in lv for lv in run["levels"])
    slo = run.get("slo")
    cached = any(lv.get("prefix_cache_hit_rate") is not None for lv in run["levels"])
    open_loop = run.get("load") == "open"
    if open_loop:
        load_line = (
            f"- load: open loop, Poisson arrivals for {run['duration_s']:g} s per level "
            f"(seed {run['seed']}); rates count replies inside that window"
        )
    elif swept:
        load_line = f"- requests/level: at least {run['requests_per_level']}, in whole rounds"
    else:
        load_line = (
            f"- max_tokens: {run['max_tokens']}, requests/level: at least "
            f"{run['requests_per_level']}, in whole rounds"
        )
    lines = [
        f"# LLM benchmark: {run['model']}",
        "",
        f"- endpoint: `{run['base_url']}`",
        load_line,
        (
            f"- GPU: {run['gpu']} @ ${run['gpu_hourly_usd']}/hr (spot), priced at each "
            "level's own throughput"
            if open_loop
            else f"- GPU: {run['gpu']} @ ${run['gpu_hourly_usd']}/hr (spot), assumed busy all hour"
        ),
        f"- date: {run['date']}",
    ]
    if swept:
        forced = "forced with ignore_eos" if run.get("ignore_eos") else "capped, not forced"
        lines.append(f"- prompts: synthetic with a random leading tag; output length {forced}")
    else:
        lines.append("- prompts: eight fixed prompts cycling, so repeats hit the prefix cache")
    if run.get("health_rtt_ms") is not None:
        lines.append(
            f"- client hop: GET /health round trip {run['health_rtt_ms']} ms (in every TTFT)"
        )
    if slo:
        lines.append(
            f"- goodput target: TTFT <= {slo['ttft_ms']:g} ms and TPOT <= {slo['tpot_ms']:g} ms"
        )

    header = ["ok/err", "TTFT p50", "TTFT p95", "TPOT p50", "TPOT p95", "e2e p50"]
    header += ["e2e p95", "tok/s per-req", "tok/s out", "tok/s in", "req/s"]
    if open_loop:
        load = ["rate req/s", "sent req/s", "not sent", "in flight max", "in flight end"]
        header = [*load, *header]
    else:
        header = ["conc", *header]
    if slo:
        header.append("goodput req/s")
    if cached:
        header.append("cache hit")
    header += ["$/Mtok out", "$/Mtok blended"]
    if swept:
        header = ["ISL", "OSL", *header]
    lines += ["", "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for lv in run["levels"]:
        if open_loop:
            load_cells = [
                f"{lv['arrival_rate']:g}",
                f"{lv['sent_requests_per_s']:g}",
                str(lv["not_sent"]),
                str(lv["max_in_flight"]),
                str(lv["in_flight_at_window_end"]),
            ]
        else:
            load_cells = [str(lv["concurrency"])]
        cells = [
            *load_cells,
            f"{lv['ok']}/{lv['errors']}",
            f"{lv['ttft_p50_s']}s",
            f"{lv['ttft_p95_s']}s",
            _cell(lv.get("tpot_p50_ms"), "ms"),
            _cell(lv.get("tpot_p95_ms"), "ms"),
            f"{lv['latency_p50_s']}s",
            f"{lv['latency_p95_s']}s",
            str(lv["per_request_tokens_per_s_median"]),
            str(lv["aggregate_tokens_per_s"]),
            _cell(lv.get("aggregate_input_tokens_per_s")),
            _cell(lv.get("requests_per_s")),
        ]
        if slo:
            cells.append(_cell(lv.get("goodput_requests_per_s")))
        if cached:
            rate = lv.get("prefix_cache_hit_rate")
            cells.append("-" if rate is None else f"{rate * 100:.1f}%")
        cells += [_cell(lv.get("cost_per_mtok_usd")), _cell(lv.get("cost_per_mtok_blended_usd"))]
        if swept:
            # Measured means, not the targets: the table reports what was sent.
            cells = [
                f"{lv.get('mean_input_tokens', lv['input_len']):g}",
                f"{lv.get('mean_output_tokens', lv['output_len']):g}",
                *cells,
            ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def prepare_shape(
    base_url: str,
    model: str,
    shape: Shape,
    api_key: str | None,
    context_len: int | None,
    warmup: int,
    ignore_eos: bool,
) -> int:
    """Size the prompt for one shape and warm the endpoint up; returns the
    filler word count. Exits with a message if the shape cannot run."""
    label = f"shape {shape.input_len}:{shape.output_len}"
    if context_len is not None and shape.input_len + shape.output_len > context_len:
        sys.exit(f"{label} does not fit the model's context of {context_len} tokens")
    try:
        words, measured = calibrate_words(base_url, model, shape.input_len, api_key)
    except RuntimeError as e:
        sys.exit(f"{label}: {e}")
    print(f"{label}: {words} filler words = {measured} prompt tokens", flush=True)
    if abs(measured - shape.input_len) > max(1, int(shape.input_len * 0.05)):
        print(
            f"  warning: the closest prompt is {measured} tokens, not {shape.input_len} "
            "(tag and chat template set the minimum); the report shows the measured length",
            flush=True,
        )
    for _ in range(warmup):
        result = one_request(
            base_url,
            model,
            synthetic_prompt(words, new_tag()),
            shape.output_len,
            api_key,
            ignore_eos,
        )
        if not result.ok:
            sys.exit(f"{label}: warm-up request failed: {result.error}")
    return words


def http_url(value: str) -> str:
    """argparse type for --base-url: http or https only.

    Every request goes through urllib, which would also open file: and ftp:
    URLs. The scheme is fixed here, once, which is what the `nosec B310`
    marks on the urlopen calls rely on.
    """
    if urllib.parse.urlsplit(value).scheme not in ("http", "https"):
        raise argparse.ArgumentTypeError(f"not an http(s) URL: {value!r}")
    return value.rstrip("/")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", required=True, type=http_url)
    parser.add_argument("--model", required=True, help="served-model-name of the endpoint")
    parser.add_argument(
        "--concurrency",
        default=None,
        help="closed loop: workers per level (default 1,4,8,16)",
    )
    parser.add_argument(
        "--arrival-rate",
        default=None,
        help=(
            "open loop: requests per second per level, e.g. 2,4,8. Requests are sent "
            "at Poisson arrival times for --duration-s whether or not earlier ones "
            "returned. Not with --concurrency."
        ),
    )
    parser.add_argument(
        "--duration-s",
        type=float,
        default=60.0,
        help="open loop: seconds of arrivals per level (the level then waits for the replies)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=1,
        help="open loop: seed of the arrival schedule, so a rerun sends at the same moments",
    )
    parser.add_argument(
        "--max-in-flight",
        type=int,
        default=256,
        help=(
            "open loop: stop sending while this many requests are open; arrivals in "
            "that state count as failed"
        ),
    )
    parser.add_argument(
        "--requests-per-level",
        type=int,
        default=24,
        help=(
            "minimum requests per concurrency level: each level sends whole rounds "
            f"of its concurrency, at least {MIN_ROUNDS}"
        ),
    )
    parser.add_argument(
        "--max-tokens", type=int, default=256, help="output cap when --shapes is not given"
    )
    parser.add_argument(
        "--shapes",
        default=None,
        help=(
            "input:output token lengths to sweep, e.g. 128:128,512:256,2048:256. "
            "Prompts are synthetic with a random leading tag. Without it the eight "
            "fixed prompts cycle with --max-tokens."
        ),
    )
    parser.add_argument(
        "--ignore-eos",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "send vLLM's ignore_eos so every reply is exactly the output length "
            "(default: on with --shapes, off without). Use --no-ignore-eos for a "
            "server that rejects the field."
        ),
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=1,
        help="untimed requests before each shape (0 to skip)",
    )
    parser.add_argument(
        "--slo-ttft-ms",
        type=float,
        default=1000.0,
        help="goodput target: time to first token",
    )
    parser.add_argument(
        "--slo-tpot-ms",
        type=float,
        default=100.0,
        help="goodput target: time per output token",
    )
    parser.add_argument("--gpu", default="g5.xlarge (A10G 24GB)")
    parser.add_argument("--gpu-hourly-usd", type=float, default=0.77)
    parser.add_argument("--output-json", default=None)
    parser.add_argument("--output-md", default=None)
    parser.add_argument("--date", default=None, help="ISO date stamp for the report")
    parser.add_argument(
        "--api-key",
        default=os.environ.get("VLLM_API_KEY"),
        help=(
            "Bearer token for the endpoint (default: $VLLM_API_KEY; prefer the env var, "
            "a flag value shows in ps and shell history). Never written to output."
        ),
    )
    args = parser.parse_args()

    if args.arrival_rate is not None and args.concurrency is not None:
        parser.error("--arrival-rate (open loop) and --concurrency (closed loop) do not combine")
    try:
        shapes = parse_shapes(args.shapes) if args.shapes else []
        rates = parse_rates(args.arrival_rate) if args.arrival_rate is not None else []
        concurrencies = (
            []
            if rates
            else parse_concurrency("1,4,8,16" if args.concurrency is None else args.concurrency)
        )
    except ValueError as e:
        parser.error(str(e))
    if rates and (not math.isfinite(args.duration_s) or args.duration_s <= 0):
        parser.error("--duration-s must be a positive number of seconds")
    if rates and args.max_in_flight < 1:
        parser.error("--max-in-flight must be at least 1")
    ignore_eos = bool(shapes) if args.ignore_eos is None else args.ignore_eos
    slo_ttft_s = args.slo_ttft_ms / 1000
    slo_tpot_s = args.slo_tpot_ms / 1000
    context_len = max_context_tokens(args.base_url, args.model, args.api_key) if shapes else None
    health_rtt_ms = health_round_trip_ms(args.base_url)

    levels: list[dict] = []
    run = {
        "model": args.model,
        "base_url": args.base_url,
        "max_tokens": args.max_tokens,
        "requests_per_level": args.requests_per_level,
        "gpu": args.gpu,
        "gpu_hourly_usd": args.gpu_hourly_usd,
        "date": args.date or "unset",
        "shapes": [f"{sh.input_len}:{sh.output_len}" for sh in shapes],
        "ignore_eos": ignore_eos,
        "slo": {"ttft_ms": args.slo_ttft_ms, "tpot_ms": args.slo_tpot_ms},
        "context_len": context_len,
        "health_rtt_ms": health_rtt_ms,
        "levels": levels,
    }
    if rates:
        run["load"] = "open"
        run["arrival_rates"] = rates
        run["duration_s"] = args.duration_s
        run["seed"] = args.seed
        run["in_flight_limit"] = args.max_in_flight

    def write_outputs() -> None:
        """Rewritten after every level, so a failure later in the sweep (or an
        interrupt) keeps the levels already measured."""
        if args.output_json:
            with open(args.output_json, "w") as f:
                json.dump(run, f, indent=2)
                f.write("\n")
        if args.output_md:
            with open(args.output_md, "w") as f:
                f.write(to_markdown(run))

    sweep: list[Shape | None] = [*shapes] if shapes else [None]
    for shape in sweep:
        words = 0
        max_tokens = args.max_tokens
        if shape is not None:
            max_tokens = shape.output_len
            words = prepare_shape(
                args.base_url,
                args.model,
                shape,
                args.api_key,
                context_len,
                args.warmup,
                ignore_eos,
            )
        for step in rates or concurrencies:
            offsets: list[float] = []
            if rates:
                offsets = level_schedule(args.seed, step, args.duration_s)
                if not offsets:
                    sys.exit(
                        f"arrival rate {step:g}/s over {args.duration_s:g} s scheduled no "
                        "request; raise --duration-s or the rate"
                    )
                n_requests = len(offsets)
                label = f"arrival rate {step:g}/s"
                print(f"{label}: {n_requests} requests over {args.duration_s:g} s...", flush=True)
            else:
                n_requests = requests_for(int(step), args.requests_per_level)
                label = f"concurrency {step}"
                print(f"concurrency={step}: {n_requests} requests...", flush=True)
            prompts = None
            if shape is not None:
                prompts = [synthetic_prompt(words, new_tag()) for _ in range(n_requests)]
            cache_before = prefix_cache_counters(args.base_url)
            if rates:
                level = run_open_level(
                    args.base_url,
                    args.model,
                    step,
                    offsets,
                    args.duration_s,
                    max_tokens,
                    prompts or [PROMPTS[i % len(PROMPTS)] for i in range(n_requests)],
                    args.api_key,
                    ignore_eos=ignore_eos,
                    slo_ttft_s=slo_ttft_s,
                    slo_tpot_s=slo_tpot_s,
                    max_in_flight=args.max_in_flight,
                )
            else:
                level = run_level(
                    args.base_url,
                    args.model,
                    int(step),
                    n_requests,
                    max_tokens,
                    args.api_key,
                    prompts=prompts,
                    ignore_eos=ignore_eos,
                    slo_ttft_s=slo_ttft_s,
                    slo_tpot_s=slo_tpot_s,
                )
            level["prefix_cache_hit_rate"] = cache_hit_rate(
                cache_before, prefix_cache_counters(args.base_url)
            )
            if shape is not None:
                level["input_len"] = shape.input_len
                level["output_len"] = shape.output_len
            finish_level(level, args.gpu_hourly_usd)
            print(json.dumps(level), flush=True)
            levels.append(level)
            write_outputs()
            if level["ok"] == 0:
                # A dead port-forward or a wrong key fails every request; the
                # remaining levels would only add rows of errors.
                sys.exit(
                    f"no request succeeded at {label}; stopping. "
                    f"First error: {level.get('first_error', 'unknown')}"
                )

    write_outputs()
    print("done")


if __name__ == "__main__":
    main()
