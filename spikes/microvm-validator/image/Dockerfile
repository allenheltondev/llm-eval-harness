# The MicroVM image of the spike (../README.md): Nimbus's own gate code, a puller for
# digest-pinned images, and a sandbox to run them in. No docker daemon.
#
# Lambda builds this, starts the ENTRYPOINT, and snapshots it once /ready answers. Every
# microVM starts from that snapshot, so nothing per run may be created here.
FROM public.ecr.aws/lambda/microvms:al2023-minimal

RUN set -eu; \
    PM="$(command -v dnf || command -v microdnf)"; \
    "$PM" install -y python3.12 python3.12-pip git-core bubblewrap shadow-utils util-linux tar gzip; \
    "$PM" clean all; \
    bwrap --version; git --version; python3.12 --version

# Nimbus from the lockfile, as the deployed artifacts are built.
COPY server/ /opt/nimbus/src/
RUN set -eu; cd /opt/nimbus/src; \
    python3.12 -m pip install --no-cache-dir "uv==0.9.18"; \
    uv export --frozen --no-dev --no-emit-project --no-hashes --format requirements-txt -o /tmp/requirements.txt; \
    uv pip install --python python3.12 --target /opt/nimbus/lib --only-binary=:all: --no-cache -r /tmp/requirements.txt; \
    mv nimbus /opt/nimbus/lib/nimbus; \
    rm -rf /opt/nimbus/src /tmp/requirements.txt; \
    python3.12 -m compileall -q /opt/nimbus/lib || true

COPY spike/ /opt/spike/
# The gate code runs `docker`: here that is the sandbox (sandbox.py).
RUN set -eu; \
    useradd --create-home --uid 1000 --user-group validator; \
    mkdir -p /opt/spike/bin; \
    printf '#!/bin/sh\nexec python3.12 -I /opt/spike/sandbox.py "$@"\n' > /opt/spike/bin/docker; \
    chmod -R a+rX /opt/spike /opt/nimbus; chmod 0755 /opt/spike/bin/docker; \
    install -d -m 0755 /var/lib/nimbus-images

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 9000
ENTRYPOINT ["python3.12", "-I", "/opt/spike/hooks.py"]
