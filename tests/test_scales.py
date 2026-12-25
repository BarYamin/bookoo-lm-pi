"""Tests for scale backend selection (scales.py), mixed-type scan/bind, and the portal per backend."""

from __future__ import annotations

import inspect
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from bookoo_lm_pi import bookoo_client, main, scales, web_server
from bookoo_lm_pi.bookoo_client import BookooBleClient, scale_type_of_advertisement
from bookoo_lm_pi.felicita_client import FelicitaBleClient
from bookoo_lm_pi.state_machine import BridgeSession

BOOKOO_MAC = "E4:31:B9:1E:6A:58"
FELICITA_MAC = "E0:FF:F1:41:05:11"


def _adv(name, address, uuids=()):
    return SimpleNamespace(address=address, name=name), SimpleNamespace(local_name=name, service_uuids=list(uuids), rssi=-60)


# ---- backend selection ------------------------------------------------------------------------


def _state(tmp_path, **data):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_auto_without_binding_is_bookoo(tmp_path):
    assert scales.resolve_scale_type("auto", tmp_path / "missing.json") == "bookoo"
    assert scales.resolve_scale_type(None, None) == "bookoo"


def test_auto_uses_the_type_stored_with_the_bound_scale(tmp_path):
    path = _state(tmp_path, bookoo_mac=FELICITA_MAC, bookoo_name="FELICITA", scale_type="felicita")
    assert scales.resolve_scale_type("auto", path) == "felicita"


def test_binding_from_before_scale_types_is_bookoo(tmp_path):
    path = _state(tmp_path, bookoo_mac=BOOKOO_MAC, bookoo_name="BOOKOO_SC")
    assert scales.resolve_scale_type("auto", path) == "bookoo"


def test_stale_type_without_binding_and_unknown_types_are_ignored(tmp_path):
    assert scales.resolve_scale_type("auto", _state(tmp_path, scale_type="felicita")) == "bookoo"
    assert scales.resolve_scale_type("auto", _state(tmp_path, bookoo_mac=BOOKOO_MAC, scale_type="x")) == "bookoo"
    (tmp_path / "state.json").write_text("{not json", encoding="utf-8")
    assert scales.resolve_scale_type("auto", tmp_path / "state.json") == "bookoo"


def test_fixed_setting_wins_and_invalid_setting_fails(tmp_path):
    path = _state(tmp_path, bookoo_mac=FELICITA_MAC, scale_type="felicita")
    assert scales.resolve_scale_type("BOOKOO", path) == "bookoo"
    assert scales.resolve_scale_type("felicita", None) == "felicita"
    with pytest.raises(SystemExit):
        scales.resolve_scale_type("acaia", None)


def test_scan_types_auto_lists_all_fixed_lists_one():
    assert scales.scan_types("auto", "bookoo") == ("bookoo", "felicita")
    assert scales.scan_types("felicita", "felicita") == ("felicita",)
    assert set(scales.CLIENT_CLASSES) == {"bookoo", "felicita"}
    assert all(cls.SCALE_TYPE == key for key, cls in scales.CLIENT_CLASSES.items())


# ---- scan and bind ----------------------------------------------------------------------------


def test_advertisement_types():
    assert scale_type_of_advertisement(*_adv("BOOKOO_SC", BOOKOO_MAC)) == "bookoo"
    assert scale_type_of_advertisement(*_adv(None, BOOKOO_MAC, ["0ffe"])) is None
    assert scale_type_of_advertisement(*_adv("FELICITA", FELICITA_MAC)) == "felicita"
    assert scale_type_of_advertisement(*_adv("LMZ-BOOKOO", "AA:AA:AA:AA:AA:01")) is None
    assert scale_type_of_advertisement(*_adv("Phone", "AA:AA:AA:AA:AA:02")) is None


@pytest.fixture
def nearby(monkeypatch):
    found = {
        BOOKOO_MAC: _adv("BOOKOO_SC", BOOKOO_MAC),
        FELICITA_MAC: _adv("FELICITA", FELICITA_MAC),
        "AA:AA:AA:AA:AA:01": _adv("LMZ-7783EC", "AA:AA:AA:AA:AA:01"),
    }

    async def discover(**_kwargs):
        return found

    monkeypatch.setattr(bookoo_client.BleakScanner, "discover", staticmethod(discover))
    return found


async def test_bookoo_only_scan_is_unchanged(nearby):
    client = BookooBleClient(BridgeSession())
    found = await client.scan_nearby()
    assert [(s["name"], s["address"], s["type"]) for s in found] == [("BOOKOO_SC", BOOKOO_MAC, "bookoo")]


async def test_auto_scan_lists_both_types(nearby):
    client = BookooBleClient(BridgeSession(), scan_types=("bookoo", "felicita"))
    found = await client.scan_nearby()
    assert sorted((s["address"], s["type"]) for s in found) == [(FELICITA_MAC, "felicita"), (BOOKOO_MAC, "bookoo")]


