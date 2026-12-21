"""Hidden tests: the suite's spec, how a run of the command reads, and a grade's verdict."""

from __future__ import annotations

import pytest

from nimbus.agentjobs import hidden_tests as hidden

SHA = "a" * 40
SPEC = {
    "ref": "refs/nimbus/hidden/ogf-507-v1",
    "sha": SHA,
    "paths": ["tests/hidden/"],
    "command": "npx vitest run tests/hidden --reporter=junit --outputFile=hidden-report.xml",
    "report": "hidden-report.xml",
    "expected_total": 4,
}


def test_a_complete_spec_has_no_problems_and_keeps_only_its_own_keys():
    assert hidden.spec_problems(SPEC, "t") == []
    assert hidden.normalized({**SPEC, "extra": 1}) == SPEC


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"ref": "refs/heads/hidden"}, "t.ref"),
        ({"ref": "refs/tags/hidden"}, "t.ref"),
        ({"ref": "refs/pull/3/head"}, "t.ref"),
        ({"ref": "refs/nimbus/../heads/x"}, "t.ref"),
        ({"ref": "refs/nimbus/.hidden"}, "t.ref"),
        ({"ref": "refs/nimbus/x.lock"}, "t.ref"),
        ({"ref": "hidden"}, "t.ref"),
        ({"ref": 3}, "t.ref"),
        ({"sha": "abc123"}, "t.sha"),
        ({"sha": None}, "t.sha"),
        ({"paths": []}, "t.paths"),
        ({"paths": "tests"}, "t.paths"),
        ({"paths": ["../etc"]}, "t.paths"),
        ({"paths": ["a/.git/config"]}, "t.paths"),
        ({"paths": ["-rf"]}, "t.paths"),
        ({"paths": [""]}, "t.paths"),
        ({"paths": [7]}, "t.paths"),
        ({"paths": ["a b"]}, "t.paths"),
        ({"command": ""}, "t.command"),
        ({"command": "a\nb"}, "t.command"),
        ({"command": "x" * 1001}, "t.command"),
        # A pinned count and a report are what a pass is read from: neither is optional.
        ({"expected_total": None}, "t.expected_total"),
        ({"expected_total": 0}, "t.expected_total"),
        ({"expected_total": True}, "t.expected_total"),
        ({"report": None}, "t.report"),
        ({"report": "../report.xml"}, "t.report"),
        ({"report": "reports/"}, "t.report"),
        ({"report": "/tmp/report.xml"}, "t.report"),
        ({"expectedTotal": 3}, "unknown key 'expectedTotal'"),
    ],
)
def test_spec_problems_are_named(change, problem):
    problems = hidden.spec_problems({**SPEC, **change}, "t")
    assert any(problem in line for line in problems), problems


def test_a_spec_that_is_not_a_mapping_is_one_problem():
    assert hidden.spec_problems(["x"], "t") == [
        "t: expected a mapping of ref, sha, paths, command, report, expected_total"
    ]


@pytest.mark.parametrize(
    ("command", "paths", "manifest"),
    [
        ("npm test -- tests/hidden", ["tests/hidden/"], "package.json"),
        ("npm run test:hidden", ["tests/hidden/"], "package.json"),
        ("cd web && pnpm test", ["tests/hidden/"], "package.json"),
        ("yarn run hidden", ["tests/hidden/", "web/"], "package.json"),
        ("make hidden-test", ["tests/hidden/"], "Makefile"),
    ],
)
def test_a_command_that_runs_the_checkouts_own_script_needs_that_script_overlaid(
    command, paths, manifest
):
    """`npm test` runs whatever the pull request's package.json says it is."""
    problems = hidden.spec_problems({**SPEC, "command": command, "paths": paths}, "t")
    assert any("t.command" in line and manifest in line for line in problems), problems


@pytest.mark.parametrize(
    ("command", "paths"),
    [
        ("npm test -- tests/hidden", ["tests/hidden/", "package.json"]),
        ("make hidden-test", ["tests/hidden/", "GNUmakefile"]),
        ("cd web && pnpm test", ["web/tests/hidden/", "web/package.json"]),
        ("npx vitest run tests/hidden", ["tests/hidden/"]),
        ("python -m pytest tests/hidden --junitxml=hidden-report.xml", ["tests/hidden/"]),
        ("npm ci && npx vitest run", ["tests/hidden/"]),
    ],
)
def test_a_command_run_from_the_hidden_commits_own_files_is_fine(command, paths):
    assert hidden.spec_problems({**SPEC, "command": command, "paths": paths}, "t") == []


def junit(*cases: tuple[str, str], root: str = "testsuites") -> str:
    """A JUnit report of ``(name, result)`` cases: passed, failed, error or skipped."""
    body = "".join(
        f'<testcase classname="hidden.test_app" name="{name}">'
        + {"passed": "", "failed": "<failure/>", "error": "<error/>", "skipped": "<skipped/>"}[
            result
        ]
        + "</testcase>"
        for name, result in cases
    )
    suite = f'<testsuite name="hidden">{body}</testsuite>'
    return suite if root == "testsuite" else f"<testsuites>{suite}</testsuites>"


