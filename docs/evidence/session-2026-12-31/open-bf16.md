# LLM benchmark: qwen25-7b

- endpoint: `http://localhost:8080`
- load: open loop, Poisson arrivals for 180 s per level (seed 1); rates count replies inside that window
- GPU: g5.xlarge (A10G 24GB) @ $0.6596/hr (spot), priced at each level's own throughput
- date: 2026-12-31
- prompts: synthetic with a random leading tag; output length forced with ignore_eos
- client hop: GET /health round trip 456.5 ms (in every TTFT)
- goodput target: TTFT <= 1000 ms and TPOT <= 100 ms

| ISL | OSL | rate req/s | sent req/s | not sent | in flight max | in flight end | ok/err | TTFT p50 | TTFT p95 | TPOT p50 | TPOT p95 | e2e p50 | e2e p95 | tok/s per-req | tok/s out | tok/s in | req/s | goodput req/s | cache hit | $/Mtok out | $/Mtok blended |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 508.9 | 256 | 0.25 | 0.217 | 0 | 6 | 4 | 39/0 | 0.647s | 0.743s | 33.5ms | 34.7ms | 9.167s | 9.519s | 27.9 | 49.8 | 99.0 | 0.194 | 0.194 | 3.1% | 3.679 | 1.231 |
| 508.7 | 256 | 0.5 | 0.533 | 0 | 12 | 4 | 96/0 | 0.647s | 0.745s | 35.3ms | 37.3ms | 9.652s | 10.173s | 26.5 | 130.8 | 260.0 | 0.511 | 0.511 | 3.1% | 1.401 | 0.469 |
| 508.8 | 256 | 0.75 | 0.689 | 0 | 15 | 4 | 124/0 | 0.642s | 0.718s | 36.0ms | 38.7ms | 9.836s | 10.523s | 26.0 | 170.7 | 339.2 | 0.667 | 0.667 | 3.1% | 1.073 | 0.359 |
| 508.5 | 256 | 1 | 0.833 | 0 | 15 | 10 | 150/0 | 0.661s | 1.401s | 37.3ms | 79.5ms | 10.196s | 21.456s | 25.1 | 199.1 | 395.5 | 0.778 | 0.711 | 3.1% | 0.92 | 0.308 |
| 508.7 | 256 | 1.5 | 1.45 | 0 | 73 | 23 | 261/0 | 0.745s | 18.617s | 42.5ms | 107.6ms | 14.66s | 39.417s | 17.5 | 338.5 | 672.6 | 1.322 | 0.7 | 3.1% | 0.541 | 0.181 |
| 508.6 | 256 | 2 | 2.106 | 0 | 49 | 35 | 379/0 | 0.754s | 5.742s | 46.1ms | 49.4ms | 12.71s | 17.428s | 20.1 | 489.2 | 972.0 | 1.911 | 1.378 | 3.1% | 0.375 | 0.125 |
| 508.8 | 256 | 3 | 3.106 | 0 | 144 | 143 | 559/0 | 21.013s | 42.255s | 49.7ms | 49.8ms | 33.7s | 54.012s | 7.6 | 591.6 | 1175.8 | 2.311 | 0.178 | 3.1% | 0.31 | 0.104 |
| 508.7 | 256 | 4 | 3.739 | 0 | 254 | 254 | 673/0 | 35.8s | 82.161s | 49.5ms | 49.6ms | 48.355s | 94.765s | 5.3 | 595.9 | 1184.2 | 2.328 | 0.178 | 3.1% | 0.307 | 0.103 |
