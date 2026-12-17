import csv
import io
import os
import json
import re
import secrets as _secrets
from datetime import datetime
from typing import Any, Literal, Optional

from fastapi import Query
from fastapi import Response

from fastapi import APIRouter, Depends, HTTPException, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.model_versions import (
    allocate_model_version,
    apply_removal,
    find_broken_measures,
    serving_chunk,
    serving_model_version,
)
from app.models import AccessLog, Bookmark, PersonalAccessToken, User, PbiConfig, ModelChunk, UserPbiConfig
from app.query_check import check_user_configs, link_check_dict, reset_checks
from app.security import (
    MAX_LOGIN_ATTEMPTS,
    admin_login_denial,
    authenticate_user,
    encrypt_secret,
    issue_admin_jwt,
    refreshed_admin_jwt,
    verify_admin_jwt,
)
from app.routers.oauth import _issuer
from app.system_settings import QUERY_EXECUTION_MODES, get_all_settings, secret_status, update_settings
from scripts.chunk_model import ModelFormatError, parse_model

router = APIRouter(prefix="/api/admin", tags=["admin"])

_bearer = HTTPBearer()


def _require_admin_jwt(
    response: Response,
    credentials: HTTPAuthorizationCredentials = Security(_bearer),
    db: Session = Depends(get_db),
) -> dict:
    payload = verify_admin_jwt(credentials.credentials)
    # 有操作就續期：快到期時在回應 header 附一張新 token，前端 http.ts 收到就換掉。
    # 直接回傳 Response 物件的端點（例如 CSV 匯出）不會帶這個 header，下一個請求再換即可。
    new_token = refreshed_admin_jwt(payload, db)
    if new_token:
        response.headers["X-Refreshed-Token"] = new_token
    return payload


# ── 管理員登入 ──────────────────────────────────────────────────────────────

class AdminLoginRequest(BaseModel):
    secret: str


class AdminLoginResponse(BaseModel):
    access_token: str
    expires_in: int


class AdminPasswordLoginRequest(BaseModel):
    email: EmailStr
    password: str


@router.post("/login", response_model=AdminLoginResponse)
def admin_login(body: AdminLoginRequest):
    """ADMIN_SECRET 登入。永遠保留：新部署還沒有任何管理員帳號、或 Google 設定壞掉時的備援，
    第一位管理員也是靠它登入後到使用者管理勾選的。"""
    bootstrap = os.getenv("ADMIN_SECRET", "")
    if not _secrets.compare_digest(body.secret, bootstrap):
        raise HTTPException(status_code=401, detail="Invalid admin secret")
    return AdminLoginResponse(access_token=issue_admin_jwt(), expires_in=3600)


@router.post("/login/password", response_model=AdminLoginResponse)
def admin_password_login(body: AdminPasswordLoginRequest, db: Session = Depends(get_db)):
    """管理員帳號登入：一般使用者帳號 + is_admin。跟使用者登入共用 authenticate_user，
    所以錯誤鎖定、「已改用 Google 登入」的規則都一樣。"""
    user, status_ = authenticate_user(db, body.email, body.password)
    if status_ == "locked":
        raise HTTPException(status_code=403, detail="帳號已被鎖定，請聯絡其他管理員解鎖")
    if status_ == "google":
        raise HTTPException(status_code=403, detail="此帳號已改用 Google 登入，請點「用 Google 登入」")
    if status_ != "ok" or not user:
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    denial = admin_login_denial(user)
    if denial:
        raise HTTPException(status_code=403, detail=denial)
    return AdminLoginResponse(access_token=issue_admin_jwt(str(user.id), user.email), expires_in=3600)


# ── 使用者管理 ─────────────────────────────────────────────────────────────

class ActivateRequest(BaseModel):
    email: EmailStr
    is_active: bool
    expires_at: Optional[datetime] = None


class UserPbiConfigsRequest(BaseModel):
    pbi_config_ids: list[str]


