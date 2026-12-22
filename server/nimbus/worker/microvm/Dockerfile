# The bench validator's MicroVM image (BenchValidatorImage, infra/template.yaml). The build
# context is the validator's artifact: scripts/package-eval-worker.sh, with this file at its
# root, so every dependency is already here.
#
# Lambda builds this, starts the ENTRYPOINT, and snapshots it once /ready answers. Every
# microVM starts from that snapshot, so nothing per run may be created here.
FROM public.ecr.aws/lambda/microvms:al2023-minimal

RUN set -eu; \
    PM="$(command -v dnf || command -v microdnf)"; \
    "$PM" install -y python3.12 git-core bubblewrap shadow-utils; \
    "$PM" clean all; \
    bwrap --version; git --version; python3.12 --version

COPY . /opt/nimbus/lib/
# The gates run `docker`: here that is the sandbox (sandbox.py). -P: a run's working
# directory is the checkout, and nothing in it may be imported.
RUN set -eu; \
    useradd --create-home --uid 1000 --user-group validator; \
    mkdir -p /opt/nimbus/bin; \
    printf '#!/bin/sh\nPYTHONPATH=/opt/nimbus/lib exec python3.12 -P -m nimbus.worker.microvm.sandbox "$@"\n' \
      > /opt/nimbus/bin/docker; \
    chmod -R a+rX /opt/nimbus; chmod 0755 /opt/nimbus/bin/docker; \
    install -d -m 0755 /var/lib/nimbus-images

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/nimbus/lib
EXPOSE 9000
ENTRYPOINT ["python3.12", "-P", "-m", "nimbus.worker.microvm.hooks"]
