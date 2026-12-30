# Frikkinwave

A social platform for musicians, built to learn and prove how distributed systems scale.

**Now:** the contracts, local infrastructure and automatic checks are done. No service is built yet. See [docs/STATUS.md](docs/STATUS.md).

## Run it
You need Docker, [uv](https://docs.astral.sh/uv/) and Make.

```bash
make up          # start Postgres, PgBouncer, Redis, Kafka and Qdrant
make test-stack  # check that they work
make down        # stop them, keeping the data
```

`make help` lists the other commands.

## Find your way around

| Folder | Contents |
| --- | --- |
| [docs/PLAN.md](docs/PLAN.md) | What is being built, and in what order |
| [docs/decisions/](docs/decisions/) | Why each major choice was made |
| [contracts/](contracts/) | APIs, events, tables and the search index |
| [tests/contracts/](tests/contracts/) | Tests of those contracts on real databases, including races |
| [compose.yaml](compose.yaml) | Everything `make up` starts |
