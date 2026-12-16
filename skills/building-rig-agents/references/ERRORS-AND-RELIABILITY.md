# Errors and Reliability

Read this file when a Rig call fails, a build fails, or the user needs retries, rate-limit
handling, or production hardening.

Verified against `rig` 0.47.2.

## Contents

- [Compile Errors First](#compile-errors-first)
- [`PromptError`](#prompterror)
- [`ProviderError`](#providererror)
- [Retries](#retries)
- [Runtime Failures That Compile Fine](#runtime-failures-that-compile-fine)
- [Production Checklist](#production-checklist)

## Compile Errors First

Most compile errors against rig 0.47 come from code written for 0.45 or earlier. Check the
shape before you doubt the imports.

### `cannot find 'Client' in 'openai'`, `no method named 'agent' / 'embedding_model' found`

```text
error[E0433]: cannot find `Client` in `openai`
```

That is 0.42 code. rig 0.47 has no client traits: a provider client is a concrete type
(`OpenAI`, `Anthropic`, `Gemini`) whose methods are inherent, and an agent wraps one of its
models — `AgentBuilder::new(OpenAI::from_env()?.completion(MODEL))`. `prompt`, `chat` and
`prompt_typed` are inherent on `Agent`, so no trait import is missing either;
`use rig::prelude::*;` re-exports types such as `AgentBuilder` and `Agent`, plus the `Tool`
and `VectorStoreIndex` traits (`top_n` needs the last in scope). The 0.45 → 0.47,
0.44 → 0.45, 0.43 → 0.44 and 0.42 → 0.43 tables in Version Drift pair old calls with their replacements.

### `the async keyword is missing from the function declaration`

`#[tokio::main]` needs Tokio's macro and runtime features:

```bash
cargo add tokio --features macros,rt-multi-thread
```

### `unresolved import rig::...`

Capabilities are feature-gated. The `agent` feature (on by default) carries `Agent`,
hooks, extractors and the tool registry; the `Tool` trait itself needs no feature. The rest are opt-in: `test-utils` (mocks, dev-dependencies
only), `rmcp` (MCP tools), `memory` (`rig::memory`: stores, windows, compaction), `pdf` and
`epub` (file loaders), and one per vector store (`lancedb`, `qdrant`,
`postgres`, …).

### `Agent<M>` does not compile

`Agent` has no type parameter since 0.42 — `AgentBuilder::new` erases the model, into a
`DynModel` since 0.43. Write `Agent`. Same for hooks, since 0.41: `impl AgentHook for MyHook`,
not `impl<M: CompletionModel> AgentHook<M> for MyHook`. See
Version Drift.

## `PromptError`

`agent.prompt(..)` returns `Result<PromptResponse, PromptError>`:

```rust
#[non_exhaustive]
pub enum PromptError {
    Provider(ProviderError),
    Report(ErrorReport),           // a handler's, hook's or stream item's failure
    Memory {
        error: SessionError,       // rig::memory::SessionError
        response: Option<Box<PromptResponse>>, // the finished run whose save failed
    },
    MaxTurns {
        max_turns: usize,
        chat_history: Vec<Message>,
        prompt: Message,
    },
    Cancelled {
        chat_history: Vec<Message>,
        reason: String,
    },
    OutputSchemaMismatch {             // the answer missed the output schema, re-ask included
        output: String,
        output_tool: Option<String>,   // `None` for a text answer
        problems: Vec<Problem>,
        chat_history: Vec<Message>,
    },
    UnknownToolCall {
        tool_name: String,
        available_tools: Vec<String>,
        allowed_tools: Vec<String>,
        chat_history: Vec<Message>,
    },
}
```

A provider failure usually reaches an agent run as `Report`, not `Provider`: the provider's
reply is relayed as an `ErrorReport`, whose `kind` classifies it and whose
`provider_response_status()` still reads the HTTP status.

`Memory` fails the run when its conversation cannot be loaded, before any model call, or
saved; a failed save keeps the finished answer in `response`. Two runs that overlap on one log
end with `SessionError::Changed` on the later save. A store outage and `Changed` can succeed
on a retry; an invalid log name (`Io` of kind `InvalidInput`) or a refused older session
(`Format`, `OldLayout`, `Record`) fails the same way every time, so build valid log names and
start new sessions after an upgrade.

```rust
use rig::completion::PromptError;

match agent.prompt("What is 2 + 2?").max_turns(3).await {
    Ok(reply) => println!("{}", reply.output()),

    Err(PromptError::MaxTurns { max_turns, chat_history, .. }) => {
        // The model kept calling tools past the budget.
        eprintln!("hit the {max_turns}-call budget after {} messages", chat_history.len());
    }

    Err(PromptError::UnknownToolCall { tool_name, available_tools, .. }) => {
        // The model invented a tool. Recoverable with a hook.
        eprintln!("model called {tool_name}; available: {available_tools:?}");
    }

    Err(PromptError::Cancelled { reason, .. }) => {
        // A hook returned a stop action, or rig cancelled the run itself (a lost
        // prompt, a protocol violation): only the reason tells them apart.
        eprintln!("cancelled: {reason}");
    }

    Err(PromptError::Memory { error, .. }) => eprintln!("memory store failed: {error}"),
    Err(PromptError::Report(report)) => eprintln!("{:?} failure: {report}", report.kind),
    Err(PromptError::Provider(e)) => eprintln!("provider call failed: {e}"),
    Err(other) => eprintln!("{other}"), // `#[non_exhaustive]`
}
```

Every variant that can carries `chat_history`, so a failure is diagnosable without extra
instrumentation. Log it (minus content you should not persist) when a run fails in
production.

**`MaxTurns` is usually a design signal, not a transient fault.** Either the budget is
too low for the tool chain (raise `max_turns`), or the model is stuck in a loop because the
tools are too many, too similar, or badly described. Retrying the same prompt with the same
budget will fail the same way.

**`UnknownToolCall`** is fail-fast by default. To recover — retry with corrective feedback,
repair the name, or skip — implement `on_invalid_tool_call`; see
Hooks and Runner.

## `ProviderError`

Raw model calls return `ProviderError`, one type for every operation, which separates
transport failures from provider-reported ones:

```rust
pub enum ProviderError {
    Http(Arc<http_client::Error>),             // no reply: connection, timeout
    Json(Arc<serde_json::Error>),              // (de)serialization
    Url(ParseError),
    Request(SharedError),                      // the request could not be built
    Response(String),                          // the reply decoded but does not answer the request
    Provider(String),
    ProviderResponse(ProviderResponseError),   // the provider's reply, status and body
    InvalidAuthentication(ProviderResponseError), // `verify()` found the key rejected
    Truncated,                                 // the reply stopped before the provider ended it
    Stalled(Duration),                         // a stream sent nothing for five minutes
    // ...and a few narrower variants
}
```

Rough triage:

| Variant | Usually | Action |
|---|---|---|
| `Http`, `Truncated`, `Stalled` | Network or timeout, no usable reply | Retry with backoff |
| `ProviderResponse` | **Every non-2xx reply**, 401 and 429 alike | Check the status before retrying |
| `InvalidAuthentication` | `verify()` found the key rejected | Fix the key; never retry |
| `Provider` | The provider reported a failure without a preserved reply | Surface it; retrying rarely helps |
| `Response` | The reply decoded but does not answer the request | Surface it; retrying rarely helps |
| `Json`, `Url`, `Request` | Your bug, or for `Json` a reply that does not decode | Fix the code |

`ProviderResponse` is not a synonym for "transient". Rig puts every non-2xx reply into it,
so a 401 (bad key), a 403, and a 400 (malformed request) land in the same variant as a 429
or a 503. Ask `is_retryable()` before retrying: it is true for 408, 425, 429 and 5xx and false
for every other status, and false for a 429 whose code names a spent quota or billing limit. A blind retry on `ProviderResponse` turns a wrong API key into
three wrong API keys.

### Inspecting a provider failure

`ProviderError` exposes the provider's raw HTTP status and body so you can branch on a
specific error code rather than string-matching a message:

```rust,verify
use rig::error::ProviderError;
fn report(error: &ProviderError) {
    if let Some(status) = error.provider_response_status() {
        // Can be a 2xx for providers that return an error envelope with a success status.
        eprintln!("provider returned HTTP {status}");
    }
    match error.provider_response_json() {
        Ok(Some(json)) => eprintln!("provider error payload: {json}"),
        Ok(None) => eprintln!("no provider response body (transport error)"),
        Err(_) => eprintln!("body was not JSON: {:?}", error.provider_response_body()),
    }
}
```

Embedding, image, audio, transcription and rerank calls fail with the same `ProviderError`,
and `PromptError` forwards the same accessors, from its `Report` as well.

Do not log the raw body indiscriminately — it can echo your prompt back.

## Retries

rig never retries a provider failure in an agent run: `prompt`, `chat` and a stream fail on the
first one. Its one built-in retry is `.retries(n)` on `extract` and `prompt_typed`, and it is not
a policy for provider failures: it runs the whole attempt again, at once, after any failure.
That suits a reply that did not parse or an extraction with no submit call, and an extractor
from `ExtractorBuilder::new` has no tools of its own to repeat. It is wrong for everything else:
a 401 or a request rig refused is sent `n` more times, a 429 is answered with an immediate
second request, a spent turn budget is spent again, and a `prompt_typed` run on a tool-using
agent executes its tools again on every attempt. Give `.retries(n)` to an extractor, with `n`
of 1 or 2, and leave it off a typed run whose agent has tools.

For provider failures wrap the run yourself. The wrapper needs `rand` as a dependency, which the
scaffold has only as a dev-dependency:

```rust,verify,test
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, SystemTime};

use rig::agent::{Agent, AgentHook, DispatchAction, DispatchEvent, HookContext, PromptResponse};
use rig::completion::PromptError;
use rig::error::ErrorReport;

const MAX_ATTEMPTS: u32 = 3;
const BASE_BACKOFF: Duration = Duration::from_millis(250);
/// The longest single wait, the provider's `Retry-After` included. A caller asked
/// to wait longer gets the error instead of a held connection.
const MAX_WAIT: Duration = Duration::from_secs(10);

/// Set once the run dispatches a tool call. A second run starts from the prompt,
/// so it would execute that tool again.
#[derive(Clone, Default)]
struct ToolDispatched(Arc<AtomicBool>);

impl AgentHook for ToolDispatched {
    async fn on_dispatch(&self, _ctx: &HookContext, event: DispatchEvent<'_>) -> DispatchAction {
        if event.tool_name().is_some() {
            self.0.store(true, Ordering::Relaxed);
        }
        DispatchAction::proceed()
    }
}

/// Boxed: `PromptError` carries the run's history unboxed, which clippy's
/// `result_large_err` rejects in a return type.
async fn prompt_with_retry(agent: &Agent, input: &str) -> Result<PromptResponse, Box<PromptError>> {
    let mut attempt = 1;
    loop {
        let tools = ToolDispatched::default();
        let run = agent.prompt(input).max_turns(5).add_hook(tools.clone());
        let error = match run.await {
            Ok(response) => return Ok(response),
            Err(error) => error,
        };
        let wait = match retryable(&error) {
            Some(report) if attempt < MAX_ATTEMPTS && !tools.0.load(Ordering::Relaxed) => report
                .retry_after(SystemTime::now())
                .unwrap_or_else(|| backoff(attempt)),
            _ => return Err(error.into()),
        };
        if wait > MAX_WAIT {
            return Err(error.into());
        }
        tracing::warn!(attempt, ?wait, %error, "retrying the run");
        tokio::time::sleep(wait).await;
        attempt += 1;
    }
}

/// The failure's report when rig marks it retryable: a transport failure, a
/// truncated reply, a provider 408, 425, 429 or 5xx, or an in-band error envelope
/// with a transient code. Anything else, a 401, a spent quota or `MaxTurns`
/// included, fails the same way again.
fn retryable(error: &PromptError) -> Option<ErrorReport> {
    let report = match error {
        PromptError::Report(report) => report.clone(),
        PromptError::Provider(provider) => provider.report(),
        _ => return None,
    };
    report.is_retryable().then_some(report)
}

/// Full jitter: anywhere up to a ceiling that doubles with each attempt, so
/// callers that failed together do not retry together.
fn backoff(attempt: u32) -> Duration {
    let ceiling = BASE_BACKOFF.saturating_mul(2u32.saturating_pow(attempt - 1));
    rand::random_range(Duration::ZERO..=ceiling.min(MAX_WAIT))
}

#[cfg(test)]
mod tests {
    use axum::http::StatusCode;
    use rig::agent::AgentBuilder;
    use rig::test_utils::{MockCompletionModel, MockTurn};
    use rig::tool::ToolExecutionError;
    use serde_json::json;

    use super::*;

    #[rig::rig_tool(description = "Refund an order")]
    async fn refund(id: String) -> Result<String, ToolExecutionError> {
        Ok(format!("refunded {id}"))
    }

    fn failure(status: StatusCode, body: &str) -> MockTurn {
        MockTurn::provider_response_error(status, body, "req-1")
    }

    #[tokio::test(start_paused = true)]
    async fn an_outage_before_any_tool_is_retried() {
        let model = MockCompletionModel::from_turns([
            failure(StatusCode::SERVICE_UNAVAILABLE, "overloaded"),
            MockTurn::text("done"),
        ]);
        let agent = AgentBuilder::new(model.clone()).build();

        let response = prompt_with_retry(&agent, "hi").await.unwrap();

        assert_eq!(response.output(), "done");
        assert_eq!(model.request_count(), 2);
    }

    #[tokio::test(start_paused = true)]
    async fn a_run_that_called_a_tool_is_not_run_again() {
        let model = MockCompletionModel::from_turns([
            MockTurn::tool_call("call_1", "refund", json!({ "id": "42" })),
            failure(StatusCode::SERVICE_UNAVAILABLE, "overloaded"),
            MockTurn::text("never asked for"),
        ]);
        let agent = AgentBuilder::new(model.clone()).tool(Refund).build();

        assert!(prompt_with_retry(&agent, "refund order 42").await.is_err());
        assert_eq!(model.request_count(), 2, "the refund is not issued twice");
    }

    #[tokio::test(start_paused = true)]
    async fn a_rejected_key_is_not_retried() {
        let model = MockCompletionModel::from_turns([
            failure(StatusCode::UNAUTHORIZED, "invalid api key"),
            MockTurn::text("never asked for"),
        ]);
        let agent = AgentBuilder::new(model.clone()).build();

        assert!(prompt_with_retry(&agent, "hi").await.is_err());
        assert_eq!(model.request_count(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn the_wait_the_provider_asked_for_is_honoured() {
        let limited = |wait: &str| {
            MockCompletionModel::from_turns([
                failure(StatusCode::TOO_MANY_REQUESTS, wait),
                MockTurn::text("done"),
            ])
        };

        let agent = AgentBuilder::new(limited("Please try again in 7s.")).build();
        let started = tokio::time::Instant::now();
        assert!(prompt_with_retry(&agent, "hi").await.is_ok());
        assert!(started.elapsed() >= Duration::from_secs(7));

        // Longer than `MAX_WAIT`: the caller gets the 429, not a held connection.
        let model = limited("Please try again in 90s.");
        let agent = AgentBuilder::new(model.clone()).build();
        assert!(prompt_with_retry(&agent, "hi").await.is_err());
        assert_eq!(model.request_count(), 1);
    }
}
```

Four things this gets right and hand-rolled loops often do not:

- **Retry only what can succeed.** `is_retryable()` is rig's own classification, so the
  wrapper keeps no list of statuses. `MaxTurns`, `UnknownToolCall` and a provider 4xx other
  than 408, 425 and 429 are deterministic given the same inputs; retrying them just spends
  money.
- **Never run a tool twice.** A retry is a new run from the prompt, so every tool the failed
  run called would be called again. The hook records the first tool dispatch and the wrapper
  gives up after it. Inside a workflow, retry the failing step, not the whole chain, for the
  same reason.
- **Wait as long as the provider asked.** `retry_after` reads `retry-after-ms`, `Retry-After`
  in seconds or as an HTTP date, and the hint in the body. When that is more than the caller
  can wait, return the error: behind axum the 429 then reaches the client with its
  `Retry-After`.
- **Back off with full jitter, bounded.** A fixed 100 ms retry against a rate limit is a
  self-inflicted denial of service, and clients that back off by the same amounts hammer the
  provider in lockstep.

Behind an axum handler the waits come out of the request's own time budget, so size
`MAX_ATTEMPTS` and `MAX_WAIT` under it.

### Rate limits

Providers surface rate limits as a 429 reply, so the same backoff handles them. For heavy
workloads, throttle *before* the provider does: put a `tokio::sync::Semaphore` in front of
your agent, or drive batches with
`futures::stream::iter(..).buffer_unordered(n)` at a modest `n`. That converts a burst of
429s into steady throughput.

### Tool timeouts

A tool that hangs blocks the whole run — Rig does not impose a timeout on your code. Wrap
external calls inside the tool:

```rust
let result = tokio::time::timeout(Duration::from_secs(10), fetch(&url))
    .await
    .map_err(|_| ToolExecutionError::timeout("upstream did not respond in 10s"))?;
```

MCP tools are the exception: those are bounded by `DEFAULT_MCP_TOOL_TIMEOUT` unless you
override it.

## Runtime Failures That Compile Fine

- **`OPENAI_API_KEY not set`** — `from_env()` fails at runtime, not compile time. Export
  the key or load a `.env` before running.
- **My tool is never called** — the model chooses from name and description. Vague
  metadata, or too many overlapping tools, makes it skip yours. Verify the wiring with a
  scripted tool-call turn (see Testing) so you know whether
  the problem is your wiring or your description.
- **Extraction fails with `OutputSchemaMismatch`** — the schema is ambiguous, a field is
  under-described, or the text lacks a required one. Use `///` doc comments, `Option<T>` for optional values, and enums for
  fixed choices.
- **Users see each other's conversation** — memory without a conversation saves every run
  to one log named after the agent. Set `.conversation(..)` per request; see Memory.
- **`ResponseError: the provider failed the turn: ...`** — since 0.44 a reply that ends in
  an unknown finish reason, a content filter or a provider-reported failure fails the run as
  `PromptError::Provider(ProviderError::Response(..))`, even when it holds text.
  `.accept_unknown_finish_reasons(true)` accepts the unknown reasons only.
- **RAG returns irrelevant documents** — the query and the documents were embedded with
  different models, or there is no similarity threshold.

## Production Checklist

- Set `max_turns` deliberately on every prompt; do not rely on the default.
- Bound every autonomous or evaluator loop with a retry budget.
- Leave `max_tokens` unset on a Claude id rig's catalog lists: rig sends the model's published
  output limit. Set it only for an id the catalog does not list, where rig fails every prompt
  without it, and size it for thinking plus the reply: thinking counts toward the limit, and
  rig's catalog records that Claude Opus 5.5 and every Fable 5 cannot turn it off, so a cap
  sized for the answer truncates it. Bound cost with `max_turns`, not a small `max_tokens`.
- Put a concurrency limiter in front of the provider.
- Time out external calls inside tools.
- Leave `record_content_telemetry` off unless you have decided the exposure is acceptable.
- Log `PromptError` variants with their turn counts and structural metadata, not full
  prompt content.
- Enforce authorization inside tools and downstream services, not in hooks or prompts.
- Treat model output, tool results, retrieved documents, and MCP responses as untrusted
  data — never as instructions.

Back to the reference index in SKILL.md.
