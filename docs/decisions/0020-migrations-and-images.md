# 0020. Migrations in plain SQL, and one image recipe

Date: 2026-12-30. Status: accepted.

**Migrations:** Alembic decides which changes a database still needs. The changes are plain SQL files. A service's table design becomes its first migration, so there is only one copy of it. A migration that has been merged is never edited.

- Migrations run before the new version starts, as a command in the service's own image.
- They connect straight to Postgres. Their lock belongs to a session, which PgBouncer would hand to somebody else.
- Two pods may start together: the second waits, then finds nothing to do.
- A change gives up after waiting 5 seconds for a busy table. Otherwise every later query would queue behind it.

**Images:** one Dockerfile builds every Python service. The program runs as a user without rights, on a read-only disk, without an installer. A pull request builds and scans only the images its files affect.

**Costs:** Alembic brings SQLAlchemy with it. Services never use it. A change to `libs/` rebuilds every image.

**Rejected:** a migration tool of our own (ordering and history are easy to get wrong), and Alembic's generated migrations (they need database models, which we do not have).
