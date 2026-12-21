"""Unified private local evidence database (``$LIFEOS_HOME/evidence.sqlite``)."""

from .db import (
    EVIDENCE_DB_NAME,
    EVIDENCE_SCHEMA_VERSION,
    EvidenceDB,
    EvidenceDBError,
    compress_json,
    decompress_json,
    now_iso,
    parse_epoch_ms,
    resolve_evidence_db_path,
)

__all__ = [
    "EVIDENCE_DB_NAME",
    "EVIDENCE_SCHEMA_VERSION",
    "EvidenceDB",
    "EvidenceDBError",
    "compress_json",
    "decompress_json",
    "now_iso",
    "parse_epoch_ms",
    "resolve_evidence_db_path",
]
