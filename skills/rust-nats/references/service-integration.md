# Wiring NATS into the service

- [State: the client is Clone](#state-the-client-is-clone)
- [Settings](#settings)
- [Publishing from a handler](#publishing-from-a-handler)
- [Mapping onto AppError](#mapping-onto-apperror)
- [The worker task](#the-worker-task)
- [Idempotent handlers](#idempotent-handlers)
- [Process wiring, startup retry and shutdown order](#process-wiring-startup-retry-and-shutdown-order)
- [Readiness](#readiness)
- [Telemetry](#telemetry)
- [Easy to get wrong](#easy-to-get-wrong)

## State: the client is Clone

`async_nats::Client` is a handle over one multiplexed connection with a background task reading
the socket; cloning it clones an `Arc` and a channel sender. `jetstream::Context` is the same
handle plus a prefix. Both go into `AppState` by value, never behind another `Arc`, and every task
that needs one clones it. One connection per process is the norm; a second one buys nothing.

```rust
#[derive(Clone)]
pub struct AppState {
    pub db: sea_orm::DatabaseConnection,
    // ...
    pub nats: async_nats::Client,
    pub jetstream: async_nats::jetstream::Context,
}
```

`AppState`, `build_router`, the health routes and `axum::serve` belong to `axum-service`; this
file adds the fields, the startup step and the shutdown step. The fields are an addition, not a
requirement: a worker that only consumes takes its `jetstream::Context` from `main` and touches
neither `AppState` nor `test_app()`. Only a handler that publishes needs them in state.

## Settings

A `MessagingSettings { url: String }` section beside the existing ones, read as
`APP__MESSAGING__URL`. Credentials never go in the URL: async-nats ignores `token@` and `user:pass@`
there and connects without them, so the server answers `AuthorizationViolation`. A server with auth
gets a second setting, such as `token: Option<SecretString>`. `connect` below takes only the
URL, so add the `ConnectOptions::token(..)` call there.

A server that requires TLS, by a `tls://` URL or in its own greeting, needs a rustls provider
installed first in `main`:

```rust
// `Err` means one is already installed.
let _ = async_nats::rustls::crypto::aws_lc_rs::default_provider().install_default();
```

Without it the connection panics in a background task: `connect()` still returns `Ok`, the client
stays `Pending` and every call on it fails. The module is there because reqwest turns on rustls's
`aws-lc-rs` feature; without reqwest, turn on async-nats's own.

Local default `nats://localhost:4222`; the compose service (`nats:2.15-alpine`
with `-js`) and the CI `services:` entry are in `rust-tooling`'s optional-services block.

`cargo deny check` fails with RUSTSEC-2026-0620 once async-nats is in the lock file: its `nkeys` 0.4
keeps curve25519-dalek on 4.x, and only 5.1 is patched. The bug is in the AVX-512 backend, which 4.x
compiles on nightly only, so waive the id in `deny.toml` with that reason, and drop the waiver once
an async-nats release moves to a newer `nkeys`.

## Publishing from a handler

Core `publish` returns once the bytes are queued on the local connection: a subscriber may not
exist, the server may not have them yet. JetStream `send_publish` returns the stream's ack after
the **second** await, and `message_id` makes a retry of the same event a no-op. Request-reply
gets a per-call timeout well inside the HTTP budget; the client default is 10 s, which is the
whole outbound-HTTP budget of `axum-service`.

```rust,verify
//! Publish, request, respond — and the one error type they share.
use std::time::Duration;

use async_nats::{
    HeaderMap, RequestErrorKind,
    jetstream::{self, Context, ErrorCode, message::PublishMessage},
};
use tokio_stream::StreamExt as _;

use crate::error::AppError;

/// Every NATS failure a handler can see. `AppError` gets no variant and no
/// `From` for it: a handler maps at the call site with `messaging_error`.
#[derive(Debug, thiserror::Error)]
pub enum MessagingError {
    /// Nobody is subscribed (`no responders`), or nobody answered in time
    /// (`timed out`: a slow responder, or NATS itself unreachable).
    #[error(transparent)]
    Request(#[from] async_nats::RequestError),
    /// The local connection did not accept the message.
    #[error(transparent)]
    Publish(#[from] async_nats::PublishError),
    #[error(transparent)]
    Subscribe(#[from] async_nats::SubscribeError),
    /// The stream refused the message or never acked it.
    #[error(transparent)]
    JetStream(#[from] async_nats::jetstream::context::PublishError),
}

/// Onto the canonical variants only. All four errors are `Error<Kind>`
/// structs: match on `kind()`, never on the error itself.
pub fn messaging_error(err: MessagingError) -> AppError {
    use async_nats::jetstream::context::PublishErrorKind as J;
    use async_nats::{PublishErrorKind as P, SubscribeErrorKind as S};
    // (refused client-side before sending, the bus is unreachable or silent);
    // anything else is a wiring or programming error.
    let (bad_input, unavailable) = match &err {
        MessagingError::Request(e) => (
            matches!(e.kind(), RequestErrorKind::InvalidSubject | RequestErrorKind::MaxPayloadExceeded),
            matches!(e.kind(), RequestErrorKind::NoResponders | RequestErrorKind::TimedOut),
        ),
        MessagingError::Publish(e) => (
            matches!(e.kind(), P::InvalidSubject | P::MaxPayloadExceeded),
            e.kind() == P::Send,
        ),
        MessagingError::Subscribe(e) => (false, e.kind() == S::Other),
        MessagingError::JetStream(e) => match e.kind() {
            J::MaxPayloadExceeded => (true, false),
            J::StreamNotFound | J::TimedOut | J::BrokenPipe | J::MaxAckPending => (false, true),
            J::WrongLastSequence | J::WrongLastMessageId => (false, false),
            J::Other => jetstream_other(e),
        },
    };
    if bad_input {
        // 400: rendered to the client, so a constant, not the error's display.
        AppError::BadRequest("message payload too large or subject invalid".to_owned())
    } else if unavailable {
        // 503 with a constant body; `no responders: ..` or `request timed out:
        // deadline has elapsed` reaches the log only.
        AppError::Unavailable(format!("nats: {err}"))
    } else {
        // 500: `WrongLastSequence`, an invalid queue name, any other `Other`.
        AppError::Other(err.into())
    }
}

/// `Other` is every `JetStream` publish failure the client has no kind for, and
/// the cause is its source. `(bad_input, unavailable)`, as above.
fn jetstream_other(err: &jetstream::context::PublishError) -> (bool, bool) {
    let Some(source) = std::error::Error::source(err) else {
        return (false, false);
    };
    // Refused before sending: an empty subject, or one with whitespace.
    if source.is::<async_nats::SubjectError>() {
        return (true, false);
    }
    // Refused by the server because it cannot store the message now. The first
    // is a stream at its limit under `DiscardPolicy::New` (`err 10077: maximum
    // messages exceeded`); the caller may retry, so it is a 503, not a 500.
    let refused = source.downcast_ref::<jetstream::Error>().is_some_and(|server| {
        matches!(
            server.error_code(),
            ErrorCode::STREAM_STORE_FAILED
                | ErrorCode::INSUFFICIENT_RESOURCES
                | ErrorCode::ACCOUNT_RESOURCES_EXCEEDED
                | ErrorCode::STREAM_TOO_MANY_REQUESTS
        )
    });
    (false, refused)
}

/// Core NATS, fire and forget. Success means "queued locally".
pub async fn notify(
    client: &async_nats::Client,
    subject: String,
    payload: Vec<u8>,
) -> Result<(), MessagingError> {
    let mut headers = HeaderMap::new();
    headers.insert("content-type", "application/json");
    client
        .publish_with_headers(subject, headers, payload.into())
        .await?;
    Ok(())
}

/// `JetStream`: durable once the second await returns. `message_id` is the
/// event's own id, minted when the event was created, so a retried publish
/// is deduplicated by the server.
pub async fn publish_durable(
    ctx: &Context,
    subject: String,
    message_id: &str,
    payload: Vec<u8>,
) -> Result<u64, MessagingError> {
    let ack = ctx
        .send_publish(
            subject,
            PublishMessage::build()
                .payload(payload.into())
                .message_id(message_id),
        )
        .await?
        .await?;
    Ok(ack.sequence)
}

/// Request-reply. `no responders` comes back at once when nothing is
/// subscribed and the server is connected; while disconnected the request
/// waits out the whole timeout and fails with `TimedOut`.
pub async fn ask_pricing(client: &async_nats::Client, sku: &str) -> Result<String, MessagingError> {
    let request = async_nats::Request::new()
        .payload(sku.to_owned().into())
        .timeout(Some(Duration::from_millis(500)));
    let response = client.send_request("pricing.quote", request).await?;
    Ok(String::from_utf8_lossy(&response.payload).into_owned())
}

/// The responder. There is no `Message::respond` in core NATS: publish to
/// `message.reply`, and skip a message without one (it came from `publish`,
/// not `request`). A queue group makes every replica share the load.
pub async fn respond_pricing(client: async_nats::Client) -> Result<(), MessagingError> {
    let mut requests = client
        .queue_subscribe("pricing.quote", "pricing".to_owned())
        .await?;
    while let Some(message) = requests.next().await {
        let Some(reply) = message.reply else {
            tracing::warn!("request without reply subject; dropping");
            continue;
        };
        client.publish(reply, "4200".into()).await?;
    }
    Ok(())
}

```

`flush()` is the only way to know the server received buffered core publishes. It belongs at
shutdown and before a test asserts, not after every message.

## Mapping onto AppError

`AppError` is `axum-service`'s and gains nothing here — no `Messaging` variant, no
`From<MessagingError>`. A handler writes `.map_err(messaging_error)?`, so every NATS failure is a
visible decision at the call site, and the mapping lands only on canonical variants:

| Kind | `AppError` | Why |
|---|---|---|
| `RequestErrorKind::NoResponders`, `TimedOut`; `PublishErrorKind::Send`; JetStream `StreamNotFound`, `TimedOut`, `BrokenPipe`, `MaxAckPending`; JetStream `Other` whose source is a server refusal for capacity (`ErrorCode::STREAM_STORE_FAILED`, `INSUFFICIENT_RESOURCES`, `ACCOUNT_RESOURCES_EXCEEDED`, `STREAM_TOO_MANY_REQUESTS`); `SubscribeErrorKind::Other` | `Unavailable(String)` — 503, body `service unavailable`, the string logged | nothing is subscribed, no stream captures the subject, the stream is full or the server out of resources, or the socket is gone; the client may retry later |
| `MaxPayloadExceeded` (core or JetStream); core `InvalidSubject`; JetStream `Other` whose source is a `SubjectError` | `BadRequest(String)` — 400 | refused client-side before anything was sent |
| `WrongLastSequence`, `WrongLastMessageId`, subscribe-side `InvalidSubject`/`InvalidQueueName`, any other `Other` | `Other(anyhow::Error)` — 500 | a failed optimistic-concurrency expectation or a wiring error: subscribe subjects are never client input |

JetStream's `PublishErrorKind` has no `InvalidSubject` and no kind for a server refusal: both
arrive as `Other`, and `std::error::Error::source` is what tells them apart — a `SubjectError`, or
the server's `jetstream::Error` with its `error_code()`. A stream at its limit under
`DiscardPolicy::New` answers `ErrorCode::STREAM_STORE_FAILED` (10077), and without the source
check that backpressure reaches the client as a 500.

`TimedOut` is deliberately not 504: a disconnected client returns it too, so it does not mean "a
responder exists and is slow". Nothing maps to 502; that status is the `Http` variant for outbound
HTTP and stays there.

A `TimedOut` publish has an unknown outcome: the client keeps it buffered and sends it after the
reconnect, so a caller that retries its 503 publishes twice. When the caller may retry, derive
`event_id` from something the retry repeats, such as its `Idempotency-Key`, or write an outbox row
instead. An event that announces a database write always takes the outbox: the row stays committed
when this publish fails, and nothing sends the event later.

```rust
// In a handler: the map is the only place NATS meets HTTP.
let sequence = publish_durable(&state.jetstream, subject, &event.event_id.to_string(), body)
    .await
    .map_err(messaging_error)?;
```

## The worker task

The consumer runs as one tokio task per durable consumer, owned by `main`, stopped through a
`tokio::sync::watch` channel. A handler takes the pool and a typed event and returns an `Outcome`;
the loop does the acking, so a handler is tested with a struct literal and no broker.

Three decisions in the block are the ones a worker gets wrong. `open` sizes the pull batch
against `ACK_WAIT` instead of taking the 200 of bare `messages()`. `Outcome::Unavailable` is not
`Retry`: when a dependency every message needs is down the loop stops pulling and holds one
message, where a `Nak` per message would burn `max_deliver` on the whole backlog. And
`dead_letter` is the single poison path, with the copy's headers built by `dlq_headers`.

```rust,verify,test
//! The consumer task: typed envelope, handler per subject, shutdown by watch.
use std::time::Duration;

use async_nats::{
    HeaderMap,
    jetstream::{
        self, AckKind, Message,
        consumer::{AckPolicy, PullConsumer, pull},
        message::PublishMessage,
        stream,
    },
};
use sea_orm::{ConnectionTrait as _, DatabaseConnection, DbErr, raw_sql};
use tokio::{
    sync::watch,
    time::{Instant, timeout},
};
use tokio_stream::StreamExt as _;
use uuid::Uuid;

const ACK_WAIT: Duration = Duration::from_secs(30);
/// One pull request. The server starts a message's `ack_wait` when it hands
/// the message over, and the stream asks for the next batch when half of this
/// one is left, so up to 1.5 batches wait behind a serial handler: keep
/// `1.5 × PULL_BATCH × slowest handler` under `ACK_WAIT` (24 × 1 s here).
/// Bare `consumer.messages()` pulls 200.
const PULL_BATCH: usize = 16;
const FIRST_PAUSE: Duration = Duration::from_secs(1);
/// A stream that stayed open this long had recovered, so the failure that
/// ends it is a new one: the pause starts again from `FIRST_PAUSE` instead of
/// staying at the cap for the life of the process.
const HEALTHY: Duration = Duration::from_secs(60);

/// One envelope type per subject family. `event_id` is the `Nats-Msg-Id` on
/// publish and the unique key on the consumer side.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct OrderPlaced {
    pub event_id: Uuid,
    pub order_id: Uuid,
    pub total_cents: i64,
    pub occurred_at: chrono::DateTime<chrono::Utc>,
}

impl OrderPlaced {
    /// General to specific, lowercase, the id last: a consumer filters with
    /// `orders.placed.*`, a metric labels by the family `orders.placed`.
    pub fn subject(&self) -> String {
        format!("orders.placed.{}", self.order_id)
    }
}

/// What a handler decided. The loop acks; the handler never sees NATS.
#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    Done,
    /// This message cannot be handled yet and the next one can: redeliver it
    /// after this delay. Every redelivery counts toward `max_deliver`.
    Retry(Duration),
    /// A dependency every message needs is down (Postgres, a provider). The
    /// loop stops pulling and holds this message until it goes through; a
    /// `Retry` here would burn `max_deliver` on the whole backlog.
    Unavailable,
    /// Permanent: stop redelivery, the message is poison.
    Poison(String),
}

pub async fn handle_order_placed(db: &DatabaseConnection, event: &OrderPlaced) -> Outcome {
    if event.total_cents < 0 {
        return Outcome::Poison("negative total".to_owned());
    }
    match record_order(db, event).await {
        Ok(()) => Outcome::Done,
        Err(err) => {
            tracing::warn!(%err, event_id = %event.event_id, "order not recorded");
            outcome_of(&err)
        }
    }
}

/// Without a connection every other message would fail the same way.
fn outcome_of(err: &DbErr) -> Outcome {
    match err {
        DbErr::ConnectionAcquire(_) | DbErr::Conn(_) => Outcome::Unavailable,
        _ => Outcome::Retry(Duration::from_secs(30)),
    }
}

/// The work; the table is an example. Its `event_id` is unique, so a second
/// delivery writes nothing and is `Done`. Work of several statements is one
/// transaction that inserts `event_id` first and stops when
/// `rows_affected()` is 0 (`sea-orm-postgres`).
async fn record_order(db: &DatabaseConnection, event: &OrderPlaced) -> Result<(), DbErr> {
    let (event_id, order_id, total_cents) = (event.event_id, event.order_id, event.total_cents);
    db.execute_raw(raw_sql!(
        Postgres,
        r#"INSERT INTO "placed_order" ("event_id", "order_id", "total_cents")
           VALUES ({event_id}, {order_id}, {total_cents}) ON CONFLICT ("event_id") DO NOTHING"#
    ))
    .await?;
    Ok(())
}

/// Handler per subject family. A decode failure is poison, never a retry:
/// the bytes will not parse better the fifth time.
pub async fn dispatch(db: &DatabaseConnection, message: &Message) -> Outcome {
    let subject = message.subject.as_str();
    if subject.starts_with("orders.placed.") {
        return match serde_json::from_slice::<OrderPlaced>(&message.payload) {
            Ok(event) => handle_order_placed(db, &event).await,
            Err(err) => Outcome::Poison(format!("undecodable OrderPlaced: {err}")),
        };
    }
    Outcome::Poison(format!("no handler for {subject}"))
}

/// Runs until `stop` flips to true or its sender is dropped. An error from
/// the message stream is not a reason to return: the consumer is rebuilt
/// after a pause and the loop continues, or the process would keep serving
/// HTTP with a dead worker.
pub async fn run(
    ctx: jetstream::Context,
    db: DatabaseConnection,
    durable: String,
    mut stop: watch::Receiver<bool>,
) {
    let mut backoff = FIRST_PAUSE;
    while !*stop.borrow() {
        let opened = Instant::now();
        // `Ok` only on shutdown: the watch changed or its sender was dropped,
        // and a dropped sender never flips the flag the `while` reads.
        let Err(err) = consume(&ctx, &db, &durable, &mut stop).await else { break };
        if opened.elapsed() > HEALTHY {
            backoff = FIRST_PAUSE;
        }
        tracing::error!(%err, ?backoff, "consumer stopped; reopening");
        // The pause ends early on shutdown: a plain `sleep` would hold the
        // join for up to 30 s. `Ok` means the watch changed or was dropped.
        if timeout(backoff, stop.changed()).await.is_ok() {
            break;
        }
        backoff = (backoff * 2).min(Duration::from_secs(30));
    }
    warn_if_orphaned(&stop);
}

/// Nobody can stop the worker any more, so nobody meant it to end: a stop
/// sender dropped by mistake, such as a discarded `start(..)` result.
fn warn_if_orphaned(stop: &watch::Receiver<bool>) {
    if !*stop.borrow() {
        tracing::error!("stop sender dropped; worker exiting");
    }
}

/// Bare `consumer.messages()` is this builder with a batch of 200 and the
/// heartbeat on. The builder itself starts with the heartbeat off, and without
/// one a silent server never becomes a `MissingHeartbeat` item.
async fn open(consumer: &PullConsumer) -> anyhow::Result<pull::Stream> {
    Ok(consumer
        .stream()
        .max_messages_per_batch(PULL_BATCH)
        .heartbeat(Duration::from_secs(15))
        .messages()
        .await?)
}

async fn consume(
    ctx: &jetstream::Context,
    db: &DatabaseConnection,
    durable: &str,
    stop: &mut watch::Receiver<bool>,
) -> anyhow::Result<()> {
    // Raced against `stop`: while NATS is down this waits out a request timeout.
    let consumer = tokio::select! {
        biased;
        _ = stop.changed() => return Ok(()),
        result = ensure_consumer(ctx, durable) => result?,
    };
    let mut messages = open(&consumer).await?;
    loop {
        let next = tokio::select! {
            biased;
            _ = stop.changed() => return Ok(()),
            next = messages.next() => next,
        };
        let message = match next {
            Some(Ok(message)) => message,
            // After `ConsumerDeleted` the stream ends; after `NoResponders`,
            // `MissingHeartbeat` or `Pull` it stays pending; either way `run`
            // rebuilds the consumer.
            Some(Err(err)) => return Err(err.into()),
            None => anyhow::bail!("message stream ended"),
        };
        let outcome = dispatch(db, &message).await;
        if outcome != Outcome::Unavailable {
            settle_or_log(&message, outcome).await;
            continue;
        }
        // Dropping the stream is what stops the pulls: one that is merely
        // not polled keeps asking the server for more.
        drop(messages);
        let Some(settled) = wait_out(db, &message, stop).await else {
            return Ok(());
        };
        // Before the stream is reopened: a reopen that fails must not leave
        // finished work unacked.
        settle_or_log(&message, settled).await;
        messages = open(&consumer).await?;
    }
}

async fn settle_or_log(message: &Message, outcome: Outcome) {
    if let Err(err) = settle(message, outcome).await {
        tracing::error!(%err, "ack failed; the message will be redelivered");
    }
}

/// A dependency is down: run the handler on this one message again after each
/// pause until it stops answering `Unavailable`. `Progress` resets the
/// message's `ack_wait` without counting a delivery, so the pause plus one
/// handler run, the pool's `acquire_timeout` included, stays below `ACK_WAIT`.
/// `None` on shutdown: the message stays unacked and comes back.
async fn wait_out(
    db: &DatabaseConnection,
    message: &Message,
    stop: &mut watch::Receiver<bool>,
) -> Option<Outcome> {
    let mut pause = FIRST_PAUSE;
    loop {
        let lease = message.ack_with(AckKind::Progress).await;
        tracing::warn!(?pause, lease_extended = lease.is_ok(), "dependency down; not pulling");
        if timeout(pause, stop.changed()).await.is_ok() {
            return None;
        }
        match dispatch(db, message).await {
            Outcome::Unavailable => pause = (pause * 2).min(ACK_WAIT / 2),
            outcome => return Some(outcome),
        }
    }
}

/// The only place that acks, after the handler's work is committed. `ack()`
/// returns once the ack is queued on the connection; if it is lost the message
/// comes back after `ACK_WAIT` and the idempotent handler absorbs it.
async fn settle(message: &Message, outcome: Outcome) -> Result<(), async_nats::Error> {
    match outcome {
        Outcome::Done => message.ack().await,
        Outcome::Retry(delay) => message.ack_with(AckKind::Nak(Some(delay))).await,
        // `consume` holds the message through the outage; nothing to ack.
        Outcome::Unavailable => Ok(()),
        Outcome::Poison(reason) => {
            tracing::warn!(%reason, subject = %message.subject, "dead-lettering message");
            dead_letter(message, &reason).await
        }
    }
}

/// The one poison path: a durable copy on `dlq.<subject>` first, then `Term`.
/// A crash in between redelivers the message, and the second copy carries the
/// same `Nats-Msg-Id`, so the dead-letter stream stores one; the reverse order
/// loses the message. `Term` alone fires only a `MSG_TERMINATED` advisory,
/// which the dead-letter stream does not capture.
async fn dead_letter(message: &Message, reason: &str) -> Result<(), async_nats::Error> {
    let origin = message.info()?;
    let mut headers = dlq_headers(message.headers.as_ref(), reason);
    headers.insert("Dlq-Stream", origin.stream);
    headers.insert("Dlq-Consumer", origin.consumer);
    headers.insert("Dlq-Sequence", origin.stream_sequence.to_string());
    let id = format!(
        "dlq.{}.{}.{}",
        origin.stream, origin.consumer, origin.stream_sequence
    );
    // `headers` first: it replaces the map `message_id` writes into.
    let copy = PublishMessage::build()
        .payload(message.payload.clone())
        .headers(headers)
        .message_id(id);
    message
        .context
        .send_publish(format!("dlq.{}", message.subject), copy)
        .await?
        .await?;
    message.ack_with(AckKind::Term).await
}

/// The copy's headers: the original's, minus `Nats-*`, plus the reason. A
/// `Nats-*` header is an instruction to the stream that stored the original
/// and acts again on the copy: `Nats-Expected-Stream` makes the dead-letter
/// stream refuse it, and the original's `Nats-Msg-Id` makes a second
/// consumer's copy of the same event a silent duplicate.
fn dlq_headers(original: Option<&HeaderMap>, reason: &str) -> HeaderMap {
    let mut headers = HeaderMap::new();
    for (name, values) in original.into_iter().flat_map(HeaderMap::iter) {
        let text: &str = name.as_ref();
        if text.starts_with("Nats-") {
            continue;
        }
        for value in values {
            headers.append(name.clone(), value.clone());
        }
    }
    headers.insert("Dlq-Reason", reason);
    headers
}

async fn ensure_consumer(ctx: &jetstream::Context, durable: &str) -> anyhow::Result<PullConsumer> {
    // The dead-letter stream comes first: without it every copy fails with `no
    // stream found for given subject` and the poison burns `max_deliver`.
    ctx.get_or_create_stream(stream::Config {
        name: "ORDERS_DLQ".to_owned(),
        subjects: vec![
            "dlq.orders.>".to_owned(),
            "$JS.EVENT.ADVISORY.CONSUMER.MAX_DELIVERIES.ORDERS.>".to_owned(),
        ],
        ..Default::default()
    })
    .await?;
    let stream = ctx
        .get_or_create_stream(stream::Config {
            name: "ORDERS".to_owned(),
            subjects: vec!["orders.>".to_owned()],
            // Unset, every acked message stays on disk forever.
            max_age: Duration::from_hours(24 * 7),
            max_messages: 1_000_000,
            duplicate_window: Duration::from_secs(120),
            ..Default::default()
        })
        .await?;
    Ok(stream
        .get_or_create_consumer(
            durable,
            pull::Config {
                durable_name: Some(durable.to_owned()),
                ack_policy: AckPolicy::Explicit,
                ack_wait: ACK_WAIT,
                max_deliver: 5,
                filter_subject: "orders.placed.*".to_owned(),
                max_ack_pending: 256,
                ..Default::default()
            },
        )
        .await?)
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use async_nats::{HeaderMap, HeaderValue, jetstream};
    use sea_orm::{ConnectOptions, Database, DatabaseConnection, DbErr};
    use testcontainers::{ImageExt, runners::AsyncRunner};
    use testcontainers_modules::nats::{Nats, NatsServerCmd};
    use tokio::{
        net::TcpListener,
        sync::watch,
        time::{sleep, timeout},
    };
    use uuid::Uuid;

    use super::{dlq_headers, run};

    async fn no_database() -> Result<DatabaseConnection, DbErr> {
        let mut options = ConnectOptions::new("postgres://localhost/unused");
        options.connect_lazy(true);
        Database::connect(options).await
    }

    #[tokio::test]
    async fn shutdown_interrupts_a_worker_waiting_for_the_broker() -> anyhow::Result<()> {
        // Accepts the connection and never speaks NATS, so every call hangs.
        let silent = TcpListener::bind("127.0.0.1:0").await?;
        let client = async_nats::ConnectOptions::new()
            .retry_on_initial_connect()
            .connect(format!("nats://{}", silent.local_addr()?))
            .await?;
        let (stop, stopped) = watch::channel(false);
        let worker = run(jetstream::new(client), no_database().await?, "w".to_owned(), stopped);
        let worker = tokio::spawn(worker);
        sleep(Duration::from_millis(100)).await; // into the first JetStream call

        stop.send_replace(true);
        timeout(Duration::from_secs(5), worker).await??;
        Ok(())
    }

    #[tokio::test]
    async fn poison_lands_in_the_dead_letter_stream() -> anyhow::Result<()> {
        // Its own server, not `TEST_NATS_URL`: `run` uses fixed stream names.
        let nats = Nats::default().with_cmd(&NatsServerCmd::default().with_jetstream());
        let container = nats.with_tag("2.15-alpine").start().await?;
        let port = container.get_host_port_ipv4(4222).await?;
        let url = format!("nats://{}:{port}", container.get_host().await?);
        let ctx = jetstream::new(async_nats::connect(url).await?);
        let (stop, stopped) = watch::channel(false);
        let worker = run(ctx.clone(), no_database().await?, "orders-worker".to_owned(), stopped);
        let worker = tokio::spawn(worker);

        let subject = format!("orders.placed.{}", Uuid::now_v7());
        let copy = timeout(Duration::from_secs(10), async {
            // Refused until the worker has declared the stream.
            while ctx.publish(subject.clone(), "not json".into()).await?.await.is_err() {
                sleep(Duration::from_millis(50)).await;
            }
            let dlq = ctx.get_stream("ORDERS_DLQ").await?;
            loop {
                if let Ok(copy) = dlq.get_last_raw_message_by_subject(&format!("dlq.{subject}")).await {
                    return anyhow::Ok(copy);
                }
                sleep(Duration::from_millis(50)).await;
            }
        })
        .await??;
        assert_eq!(copy.payload.as_ref(), b"not json");

        stop.send_replace(true);
        timeout(Duration::from_secs(5), worker).await??;
        Ok(())
    }

    #[test]
    fn the_copy_keeps_trace_headers_and_drops_stream_instructions() {
        let mut original = HeaderMap::new();
        original.insert("traceparent", "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01");
        original.insert("Nats-Msg-Id", "event-1");
        original.insert("Nats-Expected-Stream", "ORDERS");

        let copy = dlq_headers(Some(&original), "bad json\nat line 2");

        assert!(copy.get("traceparent").is_some());
        assert!(copy.get("Nats-Msg-Id").is_none());
        assert!(copy.get("Nats-Expected-Stream").is_none());
        assert_eq!(
            copy.get("Dlq-Reason").map(HeaderValue::as_str),
            Some("bad json at line 2")
        );
    }
}
```

Per-message concurrency is `tokio::spawn` behind a `Semaphore` with the `Message` moved into
the task; it gives up ordering, so partition by `filter_subject` and run one task per partition
where order matters.

## Idempotent handlers

`Nats-Msg-Id` deduplicates the *publish* inside `duplicate_window`. A consumer that did the work
and crashed before the ack sees the message again, and so does one whose ack never reached the
server, `double_ack` included.
The handler is therefore idempotent by construction: the event id is a unique column, its insert
runs first in the work's transaction, and a conflict (`rows_affected() == 0`, or a 23505 after a
rollback) skips the work and is `Outcome::Done`. Ack after the commit.
The Postgres side is `sea-orm-postgres`.

## Process wiring, startup retry and shutdown order

`main` calls `start` after settings, telemetry and the pool, clones `messaging.bus` into
`AppState`, runs `axum::serve(..).with_graceful_shutdown(..)` (that call, the router and the
readiness route are `axum-service`'s), and calls `messaging.shutdown()` once it returns. `start`
awaits no JetStream call: the worker declares the streams and opens the consumer, so HTTP serves
reads while NATS is down and a publish answers 503 until the stream exists.

```rust
let messaging = messaging::start(&settings.messaging.url, |ctx, stop| {
    worker::run(ctx, db.clone(), "orders-worker".to_owned(), stop) // "The worker task" above
})
.await?;
```

A service that only publishes passes a task that just declares the stream, with the same retry.

```rust,verify,test
//! One client, one `JetStream` context, one worker task, and a shutdown whose
//! every wait is bounded.
use std::time::Duration;

use async_nats::{
    ConnectOptions, Event,
    connection::State,
    jetstream,
};
use tokio::{sync::watch, time::timeout};

use crate::api::health::Health;

/// What `AppState` gains. Cheap handles over the one connection.
#[derive(Clone)]
pub struct Bus {
    pub nats: async_nats::Client,
    pub jetstream: jetstream::Context,
}

/// Everything `main` holds: the state fields and the handle that ends the worker.
pub struct Messaging {
    pub bus: Bus,
    stop: watch::Sender<bool>,
    worker: tokio::task::JoinHandle<()>,
}

/// The four settings that are not defaults and must be set.
pub async fn connect(url: &str) -> Result<async_nats::Client, async_nats::ConnectError> {
    ConnectOptions::new()
        // Shows in `nats server report connections`; unset is "unnamed".
        .name("orders-api")
        // The default 10 s is the whole outbound-HTTP budget. This also bounds
        // every JetStream management call: stream info, consumer create.
        .request_timeout(Some(Duration::from_secs(2)))
        // Off by default: without it a NATS that boots second crash-loops the
        // pod. With it `connect()` returns `Ok` while still `Pending` and the
        // socket comes up in the background, so the first JetStream call may
        // time out: the worker retries it.
        .retry_on_initial_connect()
        // Reconnects are infinite by default; this is where they get logged.
        .event_callback(|event| async move {
            match event {
                Event::Connected => tracing::info!("nats connected"),
                Event::Disconnected => tracing::warn!("nats disconnected"),
                Event::SlowConsumer(sid) => tracing::warn!(sid, "nats slow consumer"),
                other => tracing::info!(%other, "nats event"),
            }
        })
        .connect(url)
        .await
}

/// The `"messaging"` entry for `axum-service`'s readiness `checks` map: the
/// client's cached view, no round trip. NATS is optional, so a lost connection
/// is `Degraded` (the probe stays 200), never `Unavailable`.
pub fn readiness(client: &async_nats::Client) -> Health {
    match client.connection_state() {
        State::Connected => Health::Ok,
        _ => Health::Degraded,
    }
}

/// `worker` gets the context and the stop signal. Nothing here awaits a
/// `JetStream` call: NATS may be down, and HTTP has to come up anyway.
pub async fn start<F>(
    nats_url: &str,
    worker: impl FnOnce(jetstream::Context, watch::Receiver<bool>) -> F,
) -> anyhow::Result<Messaging>
where
    F: Future<Output = ()> + Send + 'static,
{
    let client = connect(nats_url).await?;
    let jetstream = jetstream::new(client.clone());
    let (stop, stopped) = watch::channel(false);
    let worker = tokio::spawn(worker(jetstream.clone(), stopped));
    Ok(Messaging {
        bus: Bus {
            nats: client,
            jetstream,
        },
        stop,
        worker,
    })
}

impl Messaging {
    /// Runs after HTTP has drained. Every wait is bounded and none of them
    /// aborts the rest: a worker that will not stop is abandoned, `flush()`
    /// blocks for as long as NATS is down (still pending after 12 s when
    /// measured), and `drain()` returns before draining ends and leaves the
    /// client unusable, so it is last.
    pub async fn shutdown(self) {
        self.stop.send_replace(true);
        bounded("worker join", Duration::from_secs(10), self.worker).await;
        bounded("flush", Duration::from_secs(2), self.bus.nats.flush()).await;
        bounded("drain", Duration::from_secs(2), self.bus.nats.drain()).await;
    }
}

/// One shutdown step: logged, never propagated, never unbounded.
async fn bounded<E: std::fmt::Display>(
    step: &str,
    limit: Duration,
    fut: impl Future<Output = Result<(), E>>,
) {
    let failure = match timeout(limit, fut).await {
        Ok(Ok(())) => return,
        Ok(Err(err)) => err.to_string(),
        Err(_) => format!("did not finish within {limit:?}"),
    };
    tracing::warn!(step, %failure, "shutdown step failed");
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use tokio::{net::TcpListener, time::timeout};

    use super::{readiness, start};
    use crate::api::health::Health;

    #[tokio::test]
    async fn starts_degraded_while_the_broker_is_down() -> anyhow::Result<()> {
        // Accepts the connection and never speaks NATS, so the client stays pending.
        let silent = TcpListener::bind("127.0.0.1:0").await?;
        let url = format!("nats://{}", silent.local_addr()?);

        let start = start(&url, |_ctx, mut stop| async move {
            let _ = stop.changed().await;
        });
        let messaging = timeout(Duration::from_secs(5), start).await??;
        assert_eq!(readiness(&messaging.bus.nats), Health::Degraded);

        messaging.stop.send_replace(true);
        timeout(Duration::from_secs(5), messaging.worker).await??;
        Ok(())
    }
}
```

The service's real order is: HTTP drained → worker stopped → `flush` → `drain` → exporter
flushed → pool closed. The last two are `axum-service`'s, and so is the deadline on the first
(`SHUTDOWN_TIMEOUT`, 35 s in the scaffold); the three waits here add up to 14 s after it, and the
orchestrator's grace period has to cover the sum. A worker that returns early skips
nothing: `flush` and `drain` still run, each under its own timeout. The messages the worker had
pulled and not reached, up to 1.5 batches, are redelivered after `ack_wait`.

## Readiness

`GET /health/ready`, its body `{ "status", "checks": { "<name>": .. } }` and the rule that only a
required dependency turns the probe into a 503 are `axum-service`'s. This skill may add one entry
to the `checks` map: `"messaging"`, from `readiness(&state.nats)` above — optional, and only once
the client is in `AppState`. Adding it changes the `/health/ready` body, which `tests/api/health.rs`
asserts verbatim, so that test changes in the same commit: `test_app()` takes its client from
`messaging::connect("nats://127.0.0.1:1")`, which needs no broker and reads `degraded`. The entry reads
`client.connection_state()` — local, synchronous, no round trip — because a probe that does a round
trip turns a NATS hiccup into every replica leaving rotation at once. With
`retry_on_initial_connect()` the state is `Pending` until the socket is up, so a pod that started
before NATS reports `"messaging": "degraded"` instead of crashing, and stays in rotation: a
service that can still serve reads and fire-and-forget notifications is degraded, not down. Only
a service that cannot do useful work without the bus promotes the entry to `Unavailable`, and
that is a deliberate per-service decision written next to the check.

## Telemetry

The producer span wraps the publish and injects the current context into the NATS headers, so a
`traceparent` rides with the message exactly as it does with an HTTP request. The consumer span
extracts it and sets it as parent, and the collector shows the HTTP request that placed the order
and the worker that processed it as one trace. Field names follow the OTel messaging semantic
conventions so NATS spans group with everything else's: the span name is
`{messaging.operation.name} {messaging.destination.template}` — `publish orders.placed.{order_id}`
— because a span name must be low-cardinality and the concrete subject carries an id;
`messaging.destination.name` holds the concrete subject and `messaging.operation.type` the
semconv category (`send`, `process`).

`global::set_text_map_propagator(TraceContextPropagator::new())` must already have run in the
telemetry init — the same line the HTTP side needs. The default global propagator is a no-op
that injects nothing and warns about nothing.

```rust,verify
//! Trace context through NATS headers, the message spans, and counters.
use opentelemetry::{
    Context,
    propagation::{Extractor, Injector},
};
use tracing::{Instrument as _, Span};
use tracing_opentelemetry::OpenTelemetrySpanExt as _;

pub struct HeaderInjector<'a>(pub &'a mut async_nats::HeaderMap);

impl Injector for HeaderInjector<'_> {
    fn set(&mut self, key: &str, value: String) {
        self.0.insert(key, value.as_str());
    }
}

pub struct HeaderExtractor<'a>(pub &'a async_nats::HeaderMap);

impl Extractor for HeaderExtractor<'_> {
    fn get(&self, key: &str) -> Option<&str> {
        self.0.get(key).map(async_nats::HeaderValue::as_str)
    }

    fn keys(&self) -> Vec<&str> {
        self.0.iter().map(|(name, _)| name.as_ref()).collect()
    }
}

/// Writes `traceparent` (and `tracestate`) for the current span.
pub fn inject_current(headers: &mut async_nats::HeaderMap) {
    let cx = Span::current().context();
    opentelemetry::global::get_text_map_propagator(|propagator| {
        propagator.inject_context(&cx, &mut HeaderInjector(headers));
    });
}

/// `template` is the subject family with its placeholder, `orders.placed.{order_id}`:
/// it names the span, so it must be low-cardinality; the concrete subject is a field.
pub fn producer_span(template: &'static str, subject: &str) -> Span {
    tracing::info_span!(
        "nats publish",
        otel.kind = "producer",
        otel.name = %format!("publish {template}"),
        messaging.system = "nats",
        messaging.operation.name = "publish",
        messaging.operation.type = "send",
        messaging.destination.template = template,
        messaging.destination.name = %subject,
    )
}

/// Parented to the producer's trace when the message carries one. The worker
/// knows its `filter_subject`, so it knows the template.
pub fn consumer_span(template: &'static str, message: &async_nats::Message) -> Span {
    let span = tracing::info_span!(
        "nats consume",
        otel.kind = "consumer",
        otel.name = %format!("process {template}"),
        messaging.system = "nats",
        messaging.operation.name = "process",
        messaging.operation.type = "process",
        messaging.destination.template = template,
        messaging.destination.name = %message.subject,
        messaging.message.body.size = message.payload.len(),
    );
    if let Some(headers) = message.headers.as_ref() {
        let parent: Context = opentelemetry::global::get_text_map_propagator(|propagator| {
            propagator.extract(&HeaderExtractor(headers))
        });
        // `set_parent` returns a `Result` in tracing-opentelemetry 0.33 and
        // `unused_must_use = "deny"` rejects a bare call.
        if let Err(err) = span.set_parent(parent) {
            tracing::debug!(%err, "no usable trace context on message");
        }
    }
    span
}

/// Inject *inside* the producer span, or the headers carry the caller's
/// context instead of the publish span's.
pub async fn publish_traced(
    client: &async_nats::Client,
    subject: String,
    payload: Vec<u8>,
) -> Result<(), async_nats::PublishError> {
    let span = producer_span("orders.placed.{order_id}", &subject);
    async {
        let mut headers = async_nats::HeaderMap::new();
        inject_current(&mut headers);
        client
            .publish_with_headers(subject, headers, payload.into())
            .await?;
        // Label by subject family, never by the full subject: an id in the
        // subject is unbounded cardinality.
        metrics::counter!("nats_messages_published_total", "family" => "orders.placed")
            .increment(1);
        Ok(())
    }
    .instrument(span)
    .await
}

/// The consumer side: one span per message, counters after the ack.
pub async fn process_traced(message: &async_nats::jetstream::Message) {
    let span = consumer_span("orders.placed.{order_id}", message);
    async {
        let started = std::time::Instant::now();
        if let Err(err) = message.ack().await {
            tracing::error!(%err, "ack failed");
        }
        metrics::counter!("nats_messages_consumed_total", "family" => "orders.placed").increment(1);
        metrics::histogram!("nats_message_handle_seconds", "family" => "orders.placed")
            .record(started.elapsed().as_secs_f64());
    }
    .instrument(span)
    .await;
}

```

Spans carry the subject and the payload size, never the payload: it is user data at info level.
Counters: `nats_messages_published_total`, `nats_messages_consumed_total`, plus a handle-time
histogram, all labelled by subject family.

## Easy to get wrong

Only the calls whose name does not give them away; the rest reads as it is spelled.

| Need | async-nats |
|---|---|
| connection lifecycle callbacks | one `event_callback(\|event\| async move { .. })` |
| retry the first connect | `.retry_on_initial_connect()` — off by default |
| reply to a request | `client.publish(msg.reply.unwrap(), data)` — there is no `respond` |
| publish with a dedup id | `js.send_publish(subj, PublishMessage::build().message_id(id)).await?.await?` |
| size the pull batch | `consumer.stream().max_messages_per_batch(n).heartbeat(d).messages()` — bare `messages()` pulls 200, and this builder starts with the heartbeat off |
| ack and wait for the server's confirmation, or nak with a delay | `double_ack()`, `ack_with(AckKind::Nak(Some(5s)))` |
| read the server's code from a refused publish | `std::error::Error::source(&err)` downcast to `jetstream::Error`, then `error_code()` — the kind is `Other` |
| extend the ack deadline | `ack_with(AckKind::Progress)` — there is no `in_progress()` |
| expose a micro service | `client.service_builder()` with `ServiceExt` imported |
