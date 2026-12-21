"""Hidden tests: the suite's spec, how a run of the command reads, and a grade's verdict."""

from __future__ import annotations

import pytest

from nimbus.agentjobs import hidden_tests as hidden

SHA = "a" * 40
SPEC = {
    "ref": "refs/nimbus/hidden/ogf-507-v1",
    "sha": SHA,
    "paths": ["tests/hidden/"],
    "command": "npm test -- tests/hidden",
}


def test_a_complete_spec_has_no_problems_and_keeps_only_its_own_keys():
    assert hidden.spec_problems({**SPEC, "expected_total": 4}, "t") == []
    assert hidden.normalized({**SPEC, "expected_total": 4}) == {**SPEC, "expected_total": 4}
    assert hidden.normalized({**SPEC, "expected_total": None}) == SPEC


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
        ({"expected_total": 0}, "t.expected_total"),
        ({"expected_total": True}, "t.expected_total"),
        ({"expectedTotal": 3}, "unknown key 'expectedTotal'"),
    ],
)
def test_spec_problems_are_named(change, problem):
    problems = hidden.spec_problems({**SPEC, **change}, "t")
    assert any(problem in line for line in problems), problems


def test_a_spec_that_is_not_a_mapping_is_one_problem():
    assert hidden.spec_problems(["x"], "t") == ["t: expected a mapping of ref, sha, paths, command"]


@pytest.mark.parametrize(
    ("output", "counts"),
    [
        (" Tests  1 failed | 2 passed (3)\n", (2, 1, 3)),
        ("Tests:       1 failed, 1 skipped, 2 passed, 4 total\n", (2, 1, 4)),
        ("Tests:       2 passed\n", (2, 0, 2)),
        ("===== 3 passed, 1 skipped in 0.12s =====\n", (3, 0, 4)),
        ("===== 1 failed, 1 error in 1.00s (0:00:01) =====\n", (0, 2, 2)),
        ("===== 2 passed, 1 xfailed, 1 xpassed in 0.5s =====\n", (3, 0, 4)),
        ("test result: ok. 3 passed; 1 failed; 2 ignored; 0 measured\n", (3, 1, 6)),
        ("--- PASS: TestA (0.00s)\n--- FAIL: TestB (0.00s)\n--- SKIP: TestC (0.00s)\n", (1, 1, 3)),
        ("ok  \tpkg/a\t0.012s\nFAIL\tpkg/b\t0.004s\nok  \tpkg/c\t(cached)\n", (2, 1, 3)),
        ("  4 passing (12ms)\n  1 failing\n  2 pending\n", (4, 1, 7)),
        ("  4 passing (12ms)\n", (4, 0, 4)),
        ("5 examples, 1 failure, 1 pending\n", (3, 1, 5)),
        ("2 examples, 0 failures\n", (2, 0, 2)),
        ("# pass 3\n# fail 1\n# skipped 2\n", (3, 1, 6)),
        ("# fail 2\n", (0, 2, 2)),
        ("\x1b[32m# pass 1\x1b[0m\r\n", (1, 0, 1)),
    ],
)
def test_runner_summaries_are_counted(output, counts):
    assert tuple(hidden.parse_counts(output)) == counts


def test_output_with_no_summary_has_no_counts():
    assert hidden.parse_counts("building...\ndone\n") is None


@pytest.mark.parametrize(
    ("code", "output", "options", "status"),
    [
        (0, "# pass 2\n# fail 0\n", {}, "passed"),
        (0, "# pass 2\n# fail 0\n", {"expected_total": 2}, "passed"),
        # A missing or skipped test is not a pass of the pinned suite.
        (0, "# pass 2\n# fail 0\n", {"expected_total": 3}, "error"),
        (0, "# pass 2\n# fail 0\n# skip 1\n", {}, "error"),
        (0, "# pass 2\n# fail 1\n", {}, "failed"),
        (0, "all good\n", {}, "passed"),
        (0, "all good\n", {"expected_total": 2}, "error"),
        (1, "# pass 1\n# fail 1\n", {}, "failed"),
        (1, "SyntaxError: cannot build\n", {}, "failed"),
        # Every counted test passed, yet the command failed: the grader's problem.
        (1, "# pass 2\n# fail 0\n", {}, "error"),
        # No test discovered says nothing of the code.
        (0, "===== no tests ran in 0.01s =====\n", {}, "error"),
        (5, "===== no tests ran in 0.01s =====\n", {}, "error"),
        (127, "sh: npm: not found\n", {}, "error"),
        (126, "", {}, "error"),
        (125, "", {}, "error"),
        (-9, "", {}, "error"),
        (None, "# pass 2\n", {"timed_out": True}, "error"),
        (None, "", {}, "error"),
    ],
)
def test_a_run_reads_as_passed_failed_or_error(code, output, options, status):
    assert hidden.outcome(code, output, **options)["status"] == status


def test_a_run_reports_the_counts_it_found():
    assert hidden.outcome(1, "# pass 1\n# fail 2\n") == {
        "status": "failed",
        "passed": 1,
        "failed": 2,
        "total": 3,
    }
    assert hidden.outcome(0, "ok\n") == {"status": "passed"}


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
    for bad in ({"status": "ok"}, {"sha": "x"}, {"extra": 1}, {"passed": -1}):
        with pytest.raises(ValueError):
            hidden.HiddenTestsGrade.model_validate(
                {"status": "passed", "sha": SHA, "graded_at": "now", **bad}
            )
