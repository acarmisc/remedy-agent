---
name: python-resources-and-exceptions
description: Fix Sonar findings about files, sockets and locks that are not closed, and about exceptions that are swallowed, too broad, or raised badly in Python. Use for issues on open() without a context manager, bare or broad except clauses, pass in except blocks, or raise statements that lose the cause.
---

# Resources and exceptions in Python

## Resources
- Prefer a context manager: `with open(path, "rb") as handle:`. Use `contextlib.closing` for objects that only have `close()`.
- If a resource is returned to the caller, the caller owns it. Do not wrap the return in `with`, which would close it early. Decline if ownership is unclear.
- Keep the same mode, encoding and newline arguments as the original call. Changing `"r"` to `"rb"` changes the type of the data.
- Several resources in one function: nest the `with` statements or use one statement with commas. Do not close them manually in `finally` unless the code already does.

## Exceptions
- Bare `except:` catches `KeyboardInterrupt` and `SystemExit`. Change it to `except Exception:` unless the code must catch everything and re-raise.
- An `except` block that only does `pass` hides errors. Either narrow the type to the expected error and keep the `pass` with a comment that says why it is safe, or log and re-raise. Choose the narrowest type that the try body can raise.
- `raise NewError(...)` inside `except` loses the cause. Use `raise NewError(...) from exc`. Use `from None` only when the cause must not leak to callers.
- `return` or `continue` in `finally` swallows exceptions. Move it out of `finally`.
- Do not replace an exception with a generic message that hides its type when callers match on it.

## Wrong fixes to avoid
- Changing `except Exception` to `except BaseException`, or the reverse, without a reason.
- Wrapping a whole function in `try` to silence a finding.
- Closing a shared connection or file that other code still uses.

## When to decline
- Ownership of the resource is not clear from the code you read.
- The only fix would change which errors reach the caller, and callers depend on the old behaviour.
- The surrounding code relies on the swallowed exception for control flow, and a narrower type would still catch the same errors.
