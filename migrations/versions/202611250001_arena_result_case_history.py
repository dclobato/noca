#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena per-case results keep their history across test-case edits (#14).

1. ``arena_submission_test_results`` gains ``test_case_ordinal``, the case's
   ordinal in the snapshot the judgment ran. ``test_case_id`` becomes nullable and
   its foreign key ``ON DELETE SET NULL``, so deleting or bulk-replacing a case no
   longer cascades away the results of completed judgments, and a reorder no longer
   re-labels them (readers stop joining the current case for the ordinal). The
   unique key moves from ``(judgment_id, test_case_id)`` to
   ``(judgment_id, test_case_ordinal)``: a judgment runs one snapshot, so its
   ordinals are unique, while a nulled case id would defeat the old key. This is the
   shape ``solution_test_case_results`` already has.
2. ``arena_submission_judgments`` gains ``test_data_generation``, the problem's
   ``artifact_generation`` in that snapshot, stamped by the worker at dispatch. The
   expected-output diff is shown only while it still equals the problem's current
   generation, so a diff never compares against data the judgment did not see.

Rows that predate this revision (maintainer decision, issue #14 scope change 4):
what test data they ran cannot be proven, so both new values are backfilled from
the data current at the upgrade -- the case's current ordinal and the problem's
current generation. That is exactly what readers assumed before, so the upgrade
changes no label, feedback or diff already shown; only edits after it are tracked.
Cases moved, replaced or deleted before the upgrade stay as they were.

Rollout: an older worker writes results with ``ON CONFLICT (judgment_id,
test_case_id)`` and no ordinal, which this schema rejects. Deploy with the
autojudge stopped, not merely paused (``docs/ARCHITECTURE.md``, the migration
guard section): pause the queue consumers, verify that every old worker process
has exited -- a paused worker still finishes the job it already dequeued -- then
stop the old ``web`` and ``arena`` containers, migrate through the new ones, start
the new worker images and resume. The revision locks ``arena_test_cases``, the
judgments and the results exclusively until it commits. It takes those locks
first and waits at most 500 ms for each of them, so -- with PostgreSQL's default
1 s ``deadlock_timeout`` -- a request still in flight is never the one PostgreSQL
aborts: the revision fails instead, with nothing changed, and is rerun once
traffic has stopped (a container restart reruns it).

Autovacuum: the result table is already tuned (``202607180003_tune_autovacuum``)
and its write pattern is unchanged; the judgment table gains one column.

Downgrade deletes the result rows whose case is gone (the old schema would have
cascaded them away), then restores the old key, cascade and column set. The
judgment column is dropped natively on both dialects -- never by recreating
``arena_submission_judgments``, whose children a SQLite table copy with foreign
keys enforced would cascade away.

Revision ID: 202611250001
Revises: 202611210001
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611250001"
down_revision: str | Sequence[str] | None = "202611210001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RESULTS = "arena_submission_test_results"
_JUDGMENTS = "arena_submission_judgments"
_FK_NAME = "arena_submission_test_results_test_case_id_fkey"
_OLD_UNIQUE = "uq_arena_submission_test_results_case"
_NEW_UNIQUE = "uq_arena_submission_test_results_ordinal"
_ORDINAL_CHECK = "ck_arena_submission_test_results_test_case_ordinal"
# SQLite reflects the case foreign key without a name (it was declared inline when
# the table was created); this convention gives it one the batch copy can drop.
_NAMING_CONVENTION = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}

_ORDINAL_COMMENT = "1-based ordinal of the case in the snapshot the judgment ran; immutable."
_CASE_ID_COMMENT = "Nulled when the test case is deleted; the judgment's history survives."
_GENERATION_COMMENT = (
    "arena_problems.artifact_generation of the test-case snapshot this judgment ran, "
    "stamped at dispatch; NULL until then. Judgments older than revision 202611250001 "
    "were backfilled with their problem's generation at the upgrade."
)


#: How long the revision waits for its table locks; below PostgreSQL's default
#: ``deadlock_timeout`` of 1 s (see ``_lock_parent_first``).
_LOCK_WAIT = "500ms"
#: PostgreSQL ``lock_not_available``, raised when ``lock_timeout`` expires.
_LOCK_NOT_AVAILABLE = "55P03"


def _is_sqlite() -> bool:
    """Report whether the revision is running on SQLite (the migration tests)."""
    return op.get_bind().dialect.name == "sqlite"


def _case_fk_name() -> str:
    """Return the name of the result table's foreign key on ``test_case_id``.

    PostgreSQL reports the name it was created with; SQLite reports ``None`` for an
    inline foreign key, which the batch naming convention then names.
    """
    for foreign_key in sa.inspect(op.get_bind()).get_foreign_keys(_RESULTS):
        if foreign_key["constrained_columns"] == ["test_case_id"]:
            if foreign_key.get("name"):
                return str(foreign_key["name"])
            return _NAMING_CONVENTION["fk"] % {
                "table_name": _RESULTS,
                "column_0_name": "test_case_id",
                "referred_table_name": "arena_test_cases",
            }
    raise RuntimeError(f"{_RESULTS} has no foreign key on test_case_id")


