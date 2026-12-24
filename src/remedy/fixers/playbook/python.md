# Language

- Check the Python version under "Project" before you use newer syntax: `X | Y` in runtime annotations and `zip(strict=)` need 3.10, `asyncio.TaskGroup`, `asyncio.timeout`, `datetime.UTC` and `except*` need 3.11, `type` statements and `def f[T]` need 3.12. Without a stated version, stay at 3.9 syntax.
- `x or default` replaces every falsy value (0, "", [], False), `default if x is None else x` only None. Never swap one for the other.
- `except Exception` does not catch `KeyboardInterrupt`, `SystemExit` or, since 3.8, `asyncio.CancelledError`.
- Generators are lazy and single use. Turning a list into a generator is safe only when it is consumed once, at once, with no `len()` or index.
- Function signatures of overrides, protocol members, callbacks, fixtures, routes, signal handlers and click or Celery functions belong to the framework.
- Annotations can run: Pydantic, dataclasses, FastAPI and SQLAlchemy read them. A type change there changes behaviour, and an import used only there is used.

## S1481 S1854 S4487
Remove the binding, keep the call: `first = next(it)` becomes `next(it)`, because the call may consume, log or write. In unpacking, use `_` for the unused part, or `*_`; do not index instead. Look for `locals()`, f-string debugging and `nonlocal` first. For S1854 check `except` and `finally`: a value assigned before `try` can be read there.

## S1128 S5603 S1144 S3985
Search the whole repository for the name, strings included. Decline for registration side effects (models, signals, plugins), `TYPE_CHECKING` names used in annotations, and `__init__.py` re-exports.

## S1172
Remove a parameter only from a private function whose every call you found. Watch for positional calls: removing one shifts the rest. Leave overrides, callbacks and framework hooks alone and decline.

## S1066 S9154
Merge with `and` only if neither `if` has an `else` and nothing stands between them. Keep the order, since the second test may depend on the first. Put parentheses around an `or`. Parenthesised multi-line `with` needs 3.10.

## S1192
Extract a constant only when the copies mean the same thing and change together. Name it by meaning, not value. Leave log messages, dictionary keys of an external format and short words alone, and decline if nothing better than `STRING_1` fits.

## S107
The signature is an interface. Private function: group values that travel together in a dataclass and update every call. Public function: decline.

## S3776
Guard clauses first, then one extracted helper per nested block, named by purpose. Do not touch the order of side effects. A helper that needs five locals and returns three is the wrong cut. Early `return` skips a trailing `finally`-like cleanup written after the branch: check the end of the function.

## S3358
Use `if`/`elif` statements or a small function. Keep the evaluation lazy: a dictionary lookup evaluates every value.

## S1871 S3923
Identical branches are often a copy-paste bug. If the surrounding names suggest that one branch should differ, decline and say so. Otherwise join the conditions with `or`, without passing over a branch in between.

## S1862
The second branch can never run. Find the condition that was meant, from its body and the neighbours. If it is not evident, decline: deleting the branch hides the bug.

## S4144
Let one function call the other, or delete a private one and update its callers. Two public names that agree by chance today stay: decline.

## S108 S1186 S2772
An empty body needs its reason, not a `pass`. Write a comment that states a fact you verified, or raise `NotImplementedError` only if nobody calls it. Abstract methods and protocol stubs may be `...` or a docstring.

## S112 S5709 S5632
Raise the closest existing exception of the project or a built-in one (`ValueError`, `TypeError`, `RuntimeError`). Look for `except Exception` and tests that match the old type. A new class derives from the class that callers already catch.

## S5754 S7497
Catch the narrow type. If the handler must be broad, add a clause that re-raises first: `except asyncio.CancelledError: raise`, or do the cleanup and end with a bare `raise`. Bare `except:` becomes `except Exception:` only where swallowing interrupts was not the point.

## S1143 S5704 S5706
`return`, `break` or `continue` in `finally` discards the exception in flight. Move it after the `try` statement. This makes hidden errors visible: say so in the summary. In `__exit__`, return False or nothing instead of re-raising. A bare `raise` in `finally` fails when no exception is active: move it into an `except` clause.

## S5713 S1045
Order handlers from subclass to superclass. `IOError`, `EnvironmentError` and `socket.error` are `OSError`; `asyncio.TimeoutError` is `TimeoutError` only since 3.11, so on older versions both are needed.

## S2737
A handler that only re-raises can go, unless a later, broader clause would then catch the exception.

## S5717 S8685
Default to `None` and create the object inside the function. If callers may pass None on purpose, use a private sentinel. If the shared default is a cache, decline. For dataclass fields use `field(default_factory=list)`.

