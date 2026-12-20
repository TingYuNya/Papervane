from fastapi import HTTPException, Request, status

from ..config import Settings, _is_loopback


def local_demo_request(request: Request) -> bool:
    """Only directly connected loopback clients may use a local demo session."""
    if not request.app.state.settings.demo_auth_available or not request.client:
        return False
    if any(header in request.headers for header in ("forwarded", "x-forwarded-for", "x-real-ip")):
        return False
    if len(request.headers.getlist("host")) != 1:
        return False
    try:
        host = request.url.hostname
    except ValueError:
        return False
    # In-process ASGI clients have no network address. A TCP peer cannot
    # supply its own ASGI client tuple.
    return _is_loopback(host) and (
        _is_loopback(request.client.host) or request.client.host == "testclient"
    )


def require_allowed_origin(request: Request) -> None:
    settings: Settings = request.app.state.settings
    origin = request.headers.get("origin")
    if origin not in settings.allowed_origins:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="请求来源无效")
