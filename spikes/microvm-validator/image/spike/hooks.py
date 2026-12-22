"""The image's entrypoint: answers Lambda's lifecycle hooks, and starts one run on /run.

It is part of the snapshot every microVM starts from, so it holds nothing per run; the run
is a new process.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "/aws/lambda-microvms/runtime/v1/"
_lock = threading.Lock()
_started = False


def start(payload: str) -> None:
    subprocess.Popen([sys.executable, "-I", "/opt/spike/run.py", payload], stdin=subprocess.DEVNULL)


class Hooks(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        global _started
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status = 200
        if self.path == PREFIX + "run":
            try:
                payload = json.loads(body)["runHookPayload"]
                json.loads(payload)
            except (ValueError, KeyError, TypeError):
                status = 400
            else:
                with _lock:
                    first, _started = not _started, True
                if first:
                    start(payload)
        elif not self.path.startswith(PREFIX):
            status = 404
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: object) -> None:
        pass


if __name__ == "__main__":
    print("hooks on 9000", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 9000), Hooks).serve_forever()
