import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, time, timedelta, timezone
from time import perf_counter
from typing import Callable
from uuid import UUID, uuid4

import asyncpg
import httpx
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .auth import (
    campus_identity,
    current_admin,
    current_eligibility_user,
    current_user,
    rate_limit,
    response_json,
    supabase_request,
)
from .campus_units import DEPARTMENT_PROGRAMS, STAFF_PROGRAM
from .config import Settings, database_ssl_context
from . import floor_plan_detect
from .floor_plans import (
    PLAN_ID,
    PLANS_JSON,
    FloorPlan,
    GrabPoint,
    PlanBody,
    save_plan,
)
from .course_schedule import (
    SYNC_LOCK,
    CourseScheduleSync,
    ensure_course_free,
    publish_courses,
)
from .course_source import (
    CourseSourceError,
    CourseTermUnavailable,
    fetch_courses,
)
from .database import (
    RESERVATION_SELECT,
    audit,
    initialize_connection,
    notify,
    points_for,
    reservation_detail,
    reset_connection,
    transaction,
)
from .models import (
    BatchReject,
    BatchSelection,
    KeyState,
    ProfileUpdate,
    PushDelete,
    PushSubscription,
    Register,
    ReservationCreate,
    ReviewCheck,
    Role,
    RoomAvailabilityChange,
    RoomCreate,
    Status,
    StatusChange,
    UserChange,
    Verify,
    ViolationCreate,
    ViolationResolve,
)
from notification_worker.overdue import RETURN_GRACE_PERIOD
from .notification_email import (
    Card,
    queue_card_email,
    queue_reservation_decision,
)
from .room_closures import (
    ROOM_CLOSURE_LOCK,
    ClosureCreate,
    ClosureRelease,
    ClosureWindow,
    add_year,
    closure_history,
    closure_impact,
    closure_rooms,
    closure_search,
    ensure_room_open,
)
from .rules import (
    TAIPEI,
    ensure_eligible,
    urgent_cutoff,
    validate_booking,
    validate_interval,
    validate_transition,
)


UTC = timezone.utc

# Used by the review filter and the conflict details displayed for each row.
REVIEW_OVERLAP = """o.room_id=r.room_id AND o.id<>r.id
    AND o.status IN ('pending','approved','checked_out')
    AND o.starts_at<r.ends_at AND o.ends_at>r.starts_at"""


async def attach_review_info(conn, items, cutoff):
    """For admins: each pending request gets `urgent` and `conflicts`, the
    approved, in-use or pending bookings of the same room whose times
    overlap it, oldest request first. One query for the whole page."""
    pending = [item for item in items if item["status"] == "pending"]
    for item in pending:
        item["urgent"] = item["starts_at"] < cutoff
        item["conflicts"] = []
    if not pending:
        return
    rows = await conn.fetch(
        f"""SELECT r.id AS for_id,o.id,o.status,p.name AS user_name,
             o.starts_at,o.ends_at,o.created_at,o.purpose,o.attendees
           FROM reservations r
           JOIN reservations o ON {REVIEW_OVERLAP}
           JOIN profiles p ON p.id=o.user_id
           WHERE r.id=ANY($1::uuid[])
           ORDER BY o.created_at,o.id""",
        [item["id"] for item in pending],
    )
    by_id = {item["id"]: item for item in pending}
    for row in rows:
        conflict = dict(row)
        by_id[conflict.pop("for_id")]["conflicts"].append(conflict)


NOTIFICATION_COLUMNS = "id,user_id,reservation_id,title,body,read_at,created_at"
# A notice as the reader gets it. own_reservation: its booking is the
# reader's own (null without one); admins also get notices about others'
# bookings (the overdue-key reminder), which the app opens in 借用管理.
NOTIFICATION_VIEW = (
    "SELECT n.id,n.user_id,n.reservation_id,n.title,n.body,n.read_at,"
    "n.created_at,CASE WHEN n.reservation_id IS NULL THEN NULL"
    " ELSE r.user_id IS NOT DISTINCT FROM n.user_id END AS own_reservation"
    " FROM {source} n LEFT JOIN reservations r ON r.id=n.reservation_id"
)


