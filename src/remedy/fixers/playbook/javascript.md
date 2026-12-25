# Language

- Read "Project" first: module system (`"type"`), Node or browser targets, `target` and `lib` of tsconfig, `strict`, framework versions. A method missing from `lib` does not compile, and one missing from the oldest runtime crashes. Approximate minimums: `??` and `?.` Node 14, `replaceAll` 15, `.at()` 16.6, `Object.hasOwn` 16.9, `structuredClone` 17, `findLast` 18, `toSorted` 20.
- `a || b` replaces every falsy value ("", 0, NaN, false, null, undefined), `a ?? b` only null and undefined. `a && a.b` returns `a` itself when it is falsy, `a?.b` returns undefined.
- `null` and `undefined` differ in JSON, in default parameters (only undefined triggers them), in `=== undefined` and in React (`defaultValue`, `children`).
- Fix types by narrowing or by correcting the declaration. Never add `any`, `as unknown as`, `!`, `@ts-ignore` or `@ts-expect-error`. A cast changes nothing at run time.
- Exported names, component props, event names, CSS classes and JSON fields are interfaces. Search for every use, templates and strings included.
- An arrow function has no own `this`, `arguments` or `prototype`. Converting a `function` is safe only when it uses none of them and is not called with `new`.
- A Promise that is neither awaited, returned nor caught loses its error, and in Node an unhandled rejection ends the process.

## S1481 S1854 S1128 S1068
Remove the binding, keep a call that has effects: `const r = save()` becomes `save()`, and `await save()` if it returns a promise and the code around awaits. A bare `import './x'` is a side effect: keep it. With `verbatimModuleSyntax` or `isolatedModules`, use `import type` for types. Old JSX transform (`"jsx": "react"`) needs `React` in scope. In `const { secret, ...rest } = o` the unused name removes a field from `rest`: keep it. A parameter before a used one stays.

## S1172
Remove a trailing parameter only. Express recognises error middleware by its four parameters: never shorten it. `fn.length` matters for Mocha `done` and curry helpers.

## S6582
`a && a.b` becomes `a?.b` inside a condition. When the value is returned, stored, rendered or serialised, check the falsy cases: 0, "", false and null come back as undefined. Keep the old value with `?? null`, or decline. Guard each link that can be missing, not all of them. `a?.b.c` stops the whole chain when `a` is missing.

## S6606
`||` to `??` is right only when "", 0 and false are valid values that must be kept. Environment variables and form fields are often "", and there the fallback is wanted: keep `||` and decline. Mixing `??` with `||` or `&&` without parentheses is a syntax error.

## S3358
Use `if` with early return, a small function or a lookup. A lookup object evaluates every value, and finds inherited keys such as `constructor`: use a `Map` or `Object.hasOwn`. In JSX, compute the element above the `return`.

## S7735
Swap the two branches and remove the negation; comments move with their branch. Invert only `!x`, `!==` and `!=`, and keep strict or loose as it was: `a !== null ? a : b` is not `a ?? b` when `a` can be undefined.

## S4624
Name the inner text in a `const` above, or build the list there. Move the whole conditional, not only the inner template: in `${b ? `(${b.name})` : ''}` the inner part alone would read `b.name` when `b` is missing. Do not swap the template for `+`.

## S3776 S2004 S107
Guard clauses first, then helpers named by purpose. In a component, extract a custom hook or a child component; hooks stay at the top level and in the same order. A function moved out of a closure loses its variables and, when it was inside `useCallback`, its identity. For too many parameters use an options object only in private code.

## S7721
Move a function up only if it captures nothing from the scope. In React it also stops being a new identity on each render, which is the benefit.

## S1121 S1994 S2310 S888
Split the assignment out, in the same evaluation order. `while ((m = re.exec(s)) !== null)` becomes `for (const m of s.matchAll(re))`, where `re` needs the `g` flag. `i != n` to `i < n` changes a loop whose step can skip `n`.

## S4138
`for...of` is right when the index is only used to read. Use `.entries()` when it is needed. `NodeList` and `Map` are iterable, `HTMLCollection` is live, array-likes are not iterable. `for...of` visits holes as undefined and sees elements appended in the loop. Do not turn a loop with `await`, `break` or `return` into `forEach`.

