import { readdir, readFile } from 'node:fs/promises'
import path from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

// Generic ingest status scanner. It consumes only the versioned provider
// manifest (contracts/provider-manifest/v1/contract.json) written by every
// ingest cycle into its sanitized source root, plus the wiki source pages.
// Audio with a separate digest may update its redacted origin independently
// of the wiki revision.

export const RESULT_NAMES = [
  'new',
  'outdated',
  'current',
  'conflict',
  'revoked',
  'orphaned',
  'invalid',
]

// Contract: contracts/ingest-status/v1/contract.json (revisions.pattern)
export const REVISION_RE = /^[0-9a-f]{64}$/

// Contract: contracts/provider-manifest/v1/contract.json
const MANIFEST_CONTRACT = 'karpathy-wiki-provider-manifest'
export const MANIFEST_VERSION = 1
export const AUDIO_MANIFEST_VERSION = 2
export const MANIFEST_FILENAME = 'manifest.json'
export const AUDIO_METADATA_REVIEW = 'audio_metadata_review'
export const STATUS_OUTPUT_BUDGET_BYTES = 12 * 1024
export const RECORD_CHUNK_BYTES = 1536

// Only the targeted manifest is read during polling. Malformed manifests and
// provider errors end the wait so the full scanner can report diagnostics.
export async function probePublishedSource({ sourceRoot, adapter, sourceKey, signal }) {
  if (typeof adapter !== 'string' || !/^[a-z0-9_-]+$/.test(adapter)) {
    throw new Error('adapter ist ungültig')
  }
  try {
    const raw = await readFile(path.join(sourceRoot, adapter, MANIFEST_FILENAME), {
      encoding: 'utf8',
      signal,
    })
    const manifest = parseManifest(adapter, JSON.parse(raw))
    return (
      manifest.items.some((item) => item.source_key === sourceKey) ||
      manifest.revoked.some((item) => item.source_key === sourceKey) ||
      manifest.errors.length > 0
    )
  } catch (error) {
    if (signal?.aborted || error?.name === 'AbortError') throw error
    return error?.code !== 'ENOENT'
  }
}

// An empty manifest says nothing about whether a provider is running. Perform
// one full scan only after publication, diagnostics, or expiration of the wait.
export async function waitForPublishedSource(
  scan,
  { sourceRoot, adapter, sourceKey, waitSeconds = 0, signal },
  probe = probePublishedSource,
) {
  if (!Number.isInteger(waitSeconds) || waitSeconds < 0 || waitSeconds > 120) {
    throw new Error('wait_seconds muss zwischen 0 und 120 liegen')
  }
  if (waitSeconds && (!adapter || !sourceKey)) {
    throw new Error('wait_seconds benötigt adapter und source_key')
  }
  const deadline = performance.now() + waitSeconds * 1000
  while (waitSeconds) {
    signal?.throwIfAborted()
    const published = await probe({ sourceRoot, adapter, sourceKey, signal })
    signal?.throwIfAborted()
    if (published || performance.now() >= deadline) break
    await delay(Math.min(1000, deadline - performance.now()), undefined, { signal })
  }
  signal?.throwIfAborted()
  const result = await scan()
  signal?.throwIfAborted()
  return result
}

function errorMessage(error) {
  return error instanceof Error ? error.message : String(error)
}

export function checkRelativePath(value, label = 'Pfad') {
  if (
    typeof value !== 'string' ||
    !value ||
    value.startsWith('/') ||
    value.includes('\\') ||
    // eslint-disable-next-line no-control-regex -- control characters are rejected on purpose
    /[\u0000-\u001f\u007f]/.test(value) ||
    value.split('/').some((part) => !part || part === '.' || part === '..')
  ) {
    throw new Error(`${label} ist kein normalisierter relativer Pfad`)
  }
  return value
}

function validateJsonValue(value, seen = new Set()) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return
  if (typeof value === 'number' && Number.isFinite(value)) return
  if (typeof value !== 'object') throw new Error('enthält keinen JSON-kompatiblen Wert')
  if (seen.has(value)) throw new Error('enthält eine zyklische Referenz')
  const prototype = Object.getPrototypeOf(value)
  if (!Array.isArray(value) && prototype !== Object.prototype && prototype !== null) {
    throw new Error('enthält ein nicht unterstütztes Objekt')
  }
  seen.add(value)
  for (const entry of Array.isArray(value) ? value : Object.values(value))
    validateJsonValue(entry, seen)
  seen.delete(value)
}

