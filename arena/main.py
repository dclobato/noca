#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena FastAPI application entry point.

Wires up the seven core services at startup:
  1. SecretsManager   — transparent OTP-secret encryption via EncryptedString
  2. Database pool    — async SQLAlchemy engine + session factory
  3. ValkeyRuntime    — connection management and health-check loop
  4. RevocationStore  — Valkey-backed JWT revocation
  5. JWTService       — token issuance and validation
  6. EmailService     — transactional email delivery
  7. GeolocationIP    — IP-to-location lookup for login history (optional)
"""

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, FileSystemLoader
from secrets_manager import SecretsConfig, SecretsManager
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from arena.config import settings
from arena.database import create_engine, create_session_factory
from arena.dependencies.access_control import enforce_arena_authentication
from arena.dependencies.required_announcements import load_pending_required_announcement
from arena.email_templates import arena_email_templates, validate_email_template_overrides
from arena.error_handlers import register_error_handlers
from arena.image_upload_limits import arena_image_upload_rules
from arena.middleware.auth_middleware import ArenaAuthMiddleware
from arena.routes.admin_affiliations import router as arena_admin_affiliations_router
from arena.routes.admin_announcements import router as arena_admin_announcements_router
from arena.routes.admin_categories import router as arena_admin_categories_router
from arena.routes.admin_collections import router as arena_admin_collections_router
from arena.routes.admin_dashboard import router as arena_admin_dashboard_router
from arena.routes.admin_dashboard_ai_usage import router as arena_admin_dashboard_ai_usage_router
from arena.routes.admin_dashboard_email_templates import router as arena_admin_dashboard_email_templates_router
from arena.routes.admin_dashboard_history import router as arena_admin_dashboard_history_router
from arena.routes.admin_dashboard_lockouts import router as arena_admin_dashboard_lockouts_router
from arena.routes.admin_dashboard_problem_templates import router as arena_admin_dashboard_problem_templates_router
from arena.routes.admin_dashboard_security import router as arena_admin_dashboard_security_router
from arena.routes.admin_dashboard_terms import router as arena_admin_dashboard_terms_router
from arena.routes.admin_problem_api import router as arena_admin_problem_api_router
from arena.routes.admin_problem_checker import router as arena_admin_problem_checker_router
from arena.routes.admin_problem_interaction import router as arena_admin_problem_interaction_router
from arena.routes.admin_problem_io import router as arena_admin_problem_io_router
from arena.routes.admin_problem_judgment import router as arena_admin_problem_judgment_router
from arena.routes.admin_problem_judgment_reference import router as arena_admin_problem_judgment_reference_router
from arena.routes.admin_problem_lifecycle import router as arena_admin_problem_lifecycle_router
from arena.routes.admin_problem_new import router as arena_admin_problem_new_router
from arena.routes.admin_problem_save import router as arena_admin_problem_save_router
from arena.routes.admin_problem_tc import router as arena_admin_problem_tc_router
from arena.routes.admin_problem_validator import router as arena_admin_problem_validator_router
from arena.routes.admin_problems import router as arena_admin_problems_router
from arena.routes.admin_users import router as arena_admin_users_router
from arena.routes.admin_users_actions import router as arena_admin_users_actions_router
from arena.routes.admin_users_consent import router as arena_admin_users_consent_router
from arena.routes.admin_users_delete import router as arena_admin_users_delete_router
from arena.routes.admin_users_google import router as arena_admin_users_google_router
from arena.routes.admin_users_lockout import router as arena_admin_users_lockout_router
from arena.routes.admin_users_username import router as arena_admin_users_username_router
from arena.routes.affiliations import router as arena_affiliations_router
from arena.routes.announcements import router as arena_announcements_router
from arena.routes.auth import router as arena_auth_router
from arena.routes.auth_2fa import router as arena_auth_2fa_router
from arena.routes.auth_google import router as arena_auth_google_router
from arena.routes.auth_google_complete import router as arena_auth_google_complete_router
from arena.routes.auth_google_existing import router as arena_auth_google_existing_router
from arena.routes.auth_parental_grant import router as arena_auth_parental_grant_router
from arena.routes.auth_parental_revoke import router as arena_auth_parental_revoke_router
from arena.routes.auth_password import router as arena_auth_password_router
from arena.routes.auth_signup import router as arena_auth_signup_router
from arena.routes.badges import router as arena_badges_router
from arena.routes.classes import router as arena_classes_router
from arena.routes.classes_board import router as arena_classes_board_router
from arena.routes.classes_board_acknowledge import router as arena_classes_board_acknowledge_router
from arena.routes.classes_board_tracking import router as arena_classes_board_tracking_router
from arena.routes.classes_detail import router as arena_classes_detail_router
from arena.routes.classes_manage import router as arena_classes_manage_router
from arena.routes.classes_members import router as arena_classes_members_router
from arena.routes.health import router as arena_health_router
from arena.routes.help import router as arena_help_router
from arena.routes.legal import router as arena_legal_router
from arena.routes.live import router as arena_live_router
from arena.routes.notifications import router as arena_notifications_router
from arena.routes.presence import ARENA_PRESENCE_DOMAIN
from arena.routes.presence import router as arena_presence_router
from arena.routes.problem_collections import router as arena_problem_collections_router
from arena.routes.problem_editorial import router as arena_problem_editorial_router
from arena.routes.problem_print import router as arena_problem_print_router
from arena.routes.problem_problem_sets import router as arena_problem_problem_sets_router
from arena.routes.problem_sets import router as arena_problem_sets_router
from arena.routes.problem_sets_autocomplete import router as arena_problem_sets_autocomplete_router
from arena.routes.problem_sets_batch_feedback import router as arena_problem_sets_batch_feedback_router
from arena.routes.problem_sets_evolution import router as arena_problem_sets_evolution_router
from arena.routes.problem_sets_full_report import router as arena_problem_sets_full_report_router
from arena.routes.problem_sets_languages import router as arena_problem_sets_languages_router
from arena.routes.problem_sets_reopen import router as arena_problem_sets_reopen_router
from arena.routes.problem_sets_report import router as arena_problem_sets_report_router
from arena.routes.problem_sets_similarity import router as arena_problem_sets_similarity_router
from arena.routes.problem_sets_student_feedback import router as arena_problem_sets_student_feedback_router
from arena.routes.problems import router as arena_problems_router
from arena.routes.ranking import router as arena_ranking_router
from arena.routes.root import router as arena_root_router
from arena.routes.student_problem_sets import router as arena_student_problem_sets_router
from arena.routes.submission_diagnostics import router as arena_submission_diagnostics_router
from arena.routes.submission_rejudge import router as arena_submission_rejudge_router
from arena.routes.submissions import router as arena_submissions_router
from arena.routes.user_public_profile import router as arena_user_public_profile_router
from arena.routes.user_security import router as arena_user_security_router
from arena.routes.user_submission_status import router as arena_user_submission_status_router
from arena.routes.user_username_api import router as arena_user_username_api_router
from arena.routes.users import router as arena_users_router
from arena.services.class_notice_email_dispatcher import run_dispatcher as run_class_notice_email_dispatcher
from arena.services.disposable_email_service import DisposableEmailService
from arena.services.google_avatar_service import GoogleAvatarService
from arena.services.google_oauth_service import build_google_oauth_client
from arena.services.problem_templates import arena_problem_templates, validate_problem_template_overrides
from arena.services.qrcode_service import QRCodeService
from arena.services.startup_seeds import ensure_sem_afiliacao
from arena.services.token_service import ArenaTokenAction, JWTService, load_token_config_from_dict
from arena.services.user_throttle_hash_service import rebuild_user_throttle_hash_index
from arena.services.valkey_service import create_arena_valkey_runtime
from arena.template_globals import register_arena_template_globals
from arena.version import APP_VERSION
from shared.app_logging import configure_logging, log_settings
from shared.db_schema.custom_types import init_encrypted_string
from shared.enumerations import Environment
from shared.services.arena_rating import (
    NEXT_RATING_UPDATE_KEY,
    RATING_AFFILIATION_FACTOR_KEY,
    RATING_INTERVAL_TEXT_KEY,
)
from shared.services.email_reputation import EmailReputationService
from shared.services.email_service import EmailConfig, EmailService
from shared.services.geolocation import GeolocationIP
from shared.services.imageprocessing_service import ImageProcessingConfig, ImageProcessingService
from shared.services.judge_diagnostics_reaper import start_judge_diagnostics_reaper
from shared.services.judge_diagnostics_retention import RetentionDomain
from shared.services.multipart_file_size import MultipartFileSizeLimitMiddleware
from shared.services.network_utils import NetworkService
from shared.services.network_utils.ip_reputation import IPQualityScoreIPReputationService
from shared.services.problem_export_cache import export_cache_dir
from shared.services.problem_package.reconcile import reconcile_import_journals
from shared.services.security_events_reaper import run_security_events_reaper
from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware
from shared.services.startup_wait import wait_for_db, wait_for_mailer, wait_for_valkey
from shared.services.token_revocation import ValkeyRevocationStore
from shared.services.user_presence import count_online_users
from shared.services.valkey_service import (
    WorkerClass,
    mark_worker_offline,
    prune_all_stale_workers,
    resolve_worker_id,
    worker_presence_loop,
)
from shared.static_files import RevalidatedStaticFiles

logger = logging.getLogger(__name__)

_ARENA_DIR = Path(__file__).parent
_SHARED_DIR = _ARENA_DIR.parent / "shared"


def validate_crypto_environment() -> None:
    """Validate SecretsManager environment before starting the ASGI server."""
    crypto_env_file = Path(settings.ARENA_CRYPTO_ENV_FILE)

    if not crypto_env_file.exists():
        logger.error("- Crypto environment file not found: %s", crypto_env_file)
        logger.error("  Create the '.env.crypto' file before starting Arena.")
        sys.exit(1)

    load_dotenv(crypto_env_file, override=False)

    try:
        SecretsConfig.from_environment()
    except ValueError:
        logger.error("- SecretsManager environment variables not found or invalid.")
        logger.error("  Create or fix the '%s' file before starting Arena.", crypto_env_file)
        sys.exit(1)


async def _next_rating_update_poller(app: FastAPI, stop_event: asyncio.Event) -> None:
    """Mirror the rating worker's next-update timestamp into app state.

    The standalone rating worker publishes the next scheduled cycle timestamp
    and active interval to Valkey. Each Arena instance polls those keys into app
    state so synchronous template helpers can read them without per-request
    Valkey access. Multiple Arena instances polling concurrently is safe — the
    read is idempotent.

    Args:
        app: The Arena FastAPI application.
        stop_event: Setting this event terminates the poller.
    """
    poll_interval_s = 30
    while not stop_event.is_set():
        next_update: datetime | None = None
        rating_interval_text: str | None = None
        affiliation_rating_factor: str | None = None
        try:
            values = await app.state.valkey_runtime.mget(
                [
                    NEXT_RATING_UPDATE_KEY,
                    RATING_INTERVAL_TEXT_KEY,
                    RATING_AFFILIATION_FACTOR_KEY,
                ],
            )
            if values:
                raw_update, raw_interval_text, raw_factor = values
                if raw_update:
                    next_update = datetime.fromisoformat(raw_update)
                rating_interval_text = raw_interval_text or None
                affiliation_rating_factor = raw_factor or None
        except Exception:
            logger.debug("Could not read rating scheduler metadata from Valkey", exc_info=True)
        app.state.next_rating_update = next_update
        app.state.rating_interval_text = rating_interval_text
        app.state.affiliation_rating_factor = affiliation_rating_factor
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_s)


async def _online_users_count_poller(app: FastAPI, stop_event: asyncio.Event) -> None:
    """Refresh the cached online-user count into app state.

    Counting online users requires aggregating the presence sorted set, which is
    too costly to do on every footer render. Each Arena instance polls the count
    on the heartbeat cadence so the synchronous footer helper can read a cached
    value. Concurrent polling across instances is safe — the read is idempotent.

    Args:
        app: The Arena FastAPI application.
        stop_event: Setting this event terminates the poller.
    """
    poll_interval_s = settings.PRESENCE_HEARTBEAT_SECONDS
    while not stop_event.is_set():
        count = await count_online_users(
            app.state.valkey_runtime,
            domain=ARENA_PRESENCE_DOMAIN,
            ttl_seconds=settings.PRESENCE_TTL_SECONDS,
        )
        # Retain the last valid count on unavailability so a Valkey outage never
        # shows a misleading "0 online"; the footer hides until the first value.
        if count is not None:
            app.state.arena_online_user_count = count
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_s)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Manage the Arena application lifespan: start and stop all core services."""
    configure_logging(logging_level=settings.resolved_log_level)
    logger.info("*" * 80)

    logger.info(r" _   _                    ___                       ".center(80, " "))
    logger.info(r"| \ | |                  / _ \                      ".center(80, " "))
    logger.info(r"|  \| | ___   ___ __ _  / /_\ \_ __ ___ _ __   __ _ ".center(80, " "))
    logger.info(r"| . ` |/ _ \ / __/ _` | |  _  | '__/ _ \ '_ \ / _` |".center(80, " "))
    logger.info(r"| |\  | (_) | (_| (_| | | | | | | |  __/ | | | (_| |".center(80, " "))
    logger.info(r"\_| \_/\___/ \___\__,_| \_| |_/_|  \___|_| |_|\__,_|".center(80, " "))
    logger.info(" " * 80)

    banner = f"Starting Arena (version {APP_VERSION}, environment {settings.ENVIRONMENT.value})"
    logger.info(banner.center(80, " "))
    logger.info("-" * 80)
    logger.info("Problem test case directory: %s", settings.PROBLEM_TESTCASE_DIR)
    if settings.PUBLIC_PROBLEM_PACK_PATH is not None:
        settings.PUBLIC_PROBLEM_PACK_PATH.mkdir(parents=True, exist_ok=True)
        export_cache_dir(settings.PUBLIC_PROBLEM_PACK_PATH).mkdir(parents=True, exist_ok=True)
        logger.info("Public problem package cache directory: %s", settings.PUBLIC_PROBLEM_PACK_PATH)
    elif settings.ENVIRONMENT == Environment.PRODUCTION:
        # Refused rather than warned about, as Web does: the routes this backs are
        # reachable by every logged-in user, and a package build per request is
        # never acceptable in production. Failing the deploy beats a 503 later.
        raise RuntimeError(
            "NOCA_ARENA_PUBLIC_PROBLEM_PACK_PATH must be set in production: it backs the "
            "per-problem public export and sample-case ZIP caches."
        )
    else:
        logger.info("Public problem package caches disabled (NOCA_ARENA_PUBLIC_PROBLEM_PACK_PATH unset)")
    logger.info("| Initializing services |".center(80, "-"))
    log_settings(logger, settings)
    # Fails closed, and before anything expensive: an override tree is the one
    # thing every replica validates identically, so a typo in a published
    # template stops the deploy instead of reaching only the replicas that
    # happened to reread the file. Warming the registry here also moves a broken
    # packaged default from the first send to startup.
    if settings.EMAIL_TEMPLATE_OVERRIDE_DIR is None:
        logger.info("Email template overrides disabled (NOCA_EMAIL_TEMPLATE_OVERRIDE_DIR unset)")
    else:
        logger.info("Email template override directory: %s", settings.EMAIL_TEMPLATE_OVERRIDE_DIR / "arena")
    validate_email_template_overrides()
    arena_email_templates()
    if settings.PROBLEM_TEMPLATE_OVERRIDE_DIR is None:
        logger.info("Problem template overrides disabled (NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR unset)")
    else:
        logger.info("Problem template override directory: %s", settings.PROBLEM_TEMPLATE_OVERRIDE_DIR)
    validate_problem_template_overrides()
    arena_problem_templates()

    await wait_for_db(settings.db_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    await wait_for_valkey(settings.valkey_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)

    validate_crypto_environment()
    secrets_config = SecretsConfig.from_environment()
    secrets_manager = SecretsManager(secrets_config)
    init_encrypted_string(secrets_manager)
    app.state.secrets_manager = secrets_manager
    logger.info("- SecretsManager initialized (active_version=%s)", secrets_manager.get_active_version())

    engine = create_engine(settings.db_url)
    app.state.arena_db_engine = engine
    app.state.arena_db_session = create_session_factory(engine)
    app.state.source_port_header = settings.SOURCE_PORT_HEADER.strip() or None
    logger.info("- Database connection pool opened")

    await ensure_sem_afiliacao(app.state.arena_db_session)
    logger.info('- Startup seed: "%s" affiliation ensured (exclude_from_ranking=True)', "Sem afiliação")
    await rebuild_user_throttle_hash_index(app.state.arena_db_session)

    valkey_runtime = create_arena_valkey_runtime(
        healthcheck_interval_s=settings.VALKEY_HEALTHCHECK_INTERVAL_SECONDS,
    )
    await valkey_runtime.start()
    app.state.valkey_runtime = valkey_runtime
    # Email is queued for the mailer worker and never sent from here, so a
    # deployment without one must fail now rather than accept mail it will drop.
    # Startup-only: individual sends never check mailer liveness.
    await wait_for_mailer(valkey_runtime, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    logger.info("- Valkey runtime started")

    revocation_store = ValkeyRevocationStore(valkey_url=settings.valkey_url, logger=logger)
    app.state.revocation_store = revocation_store
    logger.info("- ValkeyRevocationStore started")

    jwt_service = JWTService(
        config=load_token_config_from_dict(
            {
                "SECRET_KEY": settings.JWT_SECRET_KEY,
                "JWTSERVICE_ALGORITHM": settings.JWT_ALGORITHM,
                "JWTSERVICE_ISSUER": settings.APP_NAME,
            }
        ),
        logger=logger,
        action_enum=ArenaTokenAction,
        revocation_store=revocation_store,
    )
    app.state.jwt_service = jwt_service
    logger.info("- JWTService started")

    email_config = EmailConfig.from_settings(settings)
    app.state.email_service = EmailService(config=email_config, logger=logger, valkey_runtime=valkey_runtime)
    logger.info("- EmailService started (delivery=%s)", app.state.email_service.delivery_mode)

    image_config = ImageProcessingConfig(
        avatar_size=settings.IMAGE_AVATAR_SIZE,
        max_file_size=settings.IMAGE_MAX_FILE_SIZE,
        max_width=settings.IMAGE_MAX_WIDTH,
        max_height=settings.IMAGE_MAX_HEIGHT,
        response_cache_max_age=settings.IMAGE_RESPONSE_CACHE_MAX_AGE,
        font_dir=settings.IMAGE_FONT_DIR,
    )
    app.state.image_service = ImageProcessingService(config=image_config, logger=logger)
    logger.info("- ImageProcessingService started")

    app.state.google_avatar_service = GoogleAvatarService(
        image_service=app.state.image_service,
        max_file_size=settings.IMAGE_MAX_FILE_SIZE,
    )
    logger.info("- GoogleAvatarService started")

    app.state.qrcode_service = QRCodeService.create_default()
    logger.info("- QRCodeService started")

    geo_service = GeolocationIP(
        api_key=settings.GEOLOCATION_API_KEY,
        network_service=NetworkService(logger=logger),
        logger=logger,
    )
    app.state.geo_service = geo_service

    # None when Google sign-in is disabled, which is what makes every /auth/google
    # route answer 404 on a deployment that has not configured an OAuth client.
    app.state.google_oauth = build_google_oauth_client(settings)
    logger.info("- Google sign-in %s", "enabled" if app.state.google_oauth else "disabled")
    logger.info(
        "- GeolocationIP service initialised (enabled=%s)",
        settings.GEOLOCATION_API_KEY is not None,
    )
    app.state.ip_reputation_service = IPQualityScoreIPReputationService(
        api_key=settings.IPQUALITYSCORE_APIKEY,
        network_service=NetworkService(logger=logger),
        logger=logger,
    )
    app.state.email_reputation_service = EmailReputationService(
        api_key=settings.IPQUALITYSCORE_APIKEY,
        network_service=NetworkService(logger=logger),
        logger=logger,
    )
    logger.info(
        "- IPQualityScore reputation services initialised (enabled=%s)",
        settings.IPQUALITYSCORE_APIKEY is not None,
    )
    app.state.reverse_geocoder_network_service = NetworkService(logger=logger)
    app.state.reverse_geocoder_user_agent = (
        settings.ARENA_REVERSE_GEOCODER_USER_AGENT or f"{settings.APP_NAME}/{APP_VERSION}"
    )
    logger.info(
        "- Arena profile reverse geocoder initialised (enabled=%s)",
        settings.ARENA_REVERSE_GEOCODER_ENABLED,
    )

    arena_templates = Jinja2Templates(directory=_ARENA_DIR / "template")
    arena_templates.env.loader = ChoiceLoader(
        [
            FileSystemLoader(str(_ARENA_DIR / "template")),
            FileSystemLoader(str(_SHARED_DIR / "template")),
        ]
    )
    register_arena_template_globals(arena_templates, app_version=APP_VERSION)
    app.state.arena_templates = arena_templates
    logger.info("- Jinja2 templates initialised (directory=%s)", _ARENA_DIR / "template")

    rating_poller_stop = asyncio.Event()
    app.state.rating_poller_stop = rating_poller_stop
    app.state.next_rating_update = None
    app.state.rating_interval_text = None
    app.state.affiliation_rating_factor = None
    app.state.rating_poller_task = asyncio.create_task(
        _next_rating_update_poller(app, rating_poller_stop),
        name="rating-update-poller",
    )
    logger.info(
        "- Rating scheduler metadata poller started (source keys=%s,%s,%s)",
        NEXT_RATING_UPDATE_KEY,
        RATING_INTERVAL_TEXT_KEY,
        RATING_AFFILIATION_FACTOR_KEY,
    )

    app.state.online_count_poller_task = None
    app.state.arena_online_user_count = None
    if settings.PRESENCE_ENABLED:
        online_count_poller_stop = asyncio.Event()
        app.state.online_count_poller_stop = online_count_poller_stop
        app.state.online_count_poller_task = asyncio.create_task(
            _online_users_count_poller(app, online_count_poller_stop),
            name="online-users-count-poller",
        )
        logger.info("- Online-users count poller started")

    # A crashed import leaves artifacts a journal describes; resolve those now
    # rather than waiting for the next import to happen to notice them.
    # Best-effort: the same reconciliation runs before every import, so a failure
    # here delays cleanup rather than losing it, and must not stop the app booting.
    try:
        async with app.state.arena_db_session() as reconcile_session:
            resolved = await reconcile_import_journals(
                reconcile_session,
                domain="arena",
                testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            )
        logger.info("- Problem-import journals reconciled (%d resolved)", resolved)
    except Exception:
        logger.exception("- Problem-import journal reconciliation failed; it will retry at the next import")

    worker_presence_stop = asyncio.Event()
    app.state.worker_presence_stop = worker_presence_stop
    app.state.worker_id = resolve_worker_id(settings.WORKER_ID)
    app.state.worker_presence_task = asyncio.create_task(
        worker_presence_loop(
            valkey_runtime,
            worker_class=WorkerClass.ARENA,
            worker_id=app.state.worker_id,
            started_at=datetime.now(UTC),
            interval_seconds=settings.WORKER_PRESENCE_INTERVAL_SECONDS,
            ttl_seconds=settings.WORKER_PRESENCE_TTL_SECONDS,
            stop_event=worker_presence_stop,
        ),
        name="worker-presence-loop",
    )
    logger.info(
        "- Worker-presence heartbeat started (class=%s, worker_id=%s, interval=%ss, ttl=%ss)",
        WorkerClass.ARENA.value,
        app.state.worker_id,
        settings.WORKER_PRESENCE_INTERVAL_SECONDS,
        settings.WORKER_PRESENCE_TTL_SECONDS,
    )

    app.state.security_events_reaper_stop = asyncio.Event()
    app.state.security_events_reaper_task = None
    if settings.SECURITY_EVENTS_RETENTION_DAYS > 0:
        app.state.security_events_reaper_task = asyncio.create_task(
            run_security_events_reaper(
                app.state.arena_db_session,
                poll_interval_seconds=settings.SECURITY_EVENTS_REAPER_INTERVAL_SECONDS,
                retention_days=settings.SECURITY_EVENTS_RETENTION_DAYS,
                modules=["arena", "aiassistant"],
                stop_event=app.state.security_events_reaper_stop,
                logger=logger,
            ),
            name="security-events-reaper",
        )
        logger.info(
            "- Security-events reaper started (interval=%ss, retention=%sd, modules=arena,aiassistant)",
            settings.SECURITY_EVENTS_REAPER_INTERVAL_SECONDS,
            settings.SECURITY_EVENTS_RETENTION_DAYS,
        )
    else:
        logger.warning("- Security-events reaper disabled (retention=0)")

    app.state.judge_diagnostics_reaper_stop = asyncio.Event()
    app.state.judge_diagnostics_reaper_task = start_judge_diagnostics_reaper(
        app.state.arena_db_session,
        poll_interval_seconds=settings.JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS,
        retention_days=settings.JUDGE_DIAGNOSTICS_RETENTION_DAYS,
        domains=[RetentionDomain.ARENA],
        stop_event=app.state.judge_diagnostics_reaper_stop,
        logger=logger,
    )

    # Emails of class notices are written to an outbox in the publication transaction;
    # this loop hands them to the mail queue after the commit and follows them to an outcome.
    app.state.class_notice_email_wakeup = asyncio.Event()
    app.state.class_notice_email_stop = asyncio.Event()
    app.state.class_notice_email_task = asyncio.create_task(
        run_class_notice_email_dispatcher(
            app.state.arena_db_session,
            email_service=app.state.email_service,
            runtime=valkey_runtime,
            worker_id=app.state.worker_id,
            job_ttl_seconds=settings.EMAIL_QUEUE_JOB_TTL_SECONDS,
            wake_event=app.state.class_notice_email_wakeup,
            stop_event=app.state.class_notice_email_stop,
            logger=logger,
        ),
        name="class-notice-email-dispatcher",
    )
    logger.info("- Class-notice email dispatcher started")

    app.state.disposable_email_service = DisposableEmailService(valkey_runtime)
    await app.state.disposable_email_service.start()

    logger.info("| Arena running |".center(80, "-"))

    yield

    logger.info("*" * 80)

    await app.state.disposable_email_service.stop()

    app.state.class_notice_email_stop.set()
    await asyncio.gather(app.state.class_notice_email_task, return_exceptions=True)
    logger.info("Class-notice email dispatcher stopped")

    app.state.rating_poller_stop.set()
    await asyncio.gather(app.state.rating_poller_task, return_exceptions=True)
    logger.info("Next-rating-update poller stopped")

    if app.state.online_count_poller_task is not None:
        app.state.online_count_poller_stop.set()
        await asyncio.gather(app.state.online_count_poller_task, return_exceptions=True)
        logger.info("Online-users count poller stopped")

    if app.state.security_events_reaper_task is not None:
        app.state.security_events_reaper_stop.set()
        await asyncio.gather(app.state.security_events_reaper_task, return_exceptions=True)
        logger.info("Security-events reaper stopped")

    if app.state.judge_diagnostics_reaper_task is not None:
        app.state.judge_diagnostics_reaper_stop.set()
        await asyncio.gather(app.state.judge_diagnostics_reaper_task, return_exceptions=True)
        logger.info("Judge-diagnostics reaper stopped")

    app.state.worker_presence_stop.set()
    await asyncio.gather(app.state.worker_presence_task, return_exceptions=True)
    with contextlib.suppress(Exception):
        await mark_worker_offline(
            app.state.valkey_runtime,
            worker_class=WorkerClass.ARENA,
            worker_id=app.state.worker_id,
        )
        # Bounds the durable presence registry even where the optional health
        # monitor (which runs the same pass periodically) is not deployed.
        await prune_all_stale_workers(app.state.valkey_runtime)
    logger.info("Worker-presence heartbeat stopped")

    app.state.revocation_store.close()
    logger.info("ValkeyRevocationStore closed")

    await app.state.valkey_runtime.stop()
    logger.info("Valkey runtime stopped")

    await engine.dispose()
    logger.info("Database connection pool closed")

    logger.info("*" * 80)
    logger.info("Arena stopped")
    logger.info("*" * 80)


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(enforce_arena_authentication), Depends(load_pending_required_announcement)],
)
register_error_handlers(app)

