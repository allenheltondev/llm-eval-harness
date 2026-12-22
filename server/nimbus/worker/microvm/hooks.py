"""The MicroVM image's entrypoint: Lambda's lifecycle hooks, and one validation run.

It runs as root and is part of the snapshot every microVM starts from, so it holds nothing
per run. ``/run`` names the run (a validation key and a run id, nothing else); then

- the validator (:mod:`nimbus.worker.bench_validator`) runs as an ordinary user, as the
  hidden tests do under it: tests that expect a permission error must get one;
- root unpacks the grading image for it, asked over a socket (:func:`serve_pulls`), because
  the files keep the owners their layers give them;
- when it ends, however it ends, the microVM terminates itself. ``maximumDurationInSeconds``
  is the limit behind that.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from nimbus.worker.microvm import images

PREFIX = "/aws/lambda-microvms/runtime/v1/"
PORT = 9000
UID = GID = 1000
PULLS = Path("/run/nimbus/pull.sock")
#: What the image's environment (the template) gives the validator.
PASSED_ON = ("NIMBUS_AWS_REGION", "NIMBUS_EVAL_TABLE", "NIMBUS_GRADING_CREDENTIAL_SECRET")

_lock = threading.Lock()
_started = False


def log(message: str) -> None:
    print(message, flush=True)


def serve_pulls(path: Path = PULLS) -> None:
    """Answer the validator's ``docker pull``: one image name in, ``ok`` or an error name out.
    The sandbox has a /run of its own, so no test can ask."""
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
                    image = connection.makefile("r", encoding="utf-8").readline().strip()
                    images.pull(image)
                    answer = "ok"
                except images.ImageError as exc:
                    answer = str(exc)
                except Exception as exc:  # noqa: BLE001 - the next pull must still be answered
                    log(f"pull: {type(exc).__name__}: {exc}")
                    answer = "image_pull_failed"
                try:
                    connection.sendall(answer.encode())
                except OSError:
                    log("pull: nobody waited for the answer")

    threading.Thread(target=serve, daemon=True).start()


def validator_env(
    key: str, run_id: str, tenant: str, microvm_id: str, environ: Mapping[str, str]
) -> dict[str, str]:
    """All of the validator's environment."""
    return {
        "PATH": "/opt/nimbus/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": "/home/validator",
        "LANG": "C.UTF-8",
        "PYTHONPATH": "/opt/nimbus/lib",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        **{name: environ[name] for name in PASSED_ON},
        "NIMBUS_VALIDATION_KEY": key,
        "NIMBUS_VALIDATION_RUN": run_id,
        "NIMBUS_VALIDATION_TENANT": tenant,
        "NIMBUS_VALIDATION_MACHINE": microvm_id,
    }


def terminate(microvm_id: str) -> None:
    import boto3

    client = boto3.client("lambda-microvms", region_name=os.environ["NIMBUS_AWS_REGION"])
    client.terminate_microvm(microvmIdentifier=microvm_id)


def run(key: str, run_id: str, tenant: str, microvm_id: str) -> None:
    try:
        serve_pulls()
        done = subprocess.run(
            [sys.executable, "-P", "-m", "nimbus.worker.bench_validator"],
            stdin=subprocess.DEVNULL,
            check=False,
            user=UID,
            group=GID,
            extra_groups=[],
            cwd="/",
            env=validator_env(key, run_id, tenant, microvm_id, os.environ),
        )
        log(f"validator exited {done.returncode}")
    except Exception as exc:  # noqa: BLE001 - the microVM must still end
        log(f"validator did not run: {type(exc).__name__}: {exc}")
    try:
        terminate(microvm_id)
    except Exception as exc:  # noqa: BLE001 - its maximum duration ends it
        log(f"could not terminate: {type(exc).__name__}: {exc}")


def asked(body: bytes) -> tuple[str, ...] | None:
    """``(key, run id, tenant, microVM id)`` of a ``/run`` request; ``None`` if it is not one."""
    try:
        request = json.loads(body)
        payload = json.loads(request["runHookPayload"])
        found: tuple[Any, ...] = (
            *(payload[name] for name in ("key", "run_id", "tenant")),
            request["microvmId"],
        )
    except (ValueError, KeyError, TypeError):
        return None
    return found if all(isinstance(value, str) and value for value in found) else None


class Hooks(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        global _started
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status = 200
        if self.path == PREFIX + "run":
            given = asked(body)
            if given is None:
                status = 400
            else:
                with _lock:
                    first, _started = not _started, True
                if first:
                    threading.Thread(target=run, args=given, daemon=True).start()
        elif not self.path.startswith(PREFIX):
            status = 404
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: object) -> None:
        pass


if __name__ == "__main__":  # pragma: no cover
    ThreadingHTTPServer(("0.0.0.0", PORT), Hooks).serve_forever()