## S7728 S3796 S7727 S7729
`forEach` ignores the promise of an async callback. For ordered work use `for...of` with `await`, for parallel work `await Promise.all(items.map(...))`, which starts everything at once. Pass callbacks with explicit arguments: `['1','2'].map(parseInt)` gives `[1, NaN]`, so write `map((s) => parseInt(s, 10))`. `Number` and `parseInt` differ: "" gives 0 and NaN, " 12px" gives NaN and 12.

## S2871
`sort()` compares strings. Numbers: `(a, b) => a - b`; bigint needs `<` comparisons. Strings shown to people: `localeCompare`. Strings used as keys, hashes or in a protocol need the current code-unit order: `(a, b) => (a < b ? -1 : a > b ? 1 : 0)`. `sort` changes the array in place.

## S4043
`const b = a.sort()` also changes `a`. Use `toSorted` or `toReversed` if the runtime has them, else `[...a].sort()`. Check whether somebody relies on the change to `a`.

## S6959
Without an initial value `reduce` throws on an empty array. Pick the neutral element: 0 for a sum, "" for text, `new Map()` for an index. A maximum has none: handle the empty array first. The accumulator type may change, so pass the type argument: `reduce<Record<string, number>>`.

## S1656 S4165
A self-assignment is usually a typo for another variable or `this.x = x`. Decide from the context, or decline.

## S2814 S3504 S2392
`var` to `let` or `const` changes hoisting: look for uses before the declaration, in another block, or in a `switch` case. Closures in a loop then capture one variable per iteration, which usually repairs a bug. A top-level `var` in a classic script is a property of `window`.

## S6836
Wrap the `case` body in braces. A name used by another `case` moves above the `switch`.

## S128 S4524 S1301 S1479
Fall-through may be intended. Follow the data before you add `break`, and before you move `default`: a `default` in the middle can fall through too. If it is intended, repeat the shared work or join the cases. In TypeScript, close an exhaustive `switch` with `const unreachable: never = value`.

## S1871 S3923 S1862 S1764 S4144
Identical branches or operands are often a copy-paste bug. Decline when one side was probably meant to differ. `x !== x` is a NaN test: use `Number.isNaN(x)`.

## S1125 S1126 S6509 S1940 S7736
`x === true` is not `x` unless `x` is a boolean: "yes" and 1 are truthy. `!!x` returned from a function with a boolean type stays. `!(a < b)` is not `a >= b` with NaN or undefined.

## S2486 S2737 S7718
Decide what failure means here: handle it, log it with the project's logger, or let it pass by removing the `try`. An expected failure needs a condition: `if (error.code !== 'ENOENT') throw error`. `console.log` alone still swallows it. In TypeScript the error is `unknown`: narrow with `instanceof Error`. Drop an unused binding with `catch {`.

## S3696 S6671 S7722 S7786 S3984
Throw and reject with `Error`, keep the text, and pass the cause: `new Error('...', { cause: error })` (ES2022). Look for handlers that compare the thrown string or read a field of the thrown object. `new Error()` alone does nothing: `throw` was probably meant.

## S1143
`return` in `finally` hides the exception and the returned value. Move it after the `try`. Errors that were hidden will show: say so.

## S3735
Read the type of the operand first. Not a promise: drop `void`, with braces so that the value is not returned: `() => void f()` becomes `() => { f(); }`. A `useEffect` callback that returns anything but a function warns and crashes on unmount. In JSX, `{void take(id)}` runs a call for its side effect and renders nothing: without `void` its result is rendered. Move the calls, in the same order, to statements above the `return`, and check that nothing rendered before them reads what they change. A promise: `void` is there for `no-floating-promises`, and removing it alone fails that lint rule. If the caller is async and must wait, `await` it. If not, `p().catch(report)` with the error handling the project already has; `.finally()` alone does not count, and `.catch(() => {})` hides the error. Do not make an event handler async for this: `no-misused-promises` rejects it. For `Promise | void`, `await` inside a small async function with `try`. If the called function already handles every error and nobody waits, `void` is right: decline.

## S4822 S9383 S9381 S7746
`try` catches a rejection only if the promise is awaited inside it: `return load()` becomes `return await load()`. Await the promise if the caller must wait. If it is truly fire and forget, add `.catch(report)` with a real handler; `void p` only quiets the linter: the rejection stays unhandled and ends a Node process. Flatten nested `then` by returning the inner promise. In an async function `return value` replaces `Promise.resolve(value)`, and `throw` replaces `Promise.reject`.