# Compress large Arena responses; Starlette bypasses text/event-stream.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)

# Middleware order matters: SessionMiddleware must wrap ArenaAuthMiddleware so
# that the session is available when the auth middleware writes flash messages.
# The multipart limiter is outermost, but it delegates error rendering through
# the inner stack after SessionMiddleware has populated the request scope.
app.add_middleware(
    SecurityHeadersMiddleware,
    settings=SecurityHeaderSettings(
        enabled=settings.SECURITY_HEADERS_ENABLED,
        csp_report_only=settings.CSP_REPORT_ONLY,
        hsts_enabled=settings.COOKIE_SECURE or settings.ENVIRONMENT == Environment.PRODUCTION,
    ),
)
app.add_middleware(ArenaAuthMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.JWT_SECRET_KEY,
    https_only=settings.COOKIE_SECURE,
)
app.add_middleware(
    MultipartFileSizeLimitMiddleware,
    rules=arena_image_upload_rules(settings.IMAGE_MAX_FILE_SIZE),
)


app.mount(
    "/static/css",
    RevalidatedStaticFiles(directory=_ARENA_DIR / "static" / "css"),
    name="arena_static_css",
)

app.mount(
    "/static/shared-css",
    RevalidatedStaticFiles(directory=_SHARED_DIR / "static" / "css"),
    name="static_shared_css",
)

