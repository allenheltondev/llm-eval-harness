"""The MicroVM image's entrypoint: Lambda's lifecycle hooks, and one validation run.

It runs as root and is part of the snapshot every microVM starts from, so it holds nothing
per run. ``/run`` names the run and brings its one-time token; then

- root exchanges the token for the run's fixture and the grading credential, at the broker
  (:mod:`nimbus.agentjobs.validation_broker`). The microVM's role can do nothing else;
- the validator (:mod:`nimbus.worker.bench_validator`) runs as an ordinary user, as the
  hidden tests do under it: tests that expect a permission error must get one. It is given
  the fixture and answers with a report, and has neither the token nor any AWS setting;
- root does two things for it, asked over sockets: unpacks the grading image
  (:func:`serve_pulls`), because the files keep the owners their layers give them, and gives
  git the credential (:func:`serve_credential`) until the first test is about to run;
- root sends the report to the broker, and however it went, has the broker end the microVM.
  ``maximumDurationInSeconds`` is the limit behind that.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from nimbus.worker.microvm import images

PREFIX = "/aws/lambda-microvms/runtime/v1/"
PORT = 9000
UID = GID = 1000
PULLS = Path("/run/nimbus/pull.sock")
CREDENTIAL = Path("/run/nimbus/credential.sock")
#: The image's environment (the template), for root alone.
SETTINGS = ("NIMBUS_AWS_REGION", "NIMBUS_VALIDATION_BROKER")
#: A report holds counts and hashes; a synchronous invocation takes 6 MB.
MAX_REPORT_BYTES = 2_000_000
#: Waits between tries. The server records the microVM only once it has started, so a run that
#: ends at once can ask for its end too early.
WAITS = (1.0, 2.0, 4.0, 8.0, 15.0)

_lock = threading.Lock()
_started = False


def log(message: str) -> None:
    print(message, flush=True)


# --------------------------------------------------------------------------- #
# The broker
# --------------------------------------------------------------------------- #


class BrokerError(Exception):
    """The broker did not do it; ``str()`` says what it answered."""


class BrokerClient:
    def __init__(self, ref: Mapping[str, str], client: Any | None = None) -> None:
        self._ref = dict(ref)
        self._client = client

    def ask(self, action: str, **given: Any) -> dict[str, Any]:
        if self._client is None:
            import boto3
            from botocore.config import Config

            # Never repeated below this: a start that was answered is refused the next time.
            config = Config(read_timeout=60, retries={"total_max_attempts": 1})
            region = os.environ["NIMBUS_AWS_REGION"]
            self._client = boto3.client("lambda", region_name=region, config=config)
        answered = self._client.invoke(
            FunctionName=os.environ["NIMBUS_VALIDATION_BROKER"],
            Payload=json.dumps({**self._ref, "action": action, **given}).encode(),
        )
        if answered.get("FunctionError"):
            raise BrokerError("failed")
        answer = json.loads(answered["Payload"].read() or b"null")
        if not isinstance(answer, dict) or answer.get("ok") is not True:
            raise BrokerError(str((answer or {}).get("error")))
        return answer

    def insist(self, action: str, **given: Any) -> None:
        """Ask until it is done or refused, for about half a minute; a failure is logged."""
        for wait in (*WAITS, None):
            try:
                self.ask(action, **given)
                return
            except Exception as exc:  # noqa: BLE001 - the microVM must still end
                said = f"{type(exc).__name__}: {exc}"
                if wait is None or (isinstance(exc, BrokerError) and str(exc) == "refused"):
                    log(f"broker: {action}: {said}")
                    return
                time.sleep(wait)


# --------------------------------------------------------------------------- #
# What root does for the validator
# --------------------------------------------------------------------------- #


def _serve(path: Path, answer: Callable[[str], str]) -> None:
    """Answer one line with a text, on a socket the validator's user may reach. The sandbox
    has a /run of its own, so no test can ask."""
    path.parent.mkdir(mode=0o750, exist_ok=True)
    os.chown(path.parent, 0, GID)
    path.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    os.chown(path, 0, GID)
    path.chmod(0o660)
    server.listen()

    def serve() -> None:
        while True:
            connection, _ = server.accept()
            with connection:
                try:
                    asked = connection.makefile("r", encoding="utf-8").readline().strip()
                    connection.sendall(answer(asked).encode())
                except (OSError, UnicodeError):
                    log(f"{path.name}: nobody waited for the answer")

    threading.Thread(target=serve, daemon=True).start()


def serve_pulls(path: Path = PULLS) -> None:
    """The validator's ``docker pull``: one image name in, ``ok`` or an error name out."""

    def answer(image: str) -> str:
        try:
            images.pull(image)
        except images.ImageError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - the next pull must still be answered
            log(f"pull: {type(exc).__name__}: {exc}")
            return "image_pull_failed"
        return "ok"

    _serve(path, answer)


