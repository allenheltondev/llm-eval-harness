#!/usr/bin/env python3
"""Prove a grading image runs hidden tests: ``verify.py ENV IMAGE`` (from server/: ``uv run
python ../grading-images/verify.py ...``).

Each check is a fresh checkout of the repository at its lock commit with a probe laid over it,
run by :func:`nimbus.cli.bench_grading.run_command`: the function ``validate_bench`` and
``grade_bench`` both run hidden tests with. The probe is deleted with the checkout.

- **clean**: the probe imports repository code and packages, and asserts on a value the
  repository does not have. Its report must hold exactly that failure: the tests ran.
- **sentinel**: the value is added to the checkout's source first. Now it must pass, which it
  cannot if the import was of a copy in the image.
- **contents**: no repository code is in the image.

``docker`` is made to run as the microVM's sandbox does (read-only image, fresh /tmp, /var/tmp
and /run, no capabilities), which plain docker does not. ``--sandbox`` uses that sandbox
itself (nimbus.worker.microvm.sandbox); it needs root, bubblewrap and a published image.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
UID = 1000

LIKE_THE_SANDBOX = """#!/bin/sh
if [ "$1" = run ]; then
  shift
  set -- run --read-only --cap-drop ALL --tmpfs /tmp:exec --tmpfs /var/tmp:exec \\
    --tmpfs /run:exec "$@"
fi
exec {docker} "$@"
"""
THE_SANDBOX = """#!/bin/sh
PYTHONPATH={server} exec {python} -P -m nimbus.worker.microvm.sandbox "$@"
"""

VITEST_CONFIG = """import {{ defineConfig }} from "vitest/config";
export default defineConfig({{
  test: {{
    include: ["{include}"],
    reporters: ["junit"],
    outputFile: "{report}",
  }},
}});
"""

#: Per environment: the hidden files, the command, the report, and the source the sentinel is
#: added to. ``NONCE`` is a value of this run's own.
PROBES: dict[str, dict[str, Any]] = {
    "kids-and-dragons": {
        "files": {
            "vitest.hidden-0.config.ts": VITEST_CONFIG.format(
                include="packages/server/src/hidden-0.test.ts", report="hidden-0.xml"
            ),
            "packages/server/src/hidden-0.test.ts": """import { realpathSync } from "node:fs";
import express from "express";
import { z } from "zod";
import { expect, it } from "vitest";
import * as shared from "@kad/shared";
it("resolves packages and every workspace", () => {
  expect(typeof express).toBe("function");
  expect(z.string().parse("a")).toBe("a");
  for (const name of ["canon", "client", "server", "shared"])
    expect(realpathSync(`/node_modules/@kad/${name}`)).toBe(`/work/packages/${name}`);
});
it("sees the checkout's @kad/shared", () => {
  expect((shared as Record<string, unknown>).GRADING_SENTINEL).toBe("NONCE");
});
""",
        },
        "command": "npx vitest run --config vitest.hidden-0.config.ts",
        "report": "hidden-0.xml",
        "source": "packages/shared/src/index.ts",
        "sentinel": 'export const GRADING_SENTINEL = "NONCE";',
    },
    "audio-enhancer": {
        "files": {
            "web/vitest.hidden-0.config.ts": VITEST_CONFIG.format(
                include="src/hidden-0.test.ts", report="hidden-0.xml"
            ),
            "web/src/hidden-0.test.ts": """import { createElement } from "react";
import { renderToString } from "react-dom/server";
import Markdown from "react-markdown";
import { expect, it } from "vitest";
import * as offscript from "../../api/src/offscript";
it("resolves packages", () => {
  expect(renderToString(createElement(Markdown, null, "*a*"))).toContain("<em>a</em>");
});
it("sees the checkout's source", () => {
  expect((offscript as Record<string, unknown>).GRADING_SENTINEL).toBe("NONCE");
});
""",
        },
        "command": "cd web && npx vitest run --config vitest.hidden-0.config.ts",
        "report": "web/hidden-0.xml",
        "source": "api/src/offscript.ts",
        "sentinel": 'export const GRADING_SENTINEL = "NONCE";',
    },
    "llm-eval-harness": {
        "files": {
            "server/tests/test_hidden_0.py": """import subprocess
import sys

import nimbus


async def test_resolves_packages_and_the_checkout(client):
    assert (await client.get("/api/v1/health")).status_code == 200
    assert nimbus.__file__ == "/work/server/nimbus/__init__.py"
    code = "import nimbus; print(nimbus.__file__)"
    found = subprocess.run([sys.executable, "-c", code], cwd="/", capture_output=True, text=True)
    assert found.stdout.strip() == nimbus.__file__


def test_sees_the_checkouts_source():
    assert getattr(nimbus, "GRADING_SENTINEL", None) == "NONCE"
