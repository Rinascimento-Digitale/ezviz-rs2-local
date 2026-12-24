"""Validate Home Assistant Marketplace / HACS metadata and custom component syntax."""
import json
import os
import py_compile
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMP = os.path.join(ROOT, "custom_components", "ezviz_rs2_local")
sys.path.insert(0, ROOT)


def test_hacs_json():
    data = json.load(open(os.path.join(ROOT, "hacs.json")))
    assert data["name"] == "EZVIZ RS2 Local"
    assert "homeassistant" in data


def test_manifest_json_hassfest_order():
    data = json.load(open(os.path.join(COMP, "manifest.json")))
    keys = list(data.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:]), "hassfest requires keys after domain/name to be sorted"
    assert data["domain"] == "ezviz_rs2_local"
    assert data["config_flow"] is True
    assert data["iot_class"] == "local_push"
    assert data["version"]


def test_translations_match_strings():
    strings = json.load(open(os.path.join(COMP, "strings.json")))
    en = json.load(open(os.path.join(COMP, "translations", "en.json")))
    it = json.load(open(os.path.join(COMP, "translations", "it.json")))
    assert strings == en
    assert set(it["config"]["step"]["user"]["data"].keys()) == set(
        en["config"]["step"]["user"]["data"].keys()
    )


def test_all_component_python_files_compile():
    for dirpath, _, filenames in os.walk(COMP):
        for fn in filenames:
            if fn.endswith(".py"):
                py_compile.compile(os.path.join(dirpath, fn), doraise=True)


def test_vendored_protocol_imports():
    sys.path.insert(0, COMP)
    try:
        from protocol import camera_stream, crypto, diagnostics, map_render, protocol as proto, server

        assert len(crypto.ecdh_sharekey("ABCDEF", "AB1234567")) == 16
        assert hasattr(server, "LocalEzvizServer")
        assert hasattr(map_render, "render_map_png")
        assert hasattr(proto, "parse_ecdh_hello")
        assert hasattr(camera_stream, "HcNetSdkCameraClient")
        assert diagnostics.error_description("324") == "Clean water tank is empty"
    finally:
        sys.path.remove(COMP)
