import { DurableObject } from "cloudflare:workers";

const PORT = 8000;
const CA_FILE = "/tmp/db-ca.crt";
const IDLE_MS = 10 * 60 * 1000;
const START_TIMEOUT_MS = 45_000;
const STOP_TIMEOUT_MS = 10_000;
const MB = 1024 * 1024;

const SETTINGS = [
  "ENVIRONMENT",
  "DEMO_DATA",
  "FRONTEND_ORIGIN",
  "POOL_MIN_SIZE",
  "POOL_MAX_SIZE",
  "AUTH_RATE_LIMIT",
  "AUTH_IP_RATE_LIMIT",
  "ENABLE_NOTIFICATION_WORKER",
  "PUSH_DISPATCH_ENABLED",
  "DATABASE_URL",
  "DATABASE_CA",
  "SUPABASE_URL",
  "SUPABASE_PUBLISHABLE_KEY",
  "SUPABASE_SECRET_KEY",
  "VAPID_PUBLIC_KEY",
  "DISPATCH_SECRET",
  "RESEND_API_KEY",
  "RESEND_FROM_EMAIL",
];

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function failure(status, detail) {
  return Response.json(
    { detail },
    { status, headers: { "Cache-Control": "no-store" } },
  );
}

// One instance runs the whole API, so its jobs never run twice.
export class ApiContainer extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.ready = false;
    this.starting = null;
    if (ctx.container.running) {
      ctx.blockConcurrencyWhile(() =>
        ctx.container.setInactivityTimeout(IDLE_MS),
      );
      this.watch();
    }
  }

  watch() {
    this.ctx.waitUntil(
      this.ctx.container
        .monitor()
        .then(() => console.log("API container exited"))
        .catch((error) => console.error("API container failed", error))
        .finally(() => {
          this.ready = false;
        }),
    );
  }

  ensureReady() {
    if (this.ready && this.ctx.container.running) return Promise.resolve();
    this.starting ??= this.boot().finally(() => {
      this.starting = null;
    });
    return this.starting;
  }

  async boot() {
    const { container } = this.ctx;
    const version = this.env.VERSION.id || "local";
    if (container.running) {
      // A new deployment (code, image or setting) replaces the old container.
      const info = await container.inspect();
      if (info && info.labels?.version !== version) await this.stop();
    }
    if (!container.running) {
      const env = {};
      for (const name of SETTINGS) {
        if (this.env[name]) env[name] = String(this.env[name]);
      }
      let prepare = "";
      if (env.DATABASE_CA) {
        env.DATABASE_SSL_CA_FILE = CA_FILE;
        prepare = `printf '%s\\n' "$DATABASE_CA" > ${CA_FILE} && `;
      }
      container.start({
        image: container.images.api,
        instance: "basic",
        enableInternet: true,
        labels: { version },
        env,
        // Only this object can reach the port, so its headers are trusted.
        entrypoint: [
          "sh",
          "-c",
          `${prepare}exec python -m uvicorn app.main:app --host 0.0.0.0 ` +
            `--port ${PORT} --proxy-headers --forwarded-allow-ips '*' --no-access-log`,
        ],
      });
      await container.setInactivityTimeout(IDLE_MS);
      this.watch();
    }
    const deadline = Date.now() + START_TIMEOUT_MS;
    while (Date.now() < deadline) {
      if (!container.running) throw new Error("API container stopped");
      try {
        const response = await container
          .getTcpPort(PORT)
          .fetch("http://api/api/config", {
            headers: { "X-Forwarded-Proto": "https" },
            signal: AbortSignal.timeout(3000),
          });
        await response.body?.cancel();
        if (response.ok) {
          this.ready = true;
          return;
        }
      } catch {
        // Not listening yet.
      }
      await sleep(300);
    }
    throw new Error("API container did not become ready");
  }

  async stop() {
    const { container } = this.ctx;
    const exited = container.monitor().catch(() => {});
    container.signal(15);
    await Promise.race([exited, sleep(STOP_TIMEOUT_MS)]);
    if (container.running) await container.destroy();
  }

  async keepAlive() {
    await this.ensureReady();
  }

  async fetch(request) {
    try {
      await this.ensureReady();
    } catch (error) {
      console.error("API container unavailable", error);
      return failure(503, "服務啟動中，請稍後重試");
    }
    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    // Uvicorn reads the scheme and the visitor's IP from these two headers.
    headers.set("X-Forwarded-Proto", url.protocol.slice(0, -1));
    headers.set(
      "X-Forwarded-For",
      request.headers.get("CF-Connecting-IP") || "0.0.0.0",
    );
    url.protocol = "http:";
    try {
      return await this.ctx.container
        .getTcpPort(PORT)
        .fetch(new Request(url, new Request(request, { headers })));
    } catch (error) {
      console.error("API request failed", error);
      return failure(502, "服務暫時無法使用，請稍後重試");
    }
  }
}

// The database is in Tokyo; the hint only counts the first time.
const api = (env) =>
  env.API.get(env.API.idFromName("main"), { locationHint: "apac-ne" });

export default {
  async fetch(request, env) {
    const { pathname } = new URL(request.url);
    if (!pathname.startsWith("/api/")) return failure(404, "找不到這個網址");
    // Same limits as the frontend repo's Caddyfile.
    const limit = pathname === "/api/admin/floor-plans/photos" ? 6 : 3;
    if (request.body) {
      const length = request.headers.get("Content-Length");
      if (length === null) return failure(411, "缺少 Content-Length");
      if (Number(length) > limit * MB) return failure(413, "上傳內容太大");
    }
    return api(env).fetch(request);
  },
  async scheduled(_event, env) {
    await api(env).keepAlive();
  },
};
