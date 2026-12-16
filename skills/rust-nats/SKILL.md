---
name: rust-nats
description: "Use when publishing or consuming NATS messages, or when events or background work must survive a restart — event bus, pub/sub or durable work queue on async-nats: subjects, request-reply, queue groups, JetStream streams and durable pull consumers, Nats-Msg-Id deduplication, ack, nak and term, dead-letter and poison messages, KV buckets, flaky NATS tests under nextest. Also for no responders, consumer deleted, timed out, MAX_DELIVERIES. Not for Redis caching (rust-redis), nor the readiness endpoint itself (axum-service)."
metadata:
  version: "0.4.0"
---

# NATS with async-nats

Assumes Rust 1.99 edition 2024, tokio 1, axum 0.8, async-nats 0.50 with default features,
NATS server 2.14 with JetStream, testcontainers-modules 0.15.

Names such as `AppError`, `test_app()`, `Valid<T>` and the Makefile targets come from the rust-scaffolding template. In a project built differently, use its own types, helpers and tooling, map outcomes onto its nearest existing error variant, and say so when none fits instead of adding one. Apply these rules to new code; when editing existing code, keep its public contract and tuned configuration and report differences instead of rewriting, unless asked. If `Cargo.lock` pins another major or minor version than the line above, follow the project and say which rules may not apply.

## Important

- A JetStream publish is two awaits: `.await?.await?`. One await sends and loses the rejection.
- The first `Err` item from `consumer.messages()` is terminal for that stream: log, back off,
  rebuild the consumer, loop. `?` kills the worker; `continue` hangs it.
- `AppError` gains no variant and no `From<MessagingError>`: map with `messaging_error` onto
  `Unavailable` (503), `BadRequest` (400) or `Other` (500).

## References

- `references/jetstream.md` — read when declaring a stream or choosing core versus JetStream:
  the three declaration calls, retention, `duplicate_window`, publish errors, KV and
  `watch_with_history`, object store.
- `references/consumers.md` — read when writing or debugging a worker: the pull config field by
  field, the pull batch against `ack_wait`, `messages()` versus `fetch()`, ack variants, a
  dependency outage, redelivery and the dead-letter stream, backpressure, what each `Err` item
  means, ordered and push consumers.
- `references/service-integration.md` — read when wiring NATS into the service: state and
  settings, publishing from handlers, `MessagingError` and `messaging_error`, the worker task
  with `dead_letter` and the outage hold, startup retry and bounded shutdown, the readiness
  check, `traceparent` and `messaging.*` spans, the easy-to-get-wrong table.
- `references/testing-nats.md` — read when setting up NATS tests: the container and its tag,
  the two races, prefix isolation, the harness, what is worth a test.

## Decide first

NATS is the message bus, not a cache (`rust-redis`). The legacy `nats` crate is deprecated;
`async-nats` is the only client.

```toml
async-nats = "0.50"   # jetstream, kv, object-store and service are default features
```

Pre-1.0, a breaking minor every few weeks: pin it. Rustls only. Subscriptions and
consumer streams are `Stream`s, driven with `tokio_stream::StreamExt`.

| Need | Use | Because |
|---|---|---|
| Fire-and-forget notification, RPC, fan-out | core `Client` | routed to whoever is subscribed now, then forgotten |
| Anything whose loss is a bug | JetStream stream + durable pull consumer | persisted, acked, redelivered |
| Flags, small config, last value per key | KV bucket with `watch_with_history` | the current value first, then every change |

## The core pattern

Publish durably, consume durably; the rest refines this block.

