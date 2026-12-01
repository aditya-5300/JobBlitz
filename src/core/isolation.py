"""ASGI identity boundary: scopes settings, files, workers and private assets."""
from urllib.parse import urlsplit
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from config.settings import load_user_settings
from src.core.accounts import identify,COOKIE
from src.core.user_context import current_user,current_settings
class IsolationMiddleware:
    """Enforces session authentication, same-origin CSRF checks, and per-user ContextVars."""

    def __init__(self,app): self.app=app
    async def __call__(self,scope,receive,send):
        if scope["type"]!="http": return await self.app(scope,receive,send)
        request=Request(scope); path=request.url.path
        # Reject cross-origin state-changing requests to protect against CSRF
        if request.method not in {"GET","HEAD","OPTIONS"}:
            origin=request.headers.get("origin")
            if origin and urlsplit(origin).netloc!=request.headers.get("host"):
                return await JSONResponse({"detail":"Cross-origin request rejected"},403)(scope,receive,send)
        if path.startswith("/api/auth/") or path in {"/login","/demo/ats","/demo/submitted"}:
            return await self.app(scope,receive,send)
        user=identify(request.cookies.get(COOKIE))
        if not user:
            response=JSONResponse({"detail":"Sign in required"},401) if path.startswith("/api/") else RedirectResponse("/login")
            return await response(scope,receive,send)
        user_token=current_user.set(user["id"])
        settings_token=current_settings.set(load_user_settings(user["id"]))
        async def private_send(message):
            if message["type"]=="http.response.start":
                message.setdefault("headers",[]).append((b"cache-control",b"no-store"))
                message["headers"].append((b"x-content-type-options",b"nosniff"))
            await send(message)
        try: await self.app(scope,receive,private_send)
        finally:
            current_settings.reset(settings_token); current_user.reset(user_token)
