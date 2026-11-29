"""Build the local API and serve the bounded workbench build."""
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse

from ..incidents import Conflict, Missing
from ..snapshot import _contained, _safe_path
from ..storage.db import Database
from .analysis_routes import router as analysis_router
from .routes import router
from .security import LocalOnly, error


def create_app(config, db=None):
    db = db or Database(config)
    app = FastAPI(title="GLIDE RCA", version="1", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(LocalOnly, config=config)

    def fail(request, status, code, details=None):
        return error(request.state.request_id, code, status, details)

    @app.exception_handler(RequestValidationError)
    def invalid(request: Request, exc):
        fields = [{"field": ".".join(str(part) for part in item["loc"][:2]
                                     if part in {"body", "query", "header", "path", "Idempotency-Key"}),
                   "type": item["type"]} for item in exc.errors()[:20]]
        return fail(request, 422, "invalid_request", {"fields": fields})

    @app.exception_handler(Conflict)
    def conflict(request: Request, exc):
        return fail(request, 409, str(exc), exc.details)

    @app.exception_handler(Missing)
    def missing(request: Request, exc):
        return fail(request, 404, str(exc))

    @app.exception_handler(ValueError)
    def invalid_value(request: Request, exc):
        return fail(request, 422, str(exc) if str(exc) in {"invalid_cursor", "unknown_entry_entity",
                                                         "invalid_idempotency_key"} else "invalid_request")

    @app.exception_handler(HTTPException)
    def unhandled_endpoint(request: Request, exc):
        return fail(request, exc.status_code, "not_found" if exc.status_code == 404 else "request_rejected")

    for expected in (SQLAlchemyError, RuntimeError, OSError):
        async def temporarily_unavailable(request: Request, exc):
            code = str(exc) if str(exc) in {"storage_limit", "database_not_initialized",
                                            "incompatible_database_schema"} else "backend_unavailable"
            return fail(request, 503, code)
        app.add_exception_handler(expected, temporarily_unavailable)

    app.include_router(router(config, db))
    app.include_router(analysis_router(config, db))

    @app.get("/{path:path}", include_in_schema=False)
    def static(path: str):
        base = _safe_path(config.frontend)
        route = Path(path)
        if path.startswith("assets/") and route.suffix in (".js", ".css", ".woff2", ".png", ".svg"):
            target = _contained(base, path)
        elif path in ("", "new", "sources", "evaluations") or (
                path.startswith("incidents/") and len(path.split("/")) == 2
                and len(path.split("/")[1]) == 32 and set(path.split("/")[1]) <= set("0123456789abcdef")):
            target = _contained(base, "index.html")
        else:
            raise HTTPException(404)
        if not target.is_file():
            raise HTTPException(404)
        return FileResponse(target, headers={"Cache-Control": "no-store"})

    return app
