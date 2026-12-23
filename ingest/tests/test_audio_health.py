"""Model-free startup, long work, deadline, dependency and restart proofs."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from karpathy_wiki_ingest.state import StateStore
from karpathy_wiki_ingest_audio import health, publisher, speech_client
from karpathy_wiki_ingest_audio.connector import probe, synchronize
from karpathy_wiki_ingest_audio.speech_client import await_result
from karpathy_wiki_speech import worker
from karpathy_wiki_speech.liveness import Liveness, read_healthy, read_live
from karpathy_wiki_speech.mistral import (
    HostedDurationLimitError,
    HostedInputLimitError,
    MistralBackend,
)
from karpathy_wiki_speech.types import (
    DEFAULT_LIMITS,
    DecodedAudio,
    TranscriptionOptions,
    file_revision,
)


class SelectiveBackend(worker.FakeBackend):
    def transcribe(self, path, decoded, options):
        recording = Path(path).read_bytes()
        if recording == b"synthetic overlong":
            raise HostedDurationLimitError("synthetic overlong")
        if recording == b"synthetic rejection":
            raise HostedInputLimitError("synthetic rejection")
        return super().transcribe(path, decoded, options)


class LivenessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 1000
        self.wall = patch("karpathy_wiki_speech.liveness.time.time", side_effect=lambda: self.now)
        self.mono = patch(
            "karpathy_wiki_speech.liveness.time.monotonic", side_effect=lambda: self.now
        )
        self.wall.start()
        self.mono.start()
        self.addCleanup(self.wall.stop)
        self.addCleanup(self.mono.stop)
        self.path = self.root / "tmp/health.json"
        self.status = Liveness(self.path)
        self.addCleanup(self.status.close)

    def test_fresh_tmpfs_startup_is_unready_not_a_success(self):
        self.assertEqual(json.loads(self.path.read_text())["phase"], "startup")
        self.assertIsNone(json.loads(self.path.read_text())["last_success_at"])
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)

    def test_active_longer_than_launcher_wait_without_finishing_backlog(self):
        self.status.enter("speech_wait", 43200, ready=True)
        for elapsed in (10, 601, 1201, 2400):
            self.now = 1000 + elapsed
            self.status.write()
            result = read_healthy(self.path)
            self.assertEqual(result["phase"], "speech_wait")
            self.assertIsNone(result["last_success_at"])
            self.assertEqual(result["deadline_at"], 44200)
        self.status.enter("publication", 600)
        self.now += 300
        self.status.write()
        read_healthy(self.path)
        self.status.finish(0, 3720)
        self.assertEqual(read_healthy(self.path)["last_success_at"], self.now)

    def test_timer_alone_cannot_keep_a_stalled_phase_healthy(self):
        self.status.enter("synchronizing", 3600, ready=True)
        self.now += 3601
        self.status.write()
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)
        self.assertEqual(json.loads(self.path.read_text())["phase"], "stalled")
        self.status.enter("publication", 600)
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)

    def test_dead_process_stales_even_with_a_long_phase_deadline(self):
        self.status.enter("speech_wait", 43200, ready=True)
        self.status.close()
        self.now += 121
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)

    def test_idle_is_bounded_and_failure_remains_during_retry(self):
        self.status.fail()
        self.status.finish(1, 3720)
        self.status.enter("synchronizing", 3600)
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)
        self.status.finish(0, 3720)
        read_healthy(self.path)
        self.now += 3721
        self.status.write()
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)

    def test_recording_failure_preserves_success_and_does_not_mask_stall(self):
        self.status.finish(0, 120)
        succeeded_at = self.now
        self.status.enter("speech_wait", 30)
        self.now += 10
        self.status.fail(blocking=False)
        self.status.finish(1, 120)
        payload = read_healthy(self.path)
        self.assertEqual(payload["failed"], 1)
        self.assertEqual(payload["last_success_at"], succeeded_at)
        self.status.enter("speech_wait", 30)
        self.now += 31
        self.assertTrue(self.status.cycle_blocked())
        self.status.finish(1, 120)
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)
        self.assertEqual(read_live(self.path)["last_success_at"], succeeded_at)

    def test_restart_overwrites_a_previous_ready_record(self):
        self.status.finish(0, 3720)
        self.status.close()
        restarted = Liveness(self.path)
        self.addCleanup(restarted.close)
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)
        self.assertIsNone(json.loads(self.path.read_text())["last_success_at"])

    def test_reader_rejects_missing_invalid_and_future_records_content_free(self):
        for content in ("[]", "{", '{"ready":true,"failed":0,"phase":"x"}'):
            self.path.write_text(content)
            with self.assertRaisesRegex(RuntimeError, "service is unready"):
                read_healthy(self.path)
        self.status.enter("publication", 600, ready=True)
        for value in (2000, "not a number", float("nan")):
            payload = json.loads(self.path.read_text())
            payload["checked_at"] = value
            self.path.write_text(json.dumps(payload))
            with self.assertRaises(RuntimeError):
                read_healthy(self.path)
        self.path.unlink()
        with self.assertRaises(RuntimeError):
            read_healthy(self.path)

    def test_audio_checker_requires_both_live_services(self):
        worker_status = Liveness(self.root / "speech/worker-health.json")
        self.addCleanup(worker_status.close)
        self.status.enter("speech_wait", 43200, ready=True)
        worker_status.enter("transcribing", 43200, ready=True)
        with patch.dict(
            os.environ, {"HEALTH_PATH": str(self.path), "SPEECH_ROOT": str(self.root / "speech")}
        ):
            health.main()
            worker_status.fail()
            with self.assertRaises(SystemExit):
                health.main()

    def test_worker_checker_rejects_stale_and_stalled_health(self):
        self.status.enter("transcribing", 43200, ready=True)
        worker.health_check(self.path)
        self.now += 121
        with self.assertRaises(SystemExit):
            worker.health_check(self.path)
        self.now += 43200
        self.status.write()
        with self.assertRaises(SystemExit):
            worker.health_check(self.path)

    def test_real_worker_dispatch_keeps_long_fake_transcription_active(self):
        requests = self.root / "requests"
        requests.mkdir()
        (requests / ("a" * 64 + "-" + "b" * 64 + ".json")).write_text("{}")

        def transcribe(*args):
            self.now += 1801
            self.status.write()
            payload = read_healthy(self.path)
            self.assertEqual(payload["phase"], "transcribing")
            self.assertIsNone(payload["last_success_at"])
            return True

        with (
            patch.object(worker, "parse_request", return_value={"synthetic": True}),
            patch.object(worker, "process_request", side_effect=transcribe),
        ):
            self.assertEqual(
                worker.run_cycle(
                    self.root,
                    Mock(),
                    TranscriptionOptions(),
                    "worker",
                    Mock(),
                    status=self.status,
                    processing_timeout=43200,
                ),
                (1, 0),
            )
        self.assertEqual(list(requests.glob("*.json")), [])

    def test_worker_wait_is_bounded_and_allows_initialization(self):
        with (
            patch.object(speech_client, "read_live", side_effect=[RuntimeError(), {}]),
            patch.object(speech_client.time, "sleep"),
        ):
            speech_client.wait_for_worker(self.root)
        with (
            patch.object(speech_client, "read_live", side_effect=RuntimeError()),
            patch.object(speech_client.time, "monotonic", side_effect=[0, 121]),
            self.assertRaisesRegex(RuntimeError, "did not become ready"),
        ):
            speech_client.wait_for_worker(self.root)

    def test_speech_wait_detects_a_dead_dependency_before_recording_timeout(self):
        with self.assertRaisesRegex(RuntimeError, "service is unready"):
            await_result(self.root, "a" * 64, TranscriptionOptions(), 43200)

    def test_failed_request_does_not_fail_an_unrelated_live_request(self):
        options = TranscriptionOptions()
        failed_hash, valid_hash = "a" * 64, "b" * 64
        worker_status = Liveness(self.root / "worker-health.json")
        self.addCleanup(worker_status.close)
        worker_status.enter("idle", 125, ready=True)
        (self.root / "worker-identity.json").write_text(json.dumps({"identity": "a" * 64}))
        speech_client.ensure_requested(
            self.root, failed_hash, options, f"recordings/{failed_hash}.wav"
        )
        with self.assertLogs(worker.LOG):
            self.assertEqual(
                worker.run_cycle(
                    self.root,
                    worker.FakeBackend(),
                    options,
                    "a" * 64,
                    DEFAULT_LIMITS,
                    decode=False,
                    status=worker_status,
                ),
                (0, 1),
            )
        speech_client.wait_for_worker(self.root)
        with self.assertRaises(speech_client.SpeechProcessingError):
            await_result(self.root, failed_hash, options, 43200)

        source = self.root / "valid.wav"
        source.write_bytes(b"synthetic audio")
        valid_hash = file_revision(str(source))
        reference = speech_client.stage_recording(self.root, source, valid_hash, "wav", 1024)
        speech_client.ensure_requested(self.root, valid_hash, options, reference)

        def progress(_seconds):
            read_live(worker_status.path)
            with self.assertRaises(RuntimeError):
                read_healthy(worker_status.path)
            self.assertEqual(
                worker.run_cycle(
                    self.root,
                    worker.FakeBackend(),
                    options,
                    "a" * 64,
                    DEFAULT_LIMITS,
                    decode=False,
                    status=worker_status,
                ),
                (1, 0),
            )

        with patch.object(speech_client.time, "sleep", side_effect=progress) as sleep:
            self.assertIsNotNone(await_result(self.root, valid_hash, options, 43200))
        sleep.assert_called_once()
        self.now += 121
        with self.assertRaises(RuntimeError):
            read_live(worker_status.path)
        worker_status.enter("transcribing", 1)
        self.now += 2
        worker_status.write()
        with self.assertRaises(RuntimeError):
            read_live(worker_status.path)

    def test_invalid_timeout_configuration_is_rejected(self):
        for name in ("SPEECH_TIMEOUT_SEC", "AUDIO_SYNC_TIMEOUT_SEC", "AUDIO_PHASE_TIMEOUT_SEC"):
            with (
                self.subTest(name=name),
                patch.dict(os.environ, {"REDACTIONS_FILE": "/redactions", name: "0"}),
                self.assertRaisesRegex(ValueError, "must be positive"),
            ):
                publisher.Settings.from_env()

    def test_remote_probe_is_bounded_and_never_exposes_listing(self):
        with patch("karpathy_wiki_ingest_audio.connector.subprocess.run") as run:
            probe("Recordings")
        self.assertEqual(run.call_args.kwargs["timeout"], 60)
        self.assertEqual(run.call_args.kwargs["stdout"], -3)
        self.assertEqual(run.call_args.kwargs["stderr"], -3)

    def test_sync_execution_is_bounded_not_just_its_health_record(self):
        with patch("karpathy_wiki_ingest_audio.connector.subprocess.run") as run:
            synchronize(self.root, "Recordings", timeout_seconds=123)
        self.assertEqual(run.call_args.kwargs["timeout"], 123)
        with (
            patch(
                "karpathy_wiki_ingest_audio.connector.subprocess.run",
                side_effect=subprocess.TimeoutExpired("rclone", 123),
            ),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            synchronize(self.root, "Recordings", timeout_seconds=123)

    def test_sync_includes_only_discoverable_audio(self):
        with patch("karpathy_wiki_ingest_audio.connector.subprocess.run") as run:
            synchronize(self.root, "Recordings")
        command = run.call_args.args[0]
        filters = [command[index + 1] for index, flag in enumerate(command) if flag == "--filter"]
        self.assertEqual(
            set(filters[:-1]),
            {"+ {{[^/]*[^/.][^/]*}}" + suffix for suffix in DEFAULT_LIMITS.allowed_extensions},
        )
        self.assertEqual(filters[-1], "- *")
        self.assertIn("--ignore-case", command)
        self.assertNotIn("--delete-excluded", command)
        self.assertEqual(command[command.index("--retries") + 1], "3")
        self.assertEqual(command[command.index("--low-level-retries") + 1], "10")
        self.assertTrue(run.call_args.kwargs["check"])

    def test_startup_grace_covers_bounded_dependency_and_probe_checks(self):
        compose = Path(__file__).resolve().parents[2] / "compose.yaml"
        audio = (
            compose.read_text().split("\n  audio-ingest:", 1)[1].split("\n  audio-speech:", 1)[0]
        )
        self.assertIn("start_period: 4m", audio)
        self.assertGreater(4 * 60, 120 + 60)


class StartupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.state_path = root / "state.sqlite3"
        self.settings = publisher.Settings(
            incoming=root / "incoming",
            sanitized=root / "sources",
            quarantine=root / "quarantine",
            mapping=root / "mapping",
            speech_root=root / "speech",
            speech_timeout=43200,
            interval=3600,
            redactions=root / "redactions",
            health_path=root / "health.json",
            state_path=self.state_path,
        )
        self.settings.redactions.write_text(
            '{"people":[{"values":["Synthetic Person"],"replacement":"[PERSON]"}]}'
        )
        self.settings.speech_root.mkdir()
        (self.settings.speech_root / "worker-identity.json").write_text(
            json.dumps({"identity": "a" * 64})
        )

    def run_audio(self, *, once=False, synchronize=None):
        stop = Mock(is_set=lambda: False, wait=lambda _: True)
        with (
            patch.object(publisher.Settings, "from_env", return_value=self.settings),
            patch.object(publisher, "install_stop_handler", return_value=stop),
            patch.object(publisher, "probe"),
            patch.object(publisher, "synchronize", side_effect=synchronize),
            patch.dict(os.environ, {"WEBDAV_PATH": "Recordings"}),
        ):
            publisher.run(once=once)

    def speech_poll(self, status, backend):
        stop = Mock(is_set=lambda: False, wait=lambda _: True)
        with (
            patch.object(worker, "worker_backend", return_value=backend),
            patch.object(worker, "install_stop_handler", return_value=stop),
        ):
            worker.run_monitored(self.settings.speech_root, once=False, status=status)

    def assert_compose_health(self, *, audio=0, speech=0):
        worker_health = self.settings.speech_root / "worker-health.json"
        environment = os.environ | {
            "HEALTH_PATH": str(self.settings.health_path),
            "SPEECH_ROOT": str(self.settings.speech_root),
        }
        for module, arguments, expected in (
            ("karpathy_wiki_ingest_audio.health", [], audio),
            ("karpathy_wiki_speech", ["--health-check", str(worker_health)], speech),
        ):
            check = subprocess.run(
                [sys.executable, "-m", module, *arguments],
                env=environment,
                capture_output=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(check.returncode, expected, (module, check.stderr))

    def current_job(self, store):
        anonymizer = publisher.TargetedAnonymizer.from_file(self.settings.redactions)
        inventory = publisher.audio_inventory(self.settings.incoming, DEFAULT_LIMITS)
        return store.job_by_idempotency_key(
            publisher.cycle_idempotency_key(anonymizer.fingerprint, inventory)
        )

    def exercise_pipeline(self, backend, worker_status, **kwargs):
        self.speech_poll(worker_status, backend)
        with patch.object(
            speech_client.time,
            "sleep",
            side_effect=lambda _: self.speech_poll(worker_status, backend),
        ):
            self.run_audio(**kwargs)

    def test_only_hosted_input_rejection_is_ready_even_after_durable_restart(self):
        self.settings.incoming.mkdir()
        (self.settings.incoming / "bad.wav").write_bytes(b"synthetic overlong recording")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        with (
            patch.object(
                worker.FakeBackend,
                "transcribe",
                side_effect=HostedInputLimitError("private detail"),
            ),
            self.assertLogs("karpathy-wiki-speech", level="ERROR") as speech_logs,
            self.assertLogs(publisher.LOG, level="ERROR") as audio_logs,
        ):
            self.exercise_pipeline(worker.FakeBackend(), status)
        self.assertIn("HostedInputLimitError", "\n".join(speech_logs.output))
        self.assertIn("was quarantined", "\n".join(audio_logs.output))
        self.assertNotIn("private detail", "\n".join(speech_logs.output + audio_logs.output))
        self.assertFalse((self.settings.sanitized / "current").exists())
        self.assertFalse((self.settings.sanitized / "manifest.json").exists())
        self.assertEqual(len(list(self.settings.quarantine.glob("*.error"))), 1)
        self.assertEqual(len(list((self.settings.speech_root / "failures").glob("*.json"))), 1)

        self.assert_compose_health()
        for path in (status.path, self.settings.health_path):
            payload = read_healthy(path)
            self.assertEqual(payload["failed"], 1)
            self.assertIsNone(payload["last_success_at"])

        for job_state in ("pending", "dead"):
            with self.subTest(state=job_state):
                with closing(StateStore.open(self.state_path)) as store:
                    job = self.current_job(store)
                    self.assertEqual(job.state, job_state)
                    self.assertEqual(job.last_error, "quarantined:1")
                self.settings.health_path.unlink()
                with self.assertRaises(SystemExit) as caught:
                    self.run_audio(
                        once=True, synchronize=lambda *args, **kwargs: self.assert_compose_health()
                    )
                self.assertEqual(caught.exception.code, 1)
                self.assert_compose_health()
                self.assertIsNone(read_healthy(self.settings.health_path)["last_success_at"])
                if job_state == "pending":
                    with closing(StateStore.open(self.state_path)) as store:
                        lease = store.claim(job.id, "test", now=job.next_attempt_at)
                        assert lease is not None
                        store.fail(
                            lease.id, job.last_error, now=job.next_attempt_at, max_attempts=1
                        )

    def test_mixed_workload_caches_later_recording_and_keeps_complete_generation(self):
        self.settings.incoming.mkdir()
        (self.settings.incoming / "previous.wav").write_bytes(b"synthetic previous")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        backend = SelectiveBackend()
        self.exercise_pipeline(backend, status)
        current = self.settings.sanitized / "current"
        previous = current.readlink()
        manifest_path = self.settings.sanitized / "manifest.json"
        manifest = manifest_path.read_bytes()

        (self.settings.incoming / "a-bad.wav").write_bytes(b"synthetic rejection")
        later = self.settings.incoming / "z-good.wav"
        later.write_bytes(b"synthetic later")
        with self.assertRaises(SystemExit) as caught:
            self.exercise_pipeline(backend, status, once=True)
        self.assertEqual(caught.exception.code, 1)
        self.assertIsNotNone(
            speech_client.load_result(
                self.settings.speech_root, file_revision(str(later)), publisher.speech_options()
            )
        )
        self.assertEqual(current.readlink(), previous)
        self.assertEqual(manifest_path.read_bytes(), manifest)
        self.assert_compose_health()

    def test_hosted_duration_skip_publishes_other_audio_and_preserves_previous_revision(self):
        def decode(path, *_):
            recording = path.read_bytes()
            duration = 20 if recording == b"synthetic overlong" else 2
            return DecodedAudio(
                duration_seconds=duration, input_bytes=len(recording), format_name="wav"
            )

        payload = {
            "model": "voxtral-mini-2602",
            "text": "Test.",
            "language": "en",
            "segments": [{"type": "transcription_segment", "text": "Test.", "start": 0, "end": 1}],
        }
        transport = Mock(return_value=(200, {}, json.dumps(payload).encode()))
        decode_audio = patch.object(worker, "decode_for", side_effect=decode)
        decode_audio.start()
        self.addCleanup(decode_audio.stop)

        self.settings.incoming.mkdir()
        previous = self.settings.incoming / "previous.wav"
        previous.write_bytes(b"synthetic previous")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        backend = MistralBackend(api_key="synthetic", max_duration_seconds=10, transport=transport)
        self.exercise_pipeline(backend, status)
        published = publisher.read_publication(self.settings.sanitized)
        assert published is not None
        previous_id, previous_item = next(iter(published.items.items()))

        previous.write_bytes(b"synthetic overlong")
        (self.settings.incoming / "new-overlong.wav").write_bytes(b"synthetic overlong")
        (self.settings.incoming / "good.wav").write_bytes(b"synthetic good")
        self.exercise_pipeline(backend, status, once=True)
        current = publisher.read_publication(self.settings.sanitized)
        assert current is not None
        self.assertNotEqual(current.directory, published.directory)
        self.assertEqual(len(current.items), 2)
        self.assertEqual(
            current.items[previous_id]["source_revision"], previous_item["source_revision"]
        )
        self.assertNotIn(previous_id, current.revoked)
        self.assertFalse(list(self.settings.quarantine.glob("*.error")))
        for path in (status.path, self.settings.health_path):
            self.assertEqual(read_healthy(path)["failed"], 0)
        with closing(StateStore.open(self.state_path)) as store:
            self.assertEqual(self.current_job(store).state, "succeeded")
        self.assertEqual(transport.call_count, 2)

        self.exercise_pipeline(backend, status, once=True)
        unchanged = publisher.read_publication(self.settings.sanitized)
        assert unchanged is not None
        self.assertEqual(unchanged.directory, current.directory)

        raised_limit = MistralBackend(
            api_key="synthetic", max_duration_seconds=30, transport=transport
        )
        self.exercise_pipeline(raised_limit, status, once=True)
        retried = publisher.read_publication(self.settings.sanitized)
        assert retried is not None
        self.assertEqual(len(retried.items), 3)
        self.assertNotIn("overlong_worker", retried.metadata)
        self.assertEqual(transport.call_count, 3)

    def test_skipped_recording_does_not_collide_with_a_published_transcript_path(self):
        self.settings.redactions.write_text(
            '{"people":[{"values":["Alice","Bob"],"replacement":"[PERSON]"}]}'
        )
        self.settings.incoming.mkdir()
        (self.settings.incoming / "Alice.wav").write_bytes(b"synthetic accepted")
        (self.settings.incoming / "Bob.wav").write_bytes(b"synthetic overlong")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        self.exercise_pipeline(SelectiveBackend(), status, once=True)
        published = publisher.read_publication(self.settings.sanitized)
        assert published is not None
        self.assertEqual(len(published.items), 1)
        self.assertFalse(list(self.settings.quarantine.glob("*.error")))
        self.assertEqual(read_healthy(self.settings.health_path)["failed"], 0)

    def test_worker_once_exits_nonzero_for_a_recording_rejection(self):
        source = self.settings.incoming / "limit.wav"
        source.parent.mkdir()
        source.write_bytes(b"synthetic recording")
        digest = file_revision(str(source))
        root = self.settings.speech_root
        reference = speech_client.stage_recording(root, source, digest, "wav", 1024)
        speech_client.ensure_requested(root, digest, TranscriptionOptions(), reference)
        result = subprocess.run(
            [sys.executable, "-m", "karpathy_wiki_speech", "--once"],
            env=os.environ
            | {"SPEECH_BACKEND": "fake", "SPEECH_MAX_BYTES": "1", "SPEECH_ROOT": str(root)},
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"LimitExceededError", result.stderr)
        self.assert_compose_health(audio=1)
        self.assertIsNone(read_healthy(root / "worker-health.json")["last_success_at"])

    def test_worker_result_write_failure_blocks_both_checks_and_survives_audio_restart(self):
        self.settings.incoming.mkdir()
        (self.settings.incoming / "valid.wav").write_bytes(b"synthetic recording")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        backend = worker.FakeBackend()
        with patch.object(worker, "write_result", side_effect=PermissionError("synthetic failure")):
            self.exercise_pipeline(backend, status)
        # Empty polls must not clear the system failure that rejected the only request.
        self.speech_poll(status, backend)
        self.assert_compose_health(audio=1, speech=1)
        with closing(StateStore.open(self.state_path)) as store:
            job = self.current_job(store)
            self.assertEqual(job.last_error, "publication:SourceOperationalError")
        status.close()
        restarted = Liveness(status.path)
        self.addCleanup(restarted.close)
        self.speech_poll(restarted, backend)
        self.settings.health_path.unlink()
        self.run_audio(synchronize=lambda *args, **kwargs: self.assert_compose_health(audio=1))
        self.assert_compose_health(audio=1)

    def test_publication_write_failure_remains_blocking_alongside_recording_rejection(self):
        source = self.settings.incoming / "a-bad.wav"
        source.parent.mkdir()
        source.write_bytes(b"synthetic rejection")
        (source.parent / "z-good.wav").write_bytes(b"synthetic success")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        private_path = str(source.with_name("PRIVATE_PUBLICATION_PATH"))
        with (
            patch.object(
                publisher,
                "write_generation_metadata",
                side_effect=PermissionError(13, "PRIVATE_PUBLICATION_DETAIL", private_path),
            ),
            self.assertLogs(publisher.LOG, level="ERROR") as logs,
        ):
            self.exercise_pipeline(SelectiveBackend(), status)
        self.assertIn("Audio processing failed: PermissionError", logs.output[-1])
        self.assertNotIn("PRIVATE_PUBLICATION", "\n".join(logs.output))
        self.assertTrue(all(record.exc_info is None for record in logs.records))
        self.assert_compose_health(audio=1)
        self.assertFalse((self.settings.sanitized / "current").exists())
        with closing(StateStore.open(self.state_path)) as store:
            job = self.current_job(store)
            self.assertEqual(job.last_error, "publication:PermissionError")

    def test_published_job_retries_mapping_write_after_restart(self):
        self.settings.incoming.mkdir()
        (self.settings.incoming / "valid.wav").write_bytes(b"synthetic recording")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        now = 1000
        save_mapping = publisher.save_mapping
        with (
            patch.object(publisher, "time", wraps=publisher.time) as clock,
            patch("karpathy_wiki_ingest.state._now", side_effect=lambda: now),
            patch.object(
                publisher, "publish_generation", wraps=publisher.publish_generation
            ) as publish,
            patch.object(publisher, "save_mapping", side_effect=PermissionError) as persist,
        ):
            clock.time.side_effect = lambda: now
            self.exercise_pipeline(worker.FakeBackend(), status)
            active = (self.settings.sanitized / "current").readlink()
            manifest = (self.settings.sanitized / "manifest.json").read_bytes()
            source_ids = publisher.load_mapping(self.settings.mapping)
            self.assertIn("valid.wav", source_ids)
            self.assert_compose_health(audio=1)
            with closing(StateStore.open(self.state_path)) as store:
                job = self.current_job(store)
                self.assertEqual(
                    (job.state, job.attempts, job.next_attempt_at), ("pending", 1, 1060)
                )
                self.assertEqual(job.last_error, "publication:PermissionError")

            def restart():
                self.settings.health_path.unlink()
                self.run_audio(
                    synchronize=lambda *args, **kwargs: self.assert_compose_health(audio=1)
                )

            now = 1059
            restart()
            persist.assert_called_once()
            self.assert_compose_health(audio=1)

            now = 1060
            restart()
            self.assertEqual(persist.call_count, 2)
            self.assert_compose_health(audio=1)
            self.assertIsNone(read_live(self.settings.health_path)["last_success_at"])
            with closing(StateStore.open(self.state_path)) as store:
                job = store.job(job.id)
                self.assertEqual(
                    (job.state, job.attempts, job.next_attempt_at), ("pending", 2, 1180)
                )
                self.assertEqual(job.last_error, "publication:PermissionError")

            now = 1180
            persist.side_effect = save_mapping
            restart()
            self.assertEqual(persist.call_count, 3)
            self.assertEqual(persist.call_args.args, (self.settings.mapping, source_ids))
            self.assert_compose_health()
            self.assertIsNotNone(read_healthy(self.settings.health_path)["last_success_at"])
            publish.assert_called_once()
            self.assertEqual((self.settings.sanitized / "current").readlink(), active)
            self.assertEqual((self.settings.sanitized / "manifest.json").read_bytes(), manifest)
            self.assertEqual(publisher.load_mapping(self.settings.mapping), source_ids)
            with closing(StateStore.open(self.state_path)) as store:
                job = store.job(job.id)
                self.assertEqual((job.state, job.attempts), ("succeeded", 3))

    def test_inventory_quarantine_cannot_clear_a_durable_publication_fault(self):
        source = self.settings.incoming / "valid.wav"
        source.parent.mkdir()
        source.write_bytes(b"synthetic recording")
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        backend = SelectiveBackend()
        with patch.object(publisher, "save_mapping", side_effect=PermissionError) as persist:
            self.exercise_pipeline(backend, status)
            self.assert_compose_health(audio=1)
            with closing(StateStore.open(self.state_path)) as store:
                original = self.current_job(store)
                self.assertEqual(original.last_error, "publication:PermissionError")

            source.write_bytes(b"synthetic rejection")
            self.exercise_pipeline(backend, status)
            self.assert_compose_health(audio=1)
            persist.assert_called_once()
            with closing(StateStore.open(self.state_path)) as store:
                rejected = self.current_job(store)
                self.assertEqual(rejected.last_error, "quarantined:1")
                self.assertEqual(store.job(original.id).state, "superseded")

            self.settings.health_path.unlink()
            self.run_audio(synchronize=lambda *args, **kwargs: self.assert_compose_health(audio=1))
            self.assert_compose_health(audio=1)
            self.assertIsNone(read_live(self.settings.health_path)["last_success_at"])
            persist.assert_called_once()

        # Returning to the original inventory can finish the interrupted write.
        source.write_bytes(b"synthetic recording")
        self.exercise_pipeline(backend, status)
        self.assert_compose_health()
        self.assertIsNotNone(read_healthy(self.settings.health_path)["last_success_at"])

        # A later recording rejection does not resurrect the resolved fault.
        source.write_bytes(b"synthetic rejection")
        self.settings.health_path.unlink()
        self.exercise_pipeline(
            backend, status, synchronize=lambda *args, **kwargs: self.assert_compose_health()
        )
        self.assert_compose_health()

    def test_unavailable_mapping_blocks_startup_before_sync(self):
        status = Liveness(self.settings.speech_root / "worker-health.json")
        self.addCleanup(status.close)
        self.speech_poll(status, worker.FakeBackend())
        self.settings = replace(
            self.settings, mapping=self.settings.mapping.with_name("PRIVATE_AUDIO_MAPPING")
        )
        self.settings.mapping.mkdir()
        (self.settings.mapping / "sources.json").mkdir()
        synchronize = Mock()
        with self.assertLogs(publisher.LOG, level="ERROR") as logs:
            self.run_audio(synchronize=synchronize)
        self.assertEqual(
            logs.output,
            ["ERROR:karpathy-wiki-audio:Audio source mapping read failed: IsADirectoryError"],
        )
        self.assertNotIn(str(self.settings.mapping), "\n".join(logs.output))
        self.assertIsNone(logs.records[0].exc_info)
        synchronize.assert_not_called()
        self.assertTrue(read_live(self.settings.health_path)["blocking_failure"])
        self.assert_compose_health(audio=1)

    def test_fresh_store_does_not_scan_backlog_before_readiness(self):
        assert self.settings.state_path is not None
        store = StateStore.open(self.settings.state_path)
        self.addCleanup(store.close)
        with patch.object(publisher, "audio_inventory") as inventory:
            publisher.restore_current_failure(store, self.settings, Mock(), Mock(), Mock(), Mock())
        inventory.assert_not_called()

    def test_unreadable_failure_state_stays_unhealthy_during_sync(self):
        def sync(*args, **kwargs):
            with self.assertRaises(RuntimeError):
                read_healthy(self.settings.health_path)

        with (
            patch.object(publisher.Settings, "from_env", return_value=self.settings),
            patch.object(
                publisher, "install_stop_handler", return_value=Mock(is_set=lambda: False)
            ),
            patch.object(
                publisher.StateStore,
                "job_by_idempotency_key",
                side_effect=sqlite3.OperationalError(),
            ),
            patch.object(publisher.StateStore, "metrics", return_value={"failed_jobs": 1}),
            patch.object(publisher, "probe"),
            patch.object(publisher, "wait_for_worker"),
            patch.object(publisher, "synchronize", side_effect=sync) as synchronization,
            patch.object(publisher, "process_cycle", return_value=(0, 0, False)),
            patch.dict(os.environ, {"WEBDAV_PATH": "Recordings"}),
            self.assertLogs(publisher.LOG),
            self.assertRaises(SystemExit),
        ):
            publisher.run(once=True)
        synchronization.assert_called_once()

    def test_restart_restores_only_current_unresolved_failures_before_sync(self):
        anonymizer = publisher.TargetedAnonymizer.from_file(self.settings.redactions)
        key = publisher.cycle_idempotency_key(anonymizer.fingerprint, {})
        assert self.settings.state_path is not None
        for state in ("dead", "pending", "leased", "succeeded", "superseded", "historical"):
            with self.subTest(state=state):
                store = StateStore.open(self.settings.state_path)
                job, _ = store.enqueue("ingest", {"provider": "audio"}, idempotency_key=key)
                if job.state in ("dead", "succeeded", "superseded"):
                    job = store.rearm(job.id)
                lease = store.claim(job.id, "test")
                assert lease is not None
                if state == "succeeded":
                    store.complete(lease.id)
                else:
                    error = (
                        "quarantined:1"
                        if state in ("superseded", "historical")
                        else "publication:OSError"
                    )
                    store.fail(lease.id, error, max_attempts=1 if state == "dead" else 5)
                    if state == "superseded":
                        store.supersede(job.id)
                    elif state == "leased":
                        store.claim(job.id, "retry", now=int(publisher.time.time()) + 61)
                    elif state == "historical":
                        # The failed inventory no longer matches the snapshot.
                        (self.settings.incoming / "new.mp3").write_bytes(b"new recording")
                store.close()

                def sync(*args, state=state, **kwargs):
                    if state in ("dead", "pending", "leased"):
                        with self.assertRaises(RuntimeError):
                            read_healthy(self.settings.health_path)
                    else:
                        read_healthy(self.settings.health_path)

                with (
                    patch.object(publisher.Settings, "from_env", return_value=self.settings),
                    patch.object(
                        publisher, "install_stop_handler", return_value=Mock(is_set=lambda: False)
                    ),
                    patch.object(publisher, "probe"),
                    patch.object(publisher, "wait_for_worker"),
                    patch.object(publisher, "synchronize", side_effect=sync) as synchronization,
                    patch.object(
                        publisher,
                        "process_cycle",
                        side_effect=publisher.process_cycle
                        if state in ("dead", "pending", "leased")
                        else lambda *args, **kwargs: (0, 0, False),
                    ),
                    patch.dict(os.environ, {"WEBDAV_PATH": "Recordings"}),
                    self.assertRaises(SystemExit)
                    if state in ("dead", "pending", "leased")
                    else nullcontext(),
                ):
                    publisher.run(once=True)
                synchronization.assert_called_once()
                if state in ("dead", "pending", "leased"):
                    with self.assertRaises(RuntimeError):
                        read_healthy(self.settings.health_path)
                else:
                    read_healthy(self.settings.health_path)
                # Each subtest starts with an independent durable store.
                self.settings.state_path.unlink()

    def test_rclone_errors_do_not_log_private_arguments_or_tracebacks(self):
        command = ["rclone", "sync", "webdav:PRIVATE_REMOTE", "/PRIVATE_LOCAL"]
        for operation in ("probe", "synchronize"):
            for error in (
                subprocess.CalledProcessError(1, command, stderr="PRIVATE_STDERR"),
                subprocess.TimeoutExpired(command, 60, stderr="PRIVATE_STDERR"),
            ):
                with (
                    self.subTest(operation=operation, error=type(error).__name__),
                    patch.object(publisher.Settings, "from_env", return_value=self.settings),
                    patch.object(
                        publisher, "install_stop_handler", return_value=Mock(is_set=lambda: False)
                    ),
                    patch.object(publisher, "wait_for_worker"),
                    patch.object(publisher, "probe"),
                    patch.object(publisher, "synchronize"),
                    patch.object(publisher, operation, side_effect=error),
                    patch.dict(os.environ, {"WEBDAV_PATH": "PRIVATE_REMOTE"}),
                    self.assertLogs(publisher.LOG) as logs,
                    self.assertRaises(SystemExit),
                ):
                    publisher.run(once=True)
                self.assertIn(type(error).__name__, "\n".join(logs.output))
                self.assertNotIn("PRIVATE_", "\n".join(logs.output))
                self.assertTrue(all(record.exc_info is None for record in logs.records))
                with self.assertRaises(RuntimeError):
                    read_healthy(self.settings.health_path)

    def test_broken_state_stays_unhealthy_during_long_work(self):
        def sync(*args, **kwargs):
            with self.assertRaises(RuntimeError):
                read_healthy(self.settings.health_path)

        with (
            patch.object(publisher.Settings, "from_env", return_value=self.settings),
            patch.object(
                publisher, "install_stop_handler", return_value=Mock(is_set=lambda: False)
            ),
            patch.object(publisher.StateStore, "open", side_effect=OSError("private")),
            patch.object(publisher, "probe"),
            patch.object(publisher, "wait_for_worker"),
            patch.object(publisher, "synchronize", side_effect=sync) as synchronization,
            patch.object(publisher, "process_cycle", return_value=(0, 0, False)),
            patch.dict(os.environ, {"WEBDAV_PATH": "Recordings"}),
            self.assertLogs(publisher.LOG),
            self.assertRaises(SystemExit),
        ):
            publisher.run(once=True)
        self.assertEqual(json.loads(self.settings.health_path.read_text())["failed"], 1)
        synchronization.assert_called_once()

    def test_sync_timeout_records_failure_and_retries_without_losing_state(self):
        stop = Mock()
        stop.is_set.return_value = False
        observed = []

        def wait(interval):
            self.assertEqual(interval, 3600)
            observed.append(json.loads(self.settings.health_path.read_text())["failed"])
            return len(observed) == 2

        stop.wait.side_effect = wait
        with (
            patch.object(publisher.Settings, "from_env", return_value=self.settings),
            patch.object(publisher, "install_stop_handler", return_value=stop),
            patch.object(publisher, "probe"),
            patch.object(publisher, "wait_for_worker"),
            patch.object(
                publisher,
                "synchronize",
                side_effect=[subprocess.TimeoutExpired("rclone", 3600), None],
            ) as sync,
            patch.object(publisher, "process_cycle", return_value=(0, 0, False)) as process,
            patch.dict(os.environ, {"WEBDAV_PATH": "Recordings"}),
            self.assertLogs(publisher.LOG) as logs,
        ):
            publisher.run(once=False)
        self.assertEqual(observed, [1, 0], logs.output)
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(sync.call_args.kwargs["timeout_seconds"], 3600)
        process.assert_called_once()
        self.assertIsNotNone(self.settings.state_path)
        assert self.settings.state_path is not None
        self.assertTrue(self.settings.state_path.is_file())
