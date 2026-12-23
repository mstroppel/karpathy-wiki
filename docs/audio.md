# Audio ingest

Selected WebDAV audio recordings become transcribed,
optionally speaker-diarized Markdown sources. Transcription runs on the
speech worker of this stack with one of two explicitly selected backends:
the default local backend (faster-whisper with CTranslate2) keeps every
recording on this host, while the opt-in hosted backend uploads the
raw recording to the Mistral speech-to-text service **before** redaction.
The existing wiki ingest flow imports the published sources; transcription
alone never writes wiki pages.

See `docs/audio-ingest-concept.md` for the full concept and boundaries.

## Enable the audio profile

1. Upload the consented recordings to a WebDAV folder (default
   `Recordings`; the audio connector uses the same WebDAV credentials as
   the Markdown provider but keeps its own private raw directory).
2. Configure WebDAV access and `REDACTIONS_FILE` as for the WebDAV source
   provider (see [configuration](configuration.md#secrets)).
3. Enable the profile:

   ```env
   COMPOSE_PROFILES=webdav,audio
   AUDIO_WEBDAV_PATH=Recordings
   ```

4. Start the stack and run one cycle manually first:

   ```bash
   ./karpathy-wiki.sh up -d
   docker compose --profile audio run --rm audio-ingest audio --once
   ```

Then ask OpenCode to ingest `/knowledge/sources/audio` like any other
source. A failed cycle keeps the last successful generation active and
reports the failure content-free through the health record and retry backoff.
The [local Mistral duration check](#service-input-limits) skips an overlong
recording without failing the cycle.

## Processing options

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUDIO_WEBDAV_PATH` | `Recordings` | WebDAV folder scanned for audio files |
| `AUDIO_SYNC_INTERVAL` | `1h` | Pause after each completed daemon cycle (for example, `1m`) |
| `AUDIO_SYNC_TIMEOUT_SEC` | `3600` | Health deadline for one WebDAV synchronization phase |
| `AUDIO_PHASE_TIMEOUT_SEC` | `600` | Health deadline per local inventory item, rendering or publication phase |
| `SPEECH_TIMEOUT_SEC` | `43200` | Provider wait and worker health deadline per recording, not per backlog |
| `AUDIO_LANGUAGE` | auto-detect | ISO code passed to the speech worker (see below) |
| `AUDIO_DIARIZE` | `0` | Request anonymous speaker-turn diarization |
| `AUDIO_MAX_BYTES` | `536870912` | Reject larger recordings content-free |
| `AUDIO_MAX_DURATION_SECONDS` | `14400` | Reject longer recordings content-free |
| `SPEECH_BACKEND` | `faster-whisper` | Speech backend: `faster-whisper`, `mistral` (opt-in hosted), or `fake` |
| `SPEECH_LOG_LEVEL` | `INFO` | Worker log level: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`; `DEBUG` adds request exception messages and tracebacks |
| `SPEECH_MODEL` | `small` | faster-whisper model preset (see below) |
| `SPEECH_DEVICE` | `cpu` | Only `cpu` is currently supported by the shipped speech image |
| `SPEECH_COMPUTE_TYPE` | `int8` | CTranslate2 compute type for CPU transcription |
| `HUGGINGFACE_TOKEN` | – | Only needed for diarization model downloads |

Cycles run sequentially: the daemon synchronizes WebDAV, waits for each
recording's speech result (or failure/timeout), and finishes publication
before waiting `AUDIO_SYNC_INTERVAL`. Setting it to `1m` means the next
sync starts one minute after the previous cycle finishes, even when
transcription takes longer than a minute. Interval ticks do not start
overlapping cycles or accumulate scheduled jobs. Unchanged recordings
reuse cached results, and the speech worker processes queued requests one
at a time. A provider timeout does not cancel the worker's request; retries
reuse the queued request or its completed result.

Model presets: start with `small` (multilingual, `int8` on CPU).
Only CPU deployment is currently supported; CUDA deployment is tracked in
[#130](https://github.com/mstroppel/karpathy-wiki/issues/130).
Larger models and Whisper V3 Turbo quality presets should be benchmarked
on the actual host before adoption (the concept doc records the host-trial
caveat). Model files are downloaded
once into the persistent model cache (`DATA_ROOT/models/audio`); their
licenses require acceptance for diarization models.

Speaker diarization with pyannote.audio identifies speaker *turns*, not
people; ambiguous or overlapping speech is marked as unknown rather than
inventing a speaker, and clusters are never mapped to identities. It
additionally requires a pinned pyannote installation on the speech worker
image and an HF token accepted for the model license; until that host trial
happens, diarization-enabled requests fail content-free.

## Hosted transcription (opt-in, Mistral)

The Mistral backend transcribes through Mistral's hosted speech-to-text
service instead of a local model. It is off by default and only used when
explicitly selected:

```env
COMPOSE_PROFILES=webdav,audio
SPEECH_BACKEND=mistral
SPEECH_MISTRAL_MODEL=voxtral-mini-latest
MISTRAL_API_KEY_FILE=./secrets/mistral-api-key
```

Create the key file and keep it private (mode `0600`), like the Paperless
token:

```bash
printf '%s' 'YOUR-MISTRAL-API-KEY' > ./secrets/mistral-api-key
chmod 600 ./secrets/mistral-api-key
```

`MISTRAL_API_KEY_FILE` names the *host* file that Compose mounts into the
speech worker as `/run/secrets/mistral_api_key`. Without it, the secret falls
back to the tracked, intentionally empty placeholder
`secrets/mistral-api-key.example`, because Compose requires the secret file
to exist even in local-only mode: the audio profile starts without any
Mistral credential, and hosted mode then fails content-free (the key file is
empty) until a real key file is configured. Running the worker outside
Compose may instead set the `MISTRAL_API_KEY` environment variable; the
standard Compose service does not pass that variable through, so Compose
deployments configure the key through the file.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SPEECH_MISTRAL_MODEL` | `voxtral-mini-latest` | Hosted model selection (transcription model id) |
| `MISTRAL_API_KEY_FILE` | `secrets/mistral-api-key.example` | Worker-only API secret file, mounted into the speech worker alone |
| `SPEECH_MISTRAL_BASE_URL` | `https://api.mistral.ai/v1` | Transcription endpoint |
| `SPEECH_MISTRAL_MAX_BYTES` | `524288000` | Input size limit (500 MB conservative default) |
| `SPEECH_MISTRAL_MAX_DURATION_SECONDS` | `3600` | Input duration limit (60 min conservative default) |
| `SPEECH_MISTRAL_TIMEOUT_SECONDS` | `600` | Per-request timeout |
| `SPEECH_MISTRAL_MAX_ATTEMPTS` | `4` | Bounded retry budget for transient failures |

### What leaves the host, and when

This mode is an external service, not local-only processing:

- the staged recording (raw audio) is uploaded over HTTPS to the Mistral
  transcription endpoint **before** any transcript redaction runs. Deny-list
  redaction protects published text, not the audio that was already sent;
- Mistral bills transcription per audio minute, and Mistral's terms of
  service and privacy policy apply to the uploaded recordings. Review both
  (and the [pricing](https://mistral.ai/pricing) page) before enabling this
  for consented recordings;
- what is never sent: WebDAV file names or folder names, provider metadata,
  the redaction configuration, wiki content, or the API key in anything but
  the request header. The upload is the audio bytes under the generic name
  `audio.<ext>`, referenced by content hash locally;
- the API key is a worker-only secret: the Compose file mounts it into the
  `audio-speech` service alone, and it never appears in logs, published
  metadata, cache keys, or worker identity;
- the unredacted answer is stored in the private speech cache exactly like a
  local result. The existing local redaction, validation, and publication
  pipeline then runs unchanged, so published sources stay sanitized and
  unredacted transcripts stay inside `DATA_ROOT/speech`.

Local mode (`SPEECH_BACKEND=faster-whisper`, the default) still sends
nothing off the host. Switching between the two modes is an explicit
configuration change plus a restart of the speech worker.

### Service input limits

The hosted backend accepts WAV, MP3, M4A, FLAC, OGG, and WEBM. The shipped input
limits (500 MB, 60 minutes per request) follow Mistral's documented
guarantees and are deliberately conservative: current Mistral documentation
describes prerecorded transcription of up to three hours, so treat one hour
as an installation default, not as a service maximum. The limits are
enforced alongside the installation's own recording limits
(`AUDIO_MAX_BYTES`, `AUDIO_MAX_DURATION_SECONDS`): the tighter bound wins,
and a recording that violates them is rejected content-free before anything
is uploaded or billed. Lower them per host with
`SPEECH_MISTRAL_MAX_BYTES` and `SPEECH_MISTRAL_MAX_DURATION_SECONDS`;
raising them is possible, but a recording the account does not accept is
then rejected by the API instead (content-free, after the upload started).
When the local Mistral duration check skips a recording, the other recordings
can still publish. A previously published version of the skipped recording
keeps its accepted transcript. Changes to the recording or speech worker
configuration allow it to be considered again.
Note that the general extension list also allows `.m4a`, `.mp4`, and
`.opus`, which this service does not document support for; recordings in
those formats fail content-free in this mode.

### Timestamps, language, and speakers

- Segment timestamps are always requested, because the shared timed-segment
  contract requires them. The API documents that timestamps cannot be
  combined with an explicit `language`, so an explicit `AUDIO_LANGUAGE` is
  rejected content-free (`TimestampLanguageConflictError`) before any upload
  instead of silently producing untimed text. Leave `AUDIO_LANGUAGE` empty:
  the service detects the language and the detected code is recorded in the
  result and the published provenance.
- `AUDIO_DIARIZE=1` is supported through the service's own diarization and
  is mapped to the same anonymous speaker-turn ids the local backend emits
  (`Sprecher N`, unknown turns stay unknown). Service speaker labels are
  never stored or published. If the service answers a diarization request
  without any speaker label, the request fails content-free
  (`DiarizationUnavailableError`) rather than publishing an unlabeled
  transcript as if it were diarized. As locally, labels identify speaker
  turns, not people.

### Processing identity and paid requests

Backend, model, endpoint, and the timestamp granularity are output-affecting
and therefore part of the worker's processing identity. Changes to the
worker, backend, model, language, or speaker recognition apply to new or
bytewise changed recordings. A suitable cache result can satisfy a new
request. An unchanged published recording keeps its accepted transcript,
including the original processing provenance, without another paid request.

### Failures

Authentication failures and rejected requests are never retried: the API key
is wrong, the account is out of scope, or the request itself cannot succeed,
so a second attempt would only cost more. Rate limits, timeouts, an
unreachable service, and server errors are retried with bounded exponential
backoff (honoring `Retry-After`) within `SPEECH_MISTRAL_MAX_ATTEMPTS`; each
retry may be billed as a new request, so the budget stays small. Malformed or
untimed answers and exhausted retries fail content-free: the worker writes an
error *type* only (for example `speech:processing:HostedRateLimitError`) into
`speech/failures`, the source is quarantined, and the last successful
published generation stays active.

## Readiness, long first cycles and health

**Healthy means ready and making bounded progress, not that every recording has
finished.** The first backlog may take hours. The provider initializes a health
record even on fresh `/tmp`, validates local configuration/state, waits up to
120 seconds for the speech dependency, and proves WebDAV access with a
content-suppressed, non-recursive listing (60-second timeout). It can then become
ready during synchronization/transcription, before publishing its first complete
generation. Invalid credentials, inaccessible storage and unavailable dependencies
do not count as successful initialization.

Before advertising readiness, the provider checks durable failure status for the
persisted local snapshot and redaction configuration. Speech identity is used
only to recognize unresolved jobs created with the former job key.
An unresolved operational failure stays unhealthy across restarts, including
during synchronization. A publication fault remains blocking when inputs change
and the replacement job only reaches quarantine. A later successful publication
and durable completion clear the fault; older failures from before that recovery
do not block readiness. Existing `quarantined:N` job errors lack a per-source cause:
they remain visible but do not block readiness after current initialization and
dependency checks pass, even when backoff is active or retries are exhausted.

Both processes write a content-free heartbeat every 10 seconds. Health requires
`ready=true`, `blocking_failure=false`, a heartbeat no older than 120 seconds,
and an unexpired **fixed phase deadline**. The heartbeat cannot extend that deadline.
Actual work advances phases/progress; there is no deadline for the whole backlog:

- `startup` / `initializing`: not ready until initialization and dependency checks
  succeed; every process restart overwrites the old ready record;
- `synchronizing`: bounded by `AUDIO_SYNC_TIMEOUT_SEC`;
- `inventory`, `source`, `rendering`, `publication`: local work bounded by
  `AUDIO_PHASE_TIMEOUT_SEC`; inventory advances per file and sources individually;
- `speech_wait` / worker `transcribing`: bounded by `SPEECH_TIMEOUT_SEC` per
  recording. The provider checks dependency liveness at least every 10 seconds
  while waiting; per-recording failure reports fail only their matching request.
  An input rejection (for example a size limit) does not fail Compose health.
  The local Mistral duration skip also allows the rest of the cycle to publish.
  Operational failures such as backend authentication,
  inability to read required state, and failed result writes do fail health.
  The worker keeps that failure visible through empty polls and cache replays.
  It can still process other queued requests; a fresh transcription that is
  successfully written can clear the failure.
  Long blocking backend calls have no finer progress proof: a
  wedged-but-alive backend is detected at this configured deadline, not instantly;
- `idle`: waiting for work or the next cycle, bounded by the configured pause
  plus 120 seconds;
- `failed`: an unsuccessful cycle. A recording-only failure can be ready in this
  phase, even when the rejected recording was the only startup input. The provider
  continues processing intact recordings and can cache their speech results, but
  a failed cycle leaves the last complete generation active. A local Mistral
  duration skip is not a failed cycle. Operational failures remain blocking
  during retries; a successful cycle for the current inputs clears a durable
  operational failure. A failed `--once` run still exits nonzero.
  `stalled` means a phase exceeded its deadline. A dead process becomes stale
  even if its phase deadline was much longer.

The synchronization bound also terminates a stuck rclone subprocess and returns
to the normal failed-cycle retry path. Other phase bounds are health deadlines,
not force-cancellation, lease extensions or permission to publish. Existing
leases, fencing, all-or-nothing publication, retries and
quarantine remain authoritative. Choose bounds appropriate to the host; raising
them delays stall detection. Do not merely increase them to mask a real failure.

Compose checks provider health every 10 seconds with a four-minute startup grace
(longer than the combined 120-second dependency wait and 60-second remote probe);
the check also requires healthy speech-worker status. The launcher's existing
`up --wait --wait-timeout 600` now waits for readiness, not backlog completion.
Genuine startup failures still fail the update, retain its verified backup and
require explicit recovery as described in [backup/restore](backup-restore.md).
Do not touch a health file manually or claim a completed cycle from readiness.

Inspect private, content-free phase/progress, `deadline_at`, `checked_at`, `failed`
(`failed` can be nonzero even when ready), `blocking_failure`, and `last_success_at`
(null until a successful cycle; a rejected cycle does not advance it):

```sh
./karpathy-wiki.sh exec -T audio-ingest cat /tmp/health.json
./karpathy-wiki.sh exec -T audio-speech cat /data/speech/worker-health.json
./karpathy-wiki.sh ps
```

After changing bounds, recreate both audio services. No real-model calls are
needed to validate health: `test_audio_health.py` covers long active work beyond
the old grace/wait, startup/restart, idle, stale/stalled phases and failed
dependencies/state. Synthetic hosted-limit rejections exercise both Compose
health commands and durable restart, including backed-off and exhausted jobs.
The daemon scheduling test also delays a fake transcription by 1,801 simulated
seconds while proving readiness without cycle success.

## Quarantine and dead-job diagnostics

Audio quarantine logs include the opaque source ID, exception class, attempted
generation and durable job ID (`unavailable` without durable coordination).
The controlled `stage` identifies the operation that failed: `metadata_redaction`,
`speech`, `transcript_redaction`, `rendering`, `document_redaction`, `output_write`
or `quarantine_cleanup`. Redaction stages include privacy validation. The
controlled `reason` is `timeout`, `filesystem`, or `detail_unavailable`; the last
value means the operation and exception class are known, but no finer cause is
established. A speech-stage failure does not prove that the audio is invalid.

Correlate source failures with terminal dead-job logs by job ID and with private
`${DATA_ROOT}/quarantine/audio/<source_id>.error` reports by source ID and
generation. Reports record the exception class, not its message. For speech
failures, also inspect the `audio-speech` service diagnostics and private
`${DATA_ROOT}/speech/failures` reports. Job state retains only aggregate quarantine
counts or publication exception types, not a per-source root cause. Reports can
be replaced by later publication attempts, so use generation IDs to avoid
mistaking a newer report for the original failure.

For detailed request failures, temporarily set `SPEECH_LOG_LEVEL=DEBUG` in `.env`
and recreate the worker with the updated image and Compose configuration:

```sh
./karpathy-wiki.sh up -d --no-deps --force-recreate audio-speech
./karpathy-wiki.sh logs --no-color --since 10m audio-speech
```

Subsequent request failures include the exception message and traceback, including
the failing validation line. DEBUG also adds the container-local recording path
and filename before transcription and on failure, correlated by request ID.
This is the staged `recordings/.../<hash>.<extension>` file passed to the backend,
not the original upstream filename. Paths are escaped to keep entries on one
line. Cache replays do not log a transcription start or send audio again.
This cannot recover details from past failures and
does not rearm dead jobs. Another hosted attempt may incur transcription charges.
DEBUG applies only to the speech worker logger, not dependency loggers; it does
not explicitly dump API responses. Exception details can nevertheless contain
private text or paths and remain in Docker logs. Do not share them unreviewed.
Restore `SPEECH_LOG_LEVEL=INFO` and recreate the worker after diagnosis; that does
not erase existing logs. Durable failure reports remain exception-class-only at
every level. Invalid levels fail startup rather than silently falling back.

Retry limits, quarantine, and all-or-nothing publication remain unchanged. A dead
job is not automatically rearmed; diagnose the failure before making an explicit
operator recovery decision. No recording-specific paths or raw exception messages
are added to the default request-failure logs; the opt-in DEBUG diagnostics are
the exception described above.

Mistral can return a segment whose end timestamp precedes its start timestamp.
The parser clamps that end to the start (a zero-duration segment), retaining
the text and speaker without guessing a duration or dropping the transcript.
A warning reports the segment index and original millisecond timestamps, never
the transcript or speaker label. Equal timestamps and overlapping segments are
preserved. Missing, negative, non-finite, or nonnumeric timestamps remain errors.
Malformed answers are not automatically retried; a new hosted transcription
can incur another charge.

## What is published

Sanitized Markdown only, below `sources/audio` with `wiki_root: audio`:

Transcripts mirror the recording's relative folders and full filename below
`sources/audio/current/recordings`, with `.md` appended. For example,
`incoming/audio/shared/Meetings/2026-01-15 Call.mp3` corresponds to
`sources/audio/current/recordings/shared/Meetings/2026-01-15 Call.mp3.md`.
Folder and file names undergo the same configured redaction as origin metadata;
they are not raw-audio links, and OpenCode still cannot access the private audio.
Keeping the audio extension distinguishes recordings such as `Call.mp3` and
`Call.wav`. Invalid redacted paths or colliding redacted names fail the cycle
without overwriting transcripts; the previous generation stays active.
Opaque source IDs and wiki page paths remain unchanged.

- a redacted recording title (derived from the file name) and the sanitized
  relative WebDAV origin,
- the source audio SHA-256, language, backend/model versions and options,
- `[00:01:23-00:01:29] Speaker 1: ...` entries (rendered as `Sprecher N`),
  with machine-generated labels and text explicitly marked for review.

Source identity comes from a persistent opaque mapping of WebDAV paths
stored in `DATA_ROOT/state/audio-identity` (private provider storage,
outside the content-free shared job store). Consequences:

- changing redaction rules never changes identity or merges sources;
- a renamed recording revokes the old source and publishes a new one;
- identical audio at two paths keeps two distinct sources;
- removing a recording upstream records a manifest revocation instead of
  silently dropping the previously ingested knowledge.

## Data layout and retention

```text
${DATA_ROOT}/
├── incoming/audio/             # private rclone snapshot (raw audio)
├── speech/
│   ├── recordings/             # immutable per-hash copies for the worker
│   ├── requests/               # content-free queue entries
│   ├── failures/               # content-free worker failure reports
│   ├── cache/                  # structured results (unredacted!)
│   ├── worker-identity.json    # active processing configuration fingerprint
│   └── worker-health.json      # worker heartbeat
├── models/audio/               # persistent model cache
├── sources/audio/              # published sanitized generations
├── quarantine/audio/           # content-free error reports
└── state/audio-identity/       # private path → source ID mapping
```

`incoming/audio`, `speech/`, and `models/audio` are private: they are
never mounted into OpenCode or served as sources. Default request-failure logs
omit their paths and contents; opt-in DEBUG tracebacks can expose private paths
or text (see [diagnostics](#quarantine-and-dead-job-diagnostics)).
Raw audio and unredacted transcripts stay there — with the opt-in
hosted backend, staged recordings in `speech/recordings` are additionally
uploaded to the configured transcription service before redaction (see
above). Retain `speech/cache` for future exports and redaction changes;
retain `state/audio-identity` to keep existing source IDs.

To recover manually, delete every entry of `sources/audio/generations`
except the directory `current` resolves to, then restart the service. The
names `manifest.json`, `current`, `generations`, and `.generation.json`
are reserved inside `sources/audio`.

Generation metadata stores fingerprints and cache references rather than original
recording paths. Removal revocations remain in subsequent manifests until the
same source becomes live again, so delayed wiki ingestion still sees removals.

Update the audio provider, `audio-speech`, and wiki ingest together, keeping
the active generation, manifest, and private cache. Existing manifests remain
readable. On the next export, an unchanged rendered transcript keeps its
published wiki revision, including when that revision was originally a full
file hash. New exports use [audio manifest version 2](../contracts/provider-manifest/v2/contract.json)
and separately publish `source_sha256` for full file verification.
Text, visible timestamps, and speaker labels determine whether
the transcript has changed. Changes only to the redacted title or origin
produce a review notice in ingest status rather than an automatic re-import.

If an accepted cache result is missing, corrupt, or cannot be identified
unambiguously during an export, the provider reports
`PublishedSpeechUnavailable` and leaves the last successful generation
active without requesting another transcription for that recording.

Existing unfinished jobs are reused when their recorded key identifies the
current inputs. If an unresolved job could belong to the same inputs but
its key cannot be identified, the provider leaves it and the active
generation unchanged and logs the ambiguity. An intervening publication
does not clear an older failure if its inputs might return. Finish or
diagnose unresolved audio work before updating to avoid an ambiguous backlog.

## Speech worker

The `audio-speech` service (`karpathy-wiki-ingest-speech` image) owns the
models; it sees only the private speech directory and its model cache —
never WebDAV credentials, redactions, or the wiki. In hosted mode it is also
the only container that sees the Mistral API secret. It polls
`speech/requests`, transcribes, and writes structured results into
`speech/cache`; providers replay identical work from that cache, keyed by
audio SHA-256 plus the full processing key. Results produced by different
workers keep their own cache identities.

Before processing requests, the worker announces its identity in
`speech/worker-identity.json`. The identity covers the backend, model,
device, compute type, endpoint, limits, installed runtime, speech code, and
a build-time image stamp — never the API key. Cache misses use the active worker;
a worker change during a request aborts that publication for retry. Durable
audio publication jobs are keyed by inventory and redaction inputs, so changing
the worker does not reset a failed job's retry state. Start the worker before
running a one-shot provider.

CI runs the fake backend by setting
`SPEECH_BACKEND=fake` for the speech service; it produces deterministic
segments without codecs. The CPU image carries faster-whisper and the pinned
hosted-API client (`httpx`) in `ingest/speech/requirements.txt`, hash-pinned;
no new runtime dependency is needed for the hosted backend beyond that
pinned HTTP client. CUDA runtime and Compose GPU
reservation support are tracked in
[#130](https://github.com/mstroppel/karpathy-wiki/issues/130).
