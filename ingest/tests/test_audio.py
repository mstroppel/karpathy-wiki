"""Audio ingest tests: redaction, identity, publication, durable cycles.

A scripted speech backend runs inside an in-process fake worker, so the
provider/worker handoff, cache replay, and limits are all exercised
deterministically without codecs or model downloads.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

from karpathy_wiki_ingest.manifest import validate_manifest
from karpathy_wiki_ingest.shared import TargetedAnonymizer
from karpathy_wiki_ingest.state import JOB_SUCCEEDED, Job, StateError, StateStore
from karpathy_wiki_ingest_audio import Settings
from karpathy_wiki_ingest_audio.identity import load_mapping, resolve_identity
from karpathy_wiki_ingest_audio.publisher import (
    ACTIVE_SYMLINK,
    SOURCE_NAME,
    audio_inventory,
    cycle_idempotency_key,
    process_cycle,
    title_of,
)
from karpathy_wiki_ingest_audio.redaction import redact_transcript, segment_texts
from karpathy_wiki_ingest_audio.render import format_timestamp, sanitize_title
from karpathy_wiki_speech import worker as speech_worker
from karpathy_wiki_speech.backends import FakeBackend
from karpathy_wiki_speech.types import (
    DEFAULT_LIMITS,
    DecodedAudio,
    LimitExceededError,
    Segment,
    TranscriptionLimits,
    TranscriptionOptions,
    TranscriptionResult,
)

ANONYMIZER_CONFIGURATION = {"people": [{"replacement": "[ICH]", "values": ["Max Mustermann"]}]}

DEFAULT_RECORDING = b"fake-pcm-audio"


def anonymizer() -> TargetedAnonymizer:
    return TargetedAnonymizer.from_config(ANONYMIZER_CONFIGURATION)


def audio_digest(payload: bytes = DEFAULT_RECORDING) -> str:
    return hashlib.sha256(payload).hexdigest()


def decoded(duration_seconds: float = 2.0, input_bytes: int = 128) -> DecodedAudio:
    return DecodedAudio(
        duration_seconds=duration_seconds, input_bytes=input_bytes, format_name="mp3"
    )


def write_recording(incoming: Path, relative: str, payload: bytes = DEFAULT_RECORDING) -> None:
    path = incoming / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


class ScriptedBackend:
    """Deterministic backend whose segments are configured per file stem."""

    def __init__(self, transcripts: dict[str, list[Segment]] | None = None) -> None:
        self.transcripts: dict[str, list[Segment]] = dict(transcripts or {})

    def describe(self, options: TranscriptionOptions) -> dict[str, object]:
        return {
            "backend": "scripted",
            "model": "scripted-1",
            "options": describe_options(options),
        }

    def transcribe(
        self, path: str, audio: DecodedAudio, options: TranscriptionOptions
    ) -> TranscriptionResult:
        stem = Path(path).stem
        base = self.transcripts.get(
            stem, [Segment(0, int(audio.duration_seconds * 1000), f"{stem} Talking Point")]
        )
        segments = [
            Segment(
                start_ms=base[index].start_ms,
                end_ms=base[index].end_ms,
                text=base[index].text,
                # Anonymous speaker turns only when diarization is requested.
                speaker_id=index % 2 if options.diarize else base[index].speaker_id,
            )
            for index in range(len(base))
        ]
        return TranscriptionResult(
            segments=segments,
            language=options.language or "de",
            backend="scripted",
            model="scripted-1",
            options=describe_options(options),
        )


def describe_options(options: TranscriptionOptions) -> dict[str, object]:
    return {
        "language": options.language,
        "model": options.model,
        "compute_type": options.compute_type,
        "device": options.device,
        "diarize": options.diarize,
    }


class RedactionTests(unittest.TestCase):
    def test_structured_name_overlap_is_replaced_once(self):
        target = TargetedAnonymizer.from_config(
            {"people": [{"first_name": "Anton", "last_name": "Hotz", "replacement": "[PERSON_1]"}]}
        )
        segments, counts = redact_transcript(
            [Segment(0, 1000, "Anton"), Segment(1000, 2000, "Hotz")], target
        )
        expected, expected_counts = target.anonymize("Anton Hotz")
        self.assertEqual([s.text for s in segments], [expected, ""])
        self.assertEqual(counts, expected_counts)

    def test_multiple_matches_in_one_segment_keep_each_replacement(self):
        redacted, counts = self.redact([Segment(0, 1000, "Max Mustermann und Max Mustermann")])
        self.assertEqual(redacted[0].text, "[ICH] und [ICH]")
        self.assertEqual(counts, {"PERSON": 2})

    def test_literal_takes_precedence_over_overlapping_phone(self):
        target = TargetedAnonymizer.from_config(
            {
                "people": [{"replacement": "[CONTACT]", "values": ["Call 0170 1234567"]}],
                "phones": [{"replacement": "[PHONE]", "values": ["0170 1234567"]}],
            }
        )
        redacted, counts = redact_transcript(
            [Segment(0, 1000, "Call 0170"), Segment(1000, 2000, "1234567")], target
        )
        self.assertEqual([s.text for s in redacted], ["[CONTACT]", ""])
        self.assertEqual(counts, {"PERSON": 1})

    def redact(self, segments, anonymizer_instance=None):
        return redact_transcript(segments, anonymizer_instance or anonymizer())

    def test_literal_inside_one_segment_is_replaced_with_timing_kept(self):
        segments = [Segment(0, 4000, "Hallo Max Mustermann")]
        redacted, counts = self.redact(segments)
        self.assertEqual(redacted[0].text, "Hallo [ICH]")
        self.assertEqual((redacted[0].start_ms, redacted[0].end_ms), (0, 4000))
        self.assertEqual(counts, {"PERSON": 1})

    def test_multiword_literal_split_across_segments_is_removed_once(self):
        segments = [
            Segment(0, 2000, "Ich treffe Max"),
            Segment(2000, 4000, "Mustermann im Büro"),
        ]
        redacted, counts = self.redact(segments)
        self.assertEqual([segment.start_ms for segment in redacted], [0, 2000])
        self.assertEqual([segment.end_ms for segment in redacted], [2000, 4000])
        self.assertEqual(" ".join(segment_texts(redacted)), "Ich treffe [ICH] im Büro")
        self.assertEqual(counts, {"PERSON": 1})

    def test_phone_split_across_segments_is_replaced_once(self):
        target = TargetedAnonymizer.from_config(
            {"phones": [{"replacement": "[TELEFON]", "values": ["+49 170 1234567"]}]}
        )
        segments = [
            Segment(0, 2000, "Ruf mich unter 0170 / 123"),
            Segment(2000, 4000, "45 67 an"),
        ]
        redacted, _ = redact_transcript(segments, target)
        joined = " ".join(" ".join(text.split()) for text in segment_texts(redacted))
        self.assertNotIn("0170", joined)
        self.assertNotIn("123", joined)
        self.assertIn("[TELEFON]", joined)
        self.assertEqual(joined.count("[TELEFON]"), 1)

    def test_transcript_without_configured_literals_stays_untouched(self):
        segments = [Segment(0, 2000, "unchanged text")]
        redacted, counts = self.redact(segments)
        self.assertEqual(redacted[0].text, "unchanged text")
        self.assertEqual(counts, {})

    def test_repeated_literal_is_replaced_in_every_segment(self):
        segments = [
            Segment(0, 2000, "Max Mustermann sagt"),
            Segment(2000, 4000, "und Max Mustermann wieder"),
        ]
        redacted, counts = self.redact(segments)
        self.assertEqual(redacted[0].text, "[ICH] sagt")
        self.assertEqual(redacted[1].text, "und [ICH] wieder")
        self.assertEqual(counts, {"PERSON": 2})

    def test_literal_spanning_three_segments_has_all_parts_removed(self):
        segments = [
            Segment(0, 1000, "Antwort von"),
            Segment(1000, 2000, "Max"),
            Segment(2000, 3000, "Mustermann"),
        ]
        redacted, counts = self.redact(segments)
        self.assertEqual([text for text in segment_texts(redacted)], ["Antwort von", "[ICH]", ""])
        # Timings of fully covered segments are preserved (no duplication).
        self.assertEqual(
            [(segment.start_ms, segment.end_ms, segment.speaker_id) for segment in segments],
            [(0, 1000, None), (1000, 2000, None), (2000, 3000, None)],
        )
        self.assertEqual(counts, {"PERSON": 1})


class RenderTests(unittest.TestCase):
    def test_format_timestamp_zero_and_larger(self):
        self.assertEqual(format_timestamp(0), "00:00:00")
        self.assertEqual(format_timestamp(83000), "00:01:23")
        self.assertEqual(format_timestamp(3661000), "01:01:01")

    def test_title_is_collapsed_length_capped_and_extension_free(self):
        self.assertEqual(sanitize_title("  a   b\n c ", "Fehl"), "a b c")
        self.assertEqual(sanitize_title("   ", "Fehl"), "Fehl")
        self.assertEqual(len(sanitize_title("x" * 500, "Fehl")), 120)
        self.assertEqual(title_of("Meetings/meeting-notes.mp3"), "meeting-notes")


class WorkerCacheTests(unittest.TestCase):
    """The fake worker: replay, worker identity, and content-free failures."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def run_worker(self, transcripts: dict[str, list[Segment]] | None = None):
        backend = ScriptedBackend(transcripts)
        pipeline = TranscriptionOptions(model="scripted-1")
        tag = speech_worker.worker_identity(backend, pipeline)
        return speech_worker.run_cycle(
            self.root, backend, pipeline, tag, DEFAULT_LIMITS, decode=False
        )

    def queue_request(self, payload: bytes = DEFAULT_RECORDING) -> str:
        from karpathy_wiki_speech.cache import options_key, request_id, request_path

        digest = hashlib.sha256(payload).hexdigest()
        options = {"language": None, "diarize": False}
        key = options_key(options)
        identifier = request_id(digest, key)
        staging = self.root / "recordings" / digest[:2]
        staging.mkdir(parents=True, exist_ok=True)
        (staging / f"{digest}.mp3").write_bytes(payload)
        (self.root / "requests").mkdir(parents=True, exist_ok=True)
        atomic_request = request_path(self.root, identifier)
        atomic_request.write_text(
            json.dumps(
                {
                    "audio": f"recordings/{digest[:2]}/{digest}.mp3",
                    "audio_sha256": digest,
                    "options": options,
                }
            ),
            encoding="utf-8",
        )
        return identifier

    def test_completed_request_lands_in_the_cache_and_request_is_removed(self):
        identifier = self.queue_request()
        digest = audio_digest()
        transcripts = {
            digest: [
                Segment(0, 1000, "Ich treffe Max"),
                Segment(1000, 2000, "Mustermann im Büro"),
            ]
        }
        completed, failed = self.run_worker(transcripts)
        self.assertEqual((completed, failed), (1, 0))
        self.assertFalse((self.root / "requests" / f"{identifier}.json").exists())
        from karpathy_wiki_ingest_audio.speech_client import load_result

        result = load_result(self.root, digest, TranscriptionOptions())
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.backend, "scripted")
        self.assertIn("Max", result.segments[0].text)

    def test_worker_runs_without_ingest_core_installed(self):
        self.queue_request()
        source = Path(speech_worker.__file__).resolve().parents[1]
        script = (
            "import sys, runpy; "
            f"sys.path.insert(0, {str(source)!r}); "
            "sys.argv = ['karpathy_wiki_speech', '--once']; "
            "runpy.run_module('karpathy_wiki_speech', run_name='__main__')"
        )
        subprocess.run(
            [sys.executable, "-I", "-S", "-c", script],
            env={**os.environ, "SPEECH_ROOT": str(self.root), "SPEECH_BACKEND": "fake"},
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(json.loads((self.root / "worker-health.json").read_text())["failed"], 0)
        self.assertTrue(list((self.root / "cache").glob("*.results.json")))

    def test_second_cycle_replays_from_cache(self):
        digest = audio_digest()
        transcripts = {digest: [Segment(0, 1000, "One"), Segment(1000, 2000, "Two")]}
        self.queue_request()
        self.run_worker(transcripts)
        identifier = self.queue_request()
        completed, failed = self.run_worker(transcripts)
        self.assertEqual((completed, failed), (1, 0))
        self.assertFalse((self.root / "requests" / f"{identifier}.json").exists())

    def test_empty_transcript_completes_provider_handoff(self):
        from karpathy_wiki_ingest_audio.speech_client import await_result

        self.queue_request()
        self.assertEqual(self.run_worker({audio_digest(): []}), (1, 0))
        result = await_result(self.root, audio_digest(), TranscriptionOptions(), 0)
        self.assertEqual(result.segments, [])

    def test_provider_reuses_cache_after_idle_worker_configuration_change(self):
        from karpathy_wiki_ingest_audio.speech_client import ensure_requested, load_result

        identifier = self.queue_request()
        self.run_worker()
        original = load_result(self.root, audio_digest(), TranscriptionOptions())
        backend = ScriptedBackend()
        pipeline = TranscriptionOptions(model="changed")
        tag = speech_worker.worker_identity(backend, pipeline)
        speech_worker.run_cycle(self.root, backend, pipeline, tag, DEFAULT_LIMITS, decode=False)
        self.assertIsNotNone(original)
        self.assertEqual(load_result(self.root, audio_digest(), TranscriptionOptions()), original)
        ensure_requested(
            self.root,
            audio_digest(),
            TranscriptionOptions(),
            f"recordings/{audio_digest()[:2]}/{audio_digest()}.mp3",
        )
        self.assertFalse((self.root / "requests" / f"{identifier}.json").exists())

    def test_worker_failure_report_is_content_free(self):
        identifier = self.queue_request()
        tiny = TranscriptionLimits(
            max_bytes=4,
            max_duration_seconds=60,
            allowed_extensions=DEFAULT_LIMITS.allowed_extensions,
        )
        backend = ScriptedBackend()
        pipeline = TranscriptionOptions(model="scripted-1")
        tag = speech_worker.worker_identity(backend, pipeline)
        completed, failed = speech_worker.run_cycle(
            self.root, backend, pipeline, tag, tiny, decode=False
        )
        self.assertEqual((completed, failed), (0, 1))
        from karpathy_wiki_ingest_audio.speech_client import load_failure

        failure = load_failure(self.root, audio_digest(), TranscriptionOptions())
        self.assertEqual(failure, "speech:processing:LimitExceededError")
        self.assertFalse((self.root / "requests" / f"{identifier}.json").exists())

    def test_audio_paths_are_opt_in_and_escaped(self):
        self.addCleanup(speech_worker.LOG.setLevel, speech_worker.LOG.level)
        reference = "recordings/private\nmeeting.mp3"
        with mock.patch.dict(os.environ, {"SPEECH_LOG_LEVEL": "INFO"}):
            speech_worker.configure_logging()
            self.assertEqual(speech_worker.audio_log_context(self.root, reference), "")
        with mock.patch.dict(os.environ, {"SPEECH_LOG_LEVEL": "DEBUG"}):
            speech_worker.configure_logging()
            context = speech_worker.audio_log_context(self.root, reference)
        self.assertIn("private\\nmeeting.mp3", context)
        self.assertNotIn("\n", context)

    def test_transcription_logs_staged_path_only_when_enabled(self):
        for enabled in ("INFO", "DEBUG"):
            with self.subTest(enabled=enabled):
                payload = f"synthetic {enabled}".encode()
                self.queue_request(payload)
                digest = audio_digest(payload)
                path = str(self.root / "recordings" / digest[:2] / f"{digest}.mp3")
                with (
                    mock.patch.dict(os.environ, {"SPEECH_LOG_LEVEL": enabled}),
                    self.assertLogs(speech_worker.LOG, level="INFO") as logs,
                ):
                    speech_worker.configure_logging()
                    speech_worker.run_cycle(
                        self.root,
                        ScriptedBackend(),
                        TranscriptionOptions(),
                        enabled,
                        DEFAULT_LIMITS,
                        decode=False,
                    )
                output = "\n".join(logs.output)
                self.assertIn("transcribing", output)
                self.assertEqual(path in output, enabled == "DEBUG")

    def test_debug_failure_logs_path_but_keeps_failure_report_content_free(self):
        self.queue_request()
        with (
            mock.patch.dict(os.environ, {"SPEECH_LOG_LEVEL": "DEBUG"}),
            mock.patch.object(
                ScriptedBackend, "transcribe", side_effect=RuntimeError("private text")
            ),
            self.assertLogs(speech_worker.LOG, level="ERROR") as logs,
        ):
            speech_worker.configure_logging()
            self.assertEqual(self.run_worker(), (0, 1))
        output = "\n".join(logs.output)
        self.assertIn(f"{audio_digest()}.mp3", output)
        self.assertIn("RuntimeError", output)
        self.assertIn("private text", output)
        from karpathy_wiki_ingest_audio.speech_client import load_failure

        self.assertEqual(
            load_failure(self.root, audio_digest(), TranscriptionOptions()),
            "speech:processing:RuntimeError",
        )

    def test_malformed_reference_is_dropped(self):
        identifier = self.queue_request()
        request_path = self.root / "requests" / f"{identifier}.json"
        payload = json.loads(request_path.read_text(encoding="utf-8"))
        payload["audio"] = "recordings/../../escape.mp3"
        request_path.write_text(json.dumps(payload), encoding="utf-8")
        completed, failed = self.run_worker()
        self.assertEqual((completed, failed), (0, 1))
        self.assertFalse((self.root / "outside").exists())

    def test_queued_request_replays_after_worker_identity_changes(self):
        digest = audio_digest()
        transcripts = {digest: [Segment(0, 1000, "Original")]}
        self.queue_request()
        self.run_worker(transcripts)
        from karpathy_wiki_ingest_audio.speech_client import load_result

        first = load_result(self.root, digest, TranscriptionOptions())
        assert first is not None
        self.queue_request()
        other = ScriptedBackend({digest: [Segment(0, 1000, "Original")]})
        other_pipeline = TranscriptionOptions(model="scripted-2")
        tag = speech_worker.worker_identity(other, other_pipeline)
        with mock.patch.object(other, "transcribe") as transcribe:
            self.assertEqual(
                speech_worker.run_cycle(
                    self.root, other, other_pipeline, tag, DEFAULT_LIMITS, decode=False
                ),
                (1, 0),
            )
        transcribe.assert_not_called()
        self.assertEqual(load_result(self.root, digest, TranscriptionOptions()), first)


class RedactionProjectionTests(unittest.TestCase):
    def test_segments_without_diarization_have_no_speaker_labels(self):
        segments = [Segment(0, 2000, "plain")]
        redacted, _ = redact_transcript(segments, anonymizer())
        self.assertIsNone(redacted[0].speaker_id)


class LimitTests(unittest.TestCase):
    def test_unsupported_extension_is_rejected_content_free(self):
        with self.assertRaisesRegex(LimitExceededError, "extension"):
            DEFAULT_LIMITS.validate_path("notes.md")

    def test_bounds_must_be_positive(self):
        with self.assertRaisesRegex(LimitExceededError, "max_bytes"):
            TranscriptionLimits(
                max_bytes=0,
                max_duration_seconds=60,
                allowed_extensions=DEFAULT_LIMITS.allowed_extensions,
            ).validate_path("tiny.wav")

    def test_oversize_file_rejected_before_decoding(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "too-big.mp3"
            path.write_bytes(b"nonempty")
            limits = TranscriptionLimits(
                max_bytes=4,
                max_duration_seconds=60,
                allowed_extensions=DEFAULT_LIMITS.allowed_extensions,
            )
            with self.assertRaisesRegex(LimitExceededError, "size"):
                from karpathy_wiki_speech.types import accept_audio

                accept_audio(str(path), limits)


class InventoryTests(unittest.TestCase):
    def test_only_supported_audio_extensions_are_discovered(self):
        with tempfile.TemporaryDirectory() as directory:
            incoming = Path(directory)
            write_recording(incoming, "Meetings/kickoff.mp3")
            write_recording(incoming, "Meetings/notes.md", b"")
            write_recording(incoming, "Meetings/huge.production", b"")
            inventory = audio_inventory(incoming, DEFAULT_LIMITS)
            self.assertEqual(list(inventory), ["Meetings/kickoff.mp3"])
            self.assertRegex(inventory["Meetings/kickoff.mp3"], r"^[0-9a-f]{64}$")


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.mapping_dir = Path(self.directory.name) / "identity"

    def test_identity_is_persistent_and_opaque(self):
        first = resolve_identity(self.mapping_dir, "a.mp3")
        self.assertEqual(first, resolve_identity(self.mapping_dir, "a.mp3"))
        self.assertEqual(load_mapping(self.mapping_dir).get("a.mp3"), first)
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        self.assertNotEqual(first, resolve_identity(self.mapping_dir, "b.mp3"))

    def test_identical_audio_at_two_paths_keeps_distinct_identities(self):
        payload = b"identical"
        write_recording(self.mapping_dir.parent, "deep/a.mp3", payload)
        write_recording(self.mapping_dir.parent, "other/b.mp3", payload)
        first = resolve_identity(self.mapping_dir, "deep/a.mp3")
        second = resolve_identity(self.mapping_dir, "other/b.mp3")
        self.assertNotEqual(first, second)


class SettingsTests(unittest.TestCase):
    def test_defaults_require_only_the_shared_redactions_secret(self):
        with mock.patch.dict(os.environ, {"REDACTIONS_FILE": "/redactions.json"}, clear=True):
            environment = Settings.from_env()
        self.assertEqual(environment.incoming, Path("/data/incoming/audio"))
        self.assertEqual(environment.sanitized, Path("/data/sanitized/audio"))
        self.assertEqual(environment.quarantine, Path("/data/quarantine/audio"))
        self.assertEqual(environment.mapping, Path("/data/state/audio-identity"))
        self.assertEqual(environment.speech_root, Path("/data/speech"))
        self.assertEqual(environment.speech_timeout, 43200)
        self.assertEqual(environment.interval, 3600)
        self.assertIsNone(environment.state_path)

    def test_missing_redactions_configuration_rejected(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "REDACTIONS_FILE is required"):
                Settings.from_env()

    def test_environment_overrides(self):
        with mock.patch.dict(
            os.environ,
            {
                "REDACTIONS_FILE": "/r.json",
                "AUDIO_INCOMING_ROOT": "/i",
                "AUDIO_SANITIZED_ROOT": "/s",
                "AUDIO_QUARANTINE_ROOT": "/q",
                "AUDIO_MAPPING_ROOT": "/m",
                "SPEECH_ROOT": "/sp",
                "SPEECH_TIMEOUT_SEC": "600",
                "AUDIO_SYNC_INTERVAL": "90s",
                "INGEST_STATE_PATH": "/state/ingest.sqlite3",
            },
            clear=True,
        ):
            environment = Settings.from_env()
        self.assertEqual(
            (
                environment.incoming,
                environment.sanitized,
                environment.quarantine,
                environment.mapping,
                environment.speech_root,
                environment.speech_timeout,
                environment.interval,
                environment.health_path,
                environment.state_path,
            ),
            (
                Path("/i"),
                Path("/s"),
                Path("/q"),
                Path("/m"),
                Path("/sp"),
                600,
                90,
                Path("/tmp/health.json"),
                Path("/state/ingest.sqlite3"),
            ),
        )


class CycleHarness(unittest.TestCase):
    """Cycles against the scripted backend inside an in-process fake worker."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.incoming = self.root / "incoming"
        self.sanitized = self.root / "sanitized"
        self.quarantine = self.root / "quarantine"
        self.mapping_dir = self.root / "state" / "identity"
        self.speech_root = self.root / "speech"
        self.incoming.mkdir()
        self.store = StateStore.open(self.root / "ingest.sqlite3")
        self.addCleanup(self.store.close)
        digest = audio_digest()
        self.transcripts: dict[str, list[Segment]] = {
            digest: [
                Segment(0, 1000, "Ich treffe Max"),
                Segment(1000, 2000, "Mustermann im Büro"),
            ]
        }
        self.pipeline = TranscriptionOptions(model="scripted-1")
        self.announce_worker()

        def instant_worker(
            speech_root: Path,
            audio_sha256: str,
            options: TranscriptionOptions,
            timeout_seconds: int,
            poll_seconds: int = 5,
        ) -> TranscriptionResult:
            backend = ScriptedBackend(self.transcripts)
            pipeline = self.pipeline
            worker_tag = speech_worker.worker_identity(backend, pipeline)
            speech_worker.run_cycle(
                speech_root, backend, pipeline, worker_tag, DEFAULT_LIMITS, decode=False
            )
            from karpathy_wiki_ingest_audio.speech_client import await_result

            return await_result(speech_root, audio_sha256, options, timeout_seconds, poll_seconds)

        worker = mock.patch(
            "karpathy_wiki_ingest_audio.publisher.await_result",
            side_effect=instant_worker,
        )
        worker.start()
        self.addCleanup(worker.stop)

    def announce_worker(self):
        backend = ScriptedBackend(self.transcripts)
        tag = speech_worker.worker_identity(backend, self.pipeline)
        speech_worker.run_cycle(
            self.speech_root, backend, self.pipeline, tag, DEFAULT_LIMITS, decode=False
        )

    def cycle(
        self,
        anonymizer_instance: TargetedAnonymizer | None = None,
        options: TranscriptionOptions | None = None,
        limits: TranscriptionLimits = DEFAULT_LIMITS,
        store: Any = "default",
        now: int | None = None,
    ) -> tuple[int, int, bool]:
        return process_cycle(
            self.incoming,
            self.sanitized,
            self.quarantine,
            self.mapping_dir,
            self.speech_root,
            anonymizer_instance or anonymizer(),
            options or TranscriptionOptions(),
            load_mapping(self.mapping_dir),
            limits,
            60,
            self.store if store == "default" else store,
            interval=60,
            now=now,
        )

    def active(self) -> Path:
        return self.sanitized / os.readlink(self.sanitized / ACTIVE_SYMLINK)

    def manifest(self) -> dict[str, Any]:
        return validate_manifest(
            json.loads((self.sanitized / "manifest.json").read_text(encoding="utf-8")),
            SOURCE_NAME,
        )

    def page(self) -> str:
        sources = sorted((self.active() / "recordings").rglob("*.md"))
        self.assertTrue(sources, "no published recording")
        return sources[-1].read_text(encoding="utf-8")

    def use_full_hash_publication(self) -> dict[str, Any]:
        """Represent the synthetic active publication as produced before split revisions."""
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech import cache

        manifest = self.manifest()
        manifest["version"] = 1
        for item in manifest["items"]:
            revision = item.pop("source_sha256")
            item["source_revision"] = item["frontmatter"]["source_revision"] = revision
        (self.sanitized / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        metadata_path = self.active() / publisher.GENERATION_METADATA_FILENAME
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.pop("speech_results")
        metadata.pop("job_id")
        metadata["speech_identity"] = cache.options_key(
            {
                "worker": cache.current_worker_identity(self.speech_root),
                "language": None,
                "diarize": False,
            }
        )
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        return metadata


class DaemonSchedulingTests(CycleHarness):
    def test_short_interval_waits_for_transcription_and_reuses_completed_work(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech.liveness import Liveness, read_healthy

        redactions = self.root / "redactions.json"
        redactions.write_text(json.dumps(ANONYMIZER_CONFIGURATION), encoding="utf-8")
        clock = 1000
        sync_times: list[int] = []
        wait_times: list[int] = []
        stop_event = mock.Mock()
        stop_event.is_set.return_value = False
        instant_worker = publisher.await_result
        publish_with_heartbeat = publisher.publish_with_heartbeat
        renewal = None
        monitored = []

        def monitor(path):
            status = Liveness(path)
            monitored.append(status)
            return status

        def synchronize(incoming, _remote, *, timeout_seconds, limits):
            self.assertEqual(timeout_seconds, 3600)
            self.assertEqual(limits, publisher.speech_limits())
            sync_times.append(clock)
            write_recording(incoming, "meeting.mp3")

        def capture_lease(work, store, lease_id, lease_seconds, **kwargs):
            nonlocal renewal
            renewal = lease_id, lease_seconds
            return publish_with_heartbeat(work, store, lease_id, lease_seconds, **kwargs)

        def slow_worker(*args, **kwargs):
            nonlocal clock
            # Exceed the old 10m grace and launcher's 600s wait without completing
            # the backlog. Simulate the renewals that accompany elapsed wall time.
            assert renewal is not None
            lease_id, lease_seconds = renewal
            finished_at = clock + 1801
            with closing(StateStore.open(self.root / "ingest.sqlite3")) as writer:
                for renew_at in range(clock + lease_seconds // 3, finished_at, lease_seconds // 3):
                    clock = renew_at
                    writer.heartbeat(lease_id, lease_seconds=lease_seconds, now=clock)
            clock = finished_at
            monitored[0].write()
            payload = read_healthy(self.root / "health.json")
            self.assertEqual(payload["phase"], "speech_wait")
            self.assertIsNone(payload["last_success_at"])
            self.assertEqual(sync_times, [1000])
            self.assertEqual(wait_times, [])
            return instant_worker(*args, **kwargs)

        def wait(interval):
            nonlocal clock
            self.assertEqual(interval, 60)
            self.assertTrue((self.sanitized / ACTIVE_SYMLINK).is_symlink())
            wait_times.append(clock)
            clock += interval
            return len(wait_times) == 2

        stop_event.wait.side_effect = wait
        with (
            mock.patch.dict(
                os.environ,
                {
                    "REDACTIONS_FILE": str(redactions),
                    "AUDIO_INCOMING_ROOT": str(self.incoming),
                    "AUDIO_SANITIZED_ROOT": str(self.sanitized),
                    "AUDIO_QUARANTINE_ROOT": str(self.quarantine),
                    "AUDIO_MAPPING_ROOT": str(self.mapping_dir),
                    "SPEECH_ROOT": str(self.speech_root),
                    "HEALTH_PATH": str(self.root / "health.json"),
                    "AUDIO_SYNC_INTERVAL": "1m",
                    "INGEST_STATE_PATH": str(self.root / "ingest.sqlite3"),
                    "WEBDAV_PATH": "Recordings",
                },
                clear=True,
            ),
            mock.patch.object(publisher, "install_stop_handler", return_value=stop_event),
            mock.patch.object(publisher, "synchronize", side_effect=synchronize),
            mock.patch.object(publisher, "probe"),
            mock.patch.object(publisher, "wait_for_worker"),
            mock.patch.object(publisher, "Liveness", side_effect=monitor),
            mock.patch.object(publisher, "publish_with_heartbeat", side_effect=capture_lease),
            mock.patch.object(publisher, "await_result", side_effect=slow_worker) as speech,
            mock.patch.object(publisher.time, "time", side_effect=lambda: clock),
        ):
            publisher.run(once=False)

        self.assertEqual(sync_times, [1000, 2861])
        self.assertEqual(wait_times, [2801, 2861])
        speech.assert_called_once()
        self.assertEqual(self.store.metrics()["jobs"][JOB_SUCCEEDED], 1)
        self.assertEqual(self.store.metrics()["source_generations"], 1)
        self.assertEqual(
            json.loads((self.root / "health.json").read_text(encoding="utf-8"))["failed"], 0
        )


class PublicationTests(CycleHarness):
    def test_transcript_mirrors_nested_recording_path_and_replays(self):
        relative = "shared/42 Gespräche/2026-01-15 Beratung.mp3"
        write_recording(self.incoming, relative)
        self.assertEqual(self.cycle(), (1, 0, False))
        item = self.manifest()["items"][0]
        expected = f"recordings/{relative}.md"
        self.assertEqual(item["source_path"], f"generations/{self.active().name}/{expected}")
        self.assertEqual((self.active() / expected).read_text(), self.page())
        generation = self.active()
        self.assertEqual(self.cycle(), (0, 0, False))
        self.assertEqual(self.active(), generation)

    def test_same_stem_in_different_formats_or_folders_stays_distinct(self):
        for relative in ("one/meeting.mp3", "one/meeting.wav", "two/meeting.mp3"):
            write_recording(self.incoming, relative)
        self.assertEqual(self.cycle(), (3, 0, False))
        items = self.manifest()["items"]
        self.assertEqual(len({item["source_path"] for item in items}), 3)
        for item in items:
            self.assertTrue((self.sanitized / item["source_path"]).is_file())

    def test_redacted_path_collision_keeps_previous_generation(self):
        write_recording(self.incoming, "meeting.mp3")
        self.cycle()
        generation = self.active()
        manifest = self.manifest()
        write_recording(self.incoming, "Max Mustermann.mp3")
        write_recording(self.incoming, "[ICH].mp3")
        self.assertEqual(self.cycle()[1], 1)
        self.assertEqual(self.active(), generation)
        self.assertEqual(self.manifest(), manifest)

    def test_unsafe_redacted_origin_is_quarantined_before_writing(self):
        write_recording(self.incoming, "previous.mp3")
        self.cycle()
        generation = self.active()
        write_recording(self.incoming, "meeting.mp3")
        for unsafe in ("../escape.mp3", "/escape.mp3", "a/../escape.mp3", "a\\escape.mp3"):
            with self.subTest(origin=unsafe):
                redactor = anonymizer()
                original = redactor.anonymize

                def redact(text, unsafe=unsafe, original=original):
                    return (unsafe, {}) if text == "meeting.mp3" else original(text)

                with mock.patch.object(redactor, "anonymize", side_effect=redact):
                    self.assertEqual(self.cycle(redactor, store=None)[1], 1)
                self.assertEqual(self.active(), generation)
        self.assertFalse(list(self.sanitized.rglob("escape.mp3.md")))

    def test_renderer_change_republishes_frontmatter_without_retranscription(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "meeting.mp3")
        with mock.patch.object(publisher, "RENDERER_VERSION", 1):
            self.assertEqual(self.cycle(), (1, 0, False))
        generation = self.active()
        item = self.manifest()["items"][0]
        manifest = self.manifest()
        del manifest["items"][0]["frontmatter"]["audio_source_id"]
        (self.sanitized / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        with mock.patch.object(ScriptedBackend, "transcribe") as transcribe:
            self.assertEqual(self.cycle(), (0, 0, False))
        transcribe.assert_not_called()
        self.assertNotEqual(self.active(), generation)
        current = self.manifest()["items"][0]
        self.assertEqual(current["source_revision"], item["source_revision"])
        self.assertEqual(current["frontmatter"]["audio_source_id"], item["source_key"])
        self.assertEqual(self.cycle(), (0, 0, False))

    def test_fully_redacted_segment_keeps_timestamp_without_diarization(self):
        self.transcripts[audio_digest()] = [
            Segment(0, 1000, "Max"),
            Segment(1000, 2000, "Mustermann"),
        ]
        write_recording(self.incoming, "meeting.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        self.assertIn("[00:00:01-00:00:02]\n", self.page())

    def test_publishes_redacted_recording_with_provenance(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))

        manifest = self.manifest()
        self.assertEqual(manifest["source"], "audio")
        self.assertEqual(manifest["version"], 2)
        self.assertEqual(manifest["wiki_root"], "audio")
        self.assertEqual(len(manifest["items"]), 1)
        item = manifest["items"][0]
        self.assertEqual(item["claim"], {"audio_source_id": item["source_key"]})
        self.assertEqual(item["wiki_path"].split("/")[-2], f"recording-{item['source_key']}")
        published = Path(self.sanitized / item["source_path"]).read_text(encoding="utf-8")
        self.assertIn("[ICH]", published)
        self.assertNotIn("Max Mustermann", published)
        frontmatter = item["frontmatter"]
        self.assertEqual(frontmatter["source_adapter"], "audio")
        self.assertEqual(frontmatter["source_path"], "Meetings/kickoff.mp3")
        self.assertEqual(frontmatter["source_revision"], item["source_revision"])
        for name, value in item["claim"].items():
            self.assertEqual(str(frontmatter[name]), value)
        self.assertEqual(
            frontmatter,
            {
                "source_adapter": "audio",
                "audio_source_id": item["source_key"],
                "source_path": "Meetings/kickoff.mp3",
                "source_revision": item["source_revision"],
            },
        )

    def test_machine_generated_and_provenance_are_recorded_in_the_document(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.cycle()
        published = self.page()
        self.assertIn("source_audio_sha256:", published)
        self.assertIn("machine_generated: true", published)
        self.assertIn('speech_backend: "scripted"', published)
        self.assertIn('source_origin: "Meetings/kickoff.mp3"', published)
        self.assertIn("[00:00:00-00:00:01]", published)
        self.assertIn("maschinengeneriert", published)

    def test_sensitive_recording_names_are_redacted_in_public_metadata(self):
        write_recording(self.incoming, "Meetings/Max Mustermann Besprechung.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        manifest = json.dumps(self.manifest(), ensure_ascii=False)
        self.assertNotIn("Max Mustermann", manifest)
        self.assertIn("[ICH]", manifest)
        for path in self.sanitized.rglob("*"):
            self.assertNotIn("Max Mustermann", str(path))
            if path.is_file():
                self.assertNotIn("Max Mustermann", path.read_text(), str(path))
        generation = self.active()
        self.assertEqual(self.cycle(), (0, 0, False))
        self.assertEqual(self.active(), generation)

    def test_multiword_literal_split_across_segments_never_publishes_it(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        published = self.page()
        self.assertNotIn("Max", published)
        self.assertNotIn("Mustermann", published)
        self.assertEqual(published.count("[ICH]"), 1)
        self.assertIn("[00:00:00-00:00:01]", published)
        self.assertIn("[00:00:01-00:00:02]", published)

    def test_identical_content_is_republished_idempotently_by_hash(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        first_generation = os.readlink(self.sanitized / ACTIVE_SYMLINK)
        self.assertEqual(self.cycle(), (0, 0, False))
        self.assertEqual(os.readlink(self.sanitized / ACTIVE_SYMLINK), first_generation)

    def test_speaker_labels_follow_the_diarize_option(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.assertEqual(self.cycle(options=TranscriptionOptions(diarize=True)), (1, 0, False))
        published = self.page()
        self.assertIn("Sprecher 1: ", published)
        self.assertIn("Sprecher 2: ", published)
        self.assertNotIn("Unbekannt", published)

    def test_segments_without_diarization_render_no_invented_labels(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        published = self.page()
        self.assertFalse(
            any(line.startswith("[") and "Sprecher" in line for line in published.splitlines()),
            published,
        )
        self.assertNotIn("Unbekannt", published)


class IdentityStabilityTests(CycleHarness):
    def test_metadata_only_redaction_is_published_for_review_with_the_same_revision(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "Private Name.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        original = self.manifest()["items"][0]
        revised = TargetedAnonymizer.from_config(
            {
                "people": [
                    *ANONYMIZER_CONFIGURATION["people"],
                    {"replacement": "[REMOVED]", "values": ["Private Name"]},
                ]
            }
        )
        with mock.patch.object(publisher, "ensure_requested") as request:
            self.assertEqual(self.cycle(anonymizer_instance=revised), (0, 0, False))
        request.assert_not_called()
        manifest = self.manifest()
        item = manifest["items"][0]
        self.assertEqual(item["source_revision"], original["source_revision"])
        self.assertNotEqual(item["source_sha256"], original["source_sha256"])
        self.assertEqual(item["frontmatter"]["source_path"], "[REMOVED].mp3")
        self.assertEqual(
            manifest["errors"],
            [{"source_key": original["source_key"], "error": publisher.METADATA_REVIEW}],
        )
        self.assertNotIn("Private Name", self.page())

    def test_revision_tracks_rendered_text_timing_and_speakers(self):
        previous = None
        for index, (segment, expected_changes) in enumerate(
            [
                (Segment(0, 1000, "First", 0), 1),
                (Segment(0, 1999, "First", 0), 0),
                (Segment(0, 2000, "First", 0), 1),
                (Segment(0, 2000, "First", 1), 1),
                (Segment(0, 2000, "Second", 1), 1),
            ]
        ):
            payload = f"synthetic version {index}".encode()
            self.transcripts[audio_digest(payload)] = [segment]
            write_recording(self.incoming, "recording.mp3", payload)
            self.assertEqual(self.cycle(), (expected_changes, 0, False))
            current = self.manifest()["items"][0]
            if previous is not None:
                self.assertNotEqual(current["source_sha256"], previous["source_sha256"])
                self.assertEqual(
                    current["source_revision"] != previous["source_revision"],
                    bool(expected_changes),
                )
            previous = current

    def test_redaction_rotation_keeps_source_identity_and_republishes(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.cycle(anonymizer_instance=anonymizer())
        sha = audio_digest()
        original = publisher.load_result(self.speech_root, sha, TranscriptionOptions())
        assert original is not None
        different = TranscriptionResult(
            [Segment(0, 1000, "A different cached transcript")],
            original.language,
            original.backend,
            original.model,
        )
        speech_worker.write_result(self.speech_root, sha, self.pipeline, different, "other-worker")
        rotated = TargetedAnonymizer.from_config(
            {"people": [{"replacement": "[AUTOR]", "values": ["Max Mustermann"]}]}
        )
        with mock.patch.object(publisher, "ensure_requested") as request:
            self.assertEqual(self.cycle(anonymizer_instance=rotated), (1, 0, False))
        request.assert_not_called()
        manifest = self.manifest()
        key = manifest["items"][0]["source_key"]
        published = self.page()
        self.assertIn("[AUTOR]", published)
        self.assertNotIn("[ICH]", published)
        self.assertNotIn("A different cached transcript", published)
        self.assertEqual(load_mapping(self.mapping_dir)["Meetings/kickoff.mp3"], key)

    def test_renamed_recording_creates_a_new_source_and_revokes(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.cycle()
        old_key = self.manifest()["items"][0]["source_key"]
        payload = (self.incoming / "Meetings/kickoff.mp3").read_bytes()
        (self.incoming / "Meetings/kickoff.mp3").unlink()
        write_recording(self.incoming, "Meetings/kickoff-renamed.mp3", payload)
        self.assertEqual(self.cycle(), (1, 0, False))
        manifest = self.manifest()
        self.assertEqual(len(manifest["items"]), 1)
        self.assertNotEqual(manifest["items"][0]["source_key"], old_key)
        self.assertEqual(
            manifest["revoked"],
            [{"source_key": old_key, "claim": {"audio_source_id": old_key}}],
        )

    def test_identical_audio_at_two_paths_publishes_two_distinct_sources(self):
        payload = b"identical-recording"
        write_recording(self.incoming, "Meetings/a.mp3", payload)
        write_recording(self.incoming, "Other/b.mp3", payload)
        self.assertEqual(self.cycle(), (2, 0, False))
        keys = [item["source_key"] for item in self.manifest()["items"]]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])

    def test_upstream_removal_is_recorded_as_revocation(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.cycle()
        (self.incoming / "Meetings/kickoff.mp3").unlink()
        self.assertEqual(self.cycle(), (0, 0, False))
        manifest = self.manifest()
        self.assertEqual(manifest["items"], [])
        self.assertEqual(len(manifest["revoked"]), 1)

    def test_distinct_paths_that_sanitize_to_one_title_stay_distinct(self):
        write_recording(self.incoming, "Founders/Besprechung.mp3")
        write_recording(self.incoming, "Team/Besprechung.mp3")
        self.assertEqual(self.cycle(), (2, 0, False))
        claims = {item["claim"]["audio_source_id"] for item in self.manifest()["items"]}
        self.assertEqual(len(claims), 2)

    def test_revocations_survive_later_generations_until_source_returns(self):
        write_recording(self.incoming, "a.mp3")
        self.cycle()
        first_key = self.manifest()["items"][0]["source_key"]
        (self.incoming / "a.mp3").unlink()
        self.cycle()
        tombstone = {"source_key": first_key, "claim": {"audio_source_id": first_key}}
        self.assertEqual(self.manifest()["revoked"], [tombstone])
        write_recording(self.incoming, "b.mp3")
        self.cycle()
        self.assertEqual(self.manifest()["revoked"], [tombstone])
        second_key = self.manifest()["items"][0]["source_key"]
        (self.incoming / "b.mp3").unlink()
        write_recording(self.incoming, "c.mp3")
        self.cycle()
        self.assertEqual(
            {entry["source_key"] for entry in self.manifest()["revoked"]},
            {first_key, second_key},
        )
        write_recording(self.incoming, "a.mp3")
        self.cycle()
        self.assertIn(first_key, {entry["source_key"] for entry in self.manifest()["items"]})
        self.assertEqual(
            self.manifest()["revoked"],
            [{"source_key": second_key, "claim": {"audio_source_id": second_key}}],
        )


class FailureTests(CycleHarness):
    def test_full_hash_publication_refuses_later_cache_result_from_same_second(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech import cache

        write_recording(self.incoming, "ok.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        generation = self.active()
        metadata = self.use_full_hash_publication()
        manifest = self.manifest()
        [item] = manifest["items"]
        document = self.sanitized / item["source_path"]
        published_at_ns = metadata["created_at"] * 1_000_000_000 + 100_000_000
        os.utime(document, ns=(published_at_ns, published_at_ns))
        sha = audio_digest()
        original = publisher.load_result(self.speech_root, sha, TranscriptionOptions())
        assert original is not None and original.cache_identity is not None
        cache.cache_result_path(self.speech_root, original.cache_identity).unlink()
        cache.cache_index_path(self.speech_root, sha).unlink()
        tag = cache.current_worker_identity(self.speech_root)
        assert tag is not None
        later = TranscriptionResult(
            [Segment(0, 1000, "Different transcript")],
            original.language,
            original.backend,
            original.model,
        )
        with mock.patch.object(
            speech_worker.time, "time", return_value=metadata["created_at"] + 0.2
        ):
            speech_worker.write_result(self.speech_root, sha, self.pipeline, later, tag)
        result = publisher.load_result(self.speech_root, sha, TranscriptionOptions())
        assert result is not None and result.cache_identity is not None
        result_path = cache.cache_result_path(self.speech_root, result.cache_identity)
        result_written_at_ns = published_at_ns + 100_000_000
        os.utime(result_path, ns=(result_written_at_ns, result_written_at_ns))

        rotated = TargetedAnonymizer.from_config(
            {"people": [{"replacement": "[AUTOR]", "values": ["Max Mustermann"]}]}
        )
        with (
            mock.patch.object(publisher, "ensure_requested") as request,
            self.assertRaises(publisher.SourceOperationalError),
        ):
            self.cycle(anonymizer_instance=rotated)
        request.assert_not_called()
        self.assertEqual(self.active(), generation)
        self.assertEqual(self.manifest(), manifest)

    def test_unavailable_accepted_cache_fails_closed_even_when_another_result_exists(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech import cache

        write_recording(self.incoming, "ok.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        previous = self.active()
        manifest = self.manifest()
        sha = audio_digest()
        result = publisher.load_result(self.speech_root, sha, TranscriptionOptions())
        assert result is not None and result.cache_identity is not None
        payload_path = cache.cache_result_path(self.speech_root, result.cache_identity)
        index_path = cache.cache_index_path(self.speech_root, sha)
        speech_worker.write_result(self.speech_root, sha, self.pipeline, result, "other-worker")
        payload = payload_path.read_bytes()
        entries = cache.load_index(self.speech_root, sha)
        rotated = TargetedAnonymizer.from_config(
            {"people": [{"replacement": "[AUTOR]", "values": ["Max Mustermann"]}]}
        )
        for trouble in ("missing", "corrupt", "ambiguous"):
            with self.subTest(trouble=trouble):
                payload_path.write_bytes(payload)
                index_path.write_text(json.dumps(entries), encoding="utf-8")
                if trouble == "missing":
                    payload_path.unlink()
                elif trouble == "corrupt":
                    changed = json.loads(payload)
                    changed["segments"][0]["text"] = "different text with a valid shape"
                    payload_path.write_text(json.dumps(changed), encoding="utf-8")
                else:
                    accepted_entry = next(
                        entry for entry in entries if entry["identity"] == result.cache_identity
                    )
                    index_path.write_text(json.dumps([*entries, accepted_entry]), encoding="utf-8")
                with (
                    mock.patch.object(publisher, "ensure_requested") as request,
                    self.assertRaises(publisher.SourceOperationalError),
                ):
                    self.cycle(anonymizer_instance=rotated, store=None)
                request.assert_not_called()
                self.assertEqual(self.active(), previous)
                self.assertEqual(self.manifest(), manifest)
                self.assertIn(
                    "PublishedSpeechUnavailable", next(self.quarantine.glob("*.error")).read_text()
                )

    def test_quarantine_logs_processing_stage_exception_and_correlation(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "Meetings/ok.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        previous = os.readlink(self.sanitized / ACTIVE_SYMLINK)
        previous_manifest = self.manifest()
        cases = [
            ("transcribe_source", RuntimeError, "speech", "detail_unavailable"),
            ("transcribe_source", publisher.SpeechTimeoutError, "speech", "timeout"),
            ("redact_transcript", ValueError, "transcript_redaction", "detail_unavailable"),
            ("render_transcript_document", ValueError, "rendering", "detail_unavailable"),
        ]
        for operation, exception, stage, reason in cases:
            with self.subTest(stage=stage, reason=reason):
                write_recording(self.incoming, "Meetings/ok.mp3", b"changed-recording")
                with (
                    mock.patch.object(publisher, operation, side_effect=exception("failed")),
                    self.assertLogs(publisher.LOG, level="ERROR") as logs,
                ):
                    if stage == "speech":
                        with self.assertRaises(publisher.SourceOperationalError) as caught:
                            self.cycle(store=None)
                        self.assertEqual(caught.exception.failed, 1)
                    else:
                        self.assertEqual(self.cycle(store=None), (0, 1, False))
                report = next(self.quarantine.glob("*.error")).read_text(encoding="utf-8")
                fields = dict(line.split("=", 1) for line in report.splitlines())
                message = logs.output[-1]
                self.assertIn(f"Audio source {fields['source_key']} was quarantined", message)
                self.assertIn(f"generation={fields['generation']}", message)
                self.assertIn(f"stage={stage}", message)
                self.assertIn(f"error_type={exception.__name__}", message)
                self.assertIn(f"reason={reason}", message)
                self.assertIn("job=unavailable", message)
                self.assertEqual(os.readlink(self.sanitized / ACTIVE_SYMLINK), previous)
                self.assertEqual(self.manifest(), previous_manifest)

    def test_quarantine_logs_document_validation_and_filesystem_stages(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "a.mp3")
        original_write = publisher.atomic_write

        def fail_output(path, content, **kwargs):
            if path.suffix == ".md":
                raise OSError("failed")
            return original_write(path, content, **kwargs)

        with (
            mock.patch.object(publisher, "atomic_write", side_effect=fail_output),
            self.assertLogs(publisher.LOG, level="ERROR") as logs,
            self.assertRaises(publisher.SourceOperationalError),
        ):
            self.cycle(store=None)
        self.assertIn("stage=output_write error_type=OSError reason=filesystem", logs.output[-1])

        instance = anonymizer()
        original_anonymize = instance.anonymize

        def fail_validation(text):
            if text.startswith("---"):
                raise ValueError("failed")
            return original_anonymize(text)

        with (
            mock.patch.object(instance, "anonymize", side_effect=fail_validation),
            self.assertLogs(publisher.LOG, level="ERROR") as logs,
        ):
            self.assertEqual(self.cycle(anonymizer_instance=instance, store=None), (0, 1, False))
        self.assertIn("stage=document_redaction error_type=ValueError", logs.output[-1])

    def test_dead_job_logs_next_diagnostic_step_without_rearming(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "a.mp3")
        with mock.patch.object(publisher, "transcribe_source", side_effect=RuntimeError("failed")):
            for now in (1000, 1060, 1180, 1420, 1900):
                with (
                    self.assertLogs(publisher.LOG, level="ERROR") as logs,
                    self.assertRaises(publisher.SourceOperationalError),
                ):
                    self.cycle(now=now)
                job, _ = self.store.enqueue(
                    "ingest",
                    {"provider": SOURCE_NAME, "upstream_files": 1},
                    idempotency_key=publisher.cycle_idempotency_key(
                        anonymizer().fingerprint,
                        publisher.audio_inventory(self.incoming, DEFAULT_LIMITS),
                    ),
                    now=now,
                )
                self.assertIn(f"job={job.id}", logs.output[-1])
        self.assertEqual(job.state, "dead")
        self.assertEqual(job.attempts, 5)
        self.pipeline = TranscriptionOptions(model="updated-worker")
        self.announce_worker()
        self.assertEqual(job.last_error, "publication:SourceOperationalError")
        with (
            mock.patch.object(publisher, "publish_generation") as publish,
            self.assertLogs(publisher.LOG, level="ERROR") as logs,
        ):
            self.assertEqual(
                self.cycle(now=2000, options=TranscriptionOptions(language="de", diarize=True)),
                (0, 1, False),
            )
        publish.assert_not_called()
        message = logs.output[-1]
        self.assertIn(f"Audio ingest job {job.id} is dead", message)
        self.assertIn("attempts=5", message)
        self.assertIn("detailed failure cause is unavailable", message)
        self.assertIn("private audio quarantine reports and speech-worker diagnostics", message)
        self.assertIn("docs/audio.md", message)
        self.assertEqual(self.store.job(job.id).attempts, 5)

    def test_oversized_recording_fails_content_free_and_keeps_previous_generation(self):
        write_recording(self.incoming, "Meetings/ok.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        previous = os.readlink(self.sanitized / ACTIVE_SYMLINK)
        previous_manifest = self.manifest()
        write_recording(self.incoming, "Meetings/huge.mp3", b"x" * 4096)
        tiny = TranscriptionLimits(
            max_bytes=4,
            max_duration_seconds=60,
            allowed_extensions=DEFAULT_LIMITS.allowed_extensions,
        )
        self.assertEqual(self.cycle(limits=tiny), (0, 1, False))
        # All-or-nothing: the previous successful generation stays active.
        self.assertEqual(os.readlink(self.sanitized / ACTIVE_SYMLINK), previous)
        self.assertEqual(self.manifest(), previous_manifest)
        reports = sorted(self.quarantine.glob("*.error"))
        self.assertEqual(len(reports), 1)
        report = reports[0].read_text(encoding="utf-8")
        self.assertIn("error_type=LimitExceededError", report)
        self.assertIn("source_key=", report)
        self.assertNotIn("huge.mp3", report)

    def test_unsupported_extension_is_ignored_entirely(self):
        write_recording(self.incoming, "Meetings/notes.md", b"")
        self.assertEqual(self.cycle(), (0, 0, False))
        manifest = self.manifest()
        self.assertEqual(manifest["items"], [])
        self.assertEqual(manifest["errors"], [])


class WorkerLifecycleTests(unittest.TestCase):
    """The speech worker daemon: env selection, run loop, health, CLI flags."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_worker_backend_selection(self):
        with mock.patch.dict(os.environ, {"SPEECH_BACKEND": "fake"}, clear=True):
            self.assertIsInstance(speech_worker.worker_backend(), FakeBackend)
        with mock.patch.dict(os.environ, {"SPEECH_BACKEND": "nonsense"}, clear=True):
            with self.assertRaisesRegex(ValueError, "unsupported speech backend"):
                speech_worker.worker_backend()

    def test_run_once_processes_queue_and_writes_health(self):
        from karpathy_wiki_ingest_audio.speech_client import load_result

        digest = audio_digest()
        recordings = self.root / "recordings" / digest[:2]
        recordings.mkdir(parents=True)
        (recordings / f"{digest}.mp3").write_bytes(DEFAULT_RECORDING)
        (self.root / "requests").mkdir()
        options = {"language": None, "diarize": False}
        from karpathy_wiki_speech.cache import options_key, request_id

        identifier = request_id(digest, options_key(options))
        (self.root / "requests" / f"{identifier}.json").write_text(
            json.dumps(
                {
                    "audio": f"recordings/{digest[:2]}/{digest}.mp3",
                    "audio_sha256": digest,
                    "options": options,
                }
            ),
            encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, {"SPEECH_BACKEND": "fake"}, clear=True),
            mock.patch.dict(os.environ, {"SPEECH_POLL_SECONDS": "1"}),
        ):
            speech_worker.run(self.root, once=True)
        self.assertTrue((self.root / "worker-health.json").is_file())
        self.assertIsNotNone(load_result(self.root, digest, TranscriptionOptions()))
        self.assertEqual(list((self.root / "requests").glob("*.json")), [])

    def test_health_check_flag_exits_nonzero_on_failure_record(self):
        from karpathy_wiki_speech.liveness import Liveness

        healthy = self.root / "healthy.json"
        failing = self.root / "failing.json"
        missing = self.root / "missing.json"
        for path, failures in ((healthy, 0), (failing, 3)):
            status = Liveness(path)
            if failures:
                status.fail()
            status.finish(failures, 120)
            status.close()
        speech_worker.health_check(healthy)  # must not raise
        with self.assertRaises(SystemExit):
            speech_worker.health_check(failing)
        with self.assertRaises(SystemExit):
            speech_worker.health_check(missing)

    def test_missing_decoder_is_an_operational_error(self):
        from karpathy_wiki_speech.types import decode_audio

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tiny.mp3"
            path.write_bytes(b"nonempty")
            with mock.patch.dict(sys.modules, {"av": None}):
                with self.assertRaises(ModuleNotFoundError):
                    decode_audio(str(path), DEFAULT_LIMITS)

    def test_worker_identity_is_stable_and_config_sensitive(self):
        backend = FakeBackend()
        base = speech_worker.worker_identity(backend, TranscriptionOptions())
        self.assertEqual(base, speech_worker.worker_identity(backend, TranscriptionOptions()))
        self.assertNotEqual(
            base, speech_worker.worker_identity(backend, TranscriptionOptions(model="other"))
        )


class SpeechClientTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.digest = audio_digest()

    def options(self, **overrides) -> TranscriptionOptions:
        return TranscriptionOptions(**overrides)

    def test_await_result_times_out_content_free(self):
        from karpathy_wiki_ingest_audio.speech_client import SpeechTimeoutError, await_result

        with self.assertRaisesRegex(SpeechTimeoutError, "speech worker"):
            await_result(self.root, self.digest, self.options(), timeout_seconds=0, poll_seconds=0)

    def test_failure_report_raises_content_free(self):
        from karpathy_wiki_ingest_audio.speech_client import (
            SpeechProcessingError,
            await_result,
        )
        from karpathy_wiki_speech.cache import failure_path, options_key

        key = options_key({"language": None, "diarize": False})
        destination = failure_path(self.root, self.digest, key)
        destination.parent.mkdir(parents=True)
        destination.write_text(json.dumps({"error": "speech:processing:OSError"}), encoding="utf-8")
        with self.assertRaisesRegex(SpeechProcessingError, "OSError"):
            await_result(
                self.root,
                self.digest,
                self.options(),
                timeout_seconds=0,
                poll_seconds=0,
            )

    def test_ensure_requested_is_idempotent(self):
        from karpathy_wiki_ingest_audio.speech_client import ensure_requested

        ensure_requested(self.root, self.digest, self.options(), "recordings/x/x.mp3")
        first = list((self.root / "requests").glob("*.json"))
        self.assertEqual(len(first), 1)
        ensure_requested(self.root, self.digest, self.options(), "recordings/x/x.mp3")
        self.assertEqual(list((self.root / "requests").glob("*.json")), first)

    def test_parse_result_payload_rejects_incomplete_results(self):
        from karpathy_wiki_speech.cache import parse_result_payload

        self.assertIsNone(parse_result_payload(None))
        self.assertIsNone(parse_result_payload({"backend": "b"}))
        self.assertIsNone(
            parse_result_payload(
                {
                    "backend": "b",
                    "model": "m",
                    "segments": [{"start_ms": "x", "end_ms": 1, "text": "t"}],
                }
            )
        )


class PublisherOptionsTests(unittest.TestCase):
    def test_speech_options_and_limits_parse_environment(self):
        from karpathy_wiki_ingest_audio.publisher import speech_limits, speech_options

        with mock.patch.dict(os.environ, {}, clear=True):
            options = speech_options()
            limits = speech_limits()
        self.assertEqual(options, TranscriptionOptions())
        self.assertEqual(limits.max_bytes, DEFAULT_LIMITS.max_bytes)

        with mock.patch.dict(
            os.environ,
            {
                "AUDIO_LANGUAGE": "de",
                "AUDIO_DIARIZE": "1",
                "AUDIO_MAX_BYTES": "42",
                "AUDIO_MAX_DURATION_SECONDS": "",
            },
            clear=True,
        ):
            options = speech_options()
            limits = speech_limits()
        self.assertEqual(options.language, "de")
        self.assertTrue(options.diarize)
        self.assertEqual(limits.max_bytes, 42)
        self.assertEqual(limits.max_duration_seconds, DEFAULT_LIMITS.max_duration_seconds)


class DurableCycleTests(CycleHarness):
    def failed_full_hash_job(self, speech_identity: str, *, dead: bool, now: int = 1000) -> Job:
        inventory = audio_inventory(self.incoming, DEFAULT_LIMITS)
        encoded = json.dumps(
            {
                "fingerprint": anonymizer().fingerprint,
                "inventory": inventory,
                "speech": speech_identity,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
        job, _ = self.store.enqueue(
            "ingest",
            {"provider": SOURCE_NAME, "upstream_files": len(inventory)},
            idempotency_key=f"audio-generation:{hashlib.sha256(encoded).hexdigest()}",
            now=now,
        )
        lease = self.store.claim(job.id, "old-audio-worker", now=now)
        assert lease is not None
        return self.store.fail(lease.id, "quarantined:1", max_attempts=1 if dead else 5, now=now)

    def test_existing_pending_job_keeps_its_backoff_and_resumes_with_the_same_id(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "first.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        metadata = self.use_full_hash_publication()
        write_recording(self.incoming, "new.mp3", b"new recording")
        existing = self.failed_full_hash_job(metadata["speech_identity"], dead=False)
        self.pipeline = TranscriptionOptions(model="updated-worker")
        self.announce_worker()
        options = TranscriptionOptions(language="de", diarize=True)
        with mock.patch.object(publisher, "publish_generation") as publish:
            self.assertEqual(
                self.cycle(options=options, now=existing.next_attempt_at - 1), (0, 1, False)
            )
        publish.assert_not_called()
        self.assertEqual(self.store.job(existing.id), existing)
        self.assertEqual(self.cycle(options=options, now=existing.next_attempt_at), (1, 0, False))
        finished = self.store.job(existing.id)
        self.assertEqual(finished.state, JOB_SUCCEEDED)
        self.assertEqual(finished.attempts, existing.attempts + 1)

    def test_existing_dead_job_is_not_rearmed_with_or_without_a_proven_key(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech import cache

        write_recording(self.incoming, "first.mp3")
        worker = cache.current_worker_identity(self.speech_root)
        speech_identity = cache.options_key({"worker": worker, "language": None, "diarize": False})
        existing = self.failed_full_hash_job(speech_identity, dead=True)
        with mock.patch.object(publisher, "publish_generation") as publish:
            self.assertEqual(self.cycle(now=2000), (0, 1, False))
            self.pipeline = TranscriptionOptions(model="updated-worker")
            self.announce_worker()
            self.assertEqual(
                self.cycle(options=TranscriptionOptions(language="de"), now=3000), (0, 1, False)
            )
        publish.assert_not_called()
        self.assertEqual(self.store.job(existing.id), existing)
        key = cycle_idempotency_key(
            anonymizer().fingerprint, audio_inventory(self.incoming, DEFAULT_LIMITS)
        )
        self.assertIsNone(self.store.job_by_idempotency_key(key))

    def test_returning_inventory_cannot_bypass_an_older_unidentified_failed_job(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech import cache

        write_recording(self.incoming, "first.mp3", b"inventory A")
        worker = cache.current_worker_identity(self.speech_root)
        identity = cache.options_key({"worker": worker, "language": None, "diarize": False})
        existing = self.failed_full_hash_job(identity, dead=True)

        self.pipeline = TranscriptionOptions(model="worker-for-b")
        self.announce_worker()
        write_recording(self.incoming, "first.mp3", b"inventory B")
        self.assertEqual(self.cycle(store=None), (1, 0, False))
        generation_b = self.active()
        self.use_full_hash_publication()

        self.pipeline = TranscriptionOptions(model="updated-worker")
        self.announce_worker()
        write_recording(self.incoming, "first.mp3", b"inventory A")
        with mock.patch.object(publisher, "publish_generation") as publish:
            self.assertEqual(self.cycle(options=TranscriptionOptions(language="de")), (0, 1, False))
        publish.assert_not_called()
        self.assertEqual(self.active(), generation_b)
        self.assertEqual(self.store.job(existing.id), existing)
        key = cycle_idempotency_key(
            anonymizer().fingerprint, audio_inventory(self.incoming, DEFAULT_LIMITS)
        )
        self.assertIsNone(self.store.job_by_idempotency_key(key))

    def test_dead_legacy_job_blocks_newer_matching_jobs(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech import cache

        write_recording(self.incoming, "first.mp3", b"earlier inventory")
        self.assertEqual(self.cycle(), (1, 0, False))
        metadata = self.use_full_hash_publication()
        write_recording(self.incoming, "first.mp3", b"failed inventory")
        dead = self.failed_full_hash_job(metadata["speech_identity"], dead=True)
        self.pipeline = TranscriptionOptions(model="updated-worker")
        self.announce_worker()
        worker = cache.current_worker_identity(self.speech_root)
        identity = cache.options_key({"worker": worker, "language": None, "diarize": False})
        pending = self.failed_full_hash_job(identity, dead=False, now=1100)

        with mock.patch.object(publisher, "publish_generation") as publish:
            self.assertEqual(self.cycle(now=2000), (0, 1, False))
            key = cycle_idempotency_key(
                anonymizer().fingerprint, audio_inventory(self.incoming, DEFAULT_LIMITS)
            )
            current, _ = self.store.enqueue(
                "ingest",
                {"provider": SOURCE_NAME, "upstream_files": 1},
                idempotency_key=key,
                now=2100,
            )
            self.assertEqual(self.cycle(now=2200), (0, 1, False))
        publish.assert_not_called()
        for job in (dead, pending, current):
            self.assertEqual(self.store.job(job.id), job)

    def test_matching_publication_does_not_close_or_hide_an_old_pending_failure(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "first.mp3")
        self.assertEqual(self.cycle(), (1, 0, False))
        metadata = self.use_full_hash_publication()
        unproven = self.failed_full_hash_job("unknown-identity", dead=False)
        with mock.patch.object(publisher, "publish_generation") as publish:
            self.assertEqual(self.cycle(now=2000), (0, 1, False))
            self.assertEqual(self.store.job(unproven.id), unproven)
            self.store.supersede(unproven.id, now=2100)
            matched = self.failed_full_hash_job(metadata["speech_identity"], dead=False, now=2200)
            self.assertEqual(self.cycle(now=2300), (0, 1, False))
            self.assertEqual(self.store.job(matched.id), matched)
        publish.assert_not_called()

    def publish_with_failed_mapping_completion(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "original.mp3")
        with (
            mock.patch.object(publisher, "save_mapping", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            self.cycle(now=1000)

    def test_expired_recovery_cannot_prune_competing_publishers_generation(self):
        self.publish_with_failed_mapping_completion()
        self.assert_stale_cannot_change_active_generation(pause_at="recovery", now=1060)

    def test_expired_fresh_publication_cannot_activate_over_competing_publisher(self):
        write_recording(self.incoming, "original.mp3")
        self.assert_stale_cannot_change_active_generation(pause_at="activation", now=1000)

    def test_recovery_rechecks_active_generation_before_pruning(self):
        self.publish_with_failed_mapping_completion()
        self.assert_stale_cannot_change_active_generation(
            pause_at="recovery", now=1060, expire_lease=False
        )

    def test_stateless_publisher_cannot_enter_recovery_prune_fence(self):
        self.assert_recovery_excludes_unleased_publisher(degraded=False, pause_at="prune")

    def test_sqlite_fallback_cannot_enter_recovery_prune_fence(self):
        self.assert_recovery_excludes_unleased_publisher(degraded=True, pause_at="prune")

    def test_stateless_publisher_cannot_enter_recovery_mapping_fence(self):
        self.assert_recovery_excludes_unleased_publisher(degraded=False, pause_at="mapping")

    def assert_recovery_excludes_unleased_publisher(self, *, degraded, pause_at):
        from karpathy_wiki_ingest_audio import publisher

        self.publish_with_failed_mapping_completion()
        original = self.active()
        original_ids = load_mapping(self.mapping_dir)
        prune_entered = threading.Event()
        release_prune = threading.Event()
        contender_attempted = threading.Event()
        contender_blocked = threading.Event()
        allow_successor_activation = threading.Event()
        contender_thread = None
        prune = publisher.prune_generations
        save_mapping = publisher.save_mapping
        flock = publisher.fcntl.flock
        write_metadata = publisher.write_generation_metadata

        def pause_recovery():
            prune_entered.set()
            if not release_prune.wait(10):
                raise TimeoutError("test did not release recovery writer")

        def pause_inside_prune(generations, keep):
            if pause_at == "prune" and keep == original:
                pause_recovery()
            prune(generations, keep)

        def pause_inside_mapping(*args, **kwargs):
            if pause_at == "mapping":
                pause_recovery()
            save_mapping(*args, **kwargs)

        def observe_contention(fd, operation):
            if threading.current_thread() is contender_thread:
                try:
                    flock(fd, operation | publisher.fcntl.LOCK_NB)
                except BlockingIOError:
                    contender_blocked.set()
                    contender_attempted.set()
                    return flock(fd, operation)
                return None
            return flock(fd, operation)

        def finish_successor_staging(*args):
            write_metadata(*args)
            if not allow_successor_activation.wait(10):
                raise TimeoutError("test did not release successor activation")

        def retry():
            with closing(StateStore.open(self.root / "ingest.sqlite3")) as store:
                return self.cycle(store=store, now=1060)

        def contender():
            nonlocal contender_thread
            contender_thread = threading.current_thread()
            store = None
            if degraded:
                store = mock.Mock(spec=StateStore)
                store.expire_leases.side_effect = sqlite3.OperationalError
            try:
                return self.cycle(store=store, now=1060)
            finally:
                contender_attempted.set()

        with (
            mock.patch.object(publisher, "prune_generations", side_effect=pause_inside_prune),
            mock.patch.object(publisher, "save_mapping", side_effect=pause_inside_mapping),
            mock.patch.object(publisher.fcntl, "flock", side_effect=observe_contention),
            mock.patch.object(
                publisher, "write_generation_metadata", side_effect=finish_successor_staging
            ),
            ThreadPoolExecutor(max_workers=2) as tasks,
        ):
            recovery = tasks.submit(retry)
            try:
                try:
                    self.assertTrue(prune_entered.wait(5))
                    write_recording(self.incoming, "successor.mp3")
                    successor = tasks.submit(contender)
                    self.assertTrue(contender_attempted.wait(5))
                    self.assertTrue(contender_blocked.is_set())
                    self.assertEqual(self.active(), original)
                    self.assertEqual(load_mapping(self.mapping_dir), original_ids)
                finally:
                    release_prune.set()
                self.assertEqual(recovery.result(timeout=5), (0, 0, False))
            finally:
                allow_successor_activation.set()
            self.assertEqual(successor.result(timeout=5), (1, 0, degraded))
        current_ids = load_mapping(self.mapping_dir)
        self.assertEqual(current_ids["original.mp3"], original_ids["original.mp3"])
        self.assertIn("successor.mp3", current_ids)
        self.assertNotEqual(self.active(), original)
        self.assertTrue(self.active().is_dir())
        self.assertEqual(
            {item["source_key"] for item in self.manifest()["items"]}, set(current_ids.values())
        )

    def test_recovery_reloads_mapping_after_a_stateless_recording_rejection(self):
        from karpathy_wiki_ingest_audio import publisher

        self.publish_with_failed_mapping_completion()
        original = self.active()
        matching_publication = publisher.matching_publication
        transcribe_source = publisher.transcribe_source

        def reject_new_recording(work, *args, **kwargs):
            if work.relative == "rejected.mp3":
                raise LimitExceededError("synthetic rejected recording")
            return transcribe_source(work, *args, **kwargs)

        # Pause after examining the active publication, but before its recovery
        # fence. A rejected stateless cycle can add IDs without changing current.
        publication_lock = publisher.publication_lock
        matched = False
        newer_ids = {}

        def match(*args):
            nonlocal matched
            generation = matching_publication(*args)
            matched = generation is not None
            return generation

        @contextmanager
        def interleave_before_recovery_lock(sanitized):
            nonlocal matched, newer_ids
            if matched:
                matched = False
                recording = self.incoming / "rejected.mp3"
                write_recording(self.incoming, recording.name)
                self.assertEqual(self.cycle(store=None), (0, 1, False))
                self.assertEqual(self.active(), original)
                newer_ids = load_mapping(self.mapping_dir)
                recording.unlink()
            with publication_lock(sanitized):
                yield

        with (
            mock.patch.object(publisher, "matching_publication", side_effect=match),
            mock.patch.object(
                publisher, "publication_lock", side_effect=interleave_before_recovery_lock
            ),
            mock.patch.object(publisher, "transcribe_source", side_effect=reject_new_recording),
            self.assertLogs(publisher.LOG, level="ERROR"),
        ):
            self.assertEqual(self.cycle(now=1060), (0, 0, False))
        self.assertIn("rejected.mp3", newer_ids)
        self.assertEqual(load_mapping(self.mapping_dir), newer_ids)
        self.assertEqual(self.active(), original)

    def assert_stale_cannot_change_active_generation(self, *, pause_at, now, expire_lease=True):
        from karpathy_wiki_ingest_audio import publisher

        ready = threading.Event()
        waiting = threading.Event()
        release = threading.Event()
        publication_lock = publisher.publication_lock
        matching_publication = publisher.matching_publication
        write_metadata = publisher.write_generation_metadata
        prune_generations = publisher.prune_generations
        swap_active = publisher.swap_active

        def pause_before_shared_write():
            if ready.is_set() and not waiting.is_set():
                waiting.set()
                if not release.wait(10):
                    raise TimeoutError("test did not release stale publisher")

        @contextmanager
        def pause_before_fence(sanitized):
            pause_before_shared_write()
            with publication_lock(sanitized):
                yield

        def pause_unfenced_prune(*args):
            if pause_at == "recovery":
                pause_before_shared_write()
            prune_generations(*args)

        def pause_unfenced_swap(*args):
            if pause_at == "activation":
                pause_before_shared_write()
            swap_active(*args)

        def mark_candidate_ready(*args):
            write_metadata(*args)
            ready.set()

        def mark_recovery_ready(*args):
            generation = matching_publication(*args)
            if pause_at == "recovery":
                ready.set()
            return generation

        def attempt():
            with closing(StateStore.open(self.root / "ingest.sqlite3")) as store:
                return self.cycle(store=store)

        with (
            mock.patch.object(publisher.time, "time", side_effect=lambda: now),
            mock.patch.object(publisher, "publication_lock", side_effect=pause_before_fence),
            mock.patch.object(publisher, "matching_publication", side_effect=mark_recovery_ready),
            mock.patch.object(publisher, "prune_generations", side_effect=pause_unfenced_prune),
            mock.patch.object(publisher, "swap_active", side_effect=pause_unfenced_swap),
            mock.patch.object(
                publisher, "write_generation_metadata", side_effect=mark_candidate_ready
            ),
            ThreadPoolExecutor(max_workers=1) as tasks,
        ):
            stale = tasks.submit(attempt)
            try:
                self.assertTrue(waiting.wait(5))
                write_recording(self.incoming, "successor.mp3")
                if expire_lease:
                    now += 300
                    changed, failed, degraded = self.cycle()
                else:
                    # The degraded publisher can change the active generation without a lease.
                    changed, failed, degraded = self.cycle(store=None)
                self.assertGreater(changed, 0)
                self.assertEqual((failed, degraded), (0, False))
                generation = self.active()
                manifest = self.manifest()
            finally:
                release.set()
            if expire_lease:
                with self.assertRaises(StateError):
                    stale.result(timeout=5)
            else:
                with self.assertRaisesRegex(RuntimeError, "active audio generation changed"):
                    stale.result(timeout=5)

        self.assertEqual(self.active(), generation)
        self.assertTrue(generation.is_dir())
        self.assertEqual(self.manifest(), manifest)
        for item in manifest["items"]:
            self.assertTrue((self.sanitized / item["source_path"]).is_file())

    def test_returning_to_an_older_generation_does_not_skip_publication_recovery(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "original.mp3")
        self.assertEqual(self.cycle(now=1000), (1, 0, False))
        previous = self.active()
        write_recording(self.incoming, "new.mp3")
        with mock.patch.object(
            publisher, "write_generation_metadata", side_effect=PermissionError
        ) as write:
            with self.assertRaises(PermissionError):
                self.cycle(now=1100)
            (self.incoming / "new.mp3").unlink()
            with self.assertRaises(PermissionError):
                self.cycle(now=1101)
            with self.assertRaises(PermissionError):
                self.cycle(now=1161)
            self.assertEqual(write.call_count, 3)
            self.assertEqual(self.active(), previous)

        self.assertEqual(self.cycle(now=1281), (0, 0, False))
        self.assertNotEqual(self.active(), previous)
        self.assertFalse(
            self.store.unresolved_ingest_failures(SOURCE_NAME, error_prefix="publication:")
        )

    def test_expired_mapping_retry_cannot_replace_competing_publishers_ids(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "original.mp3")
        with (
            mock.patch.object(publisher, "save_mapping", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            self.cycle(now=1000)

        recovery_matched = threading.Event()
        waiting_to_replace = threading.Event()
        release = threading.Event()
        matching_publication = publisher.matching_publication
        publication_lock = publisher.publication_lock
        now = 1060

        def match(*args):
            result = matching_publication(*args)
            recovery_matched.set()
            return result

        @contextmanager
        def pause_before_fence(sanitized):
            if recovery_matched.is_set() and not waiting_to_replace.is_set():
                waiting_to_replace.set()
                if not release.wait(10):
                    raise TimeoutError("test did not release mapping writer")
            with publication_lock(sanitized):
                yield

        def retry():
            with closing(StateStore.open(self.root / "ingest.sqlite3")) as store:
                return self.cycle(store=store)

        with (
            mock.patch.object(publisher.time, "time", side_effect=lambda: now),
            mock.patch.object(publisher, "matching_publication", side_effect=match),
            mock.patch.object(publisher, "publication_lock", side_effect=pause_before_fence),
            ThreadPoolExecutor(max_workers=1) as tasks,
        ):
            stale = tasks.submit(retry)
            try:
                self.assertTrue(waiting_to_replace.wait(5))
                write_recording(self.incoming, "new.mp3")
                self.assertEqual(self.cycle(), (0, 1, False))
                self.assertNotIn("new.mp3", load_mapping(self.mapping_dir))

                now = 1360
                self.assertEqual(self.cycle(), (1, 0, False))
                current_ids = load_mapping(self.mapping_dir)
                self.assertIn("new.mp3", current_ids)
                active = self.active()
            finally:
                release.set()
            with self.assertRaises(StateError):
                stale.result(timeout=5)

        self.assertEqual(load_mapping(self.mapping_dir), current_ids)
        self.assertEqual(self.active(), active)
        self.assertFalse(list(self.mapping_dir.glob(".sources.json.*")))

    def test_worker_change_during_request_keeps_previous_generation(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "meeting.mp3")
        self.cycle()
        previous = self.active()
        write_recording(self.incoming, "updated.mp3", b"new audio")
        original = publisher.await_result

        def change_worker(*args, **kwargs):
            result = original(*args, **kwargs)
            self.pipeline = TranscriptionOptions(model="changed-during-publication")
            self.announce_worker()
            return result

        with (
            mock.patch.object(publisher, "await_result", side_effect=change_worker),
            self.assertRaises(publisher.SourceOperationalError),
        ):
            self.cycle(options=TranscriptionOptions(language="en"))
        self.assertEqual(self.active(), previous)

    def test_worker_and_options_change_preserves_old_full_hash_revision_on_export(self):
        from karpathy_wiki_ingest_audio import publisher
        from karpathy_wiki_speech.types import result_identity

        write_recording(self.incoming, "meeting.mp3")
        with mock.patch(
            "karpathy_wiki_speech.types.result_identity",
            side_effect=lambda audio, options, result, **_: result_identity(audio, options, result),
        ):
            self.assertEqual(self.cycle(), (1, 0, False))
        first = self.active()
        self.use_full_hash_publication()
        [item] = self.manifest()["items"]
        old_revision = item["source_revision"]

        self.pipeline = TranscriptionOptions(model="scripted-2")
        self.transcripts[audio_digest()] = [Segment(0, 1000, "Updated transcript")]
        self.announce_worker()
        options = TranscriptionOptions(language="de", diarize=True)
        with mock.patch.object(
            publisher, "ensure_requested", wraps=publisher.ensure_requested
        ) as request:
            self.assertEqual(self.cycle(options=options), (0, 0, False))
            self.assertEqual(self.active(), first)
            write_recording(self.incoming, "next.mp3", b"new recording")
            self.assertEqual(self.cycle(options=options), (1, 0, False))
        request.assert_called_once()
        self.assertEqual(request.call_args.args[2], options)
        self.assertEqual(request.call_args.args[1], audio_digest(b"new recording"))
        self.assertNotEqual(self.active(), first)
        current = next(
            entry for entry in self.manifest()["items"] if entry["source_key"] == item["source_key"]
        )
        self.assertEqual(current["source_revision"], old_revision)
        self.assertEqual(current["source_sha256"], old_revision)
        self.assertNotIn(
            "Updated transcript", (self.sanitized / current["source_path"]).read_text()
        )
        self.assertEqual(self.cycle(), (0, 0, False))

    def test_cycle_is_a_durable_job_keyed_by_inventory_and_redactions(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.assertEqual(self.cycle(now=1000), (1, 0, False))
        inventory = audio_inventory(self.incoming, DEFAULT_LIMITS)
        key = cycle_idempotency_key(anonymizer().fingerprint, inventory)
        job = self.store.job_by_idempotency_key(key)
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.state, JOB_SUCCEEDED)
        self.assertEqual(self.cycle(now=1100), (0, 0, False))

    def test_state_metrics_record_one_generation_per_cycle(self):
        write_recording(self.incoming, "Meetings/kickoff.mp3")
        self.cycle()
        metrics = self.store.metrics()
        self.assertEqual(metrics["jobs"][JOB_SUCCEEDED], 1)
        self.assertEqual(metrics["source_generations"], 1)

    def test_reconciling_stateless_generation_does_not_republish_on_state_failure(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "meeting.mp3")
        self.assertEqual(self.cycle(store=None), (1, 0, False))
        generation = self.active()
        with (
            mock.patch.object(publisher, "publish_generation") as publish,
            mock.patch.object(
                self.store, "record_source_generation", side_effect=sqlite3.OperationalError
            ),
            self.assertLogs(publisher.LOG, level="ERROR"),
        ):
            self.assertEqual(self.cycle(now=1000), (0, 0, True))
        publish.assert_not_called()
        self.assertEqual(self.active(), generation)
        self.assertEqual(self.cycle(now=1301), (0, 0, False))
        self.assertEqual(self.store.metrics()["jobs"][JOB_SUCCEEDED], 1)
        self.assertEqual(self.active(), generation)

    def test_reconciling_published_job_retries_failed_generation_cleanup(self):
        from karpathy_wiki_ingest_audio import publisher

        write_recording(self.incoming, "meeting.mp3")
        with mock.patch.object(publisher, "prune_generations", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.cycle(now=1000)
            generation = self.active()
            with self.assertRaises(PermissionError):
                self.cycle(now=1060)
        self.assertEqual(self.cycle(now=1179), (0, 1, False))
        self.assertEqual(self.cycle(now=1180), (0, 0, False))
        self.assertEqual(self.active(), generation)


if __name__ == "__main__":
    unittest.main()
