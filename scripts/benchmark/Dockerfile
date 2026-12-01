# The benchmark harness as an image, so it can run inside the cluster next to
# the model it measures (no kubectl port-forward in the latency path) and so
# the platform's signing pipeline has an image of its own to sign.
#
# llm_bench.py is standard library only: nothing is installed here beyond the
# base image's security updates.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

LABEL maintainer="mlops-platform" \
      description="LLM serving benchmark harness (scripts/benchmark/llm_bench.py)"

RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY llm_bench.py .

# The image stays read-only and /app is not writable by uid 1000: pass
# --output-json and --output-md as absolute paths on a mounted volume. Stdout
# carries only the per-level lines, not the run document.
USER 1000
ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python", "/app/llm_bench.py"]
