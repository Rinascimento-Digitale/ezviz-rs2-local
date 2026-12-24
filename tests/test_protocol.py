"""Unit tests for EZVIZ RS2 LBS framing, ECDH/AES-GCM crypto, and DAS/MQTT codecs."""
import hashlib
import json
import os
import sys

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ezviz_local import crypto, protocol as proto  # noqa: E402
from ezviz_local.framing import Frame, decode_varlen, encode_varlen, parse_stream  # noqa: E402

SERIAL = "AB1234567"
VCODE = "ABCDEF"
DEVID = b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


def test_varlen_roundtrip():
    for n in (0, 1, 127, 128, 130, 196, 16383, 16384):
        assert decode_varlen(encode_varlen(n)) == (n, len(encode_varlen(n)))


def test_frame_roundtrip():
    f = Frame(command=1, flags=0x0A, body=b"\x01\x02\x03")
    frames, leftover = parse_stream(f.encode())
    assert leftover == b""
    assert frames == [f]


def test_legacy_and_ecdh_sharekey_shape():
    leg = crypto.legacy_sharekey(VCODE, SERIAL)
    assert len(leg) == 32 and leg.isupper()
    ekey = crypto.ecdh_sharekey(VCODE, SERIAL)
    assert len(ekey) == 16 and ekey.isupper()


def test_aes_cbc_roundtrip():
    key = bytes(range(16))
    msg = b'{"DevSerial":"AB1234567","Type":"DAS","Mode":0}'
    assert crypto.aes_cbc_decrypt(key, crypto.aes_cbc_encrypt(key, msg)) == msg


def test_full_ecdh_handshake_roundtrip():
    """Simulate a full device <-> local LBS ECDH + renewal + DAS redirect exchange."""
    ekey = crypto.ecdh_sharekey(VCODE, SERIAL)

    # Device generates ephemeral key and sends cmd=1 (ECDH_Req)
    dev_priv = ec.generate_private_key(ec.SECP384R1())
    dev_pub = dev_priv.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    hello_body = (
        proto.ECDH_NEGOTIATION
        + proto.ECDH_LICENSE
        + b"\x00"
        + bytes([len(SERIAL)])
        + SERIAL.encode()
        + crypto.aes_gcm_wrap(ekey, dev_pub, sized=False)
    )
    hello = proto.parse_ecdh_hello(hello_body)
    assert hello.serial == SERIAL

    # Server unwraps device pubkey, derives master, sends cmd=2 (ECDH_Rsp)
    peer_pub, _ = crypto.aes_gcm_unwrap(ekey, hello.wrapped_point)
    srv_pub, srv_master = crypto.ecdh_exchange(peer_pub)
    rsp_frame = proto.build_ecdh_rsp(ekey, srv_pub)
    assert len(rsp_frame.body) == 118

    # Device unwraps server pubkey and derives matching master
    unwrapped_srv_pub, _ = crypto.aes_gcm_unwrap(ekey, rsp_frame.body[5:])
    srv_pub_obj = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP384R1(), unwrapped_srv_pub)
    dev_secret = dev_priv.exchange(ec.ECDH(), srv_pub_obj)
    dev_master = hashlib.md5(dev_secret).hexdigest()[:16].upper().encode("ascii")
    assert dev_master == srv_master

    # Device sends cmd=4 (ECDH renewal)
    ren_req = proto.PROTO_V110 + bytes([32]) + DEVID + crypto.ecdh_proof(SERIAL, dev_master)
    assert len(ren_req) == 84
    assert proto.parse_ecdh_renewal_req(ren_req, SERIAL, srv_master) == DEVID

    # Server sends cmd=6 (ECDH renewal rsp)
    skey = crypto.new_session_key()
    ren_rsp = proto.build_ecdh_renewal_rsp(SERIAL, srv_master, DEVID, skey)
    assert len(ren_rsp.body) == 134
    dec_id, n1 = crypto.aes_gcm_unwrap(dev_master, ren_rsp.body[4:], sized=True)
    dec_skey, n2 = crypto.aes_gcm_unwrap(dev_master, ren_rsp.body[4 + n1 :], sized=True)
    assert dec_id == DEVID
    assert dec_skey == skey
    assert ren_rsp.body[4 + n1 + n2 :] == crypto.ecdh_proof(SERIAL, dev_master)

    # Device sends cmd=10 (DAS_Req) -> server sends cmd=11 (DAS_Rsp)
    das_req_body = proto.PROTO_V110 + crypto.aes_cbc_encrypt(
        skey, json.dumps({"DevSerial": SERIAL, "Type": "DAS", "Mode": 0}).encode()
    )
    assert proto.parse_das_req(das_req_body, skey)["Type"] == "DAS"
    das_rsp = proto.build_das_rsp(skey, "192.168.1.20", 8820)
    das_info = json.loads(crypto.aes_cbc_decrypt(skey, das_rsp.body[4:]))
    assert das_info["DasInfo"]["Address"] == "192.168.1.20"
    assert das_info["DasInfo"]["Port"] == 8820


def test_das_publish_roundtrip():
    skey = crypto.new_session_key()
    raw = proto.encode_das_publish("/AB1234567/1100/12320", skey, 42, "<Response><Result>0</Result></Response>")
    frames, leftover = parse_stream(raw)
    assert leftover == b"" and len(frames) == 1
    pub = proto.decode_das_publish(frames[0].flags, frames[0].body, skey)
    assert pub.topic == "/AB1234567/1100/12320"
    assert pub.meta["Seq"] == 42
    assert pub.body == b"<Response><Result>0</Result></Response>"