```rust,verify
//! A durable publish and the pull consumer that reads it.
use std::time::Duration;

use async_nats::jetstream::{
    AckKind, Context,
    consumer::{AckPolicy, pull},
    message::PublishMessage,
};
use tokio_stream::StreamExt as _;

/// `message_id` is the event's own id, minted once, so a retried publish is deduplicated.
pub async fn publish_order_placed(ctx: &Context, order_id: &str, event_id: &str) -> anyhow::Result<u64> {
    let message = PublishMessage::build().payload(br#"{"ok":true}"#.to_vec().into()).message_id(event_id);
    let ack = ctx
        .send_publish(format!("orders.placed.{order_id}"), message)
        .await? // sent
        .await?; // the stream wrote it: PublishAck { sequence, duplicate, .. }
    Ok(ack.sequence)
}

/// Returns at the first `Err` item; the caller's loop backs off, rebuilds the
/// consumer and calls again.
pub async fn consume_until_error(ctx: &Context) -> anyhow::Result<()> {
    let consumer = ctx
        .get_stream("ORDERS")
        .await?
        .get_or_create_consumer(
            "billing",
            pull::Config {
                durable_name: Some("billing".to_owned()),
                ack_policy: AckPolicy::Explicit,
                ack_wait: Duration::from_secs(30), // longer than the slowest handler
                max_deliver: 5,                    // bounds a poison message
                filter_subject: "orders.placed.*".to_owned(),
                max_ack_pending: 256, // unacked across every pod on this durable
                ..Default::default()
            },
        )
        .await?;
    let mut messages = consumer
        .stream()
        .max_messages_per_batch(16) // bare `messages()` pulls 200: see Consume
        .heartbeat(Duration::from_secs(15)) // off in this builder
        .messages()
        .await?;
    loop {
        let message = match messages.next().await {
            Some(Ok(message)) => message,
            Some(Err(err)) => return Err(err.into()),
            None => anyhow::bail!("message stream ended"),
        };
        // Handle, commit, ack. Poison: copy to `dlq.<subject>`, then `Term` —
        // alone, `Term` reaches no DLQ.
        if serde_json::from_slice::<serde_json::Value>(&message.payload).is_ok() {
            message.ack().await.map_err(|err| anyhow::anyhow!(err))?;
        } else {
            // Payload only; the worker's `dead_letter` adds headers and origin.
            let copy = PublishMessage::build().payload(message.payload.clone());
            message.context.send_publish(format!("dlq.{}", message.subject), copy).await?.await?;
            message.ack_with(AckKind::Term).await.map_err(|err| anyhow::anyhow!(err))?;
        }
    }
}
```

## Connect once, clone everywhere

`async_nats::Client` is a cheap `Clone` handle over one multiplexed connection; `jetstream::new`
wraps it synchronously, cannot fail, and spawns one acker task. Both live in `AppState` by value
(`nats: async_nats::Client`, `jetstream: jetstream::Context`) — never `Arc` them. One connection
per process.

Four `ConnectOptions` are not defaults and must be set: `.name("service")`,
`.request_timeout(Some(2 s))` (the default 10 s is the whole outbound-HTTP budget and bounds every
JetStream API call), `.retry_on_initial_connect()` (without it a NATS that boots second crash-loops
the pod) and `.event_callback(..)` to log `Connected`, `Disconnected`, `SlowConsumer`. The client
may start pending, so the worker, not `main`, declares the stream and retries until shutdown. Auth:
`.token(..)`, `with_credentials_file(..)`, `with_nkey(..)`.

## Subjects and publish

Subjects are dot-separated, lowercase, general to specific, the id last: `orders.placed.<order_id>`.
`*` matches one token, `>` matches the rest. A consumer filters on `orders.placed.*`; a metric
labels by the family `orders.placed` — an id in a label is unbounded cardinality.

Core `publish` returns once the bytes are queued locally; during an outage it still returns `Ok`
(buffered, blocking once 2048 pile up). Only `flush()` notices — at shutdown and in tests.

On `send_publish`, `message_id` sets `Nats-Msg-Id`; a repeat
inside the stream's `duplicate_window` (2 min default) returns the original sequence with
`duplicate: true`. During an outage the second await fails with `TimedOut` after the context
timeout (5 s), yet the buffered message goes out on reconnect. `jetstream::context::Publish` is deprecated since 0.44 and fails `-D warnings`.

