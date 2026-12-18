# llmemo built-in backends

llmemo works with any backend (README A1). It also ships two (A10): the Claude CLI and
OpenRouter, which can also be called through its Batch API (A11). This document defines the **request** each one takes, since the request is
the key's `request` member ([format.md](format.md) §3), and how each fills in the reply
and metadata. A package in another language that follows it makes the same keys, so it
can replay entries that the Python package recorded, and record entries Python can
replay.

Nothing here changes the cache format. The request is an ordinary JSON value, and the
reply and metadata are ordinary entry members (format.md §5).

The words **must**, **must not**, **should**, and **may** are used as in RFC 2119.

Each backend's request is an object with a `backend` member naming the backend. A backend
must reject a request with members it doesn't define, since an ignored member would
still be hashed and would split the cache without changing the call. Absent optional
members are absent, never `null` (format.md §1).

## 1. Claude CLI (`claude-cli`)

The official Claude Code CLI, run headless (`claude -p`) as a subprocess. Calls use the
Claude subscription that the CLI is logged in to.

### 1.1 Request

| Member | Required | Value |
|---|---|---|
| `backend` | yes | `"claude-cli"` |
| `model` | yes | A full model ID, e.g. `"claude-haiku-5-5"`. The CLI's aliases (`default`, `best`, `haiku`, `sonnet`, `opus`, `opusplan`, with or without a `[…]` suffix) must be rejected, since they move to new models (K2) |
| `system` | yes | The system prompt: a string, or an array of strings that are concatenated with nothing between them. It replaces Claude Code's own system prompt |
| `prompt` | yes | The user prompt: a string, or an array of strings concatenated in the same way |
| `jsonSchema` | no | An object: a JSON Schema for structured output |
| `effort` | no | One of `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"` |

Arrays of strings let long parts that many calls share (e.g. reference documents) be
stored once as text files (format.md §4, README S4). Each part is a separate string, so
each one is stored separately.

`system`, `prompt`, or any part of either may be a hash-only string (format.md §3.2), e.g.
a licensed document. The key then holds only its hash, and the CLI gets the text. A
hash-only value that isn't a string is rejected, since the CLI couldn't use it.

### 1.2 The call

A backend runs the CLI like this, with `<model>` from the request:

```
claude -p --model <model> --tools "" --strict-mcp-config --setting-sources ""
  --disable-slash-commands --no-session-persistence
  --system-prompt-file system.txt --output-format json
  [--json-schema <jsonSchema as JSON>] [--effort <effort>]
```

- The working directory is a new, empty temporary folder, so no project files or
  `CLAUDE.md` are read. `system.txt` in it holds the system prompt, encoded as UTF-8.
- The prompt is written to standard input as UTF-8.
- `CLAUDECODE` is removed from the environment, since the CLI refuses to start inside
  another Claude Code session when it's set.

These flags make the reply depend only on the request: no tools, MCP servers, settings,
skills, or earlier sessions. They aren't part of the key. A change to them that could
change replies needs a new `backend` value.

### 1.3 Reply

