FROM python:3.11-slim AS builder

RUN apt-get update && apt-get install -y \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml .
RUN pip install --no-cache-dir --prefix=/install .

# CI runs the unit tests with `docker build --target test` (no push), with the files of the
# runtime stage, so that a module missing from the image fails there too.
FROM python:3.11-slim AS test
COPY --from=builder /install /usr/local
RUN pip install --no-cache-dir pytest
WORKDIR /app
COPY collection_names.py discovery.py main.py ./
COPY tests ./tests
# test_collection_names compares with files of the other services, outside this build context.
RUN python -m pytest -q -p no:cacheprovider --ignore tests/test_collection_names.py tests

FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /install /usr/local
COPY collection_names.py discovery.py main.py ./

CMD ["python", "main.py"]
