#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM models for the per-class notice board.

These models map onto the Core tables defined in
``shared.db_schema.arena.arena_class_announcements``:

  - ArenaClassAnnouncement: one permanent notice published to a class.
  - ArenaClassAnnouncementRecipient: one (notice, user) pair with its first
    view and acknowledgment timestamps.

Neither model declares a relationship: the services read and write both tables
with explicit statements, so nothing is loaded or cascaded implicitly.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Mapped

from arena.database import ArenaBase
from shared.db_schema.arena import arena_class_announcement_recipients as recipients_table
from shared.db_schema.arena import arena_class_announcements as announcements_table


class ArenaClassAnnouncement(ArenaBase):
    """A permanent notice published to one class.

    Maps onto the ``arena_class_announcements`` Core table. A row is inserted
    once and never updated or deleted by the application.

    Attributes:
        id: UUID string primary key.
        class_id: FK to arena_classes (CASCADE).
        title: Notice title.
        body: Markdown source of the notice.
        required: Whether recipients must acknowledge the notice.
        email_requested: Whether the publisher asked for an email copy.
        published_by_id: Opaque id of the publisher; not a foreign key.
        published_by_label: Publisher display name, snapshotted at publish time.
        published_at: Publication timestamp.
    """

    __table__ = announcements_table

    id: Mapped[str]
    class_id: Mapped[str]
    title: Mapped[str]
    body: Mapped[str]
    required: Mapped[bool]
    email_requested: Mapped[bool]
    published_by_id: Mapped[str]
    published_by_label: Mapped[str]
    published_at: Mapped[datetime]


class ArenaClassAnnouncementRecipient(ArenaBase):
    """One user a class notice is addressed to.

    Maps onto the ``arena_class_announcement_recipients`` Core table. The row
    survives the removal of the membership that created it.

    Attributes:
        announcement_id: Composite PK + FK to arena_class_announcements (CASCADE).
        user_id: Composite PK + FK to arena_users (CASCADE).
        required: Copy of the notice's immutable ``required`` flag.
        added_at: When the user became a recipient.
        first_viewed_at: First time the body was shown to the user, if ever.
        acknowledged_at: When the user acknowledged the notice, if ever.
    """

    __table__ = recipients_table

    announcement_id: Mapped[str]
    user_id: Mapped[str]
    required: Mapped[bool]
    added_at: Mapped[datetime]
    first_viewed_at: Mapped[datetime | None]
    acknowledged_at: Mapped[datetime | None]
