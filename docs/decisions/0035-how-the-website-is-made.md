# 0035. How the website is made

Date: 2026-12-31. Status: accepted. Udit chose each part.

**Look:** a gig poster. Paper colours, hard edges and heavy type, but heavy type only for names and titles. Long lists, chat and settings stay calm. Colours and fonts are kept in one place.

**Packages next to Next.js:**

| Package | Job |
| --- | --- |
| TypeScript | Finds mistakes before the site runs |
| openapi-typescript | Builds types from `contracts/openapi` |
| TanStack Query | Loads, keeps and refreshes data |
| Tailwind | Styles |
| Playwright | Tests whole journeys in a real browser |
| Biome | Code style and common mistakes |

No kit of ready-made buttons and forms, because it would work against the look. No library for state, because nearly all of it comes from the API.

**Demo content:** `make demo`, in this repository, fills a local system with the 36 made-up profiles of `tools/quality/searches.yaml`, and with posts, concerts, auditions, follows and comments. Pictures are drawn by code, so they show no real person and nobody else owns them. It goes through the public APIs, so it also proves that they work together. Running it twice adds nothing twice. Udit decided on 2027-01-01 that the live site shows them too: `make demo WHERE=production`. Their profiles say that they are made up. The accounts are made by a command inside Auth, so nothing new can be reached from the internet.

**When the API is off,** which is most of the time, the website says so instead of showing errors, and looks again by itself.
