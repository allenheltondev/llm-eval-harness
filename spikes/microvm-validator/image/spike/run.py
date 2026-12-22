"""One run of the spike in a microVM: facts, the image, the isolation probe, the gates.

Prints one ``SPIKE RESULT {...}`` line, which spike.sh reads from the log. Runs as root;
everything after the image is unpacked runs as ``validator``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/opt/spike")
import images  # noqa: E402

UID = GID = 1000
ENVIRONMENT = {
    "PATH": "/opt/spike/bin:/usr/local/bin:/usr/bin:/bin",
    "PYTHONPATH": "/opt/nimbus/lib",
    "PYTHONDONTWRITEBYTECODE": "1",
    "HOME": "/home/validator",
    "LANG": "C.UTF-8",
}
EXPECTED = Path("/opt/spike/expected.json")


def as_validator(argv: list[str], timeout: float) -> str:
    done = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
        user=UID,
        group=GID,
        extra_groups=[],
        cwd="/tmp",
        env=ENVIRONMENT,
    )
    if done.returncode != 0:
        raise RuntimeError(f"{Path(argv[0]).name} exited {done.returncode}: {done.stdout[-300:]}")
    return done.stdout


def facts() -> dict[str, Any]:
    status = Path("/proc/self/status").read_text()
    memory = Path("/proc/meminfo").read_text().split("\n", 1)[0].split()[1]
    return {
        "machine": platform.machine(),
        "kernel": platform.release(),
        "root_capabilities": status.split("CapEff:\t", 1)[1].split("\n", 1)[0],
        "memory_mb": int(memory) // 1024,
        "cpus": os.cpu_count(),
        "disk_free_gb": round(shutil.disk_usage("/var/lib").free / 1e9, 1),
        "bubblewrap": subprocess.run(
            ["bwrap", "--version"], capture_output=True, text=True, check=False
        ).stdout.strip(),
    }


def probe(image: str) -> dict[str, Any]:
    """The probe in the sandbox, and outside it as the same user."""
    # Stands for what a real run would hold on disk, readable by the sandbox's own user.
    secret = Path(tempfile.mkdtemp(prefix="spike-secret-")) / "token"
    secret.write_text("not a secret")
    os.chown(secret.parent, UID, GID)
    os.chown(secret, UID, GID)
    work = Path(tempfile.mkdtemp(prefix="spike-work-"))
    os.chown(work, UID, GID)
    shutil.copy("/opt/spike/probe.py", work / "probe.py")
    os.chmod(work / "probe.py", 0o644)
    options = ["--rm", "--name", "probe", "--network", "none", "--user", f"{UID}:{GID}"]
    mount = ["--env", "HOME=/tmp", "--volume", f"{work}:/work", "--workdir", "/work"]
    command = ["python3", "/work/probe.py", str(secret)]
    try:
        inside = as_validator(["docker", "run", *options, *mount, image, *command], 60)
        outside = as_validator(["python3.12", str(work / "probe.py"), str(secret)], 60)
    finally:
        shutil.rmtree(work)
        shutil.rmtree(secret.parent)
    return {"inside": json.loads(inside), "outside": json.loads(outside)}


def leaks(inside: dict[str, Any]) -> list[str]:
    """What the sandbox let through that it must not."""
    wanted = {
        "uid": UID,
        "capabilities": 0,
        "no_new_privileges": True,
        "interfaces": ["lo"],
        "reaches": [],
        "resolves_names": False,
        "sees_secret": False,
        "sees_nimbus": False,
        "aws_environment": [],
        "writable": ["/tmp", "/work"],
    }
    return sorted(name for name, value in wanted.items() if inside.get(name) != value)


def survivors() -> int:
    """Processes of the never-ending test still alive after its run was killed."""
    found = 0
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                found += (entry / "cmdline").read_bytes().startswith(b"sleep\x00600")
            except OSError:
                continue
    return found


def main(payload: dict[str, Any]) -> dict[str, Any]:
    image = payload["image"]
    result: dict[str, Any] = {"ok": False, "image": image, "failed": [], "seconds": {}}

    def step(name: str, action: Any) -> Any:
        started = time.monotonic()
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 - every step's failure is an answer
            result["failed"].append(f"{name}: {type(exc).__name__}: {exc}"[:400])
            return None
        finally:
            result["seconds"][name] = round(time.monotonic() - started, 1)

    result["facts"] = step("facts", facts)
    result["pulled"] = step("image", lambda: images.pull(image))
    if result["pulled"] is None:
        return result  # and nothing runs anywhere else instead
    result["probe"] = step("probe", lambda: probe(image))
    if result["probe"]:
        result["failed"] += [f"isolation: {name}" for name in leaks(result["probe"]["inside"])]
    answered = step(
        "gates", lambda: json.loads(as_validator(["python3.12", "/opt/spike/cases.py", image], 900))
    )
    if answered is not None:
        expected = json.loads(EXPECTED.read_text())
        result["gates"] = {
            name: "ok" if found["ok"] else f"{found['failing_gate']}: {found['error']}"
            for name, found in answered.items()
        }
        if expected["image"] != image:
            result["same_as_docker"] = None  # nothing to compare with: another image
        else:
            wanted = expected["cases"]
            differ = sorted(n for n in {*wanted, *answered} if wanted.get(n) != answered.get(n))
            result["same_as_docker"] = not differ
            result["failed"] += [f"differs from docker: {name}" for name in differ]
        if survivors():
            result["failed"].append("a killed test left processes behind")
    result["ok"] = not result["failed"]
    return result


if __name__ == "__main__":
    # "ok" comes first in the line whatever else is in it: spike.sh looks for it.
    print("SPIKE RESULT " + json.dumps(main(json.loads(sys.argv[1]))), flush=True)
