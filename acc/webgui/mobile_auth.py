"""Phone-bound credentials for the mobile API (vault proposal 064, slice 6).

**A mobile token is bound to a key on the phone.**  After signing in the usual
way, the app pairs one of its registered devices (``POST /api/m/token``) with
an ES256 key it keeps in the Secure Enclave / Android Keystore.  The token it
gets back names that key's thumbprint (``cnf.jkt``, RFC 7638), and every call
it makes must carry a DPoP proof (RFC 9449) signed by the key.  A token copied
off the phone is useless without the key, which never leaves it.

* The token is HS256, signed with ``ACC_WEBGUI_MOBILE_SECRET`` under its own
  issuer.  The WebGUI's other auth paths only read ``Bearer`` credentials, so
  a mobile token opens ``/api/m`` and nothing else.
* It lasts :data:`TOKEN_TTL_S` and is refreshed with itself (and a proof) up to
  :data:`SESSION_MAX_S` after the sign-in that paired it.  Removing the device
  revokes it at once: every call looks the device up.
* The role is copied from the sign-in, so a role change reaches a paired phone
  at its next sign-in -- at most :data:`SESSION_MAX_S` later -- or when the
  device is removed.

**Step-up.**  A device may also register a second key that the phone can use
only after a biometric check (iOS ``.biometryCurrentSet``, Android
``setUserAuthenticationRequired(true, 0)``).  Approving a HIGH-risk decision
from the phone needs a fresh signature from that key over the decision, so an
unlocked phone in someone else's hand cannot approve one.  ACC sees the
signature, not the fingerprint: how far the key is trusted to be
biometric-gated is as far as the app's key attestation goes, which is not
checked yet.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import jwt

logger = logging.getLogger("acc.webgui.mobile_auth")

ISSUER = "acc-webgui-mobile"
#: A mobile token's lifetime; the app refreshes it with itself.
TOKEN_TTL_S = 3600
#: How long after a sign-in the phone may keep refreshing before signing in again.
SESSION_MAX_S = 30 * 24 * 3600
#: How far a proof's ``iat`` may be from now, either way.
PROOF_SKEW_S = 60
#: Risk levels whose approval from a phone needs the biometric key.
STEP_UP_RISKS = frozenset({"HIGH", "CRITICAL", "UNACCEPTABLE"})


class MobileAuthError(Exception):
    """A mobile credential or proof was refused; the message says why."""


_secret: str | None = None


def secret() -> str:
    """The token-signing secret.  Unset, an ephemeral one is generated and
    every paired phone must pair again after a restart."""
    global _secret
    configured = os.environ.get("ACC_WEBGUI_MOBILE_SECRET", "").strip()
    if configured:
        return configured
    if _secret is None:
        _secret = secrets.token_urlsafe(32)
        logger.warning(
            "webgui: ACC_WEBGUI_MOBILE_SECRET unset -- generated an ephemeral "
            "secret; paired phones must pair again after a restart.")
    return _secret


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def public_ec_jwk(jwk: Any) -> dict[str, str]:
    """The P-256 public key in *jwk*, or :class:`MobileAuthError`."""
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise MobileAuthError("key must be an EC P-256 JWK")
    if "d" in jwk:
        raise MobileAuthError("key must be public")
    if not isinstance(jwk.get("x"), str) or not isinstance(jwk.get("y"), str):
        raise MobileAuthError("key is missing x or y")
    public = {"kty": "EC", "crv": "P-256", "x": jwk["x"], "y": jwk["y"]}
    try:
        jwt.PyJWK(public, algorithm="ES256")
    except Exception as exc:  # noqa: BLE001 -- not a point on the curve, bad base64, ...
        raise MobileAuthError("key is not a valid P-256 point") from exc
    return public


def thumbprint(jwk: dict[str, str]) -> str:
    """RFC 7638 thumbprint of a public EC key."""
    canonical = json.dumps({k: jwk[k] for k in ("crv", "kty", "x", "y")},
                           separators=(",", ":"), sort_keys=True)
    return _b64(hashlib.sha256(canonical.encode()).digest())


class _Seen:
    """``jti`` values used within the skew window -- a proof works once."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def first_use(self, jti: str, now: float) -> bool:
        with self._lock:
            horizon = now - 2 * PROOF_SKEW_S
            for old in [k for k, t in self._seen.items() if t < horizon]:
                del self._seen[old]
            if jti in self._seen:
                return False
            self._seen[jti] = now
            return True


