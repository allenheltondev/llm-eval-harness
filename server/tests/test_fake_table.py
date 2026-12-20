"""The table double's transactions and string conditions behave as DynamoDB's do.

Other tests trust :class:`tests.fake_table.FakeTable` to refuse what DynamoDB would
refuse; these make sure it does, so a passing key-store test means something.
"""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError

from tests.fake_table import FakeTable, string_condition

ITEM = {"pk": "A", "sk": "META", "n": 5, "who": "x"}


@pytest.mark.parametrize(
    ("expression", "holds"),
    [
        ("attribute_exists(pk)", True),
        ("attribute_not_exists(#pk)", False),
        ("attribute_not_exists(missing)", True),
        ("#n <= :five", True),
        ("#n <= :four", False),
        ("missing <= :five", False),
        ("who = :x", True),
        ("who = :y", False),
        ("attribute_not_exists(pk) OR #n <= :five", True),
        ("attribute_not_exists(pk) OR #n <= :four", False),
        ("attribute_exists(pk) AND who = :y", False),
        ("attribute_exists(pk) AND who = :x", True),
    ],
)
def test_string_conditions(expression: str, holds: bool) -> None:
    names = {"#pk": "pk", "#n": "n"}
    values = {":five": 5, ":four": 4, ":x": "x", ":y": "y"}
    assert string_condition(expression, ITEM, names, values) is holds


def test_an_unsupported_condition_raises_rather_than_guesses() -> None:
    with pytest.raises(AssertionError):
        string_condition("size(who) > :n", ITEM)


def _put(item: dict, condition: str | None = None) -> dict:
    body: dict = {"TableName": "fake-table", "Item": item}
    if condition:
        body["ConditionExpression"] = condition
    return {"Put": body}


def test_a_transaction_writes_everything_or_nothing() -> None:
    table = FakeTable([ITEM])
    client = table.meta.client
    client.transact_write_items(TransactItems=[_put({"pk": "B", "sk": "META"})])
    with pytest.raises(ClientError) as caught:
        client.transact_write_items(
            TransactItems=[
                _put({"pk": "C", "sk": "META"}, "attribute_not_exists(pk)"),
                _put({"pk": "A", "sk": "META"}, "attribute_not_exists(pk)"),
            ]
        )
    assert caught.value.response["Error"]["Code"] == "TransactionCanceledException"
    assert caught.value.response["CancellationReasons"] == [
        {"Code": "None"},
        {"Code": "ConditionalCheckFailed"},
    ]
    assert sorted(i["pk"] for i in table.items) == ["A", "B"]
    client.transact_write_items(
        TransactItems=[{"Delete": {"TableName": "fake-table", "Key": {"pk": "A", "sk": "META"}}}]
    )
    assert [i["pk"] for i in table.items] == ["B"]


def test_a_transaction_cancelled_on_purpose_writes_nothing() -> None:
    table = FakeTable()
    table.cancel_next = [["TransactionConflict"]]
    with pytest.raises(ClientError) as caught:
        table.meta.client.transact_write_items(TransactItems=[_put({"pk": "B", "sk": "META"})])
    assert caught.value.response["CancellationReasons"] == [{"Code": "TransactionConflict"}]
    assert table.items == []


def test_a_transaction_operation_it_does_not_model_raises() -> None:
    table = FakeTable([ITEM])
    with pytest.raises(AssertionError):
        table.meta.client.transact_write_items(
            TransactItems=[{"ConditionCheck": {"TableName": "fake-table", "Key": ITEM}}]
        )


def test_update_item_sets_one_attribute_under_its_condition() -> None:
    table = FakeTable([ITEM])
    key = {"pk": "A", "sk": "META"}
    table.update_item(
        Key=key,
        UpdateExpression="SET #w = :v",
        ConditionExpression="attribute_exists(pk)",
        ExpressionAttributeNames={"#w": "who"},
        ExpressionAttributeValues={":v": "y"},
    )
    assert table.get_item(Key=key)["Item"]["who"] == "y"
    table.update_item(Key=key, UpdateExpression="SET n = :v", ExpressionAttributeValues={":v": 6})
    assert table.get_item(Key=key)["Item"]["n"] == 6
    with pytest.raises(ClientError) as caught:
        table.update_item(
            Key={"pk": "Z", "sk": "META"},
            UpdateExpression="SET n = :v",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={":v": 1},
        )
    assert caught.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    with pytest.raises(AssertionError):
        table.update_item(Key=key, UpdateExpression="ADD n :v", ExpressionAttributeValues={})
