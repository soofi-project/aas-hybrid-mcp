FROM python:3.11-slim AS builder

RUN apt-get update && apt-get install -y \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml .
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.11-slim AS runtime

RUN apt-get update && apt-get install -y \
    git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /install /usr/local
COPY collection_names.py discovery.py main.py ./

CMD ["python", "main.py"]

# CI runs the unit tests with `docker build --target test` (no push), on top of the runtime
# stage, so that a module missing from the image fails there too. test_collection_names
# compares with files of the other services, outside this build context (own CI job).
FROM runtime AS test
RUN pip install --no-cache-dir pytest
COPY tests ./tests
RUN python -m pytest -q -p no:cacheprovider --ignore tests/test_collection_names.py tests

FROM runtime
