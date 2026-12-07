# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Analysis print exports embed validated local PNG and static SVG diagrams as
  self-contained images. PNGs are decoded and re-encoded without metadata; SVGs
  use a bounded static allowlist with local references only. Invalid/unsupported
  images fail explicitly instead of disappearing. Asset reads reject symlinks
  and path escapes, and failed renders preserve the previous HTML view. The
  print layout, save workflow and documentation include diagram handling.

### Fixed

- SilverBullet 3 serves the existing read-only wiki directly instead of opening
  the multi-space setup wizard.
- Paperless document revisions now depend on sanitized output rather than the
  global redaction fingerprint. Redaction changes still recheck every selected
  original locally, but unrelated rules no longer schedule unchanged documents
  for wiki ingestion. The new revision definition marks existing Paperless wiki
  pages outdated once; subsequent imports are limited to changed output.
- Ingest workers now require code-owned session admission and native evidence of
  a successful edit to the selected source page. Refused or failed workers cannot
  stamp a new revision onto an old summary. Private reports preserve bounded
  worker failure reasons and session references. Status/revocation and Git checks,
  index/log and commits belong to code, not workers; source edit permissions are
  not broadened. Existing wiki `AGENTS.md` files remain untouched: operators must
  manually align their ingest-specific task ownership with the shipped template;
  preserve all source safety rules and local customizations. No data-layout change,
  automatic replay, reset or production deployment is involved.

### Changed

- The Home Assistant `timeseries` entity allowlist now defaults to `entities.json`
  next to `.env`; `HOME_ASSISTANT_ENTITIES_FILE` can override the path. Before
  updating an installation using `timeseries`, copy
  `${DATA_ROOT}/timeseries/config/entities.json` to the new location and keep it
  private and readable by `PUID` (for example, mode `0600` owned by `PUID`).
  Keep the original for rollback: the new release does not read the old path.
  The archive and import progress stay in place.

- Update OpenChamber from 2.6.1 to 2.7.2, including upstream folder-trust
  security fixes. No data-layout changes or automatic deployment are included.
- Manual ingestion now uses one fresh session and private draft per source, with
  one attempt and no application context budgets, automatic splitting, rollover,
  repair or decision-ID loops. Worker compaction stops before summarization;
  context-limited sources stay unpublished while independent sources continue.
  Draft/live root directory reads are admitted without widening writes. Only
  interrupted publication retains an explicitly approved recovery checkpoint.
  Existing active recovery records are not converted: finish or cancel those
  runs before upgrading; reorganize retained journal data manually if needed.
  No automatic migration, replay, production cleanup or deployment is included.
- Launcher update backups now omit Docker image contents by default, retaining
  full data/configuration/secrets/launcher archives plus exact image IDs and
  available registry digests. Use `update [version] --backup-images` for
  self-contained offline recovery; it conflicts with `--no-backup`. Without image
  contents, rollback requires cached images or registry access to saved immutable
  digests and verifies availability before stopping writers. Locally built images
  without digests need their cache or a separately retained archive. Rollback
  rescue snapshots still always include current images. No data-layout changes.
- Audio transcripts now mirror the redacted recording folders and full filename
  under `sources/audio/current/recordings`, appending `.md` (for example,
  `Meetings/Call.mp3.md`) instead of using opaque filenames. Source IDs and wiki
  targets remain stable. The next successful cycle republishes from the speech
  cache without re-transcription; no raw audio is exposed or moved.
- Email Markdown now includes only Subject, From, To, optional Cc, Date and body;
  technical headers and Bcc remain private in the original. Originals use UTC
  receipt paths `YYYY/MM/DD/HH-MM-SS_<id>.eml`; published Markdown mirrors that
  directory/basename inside its generation. Content-free Docker logs record
  accepted receipts, archive paths, successful mailbox deletes and failures.
  The private email ledger layout changes; no automatic conversion or legacy
  fallback is provided. Back up the original archive and ledger together before
  upgrading; existing email archives require manual reorganization for this
  pre-1.0 layout. Never delete retained originals or reset pending-deletion state.
- Published images now target AMD64 only; ARM64 hosts are no longer supported.
  CI caches BuildKit layers per image, runs six integration suites in parallel,
  and promotes the successful main CI run's image digests to pre-release tags
  without repeating tests or image builds. No data-layout changes.
- Ingest now drains the selected backlog in one tool call, with a fresh worker
  and commit per source. Isolated source failures are skipped; Markdown hard
  breaks, whitespace and report-storage failures no longer stop independent
  sources. Reports are ordinary Markdown rather than a strict worker JSON protocol.
