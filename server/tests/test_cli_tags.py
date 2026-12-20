"""The tags ``nimbus eval`` adds on its own (nimbus.cli.auto_tags).

``tests/conftest.py`` turns the git lookup off for every test, so where a test
happens to run never tags its evaluations. This module keeps a reference to the
real lookup, taken at import (before any fixture runs), to test it directly.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path

import pytest

from nimbus.cli import auto_tags, commands
from nimbus.evals.schemas import EvaluationRequest

REAL_GIT_ORIGIN_URL = auto_tags.git_origin_url


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        ("https://github.com/acme/app", "acme/app"),
        ("https://github.com/acme/app.git", "acme/app"),
        ("https://github.com/acme/app/", "acme/app"),
        ("http://github.com/acme/my.app.git", "acme/my.app"),
        ("https://x-access-token:secret@github.com/acme/app.git", "acme/app"),
        ("ssh://git@github.com/acme/app.git", "acme/app"),
        ("ssh://git@github.com:22/acme/app", "acme/app"),
        ("git@github.com:acme/app.git", "acme/app"),
        ("github.com:acme/app", "acme/app"),
        ("  git@GitHub.com:Acme/App.git\n", "Acme/App"),
    ],
)
def test_github_remotes_name_their_repository(url, repo):
    assert auto_tags.github_repo(url) == repo


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/acme/app.git",
        "git@bitbucket.org:acme/app.git",
        "https://github.com.evil.example/acme/app",
        "https://github.com/acme",
        "https://github.com/acme/app/tree/main",
        "git@github.com:/acme/app.git",
        "/srv/git/app.git",
        "",
    ],
)
def test_anything_else_names_none(url):
    assert auto_tags.github_repo(url) is None


def test_github_repository_is_used_when_set(tmp_path, monkeypatch):
    monkeypatch.setattr(auto_tags, "git_origin_url", lambda d: pytest.fail("read git"))

    assert auto_tags.repo_tag(tmp_path, {"GITHUB_REPOSITORY": "acme/app"}) == "repo:acme/app"
    assert auto_tags.repo_tag(tmp_path, {"GITHUB_REPOSITORY": "not a repo"}) is None


def test_without_github_repository_the_origin_remote_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(auto_tags, "git_origin_url", lambda d: "git@github.com:acme/app.git")
    assert auto_tags.repo_tag(tmp_path, {"GITHUB_REPOSITORY": " "}) == "repo:acme/app"

    monkeypatch.setattr(auto_tags, "git_origin_url", lambda d: "https://gitlab.com/a/b")
    assert auto_tags.repo_tag(tmp_path, {}) is None

    monkeypatch.setattr(auto_tags, "git_origin_url", lambda d: None)
    assert auto_tags.repo_tag(tmp_path, {}) is None


def test_the_process_environment_is_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/from-env")

    assert auto_tags.repo_tag(tmp_path) == "repo:acme/from-env"


def test_a_repo_name_too_long_for_a_tag_is_no_tag(tmp_path):
    long_name = "a" * 100
    assert auto_tags.repo_tag(tmp_path, {"GITHUB_REPOSITORY": f"acme/{long_name}"}) is None


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_the_real_lookup_reads_a_checkouts_origin(tmp_path, monkeypatch):
    # No url.<base>.insteadOf in the machine's git config may rewrite the remote.
    for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@github.com:acme/app.git"],
        check=True,
    )
    (tmp_path / "suites").mkdir()

    assert REAL_GIT_ORIGIN_URL(tmp_path / "suites") == "git@github.com:acme/app.git"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_the_real_lookup_is_none_outside_a_checkout_or_without_origin(tmp_path):
    assert REAL_GIT_ORIGIN_URL(tmp_path / "does-not-exist") is None
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert REAL_GIT_ORIGIN_URL(tmp_path) is None


@pytest.mark.parametrize("error", [FileNotFoundError("git"), subprocess.TimeoutExpired(["git"], 5)])
def test_no_git_or_a_hung_git_is_no_tag_not_an_error(tmp_path, monkeypatch, error):
    def explode(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", explode)

    assert REAL_GIT_ORIGIN_URL(tmp_path) is None


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("faq", "suite:faq"),
        ("Order Triage", "suite:Order-Triage"),
        ("  --billing / refunds!  ", "suite:billing-/-refunds"),
        ("x" * 200, "suite:" + "x" * 94),
        ("!!!", None),
        ("", None),
        (None, None),
    ],
)
def test_a_suite_name_becomes_a_tag(name, tag):
    assert auto_tags.suite_tag(name) == tag


def _args(**fields) -> argparse.Namespace:
    return argparse.Namespace(**{"tag": None, "no_auto_tags": False, "suite": None, **fields})


def test_cli_tags_puts_given_tags_first_then_the_automatic_ones(tmp_path, monkeypatch):
    seen: list[Path] = []
    monkeypatch.setattr(
        auto_tags, "git_origin_url", lambda d: seen.append(d) or "https://github.com/a/b"
    )

    tags = commands.cli_tags(_args(tag=["x"], suite=tmp_path / "s.yaml"), "faq")

    assert tags == ["x", "repo:a/b", "suite:faq"]
    assert seen == [tmp_path]


def test_no_auto_tags_keeps_only_the_given_ones(monkeypatch):
    monkeypatch.setattr(auto_tags, "git_origin_url", lambda d: pytest.fail("read git"))

    assert commands.cli_tags(_args(tag=["x"], no_auto_tags=True), "faq") == ["x"]


def test_a_bare_namespace_and_a_suite_name_that_is_no_string_add_nothing(monkeypatch):
    monkeypatch.setattr(auto_tags, "git_origin_url", lambda d: None)

    assert commands.cli_tags(argparse.Namespace(), {"not": "a name"}) == []


def _suite_request(**fields) -> EvaluationRequest:
    return EvaluationRequest.model_validate(
        {
            "kind": "suite",
            "suite": {"run_config": {"model_id": "m"}, "cases": [{"id": "a", "input": "q"}]},
            **fields,
        }
    )


def test_an_untagged_request_is_sent_without_tags():
    body = commands._remote_payload(_suite_request())

    assert "tags" not in body
    assert "tags" not in body["suite"]


def test_a_suites_tags_travel_as_the_requests():
    request = _suite_request(tags=["a"])
    request.suite.tags = ["b"]  # type: ignore[union-attr]

    body = commands._remote_payload(request)

    assert body["tags"] == ["a"]
    assert "tags" not in body["suite"]
