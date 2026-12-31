"""Strict Connect Auth JWT verifier for FastMCP."""

from __future__ import annotations

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.jwt import JWTVerifier


class McpbundlesJWTVerifier(JWTVerifier):
    """JWT verifier with JWKS kid retry and strict ``client_id`` handling.

    Connect Auth always mints ``client_id`` separately from ``sub``. This
    verifier does not fall back ``client_id`` to ``sub`` (unlike generic
    ``JWTVerifier``).
    """

    async def _get_jwks_key(self, kid: str | None) -> str:
        try:
            return await super()._get_jwks_key(kid)
        except ValueError as exc:
            message = str(exc)
            if kid and "not found in JWKS" in message:
                self._jwks_cache_time = 0.0
                return await super()._get_jwks_key(kid)
            raise

    async def load_access_token(self, token: str) -> AccessToken | None:
        access_token = await super().load_access_token(token)
        if access_token is None:
            return None

        claims = access_token.claims
        raw_client_id = claims.get("client_id") or claims.get("azp")
        if not isinstance(raw_client_id, str) or not raw_client_id.strip():
            self.logger.debug(
                "Bearer token rejected: Connect Auth token missing client_id claim"
            )
            return None

        if access_token.client_id != raw_client_id:
            return access_token.model_copy(update={"client_id": raw_client_id})
        return access_token


# The curve of a published key decides the one algorithm its tokens may use.
_ALGORITHM_BY_CURVE = {
    "secp256r1": "ES256",
    "secp384r1": "ES384",
}


def _pem_and_algorithm(public_key: object) -> tuple[str, str]:
    """Return a published key as PEM, with the algorithm its curve allows.

    Early FastMCP 3 releases return key objects from the key set, later ones PEM.
    """
    key = public_key
    if isinstance(key, str):
        key = key.encode()
    if isinstance(key, bytes):
        key = serialization.load_pem_public_key(key)
    if (
        not isinstance(key, ec.EllipticCurvePublicKey)
        or key.curve.name not in _ALGORITHM_BY_CURVE
    ):
        raise ValueError("Connect Auth signing keys must be P-256 or P-384")

    pem = key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem.decode(), _ALGORITHM_BY_CURVE[key.curve.name]


class McpbundlesTenantJWTVerifier(McpbundlesJWTVerifier):
    """Verify tokens from a Connect Auth tenant that signs with ES256 or ES384.

    FastMCP's ``JWTVerifier`` accepts one algorithm. This verifier finds the
    token's key in the tenant's published key set and takes the algorithm from
    that key, never from the token. A token that claims any other algorithm
    fails verification.
    """

    def __init__(
        self,
        *,
        jwks_uri: str,
        issuer: str | list[str],
        audience: str | list[str],
        required_scopes: list[str] | None = None,
    ) -> None:
        # The base class needs one algorithm. load_access_token does not use it.
        super().__init__(
            jwks_uri=jwks_uri,
            issuer=issuer,
            audience=audience,
            algorithm="ES256",
            required_scopes=required_scopes,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        try:
            public_key, algorithm = _pem_and_algorithm(
                await self._get_verification_key(token)
            )
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            self.logger.debug("Token validation failed: %s", exc)
            return None

        # A verifier per token, so concurrent requests never share an algorithm.
        verifier = McpbundlesJWTVerifier(
            public_key=public_key,
            issuer=self.issuer,
            audience=self.audience,
            algorithm=algorithm,
            required_scopes=self.required_scopes or None,
        )
        return await verifier.load_access_token(token)
