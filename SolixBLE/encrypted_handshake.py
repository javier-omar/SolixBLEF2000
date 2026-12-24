"""Helpers for the encrypted (``4xxx``) handshake of newer Anker firmware.

Newer firmware drops the link when it receives the older clear-text handshake.
The replacement wraps every handshake message in AES-GCM, first with a static
key and then with the key agreed using ECDH, and may ask for a button press the
first time it sees a client.

Based upon the work of kb1ibt in upstream SolixBLE (#71 and #80).
"""

import time

from Crypto.Cipher import AES
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDH,
    SECP256R1,
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
)

#: Key followed by nonce used until a key has been agreed with the device.
STATIC_SECRET = bytes.fromhex(
    "b8ff7422955d4eb6d554a2c470280559" "6ba3e3f2f3a60f2971ce5d1f"
)

#: Additional authenticated data included in every message.
AAD = bytes.fromhex("3322110077665544bbaa9988ffeeddcc")

#: Identifier of this client. The device remembers it once it is approved, so
#: changing it would require the button to be pressed again.
CLIENT_TOKEN = b"b2dc0b17-b75d-4abf-ba6e-ec7c997c23e7"

#: Registration was accepted.
STATUS_OK = 0x00

#: Registration needs to be confirmed by pressing the button on the device.
STATUS_CONFIRM = 0x09


def encrypt(secret: bytes | None, payload: bytes) -> bytes:
    """Encrypt a payload and append its MAC.

    :param secret: Agreed secret or None to use the static one.
    :param payload: Plain-text bytes.
    :returns: Cipher-text bytes followed by the 16 byte MAC.
    """
    secret = secret or STATIC_SECRET
    cipher = AES.new(secret[:16], AES.MODE_GCM, nonce=secret[16:28])
    cipher.update(AAD)
    encrypted, mac = cipher.encrypt_and_digest(payload)
    return encrypted + mac


def decrypt(secret: bytes | None, payload: bytes) -> bytes:
    """Decrypt a payload which ends with its MAC.

    :param secret: Agreed secret or None to use the static one.
    :param payload: Cipher-text bytes followed by the 16 byte MAC.
    :returns: Plain-text bytes.
    :raises ValueError: If the payload is not authentic.
    """
    secret = secret or STATIC_SECRET
    cipher = AES.new(secret[:16], AES.MODE_GCM, nonce=secret[16:28])
    cipher.update(AAD)
    return cipher.decrypt_and_verify(payload[:-16], payload[-16:])


def public_bytes(private_key: EllipticCurvePrivateKey) -> bytes:
    """Return the 64 byte public key in the form Anker devices expect."""
    return private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )[1:]


def agree_secret(private_key: EllipticCurvePrivateKey, device_key: bytes) -> bytes:
    """Calculate the secret shared with the device from its public key."""
    return private_key.exchange(
        ECDH(),
        EllipticCurvePublicKey.from_encoded_point(SECP256R1(), b"\x04" + device_key),
    )


def timestamp() -> bytes:
    """Return the current time in the form used by the device."""
    return int(time.time()).to_bytes(4, byteorder="little")


def parameter(key: str, value: bytes) -> bytes:
    """Return an encoded parameter (id, length, value)."""
    return bytes.fromhex(key) + len(value).to_bytes(1) + value


def timezone_parameters() -> bytes:
    """Return the parameters describing the current UTC offset.

    The offset in effect now is sent as a POSIX time zone without daylight
    saving rules. It is sent again on every connection.
    """
    local = time.localtime()
    west = -(local.tm_gmtoff or 0)
    hours, minutes = divmod(abs(west) // 60, 60)
    offset = f"{'-' if west < 0 else ''}{hours}{f':{minutes:02}' if minutes else ''}"
    zone = local.tm_zone if local.tm_zone and local.tm_zone.isalpha() else "UTC"
    if zone == "UTC" and west:
        zone = "LOC"
    return parameter("a3", west.to_bytes(4, "little", signed=True)) + parameter(
        "a5", f"{zone}{offset}".encode("ascii", "replace")
    )