app.mount(
    "/static/js",
    RevalidatedStaticFiles(directory=_ARENA_DIR / "static" / "js"),
    name="arena_static_js",
)

app.mount(
    "/static/shared-js",
    RevalidatedStaticFiles(directory=_SHARED_DIR / "static" / "js"),
    name="static_shared_js",
)

app.mount(
    "/static/shared-img",
    StaticFiles(directory=_SHARED_DIR / "static" / "img"),
    name="static_shared_img",
)

app.mount(
    "/static/img",
    StaticFiles(directory=_ARENA_DIR / "static" / "img"),
    name="arena_static_img",
)

app.mount(
    "/static/vendor",
    StaticFiles(directory=_SHARED_DIR / "static" / "vendor"),
    name="static_vendor",
)

app.mount(
    "/static/webfonts",
    StaticFiles(directory=_SHARED_DIR / "static" / "webfonts"),
    name="static_webfonts",
)

# ###################################################################
# Main routes
app.include_router(arena_root_router)
app.include_router(arena_health_router)
app.include_router(arena_live_router)
app.include_router(arena_auth_router)
app.include_router(arena_auth_signup_router)
app.include_router(arena_auth_parental_grant_router)
app.include_router(arena_auth_parental_revoke_router)
app.include_router(arena_auth_2fa_router)
app.include_router(arena_auth_google_router)
app.include_router(arena_auth_google_complete_router)
app.include_router(arena_auth_google_existing_router)
app.include_router(arena_auth_password_router)
app.include_router(arena_classes_router)
app.include_router(arena_classes_detail_router)
app.include_router(arena_classes_board_router)
app.include_router(arena_classes_board_acknowledge_router)
app.include_router(arena_classes_board_tracking_router)
app.include_router(arena_classes_manage_router)
app.include_router(arena_classes_members_router)
app.include_router(arena_problem_sets_full_report_router)
app.include_router(arena_problem_sets_router)
app.include_router(arena_problem_sets_report_router)
app.include_router(arena_problem_sets_evolution_router)
app.include_router(arena_problem_sets_similarity_router)
app.include_router(arena_problem_sets_student_feedback_router)
app.include_router(arena_problem_sets_batch_feedback_router)
app.include_router(arena_problem_sets_reopen_router)
app.include_router(arena_problem_sets_languages_router)
app.include_router(arena_problem_sets_autocomplete_router)
app.include_router(arena_student_problem_sets_router)
app.include_router(arena_submissions_router)
app.include_router(arena_submission_rejudge_router)
app.include_router(arena_submission_diagnostics_router)
app.include_router(arena_legal_router)
app.include_router(arena_announcements_router)
app.include_router(arena_help_router)
app.include_router(arena_problem_problem_sets_router)
app.include_router(arena_problems_router)
app.include_router(arena_problem_print_router)
app.include_router(arena_problem_collections_router)
app.include_router(arena_problem_editorial_router)
app.include_router(arena_users_router)
app.include_router(arena_user_username_api_router)
app.include_router(arena_user_public_profile_router)
app.include_router(arena_badges_router)
app.include_router(arena_user_submission_status_router)
app.include_router(arena_user_security_router)
app.include_router(arena_notifications_router)
app.include_router(arena_presence_router)
app.include_router(arena_affiliations_router)
app.include_router(arena_ranking_router)
app.include_router(arena_admin_affiliations_router)
app.include_router(arena_admin_categories_router)
app.include_router(arena_admin_collections_router)
app.include_router(arena_admin_announcements_router)
app.include_router(arena_admin_dashboard_router)
app.include_router(arena_admin_dashboard_email_templates_router)
app.include_router(arena_admin_dashboard_problem_templates_router)
app.include_router(arena_admin_dashboard_history_router)
app.include_router(arena_admin_dashboard_ai_usage_router)
app.include_router(arena_admin_dashboard_lockouts_router)
app.include_router(arena_admin_dashboard_security_router)
app.include_router(arena_admin_dashboard_terms_router)
app.include_router(arena_admin_users_router)
app.include_router(arena_admin_users_actions_router)
app.include_router(arena_admin_users_username_router)
app.include_router(arena_admin_users_consent_router)
app.include_router(arena_admin_users_delete_router)
app.include_router(arena_admin_users_google_router)
app.include_router(arena_admin_users_lockout_router)
app.include_router(arena_admin_problem_new_router)
app.include_router(arena_admin_problems_router)
app.include_router(arena_admin_problem_lifecycle_router)
app.include_router(arena_admin_problem_save_router)
app.include_router(arena_admin_problem_judgment_router)
app.include_router(arena_admin_problem_judgment_reference_router)
app.include_router(arena_admin_problem_io_router)
app.include_router(arena_admin_problem_tc_router)
app.include_router(arena_admin_problem_interaction_router)
app.include_router(arena_admin_problem_validator_router)
app.include_router(arena_admin_problem_checker_router)
app.include_router(arena_admin_problem_api_router)


def main() -> None:
    """Entry point for ``uv run noca-arena``."""
    configure_logging(logging_level=settings.resolved_log_level)
    validate_crypto_environment()
    reload_enabled = settings.ENVIRONMENT == Environment.DEVELOPMENT
    uvicorn.run(
        "arena.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=reload_enabled,
        reload_dirs=["arena", "shared"] if reload_enabled else None,
        proxy_headers=True,
        forwarded_allow_ips=settings.FORWARDED_ALLOW_IPS,
        log_config=None,
        log_level="warning",
        timeout_graceful_shutdown=2,
    )


if __name__ == "__main__":
    main()
