# Rating, authentication, and AI credit state moved out of `arena_users`, before v23.1.0

v23.1.0 splits frequently written state out of the `arena_users` account row into three one-to-one
tables, so these writes stop advancing `arena_users.updated_at` and stop sharing the account row:

| New table | Columns moved from `arena_users` |
| --- | --- |
| `arena_user_ratings` | `user_rating`, `solved_problems`, `dta_rating_update`, `current_streak`, `longest_streak`, `last_ac_date` |
| `arena_user_auth_state` | `ultimo_login`, `ultimo_otp`, `session_version`, `precisa_trocar_senha`, `dta_marcacao_troca_senha` |
| `arena_user_ai_credits` | `ai_backend_credits`, now with `CHECK (ai_backend_credits >= 0)` |

The upgrade carries three database migrations (`202610050001`, `202610050002`, `202610050003`) that
run in sequence. They create the tables and copy every user's current values, including
`session_version`, so sessions that are valid stay valid and revoked sessions stay rejected. The old
`arena_users` columns stay in the database, unused, until v23.2.0 drops them (see
`MIGRATE_BEFORE_v23.2.0.md`).

The upgrade needs a short downtime. Old Arena, rating, and aiassistant processes write the old
columns, and a write between the copy and the switch is lost for the new code. A lost
`session_version` bump would silently revive a revoked session, so there is no safe overlap.

## 1. Check for negative credit balances

The new balance table refuses negative values, and the third migration stops instead of adjusting
them. Run this against production before stopping anything:

```sql
SELECT id, ai_backend_credits FROM arena_users WHERE ai_backend_credits < 0;
```

If it returns rows, reconcile each one explicitly (decide the right balance and record the
adjustment in `arena_ai_credit_transactions`) before continuing. Nothing is corrected
automatically. Checking first matters because this migration runs last: failing there would leave
the database part-way through the chain.

## 2. Rehearse on a copy

Restore a production dump into a scratch database and run `alembic upgrade head` against it. Then
run the checks in step 5. The migration time grows with the number of users, since each migration
copies one row per user.

## 3. Stop the writers

Stop every replica of these services, and keep them stopped until step 6:

- Arena
- `noca-rating` (one replica)
- `noca-aiassistant`

Web, Autojudge, and the other workers do not touch these columns.

## 4. Upgrade and migrate

Deploy v23.1.0 and run the migrations (`scripts/run_migrations.py`, or let the container do it). They
create the three tables, copy every user, and apply autovacuum settings to `arena_user_ratings` and
`arena_user_auth_state`. `arena_users.updated_at` is untouched.

## 5. Verify the copy

Every query below must return `0`.

```sql
-- every user has a row in each new table
SELECT 'ratings', count(*) FROM arena_users u
  LEFT JOIN arena_user_ratings r ON r.user_id = u.id WHERE r.user_id IS NULL
UNION ALL
SELECT 'auth_state', count(*) FROM arena_users u
  LEFT JOIN arena_user_auth_state a ON a.user_id = u.id WHERE a.user_id IS NULL
UNION ALL
SELECT 'ai_credits', count(*) FROM arena_users u
  LEFT JOIN arena_user_ai_credits c ON c.user_id = u.id WHERE c.user_id IS NULL;

-- the security state was copied exactly
SELECT count(*) FROM arena_users u JOIN arena_user_auth_state a ON a.user_id = u.id
WHERE a.session_version IS DISTINCT FROM u.session_version
   OR a.precisa_trocar_senha IS DISTINCT FROM u.precisa_trocar_senha
   OR a.dta_marcacao_troca_senha IS DISTINCT FROM u.dta_marcacao_troca_senha;

-- the balances and ratings were copied exactly
SELECT count(*) FROM arena_users u JOIN arena_user_ai_credits c ON c.user_id = u.id
WHERE c.ai_backend_credits IS DISTINCT FROM u.ai_backend_credits;

SELECT count(*) FROM arena_users u JOIN arena_user_ratings r ON r.user_id = u.id
WHERE r.user_rating IS DISTINCT FROM u.user_rating
   OR r.solved_problems IS DISTINCT FROM u.solved_problems
   OR r.current_streak IS DISTINCT FROM u.current_streak
   OR r.longest_streak IS DISTINCT FROM u.longest_streak;
```

## 6. Start the services

