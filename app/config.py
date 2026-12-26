"""All settings come from environment variables (see .env.example)."""

import logging
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Tiny .env reader. Real environment variables always win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv(ROOT / ".env")


# Vercel sets this. There, every copy of the app must share one database and one secret.
ON_VERCEL = bool(os.getenv("VERCEL"))
if ON_VERCEL and (missing := [k for k in ("DATABASE_URL", "JWT_SECRET") if not os.getenv(k)]):
    raise RuntimeError(f"Set {' and '.join(missing)} in Vercel under Settings, Environment Variables, then redeploy.")


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", f"sqlite:///{ROOT / 'twiggy.db'}")
    # Neon and Supabase hand out postgres:// or postgresql://; we use the psycopg 3 driver.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


DATABASE_URL = _database_url()

JWT_SECRET = os.getenv("JWT_SECRET", "")
if not JWT_SECRET:
    JWT_SECRET = secrets.token_urlsafe(48)
    logging.getLogger("twiggy").warning("JWT_SECRET is not set: tokens will stop working on restart.")

COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true" if ON_VERCEL else "false").lower() == "true"

# --- Business rules -------------------------------------------------------
HIGH_VALUE_LIMIT = 2000  # rupees; above this we ask the user a second time
CONFIRMATION_TTL_SECONDS = int(os.getenv("CONFIRMATION_TTL_SECONDS", "600"))
MAX_QUANTITY = 50
# Seconds after placing at which an order becomes ACCEPTED, PREPARING, OUT_FOR_DELIVERY, DELIVERED.
ORDER_SIM_SECONDS = [int(x) for x in os.getenv("ORDER_SIM_SECONDS", "30,90,150,240").split(",")]
# The dataset's is_open flag is always enforced. open_hours can be enforced too, but that
# makes 12 late-night restaurants vanish in the daytime, so it is opt-in.
ENFORCE_OPEN_HOURS = os.getenv("ENFORCE_OPEN_HOURS", "false").lower() == "true"

# --- LLM (any OpenAI-compatible endpoint) -----------------------------------
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
# Comma-separated: if the first model is rate limited, the next one is tried.
LLM_MODELS = [m.strip() for m in os.getenv("LLM_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite").split(",") if m.strip()]
LLM_PRICE_IN = float(os.getenv("LLM_PRICE_IN", "0"))  # USD per 1M input tokens
LLM_PRICE_OUT = float(os.getenv("LLM_PRICE_OUT", "0"))  # USD per 1M output tokens
# Free tiers are sometimes slow. Give up on a model that has said nothing after a few seconds,
# and never let the models take longer than this for one chat turn.
LLM_FIRST_TOKEN_SECONDS = float(os.getenv("LLM_FIRST_TOKEN_SECONDS", "12"))
LLM_TURN_SECONDS = float(os.getenv("LLM_TURN_SECONDS", "35"))
# Ordering food needs little deep thought. Leave empty for providers without this setting.
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "low")

# Empty: Genie talks to the MCP server inside this process. Set a URL to use a remote one.
MCP_URL = os.getenv("MCP_URL", "")
