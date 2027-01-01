# Frikkinwave

Musician social platform, built to learn and prove distributed-system scaling. Solo developer.

## Read first
- `docs/STATUS.md`: current step and next action. Read at the start of every session; update it at the end.
- `docs/PLAN.md`: the approved plan. It is long, so read only the sections the task needs.
- `docs/private/notes.md`: private notes, kept only on this machine. Never commit them or copy them into tracked files.
- `docs/SCHEMA_NOTES.md`: column-level tables and tricky SQL. Read before touching a schema.

## Hard rules
- Build each part once, in its final form. No throwaway versions and no simplified stand-ins.
- Follow the build order in `docs/PLAN.md`. Do not start a later step early.
- Do not add a technology that is not in the plan. If the plan seems wrong, stop and say so.
- Never create or change real cloud resources without explicit approval. The Google Cloud account was opened early, but create nothing in it before step 13.
- No secrets in Git.

## Architecture rules
- A user has no role. Permission comes from profile ownership or active band admin status, checked in the service on every write. One exception: moderators are a list of user IDs in Social's settings (decision 0018).
- A service never reads another service's tables. It uses gRPC when it needs an answer and Kafka when it announces a fact.
- Events go through the outbox table, in the same transaction as the change. Never publish straight to Kafka from a request.
- Every consumer must handle the same event twice safely.
- Every gRPC call has a deadline and a fallback. Prefer batch calls.
- Protobuf and event fields are only added, never renamed, removed or reused.
- Migrations must work with both the old and new code. So name every column: a prepared `SELECT *` fails once when a column is added.
- Use `libs/service` for tokens, database, outbox, consumers, gRPC calls and logs. Do not write these again in a service.
- `libs/` holds technical code only, never business logic or database models.
- DMs and portfolio files are never indexed or logged.
- Text from users, news and models is untrusted. Validate LLM output against a schema.
- Experiments are configuration switches, not separate code.

## Stack
Python, FastAPI, gRPC, Postgres, PgBouncer, Redis, Kafka, Qdrant, Next.js (in `frikkinwave-frontend`, on Vercel), Docker Compose, Terraform, Helm, Argo CD, GKE, GitHub Actions. Tests: pytest, Testcontainers, k6. Quality: Ruff, mypy, buf. Python packages: uv.

## Working style
- Plan before multi-file changes and wait for approval.
- Write tests with the code. Concurrency rules need a real Postgres test, not a mock.
- Say directly when something is a bad idea.
- Explain new infrastructure concepts one at a time, with small diagrams.

## Commands
Add build, test and run commands here as they are created.
- `make up`: build the services, then start them with all local infrastructure and Kafka topics. `make down` stops it and keeps the data. `make reset` deletes the data.
- `make check`: Ruff, mypy, buf and Trivy, as in a pull request.
- `make generate`: rebuild `libs/contracts` from the protobuf files. `make lint` and `make test` do it first.
- `make test`: all tests on real containers. One file: `uv run pytest tests/contracts/test_chat_tables.py`
- `make infra`: check and test the Terraform files with a pretended Google. `infra/README.md` says what each part is. Never apply without approval.
- `make image SERVICE=auth`: build and scan one image. New migrations go in `services/<name>/src/*/migrations/versions/`; never edit a merged one.
- `make test-stack`: test what `make up` started.
- `make cluster`, `make test-cluster`, `make cluster-down`: the same in a throwaway Kubernetes, from `deploy/`. The last commit has to be pushed. Needs kind, helm, 10 GB of memory for Docker, and `make down` first. This Mac gives Docker 8 GB, so let GitHub do it: `gh workflow run nightly.yml --ref the-branch`, before merging a change to `deploy/`. `PART=releases` is the smaller one, for releases and scaling. Name the cluster in every `kubectl` and `helm` command: `--context kind-frikkinwave-check`.
- `make cloud-up SIZE=small`, `make cloud-down`: switch Google Cloud on and off. They cost money: only when Udit asks. `STAGING=only`: a rehearsal without production.
- `make dashboard`: print the Grafana dashboard. Its numbers come from the rules named `kept:` in `deploy/operators.yaml`.
- `make load RATES=100,200 SECONDS=30`: measure Profile with k6. Write results worth keeping in `docs/MEASUREMENTS.md`.
- `make load-likes RATE=500 SECONDS=60`: likes on one post, counted with batches and without.
- `make load-feed LIMITS=0,10000,unlimited`: how fast posts arrive and feeds open, for each follower limit.
- `make load-open PEOPLE=5000 SENDING=50,300`: thousands of open connections on `live` and `chat`.
- `make load-search SEARCHES=100,150`: how many searches one `search-api` answers.
- `make quality-search`: 50 labelled searches by words, meaning and both. Free with the pretended model. `MODEL=openai YES=1` costs real money: only when Udit asks.
- `make news`: collect news once, as `news-job` does every 30 minutes. Made-up articles unless `.env` says `NEWS_FROM=newsdata`.
- `make quality-news`: how well articles are labelled and grouped. Free with the pretended model; real only when Udit asks.
- `make demo`: fill the local system with 36 made-up people. `WHERE=production`: the live site, only when Udit asks. `ME=your_handle`: a band also invites you. Draws 47 pictures the first time, which Google Vision checks if `.env` says so.
- `make resend`: send everything to Search again, to rebuild its index.
- `make format`: format the code and apply safe fixes.
- `make help`: list all commands.
