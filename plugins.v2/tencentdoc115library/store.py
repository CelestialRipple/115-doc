import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Dict, Generator, List, Optional, Sequence, Tuple
from uuid import uuid4

SCHEMA_VERSION = 13


def utc_now() -> str:
    """返回可排序的 UTC 时间文本"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CatalogStore:
    """
    腾讯文档媒体目录的插件私有 SQLite 存储

    每个表格分页在一个事务内同时提交资源和检查点，确保进程中断后最多重做一页
    """

    def __init__(self, database_path: Path):
        """
        初始化目录存储

        :param database_path (Path): SQLite 数据库路径
        """
        self._database_path = database_path
        self._lock = RLock()
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def connection(self) -> Generator[sqlite3.Connection, None, None]:
        """
        创建开启外键约束的短连接

        :yields Generator: SQLite 连接
        """
        connection = sqlite3.connect(
            self._database_path,
            timeout=30,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self.connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS sheet_state (
                    sheet_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_title TEXT,
                    document_title TEXT,
                    file_id TEXT,
                    remote_sheet_id TEXT,
                    source_kind TEXT NOT NULL DEFAULT 'worksheet',
                    mcp_file_id TEXT,
                    view_id TEXT,
                    row_count INTEGER NOT NULL DEFAULT 0,
                    column_count INTEGER NOT NULL DEFAULT 0,
                    used_row_count INTEGER NOT NULL DEFAULT 0,
                    used_column_count INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    group_name TEXT NOT NULL DEFAULT '',
                    media_mode TEXT NOT NULL DEFAULT 'movie',
                    checkpoint_row INTEGER NOT NULL DEFAULT 1,
                    scan_id TEXT,
                    scan_status TEXT NOT NULL DEFAULT 'idle',
                    header_json TEXT NOT NULL DEFAULT '{}',
                    processed_rows INTEGER NOT NULL DEFAULT 0,
                    last_sync_at TEXT,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS resource (
                    resource_id TEXT PRIMARY KEY,
                    sheet_id TEXT NOT NULL,
                    row_number INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    version TEXT,
                    share_url TEXT NOT NULL,
                    media_type TEXT,
                    detected_media_type TEXT,
                    rating TEXT,
                    year TEXT,
                    group_name TEXT NOT NULL,
                    detected_group_name TEXT,
                    save_group_name TEXT,
                    save_media_mode TEXT,
                    row_hash TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    strm_status TEXT NOT NULL DEFAULT 'pending',
                    scrape_status TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT,
                    media_source TEXT,
                    media_id TEXT,
                    tmdb_id TEXT,
                    imdb_id TEXT,
                    strm_path TEXT,
                    resolved_file_id TEXT,
                    resolved_file_name TEXT,
                    resolved_at TEXT,
                    last_seen_scan TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(sheet_id) REFERENCES sheet_state(sheet_id)
                );

                CREATE INDEX IF NOT EXISTS idx_resource_sheet
                    ON resource(sheet_id, row_number);
                CREATE INDEX IF NOT EXISTS idx_resource_status
                    ON resource(status, updated_at);
                CREATE INDEX IF NOT EXISTS idx_resource_title
                    ON resource(title, year);

                CREATE TABLE IF NOT EXISTS resource_file (
                    resource_id TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_path TEXT,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    season INTEGER,
                    episode INTEGER,
                    strm_path TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(resource_id, file_id),
                    FOREIGN KEY(resource_id) REFERENCES resource(resource_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS sync_run (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_sheet TEXT,
                    current_row INTEGER,
                    processed_pages INTEGER NOT NULL DEFAULT 0,
                    processed_rows INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    last_error TEXT
                );

                CREATE TABLE IF NOT EXISTS direct_download_task (
                    task_id TEXT PRIMARY KEY,
                    resource_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    download_dir TEXT NOT NULL,
                    episodes_json TEXT NOT NULL DEFAULT '[]',
                    content_path TEXT,
                    state TEXT NOT NULL DEFAULT 'queued',
                    total_size INTEGER NOT NULL DEFAULT 0,
                    downloaded_size INTEGER NOT NULL DEFAULT 0,
                    speed INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    organized INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(resource_id) REFERENCES resource(resource_id)
                );

                CREATE INDEX IF NOT EXISTS idx_direct_download_state
                    ON direct_download_task(state, organized, updated_at);

                CREATE TABLE IF NOT EXISTS offline_playback (
                    resource_id TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL,
                    task_hash TEXT,
                    directory_id TEXT,
                    owned_file_id TEXT,
                    pick_code TEXT,
                    file_name TEXT,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'pending',
                    last_access_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(resource_id) REFERENCES resource(resource_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_offline_playback_expiry
                    ON offline_playback(state, expires_at);

                """)
            # 0.9.4 移除了播放前转存功能；升级旧数据库时一并删除其
            # 私有记录表，避免遗留的转存状态继续占用空间或出现在备份中。
            connection.execute("DROP TABLE IF EXISTS playback_transfer")
            download_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(direct_download_task)"
                ).fetchall()
            }
            if "episodes_json" not in download_columns:
                connection.execute(
                    "ALTER TABLE direct_download_task "
                    "ADD COLUMN episodes_json TEXT NOT NULL DEFAULT '[]'"
                )
            sheet_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(sheet_state)"
                ).fetchall()
            }
            for column_name in (
                "source_title",
                "document_title",
                "file_id",
                "remote_sheet_id",
                "mcp_file_id",
                "view_id",
            ):
                if column_name not in sheet_columns:
                    connection.execute(
                        f"ALTER TABLE sheet_state ADD COLUMN {column_name} TEXT"
                    )
            if "source_kind" not in sheet_columns:
                connection.execute(
                    "ALTER TABLE sheet_state ADD COLUMN source_kind "
                    "TEXT NOT NULL DEFAULT 'worksheet'"
                )
            if "media_mode" not in sheet_columns:
                connection.execute(
                    "ALTER TABLE sheet_state ADD COLUMN media_mode "
                    "TEXT NOT NULL DEFAULT 'movie'"
                )
            resource_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(resource)").fetchall()
            }
            if "strm_status" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN strm_status "
                    "TEXT NOT NULL DEFAULT 'pending'"
                )
            if "scrape_status" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN scrape_status "
                    "TEXT NOT NULL DEFAULT 'pending'"
                )
            if "detected_media_type" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN detected_media_type TEXT"
                )
            if "detected_group_name" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN detected_group_name TEXT"
                )
            if "save_group_name" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN save_group_name TEXT"
                )
            if "save_media_mode" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN save_media_mode TEXT"
                )
            if "imdb_id" not in resource_columns:
                connection.execute(
                    "ALTER TABLE resource ADD COLUMN imdb_id TEXT"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_resource_imdb ON resource(imdb_id)"
            )
            connection.execute("""
                UPDATE resource
                SET strm_status = CASE
                        WHEN status = 'ready' OR strm_path IS NOT NULL THEN 'ready'
                        WHEN status IN ('invalid_share', 'share_error', 'build_error') THEN 'failed'
                        ELSE strm_status
                    END,
                    scrape_status = CASE
                        WHEN status = 'ready' THEN 'ready'
                        WHEN status = 'metadata_error' THEN 'failed'
                        WHEN status IN ('invalid_share', 'share_error', 'build_error') THEN 'blocked'
                        ELSE scrape_status
                    END
                WHERE strm_status = 'pending' AND scrape_status = 'pending'
                """)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.execute(
                "UPDATE sync_run SET status = 'interrupted', finished_at = ? "
                "WHERE status = 'running'",
                (utc_now(),),
            )
            connection.execute(
                "UPDATE sheet_state SET scan_status = 'paused' "
                "WHERE scan_status = 'running'"
            )
            connection.execute(
                "UPDATE direct_download_task SET state = 'paused', "
                "last_error = 'MoviePilot 重启，可重新点击下载以断点续传', "
                "updated_at = ? WHERE state IN ('queued', 'downloading')",
                (utc_now(),),
            )
            connection.execute(
                "UPDATE resource SET status = 'pending', "
                "strm_status = 'pending', scrape_status = 'pending', "
                "last_error = 'MoviePilot 重启，已恢复到待生成队列', updated_at = ? "
                "WHERE status = 'processing'",
                (utc_now(),),
            )
            connection.execute(
                """
                UPDATE resource
                SET status = 'invalid_share', updated_at = ?
                WHERE status = 'share_error'
                  AND (
                    last_error LIKE '%访问码错误%'
                    OR last_error LIKE '%密码错误%'
                    OR last_error LIKE '%分享已失效%'
                    OR last_error LIKE '%分享无效%'
                    OR last_error LIKE '%无法从资源链接中识别%'
                    OR last_error LIKE '%未发现可播放视频%'
                  )
                """,
                (utc_now(),),
            )

    def upsert_sheets(self, sheets: List[Dict[str, Any]]) -> None:
        """
        保存腾讯文档返回的工作表信息

        :param sheets (List): 工作表信息列表
        """
        now = utc_now()
        with self._lock, self.connection() as connection:
            for sheet in sheets:
                connection.execute(
                    """
                    INSERT INTO sheet_state (
                        sheet_id, title, source_title, document_title,
                        file_id, remote_sheet_id, source_kind, mcp_file_id,
                        view_id, row_count, column_count, used_row_count,
                        used_column_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sheet_id) DO UPDATE SET
                        title = excluded.title,
                        source_title = excluded.source_title,
                        document_title = excluded.document_title,
                        file_id = excluded.file_id,
                        remote_sheet_id = excluded.remote_sheet_id,
                        source_kind = excluded.source_kind,
                        mcp_file_id = excluded.mcp_file_id,
                        view_id = excluded.view_id,
                        row_count = CASE WHEN excluded.row_count > 0
                            THEN excluded.row_count ELSE sheet_state.row_count END,
                        column_count = CASE WHEN excluded.column_count > 0
                            THEN excluded.column_count ELSE sheet_state.column_count END,
                        used_row_count = CASE WHEN excluded.used_row_count > 0
                            THEN excluded.used_row_count ELSE sheet_state.used_row_count END,
                        used_column_count = CASE WHEN excluded.used_column_count > 0
                            THEN excluded.used_column_count ELSE sheet_state.used_column_count END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        sheet["sheet_id"],
                        sheet["title"],
                        sheet.get("source_title") or sheet["title"],
                        sheet.get("document_title"),
                        sheet.get("file_id"),
                        sheet.get("remote_sheet_id") or sheet["sheet_id"],
                        sheet.get("source_kind") or "worksheet",
                        sheet.get("mcp_file_id"),
                        sheet.get("view_id"),
                        int(sheet.get("row_count") or 0),
                        int(sheet.get("column_count") or 0),
                        int(sheet.get("used_row_count") or 0),
                        int(sheet.get("used_column_count") or 0),
                        now,
                    ),
                )

    def update_sheet_dimensions(
        self,
        sheet_id: str,
        row_count: int,
        column_count: int,
    ) -> None:
        """智能表首次分页后保存服务端返回的总行数和字段数。"""
        with self._lock, self.connection() as connection:
            connection.execute(
                "UPDATE sheet_state SET row_count = ?, used_row_count = ?, "
                "column_count = ?, used_column_count = ?, updated_at = ? "
                "WHERE sheet_id = ?",
                (
                    max(int(row_count or 0), 0),
                    max(int(row_count or 0), 0),
                    max(int(column_count or 0), 0),
                    max(int(column_count or 0), 0),
                    utc_now(),
                    sheet_id,
                ),
            )

    def disable_missing_sheets(self, present_sheet_ids: set[str]) -> None:
        """停用已不在当前文档配置中的工作表，但保留其资源和历史。"""
        if not present_sheet_ids:
            return
        placeholders = ",".join("?" for _ in present_sheet_ids)
        with self._lock, self.connection() as connection:
            connection.execute(
                f"UPDATE sheet_state SET enabled = 0, updated_at = ? "
                f"WHERE sheet_id NOT IN ({placeholders})",
                (utc_now(), *sorted(present_sheet_ids)),
            )

    def configure_sheets(self, mappings: Dict[str, Dict[str, Any]]) -> None:
        """
        更新工作表启用状态、输出分组和媒体类型模式

        :param mappings (Dict): 以工作表 ID 为键的配置映射
        """
        with self._lock, self.connection() as connection:
            for sheet_id, mapping in mappings.items():
                # Manual groups are append-only imports, never remote sheet snapshots.
                if str(sheet_id).startswith("manual:"):
                    continue
                group_name = str(mapping.get("group_name") or "").strip()
                current = connection.execute(
                    "SELECT group_name, media_mode FROM sheet_state "
                    "WHERE sheet_id = ?",
                    (sheet_id,),
                ).fetchone()
                requested_mode = str(mapping.get("media_mode") or "").strip().lower()
                media_mode = (
                    requested_mode
                    if requested_mode in {"movie", "tv", "mixed"}
                    else str(current["media_mode"] if current else "movie")
                )
                connection.execute(
                    "UPDATE sheet_state SET enabled = ?, group_name = ?, "
                    "media_mode = ?, updated_at = ? "
                    "WHERE sheet_id = ?",
                    (
                        1 if mapping.get("enabled") else 0,
                        group_name,
                        media_mode,
                        utc_now(),
                        sheet_id,
                    ),
                )
                group_changed = bool(
                    current and current["group_name"] != group_name
                )
                mode_changed = bool(
                    current and current["media_mode"] != media_mode
                )
                if group_changed and not mode_changed:
                    tv_group = (
                        group_name
                        if group_name.endswith("-剧集")
                        else f"{group_name}-剧集"
                    )
                    connection.execute(
                        "UPDATE resource SET group_name = CASE "
                        "WHEN ? = 'mixed' AND (media_type LIKE '%剧集%' "
                        "OR LOWER(media_type) LIKE '%tv%' OR media_type LIKE '%番剧%') "
                        "THEN ? ELSE ? END, detected_group_name = NULL, "
                        "status = 'pending', "
                        "strm_status = 'pending', scrape_status = 'pending', "
                        "strm_path = NULL, last_error = NULL, updated_at = ? "
                        "WHERE sheet_id = ? AND status <> 'removed'",
                        (media_mode, tv_group, group_name, utc_now(), sheet_id),
                    )
                if mode_changed:
                    connection.execute(
                        "UPDATE sheet_state SET checkpoint_row = 1, scan_id = NULL, "
                        "scan_status = 'idle', header_json = '{}', processed_rows = 0, "
                        "last_error = NULL, updated_at = ? WHERE sheet_id = ?",
                        (utc_now(), sheet_id),
                    )
                    connection.execute(
                        "UPDATE resource SET status = 'removed', strm_status = 'pending', "
                        "scrape_status = 'pending', strm_path = NULL, last_error = NULL, "
                        "updated_at = ? WHERE sheet_id = ?",
                        (utc_now(), sheet_id),
                    )

    def clear_all(self) -> None:
        """清空全部工作表、资源、下载任务和同步历史记录"""
        with self._lock, self.connection() as connection:
            connection.execute("DELETE FROM direct_download_task")
            connection.execute("DELETE FROM offline_playback")
            connection.execute("DELETE FROM resource_file")
            connection.execute("DELETE FROM resource")
            connection.execute("DELETE FROM sheet_state")
            connection.execute("DELETE FROM sync_run")
        with self._lock, self.connection() as connection:
            connection.execute("VACUUM")

    def get_offline_playback(self, resource_id: str) -> Optional[Dict[str, Any]]:
        """查询磁力或ED2K资源的115离线缓存记录。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM offline_playback WHERE resource_id = ?",
                (resource_id,),
            ).fetchone()
        return dict(row) if row else None

    def upsert_offline_playback(self, record: Dict[str, Any]) -> None:
        """保存115离线任务、个人文件和缓存租约。"""
        now = utc_now()
        with self._lock, self.connection() as connection:
            connection.execute(
                """
                INSERT INTO offline_playback (
                    resource_id, source_hash, task_hash, directory_id,
                    owned_file_id, pick_code, file_name, file_size, state,
                    last_access_at, expires_at, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(resource_id) DO UPDATE SET
                    source_hash = excluded.source_hash,
                    task_hash = excluded.task_hash,
                    directory_id = excluded.directory_id,
                    owned_file_id = excluded.owned_file_id,
                    pick_code = excluded.pick_code,
                    file_name = excluded.file_name,
                    file_size = excluded.file_size,
                    state = excluded.state,
                    last_access_at = excluded.last_access_at,
                    expires_at = excluded.expires_at,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    record["resource_id"],
                    record["source_hash"],
                    record.get("task_hash"),
                    record.get("directory_id"),
                    record.get("owned_file_id"),
                    record.get("pick_code"),
                    record.get("file_name"),
                    int(record.get("file_size") or 0),
                    record.get("state") or "pending",
                    record.get("last_access_at") or now,
                    record["expires_at"],
                    record.get("last_error"),
                    now,
                    now,
                ),
            )

    def touch_offline_playback(
        self,
        resource_id: str,
        expires_at: str,
    ) -> None:
        """续租一次离线缓存，防止播放期间被定时清理。"""
        now = utc_now()
        with self._lock, self.connection() as connection:
            connection.execute(
                "UPDATE offline_playback SET last_access_at = ?, expires_at = ?, "
                "updated_at = ? WHERE resource_id = ?",
                (now, expires_at, now, resource_id),
            )

    def list_offline_playbacks(
        self,
        expired_before: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """列出全部或已经到期的115离线缓存。"""
        query = "SELECT * FROM offline_playback"
        parameters: Tuple[Any, ...] = ()
        if expired_before:
            query += " WHERE expires_at <= ?"
            parameters = (expired_before,)
        query += " ORDER BY expires_at"
        with self.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def delete_offline_playback(self, resource_id: str) -> None:
        """删除一条离线缓存记录，不直接操作115文件。"""
        with self._lock, self.connection() as connection:
            connection.execute(
                "DELETE FROM offline_playback WHERE resource_id = ?",
                (resource_id,),
            )

    def offline_playback_snapshot(self) -> Dict[str, Any]:
        """汇总磁力和ED2K离线任务状态与占用。"""
        with self.connection() as connection:
            states = {
                row["state"]: int(row["count"])
                for row in connection.execute(
                    "SELECT state, COUNT(*) AS count FROM offline_playback "
                    "GROUP BY state"
                ).fetchall()
            }
            row = connection.execute(
                "SELECT COALESCE(SUM(file_size), 0) AS total_size, "
                "MIN(expires_at) AS next_expiry FROM offline_playback"
            ).fetchone()
        return {
            "total": sum(states.values()),
            "states": states,
            "total_size": int(row["total_size"] or 0),
            "next_expiry": row["next_expiry"],
        }

    def list_sheets(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        """
        查询工作表状态

        :param enabled_only (bool): 是否只返回已启用工作表

        :return List: 工作表状态列表
        """
        query = "SELECT * FROM sheet_state"
        parameters: Tuple[Any, ...] = ()
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY COALESCE(document_title, ''), title"
        with self.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def get_sheet(self, sheet_id: str) -> Optional[Dict[str, Any]]:
        """
        查询单个工作表状态

        :param sheet_id (str): 工作表 ID

        :return Dict: 工作表状态，不存在时返回 None
        """
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM sheet_state WHERE sheet_id = ?",
                (sheet_id,),
            ).fetchone()
        return dict(row) if row else None

    def upsert_manual_resource(
        self,
        *,
        sheet_id: str,
        resource_id: str,
        title: str,
        year: str,
        share_url: str,
        media_type: str,
        group_name: str,
        media_mode: str,
        status: str,
        error: Optional[str] = None,
    ) -> bool:
        """保存一条手动资源，返回它是否需要重新进入构建队列。"""
        now = utc_now()
        identity = "\n".join(
            (title, year, share_url, media_type, group_name, media_mode)
        )
        row_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        with self._lock, self.connection() as connection:
            connection.execute(
                """
                INSERT INTO sheet_state (
                    sheet_id, title, source_title, document_title,
                    remote_sheet_id, enabled, group_name, media_mode,
                    scan_status, updated_at
                ) VALUES (?, ?, ?, '手动添加', ?, 0, ?, ?, 'idle', ?)
                ON CONFLICT(sheet_id) DO UPDATE SET
                    title = excluded.title,
                    source_title = excluded.source_title,
                    group_name = excluded.group_name,
                    media_mode = excluded.media_mode,
                    updated_at = excluded.updated_at
                """,
                (
                    sheet_id,
                    f"自定义资源（{group_name}）",
                    f"自定义资源（{group_name}）",
                    sheet_id,
                    group_name,
                    media_mode,
                    now,
                ),
            )
            existing = connection.execute(
                "SELECT row_hash, status FROM resource WHERE resource_id = ?",
                (resource_id,),
            ).fetchone()
            # A failed re-import must not discard an existing playable index,
            # its metadata, or its pending build. Report the attempt to the caller.
            if existing is not None and status != "pending":
                return False
            changed = bool(existing and existing["row_hash"] != row_hash)
            queued = status == "pending" and (
                existing is None
                or changed
                or existing["status"]
                not in {"ready", "pending", "processing"}
            )
            if existing is None:
                row = connection.execute(
                    "SELECT COALESCE(MAX(row_number), 0) + 1 AS next_row "
                    "FROM resource WHERE sheet_id = ?",
                    (sheet_id,),
                ).fetchone()
                row_number = int(row["next_row"] or 1)
                connection.execute(
                    """
                    INSERT INTO resource (
                        resource_id, sheet_id, row_number, title, version,
                        share_url, media_type, rating, year, group_name,
                        row_hash, status, strm_status, scrape_status,
                        last_error, last_seen_scan, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, '', ?, ?, '', ?, ?, ?, ?, ?, ?, ?,
                              'manual', ?, ?)
                    """,
                    (
                        resource_id,
                        sheet_id,
                        row_number,
                        title,
                        share_url,
                        media_type,
                        year,
                        group_name,
                        row_hash,
                        status,
                        "pending" if status == "pending" else "failed",
                        "pending" if status == "pending" else "blocked",
                        error,
                        now,
                        now,
                    ),
                )
            elif queued or status != "pending":
                connection.execute(
                    """
                    UPDATE resource
                    SET title = ?, share_url = ?, media_type = ?, year = ?,
                        group_name = ?, row_hash = ?, status = ?,
                        strm_status = ?, scrape_status = ?, last_error = ?,
                        strm_path = NULL, detected_media_type = NULL,
                        detected_group_name = NULL, resolved_file_id = NULL,
                        resolved_file_name = NULL, resolved_at = NULL,
                        last_seen_scan = 'manual', updated_at = ?
                    WHERE resource_id = ?
                    """,
                    (
                        title,
                        share_url,
                        media_type,
                        year,
                        group_name,
                        row_hash,
                        status,
                        "pending" if status == "pending" else "failed",
                        "pending" if status == "pending" else "blocked",
                        error,
                        now,
                        resource_id,
                    ),
                )
                connection.execute(
                    "DELETE FROM resource_file WHERE resource_id = ?",
                    (resource_id,),
                )
            return queued

    def reset_sheet_scan(self, sheet_id: str) -> None:
        """
        清除指定工作表的扫描检查点

        :param sheet_id (str): 工作表 ID
        """
        with self._lock, self.connection() as connection:
            connection.execute(
                """
                UPDATE sheet_state
                SET checkpoint_row = 1, scan_id = NULL, scan_status = 'idle',
                    header_json = '{}', processed_rows = 0, last_error = NULL,
                    updated_at = ?
                WHERE sheet_id = ?
                """,
                (utc_now(), sheet_id),
            )

    def begin_sheet_scan(self, sheet_id: str) -> Dict[str, Any]:
        """
        开始或恢复工作表扫描

        :param sheet_id (str): 工作表 ID

        :return Dict: 包含扫描 ID、起始行和表头映射的检查点
        """
        with self._lock, self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM sheet_state WHERE sheet_id = ?",
                (sheet_id,),
            ).fetchone()
            if not row:
                raise ValueError(f"工作表不存在：{sheet_id}")
            scan_id = row["scan_id"]
            if not scan_id or row["scan_status"] == "completed":
                scan_id = uuid4().hex
                checkpoint_row = 1
                header_json = "{}"
                processed_rows = 0
            else:
                checkpoint_row = max(int(row["checkpoint_row"] or 1), 1)
                header_json = row["header_json"] or "{}"
                processed_rows = int(row["processed_rows"] or 0)
            connection.execute(
                """
                UPDATE sheet_state
                SET scan_id = ?, checkpoint_row = ?, header_json = ?,
                    processed_rows = ?, scan_status = 'running',
                    last_error = NULL, updated_at = ?
                WHERE sheet_id = ?
                """,
                (
                    scan_id,
                    checkpoint_row,
                    header_json,
                    processed_rows,
                    utc_now(),
                    sheet_id,
                ),
            )
        return {
            "scan_id": scan_id,
            "checkpoint_row": checkpoint_row,
            "header_map": json.loads(header_json),
            "processed_rows": processed_rows,
        }

    def save_page(
        self,
        sheet_id: str,
        scan_id: str,
        next_row: int,
        header_map: Dict[str, int],
        resources: List[Dict[str, Any]],
        source_row_count: int,
    ) -> None:
        """
        原子保存一页资源和下一页检查点

        :param sheet_id (str): 工作表 ID
        :param scan_id (str): 当前扫描 ID
        :param next_row (int): 下一次读取的起始行
        :param header_map (Dict): 已识别的表头映射
        :param resources (List): 当前分页解析出的资源
        :param source_row_count (int): 当前分页包含的原始数据行数
        """
        now = utc_now()
        with self._lock, self.connection() as connection:
            # 同一页重复资源沿用最后一行。跨页评分更新也只改展示信息，
            # 不使用包含评分的 row_hash 判断 STRM 是否需要重建。
            unique = {r["resource_id"]: r for r in resources}
            for resource in unique.values():
                existing = connection.execute(
                    "SELECT title, version, share_url, media_type, year, group_name, "
                    "status FROM resource "
                    "WHERE resource_id = ?",
                    (resource["resource_id"],),
                ).fetchone()
                changed = bool(
                    existing
                    and (
                        existing["status"] == "removed"
                        or any(
                            (existing[key] or "") != (resource.get(key) or "")
                            for key in (
                                "title", "version", "share_url", "media_type",
                                "year", "group_name",
                            )
                        )
                    )
                )
                connection.execute(
                    """
                    INSERT INTO resource (
                        resource_id, sheet_id, row_number, title, version,
                        share_url, media_type, rating, year, group_name,
                        row_hash, status, last_seen_scan, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    ON CONFLICT(resource_id) DO UPDATE SET
                        sheet_id = excluded.sheet_id,
                        row_number = excluded.row_number,
                        title = excluded.title,
                        version = excluded.version,
                        share_url = excluded.share_url,
                        media_type = excluded.media_type,
                        rating = excluded.rating,
                        year = excluded.year,
                        group_name = excluded.group_name,
                        row_hash = excluded.row_hash,
                        status = CASE WHEN ? THEN 'pending' ELSE resource.status END,
                        strm_status = CASE WHEN ? THEN 'pending' ELSE resource.strm_status END,
                        scrape_status = CASE WHEN ? THEN 'pending' ELSE resource.scrape_status END,
                        last_error = CASE WHEN ? THEN NULL ELSE resource.last_error END,
                        strm_path = CASE WHEN ? THEN NULL ELSE resource.strm_path END,
                        detected_media_type = CASE WHEN ? THEN NULL ELSE resource.detected_media_type END,
                        detected_group_name = CASE WHEN ? THEN NULL ELSE resource.detected_group_name END,
                        resolved_file_id = CASE WHEN ? THEN NULL ELSE resource.resolved_file_id END,
                        resolved_file_name = CASE WHEN ? THEN NULL ELSE resource.resolved_file_name END,
                        resolved_at = CASE WHEN ? THEN NULL ELSE resource.resolved_at END,
                        last_seen_scan = excluded.last_seen_scan,
                        updated_at = excluded.updated_at
                    """,
                    (
                        resource["resource_id"],
                        sheet_id,
                        int(resource["row_number"]),
                        resource["title"],
                        resource.get("version"),
                        resource["share_url"],
                        resource.get("media_type"),
                        resource.get("rating"),
                        resource.get("year"),
                        resource["group_name"],
                        resource["row_hash"],
                        scan_id,
                        now,
                        now,
                        changed,
                        changed,
                        changed,
                        changed,
                        changed,
                        changed,
                        changed,
                        changed,
                        changed,
                        changed,
                    ),
                )
                if changed:
                    connection.execute(
                        "DELETE FROM resource_file WHERE resource_id = ?",
                        (resource["resource_id"],),
                    )
            advanced = connection.execute(
                """
                UPDATE sheet_state
                SET checkpoint_row = ?, header_json = ?,
                    processed_rows = processed_rows + ?, updated_at = ?
                WHERE sheet_id = ? AND scan_id = ? AND checkpoint_row < ?
                """,
                (
                    next_row,
                    json.dumps(header_map, ensure_ascii=False),
                    source_row_count,
                    now,
                    sheet_id,
                    scan_id,
                    next_row,
                ),
            )
            if advanced.rowcount != 1:
                raise ValueError("分页检查点未前进或扫描已失效，本页已回滚")

    def pause_sheet_scan(self, sheet_id: str, error: Optional[str] = None) -> None:
        """
        暂停工作表扫描并保留检查点

        :param sheet_id (str): 工作表 ID
        :param error (str): 暂停原因
        """
        with self._lock, self.connection() as connection:
            connection.execute(
                "UPDATE sheet_state SET scan_status = 'paused', last_error = ?, "
                "updated_at = ? WHERE sheet_id = ?",
                (error, utc_now(), sheet_id),
            )

    def complete_sheet_scan(self, sheet_id: str, scan_id: str) -> None:
        """
        完成一次扫描并把未出现的旧资源标记为已移除

        :param sheet_id (str): 工作表 ID
        :param scan_id (str): 当前扫描 ID
        """
        if str(sheet_id).startswith("manual:"):
            return
        now = utc_now()
        with self._lock, self.connection() as connection:
            connection.execute(
                """
                UPDATE resource SET status = 'removed', updated_at = ?
                WHERE sheet_id = ? AND last_seen_scan <> ? AND status <> 'removed'
                """,
                (now, sheet_id, scan_id),
            )
            connection.execute(
                """
                UPDATE sheet_state
                SET checkpoint_row = 1, scan_id = NULL, scan_status = 'completed',
                    header_json = '{}', processed_rows = 0,
                    last_sync_at = ?, last_error = NULL, updated_at = ?
                WHERE sheet_id = ? AND scan_id = ?
                """,
                (now, now, sheet_id, scan_id),
            )

    def create_sync_run(self, mode: str) -> str:
        """
        创建同步执行记录

        :param mode (str): 执行模式

        :return str: 执行记录 ID
        """
        run_id = uuid4().hex
        with self._lock, self.connection() as connection:
            connection.execute(
                "INSERT INTO sync_run (run_id, mode, status, started_at) "
                "VALUES (?, ?, 'running', ?)",
                (run_id, mode, utc_now()),
            )
        return run_id

    def update_sync_run(
        self,
        run_id: str,
        current_sheet: Optional[str],
        current_row: Optional[int],
        pages_delta: int = 0,
        rows_delta: int = 0,
    ) -> None:
        """
        更新同步执行进度

        :param run_id (str): 执行记录 ID
        :param current_sheet (str): 当前工作表
        :param current_row (int): 当前行号
        :param pages_delta (int): 新增分页数
        :param rows_delta (int): 新增行数
        """
        with self._lock, self.connection() as connection:
            connection.execute(
                """
                UPDATE sync_run
                SET current_sheet = ?, current_row = ?,
                    processed_pages = processed_pages + ?,
                    processed_rows = processed_rows + ?
                WHERE run_id = ?
                """,
                (
                    current_sheet,
                    current_row,
                    pages_delta,
                    rows_delta,
                    run_id,
                ),
            )

    def finish_sync_run(
        self,
        run_id: str,
        status: str,
        error: Optional[str] = None,
    ) -> None:
        """
        完成同步执行记录

        :param run_id (str): 执行记录 ID
        :param status (str): 最终状态
        :param error (str): 错误原因
        """
        with self._lock, self.connection() as connection:
            connection.execute(
                "UPDATE sync_run SET status = ?, finished_at = ?, last_error = ? "
                "WHERE run_id = ?",
                (status, utc_now(), error, run_id),
            )

    def list_build_candidates(
        self,
        limit: int,
        retry_failed: bool = False,
        resource_ids: Optional[List[str]] = None,
        sheet_ids: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        查询待生成 STRM 的资源

        :param limit (int): 最大返回数量
        :param retry_failed (bool): 是否包含失败资源
        :param sheet_ids (Sequence[str]): 只返回指定工作表的资源；传入空序列时不返回资源

        :return List: 待处理资源列表
        """
        statuses = ["pending"]
        if retry_failed:
            statuses.extend(["metadata_error", "share_error", "build_error"])
        placeholders = ",".join("?" for _ in statuses)
        parameters: List[Any] = list(statuses)
        status_clause = f"status IN ({placeholders})"
        if retry_failed:
            status_clause = (
                f"({status_clause} OR "
                "(status = 'ready' AND scrape_status = 'unrecognized'))"
            )
        resource_clause = ""
        if resource_ids is not None:
            normalized_ids = [str(item) for item in resource_ids if str(item)]
            if not normalized_ids:
                return []
            id_placeholders = ",".join("?" for _ in normalized_ids)
            resource_clause = f" AND resource_id IN ({id_placeholders})"
            parameters.extend(normalized_ids)
        sheet_clause = ""
        if sheet_ids is not None:
            normalized_sheet_ids = [
                str(item).strip() for item in sheet_ids if str(item).strip()
            ]
            if not normalized_sheet_ids:
                return []
            sheet_placeholders = ",".join("?" for _ in normalized_sheet_ids)
            sheet_clause = f" AND sheet_id IN ({sheet_placeholders})"
            parameters.extend(normalized_sheet_ids)
        query = (
            f"SELECT * FROM resource WHERE {status_clause}"
            f"{resource_clause}{sheet_clause} "
            "ORDER BY updated_at, sheet_id, row_number LIMIT ?"
        )
        parameters.append(int(limit))
        with self.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def search_resources(
        self,
        keyword: str,
        limit: int = 50,
        offset: int = 0,
        ready_only: bool = True,
        unbuilt_only: bool = False,
        imdb_id: str = "",
        tmdb_ids: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """从本地镜像目录搜索资源，不访问腾讯文档或 115。"""
        escaped = (
            str(keyword or "")
            .strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        if unbuilt_only:
            status_clause = (
                "AND strm_status <> 'ready' "
                "AND status NOT IN ('removed', 'invalid_share')"
            )
        elif ready_only:
            status_clause = "AND status = 'ready'"
        else:
            status_clause = (
                "AND status NOT IN ('removed', 'invalid_share')"
            )
        search_conditions = [
            "title LIKE ? ESCAPE '\\'",
            "year LIKE ? ESCAPE '\\'",
            "version LIKE ? ESCAPE '\\'",
        ]
        parameters: List[Any] = [pattern, pattern, pattern]
        normalized_imdb_id = str(imdb_id or "").strip()
        if normalized_imdb_id:
            search_conditions.append("imdb_id = ?")
            parameters.append(normalized_imdb_id)
        normalized_tmdb_ids = [
            str(value).strip() for value in (tmdb_ids or []) if str(value).strip()
        ]
        if normalized_tmdb_ids:
            placeholders = ",".join("?" for _ in normalized_tmdb_ids)
            search_conditions.append(f"tmdb_id IN ({placeholders})")
            parameters.extend(normalized_tmdb_ids)
        query = f"""
            SELECT * FROM resource
            WHERE ({' OR '.join(search_conditions)})
              {status_clause}
            ORDER BY CASE WHEN title = ? THEN 0 ELSE 1 END,
                     title, year, version
            LIMIT ? OFFSET ?
        """
        with self.connection() as connection:
            parameters.extend(
                [
                    str(keyword or "").strip(),
                    min(max(int(limit), 1), 100),
                    max(int(offset), 0),
                ]
            )
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def upsert_download_task(self, task: Dict[str, Any]) -> None:
        """创建或重新排队一个直链下载任务。"""
        now = utc_now()
        with self._lock, self.connection() as connection:
            connection.execute(
                """
                INSERT INTO direct_download_task (
                    task_id, resource_id, title, download_dir, episodes_json,
                    content_path,
                    state, total_size, downloaded_size, speed, last_error,
                    organized, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, 0, 0, NULL, 0, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    title = excluded.title,
                    download_dir = excluded.download_dir,
                    episodes_json = excluded.episodes_json,
                    content_path = excluded.content_path,
                    state = 'queued',
                    speed = 0,
                    last_error = NULL,
                    organized = 0,
                    updated_at = excluded.updated_at
                """,
                (
                    task["task_id"],
                    task["resource_id"],
                    task["title"],
                    task["download_dir"],
                    task.get("episodes_json") or "[]",
                    task.get("content_path"),
                    now,
                    now,
                ),
            )

    def update_download_task(self, task_id: str, **fields: Any) -> None:
        """更新直链下载任务的白名单状态字段。"""
        allowed = {
            "content_path",
            "state",
            "total_size",
            "downloaded_size",
            "speed",
            "last_error",
            "organized",
        }
        updates = ["updated_at = ?"]
        parameters: List[Any] = [utc_now()]
        for name, value in fields.items():
            if name not in allowed:
                continue
            updates.append(f"{name} = ?")
            parameters.append(value)
        parameters.append(task_id)
        with self._lock, self.connection() as connection:
            connection.execute(
                f"UPDATE direct_download_task SET {', '.join(updates)} "
                "WHERE task_id = ?",
                parameters,
            )

    def list_download_tasks(
        self,
        states: Optional[List[str]] = None,
        task_ids: Optional[List[str]] = None,
        include_organized: bool = False,
    ) -> List[Dict[str, Any]]:
        """查询直链下载任务。"""
        clauses = []
        parameters: List[Any] = []
        if states:
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            parameters.extend(states)
        if task_ids:
            placeholders = ",".join("?" for _ in task_ids)
            clauses.append(f"task_id IN ({placeholders})")
            parameters.extend(task_ids)
        if not include_organized:
            clauses.append("organized = 0")
        query = "SELECT * FROM direct_download_task"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated_at DESC"
        with self.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def delete_download_tasks(self, task_ids: List[str]) -> int:
        """删除指定直链下载任务记录，不删除已经下载的文件。"""
        if not task_ids:
            return 0
        placeholders = ",".join("?" for _ in task_ids)
        with self._lock, self.connection() as connection:
            cursor = connection.execute(
                f"DELETE FROM direct_download_task "
                f"WHERE task_id IN ({placeholders})",
                task_ids,
            )
        return int(cursor.rowcount)

    def get_resource(self, resource_id: str) -> Optional[Dict[str, Any]]:
        """
        查询单条媒体资源

        :param resource_id (str): 资源 ID

        :return Dict: 资源信息，不存在时返回 None
        """
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM resource WHERE resource_id = ?",
                (resource_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_playback_resource(self, resource_id: str) -> Optional[Dict[str, Any]]:
        """允许已搬表的旧 STRM 继续播放，但不重新激活已删除资源的构建状态。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM resource WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            if row is None:
                return None
            resource = dict(row)
            if resource["status"] != "removed":
                return resource
            if resource["strm_status"] != "ready" or not resource["strm_path"]:
                return None
            # 不按片名推测替代资源。保留旧 ID 及文件列表，只有当前目录中仍有
            # 完全相同的来源与版本时才接受旧入口；来源再次消失后自然失效。
            equivalent = connection.execute(
                """
                SELECT 1 FROM resource
                WHERE resource_id <> ? AND title = ? AND share_url = ?
                    AND COALESCE(version, '') = ? AND COALESCE(year, '') = ?
                    AND status NOT IN ('removed', 'invalid_share')
                LIMIT 1
                """,
                (
                    resource_id,
                    resource["title"],
                    resource["share_url"],
                    resource["version"] or "",
                    resource["year"] or "",
                ),
            ).fetchone()
        return resource if equivalent is not None else None

    def find_metadata_source(
        self,
        media_id: str = "",
        tmdb_id: str = "",
        media_type: str = "",
        title: str = "",
        year: str = "",
        exclude_resource_id: str = "",
        imdb_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """查找已刮削的同一媒体，供不同分享复用元数据目录。"""
        identity_conditions: List[str] = []
        parameters: List[Any] = []
        if str(tmdb_id or "").strip():
            identity_conditions.append("tmdb_id = ?")
            parameters.append(str(tmdb_id).strip())
        if str(media_id or "").strip():
            identity_conditions.append("media_id = ?")
            parameters.append(str(media_id).strip())
        if str(imdb_id or "").strip():
            identity_conditions.append("imdb_id = ?")
            parameters.append(str(imdb_id).strip())
        # 标题/年份只用于展示，不能作为跨资源元数据身份。否则同名电影
        # 或重拍版会错误复用另一条资源的 NFO 和图片。
        if not identity_conditions:
            return None
        conditions = [
            "status = 'ready'",
            "scrape_status = 'ready'",
            "strm_path IS NOT NULL",
            "(" + " OR ".join(identity_conditions) + ")",
        ]
        if str(media_type or "").strip():
            conditions.append(
                "COALESCE(NULLIF(detected_media_type, ''), media_type) = ?"
            )
            parameters.append(str(media_type).strip())
        if exclude_resource_id:
            conditions.append("resource_id <> ?")
            parameters.append(str(exclude_resource_id))
        query = (
            "SELECT resource_id, media_id, tmdb_id, imdb_id, media_type, strm_path "
            "FROM resource WHERE " + " AND ".join(conditions) + " "
            "ORDER BY updated_at ASC LIMIT 1"
        )
        with self.connection() as connection:
            row = connection.execute(query, parameters).fetchone()
        return dict(row) if row else None

    def update_resource_status(
        self,
        resource_id: str,
        status: str,
        error: Optional[str] = None,
        **fields: Any,
    ) -> None:
        """
        更新资源处理状态和白名单字段

        :param resource_id (str): 资源 ID
        :param status (str): 新状态
        :param error (str): 错误信息
        :param fields (Any): 允许同步更新的资源字段
        """
        allowed_fields = {
            "media_source",
            "media_id",
            "tmdb_id",
            "imdb_id",
            "strm_path",
            "resolved_file_id",
            "resolved_file_name",
            "resolved_at",
            "strm_status",
            "scrape_status",
            "detected_media_type",
            "detected_group_name",
        }
        updates = ["status = ?", "last_error = ?", "updated_at = ?"]
        parameters: List[Any] = [status, error, utc_now()]
        for name, value in fields.items():
            if name not in allowed_fields:
                continue
            updates.append(f"{name} = ?")
            parameters.append(value)
        parameters.append(resource_id)
        with self._lock, self.connection() as connection:
            connection.execute(
                f"UPDATE resource SET {', '.join(updates)} WHERE resource_id = ?",
                parameters,
            )

    def replace_resource_files(
        self,
        resource_id: str,
        files: List[Dict[str, Any]],
    ) -> None:
        """按整部影片/剧集比对文件，一个事务只提交新增、变化和消失的记录。"""
        desired = {}
        for item in files:
            file_id = item["file_id"]
            if file_id is None or not str(file_id):
                raise ValueError("分享文件缺少 ID")
            file_id = str(file_id)
            data = (
                item["file_name"], item.get("file_path"), int(item.get("file_size") or 0),
                item.get("season"), item.get("episode"), item.get("strm_path"),
            )
            if file_id in desired and desired[file_id] != data:
                raise ValueError("同一分享文件 ID 存在冲突，已保留原索引")
            desired[file_id] = data

        with self._lock, self.connection() as connection:
            connection.execute("BEGIN")
            current = {
                row[0]: tuple(row[1:])
                for row in connection.execute(
                    "SELECT file_id, file_name, file_path, file_size, season, episode, "
                    "strm_path FROM resource_file WHERE resource_id = ?",
                    (resource_id,),
                )
            }
            removed = current.keys() - desired.keys()
            now = utc_now()
            changes = [
                (resource_id, file_id, *data, now, now)
                for file_id, data in desired.items()
                if current.get(file_id) != data
            ]
            if removed:
                connection.executemany(
                    "DELETE FROM resource_file WHERE resource_id = ? AND file_id = ?",
                    ((resource_id, file_id) for file_id in removed),
                )
            if changes:
                connection.executemany(
                    """
                    INSERT INTO resource_file (
                        resource_id, file_id, file_name, file_path, file_size,
                        season, episode, strm_path, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(resource_id, file_id) DO UPDATE SET
                        file_name = excluded.file_name, file_path = excluded.file_path,
                        file_size = excluded.file_size, season = excluded.season,
                        episode = excluded.episode, strm_path = excluded.strm_path,
                        updated_at = excluded.updated_at
                    """,
                    changes,
                )

    def get_resource_file(
        self,
        resource_id: str,
        file_id: str,
    ) -> Optional[Dict[str, Any]]:
        """
        查询展开后的单个分享文件

        :param resource_id (str): 资源 ID
        :param file_id (str): 115 文件 ID

        :return Dict: 文件信息，不存在时返回 None
        """
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM resource_file WHERE resource_id = ? AND file_id = ?",
                (resource_id, file_id),
            ).fetchone()
        return dict(row) if row else None

    def list_resource_files(self, resource_id: str) -> List[Dict[str, Any]]:
        """查询某个剧集资源已经展开的全部视频文件。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM resource_file WHERE resource_id = ? "
                "ORDER BY season, episode, file_name",
                (resource_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_migration_resources(self) -> List[Dict[str, Any]]:
        """列出已有 STRM 路径的资源，供输出目录迁移使用。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM resource "
                "WHERE status <> 'removed' AND strm_path IS NOT NULL "
                "ORDER BY updated_at, sheet_id, row_number"
            ).fetchall()
        return [dict(row) for row in rows]

    def update_resource_paths(
        self,
        resource_id: str,
        strm_path: str,
        file_paths: Optional[Dict[str, str]] = None,
    ) -> None:
        """原子更新资源及其剧集文件的本地路径。"""
        now = utc_now()
        with self._lock, self.connection() as connection:
            connection.execute(
                "UPDATE resource SET strm_path = ?, updated_at = ? "
                "WHERE resource_id = ?",
                (str(strm_path), now, resource_id),
            )
            for file_id, path in (file_paths or {}).items():
                connection.execute(
                    "UPDATE resource_file SET strm_path = ?, updated_at = ? "
                    "WHERE resource_id = ? AND file_id = ?",
                    (str(path), now, resource_id, str(file_id)),
                )

    def retry_resources(self, resource_ids: List[str]) -> int:
        """
        把指定失败资源重新加入生成队列

        :param resource_ids (List): 资源 ID 列表

        :return int: 实际更新数量
        """
        resource_ids = [str(item) for item in resource_ids if str(item)]
        if not resource_ids:
            return 0
        placeholders = ",".join("?" for _ in resource_ids)
        with self._lock, self.connection() as connection:
            cursor = connection.execute(
                f"UPDATE resource SET status = 'pending', "
                f"strm_status = 'pending', scrape_status = 'pending', "
                f"last_error = NULL, "
                f"updated_at = ? WHERE resource_id IN ({placeholders}) "
                f"AND status <> 'invalid_share'",
                (utc_now(), *resource_ids),
            )
        return int(cursor.rowcount)

    def list_retryable_resource_ids(self) -> List[str]:
        """列出本轮应重试的失败资源，供后台任务固定处理范围。"""
        with self.connection() as connection:
            rows = connection.execute(
                """
                SELECT resource_id FROM resource
                WHERE status IN ('share_error', 'metadata_error', 'build_error')
                   OR (status = 'ready' AND scrape_status = 'unrecognized')
                ORDER BY updated_at, sheet_id, row_number
                """
            ).fetchall()
        return [str(row["resource_id"]) for row in rows]

    def configure_resource_for_save(
        self,
        resource_id: str,
        group_name: str,
        media_mode: str,
    ) -> bool:
        """保存搜索结果的用户目录及类型覆盖，并将资源加入构建队列。"""
        with self._lock, self.connection() as connection:
            cursor = connection.execute(
                """
                UPDATE resource
                SET save_group_name = ?, save_media_mode = ?,
                    detected_media_type = NULL, detected_group_name = NULL,
                    status = 'pending', strm_status = 'pending',
                    scrape_status = 'pending', last_error = NULL,
                    strm_path = NULL,
                    resolved_file_id = NULL, resolved_file_name = NULL,
                    resolved_at = NULL, updated_at = ?
                WHERE resource_id = ? AND status <> 'removed'
                  AND strm_status <> 'ready'
                """,
                (group_name, media_mode, utc_now(), resource_id),
            )
        return bool(cursor.rowcount)

    def retry_all_failed_resources(self) -> int:
        """把失败及“未识别但已生成 STRM”的资源重新加入待生成队列。"""
        with self._lock, self.connection() as connection:
            cursor = connection.execute(
                """
                UPDATE resource
                SET status = 'pending', strm_status = 'pending',
                    scrape_status = 'pending', last_error = NULL, updated_at = ?
                WHERE status IN ('share_error', 'metadata_error', 'build_error')
                   OR (status = 'ready' AND scrape_status = 'unrecognized')
                """,
                (utc_now(),),
            )
        return int(cursor.rowcount)

    def retry_errors_containing(self, message_fragment: str) -> int:
        """把由已知插件兼容错误造成的失败资源自动重新加入队列。"""
        fragment = str(message_fragment or "").strip()
        if not fragment:
            return 0
        with self._lock, self.connection() as connection:
            cursor = connection.execute(
                "UPDATE resource SET status = 'pending', "
                "strm_status = 'pending', scrape_status = 'pending', "
                "last_error = NULL, "
                "updated_at = ? WHERE status = 'build_error' AND last_error LIKE ?",
                (utc_now(), f"%{fragment}%"),
            )
        return int(cursor.rowcount)

    def status_snapshot(self) -> Dict[str, Any]:
        """
        生成插件状态摘要

        :return Dict: 工作表、资源计数和最近执行记录
        """
        with self.connection() as connection:
            resource_counts = {
                row["status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM resource GROUP BY status"
                ).fetchall()
            }
            total_resources = sum(resource_counts.values())
            active_resources = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM resource WHERE status <> 'removed'"
                ).fetchone()["count"]
            )
            strm_counts = {
                row["strm_status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT strm_status, COUNT(*) AS count FROM resource "
                    "WHERE status <> 'removed' GROUP BY strm_status"
                ).fetchall()
            }
            scrape_counts = {
                row["scrape_status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT scrape_status, COUNT(*) AS count FROM resource "
                    "WHERE status <> 'removed' GROUP BY scrape_status"
                ).fetchall()
            }
            current_resources = [dict(row) for row in connection.execute("""
                    SELECT resource_id, title,
                           COALESCE(NULLIF(detected_group_name, ''), group_name)
                               AS group_name,
                           strm_status,
                           scrape_status, updated_at
                    FROM resource
                    WHERE status = 'processing'
                    ORDER BY updated_at DESC LIMIT 5
                    """).fetchall()]
            recent_runs = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM sync_run ORDER BY started_at DESC LIMIT 10"
                ).fetchall()
            ]
            recent_errors = [dict(row) for row in connection.execute("""
                    SELECT resource_id, title, year, status, strm_status,
                           scrape_status, last_error, updated_at
                    FROM resource
                    WHERE last_error IS NOT NULL AND last_error <> ''
                    ORDER BY updated_at DESC LIMIT 20
                    """).fetchall()]
        return {
            "total_resources": total_resources,
            "active_resources": active_resources,
            "resource_counts": resource_counts,
            "strm_counts": strm_counts,
            "scrape_counts": scrape_counts,
            "current_resources": current_resources,
            "sheets": self.list_sheets(),
            "recent_runs": recent_runs,
            "recent_errors": recent_errors,
        }
