"""Assertions about ``infra/template.yaml`` that only a deploy would otherwise catch.

``sam validate --lint`` checks that the template is well formed. It cannot
check that the *values* wire the application up correctly, and the two bugs
this file guards against both deployed clean and broke the thing they
configured:

* the eval worker inherited its environment from the AgentCore runtime, where
  ``history_backend: auto`` resolved to SQLite. Lambda sets
  ``AWS_LAMBDA_FUNCTION_NAME``, so the same environment resolves to DynamoDB --
  and the worker has no ``NIMBUS_EVAL_TABLE``, so every evaluation died in
  ``get_history_repo()`` before running anything.
* the server's Function URL had no resource policy, so every request 403'd
  (SAM only emits one for a *literal* ``AuthType: NONE``).
"""

from __future__ import annotations

import importlib
import os
import pathlib
import subprocess

import pytest
import yaml


def _find_template() -> pathlib.Path:
    """Locate ``infra/template.yaml`` by walking up, not by counting parents.

    A fixed ``parents[2]`` is wrong under mutmut, which copies ``tests/`` into
    ``server/mutants/`` and so adds a level. That shifts the path to
    ``server/infra/template.yaml``, the fixture raises, and because mutmut aborts
    when its baseline run fails, the whole mutation job dies at collection
    rather than reporting a single broken test.
    """
    for parent in pathlib.Path(__file__).resolve().parents:
        candidate = parent / "infra" / "template.yaml"
        if candidate.is_file():
            return candidate
    raise AssertionError("could not find infra/template.yaml above this test")


TEMPLATE = _find_template()


class _CfnLoader(yaml.SafeLoader):
    """A loader that tolerates CloudFormation's short intrinsic tags.

    ``!Ref``/``!GetAtt``/``!Sub`` and friends are not YAML the safe loader
    knows. Nothing here inspects an intrinsic's meaning -- the assertions are
    about plain scalars -- so they are read back as opaque markers.
    """


def _intrinsic(loader: yaml.Loader, tag_suffix: str, node: yaml.Node) -> dict[str, object]:
    if isinstance(node, yaml.ScalarNode):
        value: object = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {f"Fn::{tag_suffix}": value}


_CfnLoader.add_multi_constructor("!", _intrinsic)


@pytest.fixture(scope="module")
def template() -> dict:
    return yaml.load(TEMPLATE.read_text(), Loader=_CfnLoader)


@pytest.fixture(scope="module")
def resources(template: dict) -> dict:
    return template["Resources"]


def _env(resources: dict, logical_id: str) -> dict[str, object]:
    return resources[logical_id]["Properties"]["Environment"]["Variables"]


def test_worker_pins_sqlite_rather_than_letting_auto_resolve(resources: dict) -> None:
    """The trap: inside Lambda, ``auto`` means DynamoDB, and the worker has no table."""
    env = _env(resources, "EvalWorkerFunction")
    assert env["NIMBUS_HISTORY_BACKEND"] == "sqlite"
    assert env["NIMBUS_DB_PATH"].startswith("/tmp/")
    # Pinning is only correct *because* the worker has no table of its own to
    # point the history repo at; its DynamoDB writes go through DynamoEvalStore.
    assert "NIMBUS_EVAL_TABLE" not in env


def test_server_keeps_its_own_backend_explicit(resources: dict) -> None:
    """The server is the half that really does use DynamoDB for history."""
    env = _env(resources, "ServerFunction")
    assert env["NIMBUS_HISTORY_BACKEND"] == "dynamodb"
    assert "NIMBUS_EVAL_TABLE" in env


def test_history_retention_reaches_both_writers_and_defaults_to_forever(
    resources: dict, template: dict
) -> None:
    """The server and the worker both write history items; one rule, one parameter."""
    parameter = template["Parameters"]["HistoryRetentionDays"]
    assert parameter["Default"] == 0
    assert parameter["MinValue"] == 0
    for function in ("ServerFunction", "EvalWorkerFunction"):
        env = _env(resources, function)
        assert env["NIMBUS_HISTORY_RETENTION_DAYS"] == {"Fn::Ref": "HistoryRetentionDays"}


def test_function_url_has_a_public_resource_policy(resources: dict, template: dict) -> None:
    """``AuthType: NONE`` is not reachable on its own; SAM does not add this under a !Ref."""
    permission = resources["ServerFunctionUrlPublicPermission"]
    assert permission["Type"] == "AWS::Lambda::Permission"
    assert permission["Properties"]["Action"] == "lambda:InvokeFunctionUrl"
    assert permission["Properties"]["Principal"] == "*"
    assert permission["Properties"]["FunctionUrlAuthType"] == "NONE"
    # And it follows the parameter, so flipping to AWS_IAM does not leave a
    # public policy behind.
    assert permission["Condition"] == "ServerFunctionUrlIsPublic"
    assert "ServerFunctionUrlIsPublic" in template["Conditions"]


