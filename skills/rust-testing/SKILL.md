---
name: rust-testing
description: "Use when writing or fixing tests for an axum service or a new endpoint, or stabilizing a flaky test — API tests through axum-test and TestServer, test_app and its dependency overrides, rstest fixtures, fake and bon factories, httpmock, insta snapshots, injected Clock, nextest filters, coverage exclusions. Also for PoolTimedOut, or tests that leak state under nextest. Not for nextest.toml, llvm-cov flags or CI (rust-tooling), the Postgres container and per-test database (sea-orm-postgres), or rig mocks (building-rig-agents)."
metadata:
  version: "0.7.0"
---

# Testing an axum service

Assumes Rust 1.100, edition 2024, axum 0.8, axum-test 21, rstest 0.29, sea-orm 2, tokio 1, fake 5, bon 3, httpmock 0.9, mockall 0.15, insta 1.49, stats_alloc 0.1, cargo-nextest 0.9.

Names such as `AppError`, `test_app()`, `Valid<T>` and the Makefile targets come from the rust-scaffolding template. In a project built differently, use its own types, helpers and tooling, map outcomes onto its nearest existing error variant, and say so when none fits instead of adding one. Apply these rules to new code; when editing existing code, keep its public contract and tuned configuration and report differences instead of rewriting, unless asked. If `Cargo.lock` pins another major or minor version than the line above, follow the project and say which rules may not apply.

## Important

- Test through HTTP against a real Postgres via `test_app()`; never `sea_orm::MockDatabase` or a mock of your own service layer.
- Mock only what cannot be controlled: outbound HTTP (`httpmock`), the clock (`FixedClock`), a payment or LLM provider.
- No `tokio::time::sleep` to wait for spawned work: hold the `JoinHandle` (or a oneshot) and await it; a harness's bounded retry (the container ping) is fine. `start_paused` is for pure timer logic with no real I/O.
- Assert the status of every response before reading its body, follow-up reads included: a 500 otherwise surfaces as a field mismatch.

## References

- `references/factories.md` — fake `Dummy` derives, bon factories, `ActiveModel` inserts, seeded RNG, parametrized cases. Read before the second test that needs a valid entity.
- `references/mocking.md` — httpmock, mockall versus a hand-written fake, the `Clock` trait, awaiting background work, paused tokio time, test-log. Read when a test touches the network, the clock or a trait.
- `references/snapshots.md` — insta redactions, `cargo insta review`, similar-asserts. Read when asserting on a whole response body: a snapshot is right when the shape matters more than any one field, wrong when one field is the point.
- `references/connection-memory.md` — a `stats_alloc` test that holds real keep-alive connections open and bounds what they cost. Read when memory grows with connections, or to pin a fix for it.

## Philosophy

One HTTP request exercises routing, extractors, validation, serialisation, error mapping and the query; a handler unit test proves little. `sea_orm::MockDatabase` asserts on the SQL emitted today, so it fails on every refactor and passes on every schema mistake.

- **Unit-test pure logic only** — parsers, money arithmetic, state machines — in a `#[cfg(test)] mod tests` in the same file, where private items are visible.
- **Deterministic data.** Random-but-valid for "any valid user"; the moment an assertion depends on a value, pin it.
- **Explicit over DRY.** Repeat setup when it clarifies intent; extract an assertion helper at the fifth repetition, not the second.
- **Name the outcome**: `creates_user_returns_201`, `duplicate_email_returns_409`. Arrange, act, assert, one blank line between them.

## Layout

```text
src/lib.rs            everything public, build_router included
src/main.rs           process wiring only
tests/api/main.rs     the one test binary: `mod common;`, `mod users;`, …
tests/api/common.rs   test_app() and factories
tests/api/users.rs    one module per bounded area
```

In-process tests reach only `pub` items of a **library** target; launch a binary-only crate through `env!("CARGO_BIN_EXE_<name>")`. Every `.rs` file directly in `tests/` becomes its own test binary that links the whole dependency graph again, one more link on every library edit: merging the scaffold's four cut that rebuild from about 13 to 7 s. So `tests/` holds one directory, and a new area is a module that reaches the harness as `crate::common`, declared with `mod <area>;` in `tests/api/main.rs`: an undeclared file never compiles, and cargo does not warn. nextest forks per test, not per binary, so parallelism is unaffected. In a project whose `tests/*.rs` each open with `mod common;`, keep that layout: a new area is one more such file, with `mod common;` in place of `use crate::common;`. Propose the merge; do not do it unasked.

`allow-unwrap-in-tests` in `clippy.toml` covers `#[test]` functions and, since clippy 1.100, the root package's `tests/`. Helper modules in a workspace member's `tests/` open with `#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, reason = "test helpers")]`.

