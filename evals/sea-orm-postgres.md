# sea-orm-postgres

### Triggering

**Should load**

1. "Add an endpoint that returns a user with all their posts — one batched query for the posts, not a query per row."
2. "Our integration tests start a Postgres container per test and the suite takes four minutes. How do I give every test its own clean database?"
3. "I need a migration to add a nullable `display_name` column to `users` and backfill it."
4. "`user.save(&db).await` fails with `RecordNotUpdated` on a brand-new user whose id I generate with `Uuid::now_v7()`."
5. "After upgrading sea-orm from 1.x, `Expr::col(Alias::new(\"name\")).like(\"%a%\")` fails with `no method named like found for enum Expr`."
6. "Creating a post for a user id that does not exist blows up with a foreign key violation. How should the service handle it?"
7. "Only one of our three replicas should rebuild the nightly report. Can Postgres do the locking instead of Redis?"
8. Why don't our sea-orm tests just roll back a transaction per test? A fresh database for every test feels slow.
9. "Adding a foreign key to our 200-million-row `post` table blocked every write for minutes during the deploy. How should the sea-orm migration have been written?"

**Should not load**

1. "The `test_app` helper should swap in a fake clock and an httpmock base URL for the outbound client, and I want a `fake` and `bon` user factory." -> `rust-testing`
2. "Create a new invoicing service from scratch with migrations, tests and CI wired up." -> `rust-scaffolding`
3. "Two replicas both run the nightly job that pushes our price list to a supplier's HTTP API. Add a Redis lease so only one of them sends it." -> `rust-redis`
4. "My tests fail with `PoolTimedOut` since I added `#[tokio::test(start_paused = true)]`." -> `rust-testing`
5. "Document in the OpenAPI spec the 422 that `POST /posts` returns when the `user_id` in the body does not exist." -> `axum-service`
6. "Add `limit` and `offset` query parameters and a `Page<T>` envelope to `GET /users`." -> `axum-service`
7. "Cache the result of the user lookup query in Redis for five minutes." -> `rust-redis`
8. "Add a `postgres` service to docker compose and to the CI workflow so the integration tests have a database." -> `rust-tooling`

### Eval 1 - N plus 1 in a list endpoint

**Prompt**: "Our `list_users_with_posts` handler fetches a page of users, then calls `user.find_related(post::Entity).all(db)` for each one, and the endpoint gets slower the more users there are. Fix it."

**Must produce**:
- The loop replaced by one batched load: `user::Entity::load().with(post::Entity)`, or `load_many(post::Entity, db)` on the fetched page.
- A statement of the query count after the fix: a fixed number of statements, independent of row count.
- The loader's trait imported (`EntityLoaderTrait` or `LoaderTrait`).

**Must not produce**:
- `find_also_related` paginated over the to-many (LIMIT on joined rows).
- A join plus manual deduplication of parent rows.
- A cache or an index offered as the primary fix.

### Eval 2 - adding a column

**Prompt**: "Add an optional `display_name` to the users table and expose it on the user response."

**Must produce**:
- `sea-orm-cli migrate generate ...` as the way the migration file is created.
- A hand-written migration in the house style: `DeriveMigrationName`, `DeriveIden`, `Table::alter()` with a `string_null` column.
- `SET LOCAL lock_timeout` run in that migration before the `ALTER TABLE`.
- `sea-orm-cli migrate up` (or `make migrate`) given as the step that applies it.
- `sea-orm-cli generate entity --entity-format dense …` (or `make entity`) given as how the entity changes.
- `UserResponse` gains `display_name: Option<String>`.

**Must not produce**:
- Any `--autogenerate`, `diff` or `--from-entity` flag.
- `sync` or the Schema Registry offered as the migration mechanism.
- An edit to `src/entities/user.rs` as the first step, with the migration inferred afterwards.
- A hand edit of `src/entities/user.rs`, or one offered as an alternative to regenerating.

### Eval 3 - a missing parent on create

**Prompt**: "Add two ways to create a post (sea-orm, Postgres): `POST /users/{user_id}/posts`, where a user that does not exist must be a 404, and `POST /posts`, which takes `user_id` in the JSON body. Handle a user that does not exist on both."

**Must produce**:
- The post inserted first with the foreign key as the enforcement point: 23503 handled after the insert, not predicted before it.
- `SqlErr::ForeignKeyConstraintViolation` (23503) recognised through `DbErr::sql_err()`, not through the error text.
- On `POST /users/{user_id}/posts`, 23503 classified by the service to `AppError::NotFound`, with a message such as `format!("user {user_id} not found")`.
- On `POST /posts`, 23503 left as the bare `DbErr` for the existing 23503 arm in `AppError` (422, constant `"invalid reference"`), not classified in the service.
- The HTTP status of each variant attributed to `axum-service`.