def _lock_parent_first() -> None:
    """Take every table lock the revision needs up front, or give up quickly with nothing changed.

    Dropping or adding the case foreign key takes ``ACCESS EXCLUSIVE`` on
    ``arena_test_cases`` as well as on the result table. Acquired lazily, that lock
    would come after the result table's, the reverse of the order an Arena case
    deletion takes them in. Taking all three first, in parent-to-child order, leaves
    no lock upgrade later in the transaction.

    No order is safe against every live reader, though: a request that has read
    the judgments and then reads the cases waits on the revision while the revision
    waits on it. Each lock acquisition is therefore capped (``lock_timeout``
    applies per lock) below PostgreSQL's default ``deadlock_timeout`` of 1 s. While
    the server keeps that default, the revision -- which started waiting first --
    always gives up before deadlock detection could abort the request, and its
    rollback releases the readers queued behind it. The cap also bounds how long a
    slow reader can make every other Arena request queue behind the revision's
    lock requests. SQLite has no table locks.

    Raises:
        RuntimeError: If the locks did not come within the wait; nothing was changed.
    """
    if _is_sqlite():
        return
    bind = op.get_bind()
    previous = bind.exec_driver_sql("SELECT current_setting('lock_timeout')").scalar()
    bind.exec_driver_sql(f"SET LOCAL lock_timeout = '{_LOCK_WAIT}'")
    try:
        bind.exec_driver_sql(f"LOCK TABLE arena_test_cases, {_JUDGMENTS}, {_RESULTS} IN ACCESS EXCLUSIVE MODE")
    except sa.exc.DBAPIError as exc:
        code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if code != _LOCK_NOT_AVAILABLE:
            raise
        raise RuntimeError(
            f"Revision {revision} could not lock the Arena judgment tables within {_LOCK_WAIT}: Arena or Web "
            "is still serving requests. Nothing was changed. Stop those services, then rerun the migration."
        ) from exc
    bind.execute(sa.text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})


def upgrade() -> None:
    """Keep judgment-time ordinals, survive case deletion and record snapshot provenance."""
    _lock_parent_first()
    op.add_column(
        _JUDGMENTS,
        sa.Column(
            "test_data_generation",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            nullable=True,
            comment=_GENERATION_COMMENT,
        ),
    )
    op.execute(
        sa.text(
            "UPDATE arena_submission_judgments SET test_data_generation = ("
            "SELECT p.artifact_generation FROM arena_submissions s "
            "JOIN arena_problems p ON p.id = s.problem_id "
            "WHERE s.id = arena_submission_judgments.submission_id)"
        )
    )

    op.add_column(_RESULTS, sa.Column("test_case_ordinal", sa.Integer(), nullable=True, comment=_ORDINAL_COMMENT))
    op.execute(
        sa.text(
            "UPDATE arena_submission_test_results SET test_case_ordinal = ("
            "SELECT c.ordinal FROM arena_test_cases c WHERE c.id = arena_submission_test_results.test_case_id)"
        )
    )

    fk_name = _case_fk_name()
    with op.batch_alter_table(_RESULTS, naming_convention=_NAMING_CONVENTION) as batch_op:
        batch_op.alter_column("test_case_ordinal", existing_type=sa.Integer(), nullable=False)
        batch_op.create_check_constraint(_ORDINAL_CHECK, "test_case_ordinal >= 1")
        batch_op.drop_constraint(_OLD_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(_NEW_UNIQUE, ["judgment_id", "test_case_ordinal"])
        batch_op.drop_constraint(fk_name, type_="foreignkey")
        batch_op.alter_column(
            "test_case_id", existing_type=sa.String(length=36), nullable=True, comment=_CASE_ID_COMMENT
        )
        batch_op.create_foreign_key(_FK_NAME, "arena_test_cases", ["test_case_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    """Restore the cascade, the per-case key and the old column set."""
    _lock_parent_first()
    op.execute(sa.text("DELETE FROM arena_submission_test_results WHERE test_case_id IS NULL"))

    fk_name = _case_fk_name()
    with op.batch_alter_table(_RESULTS, naming_convention=_NAMING_CONVENTION) as batch_op:
        batch_op.drop_constraint(fk_name, type_="foreignkey")
        batch_op.alter_column(
            "test_case_id", existing_type=sa.String(length=36), nullable=False, existing_comment=_CASE_ID_COMMENT
        )
        batch_op.create_foreign_key(_FK_NAME, "arena_test_cases", ["test_case_id"], ["id"], ondelete="CASCADE")
        batch_op.drop_constraint(_NEW_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(_OLD_UNIQUE, ["judgment_id", "test_case_id"])
        batch_op.drop_constraint(_ORDINAL_CHECK, type_="check")
        batch_op.drop_column("test_case_ordinal")

    if _is_sqlite():
        # Native since SQLite 3.35; a batch copy of the parent table would cascade
        # into every child row while foreign keys are enforced.
        op.execute(sa.text("ALTER TABLE arena_submission_judgments DROP COLUMN test_data_generation"))
    else:
        op.drop_column(_JUDGMENTS, "test_data_generation")