def test_worker_retries_an_invocation_that_fails_before_claiming(resources: dict) -> None:
    """The recovery path for a failure before the claim, where the handler raises.

    With retries off, raising would change nothing: Lambda would drop the event
    and the server's `pending` row would never move. Retries are safe only
    because a redelivery of a claimed evaluation runs nothing -- so this is on,
    and bounded.
    """
    retries = resources["EvalWorkerFunction"]["Properties"]["EventInvokeConfig"][
        "MaximumRetryAttempts"
    ]
    assert 1 <= retries <= 2


# --------------------------------------------------------------------------- #
# After the rename's overlap release
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("logical_id", ["ServerFunction", "EvalWorkerFunction"])
def test_no_setting_is_given_under_its_pre_rename_name(resources: dict, logical_id: str) -> None:
    """The overlap release has shipped everywhere: one name per setting again."""
    env = _env(resources, logical_id)

    assert not [name for name in env if name.startswith("EVALHARNESS_")]


def test_the_worker_handler_is_the_nimbus_worker(resources: dict) -> None:
    """The pre-rename ``evalharness`` shim is gone, so nothing else would import."""
    assert (
        resources["EvalWorkerFunction"]["Properties"]["Handler"]
        == "nimbus.worker.lambda_app.handler"
    )


def test_the_server_verifies_tokens_from_the_shared_pool(template: dict, resources: dict) -> None:
    """Sign-in is the Ready, Set, Cloud pool that rsc-core publishes in SSM."""
    parameter = template["Parameters"]["AuthUserPoolId"]
    assert parameter["Type"] == "AWS::SSM::Parameter::Value<String>"
    assert parameter["Default"] == "/readysetcloud/auth/user-pool-id"

    env = _env(resources, "ServerFunction")
    assert env["NIMBUS_AUTH_USER_POOL_ID"] == {"Fn::Ref": "AuthUserPoolId"}
    assert env["NIMBUS_AUTH_CLIENT_ID"] == {"Fn::Ref": "AuthClient"}
    assert resources["AuthClient"]["Properties"]["UserPoolId"] == {"Fn::Ref": "AuthUserPoolId"}


def test_an_account_in_the_shared_pool_is_not_access_without_the_group(resources: dict) -> None:
    """Anyone can sign up to the shared pool; the group is what grants this stack."""
    env = _env(resources, "ServerFunction")
    assert env["NIMBUS_AUTH_REQUIRED_GROUP"] == {"Fn::Ref": "AccessGroup"}

    group = resources["AccessGroup"]
    assert group["Type"] == "AWS::Cognito::UserPoolGroup"
    assert group["Properties"]["UserPoolId"] == {"Fn::Ref": "AuthUserPoolId"}


@pytest.mark.parametrize("logical_id", ["UserPool", "UserPoolClient"])
def test_the_stacks_own_pool_is_retained_with_its_accounts(
    resources: dict, logical_id: str
) -> None:
    assert resources[logical_id]["DeletionPolicy"] == "Retain"
    assert resources[logical_id]["UpdateReplacePolicy"] == "Retain"


def test_the_access_group_is_named_after_the_stack_unless_told_otherwise(
    template: dict, resources: dict
) -> None:
    """Group names are shared by every stack on the pool; stack names are unique."""
    assert template["Parameters"]["AccessGroupName"]["Default"] == ""
    assert template["Conditions"]["HasAccessGroupName"] == {
        "Fn::Not": [{"Fn::Equals": [{"Fn::Ref": "AccessGroupName"}, ""]}]
    }
    assert resources["AccessGroup"]["Properties"]["GroupName"] == {
        "Fn::If": [
            "HasAccessGroupName",
            {"Fn::Ref": "AccessGroupName"},
            {"Fn::Ref": "AWS::StackName"},
        ]
    }


def test_the_custom_domain_is_off_unless_both_parameters_are_given(template: dict) -> None:
    """Every deploy but production passes neither, and serves on *.cloudfront.net."""
    parameters = template["Parameters"]
    assert parameters["AppDomainName"]["Default"] == ""
    assert parameters["AppHostedZoneId"]["Default"] == ""
    assert template["Conditions"]["DeployCustomDomain"] == {
        "Fn::And": [
            {"Fn::Condition": "DeployServer"},
            {"Fn::Not": [{"Fn::Equals": [{"Fn::Ref": "AppDomainName"}, ""]}]},
            {"Fn::Not": [{"Fn::Equals": [{"Fn::Ref": "AppHostedZoneId"}, ""]}]},
        ]
    }