FOUR = [("a", "passed"), ("b", "passed"), ("c", "passed"), ("d", "passed")]


def test_a_report_counts_its_test_cases_and_names_them():
    report = hidden.read_report(
        junit(("a", "passed"), ("b", "failed"), ("c", "error"), ("d", "skipped"))
    )
    assert (report.passed, report.failed, report.errored, report.skipped) == (1, 1, 1, 1)
    assert report.total == 4
    # The same tests in another order, or under one bare suite, are the same tests.
    assert hidden.read_report(junit(*FOUR)).digest == hidden.read_report(junit(*FOUR[::-1])).digest
    assert (
        hidden.read_report(junit(*FOUR, root="testsuite")).digest
        == hidden.read_report(junit(*FOUR)).digest
    )
    renamed = [*FOUR[:3], ("z", "passed")]
    assert hidden.read_report(junit(*renamed)).digest != hidden.read_report(junit(*FOUR)).digest
    assert hidden.read_report("<testsuites/>").total == 0


@pytest.mark.parametrize(
    "text",
    [
        "",
        "ok 4 passed",
        "<testsuites><testsuite>",
        "<html><body>4 passed</body></html>",
        '<!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites>&a;</testsuites>',
        "<testsuites>" + " " * hidden.MAX_REPORT_BYTES + "</testsuites>",
    ],
)
def test_what_is_not_a_junit_report_is_unreadable(text):
    assert hidden.read_report(text) == hidden.UNREADABLE


def run(code, cases, **options):
    report = cases if cases is None or isinstance(cases, str) else hidden.read_report(junit(*cases))
    return hidden.outcome(code, report, expected_total=4, **options)


DIGEST = hidden.read_report(junit(*FOUR)).digest


@pytest.mark.parametrize(
    ("code", "cases", "options", "status", "reason"),
    [
        (0, FOUR, {}, "passed", None),
        (0, FOUR, {"tests_digest": DIGEST}, "passed", None),
        # A failing test case is a failure, whatever the exit code says.
        (1, [*FOUR[:3], ("d", "failed")], {}, "failed", None),
        (1, [("a", "failed"), ("b", "error"), *FOUR[2:]], {}, "failed", None),
        # A case that errored never asserted: not a pass, and not a failing test either.
        (0, [*FOUR[:3], ("d", "error")], {}, "failed", "tests_errored"),
        (1, [("a", "error")], {}, "failed", "tests_errored"),
        # Exit zero proves nothing: no report, fewer tests, a skipped one, other tests.
        (0, None, {}, "failed", "no_report"),
        (1, None, {}, "failed", "no_report"),
        (0, FOUR[:3], {}, "failed", "tests_missing"),
        (0, [*FOUR, ("e", "passed")], {}, "failed", "tests_missing"),
        (0, [*FOUR[:3], ("d", "skipped")], {}, "failed", "tests_missing"),
        (0, [], {}, "failed", "tests_missing"),
        (0, [*FOUR[:3], ("z", "passed")], {"tests_digest": DIGEST}, "failed", "tests_differ"),
        # Every case passed, and the command still failed.
        (2, FOUR, {}, "failed", "exit_nonzero"),
        # Nothing can be said of the code.
        (None, FOUR, {"timed_out": True}, "error", None),
        (None, None, {}, "error", None),
        (127, None, {}, "error", None),
        (126, FOUR, {}, "error", None),
        (-9, FOUR, {}, "error", None),
        (0, hidden.UNREADABLE, {}, "error", "unreadable_report"),
    ],
)
def test_a_run_is_read_from_its_report(code, cases, options, status, reason):
    result = run(code, cases, **options)
    assert (result["status"], result.get("reason")) == (status, reason)


def test_a_run_reports_what_its_report_held():
    result = run(1, [("a", "passed"), ("b", "failed"), ("c", "failed"), ("d", "skipped")])
    assert result == {
        "status": "failed",
        "passed": 1,
        "failed": 2,
        "errored": 0,
        "total": 4,
        "tests_digest": DIGEST,
    }


def test_only_a_failing_test_case_is_evidence_that_the_tests_caught_something():
    assert hidden.failed_a_test(run(1, [*FOUR[:3], ("d", "failed")]))
    # A build that broke, or a run that fell short some other way, is not.
    assert not hidden.failed_a_test(run(1, None))
    assert not hidden.failed_a_test(run(2, FOUR))
    assert not hidden.failed_a_test(run(0, FOUR[:3]))
    assert not hidden.failed_a_test(run(0, FOUR))
    assert not hidden.failed_a_test(run(None, None, timed_out=True))


