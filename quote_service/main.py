from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from quote_service.config import Settings, load_settings
from quote_service.models import Draft
from quote_service.service import QuoteService, ServiceError

Actor = Annotated[str, Header(alias="X-User-ID", min_length=1)]


def create_app(settings: Settings | None = None, service: QuoteService | None = None) -> FastAPI:
    app = FastAPI(title="Ridgeline Quote Approvals")
    app.state.service = service or QuoteService(settings or load_settings())

    @app.exception_handler(ServiceError)
    def service_error(request: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(httpx.HTTPStatusError)
    def stock_error(request: Request, exc: httpx.HTTPStatusError) -> JSONResponse:
        return JSONResponse(
            status_code=502,
            content={"detail": f"Stock API returned HTTP {exc.response.status_code}"},
        )

    @app.post("/quotes", status_code=201)
    def create_quote(draft: Draft, actor: Actor):
        return app.state.service.create(draft, actor)

    @app.get("/quotes")
    def list_quotes():
        return app.state.service.list_quotes()

    @app.get("/quotes/{draft_id}")
    def get_quote(draft_id: str):
        return app.state.service.get_quote(draft_id)

    @app.get("/quotes/{draft_id}/audit")
    def get_audit(draft_id: str):
        return app.state.service.history(draft_id)

    @app.post("/quotes/{draft_id}/review")
    def review_quote(draft_id: str, actor: Actor):
        return app.state.service.transition(draft_id, actor, "review")

    @app.post("/quotes/{draft_id}/approve")
    def approve_quote(draft_id: str, actor: Actor):
        return app.state.service.transition(draft_id, actor, "approve")

    @app.post("/quotes/{draft_id}/reject")
    def reject_quote(draft_id: str, actor: Actor):
        return app.state.service.transition(draft_id, actor, "reject")

    return app