def test_the_distribution_serves_the_domain_on_its_own_dns_validated_certificate(
    resources: dict,
) -> None:
    certificate = resources["AppCertificate"]
    assert certificate["Condition"] == "DeployCustomDomain"
    assert certificate["Properties"]["ValidationMethod"] == "DNS"
    assert certificate["Properties"]["DomainValidationOptions"] == [
        {"DomainName": {"Fn::Ref": "AppDomainName"}, "HostedZoneId": {"Fn::Ref": "AppHostedZoneId"}}
    ]

    config = resources["AppDistribution"]["Properties"]["DistributionConfig"]
    assert config["Aliases"] == {
        "Fn::If": [
            "DeployCustomDomain",
            [{"Fn::Ref": "AppDomainName"}],
            {"Fn::Ref": "AWS::NoValue"},
        ]
    }
    on, off = config["ViewerCertificate"]["Fn::If"][1:]
    assert on["AcmCertificateArn"] == {"Fn::Ref": "AppCertificate"}
    assert on["SslSupportMethod"] == "sni-only"
    assert off == {"CloudFrontDefaultCertificate": True}


@pytest.mark.parametrize(
    "logical_id, record_type", [("AppDnsRecord", "A"), ("AppDnsRecordIpv6", "AAAA")]
)
def test_the_domain_points_at_the_distribution(
    resources: dict, logical_id: str, record_type: str
) -> None:
    record = resources[logical_id]
    assert record["Condition"] == "DeployCustomDomain"
    properties = record["Properties"]
    assert properties["Type"] == record_type
    assert properties["Name"] == {"Fn::Ref": "AppDomainName"}
    assert properties["AliasTarget"]["DNSName"] == {"Fn::GetAtt": "AppDistribution.DomainName"}
    # CloudFront's fixed alias hosted zone.
    assert properties["AliasTarget"]["HostedZoneId"] == "Z2FDTNDATAQYW2"


def test_the_app_url_is_the_custom_domain_when_there_is_one(template: dict) -> None:
    assert template["Outputs"]["AppUrl"]["Value"] == {
        "Fn::If": [
            "DeployCustomDomain",
            {"Fn::Sub": "https://${AppDomainName}"},
            {"Fn::Sub": "https://${AppDistribution.DomainName}"},
        ]
    }


def _workflow(name: str) -> str:
    return (TEMPLATE.parent.parent / ".github" / "workflows" / name).read_text()


def _production_deploy_step() -> dict:
    workflow = yaml.safe_load(_workflow("deploy.yaml"))
    steps = workflow["jobs"]["deploy-backend"]["steps"]
    return next(step for step in steps if step.get("name") == "Package and deploy the stack")


def _run_production_deploy_step(tmp_path: pathlib.Path, zone_id: str) -> tuple[int, str, str]:
    """Run the step's own shell with a fake `make` that records its arguments."""
    step = _production_deploy_step()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "make.args"
    fake_make = bin_dir / "make"
    fake_make.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > {calls}\n')
    fake_make.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "APP_DOMAIN_NAME": step["env"]["APP_DOMAIN_NAME"],
        "APP_HOSTED_ZONE_ID": zone_id,
    }
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True, check=False
    )
    return result.returncode, result.stdout, calls.read_text() if calls.exists() else ""


def test_only_production_deploys_the_custom_domain() -> None:
    step = _production_deploy_step()
    assert step["env"]["APP_DOMAIN_NAME"] == "nimbus.readysetcloud.io"
    assert step["env"]["APP_HOSTED_ZONE_ID"] == "${{ vars.HOSTED_ZONE_ID }}"

    staging = _workflow("pull-request.yaml")
    assert "APP_DOMAIN_NAME" not in staging
    assert "APP_HOSTED_ZONE_ID" not in staging


def test_production_passes_the_domain_and_zone_to_the_deploy(tmp_path: pathlib.Path) -> None:
    code, _, args = _run_production_deploy_step(tmp_path, "Z0123456789")

    assert code == 0
    assert "APP_DOMAIN_NAME=nimbus.readysetcloud.io" in args.splitlines()
    assert "APP_HOSTED_ZONE_ID=Z0123456789" in args.splitlines()


def test_production_refuses_to_deploy_without_the_hosted_zone(tmp_path: pathlib.Path) -> None:
    """Deploying on would keep whatever domain the stack had, not the one intended."""
    code, stdout, args = _run_production_deploy_step(tmp_path, "")

    assert code == 1
    assert "::error title=No hosted zone::" in stdout
    assert args == ""  # never deployed


def _statements(resources: dict, logical_id: str) -> list[dict]:
    statements: list[dict] = []
    for policy in resources[logical_id]["Properties"]["Policies"]:
        if isinstance(policy, dict):
            statements.extend(s for s in policy["Statement"] if "Action" in s)
    return statements


def _actions(statement: dict) -> set[str]:
    action = statement["Action"]
    return {action} if isinstance(action, str) else set(action)


