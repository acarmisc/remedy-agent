---
name: rust-error-handling
description: Fix Sonar findings about unwrap, expect and panic in library code, ignored Results, and errors that lose their source in Rust. Use for issues about unwrap() or expect() on fallible values, let _ = on a Result, or map_err that drops the cause. Covers when panicking is acceptable.
---

# Error handling in Rust

## Replacing unwrap and expect
- In a function that returns `Result`, use `?` with a `From` conversion or `map_err` that keeps the cause.
- `expect("message")` in library code still panics. Replace it with `ok_or(...)?` or a typed error when the caller can handle the failure.
- Keep the `unwrap` when it is provably infallible and a comment explains why. Prefer restructuring so the type proves it, for example matching on the value.
- In tests and examples, `unwrap` is normal. Do not change test code to satisfy a library finding.

## Ignored results
- `let _ = fallible();` hides the error. Propagate with `?`, or handle the error explicitly. If the error is deliberately ignored (for example a best-effort cleanup), say so in a short comment and log or count it if the crate already does that.
- `.ok();` on a `Result` is the same problem. Decide whether to propagate.

## Keeping the cause
- `map_err(|_| MyError::Io)` drops the source. Keep it with `map_err(MyError::Io)` (a redundant closure would be flagged by Clippy), or implement `From` and use `?`.
- Use `thiserror` or the existing error enum of the crate. Do not add a dependency.
- Do not change error messages that tests or callers match on.

## Panics
- Index access `v[i]` in library code: use `get(i)` and return an error when that is the behaviour the caller expects.
- `panic!` or `unreachable!` in code reachable from input: return an error instead, unless the invariant is enforced by the type.

## Wrong fixes to avoid
- Replacing `unwrap()` with `unwrap_or_default()` when a default would hide a real failure.
- `#[allow(clippy::unwrap_used)]` or `#[allow(unused_must_use)]`. Fix the code.
- Converting every error into `anyhow` or `Box<dyn Error>` in a library crate, which changes its public API.

## When to decline
- The correct handling needs a decision about what the caller should do on failure.
- Changing the error type would break a public API.
