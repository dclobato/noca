#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi_flash import setup_flash
from jinja2 import ChoiceLoader, FileSystemLoader
from jwtservice import JWTService, load_token_config_from_dict
from starlette.middleware.sessions import SessionMiddleware

from shared.app_logging import configure_logging, log_settings
from shared.enumerations import (
    VERDICT_BADGE_CLASSES,
    VERDICT_LABELS,
    Environment,
    JudgmentStatus,
    TaskType,
    Verdict,
)
from shared.services.email_service import EmailConfig, EmailService
from shared.services.geolocation import GeolocationIP
from shared.services.imageprocessing_service import ImageProcessingConfig, ImageProcessingService
from shared.services.judge_diagnostics_reaper import start_judge_diagnostics_reaper
from shared.services.judge_diagnostics_retention import RetentionDomain
from shared.services.multipart_file_size import (
    MultipartFileSizeLimitMiddleware,
    MultipartFileSizeRule,
)
from shared.services.network_utils import NetworkService
from shared.services.problem_export_cache import export_cache_dir
from shared.services.problem_image import (
    MAX_PROBLEM_IMAGE_BYTES,
    MAX_PROBLEM_IMAGE_HEIGHT,
    MAX_PROBLEM_IMAGE_WIDTH,
)
from shared.services.problem_package import MAX_UPLOAD_BYTES
from shared.services.problem_package.reconcile import reconcile_import_journals
from shared.services.security_events_reaper import run_security_events_reaper
from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware
from shared.services.startup_wait import wait_for_db, wait_for_mailer, wait_for_valkey
from shared.services.token_revocation import ValkeyRevocationStore
from shared.services.valkey_service import (
    WorkerClass,
    mark_worker_offline,
    prune_all_stale_workers,
    resolve_worker_id,
    worker_presence_loop,
)
from shared.signal_names import describe_signal, signal_name
from shared.static_files import RevalidatedStaticFiles
from shared.tc_zip import MAX_INLINE_TESTCASE_BYTES
from web.config import settings
from web.database import create_engine, create_session_factory
from web.dependencies import enforce_web_default_auth
from web.email_templates import validate_email_template_overrides, web_email_templates
from web.error_handlers import register_error_handlers
from web.middleware.auth_token_refresh import AuthTokenRefreshMiddleware
from web.routes.announcements import router as announcements_router
from web.routes.assets import router as assets_router
from web.routes.auth import router as login_logout_router
from web.routes.contest_admin import router as contest_admin_router
from web.routes.contest_admin_animator import router as contest_admin_animator_router
from web.routes.contest_admin_booklet import router as contest_admin_booklet_router
from web.routes.contest_admin_export import router as contest_admin_export_router
from web.routes.contest_admin_metadata import router as contest_admin_metadata_router
from web.routes.contest_admin_problem import router as contest_admin_problem_router
from web.routes.contest_admin_problem_categories import router as contest_admin_problem_categories_router
from web.routes.contest_admin_problem_checker import router as contest_admin_problem_checker_router
from web.routes.contest_admin_problem_edit import router as contest_admin_problem_edit_router
from web.routes.contest_admin_problem_interactions import router as contest_admin_problem_interactions_router
from web.routes.contest_admin_problem_io import router as contest_admin_problem_io_router
from web.routes.contest_admin_problem_judgment_pages import router as contest_admin_problem_judgment_pages_router
from web.routes.contest_admin_problem_judgment_reference import (
    router as contest_admin_problem_judgment_reference_router,
)
from web.routes.contest_admin_problem_judgment_tc import router as contest_admin_problem_judgment_tc_router
from web.routes.contest_admin_problem_limits import router as contest_admin_problem_limits_router
from web.routes.contest_admin_problem_new import router as contest_admin_problem_new_router
from web.routes.contest_admin_problem_tc import router as contest_admin_problem_tc_router
from web.routes.contest_admin_problem_tc_pages import router as contest_admin_problem_tc_pages_router
from web.routes.contest_admin_problem_validator import router as contest_admin_problem_validator_router
from web.routes.contest_admin_reports import router as contest_admin_reports_router
from web.routes.contest_admin_user import router as contest_admin_user_router
from web.routes.contest_admin_user_batch import router as contest_admin_user_batch_router
from web.routes.contest_admin_user_edit import router as contest_admin_user_edit_router
from web.routes.contest_admin_user_session import router as contest_admin_user_session_router
from web.routes.contest_clarifications import router as contest_clarifications_router
from web.routes.contest_clarifications_admin import router as contest_clarifications_admin_router
from web.routes.contest_clarifications_judge import router as contest_clarifications_judge_router
from web.routes.contest_clarifications_submit import router as contest_clarifications_submit_router
from web.routes.contest_failure_recovery import router as contest_failure_recovery_router
from web.routes.contest_failure_recovery_batches import router as contest_failure_recovery_batches_router
from web.routes.contest_live_feed import router as contest_live_feed_router
from web.routes.contest_problems import router as contest_problems_router
from web.routes.contest_reports import router as contest_reports_router
from web.routes.contest_score import router as contest_score_router
from web.routes.contest_solution_tests import router as contest_solution_tests_router
from web.routes.contest_submissions import router as contest_submissions_router
from web.routes.contest_submissions_actions import router as contest_submissions_actions_router
from web.routes.contest_submissions_checker import router as contest_submissions_checker_router
from web.routes.contest_submissions_diagnostics import router as contest_submissions_diagnostics_router
from web.routes.contest_submissions_events import router as contest_submissions_events_router
from web.routes.contest_submissions_files import router as contest_submissions_files_router
from web.routes.contest_submissions_listing import router as contest_submissions_listing_router
from web.routes.contest_submissions_review import router as contest_submissions_review_router
from web.routes.contest_tasks import router as contest_tasks_router
from web.routes.contest_tasks_source import router as contest_tasks_source_router
from web.routes.contest_tasks_staff import router as contest_tasks_staff_router
from web.routes.contest_team_status import router as contest_team_status_router
from web.routes.generaluser_dashboard import router as generaluser_dashboard_router
from web.routes.health import router as health_router
from web.routes.problem_set import router as problem_set_router
from web.routes.profile import router as profile_router
from web.routes.root import router as root_router
from web.routes.session import router as session_router
from web.routes.uberadmin_announcements import router as uberadmin_announcements_router
from web.routes.uberadmin_contest_backup import router as uberadmin_contest_backup_router
from web.routes.uberadmin_contest_removal import router as uberadmin_contest_removal_router
from web.routes.uberadmin_dashboard import router as uberadmin_dashboard_router
from web.routes.uberadmin_email_templates import router as uberadmin_email_templates_router
from web.routes.uberadmin_lockouts import router as uberadmin_lockouts_router
from web.routes.uberadmin_problem_templates import router as uberadmin_problem_templates_router
from web.routes.uberadmin_security import router as uberadmin_security_router
from web.routes.uberadmin_users import router as uberadmin_users_router
from web.routes.user_media import router as user_media_router
from web.services.assorted_utils import contest_minutes, contest_verdict_badge_class, format_site_identity
from web.services.authentication_service import AuthAction, AuthenticationService
from web.services.clarification_reaper import run_clarification_reaper
from web.services.judging_service.fix_completion import run_judging_fix_reconciler
from web.services.problem_templates import validate_problem_template_overrides, web_problem_templates
from web.services.session_lock_reaper import run_session_lock_reaper
from web.services.task_reaper import run_task_reaper
from web.services.valkey_service import ValkeyRuntime
from web.template_globals import register_template_globals
from web.upload_limit_rules import REFERENCE_UPLOAD_RULES
from web.version import APP_VERSION

