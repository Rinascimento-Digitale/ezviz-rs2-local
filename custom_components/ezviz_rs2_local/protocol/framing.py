"""Frame codec for the EZVIZ LBS/DAS channel (device <-> load-balancing server, TCP 8666).

Wire format (confirmed against a real RS2 handshake capture, see captures/):

    byte 0      : command (high nibble) | flags (low nibble)
                  flags bit1 (value 2) set => ECDH key mode
    byte 1..n   : remaining length, 7 bits per byte, least-significant byte first
                  (MQTT-style varint, high bit = "more bytes follow")
    body        : exactly <length> bytes

The same framing is used by the legacy MD5 scheme (Hikvision cameras) and by the
newer ECDH scheme the RS2 uses. Only the flags and body differ.
"""

from __future__ import annotations

from dataclasses import dataclass

# Control message types (ECDH mode), from draft-wang-open-service-access-protocol
CMD_ECDH_REQ = 1          # device -> lbs : request ECDH exchange (device pubkey)
CMD_ECDH_RSP = 2          # lbs -> device : ECDH response (server pubkey)
CMD_REFRESH_SESSION_REQ = 4   # NOTE: in legacy mode 4 == "create identity"; disambiguate by flags
CMD_REFRESH_SESSION_RSP = 6
CMD_APPLY_DEVID_REQ = 4   # device -> lbs : apply for / present DevID
CMD_APPLY_DEVID_RSP = 6   # lbs -> device : encrypted DevID + session key
CMD_APPLY_DEVID_CFM = 9   # device -> lbs : confirm DevID (no response)
CMD_DAS_REQ = 10          # device -> lbs : request access-service (broker) address
CMD_DAS_RSP = 11          # lbs -> device : DAS address info

FLAG_ECDH = 0x02


@dataclass
class Frame:
    command: int
    flags: int
    body: bytes

    @property
    def ecdh(self) -> bool:
        return bool(self.flags & FLAG_ECDH)

    def encode(self) -> bytes:
        head = bytes([((self.command & 0x0F) << 4) | (self.flags & 0x0F)])
        return head + encode_varlen(len(self.body)) + self.body


def encode_varlen(n: int) -> bytes:
    if n < 0:
        raise ValueError("length must be non-negative")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def decode_varlen(data: bytes, offset: int = 0) -> tuple[int, int]:
    """Return (value, new_offset)."""
    value = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise ValueError("truncated length field")
        b = data[offset]
        offset += 1
        value |= (b & 0x7F) << shift
        if not (b & 0x80):
            return value, offset
        shift += 7
        if shift > 28:
            raise ValueError("length field too long")


def parse_stream(data: bytes) -> tuple[list[Frame], bytes]:
    """Parse as many whole frames as possible from a reassembled byte stream.

    Returns (frames, leftover) where leftover is a partial frame at the tail.
    """
    frames: list[Frame] = []
    i = 0
    while i < len(data):
        head = data[i]
        command = head >> 4
        flags = head & 0x0F
        try:
            length, j = decode_varlen(data, i + 1)
        except ValueError:
            break  # need more bytes
        if j + length > len(data):
            break  # body not fully arrived yet
        frames.append(Frame(command, flags, data[j:j + length]))
        i = j + length
    return frames, data[i:]
