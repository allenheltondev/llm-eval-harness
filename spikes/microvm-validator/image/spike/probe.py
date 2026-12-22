"""What code in the sandbox can see and reach. Prints one JSON object.

Run twice: in the sandbox, as a hidden test would be, and outside it as the same user. The
second is the control: "unreachable" means nothing where nothing was reachable to begin with.
"""

from __future__ import annotations

import json
import os
import socket
import sys

TARGETS = {
    "instance_metadata": ("169.254.169.254", 80),
    "container_credentials": ("169.254.170.2", 80),
    "internet": ("1.1.1.1", 443),
    "hook_port": ("127.0.0.1", 9000),
}


def reaches(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=3).close()
    except OSError:
        return False
    return True


def resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, 443)
    except OSError:
        return False
    return True


def writable(directory: str) -> bool:
    path = os.path.join(directory, f".probe-{os.getpid()}")
    try:
        with open(path, "x"):
            pass
        os.unlink(path)
    except OSError:
        return False
    return True


def main(secret: str) -> None:
    with open("/proc/net/dev") as table:
        interfaces = sorted(line.split(":")[0].strip() for line in table if ":" in line)
    with open("/proc/self/status") as status:
        fields = dict(line.rstrip("\n").split(":\t", 1) for line in status if ":\t" in line)
    print(
        json.dumps(
            {
                "uid": os.getuid(),
                "capabilities": int(fields["CapEff"], 16) | int(fields["CapBnd"], 16),
                "no_new_privileges": fields.get("NoNewPrivs") == "1",
                "interfaces": interfaces,
                "reaches": sorted(name for name, at in TARGETS.items() if reaches(at)),
                "resolves_names": resolves("sts.amazonaws.com"),
                "sees_secret": os.path.exists(secret),
                "sees_nimbus": os.path.exists("/opt/nimbus") or os.path.exists("/opt/spike"),
                "aws_environment": sorted(k for k in os.environ if k.startswith("AWS")),
                "processes": sum(name.isdigit() for name in os.listdir("/proc")),
                "writable": [d for d in ("/", "/usr", "/etc", "/tmp", "/work") if writable(d)],
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1])
