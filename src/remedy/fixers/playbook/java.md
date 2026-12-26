# Language

- Read "Project" before you change syntax: `pom.xml` (`maven.compiler.release`, `source`, `target`) and `build.gradle*` (`java.sourceCompatibility`, toolchain) decide the Java level. `var` needs 10, try-with-resources on an existing variable 9, switch expressions 14, text blocks 15, records, sealed types and pattern `instanceof` 16/17, unnamed variable `_` 22. Without a stated level, keep the syntax already used in the file.
- Public and protected names, signatures, return and parameter types, `throws` clauses, annotations and `serialVersionUID` are API. Search the repository, callers and serialized forms before changing them; do not change a public contract to quiet a rule.
- Preserve behaviour: evaluation order, short-circuiting, exceptions, side effects, null handling, overflow and aliasing. A rewrite that only agrees on usual inputs is wrong.
- Exceptions: keep the original exception type, message and cause. Do not widen a `catch`, swallow a failure, wrap into a broader type, or make a checked exception unchecked without checking callers.
- Overrides, interface and abstract methods, callbacks, listeners, JUnit/test methods and framework hooks have signatures fixed by their supertype or framework. Do not remove parameters or change return types there.
- Reflection, dependency injection, serialization and frameworks (Spring, CDI, JPA, Jackson, JUnit) read fields, constructors and annotated methods that look unused. Check annotations and configuration before removing or hiding them.
- Never add `@SuppressWarnings`, `@SuppressFBWarnings`, a `NOSONAR` comment, dead code or a configuration change to silence a finding. Fix the code or decline.

## S1481

Fix: remove the unused local declaration. If the initializer has an effect, keep it as a statement: `var ignored = service.refresh();` becomes `service.refresh();`; `int n = map.remove(key);` becomes `map.remove(key);`; `Objects.requireNonNull(user);` keeps its check. For a multi-variable declaration remove only the unused name and keep the order of the others.

Wrong: deleting the whole statement when the initializer calls a method, validates an argument or can throw; that drops behaviour. Replacing the name with `ignored` or `var x` leaves it unused, and `_` only compiles on Java 22+.

Decline: when the initializer is not a legal statement expression and has side effects you cannot preserve, when the declaration is in generated code, or when removing it changes compilation of a nearby name.

## S1118

Fix: give a class that only holds static members a private constructor, for example `private Utility() { throw new AssertionError("no instances"); }`, or an empty private constructor with an explanatory comment if the project permits it. Keep the class and all static members as they are.

Wrong: making the class `abstract` (a subclass can still call the constructor), making it `final` while leaving the constructor public (it still instantiates), turning the class into an `interface` (fields become public constants and static methods change inheritance), or merely deleting the explicit constructor, since the implicit one is still public.

Decline: when the class is instantiated anywhere, has subclasses, is a framework component whose constructor is called reflectively, or exposes a public/protected constructor to callers outside the repository; adding a private constructor would break those callers.

## S1155

Fix: replace an emptiness test on a `Collection` or `Map` with `isEmpty()`: `items.size() == 0` and `items.size() <= 0` become `items.isEmpty()`; `items.size() != 0` and `items.size() > 0` become `!items.isEmpty()`. Keep the receiver expression untouched so it is still evaluated once.

Wrong: swapping the sense (`size() > 0` to `isEmpty()`), changing a check that compares against 1, or calling `isEmpty()` on an array or another type that has no such method. Do not replace `size()` tests on a custom type whose `size()` and `isEmpty()` do not mean the same thing.

Decline: when the static type has no `isEmpty()` method, or when the receiver is a custom type whose contract differs from `Collection`; otherwise the change is equivalent and mechanical.

## S1066

Fix: merge two nested `if` statements into one condition with `&&` only when the outer body contains nothing else and neither `if` has an `else`: `if (ready) { if (valid || cached) { run(); } }` becomes `if (ready && (valid || cached)) { run(); }`. Keep the conditions in the same order and parenthesize a compound inner condition.

Wrong: merging when the inner or outer has an `else` (`if (a) { if (b) x(); else y(); }` would run `y()` when `!a`), when the outer body has other statements, when the inner `if` is not the sole statement of the outer body, or using `&` instead of `&&` (evaluates the second condition even when the first is false). Also wrong: dropping parentheses around `||`.

Decline: when the two `if`s are not in a purely nested single-statement shape, or when the resulting condition would be harder to read than the two checks.

## S1128

Fix: delete the unused import line. Check the whole file first for uses in annotations, method references, Javadoc `{@link}` and `@throws`, and for a static import used as a bare name. Remove only the flagged import; leave wildcard imports and unrelated imports alone.

Wrong: replacing the import with a wildcard import to silence the rule, deleting an import that Javadoc or an annotation processor reads, or removing several imports at once without checking each. Do not delete a static import that resolves a compile-time constant used in an annotation or `case` label.

Decline: when the file is generated, when the import is referenced only from Javadoc and removing it would break links, or when a tool outside the compiler reads it and you cannot confirm. Otherwise removing an unused import has no runtime effect.

## S1854

Fix: remove a local assignment whose value is never read, or replace it with the initializer call when that call has an effect: in `String name = lookup(); name = "default";`, keep `lookup();` if `lookup()` has side effects, otherwise delete the first statement. Keep one store where the variable is read.

Wrong: deleting the assignment together with its side-effecting initializer, deleting the later read or the later store instead, or removing a store that is read on the next loop iteration or from a `finally` block. Do not merge two stores into one if that moves a call past another statement that can observe its effect.

Decline: when the store is not to a local variable, when removing it would change definite assignment or a `final` variable's legality, when control flow is unclear (loops, labelled `break`, nested `try`/`finally`), or in generated code.

## S1172

Fix: remove an unused parameter from a private method only after finding every caller in the repository, including tests, reflection and method references, and update all calls. Removing a middle parameter shifts every later argument, so update each call by position. If the method is overloaded, fix only the overload that the rule names.

Wrong: editing a public or protected method, an `@Override` method, an interface implementation, a callback, a constructor called by a framework, a JUnit test method, an event handler or a method reference target; their signature is fixed by the caller or framework even when the parameter is unused. Do not add a dummy use of the parameter or an overload to hide it.

Decline: for public or protected API, overrides and interface methods, framework-managed methods, callers outside the repository, or when you cannot find and update every call (lambdas, reflection, serialization).

## S1192

Fix: extract a string literal repeated with the same meaning into a private constant such as `private static final String STATUS_ACTIVE = "active";` and replace every copy of that meaning. Name the constant by what the text represents, keep the exact spelling, and reuse an existing constants class or enum if the project already has one.

Wrong: replacing every occurrence of the same text with one constant even when different concepts share the spelling (a JSON key and a label, two external protocols, different error messages), inventing names such as `STRING_1`, putting the constant on a public interface, or changing one copy to avoid the duplicate. Do not alter message text, punctuation or case.

Decline: when the copies are coincidental and may need to diverge, when the strings cross modules and creating a shared public constant changes the API, when a constant already exists under a different meaning that would be misleading, or when the literal is in generated code.
