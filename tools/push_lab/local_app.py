"""Private, loopback-only lab. Uses only the repository's fake identities."""

import asyncio, base64, hashlib, os, secrets, time
from uuid import UUID
from pathlib import Path
from contextlib import asynccontextmanager
import asyncpg, httpx
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware
from tests.harness import FakeSupabase, settings_for
from app.main import create_app
from app.database import reset_connection
from app.database import initialize_connection

origin = "http://127.0.0.1:5186"
auth = FakeSupabase()
settings = settings_for("")
settings.frontend_origin = origin
settings.supabase_url = origin + "/api/lab"
settings.demo_data = True
import json

settings.push_dispatch_enabled = True
settings.dispatch_secret = secrets.token_urlsafe(32)
settings.vapid_public_key = json.loads(Path("keys.json").read_text())["publicKey"]
settings.enable_notification_worker = True
settings.resend_api_key = ""
settings.resend_from_email = ""


def upstream(req):
    req.url = req.url.copy_with(path=req.url.path.removeprefix("/api/lab"))
    return auth.handle(req)


app = create_app(settings, auth_transport=httpx.MockTransport(upstream))
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
original = app.router.lifespan_context
labels = ["借用人 A", "借用人 D", "管理員 C", "管理員 C2", "首次建檔 B", "非校園身分"]
users = []
for i, label in enumerate(labels, 1):
    users.append(
        auth.add_user(
            f"fixture{i}@" + ("example.com" if i == 6 else "email.ntou.edu.tw"),
            user_id=UUID(int=100 + i),
        )
    )


@asynccontextmanager
async def lab(application):
    port = int(os.environ.get("LAB_PORT", "55439"))

    async def prepare(conn):
        await conn.execute("RESET ROLE; DEALLOCATE ALL")
        if "PGlite" not in await conn.fetchval("select version()"):
            raise RuntimeError("僅限本機 PGlite 測試庫")
        for i, u in enumerate(users[:4], 1):
            await conn.execute(
                """INSERT INTO profiles(id,name,email,phone,department,institutional_id,role,verified)
            VALUES($1,$2,$3,'0912345678','資訊工程學系',$4,$5,true) ON CONFLICT (id) DO NOTHING""",
                UUID(u["id"]),
                labels[i - 1],
                u["email"],
                f"TEST{i:06}",
                "admin" if i > 2 else "borrower",
            )
        await initialize_connection(conn)

    pool = await asyncpg.create_pool(
        host="127.0.0.1",
        port=port,
        user="postgres",
        database="postgres",
        ssl=False,
        min_size=1,
        max_size=1,
        init=prepare,
        reset=reset_connection,
        command_timeout=8,
        max_inactive_connection_lifetime=0,
    )
    application.state.pool = pool
    try:
        async with original(application):
            try:
                yield
            finally:
                application.state.pool = None
    finally:
        pool.terminate()


app.router.lifespan_context = lab
codes = {}


@app.get("/api/lab/auth/v1/authorize")
async def choose(code_challenge: str, redirect_to: str, role: int = 0):
    import re

    if redirect_to != origin + "/auth/callback" or not re.fullmatch(
        "[a-zA-Z0-9_-]{43}", code_challenge
    ):
        raise HTTPException(400, "使用 127.0.0.1:5186 開啟")
    if role in range(1, len(users) + 1):
        code = secrets.token_urlsafe()
        codes[code] = (code_challenge, role, time.time())
        return RedirectResponse(redirect_to + "?code=" + code, status_code=302)
    links = "".join(
        f'<a href="?code_challenge={code_challenge}&amp;redirect_to={redirect_to}&amp;role={i}">{name}　→</a>'
        for i, name in enumerate(labels, 1)
    )
    return HTMLResponse(
        """<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>本機測試登入</title><style>body{margin:6vh auto;max-width:440px;padding:22px;background:#f3f6f3;color:#173f39;font:17px/1.6 system-ui}a{display:block;background:white;padding:12px 20px;margin:10px 0;border-radius:10px;color:#164b44;text-decoration:none;border:1px solid #a8c3ba;font-weight:600}a:hover{background:#cbece1}</style><b>海大教室借用平台 ／ 本機測試</b><h1>選擇測試身分</h1><p>使用模擬帳號，不會連到 Google。請只輸入虛構資料。要同時登入兩種身分，可用一般視窗和無痕視窗。</p>"""
        + links
        + "</html>"
    )


@app.post("/api/lab/auth/v1/token")
async def exchange(request: Request, grant_type: str):
    body = await request.json()
    if grant_type == "pkce":
        item = codes.pop(body.get("auth_code", ""), None)
        digest = (
            base64.urlsafe_b64encode(
                hashlib.sha256(body.get("code_verifier", "").encode()).digest()
            )
            .decode()
            .rstrip("=")
        )
        if (
            item
            and secrets.compare_digest(item[0], digest)
            and time.time() - item[2] < 120
        ):
            return auth.session(users[item[1] - 1])
    elif grant_type == "refresh_token":
        for user in users:
            if body.get("refresh_token") == "refresh-" + user["id"]:
                return auth.session(user)
    raise HTTPException(400, "請重新選擇測試身分")


@app.post("/api/lab/auth/v1/logout")
async def logout():
    return Response(status_code=204)


@app.get("/api/lab/auth/v1/user")
async def info(request: Request):
    response = auth.handle(
        httpx.Request(
            "GET",
            origin + "/auth/v1/user",
            headers={"Authorization": request.headers.get("Authorization", "")},
        )
    )
    if response.status_code != 200:
        raise HTTPException(401)
    return response.json()


from app.models import validate_push_endpoint


@app.post("/api/lab/functions/v1/dispatch-push")
async def dispatch(request: Request):
    if not secrets.compare_digest(
        request.headers.get("x-dispatch-secret", ""), settings.dispatch_secret
    ):
        raise HTTPException(403)
    nid = UUID((await request.json())["notification_id"])
    async with app.state.pool.acquire() as db:
        rows = await db.fetch(
            """SELECT n.id::text AS id,n.title,n.body,s.endpoint,s.auth,s.p256dh
        FROM notifications n JOIN push_subscriptions s ON n.user_id=s.user_id WHERE n.id=$1""",
            nid,
        )

    async def send(row):
        validate_push_endpoint(row["endpoint"])
        p = await asyncio.create_subprocess_exec(
            "node", "send.cjs", stdin=-1, stdout=-1, stderr=-3
        )
        out, _ = await p.communicate(json.dumps(dict(row)).encode())
        print("Push service status:", out.decode().strip()[:3], flush=True)
        return p.returncode == 0

    if not all(await asyncio.gather(*(send(r) for r in rows))):
        raise HTTPException(502)
    return {"ok": True}
