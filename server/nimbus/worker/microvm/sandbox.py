"""``docker``, as far as the bench validator uses it, over bubblewrap.

    info | image inspect IMAGE | pull --quiet IMAGE | kill NAME
    run --rm --name N --network none --user UID:GID --env K=V --volume D:/work
        --workdir /work IMAGE@sha256:... COMMAND...

There is no daemon: root unpacks the image (:mod:`.hooks`, :mod:`.images`), and ``run`` makes
it the root filesystem of new namespaces with no network. The gates
(:mod:`nimbus.cli.bench_grading`) run unchanged with this as their container runtime.

Fails closed: an option it does not know, any network but ``none``, an image that is not
unpacked, or a user other than its caller is exit 125, docker's "the container never ran".
The command then has not been run, here or anywhere.

Unlike docker's: the root filesystem is read-only, with a fresh /tmp, /var/tmp and /run
(docker's is writable, wherever the image lets the user write). And there is no seccomp
filter; the microVM is the boundary behind this one.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

from nimbus.worker.microvm import images

NOT_RUN = 125
PULLS = "/run/nimbus/pull.sock"
CREDENTIAL = "/run/nimbus/credential.sock"
#: What every run is given, whatever its image.
ISOLATION = [
    *("--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts"),
    "--unshare-cgroup-try",
    *("--hostname", "sandbox", "--die-with-parent", "--new-session", "--cap-drop", "ALL"),
]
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
        *ISOLATION,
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
    # No environment: bwrap is the sandbox's first process, and the tests can read its own.
    process = subprocess.Popen(
        line,
        executable=shutil.which(line[0]),
        pass_fds=(writer,),
        stdin=subprocess.DEVNULL,
        env={},
    )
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


def info() -> int:
    """Whether a sandbox can be made here at all, and has no network but its own loopback."""
    line = ["bwrap", *ISOLATION, "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev"]
    done = subprocess.run(
        [*line, "--", "/bin/cat", "/proc/net/dev"], capture_output=True, text=True, check=False
    )
    found = [row.split(":")[0].strip() for row in done.stdout.splitlines() if ":" in row]
    if done.returncode == 0 and found == ["lo"]:
        return 0
    print(f"sandbox: cannot be made here: {done.stderr.strip() or found}", file=sys.stderr)
    return 1


def _ask(path: str, question: str) -> str:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(path)
        connection.sendall(f"{question}\n".encode())
        return connection.makefile("r", encoding="utf-8").read()


def credential() -> int:
    """Print git's credential, as long as root still gives it (hooks.serve_credential)."""
    answer = _ask(CREDENTIAL, "get")
    print(answer, end="")
    return 0 if answer else 1


def close_credential() -> None:
    """Have root forget the credential. Raises unless it says it has."""
    if _ask(CREDENTIAL, "close") != "closed":
        raise RefusedError("the credential could not be taken away")


def pull(image: str) -> int:
    """Have root unpack the image (hooks.serve_pulls)."""
    answer = _ask(PULLS, image)
    if answer == "ok":
        return 0
    print(f"sandbox: {answer or 'image_pull_failed'}", file=sys.stderr)
    return 1


def main(args: list[str]) -> int:
    try:
        if args == ["info"]:
            return info()
        if args[:2] == ["image", "inspect"] and len(args) == 3:
            return 0 if (images.location(args[2]) / "config.json").is_file() else 1
        if args[:2] == ["pull", "--quiet"] and len(args) == 3:
            return pull(args[2])
        if args == ["credential"]:
            return credential()
        if args[:1] == ["run"]:
            return run(args[1:])
        if args[:1] == ["kill"] and len(args) == 2:
            return kill(args[1])
        raise RefusedError(f"unknown command {' '.join(args[:1])}")
    except (RefusedError, images.ImageError, OSError) as exc:
        print(f"sandbox: {exc}", file=sys.stderr)
        return NOT_RUN


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
