import re
import subprocess

import httpx

TEST_REPO = "melody-harness-test"
REPO_NAME = re.compile(r"^melody-[a-z0-9-]{1,40}$")


async def test_cluster(url: str, api_key: str = "", index: str = "") -> dict:
    base = (url or "").strip().rstrip("/")
    if not base.startswith("http://") and not base.startswith("https://"):
        raise ValueError("Cluster URL should start with http:// or https://")
    headers = {"accept": "application/json"}
    if api_key:
        headers["authorization"] = f"ApiKey {api_key.strip()}"
    async with httpx.AsyncClient(timeout=8) as client:
        root = await client.get(base + "/", headers=headers)
        if root.status_code >= 400:
            raise RuntimeError(f"Cluster refused the connection ({root.status_code}).")
        info = root.json()
        result = {
            "ok": True,
            "cluster_name": info.get("cluster_name") or info.get("name") or "",
            "version": (info.get("version") or {}).get("number", ""),
            "index": None,
        }
        if index:
            index_response = await client.get(f"{base}/{index}", headers=headers)
            result["index"] = {"name": index, "status": index_response.status_code}
            if index_response.status_code == 404:
                result["index"]["exists"] = False
            elif index_response.status_code < 400:
                result["index"]["exists"] = True
            else:
                raise RuntimeError(f"Index check failed ({index_response.status_code}).")
        return result


def github_cli_token() -> str:
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def github_login() -> str:
    try:
        result = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def resolve_github_token(token: str = "") -> str:
    token = (token or "").strip()
    return token or github_cli_token()


def _github_headers(token: str) -> dict:
    return {
        "authorization": f"Bearer {token}",
        "accept": "application/vnd.github+json",
        "user-agent": "melody-harness",
        "x-github-api-version": "2022-11-28",
    }


async def test_github(token: str, owner: str = "", repo: str = "") -> dict:
    token = resolve_github_token(token)
    if not token:
        raise ValueError("Sign in with gh, or paste a token. Nothing was stored.")
    headers = _github_headers(token)
    async with httpx.AsyncClient(timeout=8) as client:
        user = await client.get("https://api.github.com/user", headers=headers)
        if user.status_code >= 400:
            raise RuntimeError(f"GitHub refused the token ({user.status_code}).")
        login = user.json().get("login", "")
        result = {"ok": True, "login": login, "repo": None}
        if owner and repo:
            repo_response = await client.get(
                f"https://api.github.com/repos/{owner}/{repo}", headers=headers
            )
            result["repo"] = {
                "name": f"{owner}/{repo}",
                "status": repo_response.status_code,
                "exists": repo_response.status_code < 400,
            }
        return result


async def create_test_repo(token: str, name: str = TEST_REPO) -> dict:
    name = (name or TEST_REPO).strip()
    if not REPO_NAME.match(name):
        raise ValueError("Melody only creates a private repo whose name starts with melody-.")
    token = resolve_github_token(token)
    if not token:
        raise ValueError("Sign in with gh, or paste a token. Nothing was stored.")
    headers = _github_headers(token)
    body = {
        "name": name,
        "description": "Private connection test created by Melody. Safe to delete.",
        "private": True,
        "auto_init": True,
    }
    async with httpx.AsyncClient(timeout=20) as client:
        created = await client.post("https://api.github.com/user/repos", headers=headers, json=body)
        if created.status_code < 300:
            payload = created.json()
            return {
                "ok": True,
                "created": True,
                "full_name": payload.get("full_name", ""),
                "html_url": payload.get("html_url", ""),
                "private": True,
            }
        if created.status_code == 422:
            user = await client.get("https://api.github.com/user", headers=headers)
            login = user.json().get("login", "") if user.status_code < 300 else ""
            existing = await client.get(f"https://api.github.com/repos/{login}/{name}", headers=headers)
            if existing.status_code < 300:
                payload = existing.json()
                return {
                    "ok": True,
                    "created": False,
                    "full_name": payload.get("full_name", f"{login}/{name}"),
                    "html_url": payload.get("html_url", ""),
                    "private": bool(payload.get("private")),
                }
        message = ""
        if created.headers.get("content-type", "").startswith("application/json"):
            message = created.json().get("message", "")
        raise RuntimeError(f"GitHub did not create the repo ({created.status_code}): {message or created.text[:180]}")