Start Arena, then `noca-rating` (one replica only) and `noca-aiassistant`. Then check:

- A session issued before the upgrade is still accepted without signing in again.
- After one rating cycle, "Last updated" on an admin user profile has not advanced.
- Signing in, requesting an AI review, and topping up credits from the admin page all work.

## How the new code treats a missing row

Registration, Google signup, and the seed scripts create all three rows with the account, and the
migrations create them for every existing user. A row can only be missing after manual changes:

- **`arena_user_auth_state`**: Arena fails closed. The user cannot sign in and no session of theirs
  validates. The admin pages still list and delete the account, and show blank last-login and
  forced-change values. Repair it explicitly. The row holds security state, so never insert
  defaults: a default `session_version` can match a token that was revoked, and a default
  `precisa_trocar_senha = false` drops a pending forced change.

  - **State known.** Restore all five values exactly as they were, from a backup or dump taken
    before the row was lost. While the old `arena_users` columns still exist they hold the values
    from the moment of the migration, which are current only if nothing changed for that user
    afterwards (no login, session invalidation, or forced-change mark):

    ```sql
    INSERT INTO arena_user_auth_state
      (user_id, ultimo_login, ultimo_otp, session_version, precisa_trocar_senha, dta_marcacao_troca_senha)
    SELECT id, ultimo_login, ultimo_otp, session_version, precisa_trocar_senha, dta_marcacao_troca_senha
    FROM arena_users WHERE id = '<user id>';
    ```

  - **State unknown.** Keep the account inactive throughout the repair. Recreating
    the row with a chosen version can make an old token valid again while the
    password hash is unchanged. The forced-change flag does not block an
    existing session, and requesting a reset only sends an email.

    First, lock the account and record its original `ativo` value and password
    hash. Deactivate it and recreate the state in the same transaction:

    ```sql
    BEGIN;

    SELECT id, ativo, password_hash
    FROM arena_users WHERE id = '<user id>' FOR UPDATE;

    UPDATE arena_users SET ativo = false, updated_at = now()
    WHERE id = '<user id>';

    INSERT INTO arena_user_auth_state
      (user_id, session_version, precisa_trocar_senha, dta_marcacao_troca_senha)
    VALUES ('<user id>', 1, true, now());

    COMMIT;
    ```

    Confirm the account exists before continuing; if the INSERT fails, roll back
    the whole transaction. The chosen version is safe only while the account is
    inactive and all earlier session identities are being invalidated by a new
    password hash.

    Request the forgotten-password email and have the account owner complete
    the reset. The reset works for an inactive account and does not reactivate
    it. Keep it inactive if the email fails, the link expires, or the reset is
    not completed. The actual reset must commit a new password hash through
    `apply_password_change`; sending the link is not sufficient.

    Reactivate only if the account was active before the repair and is still
    eligible for access. Replace the hash placeholder below with the value
    recorded under the lock. This UPDATE succeeds only after the hash has
    changed and the reset has cleared the forced-change state:

    ```sql
    UPDATE arena_users SET ativo = true, updated_at = now()
    WHERE id = '<user id>'
      AND ativo = false
      AND password_hash <> '<password hash recorded before the repair>'
      AND EXISTS (
        SELECT 1 FROM arena_user_auth_state a
        WHERE a.user_id = arena_users.id
          AND a.precisa_trocar_senha = false
          AND a.dta_marcacao_troca_senha IS NULL
      )
    RETURNING id;
    ```

    Expect one returned row. If none is returned, keep the account inactive and
    investigate. An account that was already inactive stays inactive. Once the
    reset has changed the hash, tokens issued before the repair no longer match
    the session identity, regardless of their `session_version`.

- **`arena_user_ai_credits`**: the user has no credits. A review request is refused as having none,
  a refund is skipped, and a top-up creates the row starting from zero.
- **`arena_user_ratings`**: the leaderboard counts the user as rating 0, and the next rating cycle
  creates the row.

## Rollback

Running the old code against the migrated database is only safe after copying the values back.
`alembic downgrade 202609180001` copies each table's values back into the old `arena_users` columns
and drops the three tables. It works only while the old columns still exist, so do not roll back
after the contract release.

Release v23.2.0 drops the twelve old columns (`MIGRATE_BEFORE_v23.2.0.md`). Repair any missing
`arena_user_auth_state` row *before* upgrading to it, because the "State known" repair above reads
those columns.
