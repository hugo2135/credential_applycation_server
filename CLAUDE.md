# CLAUDE.md — 開發者快速指南

## 專案定位

PBI Credential 申請程式：管理使用者身份、發放 Power BI 存取憑證、集中管理語意模型。
供 nl-to-dax Skill 呼叫，主要透過 **MCP（OAuth 保護）**，legacy 流程用 PBI_MASK_KEY 呼叫 REST API。

## 架構

```
FastAPI 後端                 Vue 3 SPA（同一 origin）
  /auth/*        → 使用者自助（註冊、登入、領取 key，legacy）
  /api/*         → Skill legacy 呼叫（憑證 & 語意模型，逐步淘汰中）
  /api/admin/*   → 管理後台 API（CRUD、模型上傳）
  /oauth/*       → OAuth 2.1 authorization server（DCR/authorize/token，給 MCP 用）
  /.well-known/* → OAuth/MCP metadata（RFC 8414、RFC 9728）
  /mcp           → MCP server（Streamable HTTP，Bearer token 保護）
```

前端頁面路徑 `/admin/*`（`/admin/login`、`/admin/users` 等）與後端管理 API 路徑 `/api/admin/*` **刻意分開**，避免整頁重整 / 直接輸入網址時，瀏覽器的 GET 請求被同名的後端 API route 攔截而拿到 JSON 而非 SPA。

## 認證設計

| 對象 | 方式 |
|------|------|
| 管理員 SPA | 管理員帳號 = 一般使用者帳號 + `User.is_admin`（在 `/admin/users` 授予，須為開通狀態），用 `POST /api/admin/login/password`（帳密，共用 `authenticate_user` 的鎖定規則）或 Google 登入（不會建帳號）→ HS256 JWT，帶 `sub`/`email`/`auth_time`。閒置 1 hr 過期；剩不到 30 分鐘時 `_require_admin_jwt` 在回應 header `X-Refreshed-Token` 附新 token（`http.ts` 收到就換），但從 `auth_time` 起算最多 12 hr。續期時帳號登入的 token 會重查是否仍為開通的管理員（JWT 平常不查 DB，不重查會讓被拿掉權限的人無限續期）。`POST /api/admin/login`（ADMIN_SECRET）永遠保留，JWT 不帶身分，是新部署（第一位管理員靠它登入後自己勾選）／Google 設定壞掉時的備援。管理員不能拿掉自己的權限 |
| 使用者 SPA | POST /auth/login（帳密） → user session JWT，Bearer。或 Google 登入 |
| MCP connector | OAuth 2.1 + PKCE（`/oauth/authorize` 沿用使用者帳密登入，或用 Google 登入）→ 1 hr access JWT + 90 天 refresh token（每次使用輪換，只存 hash） |
| MCP connector（支援 OAuth 但不做 DCR，要手動填用戶端 ID，如 Gemini 網頁版） | 使用者在 `/mcp-tokens` 貼上 client 的重新導向 URI，`POST /auth/oauth-clients` 代為註冊並回傳 client_id（同一 URI 一律回同一個 ID，所有人共用）；之後走一般 OAuth + PKCE。`/oauth/token` 也接受 HTTP Basic 帶 client_id，密鑰忽略 |
| MCP connector（不支援 OAuth，如 Antigravity） | 使用者在 `/mcp-tokens` 自助產生 Personal Access Token（`pat_` 開頭），貼進該 client 設定當固定 Bearer，無到期時間，只能撤銷 |
| Skill API（legacy） | Authorization: Bearer \<PBI_MASK_KEY\>（SHA-256 hash 存 DB） |

## 關鍵安全細節

