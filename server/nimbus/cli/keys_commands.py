"""``nimbus keys``: mint, list and revoke the MCP server's personal keys (#130).

Not ``nimbus mcp keys``: ``nimbus mcp`` manages the MCP servers a *run* connects to.
These are keys an AI assistant presents to *this* stack's MCP server.

It runs with your AWS credentials, straight against the stack's table and user pool --
not through the stack's API, which no key and no MCP tool can mint through. Where they
are, in order: ``--table`` / ``--user-pool-id`` / ``--group``; else the outputs of
``--stack NAME`` (``TableName``, ``UserPoolId``, ``AccessGroupName``, as ``make
grant-access`` reads them); else ``NIMBUS_EVAL_TABLE``, ``NIMBUS_AUTH_USER_POOL_ID`` and
``NIMBUS_AUTH_REQUIRED_GROUP``. The region is ``--region``, else the pool id's own, else
``NIMBUS_AWS_REGION``.

``create`` refuses a user who may not use the stack, by the same check the endpoint
makes on every request. The key is printed once, alone on stdout (so
``key=$(nimbus keys create ...)`` works), and is stored nowhere; everything else goes
to stderr. Nothing else ever prints a key, the logs included.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from typing import Any, TextIO

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from nimbus.cli import render
from nimbus.config import Settings
from nimbus.mcpserver.directory import CognitoUserDirectory
from nimbus.mcpserver.grant import SCOPES
from nimbus.mcpserver.key_store import DynamoKeyStore, KeyRecord, now_utc
from nimbus.mcpserver.keys import (
    DEFAULT_KEY_DAYS,
    MAX_KEY_DAYS,
    KeyInputError,
    list_keys,
    mint_key,
    revoke_key,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

_POOL_REGION = re.compile(r"([a-z]{2}(?:-[a-z]+)+-\d+)_\w+")


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus keys`` and its actions."""
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument(
        "--stack", metavar="NAME", help="read the table, pool and group from this stack's outputs"
    )
    where.add_argument("--table", metavar="NAME", help="the stack's table (NIMBUS_EVAL_TABLE)")
    where.add_argument("--region", help="AWS region (default: the pool's, else NIMBUS_AWS_REGION)")

    keys = subparsers.add_parser(
        "keys",
        parents=[output],
        help="mint, list and revoke keys for this stack's MCP server (needs AWS credentials)",
        description=(
            "Personal keys an AI assistant presents to a deployed stack's MCP server. A key "
            "acts as one user of the stack, with the scopes it was given, until it expires "
            "or is revoked. Runs with your AWS credentials against the stack's table and "
            "user pool: name them with --stack NAME, or --table/--user-pool-id, or the "
            "NIMBUS_* settings."
        ),
    )
    actions = keys.add_subparsers(dest="keys_command", metavar="ACTION", required=True)

    create = actions.add_parser(
        "create", parents=[output, where], help="mint a key; it is printed once, on stdout"
    )
    create.add_argument("--label", required=True, help="who holds the key, e.g. 'laptop claude'")
    create.add_argument("--user", required=True, metavar="EMAIL", help="the user the key acts as")
    create.add_argument(
        "--scope",
        action="append",
        required=True,
        metavar="SCOPE",
        help=f"repeatable: {', '.join(SCOPES)}, all:read, all:write",
    )
    create.add_argument(
        "--days",
        type=int,
        default=DEFAULT_KEY_DAYS,
        help=f"how long it lives, 1 to {MAX_KEY_DAYS} (default {DEFAULT_KEY_DAYS})",
    )
    create.add_argument(
        "--user-pool-id", metavar="ID", help="the stack's user pool (NIMBUS_AUTH_USER_POOL_ID)"
    )
    create.add_argument(
        "--group",
        metavar="NAME",
        help="the group the user must be in (NIMBUS_AUTH_REQUIRED_GROUP; unset: any user)",
    )

    actions.add_parser("list", parents=[output, where], help="list keys; never the keys themselves")

    revoke = actions.add_parser(
        "revoke", parents=[output, where], help="delete a key: its next request is refused"
    )
    revoke.add_argument("id", help="the key's id (`nimbus keys list`)")


# --------------------------------------------------------------------------- #
# Where the stack is
# --------------------------------------------------------------------------- #


def dynamodb_table(name: str, region: str) -> Any:
    return boto3.resource("dynamodb", region_name=region).Table(name)


def cognito(region: str) -> Any:
    return boto3.client("cognito-idp", region_name=region)


def cloudformation(region: str | None) -> Any:
    return boto3.client("cloudformation", region_name=region)


@dataclass(frozen=True)
class Stack:
    table: str
    region: str
    user_pool_id: str | None
    group: str | None


class _Usage(Exception):
    pass


def _outputs(name: str, region: str | None) -> dict[str, str]:
    stack = cloudformation(region).describe_stacks(StackName=name)["Stacks"][0]
    outputs = stack.get("Outputs") or []
    return {o["OutputKey"]: o["OutputValue"] for o in outputs}