## test_app(): overriding dependencies

The router is a function of its state, so a test builds the **real** router over a state it owns.

```rust
pub struct TestApp {
    pub server: axum_test::TestServer,  // drives the real router, no socket
    pub state: AppState,                // db, clock and http still reachable
    pub db_name: String,                // this test's own database
    pub mock: httpmock::MockServer,     // a running stub; give out base_url()
}

pub async fn test_app() -> TestApp { /* in tests/api/common.rs */ }
```

`test_app()` gives the test a database of its own, cloned from a template the run migrated once, pins the clock to `FixedClock(2026-09-13T12:00:00Z)` so `created_at` is assertable, and starts a `MockServer`: give its `base_url()` to whatever setting the code under test reads for an upstream. For how the database is provisioned see `sea-orm-postgres`. A project without `test_app()` copies `tests/api/common.rs` from the rust-scaffolding template, then adapts `AppState` and the settings map to its own.

Do **not** put Postgres or outbound HTTP behind an `Arc<dyn Trait>` in `AppState` to swap them in a test: both have real local stand-ins. An effect a test cannot exercise (the `Clock`, email, payments, an LLM) is injected as a trait (`references/mocking.md`).

## The shape of a test

```rust,verify,test
use axum::http::StatusCode;
use serde_json::json;

use crate::common;

#[tokio::test]
async fn creates_user_returns_201() {
    let app = common::test_app().await;

    let response = app
        .server
        .post("/users")
        .json(&json!({ "email": "ada@example.com", "name": "Ada Lovelace" }))
        .await;

    response.assert_status(StatusCode::CREATED);
    let body = response.json::<serde_json::Value>();
    assert_eq!(body["email"], "ada@example.com");
    // Proof the handler read the injected clock, not the wall clock.
    assert_eq!(body["created_at"], json!(common::frozen_now()));
}

#[tokio::test]
async fn duplicate_email_returns_409() {
    let app = common::test_app().await;
    let payload = json!({ "email": "ada@example.com", "name": "Ada" });
    app.server.post("/users").json(&payload).await.assert_status(StatusCode::CREATED);

    let response = app.server.post("/users").json(&payload).expect_failure().await;

    response.assert_status(StatusCode::CONFLICT);
}
```

`TestServer::new` asserts nothing about the status — a 500 comes back like any other response, hence status before body. `.expect_failure()` fails the request on an unexpected 2xx, `.expect_success()` the reverse; `TestServer::builder().expect_success_by_default().build(app)` flips the default for a whole server. Also on the request: `.add_query_param`, `.add_header`, `.authorization_bearer`, `.form`. Also on the response: `.json::<T>()`, `.text()`, `.assert_json(&value)`, `.assert_text`, `.status_code()`, `.headers()`.

## rstest

Put `#[rstest]` first, above `#[tokio::test]`. Plain cases tolerate the wrong order; `#[awt]` does not: `#[tokio::test]` on top fails with `error[E0728]: await is only allowed inside async functions and blocks`.

| Attribute | Use |
|---|---|
| `#[fixture] fn server() -> TestServer` | injected by parameter name |
| `#[once]` on a fixture | sync only — rstest rejects `async`, so it cannot wrap `test_app()`; once per test *process*, which under nextest is once per test, so nothing is built once for a whole run: share a server through `TEST_DATABASE_URL` |
| `#[future]` on the parameter, `#[awt]` on the test | await an async fixture so the body sees `T` |
| `#[case::missing_at("not-an-email")]` | one named case per tuple of inputs |
| `#[values(a, b)]` on a parameter | cartesian product; prefer named `#[case]`s |
| `#[with(arg)]` | override a fixture's arguments at the call site |
| `#[timeout(Duration::from_secs(5))]` | fail rather than hang |

An underscore-prefixed `#[awt]` or `#[future(awt)]` parameter trips `clippy::used_underscore_binding`; name it normally.

| Need | Here |
|---|---|
| assert a call failed | API: `.expect_failure()` then `assert_status`; unit: `let err = f().unwrap_err(); assert!(matches!(err, AppError::NotFound(_)))` |
| a known failure, unfixed | `#[should_panic(expected = "..")]` for a known panic, `#[ignore = ".."]` otherwise |
| setup every test needs | call it in the test or name the fixture as a parameter; rstest runs nothing on its own |

## Running tests