- `SERVER_JWT_SECRET`：**動態讀取**（`_get_secret()`），禁止 module-level 常數，避免 .env 載入時序問題。也是 MCP access token 的簽章金鑰。
- `datetime.now(timezone.utc)`：JWT 時間戳**必須**用這個，`utcnow()` 在 UTC+8 環境會讓 exp 提前 7 小時失效。
- `client_secret` 以 AES-256-GCM 加密存 DB，key 衍生自 `SERVER_JWT_SECRET`。
- PBI_MASK_KEY 明文只在產生時回傳一次，DB 只存 SHA-256 hash；OAuth refresh token、MCP Personal Access Token（`personal_access_tokens` 表）比照辦理，只存 hash。`mcp.py` 的 `_JwtTokenVerifier` 驗證時先試 OAuth JWT，失敗再退回查 PAT hash——兩種 token 都能通過 `/mcp` 的身份驗證。
- **查詢有兩種執行方式**（v2.0），依使用者設定 `User.query_execution`：`edge`（預設）由呼叫端拿 ticket 直接打 Power BI executeQueries；`server` 由 MCP tool `run_query` 代查（`app/server_query.py`）。早期版本也讓 server 代跑過查詢，後來拿掉，因為當時在 MCP tool 裡用同步網路呼叫，並發時卡住整個 event loop（MCP tool 沒有 FastAPI 那種自動 thread pool offload）。所以 server 查詢有硬規則：打 Power BI **一律 `httpx.AsyncClient`**、MSAL 換 token 丟 `anyio.to_thread.run_sync`、同時查詢數用 `CapacityLimiter` 限流、整段含排隊有 timeout、回傳列數有上限，而且 **await 期間不握 DB session**（`run_query` 先讀完值、關 session，查完再開新 session 寫 log）。兩種模式互斥：`server` 使用者呼叫 `get_query_ticket` 會被拒、`edge` 使用者呼叫 `run_query` 也會被拒，拒絕訊息會指向另一個 tool。超過 Power BI 單次查詢上限時 executeQueries 照樣回 200、只給部分資料，`server_query.py` 掃整個回應（跳過 `rows`）找 `DaxRowCountNotSupported`／`DaxByteCountNotSupported`，標成 `truncated_reason="powerbi_*"` 而不是報成 DAX 錯誤（判斷方式跟 skill 端 edge 模式一致）。伺服器自己不分批重查；任何截斷（含 `max_rows`）由 `run_query` 的 tool 說明要求 AI 先告知、再**問使用者**要不要分批（明講 token 消耗跟總列數成正比），同意後 AI 才用 `WINDOW` 逐批呼叫——分批的每一批都進對話上下文，所以不讓 AI 自行決定。模式刻意設在**使用者層級**而不是 PBI 設定層級——管理員可以先拿自己帳號測，再分批切換，不會一切換就全部人查不了。legacy `/api/token` 不看這個設定。
- **系統設定**（`app/system_settings.py`、`SystemSetting` 表、`/admin/settings`）：key-value，值存 JSON，每個 key 在 `SETTINGS` 裡定義預設值與驗證範圍，DB 沒那一列就用預設值（新增設定不用 migration），每次現讀、改完立即生效。目前有伺服器查詢的並行數／列數上限／timeout、新使用者預設查詢方式，以及 v3.0 的允許網域與 Google 登入設定。**原則上只放非機密設定**——之後 Azure AD 代管的管理 app 憑證要放 `.env`，不能做成網頁可改（管理後台密碼外洩時影響範圍會擴大到整個租戶的 SP）。唯一例外是 Google client secret（見下方「Google 登入」）。
- MCP tool **不回傳 access token，只回傳一次性 ticket**（`get_query_ticket`，短效、單次使用、`access_tickets` 表只存 hash），由呼叫端的查詢腳本自己打 `POST /api/ticket/redeem` 兌換。動機是實測發現舊的 `get_powerbi_token` 會讓有效一小時的 Power BI 憑證完整進入對話上下文——tool 回傳值本身記一次，client 端把它 `Write` 成檔案時再記一次，而且還會落地到使用者的專案資料夾。**`access_tickets` 刻意不存 access token**：跟 Azure AD 換 token 是在 redeem 當下才做，所以那張表任何時候都不含可直接使用的憑證。MSAL 那個同步阻塞呼叫移到 redeem 端點後也不再需要 `anyio.to_thread.run_sync`——一般 FastAPI 端點本來就跑在 thread pool。
- `/api/ticket/` 必須列在 `main.py` 的 `_IP_WHITELIST_EXEMPT_PREFIXES`：那是給使用者機器／沙盒上的腳本呼叫的，不可能在內網，安全性靠 ticket 本身而不是 IP。另外 skill 端的沙盒除了 `api.powerbi.com` 之外，還要把 `SITE_DOMAIN` 加進 Claude 的 network egress 白名單才能兌換。
- `User.client_secret_expires_at` 是管理員手動填的 Azure AD secret 到期日（選填）。Azure 的 client secret 最長 24 個月且到期時不會主動通知，症狀只是使用者突然查不了、錯誤訊息看不出原因，所以 `/admin/users` 會在剩 30 天內或已過期時標紅/標黃。之後若真的去串 Microsoft Graph，可以改成從 application 的 `passwordCredentials.endDateTime` 自動同步，欄位不用動。
- `acquire_powerbi_token()`（`credential.py`）每次呼叫都重建 `ConfidentialClientApplication`，MSAL 內建的 token cache 因此沒作用；已知但暫緩優化，見函式內 TODO 註記。
- OAuth client 一律走 Dynamic Client Registration + PKCE（public client，不核發 client_secret）。
- `/auth/login`、`/oauth/authorize` 的登入共用 `security.authenticate_user()`，累積 5 次密碼錯誤鎖定帳號（`User.failed_login_attempts`），只能由管理員在 `/admin/users` 解鎖，沒有自動過期解鎖。兩個入口共用同一組計數，其中一邊被鎖另一邊也會被鎖。已綁定 Google 的帳號回傳 `"google"` 狀態，帳密登入一律拒絕並明講「已改用 Google 登入」。
- **Google 登入**（v3.0，`app/google_login.py` 核心、`app/routers/google.py` 路由，設定在 `/admin/settings` 的「登入與註冊」Tab）：
  - OIDC authorization code flow，scope 只要 `openid email`。一個 callback `/oauth/google/callback` 服務三個入口（`flow` = user／admin／mcp），全部放 `/oauth/google/` 底下是為了落在 IP 白名單豁免範圍（打 callback 的是使用者瀏覽器，不是 Google 伺服器，所以不需要也不該放行 Google 的 IP）；user／admin 拿到的 session JWT 之後打 `/auth/*`、`/api/admin/*` 仍受白名單限制。
  - 跳去 Google 前的狀態（state、nonce、MCP 原始授權參數）放在簽章過的 cookie（`google_login_state`，path `/oauth/google`），不開資料表。成功後 token 用 URL **fragment** 帶回 SPA（`/login#google_token=...`），不放 query string，免得進 log。
  - id_token **不驗簽章**：是伺服器透過 TLS 直接跟 Google token endpoint 拿的，OIDC Core 3.1.3.7 允許以 TLS 取代；其他 claim（iss/aud/exp/nonce/email_verified）照驗。**網域檢查看 `hd` claim，不能只看 email 網域**——用公司 email 註冊的「個人」Google 帳號沒有 `hd`，離職後仍能登入。授權 URL 的 `hd` 參數只是 UI 提示，不算檢查。
  - 帳號以 `User.google_sub`（id_token 的 `sub`）連結，**不用 email**：email 會改名、離職者的 email 會重新分配，用 email 連結會讓新同事繼承前一個人的帳號。順序：sub 找到 → 登入；否則 email 找到且未綁定 → 自動綁定（`google_auto_link`），已綁別的 sub → 拒絕交給管理員；都沒有 → 建立帳號，`google_auto_activate` 決定是否直接開通（只在建立當下，之後不碰 `is_active`，停用的人重新登入不會復活）。綁定**只寫 `google_sub`**，不動原帳號其他欄位（含開通狀態、`password_hash`）——管理員在 `/admin/users` 解除綁定（`DELETE /users/{id}/google-link`）後原密碼恢復可用。
  - 網域清單 `allowed_email_domains` 帳密註冊與 Google 共用；空清單時帳密註冊不限制（舊行為、DB 沒值時沿用 `ALLOWED_EMAIL_DOMAINS`），Google 登入則視為未設定、整個停用——Google 會自動開通，不能對所有 Google 帳號開放。
  - Google client secret 是系統設定裡唯一的機密：`SECRET_SETTINGS`，AES-GCM 加密存在 `system_settings` 表，API 只回 `secrets.google_client_secret: bool`。允許放網頁的理由見 `models.SystemSetting` docstring（跟 Azure 管理 app 憑證的風險等級不同）。