def test_saved_mcp_servers_reach_both_runners(resources: dict) -> None:
    """Server saves and uses MCP servers; the worker only uses them.

    Both need the table and the parameter path, or a run naming a saved server
    fails in whichever lane lacks them -- and only the server may write or
    delete a server's headers. SSM access is confined to the stack's own path.
    """
    prefix = {"Fn::Sub": "/nimbus/${AWS::StackName}/mcp"}
    parameters = {
        "Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}"
        ":parameter/nimbus/${AWS::StackName}/mcp/*"
    }
    expected = {
        "ServerFunction": {"ssm:PutParameter", "ssm:GetParameter", "ssm:DeleteParameter"},
        "EvalWorkerFunction": {"ssm:GetParameter"},
    }
    for function, actions in expected.items():
        env = _env(resources, function)
        assert env["NIMBUS_MCP_TABLE"] == {"Fn::Ref": "EvalTable"}
        assert env["NIMBUS_MCP_SSM_PREFIX"] == prefix
        ssm = {
            (action, statement.get("Resource") == parameters)
            for statement in _statements(resources, function)
            for action in _actions(statement)
            if action.startswith("ssm:")
        }
        assert ssm == {(action, True) for action in actions}, function


def test_the_server_can_keep_and_check_mcp_keys(resources: dict) -> None:
    """MCP keys (nimbus.mcpserver): rows and slots in the table, users in the pool.

    Minting and revoking are TransactWriteItems, which IAM authorizes as the Put,
    Update and Delete it contains; verifying reads the key and records its use; the
    CLI lists keys through GSI1. Every request then asks the pool -- this stack's,
    and nothing wider -- whether the key's user may still use the stack, read-only.
    """
    statements = _statements(resources, "ServerFunction")
    table = {
        action
        for statement in statements
        if statement.get("Resource") == {"Fn::GetAtt": "EvalTable.Arn"}
        for action in _actions(statement)
    }
    assert {
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
    } <= table
    assert any(
        statement.get("Resource") == {"Fn::Sub": "${EvalTable.Arn}/index/GSI1"}
        and "dynamodb:Query" in _actions(statement)
        for statement in statements
    )
    cognito = [s for s in statements if any(a.startswith("cognito-idp:") for a in _actions(s))]
    assert len(cognito) == 1
    assert _actions(cognito[0]) == {
        "cognito-idp:AdminGetUser",
        "cognito-idp:AdminListGroupsForUser",
    }
    assert cognito[0]["Resource"] == {
        "Fn::Sub": "arn:${AWS::Partition}:cognito-idp:${AWS::Region}:${AWS::AccountId}"
        ":userpool/${AuthUserPoolId}"
    }
    # The pool is the one the server verifies tokens against, and the group the one
    # the web app requires: a key is refused exactly when its user would be.
    env = _env(resources, "ServerFunction")
    assert env["NIMBUS_AUTH_USER_POOL_ID"] == {"Fn::Ref": "AuthUserPoolId"}
    assert env["NIMBUS_AUTH_REQUIRED_GROUP"] == {"Fn::Ref": "AccessGroup"}
    assert env["NIMBUS_EVAL_TABLE"] == {"Fn::Ref": "EvalTable"}


# --------------------------------------------------------------------------- #
# Agent jobs (docs/agent-jobs.md)
# --------------------------------------------------------------------------- #

AGENT_JOB_RESOURCES = (
    "AgentJobIngestFunction",
    "AgentJobIngestDeadLetterQueue",
    "AgentJobIngestDeadLetterQueuePolicy",
    "AgentJobIngestDeadLetterAlarm",
)


def test_agent_job_ingest_is_off_unless_this_stack_is_the_intended_consumer(
    resources: dict, template: dict
) -> None:
    """The default bus is account-wide, so an arbitrary deployment ingests nothing."""
    parameter = template["Parameters"]["IngestAgentJobs"]
    assert parameter["Default"] == "false"
    assert parameter["AllowedValues"] == ["true", "false"]
    condition = template["Conditions"]["IngestAgentJobsEnabled"]["Fn::And"]
    assert {"Fn::Condition": "DeployEvalWorker"} in condition
    assert {"Fn::Equals": [{"Fn::Ref": "IngestAgentJobs"}, "true"]} in condition
    for logical_id in AGENT_JOB_RESOURCES:
        assert resources[logical_id]["Condition"] == "IngestAgentJobsEnabled"
    for output in ("AgentJobIngestFunctionName", "AgentJobIngestDeadLetterQueueUrl"):
        assert template["Outputs"][output]["Condition"] == "IngestAgentJobsEnabled"
    # Still no bus name to pass between the stacks.
    assert "UpdraftEventBusName" not in template["Parameters"]
    code = resources["AgentJobIngestFunction"]["Properties"]["CodeUri"]
    assert code["Key"] == {"Fn::Ref": "EvalWorkerArtifactKey"}