logger = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).parent
_SHARED_DIR = _WEB_DIR.parent / "shared"

_network_service = NetworkService(logger=logger)
_geolocation_service = GeolocationIP(
    api_key=settings.GEOLOCATION_API_KEY, network_service=_network_service, logger=logger
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    from web.config import settings as config

    configure_logging(logging_level=settings.resolved_log_level)
    logger.info("*" * 80)

    logger.info(r" _   _                   _____             _            _   ".center(80, " "))
    logger.info(r"| \ | |                 /  __ \           | |          | |  ".center(80, " "))
    logger.info(r"|  \| | ___   ___ __ _  | /  \/ ___  _ __ | |_ ___  ___| |_ ".center(80, " "))
    logger.info(r"| . ` |/ _ \ / __/ _` | | |    / _ \| '_ \| __/ _ \/ __| __|".center(80, " "))
    logger.info(r"| |\  | (_) | (_| (_| | | \__/\ (_) | | | | ||  __/\__ \ |_ ".center(80, " "))
    logger.info(r"\_| \_/\___/ \___\__,_|  \____/\___/|_| |_|\__\___||___/\__|".center(80, " "))
    logger.info(" " * 80)

    banner = f"Starting Contest (version {APP_VERSION}, environment {settings.ENVIRONMENT.value})"
    logger.info(banner.center(80, " "))
    logger.info("-" * 80)
    logger.info("Problem statements directory: %s", config.PROBLEM_STATEMENT_DIR)
    logger.info("Problem test case directory: %s", config.PROBLEM_TESTCASE_DIR)
    if config.PUBLIC_PROBLEM_PACK_PATH is not None:
        config.PUBLIC_PROBLEM_PACK_PATH.mkdir(parents=True, exist_ok=True)
        export_cache_dir(config.PUBLIC_PROBLEM_PACK_PATH).mkdir(parents=True, exist_ok=True)
        logger.info("Public problem package cache directory: %s", config.PUBLIC_PROBLEM_PACK_PATH)
    elif config.ENVIRONMENT == Environment.PRODUCTION:
        # Refused here rather than warned about, because one of the two routes this
        # backs is contestant-facing *during* a contest: without the cache it
        # answers 503, and discovering that when a team clicks Download is far
        # worse than failing the deploy that caused it.
        raise RuntimeError(
            "NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH must be set in production: it backs both the "
            "post-contest problem-set archive cache and the per-problem export cache."
        )
    else:
        logger.info("Public problem package caches disabled (NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH unset)")
    logger.info("| Initializing services |".center(80, "-"))
    log_settings(logger, settings)
    # Fails closed, and before anything expensive: an override tree is the one
    # thing every replica validates identically, so a typo in a published
    # template stops the deploy instead of reaching only the replicas that
    # happened to reread the file. Warming the registry here also moves a broken
    # packaged default from the first send to startup.
    if config.EMAIL_TEMPLATE_OVERRIDE_DIR is None:
        logger.info("Email template overrides disabled (NOCA_EMAIL_TEMPLATE_OVERRIDE_DIR unset)")
    else:
        logger.info("Email template override directory: %s", config.EMAIL_TEMPLATE_OVERRIDE_DIR / "web")
    validate_email_template_overrides()
    web_email_templates()
    if config.PROBLEM_TEMPLATE_OVERRIDE_DIR is None:
        logger.info("Problem template overrides disabled (NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR unset)")
    else:
        logger.info("Problem template override directory: %s", config.PROBLEM_TEMPLATE_OVERRIDE_DIR)
    validate_problem_template_overrides()
    web_problem_templates()
    await wait_for_db(settings.db_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    await wait_for_valkey(settings.valkey_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    engine = create_engine()
    app.state.db_engine = engine
    app.state.db_session = create_session_factory(engine)
    app.state.source_port_header = settings.SOURCE_PORT_HEADER.strip() or None
    logger.info("- Database connection pool opened")

    valkey_runtime = ValkeyRuntime(
        valkey_url=settings.valkey_url,
        healthcheck_interval_s=settings.VALKEY_HEALTHCHECK_INTERVAL_SECONDS,
    )
    await valkey_runtime.start()
    app.state.valkey_runtime = valkey_runtime
    # Email is queued for the mailer worker and never sent from here, so a
    # deployment without one must fail now rather than accept mail it will drop.
    # Startup-only: individual sends never check mailer liveness.
    await wait_for_mailer(valkey_runtime, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    logger.info("- Valkey runtime started")
    app.state.clarification_reaper_stop = asyncio.Event()
    app.state.clarification_reaper_task = None
    app.state.session_lock_reaper_stop = asyncio.Event()
    app.state.session_lock_reaper_task = None
    app.state.task_reaper_stop = asyncio.Event()
    app.state.task_reaper_task = None
    app.state.security_events_reaper_stop = asyncio.Event()
    app.state.security_events_reaper_task = None
    app.state.judge_diagnostics_reaper_stop = asyncio.Event()
    app.state.judge_diagnostics_reaper_task = None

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
        action_enum=AuthAction,
        revocation_store=revocation_store,
    )
    logger.info("- JWTService started")

    app.state.auth_service = AuthenticationService(
        jwt_service=jwt_service, geolocation_service=_geolocation_service, logger=logger
    )
    logger.info("- AuthenticationService started")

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

    email_config = EmailConfig.from_settings(settings)
    app.state.email_service = EmailService(config=email_config, logger=logger, valkey_runtime=valkey_runtime)
    logger.info("- EmailService started (delivery=%s)", app.state.email_service.delivery_mode)

    templates = Jinja2Templates(directory=_WEB_DIR / "template")
    templates.env.loader = ChoiceLoader(
        [
            FileSystemLoader(str(_WEB_DIR / "template")),
            FileSystemLoader(str(_SHARED_DIR / "template")),
        ]
    )
    templates.env.globals["app_version"] = APP_VERSION
    templates.env.globals["brand_name"] = settings.BRAND_NAME
    templates.env.globals["healthmon_url"] = settings.HEALTHMON_URL
    templates.env.globals["MAX_INLINE_TESTCASE_BYTES"] = MAX_INLINE_TESTCASE_BYTES
    templates.env.globals["audio_max_file_size_mib"] = settings.AUDIO_MAX_FILE_SIZE / (1024 * 1024)
    templates.env.globals["image_max_file_size_mib"] = settings.IMAGE_MAX_FILE_SIZE / (1024 * 1024)
    templates.env.globals["image_max_width"] = settings.IMAGE_MAX_WIDTH
    templates.env.globals["image_max_height"] = settings.IMAGE_MAX_HEIGHT
    templates.env.globals["problem_image_max_file_size_mib"] = MAX_PROBLEM_IMAGE_BYTES / (1024 * 1024)
    templates.env.globals["problem_image_max_width"] = MAX_PROBLEM_IMAGE_WIDTH
    templates.env.globals["problem_image_max_height"] = MAX_PROBLEM_IMAGE_HEIGHT
    templates.env.globals["contest_minutes"] = contest_minutes
    templates.env.globals["format_site_identity"] = format_site_identity
    templates.env.globals["Verdict"] = Verdict
    templates.env.globals["JudgmentStatus"] = JudgmentStatus
    register_template_globals(templates)
    templates.env.globals["verdict_labels"] = VERDICT_LABELS
    templates.env.globals["verdict_badge_classes"] = VERDICT_BADGE_CLASSES
    templates.env.globals["describe_signal"] = describe_signal
    templates.env.globals["signal_name"] = signal_name
    templates.env.globals["contest_verdict_badge_class"] = contest_verdict_badge_class
    templates.env.globals["judgmentstatus_labels"] = {
        JudgmentStatus.QUEUED.value: "Queue",
        JudgmentStatus.DISPATCHED.value: "Dispatched",
        JudgmentStatus.JUDGING.value: "Judging",
        JudgmentStatus.DONE.value: "Done",
        JudgmentStatus.FAILED.value: "Failed",
        JudgmentStatus.SUPERSEDED.value: "Superseded by other judgment",
    }
    templates.env.globals["TaskType"] = TaskType
    templates.env.globals["judgmentstatus_badge_classes"] = {
        JudgmentStatus.QUEUED.value: "bg-secondary",
        JudgmentStatus.DISPATCHED.value: "bg-info text-dark",
        JudgmentStatus.JUDGING.value: "bg-primary",
        JudgmentStatus.DONE.value: "bg-success",
        JudgmentStatus.FAILED.value: "bg-danger",
        JudgmentStatus.SUPERSEDED.value: "bg-light text-muted",
    }

    def _utc_to_local(utc_iso: str, iana_tz: str) -> str:
        """Convert a UTC ISO 8601 string to local time formatted as 'YYYY-MM-DD HH:MM:SS (iana_tz)'."""
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            dt = datetime.fromisoformat(utc_iso.rstrip("Z")).replace(tzinfo=UTC)
            local_dt = dt.astimezone(ZoneInfo(iana_tz))
            return local_dt.strftime("%Y-%m-%d %H:%M:%S") + f" ({iana_tz})"
        except ValueError:
            return utc_iso
        except ZoneInfoNotFoundError:
            return utc_iso

    templates.env.filters["utc_to_local"] = _utc_to_local
    setup_flash(templates)  # registers get_flashed_messages in the Jinja2 environment
    app.state.templates = templates

    if settings.ENABLE_CLARIFICATION_REAPER:
        poll_interval_seconds = settings.CLARIFICATION_REAPER_INTERVAL_SECONDS
        app.state.clarification_reaper_task = asyncio.create_task(
            run_clarification_reaper(
                app.state.db_session,
                poll_interval_seconds=poll_interval_seconds,
                stop_event=app.state.clarification_reaper_stop,
                logger=logger,
            ),
            name="clarification-reaper",
        )
        logger.info("- Clarification reaper enabled (interval=%ss)", poll_interval_seconds)
    else:
        logger.warning("- Clarification reaper disabled")

    if settings.ENABLE_SESSION_LOCK_REAPER:
        poll_interval_seconds = settings.SESSION_LOCK_REAPER_INTERVAL_SECONDS
        app.state.session_lock_reaper_task = asyncio.create_task(
            run_session_lock_reaper(
                app.state.db_session,
                poll_interval_seconds=poll_interval_seconds,
                stop_event=app.state.session_lock_reaper_stop,
                logger=logger,
            ),
            name="session-lock-reaper",
        )
        logger.info("- Session-lock reaper enabled (interval=%ss)", poll_interval_seconds)
    else:
        logger.warning("- Session-lock reaper disabled")

    if settings.ENABLE_TASK_REAPER:
        poll_interval_seconds = settings.TASK_REAPER_INTERVAL_SECONDS
        app.state.task_reaper_task = asyncio.create_task(
            run_task_reaper(
                app.state.db_session,
                poll_interval_seconds=poll_interval_seconds,
                stop_event=app.state.task_reaper_stop,
                logger=logger,
            ),
            name="task-reaper",
        )
        logger.info("- Task reaper enabled (interval=%ss)", poll_interval_seconds)
    else:
        logger.warning("- Task reaper disabled")

    if settings.SECURITY_EVENTS_RETENTION_DAYS > 0:
        poll_interval_seconds = settings.SECURITY_EVENTS_REAPER_INTERVAL_SECONDS
        app.state.security_events_reaper_task = asyncio.create_task(
            run_security_events_reaper(
                app.state.db_session,
                poll_interval_seconds=poll_interval_seconds,
                retention_days=settings.SECURITY_EVENTS_RETENTION_DAYS,
                modules=["web"],
                stop_event=app.state.security_events_reaper_stop,
                logger=logger,
            ),
            name="security-events-reaper",
        )
        logger.info(
            "- Security-events reaper enabled (interval=%ss, retention=%sd)",
            poll_interval_seconds,
            settings.SECURITY_EVENTS_RETENTION_DAYS,
        )
    else:
        logger.warning("- Security-events reaper disabled (retention=0)")

    app.state.judge_diagnostics_reaper_task = start_judge_diagnostics_reaper(
        app.state.db_session,
        poll_interval_seconds=settings.JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS,
        retention_days=settings.JUDGE_DIAGNOSTICS_RETENTION_DAYS,
        domains=[RetentionDomain.CONTEST, RetentionDomain.SOLUTION_TEST],
        stop_event=app.state.judge_diagnostics_reaper_stop,
        logger=logger,
        valkey=app.state.valkey_runtime,
    )

    # A crashed import leaves artifacts a journal describes; resolve those now
    # rather than waiting for the next import to happen to notice them.
    # Best-effort: the same reconciliation runs before every import, so a failure
    # here delays cleanup rather than losing it, and must not stop the app booting.
    try:
        async with app.state.db_session() as reconcile_session:
            resolved = await reconcile_import_journals(
                reconcile_session,
                domain="contest",
                testcase_dir=settings.PROBLEM_TESTCASE_DIR,
                statement_dir=settings.PROBLEM_STATEMENT_DIR,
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
            worker_class=WorkerClass.WEB,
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
        WorkerClass.WEB.value,
        app.state.worker_id,
        settings.WORKER_PRESENCE_INTERVAL_SECONDS,
        settings.WORKER_PRESENCE_TTL_SECONDS,
    )

    # logger.debug("| Registered routes |".center(80, "-"))
    # for route in app.routes:
    #     if hasattr(route, "methods") and hasattr(route, "path"):
    #         methods = ", ".join(sorted(getattr(route, "methods", set()) or set()))
    #         path = str(getattr(route, "path", ""))
    #         name = str(getattr(route, "name", "") or "")
    #         logger.debug("  %-7s %-60s %s", methods, path, name)

    logger.info("| Contest running |".center(80, "-"))

    fix_reconciler_stop = asyncio.Event()
    fix_reconciler = asyncio.create_task(
        run_judging_fix_reconciler(app.state.db_session, fix_reconciler_stop, logger), name="judging-fix-reconciler"
    )
    try:
        yield
    finally:
        fix_reconciler_stop.set()
        await fix_reconciler

    logger.info("*" * 80)
    reaper_task = app.state.clarification_reaper_task
    if reaper_task is not None:
        app.state.clarification_reaper_stop.set()
        await reaper_task
        logger.info("Clarification reaper stopped")

    session_lock_reaper_task = app.state.session_lock_reaper_task
    if session_lock_reaper_task is not None:
        app.state.session_lock_reaper_stop.set()
        await session_lock_reaper_task
        logger.info("Session-lock reaper stopped")

    task_reaper_task = app.state.task_reaper_task
    if task_reaper_task is not None:
        app.state.task_reaper_stop.set()
        await task_reaper_task
        logger.info("Task reaper stopped")

    security_events_reaper_task = app.state.security_events_reaper_task
    if security_events_reaper_task is not None:
        app.state.security_events_reaper_stop.set()
        await security_events_reaper_task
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
            worker_class=WorkerClass.WEB,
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
    logger.info("Contest stopped")
    logger.info("*" * 80)


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(enforce_web_default_auth)],
)
register_error_handlers(app)

app.add_middleware(
    SecurityHeadersMiddleware,
    settings=SecurityHeaderSettings(
        enabled=settings.SECURITY_HEADERS_ENABLED,
        csp_report_only=settings.CSP_REPORT_ONLY,
        hsts_enabled=settings.COOKIE_SECURE or settings.ENVIRONMENT == Environment.PRODUCTION,
    ),
)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.JWT_SECRET_KEY,
    https_only=settings.COOKIE_SECURE,
)
app.add_middleware(AuthTokenRefreshMiddleware)
app.add_middleware(
    MultipartFileSizeLimitMiddleware,
    rules=(
        MultipartFileSizeRule(
            path_pattern=r"^/user/[^/]+/photo$",
            max_file_size=settings.IMAGE_MAX_FILE_SIZE,
            label="Photo",
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/user/[^/]+/audio$",
            max_file_size=settings.AUDIO_MAX_FILE_SIZE,
            label="Audio",
        ),
        # Refuse an oversized package while its body streams, so the route never
        # spools bytes it is going to reject anyway.
        MultipartFileSizeRule(
            path_pattern=r"^/c/[^/]+/admin/problems/import$",
            max_file_size=MAX_UPLOAD_BYTES,
            label="Problem package",
            field_names=frozenset({"zip_file"}),
        ),
        *REFERENCE_UPLOAD_RULES,
    ),
)

