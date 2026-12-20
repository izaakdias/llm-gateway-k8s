CLUSTER ?= gateway
RELEASE ?= gw
CHART   := charts/llm-gateway

.PHONY: cluster deploy smoke forward down lint operator observability deploy-traced traces

cluster:            ## local kind cluster
	kind create cluster --name $(CLUSTER)

deploy:             ## install or upgrade the chart and wait for the pods
	helm upgrade --install $(RELEASE) $(CHART) --wait --timeout 15m

forward:            ## expose the gateway on localhost:4000
	kubectl port-forward svc/$(RELEASE)-llm-gateway-litellm 4000:4000

CH_OPERATOR := https://github.com/ClickHouse/clickhouse-operator/releases/download/v0.0.9/clickhouse-operator-helm-0.0.9.tgz
LANGFUSE_CHART_VERSION := 2.4.1

operator:           ## ClickHouse operator (no cert-manager: webhooks off, plain metrics)
	helm upgrade --install clickhouse-operator $(CH_OPERATOR) -n clickhouse-operator-system --create-namespace \
	  --set certManager.enabled=false --set webhook.enabled=false --set metrics.secure=false --wait --timeout 5m

observability:      ## Langfuse in the "observability" namespace (needs `make operator` first)
	helm repo add langfuse https://langfuse.github.io/langfuse-k8s --force-update
	helm upgrade --install langfuse langfuse/langfuse --version $(LANGFUSE_CHART_VERSION) -n observability --create-namespace \
	  -f deploy/langfuse-values.yaml --wait --timeout 20m

deploy-traced:      ## the gateway with the Langfuse callback on
	kubectl create secret generic langfuse-keys --dry-run=client -o yaml \
	  --from-literal=LANGFUSE_PUBLIC_KEY=pk-lf-local-dev-only --from-literal=LANGFUSE_SECRET_KEY=sk-lf-local-dev-only | kubectl apply -f -
	helm upgrade --install $(RELEASE) $(CHART) --set langfuse.enabled=true --set langfuse.existingSecret=langfuse-keys \
	  --wait --timeout 15m

traces:             ## check that requests became traces (needs Langfuse forwarded to localhost:3000)
	python3 scripts/check_traces.py

smoke:              ## run the end-to-end check (needs `make forward` in another terminal)
	python3 scripts/smoke_test.py

lint:
	helm lint $(CHART)
	helm template $(RELEASE) $(CHART) > /dev/null

down:
	kind delete cluster --name $(CLUSTER)