def serve_credential(token: str | None, path: Path = CREDENTIAL) -> None:
    """git's credential, if there is one, until ``close``: for good, whoever asks after that."""
    from nimbus.worker import bench_validator

    held = [bench_validator.answer(token)] if token else []

    def answer(asked: str) -> str:
        if asked == "close":
            held.clear()
            return "closed"
        return held[0] if held and asked == "get" else ""

    _serve(path, answer)


# --------------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------------- #


def validator_env() -> dict[str, str]:
    """All of the validator's environment."""
    return {
        "PATH": "/opt/nimbus/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": "/home/validator",
        "LANG": "C.UTF-8",
        "PYTHONPATH": "/opt/nimbus/lib",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }


def validate(run: Mapping[str, Any]) -> dict[str, Any]:
    """The validator's report on ``run``, or that it made none."""
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as reports:
        try:
            process = subprocess.Popen(
                [sys.executable, "-P", "-m", "nimbus.worker.microvm.validator", str(writer)],
                stdin=subprocess.PIPE,
                pass_fds=(writer,),
                user=UID,
                group=GID,
                extra_groups=[],
                cwd="/",
                env=validator_env(),
            )
        finally:
            os.close(writer)
        assert process.stdin is not None
        with contextlib.suppress(BrokenPipeError), process.stdin as given:
            given.write(json.dumps(run).encode())
        said = reports.read(MAX_REPORT_BYTES + 1)
        if len(said) > MAX_REPORT_BYTES:
            process.kill()
    log(f"validator exited {process.wait()}")
    try:
        report = json.loads(said)
    except ValueError:
        report = None
    return report if isinstance(report, dict) else {"error": "runner_failed"}


def run(ref: Mapping[str, str], client: Any | None = None) -> None:
    broker = BrokerClient(ref, client)
    try:
        started = broker.ask("start")
    except Exception as exc:  # noqa: BLE001 - the microVM must still end
        log(f"broker: start: {type(exc).__name__}: {exc}")
        if not (isinstance(exc, BrokerError) and str(exc) == "refused"):
            broker.insist("finish", report={"error": "broker_unreachable"})
    else:
        try:
            serve_pulls()
            serve_credential(started.pop("credential"))
            report = validate(started["run"])
        except Exception as exc:  # noqa: BLE001 - the run must still be answered for
            log(f"validator did not run: {type(exc).__name__}: {exc}")
            report = {"error": "runner_failed"}
        broker.insist("finish", report=report)
    broker.insist("terminate")


def asked(body: bytes) -> dict[str, str] | None:
    """What a ``/run`` request names; ``None`` if it is not one."""
    try:
        payload = json.loads(json.loads(body)["runHookPayload"])
        ref = {name: payload[name] for name in ("tenant", "key", "run_id", "token")}
    except (ValueError, KeyError, TypeError):
        return None
    return ref if all(isinstance(value, str) and value for value in ref.values()) else None


class Hooks(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        global _started
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status = 200
        if self.path == PREFIX + "run":
            ref = asked(body)
            if ref is None:
                status = 400
            else:
                with _lock:
                    first, _started = not _started, True
                if first:
                    threading.Thread(target=run, args=(ref,), daemon=True).start()
        elif not self.path.startswith(PREFIX):
            status = 404
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: object) -> None:
        pass


if __name__ == "__main__":  # pragma: no cover
    ThreadingHTTPServer(("0.0.0.0", PORT), Hooks).serve_forever()