- `PbiConfig.filters` 是管理員在 `/admin/pbi-configs` 維護的篩選規則（JSON 陣列），透過 `get_model_detail` 交給 skill 端，取代原本 skill 本機 `filters/*.json` 的設計。
- 裸路徑 `/mcp`（沒有尾斜線）**不能**用 HTTP 307 轉址到 `/mcp/` 處理——部分 MCP client（例如 Gemini）跟隨轉址重新發送請求時不會保留 `Authorization` header，會導致認證失敗。`main.py` 的 `_McpTrailingSlashFix` 改成在 ASGI 層、Starlette Router 判斷路由之前，直接把路徑內部改寫成 `/mcp/`，同一個請求處理完，client 端完全不會看到任何轉址；這個 wrapper 必須包住整個 `app`（不能只包 `/mcp` 掛載的 sub-app），因為 Router 判斷要不要進到 Mount 這一步，發生在 sub-app 被呼叫之前。
- 存取歷史（`access_logs` 表）在三個既有身份驗證點各自補一行寫入（`auth.py` 的 `_require_user`、`mcp.py` 的 `_JwtTokenVerifier`、`credential.py` 的 `_resolve_user`），共用 `app/access_log.py` 的 `record_access()`，只記錄驗證成功的請求。例外是 `/api/ticket/redeem`：失敗也記（`AccessLog.error` 放原因，null 代表成功），讓管理員分辨「兌換失敗」和「請求根本沒送到」；但查無此 ticket 不記，因為端點不需登入，記了等於讓任何人灌 DB。只留 90 天，`main.py` 的 lifespan 開一個背景 task 每天清一次舊資料，沒有另外掛排程服務。
- `mcp.py` 的存取紀錄分兩層：`_JwtTokenVerifier` 每個 HTTP request 都記一筆通用的 `path="/mcp"`（含 `initialize`/`list_tools` 這些協定層呼叫，用來看背景連線活動）；`_log_tool_access()` 額外在每個 tool 各自呼叫，記一筆 `path="/mcp/{tool_name}"`（`run_query` 是查完才記，成功失敗都記，並把 DAX 存進 `AccessLog.query_text`；edge 模式的 `get_query_ticket` 有選填參數 `dax`，存在 `AccessTicket.query_text`，領取與兌換兩筆 log 都會帶——但那是 skill **自行申報**的，token 換出去後實際查了什麼伺服器看不到，可信的「誰查了什麼」只有 server 模式。`dax` 刻意不設必填：舊 skill 會壞，而且必填也擋不了申報假的），才看得出「哪個使用者觸發了哪個功能」。同一次真正的 tool 呼叫因此會有兩筆紀錄，這是刻意的（各自用途不同），不是重複寫入的 bug。tool 紀錄一律用 `_logged_tool_call()` 包住本體、**執行完才寫**：被拒絕（`ToolError`）時 `error` 放原因，並記 `duration_ms`（ticket 兌換同樣有記；其他紀錄寫在身份驗證當下，量不到耗時）。不要再回到「一進 tool 就先記」——那樣被拒絕的呼叫會顯示成成功。 `AccessLog.detail` 放這次操作的對象（目前是 `pbi_config_id`），`get_model_detail`/`get_query_ticket`/ticket redeem 都會帶；`list_models` 沒有特定對象所以留空。查詢是在 client 端直接打 Power BI 的，server 這邊唯一留得下的線索就是這筆紀錄，要跟 Power BI 自己的 activity log 對起來還原「誰查了哪個模型」就靠這欄。
- `/mcp` 的驗證點（`TokenVerifier.verify_token()`）介面只給 token 字串、拿不到 `Request` 物件，IP／HTTP method 要記錄下來得靠 `main.py` 的 `_McpTrailingSlashFix`（ASGI 層，比 FastAPI 的 Request 更早）從原始 scope 讀出來、存進 `app/access_log.py` 的 contextvar，`_JwtTokenVerifier` 再讀出來寫進 log。這個 contextvar 是 per-task 的，並發請求之間不會互相污染。
- `PbiConfig.query_modes`（資料曝光範圍模式）跟 `filters` 是兩個獨立機制、疊加而非取代：`get_model_detail` 帶 `mode_id` 時只把該模式的 `filters` 包成一筆 `alwaysApply=true` 的 filter profile 塞進既有 `filters` 陣列尾端，skill 端原本的比對邏輯完全不用改；`mode.tables` 為空代表不限制表範圍（不是「全部不給看」）。存取限制沿用既有的 `UserPbiConfig` 指派機制，沒有另外做使用者-模式層級的授權——同一份資料要給不同部門看不同範圍，作法是管理員建立多個 `PbiConfig`（各自定義相關 `query_modes`）分別指派，不是同一個設定裡限制特定使用者只能用某些模式。
- `get_model_detail` 用 `_load_model_chunk()`（`lru_cache`，上限 16 筆）快取語意模型的 `relationships`/`tables`——單一模型實測約 95KB JSON，每次呼叫都讓 SQLite 讀 TEXT 再 `json.loads` 在小 VM 上是實際負擔。**快取 key 刻意只有 `(pbi_config_id, model_version)`**：只快取上傳後就不再變的模型結構，`filters`/`query_modes`/`column_aliases`/`workspace_id`/`dataset_id` 一律每次從 `config` 物件現讀，所以管理員改完立刻生效。若把整包回應照 `model_version` 快取就會出事——那幾個欄位改了但版本沒變，skill 會一直拿到舊的篩選規則。上傳新版本會讓 key 自然改變，不需要主動失效——前提是**版本號不重複使用、版本內容不就地修改**（見下方「語意模型版本」）。另外查版本號時只 `select model_version` 一欄，整列 select 會把要避開的大 JSON 又讀出來；`_load_model_chunk` 找不到時**丟例外而不是回傳 None**，因為 `lru_cache` 不快取例外，而版本全刪後重新上傳會讓版本號從 1 重來、撞到被快取的 None。
- `PbiConfig.column_aliases`（重點欄位別名）不受 `mode_id` 影響，`get_model_detail` 固定整包回傳；跟 `filters` 是完全不同的機制——`filters` 是關鍵字比對後注入整段 DAX 布林運算式，`column_aliases` 是「欄位＋值＋同義詞」的對照表，給 skill 在生成 DAX 前把使用者的自然語言用詞（例如「北部」）轉換成 Power BI 實際存的欄位值（例如 `"North"`）。v1.5 起每組另有欄位本身的 `aliases`（「地區」→ `region`）；舊資料沒有這個 key，`get_model_detail` 回傳時補成 `[]`，DB 不做 migration。
- `admin.py` 的 `PATCH /pbi-configs/batch-update` **必須**註冊在 `PATCH /pbi-configs/{config_id}` 之前——FastAPI 依路由註冊順序比對，`{config_id}` 這種單一路徑段會把字面上的 `"batch-update"` 當成 config_id 吃掉，順序反了會變成一直 404「找不到 PBI 設定：batch-update」，不會進到批次更新的邏輯。批次修改刻意只開放 `workspace_id`/`dataset_id`/`column_aliases`（底層 dataset 本身的屬性，多設定共用同一份資料時理應一致），`filters`/`query_modes` 不給批次改，因為它們的存在目的就是讓不同設定之間刻意不同（部門區隔），批次覆蓋容易靜默破壞管理員已經調好的存取範圍。
- **語意模型版本**（`app/model_versions.py`，v1.6）：
  - `PbiConfig.active_model_version` 指定 MCP／legacy API 提供哪一版，`None` = 跟隨最新版。所有「該給 skill 哪一版」的地方（`list_models`、`get_model_detail`、`/api/models`、`/api/token`、書籤的 `possibly_outdated`、`/schema` 預設、複製設定）一律走 `serving_model_version()`/`serving_chunk()`，**不要再自己 `order_by(model_version.desc())` 抓最新版**。指定中的版本不能刪（409）。
  - 版本號由 `allocate_model_version()` 配發，`PbiConfig.last_model_version` 記用過的最大值，刪掉的號碼不再使用。v1.6 之前是「現存最大 + 1」，刪掉最新版再上傳會撞號，讓 lru_cache 繼續回傳被刪掉的那份內容。
  - 「刪減項目」（`POST /model/versions/{id}/derive`）從某版刪除表／欄位／量值，**另存成新版本**（`derived_from_version` 記來源），原版本不動；引用到被刪表／欄位的關聯自動刪除，欄位量值全刪光的表視同整張刪除。保留的量值若仍引用被刪除項目回 409 + `dangling` 清單，前端確認後帶 `allow_dangling=true`。這裡的刪除只影響 AI 看到的模型說明，Power BI dataset 不變，所以懸空引用是警告不是錯誤。
  - DAX 引用分析是啟發式（去掉字串／註解、`Name(` 視為函式呼叫、沒加表名的 `[X]` 先當量值），前端 `admin-frontend/src/components/pbi/modelDeps.ts` 做即時預覽與連帶勾選，後端 `find_broken_measures()` 存檔時再檢查一次，**兩邊規則要一起改**。連帶勾選只從管理員手動勾的量值往下展開；因引用被刪除的表而受影響的量值預設不勾（量值在 Power BI 上照樣能算）。
  - PBI 設定的篩選規則／查詢模式／欄位別名屬於設定、不屬於版本，刪減時只列出引用提醒不自動改——指定了提供版本時，改設定會立刻影響線上那一版。