function frontmatterLines(text) {
  const lines = text.replaceAll('\r\n', '\n').split('\n')
  if (lines[0] !== '---') throw new Error('fehlendes Frontmatter')
  const end = lines.indexOf('---', 1)
  if (end === -1) throw new Error('nicht abgeschlossenes Frontmatter')
  return lines.slice(1, end)
}

// Contract: contracts/ingest-status/v1/contract.json (frontmatterFields).
// Mirrors karpathy_wiki_ingest.contract.parse_frontmatter_fields.
export function parseFrontmatterFields(text) {
  // A null prototype keeps frontmatter field names like `constructor` or
  // `toString` from colliding with inherited Object members.
  const fields = Object.create(null)
  const pattern = /^([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$/
  for (const line of frontmatterLines(text)) {
    const match = line.match(pattern)
    if (!match) throw new Error('ungültige Frontmatter-Zeile')
    const name = match[1]
    if (Object.hasOwn(fields, name)) throw new Error(`${name} ist mehrfach vorhanden`)
    const value = match[2]
    if (value.startsWith('"')) {
      try {
        fields[name] = JSON.parse(value)
      } catch {
        throw new Error(`${name} enthält keine gültige Zeichenkette`)
      }
    } else if (value.length >= 2 && value.startsWith("'") && value.endsWith("'")) {
      fields[name] = value.slice(1, -1)
    } else {
      fields[name] = value
    }
  }
  return fields
}

function checkClaim(claim, owner) {
  if (
    !claim ||
    typeof claim !== 'object' ||
    Array.isArray(claim) ||
    Object.keys(claim).length === 0
  ) {
    throw new Error(`${owner}: claim muss ein nicht-leeres Objekt sein`)
  }
  for (const [name, value] of Object.entries(claim)) {
    if (!name || typeof value !== 'string') {
      throw new Error(`${owner}: claim muss nicht-leere Namen auf Zeichenketten abbilden`)
    }
  }
  return claim
}

function claimKey(claim) {
  return JSON.stringify(
    [...Object.entries(claim)].sort(([left], [right]) => (left < right ? -1 : 1)),
  )
}

export function parseManifest(sourceName, value) {
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error('Manifest ist kein Objekt')
  if (value.contract !== MANIFEST_CONTRACT)
    throw new Error('Manifest gehört nicht zum Provider-Manifest-Vertrag')
  if (typeof value.source !== 'string' || !/^[a-z0-9_-]+$/.test(value.source))
    throw new Error('source ist ungültig')
  if (value.source !== sourceName)
    throw new Error('source stimmt nicht mit dem Quellverzeichnis überein')
  const splitAudioRevision = sourceName === 'audio' && value.version === AUDIO_MANIFEST_VERSION
  if (value.version !== MANIFEST_VERSION && !splitAudioRevision)
    throw new Error(`nicht unterstützte Manifest-Version: ${JSON.stringify(value.version ?? null)}`)
  if (!Number.isInteger(value.generated_at) || value.generated_at <= 0)
    throw new Error('generated_at ist ungültig')
  if (!Array.isArray(value.items)) throw new Error('items ist keine Liste')

  const seenKeys = new Set()
  const seenClaims = new Set()
  const items = value.items.map((item) => {
    if (!item || typeof item !== 'object' || Array.isArray(item))
      throw new Error('item ist kein Objekt')
    const source_key = item.source_key
    if (typeof source_key !== 'string' || !source_key)
      throw new Error('source_key ist kein nicht-leerer Text')
    if (seenKeys.has(source_key))
      throw new Error(`source_key ist mehrfach vorhanden: ${source_key}`)
    seenKeys.add(source_key)
    const source_path = checkRelativePath(item.source_path, `${source_key}: source_path`)
    const wiki_path = checkRelativePath(item.wiki_path, `${source_key}: wiki_path`)
    if (typeof item.source_revision !== 'string' || !REVISION_RE.test(item.source_revision))
      throw new Error(`${source_key}: source_revision ist ungültig`)
    if (
      (splitAudioRevision || Object.hasOwn(item, 'source_sha256')) &&
      (typeof item.source_sha256 !== 'string' || !REVISION_RE.test(item.source_sha256))
    )
      throw new Error(`${source_key}: source_sha256 ist ungültig`)
    const frontmatter = item.frontmatter
    if (!frontmatter || typeof frontmatter !== 'object' || Array.isArray(frontmatter))
      throw new Error(`${source_key}: frontmatter fehlt`)
    validateJsonValue(frontmatter)
    if (frontmatter.source_revision !== item.source_revision)
      throw new Error(`${source_key}: Frontmatter-Revision weicht ab`)
    if (splitAudioRevision)
      checkRelativePath(frontmatter.source_path, `${source_key}: Audio-Herkunft`)
    const claim = checkClaim(item.claim, source_key)
    const identifier = claimKey(claim)
    if (seenClaims.has(identifier))
      throw new Error(`${source_key}: Identität ist mehrfach beansprucht`)
    seenClaims.add(identifier)
    return {
      source_key,
      source_path,
      wiki_path,
      source_revision: item.source_revision,
      ...(Object.hasOwn(item, 'source_sha256') ? { source_sha256: item.source_sha256 } : {}),
      frontmatter,
      claim,
    }
  })

  if (!Array.isArray(value.revoked ?? [])) throw new Error('revoked ist keine Liste')
  const revoked = (value.revoked ?? []).map((entry) => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry))
      throw new Error('revoked entry ist kein Objekt')
    const source_key = entry.source_key
    if (typeof source_key !== 'string' || !source_key)
      throw new Error('revoked source_key ist kein nicht-leerer Text')
    if (seenKeys.has(source_key))
      throw new Error(`revoked source_key ist auch als item vorhanden: ${source_key}`)
    const claim = checkClaim(entry.claim, source_key)
    const identifier = claimKey(claim)
    if (seenClaims.has(identifier))
      throw new Error(`${source_key}: Identität ist mehrfach beansprucht`)
    seenClaims.add(identifier)
    return { source_key, claim }
  })

  if (!Array.isArray(value.errors ?? [])) throw new Error('errors ist keine Liste')
  const errors = (value.errors ?? []).map((entry) => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry))
      throw new Error('error entry ist kein Objekt')
    if (typeof entry.error !== 'string' || !entry.error)
      throw new Error('error entry trägt keinen Fehlertext')
    const normalized = { error: entry.error }
    if (entry.source_key !== undefined) {
      if (typeof entry.source_key !== 'string' || !entry.source_key)
        throw new Error('error source_key ist kein nicht-leerer Text')
      normalized.source_key = entry.source_key
    }
    if (entry.path !== undefined) normalized.path = checkRelativePath(entry.path, 'error path')
    return normalized
  })

  const wiki_root = value.wiki_root === undefined ? '.' : value.wiki_root
  if (wiki_root !== '.') checkRelativePath(wiki_root, 'wiki_root')

  return {
    source: value.source,
    version: value.version,
    generated_at: value.generated_at,
    wiki_root,
    items,
    revoked,
    errors,
  }
}

