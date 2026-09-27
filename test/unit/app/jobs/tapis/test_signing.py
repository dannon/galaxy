"""ed25519 wrapper-signing round-trip and tamper detection."""

import base64

import pytest

from galaxy.jobs.runners.util.tapis import signing

WRAPPER_BYTES = b"#!/bin/sh\necho hello galaxy\n"


def test_round_trip_verifies():
    priv, pub = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    sig = signing.sign_wrapper(priv, digest)
    assert signing.verify(pub, digest, sig) is True


def test_pem_shapes():
    priv, pub = signing.generate_keypair()
    assert "BEGIN PRIVATE KEY" in priv
    assert "BEGIN PUBLIC KEY" in pub  # SubjectPublicKeyInfo -- openssl -pubin readable


def test_signature_is_deterministic():
    # Ed25519 is deterministic: identical inputs -> identical signature.
    priv, _pub = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    assert signing.sign_wrapper(priv, digest) == signing.sign_wrapper(priv, digest)


def test_hex_case_is_normalized():
    # The launcher emits lowercase hex; an uppercase digest must still verify.
    priv, pub = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    sig = signing.sign_wrapper(priv, digest.upper())
    assert signing.verify(pub, digest.lower(), sig) is True


def test_tampered_wrapper_digest_fails():
    priv, pub = signing.generate_keypair()
    good = signing.sha256_hex(WRAPPER_BYTES)
    tampered = signing.sha256_hex(WRAPPER_BYTES + b"; rm -rf /\n")
    sig = signing.sign_wrapper(priv, good)
    assert good != tampered
    assert signing.verify(pub, tampered, sig) is False


def test_wrong_public_key_fails():
    priv, _pub = signing.generate_keypair()
    _priv2, pub2 = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    sig = signing.sign_wrapper(priv, digest)
    assert signing.verify(pub2, digest, sig) is False


def test_corrupted_signature_fails():
    priv, pub = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    sig = signing.sign_wrapper(priv, digest)
    raw = bytearray(base64.b64decode(sig))
    raw[0] ^= 0xFF  # flip a byte in the raw signature
    corrupted = base64.b64encode(bytes(raw)).decode("ascii")
    assert signing.verify(pub, digest, corrupted) is False


def test_non_base64_signature_returns_false_not_raises():
    _priv, pub = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    assert signing.verify(pub, digest, "not-base64!!!") is False


def test_malformed_digest_returns_false_on_verify():
    priv, pub = signing.generate_keypair()
    digest = signing.sha256_hex(WRAPPER_BYTES)
    sig = signing.sign_wrapper(priv, digest)
    assert signing.verify(pub, "zzz-not-hex", sig) is False


def test_sign_rejects_malformed_digest():
    priv, _pub = signing.generate_keypair()
    with pytest.raises(ValueError):
        signing.sign_wrapper(priv, "nothex")


def test_sign_rejects_non_ed25519_key():
    with pytest.raises((TypeError, ValueError)):
        signing.sign_wrapper("-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----\n", "ab" * 32)


def test_sha256_file_hex_matches_bytes(tmp_path):
    p = tmp_path / "wrapper.sh"
    p.write_bytes(WRAPPER_BYTES)
    assert signing.sha256_file_hex(str(p)) == signing.sha256_hex(WRAPPER_BYTES)
