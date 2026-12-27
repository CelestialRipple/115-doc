"""回归测试：输出目录不再有全库文件清单，重置不清理本地媒体。"""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tencentdoc115library import library as library_module


LEGACY_MANIFEST = ".tencentdoc115-owned.json"


@pytest.mark.parametrize("legacy", [False, True])
def test_generate_24_episodes_twice_without_ownership_io(plugin, monkeypatch, legacy):
    root = Path(plugin._config["output_root"])
    root.mkdir()
    manifest = root / LEGACY_MANIFEST
    if legacy:
        # 半写入的旧文件不能阻塞新资源生成，也不应被升级自动替换。
        manifest.write_bytes(b'{"incomplete":')
    plugin._config.update(public_base_url="http://example.invalid", fast_strm_mode=True)
    builder = plugin._builder
    records = []
    monkeypatch.setattr(
        builder.store, "replace_resource_files", lambda rid, rows: records.append(rows)
    )
    resource = {"resource_id": "a" * 32, "title": "Test"}
    media = SimpleNamespace(title="Test", year="2024")
    files = [
        {"file_id": str(i), "file_name": f"Test.S01E{i:02d}.mkv"}
        for i in range(1, 25)
    ]
    replaced = []
    replace = os.replace

    def observe_replace(src, dst):
        replaced.append(Path(dst))
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", observe_replace)
    for _ in range(2):
        builder._build_tv(
            resource, None, media, directory=root / "show", source_files=files
        )
    assert len(replaced) == 24
    assert all(p.suffix == ".strm" and p.is_file() for p in replaced)
    assert len(records) == 2 and records[0] == records[1]
    assert len(records[0]) == 24
    assert not (root / (LEGACY_MANIFEST + ".tmp")).exists()
    if legacy:
        assert manifest.read_bytes() == b'{"incomplete":'
    else:
        assert not manifest.exists()


def test_scrape_reuses_local_marker_and_preserves_rematched_metadata(plugin, monkeypatch):
    root = Path(plugin._config["output_root"])
    target = root / "Movie"
    target.mkdir(parents=True)
    (target / "Movie.strm").write_text("test")
    source = root / "other"
    source.mkdir()
    for name in ("Movie.nfo", "poster.jpg"):
        (target / name).write_bytes(b"Emby rematch")
        (source / name).write_bytes(b"other match")
    (source / "fanart.jpg").write_bytes(b"missing backdrop")
    builder = plugin._builder
    monkeypatch.setattr(builder, "_metadata_source", lambda *args: source)
    calls = []

    def scrape(**kwargs):
        calls.append(kwargs["overwrite"])
        return True, ""

    monkeypatch.setattr(
        library_module, "ScrapingChain", lambda: SimpleNamespace(scrape_metadata=scrape)
    )
    resource = {"resource_id": "demo", "media_type": "电影"}
    info = SimpleNamespace(tmdb_id="321")
    assert not builder._scrape_with_reuse(resource, target, None, info)
    assert (target / "Movie.nfo").read_bytes() == b"Emby rematch"
    assert (target / "poster.jpg").read_bytes() == b"Emby rematch"
    assert (target / "fanart.jpg").read_bytes() == b"missing backdrop"
    (target / "Movie.nfo").write_bytes(b"second match")
    assert builder._scrape_with_reuse(resource, target, None, info)
    assert calls == [False]
    assert (target / "Movie.nfo").read_bytes() == b"second match"
    assert not (root / LEGACY_MANIFEST).exists()


def test_rematch_during_copy_is_not_overwritten(plugin, tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "copy"
    source.mkdir()
    target.mkdir()
    for name in ("poster.jpg", "movie.nfo", "fanart.jpg", "logo.png"):
        (source / name).write_bytes(b"plugin metadata")
    (target / "logo.png").symlink_to(tmp_path / "nonexistent")

    def no_link(src, dst):
        if src.name == "movie.nfo":
            dst.write_bytes(b"rematched NFO")
            raise FileExistsError
        if src.name == "poster.jpg":
            dst.write_bytes(b"rematched poster")
        raise OSError("cross-device link")

    monkeypatch.setattr(os, "link", no_link)
    assert plugin._builder._copy_metadata(source, target)
    assert (target / "movie.nfo").read_bytes() == b"rematched NFO"
    assert (target / "poster.jpg").read_bytes() == b"rematched poster"
    assert (target / "fanart.jpg").read_bytes() == b"plugin metadata"
    assert not (tmp_path / "nonexistent").exists()


def test_reset_preserves_all_local_files_without_scanning(plugin, tmp_path, monkeypatch):
    root = Path(plugin._config["output_root"])
    root.mkdir()
    outside = tmp_path / "outside.nfo"
    outside.write_bytes(b"original")
    (root / "link.nfo").symlink_to(outside)
    files = ["movie.strm", "movie.nfo", "poster.jpg", LEGACY_MANIFEST]
    for name in files:
        (root / name).write_bytes(b"original")

    def unexpected_scan(*args):
        pytest.fail("reset should never enumerate the media library")

    monkeypatch.setattr(Path, "rglob", unexpected_scan)
    assert not plugin.clear_all_data().success
    plugin._config["clear_confirmation"] = True
    result = plugin.clear_all_data()
    assert result.success
    assert result.data["deleted_files"] == 0 and result.data["output_preserved"]
    assert not plugin._config["clear_confirmation"]
    assert all((root / name).read_bytes() == b"original" for name in files)
    assert (root / "link.nfo").is_symlink()
    assert outside.read_bytes() == b"original"


def test_identical_strm_and_empty_scrape_marker_do_not_create_temporary_files(plugin, monkeypatch):
    root = Path(plugin._config["output_root"])
    builder = plugin._builder
    path = root / "test.strm"
    builder._write_strm(path, "https://example.invalid/test")
    resource = {"resource_id": "demo", "media_type": "电影"}
    info = SimpleNamespace(tmdb_id="321")
    monkeypatch.setattr(builder, "_scrape", lambda *args: None)
    builder._scrape_with_reuse(resource, root, None, info)

    def fail(**kwargs):
        pytest.fail("unchanged contents should not even open a temporary file")

    monkeypatch.setattr(library_module, "NamedTemporaryFile", fail)
    builder._write_strm(path, "https://example.invalid/test")
    builder._scrape_with_reuse(resource, root, None, info)
