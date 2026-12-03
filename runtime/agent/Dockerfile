FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2

ARG TARGETARCH
ARG RUNTIME_FINGERPRINT
ARG LIBRARIES_JSON

COPY requirements-linux-${TARGETARCH}.lock /opt/solverscout/requirements.lock
RUN python -m pip install --isolated --disable-pip-version-check --no-cache-dir \
        --require-hashes --only-binary=:all: -r /opt/solverscout/requirements.lock \
    && python -m pip check \
    && python -c 'import json, sys; from importlib.metadata import version; assert all(version(name) == expected for name, expected in json.loads(sys.argv[1]).items())' "$LIBRARIES_JSON"

COPY supervisor.py /opt/solverscout/supervisor.py
LABEL io.solverscout.agent.runtime="$RUNTIME_FINGERPRINT" \
      io.solverscout.agent.libraries="$LIBRARIES_JSON"
ENV HOME=/tmp MPLCONFIGDIR=/tmp/matplotlib OPENBLAS_NUM_THREADS=2 OMP_NUM_THREADS=2
USER 10001:10001
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/python", "-I", "-B", "/opt/solverscout/supervisor.py"]
