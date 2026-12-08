"""Persistent opaque source identity for WebDAV audio paths.

Each WebDAV path is assigned a random opaque source ID the first time it is
seen; the mapping lives in private provider storage (a JSON file next to the
snapshot), never in the content-free shared job store and never derived from
redacted paths. Consequences:

- changing redaction rules never changes identity or merges distinct
  sources;
- a renamed path is a new source and the old one is revoked;
- identical audio at different paths keeps distinct source identities.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import nullcontext
from pathlib import Path

from karpathy_wiki_ingest.shared import WriteFence, atomic_write

MANIFEST_MAPPING_NAME = "sources.json"


def load_mapping(directory: Path) -> dict[str, str]:
    path = directory / MANIFEST_MAPPING_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(payload, dict):
        raise ValueError("the audio source mapping is not a JSON object")
    return {
        key: value
        for key, value in payload.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def save_mapping(
    directory: Path, mapping: dict[str, str], *, fence: WriteFence = nullcontext
) -> None:
    atomic_write(
        directory / MANIFEST_MAPPING_NAME,
        json.dumps(mapping, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        mode=0o600,
        fence=fence,
    )


def resolve_identity(
    directory: Path,
    relative: str,
    mapping: dict[str, str] | None = None,
    *,
    fence: WriteFence = nullcontext,
) -> str:
    """Return the persistent source ID for one WebDAV path (assign if new).

    ``mapping`` may be passed by callers that already loaded it; the
    authoritative assignment is persisted immediately so a crash cannot
    reassign an ID that was already published.
    """
    own = mapping if mapping is not None else load_mapping(directory)
    source_id = own.get(relative)
    if source_id and is_valid_source_id(source_id):
        return source_id
    with fence():
        # Another publisher may have assigned IDs since this cycle read the map.
        current = load_mapping(directory)
        source_id = current.get(relative)
        if not source_id or not is_valid_source_id(source_id):
            source_id = new_source_id()
            current[relative] = source_id
            save_mapping(directory, current)
    own.update(current)
    return source_id


def new_source_id() -> str:
    return uuid.UUID(bytes=os.urandom(16), version=4).hex


def is_valid_source_id(value: object) -> bool:
    return (
        isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)
    )
