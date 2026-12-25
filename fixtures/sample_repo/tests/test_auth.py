from src.auth import verify_token

def test_verify_token():
    assert verify_token("rg_live_123") is True
    assert verify_token("bad") is False
