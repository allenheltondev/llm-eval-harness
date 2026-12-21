"""``nimbus bench production``: a benchmark's tier routes beside production (#98).

Reads ``GET /agent-jobs/benchmarks/{benchmark_id}/production`` from the signed-in stack, or
this machine's own API with ``--local``, and prints it: JSON on stdout, the human table
on stderr (as ``bench report`` does). Read-only -- the proposals it prints are for a
person to approve and apply; nothing here changes a routing config.
"""

from __future__ import annotations

import argparse
import json
from typing import Any, TextIO

from nimbus.cli import bench, remote, render
from nimbus.errors import AppError


def _side(side: dict[str, Any] | None, quality: str) -> str:
    if not side:
        return "-"
    cost = (side.get("cost_usd") or {}).get("mean")
    seconds = (side.get("duration_seconds") or {}).get("median")
    parts = [
        f"n={side.get('decided', 0)}",
        f"success {render._bench_rate(side.get('success_rate'))}",
        quality,
        f"cost {render.usd(cost) if cost is not None else '-'}",
        f"p50 {seconds / 60:.1f}m" if isinstance(seconds, int | float) else "p50 -",
    ]
    return ", ".join(part for part in parts if part)


def production_lines(result: dict[str, Any]) -> list[str]:
    """The comparison for a human: the caveat, each row, each proposal, the warnings."""
    coverage = result.get("coverage") or {}
    rate = coverage.get("rate")
    lines = [
        f"benchmark {result.get('benchmark_id')} vs production ({result.get('kind')} jobs)",
        f"note: {result.get('caveat')}",
        f"coverage: {coverage.get('benchmarked', 0)} of {coverage.get('joinable', 0)} "
        "joinable production jobs ran a model the benchmark tested at their tier"
        + (f" ({rate:.0%})" if isinstance(rate, int | float) else ""),
    ]
    for row in result.get("rows") or []:
        mark = " *" if row.get("recommended") else ""
        lines.append(f"{row['tier']} / {row['model']}{mark} [{row.get('population')}]")
        benchmark = row.get("benchmark")
        quality = ""
        if benchmark:
            q = benchmark.get("quality") or {}
            quality = f"{q.get('metric')} {render._bench_rate(q.get('rate'))}"
        lines.append(f"  benchmark:  {_side(benchmark, quality)}")
        production = row.get("production")
        approval = (
            f"merged {render._bench_rate(production.get('approval_rate'))}" if production else ""
        )
        lines.append(f"  production: {_side(production, approval)}")
        difference = row.get("difference")
        if difference:
            low, high = difference["interval"]
            lines.append(
                f"  production - benchmark: {difference['difference']:+.0%} "
                f"({low:+.0%} to {high:+.0%})"
            )
        if row.get("flags"):
            lines.append(f"  flags: {', '.join(row['flags'])}")
    for proposal in result.get("proposals") or []:
        recommended = proposal.get("recommended") or {}
        current = (proposal.get("current") or {}).get("model") or "-"
        lines.append(
            f"proposal {proposal['tier']}: {proposal['status']} -- "
            f"{current} -> {recommended.get('model') or recommended.get('arm') or '-'}"
            " (needs a person's approval; not applied)"
        )
        lines += [f"  {reason}" for reason in proposal.get("reasons") or []]
        for criterion in (proposal.get("rollback") or {}).get("criteria") or []:
            lines.append(f"  rollback: {criterion}")
    lines += [f"warning: {warning}" for warning in result.get("warnings") or []]
    return lines


async def production(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with bench.report_api(args, err) as api:
        try:
            result = await api.get(
                f"/agent-jobs/benchmarks/{args.benchmark_id}/production",
                {
                    "since": args.since,
                    "until": args.until,
                    "stack": args.stack,
                    "repository": args.repository,
                    "kind": args.kind,
                },
            )
        except remote.RemoteNotFoundError:
            raise AppError(f"no benchmark {args.benchmark_id!r} has reported yet") from None
    if args.json:
        bench._write(out, json.dumps({"type": "production_comparison", **result}) + "\n")
        return bench.EXIT_OK
    for line in production_lines(result):
        bench._write(err, line + "\n")
    bench._write(out, render.dumps(result) + "\n")
    return bench.EXIT_OK
