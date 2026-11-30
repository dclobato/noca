#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Record the generation used to judge Contest submissions (#389).

The old snapshots are unavailable. Match Arena's grandfathering policy for
completed judgments by attributing the problem's generation at upgrade.
Dispatch clears provenance and the worker records it from the new snapshot.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611280003"
down_revision: str | Sequence[str] | None = "202611280002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JUDGMENTS = "submission_judgments"


def upgrade() -> None:
    """Add provenance and preserve the interpretation of legacy verdicts."""
    op.add_column(
        _JUDGMENTS,
        sa.Column(
            "test_data_generation",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            nullable=True,
            comment="Artifact generation of the snapshot used by this judgment. NULL until stamped by its attempt.",
        ),
    )
    op.execute(
        sa.text(
            "UPDATE submission_judgments SET test_data_generation = ("
            "SELECT p.artifact_generation FROM submissions s "
            "JOIN problems p ON p.id = s.problem_id "
            "WHERE s.id = submission_judgments.submission_id) "
            "WHERE status IN ('DONE', 'FAILED', 'SUPERSEDED')"
        )
    )


def downgrade() -> None:
    """Drop provenance without recreating the table or cascading to its children."""
    if op.get_bind().dialect.name == "sqlite":
        op.execute(sa.text("ALTER TABLE submission_judgments DROP COLUMN test_data_generation"))
    else:
        op.drop_column(_JUDGMENTS, "test_data_generation")
