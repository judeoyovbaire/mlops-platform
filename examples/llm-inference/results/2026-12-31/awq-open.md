# LLM benchmark: qwen25-7b-awq

- endpoint: `http://localhost:8081`
- load: open loop, Poisson arrivals for 180 s per level (seed 1); rates count replies inside that window
- GPU: g5.xlarge (A10G 24GB) @ $0.6596/hr (spot), priced at each level's own throughput
- date: 2026-12-31
- prompts: synthetic with a random leading tag; output length forced with ignore_eos
- client hop: GET /health round trip 462.2 ms (in every TTFT)
- goodput target: TTFT <= 1000 ms and TPOT <= 100 ms

| ISL | OSL | rate req/s | sent req/s | not sent | in flight max | in flight end | ok/err | TTFT p50 | TTFT p95 | TPOT p50 | TPOT p95 | e2e p50 | e2e p95 | tok/s per-req | tok/s out | tok/s in | req/s | goodput req/s | cache hit | $/Mtok out | $/Mtok blended |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 506.6 | 256 | 0.5 | 0.533 | 0 | 7 | 2 | 96/0 | 0.607s | 0.671s | 11.1ms | 12.6ms | 3.461s | 3.853s | 74.0 | 133.7 | 264.6 | 0.522 | 0.522 | 3.2% | 1.37 | 0.46 |
| 506.8 | 256 | 1 | 0.833 | 0 | 12 | 4 | 150/0 | 0.597s | 0.671s | 11.8ms | 13.6ms | 3.621s | 4.072s | 70.7 | 207.6 | 411.1 | 0.811 | 0.811 | 3.2% | 0.883 | 0.296 |
| 506.7 | 256 | 1.5 | 1.45 | 0 | 13 | 10 | 261/0 | 0.608s | 0.73s | 13.1ms | 15.3ms | 3.949s | 4.525s | 64.8 | 357.0 | 706.6 | 1.394 | 1.394 | 3.2% | 0.513 | 0.172 |
| 506.6 | 256 | 2 | 2.106 | 0 | 19 | 8 | 379/0 | 0.611s | 0.786s | 15.0ms | 18.2ms | 4.458s | 5.266s | 57.4 | 527.6 | 1044.2 | 2.061 | 2.056 | 3.2% | 0.347 | 0.117 |
| 506.7 | 256 | 3 | 3.106 | 0 | 41 | 13 | 559/0 | 0.644s | 0.921s | 19.0ms | 25.1ms | 5.522s | 7.201s | 46.4 | 776.5 | 1536.9 | 3.033 | 2.911 | 3.2% | 0.236 | 0.079 |
| 506.7 | 256 | 4 | 3.739 | 0 | 46 | 39 | 673/0 | 0.71s | 2.092s | 24.3ms | 28.8ms | 6.909s | 9.318s | 37.1 | 901.7 | 1784.8 | 3.522 | 2.661 | 3.2% | 0.203 | 0.068 |
| 506.7 | 256 | 6 | 5.689 | 70 | 256 | 256 | 1024/70 | 29.121s | 50.417s | 26.4ms | 27.6ms | 35.825s | 57.187s | 7.1 | 1092.3 | 2161.7 | 4.267 | 0.067 | 3.2% | 0.168 | 0.056 |
| 506.7 | 256 | 8 | 5.689 | 484 | 256 | 256 | 1024/484 | 50.245s | 51.001s | 26.6ms | 27.8ms | 56.907s | 57.85s | 4.5 | 1092.3 | 2161.9 | 4.267 | 0.089 | 3.2% | 0.168 | 0.056 |
