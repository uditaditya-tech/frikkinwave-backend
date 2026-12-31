# 0032. News comes from NewsData.io

Date: 2026-12-31. Status: accepted. Changes decision 0015: one company instead of a list of approved feeds.

```text
every 30 minutes: fetch --> save new articles --> same story as another? --> yes: add a link
                                                                        '--> no: label it, publish
```

**Why not RSS:** we would have to find, check and watch every feed ourselves. NewsData.io covers India, Japan and the rest with one key.

**The free plan is enough for now:** 200 requests a day with 10 articles each. Four searches every 30 minutes use 192. It is 12 hours late, and forbids nothing we need. Its next plan costs about 17,000 rupees a month, so before paying we would go back to RSS.

**Only better known publishers** (its best 30%). One can be switched off in `news_sources`.

**What we show stays the same:** headlines and links. Its terms leave the copyright question to us. The summary is read by the model and dropped.

**Taking a story down:** `python -m news_service remove <story>`. Later articles about it do not bring it back.

**Grouping comes before labelling,** so the second article of a story costs almost nothing. Each article joins the story of the most similar one of the last 3 days, if it is similar enough. A story is shown for 7 days, and one that is over is not joined any more.

**One run at a time,** through a lock in Postgres. The job works on the connection that holds the lock: if it breaks, so does the job, and no other run can overlap. Each article is finished in one transaction with its event.

**If the model is down or its budget used up,** the job stops, and the next one continues. After 3 days an article is no news any more and is skipped. If the model cannot read an article three times, it is skipped too.

**Costs:** a second attempt sees only the title, unless the article is delivered again, because we do not store the summary.
