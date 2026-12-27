from pathlib import Path

from tencentdoc115library.store import CatalogStore


def _resource(row_hash: str = "hash-1") -> dict:
    return {
        "resource_id": "resource-1",
        "row_number": 2,
        "title": "测试电影",
        "version": "4K",
        "share_url": "https://115.com/s/example",
        "media_type": "电影",
        "rating": "8.0",
        "year": "2024",
        "group_name": "电影合集",
        "row_hash": row_hash,
    }


def _store(tmp_path: Path) -> CatalogStore:
    store = CatalogStore(tmp_path / "catalog.db")
    store.upsert_sheets(
        [
            {
                "sheet_id": "sheet-1",
                "title": "电影大全",
                "row_count": 100,
                "column_count": 6,
                "used_row_count": 100,
                "used_column_count": 6,
            }
        ]
    )
    store.configure_sheets(
        {
            "sheet-1": {
                "enabled": True,
                "group_name": "电影合集",
                "media_mode": "movie",
            }
        }
    )
    return store


def test_page_and_checkpoint_commit_together(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page(
        sheet_id="sheet-1",
        scan_id=checkpoint["scan_id"],
        next_row=51,
        header_map={"title": 0, "share_url": 2},
        resources=[_resource()],
        source_row_count=49,
    )
    resumed = store.begin_sheet_scan("sheet-1")
    assert resumed["scan_id"] == checkpoint["scan_id"]
    assert resumed["checkpoint_row"] == 51
    assert store.get_resource("resource-1")["status"] == "pending"


def test_completed_scan_marks_missing_rows_removed_and_can_restore_them(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    first = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", first["scan_id"], 101, {}, [_resource()], 99)
    store.complete_sheet_scan("sheet-1", first["scan_id"])

    second = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", second["scan_id"], 101, {}, [], 99)
    store.complete_sheet_scan("sheet-1", second["scan_id"])
    assert store.get_resource("resource-1")["status"] == "removed"

    third = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", third["scan_id"], 101, {}, [_resource()], 99)
    store.complete_sheet_scan("sheet-1", third["scan_id"])
    assert store.get_resource("resource-1")["status"] == "pending"


def test_group_change_requeues_existing_resource(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1", "ready", strm_path="/old/group/movie.strm"
    )
    store.configure_sheets(
        {
            "sheet-1": {
                "enabled": True,
                "group_name": "星火",
                "media_mode": "movie",
            }
        }
    )
    resource = store.get_resource("resource-1")
    assert resource["status"] == "pending"
    assert resource["group_name"] == "星火"
    assert resource["strm_path"] is None


def test_media_mode_change_requires_fresh_sheet_sync(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status("resource-1", "ready", strm_path="/old/movie.strm")

    store.configure_sheets(
        {
            "sheet-1": {
                "enabled": True,
                "group_name": "星火",
                "media_mode": "mixed",
            }
        }
    )

    sheet = store.get_sheet("sheet-1")
    assert sheet["media_mode"] == "mixed"
    assert sheet["checkpoint_row"] == 1
    assert sheet["scan_status"] == "idle"
    assert store.get_resource("resource-1")["status"] == "removed"


def test_clear_all_removes_database_records(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.upsert_offline_playback(
        {
            "resource_id": "resource-1",
            "source_hash": "hash-1",
            "task_hash": "hash-1",
            "directory_id": "100",
            "owned_file_id": "200",
            "pick_code": "pick-code",
            "file_name": "movie.iso",
            "file_size": 1024,
            "state": "ready",
            "last_access_at": "2026-09-05T00:00:00+00:00",
            "expires_at": "2026-09-06T00:00:00+00:00",
        }
    )
    assert store.get_offline_playback("resource-1")["pick_code"] == "pick-code"

    store.clear_all()

    assert store.list_offline_playbacks() == []

    assert store.list_sheets() == []
    assert store.get_resource("resource-1") is None
    assert store.status_snapshot()["total_resources"] == 0


def test_local_search_defaults_to_ready_resources(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    assert store.search_resources("测试电影") == []

    store.update_resource_status(
        "resource-1",
        "ready",
        strm_path="/media/电影合集/测试电影/测试电影.strm",
    )

    results = store.search_resources("测试")
    assert [item["resource_id"] for item in results] == ["resource-1"]


def test_local_search_can_show_only_resources_without_strm(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)

    pending = store.search_resources(
        "测试",
        ready_only=False,
        unbuilt_only=True,
    )
    assert [item["resource_id"] for item in pending] == ["resource-1"]

    store.update_resource_status(
        "resource-1",
        "ready",
        strm_status="ready",
        scrape_status="ready",
        strm_path="/media/电影合集/测试电影/测试电影.strm",
    )
    assert store.search_resources(
        "测试",
        ready_only=False,
        unbuilt_only=True,
    ) == []


def test_local_search_supports_moviepilot_imdb_lookup(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "ready",
        strm_status="ready",
        tmdb_id="129",
        imdb_id="tt0245429",
    )

    by_imdb = store.search_resources("tt0245429", imdb_id="tt0245429")
    assert [item["resource_id"] for item in by_imdb] == ["resource-1"]

    by_tmdb_mapping = store.search_resources(
        "tt0245429",
        imdb_id="tt-does-not-exist",
        tmdb_ids=["129"],
    )
    assert [item["resource_id"] for item in by_tmdb_mapping] == ["resource-1"]


def test_find_metadata_source_matches_media_identity(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "ready",
        strm_path="/media/电影合集/测试电影/测试电影.strm",
        media_id="movie-1",
        tmdb_id="123",
        scrape_status="ready",
    )

    source = store.find_metadata_source(
        media_id="movie-1",
        tmdb_id="123",
        media_type="电影",
        exclude_resource_id="other-resource",
    )

    assert source["resource_id"] == "resource-1"
    assert source["strm_path"].endswith("测试电影.strm")


def test_find_metadata_source_does_not_match_title_and_year_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "ready",
        strm_path="/media/电影合集/测试电影/测试电影.strm",
        scrape_status="ready",
    )

    assert (
        store.find_metadata_source(
            media_type="电影",
            title="测试电影",
            year="2024",
            exclude_resource_id="other-resource",
        )
        is None
    )


def test_migration_paths_can_be_listed_and_updated_atomically(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "ready",
        strm_path="/media/电影合集/测试电影/测试电影.strm",
    )
    store.replace_resource_files(
        "resource-1",
        [
            {
                "file_id": "file-1",
                "file_name": "测试电影.mkv",
                "file_path": "/测试电影.mkv",
                "strm_path": "/media/电影合集/测试电影/测试电影.strm",
            }
        ],
    )

    resources = store.list_migration_resources()
    assert [item["resource_id"] for item in resources] == ["resource-1"]
    store.update_resource_paths(
        "resource-1",
        "/media/电影合集/电影大全/测试电影/测试电影.strm",
        {
            "file-1": "/media/电影合集/电影大全/测试电影/测试电影.strm",
        },
    )
    assert store.get_resource("resource-1")["strm_path"].endswith(
        "电影大全/测试电影/测试电影.strm"
    )
    assert store.get_resource_file("resource-1", "file-1")["strm_path"].endswith(
        "电影大全/测试电影/测试电影.strm"
    )


def test_known_v2_signature_errors_can_be_requeued_automatically(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "build_error",
        "MediaChain.recognize_by_meta() got an unexpected keyword argument 'mtype'",
    )

    assert store.retry_errors_containing("unexpected keyword argument 'mtype'") == 1
    resource = store.get_resource("resource-1")
    assert resource["status"] == "pending"
    assert resource["last_error"] is None


def test_build_progress_is_visible_and_all_failures_can_be_requeued(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "processing",
        strm_status="ready",
        scrape_status="scraping",
        strm_path="/media/movie.strm",
    )

    snapshot = store.status_snapshot()
    assert snapshot["strm_counts"] == {"ready": 1}
    assert snapshot["scrape_counts"] == {"scraping": 1}
    assert snapshot["current_resources"][0]["title"] == "测试电影"

    store.update_resource_status(
        "resource-1",
        "metadata_error",
        "TMDB unavailable",
        strm_status="ready",
        scrape_status="failed",
    )
    assert store.list_retryable_resource_ids() == ["resource-1"]
    assert store.retry_all_failed_resources() == 1
    resource = store.get_resource("resource-1")
    assert resource["status"] == "pending"
    assert resource["strm_status"] == "pending"
    assert resource["scrape_status"] == "pending"
    assert resource["last_error"] is None

    store.update_resource_status(
        "resource-1",
        "invalid_share",
        "115 分享访问码错误",
        strm_status="failed",
        scrape_status="blocked",
    )
    assert store.retry_all_failed_resources() == 0
    assert store.retry_resources(["resource-1"]) == 0
    assert store.get_resource("resource-1")["status"] == "invalid_share"


def test_unrecognized_strm_can_be_requeued_for_future_recognition(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [_resource()], 99)
    store.update_resource_status(
        "resource-1",
        "ready",
        "MoviePilot 未识别到媒体；已仅生成 STRM",
        strm_status="ready",
        scrape_status="unrecognized",
        strm_path="/media/movie.strm",
    )

    assert store.list_retryable_resource_ids() == ["resource-1"]
    candidates = store.list_build_candidates(10, retry_failed=True)
    assert [item["resource_id"] for item in candidates] == ["resource-1"]
    assert store.retry_all_failed_resources() == 1
    resource = store.get_resource("resource-1")
    assert resource["status"] == "pending"
    assert resource["strm_status"] == "pending"
    assert resource["scrape_status"] == "pending"


def test_build_candidates_can_be_limited_to_enabled_sheet_ids(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.upsert_sheets(
        [
            {
                "sheet_id": "sheet-2",
                "title": "已取消勾选",
                "row_count": 100,
                "column_count": 6,
                "used_row_count": 100,
                "used_column_count": 6,
            }
        ]
    )
    store.configure_sheets(
        {
            "sheet-2": {
                "enabled": False,
                "group_name": "已取消勾选",
                "media_mode": "movie",
            }
        }
    )
    first_checkpoint = store.begin_sheet_scan("sheet-1")
    store.save_page(
        "sheet-1", first_checkpoint["scan_id"], 101, {}, [_resource()], 99
    )
    second = dict(_resource())
    second["resource_id"] = "resource-2"
    second["row_hash"] = "hash-2"
    second["share_url"] = "https://115.com/s/second"
    checkpoint = store.begin_sheet_scan("sheet-2")
    store.save_page("sheet-2", checkpoint["scan_id"], 101, {}, [second], 99)

    assert [item["resource_id"] for item in store.list_build_candidates(10)] == [
        "resource-1",
        "resource-2",
    ]
    assert [
        item["resource_id"]
        for item in store.list_build_candidates(10, sheet_ids=["sheet-1"])
    ] == ["resource-1"]
    assert store.list_build_candidates(10, sheet_ids=[]) == []


def test_search_save_overrides_survive_incremental_sheet_sync(tmp_path: Path) -> None:
    store = _store(tmp_path)
    checkpoint = store.begin_sheet_scan("sheet-1")
    resource = _resource()
    store.save_page("sheet-1", checkpoint["scan_id"], 101, {}, [resource], 99)

    assert store.configure_resource_for_save("resource-1", "我的收藏", "tv")
    configured = store.get_resource("resource-1")
    assert configured["save_group_name"] == "我的收藏"
    assert configured["save_media_mode"] == "tv"

    store.save_page("sheet-1", checkpoint["scan_id"], 201, {}, [resource], 99)
    configured = store.get_resource("resource-1")
    assert configured["save_group_name"] == "我的收藏"
    assert configured["save_media_mode"] == "tv"


def test_same_page_and_cross_page_ratings_never_requeue_or_drop_playback(tmp_path):
    store = _store(tmp_path)
    sid = "sheet-1"
    rid = "resource-1"
    scan = store.begin_sheet_scan(sid)["scan_id"]
    store.save_page(sid, scan, 3, {}, [_resource()], 1)
    store.complete_sheet_scan(sid, scan)
    store.update_resource_status(
        rid, "ready", strm_path="/library/demo.strm",
        strm_status="ready", scrape_status="ready", resolved_file_id="1",
    )
    store.replace_resource_files(rid, [{"file_id": "1", "file_name": "demo.mkv"}])
    first = store.get_resource_file(rid, "1")
    for index in range(3):
        scan = store.begin_sheet_scan(sid)["scan_id"]
        lower = dict(_resource("low"), rating="7.5")
        final = dict(_resource(f"new-{index}"), row_number=4, rating=f"8.{index}")
        store.save_page(sid, scan, 4, {}, [_resource(), lower], 2)
        assert store.get_resource(rid)["rating"] == "7.5"
        assert store.get_resource_file(rid, "1") == first
        store.save_page(sid, scan, 5, {}, [final], 1)
        store.complete_sheet_scan(sid, scan)
        row = store.get_resource(rid)
        assert row["rating"] == final["rating"] and row["row_hash"] == final["row_hash"]
        assert row["status"] == row["strm_status"] == row["scrape_status"] == "ready"
        assert row["strm_path"] == "/library/demo.strm" and row["resolved_file_id"] == "1"
        assert store.get_resource_file(rid, "1") == first
        assert store.list_build_candidates(10, sheet_ids=[sid]) == []

    scan = store.begin_sheet_scan(sid)["scan_id"]
    store.save_page(sid, scan, 3, {}, [dict(final, year="2025")], 1)
    assert store.get_resource(rid)["status"] == "pending"


def test_file_batch_is_atomic_and_only_touches_changed_episodes(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import sqlite3
    import pytest

    store = _store(tmp_path)
    scan = store.begin_sheet_scan("sheet-1")["scan_id"]
    store.save_page("sheet-1", scan, 3, {}, [_resource()], 1)
    rid = "resource-1"
    files = [
        {"file_id": str(i), "file_name": f"S01E{i:02}.mkv", "episode": i, "season": 1}
        for i in range(1, 25)
    ]
    connect = store.connection
    batches = []

    @contextmanager
    def observed():
        with connect() as connection:
            yield connection
            batches.append(connection.total_changes)

    monkeypatch.setattr(store, "connection", observed)
    store.replace_resource_files(rid, files)
    store.replace_resource_files(rid, list(reversed(files)))
    delta = [dict(files[0], file_size=512), *files[1:23], dict(files[23], file_id="25")]
    store.replace_resource_files(rid, delta)
    assert batches == [24, 0, 3]
    assert store.get_resource_file(rid, "1")["file_size"] == 512
    assert store.get_resource_file(rid, "24") is None
    before = store.list_resource_files(rid)
    with pytest.raises(sqlite3.IntegrityError):
        store.replace_resource_files(rid, [files[0], dict(files[1], file_name=None)])
    assert store.list_resource_files(rid) == before
    with pytest.raises(ValueError, match="冲突"):
        store.replace_resource_files(rid, [files[0], delta[0]])
    assert store.list_resource_files(rid) == before


def test_stale_or_repeated_checkpoint_rolls_back_page(tmp_path):
    import pytest

    store = _store(tmp_path)
    scan = store.begin_sheet_scan("sheet-1")["scan_id"]
    store.save_page("sheet-1", scan, 3, {}, [_resource()], 1)
    for bad_scan, next_row in [(scan, 3), (scan, 2), ("obsolete", 10)]:
        with pytest.raises(ValueError, match="回滚"):
            store.save_page("sheet-1", bad_scan, next_row, {}, [dict(_resource(), year="1995")], 1)
        assert store.get_resource("resource-1")["year"] == "2024"
        assert store.get_sheet("sheet-1")["checkpoint_row"] == 3