The CLI prints one JSON object. If it can't be parsed, or its `type` isn't `"result"`,
nothing arrived: the call fails with kind `process` and the exit code. If `is_error` is
`true`, nothing arrived either (e.g. an unknown model, an API error, a usage limit, or a model
the subscription doesn't cover). The
message is the object's `result`, cut to 500 characters, and the kind is:

- `usage-limit` when `api_error` is `"usage_limit_reached"` (the subscription's limit).
  `details.resetsAt` comes from `api_error_params.rate_limit_info.resetsAt` (Unix
  seconds), and `details.limitType` from its `rateLimitType` (e.g. `five_hour`), each when
  present. `httpStatus` is `api_error_status` when that is an integer. As of CLI 2.1.329
  these members are marked internal, so if the CLI stops sending `api_error`, the call
  falls back to the rules below rather than guessing from the message text.
- `insufficient-credit` when `api_error` is `"model_requires_usage_credits"` or
  `api_error_code` is `"credits_required"`. CLI 2.1.332 reports these, with
  `api_error_status` 429 and the message "You're out of usage credits…", when the
  subscription doesn't cover the model (e.g. Fable on a Pro plan), however little of its
  limits is used. `httpStatus` is `api_error_status` when that is an integer.
- else `http`, with `httpStatus` set to `api_error_status` when that is an integer,
- else `process`.

These failures are handled as format.md §5.3 and README E5 say: not stored by default, and
a `usage-limit` or `insufficient-credit` failure is never stored.

Otherwise the stored reply is the object with only these members, when present, unchanged:
`type`, `subtype`, `is_error`, `result`, `structured_output`, `stop_reason`,
`terminal_reason`, `num_turns`, `usage`, `modelUsage`, `permission_denials`,
`api_error_status`, `errors`.

The others describe the session, not the reply: its ID, timings, and when the login's
credential expires. Keeping a fixed list also keeps whatever a future CLI version adds
out of committed files (E4). The reply text is `result`. With `jsonSchema`, the parsed
object is `structured_output`.

### 1.4 Metadata

| Member (format.md §5.4) | From |
|---|---|
| `costUsd` | `total_cost_usd`. On a subscription this is what the call would have cost through the API (M6) |
| `usage.inputTokens` | `usage.input_tokens` |
| `usage.outputTokens` | `usage.output_tokens` |
| `usage.reasoningTokens` | `usage.output_tokens_details.thinking_tokens` |
| `usage.cacheReadTokens` | `usage.cache_read_input_tokens` |
| `usage.cacheWriteTokens` | `usage.cache_creation_input_tokens` |
| `servedModel` | The member of `modelUsage` named like the request's `model`, or its only member. Absent otherwise |
| `servedBy` | That member's `provider` (e.g. `firstParty`) |
| `toolVersion` | The output of `claude --version`, trimmed (e.g. `2.1.329 (Claude Code)`) |
| `billing` | `subscription`, or `api` when `ANTHROPIC_API_KEY` is set, since the CLI then bills that key |

A member is absent when its source is missing or isn't of the right type (an integer for
token counts, a number for cost).

### 1.5 Usage readings

A usage reading ([format.md](format.md) §10.2, `subscription-usage`) comes from a probe:
one call made on purpose, outside any cache, with the isolation of §1.2 and
`--output-format stream-json --verbose` in place of `--output-format json`. The default
model is `claude-haiku-5-5`, the prompt is short, and the system prompt asks for a
one-word reply.

With `stream-json`, the CLI writes one JSON object per line. A successful call includes
one of type `rate_limit_event`, whose `rate_limit_info` member gives the reading. The
event is undocumented, so a reader takes only these members, and only when they have the
right type:

| Row member | From `rate_limit_info` |
|---|---|
| `windows` | `unifiedWindows`: each member, with its `utilization` (a finite non-negative number), `resetsAt` (Unix seconds, converted to a timestamp), and `status` (a string). `{}` if absent |
| `status` | `status` |
| `limitType` | `rateLimitType` |
| `resetsAt` | `resetsAt`, converted |
| `isUsingOverage` | `isUsingOverage` |
| `overageStatus` | `overageStatus` |
| `overageDisabledReason` | `overageDisabledReason` |

The overage members aren't documented, so they're stored as reported, without
interpretation. The likely reading: overage is usage beyond the plan's limits, billed
separately from prepaid credits. `isUsingOverage` says whether calls are being billed
that way now; `overageStatus` says whether it's available (`rejected` when it isn't);
and `overageDisabledReason` says why not, e.g. `out_of_credits` when there's no credit
balance. They're reported whatever the windows' utilization, so `rejected` with
`out_of_credits` doesn't mean anything has run out yet. It means a call that would go
past a window's limit is refused (`UsageLimitReached`) instead of being billed. A
probe with an unknown model doesn't give a reading: it costs nothing, but the CLI sends
no `rate_limit_event` for a request the API refused (seen with Claude Code 2.1.332).

