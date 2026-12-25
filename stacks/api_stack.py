"""API Gateway HTTP API + Lambda (FastAPI/Mangum) + WAF."""
import json
import re

from aws_cdk import (
    AssetHashType,
    CfnOutput,
    CfnTag,
    RemovalPolicy,
    Stack,
    Duration,
    aws_bedrock as bedrock,
    aws_lambda as lambda_,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as integrations,
    aws_apigatewayv2_authorizers as authorizers,
    aws_cognito as cognito,
    aws_dynamodb as dynamodb,
    aws_s3 as s3,
    aws_sqs as sqs,
    aws_iam as iam,
    aws_logs as logs,
    aws_scheduler as scheduler,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct

from stacks.lambda_dist_guard import verify_lambda_dist
from stacks.lambda_environment import (
    checkout_origins_for,
    load_live_lambda_environment,
    merge_lambda_environment,
)


# The one model every function answers with. Written once, so the choice of
# model or inference profile (open decision Q4) is a one-line change.
BEDROCK_MODEL_ID = "eu.anthropic.claude-sonnet-4-6"

# Bedrock bills by the inference profile a call was invoked through, and only
# an application inference profile can carry a tag. So the model has two of
# them, both copies of the EU cross-Region profile above and tagged with what
# the call is for: the functions invoke through the product one, the scripts
# developers run (probes, the reply evaluation, lesson drafts) through the
# development one, which they find by its name. In Cost Explorer the tag
# splits the Bedrock bill in two once it is activated as a cost allocation tag
# (stoasystem/stoa-backend#612).
BEDROCK_USE_TAG = "BedrockUse"
BEDROCK_USES = ("product", "development")


def bedrock_profile_name(use: str, model_id: str) -> str:
    """The name of the application inference profile of `use` for `model_id`.

    stoa-backend finds the development profile by this name
    (`stoa.services.model_call.development_profile.profile_name`); the two
    rules must stay the same.
    """
    return f"stoa-{use}-" + re.sub(r"[^0-9A-Za-z]+", "-", model_id).strip("-")

# Where uploaded images are moderated: Frankfurt, because Rekognition is not
# offered in Zurich (ADR-010). Must match stoa-backend's image_moderation_region.
IMAGE_MODERATION_REGION = "eu-central-1"

# Voice questions are transcribed by Voxtral Small in Ireland, called in-Region
# with the plain model id: Zurich has no model that accepts audio, and Voxtral
# has no geo or global inference profile, so there is no profile ARN to grant
# (stoa-backend#469, stoa-infra#28). Must match the backend's transcription
# model and region.
TRANSCRIPTION_MODEL_ID = "mistral.voxtral-small-24b-2507"
TRANSCRIPTION_REGION = "eu-west-1"

# Voice questions are moving to Amazon Transcribe streaming in Zurich
# (stoa-backend#732), so the recording stays in Switzerland. Must match the
# backend's transcribe_streaming_region.
TRANSCRIBE_STREAMING_REGION = "eu-central-2"

# The browser origins that load the frontend against this API: production and
# the redesign preview. Exact origins, never `*`, which answered every origin
# and cannot be combined with credentials. stoa-backend's
# `settings.cors_origins` also lists http://localhost:5173; it is left out here
# because local development talks to a local backend, not to this gateway.
GATEWAY_CORS_ORIGINS = ("https://app.stoaedu.ch", "https://app-planet.stoaedu.ch")

# Every request header the frontend sets on a call to this API. A preflight
# that names one header outside this list gets no Access-Control-* header back
# at all, and the browser refuses the call: Idempotency-Key on billing commands
# and Accept-Language on every call were both missing.
GATEWAY_CORS_HEADERS = ("Authorization", "Content-Type", "Accept-Language", "Idempotency-Key")

# The phone upload-code routes take no token (stoa-backend#146), so nothing at the
# gateway stands between a script and the Lambda behind them. These caps are per
# route and shared by every caller, not per address: they bound what a flood costs.
# Per-address limits are the application's (refusals counted per source). A phone
# makes one redeem, one part per 5 MiB and one complete, so single digits per
# second is room for many classrooms at once.
UPLOAD_CODE_ROUTE_THROTTLE = {"ThrottlingRateLimit": 5, "ThrottlingBurstLimit": 10}

# How long CloudWatch keeps what these functions and the gateway log (#20).
# Lambda logs can carry student-related detail (error context, request context),
# and until this was set they were kept forever, outliving even a deleted
# account. 90 days matches the API access log, which had it from the start.
#
# The functions take it as `log_retention`, not as a `log_group` declared here.
# Their groups were created by Lambda on first invocation and already hold logs.
# A declared AWS::Logs::LogGroup with the same name fails to create (the name is
# taken) unless it is first imported with `cdk import`, which the merge-to-main
# deploy does not do. `log_retention` leaves the groups where they are and only
# calls PutRetentionPolicy on them; removing it later keeps the groups (CDK's
# default RemovalPolicy for it is RETAIN), so no log is ever deleted by this.
LOG_RETENTION = logs.RetentionDays.THREE_MONTHS


# Card 134: ENABLED once the probe account signs in with the secret's password.
PROBE_SCHEDULE_STATE = "DISABLED"


class ApiStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        user_pool: cognito.UserPool,
        student_client: cognito.UserPoolClient,
        parent_client: cognito.UserPoolClient,
        teacher_client: cognito.UserPoolClient,
        admin_client: cognito.UserPoolClient,
        table: dynamodb.Table,
        images_bucket: s3.Bucket,
        reports_bucket: s3.Bucket,
        immutable_evidence_bucket: s3.Bucket,
        analytics_table: dynamodb.ITable | None = None,
        env_name: str = "production",
        resource_prefix: str = "stoa",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        lambda_dist = verify_lambda_dist()
        lambda_code = lambda_.Code.from_asset(
            str(lambda_dist.path),
            asset_hash=lambda_dist.asset_hash,
            asset_hash_type=AssetHashType.CUSTOM,
        )

        # One application inference profile per use (stoasystem/stoa-backend#612).
        # Each copies the system-defined EU profile, so it routes to the same
        # Regions at the same price; it only gives the calls made through it a
        # tag on the bill and a `ModelId` of their own in CloudWatch.
        self.bedrock_profiles = {
            use: bedrock.CfnApplicationInferenceProfile(
                self,
                f"Bedrock{use.capitalize()}Profile",
                inference_profile_name=bedrock_profile_name(use, BEDROCK_MODEL_ID),
                description=f"STOA {use} calls of {BEDROCK_MODEL_ID}",
                model_source=bedrock.CfnApplicationInferenceProfile.InferenceProfileModelSourceProperty(
                    copy_from=(
                        f"arn:aws:bedrock:{self.region}:{self.account}:"
                        f"inference-profile/{BEDROCK_MODEL_ID}"
                    ),
                ),
                tags=[CfnTag(key=BEDROCK_USE_TAG, value=use)],
            )
            for use in BEDROCK_USES
        }
        # What the functions invoke through. The backend reads it as
        # `bedrock_inference_profile_arn` and keeps counting tokens on
        # BEDROCK_MODEL_ID, since CountTokens takes a model and not a profile.
        product_profile_arn = self.bedrock_profiles["product"].attr_inference_profile_arn

        # Lambda function — FastAPI via Mangum
        self.api_function = lambda_.Function(
            self,
            "StoaApiFunction",
            function_name=f"{resource_prefix}-api",
            log_retention=LOG_RETENTION,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="stoa.main.handler",
            code=lambda_code,
            # 1769 MB, not 1024, for BUG-008: Lambda hands out CPU in proportion
            # to memory, and 1769 MB is where a function gets one full vCPU
            # (1024 MB is about 0.6). Cold start here is almost all Python
            # imports, which are CPU-bound, while the function itself only ever
            # uses 180-220 MB. CloudWatch over 14 days (2026-11-08, read-only):
            # Init Duration p50 4.09 s / p90 5.10 s, warm Duration p50 165 ms /
            # p90 329 ms. Data, the before/after comparison and the cost check
            # live in stoasystem/stoa-backend#306; go back to 1024 if Init
            # Duration p50 does not drop by at least 20%.
            memory_size=1769,
            # stoasystem/stoa-backend#828: Lambda snapshots each published version
            # once it has started, and a new environment resumes from that copy
            # instead of importing everything again. Measured before turning it
            # on: 2.9-3.1 s without a snapshot, 0.34-0.84 s with one.
            # Only this function: nobody waits for the others to start.
            # A version is Pending until its snapshot is taken, and cannot be
            # called. The backend release waits for it; here CloudFormation does.
            # Each version kept costs about 9.5 USD a month, so the backend
            # release deletes old ones (scripts/prune_snapshot_versions.py).
            # To turn it off in a hurry, first point the production alias at a
            # version that works, then set SnapStart to None on the function, and
            # only then remove this line: this pipeline refuses to run while the
            # last backend release is red.
            snap_start=lambda_.SnapStartConf.ON_PUBLISHED_VERSIONS,
            timeout=Duration.seconds(29),
            # Lambda Insights is off because AWS does not publish it for arm64 in
            # eu-central-2, not because anything here lacks permission. The
            # deploy role holds AdministratorAccess and still gets AccessDenied:
            #   LambdaInsightsExtension-Arm64:25 -> "no resource-based policy
            #   allows the lambda:GetLayerVersion action"
            # while LambdaInsightsExtension:35, the x86_64 layer in the same
            # account and region, reads back fine. The layer is simply not shared
            # here. Granting IAM anything will not change that; the only way to
            # get Init Duration into CloudWatch is to move this function to
            # x86_64, which costs more per millisecond than the measurement is
            # worth for BUG-008.
            # (Should that ever be revisited: of the 17 versions CDK knows, 498 is
            # the only one with an ARM ARN for this region at all, and every other
            # value fails at synth rather than at deploy.)
            environment=merge_lambda_environment(
                {
                    "ENVIRONMENT": env_name,
                    "DYNAMODB_TABLE_NAME": table.table_name,
                    "S3_IMAGES_BUCKET": images_bucket.bucket_name,
                    "S3_REPORTS_BUCKET": reports_bucket.bucket_name,
                    "IMMUTABLE_AUDIT_STORAGE_MODE": "cdk_managed",
                    "IMMUTABLE_AUDIT_STORAGE_CDK_MANAGED": "true",
                    "IMMUTABLE_AUDIT_STORAGE_RESOURCE": immutable_evidence_bucket.bucket_name,
                    "IMMUTABLE_AUDIT_STORAGE_PREFIX": "audit-retention/",
                    "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                    "COGNITO_STUDENT_CLIENT_ID": student_client.user_pool_client_id,
                    "COGNITO_PARENT_CLIENT_ID": parent_client.user_pool_client_id,
                    "COGNITO_TEACHER_CLIENT_ID": teacher_client.user_pool_client_id,
                    "COGNITO_ADMIN_CLIENT_ID": admin_client.user_pool_client_id,
                    "BEDROCK_MODEL_ID": BEDROCK_MODEL_ID,
                    "BEDROCK_INFERENCE_PROFILE_ARN": product_profile_arn,
                    "STRIPE_CHECKOUT_WEB_ORIGINS": checkout_origins_for(env_name),
                    "APP_BASE_URL": (
                        "https://app.stoaedu.ch" if env_name == "production" else "http://localhost:5173"
                    ),
                    # stoasystem/stoa-backend#397: a deletion accepted from now
                    # on reads the account's registered partitions instead of
                    # scanning the whole table. The API decides this when it
                    # accepts the request, and only while the daily owner
                    # registry sweep (scheduled below) vouches for the registry:
                    # complete, nothing missing, under 36 hours old. Otherwise
                    # it falls back to the scan by itself. Deletions already
                    # accepted keep the path they were accepted under.
                    "ACCOUNT_DELETION_REGISTRY_PATH": "true",
                    # stoasystem/stoa-backend#610, #624 and card 133: one numbers-only
                    # log line per request with what it read, so each read fix is
                    # measured on production rather than on a double.
                    "DYNAMODB_READ_METERING": "true",
                },
                load_live_lambda_environment(f"{resource_prefix}-api", env_name=env_name),
                env_name=env_name,
            ),
        )

        # Grant permissions
        table.grant_read_write_data(self.api_function)

        # Card 134: usage events go to their own table, and the console's health
        # pages read CloudWatch metrics, alarms and the request logs.
        if analytics_table is not None:
            analytics_table.grant_read_write_data(self.api_function)
            self.api_function.add_environment("ANALYTICS_TABLE_NAME", analytics_table.table_name)
            # The key that turns a user id into the pseudonym stored with usage
            # events. The template holds a dynamic reference, never the value.
            self.analytics_pseudonym_secret = secretsmanager.Secret(
                self,
                "AnalyticsPseudonymKey",
                secret_name=f"{resource_prefix}/analytics/pseudonym-key",
                generate_secret_string=secretsmanager.SecretStringGenerator(
                    password_length=64, exclude_punctuation=True
                ),
                removal_policy=RemovalPolicy.RETAIN,
            )
            self.api_function.add_environment(
                "ANALYTICS_PSEUDONYM_KEY",
                self.analytics_pseudonym_secret.secret_value.unsafe_unwrap(),
            )
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "cloudwatch:GetMetricData",
                "cloudwatch:DescribeAlarms",
                "cloudwatch:DescribeAlarmHistory",
                "logs:GetQueryResults",
                "logs:StopQuery",
            ],
            resources=["*"],
        ))
        # Card 134: the usage page divides the month's bill by its active users.
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=["ce:GetCostAndUsage"],
            resources=["*"],
        ))
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=["lambda:ListVersionsByFunction"],
            resources=[f"arn:aws:lambda:{self.region}:{self.account}:function:{resource_prefix}-api"],
        ))
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=["logs:StartQuery"],
            resources=[
                f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/lambda/{resource_prefix}-api:*",
                f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/apigateway/{resource_prefix}-api/access:*",
            ],
        ))
        images_bucket.grant_read_write(self.api_function)
        self._grant_report_artifact_read_write(reports_bucket, self.api_function)
        self._grant_immutable_evidence_access(immutable_evidence_bucket, self.api_function)

        self.weekly_report_function = lambda_.Function(
            self,
            "StoaWeeklyReportFunction",
            function_name=f"{resource_prefix}-weekly-report",
            log_retention=LOG_RETENTION,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="stoa.jobs.weekly_reports.handler",
            code=lambda_code,
            memory_size=1024,
            timeout=Duration.minutes(15),
            environment=merge_lambda_environment(
                {
                    "ENVIRONMENT": env_name,
                    "DYNAMODB_TABLE_NAME": table.table_name,
                    "S3_REPORTS_BUCKET": reports_bucket.bucket_name,
                    "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                    "COGNITO_PARENT_CLIENT_ID": parent_client.user_pool_client_id,
                    "COGNITO_STUDENT_CLIENT_ID": student_client.user_pool_client_id,
                    "BEDROCK_MODEL_ID": BEDROCK_MODEL_ID,
                    "BEDROCK_INFERENCE_PROFILE_ARN": product_profile_arn,
                    "STRIPE_CHECKOUT_WEB_ORIGINS": checkout_origins_for(env_name),
                },
                load_live_lambda_environment(f"{resource_prefix}-weekly-report", env_name=env_name),
                env_name=env_name,
            ),
        )

        # The audit keyring is one keyring for the platform and is set outside
        # CDK on the API. A job that has never been deployed has no copy of it,
        # so it is carried across rather than invented here.
        api_live_environment = (
            load_live_lambda_environment(f"{resource_prefix}-api", env_name=env_name) or {}
        )
        carried_audit_keys = {
            key: api_live_environment[key]
            for key in (
                "AUTHORIZATION_AUDIT_ACTIVE_KEY",
                "AUTHORIZATION_AUDIT_ACTIVE_KEY_ID",
            )
            if key in api_live_environment
        }

        self.dispatch_reconciler_function = lambda_.Function(
            self,
            "StoaDispatchReconcilerFunction",
            function_name=f"{resource_prefix}-dispatch-reconciler",
            log_retention=LOG_RETENTION,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="stoa.jobs.dispatch_reconciler.handler",
            code=lambda_code,
            memory_size=512,
            timeout=Duration.minutes(5),
            environment=merge_lambda_environment(
                {
                    "ENVIRONMENT": env_name,
                    "DYNAMODB_TABLE_NAME": table.table_name,
                    # Settings refuses to build in production without the
                    # issuer and client allowlists, even for a job that
                    # authenticates nobody.
                    "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                    "COGNITO_STUDENT_CLIENT_ID": student_client.user_pool_client_id,
                    "COGNITO_PARENT_CLIENT_ID": parent_client.user_pool_client_id,
                    "COGNITO_TEACHER_CLIENT_ID": teacher_client.user_pool_client_id,
                    "COGNITO_ADMIN_CLIENT_ID": admin_client.user_pool_client_id,
                    "S3_REPORTS_BUCKET": reports_bucket.bucket_name,
                    "STRIPE_CHECKOUT_WEB_ORIGINS": checkout_origins_for(env_name),
                    **carried_audit_keys,
                },
                load_live_lambda_environment(
                    f"{resource_prefix}-dispatch-reconciler", env_name=env_name
                ),
                env_name=env_name,
            ),
        )

        # Deletion is a resumable sweep, not one request's worth of work: the
        # branches page through the table and require two clean passes. The API
        # starts it in a background task and nothing continued it, so every
        # deletion stopped after one lease with the profile still live and the
        # address still claimed. This is what continues them.
        self.account_deletion_function = lambda_.Function(
            self,
            "StoaAccountDeletionFunction",
            function_name=f"{resource_prefix}-account-deletion",
            log_retention=LOG_RETENTION,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="stoa.jobs.account_deletion.handler",
            code=lambda_code,
            memory_size=1024,
            timeout=Duration.minutes(10),
            environment=merge_lambda_environment(
                {
                    "ENVIRONMENT": env_name,
                    "DYNAMODB_TABLE_NAME": table.table_name,
                    "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                    "COGNITO_STUDENT_CLIENT_ID": student_client.user_pool_client_id,
                    "COGNITO_PARENT_CLIENT_ID": parent_client.user_pool_client_id,
                    "COGNITO_TEACHER_CLIENT_ID": teacher_client.user_pool_client_id,
                    "COGNITO_ADMIN_CLIENT_ID": admin_client.user_pool_client_id,
                    "S3_REPORTS_BUCKET": reports_bucket.bucket_name,
                    # Account deletion purges a person's images, and the daily
                    # moderation image retention below deletes refused ones
                    # (stoasystem/stoa-backend#139). Without this the code's
                    # default bucket name is not the deployed bucket's.
                    "S3_IMAGES_BUCKET": images_bucket.bucket_name,
                    # The daily authorization-audit retention writes its archive
                    # here before the rows leave the table (card 129). Without a
                    # bucket the job reads nothing and deletes nothing.
                    "IMMUTABLE_AUDIT_STORAGE_MODE": "cdk_managed",
                    "IMMUTABLE_AUDIT_STORAGE_CDK_MANAGED": "true",
                    "IMMUTABLE_AUDIT_STORAGE_RESOURCE": immutable_evidence_bucket.bucket_name,
                    "IMMUTABLE_AUDIT_STORAGE_PREFIX": "audit-retention/",
                    "STRIPE_CHECKOUT_WEB_ORIGINS": checkout_origins_for(env_name),
                    **carried_audit_keys,
                },
                load_live_lambda_environment(
                    f"{resource_prefix}-account-deletion", env_name=env_name
                ),
                env_name=env_name,
            ),
        )

        # #18: an answer that cannot finish inside the API's 29 seconds. The
        # request persists the student's message and command and returns; this
        # function claims the command and generates the answer. It has no
        # handler until the backend ships E11, so nothing invokes it yet and
        # its sweep below is created switched off.
        self.conversation_generation_function = lambda_.Function(
            self,
            "StoaConversationGenerationFunction",
            function_name=f"{resource_prefix}-conversation-generation",
            log_retention=LOG_RETENTION,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="stoa.jobs.conversation_generation.handler",
            code=lambda_code,
            memory_size=1024,
            # The model's 90-second budget plus room to store the answer, with
            # margin: far beyond the API's 29 seconds, which is the point.
            timeout=Duration.minutes(3),
            environment=merge_lambda_environment(
                {
                    "ENVIRONMENT": env_name,
                    "DYNAMODB_TABLE_NAME": table.table_name,
                    "S3_IMAGES_BUCKET": images_bucket.bucket_name,
                    "S3_REPORTS_BUCKET": reports_bucket.bucket_name,
                    "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                    "COGNITO_STUDENT_CLIENT_ID": student_client.user_pool_client_id,
                    "COGNITO_PARENT_CLIENT_ID": parent_client.user_pool_client_id,
                    "COGNITO_TEACHER_CLIENT_ID": teacher_client.user_pool_client_id,
                    "COGNITO_ADMIN_CLIENT_ID": admin_client.user_pool_client_id,
                    "BEDROCK_MODEL_ID": BEDROCK_MODEL_ID,
                    "BEDROCK_INFERENCE_PROFILE_ARN": product_profile_arn,
                    "STRIPE_CHECKOUT_WEB_ORIGINS": checkout_origins_for(env_name),
                    **carried_audit_keys,
                },
                load_live_lambda_environment(
                    f"{resource_prefix}-conversation-generation", env_name=env_name
                ),
                env_name=env_name,
            ),
        )

        # Release traffic is pinned to immutable published versions. Promotion and
        # rollback move aliases only after the caller validates the version
        # CodeSha256 and the alias RevisionId.
        self.api_version = self.api_function.current_version
        self.api_staging_alias = lambda_.Alias(
            self,
            "StoaApiStagingAlias",
            alias_name="staging",
            version=self.api_version,
        )
        self.api_production_alias = lambda_.Alias(
            self,
            "StoaApiProductionAlias",
            alias_name="production",
            version=self.api_version,
            # No provisioned concurrency: Lambda does not allow it together with
            # SnapStart, which is what shortens the cold start here.
        )
        self.weekly_report_version = self.weekly_report_function.current_version
        self.weekly_report_staging_alias = lambda_.Alias(
            self,
            "StoaWeeklyReportStagingAlias",
            alias_name="staging",
            version=self.weekly_report_version,
        )
        self.weekly_report_production_alias = lambda_.Alias(
            self,
            "StoaWeeklyReportProductionAlias",
            alias_name="production",
            version=self.weekly_report_version,
        )

        self.account_deletion_version = self.account_deletion_function.current_version
        self.account_deletion_production_alias = lambda_.Alias(
            self,
            "StoaAccountDeletionProductionAlias",
            alias_name="production",
            version=self.account_deletion_version,
        )

        self.dispatch_reconciler_version = self.dispatch_reconciler_function.current_version
        self.dispatch_reconciler_production_alias = lambda_.Alias(
            self,
            "StoaDispatchReconcilerProductionAlias",
            alias_name="production",
            version=self.dispatch_reconciler_version,
        )

        self.conversation_generation_version = (
            self.conversation_generation_function.current_version
        )
        self.conversation_generation_production_alias = lambda_.Alias(
            self,
            "StoaConversationGenerationProductionAlias",
            alias_name="production",
            version=self.conversation_generation_version,
        )

        table.grant_read_write_data(self.conversation_generation_function)
        # Card 134: the worker records `ai_answered` when a reply completes.
        if analytics_table is not None:
            analytics_table.grant_read_write_data(self.conversation_generation_function)
            self.conversation_generation_function.add_environment(
                "ANALYTICS_TABLE_NAME", analytics_table.table_name
            )
            self.conversation_generation_function.add_environment(
                "ANALYTICS_PSEUDONYM_KEY",
                self.analytics_pseudonym_secret.secret_value.unsafe_unwrap(),
            )
        # Reads the attachment text the request already extracted; never writes.
        images_bucket.grant_read(self.conversation_generation_function)
        # The name E21's switch reads (E22). Adding it publishes a new API
        # version; nothing reads it before E21.
        self.api_function.add_environment(
            "CONVERSATION_GENERATION_FUNCTION_NAME",
            self.conversation_generation_production_alias.function_arn,
        )
        self.conversation_generation_production_alias.grant_invoke(self.api_production_alias)

        table.grant_read_write_data(self.account_deletion_function)
        images_bucket.grant_read_write(self.account_deletion_function)
        self._grant_report_artifact_read_write(reports_bucket, self.account_deletion_function)
        self._grant_immutable_evidence_access(
            immutable_evidence_bucket, self.account_deletion_function
        )
        # Deletion withdraws the sign-in it is deleting.
        self.account_deletion_function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "cognito-idp:AdminGetUser",
                "cognito-idp:AdminDisableUser",
                "cognito-idp:AdminDeleteUser",
                "cognito-idp:AdminUserGlobalSignOut",
            ],
            resources=[user_pool.user_pool_arn],
        ))
        table.grant_read_write_data(self.dispatch_reconciler_function)
        table.grant_read_write_data(self.weekly_report_function)
        self._grant_report_artifact_read_write(reports_bucket, self.weekly_report_function)
        self.api_function.add_environment(
            "WEEKLY_REPORT_FUNCTION_NAME",
            self.weekly_report_production_alias.function_arn,
        )
        self.weekly_report_production_alias.grant_invoke(self.api_production_alias)

        # The GitHub deploy policy attaches to a pre-existing IAM role created
        # outside CDK. Only create it for environments that have that CI/CD
        # role (i.e. production). Keep this policy name: a second inline policy
        # named like the historical unmanaged UpdateFunctionCode attachment
        # would fail EntityAlreadyExists.
        if env_name == "production":
            iam.CfnPolicy(
                self,
                "GithubBackendLambdaUpdatePolicy",
                policy_name=f"{resource_prefix}-github-backend-alias-update",
                roles=[f"{resource_prefix}-github-backend-deploy"],
                policy_document={
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": [
                                "lambda:GetFunction",
                                "lambda:GetFunctionConfiguration",
                                "lambda:PublishVersion",
                                "lambda:UpdateFunctionCode",
                            ],
                            "Resource": [
                                self.api_function.function_arn,
                                self.weekly_report_function.function_arn,
                                self.dispatch_reconciler_function.function_arn,
                                self.account_deletion_function.function_arn,
                                self.conversation_generation_function.function_arn,
                            ],
                        },
                        {
                            "Effect": "Allow",
                            "Action": [
                                "lambda:GetAlias",
                                "lambda:GetFunction",
                                "lambda:UpdateAlias",
                            ],
                            # IAM authorizes these actions against the unqualified
                            # function ARN, so alias ARNs alone deny the call.
                            "Resource": [
                                self.api_function.function_arn,
                                self.weekly_report_function.function_arn,
                                self.api_staging_alias.function_arn,
                                self.api_production_alias.function_arn,
                                self.weekly_report_staging_alias.function_arn,
                                self.weekly_report_production_alias.function_arn,
                                self.dispatch_reconciler_function.function_arn,
                                self.dispatch_reconciler_production_alias.function_arn,
                                self.account_deletion_function.function_arn,
                                self.account_deletion_production_alias.function_arn,
                                self.conversation_generation_function.function_arn,
                                self.conversation_generation_production_alias.function_arn,
                            ],
                        },
                        {
                            # A version published with SnapStart is Pending until its
                            # snapshot is taken, so the pipeline waits for it before
                            # moving an alias (stoa-backend#828). Lambda checks a call
                            # that names a version against the qualified ARN.
                            "Effect": "Allow",
                            "Action": ["lambda:GetFunctionConfiguration"],
                            "Resource": [
                                f"{function.function_arn}:*"
                                for function in (
                                    self.api_function,
                                    self.weekly_report_function,
                                    self.dispatch_reconciler_function,
                                    self.account_deletion_function,
                                    self.conversation_generation_function,
                                )
                            ],
                        },
                        {
                            # Each snapshot is billed until its version is deleted, so
                            # the pipeline deletes the old ones of stoa-api.
                            "Effect": "Allow",
                            "Action": [
                                "lambda:ListAliases",
                                "lambda:ListVersionsByFunction",
                            ],
                            "Resource": [self.api_function.function_arn],
                        },
                        {
                            # Versions only: without a version this ARN does not match,
                            # so the role cannot delete the function itself.
                            "Effect": "Allow",
                            "Action": ["lambda:DeleteFunction"],
                            "Resource": [f"{self.api_function.function_arn}:*"],
                        },
                        {
                            # After a deploy the backend pipeline reads one row, the
                            # curriculum seed stamp (PK=PRACTICE, SK=CURRICULUM_SEED),
                            # and warns when the table lags the code
                            # (stoa-backend#317). IAM can only narrow by partition
                            # key, so this is the PRACTICE partition: course content
                            # and the stamp, no student data. GetItem only.
                            "Effect": "Allow",
                            "Action": ["dynamodb:GetItem"],
                            "Resource": [table.table_arn],
                            "Condition": {
                                "ForAllValues:StringEquals": {
                                    "dynamodb:LeadingKeys": ["PRACTICE"],
                                },
                            },
                        },
                    ],
                },
            )

        # Bedrock & Rekognition permissions. Token admission counts the request
        # before invoking and fails closed, so CountTokens is required to answer
        # a question at all, not only to meter one.
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "bedrock:InvokeModel",
                "bedrock:InvokeModelWithResponseStream",
                "bedrock:CountTokens",
            ],
            resources=["*"],
        ))
        # Voice-question transcription (stoa-backend#477) calls Converse, which
        # is authorised as bedrock:InvokeModel. One model in one Region: no
        # streaming, and no CountTokens, which Voxtral does not support.
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            sid="TranscribeVoiceQuestions",
            actions=["bedrock:InvokeModel"],
            resources=[
                f"arn:aws:bedrock:{TRANSCRIPTION_REGION}::foundation-model/"
                f"{TRANSCRIPTION_MODEL_ID}",
            ],
        ))
        # Transcribe streaming (stoa-backend#732) opens a presigned WebSocket.
        # The action has no resource-level permissions, so the grant is `*`
        # held to the one Region by condition.
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            sid="TranscribeStreamVoiceQuestions",
            actions=["transcribe:StartStreamTranscriptionWebSocket"],
            resources=["*"],
            conditions={
                "StringEquals": {"aws:RequestedRegion": TRANSCRIBE_STREAMING_REGION},
            },
        ))
        self.weekly_report_function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "bedrock:InvokeModel",
                "bedrock:InvokeModelWithResponseStream",
                "bedrock:CountTokens",
            ],
            resources=["*"],
        ))
        # Only what the worker calls: the conversation path always streams, so
        # plain InvokeModel is not granted (checked against E20, for E22).
        self.conversation_generation_function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "bedrock:InvokeModelWithResponseStream",
                "bedrock:CountTokens",
            ],
            resources=["*"],
        ))
        self.weekly_report_function.add_to_role_policy(iam.PolicyStatement(
            actions=["ses:SendEmail", "ses:SendRawEmail"],
            resources=["*"],
        ))
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=["ses:SendEmail", "ses:SendRawEmail"],
            resources=[
                f"arn:aws:ses:{self.region}:{self.account}:identity/stoaedu.ch",
            ],
        ))
        # Re-dispatch sends the assigned teacher's reminder email from the
        # reconciler (stoa-backend#141); the first dispatch sends it from the API.
        self.dispatch_reconciler_function.add_to_role_policy(iam.PolicyStatement(
            actions=["ses:SendEmail", "ses:SendRawEmail"],
            resources=[
                f"arn:aws:ses:{self.region}:{self.account}:identity/stoaedu.ch",
            ],
        ))

        account_deletion_dlq = sqs.Queue(
            self,
            "AccountDeletionDLQ",
            queue_name=f"{resource_prefix}-account-deletion-dlq",
            retention_period=Duration.days(14),
        )
        self.account_deletion_dlq = account_deletion_dlq
        account_deletion_scheduler_role = iam.Role(
            self,
            "AccountDeletionSchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        self.account_deletion_production_alias.grant_invoke(account_deletion_scheduler_role)
        account_deletion_dlq.grant_send_messages(account_deletion_scheduler_role)

        scheduler.CfnSchedule(
            self,
            "AccountDeletionSchedule",
            name=f"{resource_prefix}-account-deletion",
            group_name=f"{resource_prefix}-schedules",
            description="Continue account deletion commands that are still running.",
            # Deletion is a person asking to be gone. Five minutes is how long one
            # command waits for its next pass, not how long deletion takes.
            schedule_expression="rate(5 minutes)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.account_deletion_production_alias.function_arn,
                role_arn=account_deletion_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"account_deletion","limit":25}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=3_600,
                    maximum_retry_attempts=3,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=account_deletion_dlq.queue_arn,
                ),
            ),
        )

        # stoasystem/stoa-backend#139: an image moderation refused is kept for the
        # admin review queue and deleted 90 days after its case is handled. The
        # account-deletion function runs it: it already holds the table and the
        # images bucket, and its handler takes this job by name.
        scheduler.CfnSchedule(
            self,
            "ModerationImageRetentionSchedule",
            name=f"{resource_prefix}-moderation-image-retention",
            group_name=f"{resource_prefix}-schedules",
            description="Delete refused images 90 days after their moderation case is handled.",
            # Days are the unit of the retention; a daily pass is late by at
            # most one day.
            schedule_expression="rate(1 day)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.account_deletion_production_alias.function_arn,
                role_arn=account_deletion_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"moderation_image_retention","limit":100}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=3_600,
                    maximum_retry_attempts=3,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=account_deletion_dlq.queue_arn,
                ),
            ),
        )

        # stoasystem/stoa-backend#250: the upload sweep. It cleans what an upload
        # left in the images bucket once the upload is over, and it never ran:
        # nothing scheduled it. The account-deletion function runs it, as it does
        # the retention above: it already cleans uploads, with the same code,
        # when it deletes an account, and its handler takes this job by name.
        scheduler.CfnSchedule(
            self,
            "UploadCleanupSchedule",
            name=f"{resource_prefix}-upload-cleanup",
            group_name=f"{resource_prefix}-schedules",
            description="Clean the bucket objects of uploads that have ended or expired.",
            # An upload is usable for 30 minutes; a quarter of an hour after that
            # is soon enough, and each run cleans at most a batch.
            schedule_expression="rate(15 minutes)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.account_deletion_production_alias.function_arn,
                role_arn=account_deletion_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"upload_cleanup"}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=900,
                    maximum_retry_attempts=2,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=account_deletion_dlq.queue_arn,
                ),
            ),
        )

        # stoasystem/stoa-backend card 129: one audit row per sensitive "allowed"
        # decision, none of which ever left the table - 9,320 of 15,646 items by
        # 2026-11-03, which is what pushed the attachment retention scan past its
        # 10,000-item cap and broke account deletion (#127). The archive goes to
        # the Object Lock bucket and is read back and matched before the rows are
        # deleted, so this cannot be the table's own TTL. The account-deletion
        # function runs it: it already holds the table and may write under the
        # evidence bucket's audit prefix.
        scheduler.CfnSchedule(
            self,
            "SecurityAuditRetentionSchedule",
            name=f"{resource_prefix}-security-audit-retention",
            group_name=f"{resource_prefix}-schedules",
            description="Archive authorization allow events 90 days on, then delete them.",
            # Days are the unit of the retention, and a batch a run: a backlog
            # drains over a few days instead of in one ten-minute function.
            schedule_expression="rate(1 day)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.account_deletion_production_alias.function_arn,
                role_arn=account_deletion_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"security_audit_retention","limit":500}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=3_600,
                    maximum_retry_attempts=3,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=account_deletion_dlq.queue_arn,
                ),
            ),
        )

        # stoasystem/stoa-backend#397: once a day, one walk over the table checks
        # every account's owner registry - rows that name an account in a
        # partition it has not registered, and rows a deleted account left
        # behind. Report-only: its one write is its own result row, which the
        # API reads before it accepts a deletion for the registry path, and a
        # result older than 36 hours counts as none. Without this schedule that
        # path can never be taken.
        scheduler.CfnSchedule(
            self,
            "OwnerRegistrySweepSchedule",
            name=f"{resource_prefix}-owner-registry-sweep",
            group_name=f"{resource_prefix}-schedules",
            description="Check every account's owner registry and record the result.",
            schedule_expression="rate(1 day)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.account_deletion_production_alias.function_arn,
                role_arn=account_deletion_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"owner_registry_sweep"}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=3_600,
                    maximum_retry_attempts=3,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=account_deletion_dlq.queue_arn,
                ),
            ),
        )

        # Card 134: the usage rollup and the synthetic probe run on this function,
        # as the retention and sweep jobs above do. The probe signs in as its own
        # student account; its password is a generated secret, set on the account
        # once through the account's own password change.
        if analytics_table is not None:
            analytics_table.grant_read_write_data(self.account_deletion_function)
            self.account_deletion_function.add_environment(
                "ANALYTICS_TABLE_NAME", analytics_table.table_name
            )
            self.probe_password_secret = secretsmanager.Secret(
                self,
                "ProbePassword",
                secret_name=f"{resource_prefix}/probe/password",
                generate_secret_string=secretsmanager.SecretStringGenerator(
                    password_length=32, exclude_punctuation=True, require_each_included_type=True
                ),
                removal_policy=RemovalPolicy.RETAIN,
            )
            self.account_deletion_function.add_environment(
                "STOA_PROBE_EMAIL", "probe@test.stoaedu.ch" if env_name == "production" else ""
            )
            self.account_deletion_function.add_environment(
                "STOA_PROBE_PASSWORD", self.probe_password_secret.secret_value.unsafe_unwrap()
            )
            for schedule_id, name, description, expression, job, state in (
                (
                    "AnalyticsRollupSchedule",
                    "analytics-rollup",
                    "Fold yesterday's usage events into rollup rows.",
                    "cron(15 1 * * ? *)",
                    "analytics_rollup",
                    "ENABLED",
                ),
                (
                    "SyntheticProbeSchedule",
                    "synthetic-probe",
                    "Walk the read-only paths signed in as the probe account.",
                    "rate(5 minutes)",
                    "synthetic_probe",
                    # Paused until probe@test.stoaedu.ch exists with the secret's
                    # password: until then every run is a failed sign-in, which
                    # the health page reads as sign-in being down.
                    PROBE_SCHEDULE_STATE,
                ),
            ):
                # No retries and no DLQ: a missed run is replaced by the next one, and
                # a message here would page as an account-deletion failure.
                scheduler.CfnSchedule(
                    self,
                    schedule_id,
                    name=f"{resource_prefix}-{name}",
                    group_name=f"{resource_prefix}-schedules",
                    description=description,
                    schedule_expression=expression,
                    state=state,
                    flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                        mode="OFF",
                    ),
                    target=scheduler.CfnSchedule.TargetProperty(
                        arn=self.account_deletion_production_alias.function_arn,
                        role_arn=account_deletion_scheduler_role.role_arn,
                        input=json.dumps({"source": "stoa.scheduler", "job": job}),
                        retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                            maximum_event_age_in_seconds=300,
                            maximum_retry_attempts=0,
                        ),
                    ),
                )

        conversation_generation_dlq = sqs.Queue(
            self,
            "ConversationGenerationDLQ",
            queue_name=f"{resource_prefix}-conversation-generation-dlq",
            retention_period=Duration.days(14),
        )
        self.conversation_generation_dlq = conversation_generation_dlq
        conversation_generation_scheduler_role = iam.Role(
            self,
            "ConversationGenerationSchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        self.conversation_generation_production_alias.grant_invoke(
            conversation_generation_scheduler_role
        )
        conversation_generation_dlq.grant_send_messages(conversation_generation_scheduler_role)

        scheduler.CfnSchedule(
            self,
            "ConversationGenerationSchedule",
            name=f"{resource_prefix}-conversation-generation",
            group_name=f"{resource_prefix}-schedules",
            description=(
                "Recover conversation commands whose invoke was lost or whose lease expired."
            ),
            # The asynchronous invoke is the normal path; this covers a command
            # written before its invoke ran, and an expired lease. The lease
            # (300 s since E20) is no shorter than this period.
            schedule_expression="rate(5 minutes)",
            # On since E22: the handler shipped with E20.
            state="ENABLED",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.conversation_generation_production_alias.function_arn,
                role_arn=conversation_generation_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"conversation_generation_sweep"}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=3_600,
                    maximum_retry_attempts=3,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=conversation_generation_dlq.queue_arn,
                ),
            ),
        )

        weekly_report_dlq = sqs.Queue(
            self,
            "WeeklyReportDLQ",
            queue_name=f"{resource_prefix}-weekly-report-dlq",
            retention_period=Duration.days(14),
        )
        self.weekly_report_dlq = weekly_report_dlq
        scheduler_role = iam.Role(
            self,
            "WeeklyReportSchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        self.weekly_report_production_alias.grant_invoke(scheduler_role)
        weekly_report_dlq.grant_send_messages(scheduler_role)

        scheduler.CfnSchedule(
            self,
            "WeeklyReportSchedule",
            name=f"{resource_prefix}-weekly-report",
            group_name=f"{resource_prefix}-schedules",
            description="Generate and send weekly parent learning reports.",
            schedule_expression="cron(0 6 ? * MON *)",
            schedule_expression_timezone="Europe/Zurich",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.weekly_report_production_alias.function_arn,
                role_arn=scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"weekly_reports"}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=86_400,
                    maximum_retry_attempts=3,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=weekly_report_dlq.queue_arn,
                ),
            ),
        )
        dispatch_reconciler_dlq = sqs.Queue(
            self,
            "DispatchReconcilerDLQ",
            queue_name=f"{resource_prefix}-dispatch-reconciler-dlq",
            retention_period=Duration.days(14),
        )
        self.dispatch_reconciler_dlq = dispatch_reconciler_dlq
        dispatch_scheduler_role = iam.Role(
            self,
            "DispatchReconcilerSchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        self.dispatch_reconciler_production_alias.grant_invoke(dispatch_scheduler_role)
        dispatch_reconciler_dlq.grant_send_messages(dispatch_scheduler_role)

        # A teacher has ten minutes to accept, so a sweep every five bounds how
        # long a student can be waiting on nobody.
        scheduler.CfnSchedule(
            self,
            "DispatchReconcilerSchedule",
            name=f"{resource_prefix}-dispatch-reconciler",
            group_name=f"{resource_prefix}-schedules",
            description="Re-offer teacher requests that nobody accepted.",
            schedule_expression="rate(5 minutes)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=self.dispatch_reconciler_production_alias.function_arn,
                role_arn=dispatch_scheduler_role.role_arn,
                input='{"source":"stoa.scheduler","job":"dispatch_reconcile"}',
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_event_age_in_seconds=600,
                    maximum_retry_attempts=2,
                ),
                dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(
                    arn=dispatch_reconciler_dlq.queue_arn,
                ),
            ),
        )

        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=["rekognition:DetectText"],
            resources=["*"],
        ))
        # Image moderation (stoa-backend#138). The API shows each uploaded image --
        # the image alone -- to DetectModerationLabels in Frankfurt (ADR-010). The
        # base model has no resource ARN to name, so the grant is pinned to that
        # one region instead.
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=["rekognition:DetectModerationLabels"],
            resources=["*"],
            conditions={
                "StringEquals": {"aws:RequestedRegion": IMAGE_MODERATION_REGION},
            },
        ))

        # Cognito admin operations (register, login, /auth/me)
        self.api_function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "cognito-idp:AdminCreateUser",
                "cognito-idp:AdminSetUserPassword",
                "cognito-idp:AdminGetUser",
                "cognito-idp:AdminAddUserToGroup",
                "cognito-idp:InitiateAuth",
                "cognito-idp:GlobalSignOut",
            ],
            resources=[user_pool.user_pool_arn],
        ))

        # HTTP API with Cognito JWT authorizer — accepts tokens from all 4 app clients
        jwt_authorizer = authorizers.HttpJwtAuthorizer(
            "CognitoAuthorizer",
            jwt_issuer=f"https://cognito-idp.{self.region}.amazonaws.com/{user_pool.user_pool_id}",
            jwt_audience=[
                student_client.user_pool_client_id,
                parent_client.user_pool_client_id,
                teacher_client.user_pool_client_id,
                admin_client.user_pool_client_id,
            ],
        )

        http_api = apigwv2.HttpApi(
            self,
            "StoaHttpApi",
            api_name=f"{resource_prefix}-api",
            # The gateway writes the CORS headers of every response and drops
            # the application's own, so this is the answer the browser sees.
            # The OPTIONS route below still reaches the application, whose
            # status decides a preflight: Starlette refuses an origin missing
            # from stoa-backend's `settings.cors_origins` with a 400. Both
            # lists therefore name the same origins.
            cors_preflight=apigwv2.CorsPreflightOptions(
                allow_origins=list(GATEWAY_CORS_ORIGINS),
                allow_methods=[
                    apigwv2.CorsHttpMethod.GET,
                    apigwv2.CorsHttpMethod.POST,
                    apigwv2.CorsHttpMethod.PUT,
                    apigwv2.CorsHttpMethod.PATCH,
                    apigwv2.CorsHttpMethod.DELETE,
                ],
                allow_headers=list(GATEWAY_CORS_HEADERS),
                # The frontend sends a bearer header, never a cookie, so
                # there are no credentials to grant.
                allow_credentials=False,
                max_age=Duration.seconds(600),
            ),
        )
        self.http_api = http_api

        # Nothing recorded what the gateway was asked for or what it answered.
        # The Lambda's own log group held START, END and REPORT and not one line
        # from the application, and the stage had no access log at all, so a
        # report that a page "does nothing" could only be chased by reproducing it
        # in a browser. One line per request, with the correlation id the handler
        # already puts in its refusals, is what makes that a lookup instead.
        access_logs = logs.LogGroup(
            self,
            "StoaHttpApiAccessLogs",
            log_group_name=f"/aws/apigateway/{resource_prefix}-api/access",
            retention=LOG_RETENTION,
            removal_policy=RemovalPolicy.RETAIN,
        )
        self.api_access_logs = access_logs

        default_stage = http_api.default_stage
        if default_stage is not None:
            cfn_stage = default_stage.node.default_child
            cfn_stage.access_log_settings = apigwv2.CfnStage.AccessLogSettingsProperty(
                destination_arn=access_logs.log_group_arn,
                # No request or response body, and no Authorization header: this
                # is who asked for what and what came back, not what was said.
                format=json.dumps(
                    {
                        "requestId": "$context.requestId",
                        "requestTime": "$context.requestTime",
                        "httpMethod": "$context.httpMethod",
                        "routeKey": "$context.routeKey",
                        "path": "$context.path",
                        "status": "$context.status",
                        "responseLatency": "$context.responseLatency",
                        "responseLength": "$context.responseLength",
                        "integrationStatus": "$context.integration.status",
                        "integrationError": "$context.integration.error",
                        "authorizerError": "$context.authorizer.error",
                        "userAgent": "$context.identity.userAgent",
                        "sourceIp": "$context.identity.sourceIp",
                        # The Cognito subject, so a refusal can be traced to an
                        # account without the account's address being written down.
                        "sub": "$context.authorizer.claims.sub",
                    }
                ),
            )

        lambda_integration = integrations.HttpLambdaIntegration(
            "LambdaIntegration", self.api_production_alias
        )

        # Four public routes are deliberately absent from this list and present on
        # the deployed API: POST on /auth/email-verification/{resend,confirm} and
        # /auth/login-code/{request,confirm}. They exist outside this stack's state,
        # so declaring them here makes CloudFormation try to create what is already
        # there and the whole deploy rolls back on a 409. Bringing them under
        # management means importing them, not creating them — until then this list
        # is the routes this stack owns, which is not the same as every public route
        # the API answers. stoa-backend pins the latter from its own side.
        #
        # The full unauthenticated surface, one entry per method the handler actually
        # answers. It used to pair POST with GET for each path, which published a
        # GET /auth/register, GET /auth/login and four more that no handler serves —
        # gateway surface that existed only because the loop was convenient.
        # stoa-backend pins this same set from its side in
        # tests/test_route_authorization_inventory.py; the two must agree.
        upload_code_routes: list[apigwv2.HttpRoute] = []
        for path, methods in [
            ("/health", [apigwv2.HttpMethod.GET]),
            ("/auth/register", [apigwv2.HttpMethod.POST]),
            ("/auth/login", [apigwv2.HttpMethod.POST]),
            ("/auth/refresh", [apigwv2.HttpMethod.POST]),
            ("/auth/forgot-password", [apigwv2.HttpMethod.POST]),
            ("/auth/reset-password", [apigwv2.HttpMethod.POST]),
            # Logout carries the token in the body precisely so it does not need the
            # authorizer. Behind it, an expired session could never be revoked, which
            # is the case that most wants revoking.
            ("/auth/logout", [apigwv2.HttpMethod.POST]),
            ("/auth/invitations/claim", [apigwv2.HttpMethod.POST]),
            ("/analytics/events", [apigwv2.HttpMethod.POST]),
            # Card 134: the error boundary reports a crash whether or not anyone
            # is signed in. The handler keeps only route, a hashed message and a
            # trimmed stack, and caps reports per source address.
            ("/monitoring/frontend-errors", [apigwv2.HttpMethod.POST]),
            # Teacher onboarding reaches these before the candidate has any identity.
            # GET /teacher-applications is the reviewer queue and stays behind the
            # authorizer: granting it here would publish every pending candidacy.
            ("/teacher-applications", [apigwv2.HttpMethod.POST]),
            ("/teacher-applications/{application_id}/status", [apigwv2.HttpMethod.GET]),
            ("/teacher-applications/activation/claim", [apigwv2.HttpMethod.POST]),
            # Stripe signs with its own secret and cannot present a JWT. The handler
            # verifies the untouched body through Stripe's SDK and refuses outright
            # when the signing secret is unset, so the signature is the authenticator.
            ("/billing/webhooks/stripe", [apigwv2.HttpMethod.POST]),
            # The phone that scanned a one-time upload code is not signed in
            # (stoa-backend#146). The code, then the upload token it is exchanged
            # for, travel in the JSON body and are the credential; the handler
            # checks them against a hash and caps refusals per source address.
            ("/upload-codes/redeem", [apigwv2.HttpMethod.POST]),
            ("/upload-codes/parts/{part_number}", [apigwv2.HttpMethod.POST]),
            ("/upload-codes/complete", [apigwv2.HttpMethod.POST]),
            # The unsubscribe link in a notification email (stoa-backend#363). A mail
            # client's RFC 8058 one-click POST carries no session, and neither does
            # the frontend page a reader lands on from the email. The HMAC-signed
            # token in the query names one person and one kind of email and is the
            # credential; the handler refuses anything it did not sign.
            ("/notifications/email-unsubscribe", [apigwv2.HttpMethod.POST]),
            ("/notifications/email-resubscribe", [apigwv2.HttpMethod.POST]),
        ]:
            added = http_api.add_routes(
                path=path,
                methods=methods,
                integration=lambda_integration,
            )
            if path.startswith("/upload-codes/"):
                upload_code_routes.extend(added)

        # Route settings name routes by key, and a stage deployed before the route
        # it names fails, so the stage waits for them.
        if default_stage is not None:
            cfn_stage = default_stage.node.default_child
            cfn_stage.route_settings = {
                route.node.default_child.route_key: dict(UPLOAD_CODE_ROUTE_THROTTLE)
                for route in upload_code_routes
            }
            for route in upload_code_routes:
                cfn_stage.node.add_dependency(route)

        # OPTIONS /{proxy+} — no auth, allows CORS preflight for all paths.
        # Kept (stoa-infra#3): a browser never sends Authorization on a
        # preflight, and routing it to the application keeps Starlette's origin
        # check as the second, independent refusal behind the gateway's list.
        http_api.add_routes(
            path="/{proxy+}",
            methods=[apigwv2.HttpMethod.OPTIONS],
            integration=lambda_integration,
        )

        # All other routes — require JWT (explicitly exclude OPTIONS so preflight passes)
        http_api.add_routes(
            path="/{proxy+}",
            methods=[
                apigwv2.HttpMethod.GET,
                apigwv2.HttpMethod.POST,
                apigwv2.HttpMethod.PUT,
                apigwv2.HttpMethod.DELETE,
                apigwv2.HttpMethod.PATCH,
            ],
            integration=lambda_integration,
            authorizer=jwt_authorizer,
        )

        # WAF note: HTTP API v2 does not support direct WAF WebACL association.
        # WAF protection is applied at the CloudFront layer in FrontendStack (Phase 2).
        # The stage sets no throttle of its own, so every route runs under the
        # account's regional API Gateway limit, except the three upload-code routes,
        # which carry route throttles above. Per-caller limits are the application's.

        self.api_url = http_api.url
        CfnOutput(self, "ApiUrl", value=http_api.url or "", description="STOA API base URL")
        for use, profile in self.bedrock_profiles.items():
            CfnOutput(
                self,
                f"Bedrock{use.capitalize()}ProfileArn",
                value=profile.attr_inference_profile_arn,
                description=f"Application inference profile of the {use} model calls",
            )

    def _grant_report_artifact_read_write(
        self,
        reports_bucket: s3.Bucket,
        function: lambda_.Function,
    ) -> None:
        """Grant report artifact object access under the canonical private prefix."""
        function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "s3:DeleteObject",
                "s3:GetObject",
                "s3:GetObjectVersion",
                "s3:PutObject",
            ],
            resources=[reports_bucket.arn_for_objects("weekly-reports/*")],
        ))
        # Recovering an interrupted write means listing versions, which S3
        # authorizes on the bucket rather than on the objects.
        function.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:ListBucketVersions"],
            resources=[reports_bucket.bucket_arn],
        ))

    def _grant_immutable_evidence_access(
        self,
        immutable_evidence_bucket: s3.Bucket,
        function: lambda_.Function,
    ) -> None:
        """Grant metadata-only immutable evidence access without delete permissions."""
        function.add_to_role_policy(iam.PolicyStatement(
            actions=[
                "s3:GetObject",
                # The audit retention reads its archive back by the version id the
                # write returned, which S3 authorizes as GetObjectVersion. Without
                # it the archive lands and the read-back is AccessDenied, which
                # deletes nothing but leaves an orphan object in a WORM bucket
                # this role cannot delete from (card 129 audit).
                "s3:GetObjectVersion",
                "s3:PutObject",
            ],
            resources=[immutable_evidence_bucket.arn_for_objects("audit-retention/*")],
        ))
