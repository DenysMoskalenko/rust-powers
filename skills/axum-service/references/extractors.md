# Errors, extractors and rejections

- [AppError and ErrorBody](#apperror-and-errorbody)
- [Valid, ValidQuery and Path](#valid-validquery-and-path)
- [Rejection types and status codes](#rejection-types-and-status-codes)
- [Handler argument order](#handler-argument-order)
- [Other ways to customise a rejection](#other-ways-to-customise-a-rejection)

## AppError and ErrorBody

`error.rs` is the only file in the service that chooses an error status. Services return
`AppError`, `DbErr` or `anyhow::Error`; `#[from]` lifts the last two, and `?` in a handler does the
rest. A domain error enum reaches `AppError` through a hand-written `impl From` that maps each
case onto an existing variant, never through `#[from]`, which would need a variant of its own. The
`REQUEST_ID` task-local is declared here and nowhere else; the request-id middleware scopes it,
and `ErrorBody::new` reads it.

```rust,verify
//! One error type for the whole service. Handlers return
//! `Result<T, AppError>`; `IntoResponse` is the only place an error status is chosen.
use axum::Json;
use axum::extract::rejection::JsonRejection;
use axum::http::{HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Response};
use serde::Serialize;
use utoipa::ToSchema;

#[derive(Debug, thiserror::Error)]
pub enum AppError {
    /// Body parsed but failed a `validator` rule.
    #[error("validation failed")]
    Validation(#[from] validator::ValidationErrors),
    /// Body was malformed, the wrong content type, or too large.
    #[error(transparent)]
    JsonRejection(#[from] JsonRejection),
    /// Anything else the client got wrong: an unparseable query string, a path
    /// segment that is not a uuid, a combination of parameters that cannot hold.
    #[error("{0}")]
    BadRequest(String),
    #[error("{0}")]
    NotFound(String),
    #[error("{0}")]
    Conflict(String),
    #[error("unauthorized")]
    Unauthorized,
    /// The caller is over a rate limit; `Some` becomes a `Retry-After` header.
    #[error("too many requests")]
    TooManyRequests { retry_after_secs: Option<u64> },
    /// A dependency this request cannot do without (a cache, a lock, a queue) is
    /// down. The string names it in the log; the client sees a constant.
    #[error("{0}")]
    Unavailable(String),
    #[error(transparent)]
    Db(#[from] sea_orm::DbErr),
    #[error(transparent)]
    Http(#[from] reqwest_middleware::Error),
    /// Anything unexpected. Never rendered to the client.
    #[error(transparent)]
    Other(#[from] anyhow::Error),
}

/// The wire shape of every error response, fallbacks included.
#[derive(Debug, Serialize, ToSchema)]
pub struct ErrorBody {
    #[schema(example = "validation failed")]
    pub error: String,
    /// Echoes `x-request-id` so a user-reported failure can be found in the logs.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub request_id: Option<String>,
    /// Field to messages for 422, absent otherwise.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub details: Option<serde_json::Value>,
}

impl ErrorBody {
    /// Picks up the request id of the request being served.
    pub fn new(error: impl Into<String>) -> Self {
        Self {
            error: error.into(),
            request_id: current_request_id(),
            details: None,
        }
    }
}

tokio::task_local! {
    /// Set once per request by the request-id middleware, so `IntoResponse` can
    /// reach the id without every handler threading it down.
    pub static REQUEST_ID: String;
}

fn current_request_id() -> Option<String> {
    REQUEST_ID.try_with(Clone::clone).ok()
}

impl AppError {
    fn status(&self) -> StatusCode {
        match self {
            // A body that parsed but broke the rules is 422.
            Self::Validation(_) => StatusCode::UNPROCESSABLE_ENTITY,
            // axum's rejection already knows its status, and it is four
            // different ones: 422 for the wrong shape, 400 for bad syntax, 415
            // for a missing `application/json`, 413 over the body limit.
            // Collapsing them into a hand-written 400 loses the last two.
            Self::JsonRejection(rejection) => rejection.status(),
            Self::BadRequest(_) => StatusCode::BAD_REQUEST,
            Self::NotFound(_) => StatusCode::NOT_FOUND,
            Self::Conflict(_) => StatusCode::CONFLICT,
            Self::Unauthorized => StatusCode::UNAUTHORIZED,
            Self::TooManyRequests { .. } => StatusCode::TOO_MANY_REQUESTS,
            Self::Unavailable(_) => StatusCode::SERVICE_UNAVAILABLE,
            // No connection to run the statement on: the pool is exhausted or
            // Postgres is unreachable. The request was fine and may be retried.
            Self::Db(sea_orm::DbErr::ConnectionAcquire(_) | sea_orm::DbErr::Conn(_)) => {
                StatusCode::SERVICE_UNAVAILABLE
            }
            // 23505 is a duplicate key and 23503 a missing or still-referenced
            // parent row: client problems, not server ones.
            Self::Db(err) => match err.sql_err() {
                Some(sea_orm::SqlErr::UniqueConstraintViolation(_)) => StatusCode::CONFLICT,
                Some(sea_orm::SqlErr::ForeignKeyConstraintViolation(_)) => {
                    StatusCode::UNPROCESSABLE_ENTITY
                }
                _ => StatusCode::INTERNAL_SERVER_ERROR,
            },
            // This service is fine; something it depends on is not.
            Self::Http(_) => StatusCode::BAD_GATEWAY,
            Self::Other(_) => StatusCode::INTERNAL_SERVER_ERROR,
        }
    }

    /// Logged once, here, where every failure passes through. A 5xx is an
    /// ERROR with the whole cause chain. A constraint the client tripped is a
    /// WARN: the line is what tells you which constraint fired, and a duplicate
    /// email must not page anyone.
    #[expect(
        clippy::cognitive_complexity,
        reason = "the lint counts what two tracing macros expand to; the logic is one if/else"
    )]
    fn log(&self, status: StatusCode) {
        if status.is_server_error() {
            tracing::error!(error = ?self, %status, "request failed");
        } else if matches!(self, Self::Conflict(_) | Self::Db(_)) {
            tracing::warn!(error = ?self, %status, "request rejected by a constraint");
        }
    }

    /// What the client is told. A `DbErr` or a reqwest error renders its whole
    /// cause chain, constraint names and connection strings included, so a 409
    /// and every 5xx answer with a constant picked by status, never with the
    /// error's own text.
    fn body(&self, status: StatusCode) -> ErrorBody {
        match (status, self) {
            (StatusCode::CONFLICT, _) => ErrorBody::new("conflict"),
            (StatusCode::SERVICE_UNAVAILABLE, _) => ErrorBody::new("service unavailable"),
            (StatusCode::BAD_GATEWAY, _) => ErrorBody::new("upstream request failed"),
            (StatusCode::INTERNAL_SERVER_ERROR, _) => ErrorBody::new("internal server error"),
            // The one `Db` status left: 23503, a parent row that does not exist.
            (_, Self::Db(_)) => ErrorBody::new("invalid reference"),
            (_, Self::Validation(errors)) => ErrorBody {
                details: serde_json::to_value(errors).ok(),
                ..ErrorBody::new("validation failed")
            },
            (_, other) => ErrorBody::new(other.to_string()),
        }
    }
}

impl IntoResponse for AppError {
    fn into_response(self) -> Response {
        let status = self.status();
        self.log(status);

        let mut response = (status, Json(self.body(status))).into_response();
        if let Self::TooManyRequests {
            retry_after_secs: Some(secs),
        } = self
        {
            response
                .headers_mut()
                .insert(header::RETRY_AFTER, HeaderValue::from(secs));
        }
        response
    }
}
```

`into_response` is three steps, each a method. `status` chooses the status. `log` writes the one
log line a failure gets: a 5xx at ERROR with the whole cause chain, and a constraint the client
tripped (a `Conflict`, a 23505, a 23503) at WARN, because that line is what tells you which
constraint fired and a duplicate email must not page anyone. No other 4xx is logged. `body`
chooses the text by status, which is how a 409 and every 5xx answer with a constant whatever the
variant holds.

`Db(DbErr::ConnectionAcquire(_) | DbErr::Conn(_))` is a 503 `"service unavailable"`, not a 500:
the pool is exhausted or Postgres is unreachable, so the request was fine and a client or a load
balancer may retry it. The arm sits above the general `Db` arm, and so does any other `DbErr`
case that deserves its own status.

The message affixes belong to the caller: `NotFound(format!("user {id} not found"))`, not
`NotFound("user")`, because the variants render `{0}` as-is.

`ValidationErrors` serialises as a map of field to an array of `{ code, message, params }`, and a
nested struct as an object instead of an array, so clients branch on array-versus-object to walk
nested errors. `code` is the stable machine key; `message` is `null` unless the rule sets one.

The generic `(_, other) => ErrorBody::new(other.to_string())` arm echoes axum's own rejection text for a
4xx (`Failed to deserialize the JSON body into the target type: age: invalid type: string "old",
expected u8 at line 1 column 12`). That publishes Rust field names and types, which is acceptable
for a client mistake and never happens for a 5xx or a 409, whose bodies are constants.

Give `ErrorBody` to utoipa on every fallible route:
`(status = 422, body = ErrorBody, description = "..")`. The 404
and 405 fallbacks in `build_router` answer in the same shape, so there is one wire shape for every
failure, including a wrong path.

### Extending the type

Add-on skills (a cache, a broker) never add a variant. They map their own error
onto what is here with one function: an unreachable or failed backend is `Unavailable(String)`
(503, the string logged), a provider or client rate limit is `TooManyRequests { .. }` (429), a
wiring bug is `Other(anyhow::Error)` (500), bad input is `BadRequest(String)` (400). 502 is only
ever `Http`, this service's own outbound call.

### A missing parent row: 23503

SQLSTATE 23503, `SqlErr::ForeignKeyConstraintViolation`, is a client error like 23505. Its status
depends on where the parent id came from:

- **A path segment** (`POST /users/{id}/posts`): the URL names a resource that does not exist, so
  the service classifies the `DbErr` and returns `NotFound(format!("user {id} not found"))`,
  documented as `(status = 404, body = ErrorBody, description = "..")`. Classifying a `DbErr` is `sea-orm-postgres`'s.
- **A body field** (`POST /posts` with a `user_id`): the `DbErr` reaches its arm in `status` and
  in `body` above, a 422 with the constant `"invalid reference"`, documented as
  `(status = 422, body = ErrorBody, description = "..")`, the same entry a validation failure uses.

A pre-flight `SELECT` is the fix for neither: it loses every race the constraint wins. The 422 body
is a constant because the constraint name is a schema detail. The rejection is still logged, at
WARN: 23503 also fires when a delete or update hits a row something still references, and when the
service chose a bad id itself, and neither is the client's mistake.

## Valid, ValidQuery and Path

```rust,verify
//! Extractors that reject with [`AppError`]. `Valid<T>` is the `Json<T>`
//! replacement, `ValidQuery<T>` the `Query<T>` one and `Path<T>` the
//! `axum::extract::Path<T>` one, so a failed rule or a malformed URL is an
//! `ErrorBody` with the same shape as every other error.
use axum::extract::{FromRequest, FromRequestParts, Query, Request};
use axum::http::request::Parts;
use serde::de::DeserializeOwned;
use validator::Validate;

use crate::error::AppError;

#[derive(Debug, Clone, Copy)]
pub struct Valid<T>(pub T);

// Extractors are plain `async fn` in a trait; `#[async_trait]` is a pre-0.8 pattern.
impl<S, T> FromRequest<S> for Valid<T>
where
    S: Send + Sync,
    T: DeserializeOwned + Validate,
{
    type Rejection = AppError;

    async fn from_request(req: Request, state: &S) -> Result<Self, Self::Rejection> {
        let axum::Json(value) = axum::Json::<T>::from_request(req, state).await?;
        value.validate()?;
        Ok(Self(value))
    }
}

/// A separate type, not a second impl on `Valid<T>`: one type cannot implement
/// both `FromRequest` and `FromRequestParts`, the blanket impls overlap.
#[derive(Debug, Clone, Copy)]
pub struct ValidQuery<T>(pub T);

impl<S, T> FromRequestParts<S> for ValidQuery<T>
where
    S: Send + Sync,
    T: DeserializeOwned + Validate,
{
    type Rejection = AppError;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let Query(value) = Query::<T>::from_request_parts(parts, state)
            .await
            // A query string that does not even deserialise is a 400; one that
            // deserialises and then fails a rule is the 422 below.
            .map_err(|rejection| AppError::BadRequest(rejection.body_text()))?;
        value.validate()?;
        Ok(Self(value))
    }
}

/// `axum::extract::Path<T>` rejects with a plain-text `Invalid URL: ...`, the one
/// 400 in the service that would not be an `ErrorBody`. This wrapper has no
/// validation of its own; it exists only to route that rejection through
/// [`AppError`].
#[derive(Debug, Clone, Copy)]
pub struct Path<T>(pub T);

impl<S, T> FromRequestParts<S> for Path<T>
where
    S: Send + Sync,
    T: DeserializeOwned + Send,
{
    type Rejection = AppError;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let axum::extract::Path(value) = axum::extract::Path::<T>::from_request_parts(parts, state)
            .await
            // A segment of the wrong type is the client's mistake: a 400
            // carrying axum's own text. The wrong arity or an unsupported type
            // is the handler signature's, which axum already calls a 500.
            .map_err(|rejection| {
                let text = rejection.body_text();
                if rejection.status().is_server_error() {
                    AppError::Other(anyhow::anyhow!("{text}"))
                } else {
                    AppError::BadRequest(text)
                }
            })?;
        Ok(Self(value))
    }
}
```

All three take `type Rejection = AppError`, which is the cheapest custom rejection there is: the
extractor fails, `AppError::into_response` renders the same body as every other failure. Import
`Path` from `crate::extract`, never from `axum::extract`: the one bare `Path<Uuid>` left in a
handler is the one route that answers `Invalid URL: ...` as `text/plain`.

Validator rules worth knowing: `#[validate(nested)]` recurses into a field that is itself
`Validate` (the bare `#[validate]` spelling is gone); `custom(function = f)` takes a quoted string
or a bare path and the function is `fn(&T) -> Result<(), ValidationError>`; `Option<T>` fields are
skipped when `None`. For a value that is constructed once and then valid everywhere, use a
`nutype` newtype instead — but never both on one field, because nutype's `Deserialize` rejects
before `validator` runs and the response loses its field map.

## Rejection types and status codes

| Rejection | Cause | Status here | `details` |
|---|---|---|---|
| `ValidationErrors` | parsed, failed a rule | 422 | field map |
| `JsonRejection::JsonDataError` | valid JSON, wrong shape or missing field | 422 | absent |
| `JsonRejection::JsonSyntaxError` | malformed JSON | 400 | absent |
| `JsonRejection::MissingJsonContentType` | no `application/json` | 415 | absent |
| `JsonRejection::BytesRejection` | body over `DefaultBodyLimit` (any other buffering failure is a 400) | 413 | absent |
| `QueryRejection` via `ValidQuery` | wrong type in the query string | 400 via `BadRequest` | absent |
| `PathRejection` via `Path` | wrong type in the URL (wrong arity is a 500) | 400 via `BadRequest` | absent |
| `TypedHeaderRejection` | missing or malformed `Authorization` | 401 via `Unauthorized` | absent |

The four `JsonRejection` statuses come from `rejection.status()`, not from a hand-written match:
axum's `composite_rejection!` already assigns each variant the status the RFC asks for, so a
client can branch on "send less" (413) and "set the header" (415) instead of reading prose out of
a 400.

Two shapes share the 422 status: a `Validation` failure carries the field map, a
`JsonDataError` carries only the prose `error`, so a client treats `details` as optional.

Since 0.8 `Query` and `Form` report the failing field through `serde_path_to_error`, `Path` tuples
check arity exactly, and `Json` rejects trailing characters after the document.

`Option<Query<T>>` does not compile in 0.8. `Option<T>` is an extractor only when `T` implements
`OptionalFromRequestParts`; `Query` does not, and the orphan rule stops a service from adding the
impl. The compiler says only that `Handler` is not satisfied. For a query string that may be
absent, make every field of the query struct optional, with `Option<T>` or `#[serde(default)]`,
and keep `ValidQuery<T>`: an empty query string then deserialises, and a malformed one is still a
400. `axum_extra::extract::OptionalQuery<T>` (feature `query`) is the stock extractor that yields
`None` when the URI has no query string at all; it rejects with its own type, so it needs the
same `AppError` mapping `ValidQuery` has.

## Handler argument order

`FromRequestParts` extractors read headers and the URI only and may appear any number of times.
The one `FromRequest` extractor consumes the body and must be the last argument.

```rust,ignore
// Wrong: body extractor before a parts extractor. The compiler says only
// "the trait bound `Handler<_, _>` is not satisfied", pointing at the route.
pub async fn update_user(
    Valid(body): Valid<UpdateUser>,
    Path(id): Path<Uuid>,
) -> Result<Json<UserResponse>, AppError> { todo!() }
```

Add `#[axum::debug_handler]` (the `macros` feature) above the handler and the error turns into
"consider moving this argument last". Reach for it first whenever a route stops compiling.

## Other ways to customise a rejection

Three levels, cheapest first:

1. Implement `From<SomeRejection>` on `AppError` and match the variant — what `AppError` does.
2. `axum_extra::extract::WithRejection<Json<T>, MyError>` (feature `with-rejection`) to reuse a
   stock extractor with a different rejection at one call site.
3. A newtype extractor with `type Rejection = AppError` — what `Valid` and `ValidQuery` are.
