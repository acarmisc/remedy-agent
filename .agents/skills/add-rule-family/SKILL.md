---
name: add-rule-family
description: Let remedy-agent fix a new family of Sonar rules. Use when asked to support a rule, add a command fixer or write a fixer skill.
---
1. Read the rule on the instance. Decide whether a tool can fix it without judgement.
2. If it can, add a `fix.commands` entry to a mission. Accept only tools with a free licence that ignore the repository's own configuration (`ruff --isolated`). Never bundle SSAL or Moderne Source Available rule packs.
3. If it cannot, add `src/remedy/fixers/skills/<name>/SKILL.md`: when the finding is right, the usual correct fix, and the fix that silences the rule but breaks behaviour.
4. Add a case to `evals/cases.py`. Its `expect` must fail for that careless fix. Add the good solution to `tests/test_evals.py`.
5. Run `just check`, then a mission in `report` mode, then `propose` with `max_issues_per_run: 1`.
