"""CDK contracts for immutable Phase 474 release storage and authority."""

from __future__ import annotations

import json
import re
import runpy
from pathlib import Path
from typing import Any

import aws_cdk as cdk
from aws_cdk.assertions import Template

from stacks.api_stack import ApiStack
from stacks.auth_stack import AuthStack
from stacks.database_stack import DatabaseStack
from stacks.frontend_stack import FrontendStack
from stacks.lambda_dist_guard import LambdaDistAsset
from stacks.monitoring_stack import MonitoringStack
from stacks.release_delivery_stack import ReleaseDeliveryStack
from stacks.storage_stack import StorageStack


ACCOUNT = "111122223333"
REGION = "eu-central-2"
OIDC_ISSUER = "token.actions.githubusercontent.com"


def _templates() -> tuple[dict[str, Any], dict[str, Any]]:
    app = cdk.App()
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    storage = StorageStack(app, "TestStorage", env=env)
    frontend = FrontendStack(app, "TestFrontend", env=env)
    delivery = ReleaseDeliveryStack(
        app,
        "TestReleaseDelivery",
        artifact_bucket=storage.release_artifact_bucket,
        evidence_bucket=storage.release_evidence_bucket,
        web_bucket=frontend.spa_bucket,
        distribution=frontend.distribution,
        env=env,
    )
    return (
        Template.from_stack(storage).to_json(),
        Template.from_stack(delivery).to_json(),
    )


def _named_resources(template: dict[str, Any], resource_type: str) -> dict[str, Any]:
    return {
        logical_id: resource
        for logical_id, resource in template["Resources"].items()
        if resource["Type"] == resource_type
    }


def _role_by_name(template: dict[str, Any], role_name: str) -> dict[str, Any]:
    roles = _named_resources(template, "AWS::IAM::Role")
    matches = [
        role
        for role in roles.values()
        if role["Properties"].get("RoleName") == role_name
    ]
    assert len(matches) == 1
    return matches[0]


def _policy_for_role(template: dict[str, Any], role_name: str) -> dict[str, Any] | None:
    role = _role_by_name(template, role_name)
    logical_id = next(
        logical_id
        for logical_id, resource in _named_resources(template, "AWS::IAM::Role").items()
        if resource is role
    )
    matches: list[dict[str, Any]] = []
    for policy in _named_resources(template, "AWS::IAM::Policy").values():
        roles = policy["Properties"].get("Roles", [])
        if {"Ref": logical_id} in roles:
            matches.append(policy)
    assert len(matches) <= 1
    return matches[0] if matches else None


def _statements(policy: dict[str, Any] | None) -> list[dict[str, Any]]:
    if policy is None:
        return []
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    return statements if isinstance(statements, list) else [statements]


def test_release_storage_is_private_versioned_encrypted_and_locked() -> None:
    storage, _ = _templates()
    buckets = _named_resources(storage, "AWS::S3::Bucket")
    release_buckets = [
        bucket
        for bucket in buckets.values()
        if bucket["Properties"].get("BucketName", "").startswith("stoa-release-")
    ]

    assert len(release_buckets) == 2
    for bucket in release_buckets:
        properties = bucket["Properties"]
        assert properties["VersioningConfiguration"] == {"Status": "Enabled"}
        assert properties["ObjectLockEnabled"] is True
        assert properties["BucketEncryption"]["ServerSideEncryptionConfiguration"]
        assert properties["PublicAccessBlockConfiguration"] == {
            "BlockPublicAcls": True,
            "BlockPublicPolicy": True,
            "IgnorePublicAcls": True,
            "RestrictPublicBuckets": True,
        }
        assert bucket["DeletionPolicy"] == "Retain"
        assert bucket["UpdateReplacePolicy"] == "Retain"


def test_release_storage_retention_is_at_least_90_days_and_has_no_expiry() -> None:
    storage, _ = _templates()
    buckets = _named_resources(storage, "AWS::S3::Bucket")
    retention_days: dict[str, int] = {}
    for bucket in buckets.values():
        name = bucket["Properties"].get("BucketName", "")
        if not name.startswith("stoa-release-"):
            continue
        properties = bucket["Properties"]
        default_retention = properties["ObjectLockConfiguration"]["Rule"][
            "DefaultRetention"
        ]
        retention_days[name] = default_retention["Days"]
        assert default_retention["Mode"] == "GOVERNANCE"
        assert default_retention["Days"] >= 90
        assert "LifecycleConfiguration" not in properties

    assert retention_days[f"stoa-release-artifacts-{ACCOUNT}"] == 90
    assert retention_days[f"stoa-release-evidence-{ACCOUNT}"] == 2555


def test_release_roles_have_exact_github_oidc_subjects() -> None:
    _, delivery = _templates()
    expected_subjects = {
        "stoa-release-verify": "repo:stoasystem/stoa-backend:ref:refs/heads/main",
        "stoa-release-upload": "repo:stoasystem/stoa-backend:ref:refs/heads/main",
        "stoa-release-staging": "repo:stoasystem/stoa-backend:environment:staging",
        "stoa-release-production": "repo:stoasystem/stoa-backend:environment:production",
        "stoa-release-rollback": "repo:stoasystem/stoa-backend:environment:production",
    }

    for role_name, subject in expected_subjects.items():
        role = _role_by_name(delivery, role_name)
        statements = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        assert statements == [
            {
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    "StringEquals": {
                        f"{OIDC_ISSUER}:aud": "sts.amazonaws.com",
                        f"{OIDC_ISSUER}:sub": subject,
                    }
                },
                "Effect": "Allow",
                "Principal": {
                    "Federated": (
                        f"arn:aws:iam::{ACCOUNT}:oidc-provider/{OIDC_ISSUER}"
                    )
                },
            }
        ]


def test_verify_role_has_no_release_or_storage_authority() -> None:
    _, delivery = _templates()
    _role_by_name(delivery, "stoa-release-verify")
    assert _policy_for_role(delivery, "stoa-release-verify") is None


def test_release_role_permissions_are_separated_and_resource_scoped() -> None:
    _, delivery = _templates()
    expected_actions = {
        "stoa-release-upload": {"s3:PutObject", "s3:PutObjectTagging"},
        # No web pointer and no CloudFront: there is no staging site (#82).
        "stoa-release-staging": {
            "s3:GetObject",
            "s3:GetObjectVersion",
            "s3:PutObject",
            "s3:PutObjectTagging",
        },
        "stoa-release-production": {
            "cloudfront:CreateInvalidation",
            "s3:GetObject",
            "s3:GetObjectVersion",
            "s3:PutObject",
            "s3:PutObjectTagging",
        },
        "stoa-release-rollback": {
            "cloudfront:CreateInvalidation",
            "s3:GetObject",
            "s3:GetObjectVersion",
            "s3:PutObject",
            "s3:PutObjectTagging",
        },
    }

    for role_name, allowed_actions in expected_actions.items():
        statements = _statements(_policy_for_role(delivery, role_name))
        assert statements
        flattened_actions: set[str] = set()
        for statement in statements:
            actions = statement["Action"]
            flattened_actions.update(actions if isinstance(actions, list) else [actions])
            resources = statement["Resource"]
            resources = resources if isinstance(resources, list) else [resources]
            assert "*" not in resources
            assert all(resource != "*" for resource in resources)
        assert flattened_actions == allowed_actions


def test_release_roles_cannot_delete_or_deploy() -> None:
    _, delivery = _templates()
    forbidden_fragments = ("Delete", "UpdateFunction", "PublishVersion", "Alias")
    for role_name in (
        "stoa-release-verify",
        "stoa-release-upload",
        "stoa-release-staging",
        "stoa-release-production",
        "stoa-release-rollback",
    ):
        for statement in _statements(_policy_for_role(delivery, role_name)):
            actions = statement["Action"]
            actions = actions if isinstance(actions, list) else [actions]
            assert not any(
                fragment in action
                for action in actions
                for fragment in forbidden_fragments
            )


def test_release_delivery_stack_has_no_web_pointer_resources() -> None:
    _, delivery = _templates()
    forbidden_types = {
        "AWS::DynamoDB::Table",
        "AWS::CloudFront::Distribution",
    }
    actual_types = {
        resource["Type"] for resource in delivery["Resources"].values()
    }
    assert actual_types.isdisjoint(forbidden_types)


def _api_stack(
    monkeypatch: Any, tmp_path: Path
) -> tuple[cdk.App, StorageStack, ApiStack]:
    dist_dir = tmp_path / "lambda-dist"
    dist_dir.mkdir()
    monkeypatch.setattr(
        "stacks.api_stack.verify_lambda_dist",
        lambda: LambdaDistAsset(path=dist_dir, asset_hash="0" * 64),
    )

    app = cdk.App()
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    auth = AuthStack(app, "TestAuth", env=env)
    database = DatabaseStack(app, "TestDatabase", env=env)
    storage = StorageStack(app, "TestApiStorage", env=env)
    api = ApiStack(
        app,
        "TestApi",
        user_pool=auth.user_pool,
        student_client=auth.student_client,
        parent_client=auth.parent_client,
        teacher_client=auth.teacher_client,
        admin_client=auth.admin_client,
        table=database.table,
        images_bucket=storage.images_bucket,
        reports_bucket=storage.reports_bucket,
        immutable_evidence_bucket=storage.immutable_evidence_bucket,
        env=env,
    )
    return app, storage, api


def _api_template(monkeypatch: Any, tmp_path: Path) -> dict[str, Any]:
    _, _, api = _api_stack(monkeypatch, tmp_path)
    return Template.from_stack(api).to_json()


def _resource_by_property(
    template: dict[str, Any], resource_type: str, property_name: str, value: str
) -> tuple[str, dict[str, Any]]:
    matches = [
        (logical_id, resource)
        for logical_id, resource in _named_resources(template, resource_type).items()
        if resource["Properties"].get(property_name) == value
    ]
    assert len(matches) == 1
    return matches[0]


def _alias_by_function_and_name(
    template: dict[str, Any], function_name: str, alias_name: str
) -> tuple[str, dict[str, Any]]:
    function_logical_id, _ = _resource_by_property(
        template, "AWS::Lambda::Function", "FunctionName", function_name
    )
    matches = [
        (logical_id, resource)
        for logical_id, resource in _named_resources(template, "AWS::Lambda::Alias").items()
        if resource["Properties"].get("Name") == alias_name
        and function_logical_id in json.dumps(resource["Properties"]["FunctionName"])
    ]
    assert len(matches) == 1
    return matches[0]


