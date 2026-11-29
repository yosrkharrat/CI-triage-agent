# 0008. Traces go out over OTLP; Langfuse is a configuration, not a dependency

Date: 2026-11-29 · Status: accepted

## Context

v1 traced with Logfire. v2 should send traces to an LLM observability tool
(Langfuse, LangWatch or Logfire, undecided), with one trace per run that
holds every step and every model call with its tokens.

## Decision

Keep OpenTelemetry as the only tracing API.

- pydantic-ai's instrumentation (via `logfire.instrument_pydantic_ai`)
  already emits OpenTelemetry spans in the GenAI conventions: model, tokens,
  tool calls, messages.
- Temporal's `TracingInterceptor` wraps workflow and activity spans around
  them, so a run reads as capture → diagnose (with its model turns nested) →
  verify → post.
- Exporters are chosen by environment: `LOGFIRE_TOKEN` for Logfire;
  `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` add an OTLP exporter to
  Langfuse's endpoint with basic auth; the standard
  `OTEL_EXPORTER_OTLP_*` variables reach anything else (LangWatch, a
  collector).

## Alternatives

- **The Langfuse SDK.** Richer Langfuse features (datasets, scores from code),
  and a second tracing API to keep consistent with the first.

## Consequences

- Switching tools is a change of environment variables; trying two tools for
  a day each, as the design doc plans, costs nothing in code.
- Logfire already reads the standard `OTEL_EXPORTER_OTLP_*` variables; adding
  an exporter for them too would send every span twice. Only Langfuse, whose
  auth header has to be built from a key pair, gets an explicit exporter.
- Eval runs are not yet tagged as a dataset run in the tracing tool; the gate
  (0005) reads the eval's own report.
