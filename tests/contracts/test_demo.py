"""The demo's story fits its cast, so that a typing mistake is found without starting anything."""

import io
from typing import Any

import yaml
from PIL import Image
from search_service.understanding import GENRES, INSTRUMENTS

from scripts.demo import API, LABEL, Demo, handle
from scripts.demo_pictures import draw
from tests.conftest import CONTRACTS

ROOT = CONTRACTS.parent
CAST = yaml.safe_load((ROOT / "tools/quality/searches.yaml").read_text())
STORY: dict[str, Any] = yaml.safe_load((ROOT / "tools/demo/story.yaml").read_text())
KIND = {one["id"]: one["kind"] for one in CAST["people"] + CAST["things"]}


def kinds(names: Any) -> set[str]:
    return {KIND[name] for name in names}


def test_everybody_in_the_story_exists_and_can_do_their_part() -> None:
    bands, places = STORY["bands"], STORY["places"]
    assert bands.keys() == {name for name, kind in KIND.items() if kind == "band"}
    assert places.keys() == {name for name, kind in KIND.items() if kind in {"jampad", "venue"}}
    assert kinds(name for members in bands.values() for name in members) == {"musician"}
    assert kinds(place["by"] for place in places.values()) == {"musician"}
    assert kinds(STORY["concerts"]) == {"concert"}
    assert kinds(band for one in STORY["concerts"].values() for band in one["bands"]) == {"band"}
    assert kinds(STORY["opportunities"]) == {"audition", "jam"}
    assert kinds(STORY["posts"]) == {"post"}
    assert kinds(STORY["follows"]) == {"musician"}
    followed = {name for names in STORY["follows"].values() for name in names}
    assert kinds(followed) <= {"musician", "band", "jampad", "venue", "concert"}

    shown = {*STORY["posts"], *STORY["concerts"]}
    assert STORY["likes"].keys() | {one["about"] for one in STORY["comments"]} <= shown
    fans = {name for names in STORY["likes"].values() for name in names}
    people = {one["id"] for one in CAST["people"]}
    assert fans | {one["by"] for one in STORY["comments"]} <= people
    assert {STORY["welcome"]["band"], *STORY["welcome"]["followers"]} <= people


def test_nobody_follows_themselves() -> None:
    for name, followed in STORY["follows"].items():
        assert name not in followed
        assert len(set(followed)) == len(followed)


def test_names_become_handles_that_profile_accepts() -> None:
    handles = [handle(one) for one in CAST["people"]]
    assert len(set(handles)) == len(handles)
    assert all(3 <= len(one) <= 30 and one.isascii() for one in handles)
    assert {"asha_verma", "kenji_music"} <= set(handles)


def test_every_instrument_and_genre_is_in_the_fixed_lists() -> None:
    for one in CAST["people"]:
        assert {name.casefold() for name in one.get("plays", [])} <= INSTRUMENTS.keys()
        assert {name.casefold() for name in one.get("genres", [])} <= GENRES.keys()


def test_a_picture_is_always_the_same_and_small_enough_to_upload() -> None:
    picture = draw("asha")
    assert picture == draw("asha") != draw("ravi")
    assert Image.open(io.BytesIO(picture)).size == (1000, 1000)
    assert len(picture) < 10_485_760


def test_every_profile_says_that_it_is_made_up() -> None:
    demo = Demo.__new__(Demo)  # without accounts, so without a running system
    demo.story = STORY
    lists = {"instruments": dict.fromkeys(INSTRUMENTS, "1"), "genres": dict.fromkeys(GENRES, "1")}
    for one in CAST["people"]:
        bio = demo._profile(one["id"], one, lists)["bio"]
        assert bio.startswith(one["bio"])
        assert bio.endswith(LABEL)
        assert len(bio) <= 2000


def test_the_live_address_is_the_one_the_website_asks() -> None:
    for where in ("staging", "production"):
        settings: dict[str, Any] = {}
        for name in ("small", *(["staging"] if where == "staging" else [])):
            file = ROOT / f"deploy/environments/{name}.yaml"
            settings |= yaml.safe_load(file.read_text())["service"]["settings"]
        assert API[where] == f"{settings['publicUrl']}/v1"