## S1515
Bind the loop variable: `lambda x=x: ...` or `functools.partial(f, x)`. A default argument changes the signature; if the caller passes positional arguments, `partial` is the right one. No bug exists when the function runs inside the same iteration, but binding is still safe.

## S5806
Rename the local variable at every use in its scope. A parameter is part of the interface for keyword callers: decline unless private.

## S1244 S6727
`math.isclose(a, b)` uses a relative tolerance, so it is False for any non-zero value compared with 0: pass `abs_tol` there. Choose the tolerance from the domain, or decline. Comparison with an exact sentinel that was assigned, not computed, is correct code. Money belongs in `Decimal`.

## S5795 S5796 S5727 S3403
`is` is for None, True, False, sentinels and enum members. Changing `is` to `==` calls `__eq__`, which NumPy and pandas overload. An always-false comparison often hides a wrong type: find out which side is wrong first.

## S1940 S2761
`not a == b` becomes `a != b`. With NaN, `not a < b` is not `a >= b`: leave float orderings alone. Sets also have no total order.

## S3984 S905 S2201
A missing `raise` or a missing assignment is a bug. Decide which one was meant from the code around it: `s.strip()` needs `s = s.strip()`. If deleting and completing are both plausible, decline.

## S930 S5549 S5655 S5607 S5644 S5756 S5642
These report a crash. Follow the definition of the callee and fix the wrong side, usually the call. Do not add a `try`, a `hasattr` or a cast to quiet it. Decline if decorators or metaclasses change the signature.

## S3457 S2275
Placeholders and arguments must match. In logging calls keep lazy `%s` arguments and do not switch to f-strings.

## S125
Delete commented-out code. Keep prose, examples, doctests, type comments and licence text.

## S1135 S1134
Never delete a TODO to close the issue. Do the task if it is small and clear, otherwise decline.

## S5843 S5852 S8786
Backtracking explodes when two adjacent or nested quantifiers can match the same text: `(\w+\s?)*`, `.*.*=`, `(a|a)*`. Make each character match in one way only: `(\w+\s?)*` accepts the same text as `(?:\w+(?:\s\w+)*\s?)?`, and a negated class such as `[^"]*` replaces `.*?`. Possessive quantifiers and atomic groups need 3.11. Prefer string methods where they do the job. The new pattern must accept and reject the same inputs: try edge cases (empty, trailing separator, newline) against both.

## S5850 S6035 S5869 S6397 S6353 S6326 S6331 S6396 S5361
`^a|b$` means `(^a)|(b$)`: group as `^(?:a|b)$` only if that was meant. `\d` and `\w` match Unicode digits and letters in `str` patterns, so `[0-9]` to `\d` widens the match unless `re.ASCII` is set. Capturing to non-capturing groups renumbers references and changes `findall`, `split` and `groups()`. `re.sub` to `str.replace` needs a pattern with no metacharacters and a replacement with no backslash.

## S6903 S6882 S6887 S6890
`utcnow()` becomes `datetime.now(timezone.utc)`, which is aware. Ordering or subtracting naive and aware values raises `TypeError`, `==` between them is silently False, and `isoformat()` gains `+00:00`. Follow the value to every comparison, column and serializer. Change all of them or decline. `pytz` zones need `localize()`, never `tzinfo=`; `zoneinfo` accepts `tzinfo=`.

## S7483 S7484 S7486 S7487 S7488 S7489 S7493 S7499 S7501
Never block the event loop. `time.sleep` becomes `await asyncio.sleep`, `requests` becomes the async client the project already has, file and process work goes to `asyncio.to_thread` (3.9) or the asyncio equivalent. Use what the project uses: anyio, trio and asyncio do not mix. A new await point lets other tasks run: check shared state between read and write.

## S7502
Keep a reference: add the task to a set that outlives it and call `task.add_done_callback(tasks.discard)`, or use a `TaskGroup` (3.11). A `TaskGroup` waits for the tasks, so it changes fire-and-forget into wait.

## S7503
Dropping `async` makes every `await f()` fail, and overrides, routes and fixtures may need it. FastAPI runs a plain `def` route in a thread pool. Change it only if you can update every caller, otherwise decline.

## S7492 S7494 S7496 S7498 S7500 S7504 S7505 S7506 S7508 S7510 S7511 S7512 S7516 S7517 S7519
Mechanical, with these exceptions. Keep `list(d)` or `list(d.items())` when the loop adds or removes entries. `any([...])` to a generator stops at the first hit, which skips later side effects. `dict.fromkeys(keys, [])` shares one list. `sorted(x, reverse=True)` keeps the order of equal items, reversing afterwards does not. `set` loses order.

