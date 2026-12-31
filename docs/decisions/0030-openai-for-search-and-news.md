# 0030. OpenAI reads searches and news

Date: 2026-12-30. Status: accepted.

**Decision:** `gpt-6-luna` turns searches into filters and labels news. `text-embedding-3-large`, shortened to 1,024 numbers, holds the meaning of a text. Both through one small client in `libs/service` (`models.py`), without the company's package.

**Why:** both are cheap ($0.10 and $0.13 for a million tokens), handle Japanese and Hindi, and Udit already has credit there. The client is behind an interface with two methods, `embed` and `answer`, so another company means one new class.

**A new embedding model means a new index.** The numbers of two models cannot be compared. `search_service/__main__.py` describes the four steps, during which people keep searching the old one.

**Spending is limited four times:**
- `MODELS=pretend` is the default everywhere. It is free, always answers the same, and understands nothing. Tests, GitHub and load runs only ever use it.
- Every call is paid for from a daily budget in Redis before it is made. If Redis is down, nobody can count, so nothing is asked.
- At most 500 new searches a day are read by a model. The rest use words.
- Quality runs from this Mac show their price first, keep every answer, and stop at $0.55 for all runs ever.

**Privacy:** searches and public texts go to OpenAI. By default it does not train on them and keeps them for up to 30 days. DMs, comments, applications and files are never sent. Search text is never logged by us.

**In the cloud, no stored key.** OpenAI accepts short-lived proof from our cluster instead (Workload Identity Federation). The settings and a change in `models.py` come in step 12, the setup at OpenAI in step 13. First check that a cluster that was destroyed and created again is still recognised. If that is impractical, the key goes into Secret Manager.

**Text is data.** What people write goes into the user message only. The model has no tools, and every answer is checked against its schema.
