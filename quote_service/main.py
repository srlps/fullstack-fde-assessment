"""HTTP endpoints and application factory for the quote service."""

from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from quote_service.config import Settings, load_settings
from quote_service.models import Draft
from quote_service.service import QuoteService, ServiceError

Actor = Annotated[str, Header(alias="X-User-ID", min_length=1)]


def create_app(settings: Settings | None = None, service: QuoteService | None = None) -> FastAPI:
    """Create the API using supplied settings or an injected service."""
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
        """Create and route a draft submitted by the actor."""
        return app.state.service.create(draft, actor)

    @app.get("/quotes")
    def list_quotes():
        """List quotes in insertion order."""
        return app.state.service.list_quotes()

    @app.get("/quotes/{draft_id}")
    def get_quote(draft_id: str):
        """Return a quote by draft ID, or 404 if it is absent."""
        return app.state.service.get_quote(draft_id)

    @app.patch("/quotes/{draft_id}", status_code=501)
    def edit_quote(draft_id: str):
        """Return 501; quote editing is not implemented."""
        return JSONResponse(status_code=501, content={"detail": "Quote editing is not implemented"})

    @app.get("/quotes/{draft_id}/audit")
    def get_audit(draft_id: str):
        """Return recorded state changes for a quote."""
        return app.state.service.history(draft_id)

    @app.post("/quotes/{draft_id}/review")
    def review_quote(draft_id: str, actor: Actor):
        """Record a specialist review for a pending quote."""
        return app.state.service.transition(draft_id, actor, "review")

    @app.post("/quotes/{draft_id}/approve")
    def approve_quote(draft_id: str, actor: Actor):
        """Approve the current manager or specialist-final step."""
        return app.state.service.transition(draft_id, actor, "approve")

    @app.post("/quotes/{draft_id}/reject")
    def reject_quote(draft_id: str, actor: Actor):
        """Reject a quote at its current authorized approval step."""
        return app.state.service.transition(draft_id, actor, "reject")

    return app