app.mount("/static/js", RevalidatedStaticFiles(directory=_WEB_DIR / "static" / "js"), name="static_js")
app.mount(
    "/static/shared-js",
    RevalidatedStaticFiles(directory=_SHARED_DIR / "static" / "js"),
    name="static_shared_js",
)
app.mount("/static/css", RevalidatedStaticFiles(directory=_WEB_DIR / "static" / "css"), name="static_css")
app.mount(
    "/static/shared-css",
    RevalidatedStaticFiles(directory=_SHARED_DIR / "static" / "css"),
    name="static_shared_css",
)
app.mount(
    "/static/shared-img",
    StaticFiles(directory=_SHARED_DIR / "static" / "img"),
    name="static_shared_img",
)
app.mount("/static/img", StaticFiles(directory=_WEB_DIR / "static" / "img"), name="static_img")
app.mount("/static/vendor", StaticFiles(directory=_SHARED_DIR / "static" / "vendor"), name="static_vendor")
app.mount("/static/webfonts", StaticFiles(directory=_SHARED_DIR / "static" / "webfonts"), name="static_webfonts")

# ###################################################################
# Main routes
app.include_router(assets_router)
app.include_router(login_logout_router)
app.include_router(root_router)
app.include_router(problem_set_router)
app.include_router(announcements_router)
app.include_router(health_router)
app.include_router(session_router)

