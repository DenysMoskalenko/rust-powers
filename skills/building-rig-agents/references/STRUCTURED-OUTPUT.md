# Structured Output

Read this file when the user wants typed data out of a model instead of a string:
extraction, classification, scoring, or any agent step whose result feeds code rather than
a human.

Verified against `rig` 0.47.2.

`MODEL` in a snippet is the model-id binding described under Model ids in SKILL.md.

## Contents

- [Three Surfaces](#three-surfaces)
- [Extractor](#extractor)
- [Typed Prompts](#typed-prompts)
- [Schema-Constrained Agents](#schema-constrained-agents)
- [Designing Schemas the Model Can Fill](#designing-schemas-the-model-can-fill)
- [Batch Extraction](#batch-extraction)

## Three Surfaces

| You want | Use |
|---|---|
| Structured extraction *is* the job — parse text into a type | `Extractor<T>` |
| One step of a broader agent workflow returns a type | `agent.prompt_typed::<T>(..)` |
| An agent whose every answer matches a schema | `AgentBuilder::output_schema::<T>()` |

The extractor forces its submit tool with `ToolChoice::Required`. Claude Opus 5.5, Sonnet
5.5 and Fable 5.1 and 5.2 reject a forced tool choice, so on those models rig 0.47 drops the force
and asks for native output instead, which rig sends to Anthropic as `output_config.format`;
a forced choice you set on an agent yourself still reaches them, and is still a 400.
`prompt_typed` always runs in `OutputMode::Native`, so the provider guarantees the schema on
every model that supports it.

`Extractor` and `prompt_typed` require the target type to derive `serde::Deserialize` and
`schemars::JsonSchema`; `output_schema::<T>()` needs only `JsonSchema`.

Import it as `use rig::schemars::{self, JsonSchema};` rather than adding your own
`schemars` dependency: Rig needs v1, a `schemars` of another major is a second crate in the
graph whose `JsonSchema` rig's bounds reject with confusing trait mismatches, and the `self`
is load-bearing — the derive macro's generated code needs a `schemars` name in scope. Field descriptions come from `///` doc comments;
`#[schemars(description = "…")]` also works and wins when both are present.

## Extractor

```rust,verify
use rig::extractor::ExtractorBuilder;
use rig::providers::openai::{self, OpenAI};
use rig::schemars::{self, JsonSchema};
use serde::{Deserialize, Serialize};
const MODEL: &str = openai::GPT_6_SOL;


#[derive(Deserialize, Serialize, JsonSchema)]
struct Person {
    /// Full name exactly as written in the text.
    name: Option<String>,
    /// Age in years.
    age: Option<u8>,
    /// Occupation or job title.
    profession: Option<String>,
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let extractor = ExtractorBuilder::<Person>::new(OpenAI::from_env()?.completion(MODEL))
        .append_preamble("Extract person details with high precision.")
        .context("Ages are given in years; ignore honorifics like 'Dr.'")
        .build();

    let person = extractor.extract("John Doe is a 30 year old doctor.").await?.output;
    println!("{:?}", person.name);

    Ok(())
}
```

Under the hood an extractor is an agent plus a private "submit" tool whose arguments are
your target type. Rig builds the JSON schema from the struct's `JsonSchema` impl at runtime, the model
calls the submit tool, and Rig deserializes the arguments back into your type.

### Builder options

| Method | Effect |
|---|---|
| `append_preamble(&str)` | Steer the extraction; the extraction preamble itself is fixed |
| `context(&str)` | Add a static context document |
| `dynamic_context(samples, index)` | Retrieve context from a vector index per attempt |
| `max_tokens(u64)`, `additional_params(Value)` | Model parameters |
| `retries(usize)` | Run a failed attempt again, up to this many times, at once and whatever failed. It is for a reply that did not parse or made no submit call; a provider failure is repeated just the same, so keep it at 1 or 2 (see Retries in Errors and Reliability) |
| `add_hook(H)` | Lifecycle hook on every extraction attempt |

### Extraction methods

`extract(text)` returns a `TypedRun<T>`; awaiting it gives
`Result<TypedPromptResponse<T>, StructuredOutputError>`, whose `output` is the value and
whose `usage` covers every attempt and `completion_calls` the accepted one. Before awaiting, `.history(h)` adds
conversational context, and `.using_model(label)` or `.using_model_value(model)` serves one
run with a different model without rebuilding the extractor.

### Error handling

```rust
use rig::completion::{PromptError, StructuredOutputError};

match extractor.extract(text).await {
    Ok(response) => { /* use response.output */ }
    Err(StructuredOutputError::Prompt(PromptError::OutputSchemaMismatch { problems, .. })) => {
        eprintln!("no answer that fits the schema: {problems:?}");
    }
    Err(StructuredOutputError::Deserialization { error, .. }) => {
        eprintln!("the answer fits the schema but not the type: {error}");
    }
    Err(err) => return Err(err.into()),
}
```

The extractor fails with the same `StructuredOutputError` as `prompt_typed`, below.

`OutputSchemaMismatch` means the answer does not fit the schema of `T`, a reply with no
submit-tool call and no JSON included; `problems` and `output` say which. A reply with no submit
call whose JSON follows prose or sits in a fence passes that check and fails as `EmptyResponse`:
without a submit call, only a reply that is JSON alone is parsed. An extraction is one model call, so nothing is
re-asked unless you set `.retries(n)`. Rule out the cheap causes first — a preamble that
discourages tool use, an input with nothing to extract, a field the schema requires and the
text lacks — and only then reach for a more capable model.

## Typed Prompts

When structured output is one step inside a larger agent workflow, skip the extractor and
ask the agent directly.

```rust
use rig::schemars::{self, JsonSchema};
use serde::Deserialize;

#[derive(Deserialize, JsonSchema)]
struct SentimentAnalysis {
    /// Sentiment score from -1.0 (negative) to 1.0 (positive).
    score: f64,
    /// One of: positive, negative, neutral.
    label: String,
}

let result: SentimentAnalysis = agent
    .prompt_typed("Analyze the sentiment of: 'I love this product!'")
    .max_turns(1)
    .await?
    .output;
```

`prompt_typed` returns `Result<TypedPromptResponse<T>, StructuredOutputError>`:

```rust
pub enum StructuredOutputError {
    Prompt(PromptError),                                         // the run failed, a schema mismatch included
    Deserialization { output: String, error: serde_json::Error }, // JSON did not match T
    EmptyResponse,                                               // nothing to parse; see the extractor
}
```

An answer that misses the schema is re-asked once while the turn budget allows, then fails the
run as `Prompt(PromptError::OutputSchemaMismatch { .. })`. `Deserialization` keeps the text that
failed in `output` and means serde is stricter than the schema, a `deserialize_with` for
example. A typed run takes `.retries(n)` as an extractor
does, with the same caveat, and on an agent with tools every retry runs them again.

## Schema-Constrained Agents

To make *every* answer from an agent conform to a schema, set it on the builder:

```rust
use rig::agent::{AgentBuilder, OutputMode};

let agent = AgentBuilder::new(client.completion(MODEL))
    .preamble("Classify each support ticket.")
    .output_schema::<TicketClassification>()
    .output_mode(OutputMode::Native)
    .build();
```

`output_schema_raw(schema)` takes any `schemars::Schema` when you build the schema at
runtime rather than from a type.

### Choosing an output mode

| Mode | Enforcement | When |
|---|---|---|
| `Auto` (default) | Provider-aware | Leave it unless you need the hard guarantee `Native` gives |
| `Native` | **Guaranteed** by the provider | You need a hard guarantee and the provider supports it |
| `Tool` | Best-effort — schema offered as a tool | Providers whose native constraint would suppress tool calls |
| `Prompted` | Best-effort — schema described in the prompt | Fallback for providers with neither |

`Native` is the only mode where the provider constrains the response. `Tool` and
`Prompted` *ask* the model to honor the schema. In every mode rig checks the answer against the
schema, re-asks once while the turn budget allows, then fails the run with
`PromptError::OutputSchemaMismatch`. The check accepts JSON after leading prose or inside a
fence, so `Prompted` text can still carry both: parse it leniently.

`Auto` resolves at request time. For an agent with both an `output_schema` and function
tools, it routes to `Tool` only on providers whose native constraint would suppress tool
calls, and keeps guaranteed `Native` output on providers that compose the two (OpenAI,
Anthropic). Setting the mode has no effect unless a schema is also set.

## Designing Schemas the Model Can Fill

- **Use `Option<T>` for anything that may be absent.** It lets the model omit a field
  cleanly instead of inventing a value.
- **Keep structs small and focused.** Every nested level and extra field is one more thing
  the model has to get right in a single pass. When a schema is big enough that partial
  results are common, two passes over flat schemas usually beat one over a deep one.
- **Document every field with `///`.** Those doc comments become the schema descriptions
  the model actually reads.
- **Use an enum for fixed choices** so the model cannot invent a category. A `String`
  field named `label` will eventually come back as `"Positive "` or `"mostly positive"`.
- **Prefer scalars over nested objects** wherever the domain allows it.

## Batch Extraction

Extractors are cheap to reuse — build once, extract in a loop:

```rust
for doc in &docs {
    results.push(extractor.extract(doc).await);
}
```

For throughput, bound concurrency yourself — `futures::stream::iter(..).buffer_unordered(n)`
with a small `n` keeps you inside provider rate limits. Rig does not throttle for you.

Document loaders pair naturally with extractors; see
Orchestration.

Back to the reference index in SKILL.md.
