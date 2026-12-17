"""Interface for a future ministry directory login (SPEC §8). Not implemented in phase 1."""

from typing import Protocol


class IdentityProvider(Protocol):
    def authorization_url(self, state: str) -> str: ...

    async def exchange_code(self, code: str) -> dict:
        """Return the verified ID token claims (at least `email`)."""
        ...