## S6544
An async function where a void callback is expected (`onClick`, `forEach`, `setTimeout`, `addEventListener`, Express 4 handlers) loses its errors. Catch inside it. Do not make the caller async. `if (promise)` is always true: `await` is missing. `useEffect` takes no async function: define one inside and call it, with a guard for unmount.

## S4123
Remove `await` only when the type is certainly not a promise. A type of `any`, a union or a wrong declaration is not certain. Removing it also changes the order of execution by one tick.

## S7059
A constructor cannot be awaited. Use a static async factory with a private constructor, and update every `new`. Public class: decline.

## S7785
Top-level `await` needs ES modules, and `module` es2022, esnext or nodenext. It blocks every importer. Not possible in CommonJS: decline.

## S7503
Dropping `async` turns a rejection into a synchronous throw and removes `.then` from the result. Decline for exported functions and interface members.

## S6551
An object in a template gives `[object Object]`. Print the field that was meant, or `JSON.stringify`, which throws on cycles, drops undefined, turns an `Error` into `{}` and puts quotes around a string. When the value may be a string or an object, narrow with `typeof` first and leave the string as it is. Take care with user data in logs.

## S3403 S3785 S4125 S4619 S2688 S7741 S7732 S1244
Strict comparison of different types is always false: find the wrong side and convert there, once. `==` to `===` breaks `x == null`, which covers undefined too. `in` on an array tests indexes: use `includes`. `typeof x === 'undefined'` stays for a variable that may not be declared. `arr instanceof Array` fails across frames: use `Array.isArray`.

## S4325
The assertion is redundant only under the compiler options of the scan. Compare with the tsconfig that builds this file: `list[0]!` and `record[key]!` are needed with `noUncheckedIndexedAccess`, and `value!` is needed with `strict`. Read the declared type of the expression, remove only the assertion, and run the type check. If it then fails, restore the assertion and decline: do not add a different cast. Drop an import that only the assertion used. `as const` is not redundant when the literal type is needed.

## S7764
In a browser and in jsdom `globalThis` is `window`, so spies on `window` still work. Three cases break:
- `typeof window === 'undefined'` guards server code. `typeof globalThis` is never "undefined": write `typeof globalThis.window === 'undefined'`.
- A field declared on `interface Window` does not exist on the type of `globalThis`, and `globalThis` is not assignable to `Window`: use `globalThis.window.field`. Do not cast.
- With Node types loaded, `globalThis.setTimeout` returns `Timeout`, not `number`: type the variable as `ReturnType<typeof setTimeout>`, or call `globalThis.window.setTimeout`.
Search the tests for a stub that assigns `global.window` in a Node environment: `globalThis.location` does not see it, `globalThis.window.location` does.

## S2259 S2589 S6638
TypeScript or the flow says the value is always or never null. Either the check is dead or the type is wrong. API data, `JSON.parse`, index access without `noUncheckedIndexedAccess` and DOM lookups can be null in spite of the type: then correct the type, keep the check.

## S930 S2234 S3699 S3782 S6958 S3854
These report a bug at a call. Read the definition, fix the wrong side. Swapped arguments may be intended when mirroring or inverting.

## S5852 S5843 S8786
Two quantifiers that can match the same text backtrack: `(\w+\s?)*`, `\s*,\s*` after `.*`. Make each character match in one way: `\w+(?:\s\w+)*`, `[^"]*`. JavaScript has no possessive or atomic groups. Splitting or a small loop is often clearer. Accept and reject the same input: compare old and new on empty text, trailing separators, newlines and long near-misses.

## S6594 S6351 S6325 S6328 S5850 S6035 S6353 S6397 S5869 S6535 S6326 S6331
`match` and `exec` agree only without the `g` flag. A `g` or `y` regex keeps `lastIndex` between calls: a shared one with `test()` gives alternating answers, so drop the flag or create it per call. In a `RegExp` string the backslash is doubled, in a literal it is not. Escape user text before it enters `new RegExp`. `\d` equals `[0-9]` in JavaScript. `\w` equals `[A-Za-z0-9_]`, also with the `u` flag alone. Grouping `^a|b$` changes what matches: do it only if that was meant. With `u` or `v`, needless escapes are errors.

## S6653 S6661 S6666 S6676 S7744 S7747
`{...a}` copies own enumerable properties and never calls setters on a target; `Object.assign(target, a)` changes `target`, so only the form with a fresh `{}` can be replaced. Spreading null is fine in objects and throws in arrays and calls. `fn(...huge)` overflows the stack above roughly 100,000 items: use a loop. `Object.hasOwn` also works for objects without a prototype.