async function collectPages(root) {
  const pages = []
  async function visit(directory) {
    let entries
    try {
      entries = await readdir(directory, { withFileTypes: true })
    } catch (error) {
      if (error?.code === 'ENOENT') return
      throw error
    }
    for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
      const entryPath = path.join(directory, entry.name)
      if (entry.isDirectory()) await visit(entryPath)
      else if (entry.isFile() && entry.name.endsWith('.md')) pages.push(entryPath)
    }
  }
  await visit(root)
  return pages
}

function emptyResult() {
  return {
    new: [],
    outdated: [],
    current: [],
    conflict: [],
    revoked: [],
    orphaned: [],
    invalid: [],
  }
}

function finishAdapters(adapters, includeCurrent, targetCounts) {
  const targets = new Map()
  for (const [sourceName, result] of Object.entries(adapters)) {
    for (const status of ['new', 'outdated', 'current']) {
      for (const item of result[status]) {
        const entries = targets.get(item.wiki_path) ?? []
        entries.push({ sourceName, status, item })
        targets.set(item.wiki_path, entries)
      }
    }
  }
  for (const [wikiPath, entries] of targets) {
    if (targetCounts.get(wikiPath) < 2) continue
    for (const { sourceName, status, item } of entries) {
      const result = adapters[sourceName]
      result[status] = result[status].filter((candidate) => candidate !== item)
      result.conflict.push({
        source_key: item.source_key,
        source_path: item.source_path,
        wiki_path: wikiPath,
        error: 'wiki_path wird von mehreren Quellen beansprucht',
      })
    }
  }
  for (const result of Object.values(adapters)) {
    result.summary = Object.fromEntries(RESULT_NAMES.map((name) => [name, result[name].length]))
    if (!includeCurrent) result.current = []
  }
}

