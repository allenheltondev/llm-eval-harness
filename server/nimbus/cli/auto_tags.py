"""The tags ``nimbus eval`` adds on its own: which repository, and which suite.

``repo:<owner>/<name>`` comes from ``GITHUB_REPOSITORY`` when it is set (GitHub
Actions sets it), else from the ``origin`` remote of the git checkout holding
the suite file (the working directory, without one). Only GitHub remotes count;
anything else -- no git, no checkout, no ``origin``, another host, a URL that
does not parse -- simply adds no tag. Never an error: a tag is a convenience,
and an evaluation must not fail for want of one.

``suite:<name>`` comes from the suite's ``name``, with anything a tag cannot
hold turned into ``-``.

``--no-auto-tags`` turns both off. See ``docs/cli.md``.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from nimbus.evals import tags as tagging

#: How long ``git remote get-url`` may take before the tag is given up on.
GIT_TIMEOUT_SECONDS = 5

_OWNER_NAME = re.compile(r"^(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<name>[A-Za-z0-9._-]+)$")
#: ``https://github.com/o/n``, ``ssh://git@github.com/o/n``, with optional
#: credentials and port (credentials are matched only to be dropped).
_URL = re.compile(r"^(?:https?|ssh|git)://(?:[^@/]+@)?github\.com(?::\d+)?/(?P<path>.+)$", re.I)
#: The scp-like form: ``git@github.com:o/n.git``.
_SCP = re.compile(r"^(?:[^@/:]+@)?github\.com:(?P<path>[^/].*)$", re.I)
_NOT_TAG_CHARS = re.compile(r"[^A-Za-z0-9._:/@-]+")


def valid(tag: str) -> bool:
    """Whether ``tag`` is one the server accepts."""
    return len(tag) <= tagging.MAX_TAG_LENGTH and re.fullmatch(tagging.TAG_PATTERN, tag) is not None


def github_repo(url: str) -> str | None:
    """``owner/name`` from a GitHub remote URL (https or ssh); ``None`` otherwise."""
    url = url.strip()
    match = _URL.match(url) or _SCP.match(url)
    if match is None:
        return None
    path = match.group("path").rstrip("/")
    path = path.removesuffix(".git")
    found = _OWNER_NAME.match(path)
    return f"{found.group('owner')}/{found.group('name')}" if found else None


def git_origin_url(directory: Path) -> str | None:
    """``git remote get-url origin`` run in ``directory``; ``None`` on any failure."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(directory), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    url = completed.stdout.strip()
    return url if completed.returncode == 0 and url else None


def repo_tag(directory: Path, environ: Mapping[str, str] | None = None) -> str | None:
    """``repo:<owner>/<name>`` for the repository the evaluation comes from, if known."""
    environ = os.environ if environ is None else environ
    from_actions = environ.get("GITHUB_REPOSITORY", "").strip()
    if from_actions:
        repo = from_actions if _OWNER_NAME.match(from_actions) else None
    else:
        url = git_origin_url(directory)
        repo = github_repo(url) if url else None
    return f"repo:{repo}" if repo and valid(f"repo:{repo}") else None


def suite_tag(name: str | None) -> str | None:
    """``suite:<name>``, with characters a tag cannot hold replaced; ``None`` without a name."""
    slug = _NOT_TAG_CHARS.sub("-", (name or "").strip())
    slug = re.sub(r"^[^A-Za-z0-9]+", "", slug).rstrip("-")
    tag = f"suite:{slug}"[: tagging.MAX_TAG_LENGTH]
    return tag if slug and valid(tag) else None


def automatic(directory: Path, suite_name: str | None) -> list[str]:
    """The tags ``nimbus eval`` adds unless told ``--no-auto-tags``."""
    return [tag for tag in (repo_tag(directory), suite_tag(suite_name)) if tag]