`probeCostUsd` is the `total_cost_usd` of the line of type `result`. If the probe is
refused at a usage limit (§1.3), there's no event, and the reading comes from the result
line's `api_error_params.rate_limit_info` instead, usually with no windows. Anything else
(the CLI fails, no event arrives, or `rate_limit_info` or `unifiedWindows` isn't an
object) gives no reading, and nothing is written.

## 2. OpenRouter (`openrouter`)

OpenRouter's HTTP API at `https://openrouter.ai/api/v1`, with the key sent only in the
`Authorization: Bearer` header.

### 2.1 Request

| Member | Required | Value |
|---|---|---|
| `backend` | yes | `"openrouter"` |
| `endpoint` | yes | `"chat/completions"` or `"embeddings"` |
| `body` | yes | The JSON body to `POST`, sent as given. It must have a string `model` |

The body holds every setting that affects the reply (K2), such as `messages`,
`temperature`, `max_tokens`, `provider` routing, and `dimensions`, under OpenRouter's own
names. Long strings in it (e.g. messages) are stored once as text files (format.md §4).
Any value in it may be hash-only (format.md §3.2), e.g. a picture's data URL, and is sent
as the value itself.

### 2.2 Reply

An HTTP error status, a network error, or a timeout means nothing arrived, and the call
fails with kind `http` (with `httpStatus`), `network`, or `timeout`. A status 200 body
with an `error` member and no `choices` or `data` is also a failure of kind `http`, with
`httpStatus` set to `error.code` when that's an integer. Either way, an `httpStatus` of
402 means the account's credit doesn't cover the call, and the kind is
`insufficient-credit` instead of `http`, so it's never stored (format.md §5.3). OpenRouter
reserves credit for each request in flight, at the output price times `max_tokens` (or the
model's longest reply when that isn't set), so a 402 can come while the balance covers each
request on its own. A failure's message includes only
the body's `error.message`, cut to 300 characters, with the API key replaced by `[key]`.
Nothing else from an error body is kept: it can include the account's user ID.

Otherwise the stored reply is the body unchanged. For `embeddings`, each `data[i].embedding`
that is an array is stored as a vector file (format.md §4.5): `f64` by default, or `f32`
if the caller asked for it. A base64 `embedding` is a string and is stored as one.

### 2.3 Metadata

| Member (format.md §5.4) | From |
|---|---|
| `costUsd` | `usage.cost` |
| `usage.inputTokens` | `usage.prompt_tokens` |
| `usage.outputTokens` | `usage.completion_tokens` |
| `usage.reasoningTokens` | `usage.completion_tokens_details.reasoning_tokens` |
| `usage.cacheReadTokens` | `usage.prompt_tokens_details.cached_tokens` |
| `usage.cacheWriteTokens` | `usage.prompt_tokens_details.cache_write_tokens` |
| `servedModel` | `model` |
| `servedBy` | `provider` (e.g. `Groq`) |
| `billing` | `api` |

### 2.4 Key totals

A `key-total` ledger row (format.md §10.2) comes from `GET /key`: `usageUsd` is
`data.usage`, `limitUsd` is `data.limit` when that is a number, and `provider` is
`openrouter`.

## 3. OpenRouter Batch API

OpenRouter's [Batch API](https://openrouter.ai/docs/guides/features/batch-api) answers the
same requests as §2 at about half the price per token, with replies that arrive within
hours instead of seconds. It isn't a separate backend in the key: it takes §2's requests
unchanged, and a reply from it is stored exactly as §2.2 stores a normal reply. So a
batched call and a normal call for the same request share one entry, and either replays
the other. Being batched is recorded only in the metadata (§3.4), as how the call was
served.

### 3.1 Requests it refuses

