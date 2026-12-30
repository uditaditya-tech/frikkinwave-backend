# 0015. News is grouped and classified automatically, from approved sources

Date: 2026-12-30. Status: accepted.

**Decision:** every 30 minutes one job reads approved feeds, groups articles about the same story by embedding, extracts facts with a model, and publishes one story with links to its sources.

**What we show:** the first source's headline and links. We store no article text and no photos.

**Untrusted text:** an article could contain instructions aimed at the model. The model has no tools, and its answer must fit a fixed schema, so the worst result is a wrong label. News never creates a concert and never sends an alert.

**Grouping** compares each article with the last 3 days in memory. That is a few hundred items, so it needs no vector database.

**Costs:** a wrong grouping can join two stories or split one. The similarity threshold is a setting, tuned on the labelled articles.

**Measured by:** about 200 hand-labelled articles, with precision and recall.