def test_an_errored_case_or_one_the_reference_never_ran_is_no_such_evidence():
    """A collection or setup error (`<error>`) says the tests did not get to assert. And
    once the reference's test cases are known, only a failure of one of them counts."""
    assert not hidden.failed_a_test(run(1, [("tests/hidden.py", "error")]))
    known = hidden.read_report(junit(*FOUR)).names
    assert known == {f"hidden.test_app::{name}" for name in "abcd"}
    stray = run(1, [("collect", "failed")], known=known)
    assert stray["status"] == "failed" and stray["failed_known"] == 0
    assert not hidden.failed_a_test(stray)
    real = run(1, [("a", "failed"), ("collect", "failed")], known=known)
    assert real["failed_known"] == 1 and hidden.failed_a_test(real)


@pytest.mark.parametrize(
    ("command", "paths", "found"),
    [
        ("sh run-tests.sh", ["tests/hidden/"], ["run-tests.sh"]),
        ("bash -eu ./scripts/check.sh --fast", ["tests/"], ["scripts/check.sh"]),
        ("python3 tools/run.py && node --test tests/hidden", ["tests/hidden/"], ["tools/run.py"]),
        ("cd web && ./run-tests", ["web/tests/"], ["run-tests"]),
        (". ./env.sh; pytest tests/hidden", ["tests/hidden/"], ["env.sh"]),
        ("python -X dev -W error tools/run.py", ["tests/"], ["tools/run.py"]),
        # The hidden commit's own, the image's, or no file at all.
        ("sh tests/hidden/run.sh", ["tests/hidden/"], []),
        ("./tests/hidden/run", ["tests/hidden"], []),
        ("sh /opt/runner/run.sh", ["tests/hidden/"], []),
        ("python -m pytest tests/hidden --junitxml=report.xml", ["tests/hidden/"], []),
        ("sh -c 'pytest tests/hidden'", ["tests/hidden/"], []),
        ("go test ./... 2>&1 | go-junit-report > report.xml", ["hidden_test.go"], []),
        ("pytest 'unbalanced", ["tests/"], []),
    ],
)
def test_a_command_may_only_start_from_a_file_the_hidden_commit_supplies(command, paths, found):
    missing = [f for f in hidden.entrypoints(command) if not hidden.supplies(paths, f)]
    assert missing == found
    problems = hidden.spec_problems({**SPEC, "command": command, "paths": paths}, "t")
    assert [p for p in problems if "a file of the checkout under test" in p] == [
        f"t.command: it runs {name}, a file of the checkout under test; add it to paths so "
        "the hidden commit's own is the one run"
        for name in found
    ]


@pytest.mark.parametrize(
    ("command", "paths", "ok"),
    [
        ("npm test", ["package.json", "tests/hidden/"], True),
        ("cd web && npm test", ["web/package.json"], True),
        ("make -C build check", ["build/Makefile"], True),
        ("npm --prefix ./web test", ["web/package.json"], True),
        # A manifest somewhere the command does not run is not the one it runs.
        ("npm test", ["tests/hidden/package.json"], False),
        ("npm test", ["tests/hidden/"], False),
        ("cd web && npm test", ["docs/package.json"], False),
    ],
)
def test_the_manifest_a_script_command_runs_must_be_the_overlaid_one(command, paths, ok):
    problems = hidden.spec_problems({**SPEC, "command": command, "paths": paths}, "t")
    assert (not any("a script the checkout defines" in p for p in problems)) is ok


HEAD = "b" * 40


@pytest.mark.parametrize(
    ("grade", "head", "verdict"),
    [
        ({"status": "passed", "head_sha": HEAD}, HEAD, True),
        ({"status": "failed", "head_sha": HEAD}, HEAD, False),
        ({"status": "error", "head_sha": HEAD}, HEAD, None),
        # A grade of another head says nothing of this one.
        ({"status": "passed", "head_sha": "c" * 40}, HEAD, None),
        # No head to test did not pass; a head that appeared since is ungraded.
        ({"status": "not-run"}, None, False),
        ({"status": "not-run"}, HEAD, None),
        ({"status": "failed", "reason": "no_report", "head_sha": HEAD}, HEAD, False),
        (None, HEAD, None),
        ("passed", HEAD, None),
    ],
)
def test_a_grade_decides_only_its_own_head(grade, head, verdict):
    assert hidden.passed(grade, head) is verdict


def test_a_grade_has_a_fixed_shape():
    grade = hidden.HiddenTestsGrade.model_validate(
        {"status": "passed", "sha": SHA, "head_sha": HEAD, "graded_at": "2026-12-21T00:00:00Z"}
    )
    assert grade.model_dump(exclude_none=True)["status"] == "passed"
    failed = hidden.HiddenTestsGrade.model_validate(
        {"status": "failed", "reason": "tests_differ", "sha": SHA, "graded_at": "now"}
    )
    assert failed.reason == "tests_differ"
    for bad in ({"status": "ok"}, {"sha": "x"}, {"extra": 1}, {"passed": -1}):
        with pytest.raises(ValueError):
            hidden.HiddenTestsGrade.model_validate(
                {"status": "passed", "sha": SHA, "graded_at": "now", **bad}
            )
