import asyncio
import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from routers.generic import install_error_handler
from contextlib import asynccontextmanager
from sqlalchemy import text
import uvicorn
import context
import logsys
import logging
from middleware import RequestContextMiddleware
from bodylimit import BodySizeLimitMiddleware


logger = logging.getLogger(__name__)


def _cors_origins() -> list:
    """Browser origins allowed to call the API with credentials.

    CORS_ORIGINS, comma-separated. The default no longer includes
    http://localhost:3000 (GW-14): with credentials allowed, any page served
    from a developer's localhost could call production as the signed-in user.
    A development deployment sets CORS_ORIGINS to include it.
    """
    raw = os.getenv("CORS_ORIGINS", "https://wisefood.gr,https://dev.wisefood.gr")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


origins = _cors_origins()

# Configuration context
def _env_port(name: str, default: int) -> int:
    """A port from the environment, tolerating Kubernetes' service links.

    Kubernetes injects Docker-link-style variables for every service in the
    namespace, so a service called `redis` sets `REDIS_PORT` to
    `tcp://10.105.85.77:6379` — and `int()` on that raises at import time,
    before anything has a chance to log why. The API deployment happens to set
    `REDIS_PORT` explicitly and so never saw it; the retention CronJob does not,
    and died on every run for two days with a traceback that named the wrong
    thing.

    The port is the last colon-separated field either way, so take that. A
    value that is neither a number nor a URL falls back to the default rather
    than taking the process down: a bad port is a degraded cache, and a cache
    is not worth refusing to start over.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    candidate = raw.rsplit(":", 1)[-1]
    try:
        return int(candidate)
    except ValueError:
        logging.getLogger(__name__).warning(
            "%s=%r is not a port; using %d", name, raw, default
        )
        return default


class Config:
    def __init__(self):
        self.settings = {}

    def setup(self):
        # Read environment variables and store them in the settings dictionary
        self.settings["HOST"] = os.getenv("HOST", "127.0.0.1")
        self.settings["PORT"] = _env_port("PORT", 8000)
        self.settings["DEBUG"] = os.getenv("DEBUG", "true").lower() == "true"
        # Interactive docs and the OpenAPI schema (/docs, /redoc,
        # /openapi.json). Off unless asked for: in production they hand an
        # attacker the full map of every admin and internal route (GW-14).
        self.settings["API_DOCS_ENABLED"] = (
            os.getenv("API_DOCS_ENABLED", "false").lower() == "true"
        )
        self.settings["CONTEXT_PATH"] = os.getenv("CONTEXT_PATH", "")
        self.settings["APP_EXT_DOMAIN"] = os.getenv("APP_EXT_DOMAIN", "http://wisefood.gr")
        self.settings["ELASTIC_HOST"] = os.getenv(
            "ELASTIC_HOST", "http://elasticsearch:9200"
        )
        self.settings["ES_DIM"] = int(os.getenv("ES_DIM", 384))
        self.settings["FOODSCHOLAR_URL"] = os.getenv("FOODSCHOLAR_URL", "http://foodscholar:8001")
        self.settings["RECIPEWRANGLER_URL"] = os.getenv("RECIPEWRANGLER_URL", "http://recipewrangler:8001")
        self.settings["FOODCHAT_URL"] = os.getenv("FOODCHAT_URL", "http://foodchat:8000")
        self.settings["LANGFUSE_BASE_URL"] = os.getenv("LANGFUSE_BASE_URL", "http://langfuse-web.langfuse.svc.cluster.local:3000")
        self.settings["LANGFUSE_PUBLIC_KEY"] = os.getenv("LANGFUSE_PUBLIC_KEY", "")
        self.settings["LANGFUSE_SECRET_KEY"] = os.getenv("LANGFUSE_SECRET_KEY", "")
        self.settings["MINIO_ENDPOINT"] = os.getenv(
            "MINIO_ENDPOINT", "http://minio:9000"
        )
        self.settings["MINIO_ROOT"] = os.getenv("MINIO_ROOT", "root")
        self.settings["MINIO_ROOT_PASSWORD"] = os.getenv(
            "MINIO_ROOT_PASSWORD", "minioadmin"
        )
        self.settings["MINIO_EXT_URL_CONSOLE"] = os.getenv(
            "MINIO_EXT_URL_CONSOLE", "https://s3.wisefood.gr/console"
        )
        self.settings["MINIO_EXT_URL_API"] = os.getenv(
            "MINIO_EXT_URL_API", "https://s3.wisefood.gr"
        )
        self.settings["MINIO_BUCKET"] = os.getenv("MINIO_BUCKET", "system")
        self.settings["KEYCLOAK_URL"] = os.getenv(
            "KEYCLOAK_URL", "http://keycloak:8080"
        )
        self.settings["KEYCLOAK_EXT_URL"] = os.getenv(
            "KEYCLOAK_EXT_URL", "https://auth.wisefood.gr"
        )
        self.settings["KEYCLOAK_ISSUER_URL"] = os.getenv(
            "KEYCLOAK_ISSUER_URL", "https://auth.wisefood.gr/realms/master"
        )
        self.settings["KEYCLOAK_REALM"] = os.getenv("KEYCLOAK_REALM", "master")
        self.settings["KEYCLOAK_CLIENT_ID"] = os.getenv(
            "KEYCLOAK_CLIENT_ID", "wisefood-api"
        )
        self.settings["KEYCLOAK_CLIENT_SECRET"] = os.getenv(
            "KEYCLOAK_CLIENT_SECRET", "secret"
        )
        self.settings["KEYCLOAK_POOL_SIZE"] = int(os.getenv("KEYCLOAK_POOL_SIZE", 5))
        # Per-call timeout for every Keycloak request (python-keycloak's own
        # default is 60 s). Every call runs off the event loop now, but a slow
        # Keycloak still holds a threadpool slot for this long.
        self.settings["KEYCLOAK_TIMEOUT_SECONDS"] = int(
            os.getenv("KEYCLOAK_TIMEOUT_SECONDS", 10)
        )
        # TLS verification towards Keycloak. The in-cluster URL is plain HTTP,
        # where this changes nothing; set false only for a test Keycloak with a
        # self-signed certificate.
        self.settings["KEYCLOAK_VERIFY_TLS"] = (
            os.getenv("KEYCLOAK_VERIFY_TLS", "true").lower() == "true"
        )
        self.settings["KEYCLOAK_AUDIENCES"] = [
            aud.strip()
            for aud in os.getenv(
                "KEYCLOAK_AUDIENCES", "master-realm,account"
            ).split(",")
            if aud.strip()
        ]
        # Clients whose CLIENT roles count as WiseFood roles, on top of realm
        # roles. Defaults to this API's own client; roles another application
        # in the realm defines never count.
        self.settings["KEYCLOAK_ROLE_CLIENTS"] = [
            client.strip()
            for client in os.getenv(
                "KEYCLOAK_ROLE_CLIENTS", self.settings["KEYCLOAK_CLIENT_ID"]
            ).split(",")
            if client.strip()
        ]
        # Clients a token may have been issued to (its `azp`). The realm is
        # shared with other applications; a token minted for one of them is not
        # a WiseFood token even though it carries the `account` audience. Set
        # to an empty string to switch the check off.
        self.settings["KEYCLOAK_ALLOWED_AZP"] = [
            client.strip()
            for client in os.getenv(
                "KEYCLOAK_ALLOWED_AZP",
                "wisefood-ui,wisefood-api,foodchat,foodscholar,recipewrangler",
            ).split(",")
            if client.strip()
        ]
        # Platform services that may log in through POST /system/mtm. Each one
        # must still prove its own client secret to Keycloak first.
        self.settings["MTM_TRUSTED_CLIENTS"] = [
            client.strip()
            for client in os.getenv(
                "MTM_TRUSTED_CLIENTS", "foodchat,foodscholar,recipewrangler,wisefood-api"
            ).split(",")
            if client.strip()
        ]
        # Ephemeral guest access. Guests are real Keycloak users prefixed
        # 'guest-' carrying the 'guest' realm role and an expiry attribute;
        # the reaper deletes them (and their household) after GUEST_TTL_SECONDS.
        self.settings["GUEST_ENABLED"] = (
            os.getenv("GUEST_ENABLED", "true").lower() == "true"
        )
        self.settings["GUEST_TTL_SECONDS"] = int(
            os.getenv("GUEST_TTL_SECONDS", 24 * 3600)
        )
        self.settings["GUEST_MAX_ACTIVE"] = int(os.getenv("GUEST_MAX_ACTIVE", 200))
        # Synthetic, never-delivered address domain for guest accounts —
        # the realm requires an email on every user.
        self.settings["GUEST_EMAIL_DOMAIN"] = os.getenv(
            "GUEST_EMAIL_DOMAIN", "guests.wisefood.gr"
        )
        # A claimed guest must verify its email before it can sign in again
        # (Keycloak's VERIFY_EMAIL required action). Off only for a realm
        # without working mail.
        self.settings["GUEST_CLAIM_REQUIRE_EMAIL_VERIFICATION"] = (
            os.getenv("GUEST_CLAIM_REQUIRE_EMAIL_VERIFICATION", "true").lower() == "true"
        )
        self.settings["GUEST_REAPER_INTERVAL_SECONDS"] = int(
            os.getenv("GUEST_REAPER_INTERVAL_SECONDS", 600)
        )
        # Outgoing mail. Unset SMTP_HOST disables sending entirely rather than
        # failing at send time: a deployment without a mail server should
        # refuse the feature up front, not accept a request and lose it.
        # Keycloak's own SMTP is configured separately and is unrelated —
        # it sends verification and reset mail, this sends product mail.
        self.settings["SMTP_HOST"] = os.getenv("SMTP_HOST", "").strip()
        self.settings["SMTP_PORT"] = _env_port("SMTP_PORT", 587)
        self.settings["SMTP_USERNAME"] = os.getenv("SMTP_USERNAME", "").strip()
        self.settings["SMTP_PASSWORD"] = os.getenv("SMTP_PASSWORD", "")
        # STARTTLS on the submission port is the norm; implicit TLS (465) and
        # an unencrypted local relay are both reachable by setting these.
        self.settings["SMTP_STARTTLS"] = (
            os.getenv("SMTP_STARTTLS", "true").lower() == "true"
        )
        self.settings["SMTP_SSL"] = os.getenv("SMTP_SSL", "false").lower() == "true"
        self.settings["SMTP_FROM"] = (
            os.getenv("SMTP_FROM", "").strip()
            or os.getenv("SMTP_USERNAME", "").strip()
        )
        self.settings["SMTP_FROM_NAME"] = os.getenv("SMTP_FROM_NAME", "WiseFood")
        self.settings["SMTP_TIMEOUT_SECONDS"] = int(
            os.getenv("SMTP_TIMEOUT_SECONDS", 20)
        )
        # How many mails one account may send per day. Sharing to somebody
        # else is a send from our domain on their say-so, which is a spam
        # relay if it is unbounded.
        self.settings["MAIL_DAILY_LIMIT"] = int(os.getenv("MAIL_DAILY_LIMIT", 20))
        # The same per client address, and for the platform as a whole: what
        # any number of accounts together can make our domain send in a day.
        self.settings["MAIL_IP_DAILY_LIMIT"] = int(os.getenv("MAIL_IP_DAILY_LIMIT", 40))
        self.settings["MAIL_GLOBAL_DAILY_LIMIT"] = int(
            os.getenv("MAIL_GLOBAL_DAILY_LIMIT", 1000)
        )
        # Who experimental reminders go to when the console names nobody: the
        # deployment's administrator (config.admin.email in platform-deployment).
        self.settings["ADMIN_EMAIL"] = os.getenv("ADMIN_EMAIL", "").strip()
        # --- Inactivity reminders ----------------------------------------
        # The deployment's kill switch for the reminder scheduler. Whether
        # and how reminders are sent is decided at runtime from the console
        # (Platform Operations); this only stops the loop from running at all.
        self.settings["NOTIFICATIONS_ENABLED"] = (
            os.getenv("NOTIFICATIONS_ENABLED", "true").lower() == "true"
        )
        # How often the loop wakes to check whether today's cycle is due.
        self.settings["NOTIFICATIONS_TICK_SECONDS"] = int(
            os.getenv("NOTIFICATIONS_TICK_SECONDS", 300)
        )
        # Pause between two reminders in one cycle, so a backlog does not
        # reach the mail server as a burst.
        self.settings["NOTIFICATIONS_SEND_INTERVAL_SECONDS"] = float(
            os.getenv("NOTIFICATIONS_SEND_INTERVAL_SECONDS", 0.5)
        )
        # At most one "last seen" write per account per this many seconds per
        # worker. A reminder is measured in days; ten minutes is precise enough.
        self.settings["ACTIVITY_TOUCH_SECONDS"] = int(
            os.getenv("ACTIVITY_TOUCH_SECONDS", 600)
        )
        self.settings["CACHE_ENABLED"] = (
            os.getenv("CACHE_ENABLED", "false").lower() == "true"
        )
        # How long a cached household or member may be served before it is
        # read again. Writes drop the entry themselves; this is the bound on
        # the damage if one is ever missed, which used to be "forever".
        self.settings["ENTITY_CACHE_TTL_SECONDS"] = int(
            os.getenv("ENTITY_CACHE_TTL_SECONDS", 600)
        )
        self.settings["REDIS_HOST"] = os.getenv("REDIS_HOST", "redis")
        self.settings["REDIS_PORT"] = _env_port("REDIS_PORT", 6379)
        # Redis is called from request paths (budgets, rate limits, caches);
        # without these a blackholed Redis held each call for the OS timeout.
        self.settings["REDIS_SOCKET_TIMEOUT"] = float(
            os.getenv("REDIS_SOCKET_TIMEOUT", 1.0)
        )
        self.settings["REDIS_CONNECT_TIMEOUT"] = float(
            os.getenv("REDIS_CONNECT_TIMEOUT", 1.0)
        )
        self.settings["IMAGE_CACHE_REDIS_DB"] = int(
            os.getenv("IMAGE_CACHE_REDIS_DB", 3)
        )
        self.settings["IMAGE_CACHE_MAX_ITEMS"] = int(
            os.getenv("IMAGE_CACHE_MAX_ITEMS", 300)
        )
        self.settings["IMAGE_CACHE_MAX_BYTES"] = int(
            os.getenv("IMAGE_CACHE_MAX_BYTES", 2 * 1024 * 1024)
        )
        self.settings["IMAGE_CACHE_TTL_SECONDS"] = int(
            os.getenv("IMAGE_CACHE_TTL_SECONDS", 7 * 24 * 3600)
        )
        self.settings["POSTGRES_HOST"] = os.getenv("POSTGRES_HOST", "localhost")
        self.settings["POSTGRES_PORT"] = _env_port("POSTGRES_PORT", 5432)
        self.settings["POSTGRES_USER"] = os.getenv("POSTGRES_USER", "postgres")
        self.settings["POSTGRES_PASSWORD"] = os.getenv("POSTGRES_PASSWORD", "postgres")
        self.settings["POSTGRES_DB"] = os.getenv("POSTGRES_DB", "wisefood")
        self.settings["POSTGRES_POOL_SIZE"] = int(os.getenv("POSTGRES_POOL_SIZE", 10))
        self.settings["POSTGRES_MAX_OVERFLOW"] = int(
            os.getenv("POSTGRES_MAX_OVERFLOW", 20)
        )
        # --- Observability / analytics -----------------------------------
        # `text` (default) keeps the human-readable stdout this service has
        # always produced; `json` emits one object per line and, unlike the text
        # formatter, preserves the `extra={...}` fields the code already passes.
        self.settings["LOG_FORMAT"] = os.getenv("LOG_FORMAT", "text").strip().lower()
        # The platform-wide analytics switch. Off means: no activity events are
        # recorded, the ingest endpoints accept and discard, and the console's
        # usage pages report that collection is disabled. Nothing else changes —
        # correlation ids and structured logs are not analytics and stay on.
        self.settings["ANALYTICS_ENABLED"] = (
            os.getenv("ANALYTICS_ENABLED", "false").lower() == "true"
        )
        # One INFO line per completed request, in addition to uvicorn's access
        # log, carrying the route, status, duration and caller. Off by default:
        # it doubles log volume, and it is only useful where logs are collected.
        self.settings["REQUEST_LOG_ENABLED"] = (
            os.getenv("REQUEST_LOG_ENABLED", "false").lower() == "true"
        )


# Configure application settings
config = Config()
config.setup()

# Configure logging
logsys.configure()


async def _guest_reaper_loop():
    """Periodically delete expired guest accounts and their data."""
    import guests

    interval = config.settings["GUEST_REAPER_INTERVAL_SECONDS"]
    while True:
        try:
            reaped = await guests.reap_expired_guests()
            if reaped:
                logger.info("Guest reaper: removed %d expired guest(s)", reaped)
        except Exception:
            logger.warning("Guest reaper iteration failed", exc_info=True)
        await asyncio.sleep(interval)


async def _notifications_loop():
    """Wake every few minutes; run the day's reminder cycle when it is due.

    Every replica and worker runs this. Only one of them sends: the day's run
    is claimed with a unique row before anything is read, and each reminder
    is claimed again before it is sent. See notifications/reminders.py.
    """
    from notifications import reminders

    interval = config.settings["NOTIFICATIONS_TICK_SECONDS"]
    # Spread the replicas out a little so they do not all query at once.
    await asyncio.sleep(min(30, interval))
    while True:
        try:
            result = await reminders.scheduler_tick()
            if result:
                logger.info(
                    "Inactivity reminders: %s cycle sent %d, failed %d, %d due",
                    result.get("mode"), result.get("sent", 0),
                    result.get("failed", 0), result.get("due", 0),
                )
        except Exception:
            logger.warning("Inactivity reminder tick failed", exc_info=True)
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- STARTUP ---
    logger.info("App startup: warming up DB")
    from backend.postgres import POSTGRES_ASYNC_ENGINE
    eng = POSTGRES_ASYNC_ENGINE()
    async with eng.connect() as conn:
        await conn.execute(text("SELECT 1"))
    logger.info("Database connection OK")

    # The activity recorder owns a background task and a bounded queue. Started
    # here rather than at import so that a module import never spawns a task,
    # and inert unless ANALYTICS_ENABLED — see src/analytics/.
    from analytics import RECORDER, SETTINGS

    RECORDER.start(enabled=config.settings["ANALYTICS_ENABLED"])
    if config.settings["ANALYTICS_ENABLED"]:
        await SETTINGS.refresh_if_stale()

    reaper_task = None
    if config.settings["GUEST_ENABLED"]:
        reaper_task = asyncio.create_task(_guest_reaper_loop())
        logger.info(
            "Guest access enabled (TTL %ss, max %s active) — reaper running",
            config.settings["GUEST_TTL_SECONDS"],
            config.settings["GUEST_MAX_ACTIVE"],
        )

    notifications_task = None
    if config.settings["NOTIFICATIONS_ENABLED"]:
        notifications_task = asyncio.create_task(_notifications_loop())
        logger.info("Inactivity reminder scheduler running (mode is set in the console)")

    # yield control to the application runtime
    yield

    # --- SHUTDOWN ---
    if reaper_task:
        reaper_task.cancel()
    if notifications_task:
        notifications_task.cancel()
    # Drained before the DB pool closes, or the last events die with it.
    await RECORDER.stop()
    logger.info("App shutdown: closing DB connections")
    from backend.postgres import PostgresConnectionSingleton
    await PostgresConnectionSingleton.close()
    logger.info("DB connections closed")

# create FastAPI app
from fastapi import Depends
from pathguard import safe_path_params

_docs = config.settings["API_DOCS_ENABLED"]
api = FastAPI(
    title="WiseFood API",
    version="0.0.1",
    root_path=config.settings["CONTEXT_PATH"],
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
    # Every route: an id containing `?`, `#`, `..`, a stray `/` or a control
    # character is refused before it can reshape an upstream URL (GW-5).
    dependencies=[Depends(safe_path_params)],
)

# Refuse oversized bodies before anything reads them. Added first, so it sits
# innermost: its 413 still passes through CORS (the browser can read it) and
# through the request-context middleware (it carries a request id). Nothing
# outside it reads the body. See bodylimit.py.
api.add_middleware(BodySizeLimitMiddleware)

api.add_middleware(
    CORSMiddleware,
    allow_origins=origins,            # list of allowed origins (or ["*"] for any origin)
    allow_credentials=True,           # set True if you send cookies / Authorization headers
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],              # or list specific headers
    # X-Request-Id is exposed so the browser can read the correlation id off a
    # response and report it with a bug — without this the header arrives but
    # JavaScript cannot see it.
    # Content-Disposition and X-Total-Count are what an export says about
    # itself: the file's name, and how many rows matched beyond the ones sent.
    expose_headers=[
        "Content-Length", "Content-Disposition", "X-Total-Count", context.REQUEST_ID_HEADER,
    ],
)

# Assign a correlation id, resolve who is asking, and populate the
# RecipeWrangler proxy's identity context — once per request, for every route.
#
# RecipeWrangler does no authentication: it trusts this service to have verified
# the token and to say who the caller is. Doing this as middleware rather than
# per-route means a newly added proxied endpoint forwards identity by default
# instead of by someone remembering to.
#
# Resolution here is best-effort and never rejects: authorization remains the
# `Depends(auth(...))` on each route. An absent or unreadable token simply makes
# the downstream call anonymous, which RecipeWrangler handles by hiding creator
# attribution and withdrawn recipes.
#
# Added last, so it sits outermost: every response, CORS preflights included,
# carries the request id, and the id exists before any other layer can log.
api.add_middleware(RequestContextMiddleware)


# Initialize exception handlers
install_error_handler(api)

# Register routers
from routers.households import router as households_router
from routers.household_members import router as household_members_router
from routers.core import router as core_router
from routers.shares import router as shares_router
from routers.foodscholar import router as foodscholar_router
from routers.recipewrangler import router as recipewrangler_router
from routers.foodchat import router as foodchat_router
from routers.meal_plans import router as meal_plans_router
from routers.images import router as images_router
from routers.observability import router as observability_router
from routers.users import router as users_router
from routers.analytics import router as analytics_router
from routers.notifications import router as notifications_router
from routers.research import router as research_router

api.include_router(households_router)
api.include_router(household_members_router)
api.include_router(core_router)
api.include_router(shares_router)
api.include_router(foodscholar_router)
api.include_router(recipewrangler_router)
api.include_router(foodchat_router)
api.include_router(meal_plans_router)
api.include_router(images_router)
api.include_router(observability_router)
api.include_router(users_router)
api.include_router(analytics_router)
api.include_router(notifications_router)
api.include_router(research_router)

if __name__ == "__main__":
    # Run Uvicorn programmatically using the configuration
    uvicorn.run(
        "main:api",
        host=config.settings["HOST"],
        port=config.settings["PORT"],
        reload=config.settings["DEBUG"],
    )
