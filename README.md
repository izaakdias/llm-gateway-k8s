# llm-gateway-k8s

[![ci](https://github.com/izaakdias/llm-gateway-k8s/actions/workflows/ci.yml/badge.svg)](https://github.com/izaakdias/llm-gateway-k8s/actions/workflows/ci.yml)

A self-hosted LLM gateway on Kubernetes. Clients call one OpenAI-compatible endpoint; the gateway decides which model
serves the request, and every request is traced, priced and measured.

This is being built in public, one milestone at a time. The README says what works today and what does not exist yet.

## Status

| Milestone | What | Status |
|---|---|---|
| 1. Base | Helm chart: llama.cpp serving a small local model behind a LiteLLM proxy; CI deploys it to a kind cluster and runs an end-to-end smoke test on every push | **done** |
| 2. Observability | Langfuse in its own namespace; LiteLLM exports an OpenTelemetry trace per request; CI checks the traces arrive | **done** |
| 3. Routing | Personal data stays on the local model; a hosted route with cost tracking; fallback to local when the provider fails; load test (TTFT, p95, cost per 1k requests) and an outage drill in CI | **done** |
| 4. GPU serving | vLLM profile for GPU nodes, measured on a real GPU, compared with llama.cpp | planned |

## How it works today

```text
client ──► LiteLLM proxy (auth, OpenAI-compatible API) ─────────────────OTLP──► Langfuse (namespace: observability)
              │
              ├─ pii_router hook: personal data in a request to "hosted"? rewrite it to "local-small"
              │
              ├─ model "hosted" ──► hosted provider (any OpenAI-compatible API; a stub in CI)
              │        │ provider down or erroring
              │        ▼ fallback
              └─ model "local-small" ──► llama.cpp server (Qwen2.5-0.5B-Instruct, Q4_K_M GGUF, CPU)
```

- **One name per capability, not per model.** Clients ask for `local-small`; which backend serves it is gateway config,
  so a model can be swapped without touching clients.
- **Reproducible model.** The GGUF is pinned to a Hugging Face commit and checked against its SHA-256 by an init
  container before the server starts.
- **Pinned images.** llama.cpp `server-b13499`, LiteLLM `v1.114.2`.
- **Auth on by default.** The proxy rejects requests without the master key; the smoke test checks that.
- **Config changes roll the pods.** The LiteLLM deployment carries a checksum of its config.
- **Tracing is opt-in and lives apart.** Langfuse is installed from its official chart into its own namespace
  ([`deploy/langfuse-values.yaml`](deploy/langfuse-values.yaml)); the gateway only needs `langfuse.enabled=true` and a
  Secret with the keys. Observability is shared infrastructure, so it is not bundled into the gateway chart.

## Observability (milestone 2)

LiteLLM's `langfuse_otel` callback exports one OpenTelemetry trace per request to Langfuse's `/api/public/otel`
endpoint. Each generation records the model, input/output tokens and latency.

What the first green run showed (10 requests through the gateway, CI runner):

| | |
|---|---|
| Traces visible in Langfuse after the last request | ~10 s |
| Sample generation | model `local-small`, 35 input / 2 output tokens, 0.034 s |
| Cost | not recorded: the local model has no price configured yet (milestone 3 adds a priced model) |
| Time to first token | not recorded: the smoke test does not stream |

**What broke on the way, and why it matters.** The first run failed even though every pod was healthy. Langfuse v4
dropped the legacy ingestion route that LiteLLM's older `langfuse` callback uses (every export got a 400), and the
`GET /api/public/traces` read route now returns 404. The fix was to switch to OpenTelemetry for writes and the v2
observations API for reads. Health checks alone would have shipped a gateway that silently lost every trace; the
end-to-end check caught it.

**Why 10 requests gave 12 traces.** The first green run counted 12 traces for 10 successful requests: 22
observations, 12 generations and 10 spans. The two extra traces come from the one request the smoke test sends
*without* a key. A local run against the same LiteLLM version (1.83.14), with a fake model backend and an OTLP
receiver, gives the same counts:

| request | traces | spans per trace |
|---|---|---|
| successful completion | 1 | 2: `litellm_request` (a generation in Langfuse) and `raw_gen_ai_request` |
| rejected (401, no key) | **2** | 1 each: `litellm_request` with status ERROR |

In LiteLLM's proxy, an auth failure is logged by `_handle_logging_proxy_only_error`, which calls the async failure
handler and then starts a thread with the sync one. The OpenTelemetry logger implements both, so the same rejection
is exported twice.

Before reporting it upstream I checked the latest release: it was already fixed by
[BerriAI/litellm#47124](https://github.com/BerriAI/litellm/pull/47124) (merged 20 Oct 2026), which makes the sync
failure run of an async request skip loggers that have an async failure hook. The same reproduction gives 2 traces
per rejected request on 1.83.14 and 1 on 1.114.2, so the chart now pins 1.114.2. On it, the smoke test produces 11
traces: 10 successful and 1 error.

The check is now exact: successful traces must equal the requests sent, and the rejected request must show up as at
least one ERROR trace. It waits a few seconds after the counts are met and reads again, so traces that arrive late
fail the run. It asks for "at least one" error trace, so it held through the upgrade, and the report records how many
there were.

**Setup notes.**
- ClickHouse runs through the ClickHouse operator with its webhooks off, so cert-manager is not needed on a test
  cluster. Keep the webhooks on in production.
- Langfuse's headless init creates the org, project and API keys at startup, so CI never touches the UI.
- All keys and passwords in this repository are throwaway values for local and CI clusters.

## Routing (milestone 3)

Clients ask for `hosted` or `local-small`. Two rules sit in front of the hosted provider:

- **Personal data never leaves the cluster.** A LiteLLM pre-call hook,
  [`files/pii_router.py`](charts/llm-gateway/files/pii_router.py), looks for structured identifiers (email, phone
  number, payment card with a Luhn check, UK National Insurance number, IBAN with its checksum, Brazilian CPF with its
  check digits). If a request to `hosted` has one, the hook rewrites it to `local-small` before any provider is
  called. The request is still answered. The hook **fails closed**: content it cannot inspect (an image part) or an
  error while inspecting also stays local. It does not catch names, addresses or free-text health details; that needs
  an NER model such as Presidio and is out of scope here.
- **A provider outage is not an outage.** If the hosted provider errors or is unreachable, the router answers from the
  local model. Requests rerouted for personal data never fall back to hosted.

Which backend answered is read from LiteLLM's `x-litellm-model-api-base` response header. The body's `model` field
echoes what the client asked for, so it cannot be trusted for this.

**What CI showed** (run on 20 Dec 2026 with LiteLLM 1.83.14; 4 workers, 20% of requests with personal data):

| | hosted (stub) | local (0.5B, CPU) |
|---|---|---|
| Requests, non-streamed + streamed | 152 + 48 | 48 + 12 |
| Latency p50 / p95, non-streamed | 0.020 / 0.061 s | 1.141 / 1.418 s |
| Time to first token p50 / p95, streamed | 0.034 / 0.054 s | 0.551 / 0.612 s |
| Errors | 0 | 0 |
| Requests with personal data that reached hosted | 0 | |

The run after the upgrade to 1.114.2 passed the same checks, with 0 errors and 0 requests with personal data sent to
hosted; its latencies moved with the runner (hosted p50 0.027 s, local p50 1.37 s, outage drill 0.49 to 0.59 s).

Read these for what they are. The hosted provider in CI is a stub that answers instantly, so its column is the
gateway's own overhead (LiteLLM, the hook and the port-forward), not a provider's latency. The local column is a 0.5B
model on a shared CPU runner with 2 parallel slots under 4 workers.

**Cost.** LiteLLM prices every hosted response (`x-litellm-response-cost`) from `input_cost_per_token` and
`output_cost_per_token`. CI uses example prices ($0.15 and $0.60 per million tokens), not any provider's. With them,
1,000 requests cost $0.0033 in the mix, against $0.0044 if every request had gone to hosted, because 24% were
answered locally. The absolute numbers are tiny because the stub replies with five tokens. The local model shows a
cost of 0, which is its marginal token cost, not its cost: the CPU or GPU it runs on is not counted.

**Outage drill.** CI scales the stub to zero and sends clean requests to `hosted`: all of them succeeded from the
local model (`x-litellm-attempted-fallbacks: 1`) in 0.32 to 0.42 s, about the local model's normal latency. A request
with a card number went straight to local with no fallback attempt.

**What the first local run caught.** With LiteLLM's defaults (on 1.83.14), each fallback took about 4.7 s against a
dead provider: the router retries twice with backoff before falling back, on top of the OpenAI client's own retries. Setting retries
to 0 on the hosted route (`hosted.retries`, the chart default) brought it to about 0.03 s on a laptop. The trade-off:
a single transient error now goes to the local model instead of being retried.

## CI is the cluster

Every push runs three jobs:

1. **lint**: `helm lint`, the rendered manifests validated with kubeconform (default and routing values), scripts
   compiled, the PII router's unit tests.
2. **e2e**: a kind cluster on the GitHub runner with the stub provider and the gateway with routing on. Then, through
   a port-forward: [`scripts/smoke_test.py`](scripts/smoke_test.py) (readiness, a request without a key must fail,
   10 chat completions must return text), [`scripts/route_test.py`](scripts/route_test.py) (clean requests reach
   hosted with a cost, personal data stays local, streamed or not), [`scripts/load_test.py`](scripts/load_test.py)
   (fails on any error or any personal data sent to hosted) and the outage drill. The reports are attached as
   artifacts and summarised on the run page.
3. **e2e-observability**: the same cluster plus the ClickHouse operator and Langfuse, the gateway with tracing on, the
   smoke test, then [`scripts/check_traces.py`](scripts/check_traces.py), which polls Langfuse until every request
   shows up as a trace (or fails after 4 minutes). Successful traces must match the requests exactly, and the
   rejected request must show up as an error.

All latencies come from a shared CPU runner. They show the paths work end to end; they are not a benchmark.

## Run it locally

Needs Docker, [kind](https://kind.sigs.k8s.io/), kubectl, Helm and about 3 GB of free disk.

```bash
make cluster      # kind cluster named "gateway"
make deploy       # helm install, waits for the model download and both pods
make forward      # in another terminal: gateway on localhost:4000
make smoke        # end-to-end check
```

With routing (a stub stands in for the hosted provider):

```bash
make stub deploy-routed
make forward      # in another terminal
make routes load  # routing checks, then the load test
make outage       # scale the stub to zero, check the fallback, bring it back
make test         # unit tests for the PII router (needs pytest)
```

For a real provider, set `hosted.model` (for example `openai/gpt-4o-mini`), drop `hosted.apiBase`, put the key in a
Secret as `HOSTED_API_KEY` and pass it as `hosted.existingSecret`. Leave the prices empty and LiteLLM's price map
applies.

With tracing (needs about 6 GB of RAM for Docker and more disk for the Langfuse images):

```bash
make operator observability deploy-traced
kubectl -n observability port-forward svc/langfuse-web 3000:3000   # UI on localhost:3000
make traces
```

Then call it like any OpenAI-compatible API:

```bash
curl http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer sk-local-dev-only" \
  -H "Content-Type: application/json" \
  -d '{"model": "local-small", "messages": [{"role": "user", "content": "Say hello"}]}'
```

The default master key is for local testing only. Set `litellm.existingSecret` to a Secret holding
`LITELLM_MASTER_KEY` for anything else.

## Layout

```text
charts/llm-gateway/   Helm chart (llama.cpp, LiteLLM, config, secret, PII router hook, optional Langfuse callback)
deploy/               Langfuse values, routing values, the stub provider
scripts/              smoke test, trace check, routing checks, load test
tests/                unit tests for the PII router
.github/workflows/    lint + two kind end-to-end jobs
```

## License

MIT
