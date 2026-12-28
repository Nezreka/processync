"""the worker's own identity and its request signing.

the construction mirrors SoulSync's core/connect/identity.py, because the
server verifies worker requests with the same eyes it verifies its own:

* an Ed25519 keypair made on first run; the raw private key is kept as
  64 lowercase hex chars in ``worker_key`` (mode 0600) in the worker's
  config dir, the way the server keeps its ``server_key``;
* the lookup ID is the SHA-256 hex of the raw public key, the fingerprint
  its first 12 chars;
* a request is signed over the canonical string — method, path, unix
  timestamp, nonce and the lowercase hex SHA-256 of the raw body, one per
  line — and the signature is unpadded base64url.

unlike the server, the worker's key is the raw Ed25519 key itself: there
is no root secret and no HKDF step, because the key never has to key
anything else.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

KEY_FILE_NAME = "worker_key"
_KEY_SHAPE = re.compile(r"^[0-9a-f]{64}$")


def b64url_encode(data: bytes) -> str:
    """bytes as unpadded base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    """padded or unpadded base64url."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def canonical_request_string(method: str, path: str, timestamp: str | int, nonce: str, body: bytes) -> str:
    """the exact canonical string signed for one request: method, path,
    unix timestamp, nonce and the lowercase hex SHA-256 of the raw body,
    one per line. byte-identical to SoulSync's
    core/connect/identity.py:canonical_request_string."""
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = bytes(body)
    return "\n".join((
        method.upper(),
        path,
        str(timestamp),
        nonce,
        hashlib.sha256(body_bytes).hexdigest(),
    ))


def is_valid_key(key: str) -> bool:
    return bool(_KEY_SHAPE.match(key or ""))


@dataclass(frozen=True)
class WorkerIdentity:
    key: str  # hex of the raw Ed25519 private key; never leaves this machine

    def __repr__(self) -> str:  # never print the secret
        return f"WorkerIdentity(fingerprint={self.fingerprint!r})"

    @property
    def private_key(self) -> Ed25519PrivateKey:
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(self.key))

    @property
    def public_key_bytes(self) -> bytes:
        return self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    @property
    def public_key(self) -> str:
        """the Ed25519 public key, unpadded base64url."""
        return b64url_encode(self.public_key_bytes)

    @property
    def lookup_id(self) -> str:
        """the stable public id: SHA-256 of the raw Ed25519 public key."""
        return hashlib.sha256(self.public_key_bytes).hexdigest()

    @property
    def fingerprint(self) -> str:
        """the short form people compare by eye."""
        return self.lookup_id[:12]

    def sign(self, message: str | bytes) -> str:
        """sign bytes or text, the signature as unpadded base64url."""
        data = message.encode("utf-8") if isinstance(message, str) else bytes(message)
        return b64url_encode(self.private_key.sign(data))

    def sign_request(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        *,
        timestamp: str | int | None = None,
        nonce: str | None = None,
    ) -> dict[str, str]:
        """the five worker-signature headers for one request."""
        timestamp_value = str(int(time.time()) if timestamp is None else timestamp)
        nonce_value = nonce or b64url_encode(secrets.token_bytes(16))
        canonical = canonical_request_string(method, path, timestamp_value, nonce_value, body)
        return {
            "X-Worker-Id": self.lookup_id,
            "X-Worker-Pubkey": self.public_key,
            "X-Worker-Signature": self.sign(canonical),
            "X-Worker-Timestamp": timestamp_value,
            "X-Worker-Nonce": nonce_value,
        }


def read_key_file(home: str | Path) -> str | None:
    """the stored private key, None when there is no file. a file that is
    there but not 64 hex chars raises: a damaged key must not be quietly
    replaced by a new identity."""
    file = Path(home) / KEY_FILE_NAME
    if not file.exists():
        return None
    key = file.read_text(encoding="utf-8").strip()
    if not is_valid_key(key):
        raise ValueError(f"{KEY_FILE_NAME} file at {file} is corrupt (expected 64 hex chars)")
    return key


def write_key_file(home: str | Path, key: str) -> Path:
    if not is_valid_key(key):
        raise ValueError("a worker key is 64 lowercase hex chars")
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    file = home / KEY_FILE_NAME
    # made 0600 from the start, never world-readable for a moment
    fd = os.open(str(file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(key + "\n")
    try:
        os.chmod(file, 0o600)
    except OSError:  # a share that refuses chmod keeps what it has
        pass
    return file


def load_identity(home: str | Path) -> WorkerIdentity | None:
    """the identity in the config dir ``home``, or None when this machine
    has none yet. never creates one — read-only commands (status) use
    this, so looking at the worker doesn't mint it an identity."""
    key = read_key_file(home)
    return WorkerIdentity(key=key) if key is not None else None


def load_or_create_identity(home: str | Path) -> WorkerIdentity:
    """the identity in the config dir ``home``, made on first use."""
    key = read_key_file(home)
    if key is None:
        key = Ed25519PrivateKey.generate().private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ).hex()
        write_key_file(home, key)
    return WorkerIdentity(key=key)
