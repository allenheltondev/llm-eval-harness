#!/usr/bin/env python3
"""Move what a stack stored before each user had their own benches to one user.

Benches, suites, grades and validation evidence are kept under their user's Cognito ``sub``
(server/nimbus/tenants.py). What was stored before that names nobody, so nobody sees it.
Run once per stack, with AWS credentials for its account, this:

1. copies every such bench, suite and validation to the user's keys, each whole or not at all;
2. makes the Updraft installations of the stored jobs, and of the stack's Updraft API key,
   the user's;
3. copies that key to the user's own secret.

It changes nothing without ``--apply``. One whose id the user already used for something of
their own is left where it is, and said: two are never mixed. A ``MOVED#`` item records whose
each became and whether all of it was copied, so a run that was cut short is finished by the
next, and one that was not is never repeated over what the user did since.

The old items stay, unseen, until ``--delete-old``, which removes only what was moved whole.
Run this once the stack has the version that reads the copies, not before, and leave
benches alone while it runs: one used before all of it was moved is left as it is, and said.

Usage, from AWS CloudShell or anywhere with python3 and boto3::

    python3 scripts/move_benches_to_user.py --stack llm-eval-harness --email you@example.com
    python3 scripts/move_benches_to_user.py --stack llm-eval-harness --email you@example.com --apply

Finish or wait out running validations first: a run's progress is not moved, its evidence is.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

# As the server spells them (tests/test_move_benches.py checks that it still does).
PARTITIONS = ("BENCHMARK", "BENCHSUITE", "VALIDATION")
RUN_SK = "RUN"
CLAIMS_KEY = {"pk": "TENANTS", "sk": "META"}
ISSUED_KEY = re.compile(r"updraft_tr_([1-9][0-9]{0,15})_[0-9a-f]{16}_[0-9a-f]{64}")


class MoveError(Exception):
    """Why nothing can be moved."""


def code_of(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def pages(read: Any, **query: Any) -> Iterator[dict[str, Any]]:
    """Every item a scan or query finds."""
    query["ConsistentRead"] = True
    while True:
        page = read(**query)
        yield from page.get("Items", [])
        if not page.get("LastEvaluatedKey"):
            return
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def scan(table: Any, condition: Any) -> Iterator[dict[str, Any]]:
    return pages(table.scan, FilterExpression=condition)


def moved(item: dict[str, Any], sub: str) -> dict[str, Any] | None:
    """The user's copy of an item, or ``None`` when it is not one to move."""
    partition, _, rest = item["pk"].partition("#")
    if partition not in PARTITIONS or rest.startswith("T#"):
        return None
    if partition == "VALIDATION" and item["sk"] == RUN_SK:
        return None
    copy = {**item, "pk": f"{partition}#T#{sub}#{rest}"}
    if copy.get("GSI1PK") == partition:
        copy["GSI1PK"] = f"{partition}#T#{sub}"
    return copy


