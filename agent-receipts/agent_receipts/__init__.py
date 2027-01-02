"""agent-receipts: signed, chained, replayable records of what an agent's tool calls actually did.

See FORMAT.md (frozen v0), PQC.md (v1 ML-DSA-65/87), and README.md for what a receipt does and does not prove."""
from .canon import canonical, record_hash, sha256_json
from .pqc import (
    KEYRING_FORMAT,
    PQ_CHECKPOINT_FORMAT,
    PQ_FORMAT,
    PQ_ROOT_ALGORITHM,
    PQSigner,
    PQUnavailable,
    build_keyring,
    create_checkpoint,
    load_keyring,
    make_keyring_entry,
    verify_checkpoint_doc,
)
from .recorder import FORMAT, Fenced, Recorder, Signer, seal, to_json
from .tools import receipted
from .verify import Report, ReplayReport, areplay, replay, stale_calls, verify

__version__ = "0.2.0rc1"
__all__ = [
    "receipted", "Recorder", "Signer", "Fenced", "verify", "replay", "areplay", "seal",
    "record_hash", "canonical", "sha256_json", "stale_calls", "to_json", "Report", "ReplayReport",
    "FORMAT", "PQSigner", "PQ_FORMAT", "PQ_ROOT_ALGORITHM", "PQ_CHECKPOINT_FORMAT", "KEYRING_FORMAT",
    "PQUnavailable", "build_keyring", "load_keyring", "make_keyring_entry",
    "create_checkpoint", "verify_checkpoint_doc",
]
