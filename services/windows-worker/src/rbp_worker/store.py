"""Local SQLite state store and schema migrations for rbp-worker."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2


@dataclass
class InstanceRow:
    instance_id: str
    profile_id: str
    profile_mode: str
    state: str
    generation: int
    fenced_epoch: int
    lease_epoch: int
    pid: int | None
    process_create_time: float | None
    exe_path: str | None
    user_data_dir: str
    downloads_dir: str
    cdp_port: int | None
    browser_ws_path: str | None
    log_path: str | None
    last_error: str | None
    last_exit_code: int | None
    created_at: str
    updated_at: str
    stopped_at: str | None
    cleanup_pending: bool = False
    tree_unverified: bool = False
    job_open_unverified: bool = False
    tracked_pids: dict[int, float | None] = field(default_factory=dict)


class WorkerStore:
    """Thread-safe SQLite store for instances, profiles, command dedup, metadata, and fencing."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self.migrate()

    def close(self) -> None:
        self._conn.close()

    def migrate(self) -> None:
        existed_instances = (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='instances'"
            ).fetchone()
            is not None
        )
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runtime_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profiles (
                profile_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                user_data_dir TEXT NOT NULL,
                lock_instance_id TEXT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS instances (
                instance_id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                profile_mode TEXT NOT NULL,
                state TEXT NOT NULL,
                generation INTEGER NOT NULL DEFAULT 1,
                fenced_epoch INTEGER NOT NULL DEFAULT 0,
                lease_epoch INTEGER NOT NULL DEFAULT 0,
                pid INTEGER NULL,
                process_create_time REAL NULL,
                exe_path TEXT NULL,
                user_data_dir TEXT NOT NULL,
                downloads_dir TEXT NOT NULL,
                cdp_port INTEGER NULL,
                browser_ws_path TEXT NULL,
                log_path TEXT NULL,
                last_error TEXT NULL,
                last_exit_code INTEGER NULL,
                cleanup_pending INTEGER NOT NULL DEFAULT 0,
                tree_unverified INTEGER NOT NULL DEFAULT 0,
                job_open_unverified INTEGER NOT NULL DEFAULT 0,
                tracked_pids_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                stopped_at TEXT NULL
            );
            CREATE TABLE IF NOT EXISTS commands (
                message_id TEXT PRIMARY KEY,
                command_type TEXT NOT NULL,
                request_id TEXT NOT NULL,
                result_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fenced_epoch (
                instance_id TEXT PRIMARY KEY,
                fenced_epoch INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            """
        )
        ver_row = self._conn.execute(
            "SELECT value FROM runtime_metadata WHERE key = 'schema_version'"
        ).fetchone()
        try:
            prev_ver = int(str(ver_row["value"])) if ver_row is not None else 0
        except ValueError:
            prev_ver = 0

        # Use an explicit BEGIN IMMEDIATE transaction so ALTER TABLE DDL, legacy row backfill,
        # and schema_version bump commit or roll back atomically (and interrupted upgrades resume).
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(instances)").fetchall()
            }
            if "cleanup_pending" not in cols:
                self._conn.execute(
                    "ALTER TABLE instances ADD COLUMN cleanup_pending INTEGER NOT NULL DEFAULT 0"
                )
            if "tree_unverified" not in cols:
                self._conn.execute(
                    "ALTER TABLE instances ADD COLUMN tree_unverified INTEGER NOT NULL DEFAULT 0"
                )
            if "job_open_unverified" not in cols:
                self._conn.execute(
                    "ALTER TABLE instances ADD COLUMN job_open_unverified INTEGER NOT NULL DEFAULT 0"
                )
            if "tracked_pids_json" not in cols:
                self._conn.execute(
                    "ALTER TABLE instances ADD COLUMN tracked_pids_json TEXT NOT NULL DEFAULT '{}'"
                )
            if existed_instances and prev_ver < 2:
                self._conn.execute(
                    """
                    UPDATE instances
                    SET tree_unverified = 1
                    WHERE state <> 'STOPPED'
                      AND (
                        cleanup_pending = 1
                        OR last_error IN (
                          'stop_verification_failed',
                          'recovery_tree_unverified',
                          'recovery_stop_verification_failed'
                        )
                      )
                    """
                )
                self._conn.execute(
                    """
                    UPDATE instances
                    SET job_open_unverified = 1
                    WHERE state <> 'STOPPED'
                      AND last_error = 'recovery_job_open_unverified'
                    """
                )
            self._conn.execute(
                "INSERT OR REPLACE INTO runtime_metadata (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def get_metadata(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM runtime_metadata WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def set_metadata(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO runtime_metadata (key, value) VALUES (?, ?)",
                (key, value),
            )

    def commit_boot_transition(
        self,
        *,
        boot_id: str | None,
        boot_time: str,
        session_id: str,
        clear_stale_boot_flags: bool,
    ) -> None:
        """Atomically persist boot/session metadata and (on reboot) clear stale boot-cycle flags."""
        with self._conn:
            if clear_stale_boot_flags:
                self._conn.execute(
                    """
                    UPDATE instances
                    SET tree_unverified = 0,
                        job_open_unverified = 0,
                        last_error = CASE
                            WHEN last_error IN (
                                'recovery_tree_unverified',
                                'recovery_job_open_unverified'
                            ) THEN 'session_or_boot_reset'
                            ELSE last_error
                        END
                    WHERE state <> 'STOPPED'
                    """
                )
            if boot_id is not None:
                prev_row = self._conn.execute(
                    "SELECT value FROM runtime_metadata WHERE key = 'boot_id'"
                ).fetchone()
                prev_boot_id = str(prev_row["value"]) if prev_row is not None else None
                if (
                    prev_boot_id is None
                    or prev_boot_id.partition(":")[0] == boot_id.partition(":")[0]
                ):
                    self._conn.execute(
                        "INSERT OR REPLACE INTO runtime_metadata (key, value) VALUES ('boot_id', ?)",
                        (boot_id,),
                    )
            self._conn.execute(
                "INSERT OR REPLACE INTO runtime_metadata (key, value) VALUES ('boot_time', ?)",
                (boot_time,),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO runtime_metadata (key, value) VALUES ('windows_session_id', ?)",
                (session_id,),
            )

    def get_fenced_epoch(self, instance_id: str) -> int:
        row = self._conn.execute(
            "SELECT fenced_epoch FROM fenced_epoch WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        return int(row["fenced_epoch"]) if row else 0

    def set_fenced_epoch(self, instance_id: str, epoch: int) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO fenced_epoch (instance_id, fenced_epoch, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    fenced_epoch = MAX(fenced_epoch.fenced_epoch, excluded.fenced_epoch),
                    updated_at = excluded.updated_at
                """,
                (instance_id, epoch, now),
            )
            self._conn.execute(
                """
                UPDATE instances
                SET fenced_epoch = MAX(fenced_epoch, ?), updated_at = ?
                WHERE instance_id = ?
                """,
                (epoch, now, instance_id),
            )

    def advance_lease_epoch(self, instance_id: str, lease_epoch: int) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                """
                UPDATE instances
                SET lease_epoch = MAX(lease_epoch, ?), updated_at = ?
                WHERE instance_id = ?
                """,
                (lease_epoch, now, instance_id),
            )

    def get_command_result(self, message_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT result_json FROM commands WHERE message_id = ?", (message_id,)
        ).fetchone()
        if row is None:
            return None
        parsed: dict[str, Any] = json.loads(str(row["result_json"]))
        return parsed

    def save_command_result(
        self,
        *,
        message_id: str,
        command_type: str,
        request_id: str,
        result_json: dict[str, Any],
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO commands (
                    message_id, command_type, request_id, result_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (message_id, command_type, request_id, json.dumps(result_json), now),
            )

    def upsert_profile_lock(
        self,
        *,
        profile_id: str,
        mode: str,
        user_data_dir: str,
        lock_instance_id: str | None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO profiles (profile_id, mode, user_data_dir, lock_instance_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    mode = excluded.mode,
                    user_data_dir = excluded.user_data_dir,
                    lock_instance_id = excluded.lock_instance_id,
                    updated_at = excluded.updated_at
                """,
                (profile_id, mode, user_data_dir, lock_instance_id, now),
            )

    def release_profile_lock(self, profile_id: str, instance_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn:
            self._conn.execute(
                """
                UPDATE profiles SET lock_instance_id = NULL, updated_at = ?
                WHERE profile_id = ? AND lock_instance_id = ?
                """,
                (now, profile_id, instance_id),
            )

    def get_profile_lock(self, profile_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT lock_instance_id FROM profiles WHERE profile_id = ?", (profile_id,)
        ).fetchone()
        return str(row["lock_instance_id"]) if row and row["lock_instance_id"] else None

    def list_profile_ids(self) -> list[str]:
        rows = self._conn.execute("SELECT profile_id FROM profiles ORDER BY profile_id").fetchall()
        return [str(r["profile_id"]) for r in rows]

    def upsert_instance(self, inst: InstanceRow) -> None:
        tracked_json = json.dumps({str(k): v for k, v in inst.tracked_pids.items()})
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO instances (
                    instance_id, profile_id, profile_mode, state, generation, fenced_epoch, lease_epoch,
                    pid, process_create_time, exe_path, user_data_dir, downloads_dir,
                    cdp_port, browser_ws_path, log_path, last_error, last_exit_code,
                    cleanup_pending, tree_unverified, job_open_unverified, tracked_pids_json,
                    created_at, updated_at, stopped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    profile_id = excluded.profile_id,
                    profile_mode = excluded.profile_mode,
                    state = excluded.state,
                    generation = excluded.generation,
                    fenced_epoch = excluded.fenced_epoch,
                    lease_epoch = excluded.lease_epoch,
                    pid = excluded.pid,
                    process_create_time = excluded.process_create_time,
                    exe_path = excluded.exe_path,
                    user_data_dir = excluded.user_data_dir,
                    downloads_dir = excluded.downloads_dir,
                    cdp_port = excluded.cdp_port,
                    browser_ws_path = excluded.browser_ws_path,
                    log_path = excluded.log_path,
                    last_error = excluded.last_error,
                    last_exit_code = excluded.last_exit_code,
                    cleanup_pending = excluded.cleanup_pending,
                    tree_unverified = excluded.tree_unverified,
                    job_open_unverified = excluded.job_open_unverified,
                    tracked_pids_json = excluded.tracked_pids_json,
                    updated_at = excluded.updated_at,
                    stopped_at = excluded.stopped_at
                """,
                (
                    inst.instance_id,
                    inst.profile_id,
                    inst.profile_mode,
                    inst.state,
                    inst.generation,
                    inst.fenced_epoch,
                    inst.lease_epoch,
                    inst.pid,
                    inst.process_create_time,
                    inst.exe_path,
                    inst.user_data_dir,
                    inst.downloads_dir,
                    inst.cdp_port,
                    inst.browser_ws_path,
                    inst.log_path,
                    inst.last_error,
                    inst.last_exit_code,
                    1 if inst.cleanup_pending else 0,
                    1 if inst.tree_unverified else 0,
                    1 if inst.job_open_unverified else 0,
                    tracked_json,
                    inst.created_at,
                    inst.updated_at,
                    inst.stopped_at,
                ),
            )

    def get_instance(self, instance_id: str) -> InstanceRow | None:
        row = self._conn.execute(
            "SELECT * FROM instances WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        return self._row_to_instance(row) if row else None

    def list_instances(self, *, active_only: bool = False) -> list[InstanceRow]:
        sql = "SELECT * FROM instances"
        if active_only:
            sql += " WHERE state <> 'STOPPED'"
        sql += " ORDER BY created_at ASC"
        rows = self._conn.execute(sql).fetchall()
        return [self._row_to_instance(r) for r in rows]

    @staticmethod
    def _row_to_instance(row: sqlite3.Row) -> InstanceRow:
        raw_tp = row["tracked_pids_json"] if "tracked_pids_json" in row.keys() else "{}"
        parsed_tp: dict[int, float | None] = {}
        if raw_tp:
            try:
                loaded = json.loads(str(raw_tp))
                if isinstance(loaded, dict):
                    parsed_tp = {
                        int(k): (float(v) if v is not None else None) for k, v in loaded.items()
                    }
            except (ValueError, TypeError):
                parsed_tp = {}
        return InstanceRow(
            instance_id=str(row["instance_id"]),
            profile_id=str(row["profile_id"]),
            profile_mode=str(row["profile_mode"]),
            state=str(row["state"]),
            generation=int(row["generation"]),
            fenced_epoch=int(row["fenced_epoch"]),
            lease_epoch=int(row["lease_epoch"]),
            pid=int(row["pid"]) if row["pid"] is not None else None,
            process_create_time=(
                float(row["process_create_time"]) if row["process_create_time"] is not None else None
            ),
            exe_path=str(row["exe_path"]) if row["exe_path"] is not None else None,
            user_data_dir=str(row["user_data_dir"]),
            downloads_dir=str(row["downloads_dir"]),
            cdp_port=int(row["cdp_port"]) if row["cdp_port"] is not None else None,
            browser_ws_path=str(row["browser_ws_path"]) if row["browser_ws_path"] is not None else None,
            log_path=str(row["log_path"]) if row["log_path"] is not None else None,
            last_error=str(row["last_error"]) if row["last_error"] is not None else None,
            last_exit_code=int(row["last_exit_code"]) if row["last_exit_code"] is not None else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            stopped_at=str(row["stopped_at"]) if row["stopped_at"] is not None else None,
            cleanup_pending=bool(row["cleanup_pending"]),
            tree_unverified=(
                bool(row["tree_unverified"]) if "tree_unverified" in row.keys() else False
            ),
            job_open_unverified=(
                bool(row["job_open_unverified"]) if "job_open_unverified" in row.keys() else False
            ),
            tracked_pids=parsed_tp,
        )
