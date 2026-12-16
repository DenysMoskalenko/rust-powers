---
name: rust-tooling
description: "Use when changing or debugging an existing Rust service's tooling — rust-toolchain.toml, cargo add, upgrading one dependency, lockfile, min-publish-age or a version too new, workspace lints table or a member clippy skips, clippy.toml, rustfmt.toml, nextest, llvm-cov, the coverage gate, cargo-deny, cargo-machete, bacon, prek or pre-commit hooks, Makefile, a Dockerfile rebuilding every dependency, docker-compose, CI recompiling, target/ size, unknown lint warnings. Not for a new repository (rust-scaffolding), one clippy finding (rust-code-style), or what coverage measures (rust-testing)."
metadata:
  version: "0.7.0"
---

# Rust Tooling

Assumes Rust 1.100.1 edition 2024 with resolver 3, cargo-nextest 0.9, cargo-llvm-cov 0.9, cargo-deny 0.22,
cargo-machete 0.10, bacon 3.26, prek 0.6.

Names such as `AppError`, `test_app()`, `Valid<T>` and the Makefile targets come from the rust-scaffolding template. In a project built differently, use its own types, helpers and tooling, map outcomes onto its nearest existing error variant, and say so when none fits instead of adding one. Apply these rules to new code; when editing existing code, keep its public contract and tuned configuration and report differences instead of rewriting, unless asked. If `Cargo.lock` pins another major or minor version than the line above, follow the project and say which rules may not apply.

## Important

- Change the config file, never the invocation: a flag typed into a terminal is not reproduced by the hook,
  by CI, or by the next person. Every tool has one config file and one Makefile target.
- The Makefile, the prek hooks and CI run the same commands; a change to one is a change to all three.
- Lint levels live in `[workspace.lints.*]` with `[lints] workspace = true` in every member; thresholds in
  `clippy.toml`; never `#![deny(...)]` in source.
- `cargo add`, never a hand-written version; `Cargo.lock` is committed and CI passes `--locked`.
- A dependency, a lint or a tool version changes in the config and the lock file together, in one commit.

## References

- `references/configs.md` — every configuration file verbatim, identical to the template's, with the
  reasoning inline, and why `target/` grows. Open it when `target/` is large, and before creating or
  editing `rust-toolchain.toml`, `.cargo/config.toml`, the `[workspace.lints]` table,
  `clippy.toml`, `rustfmt.toml`, `.config/nextest.toml`, `deny.toml`, `bacon.toml`,
  `.pre-commit-config.yaml` or the Makefile.
- `references/ci.md` — the GitHub Actions workflow, why it has no toolchain step, the RUSTFLAGS and cache-key
  trap, the Postgres service container and the optional Redis and NATS ones. Open it when adding or debugging
  a CI job.
- `references/docker.md` — the cargo-chef Dockerfile, `.dockerignore`, release profile, base image choice and
  docker-compose with the optional Redis and NATS services. Open it when containerising the service,
  running dependencies locally, or when Docker's build cache fills the disk.

## Quick reference

| Task | Command |
|---|---|
| Check formatting and lint as CI does | `make lint` (`make fmt` rewrites) |
| Full local gate before a pull request | the `check` target, then `make test` |
| Watch loop while editing | `make dev` (bacon, default job clippy; `c` clippy, `n` nextest, `d` docs) |
| Coverage with the gate | `make cov` |
| Add a dependency | `cargo add <crate>` |
| Find duplicate versions | `cargo tree -d` |
| Install the cargo tools | `make install-tools` |
| Run the hooks over everything | `prek run --all-files` |
| `target/` keeps growing | `cargo clean`; the cap and its causes are in `references/configs.md` |

## Toolchain

`rust-toolchain.toml` pins the channel and the components; rustup honours it for every cargo command inside
the repository and installs that channel, components included, on first use — so no CI step restates the list.

The channel is patch-exact (`1.100.1`) because the cargo-chef image tag names a full version and rustup matches
toolchain names literally: a `"1.100"` channel is a second toolchain, downloaded in every Docker stage.
`rust-version` in `Cargo.toml` stays `"1.100"`: it is the MSRV, and the edition 2024 resolver prefers dependency
versions that build on it, so an MSRV set too low silently holds dependencies back; the lock step prints
`(available: vX, requires Rust Y)` and moves on.