def test_every_lambda_log_group_is_kept_90_days_without_being_replaced(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """#20: Lambda logs may hold student-related detail and were kept forever."""
    template = _api_template(monkeypatch, tmp_path)
    functions = _named_resources(template, "AWS::Lambda::Function")
    named = {
        logical_id: resource["Properties"]["FunctionName"]
        for logical_id, resource in functions.items()
        if "FunctionName" in resource["Properties"]
    }
    assert set(named.values()) == {
        "stoa-api",
        "stoa-weekly-report",
        "stoa-dispatch-reconciler",
        "stoa-account-deletion",
        "stoa-conversation-generation",
    }

    retention_by_function: dict[str, int] = {}
    for resource in _named_resources(template, "Custom::LogRetention").values():
        properties = resource["Properties"]
        parts = properties["LogGroupName"]["Fn::Join"][1]
        assert parts[0] == "/aws/lambda/"
        retention_by_function[parts[1]["Ref"]] = properties["RetentionInDays"]
    assert retention_by_function == {logical_id: 90 for logical_id in named}

    # The groups exist already, created by Lambda. Declaring one here would
    # fail the deploy, because the name is taken, unless it were first brought
    # in with `cdk import`. Only the gateway's own access log is declared.
    declared = [
        resource["Properties"].get("LogGroupName")
        for resource in _named_resources(template, "AWS::Logs::LogGroup").values()
    ]
    assert declared == ["/aws/apigateway/stoa-api/access"]
    access_log = next(iter(_named_resources(template, "AWS::Logs::LogGroup").values()))
    assert access_log["Properties"]["RetentionInDays"] == 90


def test_lambda_versions_and_aliases_bind_api_and_scheduler(
    monkeypatch: Any, tmp_path: Path
) -> None:
    template = _api_template(monkeypatch, tmp_path)
    aliases = _named_resources(template, "AWS::Lambda::Alias")
    # The application's functions are the named ones. CDK's own unnamed
    # provider (the log retention handler, #20) is not released and has no alias.
    functions = {
        logical_id: resource
        for logical_id, resource in _named_resources(template, "AWS::Lambda::Function").items()
        if "FunctionName" in resource["Properties"]
    }
    # Every deployed function is reached through an alias, never $LATEST.
    assert len(aliases) >= len(functions)
    assert {resource["Properties"]["Name"] for resource in aliases.values()} == {
        "staging",
        "production",
    }

    versions = _named_resources(template, "AWS::Lambda::Version")
    assert len(versions) == len(functions)
    for alias in aliases.values():
        assert alias["Properties"]["FunctionVersion"] != "$LATEST"
        assert "Fn::GetAtt" in alias["Properties"]["FunctionVersion"]

    api_production_alias, _ = _alias_by_function_and_name(
        template, "stoa-api", "production"
    )
    weekly_production_alias, _ = _alias_by_function_and_name(
        template, "stoa-weekly-report", "production"
    )
    integrations = _named_resources(template, "AWS::ApiGatewayV2::Integration")
    assert any(api_production_alias in json.dumps(resource) for resource in integrations.values())
    schedules = _named_resources(template, "AWS::Scheduler::Schedule")
    assert any(weekly_production_alias in json.dumps(resource) for resource in schedules.values())
    _, api_function = _resource_by_property(
        template, "AWS::Lambda::Function", "FunctionName", "stoa-api"
    )
    weekly_report_target = api_function["Properties"]["Environment"]["Variables"][
        "WEEKLY_REPORT_FUNCTION_NAME"
    ]
    assert weekly_production_alias in json.dumps(weekly_report_target)

    api_env = api_function["Properties"]["Environment"]["Variables"]
    assert api_env["STRIPE_CHECKOUT_WEB_ORIGINS"] == '["https://app.stoaedu.ch"]'
    assert api_env["APP_BASE_URL"] == "https://app.stoaedu.ch"

    github_update_policies = [
        resource
        for resource in _named_resources(template, "AWS::IAM::Policy").values()
        if resource["Properties"].get("PolicyName") == "stoa-github-backend-alias-update"
    ]
    assert len(github_update_policies) == 1
    github_statements = _statements(github_update_policies[0])
    assert len(github_statements) == 6
    (
        function_update,
        alias_update,
        version_wait,
        version_list,
        version_delete,
        _seed_stamp_read,
    ) = github_statements
    assert set(function_update["Action"]) == {
        "lambda:GetFunction",
        "lambda:GetFunctionConfiguration",
        "lambda:PublishVersion",
        "lambda:UpdateFunctionCode",
    }
    function_resources = json.dumps(function_update["Resource"])
    assert "StoaApiFunction" in function_resources
    assert "StoaWeeklyReportFunction" in function_resources
    assert set(alias_update["Action"]) == {
        "lambda:GetAlias",
        "lambda:GetFunction",
        "lambda:UpdateAlias",
    }

    # stoa-backend#828: the pipeline waits for a version, then deletes old ones.
    def reads_as(resource: Any) -> tuple[str, str]:
        """The function a `Fn::Join` ARN names and what follows it."""
        separator, parts = resource["Fn::Join"]
        assert separator == ""
        reference, suffix = parts
        return reference["Fn::GetAtt"][0], suffix

    assert version_wait["Action"] == ["lambda:GetFunctionConfiguration"]
    waited = [reads_as(resource) for resource in version_wait["Resource"]]
    assert {suffix for _, suffix in waited} == {":*"}
    assert len({name for name, _ in waited}) == len(waited) == 5
    api_logical_id, _ = _resource_by_property(
        template, "AWS::Lambda::Function", "FunctionName", "stoa-api"
    )
    assert set(version_list["Action"]) == {
        "lambda:ListAliases",
        "lambda:ListVersionsByFunction",
    }
    # Deleting names a version of stoa-api: never the function, never another one.
    assert version_delete["Action"] == ["lambda:DeleteFunction"]
    [deletable] = version_delete["Resource"]
    assert reads_as(deletable) == (api_logical_id, ":*")


def test_release_roles_can_only_move_aliases_and_stale_dist_bypass_is_absent(
    monkeypatch: Any, tmp_path: Path
) -> None:
    app, storage, api = _api_stack(monkeypatch, tmp_path)
    frontend = FrontendStack(
        app,
        "TestAliasFrontend",
        env=cdk.Environment(account=ACCOUNT, region=REGION),
    )
    delivery = ReleaseDeliveryStack(
        app,
        "TestAliasDelivery",
        artifact_bucket=storage.release_artifact_bucket,
        evidence_bucket=storage.release_evidence_bucket,
        web_bucket=frontend.spa_bucket,
        distribution=frontend.distribution,
        lambda_aliases=(
            api.api_staging_alias,
            api.api_production_alias,
            api.weekly_report_staging_alias,
            api.weekly_report_production_alias,
        ),
        staging_lambda_aliases=(api.api_staging_alias, api.weekly_report_staging_alias),
        env=cdk.Environment(account=ACCOUNT, region=REGION),
    )
    delivery_template = Template.from_stack(delivery).to_json()
    # stoasystem/stoa-backend#82: staging reaches staging aliases only.
    staging = _statements(_policy_for_role(delivery_template, "stoa-release-staging"))
    [staging_aliases] = [s for s in staging if "lambda:UpdateAlias" in s["Action"]]
    rendered_staging = json.dumps(staging_aliases["Resource"])
    assert "StoaApiStagingAlias" in rendered_staging
    assert "StoaWeeklyReportStagingAlias" in rendered_staging
    assert "ProductionAlias" not in json.dumps(staging)
    for role_name in (
        "stoa-release-production",
        "stoa-release-rollback",
    ):
        statements = _statements(_policy_for_role(delivery_template, role_name))
        lambda_statements = [
            statement
            for statement in statements
            if "lambda:UpdateAlias" in statement["Action"]
        ]
        assert len(lambda_statements) == 1
        assert set(lambda_statements[0]["Action"]) == {
            "lambda:GetAlias",
            "lambda:GetFunction",
            "lambda:UpdateAlias",
        }
        rendered = json.dumps(lambda_statements[0]["Resource"])
        assert "StoaApiProductionAlias" in rendered
        assert "StoaWeeklyReportProductionAlias" in rendered
        assert "UpdateFunctionCode" not in json.dumps(statements)
        assert "PublishVersion" not in json.dumps(statements)

    guard_source = Path(__file__).parents[1] / "stacks" / "lambda_dist_guard.py"
    assert "ALLOW_STALE_LAMBDA_DIST" not in guard_source.read_text(encoding="utf-8")


def test_frontend_serves_a_versioned_descriptor_and_immutable_release_prefixes() -> None:
    app = cdk.App()
    frontend = FrontendStack(
        app,
        "TestFrontend",
        env=cdk.Environment(account=ACCOUNT, region=REGION),
    )
    template = Template.from_stack(frontend).to_json()

    bucket = next(iter(_named_resources(template, "AWS::S3::Bucket").values()))
    assert bucket["Properties"]["VersioningConfiguration"] == {"Status": "Enabled"}
    assert bucket["DeletionPolicy"] == "Retain"
    assert bucket["UpdateReplacePolicy"] == "Retain"
    distribution = next(
        iter(_named_resources(template, "AWS::CloudFront::Distribution").values())
    )
    behaviors = distribution["Properties"]["DistributionConfig"]["CacheBehaviors"]
    served_release = next(
        behavior for behavior in behaviors if behavior["PathPattern"] == "/served-release.json"
    )
    runtime_config = next(
        behavior for behavior in behaviors if behavior["PathPattern"] == "/runtime-config.json"
    )
    disabled_cache = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    assert served_release["CachePolicyId"] == disabled_cache
    assert runtime_config["CachePolicyId"] == disabled_cache
    assert (
        served_release["TargetOriginId"]
        == distribution["Properties"]["DistributionConfig"]["DefaultCacheBehavior"]["TargetOriginId"]
    )


def test_release_roles_can_write_only_immutable_web_prefixes_and_the_served_pointer() -> None:
    app = cdk.App()
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    frontend = FrontendStack(app, "TestPointerFrontend", env=env)
    storage = StorageStack(app, "TestPointerStorage", env=env)
    delivery = ReleaseDeliveryStack(
        app,
        "TestPointerDelivery",
        artifact_bucket=storage.release_artifact_bucket,
        evidence_bucket=storage.release_evidence_bucket,
        web_bucket=frontend.spa_bucket,
        distribution=frontend.distribution,
        env=env,
    )
    template = Template.from_stack(delivery).to_json()
    for role_name in (
        "stoa-release-production",
        "stoa-release-rollback",
    ):
        rendered = json.dumps(_statements(_policy_for_role(template, role_name)))
        assert "releases/sha256/*" in rendered
        assert "served-release.json" in rendered
        assert "cloudfront:CreateInvalidation" in rendered
        assert "s3:DeleteObject" not in rendered
    # stoasystem/stoa-backend#82: there is no staging site, so the staging role
    # reaches no web pointer, no release prefix and no distribution - the only
    # ones it could have reached were production's.
    staging = json.dumps(_statements(_policy_for_role(template, "stoa-release-staging")))
    for production_only in ("releases/sha256/*", "served-release.json", "cloudfront:"):
        assert production_only not in staging, production_only


def test_app_passes_owned_web_resources_to_release_delivery_without_name_lookup() -> None:
    app_source = (Path(__file__).parents[1] / "app.py").read_text(encoding="utf-8")
    assert "ReleaseDeliveryStack" in app_source
    assert "web_bucket=frontend.spa_bucket" in app_source
    assert "distribution=frontend.distribution" in app_source
    assert "from_bucket_name" not in app_source
    assert "manage_ses_identity=False" in app_source
    assert 'Identity.domain("stoa.ch")' not in (
        Path(__file__).parents[1] / "stacks" / "notification_stack.py"
    ).read_text(encoding="utf-8")
    assert "from_distribution_attributes" not in app_source


def test_buckets_acknowledged_by_version_id_are_versioned() -> None:
    """Report and image writes are acknowledged by version id.

    A write to an unversioned bucket returns no VersionId, so parsing the
    acknowledgement fails and the caller falls into a recovery path that lists
    versions the bucket does not keep. That is how weekly report generation
    started failing with AccessDenied on ListObjectVersions.
    """
    storage, _ = _templates()
    buckets = _named_resources(storage, "AWS::S3::Bucket")
    unversioned = [
        logical_id
        for logical_id, bucket in buckets.items()
        if logical_id.startswith(("StoaReportsBucket", "StoaImagesBucket"))
        and bucket["Properties"].get("VersioningConfiguration", {}).get("Status")
        != "Enabled"
    ]

    assert unversioned == []


def test_functions_that_invoke_a_model_may_also_count_its_tokens(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Token admission counts before invoking and fails closed.

    Granting InvokeModel without CountTokens does not degrade metering, it
    rejects every question, which is how chat came to answer 503 for everyone.
    """
    _app, _storage, api = _api_stack(monkeypatch, tmp_path)
    template = Template.from_stack(api).to_json()

    invoking = []
    for policy in _named_resources(template, "AWS::IAM::Policy").values():
        for statement in _statements(policy):
            # Voice transcription is one Converse call to Voxtral, which has no
            # token counting and is never streamed; its grant is pinned on its
            # own below.
            if statement.get("Sid") == "TranscribeVoiceQuestions":
                continue
            actions = statement.get("Action")
            actions = actions if isinstance(actions, list) else [actions]
            if "bedrock:InvokeModel" in actions:
                invoking.append(actions)

    assert invoking
    for actions in invoking:
        assert "bedrock:CountTokens" in actions
        # Streaming is a distinct action, and a role holding only the buffered
        # one fails closed the moment an answer is streamed.
        assert "bedrock:InvokeModelWithResponseStream" in actions


def _statements_by_handler(template: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Every policy statement on each function's role, keyed by the handler."""
    policies = _named_resources(template, "AWS::IAM::Policy").values()
    found: dict[str, list[dict[str, Any]]] = {}
    for function in _named_resources(template, "AWS::Lambda::Function").values():
        role = function["Properties"]["Role"]["Fn::GetAtt"][0]
        found[function["Properties"]["Handler"]] = [
            statement
            for policy in policies
            if {"Ref": role} in policy["Properties"].get("Roles", [])
            for statement in _statements(policy)
        ]
    return found


def _grants(statement: dict[str, Any], action: str) -> bool:
    actions = statement.get("Action")
    return action in (actions if isinstance(actions, list) else [actions])


def test_the_api_may_moderate_images_in_frankfurt_and_nowhere_else(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Upload completion asks Rekognition about every image (stoa-backend#138).

    Without this grant every image upload fails as retryable, so it deploys before
    or with the backend. Rekognition is not offered in Zurich; ADR-010 sends the
    image to Frankfurt and nowhere else.
    """
    by_handler = _statements_by_handler(_api_template(monkeypatch, tmp_path))

    moderating = {
        handler: [s for s in statements if _grants(s, "rekognition:DetectModerationLabels")]
        for handler, statements in by_handler.items()
    }
    assert {handler for handler, found in moderating.items() if found} == {"stoa.main.handler"}
    [statement] = moderating["stoa.main.handler"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "rekognition:DetectModerationLabels"
    assert statement["Resource"] == "*"
    assert statement["Condition"] == {
        "StringEquals": {"aws:RequestedRegion": "eu-central-1"}
    }


def test_a_waiting_student_is_swept_back_to_a_teacher(monkeypatch: Any, tmp_path: Path) -> None:
    """Dispatch failures and unaccepted offers used to leave a student on nobody."""
    template = _api_template(monkeypatch, tmp_path)

    functions = _named_resources(template, "AWS::Lambda::Function")
    reconciler = [
        resource
        for resource in functions.values()
        if resource["Properties"].get("Handler") == "stoa.jobs.dispatch_reconciler.handler"
    ]
    assert len(reconciler) == 1, "the dispatch sweep is not deployed"

    schedules = _named_resources(template, "AWS::Scheduler::Schedule")
    sweeps = [
        resource
        for resource in schedules.values()
        if "dispatch-reconciler" in str(resource["Properties"].get("Name", ""))
    ]
    assert len(sweeps) == 1, "the dispatch sweep has no schedule"

    properties = sweeps[0]["Properties"]
    # A teacher has ten minutes to accept; a slower sweep would leave a student
    # waiting longer than the deadline it exists to enforce.
    assert properties["ScheduleExpression"] == "rate(5 minutes)"
    assert properties["Target"]["DeadLetterConfig"]["Arn"], "a failed sweep would vanish"


# The routes this stack owns without an authorizer. Four more public routes exist
# on the deployed API outside this stack's state (email verification and passwordless
# login), so this is what CloudFormation builds, not every public route the API
# answers. Adding them here would make the deploy collide with them.
# Written out here rather than derived from the stack: a list computed from the
# same code it checks would have agreed with the bug this guards against, where
# /auth/invitations/claim was declared public in the backend, never added here,
# and so answered 401 at the gateway with the handler never running.
PUBLIC_ROUTE_KEYS = {
    "GET /health",
    "GET /teacher-applications/{application_id}/status",
    "OPTIONS /{proxy+}",
    "POST /analytics/events",
    "POST /auth/forgot-password",
    "POST /auth/invitations/claim",
    "POST /auth/login",
    "POST /auth/logout",
    "POST /auth/refresh",
    "POST /auth/register",
    "POST /auth/reset-password",
    "POST /billing/webhooks/stripe",
    # The error boundary reports whether or not anyone is signed in (card 134).
    "POST /monitoring/frontend-errors",
    # The signed token in the query is the credential (stoa-backend#363).
    "POST /notifications/email-resubscribe",
    "POST /notifications/email-unsubscribe",
    "POST /teacher-applications",
    "POST /teacher-applications/activation/claim",
    # The phone that scanned a one-time upload code is not signed in
    # (stoa-backend#146); the code in the body is the credential.
    "POST /upload-codes/complete",
    "POST /upload-codes/parts/{part_number}",
    "POST /upload-codes/redeem",
}


def _routes_by_authorization(template: dict[str, Any]) -> dict[str, set[str]]:
    grouped: dict[str, set[str]] = {}
    for resource in _named_resources(template, "AWS::ApiGatewayV2::Route").values():
        properties = resource["Properties"]
        kind = properties.get("AuthorizationType") or "NONE"
        grouped.setdefault(kind, set()).add(properties["RouteKey"])
    return grouped


def test_the_unauthenticated_route_surface_is_exactly_the_declared_one(
    monkeypatch: Any, tmp_path: Path
) -> None:
    grouped = _routes_by_authorization(_api_template(monkeypatch, tmp_path))

    assert grouped["NONE"] == PUBLIC_ROUTE_KEYS


def test_a_route_that_is_not_declared_public_falls_behind_the_authorizer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The catch-all is what makes an unlisted route fail closed rather than open."""
    grouped = _routes_by_authorization(_api_template(monkeypatch, tmp_path))

    assert grouped["JWT"] == {
        f"{method} /{{proxy+}}"
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE")
    }


def test_claiming_an_invitation_is_reachable_without_a_token_and_only_by_post(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """A GET would carry the single-use token in the query string.

    Query strings reach access logs and browser history, so the pairing the
    other public loop applies must not be extended to this path.
    """
    grouped = _routes_by_authorization(_api_template(monkeypatch, tmp_path))

    assert "POST /auth/invitations/claim" in grouped["NONE"]
    assert "GET /auth/invitations/claim" not in grouped["NONE"]


def test_the_phone_upload_routes_are_reachable_without_a_token_and_only_by_post(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The one-time code and the upload token travel in the JSON body.

    A GET would put them in the query string, which reaches access logs and
    browser history, so these three paths answer POST and nothing else.
    """
    grouped = _routes_by_authorization(_api_template(monkeypatch, tmp_path))
    phone = {
        key
        for keys in grouped.values()
        for key in keys
        if " /upload-codes/" in key
    }

    assert phone == {
        "POST /upload-codes/complete",
        "POST /upload-codes/parts/{part_number}",
        "POST /upload-codes/redeem",
    }
    assert phone <= grouped["NONE"]


def test_the_phone_upload_routes_are_throttled_and_nothing_else_is(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Nothing at the gateway stands between a script and these tokenless routes.

    The cap is per route and shared by every caller, so it bounds what a flood
    costs; per-address limits are the application's. The stage waits for the
    routes it names, since a stage deployed before its route fails.
    """
    template = _api_template(monkeypatch, tmp_path)
    [(stage_id, stage)] = _named_resources(template, "AWS::ApiGatewayV2::Stage").items()
    routes = {
        resource["Properties"]["RouteKey"]: logical_id
        for logical_id, resource in _named_resources(
            template, "AWS::ApiGatewayV2::Route"
        ).items()
    }
    phone = (
        "POST /upload-codes/complete",
        "POST /upload-codes/parts/{part_number}",
        "POST /upload-codes/redeem",
    )

    assert stage["Properties"]["RouteSettings"] == {
        key: {"ThrottlingRateLimit": 5, "ThrottlingBurstLimit": 10} for key in phone
    }
    assert "DefaultRouteSettings" not in stage["Properties"]
    assert {routes[key] for key in phone} <= set(stage.get("DependsOn", []))


def test_the_user_pool_groups_are_not_declared_here(monkeypatch: Any, tmp_path: Path) -> None:
    """Declaring them would take every signed-in user down with the deploy.

    `students`, `parents`, `teachers` and `admins` exist on the deployed pool and
    were made outside this stack. CloudFormation would try to create them, get
    `Group already exists`, and roll AuthStack back — and group membership is not
    decoration: stoa-backend refuses any request whose token does not carry
    exactly one recognised group (`security/identity.py`, _GROUP_ROLES). So the
    rollback is everyone losing the API at once.

    Bringing them under management means importing them, and doing that wrongly
    is worse: a later deploy that replaces a group empties its membership. Until
    someone does that deliberately, the right number of groups here is none.
    """
    del monkeypatch, tmp_path
    app = cdk.App()
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    template = Template.from_stack(AuthStack(app, "GroupFreeAuth", env=env)).to_json()

    assert _named_resources(template, "AWS::Cognito::UserPoolGroup") == {}


def test_gateway_records_every_request_without_recording_what_was_said(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Nothing recorded what the API was asked for or what it answered.

    The Lambda log group held START, END and REPORT and not one application
    line, and the stage had no access log at all, so a report that a page "does
    nothing" could only be chased by reproducing it in a browser. The log is
    also the reason to be careful about what goes in it: this pins the fields to
    who asked for what and what came back, and pins out the request body, the
    response body and the Authorization header.
    """
    template = _api_template(monkeypatch, tmp_path)
    stages = _named_resources(template, "AWS::ApiGatewayV2::Stage")
    assert stages, "the HTTP API has no stage"
    settings = [
        stage["Properties"].get("AccessLogSettings") for stage in stages.values()
    ]
    assert all(setting is not None for setting in settings), "a stage logs nothing"

    groups = _named_resources(template, "AWS::Logs::LogGroup")
    assert groups, "access logs have nowhere to go"

    for setting in settings:
        recorded = json.loads(setting["Format"])
        assert {"requestId", "routeKey", "status", "responseLatency"} <= set(recorded)
        # A correlation handle, not an identity: the subject, never the address.
        assert recorded["sub"] == "$context.authorizer.claims.sub"
        body = " ".join(recorded.values()).lower()
        for forbidden in ("requestbody", "responsebody", "header.authorization"):
            assert forbidden not in body.replace("$context.", "")


# --- stoa-infra#3: the gateway's CORS answer ---------------------------------

# The browser origins that load the frontend against this API: production and
# the redesign preview. stoa-backend lists the same two in
# `settings.cors_origins` (src/stoa/config.py); the application refuses any
# other origin's preflight with a 400, and the gateway must not grant what the
# application refuses nor refuse what it grants. Written out, not imported, for
# the same reason as PUBLIC_ROUTE_KEYS.
GATEWAY_CORS_ORIGINS = {"https://app.stoaedu.ch", "https://app-planet.stoaedu.ch"}

# Every request header the frontend sets on a call to this API, lowercased:
# Content-Type on every call (httpClient.ts, chatStreamApi.ts, analyticsClient.ts,
# and application/octet-stream in fileApi.ts), Authorization from the request
# interceptor and the fetch-based callers, Accept-Language from the interceptor
# and the streaming fetch, Idempotency-Key on billing commands (billingApi.ts).
# A preflight naming a header outside this list gets no Access-Control-* header
# back at all, which the browser reads as a refusal.
FRONTEND_REQUEST_HEADERS = {"authorization", "content-type", "accept-language", "idempotency-key"}

# Every method the frontend calls the API with.
FRONTEND_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _cors(template: dict[str, Any]) -> dict[str, Any]:
    apis = _named_resources(template, "AWS::ApiGatewayV2::Api")
    assert len(apis) == 1
    return next(iter(apis.values()))["Properties"]["CorsConfiguration"]


def test_the_gateway_names_the_frontend_origins_exactly(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """`*` put `Access-Control-Allow-Origin: *` on every response, any origin's.

    It also cannot be combined with credentials, so it cannot be the answer
    whichever way the frontend's requests go.
    """
    origins = _cors(_api_template(monkeypatch, tmp_path))["AllowOrigins"]

    assert not any("*" in origin for origin in origins)
    assert len(origins) == len(set(origins))
    assert set(origins) == GATEWAY_CORS_ORIGINS


def test_the_gateway_admits_every_header_the_frontend_sends(
    monkeypatch: Any, tmp_path: Path
) -> None:
    headers = _cors(_api_template(monkeypatch, tmp_path))["AllowHeaders"]

    assert "*" not in headers
    assert {header.lower() for header in headers} == FRONTEND_REQUEST_HEADERS


def test_the_gateway_admits_the_methods_the_frontend_calls_with(
    monkeypatch: Any, tmp_path: Path
) -> None:
    methods = _cors(_api_template(monkeypatch, tmp_path))["AllowMethods"]

    assert "*" not in methods
    assert set(methods) == FRONTEND_METHODS


def test_the_gateway_grants_no_credentials_and_caches_the_preflight(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The frontend authenticates with a bearer header, never a cookie.

    No call sets `credentials: 'include'` or `withCredentials`, so granting
    credentials would widen the answer for nothing. The cache matches
    Starlette's default of 600 seconds.
    """
    cors = _cors(_api_template(monkeypatch, tmp_path))

    assert cors.get("AllowCredentials", False) is False
    assert cors["MaxAge"] == 600
    assert "ExposeHeaders" not in cors


def test_the_preflight_route_stays_unauthenticated(monkeypatch: Any, tmp_path: Path) -> None:
    """A browser never sends Authorization on a preflight.

    Behind the authorizer every preflight would be a 401 and every
    authenticated call would fail before it is made.
    """
    grouped = _routes_by_authorization(_api_template(monkeypatch, tmp_path))

    assert "OPTIONS /{proxy+}" in grouped["NONE"]
    assert "OPTIONS /{proxy+}" not in grouped.get("JWT", set())


# --- #18 (E12): the conversation generation worker ---------------------------


WORKER = "stoa-conversation-generation"


def _worker(template: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return _resource_by_property(template, "AWS::Lambda::Function", "FunctionName", WORKER)


def _statements_for_function_role(
    template: dict[str, Any], function: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every policy statement attached to the role a function runs as."""
    role_id = function["Properties"]["Role"]["Fn::GetAtt"][0]
    return [
        statement
        for policy in _named_resources(template, "AWS::IAM::Policy").values()
        if {"Ref": role_id} in policy["Properties"].get("Roles", [])
        for statement in _statements(policy)
    ]


def test_only_the_api_starts_from_a_snapshot(monkeypatch: Any, tmp_path: Path) -> None:
    """stoasystem/stoa-backend#828. Every version with a snapshot is billed for."""
    template = _api_template(monkeypatch, tmp_path)
    functions = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Lambda::Function").values()
    ]
    assert {
        properties.get("FunctionName"): properties["SnapStart"]
        for properties in functions
        if "SnapStart" in properties
    } == {"stoa-api": {"ApplyOn": "PublishedVersions"}}
    # Lambda refuses a version that has both.
    for kind in ("AWS::Lambda::Version", "AWS::Lambda::Alias"):
        for resource in _named_resources(template, kind).values():
            assert "ProvisionedConcurrencyConfig" not in resource["Properties"]


def test_the_generation_worker_outlives_the_api_request(monkeypatch: Any, tmp_path: Path) -> None:
    """An answer that cannot finish inside 29 seconds needs a function that can."""
    template = _api_template(monkeypatch, tmp_path)
    _, worker = _worker(template)
    _, api = _resource_by_property(template, "AWS::Lambda::Function", "FunctionName", "stoa-api")

    properties = worker["Properties"]
    assert properties["Handler"] == "stoa.jobs.conversation_generation.handler"
    assert properties["Runtime"] == "python3.12"
    assert properties["Architectures"] == ["arm64"]
    assert properties["Code"] == api["Properties"]["Code"]
    # Not tied to the API's: stoa-api went to 1769 MB for a full vCPU during
    # cold start on the login path (#17), which the worker is not on.
    assert properties["MemorySize"] >= 1024
    assert properties["Timeout"] >= 4 * api["Properties"]["Timeout"]


def test_the_generation_worker_is_reached_only_through_its_production_alias(
    monkeypatch: Any, tmp_path: Path
) -> None:
    template = _api_template(monkeypatch, tmp_path)
    worker_id, _ = _worker(template)
    aliases = [
        resource
        for resource in _named_resources(template, "AWS::Lambda::Alias").values()
        if worker_id in json.dumps(resource["Properties"]["FunctionName"])
    ]
    assert [alias["Properties"]["Name"] for alias in aliases] == ["production"]
    alias_id, _ = _alias_by_function_and_name(template, WORKER, "production")

    sweeps = [
        resource
        for resource in _named_resources(template, "AWS::Scheduler::Schedule").values()
        if WORKER in str(resource["Properties"].get("Name", ""))
    ]
    assert len(sweeps) == 1
    sweep = sweeps[0]["Properties"]
    assert alias_id in json.dumps(sweep["Target"]["Arn"])
    assert sweep["Target"]["DeadLetterConfig"]["Arn"]
    # On since E22: the handler shipped with E20, and the lease (300 s) is no
    # shorter than the sweep's period.
    assert sweep["State"] == "ENABLED"


def test_the_api_is_told_the_worker_alias_and_may_invoke_it(
    monkeypatch: Any, tmp_path: Path
) -> None:
    template = _api_template(monkeypatch, tmp_path)
    alias_id, _ = _alias_by_function_and_name(template, WORKER, "production")
    _, api = _resource_by_property(template, "AWS::Lambda::Function", "FunctionName", "stoa-api")

    # E22: the name E21's switch reads. Nothing reads it before E21, so it
    # changes nothing but the API's version.
    named = api["Properties"]["Environment"]["Variables"]["CONVERSATION_GENERATION_FUNCTION_NAME"]
    assert named == {"Ref": alias_id}
    invoke_grants = [
        statement
        for statement in _statements_for_function_role(template, api)
        if statement.get("Action") == "lambda:InvokeFunction"
        and alias_id in json.dumps(statement.get("Resource"))
    ]
    assert invoke_grants, "the API role cannot invoke the worker alias"


def test_the_worker_can_stream_from_the_model_and_use_the_table(
    monkeypatch: Any, tmp_path: Path
) -> None:
    template = _api_template(monkeypatch, tmp_path)
    _, worker = _worker(template)
    actions: set[str] = set()
    for statement in _statements_for_function_role(template, worker):
        listed = statement.get("Action")
        actions.update(listed if isinstance(listed, list) else [listed])
    # Exactly what the worker calls: it always streams (the conversation path
    # passes `on_step`), so plain InvokeModel is not granted.
    assert {action for action in actions if action.startswith("bedrock:")} == {
        "bedrock:InvokeModelWithResponseStream",
        "bedrock:CountTokens",
    }
    assert {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"} <= actions
    assert "s3:GetObject*" in actions


VOXTRAL_ARN = "arn:aws:bedrock:eu-west-1::foundation-model/mistral.voxtral-small-24b-2507"


def test_only_the_api_may_transcribe_with_voxtral_in_ireland(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoa-infra#28: the API role may call Converse on Voxtral Small in eu-west-1.

    Converse is authorised as bedrock:InvokeModel. The grant names one model in
    one Region: no wildcard, no inference profile (Voxtral has none), and no
    other function role holds it.
    """
    template = _api_template(monkeypatch, tmp_path)
    _, api = _resource_by_property(template, "AWS::Lambda::Function", "FunctionName", "stoa-api")

    transcription = [
        statement
        for statement in _statements_for_function_role(template, api)
        if statement.get("Sid") == "TranscribeVoiceQuestions"
    ]
    assert transcription == [
        {
            "Sid": "TranscribeVoiceQuestions",
            "Effect": "Allow",
            "Action": "bedrock:InvokeModel",
            "Resource": VOXTRAL_ARN,
        }
    ]

    mentioning_voxtral = [
        function["Properties"].get("FunctionName")
        for function in _named_resources(template, "AWS::Lambda::Function").values()
        if "voxtral" in json.dumps(_statements_for_function_role(template, function))
    ]
    assert mentioning_voxtral == ["stoa-api"]


def test_only_the_api_may_stream_to_transcribe_in_zurich(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoa-backend#732: the API role may open a Transcribe streaming WebSocket.

    The action takes no resource ARN, so the grant is `*` held to eu-central-2
    by condition, and no other function role holds it.
    """
    template = _api_template(monkeypatch, tmp_path)
    _, api = _resource_by_property(template, "AWS::Lambda::Function", "FunctionName", "stoa-api")

    streaming = [
        statement
        for statement in _statements_for_function_role(template, api)
        if statement.get("Sid") == "TranscribeStreamVoiceQuestions"
    ]
    assert streaming == [
        {
            "Sid": "TranscribeStreamVoiceQuestions",
            "Effect": "Allow",
            "Action": "transcribe:StartStreamTranscriptionWebSocket",
            "Resource": "*",
            "Condition": {"StringEquals": {"aws:RequestedRegion": "eu-central-2"}},
        }
    ]

    granted = [
        function["Properties"].get("FunctionName")
        for function in _named_resources(template, "AWS::Lambda::Function").values()
        if "transcribe:" in json.dumps(_statements_for_function_role(template, function))
    ]
    assert granted == ["stoa-api"]


def test_the_deploy_role_can_update_the_worker(monkeypatch: Any, tmp_path: Path) -> None:
    template = _api_template(monkeypatch, tmp_path)
    policy = next(
        resource
        for resource in _named_resources(template, "AWS::IAM::Policy").values()
        if resource["Properties"].get("PolicyName") == "stoa-github-backend-alias-update"
    )
    function_update, alias_update, *_ = _statements(policy)
    assert "StoaConversationGenerationFunction" in json.dumps(function_update["Resource"])
    assert "StoaConversationGenerationProductionAlias" in json.dumps(alias_update["Resource"])


def test_the_deploy_role_reads_only_the_curriculum_partition(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The post-deploy seed check reads one row (stoa-backend#317, stoa-infra#19).

    IAM narrows DynamoDB only by partition key, so the grant is GetItem on the
    PRACTICE partition of the main table: course content, no student data, and
    no Query, Scan or write.
    """
    template = _api_template(monkeypatch, tmp_path)
    policy = next(
        resource
        for resource in _named_resources(template, "AWS::IAM::Policy").values()
        if resource["Properties"].get("PolicyName") == "stoa-github-backend-alias-update"
    )
    dynamodb = [
        statement
        for statement in _statements(policy)
        if any(str(action).startswith("dynamodb:") for action in _as_list(statement["Action"]))
    ]

    assert len(dynamodb) == 1
    [statement] = dynamodb
    assert _as_list(statement["Action"]) == ["dynamodb:GetItem"]
    assert statement["Condition"] == {
        "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["PRACTICE"]}
    }
    resources = json.dumps(statement["Resource"])
    assert "Arn" in resources and "/index/" not in resources


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def test_the_live_environment_snapshot_asks_about_the_worker() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "snapshot_lambda_environment",
        Path(__file__).resolve().parents[1] / "scripts" / "snapshot_lambda_environment.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert WORKER in module.FUNCTIONS


def test_every_function_answers_with_the_one_model(monkeypatch: Any, tmp_path: Path) -> None:
    """The model id is written once, so choosing another is a one-line change."""
    template = _api_template(monkeypatch, tmp_path)
    models = {
        resource["Properties"]["FunctionName"]: resource["Properties"]["Environment"]["Variables"][
            "BEDROCK_MODEL_ID"
        ]
        for resource in _named_resources(template, "AWS::Lambda::Function").values()
        if "BEDROCK_MODEL_ID" in resource["Properties"].get("Environment", {}).get("Variables", {})
    }
    assert {"stoa-api", "stoa-weekly-report", WORKER} <= set(models)
    assert len(set(models.values())) == 1

    source = (Path(__file__).resolve().parents[1] / "stacks" / "api_stack.py").read_text()
    assert source.count(next(iter(models.values()))) == 1


def test_the_model_has_a_product_and_a_development_profile_told_apart_by_a_tag(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend#612: the Bedrock bill splits by the `BedrockUse` tag.

    Only an application inference profile can carry a tag, so there is one per
    use. Both copy the EU cross-Region profile the functions already answered
    with: same model, same Regions, same price.
    """
    template = _api_template(monkeypatch, tmp_path)
    profiles = _named_resources(template, "AWS::Bedrock::ApplicationInferenceProfile")

    by_use = {}
    for profile in profiles.values():
        properties = profile["Properties"]
        tags = {tag["Key"]: tag["Value"] for tag in properties["Tags"]}
        by_use[tags["BedrockUse"]] = properties
        assert properties["ModelSource"] == {
            "CopyFrom": (
                f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/"
                "eu.anthropic.claude-sonnet-4-6"
            )
        }
        # What Bedrock accepts: a name of letters, digits and single hyphens,
        # at most 64 long; a description without punctuation but `:` and `.`.
        assert re.fullmatch(r"([0-9a-zA-Z][ _-]?)+", properties["InferenceProfileName"])
        assert len(properties["InferenceProfileName"]) <= 64
        assert re.fullmatch(r"([0-9a-zA-Z:.][ _-]?)+", properties["Description"])

    assert set(by_use) == {"product", "development"}
    # The names the backend's scripts look the development profile up by
    # (stoa.services.model_call.development_profile.profile_name).
    assert by_use["product"]["InferenceProfileName"] == (
        "stoa-product-eu-anthropic-claude-sonnet-4-6"
    )
    assert by_use["development"]["InferenceProfileName"] == (
        "stoa-development-eu-anthropic-claude-sonnet-4-6"
    )


def test_every_function_invokes_the_model_through_the_product_profile(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """A function left on the bare model id would be billed without the tag."""
    template = _api_template(monkeypatch, tmp_path)
    [product_id] = [
        logical_id
        for logical_id, profile in _named_resources(
            template, "AWS::Bedrock::ApplicationInferenceProfile"
        ).items()
        if {"Key": "BedrockUse", "Value": "product"} in profile["Properties"]["Tags"]
    ]
    functions = _named_resources(template, "AWS::Lambda::Function").values()
    with_model = {
        function["Properties"]["FunctionName"]: function["Properties"]["Environment"]["Variables"]
        for function in functions
        if "BEDROCK_MODEL_ID"
        in function["Properties"].get("Environment", {}).get("Variables", {})
    }

    assert {"stoa-api", "stoa-weekly-report", WORKER} <= set(with_model)
    for name, variables in with_model.items():
        assert variables["BEDROCK_INFERENCE_PROFILE_ARN"] == {
            "Fn::GetAtt": [product_id, "InferenceProfileArn"]
        }, name
        # Tokens are still counted on the model: CountTokens takes no profile.
        assert variables["BEDROCK_MODEL_ID"] == "eu.anthropic.claude-sonnet-4-6"

    # The role may invoke through the profile: its Bedrock grant is not pinned
    # to the model's own ARNs.
    for name in with_model:
        function = _resource_by_property(
            template, "AWS::Lambda::Function", "FunctionName", name
        )[1]
        streaming = [
            statement
            for statement in _statements_for_function_role(template, function)
            if "bedrock:InvokeModelWithResponseStream"
            in (
                statement["Action"]
                if isinstance(statement["Action"], list)
                else [statement["Action"]]
            )
        ]
        assert streaming and all(statement["Resource"] == "*" for statement in streaming), name


def _monitoring_template(monkeypatch: Any, tmp_path: Path) -> dict[str, Any]:
    """The monitoring stack wired the way app.py wires it."""
    app, _, api = _api_stack(monkeypatch, tmp_path)
    monitoring = MonitoringStack(
        app,
        "TestMonitoring",
        api_function=api.api_function,
        http_api=api.http_api,
        weekly_report_function=api.weekly_report_function,
        conversation_generation_function=api.conversation_generation_function,
        dispatch_reconciler_function=api.dispatch_reconciler_function,
        account_deletion_function=api.account_deletion_function,
        dead_letter_queues={
            "conversation-generation": api.conversation_generation_dlq,
            "weekly-report": api.weekly_report_dlq,
            "dispatch-reconciler": api.dispatch_reconciler_dlq,
            "account-deletion": api.account_deletion_dlq,
        },
        env=cdk.Environment(account=ACCOUNT, region=REGION),
    )
    return Template.from_stack(monitoring).to_json()


def _alarms(template: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        resource["Properties"]["AlarmName"]: resource["Properties"]
        for resource in _named_resources(template, "AWS::CloudWatch::Alarm").values()
    }


def test_every_alarm_reaches_a_person(monkeypatch: Any, tmp_path: Path) -> None:
    """Card 111: stoa-alerts had no subscriber and p99 had no action, so no
    alarm reached anyone. An alarm without an action is a graph, not an alert."""
    template = _monitoring_template(monkeypatch, tmp_path)
    topic_id = next(iter(_named_resources(template, "AWS::SNS::Topic")))

    [subscription] = _named_resources(template, "AWS::SNS::Subscription").values()
    assert subscription["Properties"]["Protocol"] == "email"
    assert subscription["Properties"]["TopicArn"] == {"Ref": topic_id}
    [(parameter_id, parameter)] = [
        (logical_id, parameter)
        for logical_id, parameter in template["Parameters"].items()
        if parameter.get("Default") == "/stoa/alerts/email"
    ]
    assert parameter["Type"] == "AWS::SSM::Parameter::Value<String>"
    assert subscription["Properties"]["Endpoint"] == {"Ref": parameter_id}

    alarms = _alarms(template)
    assert {name for name, alarm in alarms.items() if not alarm.get("AlarmActions")} == set()
    for name, alarm in alarms.items():
        assert alarm["AlarmActions"] == [{"Ref": topic_id}], name
    assert {
        "stoa-api-error-rate",
        "stoa-api-p99-latency",
        "stoa-weekly-report-errors",
        "stoa-conversation-generation-errors",
        "stoa-dispatch-reconciler-errors",
        "stoa-account-deletion-errors",
        "stoa-conversation-needs-reconciliation-settled",
        "stoa-conversation-generation-dlq-messages",
        "stoa-weekly-report-dlq-messages",
        "stoa-dispatch-reconciler-dlq-messages",
        "stoa-account-deletion-dlq-messages",
        "stoa-voice-transcription-refused",
    } <= set(alarms)
    for name, alarm in alarms.items():
        if name.endswith("-dlq-messages"):
            assert alarm["MetricName"] == "ApproximateNumberOfMessagesVisible", name
            assert alarm["Threshold"] == 1, name
            assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold", name
        elif name.endswith("-errors"):
            assert alarm["MetricName"] == "Errors", name
            assert alarm["Threshold"] == 1, name


def test_app_py_wires_each_alarm_to_the_production_resource(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The fixture above repeats app.py's wiring; this reads app.py itself, so
    a function or DLQ dropped from app.py's MonitoringStack call goes red."""
    dist_dir = tmp_path / "lambda-dist"
    dist_dir.mkdir()
    monkeypatch.setattr(
        "stacks.api_stack.verify_lambda_dist",
        lambda: LambdaDistAsset(path=dist_dir, asset_hash="0" * 64),
    )
    monkeypatch.delenv("STOA_LIVE_LAMBDA_ENV_FILE", raising=False)
    monkeypatch.delenv("STOA_REQUIRE_LIVE_LAMBDA_ENV", raising=False)
    app_globals = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "app.py"), run_name="__main__"
    )
    out_dir = Path(app_globals["app"].synth().directory)

    templates = {
        path.name.removesuffix(".template.json"): json.loads(path.read_text())
        for path in out_dir.glob("*.template.json")
    }
    exports = {
        output["Export"]["Name"]: (stack, output["Value"])
        for stack, template in templates.items()
        for output in template.get("Outputs", {}).values()
        if "Export" in output
    }

    def resolve(value: Any, local: str) -> tuple[str, str]:
        """(resource type, physical name) behind a Ref, GetAtt or import."""
        stack = local
        if "Fn::ImportValue" in value:
            stack, value = exports[value["Fn::ImportValue"]]
        logical_id = value["Ref"] if "Ref" in value else value["Fn::GetAtt"][0]
        resource = templates[stack]["Resources"][logical_id]
        properties = resource["Properties"]
        return resource["Type"], properties.get("FunctionName") or properties["QueueName"]

    monitoring = templates["StoaMonitoringStack"]
    targets = {
        alarm["Properties"]["AlarmName"]: resolve(
            alarm["Properties"]["Dimensions"][0]["Value"], "StoaMonitoringStack"
        )
        for alarm in _named_resources(monitoring, "AWS::CloudWatch::Alarm").values()
        if alarm["Properties"].get("Dimensions")
        and not alarm["Properties"]["AlarmName"].startswith("stoa-feature-")
    }
    lambda_, queue = "AWS::Lambda::Function", "AWS::SQS::Queue"
    assert targets == {
        "stoa-api-error-rate": (lambda_, "stoa-api"),
        "stoa-api-p99-latency": (lambda_, "stoa-api"),
        "stoa-weekly-report-errors": (lambda_, "stoa-weekly-report"),
        "stoa-conversation-generation-errors": (lambda_, WORKER),
        "stoa-dispatch-reconciler-errors": (lambda_, "stoa-dispatch-reconciler"),
        "stoa-account-deletion-errors": (lambda_, "stoa-account-deletion"),
        "stoa-conversation-generation-dlq-messages": (
            queue,
            "stoa-conversation-generation-dlq",
        ),
        "stoa-weekly-report-dlq-messages": (queue, "stoa-weekly-report-dlq"),
        "stoa-dispatch-reconciler-dlq-messages": (queue, "stoa-dispatch-reconciler-dlq"),
        "stoa-account-deletion-dlq-messages": (queue, "stoa-account-deletion-dlq"),
    }
    topic_id = next(iter(_named_resources(monitoring, "AWS::SNS::Topic")))
    for alarm in _named_resources(monitoring, "AWS::CloudWatch::Alarm").values():
        assert alarm["Properties"]["AlarmActions"] == [{"Ref": topic_id}]
    assert len(_named_resources(monitoring, "AWS::SNS::Subscription")) == 1


def test_a_failing_worker_and_a_lost_sweep_page_someone(
    monkeypatch: Any, tmp_path: Path
) -> None:
    template = _monitoring_template(monkeypatch, tmp_path)
    alarms = _alarms(template)
    topic_id = next(iter(_named_resources(template, "AWS::SNS::Topic")))

    worker_errors = alarms["stoa-conversation-generation-errors"]
    assert worker_errors["MetricName"] == "Errors"
    assert worker_errors["Threshold"] == 1
    dlq = alarms["stoa-conversation-generation-dlq-messages"]
    assert dlq["MetricName"] == "ApproximateNumberOfMessagesVisible"
    assert dlq["Threshold"] == 1
    assert dlq["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    settled = alarms["stoa-conversation-needs-reconciliation-settled"]
    assert settled["MetricName"] == "NeedsReconciliationSettled"
    assert settled["Namespace"] == "Stoa/Conversations"
    assert settled["Threshold"] == 1
    assert settled["Statistic"] == "Sum"
    for alarm in (worker_errors, dlq, settled):
        assert alarm["AlarmActions"] == [{"Ref": topic_id}]
    [metric_filter] = [
        resource
        for resource in _named_resources(template, "AWS::Logs::MetricFilter").values()
        if "conversation_ai_needs_reconciliation_settled"
        in resource["Properties"]["FilterPattern"]
    ]
    assert metric_filter["Properties"]["FilterPattern"] == (
        '"event_category=conversation_ai_needs_reconciliation_settled"'
    )
    [transformation] = metric_filter["Properties"]["MetricTransformations"]
    assert transformation["MetricName"] == "NeedsReconciliationSettled"
    assert transformation["MetricNamespace"] == "Stoa/Conversations"


def test_a_student_nobody_can_be_offered_to_pages_someone(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend#88: a long wait with no teacher reaches stoa-alerts."""
    template = _monitoring_template(monkeypatch, tmp_path)
    topic_id = next(iter(_named_resources(template, "AWS::SNS::Topic")))
    waiting = _alarms(template)["stoa-teacher-help-waiting-no-teacher"]
    assert waiting["MetricName"] == "WaitingWithNoTeacher"
    assert waiting["Namespace"] == "Stoa/TeacherHelp"
    assert waiting["Statistic"] == "Sum"
    assert waiting["Period"] == 300
    assert waiting["Threshold"] == 1
    assert waiting["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    # Any line in the last two periods keeps it raised: the sweep is not
    # aligned to the periods, and one can fall between two runs.
    assert waiting["EvaluationPeriods"] == 2
    assert waiting["DatapointsToAlarm"] == 1
    assert waiting["TreatMissingData"] == "notBreaching"
    assert waiting["AlarmActions"] == [{"Ref": topic_id}]
    [metric_filter] = [
        resource
        for resource in _named_resources(template, "AWS::Logs::MetricFilter").values()
        if "teacher_help_waiting_no_candidate" in resource["Properties"]["FilterPattern"]
    ]
    # The reconciler's own log group: its name comes across from the API stack.
    joined = metric_filter["Properties"]["LogGroupName"]["Fn::Join"]
    assert joined[0] == "" and joined[1][0] == "/aws/lambda/"
    assert "StoaDispatchReconcilerFunction" in joined[1][1]["Fn::ImportValue"]
    [transformation] = metric_filter["Properties"]["MetricTransformations"]
    assert transformation["MetricName"] == "WaitingWithNoTeacher"
    assert transformation["MetricNamespace"] == "Stoa/TeacherHelp"
    assert transformation["MetricValue"] == "1"


def test_the_waiting_filter_matches_the_event_the_backend_logs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """One string, two repositories: the filter is held to the backend's own name.

    The backend ships first (#33's release rule), so it is this side, deployed
    second, that checks the pair: a renamed event would otherwise leave the
    alarm silently watching for a line nobody writes.
    """
    import re

    from stacks.lambda_dist_guard import DEFAULT_BACKEND_ROOT

    source = (
        DEFAULT_BACKEND_ROOT / "src" / "stoa" / "services" / "teacher_dispatch_service.py"
    ).read_text(encoding="utf-8")
    [event] = re.findall(r'^TEACHER_HELP_WAITING_EVENT = "([a-z_]+)"$', source, re.MULTILINE)
    telemetry = (
        DEFAULT_BACKEND_ROOT / "src" / "stoa" / "security" / "private_telemetry.py"
    ).read_text(encoding="utf-8")
    assert f'"{event}"' in telemetry  # a closed category the backend can emit
    template = _monitoring_template(monkeypatch, tmp_path)
    patterns = {
        resource["Properties"]["FilterPattern"]
        for resource in _named_resources(template, "AWS::Logs::MetricFilter").values()
    }
    assert f'"event_category={event}"' in patterns


def test_a_refused_voice_recording_pages_someone(monkeypatch: Any, tmp_path: Path) -> None:
    """stoasystem/stoa-backend#478, stoa-infra#28: the model refusing audio pages.

    If Bedrock refuses the recordings, every voice question fails and the
    student sees only "temporarily unavailable". Normally zero; one is enough.
    """
    template = _monitoring_template(monkeypatch, tmp_path)
    topic_id = next(iter(_named_resources(template, "AWS::SNS::Topic")))
    refused = _alarms(template)["stoa-voice-transcription-refused"]
    assert refused["Namespace"] == "Stoa/VoiceQuestions"
    assert refused["MetricName"] == "TranscriptionRefused"
    assert refused["Statistic"] == "Sum"
    assert refused["Period"] == 300
    assert refused["Threshold"] == 1
    assert refused["EvaluationPeriods"] == 1
    assert refused["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    # No voice question asked is no refusal, not a reason to page.
    assert refused["TreatMissingData"] == "notBreaching"
    assert refused["AlarmActions"] == [{"Ref": topic_id}]

    [metric_filter] = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Logs::MetricFilter").values()
        if resource["Properties"]["MetricTransformations"][0]["MetricName"]
        == "TranscriptionRefused"
    ]
    # The exact phrase: "voice transcription failed" (every other failure) does
    # not contain it, so a timeout or throttle does not page as a refusal.
    assert metric_filter["FilterPattern"] == '"voice transcription refused"'
    # stoa-api's own log group: the transcription endpoint runs there.
    joined = metric_filter["LogGroupName"]["Fn::Join"]
    assert joined[0] == "" and joined[1][0] == "/aws/lambda/"
    assert "StoaApiFunction" in json.dumps(joined[1][1])
    [transformation] = metric_filter["MetricTransformations"]
    assert transformation["MetricNamespace"] == "Stoa/VoiceQuestions"
    assert transformation["MetricValue"] == "1"


def test_the_refusal_filter_matches_the_line_the_backend_writes() -> None:
    """One string, two repositories: the filter is held to the backend's message.

    stoa-api logs in Lambda's Text format, which writes the message and drops
    `extra`, so the backend's `event: voice_transcription_refused` never reaches
    CloudWatch. The filter matches the message; a reworded message would leave
    the alarm watching for a line nobody writes.
    """
    from stacks.lambda_dist_guard import DEFAULT_BACKEND_ROOT
    from stacks.monitoring_stack import VOICE_TRANSCRIPTION_REFUSED_MESSAGE

    source = (
        DEFAULT_BACKEND_ROOT / "src" / "stoa" / "services" / "transcription.py"
    ).read_text(encoding="utf-8")
    import re

    # logger.warning("voice transcription %s", "refused" if refused else "failed", ...)
    [(template, word)] = re.findall(
        r'logger\.warning\(\s*"(voice transcription %s)",\s*"(refused)" if refused else "failed",',
        source,
    )
    assert VOICE_TRANSCRIPTION_REFUSED_MESSAGE == template % word
    assert VOICE_TRANSCRIPTION_REFUSED_MESSAGE not in "voice transcription failed"
    assert source.count('"voice transcription failed"') == 1  # the BotoCoreError path


def test_the_owner_registry_is_swept_daily_on_the_deletion_function(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend#397: the registry path waits on this run's result.

    The API accepts a deletion for the registry path only when the sweep's last
    result is complete, clean and under 36 hours old. With no schedule there is
    no result, and every deletion keeps scanning the whole table.
    """
    template = _api_template(monkeypatch, tmp_path)
    alias_id, _ = _alias_by_function_and_name(template, "stoa-account-deletion", "production")

    schedules = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Scheduler::Schedule").values()
        if resource["Properties"].get("Name") == "stoa-owner-registry-sweep"
    ]
    assert len(schedules) == 1, "the sweep would never run"
    schedule = schedules[0]
    # Daily keeps the result inside the backend's 36-hour limit with one missed run to spare.
    assert schedule["ScheduleExpression"] == "rate(1 day)"
    assert alias_id in json.dumps(schedule["Target"]["Arn"])
    assert json.loads(schedule["Target"]["Input"]) == {
        "source": "stoa.scheduler",
        "job": "owner_registry_sweep",
    }
    assert schedule["Target"]["DeadLetterConfig"]["Arn"], "a failed run would vanish"


def test_deletions_are_accepted_for_the_registry_path_only_beside_the_sweep(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend#397: the switch and the sweep ship together.

    The API reads the switch when it accepts a deletion, so that is the function
    that carries it. The backend falls back to the scan when the sweep's result
    is missing or stale, so the switch without the schedule would do nothing -
    and nobody would see why.
    """
    template = _api_template(monkeypatch, tmp_path)
    _, api_function = _resource_by_property(
        template, "AWS::Lambda::Function", "FunctionName", "stoa-api"
    )
    variables = api_function["Properties"]["Environment"]["Variables"]
    assert variables["ACCOUNT_DELETION_REGISTRY_PATH"] == "true"
    assert any(
        resource["Properties"].get("Name") == "stoa-owner-registry-sweep"
        for resource in _named_resources(template, "AWS::Scheduler::Schedule").values()
    ), "with no sweep result every deletion keeps scanning the table"


def test_an_owner_registry_sweep_finding_pages(monkeypatch: Any, tmp_path: Path) -> None:
    """The sweep is report-only: unwatched, its log line is read by nobody."""
    template = _monitoring_template(monkeypatch, tmp_path)
    [topic_id] = _named_resources(template, "AWS::SNS::Topic")
    [alarm] = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::CloudWatch::Alarm").values()
        if resource["Properties"].get("AlarmName") == "stoa-owner-registry-sweep-findings"
    ]
    assert alarm["Namespace"] == "Stoa/AccountDeletion"
    assert alarm["MetricName"] == "OwnerRegistrySweepFindings"
    assert alarm["Statistic"] == "Sum"
    assert alarm["Period"] == 86_400
    assert alarm["Threshold"] == 1
    assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    # The daily run is not aligned to the daily periods: any line in the last
    # two keeps the alarm raised while the finding stands.
    assert alarm["EvaluationPeriods"] == 2
    assert alarm["DatapointsToAlarm"] == 1
    assert alarm["TreatMissingData"] == "notBreaching"
    assert alarm["AlarmActions"] == [{"Ref": topic_id}]
    [metric_filter] = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Logs::MetricFilter").values()
        if "owner_registry_sweep_findings" in resource["Properties"]["FilterPattern"]
    ]
    joined = metric_filter["LogGroupName"]["Fn::Join"]
    assert joined[0] == "" and joined[1][0] == "/aws/lambda/"
    assert "StoaAccountDeletionFunction" in joined[1][1]["Fn::ImportValue"]
    [transformation] = metric_filter["MetricTransformations"]
    assert transformation["MetricName"] == "OwnerRegistrySweepFindings"
    assert transformation["MetricNamespace"] == "Stoa/AccountDeletion"
    assert transformation["MetricValue"] == "1"
    # A clean day has to publish a real 0, or the alarm keeps counting the last
    # finding it can reach and does not clear.
    assert transformation["DefaultValue"] == 0


def test_the_sweep_filter_matches_the_lines_the_backend_logs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """A renamed log line would leave the alarm watching for one nobody writes."""
    import re

    from stacks.lambda_dist_guard import DEFAULT_BACKEND_ROOT
    from stacks.monitoring_stack import OWNER_REGISTRY_SWEEP_EVENTS

    source = (
        DEFAULT_BACKEND_ROOT / "src" / "stoa" / "jobs" / "owner_registry_sweep.py"
    ).read_text(encoding="utf-8")
    logged = set(re.findall(r'logger\.warning\(\s*"(owner_registry_sweep_[a-z_]+)', source))
    assert logged == set(OWNER_REGISTRY_SWEEP_EVENTS)
    template = _monitoring_template(monkeypatch, tmp_path)
    [pattern] = [
        resource["Properties"]["FilterPattern"]
        for resource in _named_resources(template, "AWS::Logs::MetricFilter").values()
        if "owner_registry_sweep" in resource["Properties"]["FilterPattern"]
    ]
    assert pattern == " ".join(f'?"{event}"' for event in OWNER_REGISTRY_SWEEP_EVENTS)


def _ses_statements_for(template: dict[str, Any], function_name_suffix: str) -> list[dict[str, Any]]:
    functions = [
        resource
        for resource in _named_resources(template, "AWS::Lambda::Function").values()
        if str(resource["Properties"].get("FunctionName", "")).endswith(function_name_suffix)
    ]
    assert len(functions) == 1
    role_logical_id = functions[0]["Properties"]["Role"]["Fn::GetAtt"][0]
    statements = []
    for policy in _named_resources(template, "AWS::IAM::Policy").values():
        if {"Ref": role_logical_id} not in policy["Properties"]["Roles"]:
            continue
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            actions = actions if isinstance(actions, list) else [actions]
            if any(action.startswith("ses:") for action in actions):
                statements.append(statement)
    return statements


def test_dispatch_reconciler_can_send_reminder_email_only_as_stoaedu(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # Re-dispatch sends the teacher's reminder email from the reconciler
    # (stoa-backend#141); without this the send fails with AccessDenied.
    template = _api_template(monkeypatch, tmp_path)
    statements = _ses_statements_for(template, "-dispatch-reconciler")

    assert statements == [
        {
            "Action": ["ses:SendEmail", "ses:SendRawEmail"],
            "Effect": "Allow",
            "Resource": f"arn:aws:ses:{REGION}:{ACCOUNT}:identity/stoaedu.ch",
        }
    ]


def test_refused_images_are_deleted_by_a_daily_job_on_the_deletion_function(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend#139: 90 days after a moderation case is handled."""
    template = _api_template(monkeypatch, tmp_path)
    alias_id, _ = _alias_by_function_and_name(template, "stoa-account-deletion", "production")

    schedules = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Scheduler::Schedule").values()
        if resource["Properties"].get("Name") == "stoa-moderation-image-retention"
    ]
    assert len(schedules) == 1, "refused images would be kept for ever"
    schedule = schedules[0]
    assert schedule["ScheduleExpression"] == "rate(1 day)"
    assert alias_id in json.dumps(schedule["Target"]["Arn"])
    assert json.loads(schedule["Target"]["Input"])["job"] == "moderation_image_retention"
    assert schedule["Target"]["DeadLetterConfig"]["Arn"], "a failed run would vanish"

    _, function = _resource_by_property(
        template, "AWS::Lambda::Function", "FunctionName", "stoa-account-deletion"
    )
    images_bucket = function["Properties"]["Environment"]["Variables"]["S3_IMAGES_BUCKET"]
    assert "StoaImagesBucket" in json.dumps(images_bucket)


def test_the_upload_sweep_runs_every_quarter_hour_on_the_deletion_function(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend#250: nothing ever scheduled the upload sweep."""
    template = _api_template(monkeypatch, tmp_path)
    alias_id, _ = _alias_by_function_and_name(template, "stoa-account-deletion", "production")

    schedules = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Scheduler::Schedule").values()
        if resource["Properties"].get("Name") == "stoa-upload-cleanup"
    ]
    assert len(schedules) == 1, "the upload sweep would never run"
    schedule = schedules[0]
    assert schedule["ScheduleExpression"] == "rate(15 minutes)"
    assert alias_id in json.dumps(schedule["Target"]["Arn"])
    assert json.loads(schedule["Target"]["Input"]) == {
        "source": "stoa.scheduler",
        "job": "upload_cleanup",
    }
    assert schedule["Target"]["DeadLetterConfig"]["Arn"], "a failed run would vanish"


def test_the_audit_allow_stream_is_archived_daily_on_the_deletion_function(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """stoasystem/stoa-backend card 129: the stream that broke account deletion.

    Nothing deleted an "allowed" audit row, so by 2026-11-03 the stream held
    9,320 of the table's 15,646 items and the attachment retention scan gave up
    past 10,000 (stoasystem/stoa-backend#127). The job archives a batch to the
    Object Lock bucket and matches the read-back before the rows leave, so the
    function needs that bucket in its environment, not only the API does.
    """
    template = _api_template(monkeypatch, tmp_path)
    alias_id, _ = _alias_by_function_and_name(template, "stoa-account-deletion", "production")

    schedules = [
        resource["Properties"]
        for resource in _named_resources(template, "AWS::Scheduler::Schedule").values()
        if resource["Properties"].get("Name") == "stoa-security-audit-retention"
    ]
    assert len(schedules) == 1, "the allow stream would grow back without bound"
    schedule = schedules[0]
    assert schedule["ScheduleExpression"] == "rate(1 day)"
    assert alias_id in json.dumps(schedule["Target"]["Arn"])
    assert json.loads(schedule["Target"]["Input"])["job"] == "security_audit_retention"
    assert schedule["Target"]["DeadLetterConfig"]["Arn"], "a failed run would vanish"

    _, function = _resource_by_property(
        template, "AWS::Lambda::Function", "FunctionName", "stoa-account-deletion"
    )
    variables = function["Properties"]["Environment"]["Variables"]
    assert "StoaImmutableEvidence" in json.dumps(
        variables["IMMUTABLE_AUDIT_STORAGE_RESOURCE"]
    ), "with no bucket the job reads nothing and deletes nothing"
    assert variables["IMMUTABLE_AUDIT_STORAGE_PREFIX"] == "audit-retention/"

    # The read-back names the version the write returned, so GetObject alone is
    # not enough; and nothing here may delete from the WORM bucket.
    statements = [
        statement
        for policy in _named_resources(template, "AWS::IAM::Policy").values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        if "audit-retention/*" in json.dumps(statement.get("Resource", ""))
    ]
    assert statements, "the archive would have nowhere to go"
    granted = {action for statement in statements for action in statement["Action"]}
    assert {"s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"} <= granted
    assert not any(action.startswith("s3:Delete") for action in granted)


def test_the_images_bucket_cleans_what_uploads_leave_and_keeps_old_attachments() -> None:
    """stoasystem/stoa-backend#250.

    Staging objects and their versions go; unfinished multipart uploads are
    aborted. Attachments under `objects/` are read by version id, so no rule
    expires noncurrent versions there: one past the year is still shown.
    """
    storage, _ = _templates()
    [images] = [
        bucket["Properties"]
        for bucket in _named_resources(storage, "AWS::S3::Bucket").values()
        if str(bucket["Properties"].get("BucketName", "")).startswith("stoa-images-")
    ]
    rules = {rule["Id"]: rule for rule in images["LifecycleConfiguration"]["Rules"]}

    assert rules["ExpireAfterOneYear"]["ExpirationInDays"] == 365
    staging = rules["ExpireLeftoverStagingUploads"]
    assert staging["Prefix"] == "staging/"
    assert staging["ExpirationInDays"] == 2
    assert staging["NoncurrentVersionExpiration"]["NoncurrentDays"] == 7
    assert (
        rules["AbortIncompleteMultipartUploads"]["AbortIncompleteMultipartUpload"][
            "DaysAfterInitiation"
        ]
        == 1
    )
    assert rules["RemoveExpiredDeleteMarkers"]["ExpiredObjectDeleteMarker"] is True
    assert all(rule["Status"] == "Enabled" for rule in rules.values())
    noncurrent = [rule for rule in rules.values() if "NoncurrentVersionExpiration" in rule]
    assert [rule.get("Prefix") for rule in noncurrent] == ["staging/"]


def test_each_feature_pages_on_error_rate_and_latency(monkeypatch: Any, tmp_path: Path) -> None:
    """Card 134: the console's health page reads these back by name prefix."""
    from stacks.monitoring_stack import FEATURE_P95_LIMIT_MS

    template = _monitoring_template(monkeypatch, tmp_path)
    alarms = _alarms(template)
    for feature, limit in FEATURE_P95_LIMIT_MS.items():
        latency = alarms[f"stoa-feature-{feature}-latency"]
        assert latency["Namespace"] == "Stoa/Features"
        assert latency["Dimensions"] == [{"Name": "Feature", "Value": feature}]
        assert latency["ExtendedStatistic"] == "p95"
        assert latency["Threshold"] == limit
        rate = alarms[f"stoa-feature-{feature}-error-rate"]
        assert rate["Threshold"] == 2
        assert rate["TreatMissingData"] == "notBreaching"
        assert any("requests >= 20" in str(m.get("Expression", "")) for m in rate["Metrics"])


def test_budgets_may_mail_stoa_alerts_and_no_budget_resource_is_declared(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """eu-central-2's CloudFormation rejects AWS::Budgets::Budget; the budget lives outside."""
    template = _monitoring_template(monkeypatch, tmp_path)
    assert not _named_resources(template, "AWS::Budgets::Budget")
    [policy] = _named_resources(template, "AWS::SNS::TopicPolicy").values()
    assert "budgets.amazonaws.com" in json.dumps(policy)


def test_pseudonym_key_is_a_dynamic_reference_not_a_value(monkeypatch: Any, tmp_path: Path) -> None:
    """Card 134: the API template must not carry the analytics pseudonym key itself."""
    dist_dir = tmp_path / "lambda-dist"
    dist_dir.mkdir()
    monkeypatch.setattr(
        "stacks.api_stack.verify_lambda_dist",
        lambda: LambdaDistAsset(path=dist_dir, asset_hash="0" * 64),
    )
    monkeypatch.delenv("STOA_LIVE_LAMBDA_ENV_FILE", raising=False)
    monkeypatch.delenv("STOA_REQUIRE_LIVE_LAMBDA_ENV", raising=False)
    app_globals = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "app.py"), run_name="__main__"
    )
    out_dir = Path(app_globals["app"].synth().directory)
    api = json.loads((out_dir / "StoaApiStack.template.json").read_text())
    functions = {
        resource["Properties"].get("FunctionName"): resource["Properties"]
        for resource in api["Resources"].values()
        if resource["Type"] == "AWS::Lambda::Function"
    }
    for name in ("stoa-api", WORKER):
        value = functions[name]["Environment"]["Variables"]["ANALYTICS_PSEUDONYM_KEY"]
        assert "resolve:secretsmanager" in json.dumps(value), name


def test_card_134_jobs_run_on_the_ops_function_without_retries(monkeypatch: Any, tmp_path: Path) -> None:
    dist_dir = tmp_path / "lambda-dist"
    dist_dir.mkdir()
    monkeypatch.setattr(
        "stacks.api_stack.verify_lambda_dist",
        lambda: LambdaDistAsset(path=dist_dir, asset_hash="0" * 64),
    )
    monkeypatch.delenv("STOA_LIVE_LAMBDA_ENV_FILE", raising=False)
    monkeypatch.delenv("STOA_REQUIRE_LIVE_LAMBDA_ENV", raising=False)
    app_globals = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "app.py"), run_name="__main__"
    )
    out_dir = Path(app_globals["app"].synth().directory)
    api = json.loads((out_dir / "StoaApiStack.template.json").read_text())
    schedules = {
        resource["Properties"]["Name"]: resource["Properties"]
        for resource in api["Resources"].values()
        if resource["Type"] == "AWS::Scheduler::Schedule"
    }
    for name, job in (("stoa-analytics-rollup", "analytics_rollup"), ("stoa-synthetic-probe", "synthetic_probe")):
        target = schedules[name]["Target"]
        assert json.loads(target["Input"])["job"] == job
        assert target["RetryPolicy"]["MaximumRetryAttempts"] == 0
        assert "DeadLetterConfig" not in target
    assert schedules["stoa-analytics-rollup"]["State"] == "ENABLED"
    assert schedules["stoa-synthetic-probe"]["State"] == "DISABLED"
    functions = {
        resource["Properties"].get("FunctionName"): resource["Properties"]
        for resource in api["Resources"].values()
        if resource["Type"] == "AWS::Lambda::Function"
    }
    variables = functions["stoa-account-deletion"]["Environment"]["Variables"]
    assert variables["STOA_PROBE_EMAIL"] == "probe@test.stoaedu.ch"
    assert "resolve:secretsmanager" in json.dumps(variables["STOA_PROBE_PASSWORD"])