def test_agent_job_ingest_subscribes_to_job_finished_on_the_default_bus(resources: dict) -> None:
    props = resources["AgentJobIngestFunction"]["Properties"]
    assert props["Handler"] == "nimbus.agentjobs.lambda_app.handler"
    rule = props["Events"]["JobFinished"]
    assert rule["Type"] == "EventBridgeRule"
    # No EventBusName is the account's default bus, where Updraft publishes.
    assert "EventBusName" not in rule["Properties"]
    # The envelope only: a schemaVersion filter would hide a v2 instead of
    # sending it to the dead-letter queue.
    assert rule["Properties"]["Pattern"] == {
        "source": ["updraft.cloud"],
        "detail-type": ["Job Finished"],
    }


def test_agent_job_failures_land_on_one_dead_letter_queue(resources: dict) -> None:
    """Delivery failures and handler failures both reach the queue the alarm watches."""
    props = resources["AgentJobIngestFunction"]["Properties"]
    queue = {"Fn::GetAtt": "AgentJobIngestDeadLetterQueue.Arn"}
    assert props["Events"]["JobFinished"]["Properties"]["DeadLetterConfig"]["Arn"] == queue
    on_failure = props["EventInvokeConfig"]["DestinationConfig"]["OnFailure"]
    assert on_failure == {"Type": "SQS", "Destination": queue}
    alarm = resources["AgentJobIngestDeadLetterAlarm"]["Properties"]
    assert alarm["Dimensions"][0]["Value"] == {
        "Fn::GetAtt": "AgentJobIngestDeadLetterQueue.QueueName"
    }


def test_only_this_stacks_rule_may_dead_letter_into_the_queue(resources: dict) -> None:
    statement = resources["AgentJobIngestDeadLetterQueuePolicy"]["Properties"]["PolicyDocument"][
        "Statement"
    ][0]
    assert statement["Principal"] == {"Service": "events.amazonaws.com"}
    source = statement["Condition"]["ArnLike"]["aws:SourceArn"]["Fn::Sub"]
    assert source.endswith(":rule/${AWS::StackName}-*")


