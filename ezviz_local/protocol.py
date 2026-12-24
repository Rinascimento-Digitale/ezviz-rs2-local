"""Wire protocol codecs for EZVIZ LBS (TCP 8666) and DAS/MQTT (TCP 8820)."""

from __future__ import annotations

from dataclasses import dataclass
import hmac
import json
import struct
from typing import Any

from . import crypto
from .framing import Frame, encode_varlen

# LBS ECDH constants
ECDH_NEGOTIATION = b"\x01\x01\x01"
ECDH_LICENSE = b"\x01\x02\x00"
PROTO_V110 = b"\x01\x01\x00"
PROTO_V100 = b"\x01\x00\x00"
OK_VERSIONS = (PROTO_V110, PROTO_V100, b"\x01\x03\x00")

MASTER_INVALID = 10  # cmd 8 status: asks ECDH device to re-run full ECDH auth
DEVID_LEN = 32
POINT_LEN = 97

# MQTT / DAS constants
MQTT_CONNECT = 1
MQTT_CONNACK = 2
MQTT_PUBLISH = 3
MQTT_PUBACK = 4
MQTT_SUBSCRIBE = 8
MQTT_SUBACK = 9
MQTT_UNSUBSCRIBE = 10
MQTT_UNSUBACK = 11
MQTT_PINGREQ = 12
MQTT_PINGRESP = 13
MQTT_DISCONNECT = 14

CONNACK_ACCEPTED = 0
CONNACK_REAUTHENTICATE = 0x0B


# --------------------------------------------------------------------------- #
# LBS codecs (ECDH + Refresh + DAS redirect)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class EcdhHello:
    serial: str
    wrapped_point: bytes


def parse_ecdh_hello(body: bytes) -> EcdhHello:
    """Parse cmd=1 flags=0x0a (ECDH_Req) body."""
    if len(body) < 8 or body[:3] != ECDH_NEGOTIATION:
        raise ValueError(f"Unexpected ECDH negotiation prefix: {body[:6].hex()}")
    if body[3:6] != ECDH_LICENSE or body[6] not in (0, 1):
        raise ValueError(f"Unexpected ECDH license/mode: {body[3:7].hex()}")
    slen = body[7]
    end = 8 + slen
    if slen == 0 or slen > 32 or len(body) != end + crypto.GCM_TAG_LEN + POINT_LEN:
        raise ValueError(f"Unexpected ECDH hello length {len(body)} (serial len={slen})")
    serial = body[8:end].decode("ascii")
    return EcdhHello(serial=serial, wrapped_point=body[end:])


def build_ecdh_rsp(share_key: bytes, server_pub_point: bytes) -> Frame:
    """Build cmd=2 flags=0x0a (ECDH_Rsp) frame matching the real cloud layout."""
    # Real RS2 cloud capture header: 01 01 00 00 00 (5 bytes) + 113B wrapped point
    body = b"\x01\x01\x00\x00\x00" + crypto.aes_gcm_wrap(share_key, server_pub_point, sized=False)
    return Frame(command=2, flags=0x0A, body=body)


def parse_ecdh_renewal_req(body: bytes, serial: str, master_key: bytes) -> bytes:
    """Parse & verify cmd=4 flags=0x02 (ECDH renewal/present-DevID) body; return 32B devid."""
    if len(body) != 4 + DEVID_LEN + 48 or body[:3] not in OK_VERSIONS or body[3] != DEVID_LEN:
        raise ValueError(f"Unexpected ECDH renewal request (len={len(body)})")
    devid = body[4 : 4 + DEVID_LEN]
    proof = body[4 + DEVID_LEN :]
    expected = crypto.ecdh_proof(serial, master_key)
    if not hmac.compare_digest(proof, expected):
        raise ValueError("ECDH renewal proof mismatch")
    return devid


def build_ecdh_renewal_rsp(
    serial: str, master_key: bytes, device_id: bytes, session_key: bytes
) -> Frame:
    """Build cmd=6 flags=0x02 (ECDH renewal response) frame."""
    if len(device_id) != DEVID_LEN or len(session_key) != 16:
        raise ValueError("Invalid device_id or session_key length")
    # Real RS2 cloud capture header: 01 00 00 00 (4 bytes) + wrapped devid(49) + wrapped session(33) + proof(48) = 134B
    body = (
        PROTO_V100
        + b"\x00"
        + crypto.aes_gcm_wrap(master_key, device_id, sized=True)
        + crypto.aes_gcm_wrap(master_key, session_key, sized=True)
        + crypto.ecdh_proof(serial, master_key)
    )
    return Frame(command=6, flags=0x02, body=body)


