# Locks, rate limits and idempotency

- [A lease is not a mutex](#a-lease-is-not-a-mutex)
- [The lease](#the-lease)
- [required without a cache module](#required-without-a-cache-module)
- [Rate limiting](#rate-limiting)
- [Who gets limited, and what happens when Redis is down](#who-gets-limited-and-what-happens-when-redis-is-down)
- [Idempotency keys](#idempotency-keys)
- [Token blacklist](#token-blacklist)

Leases, idempotency keys and revoked tokens are coordination state, not cache: an evicted lease
key means two holders, an evicted idempotency marker a duplicate payment, an evicted revocation a
stolen token that works again. They live on a Redis with `maxmemory-policy noeviction` (the
server default). Every other policy evicts them: all of these keys carry TTLs, so the
`volatile-*` policies take them as readily as `allkeys-*`, and `volatile-lru` is what most managed
services ship as their default. When a write is refused with `OOM`, that is an outage to surface,
not a miss to swallow.

Limiter buckets are the exception in this file. Their number is the client's to choose (one per
address, per key, per route), so on a `noeviction` instance a caller who rotates addresses fills
memory until every lease and idempotency write fails with `OOM`. They go on the cache instance
that evicts, where an evicted bucket is one caller's limit reset early. A limiter that must not
reset (the fail-closed kind below) is coordination state again, and is sized for it.

## A lease is not a mutex

`SET key token NX PX ttl` gives at most one holder *probably*, never at most one holder
*certainly*: a garbage-collection pause or a network stall longer than the TTL means two holders
and no way for either to notice. That is fine for suppressing duplicate work - one cron runner, one
cache refill, one webhook consumer - and not fine for anything that breaks when it runs twice. Work
whose effect is a write to this Postgres database takes an advisory lock inside that transaction
instead (`sea-orm-postgres`). A lease fits everything else — an outbound call, a file, work spanning
services or outliving one transaction — and only suppresses duplicates, so that effect must itself
be idempotent.

Releasing with a plain `DEL` is the classic bug: if the holder stalled past the TTL, the key now
belongs to somebody else and `DEL` frees *their* lock. Compare the token and delete in one Lua
script, where the server's single-threaded execution guarantees nothing slips in between. (Redis
8.4 has this natively as `del_ex(key, ValueComparison::ifeq(token))` - `DELEX key IFEQ token`.
Redis 7.x and Valkey do not have `DELEX`, and a managed service may be either, so the script is
what runs everywhere.)

## The lease

```rust,verify
//! src/lock.rs - a best-effort mutual-exclusion lease.

use std::{sync::LazyLock, time::Duration};

use redis::{AsyncCommands, ExistenceCheck, SetExpiry, SetOptions, aio::ConnectionManager};
use uuid::Uuid;

/// `GET` then `DEL` in one round trip: nothing can run between the compare and
/// the delete, so a lease that expired and was retaken is never freed by its
/// previous holder.
static RELEASE: LazyLock<redis::Script> = LazyLock::new(|| {
    redis::Script::new(
        r"if redis.call('GET', KEYS[1]) == ARGV[1] then
              return redis.call('DEL', KEYS[1])
          else
              return 0
          end",
    )
});

/// Extend only if still ours, for the same reason.
static RENEW: LazyLock<redis::Script> = LazyLock::new(|| {
    redis::Script::new(
        r"if redis.call('GET', KEYS[1]) == ARGV[1] then
              return redis.call('PEXPIRE', KEYS[1], ARGV[2])
          else
              return 0
          end",
    )
});

const LEASE_TTL: Duration = Duration::from_mins(10);

#[derive(Debug)]
pub struct Lease {
    key: String,
    token: String,
    conn: ConnectionManager,
}

/// `Ok(None)` means somebody else holds it. Contention is an outcome, not an error.
#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "SET"))]
pub async fn acquire(
    conn: &ConnectionManager,
    key: impl Into<String>,
    ttl: Duration,
) -> Result<Option<Lease>, redis::RedisError> {
    let key = key.into();
    let token = Uuid::now_v7().to_string();
    let options = SetOptions::default()
        .conditional_set(ExistenceCheck::NX)
        .with_expiration(SetExpiry::PX(
            u64::try_from(ttl.as_millis()).unwrap_or(u64::MAX),
        ));
    // Redis replies +OK or Null, so `Option<String>` is the honest return type.
    let set: Option<String> = conn.clone().set_options(&key, &token, options).await?;
    Ok(set.map(|_| Lease {
        key,
        token,
        conn: conn.clone(),
    }))
}

impl Lease {
    #[must_use]
    pub fn key(&self) -> &str {
        &self.key
    }

    /// `true` if this call released it, `false` if the lease had already expired
    /// and been taken by somebody else - which means the work ran twice and is
    /// worth a log line.
    ///
    /// Releasing is explicit because `Drop` cannot await: there is no RAII
    /// version, so release on both the success and the error path.
    #[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "EVALSHA"))]
    pub async fn release(mut self) -> Result<bool, redis::RedisError> {
        let deleted: i64 = RELEASE
            .key(&self.key)
            .arg(&self.token)
            .invoke_async(&mut self.conn)
            .await?;
        Ok(deleted == 1)
    }

    #[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "EVALSHA"))]
    pub async fn renew(&mut self, ttl: Duration) -> Result<bool, redis::RedisError> {
        let ttl_ms = u64::try_from(ttl.as_millis()).unwrap_or(u64::MAX);
        let ok: i64 = RENEW
            .key(&self.key)
            .arg(&self.token)
            .arg(ttl_ms)
            .invoke_async(&mut self.conn)
            .await?;
        Ok(ok == 1)
    }

    /// For the end of a `with_lease` body: the work is done and nothing about
    /// the release can undo it, so a failed release is a warning, never an
    /// error - an error would make the caller retry the body, the exact
    /// duplicate the lease exists to prevent. The key expires on its own.
    pub async fn release_or_warn(self) {
        let outcome = self.release().await;
        if !matches!(outcome, Ok(true)) {
            // `Ok(false)`: expired and retaken, the work may have run twice.
            // `Err`: Redis unreachable after the work; the key expires anyway.
            tracing::warn!(?outcome, "lease not released cleanly");
        }
    }
}

/// Runs `body` only if the lease is free, and releases it afterwards whatever
/// `body` returned: a failed run gives the lease up so the next scheduled run,
/// on any replica, retries — holding it until the TTL would only delay that.
/// `Ok(None)` means somebody else is already doing the work. `body` is handed
/// the lease so that work longer than one TTL can `renew` it between steps.
pub async fn with_lease<T>(
    conn: &ConnectionManager,
    key: impl Into<String>,
    ttl: Duration,
    body: impl AsyncFnOnce(&mut Lease) -> T,
) -> Result<Option<T>, redis::RedisError> {
    let Some(mut lease) = acquire(conn, key, ttl).await? else {
        return Ok(None);
    };
    let out = body(&mut lease).await;
    lease.release_or_warn().await;
    Ok(Some(out))
}

/// A scheduled job: every way of not getting the lease means "not this run",
/// logged and counted, never a crash and never a `?` out of the job. The
/// `enabled` kill switch in `RedisSettings` is the cache's; a lease ignores it,
/// because "disabled" would mean every replica runs the job.
pub async fn nightly_reindex(conn: &ConnectionManager) {
    let lease = with_lease(conn, "app:v1:lock:reindex", LEASE_TTL, reindex).await;
    let reason = match lease {
        Ok(Some(result)) => return report(result),
        Ok(None) => "another replica holds the lease".to_owned(),
        Err(err) => {
            metrics::counter!("lock_errors_total").increment(1);
            format!("lock unreachable: {err}")
        }
    };
    // Info, never an error: contention is the normal case with several replicas.
    tracing::info!(%reason, "reindex skipped");
}

/// The body ran and the lease is already released, so a failure is the next
/// scheduled run's to retry.
fn report(result: anyhow::Result<()>) {
    if let Err(err) = result {
        tracing::error!(%err, "reindex failed; the next run retries");
    }
}

/// The work itself, in bounded steps; a stand-in here. Each step is shorter
/// than `LEASE_TTL` and renews before the next one. `false` from `renew` means
/// the lease expired and another replica may hold it: stop, do not carry on.
async fn reindex(lease: &mut Lease) -> anyhow::Result<()> {
    for _step in 0..3 {
        anyhow::ensure!(lease.renew(LEASE_TTL).await?, "lease lost mid-run");
    }
    Ok(())
}
```

Size the TTL above the worst-case runtime of one step, not the average, and `renew` between steps
rather than taking a TTL of an hour: a lease held by a crashed process is unavailable until it
expires. `with_lease` hands the body the lease for that; a body that never renews must finish
inside the one TTL.

Who called decides what an acquire failure means. A job skips the run — contention is the normal
case with several replicas, and an unreachable Redis is one missed run, not an outage — and the
scheduler's next tick retries. A body that failed is released, not held: the lease suppresses
*concurrent* duplicates, and the retry the next tick gives is the recovery. Only a *request* that
genuinely cannot proceed without the lease maps its acquire error with `required(e, "lock")` —
a 503 when Redis is unreachable — never with `?`.

## required without a cache module

`required` and `is_unavailable` are generic Redis error classification, not cache logic; they sit
in `cache.rs` because that is where most services first need them. A lock-only or limiter-only
service has no `cache.rs`, so give them their own file and let every Redis module import from it
(`src/redis_errors.rs`, not `src/redis/errors.rs`: a module named `redis` makes every
`use redis::..` in `lib.rs` ambiguous, E0659):

```rust,verify
//! `src/redis_errors.rs` - shared by `cache.rs`, `lock.rs`, `ratelimit.rs`, `idempotency.rs`.
use redis::RetryMethod;

use crate::error::AppError;

/// Not answering, or answering "not now": `LOADING`, `MASTERDOWN`, `TRYAGAIN`,
/// `CLUSTERDOWN`, and `READONLY` from a primary demoted in a failover. Those
/// are replies, so the four predicates miss them; `retry_method()` is the
/// crate's own classification of them.
#[must_use]
pub fn is_unavailable(e: &redis::RedisError) -> bool {
    e.is_timeout()
        || e.is_connection_dropped()
        || e.is_connection_refusal()
        || e.is_io_error()
        || matches!(
            e.retry_method(),
            RetryMethod::WaitAndRetry | RetryMethod::RefreshSlotsAndRetry
        )
}

/// For the few commands whose failure a request cannot survive - a lease that
/// must be held, an idempotency claim, a token-revocation check. Explicit, never
/// `#[from]`: a blanket `From<RedisError>` would make every `?` on a Redis call
/// a 500.
#[must_use]
pub fn required(e: redis::RedisError, dependency: &str) -> AppError {
    if is_unavailable(&e) {
        AppError::Unavailable(dependency.to_owned()) // 503; the name reaches the log only
    } else {
        AppError::Other(e.into()) // 500: WRONGTYPE, NOSCRIPT, a parse failure - a bug
    }
}
```

## Rate limiting

Two algorithms, and the choice is about state, not accuracy:

| | Fixed window | Sliding window |
|---|---|---|
| State per caller | one integer | one sorted-set member per request in the window |
| Round trips | one pipeline | one script |
| Worst case | 2x the limit across a boundary (measured: 10 of "5 per second" in 100 ms) | exact |
| Use when | the limit is a fairness guard | the limit is a contract with a paying customer |

```rust,verify,test
//! src/ratelimit.rs - both limiters plus the axum layer that applies one.

use std::{
    net::{IpAddr, SocketAddr},
    sync::{Arc, LazyLock},
    time::Duration,
};

use axum::{
    RequestExt,
    extract::{ConnectInfo, FromRef, FromRequestParts, Request, State},
    middleware::Next,
    response::Response,
};
use redis::aio::ConnectionManager;

use crate::clock::Clock;
use crate::error::AppError;

#[derive(Debug, Clone, Copy)]
pub struct Decision {
    pub allowed: bool,
    pub remaining: i64,
    pub retry_after: Duration,
}

/// `INCR` then `EXPIRE`, pipelined and atomic. The `EXPIRE` runs on every call
/// because that is cheaper than a round trip to learn whether the key is new,
/// and it cannot extend the window: the bucket is part of the key. `now_secs`
/// comes from the injected `Clock`, so a test can sit on a window boundary.
#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "INCR"))]
pub async fn fixed_window(
    conn: &ConnectionManager,
    key: &str,
    limit: i64,
    window: Duration,
    now_secs: u64,
) -> Result<Decision, redis::RedisError> {
    let secs = window.as_secs().max(1);
    let bucket = format!("{key}:{}", now_secs / secs);
    let mut conn = conn.clone();
    let (count,): (i64,) = redis::pipe()
        .atomic()
        .incr(&bucket, 1)
        .expire(&bucket, i64::try_from(secs).unwrap_or(i64::MAX))
        .ignore()
        .query_async(&mut conn)
        .await?;
    Ok(Decision {
        allowed: count <= limit,
        remaining: (limit - count).max(0),
        retry_after: Duration::from_secs(secs - (now_secs % secs)),
    })
}

/// Trim, count, maybe add - all inside one script, which is what makes this
/// read-modify-write safe without `WATCH`. The clock is the server's (`TIME`),
/// so replicas with skewed clocks share one window; the refusal reports when the
/// oldest member leaves the window rather than a whole window. A limit of zero
/// refuses with an empty set, so there is no oldest member to read: without
/// that branch the script fails on `nil` arithmetic and the layer fails open.
static SLIDING: LazyLock<redis::Script> = LazyLock::new(|| {
    redis::Script::new(
        r"local t      = redis.call('TIME')
          local now    = t[1] * 1000 + math.floor(t[2] / 1000)
          local window = tonumber(ARGV[1])
          local limit  = tonumber(ARGV[2])
          redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - window)
          local used = redis.call('ZCARD', KEYS[1])
          if used < limit then
              redis.call('ZADD', KEYS[1], now, ARGV[3])
              redis.call('PEXPIRE', KEYS[1], window)
              return {limit - used - 1, 0}
          end
          local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
          if not oldest[2] then
              return {-1, window}
          end
          return {-1, oldest[2] + window - now}",
    )
});

#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "EVALSHA"))]
pub async fn sliding_window(
    conn: &ConnectionManager,
    key: &str,
    limit: i64,
    window: Duration,
) -> Result<Decision, redis::RedisError> {
    let mut conn = conn.clone();
    let (remaining, retry_ms): (i64, i64) = SLIDING
        .key(key)
        .arg(i64::try_from(window.as_millis()).unwrap_or(i64::MAX))
        .arg(limit)
        .arg(uuid::Uuid::now_v7().to_string())
        .invoke_async(&mut conn)
        .await?;
    Ok(Decision {
        allowed: remaining >= 0,
        remaining: remaining.max(0),
        retry_after: Duration::from_millis(u64::try_from(retry_ms).unwrap_or(0)),
    })
}

/// The layer's own state; `FromRef<AppState>` is the two-line impl that lets
/// the layer pull it out of the router state.
#[derive(Clone)]
pub struct Limiter {
    pub conn: ConnectionManager,
    pub limit: i64,
    pub window: Duration,
    /// The same `Arc<dyn Clock>` as `AppState.clock`; never `SystemTime::now()`.
    pub clock: Arc<dyn Clock>,
    /// How many `X-Forwarded-For` entries your own infrastructure appends in
    /// front of the service: 0 when clients connect directly, 1 behind one
    /// ingress, 2 behind Google Cloud's HTTP(S) load balancer, which appends the
    /// client and itself. A layer-4 load balancer appends nothing. A setting,
    /// never read from the request.
    pub trusted_proxies: usize,
}

/// The unauthenticated caller's address. It is the `trusted_proxies`-th
/// `X-Forwarded-For` entry, the outermost one your infrastructure appended,
/// counted from the right across every header line: every entry to its left was
/// written by the client, and skipping a line the client made unreadable would
/// shift the count onto one of those. With no proxy, or a hop that is missing or
/// does not parse, it is the TCP peer. Sound only while those proxies are the one
/// way into the service.
fn client_address(request: &Request, trusted_proxies: usize) -> Option<IpAddr> {
    let peer = request
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ConnectInfo(peer)| peer.ip());
    if trusted_proxies == 0 {
        return peer;
    }
    request
        .headers()
        .get_all("x-forwarded-for")
        .iter()
        .rev()
        .flat_map(|line| line.as_bytes().rsplit(|&byte| byte == b','))
        .nth(trusted_proxies - 1)
        .and_then(parse_hop)
        .or(peer)
}

/// One bucket per IPv4 address and per IPv6 /64: a host is usually handed a
/// whole /64 and could take a fresh address, and a fresh bucket, per request.
fn address_key(address: IpAddr) -> String {
    match address.to_canonical() {
        IpAddr::V4(v4) => v4.to_string(),
        IpAddr::V6(v6) => {
            let [a, b, c, d, ..] = v6.segments();
            format!("{a:x}:{b:x}:{c:x}:{d:x}::/64")
        }
    }
}

/// `203.0.113.7`, `2001:db8::1`, or either with a port: the port a proxy may add
/// changes per connection and must not hand the caller a fresh bucket.
fn parse_hop(hop: &[u8]) -> Option<IpAddr> {
    let hop = std::str::from_utf8(hop).ok()?.trim();
    hop.parse::<IpAddr>()
        .ok()
        .or_else(|| hop.parse::<SocketAddr>().ok().map(|addr| addr.ip()))
}

/// Applied with `from_fn_with_state(state.clone(), rate_limit::<AppState, AuthUser>)`
/// in the rate-limit slot that `axum-service`'s middleware reference defines
/// (it also has `main.rs` serve with `into_make_service_with_connect_info`, which
/// is what makes `ConnectInfo` exist here). `U` is the authenticated identity -
/// `axum-service`'s `AuthUser`, with
/// `impl AsRef<str> for AuthUser { fn as_ref(&self) -> &str { &self.0.sub } }`.
/// A request that does not carry a valid token is limited by its client address
/// instead, the one unauthenticated identity the client cannot choose; the
/// handler's own `AuthUser` argument still answers 401. What it counts belongs
/// here; where it sits does not.
pub async fn rate_limit<S, U>(
    State(state): State<S>,
    mut request: Request,
    next: Next,
) -> Result<Response, AppError>
where
    S: Clone + Send + Sync + 'static,
    Limiter: FromRef<S>,
    U: FromRequestParts<S> + AsRef<str> + 'static,
{
    let limiter = Limiter::from_ref(&state);
    let caller = match request.extract_parts_with_state::<U, S>(&state).await {
        Ok(user) => format!("user:{}", user.as_ref()),
        // Without `into_make_service_with_connect_info` in `main.rs` every
        // unauthenticated request fails loudly here rather than sharing one bucket.
        Err(_) => match client_address(&request, limiter.trusted_proxies) {
            Some(address) => format!("ip:{}", address_key(address)),
            None => {
                return Err(AppError::Other(anyhow::anyhow!(
                    "rate_limit: no ConnectInfo; serve with into_make_service_with_connect_info"
                )));
            }
        },
    };
    let key = format!("app:v1:ratelimit:{caller}");
    let now_secs = u64::try_from(limiter.clock.now().timestamp()).unwrap_or(0);
    match fixed_window(&limiter.conn, &key, limiter.limit, limiter.window, now_secs).await {
        Ok(decision) if decision.allowed => Ok(next.run(request).await),
        Ok(decision) => Err(AppError::TooManyRequests {
            retry_after_secs: Some(
                u64::try_from(decision.retry_after.as_millis().div_ceil(1_000)).unwrap_or(u64::MAX),
            ),
        }),
        Err(e) => {
            // Fail open, and count it: Redis being down must not take the API
            // down. A limiter that guards something which cannot absorb the
            // traffic (a paid upstream, a login form) fails closed instead:
            // `Err(required(e, "rate limiter"))`, a 503 with a constant body.
            metrics::counter!("ratelimit_errors_total").increment(1);
            tracing::warn!(error = %e, "rate limiter unavailable, failing open");
            Ok(next.run(request).await)
        }
    }
}

#[cfg(test)]
mod tests {
    use std::net::{IpAddr, SocketAddr};

    use axum::{
        body::Body,
        extract::{ConnectInfo, Request},
        http::{HeaderValue, header::InvalidHeaderValue},
    };

    use super::{address_key, client_address};

    const PEER: [u8; 4] = [10, 0, 0, 9];
    const CLIENT: [u8; 4] = [203, 0, 113, 7];

    /// One `X-Forwarded-For` line per element, arriving from `PEER`.
    fn request(lines: &[&[u8]]) -> Result<Request, InvalidHeaderValue> {
        let mut request = Request::new(Body::empty());
        for line in lines {
            request
                .headers_mut()
                .append("x-forwarded-for", HeaderValue::from_bytes(line)?);
        }
        request
            .extensions_mut()
            .insert(ConnectInfo(SocketAddr::from((PEER, 443))));
        Ok(request)
    }

    #[test]
    fn an_unreadable_line_does_not_hide_the_ingress_entry() -> Result<(), InvalidHeaderValue> {
        // Two client lines; the ingress appended its entry to the second, in place.
        let request = request(&[b"6.6.6.6", b"\xff, 203.0.113.7"])?;
        assert_eq!(client_address(&request, 1), Some(IpAddr::from(CLIENT)));
        Ok(())
    }

    #[test]
    fn a_port_does_not_rotate_the_bucket() -> Result<(), InvalidHeaderValue> {
        let request = request(&[b"6.6.6.6, 203.0.113.7:51234"])?;
        assert_eq!(client_address(&request, 1), Some(IpAddr::from(CLIENT)));
        Ok(())
    }

    #[test]
    fn an_ipv6_host_gets_one_bucket_per_64() {
        let one: IpAddr = [0x2001, 0xdb8, 1, 2, 0, 0, 0, 1].into();
        let other: IpAddr = [0x2001, 0xdb8, 1, 2, 9, 9, 9, 9].into();
        assert_eq!(address_key(one), address_key(other));
        let mapped: IpAddr = std::net::Ipv4Addr::from(CLIENT).to_ipv6_mapped().into();
        assert_eq!(address_key(mapped), "203.0.113.7");
    }

    #[test]
    fn an_entry_that_does_not_parse_falls_back_to_the_peer() -> Result<(), InvalidHeaderValue> {
        let request = request(&[b"6.6.6.6, unknown"])?;
        assert_eq!(client_address(&request, 1), Some(IpAddr::from(PEER)));
        Ok(())
    }
}
```

## Who gets limited, and what happens when Redis is down

The key names the caller, and the caller has to be something the client cannot pick. An
authenticated subject (`AuthUser` above) is the right unit; the client address is the fallback for
public routes. Behind any ingress the `ConnectInfo` peer is the proxy, so keying on it puts every
anonymous caller in one bucket. The client address is then the `X-Forwarded-For` entry your own
ingress appended: the Nth from the right, where N is how many entries your infrastructure appends
(one per ingress, two behind Google Cloud's load balancer, none for a layer-4 balancer), never one
further left, which the client wrote. IPv6 callers are limited per /64. `client_address` above takes `trusted_proxies` from
the setting, not from the request; it counts every header line, readable or not, drops a port
from the chosen entry, and falls back to the peer when that entry does not parse. It holds only
while those proxies are the one way in: a pod the client can reach directly lets it write the
whole header. Two things never become the key: an unverified header such as `x-api-key`, which an
attacker rotates to get a fresh bucket and which then sits in plain text in every `SCAN`,
`MONITOR` and `SLOWLOG` output; and a shared `anonymous` bucket, where one client exhausts the
limit for every other unauthenticated caller. A per-route limit is the same key with the route
appended.

The layer above fails open on a Redis error, counted in `ratelimit_errors_total` so the outage is
visible even though no request sees it. That is right for a fairness limiter. Fail closed - a 503
through `required` - only where the limit protects something that genuinely cannot absorb the
traffic: an outbound paid API, a login endpoint. Decide per limiter and write the decision in a
comment, because the code looks the same either way.

## Idempotency keys

For a create, the idempotency key is the unique index: the duplicate insert fails with 23505 and
`AppError` already maps that to 409 - see `axum-service`. What follows is for a side effect with
no natural key (a payment, an outbound call). The HTTP contract is `axum-service`'s: the
`Idempotency-Key` header, the request fingerprint, and what a replay, a reused key and a retry
during the first attempt answer. This file is the storage behind it, and `Claim` below has one
variant per answer.

The claim and the check have to be one command, or two concurrent retries both believe they are
first. `SET key marker NX EX ttl` is that command, with a *short* TTL: a claim never followed by a
`store` (the pod restarted mid-request) would otherwise block the key for the whole replay window.
The result then gets its own 24 h `EX`. Store the fingerprint and the response, never the body: it
is user data and can be large.

Short means the request timeout plus a margin: 45 s over the scaffold's 30 s `REQUEST_TIMEOUT`.
At the timeout the handler is cancelled in the middle of the effect, the client is answered 503
and retries at once. A claim that ended in that same instant would hand the retry a fresh claim
while the provider is still finishing the first call; with the margin the retry is answered 409
and comes back later.

What this buys and what it does not. Redis dedups concurrent retries and replays the stored
response; it does not make the effect atomic with the record of it. A crash between the effect and
`store`, or a handler slower than the claim's TTL, lets the claim expire, and the next retry runs
the effect again. The effect must therefore be safe to repeat, or the provider must deduplicate it: send
`provider_key`, derived from the verified caller, a fixed operation name and the client's key, on
every attempt. Forwarding the raw header is not enough: your customers share one merchant account
at the provider, so two of them sending `Idempotency-Key: 1` collide there.
When the effect is a database write, do not use this at all - write the idempotency row in the
same transaction as the write, which is `sea-orm-postgres`'s.

On a live service, changing how the provider key is derived turns a retry that spans the deploy
into a second payment. Close the endpoint for the clients' retry window, and never run old and new
pods together.

Two failures have their own rule, and `complete` below applies both. An effect that fails gives
the claim back (`release`): without it every retry is answered 409 until the TTL although no
attempt is running. A `store` that fails after the effect succeeded is logged and counted, and the
request still answers with the success: a 503 there reports a completed charge as a failure.
`store` and `release` compare the claim's marker first, and a fresh `owner` makes every attempt's
marker unique: an attempt that outlived its claim must not replace or free the claim of the retry
that followed it.

```toml
sha2 = "0.11"   # add when needed; already in the lock file through sqlx-postgres, so nothing new compiles
```

```rust,verify,test
//! src/idempotency.rs - storage for the `Idempotency-Key` contract.

use std::{fmt::Write as _, sync::LazyLock, time::Duration};

use axum::{
    Json,
    http::StatusCode,
    response::{IntoResponse, Response},
};
use redis::{AsyncCommands, ExistenceCheck, SetExpiry, SetOptions, aio::ConnectionManager};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use uuid::Uuid;
use validator::{ValidationError, ValidationErrors};

use crate::config::REQUEST_TIMEOUT;
use crate::error::AppError;

/// How long a claim without a `store` blocks retries: the request timeout plus
/// a margin, so the retry that follows a timed-out attempt is answered 409
/// instead of starting a second run beside it.
pub const IN_FLIGHT_TTL: Duration = REQUEST_TIMEOUT.saturating_add(Duration::from_secs(15));
/// The replay window. 24 hours is the usual contract.
pub const RESULT_TTL: Duration = Duration::from_hours(24);

/// Enough to replay the request's answer, status and body alike.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StoredResponse {
    pub status: u16,
    pub body: serde_json::Value,
}

#[derive(Serialize, Deserialize)]
struct Entry {
    fingerprint: String,
    /// `None` while the first attempt is still running.
    response: Option<StoredResponse>,
    /// Unique per attempt; `None` once the response is stored.
    owner: Option<Uuid>,
}

#[derive(Debug)]
pub enum Claim {
    /// This request owns the key while Redis still holds this marker. Pass it
    /// to `complete`, which does the work and stores or releases.
    Fresh(String),
    /// Same key, same fingerprint, finished: replay it.
    Replay(StoredResponse),
    /// Same key, first attempt still running: 409, the client retries later.
    InFlight,
    /// Same key, a different request: 422.
    Mismatch,
}

/// What makes "the same request" checkable without storing the body. `target`
/// is the path with its query string: `?currency=eur` is a different request
/// from `?currency=usd`. SHA-256 rather than `DefaultHasher`, which is not
/// stable across toolchains, and a replay may arrive after a deploy.
#[must_use]
pub fn fingerprint(method: &str, target: &str, body: &[u8]) -> String {
    let mut hasher = Sha256::new();
    for part in [method.as_bytes(), b"\n", target.as_bytes(), b"\n", body] {
        hasher.update(part);
    }
    hex_digest(hasher)
}

/// The key the provider sees: the same on every retry, different for another
/// caller or operation. The body stays out of it, or a changed body would be a
/// second payment. Each part is length-prefixed, so `("a", "bc")` and
/// `("ab", "c")` differ; a digest, so a long header cannot exceed the
/// provider's length limit.
#[must_use]
pub fn provider_key(caller: &str, operation: &str, client_key: &str) -> String {
    let mut hasher = Sha256::new();
    for part in [caller, operation, client_key] {
        hasher.update((part.len() as u64).to_be_bytes());
        hasher.update(part);
    }
    hex_digest(hasher)
}

fn hex_digest(hasher: Sha256) -> String {
    let mut hex = String::with_capacity(64);
    for byte in hasher.finalize() {
        let _ = write!(hex, "{byte:02x}"); // writing to a String cannot fail
    }
    hex
}

/// Claim and check in one command; two concurrent first attempts cannot both win.
#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "SET"))]
pub async fn claim(
    conn: &ConnectionManager,
    key: &str,
    fingerprint: &str,
) -> Result<Claim, redis::RedisError> {
    let mut conn = conn.clone();
    let options = SetOptions::default()
        .conditional_set(ExistenceCheck::NX)
        .with_expiration(SetExpiry::EX(IN_FLIGHT_TTL.as_secs()));
    let marker = encode(&Entry {
        fingerprint: fingerprint.to_owned(),
        response: None,
        owner: Some(Uuid::now_v7()),
    })?;
    if conn
        .set_options::<_, _, Option<String>>(key, &marker, options)
        .await?
        .is_some()
    {
        return Ok(Claim::Fresh(marker));
    }
    let Some(raw) = conn.get::<_, Option<String>>(key).await? else {
        // Expired between the two commands; the client's retry will claim it.
        return Ok(Claim::InFlight);
    };
    let entry: Entry = serde_json::from_str(&raw).map_err(|e| parse_error(&e))?;
    Ok(if entry.fingerprint != fingerprint {
        Claim::Mismatch
    } else if let Some(response) = entry.response {
        Claim::Replay(response)
    } else {
        Claim::InFlight
    })
}

/// Replaces this attempt's marker with the response and starts the replay
/// window. An explicit `EX`, not `KEEPTTL`: the marker's TTL was the short
/// in-flight one.
static STORE: LazyLock<redis::Script> = LazyLock::new(|| {
    redis::Script::new(
        r"if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
          redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
          return 1",
    )
});

#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "EVALSHA"))]
async fn store(
    conn: &ConnectionManager,
    key: &str,
    marker: &str,
    fingerprint: &str,
    response: StoredResponse,
) -> Result<bool, redis::RedisError> {
    let entry = encode(&Entry {
        fingerprint: fingerprint.to_owned(),
        response: Some(response),
        owner: None,
    })?;
    let stored: bool = STORE
        .key(key)
        .arg(marker)
        .arg(entry)
        .arg(RESULT_TTL.as_secs())
        .invoke_async(&mut conn.clone())
        .await?;
    if !stored {
        tracing::warn!("idempotency claim expired before the result could be stored");
    }
    Ok(stored)
}

/// Deletes the key only while it still holds this attempt's marker: a stored
/// response, or another attempt's claim, is left alone.
static RELEASE: LazyLock<redis::Script> = LazyLock::new(|| {
    redis::Script::new(
        r"if redis.call('GET', KEYS[1]) == ARGV[1] then
              return redis.call('DEL', KEYS[1])
          end
          return 0",
    )
});

/// Give the claim back after a failed effect. Best effort: when Redis cannot
/// be reached the claim expires by itself after `IN_FLIGHT_TTL`.
#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "EVALSHA"))]
async fn release(conn: &ConnectionManager, key: &str, marker: &str) {
    let released: Result<bool, _> = RELEASE.key(key).arg(marker).invoke_async(&mut conn.clone()).await;
    if let Err(e) = released {
        tracing::warn!(error = %e, "idempotency claim not released; it expires by itself");
    }
}

/// What an idempotent endpoint does with its claim. `effect` runs for a fresh
/// claim only and returns the response to remember.
pub async fn complete(
    conn: &ConnectionManager,
    key: &str,
    fingerprint: &str,
    claim: Claim,
    effect: impl AsyncFnOnce() -> Result<StoredResponse, AppError>,
) -> Result<Response, AppError> {
    let marker = match claim {
        Claim::Fresh(marker) => marker,
        Claim::Replay(stored) => return Ok(reply(stored)),
        Claim::InFlight => return Err(AppError::Conflict("request still in flight".to_owned())),
        Claim::Mismatch => {
            let mut errors = ValidationErrors::new();
            errors.add("idempotency-key", ValidationError::new("reused for a different request"));
            return Err(errors.into()); // 422
        }
    };
    let stored = match effect().await {
        Ok(stored) => stored,
        Err(err) => {
            release(conn, key, &marker).await;
            return Err(err);
        }
    };
    // The effect happened: a failed `store` is not allowed to report it as a
    // failure. The claim expires and a retry re-runs the effect.
    if let Err(e) = store(conn, key, &marker, fingerprint, stored.clone()).await {
        metrics::counter!("idempotency_store_errors_total").increment(1);
        tracing::error!(error = %e, "idempotency result not stored");
    }
    Ok(reply(stored))
}

fn reply(stored: StoredResponse) -> Response {
    let status = StatusCode::from_u16(stored.status).unwrap_or(StatusCode::OK);
    (status, Json(stored.body)).into_response()
}

fn encode(entry: &Entry) -> Result<String, redis::RedisError> {
    serde_json::to_string(entry).map_err(|e| parse_error(&e))
}

fn parse_error(e: &serde_json::Error) -> redis::RedisError {
    redis::RedisError::from((redis::ErrorKind::Parse, "idempotency entry", e.to_string()))
}

#[cfg(test)]
mod tests {
    use redis::AsyncCommands;
    use testcontainers::{ImageExt, runners::AsyncRunner};
    use testcontainers_modules::redis::{REDIS_PORT, Redis};
    use uuid::Uuid;

    use super::{Claim, StoredResponse, claim, provider_key, release, store};

    #[test]
    fn the_provider_key_separates_callers_and_operations() {
        let key = provider_key("alice", "payments.charge", "1");
        assert_eq!(key, provider_key("alice", "payments.charge", "1"));
        assert_ne!(key, provider_key("bob", "payments.charge", "1"));
        assert_ne!(key, provider_key("alice", "payments.refund", "1"));
        assert_ne!(provider_key("a", "bc", "1"), provider_key("ab", "c", "1"));
    }

    /// Connects by itself: `src/` cannot reach the suite's fixture in `tests/`.
    #[tokio::test]
    async fn an_expired_attempt_cannot_touch_the_claim_after_it() -> anyhow::Result<()> {
        let container;
        let url = if let Ok(url) = std::env::var("TEST_REDIS_URL") {
            url
        } else {
            container = Redis::default().with_tag("8-alpine").start().await?;
            let port = container.get_host_port_ipv4(REDIS_PORT).await?;
            format!("redis://{}:{port}", container.get_host().await?)
        };
        let mut conn = redis::Client::open(url)?.get_connection_manager().await?;
        let key = format!("test:{}:idem", Uuid::now_v7());
        let response = StoredResponse { status: 201, body: serde_json::json!({ "paid": true }) };

        let Claim::Fresh(expired) = claim(&conn, &key, "same").await? else {
            anyhow::bail!("the key is new");
        };
        conn.del::<_, ()>(&key).await?;
        let Claim::Fresh(current) = claim(&conn, &key, "same").await? else {
            anyhow::bail!("the first claim is gone");
        };

        release(&conn, &key, &expired).await;
        assert!(!store(&conn, &key, &expired, "same", response.clone()).await?);
        assert!(matches!(claim(&conn, &key, "same").await?, Claim::InFlight));
        assert!(store(&conn, &key, &current, "same", response).await?);
        assert!(matches!(claim(&conn, &key, "same").await?, Claim::Replay(r) if r.status == 201));
        assert!(matches!(claim(&conn, &key, "other").await?, Claim::Mismatch));
        Ok(())
    }
}
```

The handler side, with the key scoped to the caller so one client's `Idempotency-Key: 1` cannot
collide with another's. The claim's error is mapped through `required` (`cache::required`, or
`redis_errors::required` in a service without a cache module), because a request that promised
idempotency cannot start without it; `complete` owns every outcome after that. The handler takes
`State`, `AuthUser`, `Uri`, `HeaderMap` and, last, `body: Bytes`, because the fingerprint needs the
raw bytes and `Valid<T>` consumes them. `Json::from_bytes` does not check `Content-Type`, so this
route accepts JSON sent as `text/plain` where the others answer 415:

```rust
let Json(input) = Json::<NewPayment>::from_bytes(&body)?;
input.validate()?;
let header = headers
    .get("idempotency-key")
    .and_then(|v| v.to_str().ok())
    .ok_or_else(|| AppError::BadRequest("Idempotency-Key header is required".to_owned()))?;
let key = format!("app:v1:idem:{}:{header}", user.0.sub);
let target = uri.path_and_query().map_or(uri.path(), |target| target.as_str());
let fingerprint = idempotency::fingerprint("POST", target, &body);
let claim = idempotency::claim(&state.redis, &key, &fingerprint)
    .await
    .map_err(|e| cache::required(e, "idempotency store"))?;
idempotency::complete(&state.redis, &key, &fingerprint, claim, async || {
    // Never `header` itself: it is unique per customer, not across the merchant account.
    let provider_key = idempotency::provider_key(&user.0.sub, "payments.charge", header);
    let created = state.payments.charge(&input, &provider_key).await?;
    let body = serde_json::to_value(&created).map_err(anyhow::Error::from)?;
    Ok(StoredResponse { status: 201, body })
})
.await
```

## Token blacklist

Revoking a JWT before its expiry is the same shape, one key per `jti`, and the TTL is what keeps
the set from growing forever: store it for exactly the token's remaining lifetime.

```rust,verify
use std::time::Duration;

use redis::{AsyncCommands, aio::ConnectionManager};

#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "SETEX"))]
pub async fn revoke(
    conn: &ConnectionManager,
    jti: &str,
    remaining_lifetime: Duration,
) -> Result<(), redis::RedisError> {
    conn.clone()
        .set_ex(
            format!("app:v1:revoked:{jti}"),
            1,
            remaining_lifetime.as_secs().max(1),
        )
        .await
}

/// Checked on every authenticated request, so it is on the hot path: keep the
/// response timeout short. This one fails closed - the whole point is to stop a
/// stolen token - so the caller maps the error with `required(e, "revocation
/// list")` and answers 503, never `?`.
#[tracing::instrument(skip_all, fields(db.system = "redis", db.operation = "EXISTS"))]
pub async fn is_revoked(conn: &ConnectionManager, jti: &str) -> Result<bool, redis::RedisError> {
    conn.clone().exists(format!("app:v1:revoked:{jti}")).await
}
```