- 「複製 PBI 設定」（`POST /pbi-configs/{id}/duplicate`）連同來源**目前提供中**的那一版 `ModelChunk` 一起複製成新設定的版本 1，複製後兩份設定完全獨立（物理複製，不是共用連結）——上游語意模型變動時兩邊都要各自重新上傳，不會自動同步。
- **查詢權限檢測**（`app/query_check.py`，`POST /api/admin/users/{id}/query-check`）用使用者的 SP 對已指派模型跑 `EVALUATE ROW("ok", 1)`，結果記在 `UserPbiConfig.check_status/check_message/checked_at`（「使用者 × 模型」層級，因為同一人可能 A 模型通、B 模型不通）。這裡用同步 `httpx.post` 沒問題——是管理員手動觸發、跑在一般 FastAPI 同步端點（thread pool），跟 ticket redeem 同理；MCP tool 裡的 `run_query` 才必須用 async（見上方「查詢有兩種執行方式」）。錯誤翻譯表 `server_query.py` 也共用。結果會在三種情況被 `reset_checks()` 重置成未檢測：改 Azure AD 憑證、PBI 設定的 `workspace_id`/`dataset_id` **真的變動**（送一樣的值不算）。`PUT /users/{id}/pbi-configs` 因此改成差異更新（只刪被取消的、只加新的），整批刪掉重建會把沒變動的模型檢測結果一起洗掉。前端在儲存憑證／指派後自動觸發檢測；錯誤訊息第一行是白話原因、後面附原始錯誤（AADSTS 錯誤碼、Power BI 回應 body），翻譯表在 `query_check.py` 的 `_AAD_HINTS`/`_POWERBI_HINTS`。
- **書籤**（`Bookmark` 表、`app/bookmarks.py`）由 MCP tool（`list_bookmarks`/`save_bookmark`/`delete_bookmark`）與使用者網頁（`/auth/bookmarks`，含匯出匯入）共用同一份邏輯。綁定 `pbi_config_id`，只顯示目前仍被指派的模型的書籤（取消指派是隱藏不是刪除）。`save_bookmark` 同名時**刻意不覆蓋**，回傳 `conflict` 與既有內容，tool 說明要求 AI 先問使用者、同意後才帶 `overwrite=true`。存檔時記下 `model_version`，模型升版後 `possibly_outdated=true`，skill 應改用 `question` 重新生成。每人上限 100 筆（保護小 VM）。刪除使用者或 PBI 設定時一併刪除書籤。

