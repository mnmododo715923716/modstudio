"""Authentication: scrypt password hashes, server-side sessions, CSRF, login throttling.

No default accounts or passwords exist; the first admin is created with
`python -m modstudio.cli create-user <name> --admin` (password read from the TTY/stdin).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import db

COOKIE = "ms_session"
SESSION_TTL = 14 * 24 * 3600
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MAX_FAILS = 8            # per (IP, username): guessing one account from one address
MAX_FAILS_PER_IP = 30    # per IP over all usernames: password spraying / unbounded new rows from one address
MAX_FAILS_PER_USER = 100  # per username over all IPs (distributed guessing); only addresses that failed are refused
MAX_ATTEMPT_ROWS = 50000  # hard cap on stored failures
FAIL_WINDOW = 15 * 60
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=128 * 1024 * 1024, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=128 * 1024 * 1024, dklen=len(bytes.fromhex(dk)))
        return hmac.compare_digest(got, bytes.fromhex(dk))
    except (ValueError, TypeError):
        return False


def validate_new_password(pw: str) -> None:
    if len(pw) < 10:
        raise ValueError("密码至少 10 个字符")
    if pw.lower() in ("password12", "1234567890", "qwertyuiop", "admin12345"):
        raise ValueError("密码过于简单")


def create_user(username: str, password: str, is_admin: bool = False, max_projects: int | None = None) -> int:
    if not USERNAME_RE.match(username):
        raise ValueError("用户名只能包含字母、数字、_ . -，长度 3–32")
    validate_new_password(password)
    with db.tx() as c:
        if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise ValueError("用户名已存在")
        cur = c.execute("INSERT INTO users(username, password_hash, is_admin, max_projects, created_at) VALUES (?,?,?,?,?)",
                        (username, hash_password(password), int(is_admin), max_projects, time.time()))
        return cur.lastrowid


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class User:
    id: int
    username: str
    is_admin: bool
    max_projects: int | None
    csrf: str


def current_user(request: Request) -> User:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "未登录")
    now = time.time()
    row = db.one("SELECT s.csrf, s.expires_at, u.id, u.username, u.is_admin, u.disabled, u.max_projects FROM sessions s "
                 "JOIN users u ON u.id = s.user_id WHERE s.token_hash=?", (_token_hash(token),))
    if not row or row["expires_at"] < now or row["disabled"]:
        raise HTTPException(401, "登录已失效")
    if request.method in UNSAFE_METHODS:
        sent = request.headers.get("x-csrf-token", "")
        if not sent or not hmac.compare_digest(sent, row["csrf"]):
            raise HTTPException(403, "CSRF 校验失败")
    return User(row["id"], row["username"], bool(row["is_admin"]), row["max_projects"], row["csrf"])


def require_admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "需要管理员权限")
    return user


router = APIRouter(prefix="/api/auth")


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response):
    now = time.time()
    ip = _client_ip(request)
    name = body.username.strip()
    # Throttling is keyed on (IP, username) and on IP, not on the username alone: failures sent by someone
    # else must not lock the owner out of their account (security audit 2026-11-07, finding 1).
    since = now - FAIL_WINDOW
    key = name.lower()
    pair = db.one("SELECT COUNT(*) n FROM login_attempts WHERE username=? AND ip=? AND ts>?", (key, ip, since))["n"]
    from_ip = db.one("SELECT COUNT(*) n FROM login_attempts WHERE ip=? AND ts>?", (ip, since))["n"]
    if pair >= MAX_FAILS or from_ip >= MAX_FAILS_PER_IP:
        raise HTTPException(429, "失败次数过多，请 15 分钟后再试")
    if pair and db.one("SELECT COUNT(*) n FROM login_attempts WHERE username=? AND ts>?", (key, since))["n"] >= MAX_FAILS_PER_USER:
        raise HTTPException(429, "该账号近期失败尝试过多，请 15 分钟后再试")
    row = db.one("SELECT id, password_hash, disabled FROM users WHERE username=?", (name,))
    if not row or row["disabled"] or not verify_password(body.password, row["password_hash"]):
        with db.tx() as c:
            c.execute("INSERT INTO login_attempts(username, ip, ts) VALUES (?,?,?)", (key, ip, now))
            c.execute("DELETE FROM login_attempts WHERE ts<?", (since,))
            c.execute("DELETE FROM login_attempts WHERE rowid IN (SELECT rowid FROM login_attempts ORDER BY ts DESC LIMIT -1 OFFSET ?)",
                      (MAX_ATTEMPT_ROWS,))
        raise HTTPException(401, "用户名或密码错误")
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    with db.tx() as c:
        c.execute("INSERT INTO sessions(token_hash, user_id, csrf, created_at, expires_at, last_seen) VALUES (?,?,?,?,?,?)",
                  (_token_hash(token), row["id"], csrf, now, now + SESSION_TTL, now))
        c.execute("DELETE FROM sessions WHERE expires_at<?", (now,))
        c.execute("DELETE FROM login_attempts WHERE (username=? AND ip=?) OR ts<?", (key, ip, since))
    secure = request.app.state.settings.cookie_secure
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict", secure=secure, path="/")
    return {"ok": True, "csrf": csrf}


@router.post("/logout")
def logout(request: Request, response: Response, user: User = Depends(current_user)):
    token = request.cookies.get(COOKIE, "")
    with db.tx() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "username": user.username, "is_admin": user.is_admin, "csrf": user.csrf}


class PasswordIn(BaseModel):
    old_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


@router.post("/password")
def change_password(body: PasswordIn, request: Request, user: User = Depends(current_user)):
    row = db.one("SELECT password_hash FROM users WHERE id=?", (user.id,))
    if not verify_password(body.old_password, row["password_hash"]):
        raise HTTPException(400, "原密码错误")
    try:
        validate_new_password(body.new_password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    current = _token_hash(request.cookies.get(COOKIE, ""))
    with db.tx() as c:
        c.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(body.new_password), user.id))
        # A stolen session must not survive a password change: every other session of this user ends now.
        revoked = c.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user.id, current)).rowcount
    return {"ok": True, "other_sessions_revoked": revoked}


admin_router = APIRouter(prefix="/api/admin/users")


class NewUserIn(BaseModel):
    username: str = Field(max_length=32)
    password: str = Field(max_length=256)
    is_admin: bool = False
    max_projects: int | None = Field(default=None, ge=1, le=1000)


@admin_router.get("")
def list_users(admin: User = Depends(require_admin)):
    rows = db.query("SELECT u.id, u.username, u.is_admin, u.disabled, u.max_projects, u.created_at, "
                    "(SELECT COUNT(*) FROM projects p WHERE p.owner_id=u.id AND p.deleted=0) projects FROM users u ORDER BY u.id")
    return [dict(r) for r in rows]


@admin_router.post("")
def admin_create_user(body: NewUserIn, admin: User = Depends(require_admin)):
    try:
        uid = create_user(body.username, body.password, body.is_admin, body.max_projects)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"id": uid}


class UserPatch(BaseModel):
    disabled: bool | None = None
    max_projects: int | None = Field(default=None, ge=1, le=1000)


@admin_router.post("/{uid}")
def admin_update_user(uid: int, body: UserPatch, admin: User = Depends(require_admin)):
    if uid == admin.id and body.disabled:
        raise HTTPException(400, "不能停用自己")
    cancelled = stopping = 0
    with db.tx() as c:
        if body.disabled is not None:
            c.execute("UPDATE users SET disabled=? WHERE id=?", (int(body.disabled), uid))
            if body.disabled:
                c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                # A disabled account's pending work must not keep using compute, model budget and credentials:
                # queued tasks are cancelled, running ones are asked to stop (the supervisor cancels them).
                now = time.time()
                owned = "project_id IN (SELECT id FROM projects WHERE owner_id=?)"
                queued = [r["id"] for r in c.execute(f"SELECT id FROM tasks WHERE state='queued' AND {owned}", (uid,)).fetchall()]
                cancelled = c.execute(f"UPDATE tasks SET state='cancelled', exit_reason='owner_disabled', finished_at=?, updated_at=? "
                                      f"WHERE state='queued' AND {owned}", (now, now, uid)).rowcount
                for tid in queued:
                    c.execute("INSERT OR IGNORE INTO messages(project_id, task_id, role, content, dedupe_key, created_at) "
                              "SELECT project_id, id, 'platform', '账号已被管理员停用，排队中的任务已取消。', ?, ? FROM tasks WHERE id=?",
                              (f"task:{tid}:final", now, tid))
                stopping = c.execute(f"UPDATE tasks SET cancel_requested=1, updated_at=? WHERE state NOT IN "
                                     f"({','.join('?' * len(db.TERMINAL_STATES))}) AND state<>'queued' AND {owned}",
                                     (now, *db.TERMINAL_STATES, uid)).rowcount
        if body.max_projects is not None:
            c.execute("UPDATE users SET max_projects=? WHERE id=?", (body.max_projects, uid))
    return {"ok": True, "tasks_cancelled": cancelled, "tasks_stopping": stopping}
