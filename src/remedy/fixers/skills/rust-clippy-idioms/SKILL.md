---
name: rust-clippy-idioms
description: Fix Clippy and Sonar findings in Rust that have idiomatic replacements, such as needless clones, redundant closures, manual map or unwrap_or patterns, unnecessary references, and needless returns. Use for Rust issues about style or redundant code. Covers what must not change.
---

# Clippy idioms in Rust

## Typical findings and fixes
- `clone()` on a value that is not used afterwards, or on a `Copy` type: remove the clone or pass by reference when the callee takes `&T`.
- Redundant closure `.map(|x| f(x))` becomes `.map(f)` when the signature matches exactly. Check for auto-deref and generics before changing it.
- `match opt { Some(x) => Some(f(x)), None => None }` becomes `opt.map(f)`.
- `if let Some(x) = o { x } else { default }` becomes `o.unwrap_or(default)`. If `default` has a cost or side effect, use `unwrap_or_else(|| ...)`.
- `return x;` as the last statement becomes `x`.
- `&String` or `&Vec<T>` parameters become `&str` or `&[T]` when the function only reads them.
- `x.len() == 0` becomes `x.is_empty()`, but only when the type provides `is_empty`.
- `iter().count()` on a slice becomes `len()` when it is the same value.
- Needless borrow `&` in a call that auto-references: remove it.

## Must not change
- Public function signatures in a library crate. Changing `&String` to `&str` in a `pub` function keeps ordinary call sites compiling, but it changes the function's type, which breaks code that stores it as a function pointer or implements a trait with that signature. Check `pub` items before changing a parameter type.
- Behaviour of `unwrap_or` versus `unwrap_or_else` when the default expression has side effects.
- Lifetimes that the compiler needs to keep a borrow valid.

## Wrong fixes to avoid
- `#[allow(clippy::...)]`, `#[allow(dead_code)]`, or a crate-level `#![allow]`. Those hide the finding. Fix the code.
- Adding `.clone()` to satisfy the borrow checker when a reference would work.
- Replacing an explicit `match` that is clearer than the combinator chain. Keep the match when it reads better.

## Verification
- After edits, run the check named build, then test, through `run_check`. Clippy-driven changes must compile. Changing a type can break callers in other crates.

## When to decline
- The idiomatic replacement changes a public type.
- The finding is in generated code or a macro expansion you cannot edit.
