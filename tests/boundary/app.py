"""A harmless stand-in for Buttons behind the real service boundary.

scripts/check-service-boundary.sh runs this in a throwaway Compose
project, with the real Caddyfile in front, to prove who can reach the
API on a real Docker network (#2017).
"""

from fastapi import FastAPI

from backend.core import service_boundary

app = FastAPI()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/system/health")
def operator_route():
    return {"reached": "an operator route"}


app.add_middleware(
    service_boundary.ServiceBoundary, **service_boundary.settings_from_env()
)
