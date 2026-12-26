# Language

- Read "Project" and the nearest `go.mod` before changing syntax or API: its `go` directive, and `toolchain` when present, decide what compiles. `errors.Join`, `min`/`max` and `clear`, `for i := range n`, and the 1.22 loop-variable change all depend on that version. Without a stated version, stay at older syntax. Do not edit `go.mod`, `go.sum` or a `toolchain` line to make a fix compile.
- Exported names, signatures, struct fields and tags, method sets, error values and types, and package-level variables are API. Search the whole repository, tests included. A pointer receiver adds methods to the method set; changing receiver or parameter types is a breaking change.
- Handle and return errors. Wrap with `%w` only when callers use `errors.Is` or `errors.As`; wrapping changes equality and text. Do not swallow an error, replace it with `nil`, add `_ = call()`, or log and continue unless the surrounding code already does. Check named returns and shadowed `err` before changing a branch.
- Nil has a type: a nil slice marshals as `null`, an empty slice as `[]`; reading a nil map is safe, writing panics; a non-nil interface holding a nil pointer is not `== nil`. Never turn `nil` into a zero value or empty collection unless callers expect it.
- Concurrency changes must keep goroutine ownership and exit. Do not remove mutexes, atomics, `WaitGroup` calls, channel closes or buffer sizes to silence a finding. Adding `go` can race or leak; a `select` with `default` is non-blocking, without one it waits.
- Propagate the caller's `context.Context`. Do not replace it with `context.Background()` or `context.TODO()` inside a call chain, store a context in a struct, or ignore its error. A cancel function returned with a context must be called; `defer cancel()` right after creation is safe, deferring it in a loop is not.
- `defer` arguments are evaluated when the declaration runs, and the call runs at function return, not block exit, and still runs on panic. Moving a defer into a loop delays cleanup until the function returns. Do not move a defer across an error check.
- Keep interfaces at the consumer and implementation signatures unchanged. Type assertions need comma-ok or a checked type switch; `any` does not make a value safe.
- No suppression: never add `//nolint`, `//lint:ignore`, `//go:nosplit`, `//go:linkname`, build tags, or weaken a test. Do not invent behaviour to satisfy a rule. If the right fix needs a public API change or a decision you cannot verify from the repository, decline.

## S100 S117
Rename to `MixedCaps` or `mixedCaps`, with initialisms in one case (`ID`, `HTTP`, `URL`) as the neighbours do. Rename every use in scope, including shadowed returns and struct literals. Do not rename exported identifiers, methods, or parameters of exported functions: docs, callers and tools use those names. Interface names and names fixed by an external format stay; decline if the identifier is part of the public surface or generated code.

## S978
A local or parameter that shadows a predeclared name (`error`, `string`, `len`, `cap`, `copy`, `min`, `max`, `new`, `make`) hides it for the rest of the scope. Rename the binding to what it means and update every use in that scope; do not rename a different, outer binding. Careless: renaming only the declaration, or to another predeclared name, leaves the code broken or still hiding a builtin. Decline for generated code or when the name is a deliberate package/type alias used by export.

## S108 S1186 S4663
An empty block or function is often a required no-op or a forgotten body. If the repository shows the reason (interface method, callback, deliberate placeholder), put that fact in a one-line comment. Otherwise implement the missing work only when the surrounding code makes it clear; do not invent behaviour. For an empty multi-line comment, remove it or state a real fact. Decline when an empty hook is intentional, when generated, or when the correct body is unknown.

## S1763
Code after `return`, `panic`, `continue`, `break`, `goto` or an infinite loop cannot run. Delete only the unreachable statements, and then remove imports that became unused so the package still compiles. Careless: deleting a labelled statement or code reachable from another branch or build tag; check labels, `fallthrough`, closures and loops first. Decline when the block is generated, is a deliberate compile-time assertion, or when removing it would change exported declarations or build constraints.

## S1192
Extract a package-level `const` only when the copies mean the same thing and must change together, and name it by meaning, not by spelling. Do not combine literals that merely happen to match: JSON keys, struct tags, SQL, format strings, log messages, error texts and protocol headers can coincide and still need independent changes. Careless: extracting one constant with a typo or reusing a constant for a different field changes behaviour. Decline when no clearer name than `STRING_1` exists or the copies are in different packages with separate contracts.

## S1314
A leading zero on an integer literal is octal in Go: `0600` means 384, and `0o600` (Go 1.13+) means the same value in modern spelling. Rewrite to `0o` with the same digits, not to decimal `600`, which changes file modes and masks. Check the `go` directive first; older toolchains need the leading-zero form and the finding should be declined. Decline also if changing a literal changes a public constant's value or a generated file.

## S3776 S134
Reduce complexity with guard clauses and one helper per responsibility, named by purpose, preserving the order of side effects. Keep named returns, deferred calls, lock ownership and error values intact; extracting code can change a `defer` scope or skip cleanup on an early return. A helper needing many locals and returning many values is the wrong cut. Decline for generated code, table-driven validation whose flat cases are clear, or when a safe extraction is not evident.

## S107
For a private function whose every caller you found, group values that travel together into a struct and update all call sites; removing a trailing parameter shifts positional callers. Do not change exported functions, interface methods, callbacks or constructors used outside the package. Variadic functions and functional options are API changes, not cleanups. Decline for public functions and when callers are outside the repository.

## S1479 S1821
For a large or nested `switch`, extract a case body into a named function or replace a value switch with a map lookup only when every handler has the same lazy shape. Keep `fallthrough`, `default`, `break` labels and evaluation order; converting to a map can call nothing extra but changes missing-key behaviour and cannot express a type switch. Decline when the switch is exhaustive over an external enum, when cases have side effects or shared fallthrough, or when extraction obscures the table.

## S1110 S1125 S1940 S122 S2757
Remove parentheses only where precedence is unchanged; `(a + b) * c` and grouped boolean expressions need them. `x == true` becomes `x` only for a boolean, which Go enforces, and repeated evaluation must stay once. Invert a boolean check only when the two forms have the same short-circuit order and side effects; `!a && !b` is not a style swap for `!(a || b)` when calls are involved. Split statements onto separate lines without touching `for` header semicolons or labels. `x =+ 1` parses as `x = +1`, a reset to 1, not increment: `x += 1` is the likely fix, but confirm the intended arithmetic before changing `=` to `+=` or `-=`. Careless: removing parentheses or simplifying a condition changes grouping or which calls run. Decline when evaluation order or the intended operator is unclear.

## S1656 S1764 S1862 S1871 S3923 S4144
Identical sides, conditions or branches are often copy-paste bugs. First decide whether one side was meant to differ; if the surrounding names or data suggest a missing variation, decline rather than collapsing the code. `x == x` and `x != x` can be NaN tests for floats, so do not replace them with constants without checking the type. Self-assignment is usually a typo: remove it only if the target and expression truly have no side effects (map access and function calls can). Merge identical branches or functions only when conditions and bodies are pure enough that order and receiver method sets stay the same; a helper may serve private duplicates, but do not delete an exported wrapper if callers or interfaces use it. Decline when the duplicate looks like a bug, when conditions call functions that may change state, or when merging would alter error messages or exported behaviour.

## S1134 S1135
Never delete, reword or implement a `TODO` or `FIXME` just to close the finding; the marker records intended work that needs a plan. Decline and leave it in place. Remove it only if the repository proves the task is finished, and say where the proof is.
