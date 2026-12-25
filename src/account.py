"""Login status and logout."""
from typing import Any, Dict

from src.common import NoInput, ServerBase
from src.github_auth import OAUTH_SCOPES, clear_token, get_stored_token
from src.github_client import missing_scopes


class AccountMixin(ServerBase):
    async def auth_status(self, payload: NoInput) -> Dict[str, Any]:
        login = await self._login()
        scopes = await self.client.get_scopes()
        missing = missing_scopes(scopes, OAUTH_SCOPES.split())
        status: Dict[str, Any] = {
            "login": login,
            "scopes": sorted(scopes) if scopes is not None else "not reported (fine-grained or app token)",
            "rate_limit_remaining": self.client.rate_remaining,
            "rate_limit": self.client.rate_limit,
        }
        if missing:
            status["missing_scopes"] = missing
            status["note"] = "Some features need these scopes: log out and log in again to grant them."
        return status

    async def logout(self, payload: NoInput) -> Dict[str, Any]:
        """Remove GITHUB_TOKEN from .env (a GITHUB_TOKEN environment variable is not touched)."""
        had_token = bool(get_stored_token())
        clear_token()
        return {"status": "logged out" if had_token else "no saved login",
                "note": "The next command or LOGIN starts the GitHub device login again."}