The Batch API refuses some bodies that the normal endpoints take, and it would refuse them
only after the batch was accepted. A backend must refuse these before sending anything,
with an error that is not a failure of the call (nothing is stored):

- `stream` that is truthy,
- a `model` ending in `:online`, or a `plugins` member with `id` `"web"` (web search),
- a `provider` other than an object whose only members are `only` and
  `allow_fallbacks`, and any `provider` for `embeddings`,
- any string anywhere in the body that starts with `data:` (base64 images and files, which
  most batch providers refuse), and any object whose `type` is `input_audio`.

A hash-only value (format.md §3.2) is checked as the value it stands for, so a hash-only
picture's data URL is refused too.

### 3.2 The call

Each call is a batch of one request:

1. `POST /batches` with an object whose members are, in this order (OpenRouter reads it as
   a stream and wants `requests` last): `endpoint` (`/v1/chat/completions` for
   `chat/completions`, `/v1/embeddings` for `embeddings`), `model` (the body's `model`),
   `provider` (the body's `provider`, when it has one), and `requests`, a list of one
   object `{custom_id, body}`. `body` is the request's body without `provider`, since a
   `provider` inside a batch request's body doesn't route it. `custom_id` must be random,
   never the key hash (README K11), since it's sent to OpenRouter.
   - `202`: the reply's `id` is the batch ID.
   - `429` (rate limits on batches): wait and submit again. It's never a failure.
   - Before submitting, a resumable pending record replaces this step (§3.5).
   - `402`: `insufficient-credit`, as in §2.2.
   - Any other error: as §2.2 says.
2. `GET /batches/<id>` until `status` is `completed`, `failed`, `expired`, or `cancelled`.
   A network error, a timeout, or HTTP `429` or `5xx` while polling means the batch is
   still running, since submitting again would pay twice.
3. If `results` is not a list, read `GET /batches/<id>/results`, following `next_cursor`
   while `has_more` is true.

Every batch object has an `error` member, usually `null`, so §2.2's rule for a status
200 body with an `error` member doesn't apply to these replies.

### 3.3 Reply

- A batch whose status isn't `completed` is a failure of kind `other`, with the batch's
  `error.message`.
- The result row whose `custom_id` is the call's. None is a failure of kind `other`. A row
  with an `error` and no `response` is kind `http`, with the row's `error.message`.
- A row's `response` whose `status_code` isn't 200, or whose `body` isn't an object, is
  kind `http`, with `httpStatus` set to `status_code` and the body's `error.message`.
- Otherwise `response.body` is the reply, stored and described as §2.2 and §2.3 say.

Every message is shortened and has the key removed as §2.2 says.

### 3.4 Metadata

As §2.3, except:

| Member (format.md §5.4) | From |
|---|---|
| `costUsd` | The batch's `usage.cost`, which is what OpenRouter charged for the batch of one. If it's missing, the body's `usage.cost` |
| `batchId` | The batch ID |

The ledger's `call` row (format.md §10.2) gets the same `batchId`.

### 3.5 Resuming

A batch keeps running, and is paid for, after the process that submitted it stops. So
when a cache records the call, the backend keeps a pending record (format.md §7.4) while
the batch runs. It's an object with these members:

| Member | Value |
|---|---|
| `backend` | `"openrouter-batch"` |
| `batchId` | The batch ID |
| `customId` | The `custom_id` of the call's row |
| `submittedAt` | When the batch was submitted, a timestamp as `meta.recordedAt` |

- After a `202` from `POST /batches` (§3.2), the backend writes the record.
- Before submitting, the backend reads the record. If it has all four members as strings
  and `submittedAt` is less than 30 days ago (OpenRouter keeps results that long), the
  backend polls that batch (step 2), matching its row by `customId`, instead of
  submitting.
- If polling a resumed batch returns `404` or `410`, the batch is gone. The backend
  submits the call again and writes a new record.
- Called directly rather than through a cache, the backend has no record to keep.
