#!/usr/bin/env python3
"""Build one benchmark repository's grading image: ``build.py ENV --tag NAME``.

The build context is the manifests (envs.json) of the repository at its ``lock_commit`` and
this directory's own files, nothing else: no source, test or fixture can end up in an image.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENVS = json.loads((HERE / "envs.json").read_text())


def fetch(environment: str, directory: Path) -> None:
    """The repository at its lock commit, fetched into a new repository in ``directory``."""
    env = ENVS[environment]
    url = f"https://github.com/{env['repository']}"
    subprocess.run(["git", "init", "-q", str(directory)], check=True)
    subprocess.run(
        ["git", "-C", str(directory), "fetch", "-q", "--depth=1", url, env["lock_commit"]],
        check=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=sorted(ENVS))
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    env = ENVS[args.environment]
    with tempfile.TemporaryDirectory() as scratch:
        repository, context = Path(scratch, "repository"), Path(scratch, "context")
        fetch(args.environment, repository)
        for name in env["manifests"]:
            to = context / name
            to.parent.mkdir(parents=True, exist_ok=True)
            show = ["git", "-C", str(repository), "show", f"{env['lock_commit']}:{name}"]
            to.write_bytes(subprocess.run(show, check=True, stdout=subprocess.PIPE).stdout)
        command = ["docker", "buildx", "build", "--load", "--platform", "linux/amd64"]
        # One plain manifest, so the digest is the image's own.
        command += ["--provenance=false", "--sbom=false", "--tag", args.tag]
        command += ["--file", str(HERE / args.environment / "Dockerfile")]
        command += ["--build-context", f"image={HERE}"]
        for key, value in {
            "org.opencontainers.image.source": "https://github.com/allenheltondev/llm-eval-harness",
            "org.opencontainers.image.description": f"Grading environment: {args.environment}",
            "dev.nimbus.grading.repository": env["repository"],
            "dev.nimbus.grading.lock-commit": env["lock_commit"],
        }.items():
            command += ["--label", f"{key}={value}"]
        # Behind a proxy that re-signs TLS: its CA, for the build alone.
        if ca := os.environ.get("GRADING_BUILD_CA"):
            command += ["--secret", f"id=ca,src={ca}", "--network=host"]
            command += ["--build-arg", "HTTPS_PROXY", "--build-arg", "HTTP_PROXY"]
        subprocess.run([*command, str(context)], check=True)


if __name__ == "__main__":
    main()
