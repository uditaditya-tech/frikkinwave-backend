# 0031. Search in practice

Date: 2026-12-30. Status: accepted. Adds to decision 0013.

```text
event --> words are searchable at once --> its meaning follows, many texts together
```

**Two steps, so that a slow model delays nothing.** While the model is down, new things are found by their words. The text itself decides whether it is sent again: a new picture or a rebuild costs nothing. Several pods mark what they take, so no text is paid for twice.

**An old copy never replaces a newer one.** Each thing has a version, and Qdrant itself compares it while writing. Posts have no version, so there the time counts, and a copy from a rebuild counts as 5 seconds older than it is. What was deleted leaves a mark for 14 days, longer than Kafka keeps any event, so that a late copy does not bring it back.

**Hiding is undone easily.** A hidden profile and everything by it stay in the index, marked. That fits decision 0024. Besides, each page of results asks Profile who is hidden or blocked. So a mark that comes late shows nobody.

**If Profile is down, search answers 503.** It could otherwise show somebody who blocked the reader.

**Filters:** those set in the browser are strict. Of those found in the text, only the place is. The others lift what fits (decision 0033). Posts, concerts, auditions and jams have no instruments and genres, so they count as fitting. The model names a city in several spellings, such as Tokyo and 東京.

**Japanese** has no spaces between words. Qdrant's own splitting guesses the language and got single words such as 東京 wrong, because Chinese writes them the same way. So we split: every two neighbouring characters count as a word.

**Something is always the nearest.** Below a minimum similarity, a match by meaning does not count. The value depends on the model and is measured with `make quality-search`.

**Memory:** exact vectors are on disk. A copy at a quarter of the size stays in memory, about 1 GB for a million things.

**Limits:** 30 searches a minute per person, further pages included. Paging ends after the best 100. Their order is kept for 10 minutes. If Redis loses it, it is worked out again, and a result can then appear twice.

**Costs:** each page of results makes two calls to Profile. Results are not cached between people, because each sees something else.
