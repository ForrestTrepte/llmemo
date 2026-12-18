# llmemo

A record-and-replay cache for LLM calls, stored as plain files that are committed to git.

**Status (2026-12-18): version 0.6.0 of the Python package is released** to the
[format spec](spec/README.md): keys and hashing, the stored form, file and memory stores,
`call()`/`acall()`, record and replay modes, refresh, failures, stats, hooks, locking, the
spending limit and spending ledger, random entry IDs (K11), listing, finding, and verifying
entries, removing chosen entries (T10), hash-only request values (K12), subscription usage
readings (M8) and the rates computed from them (`llmemo limits`), and the built-in Claude
CLI and OpenRouter backends (A10), which stop cleanly at a usage limit or when the account
can't pay, and OpenRouter's half-price Batch API (`OpenRouterBatch`, A11), which resumes
after a stop. It passes every shared test vector. Pruning (T3), the cost report (T4), and
verify's secret scan (T5) aren't written yet. This README holds the project's goals and requirements. The first implementation will be a Python package, and its first
user is [ConceptExpansion](https://github.com/ForrestTrepte/ConceptExpansion). A TypeScript
package that reads and writes the same cache format may follow, in this same repository.

## Using llmemo

Install the Python package from this repository. There's no PyPI release.

```
uv add "llmemo @ git+https://github.com/ForrestTrepte/llmemo@v0.6.0#subdirectory=python"
```

Your `uv.lock` pins the exact commit. Change the tag in that command to upgrade. The package's
[readme](python/README.md) and [examples/quickstart.py](python/examples/quickstart.py)
show the API.

```python
from llmemo import Cache, ClaudeCli

cache = Cache("sim/cache", mode="replay", spend_limit=1.00)  # commit sim/cache/
claude = ClaudeCli()
request = ClaudeCli.request(
    "claude-sonnet-5-5",  # a full model ID; aliases like "sonnet" are rejected
    [rules_doc, "\n\nNow play as player 2."],  # parts, each stored once
    system=[role_prompt, setting_doc],  # required; parts are concatenated
    json_schema=MOVE_SCHEMA,  # optional structured output
)
result = cache.call(request, claude, label="player-move", variant="trial-3", attempt=0)
move = parse_and_validate(result.reply["structured_output"])  # your code, on every use (E1)
```

Things to know:

- **Choose a mode.** There is no default. Use `record` while developing and `replay` in CI
  and tests, where a miss raises `CacheMiss` instead of calling the model. Before the first
  recording the cache folder doesn't exist, and replay treats it as empty.
  `LLMEMO_MODE=record` or `LLMEMO_MODE=replay` overrides the code. Commit the cache folder.
  It creates its own `.gitattributes` and `.gitignore`.
- **Set a spending limit** (`spend_limit=`, or a shared `SpendLimit`). It stops a runaway
  retry loop. For `claude -p` on a subscription, the CLI's reported API-equivalent cost
  counts toward it (M6). To keep a committed record of spending, pass `ledger=Ledger()`
  (M7). Its file is named after git's `user.name`, or `LLMEMO_DEVELOPER` if that's set.
- **Claude CLI requests** ([spec/backends.md](spec/backends.md) §1) need a full model ID
  and a `system` prompt, which replaces Claude Code's own. Each call runs in an empty
  temporary folder with no tools, MCP servers, settings, or project files, so the reply
  depends only on the request. Build the request with `ClaudeCli.request`.
- **Split large shared text into parts.** `prompt` and `system` may be lists of strings.
  Each long part, such as a reference document, is stored once as a `.txt` file however
  many entries use it (S4).
- **The Claude CLI reply is not the CLI's whole output.** The entry keeps a fixed list of
  members of the CLI's JSON (`result`, `structured_output`, `stop_reason`, `usage`,
  `modelUsage`, and a few more; see E1). The rest is session IDs, timings, and the login's
  credential expiry, which don't belong in committed files.
- **`variant` and `attempt` are part of the key.** Use `variant` for independent samples or
  rerolls, and `attempt` for retries after invalid output, so a replay repeats the same
  sequence of failures and successes (K3, K4).
- **Stop cleanly at a usage limit.** When the subscription's limit refuses a call,
  `ClaudeCli` raises `UsageLimitReached` (a `BackendError`) with `resets_at`, a UTC
  `datetime`, or `None` if the CLI didn't say. It's never saved as a failure. Stop the run,
  and rerun after `resets_at`: everything recorded so far replays from the cache.
