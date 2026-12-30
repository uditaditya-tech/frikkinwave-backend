# Frikkinwave

A social platform for musicians, built to learn and prove how distributed systems scale.

**Now:** the contracts, local infrastructure, automatic checks and shared libraries are done. Auth and Profile are the first finished services. See [docs/STATUS.md](docs/STATUS.md).

## Run it
You need Docker, [uv](https://docs.astral.sh/uv/) and Make.

```bash
make up          # start the infrastructure and the finished services
make test-stack  # check that they work
make load        # measure Profile with k6
make down        # stop them, keeping the data
```

`make help` lists the other commands.

### Real Google sign-in (optional)
Everything else works without it.
1. In the Google Cloud console, create an OAuth client of type "Web application".
2. Add the redirect address `http://localhost:18001/v1/auth/google/callback`.
3. Put its ID and secret in `.env`, as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. Git ignores this file.
4. There is no website yet, so send the browser to the API afterwards: `WEB_URL=http://localhost:18001 make up`
5. Open `http://localhost:18001/v1/auth/google/start?return_to=/v1/me`

## Find your way around

| Folder | Contents |
| --- | --- |
| [docs/PLAN.md](docs/PLAN.md) | What is being built, and in what order |
| [docs/decisions/](docs/decisions/) | Why each major choice was made |
| [docs/MEASUREMENTS.md](docs/MEASUREMENTS.md) | What it can handle so far |
| [contracts/](contracts/) | APIs, events, tables and the search index |
| [libs/service/](libs/service/) | Technical code every service uses |
| [services/](services/) | One folder per service |
| [tools/load/](tools/load/) | Load tests |
| [tests/service/](tests/service/) | Tests of that code during crashes and outages |
| [tests/contracts/](tests/contracts/) | Tests of those contracts on real databases, including races |
| [compose.yaml](compose.yaml) | Everything `make up` starts |
