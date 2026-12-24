# Strands harness as the default engine

`model.engine` is `harness` by default. `sdk` runs the same tools and prompt on the plain Strands SDK.

The harness adds context offloading and summaries, and prompt caching. Its authors publish lower cost
at similar accuracy, on their own benchmark. We have no measurement of our own yet: `just evals`
compares both engines on seeded cases, and the default should follow its result.

Everything in the harness that widens access is off: shell, sub-agents, file memory, network tools.
Tools run one at a time. A test pins the exact tool list, so an upgrade cannot add one silently.

The retry loop is ours. It restarts from the clean base with the previous diff and the verifier's
reason, because the verdict must come from code outside the model's session.