def old_partitions(table: Any, sub: str) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Each old bench, suite and validation: its items and their copies, by its key."""
    found: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for partition in PARTITIONS:
        for item in scan(table, Attr("pk").begins_with(partition + "#")):
            copy = moved(item, sub)
            if copy is not None:
                found.setdefault(item["pk"], []).append((item, copy))
    # First what its id is taken by: a bench's META, a suite's first revision.
    for pairs in found.values():
        pairs.sort(key=lambda pair: (pair[0]["sk"] != "META", pair[0]["sk"]))
    return found


CHANGED = "used before all of it was moved, so both are kept as they are"


def compare(table: Any, pairs: list[Any]) -> str:
    """The user's partition beside the copies it should hold: ``whole``, ``part``, or
    ``changed`` when it has anything else. Until the last item is there, what they do is done
    to part of a bench or suite, and must not pass for what was moved."""
    copies = {copy["sk"]: copy for _, copy in pairs}
    asked = Key("pk").eq(pairs[0][1]["pk"])
    there = {item["sk"]: item for item in pages(table.query, KeyConditionExpression=asked)}
    if any(item != copies.get(sk) for sk, item in there.items()):
        return "changed"
    return "whole" if len(there) == len(copies) else "part"


def marker_key(old_pk: str) -> dict[str, str]:
    return {"pk": f"MOVED#{old_pk}", "sk": "META"}


def standing(table: Any, old_pk: str, pairs: list[Any], sub: str) -> str:
    """Where one is: ``new``, ``started``, ``done``, or why it cannot be moved."""
    marker = table.get_item(Key=marker_key(old_pk), ConsistentRead=True).get("Item")
    if marker:
        if marker["to"] != sub:
            return "already moved to another user"
        if marker["state"] == "done" and len(pairs) > marker["items"]:
            return "already moved, but the old one has been added to since"
        if marker["state"] == "started" and compare(table, pairs) == "changed":
            return CHANGED
        return marker["state"]
    taken = table.query(
        KeyConditionExpression=Key("pk").eq(pairs[0][1]["pk"]), ConsistentRead=True, Limit=1
    ).get("Items")
    return "they have one of their own with that id" if taken else "new"


def copy_partition(table: Any, old_pk: str, pairs: list[Any], sub: str, state: str) -> str:
    """Copy one, and say ``done`` only once the copy is the whole of it and nothing else;
    otherwise why it is not."""
    marker = {**marker_key(old_pk), "to": sub, "items": len(pairs)}
    if state == "new":
        new = "attribute_not_exists(pk)"
        puts = [{**marker, "state": "started"}, pairs[0][1]]
        try:
            table.meta.client.transact_write_items(
                TransactItems=[
                    {"Put": {"TableName": table.name, "Item": i, "ConditionExpression": new}}
                    for i in puts
                ]
            )
        except ClientError as exc:
            if code_of(exc) == "TransactionCanceledException":
                return "its id was just taken, or the table was busy"
            raise
    for _, copy in pairs:
        put_new(table, copy)
    if compare(table, pairs) != "whole":
        return CHANGED
    table.put_item(Item={**marker, "state": "done"})
    return "done"


def put_new(table: Any, item: dict[str, Any]) -> None:
    """Store an item unless an earlier, unfinished run did."""
    try:
        table.put_item(Item=item, ConditionExpression=Attr("pk").not_exists())
    except ClientError as exc:
        if code_of(exc) != "ConditionalCheckFailedException":
            raise


def claim(table: Any, sub: str, installations: set[str], apply: bool) -> tuple[set[str], set[str]]:
    """The installations that become the user's, and those another user already has."""
    item = table.get_item(Key=CLAIMS_KEY, ConsistentRead=True).get("Item") or {}
    claims = json.loads(item.get("installations") or "{}")
    new = {i for i in installations if i not in claims}
    if apply and new:
        version = int(item.get("version", 0))
        table.put_item(
            Item={
                **CLAIMS_KEY,
                "version": version + 1,
                "installations": json.dumps({**claims, **dict.fromkeys(sorted(new), sub)}),
            },
            ConditionExpression=Attr("version").eq(version) if version else Attr("pk").not_exists(),
        )
    return new, {i for i in installations if claims.get(i, sub) != sub}


def read_secret(secrets: Any, name: str) -> str | None:
    try:
        return secrets.get_secret_value(SecretId=name).get("SecretString")
    except ClientError as exc:
        if code_of(exc) == "ResourceNotFoundException":
            return None
        raise


def api_key(value: str | None) -> str | None:
    """The key in the stack's secret: ``{"apiKey": ...}``, or the bare key."""
    try:
        parsed = json.loads(value or "null")
    except ValueError:
        return (value or "").strip() or None
    return parsed.get("apiKey") if isinstance(parsed, dict) else None


