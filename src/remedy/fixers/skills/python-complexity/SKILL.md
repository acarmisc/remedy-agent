---
name: python-complexity
description: Fix Sonar findings about cognitive complexity, too many branches, too many parameters, or long functions in Python. Use when an issue reports a function as too complex. Explains safe extraction, guard clauses and when to decline.
---

# Complexity in Python

Sonar's cognitive complexity counts nesting. Each `if`, loop, `except`, boolean operator sequence and nested block adds to the score, and nesting multiplies it. Lowering the score means reducing nesting first, then splitting the function.

## Safe reductions, in order
1. Guard clauses: invert a condition at the top and return or continue early, so the main path is not nested. Keep the behaviour identical, including the value returned on each path.
2. Flatten `else` after `return`: `if x: return a` followed by `else:` can drop the `else`.
3. Replace nested loops with a comprehension or a helper only when the result is clearly simpler.
4. Extract a helper for a self-contained block with a clear name. Pass what it needs as arguments. Do not pass the whole object just to save parameters.
5. Combine repeated conditions into one named boolean, but keep short-circuit order, because a later operand may depend on an earlier one.

## Rules for extraction
- The helper must not change order of side effects, exceptions or returned values.
- Keep private helpers private: prefix with an underscore and place them near the caller.
- Do not extract into a new module. Keep the change local.
- Do not rename the original function or change its signature.

## Too many parameters
- Do not remove parameters that callers pass. Changing a public signature breaks callers. Decline and explain if the fix needs a dataclass or a call-site change across modules.

## Wrong fixes to avoid
- Splitting one function into several that each call the next, so the flow is harder to follow.
- Moving code into a lambda or a nested function only to change the score.
- Removing error handling or validation to reduce branches.
- Changing comparison semantics, for example `is` to `==`, while restructuring.

## When to decline
- Reducing complexity would change behaviour that the tests do not cover and you cannot verify by reading.
- The function is a state machine or a parser where the branches are the specification.
- The only reduction available changes a public signature.
