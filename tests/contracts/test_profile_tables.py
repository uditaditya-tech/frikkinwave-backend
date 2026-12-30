import uuid
from functools import partial
from uuid import UUID

import psycopg
import pytest

from tests.contracts.conftest import Conn, Database

PROFILE = """INSERT INTO profiles (id, type, handle, owner_user_id, display_name, city, country)
             VALUES (%s, %s, %s, %s, 'Name', 'Noida', 'IN')"""
MEMBER = "INSERT INTO band_members (id, band_id, musician_id, is_admin) VALUES (%s, %s, %s, %s)"
REQUEST = """INSERT INTO membership_requests (id, band_id, musician_id, kind, created_by)
             VALUES (%s, %s, %s, %s, gen_random_uuid())"""
LOCK_BAND = "SELECT 1 FROM bands WHERE profile_id = %s FOR UPDATE"


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "profile.sql")


def musician(db: Database) -> UUID:
    new = uuid.uuid4()
    db.run(PROFILE, new, "musician", f"m{new.hex[:20]}", uuid.uuid4())
    db.run("INSERT INTO musicians (profile_id) VALUES (%s)", new)
    return new


def band(db: Database) -> UUID:
    new = uuid.uuid4()
    db.run(PROFILE, new, "band", f"b{new.hex[:20]}", None)
    db.run("INSERT INTO bands (profile_id) VALUES (%s)", new)
    return new


def test_profile_rules(db: Database) -> None:
    owner = db.value("SELECT owner_user_id FROM profiles WHERE id = %s", musician(db))
    db.rejects("one_musician_per_user", PROFILE, uuid.uuid4(), "musician", "second", owner)
    db.rejects("only_bands_have_no_owner", PROFILE, uuid.uuid4(), "band", "owned", owner)
    db.rejects("only_bands_have_no_owner", PROFILE, uuid.uuid4(), "venue", "ownerless", None)
    db.rejects("handle", PROFILE, uuid.uuid4(), "venue", "Not Allowed", owner)
    db.rejects(
        "foreign key",
        "INSERT INTO venues (profile_id, address, lat, lng) VALUES (%s, 'x', 1, 1)",
        band(db),
    )


def test_membership_rules(db: Database) -> None:
    group, player = band(db), musician(db)
    db.run(MEMBER, uuid.uuid4(), group, player, True)
    db.rejects("one_active_membership", MEMBER, uuid.uuid4(), group, player, False)
    db.rejects(
        "past_members_are_not_admins",
        "UPDATE band_members SET left_at = clock_timestamp() WHERE band_id = %s",
        group,
    )


def test_request_rules(db: Database) -> None:
    group, player = band(db), musician(db)
    db.run(REQUEST, uuid.uuid4(), group, player, "invite")
    db.rejects("one_pending_request", REQUEST, uuid.uuid4(), group, player, "join_request")
    db.rejects("only_past_members_have_dates", REQUEST, uuid.uuid4(), group, player, "past_member")
    db.rejects(
        "answered_requests_say_who_and_when",
        "UPDATE membership_requests SET status = 'accepted' WHERE band_id = %s",
        group,
    )
    db.run("UPDATE membership_requests SET status = 'expired' WHERE band_id = %s", group)
    db.run(REQUEST, uuid.uuid4(), group, player, "join_request")


def test_two_admins_leaving_at_once_keep_one_admin(db: Database) -> None:
    def leave(conn: Conn, group: UUID, player: UUID) -> None:
        conn.execute(LOCK_BAND, (group,))
        conn.execute(
            """UPDATE band_members SET left_at = clock_timestamp(), is_admin = false
               WHERE band_id = %s AND musician_id = %s AND left_at IS NULL""",
            (group, player),
        )
        conn.execute(
            """UPDATE band_members SET is_admin = true
               WHERE id = (SELECT id FROM band_members WHERE band_id = %(b)s AND left_at IS NULL
                           ORDER BY joined_at, id LIMIT 1)
                 AND NOT EXISTS (SELECT 1 FROM band_members
                                 WHERE band_id = %(b)s AND left_at IS NULL AND is_admin)""",
            {"b": group},
        )

    for _ in range(30):
        group, first, second, third = band(db), musician(db), musician(db), musician(db)
        for player, is_admin in ((first, True), (second, True), (third, False)):
            db.run(MEMBER, uuid.uuid4(), group, player, is_admin)
        db.race(
            partial(leave, group=group, player=first), partial(leave, group=group, player=second)
        )
        left = db.rows(
            "SELECT musician_id, is_admin FROM band_members WHERE band_id = %s AND left_at IS NULL",
            group,
        )
        assert left == [(third, True)]


def test_removal_that_waited_for_a_join_is_dated_after_it(db: Database) -> None:
    """now() is when a transaction began, so it would date the removal too early."""
    group, player = band(db), musician(db)
    with psycopg.connect(db.dsn) as joining, psycopg.connect(db.dsn) as removing:
        removing.execute("SELECT 1")  # its transaction starts first
        joining.execute(LOCK_BAND, (group,))
        joining.execute(MEMBER, (uuid.uuid4(), group, player, False))
        joining.commit()
        removing.execute(LOCK_BAND, (group,))
        with pytest.raises(psycopg.errors.CheckViolation), removing.transaction():
            removing.execute("UPDATE band_members SET left_at = now() WHERE band_id = %s", (group,))
        removing.execute(
            "UPDATE band_members SET left_at = clock_timestamp() WHERE band_id = %s", (group,)
        )


def test_profile_stays_hidden_until_no_reason_is_left(db: Database) -> None:
    venue = uuid.uuid4()
    db.run(PROFILE, venue, "venue", "hidden_venue", uuid.uuid4())
    hide = "UPDATE profiles SET status = 'hidden', hidden_reasons = %s WHERE id = %s"
    db.rejects("hidden_has_a_reason", hide, [], venue)
    db.rejects("hidden_reasons", hide, ["bored"], venue)
    db.run(hide, ["owner_banned", "moderator"], venue)
    statuses = [
        db.value(
            """UPDATE profiles SET hidden_reasons = array_remove(hidden_reasons, %(r)s),
                   status = CASE WHEN cardinality(array_remove(hidden_reasons, %(r)s)) = 0
                                 THEN 'active' ELSE status END
               WHERE id = %(id)s RETURNING status""".replace("%(r)s", "%s").replace("%(id)s", "%s"),
            reason,
            reason,
            venue,
        )
        for reason in ("owner_banned", "moderator")
    ]
    assert statuses == ["hidden", "active"]
