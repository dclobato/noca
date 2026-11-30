#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rebuild persisted ceremonies when a rejudge completes."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from animator.models.query_records import ContestRecord
from animator.services import reveal_engine
from animator.services.contest_queries import load_enabled_contest
from animator.services.feed_cache import AnimatorFeedCache
from animator.services.reveal_loader import UnknownSiteError, initialize_reveal_session, load_reveal_dataset
from animator.services.reveal_session_store import (
    RevealSessionStore,
    RevealStoreLockedError,
    RevealStoreLockLostError,
    RevealStorePayloadError,
    RevealStoreUnavailableError,
)
from animator.services.reveal_store_records import RevealJudgingMetadata
from shared.db_schema import contests, problems
from shared.reveal_schema import GLOBAL_SCOPE
from shared.services.contest_rejudge_board import load_rejudge_revisions
from shared.services.valkey_service.constants import REVEAL_STATE_KEY_PREFIX
from shared.services.valkey_service.revelation import InvalidRevelationScopeError, validate_component

logger = logging.getLogger(__name__)


class RevealRejudgePendingError(RuntimeError):
    """The ceremony is waiting for a dataset built after the latest completion."""


class StaleRevealGenerationError(RuntimeError):
    """An operator command still names the previous ceremony generation."""

    def __init__(self, restart_notice: str | None) -> None:
        """Keep the stored restart notice available to the control route."""
        super().__init__("Stale ceremony generation.")
        self.restart_notice = restart_notice


async def completion_revision(session: AsyncSession, contest_id: str) -> int:
    """Read the durable number of committed completions for a contest."""
    return (await load_rejudge_revisions(session, [contest_id], completions_only=True)).get(contest_id, 0)


async def lock_rejudge_completion(session: AsyncSession, contest_id: str) -> None:
    """Fence writes to Valkey against completions under Web's exclusive problem lock."""
    await session.execute(
        select(problems.c.id)
        .where(problems.c.contest_id == contest_id)
        .order_by(problems.c.id)
        .with_for_update(read=True, key_share=True)
    )


async def rebuild_rejudged_ceremony(
    session: AsyncSession,
    store: RevealSessionStore,
    cache: AnimatorFeedCache,
    contest: ContestRecord,
    *,
    site_id: str | None,
) -> None:
    """Restart a still-existing ceremony once under the ordinary mutation lock."""
    async with store.mutate(contest, site_id, controller_id=None, command="start") as mutation:
        await lock_rejudge_completion(session, contest.id)
        stored = await mutation.load_record()
        revision = await completion_revision(session, contest.id)
        if stored is None or stored.revision == revision:
            return
        dataset = await load_reveal_dataset(session, contest, site_id)
        if revision != await completion_revision(session, contest.id):
            raise RevealRejudgePendingError("Rejudge history changed while the ceremony was rebuilding.")
        state = initialize_reveal_session(dataset)
        if stored.state.phase != "idle":
            state = reveal_engine.start(dataset, state).state
        generation = state.dataset_generation
        if generation is None:
            raise RuntimeError("A restarted ceremony requires a dataset generation.")
        mutation.set_result(
            state, judging=RevealJudgingMetadata(generation=generation, completion_revision=revision, restarted=True)
        )
    cache.invalidate_contest(contest.id)


def _stored_scopes(keys: list[str]) -> dict[str, set[str | None]]:
    """Recover scope identities from valid existing state keys (not sidecars)."""
    scopes: dict[str, set[str | None]] = {}
    for key in keys:
        match key.removeprefix(REVEAL_STATE_KEY_PREFIX + ":").split(":"):
            case [contest_id, scope]:
                try:
                    validate_component("contest_id", contest_id)
                    validate_component("scope", scope)
                except InvalidRevelationScopeError:
                    continue
                scopes.setdefault(contest_id, set()).add(None if scope == GLOBAL_SCOPE else scope)
    return scopes


async def watch_rejudged_ceremonies(
    session_factory: async_sessionmaker[AsyncSession],
    scan_keys: Callable[[str], Awaitable[list[str] | None]],
    store: RevealSessionStore,
    cache: AnimatorFeedCache,
    *,
    interval_seconds: float = 5,
) -> None:
    """Recover pending restarts even across restarts, lost nudges, and empty halls."""
    while True:
        try:
            keys = await scan_keys(f"{REVEAL_STATE_KEY_PREFIX}:*")
            await _reconcile_scopes(session_factory, store, cache, _stored_scopes(keys or []))
        except Exception:
            logger.exception("Could not check reveal ceremonies for completed rejudges")
        await asyncio.sleep(interval_seconds)


async def _reconcile_scopes(
    session_factory: async_sessionmaker[AsyncSession],
    store: RevealSessionStore,
    cache: AnimatorFeedCache,
    scopes: dict[str, set[str | None]],
) -> None:
    """Batch revision discovery and release the database read lock per scope."""
    if not scopes:
        return
    async with session_factory() as session:
        revisions = await load_rejudge_revisions(session, scopes.keys(), completions_only=True)
        rows = await session.execute(
            select(contests.c.id, contests.c.login_slug).where(
                contests.c.id.in_(scopes), contests.c.animator_enabled.is_(True)
            )
        )
        enabled = rows.tuples().all()
    for contest_id, slug in enabled:
        for site_id in scopes[contest_id]:
            try:
                stored = await store.load_record(contest_id, site_id)
                if stored is None or stored.revision == revisions.get(contest_id, 0):
                    continue
                async with session_factory() as session:
                    contest = await load_enabled_contest(session, slug)
                    if contest is not None:
                        await rebuild_rejudged_ceremony(session, store, cache, contest, site_id=site_id)
            except RevealStoreLockedError, RevealRejudgePendingError, UnknownSiteError:
                continue
            except (RevealStoreLockLostError, RevealStoreUnavailableError) as exc:
                logger.warning("Could not restart ceremony for contest=%s scope=%s: %s", contest_id, site_id, exc)
            except RevealStorePayloadError:
                logger.warning("Unusable stored reveal state for contest=%s scope=%s", contest_id, site_id)
            except Exception:
                logger.exception("Could not restart ceremony for contest=%s scope=%s", contest_id, site_id)
