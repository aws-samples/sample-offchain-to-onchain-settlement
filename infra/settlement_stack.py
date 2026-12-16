from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigateway as apigw,
    aws_cloudwatch as cloudwatch,
    aws_dynamodb as ddb,
    aws_kms as kms,
    aws_lambda as lambda_,
    aws_lambda_event_sources as lambda_events,
    aws_s3 as s3,
    aws_sqs as sqs,
)
from cdk_nag import NagSuppressions
from constructs import Construct


class SettlementStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        verifying_contract = self.node.try_get_context("verifyingContract") or "0x0000000000000000000000000000000000000000"
        allowed_chain_id = self.node.try_get_context("chainId") or "11155111"
        # Optional Solana network (see non-evm-deployments/solana). Empty = disabled.
        solana_chain_id = self.node.try_get_context("solanaChainId") or ""
        solana_program_id = self.node.try_get_context("solanaProgramId") or ""
        # Public endpoint by default: never put a keyed RPC URL here (Lambda env is plaintext).
        solana_rpc_url = self.node.try_get_context("solanaRpcUrl") or "https://api.devnet.solana.com"

        signer_key = kms.Key(
            self,
            "SignerKey",
            key_spec=kms.KeySpec.ECC_SECG_P256K1,
            key_usage=kms.KeyUsage.SIGN_VERIFY,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Solana fee payer for `stage` txs (KMS Ed25519; no private key exists).
        # Pays fees/rent only; it cannot settle or move tokens.
        stager_key = None
        if solana_chain_id and solana_program_id:
            stager_key = kms.Key(
                self,
                "SolanaStagerKey",
                key_spec=kms.KeySpec.ECC_NIST_P256,  # overridden below; aws-cdk-lib 2.137 lacks the enum
                key_usage=kms.KeyUsage.SIGN_VERIFY,
                removal_policy=RemovalPolicy.DESTROY,
            )
            stager_key.node.default_child.add_property_override("KeySpec", "ECC_NIST_EDWARDS25519")

        raw_bucket = s3.Bucket(
            self,
            "RawMessageBucket",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        instructions_table = ddb.Table(
            self,
            "InstructionsTable",
            partition_key=ddb.Attribute(name="instructionId", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        instructions_table.add_global_secondary_index(
            index_name="status-index",
            partition_key=ddb.Attribute(name="status", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="createdAt", type=ddb.AttributeType.NUMBER),
            projection_type=ddb.ProjectionType.ALL,
        )

        idempotency_table = ddb.Table(
            self,
            "IdempotencyTable",
            partition_key=ddb.Attribute(name="idempotencyKey", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        audit_table = ddb.Table(
            self,
            "AuditTable",
            partition_key=ddb.Attribute(name="instructionId", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="ts", type=ddb.AttributeType.NUMBER),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        lambda_code = lambda_.Code.from_asset(
            "../aws",
            exclude=[
                "**/__pycache__",
                "*.pyc",
            ],
        )

        # Solana staging queue: the API enqueues, a worker Lambda stages on-chain.
        stage_queue = None
        stage_dlq = None
        if stager_key:
            stage_dlq = sqs.Queue(
                self,
                "SolanaStageDLQ",
                encryption=sqs.QueueEncryption.SQS_MANAGED,
                enforce_ssl=True,
                retention_period=Duration.days(14),
            )
            NagSuppressions.add_resource_suppressions(
                stage_dlq, [{"id": "AwsSolutions-SQS3", "reason": "This queue is the dead-letter queue"}]
            )
            stage_queue = sqs.Queue(
                self,
                "SolanaStageQueue",
                encryption=sqs.QueueEncryption.SQS_MANAGED,
                enforce_ssl=True,
                visibility_timeout=Duration.seconds(360),  # 6x the worker timeout (AWS guidance)
                dead_letter_queue=sqs.DeadLetterQueue(max_receive_count=5, queue=stage_dlq),
            )

        lambda_fn = lambda_.Function(
            self,
            "IngestionHandler",
            runtime=lambda_.Runtime.PYTHON_3_11,
            handler="app.handler",
            code=lambda_code,
            timeout=Duration.seconds(30),
            environment={
                "INSTRUCTIONS_TABLE": instructions_table.table_name,
                "IDEMPOTENCY_TABLE": idempotency_table.table_name,
                "AUDIT_TABLE": audit_table.table_name,
                "RAW_BUCKET": raw_bucket.bucket_name,
                "KMS_KEY_ID": signer_key.key_id,
                "VERIFYING_CONTRACT": verifying_contract,
                "STATUS_INDEX": "status-index",
                "ALLOWED_CHAIN_ID": str(allowed_chain_id),
                "SOLANA_CHAIN_ID": str(solana_chain_id),
                "SOLANA_PROGRAM_ID": str(solana_program_id),
                "SOLANA_STAGE_QUEUE_URL": stage_queue.queue_url if stage_queue else "",
            },
        )

        instructions_table.grant_read_write_data(lambda_fn)
        idempotency_table.grant_read_write_data(lambda_fn)
        audit_table.grant_read_write_data(lambda_fn)
        raw_bucket.grant_read_write(lambda_fn)
        signer_key.grant(lambda_fn, "kms:Sign", "kms:GetPublicKey")

        if stager_key:
            # Only the internal worker can sign Solana txs; the API Lambda can only enqueue.
            stage_queue.grant_send_messages(lambda_fn)
            stage_fn = lambda_.Function(
                self,
                "SolanaStageWorker",
                runtime=lambda_.Runtime.PYTHON_3_11,
                handler="solana_stage_worker.handler",
                code=lambda_code,
                timeout=Duration.seconds(60),
                environment={
                    "INSTRUCTIONS_TABLE": instructions_table.table_name,
                    "SOLANA_CHAIN_ID": str(solana_chain_id),
                    "SOLANA_PROGRAM_ID": str(solana_program_id),
                    "SOLANA_STAGER_KEY_ID": stager_key.key_id,
                    "SOLANA_RPC_URL": solana_rpc_url,
                },
            )
            stage_fn.add_event_source(
                lambda_events.SqsEventSource(
                    stage_queue, batch_size=5, report_batch_item_failures=True, max_concurrency=2
                )
            )
            instructions_table.grant(stage_fn, "dynamodb:GetItem", "dynamodb:UpdateItem")
            stager_key.grant(stage_fn, "kms:Sign", "kms:GetPublicKey")
            cloudwatch.Alarm(
                self,
                "SolanaStageDLQAlarm",
                alarm_description="Solana CSIs failed to stage 5 times (check stager SOL balance / RPC)",
                metric=stage_dlq.metric_approximate_number_of_messages_visible(period=Duration.minutes(1)),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )

        api = apigw.RestApi(
            self,
            "SettlementApi",
            default_cors_preflight_options=apigw.CorsOptions(
                allow_origins=apigw.Cors.ALL_ORIGINS,
                allow_methods=["GET", "POST", "OPTIONS"],
            ),
        )

        # Create API key for authenticated access
        api_key = api.add_api_key(
            "SettlementApiKey",
            api_key_name="settlement-api-key",
        )

        # Create usage plan and associate API key
        usage_plan = api.add_usage_plan(
            "SettlementUsagePlan",
            name="settlement-usage-plan",
            throttle=apigw.ThrottleSettings(
                rate_limit=100,
                burst_limit=200,
            ),
        )
        usage_plan.add_api_key(api_key)
        usage_plan.add_api_stage(stage=api.deployment_stage)

        messages = api.root.add_resource("messages")
        # Require API key for creating messages
        messages.add_method(
            "POST",
            apigw.LambdaIntegration(lambda_fn),
            api_key_required=True,
        )

        instructions = api.root.add_resource("instructions")
        # GET /instructions - fetch all instructions
        instructions.add_method(
            "GET",
            apigw.LambdaIntegration(lambda_fn),
            api_key_required=True,
        )
        pending = instructions.add_resource("pending")
        # Require API key for fetching pending instructions
        pending.add_method(
            "GET",
            apigw.LambdaIntegration(lambda_fn),
            api_key_required=True,
        )

        instruction_id = instructions.add_resource("{instructionId}")
        status = instruction_id.add_resource("status")
        # Status updates from CRE also need API key
        status.add_method(
            "POST",
            apigw.LambdaIntegration(lambda_fn),
            api_key_required=True,
        )

        CfnOutput(self, "ApiBaseUrl", value=api.url)
        CfnOutput(self, "ApiKeyId", value=api_key.key_id)
        CfnOutput(self, "KmsKeyId", value=signer_key.key_id)
        if stager_key:
            CfnOutput(self, "SolanaStagerKeyId", value=stager_key.key_id)
            CfnOutput(self, "SolanaStageDLQUrl", value=stage_dlq.queue_url)
        CfnOutput(self, "RawBucketName", value=raw_bucket.bucket_name)
        CfnOutput(self, "InstructionsTableName", value=instructions_table.table_name)
        CfnOutput(self, "IdempotencyTableName", value=idempotency_table.table_name)
        CfnOutput(self, "AuditTableName", value=audit_table.table_name)
