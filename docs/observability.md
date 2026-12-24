# Observability

remedy-agent emits OpenTelemetry traces, metrics and JSON logs. Traces show what the model
and the tools did for each issue group. Metrics show how the agent behaves over time. Logs
are for the details that do not fit either.

## What you get

- **One trace per issue group.** `span("group", ...)` starts a new root trace, so a group
  is one trace in Langfuse. Each group trace has a span link to the `run` span. Other spans
  nest normally under the group.
- **Identifiers on every span**, including Strands' own spans: `remedy.run_id`,
  `remedy.mission`, `remedy.group_id`, plus `langfuse.session.id` (= run id),
  `langfuse.trace.name` and `langfuse.trace.tags`.
- **Metrics** with a `mission` label on every series (table below).
- **JSON logs** on stderr with `run_id`, `group_id`, `trace_id` and `span_id`. Stdout is reserved
  for command output and MCP stdio, so logs never go there.

## Following a pull request back to its trace

1. Open the PR. Its record holds `run_id` and `group_id`.
2. In Langfuse, filter traces by session `langfuse.session.id = <run_id>`.
3. Pick the trace named `remedy-group` whose `remedy.group_id` equals the PR's group id.
   The `run` span is linked from that trace.
4. In logs, filter by the same `run_id`, `group_id` or `trace_id`.

## Metrics

Names below are the OpenTelemetry names. Prometheus names are what the Collector's
prometheus exporter produces; the dashboard and alerts use the Prometheus names.

| OpenTelemetry | Type | Labels | Prometheus name | Meaning |
|---|---|---|---|---|
| `remedy.issues` | counter | `outcome` (selected, skipped, fixed, failed, deferred, other) | `remedy_issues_total` | Issue groups by outcome |
| `remedy.prs.opened` | counter | | `remedy_prs_opened_total` | Pull requests opened |
| `remedy.prs` | gauge | `state` (open, merged, closed, other) | `remedy_prs` | Current PRs by state |
| `remedy.llm.tokens` | counter | `model`, `kind` (input, output, cache_read, cache_write) | `remedy_llm_tokens_total` | Tokens |
| `remedy.llm.cost` | counter, unit USD | `model` | `remedy_llm_cost_USD_total` | Cost |
| `remedy.verification.duration` | histogram, s | `stage` (setup, build, test, reports, sonar, other) | `remedy_verification_duration_seconds` | Stage duration, buckets 1 s to 1 h |
| `remedy.stops` | counter | `reason` (StopReason values, other) | `remedy_stops_total` | Early stops |
| `remedy.runs` | counter | `status` (ok, failed) | `remedy_runs_total` | Finished runs |
| `remedy.run.duration` | histogram, s | | `remedy_run_duration_seconds` | Run duration |
| `remedy.last_success` | gauge, s | | `remedy_last_success_seconds` | Unix time of the last successful run |

Label values outside these sets become `other`. The `model` label keeps the first 16 distinct
values and then uses `other`.

Counters are exported as deltas. The Collector's `deltatocumulative` processor keeps the
running total, so a job restart does not reset a series.

Open point: the Prometheus name of the cost counter (`remedy_llm_cost_USD_total`) assumes the
Collector keeps the unit token `USD` unchanged. This was not verified against a running
Collector in the authoring session.

## Content capture

Strands records prompts, completions, tool arguments and results, tool definitions, system
prompts and exception messages on its spans. This is off by default (`telemetry.capture_content:
false`). When it is off, the agent removes that content in the process, whatever environment
variables are set:

- Spans from Strands pass an allow-list of attribute keys. Everything else is dropped.
- Span events are dropped, except `exception`, which keeps only `exception.type`.
- Error status keeps only the exception type name.
- Our own spans pass a deny-list for the same keys.

Logs show the exception type and frames but not the message. Known secrets (registered with
`register_secret`) and token patterns (GitHub, SonarQube, AWS, Bearer) are replaced in logs.

The test `tests/telemetry/test_content_policy.py` runs a real Strands agent with a scripted
model. It places a canary string in the prompt, system prompt, tool description, tool arguments,
tool result, tool exception and model output. A positive control confirms that Strands emits
them when capture is on, and the test checks that none of them is exported when it is off.

Turning capture on sends prompts and code to the trace backend. Do this only where that is
allowed.

## Deployment

### AKS (own backend)

1. Deploy an OpenTelemetry Collector (see `deploy/observability/otel-collector.yaml`).
2. Set on the agent:
   - `OTEL_EXPORTER_OTLP_ENDPOINT=http://<collector>:4318`
   - `OTEL_SERVICE_NAME` (optional, default `remedy-agent`)
   - `REMEDY_ENVIRONMENT` (sets `deployment.environment.name`)
3. Set the Collector's `LANGFUSE_OTLP_ENDPOINT`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_PROJECT_ID`
   from a Secret. Do not put them in the config file.
4. Prometheus scrapes the Collector on port 8889; `prometheus/alerts.yaml` is loaded as rules.

For local work, `deploy/observability/compose.yaml` starts the Collector, Prometheus and Grafana.
Langfuse is not included: run it separately and point `LANGFUSE_OTLP_ENDPOINT` at it.

### AgentCore

AgentCore runs the ADOT distribution, which installs a global TracerProvider and MeterProvider.
`setup_telemetry` reuses them, adds its own policy processor in front, and adds no second
exporter. ADOT therefore receives the same scrubbed spans.

To send telemetry to your own backend instead of ADOT, set `DISABLE_ADOT_OBSERVABILITY=true`
and set the standard `OTEL_EXPORTER_OTLP_*` variables. Metric views, such as the histogram
buckets and delta temporality, apply only when this package installs its own providers.

## Flushing

`flush()` waits at most 10 seconds in total. It never raises, and it is safe to call twice.
Call it before the process exits.
