"""Personal sessions for supplier and controlled receiving actions."""

from typing import Annotated

from fastapi import Depends

from app.api.deps import AuthContext, get_request_auth
from app.core.security.errors import ForbiddenScope


async def require_session(auth: Annotated[AuthContext | None, Depends(get_request_auth)]) -> None:
    if auth and auth.kind != "bearer":
        raise ForbiddenScope("This operation requires a user session")
