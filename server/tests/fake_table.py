"""An in-memory stand-in for a ``boto3`` DynamoDB *resource* ``Table``.

Covers the surface the server side uses -- ``get_item`` / ``put_item`` /
``delete_item`` / ``query`` -- and really evaluates the
``boto3.dynamodb.conditions.Key`` expressions the readers build, so key schema
and query shape are under test rather than mocked away. Nothing here reaches
AWS.

Shared by the cloud-lane tests (which read items the worker wrote) and the
history-backend contract suite (which reads items the server itself wrote), for
the same reason the production code shares
:mod:`nimbus.store.ddb_items`: one table double, one set of item shapes.

What it does *not* model: consistency, capacity, projections, or update
expressions beyond ``SET name = :value``. Of ``Attr`` condition expressions it
evaluates the two the benches store writes with -- ``attribute_not_exists`` and
an attribute ``=`` -- and raises the ``ConditionalCheckFailedException`` boto3
would.

Transactions (``table.meta.client.transact_write_items``, which the MCP key
store needs for its per-user slots) are modelled: every condition is checked
before anything is written, and a failure cancels the lot with the
``TransactionCanceledException`` and per-item ``CancellationReasons`` boto3
raises. Their conditions, and ``update_item``'s, are *string* expressions (a
resource's condition helpers cannot be used inside a transaction), of which
this evaluates ``attribute_exists``/``attribute_not_exists``, ``=`` and ``<=``
joined by ``AND``/``OR``, with ``#name`` and ``:value`` placeholders, and
raises on anything else rather than quietly lie.
"""

from __future__ import annotations

import re
import threading
from types import SimpleNamespace
from typing import Any

from botocore.exceptions import ClientError

from nimbus.store.ddb_items import GSI1_PK, GSI1_SK


def matches(condition: Any, item: dict[str, Any]) -> bool:
    """Evaluate a real ``boto3.dynamodb.conditions`` key condition against an item."""
    expression = condition.get_expression()
    operator = expression["operator"]
    values = expression["values"]
    if operator == "AND":
        return all(matches(value, item) for value in values)
    actual = item.get(values[0].name)
    if operator == "=":
        return actual == values[1]
    if operator == "begins_with":
        return isinstance(actual, str) and actual.startswith(values[1])
    if operator == "BETWEEN":
        return actual is not None and values[1] <= actual <= values[2]
    raise AssertionError(f"unsupported key operator {operator!r}")


def _condition(condition: Any, item: dict[str, Any]) -> bool:
    """Evaluate the ``Attr`` conditions a put may carry against the item it replaces."""
    expression = condition.get_expression()
    operator, values = expression["operator"], expression["values"]
    if operator == "attribute_not_exists":
        return values[0].name not in item
    if operator == "=":
        return item.get(values[0].name) == values[1]
    raise AssertionError(f"unsupported condition operator {operator!r}")


_COMPARISON = re.compile(r"(#?\w+) (=|<=) (:\w+)")
_FUNCTION = re.compile(r"(attribute_exists|attribute_not_exists)\((#?\w+)\)")
_SET = re.compile(r"SET (#?\w+) = (:\w+)")


def string_condition(
    expression: str,
    item: dict[str, Any],
    names: dict[str, str] | None = None,
    values: dict[str, Any] | None = None,
) -> bool:
    """Evaluate a string condition expression against the item it would change."""
    names, values = names or {}, values or {}

    def name(token: str) -> str:
        return names[token] if token.startswith("#") else token

    def atom(text: str) -> bool:
        if match := _FUNCTION.fullmatch(text):
            present = name(match.group(2)) in item
            return present if match.group(1) == "attribute_exists" else not present
        if match := _COMPARISON.fullmatch(text):
            actual, expected = item.get(name(match.group(1))), values[match.group(3)]
            if match.group(2) == "=":
                return actual == expected
            return actual is not None and actual <= expected
        raise AssertionError(f"unsupported condition {text!r}")

    return any(
        all(atom(part.strip()) for part in clause.split(" AND "))
        for clause in expression.split(" OR ")
    )


def _cancelled(reasons: list[str]) -> ClientError:
    error = ClientError(
        {"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"}},
        "TransactWriteItems",
    )
    error.response["CancellationReasons"] = [{"Code": code} for code in reasons]
    return error