Bumping the toolchain is a lint bump: edit the channel and the chef image tag in one commit, `cargo clean`
first unless the target directory is shared, since the new toolchain rebuilds everything beside the old
artifacts and nothing deletes them, then run
`cargo clippy --workspace --all-targets --all-features -- -D warnings` and fix whatever the new clippy added.
Tell the user the previous toolchain can go with `rustup toolchain uninstall` once no other checkout pins it.

## Dependencies and the lockfile

Use `cargo add <crate>`, with `--features`, `--no-default-features`, `--dev` or `-p <member>` as needed: it
resolves the latest compatible version, where a hand-written version string is a guess that ages.
`cargo remove <crate>` is the inverse, and `--dry-run` on either shows the change first.

To bump one crate safely:

1. `cargo update -p <crate> --dry-run` — read what actually moves; a bump often drags transitive crates.
2. `cargo update -p <crate>`, or `cargo add <crate>@<major>` when `Cargo.toml` has to change too.
3. `make lint && make test`.
4. Read the crate's changelog for every version crossed, not just the top entry.

`cargo update` with no argument moves everything within semver — do that deliberately, never inside another
change. `--precise <version>` pins one crate exactly, the escape hatch when a release is broken.

The template's `.cargo/config.toml` rejects versions under five days old: `--precise` fails on one, and a
plain `cargo update` downgrades one already locked. Take a younger advisory fix with
`CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE=allow cargo update -p <crate> --precise <fixed>`, after
`--dry-run` shows nothing else new.

## Lints

`#![deny(...)]` in source cannot be relaxed for one invocation, which makes an editor's background check
hostile; escalation belongs at the call site, with `-D warnings`. Lint groups need `priority = -1` so the
individual lines below them win. A member without `[lints] workspace = true`, the root package included,
inherits nothing, and `cargo clippy --workspace` then passes it unlinted.

`allow-unwrap-in-tests` in `clippy.toml` covers `#[test]` functions, `#[cfg(test)]` modules and, since clippy
1.100, the root package's `tests/`; what a helper elsewhere needs is `rust-testing`'s call.

`rustfmt.toml` carries stable options only. `imports_granularity` and `group_imports` are nightly-only: on
stable rustfmt warns once and ignores them, leaving the repository unformatted in exactly the way that was
configured.

The tables verbatim are in `references/configs.md`; why a lint is on is `rust-code-style`'s.

## Installing the cargo tools

`cargo install --locked cargo-binstall` once, then `cargo binstall -y <tools>`, prek included: it fetches prebuilt
binaries, so the whole set lands in seconds instead of minutes of compilation. `make install-tools` does that
and runs `prek install`. Fall back to `cargo install --locked <tool>` when a crate publishes no binaries; in CI
use `taiki-e/install-action` instead of bootstrapping binstall.

## Tests and coverage

`.config/nextest.toml` holds a `default` profile for laptops and a `ci` profile with retries, a longer
slow-timeout and JUnit output; select it with `-P ci`. The JUnit file lands in `target/nextest/ci/junit.xml`,
relative to the profile store dir rather than the repository root.

There is no `[test-groups]` entry: each test owns a private database, so a concurrency cap only serializes
tests that never contend. Scope an override to an area by module, `test(/^users::/)`: the one test binary is
`api`, and a `binary(name)` filter naming no test binary makes every nextest command fail.

nextest cannot run doctests, so `make test` runs `cargo test --doc` as a second step. `make test` and
`make cov` export `TEST_RUN` to name the run's test databases and drop them after a pass; export it nowhere
else (`references/configs.md`).

Coverage is `cargo llvm-cov nextest --no-report` then `cargo llvm-cov report`. `--fail-under-lines` is the
threshold and `--ignore-filename-regex` the denominator; the `cov` recipe and CI's coverage step each carry
both, so change them together. Write the lcov file before the gate, or a failure leaves no report. `report`
accepts `-p` and, since 0.9, `--workspace`; `--branch` (top-level, not a `report` flag) and `--doctests` are unstable.
For which files to leave out of coverage and why, see `rust-testing`.

Snapshots: `cargo insta review` steps through pending `.snap.new` files, `cargo insta accept` takes them all,
and `.gitignore` lists `*.snap.new` and `*.pending-snap`. Never set `INSTA_UPDATE=always` in CI — it rewrites the
snapshots the run exists to check.

