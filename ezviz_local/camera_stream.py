"""Pure-Python local HCNetSDK (TCP port 8000) camera client for EZVIZ RS2.

Connects directly to the robot's local Hikvision HCNetSDK command port on the
LAN using only ``admin`` and the 6-character verification code printed on the
robot's label (zero cloud, zero external SDK dependencies beyond ``cryptography``).

Capabilities:
  - RSA-1024 challenge/response login on TCP 8000
  - Live TCP RealPlay (command ``0x30000``) + keepalive (``0x30006``) + IDR
    request (``0x90100``)
  - RFC 7798 RTP-HEVC (and RFC 6184 RTP-H.264) Annex-B depacketization
  - On-demand JPEG snapshot capture via ``ffmpeg``
  - On-demand local HTTP MPEG-TS / JPEG server for Home Assistant ``stream_source``
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import logging
import shutil
import socket
import struct
import time
from typing import Any, AsyncIterator, Callable

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_LOGGER = logging.getLogger(__name__)

DEFAULT_CAMERA_PORT = 8000
DEFAULT_USERNAME = "admin"

_TCP_HEADER_LEN = 16
_LOGIN_FAMILY = 0x5A000000
_LOGIN_FIELD_12 = 0x00010000
_CONTROL_FAMILY = 0x63000000

_LOGIN_SEED_PREFIX = bytes.fromhex("05013d4b00000001")
_LOGIN_SEED_SUFFIX = bytes.fromhex("0000000000006f00")
_USERNAME_LEN = 48
_RSA_BITS = 1024
_RSA_BLOCK_LEN = 128
_PASSWORD_SEED_LEN = 64
_PRIMARY_PROOF_LEN = 32
_SECONDARY_PROOF_LEN = 16

_CMD_REALPLAY = 0x30000
_CMD_KEEPALIVE = 0x30006
_CMD_MAKE_KEYFRAME = 0x90100

_START_CODE = b"\x00\x00\x00\x01"

# Standard AES S-box and Rcon for Hikvision's 4-round command-auth cipher.
_AES_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_AES_RCON = (0x01, 0x02, 0x04, 0x08)


class HcNetSdkError(RuntimeError):
    """Raised on HCNetSDK protocol or authentication failures."""


@dataclass(frozen=True)
class HcNetSdkSession:
    session_id: bytes
    auth_seed: int
    challenge: bytes
    serial: str
    local_ip: str


def _local_ip_word(local_ip: str) -> bytes:
    return ipaddress.IPv4Address(local_ip).packed[::-1]


def _aes128_four_round(block: bytes, key: bytes) -> bytes:
    """Encrypt one 16-byte block with Hikvision's 4-round AES-128 variant."""
    words = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    while len(words) < 20:  # 4 * (4 + 1)
        w = words[-1][:]
        if len(words) % 4 == 0:
            w = w[1:] + w[:1]
            w = [_AES_SBOX[b] for b in w]
            w[0] ^= _AES_RCON[(len(words) // 4) - 1]
        words.append([a ^ b for a, b in zip(words[-4], w)])
    rk = [bytes(b for w in words[i : i + 4] for b in w) for i in range(0, 20, 4)]

    state = bytes(a ^ b for a, b in zip(block, rk[0]))
    for r in range(1, 4):
        state = bytes(_AES_SBOX[b] for b in state)
        state = bytes(
            state[i] for i in (0, 5, 10, 15, 4, 9, 14, 3, 8, 13, 2, 7, 12, 1, 6, 11)
        )
        mixed = bytearray()
        for col in range(0, 16, 4):
            c = state[col : col + 4]
            d = [((x << 1) ^ 0x1B) & 0xFF if (x & 0x80) else (x << 1) for x in c]
            mixed.extend(
                (
                    d[0] ^ c[3] ^ c[2] ^ d[1] ^ c[1],
                    d[1] ^ c[0] ^ c[3] ^ d[2] ^ c[2],
                    d[2] ^ c[1] ^ c[0] ^ d[3] ^ c[3],
                    d[3] ^ c[2] ^ c[1] ^ d[0] ^ c[0],
                )
            )
        state = bytes(a ^ b for a, b in zip(mixed, rk[r]))

    state = bytes(_AES_SBOX[b] for b in state)
    state = bytes(
        state[i] for i in (0, 5, 10, 15, 4, 9, 14, 3, 8, 13, 2, 7, 12, 1, 6, 11)
    )
    return bytes(a ^ b for a, b in zip(state, rk[4]))


def command_auth_word(
    *,
    session_id: bytes,
    auth_seed: int,
    command_id: int,
    key: bytes,
    addend_delta: int = 0,
) -> int:
    """Compute the HCNetSDK port-8000 post-login command auth word."""
    session_word = int.from_bytes(session_id, "big")
    input_word = (auth_seed + (command_id * 2)) & 0xFFFFFFFF
    transformed = _aes128_four_round(
        input_word.to_bytes(4, "little") + (b"\x00" * 12),
        key[:16],
    )
    folded = bytes(
        transformed[i] ^ transformed[i + 4] ^ transformed[i + 8] ^ transformed[i + 12]
        for i in range(4)
    )
    addend = (session_word + addend_delta) & 0xFFFFFFFF
    return (int.from_bytes(folded, "little") + addend) & 0xFFFFFFFF


def build_tcp_frame(body: bytes, *, field_4: int, field_8: int, field_12: int) -> bytes:
    total = _TCP_HEADER_LEN + len(body)
    return struct.pack("!IIII", total, field_4, field_8, field_12) + body


def build_control_frame(
    session: HcNetSdkSession,
    command_id: int,
    body_tail: bytes = b"",
    *,
    addend_delta: int = 0,
) -> bytes:
    body = _local_ip_word(session.local_ip) + session.session_id + (b"\x00" * 8) + body_tail
    auth = command_auth_word(
        session_id=session.session_id,
        auth_seed=session.auth_seed,
        command_id=command_id,
        key=session.challenge,
        addend_delta=addend_delta,
    )
    return build_tcp_frame(
        body,
        field_4=_CONTROL_FAMILY,
        field_8=auth,
        field_12=command_id,
    )


def _login_prefix(local_ip: str) -> bytes:
    return _LOGIN_SEED_PREFIX + _local_ip_word(local_ip) + _LOGIN_SEED_SUFFIX


def build_login_request(pub_pkcs1_der: bytes, *, username: str, local_ip: str) -> bytes:
    user_bytes = username.encode("utf-8").ljust(_USERNAME_LEN, b"\x00")[:_USERNAME_LEN]
    body = _login_prefix(local_ip) + user_bytes + pub_pkcs1_der
    return build_tcp_frame(body, field_4=_LOGIN_FAMILY, field_8=0, field_12=_LOGIN_FIELD_12)


def build_login_proof(
    *,
    username: str,
    password: str,
    challenge: bytes,
    password_seed: bytes,
    local_ip: str,
) -> bytes:
    ch = challenge.rstrip(b"\x00")
    pw_digest = hashlib.sha256(
        username.encode("utf-8") + password_seed + password.encode("utf-8")
    ).hexdigest().encode("ascii")
    primary = hmac.new(ch, username.encode("utf-8"), hashlib.md5).digest()
    secondary = hmac.new(ch, pw_digest, hashlib.md5).digest()
    body = (
        _login_prefix(local_ip)
        + primary.ljust(_PRIMARY_PROOF_LEN, b"\x00")
        + secondary[:_SECONDARY_PROOF_LEN]
    )
    return build_tcp_frame(body, field_4=_LOGIN_FAMILY, field_8=0, field_12=_LOGIN_FIELD_12)


async def _read_tcp_frame(
    reader: asyncio.StreamReader, timeout: float
) -> tuple[int, int, int, bytes]:
    hdr = await asyncio.wait_for(reader.readexactly(_TCP_HEADER_LEN), timeout=timeout)
    total, f4, f8, f12 = struct.unpack("!IIII", hdr)
    if total < _TCP_HEADER_LEN or total > 4 * 1024 * 1024:
        raise HcNetSdkError(f"Invalid HCNetSDK frame length: {total}")
    body = (
        await asyncio.wait_for(reader.readexactly(total - _TCP_HEADER_LEN), timeout=timeout)
        if total > _TCP_HEADER_LEN
        else b""
    )
    return f4, f8, f12, body


def extract_rtp_payload(rtp_packet: bytes) -> tuple[int, bytes] | None:
    """Return ``(payload_type, payload)`` from a raw RTP packet, or None."""
    if len(rtp_packet) < 12:
        return None
    b0, b1 = rtp_packet[0], rtp_packet[1]
    if (b0 >> 6) != 2:
        return None
    has_pad = (b0 >> 5) & 1
    has_ext = (b0 >> 4) & 1
    csrc_count = b0 & 0x0F
    pt = b1 & 0x7F
    off = 12 + 4 * csrc_count
    if has_ext:
        if off + 4 > len(rtp_packet):
            return None
        _, ext_words = struct.unpack("!HH", rtp_packet[off : off + 4])
        off += 4 + 4 * ext_words
    end = len(rtp_packet)
    if has_pad:
        pad_len = rtp_packet[-1]
        if pad_len == 0 or pad_len > end - off:
            return None
        end -= pad_len
    if off >= end:
        return None
    return pt, rtp_packet[off:end]


class HevcRtpDepacketizer:
    """Stateful RFC 7798 RTP-HEVC depacketizer emitting Annex-B NAL units."""

    MAX_FU_BYTES = 4 * 1024 * 1024

    def __init__(self) -> None:
        self._fu_buf = bytearray()
        self._in_fu = False

    def feed(self, payload: bytes) -> list[bytes]:
        """Feed one RTP payload (pt=96) and return zero or more Annex-B NAL units."""
        if len(payload) < 2:
            return []
        nal_type = (payload[0] >> 1) & 0x3F
        out: list[bytes] = []

        if nal_type == 49:  # Fragmentation Unit (FU)
            if len(payload) < 3:
                return []
            fu_hdr = payload[2]
            is_start = bool(fu_hdr & 0x80)
            is_end = bool(fu_hdr & 0x40)
            fu_type = fu_hdr & 0x3F
            if is_start:
                if self._in_fu and self._fu_buf:
                    # Flush previous FU if firmware omitted its end-bit.
                    out.append(bytes(self._fu_buf))
                self._fu_buf.clear()
                nal_hdr0 = (payload[0] & 0x81) | (fu_type << 1)
                self._fu_buf.extend(_START_CODE)
                self._fu_buf.append(nal_hdr0)
                self._fu_buf.append(payload[1])
                self._fu_buf.extend(payload[3:])
                self._in_fu = True
            elif self._in_fu:
                if len(self._fu_buf) + len(payload) - 3 > self.MAX_FU_BYTES:
                    self._fu_buf.clear()
                    self._in_fu = False
                    return out
                self._fu_buf.extend(payload[3:])
            if is_end and self._in_fu:
                out.append(bytes(self._fu_buf))
                self._fu_buf.clear()
                self._in_fu = False
        elif nal_type == 48:  # Aggregation Packet (AP)
            self._in_fu = False
            self._fu_buf.clear()
            pos = 2
            while pos + 2 <= len(payload):
                nalu_len = struct.unpack("!H", payload[pos : pos + 2])[0]
                pos += 2
                if nalu_len == 0 or pos + nalu_len > len(payload):
                    break
                out.append(_START_CODE + payload[pos : pos + nalu_len])
                pos += nalu_len
        else:  # Single NAL unit
            if self._in_fu and self._fu_buf:
                # Some Hikvision firmwares omit the FU end-bit before the next NAL.
                out.append(bytes(self._fu_buf))
                self._fu_buf.clear()
                self._in_fu = False
            out.append(_START_CODE + payload)
        return out

    def flush(self) -> list[bytes]:
        if self._in_fu and self._fu_buf:
            data = bytes(self._fu_buf)
            self._fu_buf.clear()
            self._in_fu = False
            return [data]
        return []


def hevc_nal_type(annexb_nalu: bytes) -> int:
    """Return the 6-bit HEVC NAL unit type from an Annex-B NAL unit."""
    off = 4 if annexb_nalu.startswith(_START_CODE) else 3 if annexb_nalu.startswith(b"\x00\x00\x01") else 0
    if len(annexb_nalu) <= off:
        return -1
    return (annexb_nalu[off] >> 1) & 0x3F


async def _read_interleaved_rtp(
    reader: asyncio.StreamReader,
    timeout: float,
    *,
    allow_prefix: bool = False,
    max_prefix: int = 4096,
) -> tuple[int, bytes]:
    """Read one port-8000 ``$ <channel:u8> <total_len:u16le> <payload>`` frame."""
    if allow_prefix:
        skipped = 0
        while True:
            b = await asyncio.wait_for(reader.readexactly(1), timeout=timeout)
            if b == b"$":
                break
            skipped += 1
            if skipped > max_prefix:
                raise HcNetSdkError("No interleaved RTP marker found after prefix")
        hdr = await asyncio.wait_for(reader.readexactly(3), timeout=timeout)
        ch, total_len = struct.unpack("<BH", hdr)
    else:
        hdr = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if hdr[0] != 0x24:  # '$'
            raise HcNetSdkError(f"Expected interleaved '$' marker, got 0x{hdr[0]:02x}")
        ch, total_len = struct.unpack("<BH", hdr[1:4])
    if total_len < 4:
        raise HcNetSdkError(f"Invalid interleaved frame total length: {total_len}")
    payload_len = total_len - 4
    body = await asyncio.wait_for(reader.readexactly(payload_len), timeout=timeout) if payload_len else b""
    return ch, body


class HcNetSdkCameraClient:
    """Async local camera client talking directly to EZVIZ RS2 port 8000."""

    def __init__(
        self,
        host: str,
        password: str,
        *,
        port: int = DEFAULT_CAMERA_PORT,
        username: str = DEFAULT_USERNAME,
        channel: int = 1,
        sub_stream: bool = False,
        timeout: float = 8.0,
    ) -> None:
        self.host = host
        self.password = password
        self.port = port
        self.username = username
        self.channel = channel
        self.sub_stream = sub_stream
        self.timeout = timeout

    def _realplay_body_tail(self) -> bytes:
        # Channel (u32be) + stream_type (0=main, 0x80000000=sub) + link_mode (0x00000401 = TCP interleaved)
        stream_flag = 0x80000000 if self.sub_stream else 0x00000000
        return struct.pack("!III", self.channel, stream_flag, 0x00000401)

    async def login(self) -> HcNetSdkSession:
        """Perform RSA-1024 challenge/response login on TCP port 8000."""
        loop = asyncio.get_running_loop()
        rsa_key = await loop.run_in_executor(
            None, lambda: rsa.generate_private_key(public_exponent=65537, key_size=_RSA_BITS)
        )
        pub_der = rsa_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.PKCS1,
        )

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self.timeout
        )
        try:
            sock = writer.get_extra_info("socket")
            local_ip = sock.getsockname()[0] if sock is not None else "127.0.0.1"

            writer.write(
                build_login_request(pub_der, username=self.username, local_ip=local_ip)
            )
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)
            _, _, _, body1 = await _read_tcp_frame(reader, self.timeout)
            if len(body1) < _RSA_BLOCK_LEN + _PASSWORD_SEED_LEN:
                raise HcNetSdkError("Truncated login challenge response")

            challenge = rsa_key.decrypt(body1[:_RSA_BLOCK_LEN], padding.PKCS1v15()).rstrip(b"\x00")
            password_seed = body1[_RSA_BLOCK_LEN : _RSA_BLOCK_LEN + _PASSWORD_SEED_LEN]
            if len(challenge) < 16:
                raise HcNetSdkError("Invalid decrypted login challenge")

            writer.write(
                build_login_proof(
                    username=self.username,
                    password=self.password,
                    challenge=challenge,
                    password_seed=password_seed,
                    local_ip=local_ip,
                )
            )
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)
            f4, _, _, body2 = await _read_tcp_frame(reader, self.timeout)
            if len(body2) < 4 or body2[:4] == b"\xff\xff\xff\xff" or body2[:4] == b"\x00\x00\x00\x00":
                raise HcNetSdkError("HCNetSDK login rejected (check verification code)")
            serial = body2[4:48].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
            return HcNetSdkSession(
                session_id=body2[:4],
                auth_seed=f4,
                challenge=challenge,
                serial=serial,
                local_ip=local_ip,
            )
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _send_keyframe_request(self, session: HcNetSdkSession) -> None:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=self.timeout
            )
            try:
                frame = build_control_frame(
                    session,
                    _CMD_MAKE_KEYFRAME,
                    struct.pack("!I", self.channel),
                    addend_delta=5,
                )
                writer.write(frame)
                await asyncio.wait_for(writer.drain(), timeout=self.timeout)
                await _read_tcp_frame(reader, min(self.timeout, 2.0))
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        except Exception as err:
            _LOGGER.debug("Keyframe request optional failure: %s", err)

    async def iter_hevc_nalus(self) -> AsyncIterator[bytes]:
        """Yield live Annex-B HEVC NAL units from the robot's camera."""
        session = await self.login()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self.timeout
        )
        depacketizer = HevcRtpDepacketizer()
        keepalive_delta = 10
        last_keepalive = time.monotonic()

        try:
            writer.write(
                build_control_frame(
                    session,
                    _CMD_REALPLAY,
                    self._realplay_body_tail(),
                    addend_delta=5,
                )
            )
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)
            # Trigger an immediate IDR frame on a separate control socket.
            keyframe_task = asyncio.create_task(self._send_keyframe_request(session))

            first = True
            try:
                while True:
                    now = time.monotonic()
                    if now - last_keepalive >= 5.0:
                        writer.write(
                            build_control_frame(
                                session,
                                _CMD_KEEPALIVE,
                                addend_delta=keepalive_delta,
                            )
                        )
                        await asyncio.wait_for(writer.drain(), timeout=self.timeout)
                        keepalive_delta += 6
                        last_keepalive = now

                    ch, rtp = await _read_interleaved_rtp(
                        reader, self.timeout, allow_prefix=first
                    )
                    first = False
                    if ch != 0:
                        continue
                    parsed = extract_rtp_payload(rtp)
                    if parsed is None:
                        continue
                    pt, payload = parsed
                    if pt != 96:
                        continue
                    for nalu in depacketizer.feed(payload):
                        yield nalu
            finally:
                keyframe_task.cancel()
                await asyncio.gather(keyframe_task, return_exceptions=True)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def capture_hevc_keyframe(self, timeout: float | None = None) -> bytes:
        """Capture VPS + SPS + PPS + first complete IDR access unit as Annex-B bytes."""
        deadline = time.monotonic() + (timeout or self.timeout)
        buf = bytearray()
        has_vps = has_sps = has_pps = has_idr = False

        async def _collect() -> bytes:
            nonlocal has_vps, has_sps, has_pps, has_idr
            async for nalu in self.iter_hevc_nalus():
                ntype = hevc_nal_type(nalu)
                if ntype == 32:
                    has_vps = True
                    buf.extend(nalu)
                elif ntype == 33:
                    has_sps = True
                    buf.extend(nalu)
                elif ntype == 34:
                    has_pps = True
                    buf.extend(nalu)
                elif ntype in (19, 20):  # IDR_W_RADL / IDR_N_LP
                    if not (has_vps and has_sps and has_pps):
                        continue
                    off = 4 if nalu.startswith(_START_CODE) else 3 if nalu.startswith(b"\x00\x00\x01") else 0
                    first_slice = len(nalu) > off + 2 and bool(nalu[off + 2] & 0x80)
                    if has_idr and first_slice:
                        break
                    has_idr = True
                    buf.extend(nalu)
                elif has_idr and ntype in (0, 1):  # First trailing non-IDR slice -> IDR complete
                    break
                if time.monotonic() > deadline:
                    break
            return bytes(buf)

        return await asyncio.wait_for(_collect(), timeout=timeout or self.timeout)

    async def capture_jpeg(
        self,
        *,
        timeout: float | None = None,
        ffmpeg_bin: str = "ffmpeg",
    ) -> bytes:
        """Capture a single JPEG snapshot from the live HEVC stream via ffmpeg."""
        if await asyncio.to_thread(shutil.which, ffmpeg_bin) is None:
            raise HcNetSdkError(f"ffmpeg binary not found: {ffmpeg_bin}")
        hevc_bytes = await self.capture_hevc_keyframe(timeout=timeout or self.timeout)
        if not hevc_bytes:
            raise HcNetSdkError("No HEVC keyframe received from camera")

        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "hevc",
            "-i",
            "pipe:0",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "4",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=hevc_bytes), timeout=timeout or self.timeout
            )
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            raise
        if proc.returncode != 0 or not stdout.startswith(b"\xff\xd8"):
            err_msg = stderr.decode("utf-8", errors="ignore").strip()
            raise HcNetSdkError(f"ffmpeg JPEG decode failed: {err_msg or proc.returncode}")
        return stdout


