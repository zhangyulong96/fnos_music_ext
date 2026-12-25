"""在线曲目伪装 id 的反查必须跨进程重启保留。

用户现场：代理重启前点开榜单，客户端内存里持有的是 fake 32hex / track_fake；
重启后榜单缓存不参与热身，反查不到就原样透传上游，连续几首直接跳过。
"""
import json

from proxy import app as pa


def _reset_in_memory_registry(monkeypatch):
    monkeypatch.setattr(pa, "_FAKE_GUID_REVERSE", {})
    monkeypatch.setattr(pa, "_FAKE_GUID_LOADED", False)
    monkeypatch.setattr(pa, "_REGISTRY_WARMED", False)
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_COUNT", 0)


def test_fake_guid_survives_restart_without_snapshot(monkeypatch, tmp_path):
    path = tmp_path / "fake_guid_registry.jsonl"
    monkeypatch.setattr(pa, "_FAKE_GUID_REGISTRY_PATH", str(path))
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_MAX", 100)
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_LOCK", pa.threading.RLock())
    _reset_in_memory_registry(monkeypatch)

    real = "online:kuwo:1072484"
    fake = pa.fake_official_guid(real)
    rows = path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    assert json.loads(rows[0]) == {"fake": fake, "real": real}

    # 模拟代理进程重启：内存映射全空，且没有任何可热身快照
    _reset_in_memory_registry(monkeypatch)
    monkeypatch.setattr(pa, "_iter_registry_jsons", lambda *_args, **_kwargs: iter(()))
    pa.ensure_registry_warm()

    assert pa.resolve_real_guid(fake) == real
    assert pa.resolve_real_guid("track_" + fake) == real


def test_persisted_registry_ignores_corrupt_and_forged_rows(monkeypatch, tmp_path):
    path = tmp_path / "fake_guid_registry.jsonl"
    monkeypatch.setattr(pa, "_FAKE_GUID_REGISTRY_PATH", str(path))
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_LOCK", pa.threading.RLock())
    _reset_in_memory_registry(monkeypatch)

    real = "online:kuwo:270880103"
    fake = pa.fake_official_guid(real)
    pa._FAKE_GUID_REVERSE = {}
    path.write_text(
        "{broken\n"
        + json.dumps({"fake": fake, "real": real}) + "\n"
        + json.dumps({"fake": "f" * 32, "real": "online:kuwo:1"}) + "\n"
        + json.dumps({"fake": fake, "real": "online:kuwo:999"}) + "\n",
        encoding="utf-8",
    )
    restored = pa._load_fake_guid_registry_persisted(force=True)
    assert restored == 1
    assert pa._FAKE_GUID_REVERSE.get(fake) == real


def test_registry_compacts_to_max(monkeypatch, tmp_path):
    path = tmp_path / "fake_guid_registry.jsonl"
    monkeypatch.setattr(pa, "_FAKE_GUID_REGISTRY_PATH", str(path))
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_MAX", 3)
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_LOCK", pa.threading.RLock())
    _reset_in_memory_registry(monkeypatch)

    fakes = [pa.fake_official_guid(f"online:kuwo:{i}") for i in range(5)]
    rows = path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 3
    saved = {json.loads(r)["fake"] for r in rows}
    assert saved == set(fakes[-3:])
    assert pa._FAKE_GUID_PERSIST_COUNT == 3


def test_fnchart_guid_survives_restart(monkeypatch, tmp_path):
    """榜单卡片 guid 也必须跨重启反查，否则点开香港/动漫榜单会变成空歌单。"""
    from proxy import fncharts
    path = tmp_path / "fake_guid_registry.jsonl"
    monkeypatch.setattr(pa, "_FAKE_GUID_REGISTRY_PATH", str(path))
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_MAX", 100)
    monkeypatch.setattr(pa, "_FAKE_GUID_PERSIST_LOCK", pa.threading.RLock())
    _reset_in_memory_registry(monkeypatch)
    real = fncharts.GUID_PREFIX + "qq-top:59"
    fake = pa.fake_official_guid(real)
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1]) == {"fake": fake, "real": real}

    _reset_in_memory_registry(monkeypatch)
    monkeypatch.setattr(pa, "_iter_registry_jsons", lambda *_args, **_kwargs: iter(()))
    pa.ensure_registry_warm()
    assert pa.resolve_real_guid("track_" + fake) == real
    assert fncharts.entry_from_guid(pa.resolve_real_guid(fake))["id"] == "qq-top:59"
