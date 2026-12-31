# 0034. The frontend has its own repository, on Vercel

Date: 2026-12-31. Status: accepted. Changes decision 0001 and the plan, which had it here and on Cloudflare. Udit decided this.

```text
Browser --- pages -------> the site's domain       (Vercel, frikkinwave-frontend)
   |
   +------- data, chat --> api. on that domain     (Google Cloud, this repository)
```

**Decision:** the Next.js app lives in `frikkinwave-frontend`, and Vercel hosts it. All services stay together here.

**Data never passes through Vercel.** The browser calls the API directly, so load tests and the second region measure our own system. The sign-in cookies go only to the API, so Vercel never sees who is signed in. Pages load their data in the browser.

**What the two repositories agree on:**
- The API is described here, in `contracts/openapi`. The frontend names the exact commit it uses and builds its types from it. A mismatch fails its checks.
- The backend goes live first, then the frontend. Fields are only added, so an older site keeps working.
- Tests of whole journeys live in the frontend. They start this backend at the same commit.

**Costs:**
- One pull request can no longer change the API and the site together.
- Sign-in needs our own domain, because the site and the API must share one (decision 0006). On a `vercel.app` address, nobody can sign in. Development on one machine is not affected.
- Vercel's [free plan](https://vercel.com/docs/plans/hobby) is for [personal or non-commercial use](https://vercel.com/legal/terms). It includes 100 GB of traffic and 5,000 resized images a month, and can be paused above that. So images come directly from R2, and load tests only hit the API.