""",
        },
        "command": "python -m pytest server/tests/test_hidden_0.py --junitxml=hidden-0.xml",
        "report": "hidden-0.xml",
        "source": "server/nimbus/__init__.py",
        "sentinel": 'GRADING_SENTINEL = "NONCE"',
    },
}

#: Prints whatever of the repository, or of a build, an image holds. ``/work`` is empty in it.
CONTENTS = """
find /work /deps -mindepth 1 2>/dev/null
find /node_modules/@kad -mindepth 1 ! -type l 2>/dev/null
find / -xdev -path /usr/local/lib/node_modules/npm -prune -o \\( -name 'vitest.hidden*' \
  -o -name 'test_hidden*' -o -name .npmrc -o -name .netrc -o -name .git-credentials \
  -o -name reference.patch -o -name 'nimbus*' \\) -print 2>/dev/null
echo searched
"""


def checkout_of(environment: str) -> tuple[str, bytes]:
    """The repository's lock commit, and a tar of its files there."""
    spec = importlib.util.spec_from_file_location("grading_build", HERE / "build.py")
    assert spec and spec.loader
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    commit = build.ENVS[environment]["lock_commit"]
    with tempfile.TemporaryDirectory() as directory:
        build.fetch(environment, Path(directory))
        archive = ["git", "-C", directory, "archive", commit]
        return commit, subprocess.run(archive, check=True, stdout=subprocess.PIPE).stdout


def as_user() -> None:
    """Stop being root, as hidden tests never run as it. The docker daemon can still be asked."""
    daemon = Path("/var/run/docker.sock")
    os.setgroups([daemon.stat().st_gid] if daemon.exists() else [])
    os.setgid(UID)
    os.setuid(UID)


def check(name: str, ok: bool, detail: object = "") -> bool:
    print(f"{'ok  ' if ok else 'FAIL'} {name} {detail}", flush=True)
    return ok


def probe(environment: str, image: str, packed: bytes, sentinel: bool) -> bool:
    from nimbus.cli import bench_grading

    spec, nonce = PROBES[environment], secrets.token_hex(8)
    workspace = Path(tempfile.mkdtemp(prefix="nimbus-grading-verify-"))
    try:
        subprocess.run(["tar", "-x", "-C", str(workspace)], input=packed, check=True)
        if list(workspace.rglob("node_modules")):
            return check("checkout", False, "holds a node_modules")
        for path, text in spec["files"].items():
            (workspace / path).write_text(text.replace("NONCE", nonce))
        if sentinel:
            with (workspace / spec["source"]).open("a") as out:
                out.write("\n" + spec["sentinel"].replace("NONCE", nonce) + "\n")
        seen: dict[str, frozenset[str]] = {}
        run = bench_grading.run_command(
            {"command": spec["command"], "report": spec["report"], "expected_total": 2},
            workspace,
            300,
            seen=seen,
            sandbox={"runtime": "docker", "image": image, "network": "none"},
        )
        wanted = ("passed", 2, 0) if sentinel else ("failed", 1, 1)
        found = (run["status"], run.get("passed"), run.get("failed"))
        ok = check("sentinel" if sentinel else "clean", found == wanted, (*found, run["exit_code"]))
        if not ok:
            print(run.get("reason"), sorted(seen.get("failures", ())), run["output_tail"])
        return ok
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def checks(environment: str, image: str, packed: bytes, sandbox: bool) -> bool:
    results = [probe(environment, image, packed, sentinel) for sentinel in (False, True)]
    if sandbox:
        from nimbus.worker.microvm import images

        root = str(images.location(image) / "root")
        command = ["bwrap", "--unshare-all", "--ro-bind", root, "/", "--dev", "/dev"]
        command += ["/bin/sh", "-c", CONTENTS]
    else:
        command = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh"]
        command += [image, "-c", CONTENTS]
    listed = subprocess.run(command, capture_output=True, text=True, check=False)
    held = listed.stdout.split()
    # The last word of a search that ran; anything on stderr, and it did not.
    clean = listed.returncode == 0 and held == ["searched"] and not listed.stderr
    return all([*results, check("contents", clean, listed.stderr[-300:] or held)])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=sorted(PROBES))
    parser.add_argument("image")
    parser.add_argument("--sandbox", action="store_true")
    args = parser.parse_args()
    docker = shutil.which("docker")
    server = HERE.parent / "server"
    sys.path.insert(0, str(server))
    if args.sandbox:
        from nimbus.worker.microvm import images

        images.pull(args.image)
    commit, packed = checkout_of(args.environment)
    print(f"{args.environment} at {commit} in {args.image}", flush=True)
    with tempfile.TemporaryDirectory() as scratch:
        shim = Path(scratch, "bin", "docker")
        shim.parent.mkdir()
        text = THE_SANDBOX if args.sandbox else LIKE_THE_SANDBOX
        shim.write_text(text.format(docker=docker, server=server, python=sys.executable))
        shim.chmod(0o755)
        os.chmod(scratch, 0o755)
        os.environ["PATH"] = f"{shim.parent}:{os.environ['PATH']}"
        # A child that is not root, so that this process can remove what root made.
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                if os.getuid() == 0:
                    as_user()
                os.environ["HOME"] = "/tmp"
                code = 0 if checks(args.environment, args.image, packed, args.sandbox) else 1
            finally:
                sys.stdout.flush()
                os._exit(code)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


if __name__ == "__main__":
    raise SystemExit(main())
