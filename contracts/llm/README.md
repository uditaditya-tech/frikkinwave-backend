# Model output schemas

What a model may answer. The service checks every answer against the schema and throws away anything else. Input text is untrusted, so models here get no tools, and their answers are only ever data.

| File | Used by | If the answer is missing or invalid |
| --- | --- | --- |
| `query_understanding.schema.json` | `search-api` | Search the whole query by keyword |
| `news_extraction.schema.json` | `news-job` | Try the article again next run, then skip it after 3 tries |

Instrument and genre names are matched to `contracts/catalog/`. Unknown names are dropped.
