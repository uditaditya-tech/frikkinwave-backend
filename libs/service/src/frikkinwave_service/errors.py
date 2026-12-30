"""Tells "the system is down, wait" apart from "this work is bad"."""

import psycopg


class Unavailable(Exception):
    """Something this work needs did not answer. Trying later can succeed."""


def is_outage(error: BaseException) -> bool:
    """Would the same work succeed once the system has recovered?"""
    if isinstance(error, psycopg.errors.QueryCanceled):
        return False  # one slow query, which would be slow again
    return isinstance(
        error,
        # A lost connection, a full pool, a deadlock, or a database that has just
        # become read-only because another one took over.
        Unavailable | psycopg.OperationalError | psycopg.errors.ReadOnlySqlTransaction,
    )
