"""Finds and ranks (decisions 0013 and 0033).

    by words    --\\
                   >-- merged by position --> nearer and more active ones rise --> best 100
    by meaning  --/

The scores of the two cannot be compared, their positions can. If the text names a kind, an
instrument or a genre, both also look only among what fits. That is in more lists, so it
rises, and nothing else disappears.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from qdrant_client import models

from search_service.documents import Place, city_key
from search_service.index import MEANING, WORDS, Index, any_of, match, words
from search_service.understanding import Understood, names_in
from search_service.words import split

EACH = 100
BEST = 100
# The usual value. A higher one makes the first positions count less.
RANK = 60
# Some text is always the nearest, however little it has to do with the search. Below
# this it does not count. Depends on the model: measured with scripts/search_quality.py.
LEAST_ALIKE = 0.25
SAME_CITY, SAME_COUNTRY, RECENT = 1.15, 1.05, 1.05
RECENTLY = timedelta(days=30)
# These have no instruments or genres of their own. There, the words decide.
WITHOUT_INSTRUMENTS = ["post", "concert", "audition", "jam"]
WITHOUT_GENRES = WITHOUT_INSTRUMENTS


@dataclass(frozen=True, slots=True)
class Asked:
    """Filters set in the browser. They win over what the text seems to say."""

    kinds: list[str] = field(default_factory=list)
    instruments: list[UUID] = field(default_factory=list)
    genres: list[UUID] = field(default_factory=list)
    city: str | None = None
    country: str | None = None


def filters(asked: Asked, understood: Understood, now: datetime) -> list[models.Filter]:
    """The first is for everything that is shown. The second, if there is one, is also for
    what the text seems to ask for. A model can get that wrong, or a profile can lack it.
    """
    must: list[models.Condition] = [
        match("hidden", False),
        models.Filter(
            should=[
                models.IsEmptyCondition(is_empty=models.PayloadField(key="expires_at")),
                models.FieldCondition(key="expires_at", range=models.DatetimeRange(gt=now)),
            ]
        ),
    ]
    better: list[models.Condition] = []
    if asked.kinds:
        must.append(any_of("kind", asked.kinds))
    elif understood.kinds:
        better.append(any_of("kind", understood.kinds))
    if asked.instruments:
        must.append(any_of("instrument_ids", asked.instruments))
    elif understood.instruments:
        fitting = any_of("instrument_ids", [one.id for one in understood.instruments])
        better.append(models.Filter(should=[fitting, any_of("kind", WITHOUT_INSTRUMENTS)]))
    if asked.genres:
        must.append(any_of("genre_ids", asked.genres))
    elif understood.genres:
        fitting = any_of("genre_ids", [one.id for one in understood.genres])
        better.append(models.Filter(should=[fitting, any_of("kind", WITHOUT_GENRES)]))
    if cities := [asked.city] if asked.city else understood.cities:
        must.append(any_of("city_key", [city_key(city) for city in cities]))
    if country := asked.country or (None if asked.city else understood.country):
        must.append(match("country", country))
    wanted = [models.Filter(must=must)]
    if better:
        wanted.append(models.Filter(must=[*must, *better]))
    return wanted


async def find(
    index: Index,
    query: str,
    wanted: Sequence[models.Filter],
    vector: list[float] | None,
    reader: Place,
    now: datetime,
    least: float = LEAST_ALIKE,
) -> list[UUID]:
    # "drummer" also looks for "Drums", as it is called on a profile.
    named = [one.name for items in names_in(query) for one in items]
    text = words(split(" ".join([query, *named]), searching=True))
    questions = [question(text, WORDS, one) for one in wanted]
    if vector:
        questions += [question(vector, MEANING, one, least) for one in wanted]
    return rank(await index.query(*questions), reader, now)


async def similar(
    index: Index, post: UUID, now: datetime, limit: int, least: float = LEAST_ALIKE
) -> list[UUID]:
    (wanted,) = filters(Asked(kinds=["post"]), Understood(), now)
    (found,) = await index.query(
        models.QueryRequest(
            query=str(post), using=MEANING, filter=wanted, limit=limit, score_threshold=least
        )
    )
    return [UUID(str(one.id)) for one in found]


def question(
    query: models.Document | list[float],
    using: str,
    wanted: models.Filter,
    least: float | None = None,
) -> models.QueryRequest:
    return models.QueryRequest(
        query=models.NearestQuery(nearest=query),
        using=using,
        filter=wanted,
        limit=EACH,
        score_threshold=least,
        with_payload=models.PayloadSelectorInclude(include=["city_key", "country", "active_at"]),
    )


def rank(lists: Iterable[Sequence[models.ScoredPoint]], reader: Place, now: datetime) -> list[UUID]:
    scores: dict[str, float] = {}
    payloads: dict[str, dict[str, Any]] = {}
    for found in lists:
        for position, point in enumerate(found, start=1):
            one = str(point.id)
            scores[one] = scores.get(one, 0) + 1 / (RANK + position)
            payloads[one] = point.payload or {}

    def score(one: str) -> float:
        payload, boost = payloads[one], 1.0
        if reader.key and payload.get("city_key") == reader.key:
            boost = SAME_CITY
        elif reader.country and payload.get("country") == reader.country:
            boost = SAME_COUNTRY
        active_at = payload.get("active_at")
        if active_at and now - datetime.fromisoformat(active_at) < RECENTLY:
            boost *= RECENT
        return scores[one] * boost

    # The ID last, so that equal ones do not change places between two pages.
    best = sorted(scores, key=lambda one: (-score(one), one))
    return [UUID(one) for one in best[:BEST]]