export async function scanIngestStatus({ sourceRoot, wikiSourceRoot, includeCurrent = false }) {
  const entries = await readdir(sourceRoot, { withFileTypes: true })
  const sourceDirectories = entries
    .filter((entry) => entry.isDirectory())
    .sort((left, right) => left.name.localeCompare(right.name))

  const adapters = {}
  for (const entry of sourceDirectories) {
    const sourceDirectoryRoot = path.join(sourceRoot, entry.name)
    try {
      // Initialization/Compose may create roots for disabled providers. An empty
      // root has no published sources yet; it is not a broken publication.
      if ((await readdir(sourceDirectoryRoot)).length === 0) continue
      const raw = JSON.parse(
        await readFile(path.join(sourceDirectoryRoot, MANIFEST_FILENAME), 'utf8'),
      )
      adapters[entry.name] = {
        sourceRoot: sourceDirectoryRoot,
        manifest: parseManifest(entry.name, raw),
        state: { pending: new Map(), revokedPages: new Map(), invalid: [], orphaned: [] },
      }
    } catch (error) {
      adapters[entry.name] = { sourceRoot: sourceDirectoryRoot, failure: errorMessage(error) }
    }
  }

  const owned = Object.entries(adapters).filter(([, adapter]) => adapter.manifest)
  // Reserve every parsed manifest target before root/identity classification.
  // Invalid roots and conflicted identities must not expose targets to workers.
  const targetCounts = new Map()
  for (const [, adapter] of owned) {
    for (const item of adapter.manifest.items) {
      const target = path.join(wikiSourceRoot, item.wiki_path)
      targetCounts.set(target, (targetCounts.get(target) ?? 0) + 1)
    }
  }
  // The contract requires wiki_roots to be unique across sources; duplicate
  // roots would make page attribution depend on directory iteration order, so
  // colliding manifests are reported invalid.
  const ownerByRoot = new Map()
  for (const [sourceName, adapter] of owned) {
    const root = adapter.manifest.wiki_root
    const previous = ownerByRoot.get(root)
    if (previous === undefined) {
      ownerByRoot.set(root, sourceName)
      continue
    }
    const message = `wiki_root wird von mehreren Quellen genutzt: ${root}`
    for (const name of [previous, sourceName]) {
      const colliding = adapters[name]
      if (colliding?.manifest) {
        colliding.failure = colliding.failure ?? message
        delete colliding.manifest
      }
    }
  }

  const owners = Object.entries(adapters).filter(([, adapter]) => adapter.manifest)
  for (const pagePath of await collectPages(wikiSourceRoot)) {
    const relative = path.relative(wikiSourceRoot, pagePath)
    let owner = null
    let bestLength = -1
    for (const [, adapter] of owners) {
      const root = adapter.manifest.wiki_root
      const matched = root === '.' || relative === root || relative.startsWith(`${root}/`)
      const length = root === '.' ? 0 : root.length
      if (matched && length > bestLength) {
        owner = adapter
        bestLength = length
      }
    }
    if (!owner) continue

    let fields
    try {
      fields = parseFrontmatterFields(await readFile(pagePath, 'utf8'))
    } catch (error) {
      owner.state.invalid.push({ path: pagePath, error: errorMessage(error) })
      continue
    }
    const matches = []
    for (const item of owner.manifest.items) matches.push({ kind: 'item', item, claim: item.claim })
    for (const entry of owner.manifest.revoked)
      matches.push({ kind: 'revoked', entry, claim: entry.claim })
    const claiming = matches
      .filter(({ claim }) =>
        Object.entries(claim).every(([name, value]) => String(fields[name]) === value),
      )
      .sort((left, right) => Object.keys(right.claim).length - Object.keys(left.claim).length)

    if (claiming.length === 0) {
      const revision = fields.source_revision
      if (typeof revision !== 'string' || !REVISION_RE.test(revision)) {
        owner.state.invalid.push({ path: pagePath, error: 'source_revision ist ungültig' })
      } else {
        owner.state.orphaned.push({ wiki_path: pagePath, wiki_revision: revision })
      }
      continue
    }
    const match = claiming[0]
    if (match.kind === 'revoked') {
      const pages = owner.state.revokedPages.get(match.entry.source_key) ?? []
      pages.push(pagePath)
      owner.state.revokedPages.set(match.entry.source_key, pages)
      continue
    }
    const item = match.item
    // The manifest declares the exact frontmatter the page must carry; only
    // source_revision is allowed to drift (that is what makes a page
    // outdated). A page that drops another declared field, or changed its
    // value, is invalid instead of current.
    if (typeof fields.source_revision !== 'string' || !REVISION_RE.test(fields.source_revision)) {
      owner.state.invalid.push({
        source_key: item.source_key,
        path: pagePath,
        error: 'source_revision ist ungültig',
      })
      continue
    }
    const splitAudioRevision = owner.manifest.version === AUDIO_MANIFEST_VERSION
    const mismatch = Object.entries(item.frontmatter).find(([name, value]) => {
      if (name === 'source_revision' || String(fields[name]) === String(value)) return false
      if (!splitAudioRevision || name !== 'source_path') return true
      try {
        checkRelativePath(fields[name])
        return false
      } catch {
        return true
      }
    })
    if (mismatch) {
      owner.state.invalid.push({
        source_key: item.source_key,
        path: pagePath,
        error: `Frontmatter-Feld ${mismatch[0]} weicht ab`,
      })
      continue
    }
    const pending = owner.state.pending.get(item.source_key) ?? []
    pending.push({
      pagePath,
      source_revision: fields.source_revision,
      originChanged: Boolean(
        splitAudioRevision && fields.source_path !== item.frontmatter.source_path,
      ),
    })
    owner.state.pending.set(item.source_key, pending)
  }

  const results = {}
  for (const [sourceName, adapter] of Object.entries(adapters)) {
    const result = emptyResult()
    if (adapter.failure) {
      result.invalid.push({ path: adapter.sourceRoot, error: adapter.failure })
      results[sourceName] = result
      continue
    }
    result.invalid.push(...adapter.state.invalid)
    for (const item of adapter.manifest.items) {
      const source_path = path.join(adapter.sourceRoot, item.source_path)
      const wiki_path = path.join(wikiSourceRoot, item.wiki_path)
      const base = {
        source_key: item.source_key,
        source_path,
        source_revision: item.source_revision,
        ...(sourceName === 'audio'
          ? { manifest_version: adapter.manifest.version, claim: item.claim }
          : {}),
        ...(adapter.manifest.version === AUDIO_MANIFEST_VERSION
          ? { source_sha256: item.source_sha256 }
          : {}),
        wiki_path,
        frontmatter: item.frontmatter,
      }
      const pages = adapter.state.pending.get(item.source_key) ?? []
      for (const page of pages) {
        if (page.pagePath !== wiki_path)
          result.invalid.push({
            source_key: item.source_key,
            path: page.pagePath,
            error: `erwarteter Pfad: ${wiki_path}`,
          })
      }
      if (pages.length > 1) {
        result.conflict.push({
          source_key: item.source_key,
          source_path,
          wiki_paths: pages.map((page) => page.pagePath),
        })
      } else if (pages.length === 1 && pages[0].pagePath === wiki_path) {
        const page = pages[0]
        if (page.source_revision === item.source_revision) {
          result.current.push(base)
          if (
            page.originChanged &&
            !adapter.manifest.errors.some((error) => error.source_key === item.source_key)
          ) {
            result.invalid.push({
              source_key: item.source_key,
              path: wiki_path,
              code: AUDIO_METADATA_REVIEW,
              error: 'Audio-Herkunft weicht ab; Wiki-Seite prüfen',
            })
          }
        } else result.outdated.push({ ...base, wiki_revision: page.source_revision })
      } else {
        result.new.push(base)
      }
    }
    for (const entry of adapter.manifest.revoked) {
      result.revoked.push({
        source_key: entry.source_key,
        source_path: null,
        wiki_paths: adapter.state.revokedPages.get(entry.source_key) ?? [],
      })
    }
    for (const orphaned of adapter.state.orphaned) result.orphaned.push(orphaned)
    for (const error of adapter.manifest.errors) {
      const metadataReview =
        adapter.manifest.version === AUDIO_MANIFEST_VERSION && error.error === AUDIO_METADATA_REVIEW
      result.invalid.push({
        ...(adapter.manifest.version === AUDIO_MANIFEST_VERSION && error.source_key
          ? { source_key: error.source_key }
          : {}),
        ...(metadataReview ? { code: AUDIO_METADATA_REVIEW } : {}),
        path: error.path ? path.join(adapter.sourceRoot, error.path) : adapter.sourceRoot,
        error: metadataReview
          ? 'Audio-Titel oder Herkunft geändert; Wiki-Seite prüfen'
          : error.error,
      })
    }
    results[sourceName] = result
  }

  finishAdapters(results, includeCurrent, targetCounts)
  const summary = Object.fromEntries(
    RESULT_NAMES.map((name) => [
      name,
      Object.values(results).reduce((total, result) => total + result.summary[name], 0),
    ]),
  )
  return { summary, adapters: results }
}