# ###################################################################
# Dashboard routes
app.include_router(uberadmin_dashboard_router)
app.include_router(uberadmin_email_templates_router)
app.include_router(uberadmin_problem_templates_router)
app.include_router(uberadmin_announcements_router)
app.include_router(uberadmin_contest_backup_router)
app.include_router(uberadmin_contest_removal_router)
app.include_router(uberadmin_security_router)
app.include_router(uberadmin_lockouts_router)
app.include_router(uberadmin_users_router)
app.include_router(generaluser_dashboard_router)

# ###################################################################
# Contest routes
app.include_router(contest_score_router)
app.include_router(contest_problems_router)
app.include_router(contest_clarifications_router)
app.include_router(contest_clarifications_submit_router)
app.include_router(contest_clarifications_judge_router)
app.include_router(contest_clarifications_admin_router)
app.include_router(contest_failure_recovery_router)
app.include_router(contest_failure_recovery_batches_router)
app.include_router(contest_submissions_listing_router)
app.include_router(contest_submissions_actions_router)
app.include_router(contest_submissions_events_router)
app.include_router(contest_live_feed_router)
app.include_router(contest_submissions_router)
app.include_router(contest_submissions_review_router)
app.include_router(contest_submissions_files_router)
app.include_router(contest_submissions_diagnostics_router)
app.include_router(contest_submissions_checker_router)
app.include_router(contest_tasks_router)
app.include_router(contest_tasks_staff_router)
app.include_router(contest_tasks_source_router)
app.include_router(contest_team_status_router)
app.include_router(contest_reports_router)
app.include_router(contest_solution_tests_router)
app.include_router(contest_admin_problem_new_router)
app.include_router(contest_admin_problem_router)
app.include_router(contest_admin_problem_edit_router)
app.include_router(contest_admin_problem_judgment_tc_router)
app.include_router(contest_admin_problem_judgment_reference_router)
app.include_router(contest_admin_problem_judgment_pages_router)
app.include_router(contest_admin_problem_validator_router)
app.include_router(contest_admin_problem_checker_router)
app.include_router(contest_admin_problem_limits_router)
app.include_router(contest_admin_problem_categories_router)
app.include_router(contest_admin_problem_io_router)
app.include_router(contest_admin_problem_tc_router)
app.include_router(contest_admin_problem_tc_pages_router)
app.include_router(contest_admin_problem_interactions_router)
app.include_router(contest_admin_user_router)
app.include_router(contest_admin_user_batch_router)
app.include_router(contest_admin_user_edit_router)
app.include_router(contest_admin_user_session_router)
app.include_router(contest_admin_router)
app.include_router(contest_admin_animator_router)
app.include_router(contest_admin_metadata_router)
app.include_router(contest_admin_reports_router)
app.include_router(contest_admin_export_router)
app.include_router(contest_admin_booklet_router)
app.include_router(profile_router)
app.include_router(user_media_router)


def main() -> None:
    configure_logging(logging_level=settings.resolved_log_level)
    reload_enabled = settings.ENVIRONMENT == Environment.DEVELOPMENT
    uvicorn.run(
        "web.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=reload_enabled,
        reload_dirs=["web", "shared"] if reload_enabled else None,
        proxy_headers=True,
        forwarded_allow_ips=settings.FORWARDED_ALLOW_IPS,
        log_config=None,
        log_level="warning",
        timeout_graceful_shutdown=2,
    )


if __name__ == "__main__":
    main()
