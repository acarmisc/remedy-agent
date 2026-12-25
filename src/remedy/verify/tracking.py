"""Matching issues across scans. Pure functions, no I/O.

Matching is one-to-one (multiset): two identical issues where one is fixed leave one
remaining. Tiers are tried in order, so a moved line keeps its identity through its
content hash instead of looking new.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass

from remedy.core.models import Issue

Tier = Callable[[Issue], Hashable]


@dataclass(frozen=True)
class Comparison:
    resolved: tuple[Issue, ...]
    remaining: tuple[Issue, ...]
    introduced: tuple[Issue, ...]
    unprovable: tuple[tuple[Issue, str], ...]
    """Target issues with no counterpart in the baseline, with the reason. They are
    also in `remaining`: an issue that cannot be proven fixed is not fixed."""


def _by_key(issue: Issue) -> Hashable:
    return issue.key


def _exact(issue: Issue) -> Hashable:
    return (issue.rule, issue.path, issue.line_hash, issue.line, issue.message)


def _hash_text(issue: Issue) -> Hashable:
    return (issue.rule, issue.path, issue.line_hash, issue.message)


def _line(issue: Issue) -> Hashable:
    return (issue.rule, issue.path, issue.line, issue.message)


def _content(issue: Issue) -> Hashable:
    return (issue.rule, issue.path, issue.message)


TARGET_TO_BEFORE: tuple[Tier, ...] = (_exact, _hash_text, _line, _content)
BEFORE_TO_AFTER: tuple[Tier, ...] = (_by_key, _exact, _hash_text, _line, _content)


def _match(
    sources: Sequence[Issue], pool: Sequence[Issue], tiers: Sequence[Tier]
) -> dict[int, int]:
    """Map source index to pool index. Each pool issue is used at most once."""
    matched: dict[int, int] = {}
    used: set[int] = set()
    for tier in tiers:
        index: dict[Hashable, list[int]] = {}
        for j, candidate in enumerate(pool):
            if j not in used:
                index.setdefault(tier(candidate), []).append(j)
        for i, source in enumerate(sources):
            if i in matched:
                continue
            bucket = index.get(tier(source))
            if bucket:
                j = bucket.pop(0)
                used.add(j)
                matched[i] = j
    return matched


def in_baseline(target: Sequence[Issue], before: Sequence[Issue]) -> list[Issue]:
    return [target[i] for i in sorted(_match(target, before, TARGET_TO_BEFORE))]


def compare_detailed(
    target: Sequence[Issue], before: Sequence[Issue], after: Sequence[Issue]
) -> Comparison:
    target_to_before = _match(target, before, TARGET_TO_BEFORE)
    # The targets choose first. When a loose tier cannot tell two issues apart, the one
    # that is left must count as ours: a doubt is not a fix.
    ours = set(target_to_before.values())
    order = sorted(range(len(before)), key=lambda j: j not in ours)
    matches = _match([before[j] for j in order], after, BEFORE_TO_AFTER)
    before_to_after = {order[i]: k for i, k in matches.items()}

    resolved: list[Issue] = []
    remaining: list[Issue] = []
    unprovable: list[tuple[Issue, str]] = []
    for i, issue in enumerate(target):
        j = target_to_before.get(i)
        if j is None:
            remaining.append(issue)
            unprovable.append((issue, "not found in the baseline scan"))
        elif j in before_to_after:
            remaining.append(issue)
        else:
            resolved.append(issue)

    counterparts = set(before_to_after.values())
    introduced = tuple(a for k, a in enumerate(after) if k not in counterparts)
    return Comparison(
        resolved=tuple(resolved),
        remaining=tuple(remaining),
        introduced=introduced,
        unprovable=tuple(unprovable),
    )