// Keep global counts even when narrowing paged details sent to the model. A
// filtered result must never hide a batch-wide blocker.
export function selectIngestStatus(
  status,
  {
    adapter,
    sourceKey,
    summaryOnly = false,
    offset = 0,
    limit = 10,
    recordChunkOffset,
    recordChunkBytes,
    recordChunkState,
    recordChunkIndex,
    statusState,
  } = {},
) {
  if (sourceKey !== undefined && adapter === undefined) {
    throw new Error('source_key erfordert adapter')
  }
  if (summaryOnly && sourceKey !== undefined) {
    throw new Error('summary_only und source_key können nicht kombiniert werden')
  }
  if (!Number.isInteger(offset) || offset < 0) {
    throw new Error('offset muss eine nicht-negative Ganzzahl sein')
  }
  if (!Number.isInteger(limit) || limit < 1 || limit > 25) {
    throw new Error('limit muss eine Ganzzahl zwischen 1 und 25 sein')
  }
  if (statusState !== undefined && !RESULT_NAMES.includes(statusState)) {
    throw new Error('status_state ist ungültig')
  }
  if (recordChunkIndex !== undefined && recordChunkState === undefined) {
    throw new Error('record_chunk_index erfordert record_chunk_state')
  }
  if (
    recordChunkOffset === undefined &&
    [recordChunkBytes, recordChunkState, recordChunkIndex].some((value) => value !== undefined)
  ) {
    throw new Error(
      'record_chunk_state, record_chunk_index und record_chunk_bytes erfordern record_chunk_offset',
    )
  }
  if (recordChunkOffset !== undefined) {
    if (adapter === undefined || summaryOnly) {
      throw new Error('record_chunk_offset erfordert adapter')
    }
    if (
      sourceKey === undefined &&
      (recordChunkState === undefined || recordChunkIndex === undefined)
    ) {
      throw new Error(
        'record_chunk_offset erfordert source_key oder record_chunk_state und record_chunk_index',
      )
    }
    if (!Number.isInteger(recordChunkOffset) || recordChunkOffset < 0) {
      throw new Error('record_chunk_offset muss eine nicht-negative Ganzzahl sein')
    }
    const chunkBytes = recordChunkBytes ?? RECORD_CHUNK_BYTES
    if (!Number.isInteger(chunkBytes) || chunkBytes < 4 || chunkBytes > RECORD_CHUNK_BYTES) {
      throw new Error('record_chunk_bytes muss eine Ganzzahl zwischen 4 und 1536 sein')
    }
    if (recordChunkState !== undefined && !RESULT_NAMES.includes(recordChunkState)) {
      throw new Error('record_chunk_state ist ungültig')
    }
    if (
      recordChunkIndex !== undefined &&
      (!Number.isInteger(recordChunkIndex) || recordChunkIndex < 0)
    ) {
      throw new Error('record_chunk_index muss eine nicht-negative Ganzzahl sein')
    }
    return selectIngestRecordChunk(status, {
      adapter,
      sourceKey,
      state: recordChunkState,
      index: recordChunkIndex,
      offset: recordChunkOffset,
      chunkBytes,
    })
  }

  for (let pageLimit = limit; pageLimit > 0; pageLimit -= 1) {
    const page = selectIngestStatusPage(status, {
      adapter,
      sourceKey,
      summaryOnly,
      offset,
      limit: pageLimit,
      statusState,
    })
    if (Buffer.byteLength(JSON.stringify(page), 'utf8') <= STATUS_OUTPUT_BUDGET_BYTES) return page
  }

  return oversizedStatusResult(status, {
    adapter,
    sourceKey,
    summaryOnly,
    offset,
    statusState,
  })
}

