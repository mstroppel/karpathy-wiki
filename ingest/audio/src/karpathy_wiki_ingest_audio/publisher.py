"""Audio ingest service: discovery, transcription, redaction, publication.

One cycle:

1. rclone-mirror the upstream WebDAV folder into the private snapshot
   (audio extensions only are ever considered afterwards).
2. Resolve every discovered path to its persistent opaque source ID; the
   path-to-ID mapping lives in private provider storage and is persisted
   immediately so a crash never reassigns an already-published identity.
3. For each recording, load the structured speech result from the private
   cache keyed by audio SHA-256 plus the full processing key, or compute it
   through the replaceable speech backend.
4. Render each source with its own title and origin, redact with the shared
   anonymizer (span-aware across segment boundaries), validate, and stage a
   complete generation with the versioned provider manifest.
5. Publish atomically behind ``current``; any failure keeps the last
   successful generation active and reports content-free errors.

The cycle is a durable, idempotent job in the shared state store, keyed by
the upstream inventory, the redaction fingerprint, and the speech
processing identity, so re-submission never executes the same work twice.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from karpathy_wiki_ingest.manifest import (
    MANIFEST_FILENAME,
    ManifestItem,
    build_manifest,
    check_relative_path,
    write_manifest,
)
from karpathy_wiki_ingest.shared import (
    TargetedAnonymizer,
    WriteFence,
    atomic_write,
    interval_seconds,
    required_env,
)
from karpathy_wiki_ingest.state import (
    JOB_DEAD,
    JOB_SUCCEEDED,
    JOB_SUPERSEDED,
    Job,
    StateError,
    StateStore,
)
from karpathy_wiki_ingest_audio.connector import audio_inventory, probe, synchronize
from karpathy_wiki_ingest_audio.identity import load_mapping, resolve_identity, save_mapping
from karpathy_wiki_ingest_audio.redaction import redact_transcript
from karpathy_wiki_ingest_audio.render import render_transcript_document
from karpathy_wiki_ingest_audio.speech_client import (
    SpeechProcessingError,
    SpeechTimeoutError,
    await_result,
    clear_failure,
    ensure_requested,
    load_result,
    stage_recording,
    wait_for_worker,
)
from karpathy_wiki_speech.liveness import Liveness, positive_seconds
from karpathy_wiki_speech.types import (
    DEFAULT_LIMITS,
    LimitExceededError,
    TranscriptionLimits,
    TranscriptionOptions,
    TranscriptionResult,
    file_revision,
)

LOG = logging.getLogger("karpathy-wiki-audio")

SOURCE_NAME = "audio"
WIKI_ROOT = "audio"
GENERATIONS_DIRECTORY = "generations"
ACTIVE_SYMLINK = "current"
GENERATION_METADATA_FILENAME = ".generation.json"
STAGING_PREFIX = ".staging-"
STAGING_MARKER = ".in-progress"
TRANSCRIPT_DIRECTORY = "recordings"

RENDERER_VERSION = 3
PUBLICATION_ERROR_PREFIX = "publication:"


class SourceOperationalError(RuntimeError):
    """A rejected generation includes at least one operational failure."""

    def __init__(self, failed: int):
        super().__init__("audio source processing encountered an operational failure")
        self.failed = failed


@dataclass(frozen=True)
class Settings:
    incoming: Path
    sanitized: Path
    quarantine: Path
    mapping: Path
    speech_root: Path
    speech_timeout: int
    interval: int
    redactions: Path
    health_path: Path
    state_path: Path | None = None
    sync_timeout: int = 3600
    phase_timeout: int = 600

    @classmethod
    def from_env(cls) -> Settings:
        state_path = os.getenv("INGEST_STATE_PATH", "").strip()
        return cls(
            incoming=Path(os.getenv("AUDIO_INCOMING_ROOT", "/data/incoming/audio")),
            sanitized=Path(os.getenv("AUDIO_SANITIZED_ROOT", "/data/sanitized/audio")),
            quarantine=Path(os.getenv("AUDIO_QUARANTINE_ROOT", "/data/quarantine/audio")),
            mapping=Path(os.getenv("AUDIO_MAPPING_ROOT", "/data/state/audio-identity")),
            speech_root=Path(os.getenv("SPEECH_ROOT", "/data/speech")),
            speech_timeout=positive_seconds("SPEECH_TIMEOUT_SEC", 43200),
            interval=interval_seconds(os.getenv("AUDIO_SYNC_INTERVAL", "1h")),
            redactions=Path(required_env("REDACTIONS_FILE")),
            health_path=Path(os.getenv("HEALTH_PATH", "/tmp/health.json")),
            state_path=Path(state_path) if state_path else None,
            sync_timeout=positive_seconds("AUDIO_SYNC_TIMEOUT_SEC", 3600),
            phase_timeout=positive_seconds("AUDIO_PHASE_TIMEOUT_SEC", 600),
        )


@dataclass(frozen=True)
class SourceWork:
    """One discovered recording: identity, origin, and content revision."""

    source_id: str
    relative: str
    audio_sha256: str


def new_generation_id() -> str:
    return f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.urandom(4).hex()}"


def wiki_path_of(source_id: str) -> str:
    return posixpath.join(WIKI_ROOT, f"recording-{source_id}", "index.md")


def transcript_path_of(safe_origin: str) -> str:
    """Mirror the redacted origin, retaining the audio extension to avoid aliases."""
    check_relative_path(safe_origin)
    return posixpath.join(TRANSCRIPT_DIRECTORY, f"{safe_origin}.md")


def source_path_of(generation: str, safe_origin: str) -> str:
    name = transcript_path_of(safe_origin)
    return posixpath.join(GENERATIONS_DIRECTORY, generation, name)


def title_of(relative: str) -> str:
    """Render-time title source; the renderer publishes the anonymized form."""
    stem = relative.rsplit("/", 1)[-1]
    return stem.rsplit(".", 1)[0].replace("_", " ").strip() or "Aufzeichnung"


def build_sources(
    mapping: Path,
    inventory: dict[str, str],
    source_ids: dict[str, str],
    *,
    write_fence: WriteFence = nullcontext,
) -> list[SourceWork]:
    """Resolve identities for every discovered recording.

    New identities are persisted immediately by ``resolve_identity`` so a
    crash never reassigns a source ID that was already published.
    """
    work: list[SourceWork] = []
    for relative, audio_sha256 in sorted(inventory.items()):
        source_id = resolve_identity(mapping, relative, source_ids, fence=write_fence)
        work.append(SourceWork(source_id=source_id, relative=relative, audio_sha256=audio_sha256))
    return work


def speech_options() -> TranscriptionOptions:
    return TranscriptionOptions(
        language=os.getenv("AUDIO_LANGUAGE", "").strip() or None,
        model=os.getenv("AUDIO_WHISPER_MODEL", "").strip() or None,
        compute_type=os.getenv("AUDIO_COMPUTE_TYPE", "").strip() or None,
        device=os.getenv("AUDIO_DEVICE", "").strip() or None,
        diarize=os.getenv("AUDIO_DIARIZE", "").strip().lower() in {"1", "true", "yes"},
    )


def requested_options_identity(options: TranscriptionOptions, speech_root: Path) -> str:
    """Include the active worker configuration in publication and durable job identity."""
    from karpathy_wiki_speech.cache import current_worker_identity, options_key

    worker = current_worker_identity(speech_root)
    if worker is None:
        raise RuntimeError("the speech worker has not announced its processing identity")
    return options_key(
        {
            "language": options.language,
            "diarize": options.diarize,
            "worker": worker,
        }
    )


def _int_env(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return positive_seconds(name, default) if value else default


def speech_limits() -> TranscriptionLimits:
    return TranscriptionLimits(
        max_bytes=_int_env("AUDIO_MAX_BYTES", DEFAULT_LIMITS.max_bytes),
        max_duration_seconds=_int_env(
            "AUDIO_MAX_DURATION_SECONDS", DEFAULT_LIMITS.max_duration_seconds
        ),
        allowed_extensions=DEFAULT_LIMITS.allowed_extensions,
    )


def transcribe_source(
    work: SourceWork,
    snapshot: Path,
    speech_root: Path,
    options: TranscriptionOptions,
    limits: TranscriptionLimits,
    timeout_seconds: int,
) -> TranscriptionResult:
    """Prepare one recording and wait for the local speech worker.

    The worker receives only the staged audio path and the requested
    options; results (or content-free failures) arrive through the shared
    private cache. Raw audio and unredacted transcripts stay in the private
    speech root.
    """
    result = load_result(speech_root, work.audio_sha256, options)
    if result is not None:
        return result
    snapshot_file = snapshot / work.relative
    extension = work.relative.rsplit(".", 1)[-1].lower()
    audio_reference = stage_recording(
        speech_root,
        snapshot_file,
        work.audio_sha256,
        extension,
        limits.max_bytes,
    )
    clear_failure(speech_root, work.audio_sha256, options)
    ensure_requested(speech_root, work.audio_sha256, options, audio_reference)
    try:
        return await_result(
            speech_root,
            work.audio_sha256,
            options,
            timeout_seconds,
            poll_seconds=max(timeout_seconds // 120, 2),
        )
    except SpeechTimeoutError:
        LOG.error("Speech worker did not answer for source %s", work.source_id)
        raise SpeechTimeoutError(
            "the local speech worker did not answer before the cycle timeout"
        ) from None


def sanitize_into_generation(
    snapshot: Path,
    staging: Path,
    generation_name: str,
    anonymizer: TargetedAnonymizer,
    speech_root: Path,
    options: TranscriptionOptions,
    inventory: dict[str, str],
    source_ids: dict[str, str],
    mapping: Path,
    limits: TranscriptionLimits,
    previous_revisions: dict[str, str],
    quarantine: Path,
    speech_timeout: int,
    *,
    job_id: str | None = None,
    status: Liveness | None = None,
    phase_timeout: int = 600,
    write_fence: WriteFence = nullcontext,
) -> tuple[list[ManifestItem], int, int]:
    """Render, redact, and validate every source into the fresh generation.

    Record content-free quarantine diagnostics and finish processing the
    other recordings. If any failure was operational, report that separately
    so it blocks readiness as well as publication.
    """
    items: list[ManifestItem] = []
    failed = 0
    operational_failure = False
    changed = 0
    for work in build_sources(mapping, inventory, source_ids, write_fence=write_fence):
        if status is not None:
            status.enter("source", phase_timeout)
        stage = "metadata_redaction"
        try:
            # Public metadata (origin path, page title) is redacted before
            # rendering so the document, the manifest frontmatter, and the
            # wiki page all carry the sanitized value.
            safe_title, _ = anonymizer.anonymize(title_of(work.relative))
            safe_origin, _ = anonymizer.anonymize(work.relative)
            target = staging / transcript_path_of(safe_origin)
            # Redaction can collapse distinct names. Never overwrite another
            # recording or publish a generation with ambiguous source paths.
            if target.exists():
                raise ValueError("redacted transcript path collision")
            stage = "speech"
            if status is not None:
                status.enter("speech_wait", speech_timeout)
            result = transcribe_source(work, snapshot, speech_root, options, limits, speech_timeout)
            if status is not None:
                status.enter("rendering", phase_timeout)
            stage = "transcript_redaction"
            segments, counts = redact_transcript(result.segments, anonymizer)
            stage = "rendering"
            document = render_transcript_document(
                title=safe_title,
                language=result.language,
                origin=safe_origin,
                audio_sha256=work.audio_sha256,
                segments=segments,
                backend=result.backend,
                model=result.model,
                options=dict(result.options),
                counts=counts,
            )
            # The full rendered document is the final redaction surface:
            # frontmatter, provenance, and every rendered entry must pass.
            stage = "document_redaction"
            output, _ = anonymizer.anonymize(document)
            revision = hashlib.sha256(output.encode("utf-8")).hexdigest()
            stage = "output_write"
            atomic_write(target, output)
            items.append(
                ManifestItem(
                    source_key=work.source_id,
                    source_path=source_path_of(generation_name, safe_origin),
                    wiki_path=wiki_path_of(work.source_id),
                    source_revision=revision,
                    frontmatter={
                        "source_adapter": SOURCE_NAME,
                        "audio_source_id": work.source_id,
                        "source_path": safe_origin,
                        "source_revision": revision,
                    },
                    claim={"audio_source_id": work.source_id},
                )
            )
            if previous_revisions.get(work.source_id) != revision:
                changed += 1
            stage = "quarantine_cleanup"
            with write_fence():
                (quarantine / f"{work.source_id}.error").unlink(missing_ok=True)
        except StateError:
            raise
        except (OSError, RuntimeError, ValueError) as error:
            if stage == "speech":
                recording_rejected = isinstance(error, LimitExceededError) or (
                    isinstance(error, SpeechProcessingError) and error.recording_rejected
                )
            else:
                # Value errors while transforming input can reject that source.
                # Errors from staging output or updating quarantine cannot.
                recording_rejected = isinstance(error, ValueError) and stage not in (
                    "output_write",
                    "quarantine_cleanup",
                )
            operational_failure |= not recording_rejected
            if status is not None:
                status.fail(blocking=not recording_rejected)
            failed += 1
            report_quarantine(
                quarantine, work.source_id, type(error).__name__, generation_name, fence=write_fence
            )
            reason = "detail_unavailable"
            if isinstance(error, SpeechTimeoutError):
                reason = "timeout"
            elif isinstance(error, OSError):
                reason = "filesystem"
            LOG.error(
                "Audio source %s was quarantined: stage=%s error_type=%s reason=%s"
                " generation=%s job=%s",
                work.source_id,
                stage,
                type(error).__name__,
                reason,
                generation_name,
                job_id or "unavailable",
            )
    if operational_failure:
        raise SourceOperationalError(failed)
    return items, changed, failed


def inventory_fingerprint(inventory: dict[str, str]) -> str:
    """Compare private upstream paths without publishing their original values."""
    encoded = json.dumps(inventory, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_generation_metadata(
    staging: Path,
    generation_name: str,
    fingerprint: str,
    inventory: dict[str, str],
    speech_identity: str,
) -> None:
    metadata = {
        "generation": generation_name,
        "created_at": int(time.time()),
        "redaction_fingerprint": fingerprint,
        "speech_identity": speech_identity,
        "inventory_fingerprint": inventory_fingerprint(inventory),
        "renderer_version": RENDERER_VERSION,
    }
    atomic_write(
        staging / GENERATION_METADATA_FILENAME,
        json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
    )


def report_quarantine(
    quarantine: Path,
    source_id: str,
    error_type: str,
    generation_name: str,
    *,
    fence: WriteFence = nullcontext,
) -> None:
    atomic_write(
        quarantine / f"{source_id}.error",
        f"source_key={source_id}\ngeneration={generation_name}\nerror_type={error_type}\n",
        fence=fence,
    )


def discard_generation(entry: Path) -> None:
    if entry.is_dir() and not entry.is_symlink():
        if entry.name.startswith(STAGING_PREFIX):
            # A preempted writer must detect even partial removal of its staging tree.
            (entry / STAGING_MARKER).unlink(missing_ok=True)
        shutil.rmtree(entry, ignore_errors=True)
    else:
        entry.unlink(missing_ok=True)


def prune_generations(generations: Path, keep: Path) -> None:
    for entry in sorted(generations.iterdir()):
        if entry == keep or entry.name == keep.name:
            continue
        discard_generation(entry)


@contextmanager
def publication_lock(sanitized: Path) -> Iterator[None]:
    """Serialize all audio publishers on the same filesystem, with or without SQLite."""
    sanitized.mkdir(parents=True, exist_ok=True)
    # Keep the inode stable for waiters and keep the lock outside the pruned tree.
    with (sanitized / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def refresh_mapping(mapping: Path, source_ids: dict[str, str]) -> None:
    current_ids = load_mapping(mapping)
    source_ids.clear()
    source_ids.update(current_ids)


def active_generation(sanitized: Path) -> Path | None:
    active = sanitized / ACTIVE_SYMLINK
    if not active.is_symlink():
        return None
    try:
        target = os.readlink(active)
    except OSError:
        return None
    return sanitized / target


def require_active_generation(sanitized: Path, expected: Path) -> None:
    if active_generation(sanitized) != expected or not expected.is_dir():
        raise RuntimeError("active audio generation changed before completion")


def swap_active(sanitized: Path, generation: Path) -> None:
    """Atomically point ``current`` at a complete generation."""
    active = sanitized / ACTIVE_SYMLINK
    if active.exists() and not active.is_symlink():
        raise ValueError(
            f"{ACTIVE_SYMLINK} inside the audio source directory is reserved "
            "for the active-generation symlink; remove or rename the existing entry"
        )
    temporary = sanitized / f".{ACTIVE_SYMLINK}.{os.urandom(8).hex()}"
    temporary.symlink_to(posixpath.join(GENERATIONS_DIRECTORY, generation.name))
    os.replace(temporary, active)


def read_active_revisions(sanitized: Path) -> dict[str, str]:
    """Revision map of the currently published generation, keyed by source ID."""
    try:
        payload = json.loads((sanitized / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {}
    revisions: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        source_key = item.get("source_key")
        revision = item.get("source_revision")
        if isinstance(source_key, str) and isinstance(revision, str):
            revisions[source_key] = revision
    return revisions


def revocations(
    items: list[ManifestItem],
    previous_revisions: dict[str, str],
    sanitized: Path,
) -> list[dict[str, Any]]:
    """Retain removal tombstones until their sources become live again."""
    published = set(previous_revisions)
    try:
        payload = json.loads((sanitized / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    previous_revoked = payload.get("revoked", []) if isinstance(payload, dict) else []
    if isinstance(previous_revoked, list):
        published.update(
            entry["source_key"]
            for entry in previous_revoked
            if isinstance(entry, dict) and isinstance(entry.get("source_key"), str)
        )
    live = {item.source_key for item in items}
    return [
        {"source_key": source_id, "claim": {"audio_source_id": source_id}}
        for source_id in sorted(published - live)
    ]


def publish_generation(
    snapshot: Path,
    sanitized: Path,
    quarantine: Path,
    mapping: Path,
    speech_root: Path,
    anonymizer: TargetedAnonymizer,
    options: TranscriptionOptions,
    inventory: dict[str, str],
    source_ids: dict[str, str],
    limits: TranscriptionLimits,
    speech_timeout: int,
    *,
    job_id: str | None = None,
    status: Liveness | None = None,
    phase_timeout: int = 600,
    write_fence: WriteFence | None = None,
    on_publish: Callable[[Path], None] | None = None,
) -> tuple[int, int]:
    """Build a complete generation and publish it in one atomic step."""
    speech_identity = requested_options_identity(options, speech_root)
    generations = sanitized / GENERATIONS_DIRECTORY
    staging = generations / f"{STAGING_PREFIX}{os.urandom(8).hex()}"
    generation = generations / new_generation_id()
    marker = staging / STAGING_MARKER

    def fence() -> AbstractContextManager[None]:
        return publication_lock(sanitized) if write_fence is None else write_fence()

    @contextmanager
    def staging_fence() -> Iterator[None]:
        with fence():
            if not marker.is_file():
                raise StateError("audio generation staging was superseded")
            yield

    with fence():
        generations.mkdir(parents=True, exist_ok=True)
        quarantine.mkdir(parents=True, exist_ok=True)
        for entry in sorted(generations.glob(f"{STAGING_PREFIX}*")):
            discard_generation(entry)
            LOG.warning("Discarded abandoned generation staging %s", entry.name)
        refresh_mapping(mapping, source_ids)
        previous_revisions = read_active_revisions(sanitized)
        for report in sorted(quarantine.rglob("*.error")):
            report.unlink(missing_ok=True)
        staging.mkdir()
        marker.touch()

    try:
        items, changed, failed = sanitize_into_generation(
            snapshot,
            staging,
            generation.name,
            anonymizer,
            speech_root,
            options,
            inventory,
            source_ids,
            mapping,
            limits,
            previous_revisions,
            quarantine,
            speech_timeout,
            job_id=job_id,
            status=status,
            phase_timeout=phase_timeout,
            write_fence=staging_fence,
        )
        if status is not None:
            status.enter("publication", phase_timeout)
        write_generation_metadata(
            staging,
            generation.name,
            anonymizer.fingerprint,
            inventory,
            speech_identity,
        )
        if failed:
            # A generation is all-or-nothing: the last successful generation
            # and its manifest remain active, the rejection is reported
            # content-free, and retry backoff applies.
            shutil.rmtree(staging, ignore_errors=True)
            return 0, failed
        with staging_fence():
            if requested_options_identity(options, speech_root) != speech_identity:
                raise RuntimeError("speech worker changed during publication; retry the cycle")
            previous = active_generation(sanitized)
            marker.unlink()
            staging.rename(generation)
            swap_active(sanitized, generation)
            try:
                write_manifest(
                    sanitized / MANIFEST_FILENAME,
                    build_manifest(
                        SOURCE_NAME,
                        items,
                        revoked=revocations(items, previous_revisions, sanitized),
                        errors=[],
                        wiki_root=WIKI_ROOT,
                    ),
                )
            except BaseException:
                # Roll back before releasing the fence to a competing publisher.
                if previous is not None and previous.is_dir():
                    swap_active(sanitized, previous)
                else:
                    (sanitized / ACTIVE_SYMLINK).unlink(missing_ok=True)
                shutil.rmtree(generation, ignore_errors=True)
                raise
            prune_generations(generations, generation)
            if on_publish is not None:
                on_publish(generation)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return changed, failed


def cycle_idempotency_key(
    fingerprint: str,
    inventory: dict[str, str],
    speech_identity: str,
) -> str:
    """Stable identity of a cycle: upstream revisions, redactions, speech config."""
    encoded = json.dumps(
        {
            "fingerprint": fingerprint,
            "inventory": inventory,
            "speech": speech_identity,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return f"audio-generation:{hashlib.sha256(encoded).hexdigest()}"


def matching_generation(
    sanitized: Path,
    anonymizer: TargetedAnonymizer,
    inventory: dict[str, str],
    speech_identity: str,
) -> Path | None:
    """Return the active generation if it already publishes this exact cycle."""
    generation = active_generation(sanitized)
    if generation is None:
        return None
    try:
        metadata = json.loads(
            (generation / GENERATION_METADATA_FILENAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if (
        metadata.get("redaction_fingerprint") != anonymizer.fingerprint
        or metadata.get("speech_identity") != speech_identity
        or metadata.get("inventory_fingerprint") != inventory_fingerprint(inventory)
        or metadata.get("renderer_version") != RENDERER_VERSION
    ):
        return None
    try:
        payload = json.loads((sanitized / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if payload.get("source") != SOURCE_NAME or payload.get("wiki_root") != WIKI_ROOT:
        return None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    files = {
        path.relative_to(generation).as_posix(): file_revision(str(path))
        for path in generation.rglob("*")
        if path.is_file() and path != generation / GENERATION_METADATA_FILENAME
    }
    if len(items) != len(files):
        return None
    parsed: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        source_key = item.get("source_key")
        if not isinstance(source_key, str) or not source_key or source_key in parsed:
            return None
        frontmatter = item.get("frontmatter")
        if not isinstance(frontmatter, dict):
            return None
        try:
            origin = check_relative_path(frontmatter.get("source_path"))
            relative = transcript_path_of(origin)
        except ValueError:
            return None
        if relative not in files:
            return None
        if item.get("source_path") != source_path_of(generation.name, origin):
            return None
        if item.get("source_revision") != files[relative]:
            return None
        parsed[relative] = files[relative]
    return generation if parsed == files else None


def record_generation(
    store: StateStore,
    sanitized: Path,
    generation: Path,
    fingerprint: str,
    *,
    lease_id: str,
    now: int | None,
) -> None:
    manifest = (sanitized / MANIFEST_FILENAME).read_bytes()
    payload = json.loads(manifest)
    items = payload.get("items") if isinstance(payload, dict) else None
    item_count = len(items) if isinstance(items, list) else 0
    manifest_revision = hashlib.sha256(manifest).hexdigest()
    store.record_source_generation(
        SOURCE_NAME,
        generation.name,
        manifest_revision=manifest_revision,
        item_count=item_count,
        redaction_fingerprint=fingerprint,
        now=now,
        lease_id=lease_id,
    )


def publish_with_heartbeat(
    work: Callable[[WriteFence], tuple[int, int]],
    store: StateStore,
    lease_id: str,
    lease_seconds: int,
    *,
    sanitized: Path,
    clock: Callable[[], int],
    status: Liveness | None = None,
) -> tuple[int, int]:
    """Run the publication while continuously renewing the job's lease."""
    outcome: dict[str, Any] = {}
    finished = threading.Event()
    renewed = threading.Event()
    renewed.set()

    def target() -> None:
        try:
            with closing(store.connect()) as writer:

                @contextmanager
                def fence() -> Iterator[None]:
                    # Do not hold SQLite while waiting for a stateless publisher.
                    with publication_lock(sanitized), writer.lease_fence(lease_id, clock=clock):
                        if not renewed.is_set():
                            raise StateError(f"audio ingest lease {lease_id} lost")
                        yield

                outcome["result"] = work(fence)
        except BaseException as error:  # re-raised on the caller's thread
            outcome["error"] = error
        finally:
            finished.set()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    while not finished.wait(max(lease_seconds // 3, 1)):
        try:
            store.heartbeat(lease_id, lease_seconds=lease_seconds, clock=clock)
        except (sqlite3.Error, StateError, ValueError):
            renewed.clear()
            if status is not None:
                status.fail()
            LOG.exception("Could not renew the audio ingest lease %s", lease_id)
            break
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    result = outcome["result"]
    assert isinstance(result, tuple)
    return result


def obsolete_jobs(store: StateStore, current_job_id: str) -> Iterator[Job]:
    for pending in store.pending_jobs("ingest"):
        if pending.id != current_job_id and pending.payload.get("provider") == SOURCE_NAME:
            yield pending


def supersede_lost_inputs(
    store: StateStore, current_job_id: str, *, lease_id: str, now: int | None
) -> None:
    for pending in obsolete_jobs(store, current_job_id):
        store.supersede(pending.id, now=now, lease_id=lease_id)
        LOG.info(
            "Superseded audio ingest job %s: its upstream inventory no longer exists", pending.id
        )


def is_recording_quarantine(error: str | None) -> bool:
    return error is not None and re.fullmatch(r"quarantined:[1-9][0-9]*", error) is not None


def is_publication_error(error: str | None) -> bool:
    return error is not None and error.startswith(PUBLICATION_ERROR_PREFIX)


def is_job_blocking(error: str | None) -> bool:
    # Publication failures are evaluated separately against later provider success.
    return not (is_recording_quarantine(error) or is_publication_error(error))


def process_cycle(
    snapshot: Path,
    sanitized: Path,
    quarantine: Path,
    mapping: Path,
    speech_root: Path,
    anonymizer: TargetedAnonymizer,
    options: TranscriptionOptions,
    source_ids: dict[str, str],
    limits: TranscriptionLimits,
    speech_timeout: int,
    store: StateStore | None,
    *,
    interval: int,
    now: int | None = None,
    status: Liveness | None = None,
    phase_timeout: int = 600,
) -> tuple[int, int, bool]:
    """Run one ingest cycle as a durable, idempotent job.

    Returns ``(changed, failed, degraded)``; behavior mirrors the WebDAV
    plugin's durable model: accepted work keyed by inventory plus redaction
    fingerprint plus speech identity, backoff on failure, lease fencing,
    and degraded stateless publication when the store is unavailable.
    """

    def clock() -> int:
        return int(time.time()) if now is None else now

    if status is not None:
        status.enter("inventory", phase_timeout)
    inventory = audio_inventory(
        snapshot,
        limits,
        progress=(lambda: status.enter("inventory", phase_timeout)) if status is not None else None,
    )
    speech_identity = requested_options_identity(options, speech_root)

    def publish_without_store(*, degraded: bool) -> tuple[int, int, bool]:
        changed, failed = publish_generation(
            snapshot,
            sanitized,
            quarantine,
            mapping,
            speech_root,
            anonymizer,
            options,
            inventory,
            source_ids,
            limits,
            speech_timeout,
            status=status,
            phase_timeout=phase_timeout,
        )
        return changed, failed, degraded

    if store is None:
        return publish_without_store(degraded=False)
    key = cycle_idempotency_key(anonymizer.fingerprint, inventory, speech_identity)
    lease_seconds = max(interval * 2, 300)
    published: tuple[int, int] | None = None
    lease_acquired = False
    try:
        store.expire_leases(now=clock())
        job, _ = store.enqueue(
            "ingest",
            {"provider": SOURCE_NAME, "upstream_files": len(inventory)},
            idempotency_key=key,
            now=clock(),
        )
        succeeded_matches = False
        if job.state == JOB_SUCCEEDED:
            with publication_lock(sanitized):
                succeeded_matches = (
                    matching_generation(sanitized, anonymizer, inventory, speech_identity)
                    is not None
                )
        unresolved = store.unresolved_ingest_failures(
            SOURCE_NAME, error_prefix=PUBLICATION_ERROR_PREFIX
        )
        if unresolved and status is not None:
            status.fail(current_cycle=False)
        # Idle cycles may skip acquiring a lease only if there is no state to update.
        if not unresolved and succeeded_matches and not any(obsolete_jobs(store, job.id)):
            LOG.info(
                "Upstream and speech results unchanged; keeping generation %s",
                (job.result or {}).get("generation"),
            )
            return 0, 0, False
        if job.state in (JOB_DEAD, JOB_SUCCEEDED, JOB_SUPERSEDED):
            if job.state == JOB_DEAD:
                LOG.error(
                    "Audio ingest job %s is dead after repeated failures;"
                    " attempts=%s; detailed failure cause is unavailable in job state."
                    " Inspect private audio quarantine reports and speech-worker diagnostics"
                    " (see docs/audio.md); the active generation is unchanged",
                    job.id,
                    job.attempts,
                )
                if status is not None:
                    status.fail(blocking=bool(unresolved) or is_job_blocking(job.last_error))
                return 0, 1, False
            job = store.rearm(job.id, now=clock(), preserve_error=job.id in unresolved)
        lease = store.claim(
            job.id,
            holder=f"{socket.gethostname()}:{os.getpid()}",
            lease_seconds=lease_seconds,
            now=now,
            exclusive_provider=SOURCE_NAME,
        )
        if lease is None:
            LOG.info(
                "Audio ingest job %s is not claimable yet; keeping the active generation", job.id
            )
            if status is not None:
                status.fail(blocking=bool(unresolved) or is_job_blocking(job.last_error))
            return 0, 1, False
        lease_acquired = True
        supersede_lost_inputs(store, job.id, lease_id=lease.id, now=now)
        unresolved = store.unresolved_ingest_failures(
            SOURCE_NAME, error_prefix=PUBLICATION_ERROR_PREFIX
        )
        if unresolved and status is not None:
            status.fail(current_cycle=False)
        # A match for another job is not proof of recovery from a later fault.
        existing = None
        if not (unresolved - {job.id}):
            with publication_lock(sanitized):
                existing = matching_generation(sanitized, anonymizer, inventory, speech_identity)
        generation = existing

        def remember_generation(path: Path) -> None:
            nonlocal generation
            generation = path

        def run_publish(write_fence: WriteFence) -> tuple[int, int]:
            nonlocal published
            changed, failed = 0, 0
            if existing is None:
                changed, failed = publish_generation(
                    snapshot,
                    sanitized,
                    quarantine,
                    mapping,
                    speech_root,
                    anonymizer,
                    options,
                    inventory,
                    source_ids,
                    limits,
                    speech_timeout,
                    job_id=job.id,
                    status=status,
                    phase_timeout=phase_timeout,
                    write_fence=write_fence,
                    on_publish=remember_generation,
                )
            if failed and status is not None and status.cycle_blocked():
                raise SourceOperationalError(failed)
            published = (changed, failed)
            if generation is not None:
                with write_fence():
                    require_active_generation(sanitized, generation)
                    if existing is not None and job.id in unresolved:
                        prune_generations(sanitized / GENERATIONS_DIRECTORY, generation)
                    # Verify the mapping write even on recovery. Refresh under
                    # the same lock as replacement so new stateless IDs survive.
                    refresh_mapping(mapping, source_ids)
                    save_mapping(mapping, source_ids)
            return changed, failed

        try:
            changed, failed = publish_with_heartbeat(
                run_publish,
                store,
                lease.id,
                lease_seconds,
                sanitized=sanitized,
                clock=clock,
                status=status,
            )
        except StateError:
            raise
        except Exception as error:
            store.fail(lease.id, error=f"{PUBLICATION_ERROR_PREFIX}{type(error).__name__}", now=now)
            raise
        if failed:
            # A retry that still can't publish has not verified recovery
            # from an earlier operational failure on these same inputs.
            last_error = job.last_error
            if (
                last_error is None
                or is_recording_quarantine(last_error)
                or (is_publication_error(last_error) and job.id not in unresolved)
            ):
                last_error = f"quarantined:{failed}"
            if status is not None and (unresolved or not is_recording_quarantine(last_error)):
                status.fail()
            store.fail(lease.id, error=last_error, now=now)
            return changed, failed, False
        assert generation is not None
        with publication_lock(sanitized):
            require_active_generation(sanitized, generation)
            record_generation(
                store, sanitized, generation, anonymizer.fingerprint, lease_id=lease.id, now=now
            )
            store.complete(
                lease.id, result={"generation": generation.name, "changed": changed}, now=now
            )
        return changed, failed, False
    except sqlite3.Error:
        # A cycle that acquired a lease must never resume work outside it.
        LOG.exception("Durable audio ingest state is unavailable")
        if status is not None:
            status.fail()
        if published is not None:
            changed, failed = published
            return changed, failed, True
        if lease_acquired:
            raise
        return publish_without_store(degraded=True)


def install_stop_handler() -> threading.Event:
    stop_event = threading.Event()

    def stop(_signum: Any, _frame: Any) -> None:
        stop_event.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    return stop_event


def restore_current_failure(
    store: StateStore,
    environment: Settings,
    anonymizer: TargetedAnonymizer,
    options: TranscriptionOptions,
    limits: TranscriptionLimits,
    status: Liveness,
) -> None:
    """Restore unresolved provider-wide publication faults and current job failures."""
    if store.unresolved_ingest_failures(SOURCE_NAME, error_prefix=PUBLICATION_ERROR_PREFIX):
        status.fail(current_cycle=False)
        return
    metrics = store.metrics()
    if not metrics["failed_jobs"] and not metrics["jobs"]["leased"]:
        # Fresh installs need not hash their backlog before becoming ready.
        return
    status.enter("inventory", environment.phase_timeout)
    inventory = audio_inventory(
        environment.incoming,
        limits,
        progress=lambda: status.enter("inventory", environment.phase_timeout),
    )
    key = cycle_idempotency_key(
        anonymizer.fingerprint,
        inventory,
        requested_options_identity(options, environment.speech_root),
    )
    job = store.job_by_idempotency_key(key)
    if job is not None and (
        job.state == JOB_DEAD
        or (job.state not in (JOB_SUCCEEDED, JOB_SUPERSEDED) and job.last_error is not None)
    ):
        status.fail(blocking=is_job_blocking(job.last_error), current_cycle=False)


def run(once: bool) -> None:
    environment = Settings.from_env()
    incoming, sanitized, quarantine, mapping, interval, redactions, health_path = (
        environment.incoming,
        environment.sanitized,
        environment.quarantine,
        environment.mapping,
        environment.interval,
        environment.redactions,
        environment.health_path,
    )
    stop_event = install_stop_handler()
    status = Liveness(health_path)
    incoming.mkdir(parents=True, exist_ok=True)
    store: StateStore | None = None
    try:
        while not stop_event.is_set():
            failed = 0
            degraded = False
            store_failed = False
            if environment.state_path is not None and store is None:
                try:
                    store = StateStore.open(environment.state_path)
                except (sqlite3.Error, OSError):
                    LOG.exception("Durable ingest state is unavailable; continuing without state")
                    store_failed = True
            operation = "startup checks"
            try:
                status.enter("initializing", environment.phase_timeout)
                if store_failed:
                    status.fail()
                # The redaction configuration is reloaded every cycle so a
                # changed redactions file regenerates every publication.
                anonymizer = TargetedAnonymizer.from_file(redactions)
                options = speech_options()
                limits = speech_limits()
                wait_for_worker(environment.speech_root)
                requested_options_identity(options, environment.speech_root)
                operation = "source mapping read"
                source_ids = load_mapping(mapping)
                operation = "startup checks"
                if store is not None:
                    try:
                        restore_current_failure(
                            store, environment, anonymizer, options, limits, status
                        )
                    except sqlite3.Error:
                        status.fail()
                        store_failed = True
                        LOG.error("Durable ingest failure status is unavailable")
                status.enter("initializing", environment.phase_timeout)
                probe(os.environ["WEBDAV_PATH"])
                operation = "synchronization"
                status.enter("synchronizing", environment.sync_timeout, ready=not store_failed)
                synchronize(
                    incoming,
                    os.environ["WEBDAV_PATH"],
                    timeout_seconds=environment.sync_timeout,
                    limits=limits,
                )
                operation = "processing"
                changed, failed, degraded = process_cycle(
                    incoming,
                    sanitized,
                    quarantine,
                    mapping,
                    environment.speech_root,
                    anonymizer,
                    options,
                    source_ids,
                    limits,
                    environment.speech_timeout,
                    store,
                    interval=interval,
                    status=status,
                    phase_timeout=environment.phase_timeout,
                )
                LOG.info(
                    "Audio synchronization complete: %s changed, %s quarantined", changed, failed
                )
            except KeyError as error:
                failed = 1
                status.fail()
                LOG.exception("Audio configuration is incomplete: %s is missing", error)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                # rclone already retried internally; keep the daemon alive and
                # retry on the next synchronization interval.
                failed = 1
                status.fail()
                LOG.error("rclone operation failed: %s", type(error).__name__)
            except SourceOperationalError as error:
                # Per-source diagnostics and the durable failure were already recorded.
                failed = error.failed
                status.fail()
            except (OSError, RuntimeError, ValueError) as error:
                failed = 1
                status.fail()
                LOG.error("Audio %s failed: %s", operation, type(error).__name__)
            metrics = None
            if store is not None:
                try:
                    metrics = store.metrics()
                except sqlite3.Error:
                    LOG.exception("Durable ingest state metrics are unavailable")
                    degraded = True
            if degraded or store_failed:
                # A cycle without durable coordination is a real failure.
                status.fail()
            status.metrics = metrics
            status.finish(failed, interval + 120)
            if once:
                if status.failed:
                    raise SystemExit(1)
                return
            if stop_event.wait(interval):
                break
    finally:
        status.close()
        if store is not None:
            store.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Synchronize, transcribe, and publish WebDAV audio sources"
    )
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.once)


if __name__ == "__main__":
    main()