## 版本管理

版號同時寫在兩個地方，**必須一致**：git tag（`v2.0`）與 `main.py` 的 `FastAPI(version=...)`（會顯示在 `/docs` 與 OpenAPI，是 skill 端確認自己對到哪一版的依據）。

**v2.0 起改成兩段式 `主版號.修正號`**（v1.x 期間是「MAJOR = 破壞契約、MINOR = 新增功能」，v1.1～v1.6 都是新增功能）：

| 版號 | 什麼情況 | 例子 |
|------|----------|------|
| 主版號（`v2.0` → `v3.0`） | 一次重大改版：新功能、新能力，或破壞 skill 端契約的改動 | v2.0 伺服器查詢模式 |
| 修正號（`v2.0` → `v2.1`） | hotfix：修 bug、效能、文件、管理後台小調整 | |

主版號不再代表「一定破壞契約」，所以**每個主版號都要跟 skill 開發端講清楚 skill 端要不要改**（跟 skill 端溝通用的文件不放在這個 repo）。「對外契約」指這三個介面：

1. MCP tools（名稱、參數、回傳結構）
2. `POST /api/ticket/redeem`
3. legacy REST `/api/models`、`/api/token`

管理後台 API 與前端只有我們自己用，怎麼改都不算破壞契約。

打 tag 的時機：`main` 到達一個「skill 端可以對著它整合」的穩定點。**破壞契約的改動一定要跟 skill 端協調部署順序**——server 先上會讓還沒遷移的 skill 卡在破壞掉的那一步（v1.0 的情況是卡在拿 token）。不確定能不能同步時，考慮保留舊介面當 deprecated 別名過渡，遷移完再移除；或像 v2.0 的查詢模式一樣做成可逐一使用者切換、預設維持舊行為。

