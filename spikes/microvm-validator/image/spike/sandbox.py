"""``docker``, as far as Nimbus's gate code uses it, over bubblewrap.

    run --rm --name N --network none --user UID:GID --env K=V --volume D:/work
        --workdir /work IMAGE@sha256:... COMMAND...
    kill NAME

The image is one images.py unpacked; there is no daemon. The gate code
(nimbus.cli.bench_grading) runs unchanged with this as its container runtime.

Fails closed: an option it does not know, any network but ``none``, an image that is not
unpacked, or a user other than its caller is exit 125, docker's "the container never ran".
The command then has not been run, here or anywhere.

Not the same as docker, on purpose or not yet:
- the root filesystem is read-only, with a fresh /tmp, /var/tmp and /run (docker's is
  writable, by whoever the image lets write);
- there is no seccomp filter; the microVM is the boundary behind this one.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import images  # noqa: E402

NOT_RUN = 125
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
VALUED = {"--name", "--network", "--user", "--env", "--volume", "--workdir"}


class RefusedError(Exception):
    pass


def _state() -> Path:
    directory = Path(f"/tmp/nimbus-sandbox-{os.getuid()}")
    directory.mkdir(mode=0o700, exist_ok=True)
    found = directory.lstat()
    if found.st_uid != os.getuid() or found.st_mode & 0o077 or directory.is_symlink():
        raise RefusedError("the state directory is not ours alone")
    return directory


def parse(args: list[str]) -> tuple[dict[str, list[str]], str, list[str]]:
    given: dict[str, list[str]] = {}
    at = 0
    while at < len(args) and args[at].startswith("-"):
        option = args[at]
        if option == "--rm":
            at += 1
            continue
        if option not in VALUED or at + 1 >= len(args):
            raise RefusedError(f"unknown option {option}")
        given.setdefault(option, []).append(args[at + 1])
        at += 2
    if len(args) < at + 2:
        raise RefusedError("expected an image and a command")
    return given, args[at], args[at + 1 :]


def bwrap(args: list[str], status: int) -> tuple[list[str], str]:
    """The bubblewrap command line for ``docker run`` with ``args``, and the name."""
    given, image, command = parse(args)
    if given.get("--network") != ["none"]:
        raise RefusedError("only --network none")
    if given.get("--user") != [f"{os.getuid()}:{os.getgid()}"] or os.getuid() == 0:
        raise RefusedError("runs only as its caller, and never as root")
    name = (given.get("--name") or [""])[0]
    if not name.replace("-", "").isalnum():
        raise RefusedError("expected a --name")
    unpacked = images.location(image)
    try:
        config = json.loads((unpacked / "config.json").read_text())
    except OSError:
        raise RefusedError(f"no such image: {image}") from None
    env = {"PATH": DEFAULT_PATH, "HOSTNAME": "sandbox"}
    for entry in [*(config.get("Env") or []), *given.get("--env", [])]:
        key, _, value = entry.partition("=")
        env[key] = value
    line = [
        "bwrap",
        *("--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts"),
        "--unshare-cgroup-try",
        *("--hostname", "sandbox", "--die-with-parent", "--new-session", "--cap-drop", "ALL"),
        *("--json-status-fd", str(status)),
        *("--ro-bind", str(unpacked / "root"), "/"),
        *("--proc", "/proc", "--dev", "/dev"),
        *("--tmpfs", "/tmp", "--tmpfs", "/var/tmp", "--tmpfs", "/run"),
    ]
    for volume in given.get("--volume", []):
        source, _, target = volume.rpartition(":")
        if target != "/work" or not source.startswith("/"):
            raise RefusedError("the only volume is the checkout, at /work")
        line += ["--bind", source, target]
    line += ["--chdir", (given.get("--workdir") or [config.get("WorkingDir") or "/"])[0]]
    line.append("--clearenv")
    for key, value in env.items():
        line += ["--setenv", key, value]
    return [*line, "--", *(config.get("Entrypoint") or []), *command], name


def run(args: list[str]) -> int:
    reader, writer = os.pipe()
    line, name = bwrap(args, writer)
    pid_file = _state() / name
    process = subprocess.Popen(line, pass_fds=(writer,), stdin=subprocess.DEVNULL)
    os.close(writer)
    pid_file.write_text(str(process.pid))
    try:
        with os.fdopen(reader) as status:
            said = [json.loads(entry) for entry in status if entry.strip()]
        code = process.wait()
    finally:
        pid_file.unlink(missing_ok=True)
    # bwrap reports the command's exit code only if the command was started.
    ran = [entry["exit-code"] for entry in said if "exit-code" in entry]
    if ran:
        return int(ran[-1])
    return 128 - code if code < 0 else NOT_RUN


def kill(name: str) -> int:
    try:
        pid = int((_state() / Path(name).name).read_text())
    except (OSError, ValueError):
        print(f"no such container: {name}", file=sys.stderr)
        return 1
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)  # the namespace's init dies with it
    return 0


def main(args: list[str]) -> int:
    try:
        if args[:1] == ["run"]:
            return run(args[1:])
        if args[:1] == ["kill"] and len(args) == 2:
            return kill(args[1])
        raise RefusedError(f"unknown command {' '.join(args[:1])}")
    except (RefusedError, images.ImageError, OSError) as exc:
        print(f"sandbox: {exc}", file=sys.stderr)
        return NOT_RUN


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
