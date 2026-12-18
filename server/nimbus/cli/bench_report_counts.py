"""Read the same summary formats, in order, as Updraft's telemetry-detail.mjs."""

import re
from collections import Counter
from typing import NamedTuple


class Counts(NamedTuple):
    passed: int
    failed: int
    total: int


def _counts(text: str, *, total: int | None = None, cargo: bool = False) -> Counts:
    counts: Counter[str] = Counter()
    for number, name in re.findall(r"([0-9]+) (\w+)\b", text):
        counts[name] += int(number)
    passed, failed = counts["passed"], counts["failed"]
    skipped = counts["ignored"] if cargo else counts["skipped"] + counts["todo"]
    return Counts(passed, failed, total if total is not None else passed + failed + skipped)


def parse_counts(output: str) -> Counts | None:
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output).replace("\r", "")
    vitest = re.findall(r"^\s*Tests\s+((?:\d+ \w+\s*+(?:\|\s*)?)+)\((\d+)\)\s*$", text, re.M)
    if vitest:
        return _counts(" ".join(s for s, _ in vitest), total=sum(int(n) for _, n in vitest))
    jest = re.findall(r"^Tests:\s+(.+)$", text, re.M)
    if jest:
        summary = ", ".join(jest)
        totals = re.findall(r"(\d+) total\b", summary)
        return _counts(summary, total=sum(map(int, totals)) if totals else None)
    pytest = re.findall(
        r"^=+ (.*?\b(?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|no tests ran)\b.*?)"
        r" in [\d.]+s(?: \([^)]*\))? =+$",
        text,
        re.M,
    )
    if pytest:
        summary = re.sub(r"\berrors?\b", "failed", pytest[-1])
        return _counts(summary.replace("xpassed", "passed").replace("xfailed", "skipped"))
    cargo = re.findall(r"^test result: \w+\. (.+)$", text, re.M)
    if cargo:
        return _counts("; ".join(cargo), cargo=True)
    go = re.findall(r"^\s*--- (PASS|FAIL|SKIP): ", text, re.M)
    if go:
        return Counts(go.count("PASS"), go.count("FAIL"), len(go))
    ok = len(re.findall(r"^ok\s+\S+\s+(?:[\d.]+s|\(cached\))", text, re.M))
    failed = len(re.findall(r"^FAIL\s+\S+\s+[\d.]+s", text, re.M))
    if ok or failed:
        return Counts(ok, failed, ok + failed)

    def first(pattern: str) -> int | None:
        match = re.search(pattern, text, re.M)
        return int(match[1]) if match else None

    passing = first(r"^\s+(\d+) passing\b")
    if passing is not None:
        failed = first(r"^\s+(\d+) failing\b") or 0
        return Counts(passing, failed, passing + failed + (first(r"^\s+(\d+) pending\b") or 0))
    rspec = re.search(r"^(\d+) examples?, (\d+) failures?(?:, (\d+) pending)?", text, re.M)
    if rspec:
        total, failed, skipped = map(int, rspec.groups("0"))
        return Counts(total - failed - skipped, failed, total)
    tap_pass, tap_fail = first(r"^# pass (\d+)$"), first(r"^# fail (\d+)$")
    if tap_pass is not None or tap_fail is not None:
        passing, failed = tap_pass or 0, tap_fail or 0
        return Counts(passing, failed, passing + failed + (first(r"^# skip(?:ped)? (\d+)$") or 0))
    return None
