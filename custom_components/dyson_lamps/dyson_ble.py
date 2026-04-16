"""BLE protocol layer for Dyson type-552 lamps.

Ports the handshake + wire-format code from `scripts/lamp_client.py` into a
form that takes a pre-connected `BleakClient` (so HA's bluetooth component
can handle local-vs-proxy routing via `async_ble_device_from_address` +
`bleak_retry_connector.establish_connection`).

Scope: just the auth handshake and the helpers needed to read/write the
state-service characteristics (power / brightness / colour temp / lumens).
The command-bus RPC layer used for Lightcycle / sunrise-sunset is
deliberately out of scope — keep this module small and easy to audit.

See `protocol/06-reconnect-handshake.md` for the authoritative spec.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass, field

from bleak import BleakClient
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    AES_KEY_LEN,
    CHAR_AUTH,
    CHAR_AUTH_STATUS,
    CHAR_CMD_BUS,
    HKDF_INFO,
    MSG_IDENTITY_RESPONSE,
    MSG_PAYLOAD_A,
    MSG_PAYLOAD_B,
    MSG_PAYLOAD_C,
    MSG_REQUEST_IDENTITY,
)

_LOGGER = logging.getLogger(__name__)


class DysonBleError(RuntimeError):
    """Base class for protocol-level errors in this module."""


class DysonAuthFailed(DysonBleError):
    """The lamp rejected our handshake — usually wrong LTK."""


# ---------------------------------------------------------------------------
# Crypto helpers
# ---------------------------------------------------------------------------

def derive_aes_key(ltk: bytes) -> bytes:
    """HKDF-SHA256(salt=empty, ikm=LTK, info='USER_AUTH_AES\\0\\0\\0', len=16).

    Matches Dyson's C35406s8 implementation. The output is the AES-128 key
    used for all app-layer encryption on the auth channel.
    """
    salt = b"\x00" * hashlib.sha256().digest_size
    prk = hmac.new(salt, ltk, hashlib.sha256).digest()
    okm = b""
    prev = b""
    counter = 1
    while len(okm) < AES_KEY_LEN:
        prev = hmac.new(prk, prev + HKDF_INFO + bytes([counter]), hashlib.sha256).digest()
        okm += prev
        counter += 1
    return okm[:AES_KEY_LEN]


def _aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(plaintext) + enc.finalize()


def _aes_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return dec.update(ciphertext) + dec.finalize()


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _encrypt_blob(aes_key: bytes, plaintext: bytes) -> bytes:
    """Build the `IV || ciphertext || HMAC` blob Dyson's C18817c.m76208a produces."""
    iv = secrets.token_bytes(16)
    ct = _aes_cbc_encrypt(aes_key, iv, plaintext)
    tag = _hmac_sha256(aes_key, ct)
    return iv + ct + tag


# ---------------------------------------------------------------------------
# 20-byte BLE frame fragmentation / reassembly (auth channel only)
# ---------------------------------------------------------------------------

def fragment_outbound(msg_type: int, body: bytes) -> list[bytes]:
    """Split into 20-byte frames: `[0x80 | (N-1), type, <18 body>]` then
    `[seq, <19 body>]` continuations."""
    if len(body) <= 18:
        total = 1
    else:
        total = 1 + (len(body) - 18 + 18) // 19
    if total > 16:
        raise ValueError("Fragment count > 16 — wire format can't encode this.")

    frames = [bytes([0x80 | (total - 1), msg_type]) + body[:18]]
    rest = body[18:]
    seq = 1
    while rest:
        chunk = rest[:19]
        rest = rest[19:]
        frames.append(bytes([seq]) + chunk)
        seq += 1
    return frames


@dataclass
class InboundMessage:
    msg_type: int
    body: bytes


@dataclass
class FragmentReassembler:
    total: int | None = None
    msg_type: int | None = None
    seq: int = 0
    buf: bytearray = field(default_factory=bytearray)

    def feed(self, frame: bytes) -> InboundMessage | None:
        first = frame[0]
        if self.total is None:
            if (first & 0xF0) != 0x80:
                raise ValueError(f"Bad initial frame byte 0x{first:02x}")
            self.total = (first & 0x0F) + 1
            self.msg_type = frame[1]
            self.buf.extend(frame[2:])
            self.seq = 1
            if self.total == 1:
                return self._finalize()
            return None
        if first != self.seq:
            raise ValueError(f"Out-of-order continuation: expected {self.seq}, got {first}")
        self.buf.extend(frame[1:])
        self.seq += 1
        if self.seq >= self.total:
            return self._finalize()
        return None

    def _finalize(self) -> InboundMessage:
        if self.msg_type is None:
            raise ValueError("_finalize called with no msg_type set")
        msg = InboundMessage(self.msg_type, bytes(self.buf))
        self.total = None
        self.msg_type = None
        self.buf = bytearray()
        self.seq = 0
        return msg


# ---------------------------------------------------------------------------
# Session — runs on top of a BleakClient the caller owns
# ---------------------------------------------------------------------------

