# Streaming

Read this file when the user wants tokens as they arrive: a responsive UI, long-form
output, or live observation of tool activity.

Verified against `rig` 0.47.2.

`MODEL` in a snippet is the model-id binding described under Model ids in SKILL.md.

## Contents

- [Stream an Agent](#stream-an-agent)
- [Streaming with History](#streaming-with-history)
- [What the Stream Yields](#what-the-stream-yields)
- [Low-Level Streaming](#low-level-streaming)
- [Where the Types Live](#where-the-types-live)
- [Practical Notes](#practical-notes)

## Stream an Agent

```rust,verify
use futures::StreamExt;
use rig::agent::MultiTurnStreamItem;
use rig::prelude::*;
use rig::providers::openai::{self, OpenAI};
use rig::streaming::{Item, StreamEvent};
const MODEL: &str = openai::GPT_6_SOL;


#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let agent = AgentBuilder::new(OpenAI::from_env()?.completion(MODEL))
        .preamble("You are a storyteller.")
        .build();

    let mut stream = agent.prompt("Tell me a short story about a robot.").max_turns(1).stream();

    while let Some(item) = stream.next().await {
        match item? {
            MultiTurnStreamItem::StreamAssistantItem(Item::Event(StreamEvent::Text {
                text, ..
            })) => {
                print!("{text}");
            }
            MultiTurnStreamItem::FinalResponse(response) => {
                if let Some(total) = response.usage.total_tokens {
                    println!("\n[{total} tokens]");
                }
            }
            _ => {}
        }
    }

    Ok(())
}
```

`stream()` is the runner's streaming terminal: `.max_turns(..)`, `.conversation(..)`,
`.add_hook(..)` all chain on `agent.prompt(..)` first. It is synchronous and lazy — nothing
runs until the stream is polled.

For the common terminal case Rig ships a helper:

```rust
use rig::agent::stream_to_stdout;

let mut stream = agent.prompt("Hello!").max_turns(1).stream();
stream_to_stdout(&mut stream).await?;
```

It prints assistant text as it arrives and each reasoning part once it ends, and ignores tool calls,
which are rarely meaningful to display raw. It returns the final `PromptResponse`, and fails
with `StreamToStdoutError`: the run's `PromptError`, a stdout write error, or a stream that
ended without a final response.

## Streaming with History

```rust
let mut stream = agent.prompt("Continue the story").history(&chat_history).max_turns(1).stream();
```

Note the asymmetry with blocking `chat`, which appends the committed turn to the `Vec` you
pass. A stream can be dropped half-way, so do not assume the turn was recorded because you
started one: record it yourself from `FinalResponse`'s `messages` (the run's turn, input
history excluded), or attach conversation memory and let Rig persist on success.

## What the Stream Yields

The whole agent loop flows through one stream, so you observe tool activity live, not just
text.

```rust
#[non_exhaustive]
pub enum MultiTurnStreamItem {
    StreamAssistantItem(Item<StreamEvent>),
    ToolCall { tool_call: ToolCall },
    ToolExecutionStarted { tool_call: ToolCall },
    ToolResultItem { tool_result: ToolResult, index: usize, count: usize },
    ToolExecutionCommitted { tool_call: ToolCall },
    ToolResult { tool_result: ToolResult },
    CompletionCall(CompletionCall),
    ModelTurnRetried { turn: usize },
    FinalResponse(PromptResponse),
}
```

- **`StreamAssistantItem`** — what the model emitted: each part's start, its text,
  reasoning or tool-call arguments, and its end.
- **`ToolCall`** — the complete tool call, when the model turn commits, for each call Rig
  routes to execution or invalid-tool-call recovery answers.
- **`ToolExecutionStarted`** — Rig dispatches the call now, a call a hook then skips included.
  Show it as progress; a batch that fails reports starts and no results.
- **`ToolResultItem`** — a call's output as soon as it is accepted, before the batch settles: one
  item, or one per element when the output is a JSON array. Progress too; record `ToolResult`.
- **`ToolExecutionCommitted`** — confirmation that Rig executed and committed a tool call. It
  surfaces together with its result only after the whole batch settles.
- **`ToolResult`** — the result of an executed, hook-skipped, recovered or reprompted call, in call order
  once the batch settles; `tool_result.call` is the id of the call it answers. It does not
  prove execution; `ToolExecutionCommitted` does.
- **`CompletionCall`** — per-model-call detail: usage, finish reason, request ids.
- **`ModelTurnRetried`** — a hook rejected the turn for a retry; the text and reasoning
  already streamed for it were provisional, so discard or reset them.
- **`FinalResponse`** — the completed run, carrying `output()`, aggregated `usage`,
  `completion_calls`, and `messages`.

### `Item<StreamEvent>`

```rust
pub enum Item<E> {
    Event(E),
    Unknown(UnknownPayload),
}

pub enum StreamEvent {
    Start { part: Part, kind: PartKind, name: Option<ToolName> }, // name: ToolCall only
    Text { part: Part, text: String },
    Reasoning { part: Part, text: String },
    Arguments { part: Part, json: String },             // one fragment of a call's arguments
    End { part: Part, content: AssistantContent },      // the finalized part
}
```

Read a text delta as `StreamEvent::Text { text, .. }`. Every event of one part carries the
same `part`, its position in the response. A tool call's arguments arrive as fragments, one
`Arguments` per provider delta, which join into the argument JSON;
`rig::streaming::parse_partial_arguments` reads an incomplete prefix. The complete call
arrives as `End` with `AssistantContent::ToolCall`.

`Item::Unknown(UnknownPayload)` exists because providers add event kinds faster than crates
adopt them. Match it explicitly if you log; do not treat it as an error.

A call with an unknown or disallowed name streams none of its parts: they are held back and
dropped. When invalid-tool-call recovery answers it, it surfaces as a `ToolCall` and a
`ToolResult` carrying the recovery's answer. A structured-output `Tool`-mode output-tool call
that finalizes the run never surfaces as a `MultiTurnStreamItem::ToolCall`: its parts still
stream, and its result appears in `FinalResponse`. One that rig rejects and reprompts
surfaces as a `ToolCall` and a `ToolResult` carrying the feedback.

## Low-Level Streaming

Below the agent, streaming lives on the **model**, not the agent: `Agent` has no
`stream_completion`. Build a `CompletionRequest` and pass it to `model.stream(..)`:

```rust
use rig::completion::CompletionRequest;

let model = client.completion(MODEL);

let mut stream = model.stream(
    CompletionRequest::new("Explain ownership in Rust.").preamble("You are a patient teacher."),
)?;
// ...poll it like the agent stream, then:
let response = stream.finish().await?;
```

This returns a `CompletionStream` of `Item<StreamEvent>`s; `finish()` yields the same
`CompletionResponse` that `model.call(..)` would have returned, raw provider reply included.
Reach for it when you want one request with no agent loop around it.

## Where the Types Live

0.47 has no streaming *traits*: the old `Prompt` / `StreamingPrompt` and `Chat` /
`StreamingChat` pairs are gone, and `stream()` is a method on the runner. `rig::streaming`
holds the item types — `Item`, `StreamEvent`, `Part`, `CompletionStream` and more — and
`MultiTurnStreamItem` lives in `rig::agent`.

## Practical Notes

- **Errors arrive as items.** Starting an agent stream always succeeds (`model.stream(..)`
  returns a `Result` for a request it cannot encode); a failure is an `Err` item, and the
  stream's last. Match on `item?` rather than assuming the stream succeeds or fails atomically.
- **Read usage from `CompletionCall` and `FinalResponse`.** There is no usage stream event:
  each `CompletionCall` carries one model call's usage, `FinalResponse`'s `usage` the run's.
- **Streaming hooks fire for deltas.** `on_text_delta`, `on_reasoning_delta` and
  `on_tool_call_delta` are hot paths — override `observes`
  so Rig can skip dispatch when nothing cares. See
  Hooks and Runner.
- **The blocking and streaming paths behave identically** apart from the delta events and
  the span's `gen_ai.request.stream` flag: same run construction, tool execution, memory
  behavior, span shape, and hook handling.
  You can build one `AgentRunner` and choose `run()` or `stream()` at the end.
- **Apply backpressure** with ordinary stream discipline when the consumer cannot keep up:
  await your sink before pulling the next item, or push into a bounded
  `tokio::sync::mpsc` channel and let the send block. 0.43 removed `PauseControl`: to pause,
  stop polling the stream.
- **Cancel by dropping the stream.** There is no cancel method; dropping the
  `Stream` ends the run. Wrap the loop in `tokio::time::timeout` or `tokio::select!` with a
  shutdown signal if a stream must be bounded.
- **Do not render raw model text as HTML.** Streamed content is untrusted output; escape it
  the way you would any user-supplied string.

Back to the reference index in SKILL.md.