An event that must match a database write goes through an outbox row committed with the write,
relayed by a worker (`sea-orm-postgres`).

Streams are declared by the service that owns the subjects: `get_or_create_stream`
returns an existing stream untouched, `create_stream` fails on a changed config (err 10058),
`create_or_update_stream` reconciles. A stream managed as infrastructure-as-code (NACK, Terraform)
is opened with `get_stream`. At a limit the default `DiscardPolicy::Old` drops the oldest
message: size a `Limits` stream so `max_age` outlasts the slowest consumer's lag.
`DiscardPolicy::New` refuses the publish (503) and fits only `WorkQueue` retention, where an ack
frees room: a full `Limits` stream would refuse every publish until `max_age` passes.

## Consume

`get_or_create_consumer` never reconciles; `create_consumer(config)` creates or updates in place,
cursor kept (`deliver_policy`, `ack_policy`, `replay_policy` and the durable name are among the
immutable fields: err 10012).

`consumer.messages()` is an endless stream for a long-lived worker, but it pulls 200 at a time
and `ack_wait` runs from the hand-over, not from the handler: against 30 s, a serial handler
slower than 100 ms lets the tail expire in the queue and burn `max_deliver`. A worker opens
`consumer.stream().max_messages_per_batch(n)` with `1.5 × n × slowest handler < ack_wait` (it
refills at half) and `.heartbeat(15 s)`, off in that builder.
`fetch().max_messages(n).expires(d).messages()` is one bounded batch for cron-shaped
work and tests. `messages()` yields a typed `MessagesError`; `fetch()`, `ack()`, `double_ack()`,
`ack_with()` and `info()` return `async_nats::Error`, a boxed `dyn Error` that needs
`.map_err(|err| anyhow::anyhow!(err))?`.

The handler maps a typed event to an `Outcome` — `Done`, `Retry(delay)`,
`Unavailable`, `Poison(reason)` — and the loop acks:

| Outcome | Call | Note |
|---|---|---|
| done | `ack()` after the commit | the handler is idempotent; `double_ack()` waits for the server's confirmation: fewer duplicates, never none |
| this message cannot be handled yet | `ack_with(AckKind::Nak(Some(delay)))` | the server retries; no retry loop in the handler |
| a dependency every message needs is down | drop the stream, hold the message with `AckKind::Progress`, retry it after a pause | a `Nak` per message burns `max_deliver` and dead-letters the backlog |
| poison, undecodable | copy to `dlq.<subject>`, then `ack_with(AckKind::Term)` | stops redelivery now |
| still working | `ack_with(AckKind::Progress)` | extends `ack_wait`; there is no `in_progress()` |

The copy carries the payload, the headers that are not `Nats-*`, the origin and its own
`Nats-Msg-Id`; a forwarded `Nats-Expected-Stream` makes the DLQ stream refuse it. `Term` alone
fires `MSG_TERMINATED`, not `MAX_DELIVERIES`. Past `max_deliver` the server fires
`$JS.EVENT.ADVISORY.CONSUMER.MAX_DELIVERIES.<stream>.<consumer>` on the next delivery attempt; one
stream capturing `dlq.orders.>` and that advisory is the DLQ, declared before the consumer.

Trouble arrives as `Err` items: after `ConsumerDeleted` the stream ends; after `NoResponders`
(consumer gone), `MissingHeartbeat` or `Pull` it stays pending; either way the outer loop
rebuilds. Only the shutdown signal (a `tokio::sync::watch`, one task per consumer) ends that loop.
After HTTP has drained: flip the watch, join, `flush()`, `drain()`, each under
`tokio::time::timeout`.

## Request-reply

