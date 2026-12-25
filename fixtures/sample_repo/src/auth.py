"""Current authentication module (moved from src/legacy/auth.py)."""

def verify_token(token: str) -> bool:
    return bool(token and token.startswith("rg_"))
