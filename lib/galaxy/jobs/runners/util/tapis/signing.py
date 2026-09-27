"""ed25519 signing/verification of Galaxy job wrappers for the ZIP launcher.

The generic ZIP-runtime launcher (``tapisjob_app.sh``) is, structurally, a
remote-shell app: a user with EXECUTE on it can invoke it outside Galaxy with an
attacker-supplied wrapper (Tapis has no ``strictAppArgs``). This module is the
Phase-4 defense-in-depth described in the design doc's "launcher access model":
Galaxy signs the sha256 of the wrapper it staged, the launcher recomputes that
sha256 on the exec host and verifies the signature against a public key baked
into the ZIP, refusing to exec on mismatch. It converts "user edited their
wrapper" into a refused launch. It does NOT stop a determined user from running
their own code as themselves via Slurm directly -- that is conceded in the doc.

We sign the *hex* sha256 string (not the raw digest bytes, not the file
contents) because the launcher recomputes it with one cheap coreutils pipeline
(``sha256sum wrapper | cut`` -> a lowercase hex string) and can feed exactly
those bytes to the verifier. Ed25519 signs arbitrary messages directly (it hashes
internally), so signing the ~64-byte hex string is fine and keeps the two sides
trivially in agreement. See ``tapisjob_app.sh`` for the matching recompute.

Depends on ``cryptography`` (present in a Galaxy environment; declared under the
``signing`` extra for standalone use). No Galaxy import -- unit-testable alone.
"""

from __future__ import annotations

import base64
import binascii
import hashlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

_HEX_DIGITS = frozenset("0123456789abcdef")


def sha256_hex(data: bytes) -> str:
    """Lowercase sha256 hex digest of ``data`` -- the value that gets signed."""
    return hashlib.sha256(data).hexdigest()


def sha256_file_hex(path: str) -> str:
    """Lowercase sha256 hex digest of a file, read in chunks.

    Matches what ``sha256sum``/``shasum -a 256`` emit on the exec host, so the
    launcher's recomputation and this value are byte-for-byte comparable.
    """
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_hex(wrapper_sha256_hex: str) -> str:
    # Normalize so an uppercase or whitespace-padded digest still verifies; the
    # launcher emits lowercase, so we canonicalize to lowercase on both sides.
    s = wrapper_sha256_hex.strip().lower()
    if not s or any(c not in _HEX_DIGITS for c in s):
        raise ValueError(f"not a hex sha256 digest: {wrapper_sha256_hex!r}")
    return s


def _message(wrapper_sha256_hex: str) -> bytes:
    return _canonical_hex(wrapper_sha256_hex).encode("ascii")


def generate_keypair() -> tuple[str, str]:
    """Return a fresh ``(private_key_pem, public_key_pem)`` ed25519 keypair.

    Private key is unencrypted PKCS8 PEM; public key is SubjectPublicKeyInfo PEM
    (the ``BEGIN PUBLIC KEY`` form openssl ``-pubin`` reads), so the launcher can
    verify with either ``cryptography`` or ``openssl pkeyutl``.
    """
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    return private_pem, public_pem


def sign_wrapper(private_key_pem: str, wrapper_sha256_hex: str) -> str:
    """Sign a wrapper's sha256 hex digest; return the base64 ed25519 signature."""
    key = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("private_key_pem is not an ed25519 private key")
    signature = key.sign(_message(wrapper_sha256_hex))
    return base64.b64encode(signature).decode("ascii")


def verify(public_key_pem: str, wrapper_sha256_hex: str, signature_b64: str) -> bool:
    """Return True iff ``signature_b64`` is a valid signature over the digest.

    Returns False (never raises) on a bad signature, a malformed digest, an
    undecodable signature, or a non-ed25519 key, so callers can treat any failure
    as "refuse" without special-casing exceptions.
    """
    try:
        key = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
        if not isinstance(key, Ed25519PublicKey):
            return False
        signature = base64.b64decode(signature_b64, validate=True)
        key.verify(signature, _message(wrapper_sha256_hex))
        return True
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        return False