## S8500
Defining `__eq__` sets `__hash__` to None: check use in sets and as dictionary keys.

## S8508 S8516 S8518 S8519 S8520 S8521
`itertools.groupby` groups are consumed with the outer iterator: use `list(group)` before moving on. `next(iter(x))` raises `StopIteration`, not `IndexError`, on empty input: inside a generator that becomes `RuntimeError`.

## S8572
`logging.exception(msg)` only inside a handler. It already adds the traceback: drop `exc_info=True` and the exception from the message.

## S2208
Replace `*` with the names used. Check that nobody imports them through this module.

## S6660 S6659 S8513
`type(x) == T` to `isinstance(x, T)` starts to accept subclasses: `bool` is an `int`, `datetime` is a `date`. If the exact type was the point, use `type(x) is T`. `x[:n] == "ab"` equals `x.startswith("ab")` only when `n` is 2, the length of the literal; any other `n` may be a bug.

## S6546 S6792 S6794 S6795 S6796
Needs the right Python version. `Union` read at run time (Pydantic, dataclass tools, `cast`) needs 3.10 for `|`, even with `from __future__ import annotations`. `type X = ...` creates a lazy alias object, not the type: `isinstance(x, X)` breaks.

## S6709 S6711 S6714 S6725 S6729 S6730 S6734 S6735 S6741 S6742
`np.random.default_rng(seed)` gives other numbers than `np.random.seed(seed)`: results and snapshots change, so decline if any test or stored result depends on them. `x == np.nan` becomes `np.isnan(x)`. Replacing `inplace=True` needs the assignment `df = df.op()`; on a function parameter the caller then no longer sees the change. For `merge`, state `how`, `on` and `validate` as they behave today (`how="inner"`), and take `validate` from known keys only.

## S6969 S6971 S6972 S6973 S6974 S6978 S6982 S6983 S6985
Model code: keep today's effective values when you make a default explicit. `torch.load(..., weights_only=True)` rejects files that hold arbitrary objects: check how the file is saved. `model.eval()` changes dropout and batch norm, so use it for inference only.

## S5899 S5905 S5914 S5863 S5915 S5778 S5779 S5845 S5906 S9073
A test finding usually means that the test checks nothing. Fix it so that it can fail. In `pytest.raises` keep only the call that should raise. If the repaired test fails, the product has a bug: say so and decline. Test files are editable only if the mission allows it.

## S6552 S6553 S6556 S6559 S6560 S6863 S6965 S8370 S8371 S8374
Django: `null=True` removal needs a migration, so decline without one. `exclude` or `"__all__"` to an explicit `fields` list must name exactly the fields the form shows today. Order decorators so that `@route` or `@receiver` is outermost. Flask error handlers return the status they show.

## S8389 S8396 S8397 S8400 S8401 S8409 S8410 S8411 S8413 S8414 S8415
FastAPI and Pydantic v2: `Optional[X]` without a default is required, so adding `= None` changes the public contract; confirm it with the callers or decline. With `Annotated`, the default moves after `=` and `Depends` goes inside. Middleware added last runs first.

## S7613 S7614 S7617 S7618 S7619 S7620 S7621 S7622 S7608 S6243
Lambda and boto3: create clients outside the handler. Use paginators for `list_*` and `describe_*`. Catch `ClientError` and branch on `exc.response["Error"]["Code"]`. Do not invent a bucket owner id: decline.

## S2077
Bind parameters with the driver's own style: `%s` for psycopg and MySQL, `?` for sqlite3, `:name` for SQLAlchemy `text()`. Identifiers cannot be bound: use an allow-list or the driver's identifier quoting (`psycopg.sql.Identifier`). `IN` needs one placeholder per value and a decision for the empty list.

## S2245 S4790 S5344 S2053 S4426 S5542 S5547 S3329 S5659 S4830 S5527 S4423
`secrets` for tokens. For passwords use the hasher the project has (argon2, bcrypt, scrypt, or PBKDF2 with a high count), never a bare SHA. MD5 or SHA-1 as a cache key or checksum: `usedforsecurity=False` (3.9) states it and keeps the value. Changing the hash, cipher or mode of stored data needs a migration: decline. Never turn certificate checks off, and pass the CA bundle instead.

## S2068 S6418 S6437 S6779 S6781 S7625 S2115
Read the value from the configuration the project already uses, and fail at start when it is missing: no fallback to the old value. Say that the secret is in the git history and must be rotated.

## S5443 S5445 S2612 S7448
`tempfile.NamedTemporaryFile`, `mkstemp` or `TemporaryDirectory`, not a fixed name in `/tmp`. Modes are octal: `0o600`, never `600`.