def resolve_stack(args: argparse.Namespace, settings: Settings) -> Stack:
    outputs = _outputs(args.stack, args.region) if args.stack else {}
    table = args.table or outputs.get("TableName") or settings.eval_table
    if not table:
        raise _Usage("name the stack's table: --stack NAME, --table NAME or NIMBUS_EVAL_TABLE")
    pool = (
        getattr(args, "user_pool_id", None)
        or outputs.get("UserPoolId")
        or settings.auth_user_pool_id
    )
    group = getattr(args, "group", None) or outputs.get("AccessGroupName")
    group = group or settings.auth_required_group
    pool_region = _POOL_REGION.fullmatch(pool or "")
    region = args.region or (pool_region.group(1) if pool_region else settings.aws_region)
    return Stack(table=table, region=region, user_pool_id=pool, group=group)


# --------------------------------------------------------------------------- #
# The actions
# --------------------------------------------------------------------------- #


def _write(stream: TextIO, text: str) -> None:
    stream.write(text)
    stream.flush()


def _when(iso: str | None) -> str:
    return iso[:16].replace("T", " ") if iso else "never"


def _row(record: KeyRecord, now_iso: str) -> list[str]:
    expires = record.expires_at[:10] + (" (expired)" if record.expires_at <= now_iso else "")
    return [
        record.id,
        record.label,
        record.user.email or record.user.username,
        ",".join(record.scopes),
        expires,
        _when(record.last_used_at),
    ]


def _create(args: argparse.Namespace, stack: Stack, out: TextIO, err: TextIO) -> int:
    if not stack.user_pool_id:
        raise _Usage(
            "name the stack's user pool: --stack NAME, --user-pool-id ID or "
            "NIMBUS_AUTH_USER_POOL_ID"
        )
    directory = CognitoUserDirectory(stack.user_pool_id, stack.group, cognito(stack.region))
    user = directory.find_by_email(args.user)
    if user is None:
        _write(err, f"nimbus: no single user with email {args.user} in {stack.user_pool_id}\n")
        return EXIT_FAILED
    if not directory.may_use_stack(user.username):
        why = f"is not in group {stack.group}" if stack.group else "is disabled"
        _write(err, f"nimbus: {args.user} {why}; a key can only act as a user of the stack\n")
        return EXIT_FAILED
    minted = mint_key(
        DynamoKeyStore(dynamodb_table(stack.table, stack.region)),
        label=args.label,
        scopes=args.scope,
        user=user,
        days=args.days,
    )
    info = minted.record.public()
    if args.json:
        _write(out, render.dumps({"key": minted.key, **info}) + "\n")
    else:
        _write(out, minted.key + "\n")
    _write(
        err,
        f"| minted {info['id']} ({info['label']}) acting as {user.email or user.username}: "
        f"{', '.join(info['scopes'])}; expires {info['expires_at'][:10]}\n"
        "| this is the only time the key is shown: give it to your MCP client as the header\n"
        "|   Authorization: Bearer <key>\n"
        f"| revoke it with `nimbus keys revoke {info['id']}`\n",
    )
    return EXIT_OK


def _dispatch(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    stack = resolve_stack(args, settings)
    if args.keys_command == "create":
        return _create(args, stack, out, err)
    store = DynamoKeyStore(dynamodb_table(stack.table, stack.region))
    if args.keys_command == "list":
        records = list_keys(store)
        if args.json:
            _write(out, render.dumps({"keys": [r.public() for r in records]}) + "\n")
        elif records:
            now_iso = now_utc().isoformat()
            rows = [_row(record, now_iso) for record in records]
            headers = ["ID", "LABEL", "USER", "SCOPES", "EXPIRES", "LAST USED"]
            _write(out, render.table(rows, headers) + "\n")
        else:
            _write(err, f"| no MCP keys in {stack.table}: mint one with `nimbus keys create`\n")
        return EXIT_OK
    # revoke
    revoke_key(store, args.id)
    if args.json:
        _write(out, render.dumps({"id": args.id, "revoked": True}) + "\n")
    _write(err, f"| revoked {args.id}: its next request is refused\n")
    return EXIT_OK


def keys(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Mint, list or revoke MCP keys on a deployed stack."""
    try:
        return _dispatch(args, settings, out, err)
    except _Usage as exc:
        _write(err, f"nimbus: {exc}\n")
        return EXIT_USAGE
    except KeyInputError as exc:
        _write(err, f"nimbus: {exc.message}\n")
        return EXIT_USAGE
    except (ClientError, BotoCoreError) as exc:
        # No credentials, no such table, not allowed: AWS's own words say which. They
        # never hold a key -- only its hash ever leaves this machine.
        _write(err, f"nimbus: AWS refused: {exc}\n")
        return EXIT_FAILED
