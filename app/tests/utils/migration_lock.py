"""Cross-process serialisation for tests that run fresh Alembic upgrades.

Fresh-database migration tests create throwaway databases in the same PostgreSQL cluster and run
``alembic upgrade head``. Some early migrations execute role/privilege DDL (``ALTER ROLE`` / broad
``GRANT`` statements) against shared catalogs; running many fresh upgrades concurrently under
``pytest-xdist`` can therefore fail with PostgreSQL's ``tuple concurrently updated`` (observed as a
pre-existing race in migration 0030's ``ALTER ROLE platform_auth BYPASSRLS``).

The lock below serialises only the ``alembic`` subprocess invocations made by test helpers, so
migration tests remain deterministic under parallel workers without changing production migration
semantics or test coverage.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_PATH = Path(
    os.environ.get("SCM_MIGRATION_TEST_LOCK", "")
    or (Path(tempfile.gettempdir()) / "scm_suite_migrations_tests.lock")
)


@contextmanager
def serialized_migrations() -> Iterator[None]:
    """Hold an exclusive cross-process lock for the duration of a fresh-migration invocation."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
