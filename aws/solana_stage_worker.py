"""SQS worker that stages Solana CSIs on-chain (see solana_stager.py).

`POST /messages` only enqueues `{"instructionId": ...}`; this Lambda does the
RPC + KMS work, so API latency and availability don't depend on Solana.
Failures are retried by SQS and end in a dead-letter queue after 5 attempts.

Queue messages are untrusted input: only the instruction ID is used, and the
CSI + signature are loaded from DynamoDB. The program re-verifies the KMS
signature on-chain, so a stray message can at most stage a genuinely signed CSI.
"""
import json
import os
import re
import time

import boto3

from solana_stager import SolanaStager

_ID = re.compile(r"^0x[0-9a-f]{64}$")
_table = boto3.resource("dynamodb").Table(os.environ["INSTRUCTIONS_TABLE"])
_chain_id = int(os.environ["SOLANA_CHAIN_ID"])
_stager = SolanaStager(
    os.environ["SOLANA_STAGER_KEY_ID"],
    os.environ.get("SOLANA_RPC_URL") or "https://api.devnet.solana.com",
    os.environ["SOLANA_PROGRAM_ID"],
)
CONFIRM_TIMEOUT_S = 25


def _log(msg: str, **fields) -> None:
    print(json.dumps({"msg": msg, **fields}))


def _stage_one(instruction_id: str) -> None:
    record = _table.get_item(Key={"instructionId": instruction_id}).get("Item")
    if not record or record.get("status") != "PENDING" or int(record["instruction"]["chainId"]) != _chain_id:
        _log("skip", instructionId=instruction_id, reason="not a pending Solana instruction")
        return

    result = _stager.ensure_staged(record["instruction"], record["signature"])
    if result["stage"] == "SUBMITTED":
        # Don't trust the send: wait for the Staged account. If it never lands
        # (e.g. dropped tx / expired blockhash), raise so SQS retries.
        deadline = time.time() + CONFIRM_TIMEOUT_S
        while not _stager.is_staged(instruction_id):
            if time.time() > deadline:
                raise RuntimeError(f"stage tx {result['stageTx']} not confirmed in {CONFIRM_TIMEOUT_S}s")
            time.sleep(2)
        result["stage"] = "STAGED"

    _table.update_item(
        Key={"instructionId": instruction_id},
        UpdateExpression="SET stage = :s, stageTx = if_not_exists(stageTx, :t), stageUpdatedAt = :u",
        ExpressionAttributeValues={":s": result["stage"], ":t": result.get("stageTx", ""), ":u": int(time.time())},
        ConditionExpression="attribute_exists(instructionId)",
    )
    _log("staged", instructionId=instruction_id, **result)


def handler(event, context):
    failures = []
    for message in event.get("Records", []):
        try:
            instruction_id = json.loads(message["body"]).get("instructionId", "")
            if not isinstance(instruction_id, str) or not _ID.match(instruction_id):
                _log("drop", reason="invalid instructionId")  # malformed: retrying won't help
                continue
            _stage_one(instruction_id)
        except Exception as exc:  # noqa: BLE001 - reported per message; SQS retries it
            _log("stage failed", messageId=message.get("messageId"), error=str(exc))
            failures.append({"itemIdentifier": message["messageId"]})
    return {"batchItemFailures": failures}
