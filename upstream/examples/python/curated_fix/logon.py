"""Logon signing (spec 3.4).

The Logon (35=A) carries:

- Username (553): the API key, i.e. the Ed25519 public key in hex;
- RawData (96): base64 of the Ed25519 signature over the ASCII bytes
  ``A<SOH>SenderCompID<SOH>TargetCompID<SOH>MsgSeqNum<SOH>SendingTime``,
  each field exactly as it appears in this Logon (the same payload as
  Binance's spot FIX API);
- RawDataLength (95): 88, the length of the base64 text.

The private key never leaves this process; the gateway and the exchange only
see the public key and the signature.
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

SOH = "\x01"

# Fixed 16-byte prefix of a PKCS#8 DER document holding an Ed25519 seed.
_PKCS8_ED25519_PREFIX = bytes.fromhex("302e020100300506032b657004220420")


def logon_payload(sender_comp_id: str, target_comp_id: str, msg_seq_num: str, sending_time: str) -> bytes:
    """The bytes the Logon signature covers. Pass the fields as they are in the message."""
    return SOH.join(["A", sender_comp_id, target_comp_id, str(msg_seq_num), sending_time]).encode("ascii")


def sign_logon(key: Ed25519PrivateKey, sender_comp_id: str, target_comp_id: str,
               msg_seq_num: str, sending_time: str) -> str:
    """Base64 of the Ed25519 signature of the Logon payload (88 characters)."""
    signature = key.sign(logon_payload(sender_comp_id, target_comp_id, msg_seq_num, sending_time))
    return base64.b64encode(signature).decode("ascii")


def public_key_hex(key: Ed25519PrivateKey) -> str:
    """The API key as the exchange knows it: the raw 32-byte public key, lower-case hex."""
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return raw.hex()


def parse_private_key(text: bytes) -> Ed25519PrivateKey:
    """An Ed25519 private key from any of the usual encodings.

    Accepted:
    - PEM (``-----BEGIN PRIVATE KEY-----``, PKCS#8), e.g. from
      ``openssl genpkey -algorithm ed25519``;
    - hex of the 32-byte seed (64 hex characters), or of seed + public key
      (128 hex characters, the libsodium/NaCl layout);
    - base64 of a PKCS#8 DER document (a PEM body without its armour lines).
    """
    stripped = text.strip()
    if stripped.startswith(b"-----BEGIN"):
        key = serialization.load_pem_private_key(stripped, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("the PEM key is not an Ed25519 key")
        return key
    compact = b"".join(stripped.split())
    if len(compact) in (64, 128):
        try:
            raw = bytes.fromhex(compact.decode("ascii"))
        except ValueError:
            raw = None
        if raw is not None:
            return Ed25519PrivateKey.from_private_bytes(raw[:32])
    try:
        der = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        der = b""
    if len(der) == 48 and der.startswith(_PKCS8_ED25519_PREFIX):
        return Ed25519PrivateKey.from_private_bytes(der[16:])
    raise ValueError("unrecognised key format: expected PEM (PKCS#8), hex seed, or base64 PKCS#8 DER")


def load_private_key(path: str | Path) -> Ed25519PrivateKey:
    """Read an Ed25519 private key file (see :func:`parse_private_key`)."""
    data = Path(path).expanduser().read_bytes()
    try:
        return parse_private_key(data)
    finally:
        del data
