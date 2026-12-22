"""Logon signing (spec 3.4), checked against Binance's published spot FIX example."""

import base64
import textwrap

import pytest
from cryptography.hazmat.primitives import serialization

from curated_fix import logon

# "How to sign Logon<A> request" in https://developers.binance.com/docs/binance-spot-api-docs/fix-api
# (source: https://github.com/binance/binance-spot-api-docs/blob/master/fix-api.md): the example
# private key (PKCS#8 DER, base64) and the signature they publish for their example Logon fields.
# The same vector is in mm_pool_desk crates/api/src/fix_logon_tests.rs.
BINANCE_PKCS8 = "MC4CAQAwBQYDK2VwBCIEIIJEYWtGBrhACmb9Dvy+qa8WEf0lQOl1s4CLIAB9m89u"
BINANCE_SIGNATURE = "4MHXelVVcpkdwuLbl6n73HQUXUf1dse2PCgT1DYqW9w8AVZ1RACFGM+5UdlGPrQHrgtS3CvsRURC1oj73j8gCA=="
BINANCE_SENDING_TIME = "20240627-11:17:25.223"


def binance_pem() -> bytes:
    body = "\n".join(textwrap.wrap(BINANCE_PKCS8, 64))
    return f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\n".encode()


def test_payload_is_msgtype_sender_target_seq_time_joined_by_soh():
    assert logon.logon_payload("EXAMPLE", "SPOT", "1", BINANCE_SENDING_TIME) == \
        b"A\x01EXAMPLE\x01SPOT\x011\x0120240627-11:17:25.223"


@pytest.mark.parametrize("encoding", ["pem", "base64-der", "hex-seed", "hex-seed+public"])
def test_binance_published_signature_is_reproduced_byte_for_byte(encoding):
    der = base64.b64decode(BINANCE_PKCS8)
    seed = der[16:]
    pub = logon.public_key_hex(logon.parse_private_key(binance_pem()))
    text = {
        "pem": binance_pem(),
        "base64-der": BINANCE_PKCS8.encode(),
        "hex-seed": seed.hex().encode() + b"\n",
        "hex-seed+public": (seed.hex() + pub).encode(),
    }[encoding]
    key = logon.parse_private_key(text)
    signature = logon.sign_logon(key, "EXAMPLE", "SPOT", "1", BINANCE_SENDING_TIME)
    assert signature == BINANCE_SIGNATURE
    assert len(signature) == 88  # RawDataLength (95)


def test_signature_verifies_with_the_api_key():
    key = logon.parse_private_key(binance_pem())
    api_key = logon.public_key_hex(key)
    assert len(api_key) == 64 and api_key == api_key.lower()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(api_key))
    payload = logon.logon_payload("MM01", "CURATED", "7", "20261207-08:00:00.123")
    public.verify(base64.b64decode(logon.sign_logon(key, "MM01", "CURATED", "7", "20261207-08:00:00.123")), payload)


def test_a_different_field_changes_the_signature():
    key = logon.parse_private_key(binance_pem())
    assert logon.sign_logon(key, "EXAMPLE", "SPOT", "2", BINANCE_SENDING_TIME) != BINANCE_SIGNATURE


def test_key_file_round_trip(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    path = tmp_path / "k.pem"
    path.write_bytes(pem)
    assert logon.public_key_hex(logon.load_private_key(path)) == logon.public_key_hex(key)


def test_unknown_key_format_is_refused():
    with pytest.raises(ValueError):
        logon.parse_private_key(b"not a key")
    rsa_pem = b"-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----\n"
    with pytest.raises(ValueError):
        logon.parse_private_key(rsa_pem)
