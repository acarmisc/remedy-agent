# What was removed, and what looks removable but is not

A review for simplicity attacked every part of 0.1.0 by deleting it and running the tests.

Removed: the third isolation mode, the janitor command and its CronJobs (each run now removes what
killed runs left behind), the separate MCP deployment (`serve` answers at `/mcp`), activated skills
(the playbook is chosen by rule key), one image per language, protocols with a single implementation,
and options that nobody could need.

Kept, with the reason:

- **`vcs/git.py` writes objects itself.** With plain `git add`, a process that swaps a directory for a
  link got a file of the host into the commit within 16 tries.
- **Search runs in a child process.** Nothing else can stop a runaway regular expression.
- **The span scrubber.** Strands records prompts and code on its spans.
- **Issue tracking in tiers.** Issue keys differ between two scan projects.
- **Each run is a subprocess of the server.** `/ping` must answer while a run is busy.