`client.request(subject, payload)` uses the client-wide timeout; `send_request(subject,
Request::new().payload(..).timeout(Some(..)))` sets one per call. `no responders` comes back
immediately from a connected server; a disconnected client waits out the timeout and gets
`TimedOut`. The responder is a `queue_subscribe` loop that publishes to `message.reply` — there
is no `Message::respond`, and `reply` is `None` when the sender used `publish`.

## Errors

`PublishError`, `RequestError`, `SubscribeError` and JetStream's `PublishError` are
`Error<Kind>` structs: match on `err.kind()`, not on the error. One `MessagingError` enum wraps
the four with `#[from]`, and `fn messaging_error(MessagingError) -> AppError` maps it at the call
site (`.map_err(messaging_error)?`) onto the canonical variants — `AppError` itself is untouched:

| Kind | `AppError` | Meaning |
|---|---|---|
| `NoResponders`, `TimedOut`, `Send`, `StreamNotFound`, `BrokenPipe`, `MaxAckPending`; JetStream `Other` with a server capacity refusal as source (`ErrorCode::STREAM_STORE_FAILED`) | `Unavailable(String)` 503 | nothing subscribed, nothing captured the subject, the stream is full, or NATS is down — the string is logged, the body is constant |
| `MaxPayloadExceeded`, `InvalidSubject` on publish or request; JetStream `Other` with a `SubjectError` source | `BadRequest(String)` 400 | refused client-side before sending |
| `WrongLastSequence`, subscribe-side `InvalidSubject`, any other `Other` | `Other(anyhow::Error)` 500 | a wiring or programming error |

`TimedOut` is not 504: a disconnected client returns it too. No 502 — that is `axum-service`'s
`Http` variant for outbound HTTP.

## Readiness

`/health/ready`, its body and its status rule are `axum-service`'s. This skill may add one entry, `"messaging"`: `Health::Ok` when `client.connection_state()`
is `Connected` (local, no round trip), else `Health::Degraded` — optional, so the probe stays 200.
Adding it changes the body `tests/api/health.rs` asserts.

## Envelopes, idempotency, telemetry

One serde JSON struct per subject family with its own `event_id: Uuid`: the `Nats-Msg-Id` on
publish, and on the consumer side a unique column inserted first in the work's transaction, a
conflict skipping the work and being `Done` (`sea-orm-postgres`). A decode failure is `Poison`, never `Retry`.

`traceparent` rides in the message headers and spans follow the OTel `messaging.*` conventions:
`references/service-integration.md`. Propagator and exporter
belong to `axum-service`.

## Testing

Tests run against a real server: `TEST_NATS_URL` from compose or CI (`rust-tooling`'s
optional-services block), or a testcontainers NATS
started with `NatsServerCmd::default().with_jetstream()` and `.with_tag("2.14-alpine")` — the
module default is `2.10.14`. Reuse by name races under nextest (a Docker 409, then `expected INFO,
got nothing` for an early attacher); both retries are in the harness. Isolate with a per-test uuid
prefix on every subject, stream and bucket; wrap every wait in `tokio::time::timeout`. Handlers
are tested without a broker.

## Red Flags — STOP

| About to… | Rule |
|---|---|
| Consume work that must not be lost with a push or ephemeral consumer | A durable pull consumer with explicit ack; an ordered consumer suits a rebuildable read model |
| `ack()` before the transaction commits | A crash in between loses the message; ack after |
| Leave `max_deliver` unset | A poison message is redelivered forever; set it, capture the advisory |
| Reconcile a consumer with `delete_consumer` + create | Drops the cursor and every pending message; `create_consumer` updates in place |
| Map `TimedOut` to 502 or 504 | 503 `Unavailable`; a disconnected client times out too |
| `flush()` or `drain()` at shutdown without a timeout | `flush()` blocks while NATS is down; `tokio::time::timeout` around every shutdown wait |
| `watch(key)` to read a flag | Yields only changes after the call; `watch_with_history` (`get` then `watch` loses a change between the two) |
| Use Redis pub/sub for events | No persistence, acks or replay; NATS — caching stays in `rust-redis` |
