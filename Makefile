# Pull requests run these same commands, in the same pinned images.
BUF   := bufbuild/buf:1.76.0@sha256:d81ef436d89faaffda2f5241ebccc9e4a5a9c3aed626a2dab1a54086b01487ed
TERRAFORM := hashicorp/terraform:1.15.5@sha256:15bf5a08b1fb9c9747c8ff01098aeeefb4aec9a6c24eb13e7661bdf9447e4aee
TRIVY := aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
K6    := grafana/k6:2.4.0@sha256:d41bb79cd8de5a7ad619b53570e3712633e8bff0937010a5c6c57a4747e7a276
# What contracts must stay compatible with.
BASE  ?= refs/heads/main

DOCKER_RUN := docker run --rm -v "$(CURDIR)":/repo:ro -w /repo

.DEFAULT_GOAL := help
.PHONY: help generate images image up down reset check lint contracts infra scan test test-stack cluster cluster-down test-cluster cloud-up cloud-down dashboard load load-likes load-feed load-open load-search news quality-news quality-search resend demo format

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

# Works on a copy, and with a pretended Google. It cannot reach or change anything real.
infra: ## Check and test the Terraform files
	@$(DOCKER_RUN) -e TF_PLUGIN_CACHE_DIR=/plugins -v frikkinwave-terraform:/plugins \
		--entrypoint sh $(TERRAFORM) -euc '\
		terraform fmt -check -recursive infra; \
		mkdir /work; cp -r infra deploy /work; \
		for part in foundation session edge; do \
			cd /work/infra/$$part; rm -rf .terraform; \
			terraform init -backend=false -lockfile=readonly -no-color >/dev/null; \
			terraform validate -no-color; terraform test -no-color; \
		done'

scan: ## Look for known vulnerabilities, secrets and unsafe settings
	$(DOCKER_RUN) -v frikkinwave-trivy:/root/.cache $(TRIVY) fs --quiet --exit-code 1 \
		--scanners vuln,secret,misconfig --severity HIGH,CRITICAL --include-dev-deps \
		--helm-values deploy/services/auth.yaml \
		--skip-dirs .venv --skip-dirs .git .

load-search: ## How many searches one search-api answers, among 50,000 things
	@(umask 077; docker compose exec -T auth service fake-users --count 500 \
		--output /dev/stdout > .secrets/load-users.jsonl)
	@uv run python -m scripts.load_search --k6 $(K6) --rates $(SEARCHES)

news: ## Collect news once. Made up, unless .env says NEWS_FROM=newsdata
	@docker compose run --rm --no-deps news run

ALIKE ?= 0.7,0.74,0.76,0.78,0.8
ARTICLES ?= tools/quality/articles.yaml
quality-news: ## Labels and grouping. Real: ARTICLES=.secrets/articles.yaml MODEL=openai YES=1
	@uv run python -m scripts.news_quality measure $(ARTICLES) --model $(or $(MODEL),pretend) --alike $(ALIKE) $(if $(YES),--yes)

LEAST ?= 0.25
quality-search: ## 50 searches by words, meaning and both. Real model: MODEL=openai YES=1
	@uv run python -m scripts.search_quality --least $(LEAST) --verbose \
		$(if $(MODEL),--model $(MODEL)) $(if $(YES),--yes)

# Harmless at any time: Search keeps whatever is newer.
ME ?=
WHERE ?= local
demo: ## Add made-up people. ME=your_handle: a band invites you. WHERE=production: the live site
	@uv run python -m scripts.demo --where $(WHERE) --me "$(ME)"

resend: ## Send everything to Search again, to rebuild its index
	@for service in profile social concert opportunity news; do \
		docker compose run --rm --no-deps $$service resend || exit 1; done

test: generate ## All tests, on real containers
	uv run pytest

test-stack: ## Test what `make up` started
	uv run pytest tests/stack

# Needs 10 GB of memory for Docker, without the local containers (`make down`). The last
# commit has to be pushed: Argo CD reads it from GitHub.
PART ?= everything
cluster: images ## Start a throwaway Kubernetes, as in the cloud: make cluster PART=releases
	uv run python -m scripts.cluster up $(PART)

test-cluster: ## Test what `make cluster` started: make test-cluster PART=releases
	uv run pytest tests/cluster/$(PART)

cluster-down: ## Delete the throwaway Kubernetes
	uv run python -m scripts.cluster down

# These two cost money or delete things, so Terraform shows its plan and asks.
SIZE ?= small
# STAGING=only: a rehearsal without production. STAGING=too: staging first, then production.
STAGING ?= no
cloud-up: ## Switch Google Cloud on: make cloud-up SIZE=small STAGING=only
	uv run python -m scripts.cloud up $(SIZE) --staging $(STAGING)

cloud-down: ## Switch it off, and list what still costs money
	uv run python -m scripts.cloud down

dashboard: ## Print the dashboard, to import it into Grafana
	@uv run python -m scripts.dashboard

# Fake people with tokens that work for two hours. k6 runs inside the same network.
RATES   ?= 50,100,200,400
SEARCHES ?= 100,150,200,300
SECONDS ?= 20
load: ## Measure Profile: make load RATES=100,200 SECONDS=30
	@(umask 077; docker compose exec -T auth service fake-users --count 500 \
		--output /dev/stdout > .secrets/load-users.jsonl)
	@docker run --rm --network frikkinwave_default --user "$$(id -u)" \
		-v "$(CURDIR)/tools/load":/load:ro \
		-v "$(CURDIR)/.secrets/load-users.jsonl":/users.jsonl:ro \
		-e URL=http://profile:8000 -e TOKENS=/users.jsonl \
		-e RATES=$(RATES) -e SECONDS=$(SECONDS) $(K6) run --quiet /load/profile.js

RATE    ?= 200
BATCHES ?= 1,500
WORKERS ?= 1
load-likes: ## Many likes on one post, with counting in batches and without
	@(umask 077; docker compose exec -T auth service fake-users --count 500 \
		--output /dev/stdout > .secrets/load-users.jsonl)
	@python3 scripts/load_likes.py --k6 $(K6) --rate $(RATE) --seconds $(SECONDS) \
		--batches $(BATCHES) --workers $(WORKERS)

LIMITS    ?= 0,10000,unlimited
FOLLOWERS ?= 100000
FOLLOWING ?= 30
OPENED    ?= 50,100,200
load-feed: ## The follower limit: how fast posts arrive and feeds open
	@(umask 077; docker compose exec -T auth service fake-users --count 200 \
		--output /dev/stdout > .secrets/load-users.jsonl)
	@uv run scripts/load_feed.py --k6 $(K6) --limits $(LIMITS) --followers $(FOLLOWERS) \
		--following $(FOLLOWING) --rates $(OPENED) --seconds 10

PEOPLE  ?= 5000
SENDING ?= 50,100,200,300
load-open: ## Thousands of open connections: alerts and chat
	@(umask 077; docker compose exec -T auth service fake-users --count $(PEOPLE) \
		--output /dev/stdout > .secrets/load-users.jsonl)
	@uv run python -m scripts.load_open --people $(PEOPLE) --rates $(SENDING)

format: ## Format the code and apply safe fixes
	uv run ruff format .
	uv run ruff check --fix .
