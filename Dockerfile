FROM golang:1.26-bookworm AS librclone
ARG RCLONE_VERSION=1.75.1
RUN go mod download github.com/rclone/rclone@v${RCLONE_VERSION} \
    && cd /go/pkg/mod/github.com/rclone/rclone@v${RCLONE_VERSION} \
    && go build --buildmode=c-shared -o /usr/local/lib/librclone.so ./librclone

FROM artefact.skao.int/ska-build-python-ubuntu24:1.1.6 AS buildenv

WORKDIR /app

# Cache main dependencies
COPY pyproject.toml poetry.lock ./
RUN poetry config virtualenvs.in-project true \
    && poetry env use python3.12 \
    && poetry install --only main --no-root \
    && poetry run python -m pip install --no-cache-dir --upgrade pip setuptools==84.2.1

COPY ./ ./
RUN . .venv/bin/activate \
    && pip install --no-deps .
RUN rm -f /app/.venv/lib/python3.12/site-packages/pip/_vendor/bom.cdx.json

FROM artefact.skao.int/ska-python-ubuntu24:1.1.6 AS runtime

RUN apt-get update && apt-get install -y rclone

# Preserve UID/GID 1000 for shared storage and SSH key access.
RUN groupmod --new-name ska-dlm ubuntu \
    && usermod --login ska-dlm --home /home/ska-dlm --move-home --groups '' ubuntu
COPY --from=librclone /usr/local/lib/librclone.so /usr/local/lib/librclone.so
ENV DLM_RCLONE_LIBRARY_PATH=/usr/local/lib/librclone.so
ENV HOME=/home/ska-dlm

USER ska-dlm

# Copy all Python packages & console scripts to the runtime container
COPY --from=buildenv /app/.venv /app/.venv/
ENV PATH="/app/.venv/bin:${PATH}"
