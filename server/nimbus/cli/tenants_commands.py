"""``nimbus tenants``: the teams sharing a deployed stack, and who is in each (#150).

It runs with your AWS credentials, straight against the stack's table, user pool and
Secrets Manager, found as ``nimbus keys`` finds them. No route changes a tenant: a user of
the stack cannot put themselves in another.

What a tenant holds, and how a caller's is decided, is in :mod:`nimbus.tenants`.
"""

from __future__ import annotations

import argparse
from typing import Any, TextIO

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from nimbus.agentjobs.updraft_key import tenant_secret
from nimbus.cli import keys_commands, render
from nimbus.cli.keys_commands import EXIT_FAILED, EXIT_OK, EXIT_USAGE, resolve_stack
from nimbus.config import Settings
from nimbus.errors import AppError
from nimbus.mcpserver.directory import CognitoUserDirectory
from nimbus.tenants import DEFAULT_TENANT, TenantStore


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus tenants`` and its actions."""
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument("--stack", metavar="NAME", help="read the table and pool from its outputs")
    where.add_argument("--table", metavar="NAME", help="the stack's table (NIMBUS_EVAL_TABLE)")
    where.add_argument("--region", help="AWS region (default: the pool's, else NIMBUS_AWS_REGION)")

    tenants = subparsers.add_parser(
        "tenants",
        parents=[output],
        help="keep teams' benches apart on a deployed stack (needs AWS credentials)",
        description=(
            "A tenant is a team with its own benches, suites, grades, validation evidence and "
            "Updraft API key. Anyone not assigned to one is in the default tenant. "
            "Evaluations and runs outside benches are still shared by the whole stack."
        ),
    )
    actions = tenants.add_subparsers(dest="tenants_command", metavar="ACTION", required=True)
    actions.add_parser("list", parents=[output, where], help="list the tenants")

    create = actions.add_parser(
        "create", parents=[output, where], help="add a tenant, and an empty secret for its key"
    )
    create.add_argument("id", help="1-32 lowercase letters, digits or '-'")
    create.add_argument("--name", help="what to call it (default: the id)")

    assign = actions.add_parser(
        "assign", parents=[output, where], help="move a user, and their MCP keys, into a tenant"
    )
    assign.add_argument("id", help=f"the tenant ('{DEFAULT_TENANT}' to take them out of theirs)")
    assign.add_argument("--user", required=True, metavar="EMAIL", help="the user to move")
    assign.add_argument(
        "--user-pool-id", metavar="ID", help="the stack's user pool (NIMBUS_AUTH_USER_POOL_ID)"
    )

    connect = actions.add_parser(
        "connect",
        parents=[output, where],
        help="give a tenant the jobs of an Updraft installation, those already stored included",
    )
    connect.add_argument("id", help=f"the tenant ('{DEFAULT_TENANT}' to give them back)")
    connect.add_argument(
        "--updraft-stack", required=True, metavar="STACK", help="a job's `stack`: which Updraft"
    )
    connect.add_argument(
        "--installation", required=True, metavar="ID", help="a job's `tenant_id` in that Updraft"
    )


def secrets_manager(region: str) -> Any:
    return boto3.client("secretsmanager", region_name=region)


def _dispatch(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    stack = resolve_stack(args, settings)
    store = TenantStore(keys_commands.dynamodb_table(stack.table, stack.region))
    action = args.tenants_command
    if action == "list":
        found = store.tenants()
        if args.json:
            out.write(render.dumps({"tenants": [{"id": k, **v} for k, v in found.items()]}) + "\n")
        elif found:
            rows = [[k, v["name"], ",".join(v["installations"]) or "-"] for k, v in found.items()]
            out.write(render.table(rows, ["ID", "NAME", "UPDRAFT INSTALLATIONS"]) + "\n")
        else:
            err.write("| only the default tenant: add one with `nimbus tenants create`\n")
        return EXIT_OK
    result = {"tenant": args.id}
    if action == "create":
        if not args.stack:
            err.write("nimbus: create needs --stack NAME: the tenant's secret is named after it\n")
            return EXIT_USAGE
        # The secret first: should the rest fail, create can simply be run again.
        result["secret"] = _secret(args.stack, args.id, stack.region)
        store.create(args.id, args.name)
        said = "created; set its Updraft API key in the app's Settings, as a user in it"
    elif action == "assign":
        if not stack.user_pool_id:
            err.write("nimbus: name the stack's user pool: --stack NAME or --user-pool-id ID\n")
            return EXIT_USAGE
        directory = CognitoUserDirectory(
            stack.user_pool_id, stack.group, keys_commands.cognito(stack.region)
        )
        user = directory.find_by_email(args.user)
        if user is None:
            err.write(f"nimbus: no single user with email {args.user} in {stack.user_pool_id}\n")
            return EXIT_FAILED
        store.assign(user.sub, args.id)
        result["user"] = args.user
        said = f"{args.user} is in it from their next request, and so are their MCP keys"
    else:
        store.connect(args.id, args.updraft_stack, args.installation)
        result["installation"] = f"{args.updraft_stack}/{args.installation}"
        said = f"has the jobs of {result['installation']}"
    if args.json:
        out.write(render.dumps(result) + "\n")
    err.write(f"| {args.id}: {said}\n")
    return EXIT_OK


def _secret(stack: str, tenant: str, region: str) -> str:
    name = tenant_secret(f"/nimbus/{stack}/tenant", tenant)
    try:
        secrets_manager(region).create_secret(
            Name=name, Description=f"Nimbus -- tenant {tenant}'s Updraft API key"
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceExistsException":
            raise
    return name


def tenants(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """List, add and fill the tenants of a deployed stack."""
    try:
        return _dispatch(args, settings, out, err)
    except keys_commands._Usage as exc:
        err.write(f"nimbus: {exc}\n")
        return EXIT_USAGE
    except AppError as exc:
        err.write(f"nimbus: {exc.message}\n")
        return EXIT_FAILED
    except (ClientError, BotoCoreError) as exc:
        err.write(f"nimbus: AWS refused: {exc}\n")
        return EXIT_FAILED
