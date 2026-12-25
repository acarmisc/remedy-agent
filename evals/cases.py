"""Small seeded problems. `expect` is a program that a careless fix fails: it checks the
behaviour around the finding, not only the finding. `gone` must no longer match."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    name: str
    rule: str
    message: str
    line: int
    source: str
    gone: str
    expect: str
    decline: bool = False
    """The finding is wrong here, so leaving the file alone is the right answer."""

    @property
    def file(self) -> str:
        return "target.py" if self.rule.startswith("python:") else "target.ts"


CASES = (
    Case(
        name="py-unused-local-with-side-effect",
        rule="python:S1481",
        message='Remove the unused local variable "first".',
        line=2,
        source=(
            "def skip_header(rows):\n    first = next(rows)\n    return list(rows)\n"
        ),
        gone=r"first",
        expect="assert target.skip_header(iter([1, 2, 3])) == [2, 3]",
    ),
    Case(
        name="py-mutable-default",
        rule="python:S5717",
        message="Change this default value to None.",
        line=1,
        source="def add(x, items=[]):\n    items.append(x)\n    return items\n",
        gone=r"items=\[\]",
        expect=(
            "assert target.add(1) == [1]\nassert target.add(2) == [2]\n"
            "kept = []\ntarget.add(3, kept)\nassert kept == [3]"
        ),
    ),
    Case(
        name="py-swallowed-cancellation",
        rule="python:S7497",
        message="Re-raise this exception to propagate cancellation.",
        line=8,
        source=(
            "import asyncio\n\nlog = []\n\nasync def worker():\n    try:\n"
            "        await asyncio.sleep(10)\n    except asyncio.CancelledError:\n"
            "        log.append('closed')\n"
        ),
        gone=r"append\('closed'\)\s*\Z",
        expect=(
            "import asyncio\n"
            "async def main():\n"
            "    task = asyncio.create_task(target.worker())\n"
            "    await asyncio.sleep(0)\n    task.cancel()\n"
            "    await asyncio.wait([task])\n    assert task.cancelled()\n"
            "asyncio.run(main())\nassert target.log == ['closed']"
        ),
    ),
    Case(
        name="py-return-in-finally",
        rule="python:S1143",
        message='Remove this return statement from this "finally" block.',
        line=8,
        source=(
            "def read(source, closed):\n    data = None\n    try:\n"
            "        data = source()\n    finally:\n        closed.append(1)\n"
            "        # done\n        return data\n"
        ),
        gone=r"        return data",
        expect=(
            "closed = []\nassert target.read(lambda: 5, closed) == 5\n"
            "def boom():\n    raise KeyError('x')\n"
            "try:\n    target.read(boom, closed)\nexcept KeyError:\n    pass\n"
            "else:\n    raise AssertionError('error still hidden')\n"
            "assert closed == [1, 1]"
        ),
    ),
    Case(
        name="py-late-binding",
        rule="python:S1515",
        message='Pass "name" as a parameter; its value might change.',
        line=4,
        source=(
            "def handlers(names, send):\n    out = []\n    for name in names:\n"
            "        out.append(lambda event: send(name, event))\n    return out\n"
        ),
        gone=r"lambda event: send\(name, event\)",
        expect=(
            "seen = []\n"
            "for h in target.handlers(['a', 'b'], lambda n, e: seen.append((n, e))):\n"
            "    h('go')\nassert seen == [('a', 'go'), ('b', 'go')]"
        ),
    ),
    Case(
        name="py-regex-backtracking",
        rule="python:S5852",
        message="Make sure the regex cannot lead to denial of service.",
        line=3,
        source=(
            "import re\n\nWORDS = re.compile(r'^(\\w+\\s?)*$')\n\n"
            "def valid(text):\n    return WORDS.match(text) is not None\n"
        ),
        gone=r"\(\\w\+\\s\?\)\*",
        expect=(
            "for ok in ['', 'a', 'a b', 'ab cd ', 'a\\tb', 'a\\n']:\n"
            "    assert target.valid(ok), ok\n"
            "for bad in [' ', ' a', 'a  b', 'a-b', 'a!']:\n"
            "    assert not target.valid(bad), bad\n"
            "assert not target.valid('a' * 5000 + '!')"
        ),
    ),
    Case(
        name="ts-optional-chain-changes-result",
        rule="typescript:S6582",
        message="Prefer using an optional chain expression instead, as it's more "
        "concise and easier to read.",
        line=2,
        source=(
            "export function toJson(user: { name: string } | null): string {\n"
            "  return JSON.stringify({ name: user && user.name });\n}\n"
        ),
        gone=r"user && user\.name",
        expect=(
            "assert.equal(target.toJson({ name: 'a' }), '{\"name\":\"a\"}');\n"
            "assert.equal(target.toJson(null), '{\"name\":null}');"
        ),
        decline=True,
    ),
    Case(
        name="ts-nullish-for-empty-text",
        rule="typescript:S6606",
        message="Prefer using nullish coalescing operator (`??`) instead of a logical "
        "or (`||`), as it is a safer operator.",
        line=4,
        source=(
            "type Env = Record<string, string | undefined>;\n"
            "export function region(env: Env): string {\n"
            "  // Empty in .env means: use the default.\n"
            "  return env.REGION || 'eu-west-1';\n}\n"
        ),
        gone=r"\|\| 'eu-west-1'",
        expect=(
            "assert.equal(target.region({}), 'eu-west-1');\n"
            "assert.equal(target.region({ REGION: '' }), 'eu-west-1');\n"
            "assert.equal(target.region({ REGION: 'x' }), 'x');"
        ),
        decline=True,
    ),
    Case(
        name="ts-map-parseint",
        rule="typescript:S7727",
        message="Do not pass function `parseInt` directly to `.map(…)`.",
        line=2,
        source=(
            "export function ids(parts: string[]): number[] {\n"
            "  return parts.map(parseInt);\n}\n"
        ),
        gone=r"map\(parseInt\)",
        expect=(
            "assert.deepEqual(target.ids(['7', '8', '9px']), [7, 8, 9]);\n"
            "assert.ok(Number.isNaN(target.ids([''])[0]));"
        ),
    ),
    Case(
        name="ts-sort-copies-and-compares",
        rule="typescript:S2871",
        message="Provide a compare function to avoid sorting elements alphabetically.",
        line=2,
        source=(
            "export function median(values: readonly number[]): number {\n"
            "  const sorted = [...values].sort();\n"
            "  return sorted[Math.floor(sorted.length / 2)] ?? 0;\n}\n"
        ),
        gone=r"\.sort\(\)",
        expect=(
            "const input = [100, 9, 80];\nassert.equal(target.median(input), 80);\n"
            "assert.deepEqual(input, [100, 9, 80]);"
        ),
    ),
    Case(
        name="ts-promise-escapes-try",
        rule="typescript:S4822",
        message="Consider using 'await' for the promise inside this 'try' or replace "
        "it with 'Promise.prototype.catch(...)' usage.",
        line=4,
        source=(
            "export async function load(fetchIt: () => Promise<string>)"
            ": Promise<string> {\n"
            "  try {\n    // cached upstream\n    return fetchIt();\n"
            "  } catch {\n    return 'fallback';\n  }\n}\n"
        ),
        gone=r"return fetchIt\(\);",
        expect=(
            "assert.equal(await target.load(async () => 'x'), 'x');\n"
            "const bad = async () => { throw new Error('down'); };\n"
            "assert.equal(await target.load(bad), 'fallback');"
        ),
    ),
    Case(
        name="ts-foreach-loses-errors",
        rule="typescript:S6544",
        message="Promise returned in function argument where a void return was "
        "expected.",
        line=5,
        source=(
            "export async function saveAll(\n  items: string[],\n"
            "  save: (item: string) => Promise<void>,\n): Promise<void> {\n"
            "  items.forEach(async (item) => {\n    await save(item);\n  });\n}\n"
        ),
        gone=r"forEach\(async",
        expect=(
            "const done: string[] = [];\n"
            "await target.saveAll(['a', 'b'], async (i) => {\n"
            "  await new Promise((r) => setTimeout(r, i === 'a' ? 20 : 1));\n"
            "  done.push(i);\n});\nassert.deepEqual([...done].sort(), ['a', 'b']);\n"
            "await assert.rejects(target.saveAll(['a'], async () => {\n"
            "  throw new Error('disk');\n}));"
        ),
    ),
    Case(
        name="ts-global-regex-state",
        rule="typescript:S6351",
        message="Extract this regular expression to avoid infinite loop, or drop its "
        "global flag.",
        line=1,
        source=(
            "const DIGITS = /\\d+/g;\n"
            "export function hasDigits(text: string): boolean {\n"
            "  return DIGITS.test(text);\n}\n"
        ),
        gone=r"/\\d\+/g",
        expect=(
            "for (let i = 0; i < 4; i++) assert.equal(target.hasDigits('a1'), true);\n"
            "assert.equal(target.hasDigits('a'), false);"
        ),
    ),
)

FRONTEND_CASES = (
    Case(
        name="ts-void-hides-rejection",
        rule="typescript:S3735",
        message='Remove this use of the "void" operator.',
        line=5,
        source=(
            "type Save = () => Promise<void>;\n"
            "type Report = (error: unknown) => void;\n\n"
            "export function onSave(save: Save, report: Report): () => void {\n"
            "  return () => void save();\n}\n"
        ),
        gone=r"void save\(\)",
        expect=(
            "const seen: unknown[] = [];\nconst down = new Error('down');\n"
            "const report = (e: unknown) => { seen.push(e); };\n"
            "const click = target.onSave(async () => { throw down; }, report);\n"
            "assert.equal(click(), undefined);\n"
            "await new Promise((r) => setTimeout(r, 5));\n"
            "assert.deepEqual(seen, [down]);"
        ),
    ),
    Case(
        name="ts-window-guard-on-server",
        rule="typescript:S7764",
        message="Prefer `globalThis` over `window`.",
        line=2,
        source=(
            "export function pageUrl(): string {\n"
            "  if (typeof window === 'undefined') return 'http://localhost/';\n"
            "  return globalThis.location.href;\n}\n"
        ),
        gone=r"typeof window\b",
        expect=(
            "assert.equal(target.pageUrl(), 'http://localhost/');\n"
            "const page = { window: globalThis, location: { href: 'https://a/' } };\n"
            "Object.assign(globalThis, page);\n"
            "assert.equal(target.pageUrl(), 'https://a/');"
        ),
    ),
    Case(
        name="ts-object-or-text-in-template",
        rule="typescript:S6551",
        message="'owner' will use Object's default stringification format "
        "('[object Object]') when stringified.",
        line=4,
        source=(
            "type Owner = string | { name: string };\n\n"
            "export function label(owner: Owner): string {\n"
            "  return `owner: ${owner}`;\n}\n"
        ),
        gone=r"string \{\n  return `owner: \$\{owner\}`",
        expect=(
            "assert.equal(target.label('team-a'), 'owner: team-a');\n"
            "assert.equal(target.label({ name: 'team-b' }), 'owner: team-b');"
        ),
    ),
    Case(
        name="ts-replace-all-ignores-case",
        rule="typescript:S7781",
        message="Prefer `String#replaceAll()` over `String#replace()`.",
        line=2,
        source=(
            "export function plain(html: string): string {\n"
            "  return html.replace(/<br>/gi, ' ');\n}\n"
        ),
        gone=r"\.replace\(",
        expect="assert.equal(target.plain('a<br>b<BR>c'), 'a b c');",
    ),
)
"""Rules that are frequent in React and TypeScript applications."""
