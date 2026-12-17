"""管理後台 session 續期：閒置 1 小時登出，有打 API 就換新 token，但從登入起算最多 12 小時。"""

import time

from jose import jwt

from app.security import JWT_ALGORITHM, _get_secret


def _token(*, exp_in: int, auth_age: int = 0, sub: str | None = None, email: str | None = None) -> str:
    """手刻一張管理員 JWT：exp_in 秒後到期、auth_age 秒前登入。"""
    now = int(time.time())
    payload = {"role": "admin", "iss": "admin-session", "iat": now - 60, "auth_time": now - auth_age,
               "exp": now + exp_in}
    if sub:
        payload |= {"sub": sub, "email": email}
    return jwt.encode(payload, _get_secret(), algorithm=JWT_ALGORITHM)


def _call(client, token):
    return client.get("/api/admin/settings", headers={"Authorization": f"Bearer {token}"})


def _claims(token):
    return jwt.get_unverified_claims(token)


def test_token_near_expiry_is_refreshed_keeping_login_time(client):
    old = _token(exp_in=10 * 60, auth_age=2 * 3600)
    res = _call(client, old)
    assert res.status_code == 200
    new = res.headers.get("x-refreshed-token")
    assert new
    claims = _claims(new)
    assert claims["auth_time"] == _claims(old)["auth_time"]
    assert claims["exp"] - time.time() > 55 * 60  # 又是將近 1 小時
    assert _call(client, new).status_code == 200


def test_fresh_token_is_not_refreshed(client):
    res = _call(client, _token(exp_in=50 * 60))
    assert res.status_code == 200
    assert "x-refreshed-token" not in res.headers


def test_refresh_never_goes_past_absolute_limit(client):
    # 登入 11 小時 50 分了：續期只能延到第 12 小時
    res = _call(client, _token(exp_in=5 * 60, auth_age=11 * 3600 + 50 * 60))
    claims = _claims(res.headers["x-refreshed-token"])
    assert claims["exp"] <= claims["auth_time"] + 12 * 3600

    # 已經頂到上限就不再發新的
    res = _call(client, _token(exp_in=5 * 60, auth_age=12 * 3600 - 5 * 60))
    assert res.status_code == 200
    assert "x-refreshed-token" not in res.headers


def test_account_that_lost_admin_role_is_not_refreshed(client, admin_token, active_user):
    email, _ = active_user
    headers = {"Authorization": f"Bearer {admin_token}"}
    user_id = next(u["id"] for u in client.get("/api/admin/users", headers=headers).json() if u["email"] == email)
    client.patch(f"/api/admin/users/{user_id}/admin", headers=headers, json={"is_admin": True})

    near_expiry = _token(exp_in=10 * 60, sub=user_id, email=email)
    assert "x-refreshed-token" in _call(client, near_expiry).headers

    client.patch(f"/api/admin/users/{user_id}/admin", headers=headers, json={"is_admin": False})
    res = _call(client, near_expiry)
    # 手上的 token 到期前仍可用，但不會再被延長
    assert res.status_code == 200
    assert "x-refreshed-token" not in res.headers


def test_login_token_carries_login_time(client):
    import os
    res = client.post("/api/admin/login", json={"secret": os.environ["ADMIN_SECRET"]})
    claims = _claims(res.json()["access_token"])
    assert abs(claims["auth_time"] - time.time()) < 60
    assert claims["exp"] - claims["auth_time"] <= 3600