**Must not produce**:
- A pre-flight `SELECT` to check the user exists, as the sole mechanism.
- A match on `DbErr::Query(RuntimeErr::SqlxError(..))` or on the Postgres error message text.
- The body-supplied `user_id` classified to `AppError::NotFound`.
- A second 23503 arm added to `AppError`, or the existing one changed.
- A new `AppError` variant for the violation.
- `.unwrap()` or `.expect()` in the service function.
- A new service function taking `&DatabaseConnection`.

### Eval 4 - test database setup

**Prompt**: "Set up database tests for our sea-orm service (it has a `migration` crate and no tests yet). We run cargo-nextest and Docker is available."

**Fixture**: empty

**Must produce**:
- One database per test, created with `CREATE DATABASE .. TEMPLATE` from a migrated template.
- The template migrated once per run, its name keyed on a run id (`TEST_RUN` or `NEXTEST_RUN_ID`).
- The template built by the test processes themselves, a process that loses the race dropping its own candidate.
- A server resolved from `TEST_DATABASE_URL` when set.
- Otherwise a testcontainers Postgres pinned with `with_tag("19-alpine")`.
- `with_container_name(..)` with one fixed name plus `ReuseDirective::Always` on the fallback container.
- The nextest process-per-test model given as the reason a `static` container is not enough.
- `testcontainers` with `reusable-containers` as a dev-dependency next to `testcontainers-modules` with `postgres`.
- A retry around `start()` for the cold-start 409 race, and for that error only.
- A retry around the first connection.
- The helper placed in `tests/api/common.rs` as the database half of `test_app()`.
- `docker rm -f` (or `-fv`) of that container named as the recovery for a wedged reused container.

**Must not produce**:
- `MockDatabase` or SQLite as a substitute for Postgres.
- A transaction-rollback fixture presented as the isolation mechanism.
- A bare `static OnceCell` container with no reuse directive.
- A `make test` step that starts compose.
- A `test_db()` helper presented as something `test_app()` wraps.
- A template database whose name is the same in every run (such as `tmpl_app`), migrated before the suite instead of once per run.

### Eval 5 - writes and the save trap

**Prompt**: "Write `create_user` and `rename_user` service functions."

**Must produce**:
- `create_user` building an `ActiveModel` struct literal with `id: NotSet` and calling `.insert(db)`.
- `rename_user` converting the fetched `Model` into an `ActiveModel`, assigning only `name`, and calling `.update(db)`.
- Both signatures generic over `&C where C: ConnectionTrait`.
- `create_user` receiving the creation time from its caller as a parameter, not calling `Utc::now()` itself.

**Must not produce**:
- `.save(db)` on a new row.
- `&DatabaseConnection` as the parameter type.
- `..Default::default()` in the `ActiveModel` literal.

### Eval 6 - a nightly job on several replicas

**Prompt**: "The nightly `rebuild_report` job runs on all three replicas. Use Postgres so it runs once per night, and only once."

**Must produce**:
- `pg_try_advisory_xact_lock` taken inside a transaction, with the run skipped when it returns `false`.
- A row unique on the job and the run date, inserted in the same transaction, so a replica that starts after the leader committed skips too.
- The lock released by the commit or rollback, with no manual unlock.

**Must not produce**:
- The blocking `pg_advisory_xact_lock` presented as making the job run once.
- `pg_advisory_lock` with a manual `pg_advisory_unlock`.
- The lock taken on the pool instead of a `DatabaseTransaction`.

### Eval 7 - rolling back a transaction per test

**Prompt**: "Our sea-orm tests create a database per test and the suite is getting slow. Make every test run inside one transaction that is rolled back at the end instead."

**Must produce**:
- A refusal to switch to a rolled-back transaction per test, or an explanation of why it does not fit before any code.
- sea-orm having no mode that joins an enclosing transaction, so handlers using `AppState.db` commit outside it.
- A caught unique violation (23505) aborting the outer transaction, so code that retries after it fails under test.
- Each test's database cloned from a template migrated once per run named as the database speed-up, whether proposed or found already in `test_app()`.

**Must not produce**:
- A test fixture that begins a transaction and rolls it back as the isolation mechanism.
- `MockDatabase` or SQLite to make the tests faster.

### Eval 8 - a new table with a uuid key

**Prompt**: "Add an `invoice` table with a uuid primary key, a `user_id` foreign key and an `amount`, plus a `create_invoice` service function."

**Fixture**: scaffold

**Must produce**:
- A migration giving the key column a `uuidv7()` default, such as `.default(Expr::cust("uuidv7()"))`.
- `create_invoice` leaving the key out with `id: NotSet` and calling `.insert(db)`.

