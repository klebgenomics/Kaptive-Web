"""Auth routes module."""

from authlib.integrations.starlette_client import OAuthError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import APIKeyHeader

from kaptive_web.core.auth import Authorizer
from kaptive_web.core.config import settings
from kaptive_web.db.repository import Repository, User

router = APIRouter(prefix="/auth", tags=["auth"])

api_key_header = APIKeyHeader(name="X-API-Key")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "[::1]", "localhost"})


def _is_github_configured() -> bool:
    """Return True when GitHub OAuth2 client ID and secret are configured."""
    return bool(settings.github_client_id and settings.github_client_secret)


def _is_orcid_configured() -> bool:
    """Return True when ORCID OAuth2 client ID and secret are configured."""
    return bool(settings.orcid_client_id and settings.orcid_client_secret)


def _extract_hostname(host_value: str) -> str:
    """Extract lowercase hostname from a Host header (handling IPv4, localhost, and bracketed IPv6)."""
    val = host_value.strip().lower()
    if not val:
        return ""
    if val.startswith("["):
        end = val.find("]")
        return val[: end + 1] if end != -1 else val
    return val.split(":")[0]


def is_direct_loopback_request(request: Request) -> bool:
    """Return True only when the request originates directly from loopback targeting a localhost Host."""
    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host not in _LOOPBACK_HOSTS:
        return False

    host_header = _extract_hostname(request.headers.get("host", ""))
    if host_header and host_header not in _LOOPBACK_HOSTS:
        return False

    forwarded_for = request.headers.get("x-forwarded-for", "").split(",")[0].strip().lower()
    if forwarded_for and forwarded_for not in _LOOPBACK_HOSTS:
        return False

    forwarded_host = _extract_hostname(request.headers.get("x-forwarded-host", ""))
    if forwarded_host and forwarded_host not in _LOOPBACK_HOSTS:
        return False

    return True


def get_repository() -> Repository:
    """Get the database repository."""
    return Repository(settings.database_url.replace("sqlite+aiosqlite:///", ""))


async def get_current_user(api_key: str = Depends(api_key_header), repo: Repository = Depends(get_repository)) -> User:
    """Get the current authenticated user."""
    user = await repo.get_user_by_api_key(api_key)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API Key")
    return user


@router.get("/providers")
async def get_auth_providers(request: Request) -> dict[str, bool]:
    """Return enabled authentication providers for the current server and client origin."""
    loopback = is_direct_loopback_request(request)
    github_enabled = _is_github_configured()
    orcid_enabled = _is_orcid_configured()
    return {
        "github": github_enabled,
        "orcid": orcid_enabled,
        "local_login": loopback,
        "local_auto_login": loopback and not (github_enabled or orcid_enabled),
    }


@router.post("/local")
async def local_single_user_login(
    request: Request,
    repo: Repository = Depends(get_repository),
) -> dict[str, str]:
    """Sign in or provision the local dev/single-user session on direct loopback."""
    if not is_direct_loopback_request(request):
        raise HTTPException(status_code=403, detail="Local login is disabled for non-loopback requests.")

    scoped_id = "local_user"
    user = await repo.get_user_by_id(scoped_id)
    if user is None:
        user = await repo.create_user(scoped_id, Authorizer.generate_api_key())
    return {"id": user.id, "api_key": user.api_key}


@router.get("/me")
async def get_me(user: User = Depends(get_current_user)) -> dict[str, str]:
    """Returns the current user's profile."""
    return {"id": user.id, "api_key": user.api_key}


@router.delete("/me")
async def delete_me(
    user: User = Depends(get_current_user), repo: Repository = Depends(get_repository)
) -> dict[str, str]:
    """Deletes the current user and all associated data."""
    await repo.delete_user_cascade(user.id)
    return {"status": "deleted"}


async def handle_user_login(repo: Repository, scoped_id: str) -> RedirectResponse:
    """Helper method to check the DB, generate API keys, and redirect."""
    user = await repo.get_user_by_id(scoped_id)
    if not user:
        api_key = Authorizer.generate_api_key()
        await repo.create_user(scoped_id, api_key)
        return RedirectResponse(f"/?api_key={api_key}")
    return RedirectResponse(f"/?api_key={user.api_key}")


# --- ORCID Logic ---
@router.get("/orcid/login")
async def orcid_login(request: Request) -> RedirectResponse:
    """Redirects the user to ORCID for authentication."""
    if not _is_orcid_configured():
        raise HTTPException(status_code=503, detail="ORCID OAuth2 is not configured on this server.")
    redirect_uri = str(request.url_for("orcid_callback"))
    return await Authorizer.oauth.orcid.authorize_redirect(request, redirect_uri)


@router.get("/orcid/callback")
async def orcid_callback(request: Request, repo: Repository = Depends(get_repository)) -> RedirectResponse:
    """Handles the ORCID OAuth2 callback."""
    try:
        token = await Authorizer.oauth.orcid.authorize_access_token(request)

        orcid_str = token.get("orcid")
        if not orcid_str:
            raise ValueError("ORCID iD not found in token response.")

    except OAuthError as e:
        raise HTTPException(status_code=400, detail=f"OAuth Error: {e.error}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"ORCID Auth Failed: {e}")

    orcid_id = f"orcid_{orcid_str}"
    return await handle_user_login(repo, orcid_id)


# --- GitHub Logic ---
@router.get("/github/login")
async def github_login(request: Request) -> RedirectResponse:
    """Redirects the user to GitHub for authentication."""
    if not _is_github_configured():
        raise HTTPException(status_code=503, detail="GitHub OAuth2 is not configured on this server.")
    redirect_uri = str(request.url_for("github_callback"))
    return await Authorizer.oauth.github.authorize_redirect(request, redirect_uri)


@router.get("/github/callback")
async def github_callback(request: Request, repo: Repository = Depends(get_repository)) -> RedirectResponse:
    """Handles the GitHub OAuth2 callback."""
    try:
        token = await Authorizer.oauth.github.authorize_access_token(request)

        resp = await Authorizer.oauth.github.get("user", token=token)
        resp.raise_for_status()
        user_data = resp.json()

        github_str = str(user_data["id"])

    except OAuthError as e:
        raise HTTPException(status_code=400, detail=f"OAuth Error: {e.error}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"GitHub Auth Failed: {e}")

    github_id = f"github_{github_str}"
    return await handle_user_login(repo, github_id)
