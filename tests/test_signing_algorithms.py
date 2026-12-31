"""Which signing algorithms the default Connect Auth verifier accepts."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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


class Tenant(ThreadingHTTPServer):
    """A local server for the tenant's key set.

    A real server, because FastMCP 3 fetches keys with httpx and FastMCP 4 with
    httpx2.
    """

    request_queue_size = 64

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _KeySetHandler)
        self.keys: list[dict[str, str]] = []
        self.key_set_reads = 0

    def verifier(
        self, required_scopes: list[str] | None = None, **config: object
    ) -> McpbundlesTenantJWTVerifier:
        provider = McpbundlesConnectProvider(
            listing_slug="demo",
            base_url="https://mcp.example.com",
            public_config_base_url=f"http://127.0.0.1:{self.server_port}",
            public_config={**SAMPLE_PUBLIC_CONFIG, **config},
            required_scopes=required_scopes,
        )
        assert isinstance(provider.token_verifier, McpbundlesTenantJWTVerifier)
        return provider.token_verifier

    def golden_verifier(self, **config: object) -> McpbundlesTenantJWTVerifier:
        golden = {
            key: GOLDEN_ES384[key]
            for key in ("issuer", "origin_resource", "bundle_proxy_resource")
        }
        return self.verifier(**{**golden, **config})

    async def rejects(self, verifier: McpbundlesTenantJWTVerifier, token: str) -> bool:
        """Whether the token was refused after its key set was read.

        Without the read, a broken key server would pass every rejection test.
        """
        reads = self.key_set_reads
        refused = await verifier.verify_token(token) is None
        return refused and self.key_set_reads > reads


class _KeySetHandler(BaseHTTPRequestHandler):
    server: Tenant

    def do_GET(self) -> None:
        if self.path != "/connect-auth/tenants/demo/.well-known/jwks.json":
            self.send_error(404)
            return
        self.server.key_set_reads += 1
        body = json.dumps({"keys": self.server.keys}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep request lines out of the test output."""


@pytest.fixture
def tenant() -> Iterator[Tenant]:
    with Tenant() as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        yield server
        server.shutdown()
        thread.join()


async def test_accepts_golden_es384_token(tenant: Tenant) -> None:
    tenant.keys.extend(GOLDEN_ES384["jwks"]["keys"])
    expected = GOLDEN_ES384["expected"]

    token = await tenant.golden_verifier().verify_token(GOLDEN_ES384["token"])

    assert token is not None
    assert token.claims["sub"] == expected["user_id"]
    assert token.claims["organization_id"] == expected["organization_id"]
    assert token.client_id == expected["client_id"]
    assert token.scopes == expected["scopes"]


async def test_accepts_both_algorithms_from_one_key_set(tenant: Tenant) -> None:
    p256, p384 = ECKey("ES256", "p256"), ECKey("ES384", "p384")
    tenant.keys.extend([p256.jwk, p384.jwk])
    verifier = tenant.verifier()

    # Interleaved on one verifier: no request may affect another's algorithm.
    results = await asyncio.gather(
        *(verifier.verify_token(key.sign()) for key in [p256, p384] * 10)
    )

    assert all(result is not None for result in results)


@pytest.mark.parametrize(
    ("published_alg", "token_alg"), [("ES256", "ES384"), ("ES384", "ES256")]
)
async def test_rejects_algorithm_that_does_not_match_key(
    tenant: Tenant, published_alg: str, token_alg: str
) -> None:
    tenant_key = ECKey(published_alg)
    tenant.keys.append(tenant_key.jwk)
    verifier = tenant.verifier()

    assert await verifier.verify_token(tenant_key.sign()) is not None
    # The tenant's own key, with a header naming the other algorithm.
    assert await verifier.verify_token(tenant_key.sign(header_alg=token_alg)) is None
    # Another key of the other algorithm, naming the tenant's key id.
    assert await verifier.verify_token(ECKey(token_alg).sign()) is None


async def test_rejects_es512_even_when_published(tenant: Tenant) -> None:
    key = ECKey("ES512")
    tenant.keys.append(key.jwk)

    assert await tenant.rejects(tenant.verifier(), key.sign())


async def test_rejects_rs256_even_when_published(tenant: Tenant) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private_key.public_key().public_numbers()
    tenant.keys.append(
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

    token = f"{signing_input}.{_b64(signature)}"
    assert await tenant.rejects(tenant.verifier(), token)


@pytest.mark.parametrize("alg", ["HS256", "none"])
async def test_rejects_tokens_made_from_the_public_key(
    tenant: Tenant, alg: str
) -> None:
    key = ECKey("ES256")
    tenant.keys.append(key.jwk)
    pem = key.private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signing_input = _signing_input(alg, key.kid)
    signature = (
        hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()
        if alg == "HS256"
        else b""
    )

    token = f"{signing_input}.{_b64(signature)}"
    assert await tenant.rejects(tenant.verifier(), token)


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b.c", "W10.W10.W10"])
async def test_rejects_malformed_tokens(tenant: Tenant, token: str) -> None:
    tenant.keys.append(ECKey("ES384").jwk)

    assert await tenant.verifier().verify_token(token) is None


async def test_es384_still_checks_issuer_audience_and_expiry(tenant: Tenant) -> None:
    key = ECKey("ES384", "p384")
    tenant.keys.extend([*GOLDEN_ES384["jwks"]["keys"], key.jwk])
    golden = GOLDEN_ES384["token"]
    other = "https://other.example.test/"
    other_issuer = tenant.golden_verifier(issuer=other)
    other_audience = tenant.golden_verifier(
        origin_resource=other, bundle_proxy_resource=other
    )

    assert await tenant.rejects(other_issuer, golden)
    assert await tenant.rejects(other_audience, golden)
    assert await tenant.rejects(tenant.verifier(), key.sign(exp=1_700_000_000))


async def test_es384_still_checks_required_scopes_and_client_id(
    tenant: Tenant,
) -> None:
    key = ECKey("ES384")
    tenant.keys.append(key.jwk)
    verify = tenant.verifier(required_scopes=["read"]).verify_token

    assert await verify(key.sign(scope="read write")) is not None
    assert await verify(key.sign(scope="write")) is None
    assert await verify(key.sign(scope="read", client_id="")) is None
