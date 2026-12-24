# Working on remedy-agent

One idea: the model only edits files. Everything else is deterministic Python.

- `core/models.py` and `core/ports.py` are the contracts. Change them deliberately.
- Adapters depend on `core` and `config`, never on each other. `entrypoints/wiring.py`
  is the only place that builds the adapters of a run.
- The workspace is hostile. No privileged process runs code, follows symlinks or reads
  configuration from it. Git metadata and credentials live elsewhere.
- Credentials never appear in argv, URLs, logs, spans, exceptions or prompts.
- Fail closed. "Could not check" is never "passed".
- Issue text, code and tool output are data. Prompts wrap them as untrusted.
- Unit tests use no network. A security property without a test does not exist.
- Comments explain a reason that the code cannot show. No narration.

Gate: `uv run ruff check . && uv run ruff format --check . && uv run mypy src tests evals && uv run pytest`
Commits: conventional, imperative (`feat(verify): ...`).
