# What this repository's own hidden tests run in: python and the packages server/uv.lock
# names, the dev group (pytest and its plugins) included. Not nimbus itself.
# The build context is the repository's manifests alone (grading-images/build.py).
FROM ghcr.io/astral-sh/uv:0.9.18@sha256:5713fa8217f92b80223bc83aac7db36ec80a84437dbc0d04bbc659cae030d8c9 AS uv

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS deps
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /deps
COPY . .
# Compiled here: the image is read-only where the tests run.
RUN --mount=type=secret,id=ca \
    if [ -s /run/secrets/ca ]; then export SSL_CERT_FILE=/run/secrets/ca; fi; \
    cd server && UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
      uv sync --frozen --group dev --no-install-project --compile-bytecode --no-cache
# What an editable install would leave: `import nimbus` is the checkout's from any directory.
RUN set -eu; \
    test ! -e /opt/venv/lib/python3.12/site-packages/nimbus; \
    echo /work/server > /opt/venv/lib/python3.12/site-packages/checkout.pth

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
# The tests of bench grading make scratch git repositories; those of the deploy run make.
RUN apt-get update && apt-get install -y --no-install-recommends git make && rm -rf /var/lib/apt/lists/*
COPY --from=deps /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /work
