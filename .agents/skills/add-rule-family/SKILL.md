---
name: add-rule-family
description: Let remedy-agent fix a new family of Sonar rules. Use when asked to support a rule, add a command fixer or extend the playbook.
---
1. Read the rule on the instance. Decide whether a tool can fix it without judgement.
2. If it can, add a `fix.commands` entry to a mission. Accept only tools with a free licence that ignore the repository's own configuration (`ruff --isolated`, `biome --config-path`). Never bundle SSAL or Moderne Source Available rule packs.
3. Add or extend a section in `src/remedy/fixers/playbook/<language>.md`, headed by the rule keys: the correct fix, the fix that silences the rule but breaks behaviour, and when to decline. State facts you ran, not facts you remember.
4. Add a case to `evals/cases.py`. Its `expect` must fail for that careless fix. Add the good solution to `tests/test_evals.py`.
5. Run `just check`, then a mission in `report` mode, then `propose` with `max_issues_per_run: 1`.