function selectIngestStatusPage(
  status,
  { adapter, sourceKey, summaryOnly, offset, limit, statusState },
) {
  let hasMore = false
  const adapters = Object.fromEntries(
    Object.entries(status.adapters).map(([name, result]) => {
      const selected = { ...result }
      for (const state of RESULT_NAMES) {
        let entries = result[state]
        if (statusState !== undefined && state !== statusState) entries = []
        if (adapter !== undefined && name !== adapter) entries = []
        if (sourceKey !== undefined && ['new', 'outdated', 'current'].includes(state)) {
          entries = entries.filter((item) => item.source_key === sourceKey)
        }
        if (summaryOnly && ['new', 'outdated', 'current'].includes(state)) entries = []
        selected[state] = entries.slice(offset, offset + limit)
        if (entries.length > offset + limit) hasMore = true
      }
      return [name, selected]
    }),
  )

  return {
    summary: status.summary,
    adapters,
    page: {
      offset,
      limit,
      has_more: hasMore,
      next_offset: hasMore ? offset + limit : null,
    },
  }
}

function selectIngestRecordChunk(status, { adapter, sourceKey, state, index, offset, chunkBytes }) {
  const result = status.adapters[adapter]
  if (!result) throw new Error(`unbekannter Adapter: ${adapter}`)
  const candidates = state === undefined ? ['new', 'outdated', 'current'] : [state]
  const useIndex =
    index !== undefined &&
    (sourceKey === undefined || !['new', 'outdated', 'current'].includes(state))
  const foundState = candidates.find((name) =>
    useIndex
      ? result[name][index] !== undefined &&
        (sourceKey === undefined || result[name][index].source_key === sourceKey)
      : result[name].some((item) => item.source_key === sourceKey),
  )
  if (!foundState) throw new Error(`kein Statusdatensatz für adapter: ${adapter}`)

  const record = useIndex
    ? result[foundState][index]
    : result[foundState].find((item) => item.source_key === sourceKey)
  const serialized = JSON.stringify(record)
  const characters = Array.from(serialized)
  if (offset > characters.length) throw new Error('record_chunk_offset liegt hinter dem Datensatz')
  let end = offset
  let size = 0
  while (end < characters.length) {
    const characterBytes = Buffer.byteLength(characters[end], 'utf8')
    if (size + characterBytes > chunkBytes) break
    size += characterBytes
    end += 1
  }
  const chunk = characters.slice(offset, end).join('')
  const response = {
    summary: status.summary,
    record: {
      state: foundState,
      index: result[foundState].indexOf(record),
      offset,
      next_offset: end < characters.length ? end : null,
      total_characters: characters.length,
      json: chunk,
    },
  }
  if (Buffer.byteLength(JSON.stringify(response), 'utf8') > STATUS_OUTPUT_BUDGET_BYTES) {
    throw new Error('record_chunk_bytes überschreitet das Status-Ausgabebudget')
  }
  return response
}

