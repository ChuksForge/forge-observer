"""
packages/tenancy/identity.py

Dashboard-user identity from a Clerk session token.

Verification (signature, expiry, issuer) is done by `ClerkVerifier`, which uses PyJWT and Clerk's
JWKS. Mapping claims to an Identity is a separate pure function so it can be tested without keys.

Clerk emits two claim shapes for the active organization: v1 (`org_id`, `org_slug`, `org_role`)
and v2 (a nested `o` object with `id`, `slg`, `rol`). Both are accepted. A user with no active
organization is refused: every dashboard request must be made in an organization.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional


class AuthError(Exception):
    """Authentication failed. `status` is the HTTP status to return."""

    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Identity:
    user_id: str
    clerk_org_id: str
    org_slug: Optional[str]
    role: str                     # "admin" | "member"


def claims_to_identity(claims: dict) -> Identity:
    user_id = claims.get("sub")
    if not user_id:
        raise AuthError("token has no subject")
    nested = claims.get("o") if isinstance(claims.get("o"), dict) else {}
    org_id = claims.get("org_id") or nested.get("id")
    if not org_id:
        raise AuthError("no active organization: select or create an organization", status=403)
    raw_role = str(claims.get("org_role") or nested.get("rol") or "member")
    role = "admin" if raw_role.split(":")[-1] == "admin" else "member"
    return Identity(user_id=user_id, clerk_org_id=org_id,
                    org_slug=claims.get("org_slug") or nested.get("slg"), role=role)


class ClerkVerifier:
    """
    Verifies Clerk session JWTs. `decode` is injectable for tests; the default uses PyJWT
    (`pip install "PyJWT[crypto]"`) with Clerk's JWKS endpoint (keys are cached by PyJWKClient).
    """

    def __init__(self, jwks_url: str, issuer: str, authorized_parties: Optional[list[str]] = None,
                 decode: Optional[Callable[[str], dict]] = None):
        self.issuer, self.authorized_parties = issuer, authorized_parties or []
        self._decode = decode or self._pyjwt_decode(jwks_url, issuer)

    @staticmethod
    def _pyjwt_decode(jwks_url: str, issuer: str) -> Callable[[str], dict]:
        import jwt                                     # lazy: only needed when Clerk is configured
        client = jwt.PyJWKClient(jwks_url, cache_keys=True)

        def decode(token: str) -> dict:
            key = client.get_signing_key_from_jwt(token).key
            return jwt.decode(token, key, algorithms=["RS256"], issuer=issuer,
                              options={"require": ["exp", "iat", "sub"], "verify_aud": False})
        return decode

    def verify(self, token: str) -> Identity:
        try:
            claims = self._decode(token)
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(f"invalid session token: {type(exc).__name__}") from exc
        azp = claims.get("azp")
        if self.authorized_parties and azp and azp not in self.authorized_parties:
            raise AuthError("token was issued for a different application")
        return claims_to_identity(claims)
