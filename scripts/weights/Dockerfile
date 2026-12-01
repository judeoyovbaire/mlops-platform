# The init container of a vLLM pod that serves staged weights: it downloads
# one model revision from S3 and verifies every file against a manifest whose
# digest is pinned in git (fetch_weights.py). build-sign-publish.yaml signs
# and attests it like every image under this repository's GHCR path, which is
# what Kyverno checks at admission.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

LABEL maintainer="mlops-platform" \
      description="Fetch model weights from S3 and verify them against a pinned manifest (scripts/weights/fetch_weights.py)"

RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# boto3 and its dependencies, every wheel pinned by hash (requirements.in).
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

WORKDIR /app
COPY fetch_weights.py .

# Runs read-only as uid 1000: the only writable path is the mounted --dest.
USER 1000
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

ENTRYPOINT ["python", "/app/fetch_weights.py"]
