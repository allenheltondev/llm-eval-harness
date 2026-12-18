"""``scripts/set-updraft-key.sh`` and ``make set-updraft-key`` (#105): the key goes from stdin
to Secrets Manager through a private temp file, never onto a command line.

Driven against a fake ``aws`` on ``PATH`` that logs its arguments and copies the
``file://`` it was given, so no AWS account is needed.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess

import pytest

KEY = "upd_live_0123456789abcdef"
ARN = "arn:aws:secretsmanager:us-east-1:111122223333:secret:/nimbus/s/updraft-api-key"


def _find(name: str) -> pathlib.Path:
    for parent in pathlib.Path(__file__).resolve().parents:
        candidate = parent / name
        if candidate.exists():
            return candidate
    raise AssertionError(f"could not find {name}")


SCRIPT = _find("scripts/set-updraft-key.sh")
MAKEFILE = _find("Makefile")

FAKE_AWS = """#!/usr/bin/env bash
echo "aws $*" >> "$FAKE_LOG"
case "$2" in
  describe-stacks) echo "$FAKE_SECRET_OUT" ;;
  put-secret-value)
    for arg in "$@"; do
      case "$arg" in file://*)
        cp "${arg#file://}" "$FAKE_COPY"
        stat -c %a "${arg#file://}" > "$FAKE_MODE" ;;
      esac
    done ;;
esac
"""


@pytest.fixture
def aws(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(FAKE_AWS)
    (bin_dir / "aws").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(tmp_path / "log"),
        "FAKE_COPY": str(tmp_path / "copy"),
        "FAKE_MODE": str(tmp_path / "mode"),
        "FAKE_SECRET_OUT": ARN,
        "TMPDIR": str(tmp_path),
    }
    return tmp_path, env


def run(env: dict[str, str], stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), "my-stack"], input=stdin, env=env, capture_output=True, text=True
    )


def test_the_key_is_read_from_stdin_and_never_on_a_command_line(aws):
    tmp_path, env = aws
    result = run(env, KEY + "\n")
    assert result.returncode == 0, result.stderr
    log = (tmp_path / "log").read_text()
    assert KEY not in log and KEY not in result.stdout + result.stderr
    assert f"put-secret-value --secret-id {ARN}" in log
    assert json.loads((tmp_path / "copy").read_text()) == {"apiKey": KEY}
    assert (tmp_path / "mode").read_text().strip() == "600"
    # The temp file is gone afterwards.
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("tmp")] == []


@pytest.mark.parametrize("bad", ["short", "has a space in it ok", "kéy_0123456789abcdef", ""])
def test_a_value_that_is_not_a_key_is_refused_and_not_echoed(aws, bad):
    tmp_path, env = aws
    result = run(env, bad + "\n")
    assert result.returncode == 2
    assert "not an Updraft API key" in result.stderr
    assert (not bad) or bad not in result.stderr + result.stdout
    assert "put-secret-value" not in (tmp_path / "log").read_text()


def test_a_stack_without_the_secret_says_so(aws):
    tmp_path, env = aws
    result = run({**env, "FAKE_SECRET_OUT": "None"}, KEY)
    assert result.returncode == 1 and "no UpdraftApiKeySecretArn" in result.stderr


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
def test_no_make_dry_run_expands_a_key():
    """No deploy target takes the key as a variable, so `make -n` never prints one."""
    text = MAKEFILE.read_text()
    assert "UPDRAFT_API_KEY" not in text and "UpdraftApiKey=" not in text
    for target in ("deploy-backend", "set-updraft-key"):
        dry = subprocess.run(
            ["make", "-n", "-f", str(MAKEFILE), target, f"UPDRAFT_API_KEY={KEY}"],
            cwd=MAKEFILE.parent,
            capture_output=True,
            text=True,
        )
        assert KEY not in dry.stdout + dry.stderr
