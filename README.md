# Frikkinwave

A social platform for musicians, built to learn and prove how distributed systems scale.

**Now:** the contracts, local infrastructure, automatic checks and shared libraries are done. All ten services are finished. The website comes next, in its own repository, [frikkinwave-frontend](https://github.com/uditaditya-tech/frikkinwave-frontend). See [docs/STATUS.md](docs/STATUS.md).

## Run it
You need Docker, [uv](https://docs.astral.sh/uv/) and Make.

```bash
make up          # start the infrastructure and the finished services
make test-stack  # check that they work
make load        # measure Profile with k6
make demo        # fill it with made-up people, bands and concerts
make down        # stop them, keeping the data
```

`make help` lists the other commands.

### Real Google sign-in (optional)
Everything else works without it.
1. In the Google Cloud console, create an OAuth client of type "Web application".
2. Add the redirect address `http://localhost:18000/v1/auth/google/callback`.
3. Put its ID and secret in `.env`, as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. Git ignores this file.
4. There is no website yet, so send the browser to the API afterwards: `WEB_URL=http://localhost:18000 make up`
5. Open `http://localhost:18000/v1/auth/google/start?return_to=/v1/me`

### Uploads (optional)
Files live in [Cloudflare R2](https://developers.cloudflare.com/r2/). Without it, only uploads are off.
1. Create four buckets: `frikkinwave-dev-private`, `frikkinwave-dev-public`, `frikkinwave-test-private` and `frikkinwave-test-public`.
2. Give both public ones an `r2.dev` address.
3. Add rules that delete after one day: `uploads/` in `dev-private`, and everything in both test buckets.
4. Let `http://localhost:3000` send `PUT` with `Content-Type` to both private ones (CORS).
5. Create two keys with "Object Read & Write": one for the `dev` buckets, one for the `test` buckets.
6. Fill in the `R2_` lines in `.env`. The endpoint is `https://<account ID>.r2.cloudflarestorage.com`. GitHub needs `R2_ENDPOINT` and the `R2_TEST_` values as secrets, never the `dev` key.

Images are not really checked until `.env` has `CONTENT_CHECK=google` and a `GOOGLE_VISION_KEY`. Until then a stand-in allows all of them. To get the key, switch on the Cloud Vision API in a Google Cloud project with billing, and create an API key limited to that API. The first 1,000 images a month are free. Go back to `CONTENT_CHECK=stand-in` before a load test that uploads.

### Search and news with a real model (optional)
Without keys, a pretended model answers. It is free and understands nothing, so search works by words only, and `make news` publishes made-up articles.
1. Create an OpenAI project of its own, turn auto top-up off, and put its key into `.env` as `OPENAI_API_KEY`. Add `MODELS=openai`. This costs money: at most `MODEL_DOLLARS_A_DAY` (0.25) a day.
2. Create a key at [NewsData.io](https://newsdata.io) (free) and put it into `.env` as `NEWSDATA_API_KEY`. Add `NEWS_FROM=newsdata`.
3. A new model needs a new index. `search_service/__main__.py` describes the steps.

### Moderating (optional)
Only the user IDs in `MODERATOR_USER_IDS` in `.env` can decide about reports. To add yourself, sign in, open `http://localhost:18000/v1/me`, and put your `id` behind the one that is there, after a comma. Then run `make up`.

## Find your way around

| Folder | Contents |
| --- | --- |
| [docs/PLAN.md](docs/PLAN.md) | What is being built, and in what order |
| [docs/decisions/](docs/decisions/) | Why each major choice was made |
| [docs/MEASUREMENTS.md](docs/MEASUREMENTS.md) | What it can handle so far |
| [contracts/](contracts/) | APIs, events, tables and the search index |
| [libs/service/](libs/service/) | Technical code every service uses |
| [services/](services/) | One folder per service |
| [tools/local/envoy/](tools/local/envoy/) | The one address for all APIs, `http://localhost:18000` |
| [tools/demo/](tools/demo/) | What `make demo` tells |
| [tools/load/](tools/load/) | Load tests |
| [tests/service/](tests/service/) | Tests of that code during crashes and outages |
| [tests/contracts/](tests/contracts/) | Tests of those contracts on real databases, including races |
| [compose.yaml](compose.yaml) | Everything `make up` starts |
| [deploy/](deploy/) | The same for Kubernetes (decisions 0037 and 0039) |
| [infra/](infra/) | Google Cloud, as code |
| [tests/cluster/](tests/cluster/) | Tests of `deploy/` in a throwaway cluster |
