"""One login belongs to one search team. Passwords are hashed. The cookie is signed."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time

from melody.envfile import load_env
from melody.store import data_dir, reset_team, team_slug, use_team
from melody.store import load as load_workspace

COOKIE = "melody"
SESSION_SECONDS = 14 * 24 * 3600


def login_required() -> bool:
    value = load_env().get("MELODY_REQUIRE_LOGIN", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def cookie_secure() -> bool:
    value = load_env().get("MELODY_COOKIE_SECURE", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _users_path():
    return data_dir() / "users.json"


def _teams_path():
    return data_dir() / "teams.json"


def _secret() -> str:
    configured = load_env().get("MELODY_SECRET", "").strip()
    if configured:
        return configured
    path = data_dir() / ".secret"
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(32)
    path.write_text(value)
    return value


def _read_users() -> list[dict]:
    path = _users_path()
    if not path.exists():
        return []
    return json.loads(path.read_text()).get("users") or []


def _write_users(users: list[dict]) -> None:
    path = _users_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"users": users}, indent=2))


def _team_names() -> dict:
    path = _teams_path()
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _save_team_name(slug: str, name: str) -> None:
    names = _team_names()
    names[slug] = {"name": name}
    path = _teams_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(names, indent=2))


def team_name(slug: str) -> str:
    return (_team_names().get(slug) or {}).get("name") or slug


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${digest.hex()}"


def password_matches(password: str, stored: str) -> bool:
    try:
        _, rounds, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def find_user(username: str) -> dict | None:
    needle = username.strip().casefold()
    for user in _read_users():
        if user["username"].casefold() == needle:
            return user
    return None


def authenticate(username: str, password: str) -> dict | None:
    user = find_user(username)
    if not user or not password_matches(password, user.get("password_hash", "")):
        return None
    return user


def public_user(user: dict) -> dict:
    slug = user["team"]
    return {
        "required": login_required(),
        "user": user["username"],
        "team": slug,
        "team_name": team_name(slug),
        "admin": bool(user.get("admin")),
    }


def session_token(username: str) -> str:
    expiry = str(int(time.time()) + SESSION_SECONDS)
    payload = f"{username}|{expiry}"
    signature = hmac.new(_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{signature}"


def user_from_token(token: str) -> dict | None:
    try:
        username, expiry, signature = token.split("|", 2)
    except ValueError:
        return None
    payload = f"{username}|{expiry}"
    expected = hmac.new(_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    if int(expiry) < time.time():
        return None
    return find_user(username)


def create_member(team_label: str, username: str, password: str, admin: bool = False) -> dict:
    label = team_label.strip()
    name = username.strip()
    if len(password) < 8:
        raise ValueError("Use a password of at least 8 characters.")
    if not name:
        raise ValueError("A login needs a username.")
    if find_user(name):
        raise ValueError(f"{name} already has a login.")
    slug = team_slug(label)
    users = _read_users()
    if any(user["team"] == slug for user in users):
        raise ValueError(f"{label} already has a workspace. Add a person from that team, or choose another name.")
    _save_team_name(slug, label)
    token = use_team(slug)
    try:
        load_workspace()
    finally:
        reset_team(token)
    users.append({
        "username": name,
        "password_hash": hash_password(password),
        "team": slug,
        "admin": admin,
    })
    _write_users(users)
    return {"username": name, "team": slug, "team_name": label, "admin": admin}


def ensure_admin() -> None:
    if not login_required() or _read_users():
        return
    env = load_env()
    username = env.get("MELODY_ADMIN_USER", "").strip()
    password = env.get("MELODY_ADMIN_PASSWORD", "").strip()
    team = env.get("MELODY_ADMIN_TEAM", "").strip() or "Team"
    if username and password:
        create_member(team, username, password, admin=True)
