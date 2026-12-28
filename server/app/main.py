"""Build the API with an explicit, per-process credential and policy."""
import asyncio
import hmac

from fastapi import FastAPI, Request

from app.config import Settings
from app.errors import OpenAIError
from app.ledger import CallLedger
from app.routes import chat, codex, models


class BearerGate:
    def __init__(self, app, secret):
        self.app = app
        self.secret = secret.encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            values = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
            if (len(values) != 1 or values[0][:7].lower() != b"bearer "
                    or not hmac.compare_digest(values[0][7:], self.secret)):
                error = OpenAIError("Authentication required", status_code=401, code="invalid_api_key")
                await error.response()(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(settings: Settings):
    settings.verify()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.settings = settings
    app.state.codex_calls = CallLedger(
        path=settings.workdir / "calls.sqlite3", archive_days=settings.archive_days,
        recover=settings.recover_history, require_journal=settings.require_journal,
    )
    app.state.image_limiter = asyncio.Semaphore(1)
    app.add_middleware(BearerGate, secret=settings.api_key)

    @app.exception_handler(OpenAIError)
    async def problem(request: Request, error: OpenAIError):
        return error.response()

    for router in (models.router, chat.router, codex.router):
        app.include_router(router)
    return app
