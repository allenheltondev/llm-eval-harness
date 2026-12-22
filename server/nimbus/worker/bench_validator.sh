#!/usr/bin/env bash
#
# Starts nimbus.worker.bench_validator on the CodeBuild machine (infra/template.yaml,
# BenchValidatorProject), which hands out a root shell. The hidden tests' container runs as
# whoever runs the validator (`--user $(id -u)`, as on a grader's own machine), so the
# validator runs as an ordinary user: tests that expect a permission error must get one.
#
# $1: the unpacked artifact (the directory holding the `nimbus` package).

set -euo pipefail

src="${1:?usage: bench_validator.sh ARTIFACT_DIR}"
user=nimbus-validator
app=$(mktemp -d /opt/nimbus.XXXXXX)

id "$user" >/dev/null 2>&1 || useradd --create-home "$user"
cp -R "$src/." "$app"
chmod -R a+rX "$app"

# The build image keeps its python under /root (pyenv): let the user pass through it.
python=$(python3.12 -c 'import sys; print(sys.executable)')
case "$python" in /root/*) chmod a+x /root ;; esac

# The machine is this run's alone, and so is its docker daemon.
chgrp "$user" /var/run/docker.sock
chmod 660 /var/run/docker.sock

cd /
exec runuser -u "$user" -- env \
  HOME="$(getent passwd "$user" | cut -d: -f6)" \
  PYTHONPATH="$app" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
  "$python" -m nimbus.worker.bench_validator
