"""Unit tests for the local HCNetSDK port-8000 camera client and RTP-HEVC depacketizer."""

from __future__ import annotations

import asyncio
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ezviz_local.camera_stream import (
    HcNetSdkSession,
    HevcRtpDepacketizer,
    _read_interleaved_rtp,
    build_control_frame,
    build_login_proof,
    build_login_request,
    command_auth_word,
    extract_rtp_payload,
    hevc_nal_type,
)


def test_command_auth_word_deterministic():
    w1 = command_auth_word(
        session_id=b"\x01\x02\x03\x04",
        auth_seed=0x12345678,
        command_id=0x30000,
        key=b"0123456789abcdef",
        addend_delta=5,
    )
    w2 = command_auth_word(
        session_id=b"\x01\x02\x03\x04",
        auth_seed=0x12345678,
        command_id=0x30000,
        key=b"0123456789abcdef",
        addend_delta=6,
    )
    assert 0 <= w1 <= 0xFFFFFFFF
    assert (w2 - w1) & 0xFFFFFFFF == 1


def test_build_login_and_control_frames():
    req = build_login_request(b"\x30\x81\x89" + b"\xaa" * 10, username="admin", local_ip="192.168.1.20")
    total, f4, f8, f12 = struct.unpack("!IIII", req[:16])
    assert total == len(req)
    assert f4 == 0x5A000000
    assert f12 == 0x00010000

    proof = build_login_proof(
        username="admin",
        password="ABCDEF",
        challenge=b"1234567890abcdef",
        password_seed=b"S" * 64,
        local_ip="192.168.1.20",
    )
    total2, f4_2, _, f12_2 = struct.unpack("!IIII", proof[:16])
    assert total2 == len(proof)
    assert f4_2 == 0x5A000000
    assert f12_2 == 0x00010000

    sess = HcNetSdkSession(
        session_id=b"\x00\x00\x00\x01",
        auth_seed=0x11223344,
        challenge=b"0123456789abcdef",
        serial="TEST12345",
        local_ip="192.168.1.20",
    )
    ctrl = build_control_frame(sess, 0x30000, b"\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x04\x01", addend_delta=5)
    ctotal, cf4, _, cf12 = struct.unpack("!IIII", ctrl[:16])
    assert ctotal == len(ctrl)
    assert cf4 == 0x63000000
    assert cf12 == 0x30000


def test_extract_rtp_payload_variants():
    # Plain RTP v2, pt=96
    pkt = struct.pack("!BBHII", 0x80, 96, 1, 1000, 0x12345678) + b"\x40\x01\xaa"
    assert extract_rtp_payload(pkt) == (96, b"\x40\x01\xaa")

    # RTP with padding (2 bytes)
    pkt_pad = struct.pack("!BBHII", 0xA0, 96, 2, 1000, 0x12345678) + b"\x42\x01\xbb\x00\x02"
    assert extract_rtp_payload(pkt_pad) == (96, b"\x42\x01\xbb")

    # RTP with extension (1 word = 4 bytes)
    pkt_ext = struct.pack("!BBHIIHH", 0x90, 96, 3, 1000, 0x12345678, 0xBEDE, 1) + b"\x00\x00\x00\x00" + b"\x44\x01"
    assert extract_rtp_payload(pkt_ext) == (96, b"\x44\x01")

    # Too short / wrong version
    assert extract_rtp_payload(b"\x00" * 5) is None
    assert extract_rtp_payload(b"\x00" * 16) is None


def test_hevc_depacketizer_single_and_fu():
    dep = HevcRtpDepacketizer()
    vps = dep.feed(b"\x40\x01\x0c\x01")
    assert vps == [b"\x00\x00\x00\x01\x40\x01\x0c\x01"]
    assert hevc_nal_type(vps[0]) == 32

    # Fragmented IDR (type 19): start + middle + end
    assert dep.feed(b"\x62\x01\x93\xaa\xbb") == []
    assert dep.feed(b"\x62\x01\x13\xcc\xdd") == []
    idr = dep.feed(b"\x62\x01\x53\xee")
    assert len(idr) == 1
    assert hevc_nal_type(idr[0]) == 19
    assert idr[0] == b"\x00\x00\x00\x01\x26\x01\xaa\xbb\xcc\xdd\xee"


def test_hevc_depacketizer_fu_without_end_bit():
    dep = HevcRtpDepacketizer()
    assert dep.feed(b"\x62\x01\x93\xaa\xbb") == []
    # Next single NAL arrives without previous FU setting E=1
    out = dep.feed(b"\x44\x01\xc0")
    assert len(out) == 2
    assert hevc_nal_type(out[0]) == 19
    assert hevc_nal_type(out[1]) == 34


def test_read_interleaved_rtp_little_endian_with_prefix():
    async def _run():
        reader = asyncio.StreamReader()
        payload = b"\x80\x60" + b"\x00" * 10 + b"\x40\x01"
        total_len = 4 + len(payload)
        wire = b"IMKH" + b"\x00" * 36 + b"$" + struct.pack("<BH", 0, total_len) + payload
        reader.feed_data(wire)
        reader.feed_eof()
        ch, body = await _read_interleaved_rtp(reader, 1.0, allow_prefix=True)
        assert ch == 0
        assert body == payload

    asyncio.run(_run())