## 分支策略

1. `main` 必須隨時保持可直接部署——VM 是直接 `git pull` 這個分支上線的，任何未完成/未測試的功能不上 `main`。
2. 跟目前開發中大型功能無關的一般性 bug fix、小改動，直接對 `main` 提交，不用等大型功能做完。
3. 大型功能（例如 MCP）開一個專屬 epic 分支（如 `feature/oauth-mcp`），可以橫跨多個階段、多個 session 持續累積工作，不需要每個小階段就急著合併回去。
4. Epic 分支要**定期**把 `main` merge 進來吸收無關的核心修正，避免分岔太久難合併——尤其如果 epic 分支有動到共用核心檔案（如這次 MCP 動到的 `models.py`、`main.py`、`credential.py`、`security.py`），不是獨立新檔案能完全隔開的。
5. Epic 功能穩定到可以正式提供給使用者用時，整個合併回 `main`，分支才算完成任務。
6. Commit message：涉及安全性修正時不描述具體弱點細節，一般功能改動正常描述即可。

## 開發啟動

```bash
# 第一次
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env   # 填入 SERVER_JWT_SECRET 與 ADMIN_SECRET
cd admin-frontend && npm install && cd ..
npm install            # 安裝 concurrently

# 日常
npm run dev            # 同時啟動 uvicorn + Vite dev server
```