- Removed the speculative auto-ingest publisher/controller, trusted browser save
  route, transaction clones/receipts and their configuration. Automatic ingestion
  (#157) is deferred until after 1.0. The optional kernel-enforced reader mode
  remains read-only, without an alternate writer.
  **Operators using `publisher` or `manual-ingest`:** stop those old services and
  remove those profiles and `WIKI_INGEST_CONTROL_*` settings before updating.
  Keep `WIKI_RUNTIME_READ_ONLY=true` for a reader-only installation; explicitly
  choose `false` and recreate OpenCode only if manual authoring is wanted.
  Existing journal/recovery data is retained; no automatic cleanup or data moves.

- Launcher updates preflight required recovery images before staging or stopping
  writers, with actionable image-specific errors. Disabled services without
  containers no longer require unused images. Updates show ordered progress and
  support `-v`/`--verbose` for safe operation context and timings without exposing
  private subprocess output (#227).

### Added

- Email ingest (#78): the optional `email` profile receives one TLS IMAP mailbox
  using `.env` username/password configuration and an exact, explicitly trusted
  delivery address, with optional From and To/Cc/Bcc recipient allowlisting.
  Matching old and new mail is archived unchanged (including attachments) in a
  private durable `.eml` store before targeted UIDPLUS server deletion. Locally
  redacted body text and decoded headers publish through the provider manifest;
  originals and restart-safe deletion/extraction state are never mounted into
  OpenCode. Explicit offline replay preserves source IDs. Unredacted originals
  have indefinite retention; automatic wiki ingestion and attachment extraction
  remain out of scope. Recipient filtering reads only decoded To/Cc/Bcc headers,
  so blind-carbon copies delivered without them stay on the server.

- Launcher updates now require a verified stopped snapshot of the complete
  instance, including configuration, external file secrets and installed images.
  `backup list` and confirmed `rollback <id>` restore software, configuration
  and data together after a separate rescue snapshot, including after later
  updates. Private local backups stay at least 30 days and the latest three
  update snapshots are always retained; failed updates and rescues are not
  automatically pruned. Safe updates require the matching `launcher_backup.py`,
  Python 3.11+ and GNU tar; unsupported storage topologies fail closed. No data
  migration, automatic rollback, encryption or cloud upload is introduced.

- OpenChamber is now the default chat interface, with a release-built locked
  image, separate browser authentication, persistent UI settings, read-only wiki
  access and backend-aware health checks. OpenCode is private; SilverBullet is
  unchanged. Existing installations must manually set `OPENCHAMBER_UI_PASSWORD`,
  run initialization for the new `DATA_ROOT/openchamber` directory, and point
  their HTTPS chat proxy at `${STACK_ID}-openchamber:3000` instead of OpenCode.
  No data migration or compatibility alias is provided.

- WebDAV ingests UTF-8 `.html` and `.htm` alongside Markdown, preserving original
  HTML paths and markup while locally redacting decoded entities, attributes,
  comments, script/style source, and text split across tags. HTML remains
  untrusted active content, not safe-to-render pages. The redaction algorithm
  fingerprint changes so existing sources are revalidated on the next cycle.

- Audio ingest (#15): the `audio` profile transcribes selected WebDAV
  recordings locally (faster-whisper in the opt-in `audio-speech` worker
  image), optionally diarizes speaker turns, redacts transcripts with the
  shared anonymizer — including configured phrases split across segment
  boundaries — and publishes sanitized Markdown sources with the versioned
  provider manifest under `sources/audio`. Source identity comes from a
  persistent opaque path mapping (renames revoke, identical audio at
  different paths stays distinct), structured speech results are cached
  privately by audio hash plus the full processing key, and raw audio plus
  unredacted transcripts never leave the private speech store. All failures
  are content-free and keep the last published generation active.

- Optional hosted speech-to-text (#134): `SPEECH_BACKEND=mistral` transcribes
  through the Mistral speech-to-text API (`SPEECH_MISTRAL_MODEL`, default
  `voxtral-mini-latest`) instead of the local faster-whisper model. The
  private staged recording is uploaded directly (no public recording URL, no
  WebDAV file names or provider metadata), timestamps and returned speakers
  are mapped onto the shared timed-segment contract, and the worker-only API
  secret (`MISTRAL_API_KEY_FILE`) never reaches the audio provider, OpenCode,
  logs, published metadata, or cache fingerprints. Hosted-service input
  limits are enforced alongside the recording limits, transient failures use
  bounded retry/backoff, and every failure stays content-free and keeps the
  last published generation. Backend, model, and endpoint are part of the
  processing identity, so switching local/hosted backends or models
  reprocesses unchanged recordings without mixing cache results, while valid
  results replay without another paid request. Raw audio reaches Mistral
  before transcript redaction: this mode is opt-in, billed per audio minute,
  and documented with its service limits and data-handling terms in
  `docs/audio.md`.

### Changed

- Temporarily ignore blocked Dependabot updates for the chat runtime's
  `simple-git` and `@simple-git/argv-parser` dependencies pending upstream
  compatibility with the patched major. Security alerts stay open; #168 tracks
  the accepted risk and removal criteria. Runtime dependencies are unchanged.

### Fixed

- `/gap-review` saves explicitly confirmed answers in the private inbox without
  requiring a service-status check. Follow-up ingest requests stay in the primary
  conversation; publication and import are verified for the exact answer source
  and revision, with retries reusing the existing draft.
- `/analysis-save` can now save the latest finished analysis and subsequent
  corrections from the current conversation without pasted arguments. It passes
  the complete text through the main agent and refuses truncated tool results.
- The `wiki_ingest_status` tool now returns bounded, pageable source details and
  supports adapter-only listing. Serialized output is capped at 12 KiB, and
  oversized individual records can be retrieved as bounded JSON chunks. Ingest
  batches no longer depend on reading OpenCode's external tool-output sidecar,
  which is outside the wiki's allowed external directories.

## [0.2.1] - 2026-09-25

### Fixed

- The `wiki_ingest_status` plugin tool no longer returns a structured `output`
  field that its definition does not declare. OpenCode 2.0.15 rejects such
  results with "Tool result declared output without an output schema", which
  made every ingest and lint request fail at the status lookup. The model now
  receives the complete JSON result through the tool content as before.
- The `init` service now tolerates spaces after commas in `COMPOSE_PROFILES`
  (for example `webdav, paperless`). Previously such values silently disabled
  the Paperless initialization, so `sources/paperless` and
  `quarantine/paperless` were never created and `chown`ed, and the Paperless
  ingest then failed with permission errors on its first write. The `.env`
  example documents the comma-separated profile format.

## [0.2.0] - 2026-09-24

### Added

- Paperless cycles now use the shared SQLite ingest state: content-free
  idempotent jobs keyed by the upstream snapshot and redaction settings,
  renewable leases, bounded retries, supersession of replaced inputs, restart
  recovery without duplicate publication, retention that also completes after
  interrupted completions, and health metrics. Recovery verifies the manifest
  against a digest recorded in the generation metadata, so an interrupted
  publication is republished instead of retaining a stale manifest. A
  configured but unavailable store stops publication rather than silently
  bypassing coordination. No data schema migration is required.
- Paperless ingest now builds complete sanitized source generations and
  publishes a manifest with immutable source paths only after the generation
  is ready. Failed cycles leave the previous generation available, unchanged
  cycles retain it, and interrupted staging is discarded on the next run.
  Existing flat Paperless installations must manually reorganize their data
  as described in the Paperless setup guide.
- Publisher jobs now have an exclusive live lease across distinct jobs in the
  ingest state store; expired holders cannot renew or finish work. The WebDAV
  health record also reports queue depth, failed/retried job counts, and the
  last recorded source generation and committed wiki publication. The
  serialized publisher service remains planned.
- A durable, content-free SQLite state store for ingest (`karpathy_wiki_ingest.state`,
  mounted at `DATA_ROOT/state/ingest.sqlite3`): ingest jobs with state
  transitions, attempts, exponential backoff, and leases, the immutable source
  generations they published, and wiki publications with idempotency keys.
  WebDAV ingest cycles now run as accepted, idempotent jobs: unchanged
  upstream content with unchanged redactions keeps the active generation, a
  restart neither loses accepted work nor executes an accepted cycle twice,
  interrupted cycles are recovered through lease expiry, and failed work backs
  off instead of retrying every interval; accepted jobs whose upstream input
  has been replaced are recorded as superseded. Queue depth, oldest pending
  job age, and recorded generations are exposed through the health record.

- A versioned provider manifest (`contracts/provider-manifest/v1/contract.json`):
  every ingest cycle writes a `manifest.json` into its sanitized source root
  describing source keys, revisions, wiki destinations, frontmatter, claims,
  revocations, and content-free errors. The generic `wiki_ingest_status` tool
  consumes only the manifest and the wiki pages; all provider-specific
  JavaScript adapters were removed from the OpenCode image, so adding a
  provider never requires rebuilding it. Manifest validation is covered by
  shared conformance fixtures for Python and JavaScript, and the contract
  deprecation rules are documented.
- Ingest is split into installable distributions: the plugin-free core
  `karpathy-wiki-ingest` plus the plugin distributions
  `karpathy-wiki-ingest-webdav` and `karpathy-wiki-ingest-paperless`, each
  with its own pinned `pyproject.toml`. The WebDAV and Paperless images now
  contain only the core and their own plugin; the core image remains the base
  for third-party plugins.
- A versioned ingest status contract
  (`contracts/ingest-status/v1/contract.json`) for revisions, revocation
  lists, ID ranges, filenames, intervals, and status values, with shared JSON
  conformance fixtures that are executed by both the Python ingest tests and
  the JavaScript status scanner tests.
- A shared quality gate (`scripts/lint.sh`) with pinned tool versions:
  ruff formatting, linting, and mypy typing for Python, oxfmt and ESLint
  for repository JavaScript, and ShellCheck for all shell scripts. CI runs
  the same script; `tests/test_dependencies.py` validates dependency
  metadata.
- A repository-managed JavaScript manifest (`package.json`) and lockfile,
  covered by Dependabot, and a disposable Compose integration test
  (`tests/integration/run.sh`) that checks stack startup, restart, daemon
  health behavior, and one-shot failure exits in CI.
- The WebDAV ingest daemon handles termination signals, retries failed
  rclone synchronizations on the next interval instead of crashing, and
  writes the shared health record consumed by a new Compose healthcheck.
- Automatic pre-releases on every merge to `main` and a `pre` install/update
  channel to opt in to them.
- A scheduled workflow that opens a pull request bumping the pinned OpenCode
  version and its sha512 download checksums when the npm registry publishes
  a new OpenCode release.
- The installer creates a `.gitignore` that ignores the `.cache` directory.
- The `/analysis-save` command and `wiki-analysis-save` skill store a finished
  analysis as a wiki page under `analyses/` with a print-optimized HTML view
  under `assets/analyses/` that the browser can print or save as a PDF.
- The WebDAV ingest publishes each synchronization as a coherent sanitized
  generation: every cycle builds the complete tree in a private staging
  directory, validates every file with a freshly loaded redaction
  configuration, and only then switches the `current` symlink atomically and
  rewrites the provider manifest. A failed rclone, decoding, redaction,
  validation, or publication step keeps the last successful generation active,
  removed upstream files disappear only with the published replacement
  generation, and each generation records its upstream inventory hashes and
  redaction fingerprint in `.generation.json`. Retention keeps only the
  active generation; abandoned staging directories are discarded at the start
  of the next cycle, and recovery is documented.

### Changed

- The Paperless ingest plugin is split along responsibility boundaries into
  `config`, `client`, `documents`, `storage`, `ingestor`, and `cli` modules
  with the same public API, CLI behavior, and environment semantics; tests
  cover the extracted modules directly.
- The `wiki-ingest` skill preserves the validated HTTPS `paperless_url`
  frontmatter and renders it as a visible Paperless link on every Paperless
  source page; `wiki-lint` reports Paperless pages that lose it.

- `python -m karpathy_wiki_ingest` without a plugin name now runs the sole
  installed plugin instead of defaulting to Paperless; with zero or multiple
  plugins installed, a plugin name is required.
- The ingest images no longer contain the test suite; tests run in CI from
  the repository checkout against installed packages.
- Ingest wheel builds preinstall the hash-pinned setuptools build backend and
  run with `--no-build-isolation`; no index-resolved code is executed during
  the build, and each final image stage copies only its own plugin wheel so
  no image layer contains another plugin's wheel.
- Adapter status results are now validated strictly: unknown adapter result
  keys are rejected instead of silently discarded.
- The OpenCode image download is now verified against pinned sha512
  checksums, and the base images are pinned by digest; the rclone build
  stage is pinned by tag and digest via `docker-bake.hcl`.
- Remove all migration code and documentation from pre-1.0.0 releases; data
  migrations will be introduced with the first major release 1.0.0.
- Migrate OpenCode, its configuration and custom ingest-status tool to v2.

### Removed

- The session exporter (`session-export` Compose profile and image) and its
  documentation. Sharing finished analyses by wiki link and printable PDF view
  already covers the exporter's use cases, and analysis runs directly in
  OpenCode, which has session access. Existing installations can manually
  delete the unused `${DATA_ROOT}/exports/sessions` directory.

### Fixed

- OpenCode prompt execution failed immediately because version 1.18.30 shipped
  a compiled-binary module initialization regression.
- The `raw-files` container failed to start with
  `exec /usr/bin/caddy: operation not permitted` because `cap_drop: ALL`
  removed the file capability Caddy needs to execute.

## [0.1.3] - 2026-09-15

### Fixed

- Silence expected installer fallback 404.

## [0.1.2] - 2026-09-15

### Changed

- Unify ingest into a plugin-based core image.

## [0.1.1] - 2026-09-14

### Changed

- Derive installation identity from the installation directory.

## [0.1.0] - 2026-09-14

### Added

- Initial release.
