# 0014. Qdrant is the vector database

Date: 2026-12-30. Status: accepted.

**Decision:** Qdrant runs in the US cluster, with 3 pods and 2 copies of each shard.

**Why:** it filters, searches by meaning and by keyword, and merges both in one query. It runs in our cluster, has no usage fee, and running it is a skill this project wants to show.

**Cost:** we back it up, upgrade it and rebuild it ourselves. Searches from Asia cross to the US.

**Safety net:** it is never the only copy of anything. Losing it means slow or missing search until it is rebuilt, not lost data.

**Rejected:** pgvector (search load would compete with the main database), and Pinecone (a usage fee, and nothing learned about running one).