@router.get("/users")
def list_users(_=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    users = db.query(User).all()
    links = db.query(UserPbiConfig).all()
    config_map: dict[str, list[str]] = {}
    check_map: dict[str, list[dict]] = {}
    for lnk in links:
        config_map.setdefault(lnk.user_id, []).append(lnk.pbi_config_id)
        check_map.setdefault(lnk.user_id, []).append(link_check_dict(lnk))
    return [
        {
            "id": u.id,
            "email": u.email,
            "is_active": u.is_active,
            "is_admin": u.is_admin,
            "pbi_config_ids": config_map.get(u.id, []),
            # 每個已指派模型的查詢權限檢測結果（check_status: ok / failed / null=未檢測）
            "pbi_config_checks": check_map.get(u.id, []),
            "has_credentials": bool(u.tenant_id and u.client_id and u.client_secret_enc),
            "client_secret_expires_at": u.client_secret_expires_at,
            "expires_at": u.expires_at,
            "created_at": u.created_at,
            "is_locked": u.failed_login_attempts >= MAX_LOGIN_ATTEMPTS,
            "query_execution": u.query_execution,
            "google_linked": u.google_sub is not None,
        }
        for u in users
    ]


class AdminRoleRequest(BaseModel):
    is_admin: bool


@router.patch("/users/{user_id}/admin")
def set_admin_role(
    user_id: str,
    body: AdminRoleRequest,
    payload: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    # 不讓管理員拿掉自己的權限，避免手滑把自己鎖在外面（真的要拿掉請另一位管理員或用 ADMIN_SECRET）
    if not body.is_admin and payload.get("sub") == user.id:
        raise HTTPException(status_code=400, detail="不能移除自己的管理員權限")
    user.is_admin = body.is_admin
    db.commit()
    return {"message": f"已{'授予' if body.is_admin else '移除'} {user.email} 管理員權限"}


@router.delete("/users/{user_id}/google-link")
def unlink_google(user_id: str, _=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    """解除 Google 綁定。綁定時沒動過原密碼，解除後原本的帳密登入恢復可用（Google 建立的
    帳號原本就沒有可用密碼）。典型用途：email 被重新分配給新同事、或綁錯帳號時由管理員處理。"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    user.google_sub = None
    db.commit()
    return {"message": f"已解除 {user.email} 的 Google 綁定"}


@router.patch("/users/activate")
def activate_user(body: ActivateRequest, _=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == body.email).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    user.is_active = body.is_active
    # 要分辨「沒帶這個欄位」（不動）跟「明確帶 null」（清除到期時間）：
    # 只看 `is not None` 的話，管理員在前端清空日期後儲存，舊的到期時間會原封不動留著。
    if "expires_at" in body.model_fields_set:
        user.expires_at = body.expires_at
    db.commit()
    return {"message": f"{'開通' if body.is_active else '停用'} {body.email} 成功"}


class UserCredentialsRequest(BaseModel):
    tenant_id: str
    client_id: str
    client_secret: str
    # 選填：Azure AD 上這組 secret 的到期日。Azure 不會主動通知，過期時使用者只會
    # 突然查不了，所以讓管理員設定當下就一併記下來，列表才能提前警示。
    client_secret_expires_at: Optional[datetime] = None


@router.post("/users/{user_id}/reset-mask-key")
def reset_mask_key(
    user_id: str,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    user.mask_key_hash = None
    db.commit()
    return {"message": "PBI_MASK_KEY 已重設，使用者可重新至 Dashboard 領取"}


@router.post("/users/{user_id}/unlock")
def unlock_user(
    user_id: str,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    user.failed_login_attempts = 0
    db.commit()
    return {"message": f"{user.email} 已解鎖"}


@router.delete("/users/{user_id}", status_code=204)
def delete_user(
    user_id: str,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    db.query(UserPbiConfig).filter(UserPbiConfig.user_id == user_id).delete()
    db.query(Bookmark).filter(Bookmark.user_id == user_id).delete()
    db.delete(user)
    db.commit()


# ── MCP Personal Access Token（管理員只能查看/撤銷，不能代發——明文只在使用者
# 自己產生當下顯示一次，管理員從來看不到明文） ────────────────────────────────

@router.get("/users/{user_id}/mcp-tokens")
def admin_list_mcp_tokens(
    user_id: str,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    tokens = db.query(PersonalAccessToken).filter(PersonalAccessToken.user_id == user_id).all()
    return [
        {"id": t.id, "name": t.name, "created_at": t.created_at, "last_used_at": t.last_used_at}
        for t in tokens
    ]


@router.delete("/users/{user_id}/mcp-tokens/{token_id}", status_code=204)
def admin_delete_mcp_token(
    user_id: str,
    token_id: str,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    token = db.query(PersonalAccessToken).filter(
        PersonalAccessToken.id == token_id,
        PersonalAccessToken.user_id == user_id,
    ).first()
    if not token:
        raise HTTPException(status_code=404, detail="找不到 token")
    db.delete(token)
    db.commit()


# ── 批次操作 ───────────────────────────────────────────────────────────────

class BatchActivateRequest(BaseModel):
    user_ids: list[str]
    is_active: bool


class BatchPbiConfigsRequest(BaseModel):
    user_ids: list[str]
    pbi_config_ids: list[str]


class BatchDeleteRequest(BaseModel):
    user_ids: list[str]


class BatchQueryExecutionRequest(BaseModel):
    user_ids: list[str]
    query_execution: Literal["edge", "server"]


@router.post("/users/batch-query-execution")
def batch_set_query_execution(
    body: BatchQueryExecutionRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """切換查詢方式（單一使用者也走這支，帶一個 id 即可）。設在使用者層級而不是
    PBI 設定層級：先拿自己的帳號測 server 模式，再分批切換，出問題不會全部人一起查不了。"""
    updated = db.query(User).filter(User.id.in_(body.user_ids)).update(
        {"query_execution": body.query_execution}, synchronize_session=False
    )
    db.commit()
    label = "伺服器查詢" if body.query_execution == "server" else "腳本查詢"
    return {"message": f"已將 {updated} 位使用者切換為{label}"}


@router.post("/users/batch-activate")
def batch_activate_users(
    body: BatchActivateRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    updated = db.query(User).filter(User.id.in_(body.user_ids)).update(
        {"is_active": body.is_active}, synchronize_session=False
    )
    db.commit()
    return {"message": f"已{'開通' if body.is_active else '停用'} {updated} 位使用者"}


@router.put("/users/batch-pbi-configs")
def batch_assign_pbi_configs(
    body: BatchPbiConfigsRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """批次指派是「新增」，不會動到每位使用者既有的指派——批次替換風險太高，容易誤刪其他設定。"""
    for cid in body.pbi_config_ids:
        if not db.query(PbiConfig).filter(PbiConfig.id == cid).first():
            raise HTTPException(status_code=404, detail=f"找不到 PBI 設定：{cid}")
    added = 0
    for uid in body.user_ids:
        if not db.query(User).filter(User.id == uid).first():
            continue
        for cid in body.pbi_config_ids:
            exists = db.query(UserPbiConfig).filter(
                UserPbiConfig.user_id == uid, UserPbiConfig.pbi_config_id == cid,
            ).first()
            if not exists:
                db.add(UserPbiConfig(user_id=uid, pbi_config_id=cid))
                added += 1
    db.commit()
    return {"message": f"已新增 {added} 筆指派"}


@router.post("/users/batch-delete", status_code=200)
def batch_delete_users(
    body: BatchDeleteRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    db.query(UserPbiConfig).filter(UserPbiConfig.user_id.in_(body.user_ids)).delete(synchronize_session=False)
    db.query(Bookmark).filter(Bookmark.user_id.in_(body.user_ids)).delete(synchronize_session=False)
    deleted =db.query(User).filter(User.id.in_(body.user_ids)).delete(synchronize_session=False)
    db.commit()
    return {"message": f"已刪除 {deleted} 位使用者"}


# ── 存取歷史（/dashboard、/mcp、/mcp-tokens、/api 等，只留 90 天） ────────────────

# 路徑裡的資源 ID（書籤、token 等的 uuid）每筆都不同，篩選選項要合併成 {id}，不然樹會被灌爆
_ID_SEGMENT_RE = re.compile(r"^[0-9a-fA-F-]{16,}$")
_ID_PLACEHOLDER = "{id}"


def _path_pattern(path: str) -> str:
    return "/".join(_ID_PLACEHOLDER if _ID_SEGMENT_RE.match(seg) else seg for seg in path.split("/"))


def _escape_like(text: str) -> str:
    # get_query_ticket 這類路徑本身含底線，LIKE 裡的 _ 是萬用字元，要跳脫
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _path_condition(pattern: str):
    """一般路徑完全比對（所以選 "/mcp" 不會連帶選到 "/mcp/run_query"）；含 {id} 的才用 LIKE。"""
    if _ID_PLACEHOLDER not in pattern:
        return AccessLog.path == pattern
    like = "%".join(_escape_like(part) for part in pattern.split(_ID_PLACEHOLDER))
    return AccessLog.path.like(like, escape="\\")


def _filtered_access_logs(
    db: Session,
    emails: Optional[list[str]],
    paths: Optional[list[str]],
    auth_method: Optional[str],
    start: Optional[datetime],
    end: Optional[datetime],
):
    q = db.query(AccessLog)
    if emails:
        q = q.filter(AccessLog.email.in_(emails))
    if paths:
        q = q.filter(or_(*(_path_condition(p) for p in paths)))
    if auth_method:
        q = q.filter(AccessLog.auth_method == auth_method)
    if start:
        q = q.filter(AccessLog.created_at >= start)
    if end:
        q = q.filter(AccessLog.created_at <= end)
    return q.order_by(AccessLog.created_at.desc())


@router.get("/access-logs/filters")
def access_log_filter_options(_=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    """篩選選項從現有紀錄抓：新增 MCP tool 後選項自動出現；已刪除的使用者只要紀錄還在也選得到。"""
    emails = [e for (e,) in db.query(AccessLog.email).filter(AccessLog.email.isnot(None)).distinct()]
    paths = {_path_pattern(p) for (p,) in db.query(AccessLog.path).distinct()}
    return {"emails": sorted(emails), "paths": sorted(paths)}


@router.get("/access-logs")
def list_access_logs(
    email: Optional[list[str]] = Query(None, description="可帶多個，完全比對"),
    path: Optional[list[str]] = Query(None, description="可帶多個；含 {id} 的會比對任意 ID"),
    auth_method: Optional[str] = Query(None, description="user_session / oauth / pat / mask_key"),
    start: Optional[datetime] = Query(None),
    end: Optional[datetime] = Query(None),
    limit: int = Query(200, le=1000),
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    rows = _filtered_access_logs(db, email, path, auth_method, start, end).limit(limit).all()
    return [
        {
            "id": r.id,
            "user_id": r.user_id,
            "email": r.email,
            "path": r.path,
            "method": r.method,
            "auth_method": r.auth_method,
            "ip_address": r.ip_address,
            "detail": r.detail,
            "error": r.error,
            "query_text": r.query_text,
            "duration_ms": r.duration_ms,
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.get("/access-logs/export")
def export_access_logs(
    email: Optional[list[str]] = Query(None),
    path: Optional[list[str]] = Query(None),
    auth_method: Optional[str] = Query(None),
    start: Optional[datetime] = Query(None),
    end: Optional[datetime] = Query(None),
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    rows = _filtered_access_logs(db, email, path, auth_method, start, end).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["created_at", "email", "auth_method", "method", "path", "ip_address", "detail", "error", "query_text", "duration_ms"])
    for r in rows:
        writer.writerow([
            r.created_at.isoformat(), r.email or "", r.auth_method, r.method or "", r.path,
            r.ip_address or "", r.detail or "", r.error or "", r.query_text or "",
            "" if r.duration_ms is None else r.duration_ms,
        ])

    filename = f"access-logs-{datetime.utcnow().strftime('%Y%m%d')}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.patch("/users/{user_id}/credentials")
def set_user_credentials(
    user_id: str,
    body: UserCredentialsRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    user.tenant_id = body.tenant_id
    user.client_id = body.client_id
    user.client_secret_enc = encrypt_secret(body.client_secret)
    user.client_secret_expires_at = body.client_secret_expires_at
    reset_checks(db, user_id=user_id)
    db.commit()
    return {"message": "Azure AD 憑證設定成功"}


@router.put("/users/{user_id}/pbi-configs")
def set_user_pbi_configs(
    user_id: str,
    body: UserPbiConfigsRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    if not db.query(User).filter(User.id == user_id).first():
        raise HTTPException(status_code=404, detail="找不到使用者")
    for cid in body.pbi_config_ids:
        if not db.query(PbiConfig).filter(PbiConfig.id == cid).first():
            raise HTTPException(status_code=404, detail=f"找不到 PBI 設定：{cid}")
    # 只刪掉被取消的、只新增新的，沒變動的指派原樣保留——整批刪掉重建會把它們的
    # 查詢權限檢測結果一起洗掉，列表上的燈號就會無故變回「未檢測」。
    wanted = set(body.pbi_config_ids)
    existing = db.query(UserPbiConfig).filter(UserPbiConfig.user_id == user_id).all()
    for link in existing:
        if link.pbi_config_id not in wanted:
            db.delete(link)
    for cid in wanted - {link.pbi_config_id for link in existing}:
        db.add(UserPbiConfig(user_id=user_id, pbi_config_id=cid))
    db.commit()
    return {"message": "PBI 設定指派成功"}


class QueryCheckRequest(BaseModel):
    # 留空代表檢測該使用者所有已指派的模型
    pbi_config_ids: Optional[list[str]] = None


@router.post("/users/{user_id}/query-check")
def run_user_query_check(
    user_id: str,
    body: QueryCheckRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """用使用者的 SP 對已指派模型各跑一次最小查詢，結果寫回並回傳（見 app/query_check.py）。
    一個模型約需 1～3 秒（換 Azure AD token + 打 Power BI），模型多時前端要顯示 loading。"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="找不到使用者")
    return check_user_configs(db, user, body.pbi_config_ids)


# ── PBI 設定管理 ───────────────────────────────────────────────────────────

# ── 系統設定（/admin/settings） ────────────────────────────────────────────

def _settings_response(db: Session) -> dict:
    counts = dict(
        db.query(User.query_execution, func.count(User.id)).group_by(User.query_execution).all()
    )
    return {
        "values": get_all_settings(db),
        # 機密設定只回「有沒有設定」，明文永不回傳
        "secrets": secret_status(db),
        "query_execution_counts": {mode: counts.get(mode, 0) for mode in QUERY_EXECUTION_MODES},
        # 要填進 Google Cloud Console「已授權的重新導向 URI」的值，畫面直接顯示方便複製
        "google_redirect_uri": f"{_issuer()}/oauth/google/callback",
    }


@router.get("/settings")
def get_system_settings(_=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    return _settings_response(db)


@router.put("/settings")
def update_system_settings(
    body: dict[str, Any],
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """只更新有帶的 key；任一個不合法整批不寫入。"""
    try:
        update_settings(db, body)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    db.commit()
    return {**_settings_response(db), "message": "設定已儲存，立即生效"}


class FilterRule(BaseModel):
    description: str
    expression: str
    requiredTable: Optional[str] = None


class FilterProfile(BaseModel):
    filterId: str
    name: str
    description: Optional[str] = None
    alwaysApply: bool = False
    overrideDefaults: bool = False
    contextKeywords: list[str] = []
    filters: list[FilterRule] = []


class QueryMode(BaseModel):
    """資料曝光範圍模式：限定這個模式下能看到哪些表、外加該模式專屬的篩選條件（疊加在
    filters 比對出來的結果之上，不取代）。存取限制沿用既有的 PBI 設定指派機制，不另外
    做使用者-模式層級的授權。"""
    mode_id: str
    name: str
    description: Optional[str] = None
    tables: list[str] = []
    filters: list[FilterRule] = []


class ColumnValueAlias(BaseModel):
    value: str
    aliases: list[str] = []


class ColumnAliasGroup(BaseModel):
    table: str
    column: str
    # 欄位本身的其他說法（例如 region → 地區、區域），跟 values 裡「欄位值」的別名是兩回事；
    # v1.5 新增，舊資料沒有這個 key 時視為空陣列
    aliases: list[str] = []
    values: list[ColumnValueAlias] = []


class PbiConfigCreate(BaseModel):
    name: str
    workspace_id: Optional[str] = None
    dataset_id: Optional[str] = None


class PbiConfigUpdate(BaseModel):
    workspace_id: Optional[str] = None
    dataset_id: Optional[str] = None
    filters: Optional[list[FilterProfile]] = None
    query_modes: Optional[list[QueryMode]] = None
    column_aliases: Optional[list[ColumnAliasGroup]] = None


class PbiConfigDuplicateRequest(BaseModel):
    name: str


class BatchPbiConfigUpdateRequest(BaseModel):
    """批次修改只開放 workspace_id/dataset_id/column_aliases——這三個是底層 Power BI
    dataset 本身的屬性，多個設定共用同一份資料時理應一致。filters/query_modes 刻意
    不給批次改，因為它們存在的目的就是讓不同設定之間刻意不同（部門區隔），批次覆蓋
    容易靜默破壞管理員已經調好的存取範圍。"""
    config_ids: list[str]
    workspace_id: Optional[str] = None
    dataset_id: Optional[str] = None
    column_aliases: Optional[list[ColumnAliasGroup]] = None


def _pbi_config_dict(c: PbiConfig) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "workspace_id": c.workspace_id,
        "dataset_id": c.dataset_id,
        "filters": c.filters or [],
        "query_modes": c.query_modes or [],
        "column_aliases": c.column_aliases or [],
        "active_model_version": c.active_model_version,
        "updated_at": c.updated_at,
    }


@router.get("/pbi-configs")
def list_pbi_configs(_=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    configs = db.query(PbiConfig).all()
    return [_pbi_config_dict(c) for c in configs]


@router.get("/pbi-configs/{config_id}")
def get_pbi_config(config_id: str, _=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    config = db.query(PbiConfig).filter(PbiConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="找不到 PBI 設定")
    return {**_pbi_config_dict(config), "serving_model_version": serving_model_version(db, config_id)}


@router.get("/pbi-configs/{config_id}/schema")
def get_pbi_config_schema(
    config_id: str,
    version: Optional[int] = Query(None, description="要列哪一版；不帶就是 MCP 目前提供的版本"),
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """語意模型的表名與欄位名，給詳情頁的篩選規則／查詢模式／欄位別名表單做下拉選單。
    預設列 MCP 實際提供的版本——列最新版的話，指定了舊版提供時會選到 skill 看不到的表。
    還沒上傳模型時回空清單，前端退回手動輸入。"""
    if not db.query(PbiConfig.id).filter(PbiConfig.id == config_id).first():
        raise HTTPException(status_code=404, detail="找不到 PBI 設定")
    if version is None:
        chunk = serving_chunk(db, config_id)
    else:
        chunk = db.query(ModelChunk).filter(
            ModelChunk.pbi_config_id == config_id, ModelChunk.model_version == version,
        ).first()
        if not chunk:
            raise HTTPException(status_code=404, detail=f"找不到版本 {version}")
    tables = []
    for t in (chunk.tables or []) if chunk else []:
        columns = [c.get("column") for c in t.get("columns", []) if c.get("column")]
        tables.append({"table": t.get("table"), "columns": columns})
    return {"model_version": chunk.model_version if chunk else None, "tables": tables}


@router.post("/pbi-configs", status_code=201)
def create_pbi_config(body: PbiConfigCreate, _=Depends(_require_admin_jwt), db: Session = Depends(get_db)):
    if db.query(PbiConfig).filter(PbiConfig.name == body.name).first():
        raise HTTPException(status_code=409, detail="名稱已存在")
    config = PbiConfig(
        name=body.name,
        workspace_id=body.workspace_id,
        dataset_id=body.dataset_id,
    )
    db.add(config)
    db.commit()
    db.refresh(config)
    return {"id": config.id, "name": config.name, "message": "PBI 設定建立成功"}


# 一定要在 PATCH /pbi-configs/{config_id} 之前註冊：FastAPI 依註冊順序比對路由，
# {config_id} 這種單一路徑段會吃掉字面上的 "batch-update"，順序反了會變成
# 「找不到 PBI 設定：batch-update」的 404，而不是真的執行批次更新。
@router.patch("/pbi-configs/batch-update")
def batch_update_pbi_configs(
    body: BatchPbiConfigUpdateRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    configs = db.query(PbiConfig).filter(PbiConfig.id.in_(body.config_ids)).all()
    target_changed = []
    for config in configs:
        if body.workspace_id is not None and body.workspace_id != config.workspace_id:
            config.workspace_id = body.workspace_id
            target_changed.append(config.id)
        if body.dataset_id is not None and body.dataset_id != config.dataset_id:
            config.dataset_id = body.dataset_id
            target_changed.append(config.id)
        if body.column_aliases is not None:
            config.column_aliases = [a.model_dump() for a in body.column_aliases]
        config.updated_at = datetime.utcnow()
    if target_changed:
        reset_checks(db, pbi_config_ids=list(set(target_changed)))
    db.commit()
    return {"message": f"已更新 {len(configs)} 筆 PBI 設定"}


@router.patch("/pbi-configs/{config_id}")
def update_pbi_config(
    config_id: str,
    body: PbiConfigUpdate,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    config = db.query(PbiConfig).filter(PbiConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="找不到 PBI 設定")
    target_changed = False
    if body.workspace_id is not None and body.workspace_id != config.workspace_id:
        config.workspace_id = body.workspace_id
        target_changed = True
    if body.dataset_id is not None and body.dataset_id != config.dataset_id:
        config.dataset_id = body.dataset_id
        target_changed = True
    if target_changed:
        # 指向的 dataset 換了，之前的檢測結果不再代表現況
        reset_checks(db, pbi_config_ids=[config_id])
    if body.filters is not None:
        config.filters = [f.model_dump() for f in body.filters]
    if body.query_modes is not None:
        config.query_modes = [m.model_dump() for m in body.query_modes]
    if body.column_aliases is not None:
        config.column_aliases = [a.model_dump() for a in body.column_aliases]
    config.updated_at = datetime.utcnow()
    db.commit()
    return {"message": "PBI 設定更新成功"}


class ActiveVersionRequest(BaseModel):
    # None = 跟隨最新版
    model_version: Optional[int] = None


@router.put("/pbi-configs/{config_id}/active-version")
def set_active_model_version(
    config_id: str,
    body: ActiveVersionRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    config = db.query(PbiConfig).filter(PbiConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="找不到 PBI 設定")
    if body.model_version is not None and not db.query(ModelChunk.id).filter(
        ModelChunk.pbi_config_id == config_id, ModelChunk.model_version == body.model_version,
    ).first():
        raise HTTPException(status_code=404, detail=f"找不到版本 {body.model_version}")
    config.active_model_version = body.model_version
    config.updated_at = datetime.utcnow()
    db.commit()
    serving = serving_model_version(db, config_id)
    return {
        "active_model_version": config.active_model_version,
        "serving_model_version": serving,
        "message": f"MCP 改為提供版本 {serving}" if body.model_version is not None else f"改為跟隨最新版（目前是版本 {serving}）",
    }


@router.post("/pbi-configs/{config_id}/duplicate", status_code=201)
def duplicate_pbi_config(
    config_id: str,
    body: PbiConfigDuplicateRequest,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    source = db.query(PbiConfig).filter(PbiConfig.id == config_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="找不到 PBI 設定")
    if db.query(PbiConfig).filter(PbiConfig.name == body.name).first():
        raise HTTPException(status_code=409, detail="名稱已存在")

    new_config = PbiConfig(
        name=body.name,
        workspace_id=source.workspace_id,
        dataset_id=source.dataset_id,
        filters=source.filters,
        query_modes=source.query_modes,
        column_aliases=source.column_aliases,
    )
    db.add(new_config)
    db.flush()  # 先取得 new_config.id，語意模型才有 pbi_config_id 可以掛

    # 複製來源實際提供給 MCP 的那一版（不一定是最新版），新設定預設跟隨最新版
    chunk = serving_chunk(db, config_id)
    if chunk:
        new_config.last_model_version = 1
        db.add(ModelChunk(
            model_version=1,
            name=chunk.name,
            pbi_config_id=new_config.id,
            model_description=chunk.model_description,
            relationships=chunk.relationships,
            tables=chunk.tables,
        ))

    db.commit()
    db.refresh(new_config)
    return {"id": new_config.id, "name": new_config.name, "message": "PBI 設定複製成功"}


@router.delete("/pbi-configs/{config_id}", status_code=204)
def delete_pbi_config(
    config_id: str,
    _=Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    config = db.query(PbiConfig).filter(PbiConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="找不到 PBI 設定")
    db.query(UserPbiConfig).filter(UserPbiConfig.pbi_config_id == config_id).delete()
    db.query(Bookmark).filter(Bookmark.pbi_config_id == config_id).delete()
    db.query(ModelChunk).filter(ModelChunk.pbi_config_id == config_id).delete()
    db.delete(config)
    db.commit()


# ── 語意模型管理 ───────────────────────────────────────────────────────────

class ModelUploadRequest(BaseModel):
    pbi_config_id: str
    name: Optional[str] = None
    model_description: Optional[str] = None
    data: dict


class RenameVersionRequest(BaseModel):
    name: Optional[str] = None
    model_description: Optional[str] = None


@router.post("/model/upload", status_code=201)
def upload_model(
    body: ModelUploadRequest,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    try:
        relationships, tables = parse_model(body.data)
    except ModelFormatError as e:
        raise HTTPException(status_code=422, detail=f"語意模型格式不符：{e}\n怎麼修：{e.fix}")
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"JSON 解析失敗：{e}")

    config = db.query(PbiConfig).filter(PbiConfig.id == body.pbi_config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="找不到指定的 PBI 設定")
    next_version = allocate_model_version(db, config)

    chunk = ModelChunk(
        model_version=next_version,
        name=body.name,
        model_description=body.model_description,
        pbi_config_id=body.pbi_config_id,
        relationships=relationships,
        tables=tables,
    )
    db.add(chunk)
    db.commit()
    return {
        "model_version": next_version,
        "name": body.name,
        "table_count": len(tables),
        "relationship_count": len(relationships["relationships"]),
        "message": "語意模型上傳成功",
    }


@router.get("/model/versions")
def list_model_versions(
    pbi_config_id: Optional[str] = Query(None),
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    q = db.query(ModelChunk)
    if pbi_config_id:
        q = q.filter(ModelChunk.pbi_config_id == pbi_config_id)
    chunks = q.order_by(ModelChunk.model_version.desc()).all()
    serving = {cid: serving_model_version(db, cid) for cid in {c.pbi_config_id for c in chunks} if cid}
    return [
        {
            "id": c.id,
            "model_version": c.model_version,
            "name": c.name,
            "model_description": c.model_description,
            "pbi_config_id": c.pbi_config_id,
            "derived_from_version": c.derived_from_version,
            "is_serving": serving.get(c.pbi_config_id) == c.model_version,
            "table_count": len(c.tables) if c.tables else 0,
            "relationship_count": len(c.relationships.get("relationships", [])) if c.relationships else 0,
            "uploaded_at": c.uploaded_at,
        }
        for c in chunks
    ]


@router.get("/model/versions/{chunk_id}")
def get_model_version(
    chunk_id: str,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    chunk = db.query(ModelChunk).filter(ModelChunk.id == chunk_id).first()
    if not chunk:
        raise HTTPException(status_code=404, detail="版本不存在")
    return {
        "id": chunk.id,
        "model_version": chunk.model_version,
        "name": chunk.name,
        "model_description": chunk.model_description,
        "tables": [t["table"] for t in chunk.tables] if chunk.tables else [],
        "table_count": len(chunk.tables) if chunk.tables else 0,
        "relationship_count": len(chunk.relationships.get("relationships", [])) if chunk.relationships else 0,
        "uploaded_at": chunk.uploaded_at,
    }


@router.patch("/model/versions/{chunk_id}")
def rename_model_version(
    chunk_id: str,
    body: RenameVersionRequest,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    chunk = db.query(ModelChunk).filter(ModelChunk.id == chunk_id).first()
    if not chunk:
        raise HTTPException(status_code=404, detail="版本不存在")
    chunk.name = body.name
    if body.model_description is not None:
        chunk.model_description = body.model_description
    db.commit()
    return {"message": "已更新版本資訊"}


@router.get("/model/versions/{chunk_id}/export")
def export_model_version(
    chunk_id: str,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    chunk = db.query(ModelChunk).filter(ModelChunk.id == chunk_id).first()
    if not chunk:
        raise HTTPException(status_code=404, detail="版本不存在")
    payload = {
        "model_version": chunk.model_version,
        "name": chunk.name,
        "pbi_config_id": chunk.pbi_config_id,
        "relationships": chunk.relationships,
        "tables": chunk.tables,
    }
    filename = f"model_v{chunk.model_version}.json"
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("/model/versions/{chunk_id}", status_code=204)
def delete_model_version(
    chunk_id: str,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    chunk = db.query(ModelChunk).filter(ModelChunk.id == chunk_id).first()
    if not chunk:
        raise HTTPException(status_code=404, detail="版本不存在")
    config = db.query(PbiConfig).filter(PbiConfig.id == chunk.pbi_config_id).first()
    if config and config.active_model_version == chunk.model_version:
        raise HTTPException(
            status_code=409,
            detail=f"版本 {chunk.model_version} 目前指定給 MCP 提供，請先切換到其他版本或改回跟隨最新版再刪除",
        )
    db.delete(chunk)
    db.commit()


@router.get("/model/versions/{chunk_id}/content")
def get_model_version_content(
    chunk_id: str,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """完整的表／欄位／量值（含 DAX）與關聯，給「刪除項目並另存新版本」的編輯畫面做引用分析。"""
    chunk = db.query(ModelChunk).filter(ModelChunk.id == chunk_id).first()
    if not chunk:
        raise HTTPException(status_code=404, detail="版本不存在")
    return {
        "id": chunk.id,
        "model_version": chunk.model_version,
        "name": chunk.name,
        "tables": chunk.tables or [],
        "relationships": (chunk.relationships or {}).get("relationships", []),
    }


class ColumnRef(BaseModel):
    table: str
    column: str


class MeasureRef(BaseModel):
    table: str
    measure: str


class DeriveVersionRequest(BaseModel):
    remove_tables: list[str] = []
    remove_columns: list[ColumnRef] = []
    remove_measures: list[MeasureRef] = []
    name: Optional[str] = None
    # 前端已經讓管理員看過、並確認保留仍引用被刪除項目的量值時才帶 true
    allow_dangling: bool = False


@router.post("/model/versions/{chunk_id}/derive", status_code=201)
def derive_model_version(
    chunk_id: str,
    body: DeriveVersionRequest,
    _: dict = Depends(_require_admin_jwt),
    db: Session = Depends(get_db),
):
    """從指定版本刪除表／欄位／量值，另存成新版本；原版本不動（理由見 app/model_versions.py）。
    引用到被刪除表或欄位的關聯會一併刪除。"""
    source = db.query(ModelChunk).filter(ModelChunk.id == chunk_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="版本不存在")
    config = db.query(PbiConfig).filter(PbiConfig.id == source.pbi_config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="找不到這個版本所屬的 PBI 設定")

    tables = source.tables or []
    if not (body.remove_tables or body.remove_columns or body.remove_measures):
        raise HTTPException(status_code=422, detail="沒有選擇要刪除的項目")

    # 名稱對不上代表前端拿的是別的版本的資料，直接擋下，不要靜默忽略
    by_name = {t["table"].lower(): t for t in tables}
    unknown = [t for t in body.remove_tables if t.lower() not in by_name]
    for c in body.remove_columns:
        t = by_name.get(c.table.lower())
        if not t or not any((x.get("column") or "").lower() == c.column.lower() for x in t.get("columns", [])):
            unknown.append(f"{c.table}[{c.column}]")
    for m in body.remove_measures:
        t = by_name.get(m.table.lower())
        if not t or not any((x.get("measure") or "").lower() == m.measure.lower() for x in t.get("measures", [])):
            unknown.append(f"{m.table}[{m.measure}]")
    if unknown:
        raise HTTPException(status_code=422, detail=f"版本 {source.model_version} 裡找不到：{'、'.join(unknown)}")

    removed_columns = [(c.table, c.column) for c in body.remove_columns]
    removed_measures = [(m.table, m.measure) for m in body.remove_measures]
    relationships, new_tables, removed_rel_count = apply_removal(
        source.relationships, tables, body.remove_tables, removed_columns, removed_measures,
    )
    if not new_tables:
        raise HTTPException(status_code=422, detail="不能把所有資料表都刪掉")

    broken = find_broken_measures(tables, body.remove_tables, removed_columns, removed_measures)
    if broken and not body.allow_dangling:
        raise HTTPException(status_code=409, detail={
            "message": f"有 {len(broken)} 個保留的量值仍引用被刪除的項目",
            "dangling": broken,
        })

    next_version = allocate_model_version(db, config)
    db.add(ModelChunk(
        model_version=next_version,
        name=body.name or f"由版本 {source.model_version} 刪除部分項目",
        pbi_config_id=config.id,
        model_description=source.model_description,
        derived_from_version=source.model_version,
        relationships=relationships,
        tables=new_tables,
    ))
    db.commit()
    return {
        "model_version": next_version,
        "table_count": len(new_tables),
        "relationship_count": len(relationships["relationships"]),
        "removed_relationship_count": removed_rel_count,
        "serving_model_version": serving_model_version(db, config.id),
        "message": f"已另存為版本 {next_version}",
    }