function oversizedStatusResult(status, { adapter, sourceKey, summaryOnly, offset, statusState }) {
  const oversized_records = []
  for (const [name, result] of Object.entries(status.adapters)) {
    if (adapter !== undefined && name !== adapter) continue
    for (const state of RESULT_NAMES) {
      if (statusState !== undefined && state !== statusState) continue
      if (summaryOnly && ['new', 'outdated', 'current'].includes(state)) continue
      const entries = result[state].filter(
        (item) =>
          sourceKey === undefined ||
          !['new', 'outdated', 'current'].includes(state) ||
          item.source_key === sourceKey,
      )
      const item = entries[offset]
      if (item && Buffer.byteLength(JSON.stringify(item), 'utf8') > 1024) {
        oversized_records.push({
          adapter: name,
          state,
          index: result[state].indexOf(item),
          ...(item.source_key === undefined ? {} : { source_key: item.source_key }),
        })
      }
    }
  }
  const response = {
    summary: status.summary,
    page: { offset, limit: 0, has_more: true, next_offset: null, blocked: true },
    error: {
      code: 'status_output_budget_exceeded',
      message:
        'Statusdetails überschreiten das Ausgabebudget. Filtere nach adapter; große Einträge können mit record_chunk_offset stückweise abgerufen werden.',
    },
    oversized_records: oversized_records.slice(0, 8),
  }
  if (Buffer.byteLength(JSON.stringify(response), 'utf8') > STATUS_OUTPUT_BUDGET_BYTES) {
    response.oversized_records = []
  }
  return response
}