@dataclass(frozen=True)
class RefreshReq:
    serial: str
    device_id: bytes
    enc_random: bytes


def parse_refresh_req(body: bytes) -> RefreshReq:
    """Parse cmd=7 (cached-master fast refresh) body."""
    if len(body) < 5 or body[:3] not in OK_VERSIONS:
        raise ValueError("Unexpected refresh header")
    slen = body[3]
    end = 4 + slen
    if len(body) < end + 1 + DEVID_LEN + 16 or body[end] != DEVID_LEN:
        raise ValueError("Unexpected refresh body length")
    serial = body[4:end].decode("ascii")
    id_end = end + 1 + DEVID_LEN
    return RefreshReq(serial=serial, device_id=body[end + 1 : id_end], enc_random=body[id_end:])


def build_refresh_reject(status: int = MASTER_INVALID) -> Frame:
    """Build cmd=8 rejection so the robot falls back to full ECDH auth."""
    return Frame(command=8, flags=0, body=bytes([1, 1, 0, status]))


def build_refresh_rsp(master_key: bytes, ra: int, rb: int, session_key: bytes) -> Frame:
    """Build cmd=8 accepting fast refresh with a new session key."""
    enc = crypto.aes_cbc_encrypt(master_key, bytes([ra, rb]) + session_key)
    return Frame(command=8, flags=0, body=PROTO_V110 + b"\x00" + enc)


def verify_refresh_cfm(body: bytes, master_key: bytes, rb: int) -> None:
    """Verify cmd=9 fast refresh confirmation."""
    if len(body) < 19 or body[:3] not in OK_VERSIONS:
        raise ValueError("Unexpected refresh confirmation")
    if crypto.aes_cbc_decrypt(master_key, body[3:]) != bytes([rb]):
        raise ValueError("Refresh confirmation mismatch")


def parse_das_req(body: bytes, session_key: bytes) -> dict[str, Any]:
    """Parse & decrypt cmd=10 (DAS_Req) body."""
    if len(body) < 19 or body[:3] not in OK_VERSIONS:
        raise ValueError("Unexpected DAS request header")
    plain = crypto.aes_cbc_decrypt(session_key, body[3:])
    obj = json.loads(plain.rstrip(b"\x00"))
    if not isinstance(obj, dict):
        raise ValueError("DAS request is not a JSON object")
    return obj


