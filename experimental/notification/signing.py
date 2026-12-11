"""Per-event pseudonym (G5) and end-to-end alert signature (G11).

Pseudonym
    The alert never carries the real vehicle id. It carries ``vehicle_ref`` =
    HMAC-SHA256(pseudonym key, event_id), truncated. A new event gives a new
    ref, so a recipient or the broker cannot link two events to one car. The
    key stays in the vehicle (and, in a real deployment, at the OEM backend),
    which is the only party able to re-identify the vehicle when needed.

Signature
    TLS protects each hop, but the broker sees and could alter the message.
    The vehicle signs the canonical payload with its own Ed25519 key; the
    dashboard verifies it with the vehicle's public key and rejects anything
    unsigned, re-signed or modified. A signature also binds the event_id and
    creation time, so a modified copy cannot pass as the original.

Key files (created by make_certs.sh, outside the repo, mode 600):
    $TRIAGE_CERT_DIR/pseudonym.key     32 random bytes (vehicle only)
    $TRIAGE_CERT_DIR/alert_sign.key    Ed25519 private key, PEM (vehicle only)
    $TRIAGE_CERT_DIR/alert_sign.pub    Ed25519 public key, PEM (dashboard)

Requires the ``cryptography`` package for the signature only.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Callable

from alert import encode
from config import cert_dir, ensure_outside_repo

SIG_ALG = "Ed25519"
REF_PREFIX = "v-"
REF_HEX = 16                       # 64-bit pseudonym: unique enough for one fleet, short in topics


# --------------------------------------------------------------------------- pseudonym
def pseudonym(secret: bytes, event_id: str) -> str:
    if len(secret) < 16:
        raise ValueError("pseudonym key too short")
    mac = hmac.new(secret, f"triage-guard/vehicle-ref/{event_id}".encode(), hashlib.sha256)
    return REF_PREFIX + mac.hexdigest()[:REF_HEX]


def load_pseudonym_key(directory: str | None = None) -> bytes:
    path = os.path.join(directory or cert_dir(), "pseudonym.key")
    ensure_outside_repo(path)
    with open(path, "rb") as f:
        return f.read()


# --------------------------------------------------------------------------- signature
def _canonical(payload: dict) -> bytes:
    return encode({k: v for k, v in payload.items() if k != "sig"})


def key_id(public_pem: bytes) -> str:
    return hashlib.sha256(public_pem.strip()).hexdigest()[:8]


def load_signer(directory: str | None = None) -> Callable[[dict], dict]:
    """Return sign(payload) -> payload with 'sig', using the vehicle's private key."""
    from cryptography.hazmat.primitives import serialization
    d = directory or cert_dir()
    priv_path, pub_path = os.path.join(d, "alert_sign.key"), os.path.join(d, "alert_sign.pub")
    ensure_outside_repo(priv_path)
    with open(priv_path, "rb") as f:
        priv = serialization.load_pem_private_key(f.read(), password=None)
    with open(pub_path, "rb") as f:
        kid = key_id(f.read())
    return make_signer(priv, kid)


def make_signer(private_key, kid: str) -> Callable[[dict], dict]:
    def sign(payload: dict) -> dict:
        out = {k: v for k, v in payload.items() if k != "sig"}
        value = private_key.sign(_canonical(out))
        out["sig"] = {"alg": SIG_ALG, "kid": kid, "value": base64.b64encode(value).decode()}
        return out
    return sign


class Verifier:
    """Checks alert signatures against the trusted vehicle public keys (by key id)."""

    def __init__(self, public_pems: list[bytes]):
        from cryptography.hazmat.primitives import serialization
        self._keys = {key_id(p): serialization.load_pem_public_key(p) for p in public_pems}

    @classmethod
    def from_dir(cls, directory: str | None = None) -> "Verifier":
        with open(os.path.join(directory or cert_dir(), "alert_sign.pub"), "rb") as f:
            return cls([f.read()])

    def verify(self, payload: dict) -> str:
        """Return the key id if the signature is valid, else raise ValueError."""
        from cryptography.exceptions import InvalidSignature
        sig = payload.get("sig")
        if not isinstance(sig, dict) or sig.get("alg") != SIG_ALG:
            raise ValueError("unsigned alert")
        key = self._keys.get(sig.get("kid"))
        if key is None:
            raise ValueError("alert signed by an unknown key")
        try:
            key.verify(base64.b64decode(sig.get("value", ""), validate=True), _canonical(payload))
        except (InvalidSignature, ValueError) as exc:
            raise ValueError("bad alert signature") from exc
        return sig["kid"]


def vehicle_alert_keys(directory: str | None = None) -> dict:
    """Keyword arguments for Notifier: the vehicle's pseudonym key and alert signer."""
    return {"pseudonym_key": load_pseudonym_key(directory), "signer": load_signer(directory)}