class FakeTable:
    """The subset of the DynamoDB resource Table API the server actually uses."""

    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.items: list[dict[str, Any]] = [dict(item) for item in (items or [])]
        self.puts: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.consistent_reads = 0
        self.name = "fake-table"
        #: ``table.meta.client``, the low-level client a resource carries.
        self.meta = SimpleNamespace(client=SimpleNamespace(transact_write_items=self._transact))
        #: Every transaction attempted, as its list of ``TransactItems``.
        self.transactions: list[list[dict[str, Any]]] = []
        #: Reasons to cancel the next transactions with, whatever their conditions say
        #: (``["TransactionConflict", "None"]``): what DynamoDB answers when another
        #: transaction touched the same item at that moment.
        self.cancel_next: list[list[str]] = []
        self._lock = threading.Lock()

    def _current(self, key: dict[str, Any]) -> dict[str, Any]:
        return next((i for i in self.items if (i["pk"], i["sk"]) == (key["pk"], key["sk"])), {})

    def _transact(self, TransactItems: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        with self._lock:
            self.transactions.append(TransactItems)
            if self.cancel_next:
                raise _cancelled(self.cancel_next.pop(0))
            reasons: list[str] = []
            for entry in TransactItems:
                ((operation, body),) = entry.items()
                assert body["TableName"] == self.name
                key = body["Item"] if operation == "Put" else body["Key"]
                condition = body.get("ConditionExpression")
                holds = condition is None or string_condition(
                    condition,
                    self._current(key),
                    body.get("ExpressionAttributeNames"),
                    body.get("ExpressionAttributeValues"),
                )
                reasons.append("None" if holds else "ConditionalCheckFailed")
            if "ConditionalCheckFailed" in reasons:
                raise _cancelled(reasons)
            for entry in TransactItems:
                ((operation, body),) = entry.items()
                if operation == "Put":
                    self.add(body["Item"])
                elif operation == "Delete":
                    self.items = [
                        i
                        for i in self.items
                        if (i["pk"], i["sk"]) != (body["Key"]["pk"], body["Key"]["sk"])
                    ]
                else:
                    raise AssertionError(f"unsupported transaction operation {operation!r}")
            return {}

    def update_item(  # noqa: N803 - boto3 spelling
        self,
        Key: dict[str, str],
        UpdateExpression: str,
        ConditionExpression: str | None = None,
        ExpressionAttributeNames: dict[str, str] | None = None,
        ExpressionAttributeValues: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        with self._lock:
            current = self._current(Key)
            if ConditionExpression is not None and not string_condition(
                ConditionExpression, current, names, values
            ):
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
                    "UpdateItem",
                )
            match = _SET.fullmatch(UpdateExpression)
            assert match, f"unsupported update {UpdateExpression!r}"
            field = names.get(match.group(1), match.group(1))
            self.add({**(current or dict(Key)), field: values[match.group(2)]})
        return {}

    # -- seeding ---------------------------------------------------------- #

    def add(self, *items: dict[str, Any]) -> None:
        for item in items:
            self.items = [
                existing
                for existing in self.items
                if (existing["pk"], existing["sk"]) != (item["pk"], item["sk"])
            ]
            self.items.append(dict(item))

    # -- the API ---------------------------------------------------------- #

    def get_item(  # noqa: N803 - boto3 spelling
        self, Key: dict[str, str], ConsistentRead: bool = False
    ) -> dict[str, Any]:
        self.consistent_reads += int(ConsistentRead)
        for item in self.items:
            if item["pk"] == Key["pk"] and item["sk"] == Key["sk"]:
                return {"Item": dict(item)}
        return {}

    def put_item(  # noqa: N803 - boto3 spelling
        self, Item: dict[str, Any], ConditionExpression: Any = None
    ) -> dict[str, Any]:
        if ConditionExpression is not None:
            current = next(
                (i for i in self.items if (i["pk"], i["sk"]) == (Item["pk"], Item["sk"])), {}
            )
            if not _condition(ConditionExpression, current):
                from botocore.exceptions import ClientError

                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
                    "PutItem",
                )
        self.add(Item)
        self.puts.append(dict(Item))
        return {}

    def delete_item(  # noqa: N803 - boto3 spelling
        self, Key: dict[str, str], ConditionExpression: Any = None
    ) -> dict[str, Any]:
        if ConditionExpression is not None and not _condition(
            ConditionExpression, self._current(Key)
        ):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
                "DeleteItem",
            )
        self.deletes.append(dict(Key))
        self.items = [
            item for item in self.items if (item["pk"], item["sk"]) != (Key["pk"], Key["sk"])
        ]
        return {}

    def query(  # noqa: N803 - boto3 spelling
        self,
        KeyConditionExpression: Any,
        IndexName: str | None = None,
        ScanIndexForward: bool = True,
        Limit: int | None = None,
        ExclusiveStartKey: dict[str, Any] | None = None,
        ConsistentRead: bool = False,
    ) -> dict[str, Any]:
        self.consistent_reads += int(ConsistentRead)
        if IndexName is not None:
            rows = [item for item in self.items if GSI1_PK in item]

            def sort_key(item: dict[str, Any]) -> tuple[str, str]:
                return (str(item[GSI1_SK]), str(item["pk"]))
        else:
            rows = list(self.items)

            def sort_key(item: dict[str, Any]) -> tuple[str, str]:
                return (str(item["pk"]), str(item["sk"]))

        rows = [item for item in rows if matches(KeyConditionExpression, item)]
        rows.sort(key=sort_key, reverse=not ScanIndexForward)

        if ExclusiveStartKey is not None:
            keys = [sort_key(item) for item in rows]
            start = sort_key(ExclusiveStartKey)
            assert start in keys, "ExclusiveStartKey must name a real row"
            rows = rows[keys.index(start) + 1 :]

        response: dict[str, Any] = {}
        if Limit is not None and len(rows) > Limit:
            rows = rows[:Limit]
            last = rows[-1]
            response["LastEvaluatedKey"] = {
                "pk": last["pk"],
                "sk": last["sk"],
                GSI1_PK: last.get(GSI1_PK),
                GSI1_SK: last.get(GSI1_SK),
            }
        response["Items"] = [dict(item) for item in rows]
        return response
