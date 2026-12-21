# 海大教室借用平台 — 後端

發展者團隊：林品希、陳佳昀、林良承、李曜年、侯屏嘉、洪于宸。

FastAPI / Python / Pydantic 負責業務、權限與 API；Supabase 負責 PostgreSQL、Google Auth、Realtime、Storage 與推播 Edge Function。前端為獨立的 [Classroom_reservation_frontend](https://github.com/NTOUSEg10/Classroom_reservation_frontend) repository。

## Iteration 2 交付

[Iteration 2 功能與驗收紀錄](docs/ITERATION_2.md) 對照 12 張工作卡，列出操作入口、各項驗收依據，以及這次新增的重複申請防護。

完整需求及已討論的 coding style：[docs/SPEC.md](docs/SPEC.md)。新版 Google OAuth、GSAP 與 repository 拆分的結果見[測試報告](docs/UPGRADE_TEST_REPORT.md)及[工程審查](docs/UPGRADE_AUDIT_REPORT.md)。[2026-10-11 歷史報告](docs/TEST_REPORT.md)保留原密碼／名冊版本的證據。

2026-10-13 已移除錄影用 Demo，保留週課表修正與前後週導覽。真實服務的本機設定見 [docs/CONNECT_REAL_SUPABASE.md](docs/CONNECT_REAL_SUPABASE.md)。目前尚無正式伺服器／網域，使用者已決定暫緩正式部署；Docker／HTTPS 設定保留供日後使用。

## 開發

需要 Python 3.12+、PostgreSQL 17+、Supabase 專案及 Google OAuth provider。以下在此 repository 根目錄執行：

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.lock
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

若 `.env` 已存在，直接編輯，不覆蓋自己的設定。本次工作區原本的 `.env` 已保留並複製到後端，過程未顯示其內容。DATABASE_URL、Supabase server key、DISPATCH_SECRET 只放後端，不能提交 Git；前端僅從 `/api/config` 取得公開設定。

對新的空白資料庫，以環境提供 DATABASE_MIGRATION_URL 後執行：

```powershell
.venv/Scripts/python.exe scripts/bootstrap_db.py
```

bootstrap 拒絕覆寫既有 schema。已有部署只套用經審查的升級 SQL，不能重跑 bootstrap 刪除資料。應用程式使用非 superuser、非 BYPASSRLS、非表擁有者的 LOGIN，授予 ntou_backend membership；正式連線使用 TLS verify-full。首次管理員正常 Google onboarding 後，由受信任 DB 管理者依核實的 Auth UUID 設定 profiles.role='admin'；不能從表單或 metadata 升權。

正式教室資料使用 [CSV 匯入說明](docs/IMPORT_ROOMS.md)與 [空白模板](data/rooms-template.csv)。工具預設只做離線驗證；指定 `--apply` 才用私有 migration 連線整批寫入，不刪除舊教室或預約。測試 seed 只供隔離測試使用，不匯入真實 Supabase。

```powershell
.venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

開發 API 文件為 `http://127.0.0.1:8000/api/docs`，正式環境停用。前端 Vite 預設代理到 8000；其他埠以 API_PROXY_TARGET 設定。

## 校園 Google 登入

僅允許 Google OAuth 身分且 email 精確為 `@email.ntou.edu.tw`。不再提供平台密碼註冊／登入，不依賴校方名冊。首次登入補填姓名、聯絡電話、系所與學生／教職員證號；email 與 UUID 從 Supabase 驗證結果取得。

在 Supabase Dashboard 配置：

1. 啟用 Google provider，將 Google Cloud OAuth client ID／secret 設在 Supabase；Google authorized redirect URI 使用 Supabase provider 顯示的 callback。
2. Supabase Redirect URLs 加入前端完整 `/auth/callback` URL。預設開發為 `http://127.0.0.1:5173/auth/callback`；若使用 localhost 也須另列 `http://localhost:5173/auth/callback`，兩者不能互換。正式環境只放核准的 HTTPS URL，移除開發位址。
3. 停用 Email/password、phone、anonymous 與其他非 Google provider。前端 `hd=email.ntou.edu.tw` 只是選帳號提示，後端仍獨立驗證。
4. 套用本專案 before-user-created hook SQL，在 Auth Hooks 選擇該函式，限制新身分的 provider／網域；只授權 supabase_auth_admin 執行，匿名 client 不得呼叫。

每次保護請求先向 Supabase 驗證同一 Bearer，再檢查 Google identity、已確認校園 email 與 OAuth amr。DB 每次重新讀取角色及停權。onboarding 寫入失敗後，可用原 Google session 重試，不刪除 Auth identity。既有非 Google／舊網域帳戶保留歷史，由受信任維運核實本人再處理移轉；不自動合併帳號。

實際 Google 授權、provider／hook 設定及外部網路仍須正式驗收；本機 HTTP fixture 只存在 tests，不可部署到正式環境。

## Coding style 與測試

已與使用者確認：JS／TS／JSON／YAML／Markdown 採 Prettier 預設雙引號、2 格縮排、行寬 80、分號、LF；Python 採 Ruff formatter，4 格縮排、雙引號、行寬 80。版本固定，CI 執行 check。

```powershell
npm ci
npm run format:check
.venv/Scripts/python.exe -m ruff format --check app notification_worker scripts tests
.venv/Scripts/python.exe -m ruff check app notification_worker scripts tests
.venv/Scripts/python.exe -m pytest -q --tb=short --junitxml=reports/pytest.xml
```

測試需要 TEST_DATABASE_URL，必須是 loopback 專用 ntou_integration／ntou_load／ntou_e2e。整合測試會清空專用 schema，harness 硬限制 reset 目標；不得指向正式 DB。SQL100 測試須預留 100 條連線，避免背景 server pool 佔滿預算。跨 repository Playwright 使用 E2E_BASE_URL／E2E_API_URL；安裝 tests/package-lock.json 的依賴後執行。

```powershell
deno check supabase/functions/dispatch-push/index.ts scripts/generate-vapid.ts
deno test supabase/functions/dispatch-push/security_test.ts
```

SQL 排他約束、row locks、RLS／grants 與 API 用真實 PostgreSQL 驗證。Supabase 上游 Google Auth／Storage／push mock 不能作為正式 SLA，新報告明示各自範圍。

## 借用及帳號通知 Email

在既有資料庫啟用新版寄信功能前，請先套用 [Email 寄信佇列遷移](supabase/migrations/20261217000000_email_outbox.sql)。新建資料庫的 `schema.sql` 已包含這張表。

後端設定 `RESEND_API_KEY` 與 `RESEND_FROM_EMAIL` 後，核准、拒絕、管理員取消借用（含時段停借造成的取消）、逾期未審核自動取消、記點、手動停權與恢復借用資格會將郵件和業務資料存入同一筆交易。借用人自己取消不寄信。信件以網站配色的 HTML 寄出（版面在 `app/notification_email.py`），同時附上相同內容的純文字版，供不顯示 HTML 的信箱使用。啟用 `ENABLE_NOTIFICATION_WORKER=true` 會在背景寄送，即使關閉裝置推播也可寄信。寄件工作會保留在資料庫，服務重新啟動後可繼續處理。

連線中斷、服務暫時失敗或限流時，寄信間隔從 30 秒起逐次加倍至一小時，並遵守較長的 `Retry-After` 秒數。補寄會沿用相同內容與事件識別碼。Resend 接受後即停止。永久錯誤或自首次嘗試起已滿 23 小時 59 分鐘的事件會停止自動寄送，避免在 [Resend 的 24 小時去重期限](https://resend.com/docs/dashboard/emails/idempotency-keys)外重複寄信。維運者可查詢 `email_outbox` 裡 `next_attempt_at IS NULL AND accepted_at IS NULL` 的紀錄與 `last_error`。先前版本漏寄的信不會回填。

隔離環境可執行 `python -m pytest tests/test_notification_email.py -q`。測試使用本機測試 PostgreSQL 和模擬 Resend。

## 推播與圖資

借用結束滿 30 分鐘且鑰匙仍未歸還時，通知 worker 會在下一次檢查時向管理員的通知中心各新增一則提醒，並提醒借用人盡快歸還。已訂閱裝置推播的人也可收到推播。每筆借用只提醒一次，是否記點由管理員決定。啟用 `ENABLE_NOTIFICATION_WORKER` 即會檢查逾期，站內提醒可在關閉背景推播時使用。

```powershell
deno run --allow-write scripts/generate-vapid.ts .local/vapid-private.json
```

VAPID 私密 JSON 放 Supabase dispatch-push Secret VAPID_KEYS_JSON；另設 VAPID_SUBJECT、DISPATCH_API_KEY（與後端 Supabase server key 相同）、DISPATCH_SECRET。後端設定 VAPID_PUBLIC_KEY、相同 DISPATCH_SECRET、PUSH_DISPATCH_ENABLED=true。函式採 server-only apikey＋dispatch secret 雙重驗證，verify_jwt=false 不代表開放匿名派送。

DISPATCH_SECRET 是自行產生的隨機共享密鑰：

```powershell
.venv/Scripts/python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

輸出同時填入後端 `.env` 與 Edge Function 同名 Secret。開發環境且 PUSH_DISPATCH_ENABLED=false 可留空；正式設定必須完整。worker outbox 保證持久、失敗重試及 lease 恢復；provider／裝置三秒延遲须真實驗收。

教室頁的位置圖用校園地圖與樓層平面圖，不再個別上傳教室圖資（舊的 `rooms.map_path` 欄位與 room-maps bucket 保留未用）。示範位置需校方確認後更新 location_verified。

樓層平面圖是向量資料（`GET /api/floor-plans`，公開唯讀），教室用代碼對應位置，重建 rooms 表不影響。管理員在前端「平面圖」頁建立：

1. 上傳牆上逃生圖的照片（`POST /api/admin/floor-plans/photos`，JPEG/PNG/WebP ≤5MB；前端會先把長邊縮到 2560px）。後端用 OpenCV（[app/floor_plan_detect.py](app/floor_plan_detect.py)）找出告示牌、拉正透視，並框出候選房間；原圖與拉正圖存在 private bucket `floor-plan-photos`。
2. 在拉正圖上修正框；點房間內部可自動抓那一間（`POST …/photos/{photo}/grab`）。
3. 存檔（`PUT /api/admin/floor-plans/{id}`，整張覆蓋）；`DELETE` 刪除。教室代碼須存在於 rooms，且同一間只能在一張平面圖上。

自動框選是草稿：以兩張實拍照片及其模擬變化（曝光、反光、模糊、斜拍）驗收，框出的約九成確實是房間，房間約找到六成；廁所（設備圖案切碎空間）與大空間常需手動補。斜拍照片拉正後長寬比可能略有誤差，請盡量正對告示牌、避開反光。偵測回歸測試在 [tests/test_floor_plan_detect.py](tests/test_floor_plan_detect.py)。

既有資料庫套用 [平面圖編輯遷移](supabase/migrations/20261228000000_floor_plan_editor.sql)（新增照片欄位、寫入權限與 bucket）。也可用 owner 連線匯入 JSON（不加 `--apply` 只驗證）：

```powershell
python -m scripts.import_floor_plans plans.json --apply
```

批次停借會記下當初選的範圍（全校教室、指定系館或指定教室），停借列表與歷史照此顯示；既有資料庫須先套用 [停借範圍遷移](supabase/migrations/20261229000000_room_closure_scope.sql)，否則停借相關 API 會找不到欄位。之前建立的停借沒有範圍，前端依所含教室推斷。

## 在本機管理資料庫

不用到 Supabase 網頁貼 SQL。把 owner 連線字串（Supabase → Connect，`postgres` 使用者）放進 Git 忽略的 `.local/db.env`：

```dotenv
DATABASE_MIGRATION_URL=postgresql://postgres.<project-ref>:<password>@<host>:5432/postgres
```

```powershell
python -m scripts.db backup     # pg_dump 到 .local/backups/（需要 Docker）
python -m scripts.db status     # 哪些 migration 已套用、哪些待套用
python -m scripts.db migrate    # 依序套用 supabase/migrations/ 裡待套用的檔案
```

已套用的版本記在 `supabase_migrations.schema_migrations`（與 Supabase CLI 同一張表）。之前在網頁手動套用過的資料庫，第一次先用 `baseline --through <版本>` 把已手動套用的檔案標成已套用（只標記、不執行），其餘再用 `migrate` 套用。

`rebuild --confirm <host>` 會刪掉 public 裡所有資料表與函式，從 `schema.sql`＋`auth-hook.sql` 重建（不放示範資料）；必須先有一小時內的 `backup`。重建後要重新同步課表、匯入教室與平面圖，管理員也要重新設定。

## 部署與維運

正式環境放在一台 Linux 主機，經 Cloudflare Tunnel 對外，不開任何對外 port：

```text
瀏覽器 ─HTTPS→ Cloudflare ─Tunnel→ cloudflared（主機）─HTTP→ 127.0.0.1:1357
  → web（Caddy：靜態前端、/api 轉發）→ api（Uvicorn＋推播 worker）→ Supabase
```

- 前端 repo 的 `Dockerfile` 打包前端並放進 Caddy；`deploy/Caddyfile` 只聽 HTTP，信任 cloudflared 帶來的 `X-Forwarded-Proto: https`，以 `CF-Connecting-IP` 作為使用者 IP 轉給 API。
- `compose.yaml` 只把 web 綁在 `127.0.0.1:${HTTP_PORT}`（Docker 開的 port 會繞過 ufw，所以不綁 0.0.0.0）。Uvicorn 只信任 web 容器（172.28.0.2）的轉發 header。
- 資料庫 CA 憑證由主機掛進容器，`.env` 裡的 `DATABASE_SSL_CA_FILE` 會被 compose 改成容器內路徑。

### 上線步驟

1. 前後端 repo clone 在同一層（或在 `.env` 設 `FRONTEND_DIR`）：

   ```bash
   git clone <frontend repo> Classroom_reservation_frontend
   git clone <backend repo> Classroom_reservation_backend
   ```

2. 在後端 repo 建 `.env`（從 `.env.example` 複製），至少設定：`ENVIRONMENT=production`、`DEMO_DATA=false`、`FRONTEND_ORIGIN=https://<網域>`、`ENABLE_NOTIFICATION_WORKER=true`，以及資料庫、Supabase、推播金鑰。`.env` 不進 repo。
3. 從 Supabase（Project Settings → Database → SSL Configuration）下載 CA 憑證，放到 `secrets/db-ca.crt`（或用 `DATABASE_CA_HOST_FILE` 指到別處）。
4. Cloudflare Tunnel 加 Public Hostname：`<網域>` → `http://127.0.0.1:1357`；並對這個網域關掉 Rocket Loader 與 Email Address Obfuscation（會插入 script，被 CSP 擋掉）。
5. Supabase → Authentication → URL Configuration：Site URL 設 `https://<網域>`，Redirect URLs 加 `https://<網域>/auth/callback`。
6. 套用待套用的 migration（新版程式依賴新的資料表欄位，例如停借範圍）。這不在 compose 裡：在有開發環境的電腦上執行（Python 與後端套件、`.local/db.env` 的 owner 連線字串，`backup` 另需 Docker，見「在本機管理資料庫」），伺服器上不需要。先看 `status`，確認只會套到預期的新檔案（有些舊 migration 是手動套用、用 `baseline` 標記的）：

   ```bash
   python -m scripts.db status
   python -m scripts.db backup
   python -m scripts.db migrate
   ```

7. 啟動：

   ```bash
   docker compose up --build -d
   docker compose ps          # api 要是 healthy
   curl -sI http://127.0.0.1:1357/ | head -1
   ```

更新版本：兩個 repo 都 `git pull`，有新 migration 就先套用（步驟 6），再跑一次 `docker compose up --build -d`。

經 Cloudflare 的請求若 100 秒內沒有回應會變成 524；平面圖照片辨識通常幾秒，主機很忙時才可能碰到。只能有一個 api 容器（推播 worker 在裡面）。

GET /api/health 檢查 DB readiness；監控 5xx／409、API max／p95、pending outbox 年齡、push_dispatch_failed 與 push_emission_budget_exceeded。升級前備份 DB；回復應用映像不能自動回滾 SQL。正式唯讀 smoke 使用 HTTPS TEST_API_URL 與專用校園 Google borrower token，執行 `python -m scripts.verify_supabase`；仍須另跑 staging 100 人負載及實機推播。
