"""Which signing algorithms the default Connect Auth verifier accepts."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from mcpbundles_mcp_connect.fastmcp.jwt_verifier import McpbundlesTenantJWTVerifier
from mcpbundles_mcp_connect.fastmcp.provider import McpbundlesConnectProvider

from .sample_data import SAMPLE_PUBLIC_CONFIG

GOLDEN_ES384 = json.loads(
    (Path(__file__).parent / "fixtures" / "golden_access_token_es384.json").read_text()
)
EC_ALGORITHMS = {
    "ES256": (ec.SECP256R1(), "P-256", hashes.SHA256(), 32),
    "ES384": (ec.SECP384R1(), "P-384", hashes.SHA384(), 48),
    "ES512": (ec.SECP521R1(), "P-521", hashes.SHA512(), 66),
}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _signing_input(alg: str, kid: str | None, **claims: object) -> str:
    header = {"alg": alg, "typ": "JWT"}
    if kid is not None:
        header["kid"] = kid
    payload = {
        "iss": SAMPLE_PUBLIC_CONFIG["issuer"],
        "aud": SAMPLE_PUBLIC_CONFIG["origin_resource"],
        "sub": "user-1",
        "client_id": "client-1",
        "exp": int(time.time()) + 3600,
        **claims,
    }
    return f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(payload).encode())}"


class ECKey:
    """A generated tenant key that can publish itself and sign tokens."""

    def __init__(self, alg: str, kid: str = "tenant-key") -> None:
        self.alg = alg
        self.kid = kid
        self.curve, self.crv, self.hash, self.size = EC_ALGORITHMS[alg]
        self.private_key = ec.generate_private_key(self.curve)

    @property
    def jwk(self) -> dict[str, str]:
        numbers = self.private_key.public_key().public_numbers()
        return {
            "kty": "EC",
            "crv": self.crv,
            "x": _b64(numbers.x.to_bytes(self.size, "big")),
            "y": _b64(numbers.y.to_bytes(self.size, "big")),
            "kid": self.kid,
            "alg": self.alg,
            "use": "sig",
        }

    def sign(self, header_alg: str | None = None, **claims: object) -> str:
        """Sign with this key, optionally claiming another algorithm."""
        signing_input = _signing_input(header_alg or self.alg, self.kid, **claims)
        der = self.private_key.sign(signing_input.encode(), ec.ECDSA(self.hash))
        r, s = decode_dss_signature(der)
        raw = r.to_bytes(self.size, "big") + s.to_bytes(self.size, "big")
        return f"{signing_input}.{_b64(raw)}"


@pytest.fixture
def published_keys(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """The tenant's key set, served to every httpx client."""
    keys: list[dict[str, str]] = []

    async def get(self: httpx.AsyncClient, url: str, **kwargs: object) -> httpx.Response:
        assert str(url).endswith("/connect-auth/tenants/demo/.well-known/jwks.json")
        return httpx.Response(200, json={"keys": keys}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    return keys


def _verifier(**config: object) -> McpbundlesTenantJWTVerifier:
    provider = McpbundlesConnectProvider(
        listing_slug="demo",
        base_url="https://mcp.example.com",
        public_config={**SAMPLE_PUBLIC_CONFIG, **config},
    )
    assert isinstance(provider.token_verifier, McpbundlesTenantJWTVerifier)
    return provider.token_verifier


def _golden_verifier(**config: object) -> McpbundlesTenantJWTVerifier:
    golden = {
        key: GOLDEN_ES384[key]
        for key in ("issuer", "origin_resource", "bundle_proxy_resource")
    }
    return _verifier(**{**golden, **config})


async def test_accepts_golden_es384_token(published_keys: list) -> None:
    published_keys.extend(GOLDEN_ES384["jwks"]["keys"])
    expected = GOLDEN_ES384["expected"]

    token = await _golden_verifier().verify_token(GOLDEN_ES384["token"])

    assert token is not None
    assert token.claims["sub"] == expected["user_id"]
    assert token.claims["organization_id"] == expected["organization_id"]
    assert token.client_id == expected["client_id"]
    assert token.scopes == expected["scopes"]


async def test_accepts_both_algorithms_from_one_key_set(published_keys: list) -> None:
    p256, p384 = ECKey("ES256", "p256"), ECKey("ES384", "p384")
    published_keys.extend([p256.jwk, p384.jwk])
    verifier = _verifier()

    # Interleaved on one verifier: no request may affect another's algorithm.
    results = await asyncio.gather(
        *(verifier.verify_token(key.sign()) for key in [p256, p384] * 10)
    )

    assert all(result is not None for result in results)


@pytest.mark.parametrize(
    ("published_alg", "token_alg"), [("ES256", "ES384"), ("ES384", "ES256")]
)
async def test_rejects_algorithm_that_does_not_match_key(
    published_keys: list, published_alg: str, token_alg: str
) -> None:
    tenant_key = ECKey(published_alg)
    published_keys.append(tenant_key.jwk)
    verifier = _verifier()

    assert await verifier.verify_token(tenant_key.sign()) is not None
    # The tenant's own key, with a header naming the other algorithm.
    assert await verifier.verify_token(tenant_key.sign(header_alg=token_alg)) is None
    # Another key of the other algorithm, naming the tenant's key id.
    assert await verifier.verify_token(ECKey(token_alg).sign()) is None


async def test_rejects_es512_even_when_published(published_keys: list) -> None:
    key = ECKey("ES512")
    published_keys.append(key.jwk)

    assert await _verifier().verify_token(key.sign()) is None


async def test_rejects_rs256_even_when_published(published_keys: list) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private_key.public_key().public_numbers()
    published_keys.append(
        {
            "kty": "RSA",
            "n": _b64(numbers.n.to_bytes(256, "big")),
            "e": _b64(numbers.e.to_bytes(3, "big")),
            "kid": "tenant-key",
            "alg": "RS256",
        }
    )
    signing_input = _signing_input("RS256", "tenant-key")
    signature = private_key.sign(
        signing_input.encode(), padding.PKCS1v15(), hashes.SHA256()
    )

    assert await _verifier().verify_token(f"{signing_input}.{_b64(signature)}") is None


@pytest.mark.parametrize("alg", ["HS256", "none"])
async def test_rejects_tokens_made_from_the_public_key(
    published_keys: list, alg: str
) -> None:
    key = ECKey("ES256")
    published_keys.append(key.jwk)
    pem = key.private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signing_input = _signing_input(alg, key.kid)
    signature = (
        hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()
        if alg == "HS256"
        else b""
    )

    assert await _verifier().verify_token(f"{signing_input}.{_b64(signature)}") is None


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b.c", "W10.W10.W10"])
async def test_rejects_malformed_tokens(published_keys: list, token: str) -> None:
    published_keys.append(ECKey("ES384").jwk)

    assert await _verifier().verify_token(token) is None


async def test_es384_still_checks_issuer_audience_and_expiry(
    published_keys: list,
) -> None:
    key = ECKey("ES384", "p384")
    published_keys.extend([*GOLDEN_ES384["jwks"]["keys"], key.jwk])
    golden = GOLDEN_ES384["token"]
    other = "https://other.example.test/"

    assert await _golden_verifier(issuer=other).verify_token(golden) is None
    assert (
        await _golden_verifier(
            origin_resource=other, bundle_proxy_resource=other
        ).verify_token(golden)
        is None
    )
    assert await _verifier().verify_token(key.sign(exp=1_700_000_000)) is None


async def test_es384_still_checks_required_scopes_and_client_id(
    published_keys: list,
) -> None:
    key = ECKey("ES384")
    published_keys.append(key.jwk)
    provider = McpbundlesConnectProvider(
        listing_slug="demo",
        base_url="https://mcp.example.com",
        public_config=SAMPLE_PUBLIC_CONFIG,
        required_scopes=["read"],
    )
    verify = provider.token_verifier.verify_token

    assert await verify(key.sign(scope="read write")) is not None
    assert await verify(key.sign(scope="write")) is None
    assert await verify(key.sign(scope="read", client_id="")) is None
