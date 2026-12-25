"""Login status."""
from typing import Any, Dict

from src.common import NoInput, ServerBase
from src.github_auth import SCOPES
from src.github_client import missing_scopes


class AccountMixin(ServerBase):
    async def auth_status(self, payload: NoInput) -> Dict[str, Any]:
        login = await self._login()
        scopes = await self.client.get_scopes()
        missing = missing_scopes(scopes, list(SCOPES))
        status: Dict[str, Any] = {
            "login": login,
            "scopes": sorted(scopes) if scopes is not None else "not reported (fine-grained or app token)",
            "rate_limit_remaining": self.client.rate_remaining,
            "rate_limit": self.client.rate_limit,
        }
        if missing:
            status["missing_scopes"] = missing
            status["note"] = f"Some commands need more permission. To grant it: gh auth refresh -s {','.join(missing)}"
        return status
