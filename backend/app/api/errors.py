import logging
from secrets import compare_digest

from fastapi import HTTPException, Request
from fastapi.dependencies.utils import request_params_to_args
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from backend.app.config import Settings


class ErrorResponse(BaseModel):
    detail: str


RESPONSES = {
    401: {"model": ErrorResponse, "description": "Administrator credentials required."},
    409: {"model": ErrorResponse, "description": "Monitor state conflict."},
    400: {"model": ErrorResponse, "description": "Invalid request parameters."},
    404: {"model": ErrorResponse, "description": "Monitor not found or API unavailable outside development/test."},
    503: {"model": ErrorResponse, "description": "Database not configured or operation failed."},
    500: {"model": ErrorResponse, "description": "Internal server error."},
    # A documented fallback prevents FastAPI from adding an automatic 422.
    "default": {"model": ErrorResponse, "description": "Other HTTP error."},
}


class MonitoringRoute(APIRoute):
    """Keep the environment gate and error handling local to monitoring routes."""

    async def handle(self, scope, receive, send):
        settings = getattr(scope["app"].state, "settings", None)
        if type(settings) is not Settings or getattr(settings, "env", None) not in ("development", "test"):
            raise HTTPException(404, "Not Found")
        token = settings.admin_token
        headers = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
        if (token is None or len(headers) != 1 or headers[0][:7].lower() != b"bearer "
                or not compare_digest(headers[0][7:], token.get_secret_value().encode("ascii"))):
            raise HTTPException(401, "Authentication required.", headers={"WWW-Authenticate": "Bearer"})
        try:
            await super().handle(scope, receive, send)
        except SQLAlchemyError:
            # Also cover dependency overrides without the normal session error handler.
            raise HTTPException(503, "Database operation failed.") from None

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def read(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                pass
            except HTTPException as exc:
                # Missing DB configuration can precede FastAPI's path/query validation.
                if exc.status_code == 404 and exc.detail == "Monitor not found.":
                    raise
                if exc.status_code == 409 and exc.detail == "Monitor state conflict.":
                    raise
                if exc.status_code == 400:
                    return JSONResponse({"detail": "Invalid request parameters."}, status_code=400)
                if exc.status_code != 503:
                    return JSONResponse({"detail": "Internal server error."}, status_code=500)
                fields = self.dependant
                _, path_errors = request_params_to_args(fields.path_params, request.path_params)
                _, query_errors = request_params_to_args(fields.query_params, request.query_params)
                if not path_errors and not query_errors:
                    if exc.detail == "Database is not configured.":
                        raise
                    raise HTTPException(503, "Database operation failed.") from None
            except SQLAlchemyError:
                raise  # Let the function-scoped session close and translate the error.
            except Exception:
                logging.getLogger("servicewatch.api").error("Internal monitoring API failure.")
                return JSONResponse({"detail": "Internal server error."}, status_code=500)
            return JSONResponse({"detail": "Invalid request parameters."}, status_code=400)

        return read
