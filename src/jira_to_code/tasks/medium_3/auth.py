from fastapi import Header, HTTPException

API_KEY = "secret-key"


def require_auth(fn):
    """Reject requests without a valid X-API-Key header."""

    async def wrapper(x_api_key: str = Header(default="")):
        if x_api_key != API_KEY:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return fn()

    return wrapper
