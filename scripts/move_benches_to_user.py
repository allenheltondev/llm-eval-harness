#!/usr/bin/env python3
"""Move what a stack stored before each user had their own benches to one user.

Benches, suites, grades and validation evidence are kept under their user's Cognito ``sub``
(server/nimbus/tenants.py). What was stored before that names nobody, so nobody sees it.
Run once per stack, with AWS credentials for its account, this:

1. copies every such item to the user's keys;
2. makes the Updraft installations of the stored jobs, and of the stack's Updraft API key,
   the user's;
3. copies that key to the user's own secret.

It changes nothing without ``--apply``. It never overwrites what the user already has, so it
can be run again. The old items stay, unseen, until ``--delete-old``: that removes only those
with a copy, and only makes sense once the stack runs the version that reads the copies.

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
from boto3.dynamodb.conditions import Attr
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


def scan(table: Any, condition: Any) -> Iterator[dict[str, Any]]:
    query: dict[str, Any] = {"FilterExpression": condition, "ConsistentRead": True}
    while True:
        page = table.scan(**query)
        yield from page.get("Items", [])
        if not page.get("LastEvaluatedKey"):
            return
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]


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


def old_items(table: Any, sub: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    pairs = []
    for partition in PARTITIONS:
        for item in scan(table, Attr("pk").begins_with(partition + "#")):
            copy = moved(item, sub)
            if copy is not None:
                pairs.append((item, copy))
    return pairs


def put_new(table: Any, item: dict[str, Any]) -> bool:
    """Store an item unless one is there; whether it did."""
    try:
        table.put_item(Item=item, ConditionExpression=Attr("pk").not_exists())
    except ClientError as exc:
        if code_of(exc) == "ConditionalCheckFailedException":
            return False
        raise
    return True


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


def move(table: Any, secrets: Any, stack: str, sub: str, *, apply: bool, delete_old: bool) -> None:
    pairs = old_items(table, sub)
    benches = [old["pk"].split("#", 1)[1] for old, _ in pairs
               if old["pk"].startswith("BENCHMARK#") and old["sk"] == "META"]  # fmt: skip
    print(f"{len(pairs)} old items; benches: {', '.join(sorted(benches)) or 'none'}")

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
            value = json.dumps({"apiKey": key})
            try:
                secrets.create_secret(
                    Name=own,
                    Description="Nimbus -- one user's Updraft API key (write-only from the app)",
                    SecretString=value,
                )
            except ClientError as exc:
                if code_of(exc) != "ResourceExistsException":
                    raise
                secrets.put_secret_value(SecretId=own, SecretString=value)

    if not apply:
        print("Nothing was changed: run it again with --apply")
        return
    copied = sum(put_new(table, copy) for _, copy in pairs)
    print(f"Copied {copied} items; {len(pairs) - copied} were already theirs")
    if delete_old:
        for old, _ in pairs:
            table.delete_item(Key={"pk": old["pk"], "sk": old["sk"]})
        print(f"Deleted the {len(pairs)} old items")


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
        move(table, secrets, args.stack, sub, apply=args.apply, delete_old=args.delete_old)
    except MoveError as exc:
        print(f"move_benches_to_user: {exc}", file=sys.stderr)
        return 1
    except ClientError as exc:
        print(f"move_benches_to_user: AWS refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
