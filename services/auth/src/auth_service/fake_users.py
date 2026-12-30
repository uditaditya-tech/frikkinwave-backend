"""Accounts and tokens for load tests.

A command, never an endpoint, so it cannot be reached from the internet. It only
touches accounts it made itself, and writes to a file because output becomes logs.
"""

import json
import os
import uuid
from datetime import timedelta
from pathlib import Path

from frikkinwave.events.v1.auth_pb2 import AuthEvent, UserRegistered
from frikkinwave_service.database import Database

from auth_service import sessions
from auth_service.accounts import TOPIC, announce
from auth_service.keys import SigningKeys

NAMESPACE = uuid.UUID("5a1b7f0e-3c56-4d0f-9a55-0d6a3f0c7a11")


def fake_user_id(number: int) -> uuid.UUID:
    """The same number is always the same user, so running it again adds nobody."""
    return uuid.uuid5(NAMESPACE, str(number))


async def write_tokens(
    database: Database,
    keys: SigningKeys,
    *,
    first: int,
    count: int,
    life: timedelta,
    output: Path,
) -> None:
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        for number in range(first, first + count):
            user_id = fake_user_id(number)
            async with database.transaction() as conn:
                email = f"fake-{number}@example.invalid"  # can never receive mail
                made = await conn.execute(
                    """INSERT INTO users (id, email, is_synthetic) VALUES (%s, %s, true)
                       ON CONFLICT DO NOTHING""",
                    (user_id, email),
                )
                if made.rowcount:
                    event = AuthEvent(
                        user_registered=UserRegistered(
                            user_id=str(user_id), email=email, is_synthetic=True
                        )
                    )
                    await announce(
                        conn, TOPIC, event, aggregate_id=str(user_id), aggregate_version=1
                    )
                found = await conn.execute(
                    """SELECT 1 FROM users WHERE id = %s AND is_synthetic AND status = 'active'
                       FOR UPDATE""",
                    (user_id,),
                )
                if await found.fetchone() is None:
                    continue  # banned or deleted in an experiment
                new = await sessions.start(conn, user_id)
            line = {
                "user_id": str(user_id),
                "access_token": keys.access_token(new.session, life),
                "csrf_token": new.csrf_token,
            }
            file.write(json.dumps(line) + "\n")