## 重要環境變數（.env）

| 變數 | 說明 |
|------|------|
| `SERVER_JWT_SECRET` | 主金鑰，64 字元隨機 hex。JWT 簽發 + AES-256 key derivation，也是 MCP access token 簽章金鑰 |
| `ADMIN_SECRET` | 管理後台登入密碼 |
| `DATABASE_URL` | 預設 `sqlite:///./credential.db` |
| `SITE_DOMAIN` | 對外網域（不可為裸 IP）。Caddy 拿來申請 HTTPS 憑證，也是 OAuth issuer / MCP resource URL 的基礎 |
| `ALLOWED_IPS` | IP 白名單，逗號分隔，留空不限制 |
| `MCP_TICKET_TTL_SECONDS` | MCP 查詢 ticket 效期（秒），預設 300。動態讀取（`ticket.ticket_ttl_seconds()`），非法值/0/負數一律回退預設 |

## 目錄結構

```
app/
  main.py          FastAPI 入口（CORS、SPA static、MCP mount + lifespan、access_logs 每日清理 task）
  security.py      JWT、密碼、AES、PKCE 驗證、MCP token 簽發
  access_log.py    存取歷史寫入共用邏輯（record_access），三個身份驗證點都呼叫這裡
  bookmarks.py     書籤共用邏輯（MCP tool 與 /auth/bookmarks 共用，含匯出匯入格式）
  query_check.py   查詢權限檢測（用使用者 SP 跑最小查詢 + 錯誤翻譯）
  model_versions.py 語意模型版本：配號、目前提供哪一版、刪減項目另存新版本 + DAX 引用分析
  server_query.py  伺服器查詢模式（run_query 的實作：async 打 Power BI、限流、timeout、列數上限）
  system_settings.py 系統設定（/admin/settings）的預設值、驗證、讀寫（含加密的機密設定）
  google_login.py  Google 登入核心：設定、state cookie、id_token 驗證、帳號以 sub 綁定
  models.py        SQLAlchemy ORM（含 OAuth 三張表 + personal_access_tokens + access_logs + access_tickets）
  database.py      SQLAlchemy 設定
  routers/
    auth.py        /auth（使用者，含 /auth/mcp-tokens 自助 PAT CRUD）
    credential.py  /api（Skill legacy），也提供 acquire_powerbi_token 給 ticket redeem 用
    admin.py       /api/admin（管理員）
    oauth.py       /oauth、/.well-known（OAuth 2.1 authorization server）
    google.py      /oauth/google（Google 登入 start/callback/status，user／admin／mcp 三個入口共用）
    mcp.py         /mcp（MCP server + tools：list_models/get_model_detail(mode_id?)/get_query_ticket/run_query/list_bookmarks/save_bookmark/delete_bookmark）
    ticket.py      /api/ticket/redeem（一次性 ticket 換 Power BI access token，給 skill 腳本呼叫）
admin-frontend/    Vue 3 SPA（Element Plus + Pinia）
scripts/
  chunk_model.py   離線工具：將原始 PBI JSON 拆分成 relationships + tables
tests/             pytest（OAuth flow + MCP 協定完整往返測試，跑法見 README）
docs/
  plan.md          初期規劃文件（歷史參考）
```