- **Stop cleanly when the account can't pay.** OpenRouter's HTTP 402 (credit too low) and
  `claude -p`'s "out of usage credits" (the plan doesn't cover the model, e.g. Fable on
  Pro) raise `InsufficientCredit` (a `BackendError`), which is never saved either. Waiting
  won't help: add credits or switch models, then rerun. OpenRouter reserves credit for
  every request in flight at the output price times `max_tokens` (the model's longest
  reply if it isn't set), so set `max_tokens` when running several calls on a small
  balance.
- **Measure a run against the subscription's limits** with
  `claude.record_usage(ledger, source="run my-run start")` before the run's first call,
  and again with `"… end"` in a `finally`. Each writes a reading of every limit window to
  the ledger (M8). A probe costs about $0.0002 API-equivalent and a few seconds, and
  covers the whole account, so skip it when a run only replays. To count the probes
  against the run's spending limit, pass `spend_limit=cache.spend_limit`.
- **Turn readings into a rate.** `subscription_rates(read_ledgers())` pairs each run's
  readings, divides each window's change by the cost of the subscription calls in between,
  and gives `percent_per_usd` (e.g. 3.4% of the 5-hour window per $1), `usd_per_window`,
  bounds from the readings' rounding, and `left_usd()`. `llmemo limits` prints the same as
  a table, with about how much is left now (`--json` for a script). Measure on runs of a
  few dollars, with nothing else using the account at the time: a reading covers the whole
  account.
- **Re-record a call** with `refresh=True` on that call. It's replaced once per `Cache`,
  and later calls in the run hit the new entry.
- **If the cache is damaged**, errors don't name the file, since file names are hashes of
  requests that may be private (K11). Run `cache.verify()`, which lists every damaged file
  with its path.
- **Remove entries** with `cache.remove(...)`, passing entries from `cache.entries()`
  chosen by whatever you like. For example, to stop saved failures from replaying (such as
  account errors saved by 0.4.0, which are kind `http`):
  `cache.remove(e for e in cache.entries(failures=True) if e.error and e.error.get("httpStatus") == 402)`.
  Commit the deleted files.
- **Keep private inputs out of the cache** with `HashOnly(value)` anywhere in a request,
  e.g. a picture you may not publish:
  `{"image_url": {"url": HashOnly(data_url)}}` for OpenRouter, or a `HashOnly(text)` part
  of `ClaudeCli.request`'s `prompt` or `system`. The backend gets the value, but the cache
  stores only its SHA-256, so the reply can be committed without it. The same value hits;
  a different one misses. The hash hides the content, not whether a guessed value was
  used, so it doesn't protect short or guessable values. llmemo 0.4 and earlier refuse
  these entries (`entryFormat` 3).
- **Batch calls that can wait** with `OpenRouterBatch()` in place of `OpenRouter()`. It
  takes the same requests, so its entries are the same as normal calls' and replay
  through either. Each call is a batch of one, billed at about half price, and takes
  minutes to hours (up to 96 on Google Vertex), so run many at once with
  `await cache.acall(request, batch.acall)`. Not every model has a batch endpoint that
  OpenRouter bills itself; `/models` lists those that do as `<model>:batch`, and some
  need your own provider key. Base64 images (so `HashOnly` pictures), `stream`, web
  search, and provider routing other than `only` and `allow_fallbacks` are refused before
  sending. If the process stops, its batches still finish and are paid for. A rerun
  within 30 days collects their replies instead of paying again: each call keeps a
  gitignored `.pending.lock` record in the cache folder while its batch runs.
- **Parse and validate the reply every time.** llmemo stores the raw reply. A reply that
  arrived but is invalid is cached like any other (E5).

## Why

Several of the owner's projects call LLMs from scripts, notebooks, and tests, and each one
built its own cache so it could:

- rerun an experiment or test for free when the calls haven't changed,
- keep a permanent, reviewable record of what each model was asked and what it said, and
- run tests and CI with no API key.

Those caches work, but each has different flaws (see [docs/prior-art.md](docs/prior-art.md)).
One uses Python `repr` and SHA-1 in a flat directory of 100,000 files. Others use pickled
SQLite caches that git can't merge, or a single JSON file that is rewritten on every call.
Only one of them handles parallel recording safely. llmemo will be the one cache they can
all share.

## Goals

1. **Record once, replay forever.** A call whose inputs haven't changed is answered from
   the cache, with no API key, no network, and no cost. This works even after the model
   is retired.
2. **Git-native.** Entries are small text files that are readable in a diff and never
   conflict when branches merge. The cache is meant to be committed.
3. **Works with any backend.** llmemo wraps any `request -> response` callable: an HTTP
   SDK, an OpenAI-compatible endpoint, or a subprocess. It ships two ready-made backends,
   the Claude CLI (`claude -p`) and OpenRouter (A10). The cache itself doesn't depend on
   either.
4. **One format for every language.** The on-disk format is specified independently of
   Python, so a TypeScript package can share caches with the Python one.
5. **Trustworthy.** Every entry is checked when it is read. Secrets are never stored.
   Nothing in the cache is executed or unpickled.
6. **Cost and latency stay visible.** Each entry records what the call cost and how long
   it took, so replayed runs can report what they would have cost without the cache.
7. **Small.** It has a small API, few dependencies, and is easy to adopt.

## Non-goals

- **Semantic or fuzzy matching.** A hit requires exactly the same key. Similar prompts
  don't count.
- **Prompt templating, output parsing, and adapters for every provider.** llmemo stores
  the raw reply, and the caller parses and validates it every time. Beyond the two
  built-in backends (A10), callers write their own callable.
- **Making keys deterministic.** If the caller builds a request using unseeded randomness
  or unordered iteration, every run misses. llmemo can help explain a miss (T6), but it
  can't prevent one.
- **Rate limiting, concurrency limits, and retrying failed calls.** Every Python project
  has its own version of these, but they aren't caching. They might become a separate
  module later (see Open questions).

## Users

| Project | Language | Role |
|---|---|---|
| [ConceptExpansion](https://github.com/ForrestTrepte/ConceptExpansion) | Python | **First user.** Simulated playtests via `claude -p`. Its 26 requirements are included below as `[CE n]`. |
| [Threshold](https://github.com/ForrestTrepte/Threshold) | TypeScript | Informs the design. It has the most complete cache (parallel-safe recording, replay-only tests, pruning). A future TypeScript package would fit it. |
| [WordSpace](https://github.com/ForrestTrepte/WordSpace) | Python | Informs the design. It has the largest cache (104k entries), lets old entries keep matching when the key gains fields, and records failed calls. |
| [SoCloverAI](https://github.com/ForrestTrepte/SoCloverAI) | Python | Informs the design. It caches embeddings, tracks cached and uncached cost, and shows the problems with litellm and LangChain caches. |

The three projects that inform the design won't be changed for now. It should still be
possible to move each of them onto llmemo later.

## Requirements

Requirement IDs are stable. Don't renumber them. Withdraw a requirement by striking it
through and saying why. Tags show where each one came from: `[CE n]` is
ConceptExpansion's [cache requirement](https://github.com/ForrestTrepte/ConceptExpansion/blob/06ca8d250907a459d544c3de515b86e8eff7efda/docs/simulated-playtesting.md#cache-requirements)
*n* (that list was removed from ConceptExpansion once llmemo met it, so the link is to the
last commit that has it), and `[T]`, `[WS]`, and `[SC]` stand for Threshold, WordSpace, and SoCloverAI.
**(later)** marks requirements that the first release doesn't need.

### Keys

- **K1. Stable hash.** The key hash is the SHA-256 of the key's canonical JSON, as
  lowercase hex, and names the entry's file. Python and TypeScript must produce identical
  bytes, so canonicalization follows RFC 8785 ([spec/format.md](spec/format.md) §2). It
  never uses Python's `hash()`, `repr`/`str` of objects, or pickle. The key hash isn't
  the ID llmemo hands out (K11). `[CE 1] [T]`
- **K2. The caller defines the key.** The caller passes the key as plain JSON data:
  backend, exact model ID (not an alias), system prompt, messages, tools, every setting,
  and the output schema. llmemo doesn't guess at fields. `[CE 2] [T]`
- **K3. Variant** in the key: an optional free-form string that separates otherwise
  identical calls, e.g. `trial-3` for independent samples, or a branch ID when rerolling.
  WordSpace and SoCloverAI call this a "trial", and Threshold calls it a `variant`.
  `[CE 3] [WS] [SC] [T]`
- **K4. Attempt number** in the key, so a run that retried after invalid output replays
  the same sequence of failures and successes. `[CE 4] [T]`
- **K5. Optional label** (e.g. a prompt ID) in the key. It isn't needed for uniqueness,
  but it groups entries and makes them easy to identify in logs, reports, and pruning. `[T]`
- **K6. Fields outside the key are explicit.** Values such as timeouts, CLI version, and
  tags are passed separately from the key and stored only as metadata. API keys are
  never passed in at all. `[CE 5]`
- **K7. Versioned key format.** The format version is part of what gets hashed. `[CE 6]`
- **K8. Keys can gain fields.** Adding a new key field must not invalidate existing
  entries as long as calls that don't use the field leave it absent. This must not
  depend on code defaults: WordSpace left out fields that equaled their default, so
  changing a default would silently reuse entries recorded with the old value
  ([docs/prior-art.md](docs/prior-art.md#wordspace)). `[WS] [T]`
- **K9. Attachments are hashed by content.** Attached files and images are included in
  the key by their content hash. `[CE 2]`
- **K10. Every read checks the key.** Each entry stores its full key. On read, the
  stored key is compared with the requested one, which catches hash collisions and
  edited files. `[T]`
- **K11. Entry IDs say nothing about the request.** Each entry has a random ID, assigned
  when it's recorded and stored in the entry. Results, hooks, ledger rows, logs, and
  error messages use it. They never show the key hash, or the hash of a stored text, since
  either is a fingerprint: a published one lets anyone confirm a guess about a private
  request ([spec/format.md](spec/format.md) §5.5). An entry converted from the first
  format keeps the key hash it already had as its ID, until it's refreshed. `[user]`
- **K12. Hash-only request values.** The caller can mark any value in a request to be
  kept by its hash only. The backend gets the value, but no file in the cache holds it,
  so a cache can be committed when its replies may be published but some inputs (e.g.
  licensed pictures) may not. The same value still hits and a different one misses
  ([spec/format.md](spec/format.md) §3.2). `[user]`

### Entries

- **E1. The raw reply is stored unchanged.** Parsing is the caller's job, and the caller
  validates the reply on every use. So a change to validation code takes effect without
  re-recording. A built-in backend may keep only a fixed list of the reply's members
  when the rest describes the session rather than the reply. The Claude CLI backend
  does this: it keeps the members listed in [spec/backends.md](spec/backends.md) §1.3
  unchanged and drops session IDs, timings, and the login's credential expiry (E4).
  `[CE 7] [T]`
- **E2. Metadata**, kept for information only: when the entry was recorded, latency,
  token usage (input, output, reasoning, and tokens read from or written to the
  provider's prompt cache), cost, the model and host that actually answered, the tool or
  CLI version, the code version (`<commit>[-dirty]`), who recorded it (e.g. `claude`,
  `developer`, or `ci`), and caller-defined tags (e.g. run, game, role). Usage and cost
  are optional, since not every backend reports them. `[CE 8] [T] [WS] [SC]`
- **E3. Versioned entry format**, separate from the key format version, so entries can
  be migrated without changing their keys. `[T] [WS]`
- **E4. No secrets.** Entries and metadata never contain API keys or credentials. A check
  for known secret values is provided (see T5). `[CE 9] [T]`
- **E5. Failed calls.** A reply that arrived but is invalid (refused, cut off, not JSON,
  or wrong schema) is cached like any other. When no reply arrived (a network or HTTP
  error, or a timeout), nothing is cached by default. As an option, the failure can be
  saved for diagnosis or replayed on purpose, as WordSpace does with `.exception` and
  `.inject` files. A usage limit (e.g. a subscription's 5-hour limit) has its own error,
  with the reset time when the backend reports it, and is never saved, since it's about the
  account rather than the request. So does an account that can't pay for the call (its
  credit is too low, or its plan doesn't cover the model). `[CE 10] [T] [WS] [user]`
- **E6. (later) Streaming.** A complete reply (text plus any tool call) can be replayed
  as a stream, so a cached chat feels the same as a live one. `[T]`

### Storage

- **S1. One file per entry**, written as pretty-printed JSON with a stable key order,
  UTF-8, LF line endings, and a trailing newline. When Python and TypeScript write the
  same entry, the bytes should be identical. `[CE 11] [T]`
- **S2. Hash-prefix folders** (e.g. `ab/ab12….json`). GitHub's web UI lists only 1,000
  files per directory, and WordSpace's flat directory already holds 104k. `[CE 11] [T] [WS]`
- **S3. Never SQLite, pickle, or one big file.** A SQLite database committed with its
  write-ahead-log files can't be merged, and pickle runs code when it is loaded. A single
  JSON file has to be rewritten on every call and conflicts on every merge. `[CE 11] [SC]`
- **S4. Large text is stored once, with real newlines.** Any string in a key or reply
  that contains a newline, or is longer than 512 UTF-8 bytes, is stored as a
  plain `.txt` file named by its SHA-256, in the same 3-hex-digit folders as entries. The
  entry refers to the file instead of holding the text. The same text is stored only
  once, wherever it appears, and it's readable in diffs. Details:
  - The entry hash covers the full text, not the reference. So the rule for which
    strings move to files can change without invalidating any entries.
  - Each text file is checked against its hash when read.
  - Git must not convert the files' line endings, so they are marked `-text` in
    `.gitattributes`.
  - Text files are written before their entry. They're named by content, so writing one
    twice is harmless.
  - Entries aren't self-contained, which is accepted. Pruning (T3) also removes text
    files that no entry uses.
  - There is no automatic sharing of common prefixes. To share a long prefix, callers
    pass the request as a list of parts (e.g. separate messages), and each part is stored
    once.
  `[CE 12] [user]`
- **S5. Atomic writes.** Each entry is written to a temporary file and then linked into
  place, which fails if the entry already exists. So a reader never sees a partly written
  entry, and if two writers record the same key, the first one wins. When that happens, a
  warning names the entry, since someone paid for a duplicate call. `[CE 13] [T] [user]`
- **S6. No duplicate paid calls.** Parallel threads, coroutines, and processes that need
  the same missing entry wait for one recorder instead of each paying for the call.
  Across processes this uses lock files. A lock that hasn't been refreshed for a set time
  is treated as abandoned and taken over, and stale locks and temporary files are cleaned
  up. `[CE 13] [T]`
- **S7. No silent overwrites.** Replacing an entry requires an explicit refresh (M3). `[CE 14]`
- **S8. Entries are untrusted.** Every read enforces a size limit and checks the schema
  and the key (K10). Content from the cache is never executed. `[T]`
- **S9. Scales to hundreds of thousands of entries.** A lookup touches only the entry's
  own file. Nothing loads an index of the whole cache at startup. An optional check fails
  when the cache grows past a size limit. `[WS] [SC] [T]`
- **S10. Pluggable stores.** Backends include a file store and an in-memory store (for
  tests and short sessions, like Threshold's per-game cache in the browser). A file store
  can have an in-memory layer for speed. `[T] [WS]`
- **S11. Any location, several caches.** The cache directory is configurable, and one
  project can use several caches, e.g. a committed cache for completions and a gitignored
  one for bulky embeddings. `[SC]`
- **S12. Embeddings.** Embedding responses (arrays of floats) are supported from the
  first release, at SoCloverAI's scale: 60k vectors, which take 2.1 GB as JSON text.
  Each vector is stored as a little-endian binary file named by its SHA-256, in the same
  folders as text files (S4), and the entry refers to it. The default is float64
  (`.f64`, exact, about 2.8× smaller than JSON). float32 (`.f32`, about 5.6× smaller) is
  used when the caller opts in, or when the provider already returns float32. Large
  embedding caches are expected to be gitignored (S11). `[SC] [user]`

### Modes

There is no default mode. The caller must choose one. `[user]`

- **M1. Read-write:** a miss calls the backend and records the result. `[CE 15] [T]`
- **M2. Cache-only (replay):** a miss raises an error that names the label, variant, and
  attempt (not the key hash, K11), and says how to record the entry. CI and tests use this mode. `[CE 16] [T]`
- **M3. Refresh** selected entries by calling again and replacing them. The caller
  selects them call by call (`refresh=True`), by whatever it knows, such as the label or
  a tag. Each entry is replaced at most once per cache, so later calls in the same run
  hit the new entry. `[CE 17] [T] [WS]`
- ~~**M4. Dry run:** count misses and estimate their cost without calling.~~ `[CE 18]`
  Withdrawn on 2026-11-20. No project has one. In a multi-step run, every call after the
  first miss depends on the missing reply, so a dry run can't count them. A
  `contains(key)` check (A9) covers the simple case.
- **M5. Configurable from the environment**, so the mode can be switched without code
  changes (e.g. `LLMEMO_MODE=record`, like Threshold's `LLM_CACHE=record`). This is an
  override only. It doesn't create a default. `[T]`
- **M6. Spending limit:** stop calling the backend once a run has spent a set amount, as
  protection against a runaway retry loop. Each project sets its own limit. llmemo's own
  tests are capped at $0.10 per run. A Claude subscription run through `claude -p`
  reports what the call would have cost through the API, not money actually spent, but
  that figure counts toward the limit, since it's the best available measure of usage.
  `[T] [user]`
- **M7. Spending ledger:** a committed, append-only record of every backend call that
  reported a cost, in `llm-spend/<branch>/<developer>.jsonl`, so spending over time is
  visible by branch, developer, who ran it (`claude`, `developer`, `ci`), model, and
  billing (API money or a subscription's API-equivalent cost). Each file has one writer
  on one branch, so ledgers never conflict when branches merge. Snapshots of an API key's
  total, as the provider reports it, show spending the call rows don't see. llmemo's own
  development spending is kept this way too. Specified in
  [spec/format.md](spec/format.md) §10. `[T] [user]`
- **M8. Subscription usage readings:** a run on a subscription can record, in the ledger
  (M7), how much of each usage-limit window the account had used, before and after the
  run. A small probe call makes the reading, so it can be planned in terms of the limits
  (e.g. "about 20% of the 5-hour window"). Specified in [spec/format.md](spec/format.md)
  §10.2 and [spec/backends.md](spec/backends.md) §1.5. `[user]`

### API

- **A1. Wraps any callable.** llmemo wraps any function from request to response, such as
  an HTTP SDK or a subprocess call (ConceptExpansion needs the subprocess case). The
  callable returns the raw reply plus optional usage, cost, and served-model metadata.
  `[CE 19]`
- **A2. Small API**, e.g. `cache.call(key, fn, variant=None, attempt=0, tags={...})`.
  `[CE 20]`
- **A3. Sync and async**, both safe for parallel calls. The sync API must work in Jupyter
  notebooks, where an event loop is already running (WordSpace needed `CompatTaskGroup`
  for this). `[CE 20] [WS]`
- **A4. Stats.** Every result says whether it was cached or recorded, along with its
  metadata. The package keeps running totals of hits, misses, cached cost (what replayed
  calls originally cost), uncached cost (what this run spent), and tokens. The totals can
  be broken down by label and model, reset, and added together across runs. All three
  Python projects currently build these totals by hand. `[WS] [SC] [T] [user]`
- **A5. Hooks:** before and after each recorded call (e.g. a spending ledger or limit),
  and whenever an entry is used (e.g. for run manifests or cost reports). `[T]`
- **A6. Few dependencies, Python 3.12 or later, and an MIT license**, with full type
  hints that pass a strict type check. All three Python users already run 3.12. CE 21
  asked for 3.10 or later. `[CE 21] [WS] [SC] [user]`
- **A7. Quiet logging by default**, with an option for one line per hit and per miss.
  `[WS]`
- **A8. (later) Batches.** Batched requests (e.g. embeddings) can be cached item by item,
  so a growing vocabulary doesn't miss whenever the batch changes. `[SC]`
- **A9. `contains(key)`** checks whether an entry exists without calling the backend or
  changing the stats. `[CE 18]`
- **A10. Two built-in backends**, optional, alongside any callable (A1):
  - **Claude CLI:** `claude -p` run headless as a subprocess, on the owner's Claude
    subscription. Recorded with full model IDs. The usage and cost it reports are
    stored, and the CLI version is stored as metadata outside the key (K6).
    ConceptExpansion's playtests need this backend.
  - **OpenRouter:** its chat-completions HTTP API, with the key in an environment
    variable. This works with any model OpenRouter offers.
  `[CE 19] [T] [user]`
- **A11. OpenRouter Batch API:** the OpenRouter backend's requests can be sent through
  OpenRouter's Batch API, at about half the price per token, for calls whose replies can
  wait hours. A batched call makes the same key and entry as a normal one, and only its
  metadata says it was batched ([spec/backends.md](spec/backends.md) §3). (#16) `[user]`

### Tools for analysis and maintenance

- ~~**T1. Search entries** by label, tag, or metadata without calling a model.~~ `[CE 22]`
  Withdrawn on 2026-11-20. No project searched its cache this way. Iterating over entries,
  which pruning and verification need anyway, is enough.
- ~~**T2. Run manifests** list the entry hashes a run used.~~ `[CE 23] [T]` Withdrawn on
  2026-11-20. The `onEntryUsed` hook (A5) already gives callers the hashes a run used.
  Threshold writes them to a file this way, so it has no separate manifest format.
- **T3. Prune** entries and stored text that aren't in a given set of used hashes. The
  set is collected through the hook (A5) during a full, passing run, as Threshold does
  with `cache:prune`. `[CE 24] [T]`
- **T4. Cost and latency report:** what a run (or a set of entries) would have cost, and
  how long it would have taken, without the cache. `[T] [SC] [WS]`
- **T5. Verify:** every entry parses and matches its hash and key, there are no leftover
  locks or temporary files, and no known secret value appears anywhere. It's the one
  place llmemo shows file names, which are hashes (K11). `Cache.verify()` does all but
  the secret scan, which comes later. `[T]`
- **T6. (later) Explain a miss** by showing which field differs from the nearest entry
  with the same label. `[CE 25]`
- **T7. (later) Command-line tool** for stats, showing entries, verifying, pruning, and
  migrating. `[CE 26] [T]`
- ~~**T8. Migrations:** rewrite entries to a new entry format, and import legacy caches
  when a project moves onto llmemo.~~ `[WS] [T]` Withdrawn on 2026-11-20. A project that
  adopts llmemo writes its own one-off conversion, or re-records. Entries stay versioned
  (E3), so a future format change can still be handled.
- **T9. (later) Maintain failure records:** delete saved failures once the call has
  succeeded, and mark failures that keep happening for replay (WordSpace's
  `maintain_exception_cache`). `[WS]`
- **T10. Remove entries** chosen by the caller, including error entries and failure records,
  e.g. account errors saved before they were recognized (#13), so the call is made again.
  `[user]`

### Cross-language

- **X1. A written format spec** covers key canonicalization, hashing, entry schema,
  directory layout, and versioning, independently of any language. Both packages
  implement it. `[user]`
- **X2. Shared test vectors.** These are key/hash pairs and entry files kept in the repo,
  and both test suites must pass them. `[user]`
- **X3. No language-specific encodings** (e.g. Python `Decimal`, enum `repr`, or
  datetimes with local offsets) in keys or entries. Timestamps are UTC ISO 8601 with
  milliseconds and `Z`. `[user]`
- **X4. A repository layout with room for both packages** and the spec they share. `[user]`

## Repository layout

```
docs/           Human- and agent-facing design docs
spec/           Language-neutral format spec and test vectors (X1, X2)
llm-spend/      This repo's own spending ledger (M7), written when live tests record
python/         The Python package
typescript/     Future TypeScript package (not created yet)
.github/        CI workflow
```

## Development

The Python side uses [uv](https://docs.astral.sh/uv/) for everything. The codespace
installs it and runs `uv sync` in `python/`, which creates `python/.venv` with the dev
tools. `python/.python-version` pins the interpreter, and `uv.lock` pins every package.

From `python/`:

```
uv run pytest
uv run mypy                # strict; also checks spec/tools
uv run ruff check ..       # the repo root, so spec/tools is included
uv run ruff format ..
```

To regenerate and check the test vectors, see [spec/README.md](spec/README.md).

[python/llmemo-api.pyi](python/llmemo-api.pyi) lists the package's public API: every name
in `__all__`, with signatures, public members, and the first paragraph of each docstring.
It's generated, in stub syntax only so editors and GitHub highlight it, and nothing imports
it. `tests/test_api.py` fails when it's out of date, so every API change shows in a diff.
After changing the API on purpose, run `uv run python tests/test_api.py` from `python/` and
commit the file with the change.

`tests/test_live.py` makes real calls through the built-in backends and records them in the
committed cache `python/tests/cache/`: OpenRouter calls when `OPENROUTER_API_KEY` is set,
and Claude CLI calls when `claude` is on the PATH outside CI (one small Haiku call on the
subscription, plus one with an unknown model, which uses nothing). Otherwise it replays
that cache, which is what CI does. The usage probe (M8) can't be replayed, so its live test
runs only with `LLMEMO_LIVE_PROBE=1`, and adds a ledger row each time. A Batch API call
(#16) takes minutes, so its test records only with `LLMEMO_LIVE_BATCH=1`, and otherwise replays. `tests/test_examples.py` runs each script in
`python/examples/` in replay mode against its committed cache in `examples/cache/`. After
changing an example, record its new entries with `LLMEMO_MODE=record` and commit them. Every live call in a run shares one $0.10
`SpendLimit` (`tests/conftest.py`), and each call they pay for adds a row to this repo's
ledger in `llm-spend/`. Commit the ledger along with the entries it paid for. To re-record an entry, pass
`refresh=True` for that call in the codespace, or delete the entry file (find it with
`grep -rl <entry ID> tests/cache`) and rerun.

**CI** ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs on GitHub Actions for
every push to `main`, every pull request, and on demand from the Actions tab. It runs the
commands above, then regenerates the vectors and fails if any file changes, then runs the
JavaScript vector check. CI has no API keys and makes no LLM calls: tests that need a
live call run in cache-only mode (M2) against committed entries, or are skipped. Live
calls run only in the codespace. Results show on each pull request and in the Actions
tab, or with `gh run list` and `gh run view --log-failed`.

**Releasing.** In one commit, set `version` in `python/pyproject.toml`, run `uv lock`, and
change the tag in both install commands (this README and `python/README.md`). Write the docs
as they should read once the release exists. After that commit is on `main`, tag it
`v<version>` and push the tag.

## Documentation

- [spec/format.md](spec/format.md): the cache format, with its
  [test vectors](spec/vectors/README.md). This is the contract between the Python and
  TypeScript packages.
- [spec/backends.md](spec/backends.md): the requests the built-in backends take and what
  they store, so both packages make the same keys for them.
- [docs/prior-art.md](docs/prior-art.md): how each of the owner's projects caches LLM
  calls, what worked, what didn't, and how each could move onto llmemo. It also reviews
  existing libraries and tools (vcrpy, litellm, DSPy, Inspect AI, and others) and what
  would go wrong if these projects used them.
- [docs/cross-language.md](docs/cross-language.md): where Python and TypeScript disagree
  on JSON, hashing, and files, and how the format avoids those differences.
- [CLAUDE.md](CLAUDE.md): instructions for AI agents working in this repo.

## Decisions

Newest at the bottom. Include the date and a one-line reason.

| Date | Decision | Why |
|---|---|---|
| 2026-11-20 | Python package first. ConceptExpansion is the first user | Its simulated-playtesting harness is waiting for a cache |
| 2026-11-20 | SoCloverAI, Threshold, and WordSpace inform the requirements but aren't changed now. Each should be able to adopt llmemo later | Learn from all their caches without taking on migrations yet |
| 2026-11-20 | The format is language-neutral, so a TypeScript package in this repo can share it | Threshold is TypeScript, and the same caching approach applies there |
| 2026-11-20 | No default mode; the caller must choose read-write or cache-only | Neither default is safe for every caller: one spends money unexpectedly, the other fails unexpectedly |
| 2026-11-20 | The key holds a free-form `variant` string, not an integer replicate | It covers trials and rerolls/branches alike |
| 2026-11-20 | Long text must be stored with real newlines | Prompts and replies have to be readable in diffs |
| 2026-11-20 | Embeddings are in scope for the first release | SoCloverAI needs them |
| 2026-11-20 | The Python package lives in `python/` | Leaves room for `typescript/` and a shared `spec/` |
| 2026-11-20 | Install from this repo's git URL for now; no PyPI yet | Simplest way to start |
| 2026-11-20 | Entries go in one level of 3-hex-digit folders (4,096 folders) | About 25 entries per folder at WordSpace's 104k, and under GitHub's 1,000-file listing limit until about 4M entries |
| 2026-11-20 | MIT license | Matches the owner's other projects |
| 2026-11-20 | Rate limiting, concurrency limits, and retries are out of scope | They belong in a separate module, not in this project |
| 2026-11-20 | Research existing solutions before building | Avoid building what already exists |
| 2026-11-20 | The package's tests make real LLM calls on a small budget, with keys from a Codespaces secret. Mock only what real calls can't produce | Real calls catch problems that mocks hide |
| 2026-11-20 | Withdrew dry run (M4), search (T1), run manifests (T2), and migrations (T8) | None was used in an existing project, or simpler features cover them (A5, A9). ConceptExpansion's list updated to match ([ConceptExpansion#1](https://github.com/ForrestTrepte/ConceptExpansion/pull/1)) |
| 2026-11-20 | Python 3.12 or later | Every current Python user runs 3.12 |
| 2026-11-20 | Strings that contain a newline or are long are stored once by hash as `.txt` files, and entries refer to them. Entries need not be self-contained | One mechanism gives real newlines in diffs and stores repeated text once |
| 2026-11-20 | No automatic prefix sharing for now. Callers split requests into parts | Automatic sharing makes the stored files depend on recording order, or breaks text into fragments that are hard to read |
| 2026-11-20 | Built-in backends for the Claude CLI and OpenRouter | ConceptExpansion uses the Claude subscription. OpenRouter covers every other model |
| 2026-11-20 | llmemo's own tests spend at most $0.10 per run. Other projects set their own limit | Keeps real-call testing cheap |
| 2026-11-20 | Embedding vectors are stored as binary files, float64 by default and float32 on request. Large embedding caches are gitignored | Measured on SoCloverAI's 1,536-dimension vectors: 34 KB each as JSON, 12 KB as float64 (exact), 6 KB as float32 (rounds every value by about 1 part in 10⁸). gzip saves only about 15% on floats |
| 2026-11-20 | The OpenRouter key is in `OPENROUTER_API_KEY`, a Codespaces secret declared in the devcontainer | Keeps the key out of the repo |
| 2026-11-20 | ConceptExpansion's requirements 3, 15, and 21 updated to match llmemo ([ConceptExpansion#2](https://github.com/ForrestTrepte/ConceptExpansion/pull/2)) | Its checklist should agree with the package |
| 2026-11-20 | Build llmemo rather than adopt an existing tool | No library or tool researched meets the core requirements: committed and mergeable files, caller-defined keys, a cross-language hash, and `claude -p` support ([docs/prior-art.md](docs/prior-art.md#existing-solutions)) |
| 2026-11-20 | Format version 1 is specified in [spec/format.md](spec/format.md). Canonical JSON is RFC 8785. The key envelope is `{keyFormat, attempt, label?, variant?, request}`, and file member names are camelCase | RFC 8785 is what JavaScript does already (Threshold's `canonicalJson` matches it). camelCase matches Threshold's entries and JavaScript |
| 2026-11-20 | A number whose value is an integer above 2^53 − 1 is rejected, even a float such as `1e16`. NaN, infinities, `-0`, and lone surrogates are rejected too | JavaScript can't tell `1e16` from an integer, so this is the only rule both languages can apply identically |
| 2026-11-20 | Absent and `null` differ. A member is absent only when it isn't there, and Python `None` is `null` | Callers build plain dicts, so no special "absent" value is needed. Closes the question in [docs/cross-language.md](docs/cross-language.md) |
| 2026-11-20 | Strings are stored as text when they contain a line feed or exceed 512 UTF-8 bytes. References look like `{"$llmemo.text": "<sha256>"}`, and caller member names starting with `$…llmemo` get an extra `$` in files | Bytes count the same in every language. Escaping means no caller data is ever refused, and `$schema`/`$ref` are left alone |
| 2026-11-20 | Each entry stores `contentSha256` of its stored reply. A damaged entry is an error (with a fixed code), never a miss | Hand edits to replies are detected, as edited keys are (K10). Treating damage as a miss would hide it |
| 2026-11-20 | Files are published by hard link, with no fallback. Locks are refreshed every 10 s by a timer and taken over after 60 s by renaming | A fallback would let readers see half-written files. A timer keeps long `claude -p` calls from looking abandoned, whatever the backend's timeout |
| 2026-11-20 | Vectors are generated by a Python reference (`spec/tools/`) and checked by an independent JavaScript implementation | Two implementations written from the spec catch places where the spec is ambiguous |
| 2026-11-21 | uv runs everything: the package's tools, the spec tools, and CI. The spec tools run in the package's environment but may not import `llmemo` (a ruff rule enforces this) | One pinned Python and toolset everywhere. The oracle's independence is about imports, not which interpreter runs it |
| 2026-11-21 | CI is GitHub Actions in cache-only mode, with no secrets and no live LLM calls | It can't spend money unattended, and it exercises replay, which is what llmemo is for. Live calls are tested in the codespace |
| 2026-11-21 | One ruff config at the repo root, line length 100, with E501 off. `uv_build` is the build backend | The formatter keeps code short. The long lines left are vector descriptions, clearer unwrapped |
| 2026-11-21 | `LICENSE` is at the repo root, and `python/LICENSE` is a symlink to it. `python/README.md` is a short package readme | GitHub detects the root license, and builds can't include files outside `python/` |
| 2026-11-21 | The modes are named `record` and `replay` (also the values of `LLMEMO_MODE`) | Short, and match Threshold's `LLM_CACHE=record` |
| 2026-11-21 | The public API is `Cache(store, mode=...)` with `call`, `acall`, `contains`, and `entry_id`. A backend is any `request -> Reply \| JSON value` callable. `Vector` marks embeddings. Errors are `CacheMiss`, `FormatError` (with the spec's `.code`), `SpendLimitExceeded`, `BackendError`, and `ReplayedError` | Follows A2 and Threshold's shape. The owner approved it before the core was built |
| 2026-11-21 | Only a `BackendError` raised by the backend is saved as a failure (`failures="save"` or `"replay"`). Other exceptions propagate and are never written | Any other exception is a bug, and its message could hold a secret (E4) |
| 2026-11-21 | Refresh (M3) is a predicate over `CallInfo` (entry ID, label, variant, attempt, tags). It replaces each entry at most once per `Cache`, and only in record mode | A single predicate covers selection by label, tag, or hash. Once per cache means repeated calls in one run hit the new entry |
| 2026-11-21 | The spending limit is checked before each backend call. A `SpendLimit` object can be shared by several caches. A reply with no cost logs a warning once | Calls already running can overshoot it slightly, which is fine for a guard against runaway loops |
| 2026-11-21 | A recorded call returns its reply as a replay would return it (parsed back from the bytes written) | Record and replay runs then see identical values, e.g. `1.0` comes back as `1` in both |
| 2026-11-21 | Within a process, callers waiting on the same entry share a future; across processes they use lock files. Each `FileStore` has one daemon thread that refreshes its locks. Nothing scans the cache at startup, so cleaning up old temp files is a separate `FileStore.cleanup()` | S6 without polling inside one process, and S9 |
| 2026-11-21 | `meta.recordedBy` defaults to `LLMEMO_RECORDED_BY`, else `ci` when `CI` is set, `claude` when `CLAUDECODE=1`, else `developer`. `codeVersion` is set only when the caller passes it (`git_code_version()` helps) | Follows Threshold. Running git on every cache open would be slow in big repos |
| 2026-11-21 | Added a spending ledger (M7), modeled on Threshold's `llm-spend/`, before the backends | Spending should be tracked over time, including while the backends are developed. This is new, not the withdrawn run manifest (T2), which listed the entries a run used |
| 2026-11-21 | Ledger rows are canonical JSON lines with their own `ledgerFormat`, in `<root>/<branch>/<developer>.jsonl`, with names made safe by replacing other characters with `-` | Identical bytes from Python and TypeScript, and paths that work on every file system. Follows Threshold |
| 2026-11-21 | A `call` row is written for every backend call that reported a cost, including a reply that couldn't be recorded and the loser of a recording race (`duplicate: true`). Hits and calls with no reported cost write nothing | The ledger records money spent, and those calls were paid for |
| 2026-11-21 | `meta.billing` (`api` or `subscription`) is an optional metadata member, also copied into ledger rows | Reports can total real money separately from a subscription's API-equivalent cost (M6). An optional member needs no format change |
| 2026-11-21 | `key-total` rows are part of the format now, but only the OpenRouter backend will write them | Only a provider with a spending API can report a key's total |
| 2026-11-21 | The built-in backends are `ClaudeCli` and `OpenRouter`, exported from `llmemo`. Each instance is a backend callable with an `acall` method for `Cache.acall`, and static methods build requests (`ClaudeCli.request`, `OpenRouter.chat_request`, `OpenRouter.embeddings_request`). Their request shapes are specified in [spec/backends.md](spec/backends.md) | Same shape as any caller-written backend (A1). A written request shape lets a TypeScript package share their entries |
| 2026-11-21 | A built-in backend rejects request members it doesn't define. The Claude CLI request requires `system` and a full model ID (aliases are rejected). `prompt` and `system` may be lists of strings, which are concatenated | An ignored member would split the cache without changing the call. Without `system`, Claude Code's own prompt would apply and change with CLI versions. Lists let shared parts be stored once (S4) |
| 2026-11-21 | The Claude CLI backend stores a fixed list of members of the CLI's JSON output (result, structured output, stop reason, usage, and so on), not the whole object | The rest is session IDs, dozens of timings, and the login's credential expiry. A fixed list keeps whatever future CLI versions add out of committed files (E4). This is a narrow reading of E1 / CE 7 |
| 2026-11-21 | Each `claude -p` call runs in a new empty temp folder, with the system prompt in a file, the prompt on stdin, and `CLAUDECODE` removed from its environment. `billing` is `subscription` unless `ANTHROPIC_API_KEY` is set | No project files or `CLAUDE.md` leak into the call, long prompts aren't limited by the command line, and it runs inside Claude Code too |
| 2026-11-21 | The OpenRouter backend reads its key when a call is made. A failure's message keeps only the error body's `error.message`, with the key replaced by `[key]` | Replay needs no key. Error bodies also contain the account's user ID |
| 2026-11-21 | Version 0.1.0, released as the git tag `v0.1.0`. Users install from the tag | Gives ConceptExpansion a readable pin and a fixed point for bug reports. Still no PyPI |
| 2026-11-22 | The ledger's developer name is `LLMEMO_DEVELOPER`, else git's `user.name`, else `GITHUB_USER`, else `unknown`. Never an email address | `GITHUB_USER` came first before, so one person got `ForrestTrepte.jsonl` in a codespace and `Forrest-Trepte.jsonl` elsewhere (ConceptExpansion's feedback). git's name is set wherever the person commits. Rows don't hold the developer, so old files can be renamed or concatenated |
| 2026-11-22 | In replay mode, a cache folder that doesn't exist is an empty cache: lookups miss, and `CacheMiss` says the folder doesn't exist. A folder that exists without `llmemo.json` is still `not-a-cache` | Replaying before the first recording raised `FormatError`, which a harness can't tell from damage (ConceptExpansion's feedback). An existing folder with no marker is the real wrong-folder case |
| 2026-11-22 | A usage limit is failure kind `usage-limit`, raised as `UsageLimitReached` with `resets_at` and `limit_type`. It's never stored, whatever `failures` is. `ClaudeCli` detects it from the CLI's `api_error: "usage_limit_reached"` and reads the reset time from `api_error_params.rate_limit_info`, with no guessing from message text | A harness can stop and resume from the cache (ConceptExpansion's feedback). A stored one would replay after the limit resets. The CLI marks those members internal, so if they change, the call falls back to `http`/`process` |
| 2026-11-22 | The devcontainer doesn't keep `~/.claude` on a volume. A rebuild starts Claude Code fresh, so log in again | The volume only helped across rebuilds of one codespace, missed `~/.claude.json`, and needed a root `chown`. Anything worth keeping goes in checked-in files (CLAUDE.md) |
| 2026-11-22 | Version 0.2.0, tagged `v0.2.0`. It's a minor version, not 0.1.1 | It adds `UsageLimitReached` and `LLMEMO_DEVELOPER`, and changes ledger file names and the missing-folder error. A 0.x package bumps its minor version for new or changed behaviour |
| 2026-11-29 | Issues #5–#8 all go into 0.3.0, one commit each | ConceptExpansion, the only user, asked for them and upgrades at once |
| 2026-11-29 | `log_calls="misses"` prints only calls that reached the backend (#6). `True` means `"all"` | A replayed run prints hundreds of hit lines that bury the few that cost money or failed |
| 2026-11-29 | `Cache.entries()` yields every entry as an `Entry`, checked as a lookup checks it, with no filters (#5). Key, reply, and error load their text files when first used. Each `Store` has `names()` | With no index, filters in llmemo would be the same checks callers write. Lazy loading keeps listing by metadata cheap |
| 2026-11-29 | Entry IDs become random 64-hex IDs stored in the entry (`entryFormat` 2, #7). The SHA-256 of the key is the **key hash**, used only for file names and lookups | A key hash is a fingerprint of its request, so a published one (e.g. in the committed ledger) lets anyone confirm a guess about a private request. 64 hex keeps the ledger format unchanged |
| 2026-11-29 | No key hash or text-file hash appears in results, hooks, ledgers, logs, or error messages. `CacheMiss` names label, variant, and attempt only, a failure with no entry is logged without an ID, and a damaged file is named only in `FormatError.file` | Logs and CI output are often public. If misses become hard to identify, find another way then |
| 2026-11-29 | Readers accept only `entryFormat` 2. `assign_ids()` converts a format 1 cache, keeping each old ID in `previousEntryIds`, and is deprecated from the start (removed in 0.4.0). `Cache.entry_id()` is renamed `key_hash()` with no alias, and `CallInfo.entry_id` is `CallInfo.key_hash` | Only ConceptExpansion has format 1 caches, and it converts once. One entry schema keeps readers and `find()` simple, and old ledger rows still resolve |
| 2026-11-30 | `Cache.verify()` (T5) returns a list of `Problem`s (path, code, message): the §8 checks on every entry and failure record, each stored key against its file name, every text and vector file, and locks, temporary files, and unexpected files. No secret scan yet. It never creates a cache | Bad-file errors will stop naming files (K11) and point here instead, so it has to exist first. A method, not a command-line tool, while T7 waits |
| 2026-11-30 | Key hashes stay inside the store. `KeyHash` is a private opaque type whose `str`, `repr`, and formatting show `KeyHash(<hidden>)`. Only `reveal_key_hash()` gives the hex, and a test requires a `# key-hash-ok: <reason>` comment on every call. `Store` methods take an `EntryRef` or `KeyHash`, `Store.names()` is replaced by `entry_refs()` and `blob_names()`, and `FileStore` re-raises its `OSError`s without paths. `Cache.key_hash()`, `Entry.key_hash`, `CallInfo.key_hash`, `FormatError.file`, and `MemoryStore.files()` are gone | Makes K11 checkable: every place a key hash leaves its type is a marked line, and strict typing rejects a `KeyHash` where a string is expected. Nobody had a use for the hash itself |
| 2026-11-30 | No message, warning, or exception names a cache file or prefix folder (3 hex digits of a hash are enough to rule out most wrong guesses). Bad-file errors say to run `Cache.verify()`, the one place that shows paths | Logs and CI output are often public |
| 2026-11-30 | Refresh is a per-call `refresh=True`, replacing the `Cache(refresh=predicate)` option. Still once per key per `Cache`, and ignored in replay mode (with one warning) | The caller already knows which calls to refresh. No project used the predicate, and selecting by hash needed the key hash in `CallInfo` |
| 2026-11-30 | No `previousEntryIds`. Refresh gives a new ID, and the old one finds nothing. The converter, renamed `convert_format_1()`, keeps each entry's key hash as its `entryId` (failure records get random IDs) and returns how many files it converted. It's marked with PEP 702's `@deprecated`, from `warnings` on Python 3.13 and a small shim on 3.12, so type checkers flag calls without a runtime dependency on `typing_extensions`. Replaces the 2026-11-29 decision about `assign_ids()` and `previousEntryIds` | An old ID would find the refreshed reply, which isn't the one it recorded, so not finding anything is more honest. Converted IDs were already public in ledgers, and keeping them means old ledger rows and run files match directly |
| 2026-11-30 | `ClaudeCli.usage()` reads the subscription's limits from a probe call's `rate_limit_event` (`stream-json`), and `record_usage()` writes it as a `subscription-usage` ledger row (#8, M8). Every window is kept by name; the other members come from a fixed list. Normal calls stay on `--output-format json`. A probe that gets no reading warns and returns `None` | Same pattern as `record_key_total`. The event is undocumented, so a fixed list keeps whatever a future CLI adds out of committed files (E4), and a missing reading never stops a run |
| 2026-11-30 | The live probe test runs only with `LLMEMO_LIVE_PROBE=1` | A probe can't be recorded and replayed, so it would spend and add a ledger row on every local test run |
| 2026-11-30 | The public API is listed in a generated, committed `python/llmemo-api.pyi`, and a test fails when it's out of date. It's in stub syntax for highlighting, outside mypy's files and excluded from ruff | API changes show in review diffs. A `.txt` would need editor settings to highlight, and a real stub next to the package would be read by type checkers |
| 2026-11-30 | Every `Store` is implemented in llmemo (`FileStore`, `MemoryStore`). `Store` is exported only to type the `Cache` argument, and its methods take private types (`EntryRef`, `KeyHash`) that may change in any release. Revisit this if a user needs a custom store that doesn't belong in llmemo | Keeping key hashes inside the store (K11) is easier to check when every store is llmemo's own code, and no user has needed another store |
| 2026-11-30 | `Mode`, `Failures`, and `LogCalls` (the `Literal` aliases for `Cache`'s options) are exported | Strict callers can annotate a variable they pass to `Cache(...)` |
| 2026-11-30 | Constructor options that llmemo only reads internally are private: `Cache`'s store, failures, tags, `recorded_by`, `code_version`, hooks, ledger, and size limits, `FileStore`'s lock and poll timings, and `SpendLimit`'s warned flag. `Cache.mode` is a read-only property | Changing them after construction isn't supported. `mode` stays readable because `LLMEMO_MODE` can override the code, so it's the only way to learn the actual mode |
| 2026-11-30 | Attributes callers have a reason to read are read-only properties: `Cache.spend_limit`, `FileStore.root`, `SpendLimit.usd` and `spent_usd`, and `Ledger`'s `root`, `branch`, `developer`, `session`, `run`, and `path`. The rest are private, including `ClaudeCli`'s executable, timeout, and billing and `OpenRouter`'s key variable, URL, and timeout. `Cache.stats` returns a snapshot, and `Cache.reset_stats()` resets the totals. Exceptions keep plain attributes | A property can be added later without breaking anyone, but not removed. A snapshot can't be changed by accident, and reading it twice gives the same numbers |
| 2026-11-30 | `OpenRouter(float32=True)` is replaced by `embeddings_dtype="f32"` (default `"f64"`), also a read-only property | Uses the same values as `Vector(dtype=...)`, and names what it applies to. Nobody uses OpenRouter embeddings yet |
| 2026-11-30 | `SpendLimit.check()` and `charge()`, `Stats.add()`, `Totals.add()`, and `Ledger.record_call()` are private. `ClaudeCli.usage()` and `record_usage()` take `spend_limit=` (a `SpendLimit`, such as a cache's `spend_limit`), which they check before probing and charge with the probe's cost | Only llmemo calls them, and a caller who charged a cached call would count it twice. The probe was the one paid call outside a `Cache` that needed the limit. If callers need to charge their own uncached calls, `check()`/`charge()` can be made public again without breaking anyone |
| 2026-11-30 | Version 0.3.0, tagged `v0.3.0` | It changes the entry format (`entryFormat` 2), removes `Cache.entry_id()` and the `refresh` predicate, and adds entry listing, `verify()`, usage readings, and a reviewed public API |
| 2026-11-30 | `convert_format_1()` is removed, ahead of 0.4.0 as planned. A format 1 entry is still refused (`unsupported-format`), and the error says to convert it with llmemo 0.3 | ConceptExpansion, the only cache in format 1, has converted. The spec still describes converted entries (§5.5), since they stay in caches |
| 2026-12-02 | `subscription_rates()` (#11) pairs readings within a run by default, counts every `billing: subscription` call row between them (whichever run wrote it, not the probe's cost), and skips a window that reset (its `resetsAt` changed or its utilization fell) or was full. `percent_per_usd` is a ratio of sums (the spans' rates averaged by cost), kept within `percent_per_usd_min`..`_max`, the overlap of each span's ±1-point interval; no overlap is `consistent=False`. Pairs with no calls whose window rose by more than a point are counted as `unexplained` | Between runs, interactive use moves the windows too (4 points in 19 minutes in ConceptExpansion's ledger). The issue's ±1 point per span widened with every small run and went negative for the weekly window, while the overlap is a strict bound that narrows with data, and an empty one flags a limit change or unrecorded use |
| 2026-12-02 | The package installs an `llmemo` command (also `python -m llmemo`), and its first subcommand is `llmemo limits` (#11), not `usage`. It takes several ledger folders, and prints a table or `--json` | ConceptExpansion wants the rate and what's left at a glance. "Usage" already means token counts and the probe, and a later `llmemo spending` can report API and subscription spending without overlapping. Several folders, since one account's calls can be recorded in several repos. This starts T7 |
| 2026-12-02 | Version 0.4.0, tagged `v0.4.0` | It adds `subscription_rates()` and the `llmemo` command, and removes `convert_format_1()` |
| 2026-12-16 | Issues #13 and #14, and a way to remove entries, go into 0.5.0 on one branch, one commit each | The owner asked for them in the next release |
| 2026-12-16 | An account that can't pay is failure kind `insufficient-credit`, raised as `InsufficientCredit` and never stored, like `usage-limit` (#13). OpenRouter's HTTP 402 is one. `ClaudeCli` detects the CLI's `api_error: "model_requires_usage_credits"` or `api_error_code: "credits_required"` (seen from CLI 2.1.332 for Fable on a Pro plan), not the message text. Its `str()` says to add credits or switch models. The balance isn't fetched on a 402 | Saved, they made a run use up its retries on the account's error and replay it after the account was fixed. Fetching the balance would add an HTTP call inside error handling, for a number the message usually implies |
| 2026-12-16 | `Cache.remove(entries)` (T10) deletes entries, error entries, and failure records that the caller chose from `entries()` or `find()`, and returns how many it deleted. An entry is removed under its lock, and only if its entry ID still matches, and a locked entry is skipped with a warning. Text and vector files stay | One general method, with selection left to the caller, since `entries()` already lists everything with no index. Deleting text files would need every other entry read (that's pruning, T3), and refreshed entries must survive a stale list |
| 2026-12-16 | `HashOnly(value)` marks a request value to be kept by hash only (K12, #14). The key hash and K10 compare treat it as `{"$llmemo.sha256": <SHA-256 of its canonical JSON>}`, unsalted, with no file. A key read back holds a `HashOnly` with `sha256` and no value (`value` raises), whose `repr` hides the hash. Backends get the value | A new reference kind alongside text and vectors. Hashing the canonical JSON covers any JSON value. A salt would stop clones from matching unless it were committed, and then it wouldn't hide anything. A read-back key still looks up its entry |
| 2026-12-16 | An entry whose key holds a hash-only value is `entryFormat` 3, and every other entry stays 2. Readers accept both, and a hash-only reference in a format 2 entry is `schema`. `keyFormat` stays 1 | Older readers refuse only the entries they can't read, with `unsupported-format` rather than reporting damage, and caches without hash-only values don't change by a byte. Old keys never hold the reference, so no key changes meaning |
| 2026-12-16 | A request holding the reference object `{"$llmemo.sha256": h}` as plain data makes the same key as the hash-only value it names | The alternative, escaping caller names in the hashed form, would change the hash of existing keys with `$llmemo` names. The stored forms still differ, and a reader that only has the hash can build the key |
| 2026-12-16 | `ClaudeCli.request` accepts a `HashOnly` string as `prompt`, `system`, or any part of either, but not a `HashOnly` of another type. Both built-in backends replace markers with their values when called directly, not only through a `Cache` | The CLI needs text, so another type would only fail at call time. A direct call is how a caller tests a request before caching it |
| 2026-12-16 | Version 0.5.0, tagged `v0.5.0` | It adds `InsufficientCredit`, `Cache.remove()`, and `HashOnly`, whose entries are `entryFormat` 3 |
| 2026-12-18 | `OpenRouterBatch` (#16, A11) is a subclass of `OpenRouter` that takes its requests unchanged, so a batched call and a normal call share a key and an entry. Being batched shows only as `meta.batchId` (also in ledger `call` rows, and `Reply.batch_id`), optional members that need no format version | The question asked is the same, so it's how the call was served, like `servedBy`. A `"mode": "batch"` request member would split the cache for no change in the reply |
| 2026-12-18 | Each batched call is a batch of one request. No bundling for now | The Batch API's price is per token whatever the batch size. A batch of one keeps the cost exact (the batch's `usage.cost`) and the spending limit unchanged. Add bundling if OpenRouter's unpublished rate limits prove too low |
| 2026-12-18 | Requests the Batch API refuses (`stream`, `data:` URLs, `input_audio`, web search, `provider` beyond `only`/`allow_fallbacks`, any `provider` for embeddings) raise `ValueError` before submitting. A body's `provider` moves to the batch's top level. `429` at submit waits `retry_s` and submits again; network errors, timeouts, `429`, and `5xx` while polling count as still running | Fail at once, not after a paid batch fails. A `provider` in a batch request's body doesn't route it. Once submitted, giving up would mean paying again on the rerun |
| 2026-12-18 | A batched call that outlives its process resumes from a **pending record**, `<prefix>/<key hash>.pending.lock` (spec §7.4, backends.md §3.5), written by the holder of the entry's lock after submitting and removed when the call ends with a reply or a `BackendError`. Records older than 30 days, unreadable ones, and batches that answer 404/410 are submitted again. No `layoutFormat` change | A rerun would otherwise pay twice. The `.lock` suffix means every existing cache's `.gitignore` already ignores it, without rewriting `.gitignore` or the write vectors. Readers that don't know it never look at it |
| 2026-12-18 | The Cache hands the backend its pending record through a private context variable (`current_pending()`), set while the backend runs. `call`, `acall`, and the backend signature don't change. `Store` gains `read_pending`, `write_pending`, and `remove_pending` | The issue expected the interface might have to grow; a context variable follows `asyncio` tasks and `asyncio.to_thread`, and every `Store` is llmemo's own (2026-11-30). A caller-written backend can't use it yet; make it public if one needs to |
| 2026-12-18 | Version 0.6.0, tagged `v0.6.0` | It adds `OpenRouterBatch` with resuming, `meta.batchId`, and pending records in the cache folder |

## Open questions

None right now.

## Next steps

0.6.0 adds `OpenRouterBatch` (#16, A11), which resumes after a stop. 0.5.0 added
`InsufficientCredit` (#13), `Cache.remove()` (T10), and `HashOnly` (#14, K12, `entryFormat`
3). ConceptExpansion runs on 0.3.0. When it upgrades: its docs' mention of a future `llmemo
usage` command becomes `llmemo limits`, and it can delete the account errors it saved
before #13 with `Cache.remove()`. Entries it records with `HashOnly` can't be read by
llmemo 0.4 or earlier.

In `OpenRouterBatch`'s first real runs, watch for 429s at submit (logged as warnings), since
OpenRouter doesn't publish its batch rate limits. If they're low, bundle calls into larger
batches (`max_batch`, `linger_s`), which also needs the spending limit to check a batch's
worst-case cost before submitting.

Then the maintenance tools, roughly in this order:

1. **Spending report** from the ledgers, as `llmemo spending`. `summarize_spending`
   exists. Compare it with the latest `key-total` row, which `OpenRouter.record_key_total`
   writes, to show spending the call rows don't see.
2. **Prune** (T3): remove entries and stored text that aren't in a set of entry IDs
   collected by `on_entry_used` during a full, passing run. `Cache.remove()` deletes the
   entries; prune adds deleting text and vector files no entry uses (old enough that no
   writer is about to publish an entry that uses them, since text is written first).
   Hash-only references have no file to delete.
3. **Cost and latency report** (T4), from `Stats`.
4. **Secret scan** in `Cache.verify()` (T5): report any known secret value found in the
   cache.

Possible follow-ups to #11, if the rates prove useful:

- Warn when one process writes subscription rows to two different ledger roots, which
  splits a run's readings from its calls.
- Say when the rate changed, from the spans' intervals over time, rather than only that
  they're inconsistent.
- Keep the part of a span after a window reset (from about `resetsAt` minus the window's
  length), instead of skipping the whole span.