def test_agent_job_ingest_can_only_put_agent_job_items(resources: dict) -> None:
    statements = resources["AgentJobIngestFunction"]["Properties"]["Policies"][0]["Statement"]
    dynamo = [s for s in statements if str(s["Action"]).startswith("dynamodb")]
    assert [s["Action"] for s in dynamo] == ["dynamodb:PutItem"]
    leading = dynamo[0]["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    assert leading == ["AGENTJOB#*"]


def _workflow(name: str) -> str:
    return (TEMPLATE.parents[1] / ".github" / "workflows" / name).read_text()


def _deploy_backend_command(workflow: str) -> str:
    """The workflow's `make deploy-backend ...` command, continuation lines joined."""
    text = workflow.replace("\\\n", " ")
    (line,) = [line for line in text.splitlines() if "make deploy-backend" in line]
    return " ".join(line.split())


@pytest.mark.parametrize(
    ("workflow", "environment"),
    [("pull-request.yaml", "Staging"), ("deploy.yaml", "Production")],
)
def test_only_the_staging_and_production_stacks_consume_agent_jobs(workflow, environment):
    """The isolation invariant agent-job ingest relies on (docs/agent-jobs.md).

    Each environment's intended stack turns ingestion on; anything else deploys
    with it off. Both environments deploy the *same* stack name in the *same*
    region, which cannot coexist in one account -- so Staging and Production are
    separate accounts, and production jobs cannot reach the staging stack.
    """
    text = _workflow(workflow)
    command = _deploy_backend_command(text)
    assert "STACK_NAME=llm-eval-harness" in command
    assert "DEPLOY_REGION=us-east-1" in command
    assert "INGEST_AGENT_JOBS=true" in command
    assert f"environment: {environment}" in text


# --------------------------------------------------------------------------- #
# Updraft by URL and API key (#105)
# --------------------------------------------------------------------------- #


def test_updraft_is_reached_by_url_with_a_key_kept_in_a_secret(
    resources: dict, template: dict
) -> None:
    parameters = template["Parameters"]
    assert parameters["UpdraftUrl"]["Default"] == ""
    # No parameter carries the key: it would be on every deploy's command line.
    assert not [name for name in parameters if "Key" in name and "Updraft" in name]
    secret = resources["UpdraftApiKeySecret"]
    assert secret["Type"] == "AWS::SecretsManager::Secret"
    assert secret["Condition"] == "DeployServer"
    # From before each user had their own. A deploy that removed it would lose the key
    # before scripts/move_benches_to_user.py could copy it.
    assert "SecretString" not in secret["Properties"]
    assert "GenerateSecretString" not in secret["Properties"]
    assert template["Outputs"]["UpdraftApiKeySecretArn"]["Value"] == {
        "Fn::Ref": "UpdraftApiKeySecret"
    }
    env = _env(resources, "ServerFunction")
    assert "NIMBUS_UPDRAFT_API_KEY_SECRET" not in env
    assert env["NIMBUS_UPDRAFT_URL"]["Fn::If"][1] == {"Fn::Ref": "UpdraftUrl"}
    # Left empty, a stack reaches Updraft at its well-known URL: no deploy has to name
    # it, and a stack that stored an empty value before gets it too.
    assert env["NIMBUS_UPDRAFT_URL"]["Fn::If"][2] == "https://updraft.readysetcloud.io"
    statements = [
        s
        for policy in resources["ServerFunction"]["Properties"]["Policies"]
        if isinstance(policy, dict)
        for s in policy["Statement"]
        if isinstance(s, dict) and "Action" in s
    ]
    # Each user's key is in a secret of their own, which the server makes. It reads no other.
    (grant,) = [s for s in statements if "secretsmanager" in str(s["Action"])]
    assert grant["Resource"]["Fn::Sub"].endswith(":secret:/nimbus/${AWS::StackName}/tenant/*")
    assert env["NIMBUS_TENANT_SECRET_PREFIX"] == {"Fn::Sub": "/nimbus/${AWS::StackName}/tenant"}
    assert sorted(grant["Action"]) == [
        "secretsmanager:CreateSecret",
        "secretsmanager:GetSecretValue",
        "secretsmanager:PutSecretValue",
    ]
    # The key is the only way in: no SigV4 fallback, its parameters, env or grant (#109).
    assert "ServerReachesUpdraft" not in template["Conditions"]
    assert "UpdraftApiId" not in parameters and "UpdraftApiStage" not in parameters
    assert "NIMBUS_UPDRAFT_API_URL" not in env
    assert "execute-api" not in str(resources["ServerFunction"])


# --------------------------------------------------------------------------- #
# The bench validator (validate_bench)
# --------------------------------------------------------------------------- #


def test_the_bench_validator_is_off_unless_its_artifact_is_given(
    resources: dict, template: dict
) -> None:
    assert template["Parameters"]["BenchValidatorArtifactKey"]["Default"] == ""
    for logical_id in ("BenchValidatorRole", "BenchValidatorLogGroup"):
        assert resources[logical_id]["Condition"] == "DeployBenchValidator"
    # One host or the other, never both; CodeBuild unless asked.
    assert template["Parameters"]["BenchValidatorHost"]["Default"] == "codebuild"
    for logical_id in ("BenchValidatorProject", "BenchValidatorImage"):
        host = resources[logical_id]["Condition"]
        assert host == "DeployBenchValidator" + logical_id.replace("BenchValidator", "").replace(
            "Image", "Microvm"
        )
        assert {"Fn::Condition": "DeployBenchValidator"} in template["Conditions"][host]["Fn::And"]
    project = _env(resources, "ServerFunction")["NIMBUS_BENCH_VALIDATOR_PROJECT"]["Fn::If"]
    assert project[0] == "DeployBenchValidatorProject"
    assert project[1] == {"Fn::Ref": "BenchValidatorProject"}


def _all_statements(document: dict) -> list[dict]:
    """A policy's statements, the conditional ones as if they applied."""
    return [s["Fn::If"][1] if "Fn::If" in s else s for s in document["Statement"]]


def test_the_validators_microvm_image_is_built_from_the_packaged_artifact(
    resources: dict,
) -> None:
    props = resources["BenchValidatorImage"]["Properties"]
    key = resources["BenchValidatorProject"]["Properties"]["Source"]["Location"]["Fn::Sub"]
    assert props["CodeArtifact"]["Uri"]["Fn::Sub"] == f"s3://{key}"
    assert props["CpuConfigurations"] == [{"Architecture": "X86_64"}]
    dockerfile = "server/nimbus/worker/microvm/Dockerfile"
    root = TEMPLATE.parents[1]
    assert (root / dockerfile).is_file()
    assert (root / "Makefile").read_text().count(
        f"EVAL_WORKER_DOCKERFILE=$(CURDIR)/{dockerfile}"
    ) == 2
    # All of what hooks.py reads of the image's environment.
    from nimbus.worker.microvm import hooks

    assert {v["Key"] for v in props["EnvironmentVariables"]} == set(hooks.SETTINGS)
    assert props["Hooks"]["Port"] == hooks.PORT
    # The server may start and look at microVMs of this image, with this role, and no other.
    policies = resources["ServerFunction"]["Properties"]["Policies"]
    granted = [s for p in policies if "Statement" in p for s in _all_statements(p)]
    by_action = {str(s["Action"]): s["Resource"] for s in granted}
    image = by_action["['lambda:RunMicrovm', 'lambda:GetMicrovm']"]
    assert image == {"Fn::GetAtt": "BenchValidatorImage.ImageArn"}
    assert by_action["iam:PassRole"] == {"Fn::GetAtt": "BenchValidatorRole.Arn"}


def test_only_the_validator_reads_the_grading_credential_and_it_reads_nothing_else(
    resources: dict,
) -> None:
    secret = {"Fn::Ref": "GradingCredentialSecret"}
    assert "SecretString" not in resources["GradingCredentialSecret"]["Properties"]
    assert "GradingCredentialSecret" not in str(resources["ServerFunction"])
    assert "GradingCredentialSecret" not in str(resources["EvalWorkerFunction"])
    (policy,) = resources["BenchValidatorRole"]["Properties"]["Policies"]
    statements = _all_statements(policy["PolicyDocument"])
    granted = [s for s in statements if s["Resource"] == secret]
    assert [s["Action"] for s in granted] == ["secretsmanager:GetSecretValue"]
    # A validation can spend no model money, and touches validation items alone.
    assert "bedrock" not in str(statements)
    (table,) = [s for s in statements if "dynamodb" in str(s["Action"])]
    assert table["Action"] == ["dynamodb:GetItem", "dynamodb:PutItem"]
    leading = table["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    assert leading == ["VALIDATION#*"]


def test_a_microvms_role_reaches_the_broker_and_nobodys_data(resources: dict) -> None:
    """Every user's hidden tests run under it."""
    (policy,) = resources["BenchValidatorRole"]["Properties"]["Policies"]
    on_codebuild = []
    on_microvm = []
    for statement in policy["PolicyDocument"]["Statement"]:
        host, given, _ = statement.get("Fn::If", (None, statement, None))
        if host != "DeployBenchValidatorProject":
            on_microvm.append(given)
        if host != "DeployBenchValidatorMicrovm":
            on_codebuild.append(given)
    microvm = [
        a for s in on_microvm for a in ([s["Action"]] if type(s["Action"]) is str else s["Action"])
    ]
    assert [a for a in microvm if not a.startswith(("logs:", "s3:Get"))] == [
        "lambda:InvokeFunction"
    ]
    (invoke,) = [s for s in on_microvm if s["Action"] == "lambda:InvokeFunction"]
    assert invoke["Resource"] == {"Fn::GetAtt": "BenchValidatorBroker.Arn"}
    assert "lambda:" not in str(on_codebuild)

    broker = resources["BenchValidatorBroker"]
    assert broker["Condition"] == "DeployBenchValidatorMicrovm"
    props = broker["Properties"]
    module, name = props["Handler"].rsplit(".", 1)
    assert callable(getattr(importlib.import_module(module), name))
    assert props["CodeUri"]["Key"] == {"Fn::Ref": "BenchValidatorArtifactKey"}
    statements = {str(s["Action"]): s for s in props["Policies"][0]["Statement"]}
    assert set(statements) == {
        "secretsmanager:GetSecretValue",
        "['dynamodb:GetItem', 'dynamodb:PutItem']",
        "lambda:TerminateMicrovm",
        "s3:GetObject",
    }
    stored = {"Fn::Sub": "${FixtureBucket.Arn}/fixtures/*"}
    assert statements["s3:GetObject"]["Resource"] == stored
    table = statements["['dynamodb:GetItem', 'dynamodb:PutItem']"]["Condition"]
    assert table == {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["VALIDATION#*"]}}
    image = resources["BenchValidatorImage"]["Properties"]["Name"]["Fn::Sub"]
    ends = statements["lambda:TerminateMicrovm"]["Resource"]["Fn::Sub"]
    assert ends.endswith(f":microvm-image:{image}")


def test_stored_fixtures_are_private_and_outlive_the_stack(resources: dict) -> None:
    bucket = resources["FixtureBucket"]
    assert bucket["DeletionPolicy"] == bucket["UpdateReplacePolicy"] == "Retain"
    assert all(bucket["Properties"]["PublicAccessBlockConfiguration"].values())
    # The server and the broker, and no machine that runs anyone's tests.
    readers = {name for name, found in resources.items() if "FixtureBucket" in str(found)}
    assert readers - {"FixtureBucket"} == {"ServerFunction", "BenchValidatorBroker"}


def test_the_validators_build_runs_the_packaged_script(resources: dict) -> None:
    props = resources["BenchValidatorProject"]["Properties"]
    assert props["Environment"]["PrivilegedMode"] is True
    build = yaml.safe_load(props["Source"]["BuildSpec"])
    (command,) = build["phases"]["build"]["commands"]
    script = "nimbus/worker/bench_validator.sh"
    assert script in command and (TEMPLATE.parents[1] / "server" / script).is_file()
    # The secret is named to the build, never put in its environment.
    env = {v["Name"]: v for v in props["Environment"]["EnvironmentVariables"]}
    secret = env["NIMBUS_GRADING_CREDENTIAL_SECRET"]["Value"]
    assert secret == {"Fn::Ref": "GradingCredentialSecret"}
    assert all(v.get("Type", "PLAINTEXT") == "PLAINTEXT" for v in env.values())


def test_the_deploy_role_policy_covers_the_validators_resources_and_no_others(
    resources: dict,
) -> None:
    text = (TEMPLATE.parent / "deploy-role-policy.yaml").read_text()
    policy = yaml.load(text, Loader=_CfnLoader)["Resources"]["BenchValidatorDeployPolicy"]
    statements = {s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]}
    # The names template.yaml gives (or CloudFormation makes of its logical ids).
    name = resources["BenchValidatorProject"]["Properties"]["Name"]["Fn::Sub"]
    assert statements["Project"]["Resource"]["Fn::Sub"].endswith(
        "project/" + name.replace("AWS::StackName", "AppStackName")
    )
    assert {"BenchValidatorRole", "BenchValidatorLogGroup"} <= set(resources)
    assert "-BenchValidatorRole-*" in statements["ProjectRole"]["Resource"]["Fn::Sub"]
    assert "-BenchValidatorLogGroup-*" in statements["BuildLogs"]["Resource"]["Fn::Sub"]
    condition = statements["HandTheRoleToItsHostsOnly"]["Condition"]
    hosts = ["codebuild.amazonaws.com", "lambda.amazonaws.com"]
    assert condition == {"StringEquals": {"iam:PassedToService": hosts}}
    image = resources["BenchValidatorImage"]["Properties"]
    assert statements["Image"]["Resource"]["Fn::Sub"].endswith(
        "microvm-image:" + image["Name"]["Fn::Sub"].replace("AWS::StackName", "AppStackName")
    )
    # These cannot be scoped to a resource; everything else is. Creating an image is
    # limited by the tag the template gives it.
    unscoped = {sid for sid, s in statements.items() if s["Resource"] == "*"}
    assert unscoped == {"FindBuildLogs", "CreateImage", "ImageNetwork"}
    tag = {"aws:RequestTag/nimbus:stack": {"Fn::Ref": "AppStackName"}}
    assert statements["CreateImage"]["Condition"] == {"StringEquals": tag}
    assert image["Tags"] == [{"Key": "nimbus:stack", "Value": {"Fn::Ref": "AWS::StackName"}}]
    assert not [a for s in statements.values() for a in s["Action"] if a.endswith(":*")]
    assert "secretsmanager:GetSecretValue" not in str(statements)
    # Nothing here writes on the validator's role unless it carries the boundary.
    bounded = statements["ProjectRoleUnderItsBoundary"]
    assert bounded["Condition"] == {
        "StringEquals": {"iam:PermissionsBoundary": {"Fn::Ref": "BenchValidatorBoundary"}}
    }
    writes = {"iam:CreateRole", "iam:PutRolePolicy", "iam:PutRolePermissionsBoundary"}
    assert set(bounded["Action"]) == writes
    others = str([s for sid, s in statements.items() if sid != "ProjectRoleUnderItsBoundary"])
    for action in (*writes, "iam:AttachRolePolicy", "iam:DeleteRolePermissionsBoundary"):
        assert action not in others
    assert "iam:CreatePolicyVersion" not in str(statements)
    # The deploy role never deploys its own grant.
    for workflow in ("deploy.yaml", "pull-request.yaml"):
        assert "deploy-role-policy" not in _workflow(workflow)


