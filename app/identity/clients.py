"""Registry of applications allowed to use central sign-in.

Run `python -m app.identity.clients <client_id>` to generate a client secret.
"""

import hashlib
import secrets
import sys
from pathlib import Path

from pydantic import BaseModel, Field


class Client(BaseModel):
    client_id: str = Field(min_length=1)
    name: str
    client_secret_sha256: str | None = None
    redirect_uris: list[str] = Field(min_length=1)
    post_logout_redirect_uris: list[str] = []

    def secret_matches(self, secret: str) -> bool:
        if self.client_secret_sha256 is None:
            return True
        digest = hashlib.sha256(secret.encode()).hexdigest()
        return secrets.compare_digest(digest.encode(), self.client_secret_sha256.lower().encode())


class _Registry(BaseModel):
    clients: list[Client] = Field(min_length=1)


def load_clients(path: Path) -> dict[str, Client]:
    """Load and validate the client file; raise ValueError/OSError so startup fails loudly."""
    registry = _Registry.model_validate_json(path.read_text(encoding="utf-8"))
    clients = {client.client_id: client for client in registry.clients}
    if len(clients) != len(registry.clients):
        raise ValueError("Duplicate client_id in client registry")
    return clients


def new_secret() -> tuple[str, str]:
    secret = secrets.token_urlsafe(32)
    return secret, hashlib.sha256(secret.encode()).hexdigest()


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: python -m app.identity.clients <client_id>")
    secret, digest = new_secret()
    print(f"client_id:            {sys.argv[1]}")
    print(f"client_secret:        {secret}   (put this in the application's .env)")
    print(f"client_secret_sha256: {digest}   (put this in auth-clients.json)")


if __name__ == "__main__":
    main()