## 前端路由規劃

```
/login              使用者登入
/register           使用者自助註冊
/dashboard          使用者登入後首頁（查看憑證狀態、領取 key，連結到 /mcp-tokens）
/bookmarks          我的書籤（查看、刪除、匯出匯入；書籤本身由 skill 透過 MCP tool 存入）
/mcp-tokens         MCP 連線設定：手動取得 OAuth 用戶端 ID（Gemini 類）＋ Personal Access Token 自助管理（跟 PBI_MASK_KEY UI 刻意分開，避免混淆兩種機制）

/admin                  重導向至 /admin/login
/admin/login            管理員登入
/admin/users            使用者管理（管理員）
/admin/pbi-configs      PBI 設定列表（管理員，僅建立/刪除）
/admin/pbi-configs/:id  PBI 設定詳情（管理員，Tab：基本設定/語意模型版本/篩選規則/查詢模式/篩選欄位別名，一站式管理，取代原本獨立的 /admin/model）
                        後三個 Tab 預設是表單（admin-frontend/src/components/pbi/），可切換「以 JSON 編輯」；表名/欄位下拉來自
                        GET /api/admin/pbi-configs/{id}/schema（預設 MCP 提供中的版本，可用 ?version= 改看別版）。畫面上的中文名稱可隨意改，JSON key 是 skill 契約不能動

/admin/access-logs      存取歷史查詢／匯出（管理員）
/admin/settings         系統設定（管理員，側欄底部、登出鈕上方；Tab：伺服器查詢、登入與註冊（允許網域＋Google 登入），之後加 Azure AD 代管）
```

管理員與使用者的 JWT 過期時，`admin-frontend/src/api/http.ts` 的 axios response 攔截器會在收到 401 時清除 token 並導回對應登入頁（管理員 → `/admin/login`）。**修改前端後必須執行 `npm run build --prefix admin-frontend` 重新產生 `dist/`**，否則 FastAPI 會繼續 serve 舊的靜態檔案，導致行為與原始碼不一致（例如導向錯誤的登入頁）。

## Docker 部署

```dockerfile
# 建置前端
RUN npm ci --prefix admin-frontend && npm run build --prefix admin-frontend
# 啟動後端（會自動 serve dist/）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

`admin-frontend/dist/` 存在時，FastAPI 自動 mount 靜態檔案並加 catch-all 回傳 `index.html`。

服務前面掛 [Caddy](https://caddyserver.com/)（見 [Caddyfile](Caddyfile)）做 TLS termination，自動跟 Let's Encrypt 要憑證並續約。`app` 容器改成 `expose`、不直接對外發布 port，對外只開 80/443，一律經過 Caddy 反向代理——**這代表 `.env` 一定要有 `SITE_DOMAIN`**（不能是裸 IP，沒域名可先用 `<IP 把 . 換成 ->.sslip.io` 頂著），Caddy 第一次啟動需要 80/443 對外可連才能完成 ACME 驗證。改動 `docker-compose.yml`/`Caddyfile`/新增 router 後要 `docker compose up --build -d`（單純 `up` 不會重建 image）。
