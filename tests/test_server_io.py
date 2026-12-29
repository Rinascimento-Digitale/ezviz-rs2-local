"""Tests ensuring LocalEzvizServer performs no blocking file I/O on the event loop."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ezviz_local import server as comp_server


def test_component_protocol_server_matches_ezviz_local() -> None:
    a = (ROOT / "ezviz_local" / "server.py").read_bytes()
    b = (ROOT / "custom_components" / "ezviz_rs2_local" / "protocol" / "server.py").read_bytes()
    assert a == b


def test_constructor_does_not_touch_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"robot_ip": "192.0.2.10"}), encoding="utf-8")

    def _forbid_open(*args, **kwargs):
        raise AssertionError("Blocking open() called during __init__")

    monkeypatch.setattr("builtins.open", _forbid_open)
    srv = comp_server.LocalEzvizServer(
        serial="TEST12345",
        vcode="ABCDEF",
        das_host="127.0.0.1",
        api_port=None,
        state_file=str(state_file),
    )
    assert srv.session.robot_ip is None


def test_async_load_and_save_state_run_in_worker_thread(tmp_path: Path) -> None:
    state_file = tmp_path / "nested" / "state.json"
    main_thread = threading.get_ident()
    io_threads: list[int] = []

    srv = comp_server.LocalEzvizServer(
        serial="TEST12345",
        vcode="ABCDEF",
        das_host="127.0.0.1",
        api_port=None,
        state_file=str(state_file),
    )

    orig_write = srv._write_state_sync
    orig_read = srv._read_state_sync

    def _tracked_write(payload_json: str) -> None:
        io_threads.append(threading.get_ident())
        orig_write(payload_json)

    def _tracked_read():
        io_threads.append(threading.get_ident())
        return orig_read()

    srv._write_state_sync = _tracked_write  # type: ignore[method-assign]
    srv._read_state_sync = _tracked_read  # type: ignore[method-assign]

    async def _run() -> None:
        srv.session.robot_ip = "192.0.2.42"
        srv.session.shadow["SoundSetting/PromptToneVolume"] = 55
        await srv._async_save_state()

        srv2 = comp_server.LocalEzvizServer(
            serial="TEST12345",
            vcode="ABCDEF",
            das_host="127.0.0.1",
            api_port=None,
            state_file=str(state_file),
        )
        orig_read2 = srv2._read_state_sync
        srv2._read_state_sync = lambda: (io_threads.append(threading.get_ident()), orig_read2())[1]  # type: ignore[method-assign]
        await srv2.async_load_state()
        assert srv2.session.robot_ip == "192.0.2.42"
        assert srv2.session.shadow["SoundSetting/PromptToneVolume"] == 55

    asyncio.run(_run())
    assert len(io_threads) == 2
    assert all(tid != main_thread for tid in io_threads)
    assert not hasattr(comp_server, "LOG_DIR")
    assert not hasattr(comp_server, "_log")
    assert not hasattr(comp_server, "_log_jsonl")