def build_das_rsp(
    session_key: bytes,
    address: str,
    port: int,
    *,
    server_id: str = "ezviz_rs2_local",
    udp_port: int = 6800,
) -> Frame:
    """Build cmd=11 (DAS_Rsp) redirecting the robot to our local DAS/MQTT server."""
    payload = {
        "Type": "DAS",
        "Result": 0,
        "DasInfo": {
            "Address": address,
            "Domain": "local",
            "ServerID": server_id,
            "Port": port,
            "UdpPort": udp_port,
        },
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = PROTO_V100 + b"\x00" + crypto.aes_cbc_encrypt(session_key, raw)
    return Frame(command=11, flags=0, body=body)


# --------------------------------------------------------------------------- #
# DAS / MQTT 3.1.1 codecs
# --------------------------------------------------------------------------- #
def _read_mqtt_str(buf: bytes, off: int) -> tuple[bytes, int]:
    if off + 2 > len(buf):
        raise ValueError("Truncated MQTT string length")
    (n,) = struct.unpack_from(">H", buf, off)
    end = off + 2 + n
    if end > len(buf):
        raise ValueError("Truncated MQTT string body")
    return buf[off + 2 : end], end


@dataclass(frozen=True)
class MqttConnect:
    client_id: bytes
    username: str | None
    password: bytes | None
    will_topic: str | None
    will_payload: bytes | None
    keepalive: int


def parse_mqtt_connect(body: bytes) -> MqttConnect:
    """Parse an MQTT 3.1.1 CONNECT packet body."""
    _proto, off = _read_mqtt_str(body, 0)
    if off + 4 > len(body):
        raise ValueError("Truncated CONNECT header")
    flags = body[off + 1]
    (keepalive,) = struct.unpack_from(">H", body, off + 2)
    off += 4
    client_id, off = _read_mqtt_str(body, off)
    will_topic = None
    will_payload = None
    if flags & 0x04:
        wt, off = _read_mqtt_str(body, off)
        will_topic = wt.rstrip(b"\x00").decode("utf-8", "replace")
        will_payload, off = _read_mqtt_str(body, off)
    username = None
    if flags & 0x80:
        un, off = _read_mqtt_str(body, off)
        username = un.decode("utf-8", "replace")
    password = None
    if flags & 0x40 and off < len(body):
        password, off = _read_mqtt_str(body, off)
    return MqttConnect(
        client_id=client_id,
        username=username,
        password=password,
        will_topic=will_topic,
        will_payload=will_payload,
        keepalive=keepalive,
    )


def build_connack(return_code: int) -> bytes:
    return bytes([0x20, 2, 1, return_code])


def parse_mqtt_subscribe(body: bytes) -> tuple[int, list[tuple[str, int]]]:
    if len(body) < 2:
        raise ValueError("Truncated SUBSCRIBE")
    (msg_id,) = struct.unpack_from(">H", body, 0)
    off = 2
    topics: list[tuple[str, int]] = []
    while off < len(body):
        raw_t, off = _read_mqtt_str(body, off)
        if off >= len(body):
            raise ValueError("Missing QoS in SUBSCRIBE")
        qos = body[off]
        off += 1
        topics.append((raw_t.decode("utf-8", "replace"), qos))
    return msg_id, topics


def build_suback(msg_id: int, granted_qos: list[int]) -> bytes:
    payload = struct.pack(">H", msg_id) + bytes(granted_qos)
    return bytes([0x90]) + encode_varlen(len(payload)) + payload


def build_puback(msg_id: int) -> bytes:
    return struct.pack(">BBH", 0x40, 2, msg_id)


def build_pingresp() -> bytes:
    return b"\xd0\x00"


@dataclass(frozen=True)
class DasPublish:
    topic: str
    qos: int
    msg_id: int | None
    meta: dict[str, Any] | None
    body: bytes
    raw_plain: bytes


def decode_das_publish(flags: int, body: bytes, session_key: bytes) -> DasPublish:
    """Decode and AES-CBC decrypt a device MQTT PUBLISH."""
    qos = (flags >> 1) & 0x03
    raw_topic, off = _read_mqtt_str(body, 0)
    topic = raw_topic.decode("utf-8", "replace")
    msg_id = None
    if qos:
        if off + 2 > len(body):
            raise ValueError("Truncated PUBLISH msg_id")
        (msg_id,) = struct.unpack_from(">H", body, off)
        off += 2
    enc = body[off:]
    plain = crypto.aes_cbc_decrypt(session_key, enc) if enc else b""
    meta: dict[str, Any] | None = None
    app_body = plain
    if len(plain) >= 2:
        mlen = int.from_bytes(plain[:2], "big")
        if 0 < mlen <= len(plain) - 2:
            try:
                parsed = json.loads(plain[2 : 2 + mlen].rstrip(b"\x00"))
                if isinstance(parsed, dict):
                    meta = parsed
                    app_body = plain[2 + mlen :]
            except Exception:
                pass
    return DasPublish(
        topic=topic,
        qos=qos,
        msg_id=msg_id,
        meta=meta,
        body=app_body,
        raw_plain=plain,
    )


def encode_das_publish(
    topic: str,
    session_key: bytes,
    seq: int,
    body: str | bytes,
    *,
    version: str = "1.7",
    qos: int = 0,
    msg_id: int | None = None,
) -> bytes:
    """Build an encrypted server->device MQTT PUBLISH frame."""
    meta = json.dumps(
        {"CmdVer": version, "Seq": seq, "isCrypto": 0, "Compress": ""},
        separators=(",", ":"),
    ).encode("utf-8")
    raw = body.encode("utf-8") if isinstance(body, str) else body
    cipher = crypto.aes_cbc_encrypt(session_key, struct.pack(">H", len(meta)) + meta + raw)
    tbytes = topic.encode("utf-8")
    var = struct.pack(">H", len(tbytes)) + tbytes
    if qos:
        var += struct.pack(">H", msg_id or (seq & 0xFFFF) or 1)
    first = (MQTT_PUBLISH << 4) | ((qos & 0x03) << 1)
    payload = var + cipher
    return bytes([first]) + encode_varlen(len(payload)) + payload


def build_time_sync_response(timestamp: int) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8" ?><Response><Result>0</Result>'
        f"<TimeStamp>{int(timestamp)}</TimeStamp></Response>"
    )