def create_app(
    settings: Settings | None = None,
    *,
    auth_transport: httpx.AsyncBaseTransport | None = None,
    pool: asyncpg.Pool | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    settings = settings or Settings()
    clock = clock or (lambda: datetime.now(UTC))

    @asynccontextmanager
    async def lifespan(app):
        owned_pool = pool is None
        if pool is None and settings.database_url:
            app.state.pool = await asyncpg.create_pool(
                dsn=settings.database_url,
                min_size=settings.pool_min_size,
                max_size=settings.pool_max_size,
                ssl=database_ssl_context(settings),
                command_timeout=2,
                server_settings={
                    "search_path": "public",
                    "statement_timeout": "1800",
                },
                init=initialize_connection,
                reset=reset_connection,
            )
        if settings.environment == "production" and app.state.pool:
            async with app.state.pool.acquire() as conn:
                privileged = await conn.fetchval(
                    "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=session_user"
                )
                if privileged:
                    if owned_pool:
                        await app.state.pool.close()
                    raise RuntimeError(
                        "Production database login must not be superuser or bypass RLS"
                    )
        app.state.http_client = httpx.AsyncClient(
            transport=auth_transport,
            timeout=1.5,
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=100, max_keepalive_connections=20
            ),
        )
        tasks = []
        if settings.enable_notification_worker and app.state.pool:
            from notification_worker.expired import run_expiry
            from notification_worker.overdue import run_overdue_reminders

            tasks.append(
                asyncio.create_task(
                    run_overdue_reminders(app.state.pool, clock=clock)
                )
            )
            tasks.append(
                asyncio.create_task(
                    run_expiry(app.state.pool, settings, clock=clock)
                )
            )
        if (
            settings.push_dispatch_enabled
            and settings.enable_notification_worker
            and app.state.pool
        ):
            from notification_worker.worker import run_worker

            tasks.append(
                asyncio.create_task(
                    run_worker(
                        app.state.pool,
                        settings.supabase_url.rstrip("/")
                        + "/functions/v1/dispatch-push",
                        settings.dispatch_secret,
                        settings.supabase_service_key,
                        clock=clock,
                    )
                )
            )
        if (
            settings.enable_notification_worker
            and settings.resend_api_key
            and settings.resend_from_email
            and app.state.pool
        ):
            from notification_worker.email import run_email_worker

            tasks.append(
                asyncio.create_task(
                    run_email_worker(
                        app.state.pool, settings.resend_api_key, clock=clock
                    )
                )
            )
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            await app.state.http_client.aclose()
            if owned_pool and app.state.pool:
                await app.state.pool.close()

    app = FastAPI(
        title="海大教室借用平台",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.environment != "production" else None,
        redoc_url=None,
    )
    app.state.settings, app.state.pool, app.state.clock = settings, pool, clock
    # Squared-up photos being traced, for "click to grab a room".
    app.state.plan_photos = OrderedDict()
    app.state.plan_lines = OrderedDict()
    app.state.detect_slots = asyncio.Semaphore(2)
    app.state.rate_cleanup_at = clock()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.frontend_origin],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        started_at = perf_counter()
        local_health = (
            request.url.path == "/api/health"
            and request.client
            and request.client.host in {"127.0.0.1", "::1"}
        )
        if (
            settings.environment == "production"
            and request.url.scheme != "https"
            and not local_health
        ):
            response = JSONResponse(
                {"detail": "請使用 HTTPS 連線"}, status_code=400
            )
        elif app.state.pool is None and request.url.path not in {
            "/api/config",
            "/api/health",
            "/api/docs",
            "/openapi.json",
            "/api/auth/login",
        }:
            response = JSONResponse(
                {"detail": "資料庫服務尚未設定"}, status_code=503
            )
        else:
            response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Private by default; a public image (plan line art) sets its own.
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        if settings.environment == "production":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
        if request.url.path.startswith("/api/"):
            response.headers["Server-Timing"] = (
                f"app;dur={(perf_counter() - started_at) * 1000:.2f}"
            )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request, exc):
        # Do not echo user input: validation errors can otherwise include passwords.
        fields = ", ".join(
            ".".join(str(part) for part in err["loc"] if part != "body")
            for err in exc.errors()
        )
        return JSONResponse(
            {"detail": f"輸入格式有誤，請檢查：{fields}"}, status_code=422
        )

    @app.exception_handler(asyncpg.ExclusionViolationError)
    async def overlap_handler(request, exc):
        return JSONResponse(
            {"detail": "此教室時段已被核准借用"}, status_code=409
        )

    @app.exception_handler(asyncpg.UniqueViolationError)
    async def duplicate_handler(request, exc):
        return JSONResponse(
            {"detail": "資料已存在，請重新確認"}, status_code=409
        )

    @app.exception_handler(asyncpg.PostgresError)
    async def database_handler(request, exc):
        code = (
            409
            if isinstance(
                exc,
                (asyncpg.LockNotAvailableError, asyncpg.DeadlockDetectedError),
            )
            else 503
        )
        return JSONResponse(
            {
                "detail": "資料正在更新，請稍後重試"
                if code == 409
                else "資料庫暫時無法使用，請稍後重試"
            },
            status_code=code,
        )

    @app.exception_handler(asyncio.TimeoutError)
    async def timeout_handler(request, exc):
        return JSONResponse({"detail": "服務忙碌，請稍後重試"}, status_code=503)

    @app.get("/api/health")
    async def health():
        if not app.state.pool:
            raise HTTPException(503, "資料庫尚未連線")
        async with app.state.pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        return {"status": "ok"}

    @app.get("/api/config")
    async def config():
        return {
            "supabase_url": settings.supabase_url,
            "supabase_publishable_key": settings.supabase_publishable_key,
            "vapid_public_key": settings.vapid_public_key,
            "demo_data": settings.demo_data,
            "return_grace_minutes": RETURN_GRACE_PERIOD // timedelta(minutes=1),
            "department_programs": DEPARTMENT_PROGRAMS,
            "staff_program": STAFF_PROGRAM,
        }

    @app.get("/api/auth/identity")
    async def identity(identity=Depends(campus_identity)):
        async with app.state.pool.acquire() as conn:
            profile = await conn.fetchrow(
                "SELECT * FROM profiles WHERE id=$1", identity["id"]
            )
        if profile and profile["email"] != identity["email"]:
            raise HTTPException(403, "校園帳號資料不符，請洽管理員")
        return {
            "email": identity["email"],
            "onboarding_required": profile is None,
            "profile": dict(profile) if profile else None,
        }

    @app.post("/api/auth/register", status_code=201)
    async def register(
        data: Register, request: Request, identity=Depends(campus_identity)
    ):
        await rate_limit(request, identity["email"])
        async with transaction(app.state.pool) as conn:
            # A new identity has no profile row to lock yet; serialize its safe retries.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                "ntou:onboarding:" + str(identity["id"]),
            )
            profile = await conn.fetchrow(
                "SELECT * FROM profiles WHERE id=$1 FOR UPDATE", identity["id"]
            )
            if profile:
                if profile["email"] != identity["email"]:
                    raise HTTPException(403, "校園帳號資料不符，請洽管理員")
                return dict(profile)
            affiliation = data.affiliation
            result = await conn.fetchrow(
                """INSERT INTO profiles(
                       id,name,email,phone,department,institutional_id,
                       verified,created_at,study_program,study_year,class_name
                   )
                   VALUES($1,$2,$3,$4,$5,$6,true,$7,$8,$9,$10) RETURNING *""",
                identity["id"],
                data.name,
                identity["email"],
                data.phone,
                affiliation.department if affiliation else data.department,
                data.institutional_id,
                clock(),
                affiliation.program if affiliation else None,
                affiliation.year if affiliation else None,
                affiliation.class_name if affiliation else None,
            )
            await audit(
                conn,
                identity["id"],
                "register",
                clock(),
                target_user_id=identity["id"],
            )
        return dict(result)

    @app.post("/api/auth/login")
    async def login():
        raise HTTPException(403, "請使用學校 Google 帳號登入")

    @app.get("/api/me")
    async def me(user=Depends(current_user)):
        return user["profile"]

    @app.patch("/api/me")
    async def update_me(data: ProfileUpdate, user=Depends(current_user)):
        profile = user["profile"]
        affiliation = data.affiliation
        async with transaction(app.state.pool) as conn:
            result = await conn.fetchrow(
                """UPDATE profiles
                   SET name=COALESCE($2,name), phone=COALESCE($3,phone),
                       department=COALESCE($5,department),
                       study_program=CASE WHEN $5::text IS NULL THEN study_program ELSE $6 END,
                       study_year=CASE WHEN $5::text IS NULL THEN study_year ELSE $7 END,
                       class_name=CASE WHEN $5::text IS NULL THEN class_name ELSE $8 END
                   WHERE id=$1 AND email=$4 RETURNING *""",
                profile["id"],
                data.name,
                data.phone,
                profile["email"],
                affiliation.department if affiliation else None,
                affiliation.program if affiliation else None,
                affiliation.year if affiliation else None,
                affiliation.class_name if affiliation else None,
            )
            if not result:
                raise HTTPException(403, "帳號資料已變更，請重新確認")
            await audit(
                conn,
                profile["id"],
                "update_profile",
                clock(),
                target_user_id=profile["id"],
            )
        return dict(result)

    @app.post("/api/me/verify")
    async def verify(data: Verify, user=Depends(current_user)):
        profile = user["profile"]
        async with transaction(app.state.pool) as conn:
            profile = await conn.fetchrow(
                "SELECT * FROM profiles WHERE id=$1 FOR UPDATE", profile["id"]
            )
            if not profile:
                raise HTTPException(403, "帳號已移除，請洽管理員")
            if data.institutional_id != profile["institutional_id"]:
                raise HTTPException(403, "證號與本人資料不符")
            result = await conn.fetchrow(
                "UPDATE profiles SET verified=true WHERE id=$1 RETURNING *",
                profile["id"],
            )
            await audit(
                conn,
                profile["id"],
                "verify_identity",
                clock(),
                target_user_id=profile["id"],
            )
        return dict(result)

    @app.get("/api/me/eligibility")
    async def eligibility(user=Depends(current_eligibility_user)):
        profile = user["profile"]
        points = user["violation_points"]
        eligible = (
            profile["verified"] and not profile["suspended"] and points < 3
        )
        reason = (
            "可提出借用申請"
            if eligible
            else (
                "請先完成校園身分驗證"
                if not profile["verified"]
                else "帳號停權或違規點數達上限"
            )
        )
        return {
            "eligible": eligible,
            "verified": profile["verified"],
            "suspended": profile["suspended"],
            "violation_points": points,
            "reason": reason,
        }

    async def signed_url(request, object_path, seconds=300):
        """A short-lived link to a private Storage object, or None."""
        base = settings.supabase_url.rstrip("/")
        with suppress(HTTPException):
            response = await supabase_request(
                request,
                "POST",
                f"/storage/v1/object/sign/{object_path}",
                service=True,
                json={"expiresIn": seconds},
            )
            if response.status_code == 200:
                body = response_json(response)
                signed = body.get("signedURL") or body.get("signedUrl")
                if signed and signed.startswith("/object/sign/"):
                    signed = base + "/storage/v1" + signed
                elif signed and signed.startswith("/storage/v1/object/sign/"):
                    signed = base + signed
                if signed and signed.startswith(base + "/storage/v1/"):
                    return signed
        return None

    def room_out(row):
        """A room as the API shows it: where it sits in Storage stays private."""
        room = dict(row)
        room.pop("map_path", None)
        return room

    @app.get("/api/rooms")
    async def rooms(
        request: Request,
        building: str | None = None,
        capacity: int = Query(0, ge=0, le=1000),
        equipment: list[str] | None = Query(default=None),
    ):
        async with app.state.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT * FROM rooms WHERE active AND ($1::text IS NULL OR building=$1)
              AND (capacity IS NULL OR capacity>=$2) AND ($3::text[] IS NULL OR equipment @> $3) ORDER BY building,code""",
                building,
                capacity,
                equipment,
            )
        return {"items": [room_out(r) for r in rows]}

    @app.get("/api/rooms/availability")
    async def availability(
        request: Request,
        start: datetime,
        end: datetime,
        building: str | None = None,
        capacity: int = Query(0, ge=0, le=1000),
        equipment: list[str] | None = Query(default=None),
    ):
        validate_interval(start, end)
        async with app.state.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT rooms.*,NOT EXISTS(SELECT 1 FROM reservations r WHERE r.room_id=rooms.id
                AND r.status IN ('approved','checked_out') AND r.starts_at<$2 AND r.ends_at>$1)
                AND NOT EXISTS(SELECT 1 FROM room_course_blocks(rooms.code,$1,$2))
                AND NOT EXISTS(SELECT 1 FROM room_closure_blocks(rooms.id,$1,$2)) AS available
              FROM rooms WHERE active AND ($3::text IS NULL OR building=$3) AND (capacity IS NULL OR capacity>=$4)
              AND ($5::text[] IS NULL OR equipment @> $5) ORDER BY building,code""",
                start,
                end,
                building,
                capacity,
                equipment,
            )
        return {"items": [room_out(r) for r in rows]}

    @app.get("/api/floor-plans")
    async def floor_plans():
        # Public like the room list: vector plans plus each placed room's
        # corners, built as JSON in one query (a few KB for all buildings).
        async with app.state.pool.acquire() as conn:
            items = await conn.fetchval(PLANS_JSON)
        return Response(
            '{"items":' + items + "}", media_type="application/json"
        )

    @app.get("/api/rooms/schedules")
    async def schedules(start: datetime, end: datetime, pending: bool = False):
        # Every active room's /schedule for one day in three set queries:
        # the homepage draws a day bar per room, and a request per room
        # flooded the pool once the full classroom list was imported.
        validate_interval(start, end, max_days=1)
        async with app.state.pool.acquire() as conn:
            # One snapshot for all four reads: a room switched on or off
            # between them would otherwise be missing from the id list.
            async with conn.transaction(
                isolation="repeatable_read", readonly=True
            ):
                ids = await conn.fetch("SELECT id FROM rooms WHERE active")
                rows = await conn.fetch(
                    """SELECT r.room_id,r.id,r.starts_at,r.ends_at,r.status
                  FROM reservations r JOIN rooms ON rooms.id=r.room_id AND rooms.active
                  WHERE r.starts_at<$2 AND r.ends_at>$1
                  AND (r.status IN ('approved','checked_out') OR ($3 AND r.status='pending'))
                  ORDER BY r.starts_at""",
                    start,
                    end,
                    pending,
                )
                courses = await conn.fetch(
                    """SELECT rooms.id AS room_id,b.* FROM rooms
                  CROSS JOIN LATERAL room_course_blocks(rooms.code,$1,$2) b
                  WHERE rooms.active ORDER BY b.starts_at""",
                    start,
                    end,
                )
                closures = await conn.fetch(
                    """SELECT rooms.id AS room_id,b.* FROM rooms
                  CROSS JOIN LATERAL room_closure_blocks(rooms.id,$1,$2) b
                  WHERE rooms.active ORDER BY b.starts_at,b.id""",
                    start,
                    end,
                )
        items = {
            str(row["id"]): {"items": [], "courses": [], "closures": []}
            for row in ids
        }
        for key, found in (
            ("items", rows),
            ("courses", courses),
            ("closures", closures),
        ):
            for row in found:
                entry = dict(row)
                room = items.get(str(entry.pop("room_id")))
                if room is not None:
                    room[key].append(entry)
        return {"items": items}

    @app.get("/api/rooms/{room_id}/schedule")
    async def schedule(
        room_id: UUID, start: datetime, end: datetime, pending: bool = False
    ):
        # pending=true adds requests still under review (時段＋狀態 only), so
        # a borrower sees a likely clash before applying; the default stays
        # what holds the room (approved, checked_out).
        validate_interval(start, end)
        async with app.state.pool.acquire() as conn:
            code = await conn.fetchval(
                "SELECT code FROM rooms WHERE id=$1 AND active",
                room_id,
            )
            if code is None:
                raise HTTPException(404, "找不到教室")
            rows = await conn.fetch(
                """SELECT id,starts_at,ends_at,status FROM reservations
              WHERE room_id=$1 AND starts_at<$3 AND ends_at>$2
              AND (status IN ('approved','checked_out') OR ($4 AND status='pending'))
              ORDER BY starts_at""",
                room_id,
                start,
                end,
                pending,
            )
            courses = await conn.fetch(
                "SELECT * FROM room_course_blocks($1,$2,$3) ORDER BY starts_at",
                code,
                start,
                end,
            )
            closures = await conn.fetch(
                "SELECT * FROM room_closure_blocks($1,$2,$3) ORDER BY starts_at,id",
                room_id,
                start,
                end,
            )
        return {
            "items": [dict(r) for r in rows],
            "courses": [dict(c) for c in courses],
            "closures": [dict(c) for c in closures],
        }

    @app.post("/api/reservations", status_code=201)
    async def create_reservation(
        data: ReservationCreate, user=Depends(current_user)
    ):
        now = clock()
        async with transaction(app.state.pool) as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock_shared($1::int8)",
                ROOM_CLOSURE_LOCK,
            )
            profile = await conn.fetchrow(
                "SELECT * FROM profiles WHERE id=$1 FOR UPDATE",
                user["profile"]["id"],
            )
            if not profile:
                raise HTTPException(403, "帳號已移除，請洽管理員")
            existing = await conn.fetchrow(
                "SELECT * FROM reservations WHERE user_id=$1 AND request_id=$2",
                profile["id"],
                data.request_id,
            )
            if existing:
                if any(
                    existing[field] != getattr(data, field)
                    for field in (
                        "room_id",
                        "starts_at",
                        "ends_at",
                        "purpose",
                        "attendees",
                        "mode",
                    )
                ):
                    raise HTTPException(409, "此 request_id 已用於不同申請")
                return await reservation_detail(conn, existing["id"])
            ensure_eligible(profile, await points_for(conn, profile["id"]))
            validate_booking(data, now)
            room = await conn.fetchrow(
                "SELECT * FROM rooms WHERE id=$1 FOR SHARE", data.room_id
            )
            if not room or not room["active"]:
                raise HTTPException(404, "教室不存在或暫停借用")
            # Unknown capacity (not provided yet): the admin checks on review.
            if (
                room["capacity"] is not None
                and data.attendees > room["capacity"]
            ):
                raise HTTPException(422, "借用人數超過教室容量")
            await ensure_room_open(
                conn, data.room_id, data.starts_at, data.ends_at
            )
            await ensure_course_free(
                conn, room["code"], data.starts_at, data.ends_at
            )
            if await conn.fetchval(
                """SELECT EXISTS(
                    SELECT 1 FROM reservations
                    WHERE user_id=$1 AND room_id=$2
                      AND status IN ('pending','approved','checked_out')
                      AND starts_at<$4 AND ends_at>$3
                )""",
                profile["id"],
                data.room_id,
                data.starts_at,
                data.ends_at,
            ):
                raise HTTPException(
                    409,
                    "你已有同一教室且時段重疊的借用申請，請至「我的借用」查看。",
                )
            reservation_id = await conn.fetchval(
                """INSERT INTO reservations(user_id,room_id,starts_at,ends_at,purpose,attendees,mode,request_id,created_at,updated_at)
              VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$9) RETURNING id""",
                profile["id"],
                data.room_id,
                data.starts_at,
                data.ends_at,
                data.purpose,
                data.attendees,
                data.mode,
                data.request_id,
                now,
            )
            await audit(
                conn,
                profile["id"],
                "reservation_created",
                now,
                reservation_id=reservation_id,
                new_status="pending",
            )
            await notify(
                conn,
                profile["id"],
                "借用申請已送出",
                f"{room['name']} 申請等待管理員審核。",
                now,
                reservation_id,
            )
            return await reservation_detail(conn, reservation_id)

    @app.get("/api/reservations")
    async def reservations(
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        status: Status | None = None,
        overdue: bool = False,
        keys: bool = False,
        key_state: KeyState | None = None,
        day: date | None = None,
        mine: bool = False,
        building: str | None = Query(None, max_length=120),
        room_q: str = Query("", max_length=120),
        review_check: ReviewCheck | None = None,
        all_pending: bool = False,
        user=Depends(current_user),
    ):
        """status: one status. overdue: key handed over and not back 30
        minutes after the booking ended (逾時未還), the same check and grace
        as the admins' reminder. keys: what the key desk handles, approved and
        not yet ended or the key out, by start time; day (Taipei) keeps the
        approved ones starting that day and every key still out. mine: only
        the caller's own (我的借用), admins included. all_pending returns
        the entire filtered pending queue for an admin's batch selection."""
        # Borrowers only ever see their own bookings, whatever they ask for.
        # Admins see everyone's (借用管理) unless mine (我的借用).
        owner = (
            None
            if user["profile"]["role"] == "admin" and not mine
            else user["profile"]["id"]
        )
        if review_check and owner is not None:
            raise HTTPException(403, "僅管理員可查詢申請的重疊狀態")
        if all_pending:
            if owner is not None:
                raise HTTPException(403, "僅管理員可全選待審申請")
            if status != "pending":
                raise HTTPException(422, "全選僅適用於待審申請")
        now = clock()
        cutoff = urgent_cutoff(now)
        args: list = []

        def arg(value):
            args.append(value)
            return f"${len(args)}"

        where = ["TRUE"]
        if owner is not None:
            where.append(f"r.user_id={arg(owner)}")
        if status is not None:
            where.append(f"r.status={arg(status)}")
        if review_check:
            where.append("r.status='pending'")
            exists = "EXISTS" if review_check == "overlap" else "NOT EXISTS"
            where.append(
                f"{exists} (SELECT 1 FROM reservations o WHERE {REVIEW_OVERLAP})"
            )
        room_filters = []
        if building:
            room_filters.append(f"building={arg(building)}")
        if term := room_q.strip():
            query = arg(term)
            room_filters.append(
                f"(strpos(lower(name),lower({query}))>0"
                f" OR strpos(lower(code),lower({query}))>0)"
            )
        if room_filters:
            where.append(
                "r.room_id IN (SELECT id FROM rooms WHERE "
                + " AND ".join(room_filters)
                + ")"
            )
        if overdue:
            where.append(
                "r.status='checked_out' AND r.key_returned_at IS NULL"
                f" AND r.ends_at<={arg(now - RETURN_GRACE_PERIOD)}"
            )
        if keys:
            # A key with a return time is back, whatever the status says
            # (the same check as overdue).
            outstanding = "r.status='checked_out' AND r.key_returned_at IS NULL"
            if key_state in {"unreturned", "overdue"}:
                cutoff_operator = "<=" if key_state == "overdue" else ">"
                where.append(
                    f"{outstanding} AND r.ends_at{cutoff_operator}"
                    f"{arg(now - RETURN_GRACE_PERIOD)}"
                )
            else:
                approved = f"r.status='approved' AND r.ends_at>{arg(now)}"
                if day is not None:
                    start = datetime.combine(day, time(), TAIPEI)
                    approved += (
                        f" AND r.starts_at>={arg(start)}"
                        f" AND r.starts_at<{arg(start + timedelta(days=1))}"
                    )
                where.append(
                    approved
                    if key_state == "awaiting_pickup"
                    else f"({outstanding}) OR ({approved})"
                )
        condition = " WHERE " + " AND ".join(f"({part})" for part in where)
        # The review queue: urgent first (starts before the end of the next
        # working day), then first come, first served. The key desk: by start
        # time. Other lists: newest first.
        if status == "pending":
            order = (
                f" ORDER BY r.starts_at<{arg(cutoff)} DESC,r.created_at,r.id"
            )
        elif keys:
            order = " ORDER BY r.starts_at,r.id"
        else:
            order = " ORDER BY r.created_at DESC,r.id"
        async with app.state.pool.acquire() as conn:
            if all_pending:
                # A single snapshot for selection; the visible page loads its
                # own conflict details separately.
                rows = await conn.fetch(
                    RESERVATION_SELECT + condition + order, *args
                )
                return {
                    "items": [dict(row) for row in rows],
                    "total": len(rows),
                }
            async with conn.transaction(
                isolation="repeatable_read", readonly=True
            ):
                count_args = len(args) - (status == "pending")
                total = await conn.fetchval(
                    "SELECT count(*) FROM reservations r" + condition,
                    *args[:count_args],
                )
                rows = await conn.fetch(
                    RESERVATION_SELECT
                    + condition
                    + order
                    + f" LIMIT {arg(limit)} OFFSET {arg(offset)}",
                    *args,
                )
                items = [dict(r) for r in rows]
                if owner is None:
                    await attach_review_info(conn, items, cutoff)
        return {"items": items, "total": total}

    @app.get("/api/reservations/{reservation_id}")
    async def reservation(reservation_id: UUID, user=Depends(current_user)):
        async with app.state.pool.acquire() as conn:
            row = await conn.fetchrow(
                RESERVATION_SELECT + " WHERE r.id=$1", reservation_id
            )
            # Someone else's booking reads as missing, not forbidden.
            if not row or (
                user["profile"]["role"] != "admin"
                and row["user_id"] != user["profile"]["id"]
            ):
                raise HTTPException(404, "找不到借用申請")
            item = dict(row)
            if user["profile"]["role"] == "admin":
                await attach_review_info(conn, [item], urgent_cutoff(clock()))
            return item

    @app.patch("/api/reservations/{reservation_id}/status")
    async def change_status(
        reservation_id: UUID,
        data: StatusChange,
        user=Depends(current_user),
    ):
        actor = user["profile"]
        if actor["role"] != "admin" and data.status != "cancelled":
            raise HTTPException(403, "此操作僅限管理員")
        if data.reject_ids:
            if data.status != "approved":
                raise HTTPException(422, "只有核准時可一併拒絕其他申請")
            validate_transition("pending", "rejected", data.reject_reason)
        now = clock()
        async with transaction(app.state.pool) as conn:
            if data.status in {"approved", "checked_out"}:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock_shared($1::int8)",
                    ROOM_CLOSURE_LOCK,
                )
            # Lock every reservation this review may change before locking
            # profiles or rooms, in the same order as batch review.
            review_ids = {reservation_id} | set(data.reject_ids or [])
            locked_rows = await conn.fetch(
                "SELECT * FROM reservations WHERE id=ANY($1::uuid[]) ORDER BY id FOR UPDATE",
                sorted(review_ids),
            )
            row = next(
                (item for item in locked_rows if item["id"] == reservation_id),
                None,
            )
            if not row:
                raise HTTPException(404, "找不到借用申請")
            if actor["role"] != "admin" and row["user_id"] != actor["id"]:
                raise HTTPException(403, "只能取消自己的申請")
            validate_transition(row["status"], data.status, data.reason)
            if actor["role"] != "admin" and row["starts_at"] <= clock():
                raise HTTPException(409, "借用已開始，無法自行取消")
            # Decide which locked requests can actually be rejected before
            # acquiring any profile or room locks.
            others = [
                item
                for item in locked_rows
                if item["id"] != row["id"]
                and item["id"] in data.reject_ids
                and item["status"] == "pending"
                and item["room_id"] == row["room_id"]
                and item["starts_at"] < row["ends_at"]
                and item["ends_at"] > row["starts_at"]
            ]
            profiles, room = await lock_review_parties(conn, row, others)
            profile = profiles[row["user_id"]]
            if data.status == "approved":
                await validate_approval(conn, row, profile, room, now)
            if data.status == "checked_out" and (
                now < row["starts_at"] - timedelta(minutes=15)
                or now >= row["ends_at"]
            ):
                raise HTTPException(
                    409, "鑰匙交付須於借用開始前 15 分鐘至結束前"
                )
            await apply_status(
                conn,
                row,
                room["name"],
                room["code"],
                profile["email"],
                data.status,
                data.reason,
                actor,
                now,
            )
            rejected = []
            for other in others:
                await apply_status(
                    conn,
                    other,
                    room["name"],
                    room["code"],
                    profiles[other["user_id"]]["email"],
                    "rejected",
                    data.reject_reason,
                    actor,
                    now,
                )
                rejected.append(other["id"])
            return {
                **await reservation_detail(conn, reservation_id),
                "rejected_ids": rejected,
            }

    @app.get("/api/admin/reservations/buildings")
    async def reservation_buildings(user=Depends(current_admin)):
        async with app.state.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT building FROM rooms ORDER BY building"
            )
        return {"items": [row["building"] for row in rows]}

    async def lock_review_parties(conn, row, others):
        profiles = {
            profile["id"]: profile
            for profile in await conn.fetch(
                "SELECT * FROM profiles WHERE id=ANY($1::uuid[]) ORDER BY id FOR UPDATE",
                sorted({item["user_id"] for item in [row, *others]}),
            )
        }
        room = await conn.fetchrow(
            "SELECT * FROM rooms WHERE id=$1 FOR UPDATE", row["room_id"]
        )
        return profiles, room

    async def validate_approval(conn, row, profile, room, now):
        ensure_eligible(profile, await points_for(conn, profile["id"]))
        if not room["active"]:
            raise HTTPException(409, "教室暫停借用")
        if row["ends_at"] <= now:
            raise HTTPException(409, "借用時段已結束，無法核准")
        # Match the expiry worker's cutoff for scheduled reservations.
        if row["mode"] == "scheduled" and row["starts_at"] <= now:
            raise HTTPException(409, "申請已逾期（借用已開始），無法核准")
        if await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM reservations WHERE room_id=$1 AND id<>$2
              AND status IN ('approved','checked_out') AND starts_at<$4 AND ends_at>$3)""",
            row["room_id"],
            row["id"],
            row["starts_at"],
            row["ends_at"],
        ):
            raise HTTPException(409, "此教室時段已被核准借用")

    @app.post("/api/admin/reservations/batch-approve")
    async def batch_approve(data: BatchSelection, user=Depends(current_admin)):
        approved_ids = []
        async with transaction(app.state.pool) as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock_shared($1::int8)",
                ROOM_CLOSURE_LOCK,
            )
            rows = await conn.fetch(
                """SELECT * FROM reservations
                   WHERE id=ANY($1::uuid[]) AND status='pending'
                   ORDER BY id FOR UPDATE""",
                sorted(data.reservation_ids),
            )
            skipped = [
                {"id": identifier, "reason": "申請已處理或找不到"}
                for identifier in sorted(
                    data.reservation_ids.difference(row["id"] for row in rows)
                )
            ]
            # Do not let the batch order choose a winner for the administrator.
            ends_by_room = {}
            for row in sorted(rows, key=lambda item: item["starts_at"]):
                previous_end = ends_by_room.get(row["room_id"])
                if previous_end is not None and row["starts_at"] < previous_end:
                    raise HTTPException(
                        409, "所選申請有同教室時段重疊，請先取消勾選"
                    )
                ends_by_room[row["room_id"]] = row["ends_at"]

            # Other batches may review different bookings for the same
            # people and rooms. Acquire shared resources in a fixed order.
            profiles = {
                profile["id"]: profile
                for profile in await conn.fetch(
                    "SELECT * FROM profiles WHERE id=ANY($1::uuid[]) ORDER BY id FOR UPDATE",
                    sorted({row["user_id"] for row in rows}),
                )
            }
            rooms = {
                room["id"]: room
                for room in await conn.fetch(
                    "SELECT * FROM rooms WHERE id=ANY($1::uuid[]) ORDER BY id FOR UPDATE",
                    sorted({row["room_id"] for row in rows}),
                )
            }
            for row in rows:
                try:
                    async with conn.transaction():
                        profile = profiles[row["user_id"]]
                        room = rooms[row["room_id"]]
                        now = clock()
                        await validate_approval(conn, row, profile, room, now)
                        await apply_status(
                            conn,
                            row,
                            room["name"],
                            room["code"],
                            profile["email"],
                            "approved",
                            None,
                            user["profile"],
                            now,
                        )
                except HTTPException as cause:
                    skipped.append({"id": row["id"], "reason": cause.detail})
                except asyncpg.ExclusionViolationError:
                    skipped.append(
                        {"id": row["id"], "reason": "此教室時段已被核准借用"}
                    )
                else:
                    approved_ids.append(row["id"])
        return {"approved_ids": approved_ids, "skipped": skipped}

    @app.post("/api/admin/reservations/batch-reject")
    async def batch_reject(data: BatchReject, user=Depends(current_admin)):
        rejected_ids = []
        now = clock()
        async with transaction(app.state.pool) as conn:
            rows = await conn.fetch(
                """SELECT r.*, rooms.name AS room_name, rooms.code AS room_code,
                          profiles.email AS owner_email
                   FROM reservations r
                   JOIN rooms ON rooms.id=r.room_id
                   JOIN profiles ON profiles.id=r.user_id
                   WHERE r.id=ANY($1::uuid[]) AND r.status='pending'
                   ORDER BY r.id FOR UPDATE OF r""",
                sorted(data.reservation_ids),
            )
            for row in rows:
                await apply_status(
                    conn,
                    row,
                    row["room_name"],
                    row["room_code"],
                    row["owner_email"],
                    "rejected",
                    data.reason,
                    user["profile"],
                    now,
                )
                rejected_ids.append(row["id"])
        return {
            "rejected_ids": rejected_ids,
            "skipped_ids": sorted(
                data.reservation_ids.difference(rejected_ids)
            ),
        }

    async def apply_status(
        conn, row, room_name, room_code, owner_email, status, reason, actor, now
    ):
        """Write one reservation's new status, audit it and tell its owner."""
        if status in {"approved", "checked_out"}:
            await ensure_room_open(
                conn, row["room_id"], row["starts_at"], row["ends_at"]
            )
            await ensure_course_free(
                conn, room_code, row["starts_at"], row["ends_at"]
            )
        await conn.execute(
            """UPDATE reservations SET status=$2,updated_at=$3,
          decision_reason=CASE WHEN $2 IN ('approved','rejected','cancelled') THEN $4 ELSE decision_reason END,
          reviewed_by=CASE WHEN $2 IN ('approved','rejected') THEN $5 ELSE reviewed_by END,
          key_handed_at=CASE WHEN $2='checked_out' THEN $3 ELSE key_handed_at END,
          key_handed_by=CASE WHEN $2='checked_out' THEN $5 ELSE key_handed_by END,
          key_returned_at=CASE WHEN $2='completed' THEN $3 ELSE key_returned_at END,
          key_returned_by=CASE WHEN $2='completed' THEN $5 ELSE key_returned_by END WHERE id=$1""",
            row["id"],
            status,
            now,
            reason,
            actor["id"],
        )
        await audit(
            conn,
            actor["id"],
            "reservation_status_changed",
            now,
            reservation_id=row["id"],
            target_user_id=row["user_id"],
            old_status=row["status"],
            new_status=status,
        )
        labels = {
            "approved": "已核准",
            "rejected": "已拒絕",
            "cancelled": "已取消",
            "checked_out": "已交付鑰匙",
            "completed": "已歸還鑰匙",
        }
        await notify(
            conn,
            row["user_id"],
            "借用狀態更新",
            f"{room_name}：{labels[status]}"
            + (f"。原因：{reason}" if reason else ""),
            now,
            row["id"],
        )
        # A borrower's own cancel needs no mail; an admin's (one booking or a
        # room closure) does, as they may not open the site before coming.
        cancelled_for_them = (
            status == "cancelled"
            and actor["role"] == "admin"
            and actor["id"] != row["user_id"]
        )
        if status in {"approved", "rejected"} or cancelled_for_them:
            await queue_reservation_decision(
                conn,
                settings,
                now,
                reservation_id=row["id"],
                recipient=owner_email,
                room_name=room_name,
                starts_at=row["starts_at"],
                ends_at=row["ends_at"],
                status=status,
                reason=reason,
            )

    @app.get("/api/admin/users")
    async def admin_users(
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        q: str | None = Query(None, max_length=80),
        role: Role | None = None,
        user=Depends(current_admin),
    ):
        # q: part of a name, email, 學號 or department, matched literally.
        pattern = (
            "%"
            + q.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
            + "%"
            if q and q.strip()
            else None
        )
        where = """ WHERE ($3::text IS NULL OR role=$3) AND ($4::text IS NULL
              OR name ILIKE $4 OR email ILIKE $4 OR institutional_id ILIKE $4
              OR department ILIKE $4)"""
        async with app.state.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM profiles"
                + where.replace("$3", "$1").replace("$4", "$2"),
                role,
                pattern,
            )
            # Open violations only, the same sum eligibility checks.
            rows = await conn.fetch(
                """SELECT p.*,
                  (SELECT COALESCE(sum(v.points),0)::int FROM violations v
                    WHERE v.user_id=p.id AND NOT v.resolved) AS violation_points
                  FROM profiles p"""
                + where
                + " ORDER BY created_at DESC,id LIMIT $1 OFFSET $2",
                limit,
                offset,
                role,
                pattern,
            )
        return {"items": [dict(r) for r in rows], "total": total}

    @app.patch("/api/admin/users/{user_id}")
    async def change_user(
        user_id: UUID,
        data: UserChange,
        user=Depends(current_admin),
    ):
        now = clock()
        async with transaction(app.state.pool) as conn:
            profile = await conn.fetchrow(
                "SELECT * FROM profiles WHERE id=$1 FOR UPDATE", user_id
            )
            if not profile:
                raise HTTPException(404, "找不到帳號")
            if not data.suspended and await points_for(conn, user_id) >= 3:
                raise HTTPException(
                    409, "請先結案違規，使有效違規點數低於 3 點"
                )
            result = await conn.fetchrow(
                "UPDATE profiles SET suspended=$2 WHERE id=$1 RETURNING *",
                user_id,
                data.suspended,
            )
            await audit(
                conn,
                user["profile"]["id"],
                "user_suspended" if data.suspended else "user_restored",
                now,
                target_user_id=user_id,
            )
            await notify(
                conn,
                user_id,
                "借用資格更新",
                "帳號已停權，請洽管理員。"
                if data.suspended
                else "帳號借用資格已恢復。",
                now,
            )
            if data.suspended and not profile["suspended"]:
                await queue_card_email(
                    conn,
                    settings,
                    now,
                    recipient=profile["email"],
                    event_key=f"account-suspension/{user_id}/{uuid4()}",
                    subject="海大教室借用｜借用資格已停權",
                    card=Card(
                        tone="busy",
                        chip="已停權",
                        title="您的借用資格已暫停",
                        lead="暫停期間無法申請借用教室。如有疑問，請洽平台管理員。",
                        action="查看通知中心",
                        path="/notifications",
                    ),
                )
            if not data.suspended and profile["suspended"]:
                await queue_card_email(
                    conn,
                    settings,
                    now,
                    recipient=profile["email"],
                    event_key=f"account-restored/{user_id}/{uuid4()}",
                    subject="海大教室借用｜借用資格已恢復",
                    card=Card(
                        tone="ok",
                        chip="已恢復",
                        title="您的借用資格已恢復",
                        lead="現在可以再次申請借用教室。",
                        action="查詢教室",
                        path="/",
                    ),
                )
        return dict(result)

    @app.post("/api/admin/violations", status_code=201)
    async def create_violation(
        data: ViolationCreate,
        user=Depends(current_admin),
    ):
        now = clock()
        async with transaction(app.state.pool) as conn:
            # Global ordering for linked operations: reservation, profile, room.
            if data.reservation_id:
                row = await conn.fetchrow(
                    "SELECT user_id FROM reservations WHERE id=$1 FOR UPDATE",
                    data.reservation_id,
                )
                if not row or row["user_id"] != data.user_id:
                    raise HTTPException(422, "違規借用紀錄與借用人不符")
            profile = await conn.fetchrow(
                "SELECT role,email,suspended FROM profiles WHERE id=$1 FOR UPDATE",
                data.user_id,
            )
            if not profile:
                raise HTTPException(404, "找不到帳號")
            if profile["role"] != "borrower":
                raise HTTPException(422, "只能對借用人記錄違規")
            result = await conn.fetchrow(
                """INSERT INTO violations(user_id,reservation_id,points,reason,created_by,created_at)
              VALUES($1,$2,$3,$4,$5,$6) RETURNING *""",
                data.user_id,
                data.reservation_id,
                data.points,
                data.reason,
                user["profile"]["id"],
                now,
            )
            total_points = await points_for(conn, data.user_id)
            if total_points >= 3:
                await conn.execute(
                    "UPDATE profiles SET suspended=true WHERE id=$1",
                    data.user_id,
                )
            await audit(
                conn,
                user["profile"]["id"],
                "violation_created",
                now,
                target_user_id=data.user_id,
                reservation_id=data.reservation_id,
            )
            await notify(
                conn,
                data.user_id,
                "違規紀錄更新",
                f"新增 {data.points} 點違規：{data.reason}。達 3 點將停止借用資格。",
                now,
                data.reservation_id,
            )
            # The mail that crosses 3 points also says the account is now
            # suspended (no separate suspension mail).
            suspends = total_points >= 3 and not profile["suspended"]
            await queue_card_email(
                conn,
                settings,
                now,
                recipient=profile["email"],
                event_key=f"violation-created/{result['id']}",
                subject="海大教室借用｜違規紀錄更新",
                card=Card(
                    tone="busy" if suspends else "wait",
                    chip="已停權" if suspends else "違規記點",
                    title="您的借用資格已暫停"
                    if suspends
                    else "您有一筆新的違規紀錄",
                    lead=f"管理員新增 {data.points} 點違規。"
                    + (
                        "有效違規已達 3 點，您的教室借用資格已暫停。"
                        if suspends
                        else "有效違規達 3 點會暫停借用資格。"
                    ),
                    action="查看通知中心",
                    path="/notifications",
                    rows=(
                        ("本次記點", f"{data.points} 點"),
                        ("目前累計", f"{total_points} / 3 點"),
                        ("原因", data.reason),
                    ),
                ),
            )
        return dict(result)

    @app.patch("/api/admin/violations/{violation_id}")
    async def resolve_violation(
        violation_id: UUID, data: ViolationResolve, user=Depends(current_admin)
    ):
        async with transaction(app.state.pool) as conn:
            # Read immutable owner before locking; every qualification change locks profile first.
            owner = await conn.fetchval(
                "SELECT user_id FROM violations WHERE id=$1", violation_id
            )
            if not owner:
                raise HTTPException(404, "找不到違規紀錄")
            await conn.fetchrow(
                "SELECT id FROM profiles WHERE id=$1 FOR UPDATE", owner
            )
            result = await conn.fetchrow(
                "UPDATE violations SET resolved=true WHERE id=$1 AND NOT resolved RETURNING *",
                violation_id,
            )
            if not result:
                raise HTTPException(409, "違規紀錄已結案")
            await audit(
                conn,
                user["profile"]["id"],
                "violation_resolved",
                clock(),
                target_user_id=owner,
            )
            await notify(
                conn,
                owner,
                "違規紀錄已結案",
                "違規已結案；停權帳號仍須由管理員恢復。",
                clock(),
                result["reservation_id"],
            )
        return dict(result)

    @app.get("/api/admin/violations")
    async def violations(
        user_id: UUID | None = None,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        user=Depends(current_admin),
    ):
        async with app.state.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM violations WHERE ($1::uuid IS NULL OR user_id=$1)",
                user_id,
            )
            rows = await conn.fetch(
                """SELECT v.*,p.name AS user_name,p.institutional_id FROM violations v
              JOIN profiles p ON p.id=v.user_id WHERE ($1::uuid IS NULL OR v.user_id=$1)
              ORDER BY v.created_at DESC,v.id LIMIT $2 OFFSET $3""",
                user_id,
                limit,
                offset,
            )
        return {"items": [dict(r) for r in rows], "total": total}

    @app.get("/api/notifications")
    async def notifications(
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        user=Depends(current_user),
    ):
        async with app.state.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM notifications WHERE user_id=$1",
                user["profile"]["id"],
            )
            rows = await conn.fetch(
                NOTIFICATION_VIEW.format(source="notifications")
                + " WHERE n.user_id=$1 ORDER BY n.created_at DESC,n.id"
                " LIMIT $2 OFFSET $3",
                user["profile"]["id"],
                limit,
                offset,
            )
        return {"items": [dict(r) for r in rows], "total": total}

    @app.patch("/api/notifications/{notification_id}/read")
    async def read_notification(
        notification_id: UUID, user=Depends(current_user)
    ):
        async with app.state.pool.acquire() as conn:
            row = await conn.fetchrow(
                "WITH updated AS (UPDATE notifications"
                " SET read_at=COALESCE(read_at,$3) WHERE id=$1 AND user_id=$2"
                f" RETURNING {NOTIFICATION_COLUMNS}) "
                + NOTIFICATION_VIEW.format(source="updated"),
                notification_id,
                user["profile"]["id"],
                clock(),
            )
        if not row:
            raise HTTPException(404, "找不到通知")
        return dict(row)

    @app.post("/api/push-subscriptions", status_code=201)
    async def push_subscription(
        data: PushSubscription, user=Depends(current_user)
    ):
        async with transaction(app.state.pool) as conn:
            existing = await conn.fetchrow(
                "SELECT user_id FROM push_subscriptions WHERE endpoint=$1",
                data.endpoint,
            )
            if existing and existing["user_id"] != user["profile"]["id"]:
                raise HTTPException(409, "此裝置已屬於其他帳號，請先移除訂閱")
            await conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint=$1 AND user_id=$2",
                data.endpoint,
                user["profile"]["id"],
            )
            row = await conn.fetchrow(
                """INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,created_at)
              VALUES($1,$2,$3,$4,$5) RETURNING id""",
                user["profile"]["id"],
                data.endpoint,
                data.keys.p256dh,
                data.keys.auth,
                clock(),
            )
        return {"id": row["id"]}

    @app.delete("/api/push-subscriptions", status_code=204)
    async def delete_subscription(data: PushDelete, user=Depends(current_user)):
        async with app.state.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint=$1 AND user_id=$2",
                data.endpoint,
                user["profile"]["id"],
            )
        return Response(status_code=204)

    @app.get("/api/admin/rooms")
    async def admin_rooms(request: Request, user=Depends(current_admin)):
        async with app.state.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT rooms.*,COALESCE(bookings.total,0) AS outstanding_reservations
                FROM rooms
                LEFT JOIN (
                    SELECT room_id,count(*) AS total FROM reservations
                    WHERE (status='approved' AND ends_at>$1)
                       OR (status='checked_out' AND key_returned_at IS NULL)
                    GROUP BY room_id
                ) AS bookings ON bookings.room_id=rooms.id
                ORDER BY rooms.building,rooms.code""",
                clock(),
            )
        return {"items": [room_out(row) for row in rows]}

    @app.get("/api/admin/room-closures")
    async def list_room_closures(user=Depends(current_admin)):
        async with app.state.pool.acquire() as conn:
            return {"items": await closure_history(conn, clock())}

    @app.get("/api/admin/room-closures/history")
    async def search_room_closures(
        from_date: date = Query(alias="from"),
        to_date: date = Query(alias="to"),
        limit: int = Query(5, ge=1, le=50),
        offset: int = Query(0, ge=0),
        user=Depends(current_admin),
    ):
        # Taipei days, both ends included; at most a year, up to today.
        if from_date > to_date:
            raise HTTPException(422, "起始日不可晚於結束日")
        if to_date > clock().astimezone(TAIPEI).date():
            raise HTTPException(422, "結束日最晚為今天")
        if to_date > add_year(from_date):
            raise HTTPException(422, "搜尋範圍最多一年")
        start = datetime.combine(from_date, time(), TAIPEI)
        end = datetime.combine(to_date + timedelta(days=1), time(), TAIPEI)
        # Count and page read one snapshot, so they agree.
        async with app.state.pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read", readonly=True
            ):
                items, total = await closure_search(
                    conn, start, end, limit, offset
                )
        return {"items": items, "total": total}

    @app.post("/api/admin/room-closures/preview")
    async def preview_room_closure(
        data: ClosureWindow, user=Depends(current_admin)
    ):
        async with app.state.pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read", readonly=True
            ):
                now = clock()
                return {
                    "rooms": await closure_rooms(conn, data, now),
                    "reservations": await closure_impact(conn, data, now),
                }

    @app.post("/api/admin/room-closures", status_code=201)
    async def create_room_closure(
        data: ClosureCreate, user=Depends(current_admin)
    ):
        actor = user["profile"]
        async with app.state.pool.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL lock_timeout='5s'")
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1::int8)", ROOM_CLOSURE_LOCK
            )
            previous = await conn.fetchrow(
                "SELECT * FROM room_closures WHERE id=$1", data.id
            )
            if previous:
                room_ids = await conn.fetch(
                    "SELECT room_id FROM room_closure_rooms WHERE closure_id=$1",
                    data.id,
                )
                if (
                    previous["created_by"] != actor["id"]
                    or previous["starts_at"] != data.starts_at
                    or previous["ends_at"] != data.ends_at
                    or previous["reason"] != data.reason
                    or set(previous["requested_cancel_ids"]) != data.cancel_ids
                    or {row["room_id"] for row in room_ids} != data.room_ids
                    or previous["scope"] != data.scope
                    or previous["scope_building"] != data.scope_building
                ):
                    raise HTTPException(
                        409, "同一筆停借請求的內容已變更，請重新預覽"
                    )
                cancelled_count = previous["cancelled_count"]
            else:
                now = clock()
                # Lock reservations before the inserts acquire foreign-key locks
                # on rooms and profiles also used by the single-review path.
                candidates = await conn.fetch(
                    """SELECT r.*, rooms.name AS room_name,rooms.code AS room_code,
                              p.email AS owner_email
                       FROM reservations r JOIN rooms ON rooms.id=r.room_id
                       JOIN profiles p ON p.id=r.user_id
                       WHERE r.id=ANY($1::uuid[]) AND r.room_id=ANY($2::uuid[])
                         AND r.starts_at<$4 AND r.ends_at>$3 AND r.starts_at>$5
                         AND r.status IN ('pending','approved')
                       ORDER BY r.id FOR UPDATE OF r""",
                    sorted(data.cancel_ids),
                    sorted(data.room_ids),
                    data.starts_at,
                    data.ends_at,
                    now,
                )
                now = clock()
                targets = await closure_rooms(conn, data, now, lock_rooms=True)
                if data.scope == "building" and any(
                    room["building"] != data.scope_building for room in targets
                ):
                    raise HTTPException(
                        422, "指定系館的停借只能包含該系館的教室"
                    )
                await conn.execute(
                    """INSERT INTO room_closures
                         (id,starts_at,ends_at,reason,created_at,created_by,
                          requested_cancel_ids,scope,scope_building)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                    data.id,
                    data.starts_at,
                    data.ends_at,
                    data.reason,
                    now,
                    actor["id"],
                    sorted(data.cancel_ids),
                    data.scope,
                    data.scope_building,
                )
                await conn.execute(
                    """INSERT INTO room_closure_rooms(closure_id,room_id)
                       SELECT $1,id FROM unnest($2::uuid[]) AS room(id)""",
                    data.id,
                    sorted(data.room_ids),
                )
                # Waiting for reservation row locks may have moved the clock
                # past a booking's start since the SQL query began.
                cancelled = [
                    row for row in candidates if row["starts_at"] > now
                ]
                for row in cancelled:
                    await apply_status(
                        conn,
                        row,
                        row["room_name"],
                        row["room_code"],
                        row["owner_email"],
                        "cancelled",
                        data.reason,
                        actor,
                        now,
                    )
                cancelled_count = len(cancelled)
                await conn.execute(
                    "UPDATE room_closures SET cancelled_count=$2 WHERE id=$1",
                    data.id,
                    cancelled_count,
                )
                await audit(
                    conn, actor["id"], f"room_closure_created:{data.id}", now
                )
        return {
            "id": data.id,
            "cancelled_count": cancelled_count,
            "skipped_count": len(data.cancel_ids) - cancelled_count,
        }

    @app.post("/api/admin/room-closures/{closure_id}/release")
    async def release_room_closure(
        closure_id: UUID, data: ClosureRelease, user=Depends(current_admin)
    ):
        async with transaction(app.state.pool) as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1::int8)", ROOM_CLOSURE_LOCK
            )
            members = await conn.fetch(
                "SELECT room_id FROM room_closure_rooms WHERE closure_id=$1",
                closure_id,
            )
            if not members:
                raise HTTPException(404, "找不到停借紀錄")
            if not data.room_ids <= {row["room_id"] for row in members}:
                raise HTTPException(422, "所選教室不在這筆停借紀錄內")
            now = clock()
            released = await conn.fetch(
                """UPDATE room_closure_rooms AS m SET released_at=$3
                   FROM room_closures c
                   WHERE m.closure_id=$1 AND c.id=m.closure_id AND c.ends_at>$3
                     AND m.room_id=ANY($2::uuid[]) AND m.released_at IS NULL
                   RETURNING m.room_id""",
                closure_id,
                sorted(data.room_ids),
                now,
            )
            if released:
                await audit(
                    conn,
                    user["profile"]["id"],
                    f"room_closure_released:{closure_id}:{len(released)}",
                    now,
                )
        return {"released_count": len(released)}

    @app.post("/api/admin/rooms/course-schedule/sync")
    async def sync_course_schedule(
        data: CourseScheduleSync, user=Depends(current_admin)
    ):
        async with app.state.pool.acquire() as conn:
            if not await conn.fetchval(
                "SELECT pg_try_advisory_lock($1::int8)", SYNC_LOCK
            ):
                raise HTTPException(409, "已有課表正在同步，請稍後再試。")
            try:
                snapshot = await fetch_courses(data.term)
                return await publish_courses(
                    conn, data, snapshot, user["profile"]["id"], clock()
                )
            except CourseTermUnavailable as cause:
                raise HTTPException(
                    409, "海大尚未提供這個學期可用的教室課表。"
                ) from cause
            except CourseSourceError as cause:
                raise HTTPException(
                    502, "無法取得完整的海大課表，請稍後再試。"
                ) from cause
            finally:
                await conn.execute(
                    "SELECT pg_advisory_unlock($1::int8)", SYNC_LOCK
                )

    @app.post("/api/admin/rooms", status_code=201)
    async def create_room(
        data: RoomCreate, request: Request, user=Depends(current_admin)
    ):
        async with transaction(app.state.pool) as conn:
            # Codes are unique regardless of case. The unique index is the
            # backstop: when two admins add the same code at once, both pass
            # this check and the second insert conflicts, which DO NOTHING
            # turns into no row, so it gets the same 409 as a plain duplicate.
            if await conn.fetchval(
                "SELECT 1 FROM rooms WHERE upper(code)=$1", data.code
            ):
                raise HTTPException(409, "教室代碼已存在")
            room = await conn.fetchrow(
                """INSERT INTO rooms(code,name,building,floor,capacity,equipment,location_text,active)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                ON CONFLICT (code) DO NOTHING
                RETURNING *,0 AS outstanding_reservations""",
                data.code,
                data.name,
                data.building,
                data.floor,
                data.capacity,
                data.equipment,
                data.location_text,
                data.active,
            )
            if room is None:
                raise HTTPException(409, "教室代碼已存在")
            await audit(
                conn,
                user["profile"]["id"],
                f"room_created:{room['id']}",
                clock(),
                new_status="active" if data.active else "inactive",
            )
        return room_out(room)

    @app.patch("/api/admin/rooms/{room_id}/availability")
    async def set_room_availability(
        room_id: UUID,
        data: RoomAvailabilityChange,
        user=Depends(current_admin),
    ):
        async with transaction(app.state.pool) as conn:
            current = await conn.fetchval(
                "SELECT active FROM rooms WHERE id=$1 FOR UPDATE", room_id
            )
            if current is None:
                raise HTTPException(404, "找不到教室")
            if current != data.active:
                await conn.execute(
                    "UPDATE rooms SET active=$2 WHERE id=$1",
                    room_id,
                    data.active,
                )
                await audit(
                    conn,
                    user["profile"]["id"],
                    f"room_availability_changed:{room_id}",
                    clock(),
                    old_status="active" if current else "inactive",
                    new_status="active" if data.active else "inactive",
                )
        return {"id": room_id, "active": data.active}

    PHOTO_BUCKET = "floor-plan-photos"
    # The browser shrinks photos to a 2560 px long edge (1–2 MB) first.
    PHOTO_LIMIT = 5 * 1024 * 1024
    # Storing photos takes far longer than the 1.5 s meant for auth calls.
    PHOTO_TIMEOUT = httpx.Timeout(60.0, connect=5.0)

    async def plan_photo(request, photo: UUID):
        """The squared-up photo, from memory or Storage."""
        cache = app.state.plan_photos
        if photo in cache:
            cache.move_to_end(photo)
            return cache[photo]
        response = await supabase_request(
            request,
            "GET",
            f"/storage/v1/object/{PHOTO_BUCKET}/{photo}/plan.jpg",
            service=True,
            timeout=PHOTO_TIMEOUT,
        )
        if response.status_code != 200:
            raise HTTPException(404, "找不到這張平面圖照片")
        try:
            image = await asyncio.to_thread(
                floor_plan_detect.decode, response.content
            )
        except floor_plan_detect.PhotoError:
            raise HTTPException(404, "找不到這張平面圖照片") from None
        remember_photo(photo, image)
        return image

    async def store_photo_file(request, photo, name, body, mime):
        response = await supabase_request(
            request,
            "POST",
            f"/storage/v1/object/{PHOTO_BUCKET}/{photo}/{name}",
            service=True,
            content=body,
            headers={"Content-Type": f"image/{mime}", "x-upsert": "true"},
            timeout=PHOTO_TIMEOUT,
        )
        if response.status_code not in {200, 201}:
            raise HTTPException(503, "照片上傳失敗，請稍後重試")

    def remember_lines(photo, png):
        cache = app.state.plan_lines
        cache[photo] = png
        while len(cache) > 16:
            cache.popitem(last=False)

    async def plan_lines(request, photo: UUID) -> bytes:
        """The photo's line art; made and stored now for older uploads."""
        cache = app.state.plan_lines
        if photo in cache:
            cache.move_to_end(photo)
            return cache[photo]
        response = await supabase_request(
            request,
            "GET",
            f"/storage/v1/object/{PHOTO_BUCKET}/{photo}/lines.png",
            service=True,
            timeout=PHOTO_TIMEOUT,
        )
        if response.status_code == 200:
            png = response.content
        else:
            image = await plan_photo(request, photo)
            async with app.state.detect_slots:
                png = await asyncio.to_thread(floor_plan_detect.line_art, image)
            await store_photo_file(request, photo, "lines.png", png, "png")
        remember_lines(photo, png)
        return png

    @app.get("/api/floor-plans/{plan_id}/lines.png")
    async def floor_plan_lines(
        request: Request,
        plan_id: str = Path(pattern=PLAN_ID),
        v: int | None = None,
    ):
        # Public like the plans: the drawing under the rooms, cut to the
        # plan's view box. A versioned link (?v=, from /api/floor-plans)
        # never changes; one for an older save is gone, since its rooms
        # would no longer line up with this drawing.
        async with app.state.pool.acquire() as conn:
            plan = await conn.fetchrow(
                """SELECT photo,view_box,
                  floor(extract(epoch FROM updated_at)*1000)::bigint AS version
                FROM floor_plans WHERE id=$1""",
                plan_id,
            )
        if not plan or not plan["photo"]:
            raise HTTPException(404, "這張平面圖沒有底圖")
        if v is not None and v != plan["version"]:
            raise HTTPException(404, "這張平面圖已更新，請重新整理")
        art = await plan_lines(request, plan["photo"])
        try:
            png = await asyncio.to_thread(
                floor_plan_detect.crop_png, art, list(plan["view_box"])
            )
        except floor_plan_detect.PhotoError:
            raise HTTPException(404, "這張平面圖沒有底圖") from None
        return Response(
            png,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=31536000, immutable"
                if v is not None
                else "public, max-age=300"
            },
        )

    def remember_photo(photo, image):
        cache = app.state.plan_photos
        cache[photo] = image
        while len(cache) > 8:
            cache.popitem(last=False)

    @app.post("/api/admin/floor-plans/photos")
    async def upload_plan_photo(
        file: UploadFile, request: Request, user=Depends(current_admin)
    ):
        content = await file.read(PHOTO_LIMIT + 1)
        await file.close()
        kind = floor_plan_detect.image_type(content)
        if len(content) > PHOTO_LIMIT or kind is None:
            raise HTTPException(
                422, "照片僅接受 JPEG、PNG 或 WebP，且不得超過 5MB"
            )
        async with app.state.detect_slots:
            try:
                flat, sign_found, rooms, extent = await asyncio.to_thread(
                    floor_plan_detect.prepare, content
                )
                plan_jpeg = await asyncio.to_thread(
                    floor_plan_detect.encode_jpeg, flat
                )
                lines_png = await asyncio.to_thread(
                    floor_plan_detect.line_art, flat
                )
            except floor_plan_detect.PhotoError as error:
                raise HTTPException(422, str(error)) from None
        # Nothing drafted: not stored, so a failed photo leaves no files.
        if not rooms:
            raise HTTPException(
                422,
                "無法辨識這張照片：沒找到任何房間。請正對平面圖拍下整面、避開反光後重新上傳。",
            )
        photo = uuid4()
        for name, body, mime in [
            (f"original.{'jpg' if kind == 'jpeg' else kind}", content, kind),
            ("plan.jpg", plan_jpeg, "jpeg"),
            ("lines.png", lines_png, "png"),
        ]:
            await store_photo_file(request, photo, name, body, mime)
        remember_photo(photo, flat)
        remember_lines(photo, lines_png)
        async with transaction(app.state.pool) as conn:
            await audit(
                conn,
                user["profile"]["id"],
                "floor_plan_photo_uploaded",
                clock(),
            )
        height, width = flat.shape[:2]
        return {
            "photo": str(photo),
            "url": await signed_url(
                request, f"{PHOTO_BUCKET}/{photo}/plan.jpg", 3600
            ),
            "lines_url": await signed_url(
                request, f"{PHOTO_BUCKET}/{photo}/lines.png", 3600
            ),
            "width": width,
            "height": height,
            "sign_found": sign_found,
            "rooms": rooms,
            # Suggested view box: the building, without legend or title.
            "crop": extent,
        }

    @app.get("/api/admin/floor-plans/photos/{photo}")
    async def plan_photo_url(
        photo: UUID, request: Request, user=Depends(current_admin)
    ):
        url = await signed_url(
            request, f"{PHOTO_BUCKET}/{photo}/plan.jpg", 3600
        )
        if not url:
            raise HTTPException(404, "找不到這張平面圖照片")
        await plan_lines(request, photo)  # older uploads: make it now
        return {
            "url": url,
            "lines_url": await signed_url(
                request, f"{PHOTO_BUCKET}/{photo}/lines.png", 3600
            ),
        }

    @app.post("/api/admin/floor-plans/photos/{photo}/grab")
    async def grab_room(
        photo: UUID,
        point: GrabPoint,
        request: Request,
        user=Depends(current_admin),
    ):
        image = await plan_photo(request, photo)
        async with app.state.detect_slots:
            points = await asyncio.to_thread(
                floor_plan_detect.grab, image, point.x, point.y
            )
        if points is None:
            raise HTTPException(422, "這裡找不到圍起來的房間，請手動畫框")
        return {"points": points}

    async def refuse_taken(conn, codes, plan_id):
        taken = await conn.fetch(
            """SELECT s.room_code,p.label FROM room_plan_shapes s
            JOIN floor_plans p ON p.id=s.floor_plan_id
            WHERE s.room_code=ANY($1) AND s.floor_plan_id<>$2
            ORDER BY s.room_code""",
            codes,
            plan_id,
        )
        if taken:
            raise HTTPException(
                409,
                "、".join(
                    f"{r['room_code']} 已標在「{r['label']}」" for r in taken
                )
                + "，請先從那張平面圖移除",
            )

    @app.put("/api/admin/floor-plans/{plan_id}")
    async def save_floor_plan(
        body: PlanBody,
        plan_id: str = Path(pattern=PLAN_ID),
        user=Depends(current_admin),
    ):
        codes = [room.code for room in body.rooms]
        try:
            async with transaction(app.state.pool) as conn:
                missing = await conn.fetch(
                    """SELECT code FROM unnest($1::text[]) code
                    WHERE NOT EXISTS(SELECT 1 FROM rooms WHERE rooms.code=code.code)
                    ORDER BY code""",
                    codes,
                )
                if missing:
                    raise HTTPException(
                        422,
                        "找不到教室：" + "、".join(r["code"] for r in missing),
                    )
                await refuse_taken(conn, codes, plan_id)
                # Without moving: a room another save placed after the check
                # above is a unique violation, not taken over.
                await save_plan(
                    conn,
                    FloorPlan.model_validate(
                        {**body.model_dump(), "id": plan_id}
                    ),
                    move=False,
                )
                await audit(
                    conn, user["profile"]["id"], "floor_plan_saved", clock()
                )
                items = await conn.fetchval(
                    PLANS_JSON + " WHERE p.id=$1", plan_id
                )
        except asyncpg.UniqueViolationError:
            # That other save committed first and keeps the room.
            async with app.state.pool.acquire() as conn:
                await refuse_taken(conn, codes, plan_id)
            raise HTTPException(
                409, "平面圖剛被其他人更新，請重新整理後再試"
            ) from None
        return Response(items[1:-1], media_type="application/json")

    @app.delete("/api/admin/floor-plans/{plan_id}", status_code=204)
    async def delete_floor_plan(
        plan_id: str = Path(pattern=PLAN_ID), user=Depends(current_admin)
    ):
        async with transaction(app.state.pool) as conn:
            if not await conn.fetchval(
                "DELETE FROM floor_plans WHERE id=$1 RETURNING true", plan_id
            ):
                raise HTTPException(404, "找不到這張平面圖")
            await audit(
                conn, user["profile"]["id"], "floor_plan_deleted", clock()
            )
        return Response(status_code=204)

    return app


app = create_app()
