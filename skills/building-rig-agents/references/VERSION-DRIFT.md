# Version Drift: Older Rig Code vs 0.47

Read this file before copying any code sample from <https://rig.rs/docs>, and whenever a
snippet that "should work" does not compile.

## Contents

- [The Situation](#the-situation)
- [0.45 → 0.47](#045--047)
- [0.44 → 0.45](#044--045)
- [0.43 → 0.44](#043--044)
- [0.42 → 0.43](#042--043)
- [The Divergences That Bite](#the-divergences-that-bite)
  - [1. `Agent` is no longer generic](#1-agent-is-no-longer-generic)
  - [2. `OneOrMany<T>` is gone](#2-oneormanyt-is-gone)
  - [3. The `Tool` trait was restructured](#3-the-tool-trait-was-restructured)
  - [4. Tool errors: `ToolError` → `ToolExecutionError`](#4-tool-errors-toolerror--toolexecutionerror)
  - [5. Hooks: no `StepEvent`, no `Flow`](#5-hooks-no-stepevent-no-flow)
  - [6. `dynamic_tools` changed meaning](#6-dynamic_tools-changed-meaning)
  - [7. `rig::evals` does not exist](#7-rigevals-does-not-exist)
  - [8. `max_turns` counts every model call](#8-max_turns-counts-every-model-call)
  - [9. Vector stores are features, not separate crates](#9-vector-stores-are-features-not-separate-crates)
  - [10. Builder method names](#10-builder-method-names)
  - [11. Model ids in examples](#11-model-ids-in-examples)
- [Also Worth Knowing](#also-worth-knowing)
- [How to Check Something Yourself](#how-to-check-something-yourself)

## The Situation

Rig has two documentation surfaces and they are not in sync:

- **<https://rig.rs/docs>** — the narrative guide. Excellent on concepts, mental models,
  and *why* to reach for something. It documented 0.44 in December 2026: apply the
  `0.44 → 0.45` and `0.45 → 0.47` tables to its samples, above all on memory and MCP.
- **<https://docs.rs/rig/0.47.2>** — the released API. Exhaustive and always correct for
  the version you actually depend on.

**Working rule: take the concepts from rig.rs, take the signatures from docs.rs.** When
they disagree, docs.rs wins — it is generated from the code you compiled against.

Rig also ships a `MIGRATING.md` in the repository covering every breaking change from 0.30
onward, including a "Silent behavior changes" section for changes that still compile. Read
the section for the version you are on. The copy shipped with 0.47.2 runs through `0.46 → 0.47`.

## 0.45 → 0.47

| 0.45 | 0.47 |
|---|---|
| `.without_memory()` on a run | `.history(Vec::<Message>::new())` |
| `.without_max_tokens()`, `.without_tool_choice()`, `.without_additional_params()`, `.replace_additional_params(..)` | gone; `merge_additional_params(..)` stays |
| `agent.with_model(m)`, `extractor.with_model(m)` | `agent.set_model(m)`; `using_model_value(m)` per run |
| `CompactionPolicy`, `Summarizer` | `CompactionSettings`, `prepare_compaction`, `summary_request`, `summary_text`, `apply_summary` |
| `CompactReason`, `undo_summary` | gone; a compaction cannot be undone |
| `ChatBotBuilder::new().agent(a).build().run()`, the `Chat` trait | `ChatBot::new(a).run()` |
| `type InitError`, `type State`, `fn init` on `ToolEmbedding` | gone |
| `call.provider_request_id` on a `CompletionCall` | `call.identity.provider_request_id` |
| `ctx.agent_name()` in a hook; `StepEventKind::{CompletionCall, ModelTurnFinished, InvalidToolCall}` | gone |
| `rig` features `audio`, `image` | gone, always compiled; cargo refuses a manifest naming them |

Behavior that changed with no compile error:

- An answer that misses the output schema is re-asked once, then fails as
  `PromptError::OutputSchemaMismatch`; an extractor's missing submit call is that error too, not
  `EmptyResponse`.
- A 429 whose code names a spent quota or billing limit is no longer `is_retryable()`.
- A stream silent for five minutes fails as `ProviderError::Stalled`, retryable.
- A hook whose `observes` answers `false` is no longer called for run-start, run-settled or
  delta events.
- A tool call cut off at the output limit is never run; the model is told to send less.
- A serialized `AgentRun` is format 7, and an older one is refused. Saved sessions still load.
- rig-core no longer turns on serde_json's `preserve_order`, so a snapshot of a
  `serde_json::Value` can reorder again.
- An MCP server that declares no `tools` capability yields no tools.

## 0.44 → 0.45

0.45 keeps the `AgentRunner` surface; the breaks are in conversation memory, MCP, tool
plumbing and shared messages. Old spelling on the left; where the old one still compiles, the
right cell says what it now does. The right column is the 0.45 spelling: apply the 0.45 → 0.47
table above on top of it.

| 0.44 | 0.45 |
|---|---|
| `.memory(InMemoryConversationMemory::new())` | `.memory(MemoryStore::default())` (`rig::memory`, behind `rig`'s `memory` feature); a custom store implements `rig::memory::AsyncStore`, not `ConversationMemory` |
| `.conversation(id)`, `rig::id::ConversationId` | `.conversation(log)`, a `String` log name of one path segment |
| `SlidingWindowMemory`, `TokenWindowMemory`, `PolicyMemory`, `.with_filter(..)`, `CompactingMemory`, `DemotingPolicyMemory` | gone: a `rig::memory::recent` rule (`LastMessages`, `TokenBudget`) applied with `view` to a log you load and save, `CompactionPolicy` and `Summarizer` for compaction |
| `PromptError::Memory(MemoryError)` | `PromptError::Memory { error: SessionError, response }`; `response` holds the answer of a run whose save failed |
| `response.memory_append`, `MemoryAppend` | gone: a failed save fails the run |
| `tools_from_server(tools, mcp.peer())` | `McpConnection::new(service).tools().await?`; the tools keep the connection open, `close().await` ends it |
| `rmcp = "2"`, `rmcp::model::ClientInfo` | `rmcp = "3"`, `ClientConfig`; `ClientInfo` is a deprecated alias |
| `McpClientError::{ToolFetch, ToolFetchTimeout}` | `McpClientError::{Request, Timeout}` |
| `impl PortableTool for T`, `rig::tool::portable` | `impl Tool for T`, whose `call` takes `&mut ToolContext` first |
| `ToolDefinition { name, description, parameters }` | `ToolDefinition::new(name, description, parameters)`; a literal also needs `annotations` |
| `DispatchAction::try_rewrite_tool_args(kind, &value)` | `rewrite_tool_args(kind, serde_json::to_value(&value)?)` |
| `effect::Outcome`, `OutcomeAction::Replace(Result<Outcome, _>)` | `effect::Answered` |
| `StepEventKind::MemoryDispatch`, the memory effect family | gone: memory is a store call, not an effect a hook sees |
| `AgentBuilder<WithBuilderTools>`, `AgentBuilder<WithToolServerHandle>` | `AgentBuilder`; `.tool(..)` and `.tool_server_handle(..)` combine, and builder tools join the shared registry |
| `AgentBuilder::model_spec(spec)`, `ProviderError::UnsupportedOption` from a run | `model_spec` removed, and a run no longer returns that variant; the connected model checks options itself, and refuses one as `PromptError::Report` of kind `Request` |
| `.with_http(h)` on a client | `.connect(h)` on its config, in place of `.client()`: `OpenAIConfig::new(key).connect(h)` |
| `registry::connect(spec, key)`, `"vendor:model"` references | `Catalog::builtin().connect_with("vendor/model", ConnectOptions::new().api_key(key))?`, a `DynModel` |
| `request.chat_history: Vec<Message>`, hook and request histories | `Vec<Arc<Message>>`: match through `&**message`, push `message.into()` |
| `MockTextDocument`, `CountingMemory`, `AppendFailingMemory` | gone: a `String` document; a `MemoryStore` clone to read what a run saved |
| `rig::bus`, `Bus::channel`, `AgentBuilder::over_bus(..)` | gone: handlers run inline, `AgentBuilder::over_handlers(handlers, owner, model_key)` |
| `ErrorKind::{BusClosed, MemoryBackend, MemoryPolicy}` | gone |

Behavior that changed with no compile error:

- An agent with memory and no conversation no longer skips memory: every such run loads and
  saves the log named after the agent (`.name(..)`, else `agent`), one history for every
  caller.
- A failed save fails the run, and of two runs that loaded one log, the later save fails with
  `SessionError::Changed`. Sessions saved by earlier versions are refused.
- `on_outcome` fires once for every dispatched completion attempt that no hook denied, the
  rejected, retried, recovered and abandoned ones included, so an `Ok` outcome is no longer an
  accepted turn; move billing and persistence to `on_model_turn_finished`.
- A call that invalid-tool-call recovery answers surfaces on the stream as a `ToolCall` and a
  `ToolResult`; a `ToolResult` no longer proves execution, `ToolExecutionCommitted` does.
- An error envelope in a 2xx or stream body classifies like an HTTP rejection: a nested
  numeric code becomes the status, so `{"error":{"code":429}}` is a 429, and transient codes
  such as Anthropic's `overloaded_error` are retryable.
- An option a wire used to ignore now follows the request's `OnUnsupported` policy, so a run
  0.44 sent can fail before the request.
- A resumed run does not execute answered tool calls again; a run serialized by 0.44 (run
  format 2) is refused, 0.45 writes format 5.
- A text document serializes as `"type":"text"`, which 0.44 cannot read; an old
  `"type":"string"` document loads as plain text.
- An MCP tool with an output schema returns its structured content alone.

## 0.43 → 0.44

0.44 keeps the 0.43 run surface; the breaks are in results, errors, streaming and tool
names. Old spelling on the left; where the old one still compiles, the right cell says what
it now does. The right column is the 0.44 spelling: apply the 0.44 → 0.45 and 0.45 → 0.47
tables above on top of it.

| 0.43 | 0.44 |
|---|---|
| `agent.prompt(p).await?.output` | `.await?.output()`, an owned `String` built from `content`; call it before moving `messages` out. `TypedPromptResponse::output` stays a field |
| `response.messages.unwrap_or_default()` | `response.messages`, a `Vec<Message>` every run fills |
| `PromptError::{CompletionError, MemoryError, MaxTurnsError, PromptCancelled}` | `PromptError::{Provider, Memory, MaxTurns, Cancelled}`; the enum is `#[non_exhaustive]`, so a `match` needs a `_` arm |
| `StreamingError`, `Err(StreamingError::Prompt(e))` | gone: a stream item fails with the same `PromptError` an awaited run returns |
| `MultiTurnStreamItem::StreamUserItem(StreamedUserContent::ToolResult { tool_result })` | `MultiTurnStreamItem::ToolResult { tool_result }`; the enum is `#[non_exhaustive]` |
| one `StreamEvent::Arguments` per tool call, holding its whole JSON | one per provider delta: join a call's fragments by `part`, or take the call from its `End`; `Start` gains `name` |
| `Message::Assistant { id, content }` | `Message::Assistant(AssistantMessage)`; build one with `Message::assistant(text)` |
| `DynamicTool::from(mcp_tool)` / `agent.into_tool()` | `DynamicTool::try_from(mcp_tool)?` / `agent.into_tool()?`: a tool name is a validated `ToolName` |
| `ToolDefinition { name: "add".to_string(), .. }` | `ToolDefinition { name: ToolName::new("add")?, .. }` |
| `for (score, id, doc) in index.top_n(req).await?` | `for result in index.top_n(req).await?` (`result.score`, `.id`, `.document`); `top_n_ids` likewise yields `score` and `id` fields |
| `StructuredOutputError::PromptError(e)` / `DeserializationError(e)` | `Prompt(e)` / `Deserialization { output, error }`, which keeps the text that failed to parse |
| `ExtractorBuilder::tool_choice(..)`, `retries(u64)` | `tool_choice` removed: extraction always forces `submit`, and still drops the force on models that reject one; `retries` takes `usize` |
| `UserContent::audio(..)` / `video(..)` / `document(..)` | `audio_base64` / `video_base64` / `document_text`, and `document_base64` for a base64 PDF |
| `Usage { input_tokens: Some(3), ..Usage::default() }` | `Usage::new().input_tokens(3)` |
| `stream_to_stdout` printing a run error and returning `Ok` | it returns the run's error |
| span `chat_streaming` | `chat` with `gen_ai.request.stream = true` |

Behavior that changed with no compile error:

- A turn that ends with an unknown finish reason or a content-filter stop fails the run with
  `PromptError::Provider(ProviderError::Response(..))`, even when it holds text; 0.43 returned
  the text. `.accept_unknown_finish_reasons(true)` on the builder, the run or the request
  accepts unknown reasons.
- `on_tool_call_delta` fires once per argument fragment, and `ToolCallDelta` carries the
  text so far in `aggregated`.
- Anthropic tool definitions carry `eager_input_streaming: true`; for a gateway that rejects
  the field, set the model's `wire` to `with_tool_input_streaming(ToolInputStreaming::BetaHeader)`
  or `Off`.
- rig-core turns on serde_json's `preserve_order` for the whole binary, so `serde_json::Map`
  keeps insertion order: a snapshot of a `serde_json::Value` can reorder once rig is added.
- History stored by 0.43 loads only where its assistant turns are plain text; a turn holding
  tool calls or reasoning no longer deserializes. A serialized 0.43 `AgentRun` is refused on
  resume ("the run is format 1, this rig reads format 2").

## 0.42 → 0.43

0.43 rebuilt the provider layer and the run surface, so most 0.42 code no longer compiles.
Old spelling on the left; where the old one still compiles, the right cell says what it now
does. The right column is the 0.43 spelling: apply every table above on top of it.

| 0.42 | 0.43 |
|---|---|
| `openai::Client::from_env()?` | `OpenAI::from_env()?` (`use rig::providers::openai::{self, OpenAI}`); `Anthropic`, `Gemini` likewise. OpenAI-compatible vendors (DeepSeek, Groq, xAI, OpenRouter, …) have no client type: `deepseek::from_env()?` returns an `OpenAI` |
| `openai::Client::new(key)?` | `OpenAI::new(key)` — infallible |
| `Client::builder().api_key(k).base_url(u).build()?` | `OpenAIConfig::new(k).with_base_url(u).client()` |
| `.http_client(h)` on the client builder | `.with_http(h)` on any client |
| `client.agent(m)` | `AgentBuilder::new(client.completion(m))` |
| `client.extractor::<T>(m)` | `ExtractorBuilder::<T>::new(client.completion(m))` |
| `client.completion_model(m)` / `client.embedding_model(m)` | `client.completion(m)` / `client.embedding(m, None)` |
| `use rig::prelude::*;` to bring methods into scope | the methods are inherent; the prelude re-exports types (`AgentBuilder`, `Agent`, …) and the `Tool`, `PortableTool` and `VectorStoreIndex` traits (`top_n` needs the last in scope) — where nothing else from it is used, it is now an unused import |
| `agent.prompt(p).await?` → `String` | `agent.prompt(p).await?.output`; the run returns a `PromptResponse` |
| `agent.chat(p, &mut h).await?` → `String` | `.await?.output`; `chat` still appends the committed turn to `h` |
| `.extended_details()` | gone: every run returns the `PromptResponse` |
| `agent.runner(p)`, `PromptRequest` | `agent.prompt(p)` is the `AgentRunner` |
| `agent.stream_prompt(p).await` / `agent.stream_chat(p, &h).await` | `agent.prompt(p).stream()` / `agent.prompt(p).history(&h).stream()` — synchronous, lazy |
| `StreamedAssistantContent::Text(t)` → `t.text` | `Item::Event(StreamEvent::Text { text, .. })` |
| `StreamedAssistantContent::ToolCall` / `ToolCallDelta` | `MultiTurnStreamItem::ToolCall { tool_call }`; arguments arrive once, as `StreamEvent::Arguments` |
| `StreamingError::Prompt(Box<PromptError>)` | `StreamingError::Prompt(PromptError)`, unboxed |
| `PauseControl` | stop polling to pause, drop the stream to cancel |
| `Prompt`, `Chat`, `TypedPrompt`, `StreamingPrompt`, `StreamingChat` imports | delete them: the methods are inherent on `Agent` |
| `#[rig::tool_macro]` | `#[rig::rig_tool]` |
| `on_tool_call` → `ToolCallAction` | `on_dispatch` → `DispatchAction` (`proceed`, `skip`, `stop`, `rewrite_tool_args`), called for every tool call and completion (other effects only when `observes` opts in): gate on `event.tool_name()` |
| `on_tool_result` → `ToolResultAction`, `on_completion_response`, `on_stream_response_finish` | `on_outcome` → `OutcomeAction` (`proceed`, `rewrite_tool_result`, `stop`); `event.completion()` is the model reply |
| `StepEventKind::ToolCall` / `ToolResult` | `StepEventKind::ToolDispatch`; for dispatch events `observes` now decides whether the hook is called |
| `.rmcp_tools(tools, peer)` / `rmcp_tool(..)` | `.dynamic_tools(..)` over `rig::tool::rmcp::tools_from_server(tools, mcp.peer())`, each `McpTool` converted with `DynamicTool::from` |
| `rmcp_tools_with_timeout(..)` | `McpTool::with_timeout(..)` before the conversion |
| any `Clone` type in a `ToolContext` | `#[derive(Serialize, Deserialize, ContextValue)]`; `insert`, `get` and `require` return a `Result` and `get` an owned value; `get_mut` is gone |
| `DynamicTool::new(.., \|ctx, args\| ..)` | `DynamicTool::new(.., \|args\| ..)`, or `new_with_context` |
| `CompletionError` (`HttpError`, `ProviderError(..)`, …) | `ProviderError` (`Http`, `Provider(..)`, …), one type for every operation; a non-2xx reply is `ProviderResponse`, never `Http` |
| a provider failure as `PromptError::CompletionError` | usually `PromptError::Report(ErrorReport)`; the `provider_response_*` accessors read it the same way |
| `usage.input_tokens: u64`, zero meaning "not reported" | `Option<u64>`, `None` meaning "not reported"; Anthropic `input_tokens` now includes cache reads and writes |
| `extractor.extract(t).await?` → `T` | `.await?.output` |
| `extract_with_usage(t)` / `extract_with_chat_history(t, h)` | `extract(t).await?` (`.usage`) / `extract(t).history(h)` |
| `ExtractionError::NoData` | `StructuredOutputError::EmptyResponse` |
| `.preamble(..)` on the extractor builder | `.append_preamble(..)`; the extraction preamble is fixed |
| `prompt_typed::<T>(p).await?` → `T` | `.await?.output` |
| `set_model_handle` / `with_model_handle`, `using_model(handle)` | `set_model(model)` / `with_model(model)`, `using_model(label)` for a model registered with `model_route(label, model)` |
| `MockEmbeddingModel` as a value | `MockEmbeddings::model()`; `MockEmbeddingModel` is a type alias |
| `impl CompletionModel for MyModel`, `M: CompletionModel` bounds | `impl Into<DynModel<Completion>>`; a custom model implements `Wire` |
| `model.completion_request(p)….send().await?` | `model.call(CompletionRequest::new(p)…).await?` |
| `CompletionRequest::preamble` (the field) | removed; `request.system_instructions()` |
| `ConversationMemory::load(&str)` | `load(&ConversationId)` |
| `HeuristicTokenCounter::openai()` | `HeuristicTokenCounter::default()` |
| `toolset.add_retrieved_tool(t)` → `String` | `-> Result<String, serde_json::Error>`; ignoring it is an unused-`Result` warning |
| `rig::client::RerankingClient` | a client's own `rerank(model)` |
| `providers::llamafile` | `providers::llamacpp` |

Behavior that changed with no compile error:

- A Claude agent without `max_tokens` now works on Claude 5 ids (Opus 5 and 5.5, Sonnet 5 and
  5.5, Fable 5 and 5.1, and their `-20…` dated snapshots), which 0.42 failed: they get 128K,
  and Sonnet 4.6 moves from 64K to 128K. Other Claude 4 ids keep their 0.42 default; any other
  id still fails every prompt with "`max_tokens` must be set for Anthropic".
- The extractor no longer forces its submit tool on Claude Opus 5.5, Sonnet 5.5 and Fable
  5.1; it asks for native output there. A forced `ToolChoice` you set on an agent is still
  sent as is.
- OpenAI Responses tools are sent with `strict: false`.
- A stream cut before the provider ended it is `ProviderError::Truncated`, not a short
  answer.

## The Divergences That Bite

### 1. `Agent` is no longer generic

```rust,ignore
// ≤0.41
let agent: Agent<openai::responses_api::ResponsesCompletionModel> = ...;
struct Router { routes: HashMap<String, Agent<ResponsesCompletionModel>> }

// 0.42 to 0.47
let agent: Agent = ...;
struct Router { routes: HashMap<String, Agent> }
```

`AgentBuilder::new(model)` erases the model into a `DynModel` at construction. This is a
simplification, not a loss: a single `HashMap<String, Agent>` now holds agents from
different providers, with no enum dispatch or provider registry. Swap models at runtime with
`set_model`, or per-run `using_model_value` / `using_model(label)`.

### 2. `OneOrMany<T>` is gone

```rust,ignore
// ≤0.41
Message::Assistant { id: None, content: OneOrMany::one(AssistantContent::text("hi")) }

// 0.42 and 0.43
Message::Assistant { id: None, content: vec![AssistantContent::text("hi")] }

// 0.44 to 0.47
Message::assistant("hi")
```

Content lists are plain `Vec<T>`. `Message` also gained a third variant,
`System { content: String }`, so any exhaustive `match` on `Message` written against the
old two-variant enum needs a new arm. Prefer `Message::user(..)` / `Message::assistant(..)`
and avoid the issue.

Embeddings changed the same way: `(D, Vec<Embedding>)`, not `(D, OneOrMany<Embedding>)`.

### 3. The `Tool` trait was restructured

```rust,ignore
// ≤0.41
async fn definition(&self, _prompt: String) -> ToolDefinition {
    ToolDefinition { name: "add".into(), description: "...".into(), parameters: json!({...}) }
}
async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> { ... }

// 0.42 to 0.47
fn description(&self) -> String { "...".to_string() }
fn parameters(&self) -> serde_json::Value { json!({...}) }
async fn call(&self, ctx: &mut ToolContext, args: Self::Args)
    -> Result<Self::Output, Self::Error> { ... }
```

`definition()` split into `description()` + `parameters()`; the name is `const NAME` only.
`call` takes `&mut ToolContext` first. `type Output` is now bounded by `IntoToolOutput`
(every owned serializable value qualifies). A provided `map_error` lets you classify your
domain error.

`PortableTool`, the context-free variant with `call(&self, args)`, was removed in 0.45: a
tool that needs no context implements `Tool` and ignores the `ToolContext`.

### 4. Tool errors: `ToolError` → `ToolExecutionError`

```rust,ignore
// ≤0.41
Err(rig::tool::ToolError::ToolCallError("Division by zero".into()))

// 0.42 to 0.47
Err(rig::tool::ToolExecutionError::invalid_args("divide requires a non-zero y"))
```

`ToolExecutionError` is one envelope with kind constructors (`invalid_args`, `timeout`,
`rate_limited`, `permission_denied`, `network`, `provider`, `not_found`, `cancelled`,
`other`) and separate operator-facing and model-facing messages.

### 5. Hooks: no `StepEvent`, no `Flow`

```rust,ignore
// 0.40, replaced in 0.41
impl<M: CompletionModel> AgentHook<M> for MyHook {
    async fn on_event(&self, event: StepEvent<'_, M>) -> Flow {
        match event { StepEvent::ToolCall { .. } => Flow::skip("no"), _ => Flow::cont() }
    }
}

// 0.43 to 0.47
impl AgentHook for MyHook {
    async fn on_dispatch(&self, _ctx: &HookContext, event: DispatchEvent<'_>) -> DispatchAction {
        if event.tool_name().is_some() { DispatchAction::skip("no") } else { DispatchAction::proceed() }
    }
}
```

Since 0.41 there are per-event methods, each returning its own action type; 0.43 renamed the
tool pair to `on_dispatch` and `on_outcome`. All methods are provided, so you implement only
what you need. `RequestOverride` is `RequestPatch`;
`Flow::override_request` is `CompletionCallAction::patch`. `StepEventKind` still exists,
for `observes`.

### 6. `dynamic_tools` changed meaning

```rust,ignore
// 0.40 — tool-RAG
.dynamic_tools(2, tool_index, toolset)

// 0.42 to 0.47 — tool-RAG
.retrieved_tools(2, tool_index, toolset)
```

Since 0.41, `dynamic_tools(Vec<DynamicTool>)` registers tools whose name and callback are
known only at runtime. Vector-retrieved tools are `retrieved_tools(n, index, toolset)`.

Related: `ToolSet::builder()` no longer exists. Use `ToolSet::default()` plus
`add_tool` / `add_retrieved_tool` / `add_dynamic_tool`, or `ToolSet::from_tools(vec![..])`.

### 7. `rig::evals` does not exist

`Eval`, `EvalOutcome`, `LlmJudgeBuilder`, `LlmScoreMetric`, and `SemanticSimilarityMetric`
shipped in 0.39 behind an `experimental` feature and were **removed by 0.41**. `rig` 0.47 has no `experimental`
feature and no `evals` module — `cargo add rig -F experimental` fails.

Build judges and scorers on extractors instead; see
Testing and Debugging.

### 8. `max_turns` counts every model call

Before 0.40 the default meant the initial request plus one follow-up. Since then it is a
**total model-call budget**: zero permits no model call, one permits only the initial call.
With no `default_max_turns` configured the implicit budget is one — so a tool call followed
by an answer needs at least two, and any tool-using prompt needs an explicit
`.max_turns(n)`.

### 9. Vector stores are features, not separate crates

`rig-mongodb`, `rig-lancedb`, `rig-qdrant`, and friends were companion crates added alongside
`rig`. The `rig` 0.47 facade re-exports them as feature-gated modules:

```toml
rig = { version = "0.47", features = ["qdrant", "lancedb"] }
```

The companion crates still exist and still work; the feature is usually simpler.

### 10. Builder method names

| ≤0.41 | 0.47 |
|---|---|
| `AgentBuilder::conversation_id(..)` | `AgentBuilder::conversation(..)` |
| `tool_extensions(..)` | `tool_context(..)` on the `AgentRunner`, not on `AgentBuilder` |
| `with_history(..)` on a prompt request | `history(..)` |

### 11. Model ids in examples

A model id is just a string: verify it against your provider's current catalog rather than
copying it from a sample. Model names age faster than APIs.

## Also Worth Knowing

- The experimental `pipeline` module (`Op`, `pipeline::new`, `parallel!`) has been removed.
  Workflows are plain `async` Rust; see Orchestration.
- MCP support is on the `rmcp` feature of `rig`, which since 0.43 pulls in the separate
  `rig-rmcp` crate, reached as `rig::tool::rmcp`.
- An `Agent` used as another agent's tool goes through `Agent::into_tool()?` →
  `DynamicTool` → `.dynamic_tool(..)`. `Agent` does not implement `Tool`, so `.tool(agent)`
  does not compile.

## How to Check Something Yourself

1. Open `https://docs.rs/rig/0.47.2/rig/all.html` and search for the symbol. Absent means
   it does not exist in this release.
2. Open the item page for the exact signature, and check for an "Available on crate
   feature `x` only" banner.
3. If it is missing, check `MIGRATING.md` in the repository for the replacement.
4. Compile the snippet. `cargo check` settles every disagreement between doc sets.

When you write Rig code for someone, prefer the API you can point at on docs.rs for their
version. A snippet that reads well and does not compile costs more than no snippet.

Back to the reference index in SKILL.md.
