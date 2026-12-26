# Language

- Read "Project" for the edition, MSRV and dependencies before using newer syntax (`let ... else` 1.65, `OnceLock` 1.70, `async fn` in traits 1.75, `LazyLock` 1.80, `is_none_or` 1.82). Without a stated version, keep the syntax and APIs the crate already uses.
- `?` propagates `Err` or `None`. In a function returning `Result`, convert with `From` or `map_err` that keeps the source. Do not change a function's return type to make `?` fit.
- `unwrap()` and `expect()` panic in library code. Use `ok_or(...)?`, `ok_or_else(...)?`, `map_err`, or a `match`; `expect("message")` still panics. Keep `unwrap()` only when it is provably infallible and a comment says why. In tests and examples it is normal.
- Never hide a real failure with `unwrap_or_default()`, a fallback `unwrap_or(...)`, `.ok()`, or `let _ = ...`. Propagate it or handle it explicitly. A deliberate ignore (best-effort cleanup) needs a short comment and logs or counts if the crate already does.
- Preserve the cause: `map_err(|_| E::Io)` drops the source. Use `map_err(E::Io)` (no redundant closure), implement `From`, or keep `.source()` when wrapping. Use the crate's error enum or `thiserror`; add no dependency. Do not change messages that tests or callers match.
- `panic!`, `unreachable!`, `todo!`, `assert!`, indexing `v[i]`, slicing and division panic on reachable input. Return an error or use `get()`, `get_mut()`, `checked_*`, `split_at_checked` (1.80); panic only where the type proves the invariant.
- Borrowing: take `&T`, `&str` or `&[T]` when the callee only reads, and clone only when ownership is needed. Do not add `.clone()` to satisfy the borrow checker when a reference works; restructure the borrow instead.
- Public API: `pub` items, trait impls, error variants, re-exports and serde names are contracts. Search the whole workspace before changing a signature or type; decline if callers, function pointers or trait signatures would break.
- Never add `#[allow(...)]`, `#[expect(...)]`, `#![allow]`, `#[cfg_attr(..., allow(...))]`, `#[ignore]`, or lower a lint in config to silence a finding. The policy rejects suppressions; fix the code.
- Unsafe code: do not add `unsafe` or use an `unsafe` block to bypass a lint. Use safe standard methods first. If existing unsafe must change, preserve its invariants and `SAFETY:` comment; decline if the only fix needs unsafe judgement.
- Tests: `unwrap` and `expect` are normal there. Fix library code, not tests, to satisfy a library finding. Do not weaken assertions, add `#[ignore]`, or edit tests when `allow_test_changes` is off; decline for test-only findings.

## * result-unwrap-expect

- In a function returning `Result`, use `?` with a `From` conversion or `map_err` that keeps the cause.
- `expect("message")` in library code still panics. Replace it with `ok_or(Error::...)?`, `ok_or_else(...)?`, or a typed error when the caller can handle failure.
- Keep `unwrap` when it is provably infallible and a comment explains why. Prefer restructuring so the type proves it, for example matching on the value.
- Do not replace `unwrap()` with `unwrap_or_default()` when a default would hide a real failure.
- Do not convert every error into `anyhow::Error` or `Box<dyn Error>` in a library crate: it changes the public API. Use the existing error type or enum; add no dependency.

## * ignored-results

- `let _ = fallible();` hides the error. Propagate with `?`, or handle the error explicitly.
- `.ok();` on a `Result` is the same problem. Decide whether to propagate or handle it.
- If ignoring is deliberate (for example best-effort cleanup), say so in a short comment and log or count it if the crate already does.
- Do not add `#[allow(unused_must_use)]`; fix the call.

## * preserving-errors

- `map_err(|_| MyError::Io)` drops the source. Keep it with `map_err(MyError::Io)` (a redundant closure would be flagged by Clippy), or implement `From` and use `?`.
- When wrapping another error, keep it as a source (`#[source]` or `#[from]` with `thiserror`, or `Error::source`). Do not stringify the cause.
- Use `thiserror` or the existing error enum of the crate. Do not add a dependency.
- Do not change error messages that tests or callers match on.

## * panics-and-indexing

- Index access `v[i]` and slices in library code: use `get(i)` (or `get_mut`) and return an error when that is the behaviour the caller expects.
- `panic!`, `unreachable!`, `todo!` or `assert!` in code reachable from input: return an error instead, unless the invariant is enforced by the type.
- Check division and modulo by zero, and use `checked_*` for integer arithmetic when input can overflow.

## * ownership-and-idioms

- `clone()` on a value that is not used afterwards, or on a `Copy` type: remove the clone, or pass by reference when the callee takes `&T`.
- `&String` or `&Vec<T>` parameters become `&str` or `&[T]` when the function only reads them. Check `pub` items first.
- Redundant closure `.map(|x| f(x))` becomes `.map(f)` only when the signature matches exactly. Check auto-deref and generics before changing it.
- `match opt { Some(x) => Some(f(x)), None => None }` becomes `opt.map(f)`.
- `if let Some(x) = o { x } else { default }` becomes `o.unwrap_or(default)`. If `default` has a cost or side effect, use `unwrap_or_else(|| ...)`.
- `return x;` as the last statement becomes `x`.
- `x.len() == 0` becomes `x.is_empty()`, but only when the type provides `is_empty`.
- `iter().count()` on a slice becomes `len()` when it is the same value.
- Remove a needless borrow `&` in a call that auto-references only when method resolution and deref do the same.
- Must not change: public function signatures, `unwrap_or` versus `unwrap_or_else` when the default has side effects, lifetimes the compiler needs, or an explicit `match` that reads clearer than a combinator chain.
- Do not add `.clone()` to satisfy the borrow checker when a reference would work.

## * public-api

- Changing a `pub` function signature (`&String` to `&str`, adding or removing parameters, return type, generics, `impl Trait`) keeps ordinary call sites compiling but changes the function's type. It breaks code that stores it as a function pointer or implements a trait with that signature. Check every `pub` item and workspace caller; decline if it breaks callers.
- Do not change public types, error variants, trait methods, re-exports or serde/display names to satisfy a lint.

## * unsafe-and-suppressions

- Never introduce `unsafe` to make a finding go away or to skip a checked API. Existing `unsafe` keeps its `SAFETY:` invariant and preconditions; decline if the fix needs unsafe judgement.
- Wrong fixes to avoid: `#[allow(clippy::unwrap_used)]`, `#[allow(unused_must_use)]`, `#[allow(dead_code)]`, `#![allow(...)]`, `#[expect(...)]`, `#[cfg_attr(..., allow(...))]`, `#[ignore]`. The diff policy rejects added suppressions and skipped tests.
- Also wrong: lowering a lint in `Cargo.toml` or `.cargo/config.toml` (protected build inputs), or adding a dependency to avoid fixing the code.

## * tests

- `unwrap` and `expect` in tests and examples are normal. Do not change test code to satisfy a library finding.
- A test finding usually means the test checks nothing or skips silently. Fix it so it can fail, without `#[ignore]` and without weakening an assertion. If the repaired test exposes a product bug, report it and decline.
- Test files are refused unless the mission allows test changes; decline if the fix needs a test edit.

## * when-to-decline

- The correct handling needs a decision about what the caller should do on failure.
- Changing the error type, public signature or public type would break a public API.
- The finding is in generated code or a macro expansion you cannot edit.
- The only fix would need `unsafe`, a suppression, or weakening a test.
