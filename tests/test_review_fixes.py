"""Regression tests for HACS review fixes in EZVIZ RS2 Local."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
import struct
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ezviz_local import crypto, map_render, protocol as proto, server as srv_mod


def _build_mqtt_connect(client_id: str, username: str, will_payload: bytes = b"") -> bytes:
    var_hdr = b"\x00\x04MQTT\x04"
    flags = 0x82  # username + clean session
    if will_payload:
        flags |= 0x04
    var_hdr += bytes([flags]) + struct.pack("!H", 60)

    def _s(data: bytes) -> bytes:
        return struct.pack("!H", len(data)) + data

    payload = _s(client_id.encode("ascii"))
    if will_payload:
        payload += _s(b"/will") + _s(will_payload)
    payload += _s(username.encode("ascii"))
    body = var_hdr + payload

    # Varint remaining length
    rem = len(body)
    enc_len = bytearray()
    while True:
        b = rem % 128
        rem //= 128
        if rem:
            b |= 0x80
        enc_len.append(b)
        if not rem:
            break
    return bytes([(proto.MQTT_CONNECT << 4)]) + bytes(enc_len) + body


def test_stop_does_not_hang_with_connected_das_client() -> None:
    async def _run() -> None:
        srv = srv_mod.LocalEzvizServer(
            serial="TEST12345",
            vcode="ABCDEF",
            das_host="127.0.0.1",
            bind_host="127.0.0.1",
            lbs_port=0,
            das_port=0,
            api_port=None,
        )
        await srv.start()
        das_port = srv._servers[1].sockets[0].getsockname()[1]

        # Simulate a robot already authenticated from 127.0.0.1
        srv.session.session_key = crypto.new_session_key()
        srv.session.robot_ip = "127.0.0.1"

        reader, writer = await asyncio.open_connection("127.0.0.1", das_port)
        try:
            writer.write(_build_mqtt_connect("client1", "TEST12345"))
            await writer.drain()
            connack = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            assert connack == proto.build_connack(proto.CONNACK_ACCEPTED)
            assert srv.session.connected is True

            # Unload / stop must return promptly even while the client holds the socket open
            await asyncio.wait_for(srv.stop(), timeout=2.0)
            assert srv.session.connected is False
        finally:
            writer.close()

    asyncio.run(_run())


def test_dnd_and_off_peak_reject_unreported_state() -> None:
    async def _run() -> None:
        srv = srv_mod.LocalEzvizServer(
            serial="TEST12345",
            vcode="ABCDEF",
            das_host="127.0.0.1",
            api_port=None,
        )
        writes: list[tuple[str, str, object]] = []

        async def _fake_set_shadow(domain: str, identifier: str, value: object, *, timeout: float = 10.0):
            writes.append((domain, identifier, value))
            return {"code": 0}

        srv.set_shadow = _fake_set_shadow  # type: ignore[method-assign]

        with pytest.raises(srv_mod.MissingDeviceStateError):
            await srv.set_dnd_start_time("21:30:00")
        with pytest.raises(srv_mod.MissingDeviceStateError):
            await srv.set_do_not_disturb(True)
        with pytest.raises(srv_mod.MissingDeviceStateError):
            await srv.set_dnd_window(enabled=True, start_time="22:00:00", end_time="08:00:00")
        with pytest.raises(srv_mod.MissingDeviceStateError):
            await srv.set_off_peak_start_time("01:00:00")
        with pytest.raises(srv_mod.MissingDeviceStateError):
            await srv.set_off_peak_charging(True)
        assert writes == []

        # Once the robot reports its current values, partial updates preserve them
        srv.session.shadow["SweeperMgr/RestMode"] = {
            "enabled": True,
            "startTime": "22:30:00",
            "endTime": "07:30:00",
        }
        await srv.set_dnd_start_time("21:00")
        assert writes[-1] == (
            "SweeperMgr",
            "RestMode",
            {"enabled": True, "startTime": "21:00:00", "endTime": "07:30:00"},
        )

        srv.session.shadow["SweeperMgr/ValleyCharge"] = {
            "enabled": True,
            "startTime": "00:00:00",
            "endTime": "06:00:00",
        }
        await srv.set_off_peak_end_time("05:30")
        assert writes[-1] == (
            "SweeperMgr",
            "ValleyCharge",
            {"enabled": True, "startTime": "00:00:00", "endTime": "05:30:00"},
        )

    asyncio.run(_run())


def test_das_rejects_unauthenticated_ip_and_preserves_session() -> None:
    async def _run() -> None:
        srv = srv_mod.LocalEzvizServer(
            serial="TEST12345",
            vcode="ABCDEF",
            das_host="127.0.0.1",
            bind_host="127.0.0.1",
            lbs_port=0,
            das_port=0,
            api_port=None,
        )
        await srv.start()
        try:
            das_port = srv._servers[1].sockets[0].getsockname()[1]
            srv.session.session_key = crypto.new_session_key()
            srv.session.robot_ip = "192.0.2.99"  # Different from 127.0.0.1

            reader, writer = await asyncio.open_connection("127.0.0.1", das_port)
            try:
                writer.write(_build_mqtt_connect("attacker", "TEST12345"))
                await writer.drain()
                connack = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
                assert connack == proto.build_connack(proto.CONNACK_REAUTHENTICATE)
                assert srv.session.connected is False
                assert srv.session.robot_ip == "192.0.2.99"
                assert srv.session.das_writer is None
            finally:
                writer.close()
        finally:
            await srv.stop()

    asyncio.run(_run())


def test_lbs_does_not_store_robot_ip_before_renewal_proof() -> None:
    async def _run() -> None:
        srv = srv_mod.LocalEzvizServer(
            serial="TEST12345",
            vcode="ABCDEF",
            das_host="127.0.0.1",
            bind_host="127.0.0.1",
            lbs_port=0,
            das_port=0,
            api_port=None,
        )
        await srv.start()
        try:
            lbs_port = srv._servers[0].sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", lbs_port)
            try:
                # Send a structurally valid ECDH_Hello matching the serial (no renewal proof)
                serial_bytes = b"TEST12345"
                fake_point = b"\x00" * (crypto.GCM_TAG_LEN + proto.POINT_LEN)
                hello_body = (
                    proto.ECDH_NEGOTIATION
                    + proto.ECDH_LICENSE
                    + b"\x00"
                    + bytes([len(serial_bytes)])
                    + serial_bytes
                    + fake_point
                )
                assert proto.parse_ecdh_hello(hello_body).serial == "TEST12345"
                frame = srv_mod.Frame(command=1, flags=0x0A, body=hello_body).encode()
                writer.write(frame)
                await writer.drain()
                await asyncio.sleep(0.05)
                assert srv.session.robot_ip is None
            finally:
                writer.close()
        finally:
            await srv.stop()

    asyncio.run(_run())


def test_render_map_png_reuses_predecoded_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    grid = map_render.Grid(
        x=0,
        y=0,
        w=10,
        h=10,
        floor=[(1, 1, 4)],
        wall=[(0, 0, 10)],
        obstacle=[],
    )

    def _forbid_decode(_layer):
        raise AssertionError("decode_grid should not be called when grid is provided")

    monkeypatch.setattr(map_render, "decode_grid", _forbid_decode)
    png = map_render.render_map_png(None, None, None, grid=grid)
    assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")


def test_config_flow_uses_password_selector_for_vcode() -> None:
    src = (ROOT / "custom_components" / "ezviz_rs2_local" / "config_flow.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert "TextSelectorType.PASSWORD" in src
    assert "TextSelector" in src
    # Ensure coordinator does not decode grid inside _snapshot
    coord_src = (ROOT / "custom_components" / "ezviz_rs2_local" / "coordinator.py").read_text(encoding="utf-8")
    coord_tree = ast.parse(coord_src)
    for node in ast.walk(coord_tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_snapshot":
            snap_src = ast.get_source_segment(coord_src, node) or ""
            assert "decode_grid" not in snap_src
            assert "render_map_png" not in snap_src
            break
    else:
        raise AssertionError("_snapshot not found in coordinator.py")
    assert "async_add_executor_job" in coord_src
    init_src = (ROOT / "custom_components" / "ezviz_rs2_local" / "__init__.py").read_text(encoding="utf-8")
    assert "ConfigEntryNotReady" in init_src


def test_start_closes_lbs_listener_when_das_bind_fails() -> None:
    import socket

    async def _run() -> None:
        # Reserve two free local ports: keep das_sock bound, release lbs_port for server.start()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as lbs_probe:
            lbs_probe.bind(("127.0.0.1", 0))
            lbs_port = lbs_probe.getsockname()[1]

        das_blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        das_blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        das_blocker.bind(("127.0.0.1", 0))
        das_blocker.listen(1)
        das_port = das_blocker.getsockname()[1]

        try:
            srv = srv_mod.LocalEzvizServer(
                serial="TEST12345",
                vcode="ABCDEF",
                das_host="127.0.0.1",
                bind_host="127.0.0.1",
                lbs_port=lbs_port,
                das_port=das_port,
                api_port=None,
            )
            with pytest.raises(OSError):
                await srv.start()
            assert srv._servers == []

            # LBS port must have been released so a retry can bind it cleanly
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify_sock:
                verify_sock.bind(("127.0.0.1", lbs_port))
        finally:
            das_blocker.close()

    asyncio.run(_run())