async def test_felicita_backend_scan_lists_felicita(nearby):
    client = FelicitaBleClient(BridgeSession())
    assert [s["type"] for s in await client.scan_nearby()] == ["felicita"]


async def test_bind_other_type_persists_it_and_requests_restart(nearby, tmp_path):
    state = tmp_path / "state.json"
    client = BookooBleClient(BridgeSession(), state_file=state, scan_types=("bookoo", "felicita"))
    switched = []
    client.on_scale_type_changed = switched.append
    await client.scan_nearby()
    await client.bind_scale(FELICITA_MAC, "FELICITA")
    data = json.loads(state.read_text(encoding="utf-8"))
    assert (data["bookoo_mac"], data["bookoo_name"], data["scale_type"]) == (FELICITA_MAC, "FELICITA", "felicita")
    assert switched == ["felicita"]
    assert scales.resolve_scale_type("auto", state) == "felicita"  # the restarted bridge picks Felicita


async def test_bind_same_type_does_not_restart_and_forget_clears_type(nearby, tmp_path):
    state = tmp_path / "state.json"
    client = BookooBleClient(BridgeSession(), state_file=state, scan_types=("bookoo", "felicita"))
    switched = []
    client.on_scale_type_changed = switched.append
    await client.scan_nearby()
    await client.bind_scale(BOOKOO_MAC, "BOOKOO_SC")
    assert switched == []
    assert json.loads(state.read_text(encoding="utf-8"))["scale_type"] == "bookoo"
    await client.forget_scale()
    assert "scale_type" not in json.loads(state.read_text(encoding="utf-8"))


async def test_bind_without_scan_keeps_the_running_type(tmp_path):
    state = tmp_path / "state.json"
    client = FelicitaBleClient(BridgeSession(), state_file=state)
    client.on_scale_type_changed = lambda _t: pytest.fail("no restart expected")
    await client.bind_scale(FELICITA_MAC, "FELICITA")
    assert json.loads(state.read_text(encoding="utf-8"))["scale_type"] == "felicita"


# ---- portal -----------------------------------------------------------------------------------


def test_bookoo_portal_is_byte_identical():
    assert scales.portal_html_for(web_server.PORTAL_HTML, "bookoo") is web_server.PORTAL_HTML
    assert scales.unlock_html_for(web_server.UNLOCK_HTML, "bookoo") is web_server.UNLOCK_HTML


def test_bookoo_only_selectors_still_exist_in_the_portal():
    for selector in scales.BOOKOO_ONLY_SELECTORS:
        element_id = re.search(r"#(\w+)", selector).group(1)
        assert f'id="{element_id}"' in web_server.PORTAL_HTML, f"portal lost #{element_id}: update scales.py"
    for old, _new in scales.NO_BUZZER_TEXT:
        assert old in web_server.PORTAL_HTML, f"portal text changed: {old!r}"


def test_felicita_portal_renames_product_and_hides_bookoo_controls():
    html = scales.portal_html_for(web_server.PORTAL_HTML, "felicita")
    assert re.search(r"(?<![\w-])BOOKOO(?![\w-])", html) is None
    assert "Felicita ↔ Linea Mini" in html and "Scan Felicita" in html
    assert "LMZ-BOOKOO" in html  # the advertised default name is not a product label
    assert "/api/bookoo/" in html  # API paths untouched
    assert "#bkUltraSection" in html and "display: none !important" in html
    assert "+ 2 beeps" not in html
    unlock = scales.unlock_html_for(web_server.UNLOCK_HTML, "felicita")
    assert "BOOKOO" not in unlock and "Felicita ↔ Linea Mini" in unlock


def test_felicita_portal_scripts_still_parse():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    html = scales.portal_html_for(web_server.PORTAL_HTML, "felicita")
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert scripts
    for script in scripts:
        proc = subprocess.run([node, "--check"], input=script, text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr


def test_web_server_serves_the_rendered_portal():
    callbacks = SimpleNamespace()
    default = web_server.WebPortalServer(callbacks, port=0)
    assert default._portal_html == web_server.PORTAL_HTML.encode("utf-8")
    custom = web_server.WebPortalServer(callbacks, port=0, portal_html="<p>x</p>", unlock_html="<p>u</p>")
    assert (custom._portal_html, custom._unlock_html) == (b"<p>x</p>", b"<p>u</p>")


# ---- daemon wiring ----------------------------------------------------------------------------


def test_run_daemon_wires_the_backend():
    source = inspect.getsource(main.run_daemon)
    assert "scales.resolve_scale_type(scale_type_setting, state_file)" in source
    assert "scales.CLIENT_CLASSES[scale_type](" in source
    assert "scan_types=scales.scan_types(scale_type_setting, scale_type)" in source
    assert "portal_html=scales.portal_html_for(PORTAL_HTML, scale_type)" in source
    assert "bookoo_client.on_scale_type_changed = _on_scale_type_changed" in source
    assert "raise SystemExit(scales.RESTART_EXIT_CODE)" in source
    assert inspect.signature(main.run_daemon).parameters["scale_type_setting"].default == "auto"