def test_the_validators_boundary_allows_what_its_role_needs_and_nothing_more(
    resources: dict,
) -> None:
    text = (TEMPLATE.parent / "deploy-role-policy.yaml").read_text()
    boundary = yaml.load(text, Loader=_CfnLoader)["Resources"]["BenchValidatorBoundary"]
    role = resources["BenchValidatorRole"]["Properties"]
    name = boundary["Properties"]["ManagedPolicyName"]["Fn::Sub"]
    assert role["PermissionsBoundary"]["Fn::Sub"].endswith(
        ":policy/" + name.replace("AppStackName", "AWS::StackName")
    )

    def actions(document: dict) -> set[str]:
        found: set[str] = set()
        for statement in _all_statements(document):
            action = statement["Action"]
            found |= {action} if isinstance(action, str) else set(action)
        return found

    ceiling = boundary["Properties"]["PolicyDocument"]
    assert actions(ceiling) == actions(role["Policies"][0]["PolicyDocument"])
    assert all(s["Resource"] != "*" for s in ceiling["Statement"])
    assert [s["Condition"] for s in ceiling["Statement"] if "Condition" in s] == [
        {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["VALIDATION#*"]}}
    ]
    # Its name patterns hold only while CloudFormation generates these names.
    assert "TableName" not in resources["EvalTable"]["Properties"]
    assert "BucketName" not in resources["ArtifactBucket"]["Properties"]
