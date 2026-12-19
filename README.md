# llm-gateway-k8s

[![ci](https://github.com/izaakdias/llm-gateway-k8s/actions/workflows/ci.yml/badge.svg)](https://github.com/izaakdias/llm-gateway-k8s/actions/workflows/ci.yml)

A self-hosted LLM gateway on Kubernetes. Clients call one OpenAI-compatible endpoint; the gateway decides which model
serves the request, and every request will be traced, priced and measured.

This is being built in public, one milestone at a time. The README says what works today and what does not exist yet.

## Status

| Milestone | What | Status |
|---|---|---|
| 1. Base | Helm chart: llama.cpp serving a small local model behind a LiteLLM proxy; CI deploys it to a kind cluster and runs an end-to-end smoke test on every push | **done** |
| 2. Observability | Langfuse in the cluster: one trace per request with latency, tokens and cost | planned |
| 3. Routing | Route by data sensitivity (PII stays on the local model), cost and latency; fallback on errors and timeouts; load test (TTFT, p95, cost per 1k requests) | planned |
| 4. GPU serving | vLLM profile for GPU nodes, measured on a real GPU, compared with llama.cpp | planned |

## How it works today

```text
client ──► LiteLLM proxy (auth, OpenAI-compatible API, model aliases)
              │  model "local-small"
              ▼
           llama.cpp server (Qwen2.5-0.5B-Instruct, Q4_K_M GGUF, CPU)
```

- **One name per capability, not per model.** Clients ask for `local-small`; which backend serves it is gateway config,
  so a model can be swapped without touching clients.
- **Reproducible model.** The GGUF is pinned to a Hugging Face commit and checked against its SHA-256 by an init
  container before the server starts.
- **Pinned images.** llama.cpp `server-b13499`, LiteLLM `main-v1.83.14-stable`.
- **Auth on by default.** The proxy rejects requests without the master key; the smoke test checks that.
- **Config changes roll the pods.** The LiteLLM deployment carries a checksum of its config.

## CI is the cluster

Every push runs two jobs:

1. **lint**: `helm lint`, the rendered manifests validated with kubeconform, scripts compiled.
2. **e2e**: a kind cluster on the GitHub runner, `helm install --wait`, then [`scripts/smoke_test.py`](scripts/smoke_test.py)
   through a port-forward: readiness, a request without a key must fail, and 10 chat completions must return text.
   The run summary shows latency, and `smoke-report.json` is attached as an artifact.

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
charts/llm-gateway/   Helm chart (llama.cpp, LiteLLM, config, secret)
scripts/              smoke test
.github/workflows/    lint + kind end-to-end
```

## License

MIT
