"""signing: the canonical string must be byte-identical to SoulSync's
core/connect/identity.py construction, the headers must verify against
the public key, and the identity must persist across loads."""

import hashlib
import os
import stat

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from processync.identity import (
    b64url_decode,
    canonical_request_string,
    load_or_create_identity,
    read_key_file,
)


def test_canonical_string_shape():
    body = b'{"worker_version":"0.1.0"}'
    got = canonical_request_string("post", "/api/workers/heartbeat", 1_700_000_000, "nonce-abc", body)
    expected = "\n".join((
        "POST",
        "/api/workers/heartbeat",
        "1700000000",
        "nonce-abc",
        hashlib.sha256(body).hexdigest(),
    ))
    assert got == expected


def test_canonical_string_empty_body_and_str_body():
    empty = canonical_request_string("GET", "/api/workers/claims/x", "5", "n", b"")
    assert empty.endswith(hashlib.sha256(b"").hexdigest())
    as_str = canonical_request_string("GET", "/x", "5", "n", "héllo")
    as_bytes = canonical_request_string("GET", "/x", "5", "n", "héllo".encode("utf-8"))
    assert as_str == as_bytes


def test_sign_request_headers_verify(tmp_path):
    identity = load_or_create_identity(tmp_path)
    body = b"{}"
    headers = identity.sign_request("POST", "/api/workers/jobs/claim", body,
                                    timestamp=1_700_000_000, nonce="fixed-nonce")
    assert set(headers) == {"X-Worker-Id", "X-Worker-Pubkey", "X-Worker-Signature",
                            "X-Worker-Timestamp", "X-Worker-Nonce"}
    assert headers["X-Worker-Id"] == identity.lookup_id
    assert headers["X-Worker-Pubkey"] == identity.public_key
    pubkey_bytes = b64url_decode(headers["X-Worker-Pubkey"])
    assert hashlib.sha256(pubkey_bytes).hexdigest() == headers["X-Worker-Id"]
    assert identity.fingerprint == identity.lookup_id[:12]
    canonical = canonical_request_string("POST", "/api/workers/jobs/claim",
                                         headers["X-Worker-Timestamp"],
                                         headers["X-Worker-Nonce"], body)
    Ed25519PublicKey.from_public_bytes(pubkey_bytes).verify(
        b64url_decode(headers["X-Worker-Signature"]), canonical.encode("utf-8"))


def test_identity_persists_and_key_file_is_0600(tmp_path):
    first = load_or_create_identity(tmp_path)
    second = load_or_create_identity(tmp_path)
    assert first.lookup_id == second.lookup_id
    if os.name == "posix":      # windows keeps no such thing
        assert stat.S_IMODE((tmp_path / "worker_key").stat().st_mode) == 0o600
    assert read_key_file(tmp_path) == first.key


def test_corrupt_key_file_raises(tmp_path):
    (tmp_path / "worker_key").write_text("not-a-key\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_or_create_identity(tmp_path)
