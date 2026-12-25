"""Minimal HTTP server entrypoint."""

from src.auth import verify_token

def handle_request(token: str) -> dict:
    return {"authorized": verify_token(token)}
