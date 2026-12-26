"""Expert notes for the rules of one group, chosen by rule key.

`<language>.md` holds a `# Language` part, always shown, and `## S1 S2` sections, shown
for those rules only. The model therefore gets the notes without having to ask for them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Final

from remedy.core.ports import RemedyError

BUILT_IN: Final = Path(__file__).parent
LANGUAGES: Final = {
    "python": "python",
    "javascript": "javascript",
    "typescript": "javascript",
    "java": "java",
    "go": "go",
    "rust": "rust",
}


def expert_notes(rules: Iterable[str], extra_dirs: Sequence[str] = ()) -> str:
    keys: dict[str, set[str]] = {}
    for rule in rules:
        repository, _, key = rule.partition(":")
        if repository in LANGUAGES:
            keys.setdefault(LANGUAGES[repository], set()).add(key)
    parts: list[str] = []
    for language in sorted(keys):
        for folder in (BUILT_IN, *map(Path, extra_dirs)):
            file = folder / f"{language}.md"
            if file.is_file():
                parts += _select(file.read_text(encoding="utf-8"), keys[language])
    return "\n\n".join(parts)


def check_dirs(extra_dirs: Sequence[str]) -> None:
    """Fail at start, not silently without the notes."""
    for folder in extra_dirs:
        if not any((Path(folder) / f"{n}.md").is_file() for n in LANGUAGES.values()):
            raise RemedyError(f"no playbook files in {folder}")


def _select(text: str, wanted: set[str]) -> list[str]:
    general, *sections = re.split(r"^## ", text.strip(), flags=re.M)
    chosen = [
        s
        for s in sections
        if (tokens := set(s.partition("\n")[0].split()))
        and ("*" in tokens or wanted & tokens)
    ]
    general = general.strip()
    return [*([general] if general else []), *(f"## {s.strip()}" for s in chosen)]
