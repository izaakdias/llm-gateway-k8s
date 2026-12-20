# llm-gateway-k8s

[![ci](https://github.com/izaakdias/llm-gateway-k8s/actions/workflows/ci.yml/badge.svg)](https://github.com/izaakdias/llm-gateway-k8s/actions/workflows/ci.yml)

A self-hosted LLM gateway on Kubernetes. Clients call one OpenAI-compatible endpoint; the gateway decides which model
serves the request, and every request will be traced, priced and measured.

This is being built in public, one milestone at a time. The README says what works today and what does not exist yet.

## Status

| Milestone | What | Status |
|---|---|---|
| 1. Base | Helm chart: llama.cpp serving a small local model behind a LiteLLM proxy; CI deploys it to a kind cluster and runs an end-to-end smoke test on every push | **done** |
| 2. Observability | Langfuse in its own namespace; LiteLLM exports an OpenTelemetry trace per request; CI checks the traces arrive | **done** |
| 3. Routing | Route by data sensitivity (PII stays on the local model), cost and latency; fallback on errors and timeouts; load test (TTFT, p95, cost per 1k requests) | planned |
| 4. GPU serving | vLLM profile for GPU nodes, measured on a real GPU, compared with llama.cpp | planned |

## How it works today

```text
client ──► LiteLLM proxy (auth, OpenAI-compatible API, model aliases) ──OTLP──► Langfuse (namespace: observability)
              │  model "local-small"                                            web + worker
              ▼                                                                 Postgres, ClickHouse, Valkey, SeaweedFS
           llama.cpp server (Qwen2.5-0.5B-Instruct, Q4_K_M GGUF, CPU)
```

- **One name per capability, not per model.** Clients ask for `local-small`; which backend serves it is gateway config,
  so a model can be swapped without touching clients.
- **Reproducible model.** The GGUF is pinned to a Hugging Face commit and checked against its SHA-256 by an init
  container before the server starts.
- **Pinned images.** llama.cpp `server-b13499`, LiteLLM `main-v1.83.14-stable`.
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
is exported twice. It looks like a double-logging quirk in LiteLLM; I have not checked whether it is tracked upstream.

The check is now exact: successful traces must equal the requests sent, and the rejected request must show up as at
least one ERROR trace. It waits a few seconds after the counts are met and reads again, so traces that arrive late
fail the run. It asks for "at least one" error trace so a LiteLLM upgrade that stops logging rejections twice does not
break CI, and the report records how many there were.

**Setup notes.**
- ClickHouse runs through the ClickHouse operator with its webhooks off, so cert-manager is not needed on a test
  cluster. Keep the webhooks on in production.
- Langfuse's headless init creates the org, project and API keys at startup, so CI never touches the UI.
- All keys and passwords in this repository are throwaway values for local and CI clusters.

## CI is the cluster

Every push runs three jobs:

1. **lint**: `helm lint`, the rendered manifests validated with kubeconform, scripts compiled.
2. **e2e**: a kind cluster on the GitHub runner, `helm install --wait`, then [`scripts/smoke_test.py`](scripts/smoke_test.py)
   through a port-forward: readiness, a request without a key must fail, and 10 chat completions must return text.
   The run summary shows latency, and `smoke-report.json` is attached as an artifact.
3. **e2e-observability**: the same cluster plus the ClickHouse operator and Langfuse, the gateway with tracing on, the
   smoke test, then [`scripts/check_traces.py`](scripts/check_traces.py), which polls Langfuse until every request
   shows up as a trace (or fails after 4 minutes). Successful traces must match the requests exactly, and the
   rejected request must show up as an error.

Those latencies come from a shared CPU runner with a 0.5B model. They show the path works end to end; they are not a
benchmark. Real numbers come in milestone 3.

## Run it locally

Needs Docker, [kind](https://kind.sigs.k8s.io/), kubectl, Helm and about 3 GB of free disk.

```bash
make cluster      # kind cluster named "gateway"
make deploy       # helm install, waits for the model download and both pods
make forward      # in another terminal: gateway on localhost:4000
make smoke        # end-to-end check
```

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
charts/llm-gateway/   Helm chart (llama.cpp, LiteLLM, config, secret, optional Langfuse callback)
deploy/               values for the official Langfuse chart on kind
scripts/              smoke test, trace check
.github/workflows/    lint + two kind end-to-end jobs
```

## License

MIT