_seen = _Seen()


def _signed_claims(token: str, jwk: dict[str, str], typ: str) -> dict[str, Any]:
    """Check a phone-signed JWS's header and signature, then its freshness and
    single use.  The claims."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise MobileAuthError("malformed proof") from exc
    if header.get("typ") != typ or header.get("alg") != "ES256":
        raise MobileAuthError(f"proof must be an ES256 {typ}")
    try:
        claims = jwt.decode(
            token, jwt.PyJWK(jwk, algorithm="ES256").key, algorithms=["ES256"],
            options={"require": ["iat", "jti"], "verify_aud": False,
                     "verify_iat": False},
        )
    except jwt.PyJWTError as exc:
        raise MobileAuthError(f"proof refused: {exc}") from exc
    now = time.time()
    if not isinstance(claims["iat"], (int, float)) or abs(now - claims["iat"]) > PROOF_SKEW_S:
        raise MobileAuthError("proof is stale or from the future")
    if not _seen.first_use(f"{typ}:{claims['jti']}", now):
        raise MobileAuthError("proof was already used")
    return claims


def verify_proof(proof: str, *, method: str, path: str, jkt: str | None = None,
                 access_token: str | None = None) -> tuple[str, dict[str, str]]:
    """Check a DPoP proof for this request.  Its key's thumbprint and the key.

    ``htu`` is compared by path: behind a Route the scheme and host the WebGUI
    sees are not the ones the phone used, and a token works on one instance
    only, so the path is what tells two requests apart.
    """
    try:
        header = jwt.get_unverified_header(proof)
    except jwt.PyJWTError as exc:
        raise MobileAuthError("malformed DPoP proof") from exc
    jwk = public_ec_jwk(header.get("jwk"))
    jkt_seen = thumbprint(jwk)
    if jkt is not None and not secrets.compare_digest(jkt_seen, jkt):
        raise MobileAuthError("DPoP proof is signed by another key")
    claims = _signed_claims(proof, jwk, "dpop+jwt")
    if claims.get("htm") != method:
        raise MobileAuthError("DPoP proof is for another method")
    if urlsplit(str(claims.get("htu", ""))).path != path:
        raise MobileAuthError("DPoP proof is for another URL")
    if access_token is not None:
        ath = _b64(hashlib.sha256(access_token.encode("ascii")).digest())
        if not secrets.compare_digest(str(claims.get("ath", "")), ath):
            raise MobileAuthError("DPoP proof is for another token")
    return jkt_seen, jwk


def mint(*, user: str, role: str, device_id: str, jkt: str, auth_time: int) -> dict[str, Any]:
    """A mobile token bound to *jkt*, as the token endpoint returns it."""
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": user, "role": role, "did": device_id,
              "cnf": {"jkt": jkt}, "auth_time": auth_time, "iat": now,
              "exp": now + TOKEN_TTL_S}
    return {"access_token": jwt.encode(claims, secret(), algorithm="HS256"),
            "token_type": "DPoP", "expires_in": TOKEN_TTL_S, "device_id": device_id}


def verify_token(token: str) -> dict[str, Any]:
    """The claims of a mobile token this instance minted."""
    try:
        claims = jwt.decode(token, secret(), algorithms=["HS256"], issuer=ISSUER,
                            options={"require": ["exp", "iat", "sub", "did", "cnf",
                                                 "auth_time"]})
    except jwt.PyJWTError as exc:
        raise MobileAuthError(f"token refused: {exc}") from exc
    if not isinstance(claims.get("cnf"), dict) or not claims["cnf"].get("jkt"):
        raise MobileAuthError("token is not key-bound")
    return claims


def verify_step_up(signature: str, *, jwk: dict[str, str], oversight_id: str,
                   decision: str, answer: str) -> None:
    """Check the biometric key's signature over exactly this decision."""
    claims = _signed_claims(signature, jwk, "acc-step-up+jwt")
    if (claims.get("oversight_id"), str(claims.get("decision", "")).upper(),
            str(claims.get("answer", ""))) != (oversight_id, decision.upper(), answer):
        raise MobileAuthError("step-up signature is for another decision")
