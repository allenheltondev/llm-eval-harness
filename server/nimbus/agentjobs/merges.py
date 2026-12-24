"""One replaceable issue decision per tenant, shared across the named benchmarks."""

from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self

from boto3.dynamodb.conditions import Key
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, model_validator

from nimbus.agentjobs.grades import TASK_ID
from nimbus.tenants import listing

BenchmarkId = Annotated[str, Field(pattern=r"^[^#\s/]{1,128}$")]
Arm = Annotated[str, Field(min_length=1, max_length=128)]


class MergeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(pattern=TASK_ID)
    benchmark_id: BenchmarkId | None = None
    benchmark_ids: list[BenchmarkId] = Field(default_factory=list, max_length=50)
    outcome: Literal["merged", "all_failed"] = "merged"
    pr_number: PositiveInt | None = None
    pr_url: str | None = Field(None, pattern=r"^https?://\S+$", max_length=2048)
    arm: Arm | None = None
    team: Arm | None = None
    rationale: str = Field(min_length=1, max_length=4000)
    closed_pr_numbers: list[PositiveInt] = Field(default_factory=list, max_length=500)
    merge_sha: str | None = Field(None, pattern=r"^[a-fA-F0-9]{7,64}$")
    decided_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        ids = ([self.benchmark_id] if self.benchmark_id else []) + self.benchmark_ids
        if not ids:
            raise ValueError("Name at least one benchmark")
        self.benchmark_ids = list(dict.fromkeys(ids))
        self.arm = self.arm or self.team
        if self.outcome == "merged":
            if not (self.pr_number or self.pr_url):
                raise ValueError("A merge requires a PR number or URL")
            if self.pr_number in self.closed_pr_numbers:
                raise ValueError("The winner cannot be a closed alternative")
        elif self.pr_number or self.pr_url or self.arm or self.merge_sha:
            raise ValueError("An all_failed decision cannot have a winner")
        return self


def record(table: Any, tenant: str, decision: MergeDecision) -> dict[str, Any]:
    table.put_item(
        Item={
            "pk": listing("BENCHMERGES", tenant),
            "sk": "TASK#" + decision.task_id,
            "decision": decision.model_dump_json(),
        }
    )
    return decision.model_dump(mode="json")


def decisions(table: Any, tenant: str, benchmark_id: str) -> list[dict[str, Any]]:
    query = {
        "KeyConditionExpression": Key("pk").eq(listing("BENCHMERGES", tenant))
        & Key("sk").begins_with("TASK#"),
        "ConsistentRead": True,
    }
    rows = []
    while True:
        page = table.query(**query)
        for item in page.get("Items", []):
            decision = MergeDecision.model_validate_json(item["decision"])
            if benchmark_id in decision.benchmark_ids:
                rows.append(decision.model_dump(mode="json"))
        if not page.get("LastEvaluatedKey"):
            return rows
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    issues = {row["task_id"]: row for row in rows}
    return {
        "issues": [issues[key] for key in sorted(issues)],
        "wins_by_arm": dict(
            Counter(row["arm"] for row in issues.values() if row["arm"] is not None)
        ),
    }