| Goal | Command |
|---|---|
| Everything | `cargo nextest run` |
| One test by name | `cargo nextest run -E 'test(creates_user)'` |
| One area, or a regex | `cargo nextest run -E 'test(/^users::/)'`, `-E 'test(/::db_/)'` |
| Combine | `-E 'test(/^users::/) and not test(slow)'` |
| Include `#[ignore]`d tests | `cargo nextest run --run-ignored all` |
| See output live, serially | `cargo nextest run --no-capture` |
| Doctests | `cargo test --doc`; nextest skips them |

Mark a test needing a live external dependency `#[ignore = "requires a live IdP"]` so the default run stays green offline. nextest forks a process per test, so `static`, `OnceLock` and `LazyLock` re-initialise per test and an in-process `Mutex` serialises nothing; a test group is for a shared, uncloneable resource only. Plain `cargo test` passes too; there a binary's tests are threads of one process, so statics are shared and a `tracing` subscriber is installed once, process-wide (`references/mocking.md`). For `.config/nextest.toml` see `rust-tooling`.

## Coverage

```bash
cargo llvm-cov nextest --workspace --all-features --no-report
cargo llvm-cov report --summary-only --fail-under-lines 80 \
  --ignore-filename-regex '(entities|migration)/|main\.rs|telemetry\.rs'
```

The denominator leaves out four things: `entities/` is generated by `sea-orm-cli`; `migration/` is DDL every test already runs, so it only inflates the number; `main.rs` is process wiring no test calls; `telemetry.rs` is exporter setup that only executes against a live collector. The Makefile `cov` recipe and the CI job each carry this regex: change both together (`rust-tooling`). 80% is a regression alarm, not a target.

## Stabilising a flaky test

| Symptom | Cause | Fix |
|---|---|---|
| Passes alone, fails in the suite | shared database or fixture data | one database per test through `test_app()` |
| Fails only on CI | real time, real sleeps | `FixedClock`; `#[tokio::test(start_paused = true)]` for timer-only logic |
| Spawned task + `sleep` before the assertion | the sleep is a bet on the CI box | keep the `JoinHandle` and `.await` it; `start_paused` breaks `test_app()` (`RequestTimeoutError` / `PoolTimedOut`) |
| Fails when reordered | assertion depends on insertion order | order the query or assert on a set; under `FixedClock` every row shares `created_at`, so a `created_at DESC` list is ordered by the uuid v7 `id` tiebreak alone |
| Address already in use | a real socket was bound | `TestServer::new(app)` is in-process; drop `http_transport()` |
| Assertion on a random value | unpinned factory data | override the field or seed the RNG |
| Every database test hangs at startup or cannot connect | the reused `rust-powers-test-postgres` container starts but its Postgres does not, and reuse runs no health check | `docker rm -fv rust-powers-test-postgres`, then rerun |

## Slow tests

Measured on the scaffold (macOS arm64), the costs besides creating the database:

| Cost | Cause | Remedy |
|---|---|---|
| ~0.2 s, every test | the first `build_router` in a process installs the Prometheus recorder, whose quanta clock calibrates then, and nextest runs one test per process | none inside the recorder, which calls `Clock::new()` itself; leaving the metrics layer out of tests is `axum-service`'s call |
| ~0.2 s per 170k files beside the test binary, macOS | `reqwest::Client::new()` reads the system proxy settings, and that lists the binary's directory; before cargo 1.100, `target/debug/deps` grew past 100k | build test clients with `.no_proxy()`, as `test_app()` does |

The per-run template, its clone and cleanup are `sea-orm-postgres`'s.

## Older examples that no longer pass `-D warnings`

| Old | Now |
|---|---|
| `TestServer::new(app).unwrap()` | `TestServer::new(app)` returns `Self`; `try_new` returns `Result` |
| `mock.hits()`, `mock.assert_hits(n)` | deprecated, still compile: `mock.calls()`, `assert_calls(n)` |
| `when.path_contains(..)`, `when.json_body_partial(..)` | removed: `path_includes(..)`, `json_body_includes(..)` |
| `tokio = { features = ["full"] }` for paused time | `full` excludes `test-util`; add it in dev-dependencies |

## Red Flags — STOP

| About to… | Do this instead |
|---|---|
| Add `Arc<dyn Repository>` so a test can swap the store | swap the whole `AppState`; one-implementor traits are for genuine side effects only |
| `tokio::time::sleep` to wait for background work | await the `JoinHandle` or a oneshot; `start_paused` auto-advances past every timeout on the way to Postgres, so `test_app()` fails at once |
| Assert on `Utc::now()` output | inject the `Clock`; `Utc::now()` has no hook a test can intercept |
| `std::env::set_var` to configure a test | build settings from a map; `set_var` is `unsafe` under a forbid lint |
| Add a file beside `tests/api/` | a module in `tests/api/`, declared in `main.rs`; each file in `tests/` is one more binary to link |
