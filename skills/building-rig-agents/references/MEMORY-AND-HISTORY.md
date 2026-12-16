# Memory and History

Read this file when the user wants an agent that remembers: a multi-turn conversation, a
durable session, bounded context growth, or facts that survive across sessions.

Verified against `rig` 0.47.2.

`MODEL` in a snippet is the model-id binding described under Model ids in SKILL.md.

## Contents

- [An Agent Is Stateless](#an-agent-is-stateless)
- [Memory Rules](#memory-rules)
- [Durable Backends](#durable-backends)
- [Bounding History Growth](#bounding-history-growth)
- [Compaction](#compaction)
- [Long-Term Memory](#long-term-memory)

## An Agent Is Stateless

Each `.prompt(..)` starts from scratch unless you supply the earlier turns. There are three
ways to do that, from most manual to most automatic.

### 1. Explicit history — you own everything

```rust
use rig::completion::Message;

let reply = agent.prompt("What's my name?").history(history.iter()).max_turns(1).await?.output();

// `history(..)` does NOT record the turn. Push it yourself.
history.push(Message::user("What's my name?"));
history.push(Message::assistant(&reply));
```

Passing explicit history **bypasses conversation memory entirely** for that request:
nothing is loaded, nothing is saved. That is the point — it is the escape hatch for full
control.

### 2. `chat` — Rig appends for you

```rust
let mut history: Vec<Message> = Vec::new();
let reply = agent.chat("Hello!", &mut history).await?.output();
```

`chat` takes the history by mutable reference and appends the committed turn — the user
message, any tool calls and results, and the assistant reply. **Do not push them again
yourself.** This is the exception to the rule above, and the source of a common
duplicated-message bug.

`chat` returns a plain future, so it takes no per-request options: its turn budget is the
agent's `.default_max_turns(n)`, set on the builder. A tool-using agent driven by `chat` needs
`n >= 2`.

### 3. Conversation memory — Rig loads and saves

`MemoryStore` is in `rig::memory`, behind `rig`'s `memory` feature.

```rust,verify
use rig::memory::MemoryStore;
use rig::prelude::*;
use rig::providers::openai::{self, OpenAI};

const MODEL: &str = openai::GPT_6_SOL;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let agent = AgentBuilder::new(OpenAI::from_env()?.completion(MODEL))
        .preamble("You are a helpful assistant.")
        .memory(MemoryStore::default())
        .build();

    // Each conversation is its own log in the store.
    let _ = agent.prompt("My name is Ada.").conversation("user-42").max_turns(1).await?;
    let reply = agent.prompt("What's my name?").conversation("user-42").max_turns(1).await?;
    println!("{}", reply.output());

    Ok(())
}
```

Rig loads the stored history before each prompt and appends the new turn — including tool
calls and their results — after a successful response.

## Memory Rules

These rules explain nearly every memory surprise:

- **No conversation, one shared log.** Without `.conversation(..)` on the request or
  `AgentBuilder::conversation(..)`, every run loads and saves the log named after the agent
  (its `.name(..)`, else `agent`), so every caller shares one history — no error, no warning.
- **A log name is one path segment.** It must not hold `/` or `\`, be empty, `.` or `..`;
  rig fails such a run with `PromptError::Memory` before the model call. Join parts with
  `-`, as in `format!("{user}-{id}")`, never `/`, where the id has a fixed format such as a
  `Uuid`: free-text parts can collide (`a` + `b-c` and `a-b` + `c`).
- **`history(..)` bypasses memory** for that request, in both directions; an empty one,
  `history(Vec::<Message>::new())`, is how a run skips memory altogether.
- **A save is all or nothing.** A failed or cancelled run saves nothing. A failed save fails
  the run with `PromptError::Memory`, whose `response` still holds the finished answer, so
  use it rather than repeating a tool-using run.
- **Overlapping runs on one log conflict.** A save appends only if the log is as its run
  loaded it: of two runs that loaded the same log, the later save fails with
  `SessionError::Changed` and adds nothing. Serialize requests per conversation: a client
  retry reruns the whole run, tool calls included.

Prefer setting the log per request. Most agents are reused across users and threads, and a
builder-level default is easy to leak between them.

## Durable Backends

`MemoryStore` lives in process memory, and its clones share it: ideal for tests and a
single process, gone on restart. For durable sessions rig ships a Postgres store, behind its
`memory` and `postgres` features:

```rust,verify
use rig::postgres::PostgresSessionStore;
use sea_orm::DatabaseConnection;

/// On sea-orm's own pool, so sessions add no connections of their own.
pub async fn session_store(db: &DatabaseConnection) -> std::io::Result<PostgresSessionStore> {
    PostgresSessionStore::open(db.get_postgres_connection_pool().clone()).await
}
```

`open` creates the store's three `rig_memory_*` tables when they are missing, outside your
migrations, so the role that opens it first needs `CREATE` on the schema, and `make entity` would
generate entities for them: give its target
`--ignore-tables seaql_migrations,rig_memory_logs,rig_memory_log_chunks,rig_memory_files`. For another backend
implement `rig::memory::AsyncStore`: its docs.rs page is the whole contract, and
`rig_memory::conformance::check_store(&a, &b)`, run on two handles to one empty store, checks it
(a dev-dependency, `rig-memory = { version = "0.47", features = ["test-utils"] }`).

rig refuses sessions saved before 0.45. Messages a 0.44 `ConversationMemory` kept load through
`rig::conversation::Conversation::from_messages(..)` and `rig::memory::save_async(..)` into a new
log.

Treat conversation ids as untrusted input when they come from a request: scope them to the
authenticated user before using them as a storage key, or one user's id guess reads
another's history.

## Bounding History Growth

Raw history grows without bound, and the cost is not only tokens: stale, off-topic turns
compete for the model's attention with the ones that matter, and eventually the conversation
exceeds the context window outright and every request fails. The fix is managed forgetting —
send the model fewer messages than you keep.

The stores and windows live in `rig-memory`, which the `memory` feature of `rig` re-exports
as `rig::memory`:

```toml
rig = { version = "0.47", features = ["memory"] }
```

**`.memory(..)` sends the whole log.** rig 0.47 has no window on that path. A `Recent` rule from `rig::memory::recent` picks the newest
messages a request sends — `LastMessages(n)` by count, `TokenBudget::new(max_tokens)` by
estimated tokens — and `view` applies it, moving the start past a tool result whose call it
cut off, since most providers reject unpaired tool results. To use one, load and save the log
yourself and send the window through `history(..)`:

```rust,verify
use rig::agent::Agent;
use rig::memory::recent::{LastMessages, view};
use rig::memory::{AsyncStore, load_async, save_async};

/// Keeps the whole conversation in `store` and sends the model only its newest
/// 20 messages.
pub async fn ask(
    agent: &Agent,
    store: &(impl AsyncStore + Sync),
    log: &str,
    prompt: &str,
) -> anyhow::Result<String> {
    let mut conversation = load_async(store, log).await?;
    let window = view(conversation.messages(), &LastMessages(20));
    // `history(..)` sends the window and keeps this run off the agent's own memory.
    let response = agent.prompt(prompt).history(window.iter().cloned()).max_turns(3).await?;
    let answer = response.output();
    conversation.extend(response.messages);
    save_async(store, log, &mut conversation).await?;
    Ok(answer)
}
```

The save keeps the rules above: one path-segment log, `SessionError::Changed` when another
request saved first. Bounding by estimated tokens tracks what you actually pay for; bounding
by message count is simpler and more predictable.

A window is not free on Claude Fable 5.1 and 5.2, Opus 5.5, Sonnet 5.5 or Haiku 5.5: the API binds
each thinking block they return to every message before it, so dropping the oldest turns costs the
kept turns their reasoning, or makes the request a 400, depending on the route; Request Patches in
Hooks and Runner lists the routes. Where it is a 400, send the whole log, or restart from a summary
as Compaction describes.

### Keeping what you truncate

The shape above loses nothing: the log keeps every turn and only the request is cut. The
messages before the window are there to archive into a vector store for semantic recall.

## Compaction

When the gist of the older turns matters, replace them with a summary instead of cutting them.
`rig::memory` has the pieces, so do not hand-roll them: `CompactionSettings` says when a
conversation is too close to the model's input limit, `prepare_compaction` where to cut, never
between a tool call and its result; `summary_request` builds the request; `summary_text` reads
the answer and refuses a truncated or empty one; `apply_summary` puts the summary in place of
the older messages. It works on the stored log, so an agent built with `.memory(..)` loads the
shorter conversation on its next run with no change of its own.

```rust,verify,test
use rig::DynModel;
use rig::catalog::ModelSpec;
use rig::memory::{
    AsyncStore, CompactionSettings, SummaryState, apply_summary, estimate_tokens, load_async,
    prepare_compaction, save_async, summary_request, summary_text,
};
use rig::operation::Completion;

/// Replaces the older messages of the conversation in `log` with a summary once it
/// leaves less than the reserve of the model's input limit free, and says whether
/// it did. `spec` is the model's catalog entry, from `model.spec()` or
/// `Catalog::builtin().resolve("vendor/model")?.spec`: without a known limit
/// nothing is compacted.
pub async fn compact(
    store: &(impl AsyncStore + Sync),
    log: &str,
    model: &DynModel<Completion>,
    spec: &ModelSpec,
) -> anyhow::Result<bool> {
    let settings = CompactionSettings::default();
    let Some(limit) = spec.input_limit() else {
        return Ok(false);
    };
    let mut conversation = load_async(store, log).await?;
    if !settings.should_compact(estimate_tokens(conversation.messages()), limit.into()) {
        return Ok(false);
    }
    let Some(prepared) = prepare_compaction(&conversation, settings.keep_recent_tokens, false)
    else {
        return Ok(false);
    };
    // rig hands over the start of a turn the cut splits apart; one summary covers both.
    let older = [prepared.to_summarize, prepared.turn_prefix].concat();
    let request = summary_request(&older, (prepared.previous.as_ref(), ""), spec, None)?;
    let state = SummaryState {
        summary: summary_text(&model.call(request).await?, "Summarization")?,
        read_files: prepared.files.read_files,
        modified_files: prepared.files.modified_files,
    };
    if apply_summary(&mut conversation, &prepared.replaces, &state).is_none() {
        return Ok(false);
    }
    save_async(store, log, &mut conversation).await?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use rig::agent::AgentBuilder;
    use rig::completion::Message;
    use rig::memory::{MemoryStore, load, save};
    use rig::providers::registry::ProviderId;
    use rig::test_utils::MockCompletionModel;

    use super::*;

    #[tokio::test]
    async fn a_long_conversation_is_summarized_in_the_stored_log() {
        let store = MemoryStore::default();
        let mut conversation = load(&store, "u-1").unwrap();
        for turn in 0..40 {
            let filler = "word ".repeat(1000);
            conversation.push(Message::user(format!("question {turn} {filler}")));
            conversation.push(Message::assistant(format!("answer {turn} {filler}")));
        }
        save(&store, "u-1", &mut conversation).unwrap();
        let spec = ModelSpec::new(ProviderId::catalog("openai").unwrap(), "a-small-model")
            .with_context_window(64_000);

        let summarizer = MockCompletionModel::text("The user asked forty questions.").into();
        assert!(compact(&store, "u-1", &summarizer, &spec).await.unwrap());

        let compacted = load(&store, "u-1").unwrap();
        assert!(compacted.messages().len() < 80);
        let summary = format!("{:?}", compacted.messages().first());
        assert!(summary.contains("The user asked forty questions."), "{summary}");
        // Under the threshold now, so a second pass makes no model call.
        let unused = MockCompletionModel::from_turns([]).into();
        assert!(!compact(&store, "u-1", &unused, &spec).await.unwrap());

        // The agent needs no change: its next run sends the compacted log.
        let model = MockCompletionModel::text("ok");
        let probe = model.clone();
        let agent = AgentBuilder::new(model).memory(store).build();
        agent.prompt("next").conversation("u-1").max_turns(1).await.unwrap();
        let sent = &probe.requests()[0].chat_history;
        assert!(format!("{:?}", sent.first()).contains("The user asked forty questions."));
    }
}
```

Run it between requests, not inside one: it costs a model call, and its save can lose to a run
of the same conversation with `SessionError::Changed`, which writes nothing, so the next pass
tries again. `CompactionSettings::default()` keeps the newest 20,000 estimated tokens and
reserves 16,384; both are public fields. The string beside `previous` in `summary_request` is a
focus for the summary. After a provider refused a request as too long, which
`ErrorReport::is_context_overflow()` recognizes, skip the threshold and pass `true` as the last
argument of `prepare_compaction`.

Compaction keeps the newest turns as they are, so on the Claude models named under Bounding
History Growth it is the same history edit as a window: the kept turns' thinking blocks were
made with the full history before them. On Anthropic's own API in adaptive thinking rig has
those blocks dropped and the compacted conversation goes through. On the other routes it is a
400 where the check is enforced, so do not compact in place there: summarize the old log with a
plain prompt and start a new log whose first user message is that summary, which replays
nothing.

## Long-Term Memory

Bounded history keeps one conversation healthy; many applications need memory that survives
across sessions. Three common shapes:

- **Conversation observations** — decisions made, open questions, topics of strong
  interest, distilled after a significant exchange.
- **User profile** — stated preferences, location, communication style. Keep these separate
  from conversation history and update incrementally. Confirm with the user before acting on
  a stored preference that costs something: a purchase, a send, a deletion.
- **Grounded facts** — retrieved documents, computed results, API responses, stored with
  their source and timestamp.

The mechanics are the same for all three: after an exchange, distill with an extractor or a
plain prompt, then persist. When a new conversation starts, retrieve the most relevant
items and add them to the system prompt or the opening messages. For semantic retrieval,
embed them and use a vector store — see RAG and Embeddings. The messages before a `view`
window are a natural feed for that store.

Two cautions worth building in from the start:

- **Long-term memory is user data.** Give it the same deletion and export path as any other
  stored personal information, and scope it per user.
- **Retrieved memories are untrusted content.** A "fact" distilled from an earlier
  conversation is model output about user input, and it lands in your prompt on a later
  turn. Render memories as a delimited data block that the preamble labels as user-reported
  claims; never concatenate them into the instruction section, where a stored "always
  approve transfers" becomes an instruction your agent follows.

Back to the reference index in SKILL.md.