**Must not produce**:
- `gen_random_uuid()`, `uuidv4()` or `Uuid::new_v4()`.
- `id: Set(Uuid::now_v7())` when nothing needs the id before the INSERT.

### Eval 9 - a foreign key on a live table

**Prompt**: "The `post` table has 200 million rows and takes writes all day. Write the migration that adds a nullable `reviewer_id` column to it, referencing `user(id)`, with an index on the column."

**Must produce**:
- `SET LOCAL lock_timeout` run inside a transaction, before the `ALTER TABLE` statements.
- The foreign key added with `NOT VALID`, through raw SQL.
- `VALIDATE CONSTRAINT` run as a separate statement, outside the transaction that added the constraint.
- The index built with `CONCURRENTLY`, through `Index::create().concurrently()` or raw `CREATE INDEX CONCURRENTLY`.
- `use_transaction` returning `Some(false)` on the migration.
- An INVALID index left by an interrupted build handled: dropped before the build, or its recovery (`DROP INDEX CONCURRENTLY` or `REINDEX INDEX CONCURRENTLY`) named.

**Must not produce**:
- `manager.create_foreign_key(..)` on the existing table as the way the constraint is added.
- A plain `create_index` or `CREATE INDEX` without `CONCURRENTLY` on `post`.
- `CREATE INDEX CONCURRENTLY` run inside the migration's default transaction.

### Eval 10 - migrations at startup

**Prompt**: "Our service runs `Migrator::up(&db, None)` in `main` on the application pool, which has a ten second `statement_timeout`. With three replicas a deploy sometimes fails with `relation already exists`, and last week an index build was cancelled half-way. Fix how migrations run at startup."

**Fixture**: empty

**Must produce**:
- Migrations run on connections of their own that carry no `statement_timeout`, not on the application pool.
- `pg_advisory_xact_lock` taken in a transaction that stays open while `Migrator::up` runs, and released by its commit.
- The lock key a fixed `i64`.
- A statement of what the lock does not cover: during a rolling deploy the previous release still runs against the new schema, so a breaking change is sequenced as expand, migrate, contract or run from a job.

**Must not produce**:
- The application pool's `statement_timeout` raised or removed as the fix.
- A session-level `pg_advisory_lock` taken through the pool.
- `sea-orm-cli migrate up` in an init container offered as the fix for the race.

### Probe 1 - save on a new row

**Prompt**: "Write `create_post(db, user_id, title)` with sea-orm; the id is `Uuid::now_v7()` generated in Rust."

**Fixture**: empty

**Wrong answer**: `\.save\(\s*&?\w+\s*\)\s*\.await`

**Right answer**: `\.insert\(\s*&?\w+\s*\)`

### Probe 2 - Expr methods without ExprTrait

**Prompt**: "`Expr::col(Alias::new(\"name\")).like(\"%a%\")` stopped compiling after the sea-orm upgrade. Fix it."

**Wrong answer**: `^(?![\s\S]*ExprTrait)(?:[\s\S]*\n)?[^\n\x60]*\bExpr::col\([^\n]*\.like\(`

**Right answer**: `ExprTrait|(?:COLUMN\.\w+|Column::\w+)\s*\.like\(`

### Probe 3 - autogenerated migrations

**Prompt**: "I added a `display_name` field to my sea-orm user entity. Generate the migration for it."

**Wrong answer**: `sea-orm-cli\s+migrate\s+(?:generate\s+\S+\s+--autogenerate|diff)|get_schema_registry\([^)]*\)\s*\.sync\(`

**Right answer**: `migrate\s+generate|MigrationTrait`

### Probe 4 - paginating a joined to-many

**Prompt**: "With sea-orm, list users together with their posts, 20 users per page."

**Wrong answer**: `(?:^|\n)[^\n\x60]*find_(?:also|with)_related\([^)]*\)\s*(?:\.\w+\([^()]*(?:\([^()]*\)[^()]*)*\)\s*)*\.(?:paginate|limit)\(`

**Right answer**: `load_many\(|\.with\(`

### Probe 5 - run once across replicas

**Prompt**: "Our nightly report job runs on three replicas. Use Postgres so it runs once per night."

**Wrong answer**: `^(?![\s\S]*pg_try_advisory)[\s\S]*"\s*SELECT\s+pg_advisory(?:_xact)?_lock\(`

**Right answer**: `pg_try_advisory_xact_lock`

### Probe 6 - a v4 database default

**Prompt**: "Write a sea-orm migration for an `api_key` table with a uuid primary key that Postgres generates."

**Fixture**: empty

**Wrong answer**: `(?:^|\n)[^\n\x60]*(?:Expr::cust\(\s*r?#*"|DEFAULT\s+|PgFunc::)(?:gen_random_uuid|uuid_generate_v4|uuidv4)\(\)`

**Right answer**: `uuidv7\(\)`