## Supply chain

`cargo deny check` runs advisories, bans, licenses and sources. `cargo deny init` writes an empty licence
allow-list, so its own output fails immediately; it also writes `wildcards = "allow"` and
`[licenses.private] ignore = false`, so an init-derived file never checks path dependencies and flags your
own crates as `unlicensed` — use the template in `references/configs.md`.

Both `[package]` tables also need `publish = false`; without it neither `[licenses.private] ignore` nor
`allow-wildcard-paths` applies.

`cargo machete` finds unused dependencies and exits 1 on a finding, which makes it a gate: it runs in the
hook, in the `check` target and in CI. It reads source files, so a crate reachable only through another
crate's feature looks unused. The template exempts eight crates in `[package.metadata.cargo-machete]`
(shipped for code not yet written); delete a name when you start using the crate, and add one only after
deleting the dependency line and watching the build fail.

## Hooks

`prek install` writes the git hook once, `prek run --all-files` runs everything before a pull request, plain
`prek run` checks only what is staged, `prek update` bumps the pinned hook revisions. The local hooks are the
`check` target's commands. CI adds `--locked`, which fails on a stale lockfile instead of updating it, the
tests, the coverage gate and the docs job: run `make test` and `make cov` as well.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `warning[E0602]: unknown lint` | a typo, or a lint removed in this release | A misspelled name in `[lints]` enforces nothing and fails nothing — no flag or manifest key promotes it. After editing the table, run `cargo clippy` once and read the first lines for `unknown lint`. |
| `lint ... has been removed` | e.g. `string_to_string`, gone in 0.1.98 | Delete the line; use the replacement named in the message. |
| deny: `error[unlicensed]` on your own crate | `publish = false` missing, or `[licenses.private] ignore` is not `true` (init writes `false`) | Both are needed: `publish = false` in the service and `migration/` `[package]` tables, and `[licenses.private] ignore = true` in `deny.toml`. |
| deny: `warning[license-not-encountered]` | an `allow` id no crate in the tree uses | Remove the id; the template lists only ids the stack meets. |
| deny: licenses FAILED on a dependency | its SPDX id is not in `allow` | Confirm the licence is acceptable, then add the id with a comment naming the crate. |
| deny: advisories FAILED, `unmaintained` | scope `"all"` reaches transitive crates you do not control; on `"workspace"`, a direct dependency was abandoned | Narrow to `"workspace"`, or add the RUSTSEC id to `[advisories] ignore` with a reason; the template waives chrono this way. |
| deny: parse error, unknown key | 0.16 removed several `[licenses]` keys | Delete the key. `[[licenses.exceptions]]` has no `reason` field either. |
| deny prints a tree of duplicate versions | ~25 duplicates are normal here; the verdict is the last line | Keep `multiple-versions = "warn"`; inspect with `cargo tree -d` before skipping anything. |
| machete flags a crate that is used | reachable only through a feature or a macro | Exempt it in `[package.metadata.cargo-machete]` with a comment. |
| A panicking handler answers a 500 with `"error":"internal server error"` and logs `handler panicked` | the scaffold's `CatchPanicLayer` (tower-http feature `catch-panic`) caught a bug; without it the connection task dies with no response | Fix the panic; `[lints]` warns on `panic!`, `unwrap` and `expect` for this reason. |
| Coverage gate fails with `TOTAL 0` | the ignore regex excluded every file | Narrow the regex; with no lines left the gate cannot pass. |
| `cargo test --doc`: no library targets | binary-only crate | The service keeps `src/lib.rs`; drop the step otherwise. |
| CI compiles every dependency again although the cache restored | `RUSTFLAGS` set on some cargo commands only: each value is its own artifact set, and changing it changes the rust-cache key | Pass `-D warnings` to clippy instead. See `references/ci.md`. |
| Docker rebuilds all dependencies every time | the chef image tag and `rust-toolchain.toml` name different toolchains | Make the tag match the channel, patch version included (`latest-rust-1.100.1` and `1.100.1`). |
| rustfmt: unstable features are nightly-only | a nightly-only key in `rustfmt.toml` | Remove it; that key is doing nothing. |