## S7755 S7771 S7765 S7754 S7750 S7753 S7776 S7745
`arr.at(-1)` is typed `T | undefined`, so handle undefined. `filter(...)[0]` to `find` and `filter(...).length > 0` to `some` stop early and skip later side effects. `includes(NaN)` is true where `indexOf(NaN)` is -1. `[].every()` is true: the length check before `every` is not redundant, the one before `some` is. A `Set` compares objects by reference.

## S7781 S7758
`replace(/x/g, y)` to `replaceAll('x', y)`: unescape the pattern, keep `$` handling in mind (`$&` is still special in the replacement). `replaceAll` with a regex needs `g`. `codePointAt` returns a full code point: the loop step must change with it.

## S7773 S6679 S7767 S7766 S7769 S6534
`isNaN('abc')` is true and `Number.isNaN('abc')` is false: convert first, `Number.isNaN(Number(x))`. The same holds for `isFinite`. `~~x` and `x | 0` wrap above 2^31, `Math.trunc` does not: hash code may rely on it. `Math.max` returns NaN if any value is NaN and turns "3" into 3. Ids above 2^53 stay strings or bigint.

## S7784
`structuredClone` keeps dates, maps and undefined, where the JSON trick turns them into strings, `{}` and nothing. It throws on functions and DOM nodes and loses prototypes. Code that relied on the JSON result (plain data for a wire format) keeps it: decline.

## S6645 S6647 S7772
`node:` imports need Node 16 and a bundler or mock that knows them: change `jest.mock('fs')` too. `let x = undefined` inside a loop resets `x` at each turn, while a bare `let x` does so as well, but `var x` does not. An empty constructor with a different access modifier is not useless.

## S7757 S2933 S1444
Class fields run before the constructor body and, with `useDefineForClassFields`, a redeclared field in a subclass overwrites the parent's value with undefined. `readonly` is checked at compile time only: search for writes outside the constructor. Decorated classes (Angular, TypeORM, MobX) may write fields later.

## S7740
Use an arrow function instead of `const self = this`. Not when the callback needs its own `this`: jQuery, Mongoose hooks, D3, Mocha.

## S1135
Decline: the comment records work that somebody still has to plan. Do not delete it, reword it to avoid the tag, or implement it. Remove it only when the code around it shows that the work is done, and say where.

## S1186 S108 S2094
An empty function needs its reason: a comment with a fact, not "empty". A no-op default for a callback prop is legitimate. Replace an empty class by a type only if nobody uses it as a value or injection token.

## S6571 S4621 S4323 S4335 S6598 S4322 S4782
Types only: emitted code must not change. `'a' | string` collapses to `string`; if the literals are there for completion, `(string & {})` keeps them. With `exactOptionalPropertyTypes`, `x?: T` and `x?: T | undefined` differ. An interface merges with others of its name, a type alias does not. A type predicate that is wrong is worse than none: make the check prove the type.

## S6550 S6572 S6578 S6583
Enum values are often stored or sent. Making them explicit must keep today's numbers.

## S1874 S6957 S6788 S6790 S6791
Read the deprecation note in the installed type definitions for the replacement, and check that the installed version has it. React 18: `createRoot(node).render()` returns nothing and batches updates. Lifecycle methods: `componentWillMount` to `componentDidMount` moves the work after the first render.

## S6477 S6479 S6486
The key is a stable identity from the data. An index is wrong when the list can be sorted, filtered or prepended: state and focus move to another row. If the data has no id, combine fields that are unique, or add the id where the data is created. Never `Math.random()` or `crypto.randomUUID()` during render: every render remounts. For a list that is static and has no state, an index is harmless: say so and decline.

## S6478
A component defined inside another is a new type at each render, so its subtree remounts and loses state. Move it to module level and pass what it closed over as props. When a library creates the element from a prop (`components={{ Toolbar }}`), you cannot pass props: use a context. If the library only calls that prop as a function, nothing remounts: decline. A render function that returns elements is called, not used as `<X/>`.

## S6759
`Readonly<Props>` on the parameter is the small fix: callers, unions and generics keep working. Marking fields `readonly` in a shared interface breaks every place that builds the object step by step. It is shallow and types only. If the component assigns to a prop, the compiler now fails: compute a local value instead. Follow the form that the neighbouring components use.

## S6481
Wrap the value in `useMemo` with complete dependencies, and its functions in `useCallback`. A `useMemo` whose dependency is itself new at every render helps nobody: go one step up.