def move(table: Any, secrets: Any, stack: str, sub: str, *, apply: bool, delete_old: bool) -> bool:
    """Whether everything there was is the user's, or would be."""
    partitions = old_partitions(table, sub)
    states = {pk: standing(table, pk, pairs, sub) for pk, pairs in partitions.items()}
    for pk, state in states.items():
        said = {"new": "to move", "started": "to finish moving", "done": "already moved"}
        print(f"{pk} ({len(partitions[pk])} items): {said.get(state, 'LEFT ALONE, ' + state)}")
    if not partitions:
        print("No old benches, suites or validations")

    key = api_key(read_secret(secrets, f"/nimbus/{stack}/updraft-api-key"))
    named = ISSUED_KEY.fullmatch(key or "")
    installations = {named.group(1)} if named else set()
    for job in scan(table, Attr("pk").begins_with("AGENTJOB#")):
        if job.get("tenant_id"):
            installations.add(str(job["tenant_id"]))
    new, others = claim(table, sub, installations, apply)
    print(f"Updraft installations to make theirs: {', '.join(sorted(new)) or 'none'}")
    if others:
        print(f"  already another user's, left alone: {', '.join(sorted(others))}")

    own = f"/nimbus/{stack}/tenant/{sub}/updraft-api-key"
    if not key:
        print("Updraft API key: the stack has none to copy")
    elif not named:
        print("Updraft API key: does not name its installation; set a new one under Settings")
    elif named.group(1) in others:
        print("Updraft API key: not copied, its installation is another user's")
    elif read_secret(secrets, own):
        print("Updraft API key: they already have their own")
    else:
        print("Updraft API key: to copy to their own secret")
        if apply:
            try:
                secrets.create_secret(
                    Name=own,
                    Description="Nimbus -- one user's Updraft API key (write-only from the app)",
                    SecretString=json.dumps({"apiKey": key}),
                )
            except ClientError as exc:
                if code_of(exc) != "ResourceExistsException":
                    raise
                # Saved under Settings since it was looked for: theirs is the one to keep.
                print("  not copied: their own secret is there now")

    if apply:
        for pk, state in states.items():
            if state in ("new", "started"):
                states[pk] = copy_partition(table, pk, partitions[pk], sub, state)
                if states[pk] != "done":
                    print(f"{pk}: LEFT ALONE, {states[pk]}")
        print(f"Moved: {sum(state == 'done' for state in states.values())} of {len(states)}")
    if delete_old:
        for pk in (pk for pk, state in states.items() if state == "done"):
            for old, _ in partitions[pk]:
                table.delete_item(Key={"pk": old["pk"], "sk": old["sk"]})
            print(f"Deleted the old {pk}")
    if not apply:
        print("Nothing was changed: run it again with --apply")
    return all(state in ("new", "started", "done") for state in states.values())


def find_sub(cognito: Any, pool: str, email: str) -> str:
    if '"' in email or "\\" in email:
        raise MoveError("that is not an email address")
    users = cognito.list_users(UserPoolId=pool, Filter=f'email = "{email}"', Limit=2)["Users"]
    if len(users) != 1:
        raise MoveError(f"{len(users) or 'no'} users with that email in {pool}")
    return next(a["Value"] for a in users[0]["Attributes"] if a["Name"] == "sub").lower()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--stack", required=True, help="the CloudFormation stack")
    parser.add_argument("--email", required=True, help="who it all becomes")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--apply", action="store_true", help="make the changes, not only list them")
    parser.add_argument(
        "--delete-old", action="store_true", help="with --apply: remove the old items"
    )
    args = parser.parse_args(argv)
    if args.delete_old and not args.apply:
        parser.error("--delete-old needs --apply")
    try:
        (stack,) = boto3.client("cloudformation", region_name=args.region).describe_stacks(
            StackName=args.stack
        )["Stacks"]
        outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
        if not {"TableName", "UserPoolId"} <= set(outputs):
            raise MoveError(f"{args.stack} has no TableName and UserPoolId outputs")
        cognito = boto3.client("cognito-idp", region_name=args.region)
        sub = find_sub(cognito, outputs["UserPoolId"], args.email)
        print(f"{args.stack}: to {args.email} ({sub})")
        table = boto3.resource("dynamodb", region_name=args.region).Table(outputs["TableName"])
        secrets = boto3.client("secretsmanager", region_name=args.region)
        whole = move(table, secrets, args.stack, sub, apply=args.apply, delete_old=args.delete_old)
        if not whole:
            raise MoveError("some were left alone, as said above; their old items are kept")
    except MoveError as exc:
        print(f"move_benches_to_user: {exc}", file=sys.stderr)
        return 1
    except ClientError as exc:
        print(f"move_benches_to_user: AWS refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
