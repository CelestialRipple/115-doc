"""跨工作表搬迁应保留旧 STRM 的内容与文件作用域。"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tencentdoc115library.browser_download import BrowserDownloads
from tencentdoc115library.resolver import ShareResolutionError, ShareResolver
from tencentdoc115library.store import CatalogStore


@pytest.fixture
def moved_store(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.upsert_sheets([
        {"sheet_id": "old-sheet", "title": "旧电影区"},
        {"sheet_id": "new-sheet", "title": "新电影区"},
    ])
    path = tmp_path / "movie.strm"
    path.write_text("old playback URL", encoding="utf-8")
    for sheet, rid in (("old-sheet", "old"), ("new-sheet", "new")):
        scan = store.begin_sheet_scan(sheet)
        store.save_page(sheet, scan["scan_id"], 3, {}, [{
            "resource_id": rid,
            "row_number": 2,
            "title": "情书",
            "year": "1995",
            "version": "30周年版",
            "media_type": "电影",
            "share_url": "https://115.com/s/share?password=correct",
            "group_name": "电影",
            "row_hash": "same-content",
        }], 1)
        store.complete_sheet_scan(sheet, scan["scan_id"])
    store.update_resource_status(
        "old", "ready", strm_status="ready", scrape_status="ready", strm_path=str(path)
    )
    store.replace_resource_files("old", [{
        "file_id": "original-file", "file_name": "Love.Letter.1995.iso", "file_size": 123,
    }])
    scan = store.begin_sheet_scan("old-sheet")
    store.complete_sheet_scan("old-sheet", scan["scan_id"])
    assert store.get_resource("old")["status"] == "removed"
    assert store.get_resource("new")["status"] == "pending"
    return store


def test_moved_strm_resolves_original_file_without_reactivating_old_row(moved_store):
    calls = []
    resolver = ShareResolver(moved_store, lambda: {"direct_url_cache_ttl": 0})
    resolver._download_url = lambda share, file_id, user_agent: (
        calls.append((share, file_id, user_agent)) or "https://cdn.example/movie.iso"
    )
    assert resolver.resolve("old", "original-file", "SenPlayer") == "https://cdn.example/movie.iso"
    assert calls == [("https://115.com/s/share?password=correct", "original-file", "SenPlayer")]
    assert moved_store.get_resource("old")["status"] == "removed"
    assert moved_store.get_resource("new")["status"] == "pending"

    resolver._cached_url = lambda *args: "https://cdn.example/other-file.iso"
    with pytest.raises(ShareResolutionError) as error:
        resolver.resolve("old", "not-owned-by-old-resource", "SenPlayer")
    assert error.value.status_code == 404
    assert len(calls) == 1


@pytest.mark.parametrize("field,value", [
    ("title", "另一部情书"),
    ("year", "2026"),
    ("version", "其他版本"),
    ("share_url", "https://115.com/s/share?password=different"),
    ("status", "removed"),
    ("status", "invalid_share"),
])
def test_removed_resource_needs_an_exact_current_source(moved_store, field, value):
    with moved_store.connection() as connection:
        connection.execute(f"UPDATE resource SET {field} = ? WHERE resource_id = 'new'", (value,))
    assert moved_store.get_playback_resource("old") is None
    resolver = ShareResolver(moved_store, lambda: {})
    with pytest.raises(ShareResolutionError) as error:
        resolver.resolve("old", "original-file", "SenPlayer")
    assert error.value.status_code == 404


def test_unbuilt_removed_resource_does_not_get_a_playback_alias(moved_store):
    moved_store.update_resource_status("old", "removed", strm_status="failed")
    assert moved_store.get_playback_resource("old") is None
    assert moved_store.get_playback_resource("missing") is None


def test_moved_offline_resource_keeps_its_old_cache_identity(moved_store):
    with moved_store.connection() as connection:
        connection.execute("UPDATE resource SET share_url = ?", (
            "magnet:?xt=urn:btih:" + "a" * 40,
        ))
    calls = []
    resolver = ShareResolver(moved_store, lambda: {})
    resolver._resolve_offline = lambda resource, user_agent: (
        calls.append((resource["resource_id"], user_agent)) or "https://cdn.example/cached.iso"
    )
    assert resolver.resolve("old", user_agent="SenPlayer") == "https://cdn.example/cached.iso"
    assert calls == [("old", "SenPlayer")]


def test_signed_browser_download_survives_the_same_move(moved_store):
    files = [{"file_id": "original-file", "file_name": "Love.Letter.iso", "file_size": 123}]
    resolver = SimpleNamespace(
        list_video_files=lambda share: files,
        choose_movie_file=lambda items: items[0],
        resolve_file_url=lambda *args, **kwargs: "https://cdn.example/movie.iso",
    )
    service = BrowserDownloads(moved_store, resolver, lambda: {"action_signing_key": "test-secret"})
    app = FastAPI()
    app.add_api_route(
        "/api/v1/plugin/TencentDoc115Library/resources/browser/{resource_id}", service.handle
    )
    with TestClient(app) as client:
        assert client.get(service.url("old"), follow_redirects=False).status_code == 302
        moved_store.update_resource_status("new", "removed")
        assert client.get(service.url("old"), follow_redirects=False).status_code == 404
