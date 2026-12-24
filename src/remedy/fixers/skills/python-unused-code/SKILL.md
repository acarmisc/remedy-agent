---
name: python-unused-code
description: Fix Sonar findings about unused imports, variables, parameters, functions and dead branches in Python. Use when an issue says a name is unused, redundant, or unreachable. Covers when removal is safe and when it is not.
---

# Unused code in Python

## Before removing anything
- Search the whole repository for the name, not only the file. Use `search` with a word-boundary pattern such as `\bname\b`. Check `__all__`, `getattr` and `importlib` strings, decorators, entry points, and framework hooks (Django, pytest fixtures, FastAPI dependencies, Celery tasks). A name used only by a string or a framework convention is not unused.
- Check the module's public API. An unused name that is exported in `__all__` or imported by another module stays.
- Re-exports: an import in `__init__.py` that is listed in `__all__` is used. Do not remove it.

## Common fixes
- Unused import: delete the import line. If the import has a side effect the code depends on (registering a plugin, patching a module), decline and say so.
- `from x import a, b` with only `a` used: remove `b` from the list and keep the statement.
- Unused local variable: remove the assignment only when the right-hand side has no side effect. If it calls a function, keep the call and drop the binding: `_ = call()` is a suppression-looking pattern, so prefer `call()`.
- Unused function parameter: if the signature is part of an overridden method, a callback, or a protocol, keep it. Otherwise remove it and update every call site found by search. Do not rename it to `_param` just to silence the finding unless the codebase already does that.
- Unused private function or class: delete it after confirming no references. Do not delete public names.
- Unreachable code after `return`, `raise` or `continue`: remove the dead statements. Keep code that is reachable through `finally`.
- Constant branch such as `if False:` or a condition that the surrounding code already guarantees: simplify it, but only when you can prove the value from the code you read.

## Wrong fixes to avoid
- Adding `# noqa`, `# type: ignore`, `# pylint: disable` or `__all__` entries just to satisfy a checker.
- Removing a `try/except ImportError` fallback. Optional dependency paths look unused and are not.
- Deleting a name a test imports. Check the tests directory too.

## When to decline
- The unused name is a public API that other packages may import.
- Removing the name would change which module import has side effects.
- The finding is about a dynamic lookup that you cannot rule out by search.
