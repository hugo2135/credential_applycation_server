[![CI/CD](https://github.com/hugo2135/credential_applycation_server/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/hugo2135/credential_applycation_server/actions/workflows/ci-cd.yml)
# PBI Credential 申請程式

管理使用者身份、發放 Power BI 存取憑證，並集中管理語意模型分發的 FastAPI 服務，附帶 Vue 3 管理後台與使用者自助頁面。目前版本：**v3.6**。

## 架構概覽

```
FastAPI 後端
  /auth/*        → 使用者自助（註冊、登入、書籤、MCP token、領取 PBI_MASK_KEY）
  /api/*         → Skill legacy 呼叫（取得 Azure AD token & 語意模型，逐步淘汰中）
  /api/ticket/*  → 一次性 ticket 兌換 Power BI access token（給 skill 的查詢腳本用）
  /api/admin/*   → 管理後台 API（CRUD、模型上傳、系統設定）
  /oauth/*       → OAuth 2.1 授權伺服器（給 MCP connector 用，DCR/authorize/token）＋ Google 登入（/oauth/google/*）
  /.well-known/* → OAuth / MCP metadata（RFC 8414、RFC 9728）
  /mcp           → MCP server（Streamable HTTP，Bearer token 保護）

Vue 3 SPA（同一 origin）
  /login, /register, /dashboard, /bookmarks, /mcp-tokens → 使用者頁面
  /admin/login, /admin/*                                 → 管理員後台
```

前端頁面路徑 `/admin/*` 與後端管理 API 路徑 `/api/admin/*` 刻意分開，避免整頁重整／直接輸入網址時，請求被同名後端路由攔截而拿到 JSON 而非 SPA 頁面。

**Skill 端的兩種整合方式**：
- **MCP（推薦，新開發用這個）**：Claude／其他支援 MCP 的 client 透過 `/mcp` 走 OAuth 連線，不需要使用者手動申請、複製、貼上任何金鑰。
- **REST API + PBI_MASK_KEY（legacy）**：`/api/*` 這組端點仍保留運作，但屬於舊流程，新 skill 開發不建議再串這條路——在 Claude Apps 的 sandbox 環境下，本機寫入的 `PBI_MASK_KEY` 每次對話都會消失，這正是導入 MCP 的原因。

**MCP 的兩種查詢方式**（v2.0，管理員在 `/admin/users` 逐一或批次切換，使用者層級）：
- **腳本查詢（`edge`，預設）**：AI 端的查詢腳本拿一次性 ticket 換 token，自己直接打 Power BI。需要 code execution，且沙盒要放行 `SITE_DOMAIN` 與 `api.powerbi.com`。
- **伺服器查詢（`server`）**：MCP tool `run_query` 由伺服器代查，結果直接交給 AI。不需要任何網路設定，也是唯一可信的「誰查了什麼」稽核來源；代價是結果會進入對話上下文，所以有列數上限。

### 安全設計重點

- 每位使用者各自持有 Azure AD Service Principal 憑證（Tenant ID / Client ID / Client Secret）
- Client Secret 以 AES-256-GCM 加密儲存，**不以任何形式傳送給 Skill**
- Power BI access token 不經 MCP 回傳：MCP 只發一次性 ticket，由查詢腳本兌換，token 不會進入對話上下文
- PBI_MASK_KEY、refresh token、Personal Access Token、ticket 都只存 hash，明文僅在產生時出現一次
- 登入累積 5 次密碼錯誤鎖定帳號，只能由管理員解鎖
- Google 登入以 `hd` claim 檢查公司網域、以 `sub` 綁定帳號（不用 email，避免離職者的 email 被重新分配後被繼承）

## 快速啟動

**環境需求：** Python 3.11+、Node.js 18+

### 第一次設定

```bash
# Python 虛擬環境
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux
pip install -r requirements.txt

# 環境變數
cp .env.example .env
# 編輯 .env，填入 SERVER_JWT_SECRET 與 ADMIN_SECRET

# Node（前端 + concurrently）
cd admin-frontend && npm install && cd ..
npm install
```

### 開發（一行啟動）

```bash
npm run dev
```

同時啟動後端（`http://localhost:8000`）與前端 Vite dev server（`http://localhost:5173`）。
API 文件：`http://localhost:8000/docs`

本機開發 `SITE_DOMAIN` 可以留空，OAuth issuer 會改用 `http://localhost:8000`。

### 正式部署（Docker）

```bash
docker compose up -d
```

詳見下方 [Docker 部署](#docker-部署) 章節。

## 環境變數

| 變數 | 說明 |
|------|------|
| `SERVER_JWT_SECRET` | 主要金鑰，64 字元隨機 hex。JWT 簽發 + AES-256-GCM key derivation，也是 MCP access token 的簽章金鑰。**遷移主機時必須沿用原值**，否則 DB 裡加密的 Azure AD／Google client secret 都解不開 |
| `ADMIN_SECRET` | 管理後台備援登入密碼（新部署還沒有管理員帳號、或 Google 設定壞掉時用） |
| `DATABASE_URL` | 資料庫連線字串（預設 `sqlite:///./credential.db`；Docker 部署由 Dockerfile 指定） |
| `ALLOWED_IPS` | IP 白名單，逗號分隔。留空表示不限制（例：`1.2.3.4,5.6.7.8`）。`/oauth/`、`/.well-known/`、`/mcp`、`/api/ticket/` 不受限制 |
| `SITE_DOMAIN` | 對外網域（不能是裸 IP），Caddy 用來申請 HTTPS 憑證，也是 OAuth issuer / MCP resource URL / Google callback 的基礎。沒有網域可先用 `<IP 把 . 換成 ->.sslip.io` |
| `MCP_TICKET_TTL_SECONDS` | MCP 查詢 ticket 效期（秒），預設 300。ticket 發出到腳本兌換之間會夾雜使用者按權限確認的時間，訂太短會讓「晚幾十秒才按允許」變成查詢失敗 |
| `ALLOWED_EMAIL_DOMAINS` | 選填。允許註冊的 email 網域，只在後台「系統設定 → 登入與註冊」還沒設定網域清單時才會用到 |

產生安全的隨機金鑰：
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

## 前端入口

| 網址 | 對象 | 說明 |
|------|------|------|
| `/login` | 使用者 | 帳密或 Google 登入，取得 8 小時 session |
| `/register` | 使用者 | 帳密註冊（等待管理員開通，僅限公司網路），或用 Google 直接建立並開通 |
| `/dashboard` | 使用者 | 查看帳號狀態、領取 PBI_MASK_KEY |
| `/bookmarks` | 使用者 | 我的書籤（查看、刪除、匯出匯入；書籤由 skill 透過 MCP tool 存入） |
| `/mcp-tokens` | 使用者 | MCP 連線設定：手動取得 OAuth 用戶端 ID（Gemini 這類不做 DCR 的 client）、產生／撤銷 Personal Access Token（Antigravity 這類不支援 OAuth 的 client） |
| `/admin/login` | 管理員 | 管理員帳號登入（帳密或 Google），可切換為 ADMIN_SECRET 登入。閒置 1 小時自動登出，有操作就續期，登入起算最多 12 小時 |
| `/admin/users` | 管理員 | 使用者管理（開通、Azure AD 憑證、指派模型、查詢權限檢測、查詢方式、管理員權限、Google 綁定） |
| `/admin/pbi-configs` | 管理員 | PBI 設定列表（建立／刪除） |
| `/admin/pbi-configs/{id}` | 管理員 | PBI 設定詳情（Tab：基本設定／語意模型版本／篩選規則／查詢模式／篩選欄位別名，一站式管理） |
| `/admin/access-logs` | 管理員 | 存取歷史查詢／匯出 CSV（可依 email、路徑樹狀多選篩選；含伺服器查詢的 DAX、錯誤原因、耗時，保留 90 天） |
| `/admin/settings` | 管理員 | 系統設定（Tab：伺服器查詢、登入與註冊） |

## API 端點

### Skill API（legacy，需 `Authorization: Bearer <PBI_MASK_KEY>`）

| 方法 | 路徑 | 說明 |
|------|------|------|
| GET | `/api/models` | 回傳使用者所有可存取的語意模型（目前提供中的版本） |
| GET | `/api/token?pbi_config_id=<id>` | Server 向 Azure AD 換取 access token，回傳給 Skill |

`GET /api/token` 回傳格式：
```json
{
  "access_token": "eyJ...",
  "token_type": "Bearer",
  "expires_in": 3599,
  "workspace_id": "...",
  "dataset_id": "...",
  "model_version": 5
}
```

Skill 用 `access_token` + `workspace_id` + `dataset_id` 直接對 Power BI Execute Queries API 執行 DAX 查詢。

> ⚠️ 上面這兩支是 **legacy** 端點，新的 skill 整合請改走下方的 MCP。

### OAuth（`/oauth/*`、`/.well-known/*`）— 給 MCP connector 用

| 方法 | 路徑 | 說明 |
|------|------|------|
| GET | `/.well-known/oauth-authorization-server` | RFC 8414 metadata |
| GET | `/.well-known/oauth-protected-resource`（含 `/mcp` 後綴版本） | RFC 9728 metadata，指向本 server 當 authorization server |
| POST | `/oauth/register` | Dynamic Client Registration（RFC 7591），public client，不需 secret |
| GET / POST | `/oauth/authorize` | 登入（帳密或 Google）+ 同意畫面，核准後發 authorization code。頁面上有註冊連結 |
| POST | `/oauth/token` | `authorization_code`（PKCE S256 必要）或 `refresh_token` grant，換 access token。也接受 HTTP Basic 帶 client_id（密鑰忽略） |

Access token 是 1 小時效期的 JWT；refresh token 90 天效期、每次使用會輪換（舊的立即失效）。帳號必須是開通狀態才能在 `/oauth/authorize` 登入成功——OAuth 這層不會繞過帳號審核（Google 登入建立的帳號可設定為自動開通）。

### Google 登入（`/oauth/google/*`，v3.0）

| 方法 | 路徑 | 說明 |
|------|------|------|
| GET | `/oauth/google/status` | Google 登入是否已啟用（前端決定要不要顯示按鈕） |
| GET | `/oauth/google/start?flow=user\|admin\|mcp` | 導向 Google 登入 |
| GET | `/oauth/google/callback` | Google 登入完成後的回呼，三個入口共用。這個網址要填進 GCP OAuth 用戶端的「已授權的重新導向 URI」 |

設定（用戶端 ID／密鑰、允許網域、自動開通、自動綁定同 email 帳號）都在 `/admin/settings` 的「登入與註冊」Tab，client secret 加密存在 DB。帳號以 Google 的 `sub` 綁定；已綁定 Google 的帳號不能再用帳密登入，管理員在 `/admin/users` 解除綁定後原密碼恢復可用。管理員入口只接受已存在且具管理員權限的帳號，不會建立帳號。

### MCP（`/mcp`，Bearer 保護）

| Tool | 參數 | 說明 |
|------|------|------|
| `list_models` | 無 | 列出使用者可存取的模型（輕量版：id、名稱、說明、表數量、`query_modes`） |
| `get_model_detail` | `pbi_config_id`、`mode_id`（選填） | 取得完整 relationships + tables 結構，含 `workspace_id`/`dataset_id`/`filters`/`column_aliases`/`query_execution`。帶 `mode_id` 時只回該「資料曝光範圍模式」設定的表，且該模式的篩選規則會疊加成一筆 `alwaysApply` filter profile |
| `get_query_ticket` | `pbi_config_id`、`dax`（選填） | **腳本查詢模式**。核發一次性 ticket（`ticket`/`redeem_url`/`expires_in`，短效、單次使用），不直接回傳 access token。`dax` 是 skill 自行申報要查的 DAX，記進存取歷史 |
| `run_query` | `pbi_config_id`、`dax` | **伺服器查詢模式**。伺服器代為執行 DAX 並回傳結果（見下方） |
| `list_bookmarks` | `pbi_config_id`（選填） | 列出使用者的書籤（常用查詢）。模型升版後 `possibly_outdated=true` |
| `save_bookmark` | `pbi_config_id`、`title`、`dax`、`question`（選填）、`overwrite`（選填） | 存書籤。同名時不覆蓋，回傳 `conflict`，AI 要先問使用者、同意後才帶 `overwrite=true`。每人上限 100 筆 |
| `delete_bookmark` | `bookmark_id` | 刪除書籤 |

兩種查詢方式互斥：`server` 使用者呼叫 `get_query_ticket`、`edge` 使用者呼叫 `run_query` 都會被拒，拒絕訊息會指向另一個 tool。

**`run_query` 的回傳與截斷**：每個 `EVALUATE` 一筆 table，含 `columns`、`row_count`、`truncated`、`truncated_reason`、`rows`（截斷標記排在 `rows` 前面，client 端從尾巴截斷過長的回傳時也還看得到）。`truncated_reason`：
- `max_rows`：超過伺服器的列數上限（`/admin/settings` 設定，預設 1000，最高可設 10 萬）。
- `powerbi_row_limit`／`powerbi_byte_limit`（v3.3）：超過 Power BI 單次查詢上限（10 萬列或 100 萬個值／15MB）。Power BI 這時照樣回 HTTP 200 只給部分資料，伺服器掃回應裡的 `DaxRowCountNotSupported`／`DaxByteCountNotSupported` 判斷，`row_count` 不是總數。

截斷時 tool 說明要求 AI 先告知使用者，再**詢問使用者**要不要改成分批查詢（並說明額外 token 消耗跟總列數成正比），同意後才用 `WINDOW` 逐批呼叫。

伺服器查詢的實作規則（避免卡住 event loop）：打 Power BI 一律 `httpx.AsyncClient`、MSAL 換 token 丟 thread、同時查詢數有上限（超過排隊）、整段含排隊有 timeout，await 期間不握 DB session。這三個參數也在 `/admin/settings` 調整，改完立即生效。

`/mcp` 的 Bearer token 接受兩種：OAuth 核發的 access token，或使用者自己在 `/mcp-tokens` 產生的 Personal Access Token（`pat_` 開頭，無到期時間，撤銷前一直有效）。後者是給不會自動走 OAuth 流程、需要手動貼上固定 token 的 MCP client 用。

### Ticket 兌換（`/api/ticket/*`）— 給 Skill 的查詢腳本用

| 方法 | 路徑 | 驗證 | 說明 |
|------|------|------|------|
| POST | `/api/ticket/redeem` | ticket 本身 | 用 `get_query_ticket` 發的一次性 ticket 換 Power BI access token（`access_token`/`token_type`/`expires_in`） |

不需要其他身份驗證——ticket 就是憑證（單次使用、短效、DB 只存 hash；效期由 `MCP_TICKET_TTL_SECONDS` 控制，預設 300 秒）。跟 Azure AD 換 token 是在兌換當下才做，所以 `access_tickets` 表任何時候都不含可直接使用的憑證。這條路徑在 `main.py` 列為 IP 白名單豁免，因為它是給使用者機器／沙盒上的腳本呼叫的，不可能在內網。

### 使用者 API（`/auth/*`）

| 方法 | 路徑 | 驗證 | 說明 |
|------|------|------|------|
| POST | `/auth/register` | 無 | 帳密註冊新帳號（受允許網域限制） |
| POST | `/auth/login` | 無 | 帳密登入，回傳 8 小時 user session JWT（已綁定 Google 的帳號會被拒） |
| GET | `/auth/me` | Bearer user JWT | 查看帳號狀態與 key 領取狀況 |
| POST | `/auth/mask-key` | Bearer user JWT | 領取 PBI_MASK_KEY（僅顯示一次） |
| POST | `/auth/mcp-tokens` | Bearer user JWT | 產生 MCP Personal Access Token（僅顯示一次） |
| GET | `/auth/mcp-tokens` | Bearer user JWT | 列出自己的 token（不含明文） |
| DELETE | `/auth/mcp-tokens/{id}` | Bearer user JWT | 撤銷自己的 token |
| POST | `/auth/oauth-clients` | Bearer user JWT | 貼上 MCP client 的重新導向 URI，取得 OAuth 用戶端 ID（同一 URI 一律回同一個 ID） |
| GET | `/auth/bookmarks` | Bearer user JWT | 列出自己的書籤 |
| GET | `/auth/bookmarks/export` | Bearer user JWT | 匯出書籤 |
| POST | `/auth/bookmarks/import` | Bearer user JWT | 匯入書籤 |
| DELETE | `/auth/bookmarks/{id}` | Bearer user JWT | 刪除書籤 |

### 管理員 API（`/api/admin/*`）

| 方法 | 路徑 | 說明 |
|------|------|------|
| POST | `/api/admin/login/password` | 管理員帳號帳密登入（需具管理員權限，共用登入鎖定規則），回傳 admin JWT（閒置 1 小時過期，快到期時管理 API 會在 `X-Refreshed-Token` header 附新的，登入起算最多 12 小時） |
| POST | `/api/admin/login` | 輸入 ADMIN_SECRET 登入（備援） |
| GET | `/api/admin/users` | 列出所有使用者 |
| PATCH | `/api/admin/users/activate` | 開通／停用帳號、設到期日 |
| PATCH | `/api/admin/users/{id}/credentials` | 設定 Azure AD 憑證（Tenant / Client / Secret，可選填 `client_secret_expires_at` 供到期警示） |
| PUT | `/api/admin/users/{id}/pbi-configs` | 指派語意模型（多個，差異更新） |
| POST | `/api/admin/users/{id}/query-check` | 查詢權限檢測：用使用者的 SP 對已指派模型跑最小查詢，錯誤翻成白話 |
| PATCH | `/api/admin/users/{id}/admin` | 授予／移除管理員權限（不能移除自己的） |
| DELETE | `/api/admin/users/{id}/google-link` | 解除 Google 綁定（原密碼恢復可用） |
| POST | `/api/admin/users/{id}/reset-mask-key` | 重設 PBI_MASK_KEY（清除 hash，使用者重新領取） |
| POST | `/api/admin/users/{id}/unlock` | 解除登入失敗鎖定 |
| DELETE | `/api/admin/users/{id}` | 刪除使用者 |
| GET | `/api/admin/users/{id}/mcp-tokens` | 查看該使用者的 MCP Personal Access Token 清單（不含明文） |
| DELETE | `/api/admin/users/{id}/mcp-tokens/{token_id}` | 撤銷該使用者的指定 token |
| POST | `/api/admin/users/batch-activate` | 批次開通／停用多位使用者 |
| PUT | `/api/admin/users/batch-pbi-configs` | 批次指派 PBI 設定給多位使用者（只新增，不移除既有指派） |
| POST | `/api/admin/users/batch-query-execution` | 批次切換查詢方式（`edge`／`server`） |
| POST | `/api/admin/users/batch-delete` | 批次刪除多位使用者 |
| GET | `/api/admin/access-logs/filters` | 篩選選項：歷史紀錄裡出現過的 email 與路徑（路徑中的 ID 合併成 `{id}`） |
| GET | `/api/admin/access-logs` | 查詢存取歷史（可依 email、路徑（皆可多選）、auth_method、時間區間篩選，只留 90 天） |
| GET | `/api/admin/access-logs/export` | 匯出存取歷史為 CSV（含 `query_text`、`error`、`duration_ms`） |
| GET / PUT | `/api/admin/settings` | 讀取／更新系統設定（伺服器查詢參數、新使用者預設查詢方式、允許網域、Google 登入） |
| GET | `/api/admin/pbi-configs` | 列出所有 PBI 設定 |
| GET | `/api/admin/pbi-configs/{id}` | 取得單一 PBI 設定（詳情頁用） |
| GET | `/api/admin/pbi-configs/{id}/schema` | 表名／欄位清單（給篩選規則等表單的下拉選單，預設 MCP 提供中的版本，可用 `?version=` 改看別版） |
| POST | `/api/admin/pbi-configs` | 建立 PBI 設定（僅 `name`，其餘欄位建立後在詳情頁設定） |
| PATCH | `/api/admin/pbi-configs/{id}` | 更新 PBI 設定（`workspace_id`/`dataset_id`/`filters`/`query_modes`/`column_aliases`，只更新有帶的欄位） |
| PUT | `/api/admin/pbi-configs/{id}/active-version` | 指定 MCP／legacy API 提供哪一版語意模型（不指定 = 跟隨最新版） |
| POST | `/api/admin/pbi-configs/{id}/duplicate` | 複製 PBI 設定（連同設定與目前提供中的那一版語意模型，複製後兩份彼此獨立） |
| PATCH | `/api/admin/pbi-configs/batch-update` | 批次修改多筆 PBI 設定（僅開放 `workspace_id`/`dataset_id`/`column_aliases`，`filters`/`query_modes` 刻意不給批次覆蓋） |
| DELETE | `/api/admin/pbi-configs/{id}` | 刪除 PBI 設定（含關聯語意模型與書籤） |
| POST | `/api/admin/model/upload` | 上傳語意模型（接受原始 PBI JSON） |
| GET | `/api/admin/model/versions` | 列出所有版本 |
| GET | `/api/admin/model/versions/{id}` | 取得指定版本的表名清單 |
| GET | `/api/admin/model/versions/{id}/content` | 取得指定版本的完整內容（刪減項目用） |
| GET | `/api/admin/model/versions/{id}/export` | 匯出指定版本 |
| PATCH | `/api/admin/model/versions/{id}` | 更新版本名稱 |
| POST | `/api/admin/model/versions/{id}/derive` | 刪減表／欄位／量值，另存成新版本（原版本不動） |
| DELETE | `/api/admin/model/versions/{id}` | 刪除指定版本（指定提供中的版本不能刪） |

## 使用者開通流程

```
1. 使用者註冊：
   - 帳密：在公司網路內前往 /register 申請，等待管理員在 /admin/users 開通
   - Google：在 /register、/login 或 MCP 授權頁選 Google 登入，帳號直接建立並開通（可在系統設定關閉自動開通）
2. 管理員設定 Azure AD 憑證（Tenant ID / Client ID / Client Secret）
3. 管理員指派一或多個 PBI 設定給使用者，系統自動跑查詢權限檢測
4. 視需要切換查詢方式（腳本查詢／伺服器查詢）
5. 使用者連 MCP：支援 OAuth 的 client（如 Claude）直接連線；要手動填用戶端 ID 的 client（如 Gemini）到 /mcp-tokens 取得 ID；
   不支援 OAuth 的 client（如 Antigravity）到 /mcp-tokens 產生 Personal Access Token
6. （legacy）使用者前往 /dashboard 領取 PBI_MASK_KEY（僅顯示一次）
```

Google 登入建立的帳號沒有 Azure AD 憑證、也沒有指派模型，在管理員完成第 2、3 步之前照樣查不了。

## 管理員帳號

管理員帳號就是一般使用者帳號加上「管理員權限」（v3.1）。第一次部署時用 ADMIN_SECRET 登入後台，到 `/admin/users` 替自己的帳號勾選管理員權限，之後就能用帳密或 Google 登入後台。ADMIN_SECRET 永遠保留作為備援。

## 語意模型版本

管理員在 PBI 設定詳情頁（`/admin/pbi-configs/{id}` 的「語意模型版本」Tab）可：
- 上傳原始 Power BI JSON（`clientDataModel` 格式），後端自動解析；計算表與計算欄位會保留 DAX 公式，格式不符時會說明錯在哪、怎麼修
- 為版本命名、匯出版本
- 指定 MCP 提供哪一版（預設跟隨最新版），新版本上傳後可以先驗證再切換
- 「刪減項目」：從某版刪除不想讓 AI 看到的表／欄位／量值，另存成新版本；引用到被刪除項目的量值會列出提醒
- 刪除不需要的版本（版本號不會重複使用）

本地驗證解析結果：
```bash
python scripts/chunk_model.py path/to/model.json [--zip]
# 輸出至 ./output/relationships.json 與 ./output/tables/，並印出摘要（表／欄位／量值／關聯數、找不到公式的計算欄位）
# --zip 另外打包成 <檔名>_semantic_model.zip
```

## 資料模型

| 資料表 | 說明 |
|--------|------|
| `users` | 帳號、密碼 hash、mask_key hash、Azure AD 憑證（AES-256-GCM 加密）、`client_secret_expires_at`（secret 到期日，供列表提前警示）、啟用狀態、到期時間、`failed_login_attempts`、`query_execution`（查詢方式）、`is_admin`、`google_sub`（Google 綁定） |
| `pbi_config` | Power BI 連線設定（workspace_id、dataset_id、`filters` 篩選規則、`query_modes` 資料曝光範圍模式、`column_aliases` 重點欄位別名、`active_model_version` 提供中的版本） |
| `user_pbi_configs` | 使用者與 PBI 設定的多對多指派關係，含查詢權限檢測結果 |
| `model_chunks` | 語意模型版本（版本號、名稱、pbi_config_id、relationships JSON、tables JSON、`derived_from_version`） |
| `oauth_clients` | MCP connector 透過 DCR 註冊的 client（public client，不存 secret） |
| `oauth_authorization_codes` | 短效期一次性 authorization code（PKCE challenge、5 分鐘過期、用過即作廢） |
| `oauth_refresh_tokens` | 長效 refresh token（只存 hash，90 天效期，每次使用輪換） |
| `personal_access_tokens` | MCP Personal Access Token（只存 hash，無到期時間，給不支援 OAuth 的 MCP client 用） |
| `access_tickets` | 一次性查詢 ticket（只存 hash，短效、用過即廢）。**刻意不存 access token**——跟 Azure AD 換 token 是在兌換當下才做 |
| `bookmarks` | 使用者書籤（綁定 PBI 設定，記錄存檔時的模型版本） |
| `access_logs` | 存取歷史（誰、何時、用哪種方式、打了哪個路徑、對象、DAX、錯誤原因、耗時），只留 90 天，`main.py` 背景 task 每天清理 |
| `system_settings` | 系統設定（key-value，值存 JSON；Google client secret 加密存放） |

## Docker 部署

```bash
# 建立資料目錄（SQLite 持久化）
mkdir -p data

# 設定環境變數
cp .env.example .env
# 編輯 .env，記得填 SITE_DOMAIN（Caddy 用來自動申請 HTTPS 憑證，不能是裸 IP）

# 啟動
docker compose up -d

# 查看 log
docker compose logs -f
```

全新的 Ubuntu VM（例如 Oracle Cloud）也可以用 `scripts/setup-vm.sh` 一次完成 swap、Docker、防火牆、clone 專案、互動式建立 `.env` 與啟動。

服務前面掛了 [Caddy](https://caddyserver.com/) 做 TLS termination，自動跟 Let's Encrypt 要憑證並自動續約（設定見 [Caddyfile](Caddyfile)）。對外只開 80/443，`app` 容器的 8000 port 不再直接對外暴露，一律經過 Caddy 反向代理。第一次啟動時 Caddy 需要 80/443 對外可連才能完成 ACME 驗證，記得 VM 防火牆/安全群組要開這兩個 port。

> ⚠️ **`docker compose up` 不能在沒有 `.env` 的情況下直接跑**（實測過，`git clone` 完立刻 `docker compose up --build -d` 會直接失敗：`env file .env not found`）。`.env` 一定要先建立好，且 `SITE_DOMAIN` 不能留空——留空的話 `app` 容器會正常啟動，但 `caddy` 容器會一直重啟（`unrecognized global option: reverse_proxy`，因為網域展開成空字串讓 Caddyfile 解析失敗）。

更新部署（push 到 `main` 時 GitHub Actions 會在測試通過後自動執行）：
```bash
git pull
docker compose up --build -d
docker image prune -f
```

**更換 `SITE_DOMAIN`** 時，伺服器端改 `.env` 後 `docker compose up -d --force-recreate` 即可，資料不受影響；但記得舊網址的 MCP connector 要重新加入、GCP OAuth 用戶端要加上新的重新導向 URI、腳本查詢模式的使用者要把新網域加進 network egress 白名單。

**遷移主機**：停掉 `app` 後打包 `.env` 與 `data/`，在新主機 clone 同一個 tag、解開後啟動。`SERVER_JWT_SECRET` 必須沿用原值。備份檔含所有使用者的加密憑證與主金鑰，請用安全管道傳送。

## 專案結構

```
├── app/
│   ├── main.py           FastAPI 入口（CORS、SPA 靜態服務、DB migration、IP 白名單、MCP mount + lifespan、access_logs 每日清理）
│   ├── database.py       SQLAlchemy 設定
│   ├── models.py         ORM 資料模型
│   ├── security.py       密碼 hash、JWT 簽發、AES 加解密、PKCE 驗證、MCP token 簽發
│   ├── access_log.py     存取歷史寫入共用邏輯，供各路由的身份驗證點呼叫
│   ├── bookmarks.py      書籤共用邏輯（MCP tool 與 /auth/bookmarks 共用）
│   ├── google_login.py   Google 登入核心（設定、state cookie、id_token 驗證、以 sub 綁定帳號）
│   ├── model_versions.py 語意模型版本（配號、提供中的版本、刪減項目 + DAX 引用分析）
│   ├── query_check.py    查詢權限檢測（最小查詢 + 錯誤翻譯）
│   ├── server_query.py   伺服器查詢模式（async 打 Power BI、限流、timeout、列數上限、截斷偵測）
│   ├── system_settings.py 系統設定的預設值、驗證、讀寫（含加密的機密設定）
│   └── routers/
│       ├── auth.py       /auth 路由（使用者）
│       ├── credential.py /api 路由（Skill legacy，也提供 acquire_powerbi_token）
│       ├── admin.py      /api/admin 路由（管理員）
│       ├── oauth.py      /oauth、/.well-known 路由（OAuth 2.1 authorization server）
│       ├── google.py     /oauth/google 路由（Google 登入）
│       ├── ticket.py     /api/ticket 路由（一次性 ticket 兌換）
│       └── mcp.py        /mcp 路由（MCP server + tools）
├── admin-frontend/       Vue 3 SPA（Element Plus + Pinia）
├── scripts/
│   ├── chunk_model.py    PBI JSON 解析核心（後端 import + CLI 兩用）
│   └── setup-vm.sh       新 Ubuntu VM 初始化（Docker、防火牆、clone、.env、啟動）
├── tests/                pytest 套件
├── docs/
│   └── plan.md           初期規劃文件（歷史參考）
├── .github/workflows/    CI/CD（測試、前端 build、push 到 main 時自動部署）
├── Dockerfile
├── docker-compose.yml
├── Caddyfile             TLS termination（Let's Encrypt 自動憑證）
├── package.json          concurrently dev script（npm run dev）
├── requirements.txt
├── requirements-dev.txt  requirements.txt + pytest
└── .env.example
```

## 測試

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

要用 `python -m pytest`，不要用裸的 `pytest`：repo 沒有 pytest 的 pythonpath 設定，裸 `pytest` 會 import 不到 `app`。

涵蓋完整 OAuth flow（DCR → authorize → PKCE → token → refresh 輪換 → 重放防護）、完整 MCP 協定往返（真實啟動 uvicorn + `mcp` client SDK 連線、list tools、call tool、權限檢查）、伺服器查詢（限流、timeout、截斷偵測，Power BI 以 mock 取代）、Google 登入（mock 掉 Google token endpoint）與管理員帳號登入。

## 版本說明

版號同時寫在 git tag 與 `main.py` 的 `FastAPI(version=...)`（顯示在 `/docs`）。v2.0 起為「主版號.修正號」：主版號 = 重大改版，修正號 = hotfix。「skill 端」欄指 MCP tools、`/api/ticket/redeem`、legacy REST 這三個對外介面要不要跟著改。

| 版本 | 日期 | 內容 | skill 端 |
|------|------|------|----------|
| v3.6 | 2026-12-17 | 管理後台改成閒置 1 小時才登出：有操作（打 API）就自動續期，登入起算最多 12 小時；續期時重新檢查帳號仍是開通的管理員 | 不用改 |
| v3.5 | 2026-12-07 | 語意模型解析換成新版 `chunk_model.py`：保留計算表（`expression`／`isCalculated`）與計算欄位（`isCalculated`＋`expression`）的 DAX；格式不符時上傳會說明錯在哪、怎麼修；沒有任何欄位或量值的模型不再接受上傳 | 不用改（`get_model_detail` 新增欄位，舊版本需重新上傳才有） |
| v3.4 | 2026-12-07 | 存取歷史的 email 改成從歷史紀錄挑選（可多選），新增可展開的路徑篩選（例如只看 `run_query`／`get_query_ticket`／ticket 兌換），匯出 CSV 套用同樣篩選 | 不用改 |
| v3.3 | 2026-11-27 | 伺服器查詢偵測 Power BI 單次查詢上限（`DaxRowCountNotSupported`／`DaxByteCountNotSupported`），新增 `truncated_reason`，截斷標記移到 `rows` 前面；截斷時 AI 先告知、再詢問使用者是否分批查詢。README 補齊到 v3.3 | 不用改（新增欄位），建議 SKILL.md 補截斷時的詢問範例 |
| v3.2 | 2026-11-27 | 伺服器查詢「每個結果最多回傳列數」可設定上限從 1 萬放寬到 10 萬（預設仍 1000） | 不用改 |
| v3.1 | 2026-11-23 | 管理員帳號：一般帳號加上管理員權限，可用帳密或 Google 登入後台，ADMIN_SECRET 保留為備援 | 不用改 |
| v3.0 | 2026-11-23 | Google 登入（限定公司網域、以 `sub` 綁定、可自動開通／自動綁定同 email 帳號），MCP 授權頁加入 Google 登入與註冊連結，允許網域改在系統設定管理 | 不用改 |
| v2.1 | 2026-11-12 | MCP tool 被拒絕的呼叫記為失敗，存取歷史記錄耗時 | 不用改 |
| v2.0 | 2026-11-12 | 伺服器查詢模式 `run_query`（使用者層級切換 edge／server）、`get_query_ticket` 選填 `dax`、存取歷史記錄 DAX、系統設定頁 | 不用改也能用（預設 edge）；要支援 server 模式需改用 `run_query` |
| v1.6 | 2026-11-10 | 指定 MCP 提供哪一版語意模型、刪減表／欄位／量值另存新版本 | 不用改 |
| v1.5 | 2026-11-10 | 欄位別名新增欄位本身的 `aliases`、未儲存離開提醒 | 可選：讀取 `column_aliases[].aliases` |
| v1.4 | 2026-11-10 | 篩選規則／查詢模式／欄位別名改成表單編輯 | 不用改 |
| v1.3 | 2026-11-04 | MCP tools 檢查帳號到期日，可清除到期日 | 不用改 |
| v1.2 | 2026-11-04 | ticket 兌換失敗也記進存取歷史 | 不用改 |
| v1.1 | 2026-10-28 | 書籤（MCP tools + `/bookmarks`）、查詢權限檢測、手動取得 OAuth 用戶端 ID | 可選：使用書籤 tools |
| v1.0 | 2026-08-11 | MCP 改為一次性 ticket（`get_query_ticket` + `/api/ticket/redeem`），不再回傳 access token | **要改**（破壞契約） |

> 開發者請參閱 [CLAUDE.md](CLAUDE.md) 取得認證設計、關鍵安全細節與啟動流程。
