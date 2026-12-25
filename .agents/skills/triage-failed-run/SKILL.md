---
name: triage-failed-run
description: Find out why a remedy-agent run or issue group failed. Use for a failed Job, a missing pull request or a stop reason.
---
1. Get `run_id` from the Job log or the pull request record. Exit code 1: the run or a group hit an error. A group that could not be fixed exits 0, but a run that used up a budget without a pull request exits 1. Exit code 2: the mission is wrong; run `remedy config validate`.
2. Read `error` and `stop` in the JSON result. "fails on the untouched base branch" means the repository, not the agent: run the same command there.
3. For a group, read `reason`: `policy` (the diff touched a protected file, grew too large or suppressed a rule), `build`, `test`, `sonar` (issue still open or new issues).
4. Open the trace of the session `run_id` in Langfuse. Content is absent unless `telemetry.capture_content` is on.
5. "no open pull request, delete them": an earlier run died between the two steps. Delete the branch.
6. Temporary Sonar projects left behind by a killed run: the next run deletes those older than a day.
Never paste code or logs of a customer into a public issue.
