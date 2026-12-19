CLUSTER ?= gateway
RELEASE ?= gw
CHART   := charts/llm-gateway

.PHONY: cluster deploy smoke forward down lint

cluster:            ## local kind cluster
	kind create cluster --name $(CLUSTER)

deploy:             ## install or upgrade the chart and wait for the pods
	helm upgrade --install $(RELEASE) $(CHART) --wait --timeout 15m

forward:            ## expose the gateway on localhost:4000
	kubectl port-forward svc/$(RELEASE)-llm-gateway-litellm 4000:4000

smoke:              ## run the end-to-end check (needs `make forward` in another terminal)
	python3 scripts/smoke_test.py

lint:
	helm lint $(CHART)
	helm template $(RELEASE) $(CHART) > /dev/null

down:
	kind delete cluster --name $(CLUSTER)