class LocalCameraHttpServer:
    """Lightweight on-demand HTTP server exposing ``/live.ts`` and ``/snapshot.jpg``.

    Intended to bind to ``127.0.0.1:0`` inside Home Assistant (for ``stream_source``)
    or an optional LAN port in the standalone bridge. Opens the HCNetSDK connection
    only while a client is connected.
    """

    def __init__(
        self,
        get_client: Callable[[], HcNetSdkCameraClient | None],
        *,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
        ffmpeg_bin: str = "ffmpeg",
    ) -> None:
        self._get_client = get_client
        self._bind_host = bind_host
        self._bind_port = bind_port
        self._ffmpeg_bin = ffmpeg_bin
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self._last_jpeg: bytes | None = None
        self._last_jpeg_ts: float = 0.0
        self._snapshot_lock = asyncio.Lock()
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._active_writers: set[asyncio.StreamWriter] = set()

    @property
    def stream_url(self) -> str | None:
        if not self.port:
            return None
        return f"http://{self._bind_host}:{self.port}/live.ts"

    async def start(self) -> int:
        if self._server is not None:
            return self.port
        self._server = await asyncio.start_server(
            self._handle_client, self._bind_host, self._bind_port
        )
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]
        _LOGGER.debug("Local camera HTTP server listening on %s:%d", self._bind_host, self.port)
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for w in list(self._active_writers):
                try:
                    w.close()
                except Exception:
                    pass
            tasks = list(self._active_tasks)
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=3.0)
            except Exception:
                pass
            self._server = None
            self.port = 0

    async def get_snapshot(self, *, max_age: float = 5.0) -> bytes | None:
        client: HcNetSdkCameraClient | None = self._get_client()
        if client is None:
            return None
        now = time.monotonic()
        if self._last_jpeg is not None and (now - self._last_jpeg_ts) < max_age:
            return self._last_jpeg
        async with self._snapshot_lock:
            now = time.monotonic()
            if self._last_jpeg is not None and (now - self._last_jpeg_ts) < max_age:
                return self._last_jpeg
            jpeg = await client.capture_jpeg(ffmpeg_bin=self._ffmpeg_bin)
            self._last_jpeg = jpeg
            self._last_jpeg_ts = time.monotonic()
            return jpeg

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        self._active_writers.add(writer)
        try:
            async def _read_request_line() -> bytes:
                req = await reader.readline()
                if not req:
                    return b""
                for _ in range(64):
                    line = await reader.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        return req
                raise HcNetSdkError("Too many HTTP headers")

            req_line = await asyncio.wait_for(_read_request_line(), timeout=5.0)
            if not req_line:
                return
            parts = req_line.decode("ascii", errors="ignore").split()
            path = parts[1].split("?", 1)[0] if len(parts) >= 2 else "/"

            if path == "/snapshot.jpg":
                jpeg = await self.get_snapshot(max_age=2.0)
                if not jpeg:
                    writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
                    await asyncio.wait_for(writer.drain(), timeout=5.0)
                    return
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\nConnection: close\r\n\r\n".encode()
                    + jpeg
                )
                await asyncio.wait_for(writer.drain(), timeout=5.0)
            elif path == "/live.ts":
                await self._serve_mpegts(writer)
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                await asyncio.wait_for(writer.drain(), timeout=5.0)
        except Exception as err:
            _LOGGER.debug("Camera HTTP client error: %s", err)
        finally:
            self._active_writers.discard(writer)
            if task is not None:
                self._active_tasks.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _serve_mpegts(self, writer: asyncio.StreamWriter) -> None:
        client: HcNetSdkCameraClient | None = self._get_client()
        if client is None or await asyncio.to_thread(shutil.which, self._ffmpeg_bin) is None:
            writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            await asyncio.wait_for(writer.drain(), timeout=5.0)
            return

        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "+genpts+nobuffer",
            "-probesize",
            "65536",
            "-analyzeduration",
            "500000",
            "-use_wallclock_as_timestamps",
            "1",
            "-f",
            "hevc",
            "-i",
            "pipe:0",
            "-c:v",
            "copy",
            "-f",
            "mpegts",
            "-muxdelay",
            "0",
            "-muxpreload",
            "0",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        feeder: asyncio.Task[None] | None = None
        try:
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: video/mp2t\r\n"
                b"Cache-Control: no-cache\r\n"
                b"Connection: close\r\n\r\n"
            )
            await asyncio.wait_for(writer.drain(), timeout=5.0)

            async def _feed_ffmpeg() -> None:
                assert proc.stdin is not None
                try:
                    async for nalu in client.iter_hevc_nalus():
                        proc.stdin.write(nalu)
                        await asyncio.wait_for(proc.stdin.drain(), timeout=10.0)
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    _LOGGER.debug("Camera HEVC feeder stopped: %s", err)
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            feeder = asyncio.create_task(_feed_ffmpeg())
            assert proc.stdout is not None
            while True:
                chunk = await asyncio.wait_for(proc.stdout.read(16384), timeout=15.0)
                if not chunk:
                    break
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), timeout=10.0)
        except (asyncio.CancelledError, asyncio.TimeoutError, BrokenPipeError, ConnectionError, OSError):
            pass
        finally:
            if feeder is not None:
                feeder.cancel()
                await asyncio.gather(feeder, return_exceptions=True)
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