## S6439
`{count && <X/>}` renders `0`, and NaN too. Write `{count > 0 && <X/>}` or a ternary with `null`. "" renders nothing on the web and throws in React Native.

## S6440 S6442 S6443 S6756 S6746 S6754
Hooks run at the top level, before any early return. A setter called during render loops: move it to an event handler, an effect or a computed value. `setCount((c) => c + 1)` when the next state depends on the last. State is replaced, not changed: copy the array or object. An effect that only derives state from props should become a plain computation.

## S6747 S6767 S6772 S6749
Fix the attribute name (`className`, `htmlFor`, `strokeWidth`), but custom elements take their own. `{' '}` makes a space explicit. A fragment that carries a `key` is not redundant. An unused prop may be passed by callers: remove it there too.

## S1082 S6848 S6847 S6845 S6819 S6844 S6842 S6843 S6852
Use the native element: `<button type="button">` instead of a clickable `div`, `<a href>` for navigation. It brings focus, Enter and Space. Without `type`, a button inside a form submits it. Buttons bring default styles and may not contain block elements or other buttons. If the element cannot change, add `role`, `tabIndex={0}` and `onKeyDown` for Enter and Space, with `preventDefault` on Space. S6819 reports the `role` itself, so that fallback does not resolve it: change the element or decline. `<output>` is inline, where a `div` with `role="status"` is a block. `<dialog>` without `open` is not displayed, and jsdom 26 has no `showModal`. `role="img"` on an inline `svg` or an emoji has no better element: decline.

## S6853 S1077 S6851 S6827 S6850 S1090
Give the control a real name: `htmlFor` with a unique `id` (`useId` in React 18), text or `aria-label` in the user's language and through the project's translation function. Decorative images take `alt=""`. Do not invent a description of an image that you cannot see: decline.

## S2699 S2187 S5863 S5958 S2970 S8780 S6426
The test must be able to fail: assert the value or the error that the title promises, and check an exception by its type or message. `await expect(p).rejects.toThrow()` needs the `await`. Remove `.only`; a test that then fails is a finding to report, not to skip. Test files are editable only if the mission allows it.

## S8987 S8988 S8951 S9025 S9019
Vue: `v-if` wins over `v-for` on the same element in Vue 3 and loses in Vue 2: move `v-if` to a wrapping `<template>`. Props are read-only: emit `update:x` or copy to a local ref. Computed values have no side effects: use a watcher. A `ref` in script needs `.value`, in a template not.

## S7641 S7647 S7655 S7651 S7652 S7653 S7649 S6268
Angular: a lifecycle hook runs only with its exact name on the right kind of class. Renaming an input or output changes every template that uses it. `bypassSecurityTrust*` needs a security decision: decline.

## S2077
Bind values: `$1` for pg, `?` for mysql2, `@name` for mssql, tagged templates for Prisma `$queryRaw`, not `$queryRawUnsafe`. Identifiers and `ORDER BY` need an allow-list. For MongoDB make sure the value is a string, since an object from the request can carry operators.

## S5247 S5725 S5728 S5122 S2819
Escape by default. `innerHTML` with text becomes `textContent`. HTML that must stay goes through the sanitizer the project already has. `postMessage` handlers compare `event.origin` with an exact allow-list, not `includes`. CORS with credentials never reflects any origin. The list of origins is a decision: use the project's configuration or decline.

## S2245 S4790 S5659 S4830 S5527 S5542 S5547 S4426 S4423
`crypto.randomUUID()` or `crypto.randomBytes` in Node, `crypto.getRandomValues` in the browser. `Math.random` is fine for jitter and visuals: decline there. `jwt.verify` with an explicit `algorithms`, never `decode` for a decision. `rejectUnauthorized: false` goes, with `ca` for a private authority. Stored hashes and ciphers need a migration: decline.

## S1523 S4036 S7790
`execFile` or `spawn` with an argument array and no `shell`. `eval` and `new Function` become `JSON.parse`, a lookup or a function. Never add `shell: true` when an argument comes from outside. Windows `.cmd` files such as `npm` need a shell: allow that only with fixed arguments.

## S2068 S6418 S6437
Read the value from the configuration the project already uses, and fail at start when it is missing. In browser code every value is public, whatever variable holds it (`NEXT_PUBLIC_`, `VITE_`): the call must move to a server, so decline. Say that the secret is in the git history and must be rotated.
