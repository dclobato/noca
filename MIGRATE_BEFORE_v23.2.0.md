# Old account columns dropped from `arena_users`, before v23.2.0

v23.2.0 finishes the split started in v23.1.0 (see `MIGRATE_BEFORE_v23.1.0.md`). Rating, authentication,
and AI credit state already live in `arena_user_ratings`, `arena_user_auth_state`, and
`arena_user_ai_credits`; the upgrade carries one migration (`202610100001`) that drops the twelve
stale copies from `arena_users`:

| Table now holding the state | Columns dropped from `arena_users` |
| --- | --- |
| `arena_user_ratings` | `user_rating`, `solved_problems`, `dta_rating_update`, `current_streak`, `longest_streak`, `last_ac_date` |
| `arena_user_auth_state` | `ultimo_login`, `ultimo_otp`, `session_version`, `precisa_trocar_senha`, `dta_marcacao_troca_senha` |
| `arena_user_ai_credits` | `ai_backend_credits` |

Nothing reads or writes these columns any more, so the upgrade needs no code-side downtime. The
columns were not updated after the v23.1.0 switch, so they hold values from the moment of that
migration, not current state. The three tables are the only source of truth.

Do not skip v23.1.0: this release assumes its migrations ran and that every user has a row in each new
table.

## 1. Confirm v23.1.0 is fully deployed

Every environment must already run v23.1.0 or later, and no Arena, `noca-rating`, or `noca-aiassistant`
process from before v23.1.0 may still be running. An old process writes the dropped columns and fails
on its next query once they are gone. Check running images before starting.

## 2. Check that the new tables are complete

The migration stops with an error if any user lacks a row in one of the three tables, and leaves the
database unchanged. Run this against production first; every row must return `0`:

```sql
SELECT 'ratings', count(*) FROM arena_users u
  LEFT JOIN arena_user_ratings r ON r.user_id = u.id WHERE r.user_id IS NULL
UNION ALL
SELECT 'auth_state', count(*) FROM arena_users u
  LEFT JOIN arena_user_auth_state a ON a.user_id = u.id WHERE a.user_id IS NULL
UNION ALL
SELECT 'ai_credits', count(*) FROM arena_users u
  LEFT JOIN arena_user_ai_credits c ON c.user_id = u.id WHERE c.user_id IS NULL;
```

Do not compare the new tables against the old `arena_users` columns: after the writers switched, the old
values are stale by definition and will differ.

A missing `arena_user_auth_state` row holds security state and must not be filled with defaults. Repair
it as described under "How the new code treats a missing row" in `MIGRATE_BEFORE_v23.1.0.md` before
upgrading. That repair reads the old `arena_users` columns, so finish it **before** this migration.

## 3. Take a backup

The DROP is not reversible from the old columns alone: they are removed together with their data. Take
a database dump (or confirm the nightly one is recent) before upgrading.

## 4. Rehearse on a copy

Restore a production dump into a scratch database, run `alembic upgrade head`, and then
`alembic downgrade 202609180001`, which undoes this migration and the three expand migrations. Both
directions must succeed. The drop itself is fast (a catalog change); the downgrade rewrites
`arena_users`, so its time grows with the number of users.

## 5. Upgrade

Deploy v23.2.0 and run the migrations (`scripts/run_migrations.py`, or let the container do it).
Services can keep running; no writer touches the dropped columns.

## Rollback

Both downgrades below refuse to run, leaving the database unchanged, if any user lacks a row in one of
the three tables. Recreating the columns from defaults would restore `session_version = 0` and drop a
pending forced password change, which can make an unexpired, revoked JWT valid again. Repair the missing
row first, as described in `MIGRATE_BEFORE_v23.1.0.md`.

Run every `alembic downgrade` below from a checkout or image that still contains the v23.2.0
migrations. Older code does not know these revisions.

**Back to v23.1.0.** v23.1.0 knows revision `202610050003` and ignores the old columns.

1. Stop Arena, `noca-rating`, and `noca-aiassistant` (every replica).
2. `alembic downgrade 202610050003`. This recreates the twelve columns with their original types,
   defaults, and nullability, then copies the **current** values of the three tables into them. The
   tables are left untouched.
3. Deploy v23.1.0 and start the services.

**Back to v23.0.0 or earlier.** The step that removes the three tables is mandatory. v23.0.0 runs
Alembic at startup and aborts with `Can't locate revision identified by '202610050003'` while the
database still reports a revision it does not ship.

1. Stop Arena, `noca-rating`, and `noca-aiassistant` (every replica).
2. `alembic downgrade 202610050003`, as above.
3. `alembic downgrade 202609180001`. This copies the values into the old columns again and drops the
   three tables.
4. Confirm `alembic current` prints `202609180001`.
5. Deploy v23.0.0 and start the services.

Skipping step 1 loses writes made between the copy and the switch, and a lost `session_version` bump
silently revives a revoked session.
