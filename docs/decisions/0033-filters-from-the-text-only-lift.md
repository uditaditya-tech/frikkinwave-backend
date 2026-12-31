# 0033. Filters found in a text only lift

Date: 2026-12-31. Status: accepted. Changes decisions 0013 and 0031.

```text
"brass band for a wedding" --> model --> band, trumpet, trombone
   before: only bands that play the trumpet --> nothing, because bands list no instruments
   now:    everything, and what fits comes first
```

**Decision:** a kind, an instrument or a genre that the model finds in a text moves results up. It hides nothing. A place in the text is still required, and so is every filter that somebody sets.

**Why:** the model guesses too narrowly, and profiles are incomplete. With the strict filters 82% of the good results were among the first 10, now it is 97%. Three of 50 searches found nothing, now none.

**How:** Qdrant is asked by words and by meaning, as before. If the text names something, it is asked both ways again, only among what fits. All lists count the same, so what fits is in more of them and rises.

**Why not just lift what was found:** among a million things, the ones that fit may not be in the best 100 at all.

**Why words count as much as meaning:** counting them a quarter was slightly better on the 50 searches (98%). But then something found only by its words ranks behind a hundred loose matches by meaning, and nobody sees it. A new profile is found only by its words until its meaning follows.

**Costs:** up to four questions to Qdrant for each search instead of two, sent together. One `search-api` still answers about 150 searches a second. And a list no longer ends where the exact matches end.
