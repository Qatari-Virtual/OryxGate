"""RS256 signing key handling and token issue/verification.

Run `python -m app.identity.keys <path>` to create the key if it does not exist.
"""

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def ensure_key(path: Path) -> bool:
    """Create an RSA private key readable only by its owner. Never overwrites."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(pem)
    return True


class Signer:
    """Signs and verifies the service's JWTs."""

    def __init__(self, key_path: Path, issuer: str) -> None:
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("AUTH_SIGNING_KEY_PATH must contain an RSA private key")
        self._private = key
        self._public = key.public_key()
        self.issuer = issuer
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._public))
        thumbprint = hashlib.sha256(f"{jwk['n']}.{jwk['e']}".encode()).digest()
        self.kid = base64.urlsafe_b64encode(thumbprint).rstrip(b"=").decode()[:16]
        self.jwk: dict[str, Any] = {**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}

    def sign(self, claims: dict[str, Any], token_type: str = "JWT") -> str:
        return jwt.encode(
            {"iss": self.issuer, **claims},
            self._private,
            algorithm="RS256",
            headers={"kid": self.kid, "typ": token_type},
        )

    def verify(
        self, token: str, *, audience: str | None, token_type: str, allow_expired: bool = False
    ) -> dict[str, Any] | None:
        try:
            if jwt.get_unverified_header(token).get("typ") != token_type:
                return None
            claims: dict[str, Any] = jwt.decode(
                token,
                self._public,
                algorithms=["RS256"],
                issuer=self.issuer,
                audience=audience,
                options={"verify_exp": not allow_expired, "verify_aud": audience is not None},
            )
        except jwt.PyJWTError:
            return None
        return claims


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: python -m app.identity.keys <path>")
    path = Path(sys.argv[1]).expanduser()
    print(f"{'Created' if ensure_key(path) else 'Keeping existing'} signing key: {path}")


if __name__ == "__main__":
    main()
