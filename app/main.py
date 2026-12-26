"""Application entry point: REST API, MCP server and web app in one process."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import router
from app.config import LLM_API_KEY, ROOT
from app.mcp_server import mcp, mcp_app
from app.seed import seed
from app.services import ServiceError


@asynccontextmanager
async def lifespan(_app: FastAPI):
    seed()
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy", version="1.0", lifespan=lifespan)


@app.exception_handler(ServiceError)
async def service_error(_request: Request, err: ServiceError):
    return JSONResponse({"code": err.code, "detail": err.message}, err.http_status)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    return {"ok": True, "agent": "llm" if LLM_API_KEY else "rules"}


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(ROOT / "web" / "index.html")


app.include_router(router)
app.mount("/static", StaticFiles(directory=ROOT / "web"), name="static")
app.mount("/", mcp_app)  # serves /mcp; mounted last so it only sees paths nothing else took
