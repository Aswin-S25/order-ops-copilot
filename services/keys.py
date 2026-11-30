import hashlib
import json
import uuid
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def args_hash(tool_name: str, args: dict[str, Any], run_id: uuid.UUID, call_id: str) -> str:
    # Hashed as one JSON array, not glued strings: ("ab", "c") and ("a", "bc") stay distinct.
    return sha256_hex(canonical_json([tool_name, args, str(run_id), call_id]))


def idempotency_key(run_id: uuid.UUID, call_id: str) -> str:
    return sha256_hex(canonical_json([str(run_id), call_id]))
