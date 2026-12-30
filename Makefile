# Pull requests run these same commands, in the same pinned images.
BUF   := bufbuild/buf:1.76.0@sha256:d81ef436d89faaffda2f5241ebccc9e4a5a9c3aed626a2dab1a54086b01487ed
TRIVY := aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
# What contracts must stay compatible with.
BASE  ?= refs/heads/main

DOCKER_RUN := docker run --rm -v "$(CURDIR)":/repo:ro -w /repo

.DEFAULT_GOAL := help
.PHONY: help generate images image up down reset check lint contracts scan test test-stack format

help: ## List the commands
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /|/' | column -t -s '|'

generate: ## Turn the protobuf files into Python code
	@uv run scripts/generate_contracts.py

images: generate ## Build the image of every service
	@uv run scripts/dev_env.py
	docker compose build

image: generate ## Build and scan one image: make image SERVICE=auth
	docker build --build-arg SERVICE=$(SERVICE) --tag frikkinwave/$(SERVICE) .
	docker save frikkinwave/$(SERVICE) | docker run --rm -i -v frikkinwave-trivy:/root/.cache \
		--entrypoint sh $(TRIVY) -c 'cat > /tmp/image.tar && trivy image --quiet --exit-code 1 \
		--severity HIGH,CRITICAL --ignore-unfixed --input /tmp/image.tar'

# Topics first: a consumer that starts without its topic takes minutes to notice it.
up: images ## Start the infrastructure and every finished service
	docker compose up -d --wait kafka
	@uv run scripts/create_topics.py
	docker compose up -d --wait

down: ## Stop it, keeping the data
	docker compose down

reset: ## Stop it and delete its data
	docker compose down --volumes

check: lint contracts scan ## Run every check except the tests

lint: generate ## Ruff and mypy
	uv run ruff format --check .
	uv run ruff check .
	uv run mypy

contracts: ## Lint the protobuf files and refuse breaking changes
	$(DOCKER_RUN) $(BUF) lint contracts
	$(DOCKER_RUN) $(BUF) breaking contracts --against ".git#ref=$(BASE),subdir=contracts"

scan: ## Look for known vulnerabilities, secrets and unsafe settings
	$(DOCKER_RUN) -v frikkinwave-trivy:/root/.cache $(TRIVY) fs --quiet --exit-code 1 \
		--scanners vuln,secret,misconfig --severity HIGH,CRITICAL --include-dev-deps \
		--skip-dirs .venv --skip-dirs .git .

test: generate ## All tests, on real containers
	uv run pytest

test-stack: ## Test what `make up` started
	uv run pytest tests/stack

format: ## Format the code and apply safe fixes
	uv run ruff format .
	uv run ruff check --fix .
