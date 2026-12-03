SHELL := /bin/bash
COMPOSE := docker compose -p selfheal-demo
IMAGE ?= ghcr.io/evannn-dev/self-healing-devops-pipeline:local

.PHONY: help up down down-v restart ps logs test lint deploy rollback smoke e2e chaos heal-demo dashboard

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

up: ## Build images and start the full stack
	./scripts/deploy.sh --build

down: ## Stop the stack, keep volumes
	$(COMPOSE) down --remove-orphans

down-v: ## Stop the stack and delete volumes
	$(COMPOSE) down -v --remove-orphans

restart: ## Restart the stack
	$(COMPOSE) restart

ps: ## Show service status
	$(COMPOSE) ps

logs: ## Tail logs
	$(COMPOSE) logs -f --tail=100

test: ## Run unit tests
	cd app && python -m pytest -q

lint: ## Run ruff
	cd app && ruff check .

deploy: ## Deploy an image: make deploy IMAGE=ghcr.io/...
	./scripts/deploy.sh "$(IMAGE)"

rollback: ## Roll back to the previous image
	./scripts/rollback.sh

smoke: ## Run the health gate against the running app
	./scripts/smoke-test.sh

e2e: ## Full-stack self-healing test (builds, breaks and heals the app)
	./scripts/e2e-selfheal.sh

chaos: ## Inject a fault: make chaos MODE=unready
	./scripts/chaos.sh $(or $(MODE),unready)

heal-demo: chaos ## Break readiness and watch the healer fix it
	@echo "Watch: docker compose -p selfheal-demo logs -f healer"

dashboard: ## Open the live monitoring dashboard
	@open http://127.0.0.1:8080 >/dev/null 2>&1 || \
		xdg-open http://127.0.0.1:8080 >/dev/null 2>&1 || \
		echo "Open http://127.0.0.1:8080"
