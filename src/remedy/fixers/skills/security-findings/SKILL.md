---
name: security-findings
description: Fix typical SonarQube security findings such as hard-coded secrets, weak hashing or randomness, injection through string-built commands or queries, unsafe deserialization, disabled TLS verification, and path traversal. Use when an issue is a vulnerability or security hotspot. Explains common wrong fixes and when to decline.
---

# Security findings

Security fixes change behaviour on purpose. Keep the change to the finding and say in your summary what the security effect is. If the safe fix needs a decision (a key rotation, a policy, a new dependency), decline.

## Typical findings and fixes
- Hard-coded credentials: read the value from the environment or a secret file the code already uses. Do not invent a new secret source. Do not remove the variable name the deployment depends on. If the value is a real secret in source, decline and say it must be rotated, because removing it from the file does not undo the exposure.
- Weak hash for security (MD5, SHA1) used for passwords or signatures: switch to SHA-256 or stronger only when the output is not stored in a format that must stay compatible. Otherwise decline.
- Non-cryptographic random for tokens or keys: use the standard secure source (`secrets` in Python, `rand::rngs::OsRng` or `getrandom` in Rust, `crypto.randomBytes` in Node).
- Command injection: pass arguments as a list without a shell. Replace `shell=True` with an argument list, and do not join user values into a string.
- SQL injection: use parameter placeholders of the driver. Do not escape by hand.
- Unsafe deserialization (`pickle`, `yaml.load` without a safe loader, Java `ObjectInputStream`): use the safe loader or a data-only format. Check that the format stays compatible with existing data.
- Disabled TLS verification (`verify=False`, `InsecureSkipVerify`): remove the disabling. If a test relies on it, change the test to a trusted certificate, or decline.
- Path traversal: resolve the path and check that it stays under the intended base directory before opening it.
- Cookies and sessions: set `secure`, `httponly` or `samesite` only where the code already sets the attribute family.

## Wrong fixes to avoid
- Adding a suppression comment, an allow-list entry, or a `NOSONAR` marker. The finding stays open and the risk remains.
- Moving the secret into another constant in the same file.
- Replacing the check with a comment that says the input is trusted.
- Catching and ignoring the error that the security check raises.
- Switching to a weaker algorithm because it is simpler.

## Verification
- Run the build and tests through `run_check`. A changed hash, token format or loader can break stored data or other services. Look for those before editing.

## When to decline
- The fix needs a new secret, key rotation, certificate, or dependency.
- The finding is a hotspot that needs a human security review rather than a code change.
- Compatibility with stored data or other services cannot be verified from the code you can read.