@dataclass
class DysonSession:
    """Authenticated session against a Dyson type-552 lamp.

    The caller supplies a pre-connected `BleakClient` (obtained via
    HA's `async_ble_device_from_address` + `bleak_retry_connector.establish_connection`).
    This class adds the auth handshake and typed read/write helpers.

    Usage:
        client = await establish_connection(...)
        session = await DysonSession.authenticate(client, aes_key, account_uuid_bytes)
        await session.write_char(CHAR_PRODUCT_ON, b"\\x01")
        ...
        await session.close()
    """

    client: BleakClient
    aes_key: bytes
    account_uuid_bytes: bytes

    _inbound: asyncio.Queue = field(default_factory=asyncio.Queue)
    _reassembler: FragmentReassembler = field(default_factory=FragmentReassembler)

    @classmethod
    async def authenticate(
        cls,
        client: BleakClient,
        aes_key: bytes,
        account_uuid_bytes: bytes,
    ) -> "DysonSession":
        """Perform the full reconnect handshake on `client` and return a session.

        Raises `DysonAuthFailed` if the lamp rejects our credentials.
        """
        session = cls(client=client, aes_key=aes_key, account_uuid_bytes=account_uuid_bytes)
        await session._authenticate()
        return session

    # -- wire internals --------------------------------------------------

    def _on_auth_notify(self, _sender, data: bytearray) -> None:
        try:
            msg = self._reassembler.feed(bytes(data))
            if msg is not None:
                self._inbound.put_nowait(msg)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("auth-channel fragment reassembly failed")
            self._reassembler = FragmentReassembler()

    async def _send_auth(self, msg_type: int, body: bytes) -> None:
        for frame in fragment_outbound(msg_type, body):
            await self.client.write_gatt_char(CHAR_AUTH, frame, response=False)
            await asyncio.sleep(0.005)

    async def _authenticate(self) -> None:
        await self.client.start_notify(CHAR_AUTH, self._on_auth_notify)
        # Subscribe to the auth-status char too — the real app does it; we
        # don't need its value, but it keeps our GATT state resembling MyDyson.
        try:
            await self.client.start_notify(CHAR_AUTH_STATUS, lambda *_a: None)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("AUTH_STATUS subscribe failed (non-fatal)")
        await asyncio.sleep(0.1)

        await self._send_auth(MSG_REQUEST_IDENTITY, b"")
        try:
            ident = await asyncio.wait_for(self._inbound.get(), timeout=5.0)
        except asyncio.TimeoutError as exc:
            raise DysonAuthFailed("no identity response from lamp") from exc
        if ident.msg_type != MSG_IDENTITY_RESPONSE:
            raise DysonAuthFailed(
                f"expected identity response 0x{MSG_IDENTITY_RESPONSE:02x}, got 0x{ident.msg_type:02x}"
            )

        challenge_a = secrets.token_bytes(16)
        body_a = self.account_uuid_bytes + b"\x00\x00" + _encrypt_blob(self.aes_key, challenge_a)
        await self._send_auth(MSG_PAYLOAD_A, body_a)

        try:
            msg_b = await asyncio.wait_for(self._inbound.get(), timeout=10.0)
        except asyncio.TimeoutError as exc:
            raise DysonAuthFailed("no PayloadB from lamp") from exc
        if msg_b.msg_type != MSG_PAYLOAD_B:
            raise DysonAuthFailed(f"expected PayloadB (0x07), got 0x{msg_b.msg_type:02x}")
        if len(msg_b.body) != 82:
            raise DysonAuthFailed(f"PayloadB length {len(msg_b.body)} != 82")

        iv_b = msg_b.body[2:18]
        ct_b = msg_b.body[18:50]
        hmac_b = msg_b.body[50:82]
        expected = _hmac_sha256(self.aes_key, ct_b)
        if not hmac.compare_digest(hmac_b, expected):
            raise DysonAuthFailed("PayloadB HMAC mismatch — wrong session key?")

        plaintext = _aes_cbc_decrypt(self.aes_key, iv_b, ct_b)
        echoed_a = plaintext[0:16]
        challenge_b = plaintext[16:32]
        if not hmac.compare_digest(echoed_a, challenge_a):
            raise DysonAuthFailed("lamp didn't echo our challenge — wrong LTK for this lamp")

        body_c = b"\x00\x00" + _encrypt_blob(self.aes_key, challenge_b)
        await self._send_auth(MSG_PAYLOAD_C, body_c)

        # The auth-complete notification is best-effort; some lamps drop it.
        try:
            await asyncio.wait_for(self._inbound.get(), timeout=5.0)
        except asyncio.TimeoutError:
            _LOGGER.debug("no auth-complete notification; proceeding")

        await self._open_command_session()

    async def _open_command_session(self) -> None:
        """Send SESSION_TOKEN + SESSION_START on the command bus.

        Without this, GATT writes to the state characteristics complete at
        the protocol layer but the lamp does not physically act on them.
        Mirrors lamp_client.py's open_command_session().
        """
        token = secrets.token_bytes(4)
        for frame in (
            bytes([0x80, 0x80]) + token,  # SESSION_TOKEN opcode 0x80
            bytes([0x80, 0x30, 0x00]),     # SESSION_START opcode 0x30
        ):
            await self.client.write_gatt_char(CHAR_CMD_BUS, frame, response=False)
            await asyncio.sleep(0.05)

    # -- user-facing helpers --------------------------------------------

    async def read_char(self, uuid: str) -> bytes:
        return bytes(await self.client.read_gatt_char(uuid))

    async def write_char(self, uuid: str, data: bytes) -> None:
        await self.client.write_gatt_char(uuid, data, response=False)

    async def close(self) -> None:
        for char in (CHAR_AUTH, CHAR_AUTH_STATUS):
            try:
                await self.client.stop_notify(char)
            except Exception:  # noqa: BLE001
                pass
