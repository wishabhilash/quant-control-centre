"""StateStore: one atomic JSON file per strategy, offline."""
import json

from quant_client import StateStore


def test_load_returns_the_default_when_absent(tmp_path):
    store = StateStore("trade_state.json", directory=str(tmp_path))
    assert store.load({"active_trade": None}) == {"active_trade": None}


def test_save_and_load_roundtrip(tmp_path):
    store = StateStore("trade_state.json", directory=str(tmp_path))
    store.save({"active_trade": {"symbol": "X"}, "n": 1})
    assert store.load() == {"active_trade": {"symbol": "X"}, "n": 1}
    # atomic: no temp file left behind
    assert not list(tmp_path.glob("*.tmp"))


def test_corrupt_file_falls_back_loudly(tmp_path):
    (tmp_path / "trade_state.json").write_text("{not json")
    store = StateStore("trade_state.json", directory=str(tmp_path))
    assert store.load({"ok": True}) == {"ok": True}


def test_load_json_reads_a_sibling_config(tmp_path):
    (tmp_path / "underlying_universe.json").write_text(json.dumps(["A", "B"]))
    store = StateStore("trade_state.json", directory=str(tmp_path))
    assert store.load_json("underlying_universe.json", []) == ["A", "B"]
    assert store.load_json("missing.json", ["fallback"]) == ["fallback"]


def test_default_directory_follows_the_runtime_config(tmp_path, monkeypatch):
    rc = tmp_path / "runtime_config.json"
    rc.write_text("{}")
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    store = StateStore("trade_state.json")
    assert store.path == tmp_path / "trade_state.json"
