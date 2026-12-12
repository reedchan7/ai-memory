#!/usr/bin/env python3
"""Tests for `scripts/dream_inspect.py`.

Run from anywhere:

    python3 -B skills/ai-memory-dream/tests/test_dream_inspect.py

Store-backed tests run twice: once against an embedded copy of the tables
the script reads, and once against a database built from the real
`crates/ai-memory-store/migrations/V*.sql` files when the repository is
present. The second run is the schema-drift guard: a migration that renames
or drops a column the script depends on fails here first.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT = SKILL_DIR / "scripts" / "dream_inspect.py"

_spec = importlib.util.spec_from_file_location("dream_inspect", SCRIPT)
assert _spec is not None and _spec.loader is not None
di = importlib.util.module_from_spec(_spec)
sys.modules["dream_inspect"] = di
_spec.loader.exec_module(di)


def _find_repo_root() -> Optional[Path]:
    for parent in SKILL_DIR.parents:
        if (parent / "crates" / "ai-memory-store" / "migrations").is_dir():
            return parent
    return None


REPO_ROOT = _find_repo_root()
MIGRATIONS_DIR = REPO_ROOT / "crates" / "ai-memory-store" / "migrations" if REPO_ROOT else None

US = 1_000_000
HOUR = 3_600 * US
DAY = 24 * HOUR
NOW = 1_797_040_000 * US  # fixed instant (2026-12-12T02:26:40Z)

# Final shape of the production tables the script reads, copied from
# `sqlite3 memory.sqlite .schema` on a V66 store.
MINIMAL_SCHEMA = """
CREATE TABLE refinery_schema_history(
    version INT4 PRIMARY KEY, name VARCHAR(255), applied_on VARCHAR(255), checksum VARCHAR(255));
CREATE TABLE workspaces (
    id BLOB PRIMARY KEY NOT NULL, name TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE projects (
    id BLOB PRIMARY KEY NOT NULL,
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL, repo_path TEXT, created_at INTEGER NOT NULL,
    UNIQUE (workspace_id, name));
CREATE TABLE users (id BLOB NOT NULL PRIMARY KEY, username TEXT NOT NULL UNIQUE);
CREATE TABLE pages (
    id BLOB PRIMARY KEY NOT NULL,
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BLOB NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    path TEXT NOT NULL, title TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('working','episodic','semantic','procedural')),
    body TEXT NOT NULL, body_sha256 BLOB NOT NULL,
    frontmatter_json TEXT NOT NULL DEFAULT '{}',
    is_latest INTEGER NOT NULL DEFAULT 1 CHECK (is_latest IN (0,1)),
    supersedes BLOB REFERENCES pages(id) ON DELETE SET NULL,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0,1)),
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    embedding_provider TEXT, embedding_model TEXT, embedding_dim INTEGER,
    last_accessed_at INTEGER, access_count INTEGER NOT NULL DEFAULT 0, superseded_at INTEGER,
    author_id BLOB REFERENCES users(id) ON DELETE SET NULL,
    path_search TEXT NOT NULL DEFAULT '', expires_at INTEGER, salience REAL,
    valid_from INTEGER, valid_to INTEGER, compacted_at INTEGER);
CREATE UNIQUE INDEX idx_pages_latest_path ON pages(workspace_id, project_id, path) WHERE is_latest = 1;
CREATE TABLE sessions (
    id BLOB PRIMARY KEY NOT NULL,
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BLOB NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    agent_kind TEXT NOT NULL CHECK (agent_kind IN ('claude-code','codex','open-code','cursor','gemini-cli','claude-desktop','openclaw','antigravity-cli','omp','pi','crush','grok','zero','devin','kimi-code','kiro-cli','command-code','hermes','pool','zcode','other')),
    cwd TEXT, started_at INTEGER NOT NULL, ended_at INTEGER,
    summary_page_id BLOB REFERENCES pages(id) ON DELETE SET NULL,
    ended_observation_count INTEGER NOT NULL DEFAULT 0 CHECK (ended_observation_count >= 0),
    actor_user TEXT);
CREATE TABLE observations (
    id BLOB PRIMARY KEY NOT NULL,
    session_id BLOB NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BLOB NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 5 CHECK (importance BETWEEN 1 AND 10),
    created_at INTEGER NOT NULL, extension TEXT, source_event TEXT);
CREATE INDEX idx_observations_session ON observations(session_id, created_at);
CREATE TABLE links (
    from_page_id BLOB NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    to_page_id BLOB REFERENCES pages(id) ON DELETE SET NULL,
    to_workspace TEXT, to_project TEXT, to_path TEXT NOT NULL,
    link_type TEXT NOT NULL DEFAULT 'references',
    PRIMARY KEY (from_page_id, to_workspace, to_project, to_path, link_type));
CREATE TABLE page_feedback (
    id BLOB PRIMARY KEY,
    page_id BLOB NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BLOB NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('helpful', 'not_helpful', 'stale', 'wrong')),
    reason TEXT,
    salience_after REAL NOT NULL CHECK (salience_after BETWEEN 0.25 AND 2.0),
    author_id BLOB REFERENCES users(id) ON DELETE SET NULL,
    created_at INTEGER NOT NULL);
CREATE TABLE auto_improve_runs (
    id BLOB PRIMARY KEY NOT NULL,
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BLOB NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    session_id BLOB REFERENCES sessions(id) ON DELETE SET NULL,
    provider TEXT, model TEXT, summary TEXT,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    rejected_candidates_json TEXT NOT NULL DEFAULT '[]',
    config_json TEXT NOT NULL DEFAULT '{}',
    proposal_actor_json TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE auto_improve_scheduler_state (
    workspace_id BLOB NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BLOB NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    watermark_ended_at INTEGER NOT NULL, initialized_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL, last_experience_run_at INTEGER,
    PRIMARY KEY (workspace_id, project_id));
CREATE TABLE maintenance_scheduler_state (job TEXT PRIMARY KEY, last_success_at INTEGER NOT NULL);
"""


def _sha(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


class Store:
    """A throwaway ai-memory data dir with helpers to seed rows."""

    def __init__(self, root: Path, real_migrations: bool = False) -> None:
        self.data_dir = root / "data"
        (self.data_dir / "db").mkdir(parents=True)
        self.db_path = self.data_dir / "db" / "memory.sqlite"
        self.closed = False
        self.conn = sqlite3.connect(str(self.db_path))
        if real_migrations:
            assert MIGRATIONS_DIR is not None
            files = sorted(
                MIGRATIONS_DIR.glob("V*.sql"),
                key=lambda path: int(re.match(r"V(\d+)__", path.name).group(1)),
            )
            for path in files:
                self.conn.executescript(path.read_text(encoding="utf-8"))
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS refinery_schema_history("
                "version INT4 PRIMARY KEY, name VARCHAR(255), applied_on VARCHAR(255), "
                "checksum VARCHAR(255))"
            )
            self.conn.execute(
                "INSERT INTO refinery_schema_history (version, name) VALUES (?, 'fixture')",
                (len(files),),
            )
        else:
            self.conn.executescript(MINIMAL_SCHEMA)
            self.conn.execute(
                "INSERT INTO refinery_schema_history (version, name) VALUES (66, 'fixture')"
            )
        self.conn.commit()

    # -- seeding ---------------------------------------------------------
    def workspace(self, name: str = "default") -> bytes:
        row = self.conn.execute("SELECT id FROM workspaces WHERE name = ?", (name,)).fetchone()
        if row:
            return bytes(row[0])
        wid = uuid.uuid4().bytes
        self.conn.execute(
            "INSERT INTO workspaces (id, name, created_at) VALUES (?, ?, ?)", (wid, name, NOW)
        )
        return wid

    def project(self, name: str, workspace: str = "default", repo_path: Optional[str] = None) -> bytes:
        wid = self.workspace(workspace)
        pid = uuid.uuid4().bytes
        self.conn.execute(
            "INSERT INTO projects (id, workspace_id, name, repo_path, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (pid, wid, name, repo_path, NOW),
        )
        return pid

    def _ws_of(self, pid: bytes) -> bytes:
        return bytes(
            self.conn.execute("SELECT workspace_id FROM projects WHERE id = ?", (pid,)).fetchone()[0]
        )

    def page(
        self, pid: bytes, path: str, body: str = "body", title: Optional[str] = None,
        tier: str = "semantic", pinned: bool = False, is_latest: bool = True,
        updated_at: Optional[int] = None, last_accessed_at: Optional[int] = None,
        access_count: int = 0, expires_at: Optional[int] = None,
        frontmatter: Optional[Dict[str, Any]] = None,
    ) -> bytes:
        page_id = uuid.uuid4().bytes
        updated = NOW - HOUR if updated_at is None else updated_at
        self.conn.execute(
            "INSERT INTO pages (id, workspace_id, project_id, path, title, tier, body, "
            "body_sha256, frontmatter_json, is_latest, pinned, created_at, updated_at, "
            "last_accessed_at, access_count, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                page_id, self._ws_of(pid), pid, path,
                title if title is not None else path.rsplit("/", 1)[-1][:-3],
                tier, body, _sha(body), json.dumps(frontmatter or {}),
                1 if is_latest else 0, 1 if pinned else 0, updated, updated,
                last_accessed_at, access_count, expires_at,
            ),
        )
        return page_id

    def session(
        self, pid: bytes, agent: str = "antigravity-cli", started_at: Optional[int] = None,
        ended_at: Optional[int] = None, cwd: Optional[str] = None,
        actor_user: Optional[str] = None,
    ) -> bytes:
        sid = uuid.uuid4().bytes
        self.conn.execute(
            "INSERT INTO sessions (id, workspace_id, project_id, agent_kind, cwd, started_at, "
            "ended_at, actor_user) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, self._ws_of(pid), pid, agent, cwd,
             NOW - DAY if started_at is None else started_at, ended_at, actor_user),
        )
        return sid

    def observations(
        self, sid: bytes, count: int, last_at: int, kind: str = "post-tool-use",
        step: int = 60 * US,
    ) -> None:
        ws_id, pid = self.conn.execute(
            "SELECT workspace_id, project_id FROM sessions WHERE id = ?", (sid,)
        ).fetchone()
        for index in range(count):
            self.conn.execute(
                "INSERT INTO observations (id, session_id, workspace_id, project_id, kind, "
                "title, body, created_at) VALUES (?, ?, ?, ?, ?, 't', 'b', ?)",
                (uuid.uuid4().bytes, sid, ws_id, pid, kind, last_at - (count - 1 - index) * step),
            )

    def feedback(self, page_id: bytes, kind: str, reason: Optional[str], at: int) -> None:
        ws_id, pid = self.conn.execute(
            "SELECT workspace_id, project_id FROM pages WHERE id = ?", (page_id,)
        ).fetchone()
        self.conn.execute(
            "INSERT INTO page_feedback (id, page_id, workspace_id, project_id, kind, reason, "
            "salience_after, created_at) VALUES (?, ?, ?, ?, ?, ?, 1.0, ?)",
            (uuid.uuid4().bytes, page_id, ws_id, pid, kind, reason, at),
        )

    def link(
        self, from_page: bytes, to_path: str, to_page: Optional[bytes] = None,
        to_project: Optional[str] = None, to_workspace: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO links (from_page_id, to_page_id, to_workspace, to_project, to_path) "
            "VALUES (?, ?, ?, ?, ?)",
            (from_page, to_page, to_workspace, to_project, to_path),
        )

    def commit(self) -> None:
        if not self.closed:
            self.conn.commit()

    def close(self) -> None:
        if not self.closed:
            self.conn.commit()
            self.conn.close()
            self.closed = True


def _hex(blob: bytes) -> str:
    return str(uuid.UUID(bytes=blob))


class StoreCase(unittest.TestCase):
    """Base fixture: temp home, temp checkout, seeded store."""

    REAL_MIGRATIONS = False

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dream-inspect-test-"))
        self.addCleanup(self._cleanup)
        self.home = self.tmp / "home"
        self.repo = self.home / "work" / "acme-app"
        (self.repo / ".git").mkdir(parents=True)
        (self.home / ".ai-memory.toml").write_text(
            'workspace = "default"\nproject_strategy = "repo-root"\n\n'
            '[briefing]\ninject_on_session_start = "true"\nmax_chars = 8000\n',
            encoding="utf-8",
        )
        self.store = Store(self.tmp, real_migrations=self.REAL_MIGRATIONS)
        self.pid = self.store.project("acme-app", repo_path=str(self.repo))

    def _cleanup(self) -> None:
        store = getattr(self, "store", None)
        if store is not None:
            store.close()
        for root, dirs, files in os.walk(str(self.tmp)):
            for name in dirs + files:
                try:
                    os.chmod(os.path.join(root, name), stat.S_IRWXU)
                except OSError:
                    pass
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def inspect(self, **kwargs: Any) -> Dict[str, Any]:
        self.store.commit()
        params: Dict[str, Any] = dict(
            data_dir=self.store.data_dir, cwd=self.repo, now=NOW, home=self.home,
            env={"HOME": str(self.home)}, use_git=False,
        )
        params.update(kwargs)
        return di.inspect(**params)


class StoreTestsMixin:
    """Tests that must hold on both the minimal and the real-migration schema."""

    # -- read-only -------------------------------------------------------
    def test_connection_rejects_every_write(self) -> None:
        self.store.close()
        conn = di.open_readonly(self.store.db_path)
        self.addCleanup(conn.close)
        for statement in (
            "INSERT INTO workspaces (id, name, created_at) VALUES (x'00', 'w', 1)",
            "UPDATE projects SET name = 'renamed'",
            "DELETE FROM projects",
            "CREATE TABLE scratch (x INTEGER)",
            "DROP TABLE projects",
        ):
            with self.assertRaises(sqlite3.OperationalError, msg=statement):
                conn.execute(statement)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)

    def test_inspect_leaves_database_bytes_and_directory_untouched(self) -> None:
        sid = self.store.session(self.pid)
        self.store.observations(sid, 12, NOW - 5 * HOUR)
        self.store.page(self.pid, "notes/a.md", pinned=True)
        self.store.close()
        before_hash = hashlib.sha256(self.store.db_path.read_bytes()).hexdigest()
        before_files = sorted(p.name for p in self.store.db_path.parent.iterdir())
        report = self.inspect(include_global_scopes=True)
        self.assertTrue(report["read_only"])
        self.assertEqual(hashlib.sha256(self.store.db_path.read_bytes()).hexdigest(), before_hash)
        self.assertEqual(sorted(p.name for p in self.store.db_path.parent.iterdir()), before_files)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_works_on_read_only_file_and_directory(self) -> None:
        sid = self.store.session(self.pid)
        self.store.observations(sid, 9, NOW - 3 * HOUR)
        self.store.close()
        os.chmod(str(self.store.db_path), stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.chmod(str(self.store.db_path.parent), stat.S_IRUSR | stat.S_IXUSR)
        report = self.inspect()
        self.assertTrue(report["ok"])
        self.assertEqual(report["idle_open_sessions"]["high_signal_total"], 1)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_reads_checkpointed_wal_database_on_read_only_media(self) -> None:
        self.store.conn.execute("PRAGMA journal_mode = WAL")
        self.store.page(self.pid, "notes/wal.md")
        self.store.close()  # last close checkpoints and removes -wal/-shm
        os.chmod(str(self.store.db_path), stat.S_IRUSR)
        os.chmod(str(self.store.db_path.parent), stat.S_IRUSR | stat.S_IXUSR)
        report = self.inspect()
        self.assertEqual(report["health"]["pages"]["latest_total"], 1)

    # -- idle sessions ---------------------------------------------------
    def test_idle_sessions_split_protect_and_cap(self) -> None:
        store = self.store
        active = store.session(self.pid, started_at=NOW - 3 * DAY)
        store.observations(active, 40, NOW - 10 * 60 * US)
        fresh_start = store.session(self.pid, started_at=NOW - HOUR)  # no observations yet
        high_old = store.session(self.pid, agent="kimi-code", started_at=NOW - 9 * DAY)
        store.observations(high_old, 12, NOW - 8 * DAY, kind="user-prompt")
        high_new = store.session(self.pid, started_at=NOW - DAY)
        store.observations(high_new, 30, NOW - 5 * HOUR)
        at_threshold = store.session(self.pid, started_at=NOW - 2 * DAY)
        store.observations(at_threshold, 8, NOW - 30 * HOUR)
        low = store.session(self.pid, started_at=NOW - DAY)
        store.observations(low, 3, NOW - 6 * HOUR, kind="stop")
        empty_old = store.session(self.pid, started_at=NOW - 4 * DAY)
        excluded = store.session(self.pid, started_at=NOW - 2 * DAY)
        store.observations(excluded, 50, NOW - DAY)
        ended = store.session(self.pid, started_at=NOW - 2 * DAY, ended_at=NOW - DAY)
        store.observations(ended, 50, NOW - DAY)
        other_pid = store.project("other-app")
        foreign = store.session(other_pid, started_at=NOW - 2 * DAY)
        store.observations(foreign, 50, NOW - DAY)

        report = self.inspect(exclude_sessions=[_hex(excluded).upper().replace("-", ""), "nope"])
        idle = report["idle_open_sessions"]
        self.assertEqual(idle["open_total"], 8)
        self.assertEqual(idle["active_protected_count"], 3)
        self.assertEqual(idle["active_protected"]["recently_active"], 2)
        self.assertEqual(idle["active_protected"]["excluded"], 1)
        self.assertEqual(idle["invalid_exclude_session_values"], ["nope"])
        protected_ids = {entry["session_id"] for entry in idle["active_protected"]["sessions"]}
        self.assertEqual(protected_ids, {_hex(active), _hex(fresh_start), _hex(excluded)})

        high_ids = [entry["session_id"] for entry in idle["high_signal"]]
        self.assertEqual(high_ids, [_hex(high_new), _hex(at_threshold), _hex(high_old)])
        low_ids = [entry["session_id"] for entry in idle["low_signal"]]
        self.assertEqual(low_ids, [_hex(low), _hex(empty_old)])
        listed = set(high_ids) | set(low_ids)
        for hidden in (active, fresh_start, excluded, ended, foreign):
            self.assertNotIn(_hex(hidden), listed)

        by_id = {entry["session_id"]: entry for entry in idle["high_signal"] + idle["low_signal"]}
        self.assertEqual(by_id[_hex(high_old)]["user_prompts"], 12)
        self.assertTrue(by_id[_hex(high_old)]["auto_improve_eligible"])
        self.assertFalse(by_id[_hex(low)]["substantive"])  # only `stop` events
        self.assertFalse(by_id[_hex(empty_old)]["substantive"])
        self.assertEqual(by_id[_hex(empty_old)]["observations"], 0)
        self.assertEqual(
            by_id[_hex(high_old)]["finalize_command"],
            "ai-memory finalize-session --agent kimi-code --session-id {} "
            "--workspace default --project acme-app --json".format(_hex(high_old)),
        )
        for entry in by_id.values():
            self.assertIn("--session-id", entry["finalize_command"])
            self.assertNotIn("--all", entry["finalize_command"])
        self.assertEqual(idle["by_agent"]["kimi-code"]["high_signal"], 1)

        capped = self.inspect(max_finalize_candidates=1, min_obs=4)["idle_open_sessions"]
        self.assertEqual(len(capped["high_signal"]), 1)
        self.assertEqual(capped["high_signal"][0]["session_id"], _hex(high_new))
        self.assertEqual(capped["high_signal_total"], 4)  # `excluded` is no longer excluded
        self.assertEqual(capped["high_signal_remaining"], 3)
        self.assertEqual(capped["low_signal_total"], 2)
        self.assertEqual(capped["low_signal_remaining"], 1)

    def test_idle_boundary_and_clock_skew_stay_protected(self) -> None:
        at_cutoff = self.store.session(self.pid, started_at=NOW - DAY)
        self.store.observations(at_cutoff, 10, NOW - 2 * HOUR)
        just_idle = self.store.session(self.pid, started_at=NOW - DAY)
        self.store.observations(just_idle, 10, NOW - 2 * HOUR - 1)
        future = self.store.session(self.pid, started_at=NOW - DAY)
        self.store.observations(future, 10, NOW + HOUR)
        idle = self.inspect()["idle_open_sessions"]
        self.assertEqual([e["session_id"] for e in idle["high_signal"]], [_hex(just_idle)])
        self.assertEqual(idle["active_protected_count"], 2)
        wider = self.inspect(idle_hours=0.5)["idle_open_sessions"]
        self.assertEqual(wider["high_signal_total"], 2)

    def test_finalize_command_quotes_names_and_flags_hook_state_agents(self) -> None:
        pid = self.store.project("my app", workspace="team ws")
        sid = self.store.session(pid, agent="zcode", started_at=NOW - 3 * DAY)
        self.store.observations(sid, 9, NOW - 2 * DAY)
        idle = self.inspect(workspace="team ws", project="my app")["idle_open_sessions"]
        entry = idle["high_signal"][0]
        self.assertIn("--workspace 'team ws' --project 'my app'", entry["finalize_command"])
        self.assertIn("stored hook session id", entry["caution"])

    # -- briefing budget -------------------------------------------------
    def test_briefing_selects_core_pages_like_the_server(self) -> None:
        store = self.store
        store.page(self.pid, "notes/index.md", body="I" * 300, pinned=True)
        store.page(self.pid, "decisions/adr.md", body="D" * 200, pinned=True)
        store.page(self.pid, "_rules/style.md", body="R" * 100)
        store.page(self.pid, "_slots/context.md", body="S" * 100)
        store.page(self.pid, "_slots/pinned-slot.md", body="P" * 100, pinned=True)
        store.page(self.pid, "notes/plain.md", body="not core")
        store.page(self.pid, "notes/expired.md", body="gone", pinned=True, expires_at=NOW - 1)
        store.page(self.pid, "notes/old-version.md", body="old", pinned=True, is_latest=False)
        brief = self.inspect()["briefing_budget"]
        self.assertTrue(brief["enabled"])
        self.assertEqual(brief["max_chars"], 8000)
        self.assertEqual(brief["budget_unit"], "utf8_bytes")
        # ORDER BY pinned DESC, path ASC
        self.assertEqual(
            [page["path"] for page in brief["pages"]],
            ["_slots/pinned-slot.md", "decisions/adr.md", "notes/index.md",
             "_rules/style.md", "_slots/context.md"],
        )
        self.assertEqual(
            [page["source"] for page in brief["pages"]],
            ["slot", "pinned", "pinned", "rule", "slot"],
        )
        self.assertEqual(brief["status"], "ok")
        self.assertFalse(brief["overflow"])
        self.assertEqual(brief["core_pages_included"], 5)
        self.assertLessEqual(brief["estimated_injected_bytes"], 8000)
        self.assertLess(brief["utilization_pct"], 85)

    def test_briefing_overflow_truncates_first_page_and_omits_the_rest(self) -> None:
        store = self.store
        # The index alone is larger than the whole variable area (8000 - scaffold).
        store.page(self.pid, "notes/claude-memory-index.md", body="x" * 7500, pinned=True)
        store.page(self.pid, "preferences/name.md", body="y" * 582, pinned=True)
        store.page(self.pid, "procedures/merge.md", body="z" * 2622, pinned=True)
        store.page(self.pid, "procedures/tapd.md", body="w" * 932, pinned=True)
        brief = self.inspect()["briefing_budget"]
        self.assertEqual(brief["status"], "overflow")
        self.assertTrue(brief["overflow"])
        self.assertEqual(
            [page["status"] for page in brief["pages"]],
            ["truncated", "omitted", "omitted", "omitted"],
        )
        self.assertEqual(brief["core_pages_truncated"], 1)
        self.assertEqual(brief["core_pages_omitted"], 3)
        self.assertGreater(brief["utilization_pct"], 100)
        self.assertGreater(brief["min_budget_for_full_core"], 8000)
        self.assertEqual(
            brief["overflow_bytes"], brief["min_budget_for_full_core"] - 8000
        )
        self.assertLessEqual(brief["estimated_injected_bytes"], 8000)
        self.assertTrue(brief["fits_within_server_max"])
        truncated = brief["pages"][0]
        self.assertLess(truncated["included_body_bytes"], truncated["body_bytes"])

        # Raising the budget to the computed minimum is exactly enough.
        needed = brief["min_budget_for_full_core"]
        fits = self.inspect(briefing_max_chars=needed)["briefing_budget"]
        self.assertFalse(fits["overflow"])
        self.assertEqual(fits["core_pages_included"], 4)
        short = self.inspect(briefing_max_chars=needed - 1)["briefing_budget"]
        self.assertTrue(short["overflow"])

    def test_briefing_budget_counts_bytes_not_characters(self) -> None:
        body = "记忆" * 1200  # 2400 chars, 7200 UTF-8 bytes
        self.store.page(self.pid, "notes/cjk.md", body=body, pinned=True)
        brief = self.inspect()["briefing_budget"]
        page = brief["pages"][0]
        self.assertEqual(page["body_chars"], 2400)
        self.assertEqual(page["body_bytes"], 7200)
        self.assertTrue(brief["overflow"], "2400 chars fit 8000 only if chars were counted")
        self.assertEqual(page["status"], "truncated")

    def test_briefing_near_limit_clamp_and_disabled(self) -> None:
        self.store.page(self.pid, "notes/a.md", body="a" * 2000, pinned=True)
        needed = self.inspect()["briefing_budget"]["min_budget_for_full_core"]
        near = self.inspect(briefing_max_chars=int(needed / 0.9))["briefing_budget"]
        self.assertEqual(near["status"], "near_limit")
        self.assertFalse(near["overflow"])
        self.assertGreaterEqual(near["utilization_pct"], 85)
        self.assertLessEqual(near["utilization_pct"], 100)

        marker = self.home / ".ai-memory.toml"
        for raw, expected in (("100", 1500), ("999999", 20000)):
            marker.write_text(
                'workspace = "default"\nproject_strategy = "repo-root"\n'
                "[briefing]\ninject_on_session_start = true\nmax_chars = {} # budget\n".format(raw),
                encoding="utf-8",
            )
            brief = self.inspect()["briefing_budget"]
            self.assertEqual(brief["max_chars"], expected)
            self.assertEqual(brief["max_chars_configured"], raw)
        marker.write_text('workspace = "default"\nproject_strategy = "repo-root"\n', encoding="utf-8")
        brief = self.inspect()["briefing_budget"]
        self.assertFalse(brief["enabled"])
        self.assertEqual(brief["status"], "disabled")
        self.assertEqual(brief["max_chars"], 4000)
        self.assertEqual(brief["status_if_enabled"], "ok")

    def test_briefing_reports_core_pages_beyond_the_fetch_limit(self) -> None:
        for index in range(di.BRIEF_CORE_PAGES_LIMIT + 2):
            self.store.page(self.pid, "_rules/r{:02d}.md".format(index), body="r")
        brief = self.inspect(briefing_max_chars=20000)["briefing_budget"]
        self.assertEqual(brief["core_pages_total"], di.BRIEF_CORE_PAGES_LIMIT + 2)
        self.assertEqual(brief["core_pages_beyond_limit"], ["_rules/r24.md", "_rules/r25.md"])
        self.assertEqual(brief["status"], "overflow")
        self.assertFalse(brief["fits_within_server_max"])

    # -- page hygiene ----------------------------------------------------
    def test_feedback_flagged_pages_surface_with_signal_and_reason(self) -> None:
        store = self.store
        stale_page = store.page(self.pid, "gotchas/db.md", pinned=True)
        store.feedback(stale_page, "stale", "old reason", NOW - 3 * DAY)
        store.feedback(stale_page, "stale", "we moved off Postgres in March", NOW - DAY)
        store.feedback(stale_page, "stale", None, NOW - HOUR)
        wrong_page = store.page(self.pid, "procedures/deploy.md", tier="procedural")
        store.feedback(wrong_page, "wrong", "command renamed", NOW - 2 * DAY)
        helpful_page = store.page(self.pid, "notes/fine.md")
        store.feedback(helpful_page, "helpful", None, NOW - DAY)
        store.feedback(helpful_page, "not_helpful", "meh", NOW - DAY)
        rewritten_old = store.page(self.pid, "notes/rewritten.md", is_latest=False)
        store.feedback(rewritten_old, "wrong", "fixed by rewrite", NOW - DAY)
        store.page(self.pid, "notes/rewritten.md")
        other = store.project("other-app")
        store.feedback(store.page(other, "notes/x.md"), "stale", "other project", NOW)

        flagged = self.inspect()["page_hygiene"]["feedback_flagged"]
        self.assertEqual(
            [(item["path"], item["signal"]) for item in flagged],
            [("gotchas/db.md", "stale"), ("procedures/deploy.md", "wrong")],
        )
        self.assertEqual(flagged[0]["signal_count"], 3)
        self.assertEqual(flagged[0]["reason"], "we moved off Postgres in March")
        self.assertTrue(flagged[0]["pinned"])
        self.assertEqual(flagged[1]["reason"], "command renamed")
        self.assertEqual(flagged[1]["tier"], "procedural")

    def test_relative_time_hits_cover_english_and_chinese_and_skip_history(self) -> None:
        store = self.store
        store.page(
            self.pid, "notes/english.md",
            body="# Deploy\n\nWe migrated the queue yesterday and last week the cache.\n"
                 "The fix shipped 3 days ago.\n",
        )
        store.page(
            self.pid, "procedures/chinese.md", tier="procedural",
            body="# 发布\n\n上周把网关切到了新集群。\n目前一期只支持广告库。\n3天前修复了回滚脚本。\n",
        )
        store.page(self.pid, "notes/clean.md", body="# Clean\n\nRetries are capped at 5.\n")
        store.page(self.pid, "sessions/abc.md", tier="episodic", body="yesterday we did X, 上周 Y")
        store.page(self.pid, "_lint/report.md", body="# Lint findings\n\nyesterday\n")
        store.page(self.pid, "notes/episodic.md", tier="episodic", body="last week we tried Z")
        relative = self.inspect()["page_hygiene"]["relative_time_hits"]
        self.assertEqual(
            sorted(page["path"] for page in relative["pages"]),
            ["notes/english.md", "procedures/chinese.md"],
        )
        self.assertEqual(relative["pages_with_hits"], 2)
        by_path = {page["path"]: page for page in relative["pages"]}
        english = di.find_relative_time(
            "We migrated the queue yesterday and last week the cache.\nThe fix shipped 3 days ago.\n",
            max_snippets=10,
        )
        self.assertEqual(
            [hit["match"] for hit in english["snippets"]], ["yesterday", "last week", "3 days ago"]
        )
        self.assertEqual(by_path["notes/english.md"]["unanchored_by_class"], {"calendar": 3})
        chinese = di.find_relative_time(
            "上周把网关切到了新集群。\n目前一期只支持广告库。\n3天前修复了回滚脚本。\n", max_snippets=10
        )
        self.assertEqual(
            sorted(hit["match"] for hit in chinese["snippets"]), sorted(["上周", "目前", "一期", "3天前"])
        )
        self.assertEqual(
            by_path["procedures/chinese.md"]["unanchored_by_class"],
            {"calendar": 2, "phase": 1, "state": 1},
        )
        self.assertEqual(relative["unanchored_by_class"], {"calendar": 5, "phase": 1, "state": 1})

    def test_duplicate_titles_and_unresolved_links(self) -> None:
        store = self.store
        a = store.page(self.pid, "gotchas/redis-timeouts.md", title="Redis Timeouts")
        store.page(self.pid, "notes/redis.md", title="redis  timeouts!")
        store.page(self.pid, "decisions/queue.md", title="Queue backpressure strategy")
        store.page(self.pid, "notes/queue.md", title="Queue back-pressure strategies")
        store.page(self.pid, "procedures/release.md", title="How we cut releases", tier="procedural")
        store.page(self.pid, "notes/release.md", title="Completely different")
        store.page(self.pid, "sessions/s1.md", title="Redis Timeouts", tier="episodic")
        hygiene = self.inspect()["page_hygiene"]
        dupes = hygiene["duplicate_or_similar_titles"]
        self.assertEqual(
            dupes["exact"],
            [{"title": "redis timeouts", "paths": ["gotchas/redis-timeouts.md", "notes/redis.md"]}],
        )
        self.assertIn(
            ["notes/release.md", "procedures/release.md"],
            [sorted(group["paths"]) for group in dupes["same_stem"]],
        )
        self.assertIn(
            ["decisions/queue.md", "notes/queue.md"], [pair["paths"] for pair in dupes["similar"]]
        )
        for group in dupes["exact"] + dupes["same_stem"]:
            self.assertFalse(any(path.startswith("sessions/") for path in group["paths"]))

        target = store.page(self.pid, "notes/target.md", title="Target")
        evicted = store.page(self.pid, "notes/evicted.md", title="Evicted", is_latest=False)
        old_source = store.page(self.pid, "notes/old-source.md", title="Old", is_latest=False)
        store.link(a, "notes/target.md", to_page=target)       # resolved
        store.link(a, "notes/missing.md")                      # unresolved
        store.link(a, "runbooks/deploy.md", to_project="infra")  # unresolved, cross-project
        store.link(a, "notes/evicted.md", to_page=evicted)     # target no longer current
        store.link(old_source, "notes/nowhere.md")             # superseded source: ignored
        links = self.inspect()["page_hygiene"]["unresolved_links"]
        self.assertTrue(links["available"])
        self.assertEqual(links["total"], 3)
        self.assertEqual(
            sorted((link["to_path"], link["to_project"], link["reason"]) for link in links["links"]),
            [
                ("notes/evicted.md", None, "target_not_current"),
                ("notes/missing.md", None, "missing"),
                ("runbooks/deploy.md", "infra", "missing"),
            ],
        )
        self.assertTrue(all(link["from_path"] == "gotchas/redis-timeouts.md" for link in links["links"]))

    def test_stale_unaccessed_pages_and_lint_report(self) -> None:
        store = self.store
        store.page(self.pid, "notes/cold.md", updated_at=NOW - 200 * DAY)
        store.page(
            self.pid, "notes/read-recently.md", updated_at=NOW - 200 * DAY,
            last_accessed_at=NOW - DAY, access_count=4,
        )
        store.page(self.pid, "notes/fresh.md", updated_at=NOW - DAY)
        store.page(self.pid, "sessions/old.md", tier="episodic", updated_at=NOW - 200 * DAY)
        lint_body = (
            "# Lint findings\n\n4 finding(s).\n\n"
            "## 1 — rule_suggestion (info)\n\nPage _rules/a.md looks like a durable project rule.\n\n"
            "Pages:\n- `_rules/a.md`\n\n"
            "## 2 — duplicate (warning)\n\nMultiple pages share title \"redis\"\n\n"
            "Pages:\n- `notes/a.md`\n- `notes/b.md`\n\n"
            "## 3 — feedback_flagged (warning)\n\nPage gotchas/db.md was flagged `stale` (1 signal, latest 2026-12-01T00:00:00Z): moved\n\n"
            "Pages:\n- `gotchas/db.md`\n\n"
            "## 4 — contradiction (info)\n\nPages a and b are similar (cosine 0.61)\n\nLonger detail.\n\n"
            "Pages:\n- `notes/a.md`\n- `notes/c.md`\n\n"
        )
        store.page(
            self.pid, "_lint/report.md", body=lint_body, title="Lint report 2026-12-12",
            updated_at=NOW - 3 * HOUR,
        )
        hygiene = self.inspect()["page_hygiene"]
        stale = hygiene["stale_unaccessed_pages"]
        self.assertEqual([page["path"] for page in stale["pages"]], ["notes/cold.md"])
        self.assertEqual(stale["pages"][0]["idle_days"], 200)
        self.assertEqual(stale["episodic_unread_stale"], 1)
        lint = hygiene["lint_report"]
        self.assertTrue(lint["present"])
        self.assertEqual(lint["finding_count"], 4)
        self.assertEqual(lint["actionable_count"], 3)
        self.assertEqual(
            lint["by_kind"],
            {"contradiction": 1, "duplicate": 1, "feedback_flagged": 1, "rule_suggestion": 1},
        )
        self.assertEqual(
            [finding["kind"] for finding in lint["top_findings"]],
            ["feedback_flagged", "contradiction", "duplicate"],
        )
        self.assertEqual(lint["top_findings"][2]["pages"], ["notes/a.md", "notes/b.md"])
        self.assertEqual(lint["age_hours"], 3.0)

    # -- scope + health --------------------------------------------------
    def test_scope_resolution_from_marker_and_repo_root(self) -> None:
        nested = self.repo / "crates" / "core"
        nested.mkdir(parents=True)
        report = self.inspect(cwd=nested)
        scope = report["scope"]
        self.assertEqual((scope["workspace"], scope["project"]), ("default", "acme-app"))
        self.assertEqual(scope["strategy"], "repo-root")
        self.assertEqual(scope["config_source"], str(self.home / ".ai-memory.toml"))
        self.assertEqual(scope["workspace_source"], "marker")
        self.assertEqual(scope["project_source"], "repo-root")
        self.assertTrue(scope["project_found"])
        self.assertEqual(scope["data_dir"], str(self.store.data_dir))
        self.assertEqual(scope["db_path"], str(self.store.db_path))
        self.assertEqual(scope["warnings"], [])

    def test_unknown_scope_is_reported_never_guessed(self) -> None:
        elsewhere = self.home / "work" / "renamed-checkout"
        (elsewhere / ".git").mkdir(parents=True)
        self.store.project("real-name", repo_path=str(elsewhere))
        report = self.inspect(cwd=elsewhere)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "scope_not_found")
        self.assertFalse(report["scope"]["project_found"])
        self.assertIsNone(report["idle_open_sessions"])
        self.assertIsNone(report["briefing_budget"])
        self.assertIsNone(report["page_hygiene"])
        self.assertEqual(report["scope"]["suggestions"][0]["project"], "real-name")
        self.assertEqual(
            report["scope"]["suggestions"][0]["reason"], "repo_path matches this checkout"
        )
        self.assertIn("health", report)

    def test_health_counts_and_server_config_never_leak_secrets(self) -> None:
        store = self.store
        store.session(self.pid, agent="antigravity-cli", started_at=NOW - 5 * DAY)
        store.session(self.pid, agent="antigravity-cli", started_at=NOW - 10 * 60 * US)
        ended = store.session(self.pid, agent="kimi-code", started_at=NOW - 3 * DAY, ended_at=NOW - 2 * DAY)
        store.page(self.pid, "notes/a.md", pinned=True)
        store.page(self.pid, "procedures/b.md", tier="procedural")
        store.conn.execute(
            "INSERT INTO auto_improve_runs (id, workspace_id, project_id, session_id, provider, "
            "model, proposal_actor_json, created_at) VALUES (?, ?, ?, ?, 'gemini', 'flash', '{}', ?)",
            (uuid.uuid4().bytes, store.workspace(), self.pid, ended, NOW - 11 * DAY),
        )
        store.conn.execute(
            "INSERT INTO maintenance_scheduler_state (job, last_success_at) VALUES ('rule_lint', ?)",
            (NOW - HOUR,),
        )
        (store.data_dir / "config.toml").write_text(
            'bind = "127.0.0.1:49374"\n'
            "[auto_improve]\nrequire_approval = true\nmin_observations = 8\n"
            '[handoff]\nauto = "store"\n'
            '[auth]\nsecure_cookie = false\ntoken_pepper = "SUPER-SECRET-PEPPER"\n',
            encoding="utf-8",
        )
        report = self.inspect()
        health = report["health"]
        self.assertEqual(health["store"]["schema_version"] >= 66, True)
        self.assertEqual(health["pages"], {"latest_total": 2, "pinned": 1, "by_tier": {"procedural": 1, "semantic": 1}})
        self.assertEqual((health["sessions"]["open"], health["sessions"]["ended"]), (2, 1))
        agents = {row["agent"]: row for row in health["store_sessions_by_agent"]}
        self.assertEqual(agents["antigravity-cli"]["open"], 2)
        self.assertEqual(agents["antigravity-cli"]["open_started_before_idle_cutoff"], 1)
        self.assertIsNone(agents["antigravity-cli"]["last_ended_at"])
        self.assertEqual(agents["kimi-code"]["ended"], 1)
        auto = health["auto_improve"]
        self.assertEqual(auto["store_last_provider"], "gemini")
        self.assertEqual(auto["days_since_store_last_run"], 11.0)
        self.assertEqual(auto["scope_completed_sessions_without_run"], 0)
        self.assertEqual(health["maintenance_jobs"][0]["job"], "rule_lint")
        values = health["server_config"]["values"]
        self.assertEqual(values["auto_improve.require_approval"], True)
        self.assertEqual(values["handoff.auto"], "store")
        dumped = json.dumps(report)
        self.assertNotIn("SUPER-SECRET-PEPPER", dumped)
        self.assertNotIn("token_pepper", dumped)
        self.assertNotIn("127.0.0.1:49374", dumped)
        self.assertTrue(any("handoff" in note for note in report["idle_open_sessions"]["notes"]))

    def test_server_llm_guard_blocks_weak_models_and_never_leaks_secrets(self) -> None:
        import plistlib

        # 1. Weak default gemini (gemini-3.5-flash) in LaunchAgent plist + consolidate_on_end=true -> blocks_finalize
        launch_agents = self.home / "Library" / "LaunchAgents"
        launch_agents.mkdir(parents=True, exist_ok=True)
        plist_path = launch_agents / "co.akitaonrails.ai-memory.plist"
        with plist_path.open("wb") as fh:
            plistlib.dump({
                "EnvironmentVariables": {
                    "AI_MEMORY_LLM_PROVIDER": "gemini",
                    "AI_MEMORY_CONSOLIDATE_ON_SESSION_END": "true",
                    "GEMINI_API_KEY": "AIza-SECRET-DO-NOT-LEAK",
                }
            }, fh)

        report_weak = self.inspect(env={"HOME": str(self.home)})
        guard_weak = report_weak["health"]["server_llm_guard"]
        self.assertTrue(guard_weak["weak_server_llm"])
        self.assertTrue(guard_weak["blocks_server_llm"])
        self.assertTrue(guard_weak["blocks_finalize"])
        self.assertIn("flash", (guard_weak["configured_model"] or "").lower())
        self.assertTrue(guard_weak["warnings"])
        self.assertNotIn("AIza-SECRET-DO-NOT-LEAK", json.dumps(report_weak))

        # 2. Server LLM disabled in plist -> weak_server_llm=False, blocks_finalize=False, blocks_server_llm=True
        with plist_path.open("wb") as fh:
            plistlib.dump({
                "EnvironmentVariables": {
                    "AI_MEMORY_CONSOLIDATE_ON_SESSION_END": "false",
                    "GEMINI_API_KEY": "AIza-SECRET-DO-NOT-LEAK",
                }
            }, fh)
        report_off = self.inspect(env={"HOME": str(self.home)})
        guard_off = report_off["health"]["server_llm_guard"]
        self.assertFalse(guard_off["weak_server_llm"])
        self.assertTrue(guard_off["blocks_server_llm"])
        self.assertFalse(guard_off["blocks_finalize"])
        self.assertEqual(guard_off["warnings"], [])

        # 3. Frontier model explicitly configured -> allowed
        with plist_path.open("wb") as fh:
            plistlib.dump({
                "EnvironmentVariables": {
                    "AI_MEMORY_LLM_PROVIDER": "anthropic",
                    "AI_MEMORY_LLM_MODEL": "claude-opus-5-5",
                    "AI_MEMORY_CONSOLIDATE_ON_SESSION_END": "false",
                }
            }, fh)
        report_strong = self.inspect(env={"HOME": str(self.home)})
        guard_strong = report_strong["health"]["server_llm_guard"]
        self.assertFalse(guard_strong["weak_server_llm"])
        self.assertFalse(guard_strong["blocks_server_llm"])
        self.assertFalse(guard_strong["blocks_finalize"])

        # 4. Weak model classifier unit checks
        for weak in ("gemini-3.5-flash", "gemini-2.5-flash-lite", "gpt-4o-mini", "claude-haiku-4-5", "qwen-7b"):
            self.assertTrue(di.is_weak_model_name(weak), weak)
        for strong in ("gemini-4-neon-xhigh", "claude-fable-5-2", "claude-opus-5-5", "gpt-5.4"):
            self.assertFalse(di.is_weak_model_name(strong), strong)

    def test_dump_session_extracts_bounded_observations_readonly(self) -> None:
        sid = self.store.session(self.pid, agent="antigravity-cli", started_at=NOW - 5 * HOUR, ended_at=NOW - 4 * HOUR)
        self.store.observations(sid, 2, NOW - 4 * HOUR - 600 * US, kind="user-prompt")
        self.store.observations(sid, 2, NOW - 4 * HOUR - 300 * US, kind="stop")
        self.store.observations(sid, 15, NOW - 4 * HOUR - 60 * US, kind="post-tool-use")
        self.store.commit()
        sid_str = str(uuid.UUID(bytes=sid))

        before_bytes = self.store.db_path.read_bytes()
        dumped_proc = self._run_cli("--dump-session", sid_str, "--dump-max-obs", "5", "--dump-body-max-chars", "120")
        self.assertEqual(dumped_proc.returncode, 0, dumped_proc.stderr)
        payload = json.loads(dumped_proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["read_only"])
        self.assertEqual(payload["session"]["session_id"], sid_str)
        self.assertEqual(len(payload["user_prompts"]), 2)
        self.assertEqual(len(payload["stop_events"]), 2)
        self.assertLessEqual(len(payload["substantive_events"]), 5)
        self.assertEqual(payload["substantive_sampled_from"], 15)
        self.assertEqual(self.store.db_path.read_bytes(), before_bytes)

        bad_uuid = self._run_cli("--dump-session", "not-a-uuid")
        self.assertEqual(bad_uuid.returncode, di.EXIT_USAGE)
        missing_uuid = self._run_cli("--dump-session", str(uuid.uuid4()))
        self.assertEqual(missing_uuid.returncode, di.EXIT_SCOPE_NOT_FOUND)

    # -- ephemeral scopes ------------------------------------------------
    def test_ephemeral_scope_pollution_groups_and_guards(self) -> None:
        store = self.store
        for suffix in ("014wpmiu", "5_cmm1cf", "vzfp6adh"):
            pid = store.project("speak-human-eval-" + suffix)
            sid = store.session(pid, started_at=NOW - 12 * DAY)
            store.observations(sid, 3, NOW - 12 * DAY)
        store.project("distill-eval-02ci811s")
        store.project("tmphyd6crb1")
        keeper = store.project("tmp")
        store.page(keeper, "notes/keep.md", pinned=True)
        busy = store.project("eval-live")
        store.observations(store.session(busy, started_at=NOW - HOUR), 2, NOW - 60 * US)
        store.project("_global")
        store.project("evaluation-service")
        store.project("template-engine")
        store.project("scratch-eval-zz11", workspace="lab")

        summary = self.inspect()["global_scope_pollution"]
        self.assertEqual(summary["total_scopes"], 12)
        self.assertEqual(summary["ephemeral_scope_count"], 8)
        self.assertFalse(summary["details_included"])
        self.assertNotIn("groups", summary)
        self.assertEqual(
            summary["patterns"],
            {"speak-human-eval-*": 3, "tmp*": 2, "distill-eval-*": 1, "eval*": 1, "scratch-eval-*": 1},
        )

        detailed = self.inspect(include_global_scopes=True)["global_scope_pollution"]
        groups = {group["pattern"]: group for group in detailed["groups"]}
        self.assertEqual(detailed["groups"][0]["pattern"], "speak-human-eval-*")
        speak = groups["speak-human-eval-*"]
        self.assertEqual(speak["scopes"], 3)
        self.assertEqual(speak["totals"]["sessions"], 3)
        self.assertEqual(speak["totals"]["open_sessions"], 3)
        self.assertEqual(speak["totals"]["observations"], 9)
        self.assertEqual(speak["totals"]["durable_pages"], 0)
        self.assertEqual(speak["days_since_last_activity"], 12.0)
        self.assertEqual(speak["list_command"], "dream_inspect.py --list-ephemeral 'speak-human-eval-*'")
        self.assertEqual(groups["tmp*"]["scopes_with_durable_or_pinned_pages"], ["default/tmp"])
        self.assertEqual(groups["eval*"]["scopes_recently_active"], 1)
        self.assertEqual(groups["scratch-eval-*"]["workspaces"], ["lab"])
        names = {name for group in detailed["groups"] for name in group["examples"]}
        for real in ("acme-app", "_global", "evaluation-service", "template-engine"):
            self.assertNotIn(real, names)

        def listing(pattern: str, **kwargs: Any) -> Any:
            self.store.commit()
            conn = di.open_readonly(self.store.db_path)
            try:
                result = di.collect_scope_pollution(
                    conn, False, kwargs.pop("extra", ()), ("default", "acme-app"), NOW,
                    NOW - 2 * HOUR, list_pattern=pattern, **kwargs
                )
            finally:
                conn.close()
            return result["_listing"], result["_listing_withheld"]

        rows, withheld = listing("tmp*")
        self.assertEqual(rows, [("default", "tmphyd6crb1")])
        self.assertEqual(
            withheld, {"holds_durable_or_pinned_pages": 1, "recently_active": 0, "unsafe_name": 0}
        )
        rows, _ = listing("tmp*", list_include_durable=True)
        self.assertEqual(rows, [("default", "tmp"), ("default", "tmphyd6crb1")])
        rows, withheld = listing("eval*")
        self.assertEqual(rows, [])
        self.assertEqual(withheld["recently_active"], 1)
        rows, _ = listing("template-*", extra=("template-*",))
        self.assertEqual(rows, [("default", "template-engine")])

    def test_listing_withholds_names_a_shell_loop_cannot_carry(self) -> None:
        self.store.project("tmp-ok")
        self.store.project("tmp-two\nlines")
        self.store.project("tmp-tab\there")
        self.store.project("tmp-fine", workspace="-dash-workspace")
        self.store.commit()
        conn = di.open_readonly(self.store.db_path)
        self.addCleanup(conn.close)
        result = di.collect_scope_pollution(
            conn, False, (), ("default", "acme-app"), NOW, NOW - 2 * HOUR, list_pattern="tmp*"
        )
        self.assertEqual(result["_listing"], [("default", "tmp-ok")])
        self.assertEqual(result["_listing_withheld"]["unsafe_name"], 3)
        self.assertEqual(result["patterns"], {"tmp*": 4})  # still counted in the audit

    def test_current_scope_is_never_an_ephemeral_candidate(self) -> None:
        self.store.project("tmpabcdefgh")
        self.store.project("tmpzzzzzzzz")
        pollution = self.inspect(workspace="default", project="tmpabcdefgh")["global_scope_pollution"]
        self.assertEqual(pollution["patterns"], {"tmp*": 1})

    # -- CLI -------------------------------------------------------------
    def _run_cli(self, *args: str) -> "subprocess.CompletedProcess[str]":
        self.store.commit()
        env = dict(os.environ)
        env.update({"HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"})
        env.pop("AI_MEMORY_DATA_DIR", None)
        env.pop("AI_MEMORY_IGNORE_MARKER", None)
        env.pop("AI_MEMORY_PROJECT_STRATEGY", None)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--data-dir", str(self.store.data_dir)] + list(args),
            capture_output=True, text=True, env=env, timeout=60,
        )

    def test_cli_json_text_sections_and_exit_codes(self) -> None:
        sid = self.store.session(self.pid, started_at=NOW - 30 * DAY)
        self.store.observations(sid, 10, NOW - 29 * DAY)
        self.store.page(self.pid, "notes/a.md", body="x" * 100, pinned=True)
        self.store.project("speak-human-eval-aaaa1111")

        done = self._run_cli("--cwd", str(self.repo), "--include-global-scopes")
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["scope"]["project"], "acme-app")
        self.assertEqual(report["idle_open_sessions"]["high_signal_total"], 1)
        self.assertEqual(report["global_scope_pollution"]["groups"][0]["scopes"], 1)
        self.assertTrue(done.stdout.endswith("\n"))

        only = json.loads(self._run_cli("--cwd", str(self.repo), "--section", "briefing_budget").stdout)
        self.assertIn("briefing_budget", only)
        self.assertIn("scope", only)
        for dropped in ("health", "idle_open_sessions", "page_hygiene", "global_scope_pollution"):
            self.assertNotIn(dropped, only)

        text = self._run_cli("--cwd", str(self.repo), "--format", "text")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("scope: default/acme-app", text.stdout)
        self.assertIn("briefing: OK", text.stdout)

        text_only = self._run_cli("--cwd", str(self.repo), "--format", "text", "--section", "briefing_budget")
        self.assertEqual(text_only.returncode, 0, text_only.stderr)
        self.assertIn("scope: default/acme-app", text_only.stdout)
        self.assertIn("briefing: OK", text_only.stdout)
        for dropped in ("store: schema", "idle open sessions", "hygiene:", "scope pollution:"):
            self.assertNotIn(dropped, text_only.stdout)

        listed = self._run_cli("--cwd", str(self.repo), "--list-ephemeral", "speak-human-eval-*")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "default\tspeak-human-eval-aaaa1111\n")
        unknown = self._run_cli("--cwd", str(self.repo), "--list-ephemeral", "nope-*")
        self.assertEqual(unknown.returncode, di.EXIT_USAGE)
        self.assertEqual(unknown.stdout, "")

        missing_scope = self._run_cli("--cwd", str(self.repo), "--workspace", "default", "--project", "ghost")
        self.assertEqual(missing_scope.returncode, di.EXIT_SCOPE_NOT_FOUND)
        self.assertEqual(json.loads(missing_scope.stdout)["error"], "scope_not_found")

        no_db = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--data-dir", str(self.tmp / "nowhere"), "--cwd", str(self.repo)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(no_db.returncode, di.EXIT_USAGE)
        self.assertEqual(json.loads(no_db.stdout)["error"], "db_not_found")
        self.assertFalse((self.tmp / "nowhere").exists(), "a missing data dir must not be created")


class MinimalSchemaStoreTests(StoreTestsMixin, StoreCase):
    REAL_MIGRATIONS = False

    def test_missing_required_column_is_a_schema_error(self) -> None:
        self.store.conn.execute("ALTER TABLE sessions RENAME COLUMN ended_at TO finished_at")
        with self.assertRaises(di.InspectError) as caught:
            self.inspect()
        self.assertEqual(caught.exception.kind, "schema_mismatch")
        self.assertEqual(caught.exception.exit_code, di.EXIT_SCHEMA)
        self.assertIn("sessions.ended_at", caught.exception.extra["missing"])

    def test_missing_optional_tables_degrade_gracefully(self) -> None:
        self.store.page(self.pid, "notes/a.md")
        for table in ("page_feedback", "links", "auto_improve_runs", "maintenance_scheduler_state"):
            self.store.conn.execute("DROP TABLE {}".format(table))
        report = self.inspect()
        self.assertTrue(report["ok"])
        self.assertFalse(report["page_hygiene"]["feedback_available"])
        self.assertEqual(report["page_hygiene"]["feedback_flagged"], [])
        self.assertFalse(report["page_hygiene"]["unresolved_links"]["available"])
        self.assertNotIn("maintenance_jobs", report["health"])


@unittest.skipUnless(MIGRATIONS_DIR is not None, "ai-memory repository checkout not found")
class RealMigrationStoreTests(StoreTestsMixin, StoreCase):
    """Same behaviour on a database built from the real migration files."""

    REAL_MIGRATIONS = True

    def test_every_column_the_script_reads_exists_after_migrations(self) -> None:
        self.store.commit()
        conn = di.open_readonly(self.store.db_path)
        self.addCleanup(conn.close)
        available = di.check_schema(conn)  # raises on a missing required column
        self.assertEqual(
            sorted(name for name, present in available.items() if not present), [],
            "an optional table/column the script reads no longer exists",
        )


class BriefRendererTests(unittest.TestCase):
    """Ports of the Rust `render_session_brief` tests (ai-memory-hooks router.rs)."""

    @staticmethod
    def _core(path: str, title: str, body: str, pinned: bool = False) -> Dict[str, Any]:
        return {"path": path, "title": title, "body": body, "pinned": pinned}

    def test_render_session_brief_enforces_budget(self) -> None:
        core = [
            self._core("_rules/a.md", "a", "x" * 2_000, pinned=True),
            self._core("_rules/b.md", "b", "never truncated into view"),
        ]
        recent = [{"path": "concepts/q.md", "title": "queue", "kind": "fact",
                   "updated_at": "2026-07-12T00:00:00Z"}]
        sim = di.simulate_session_brief(core, recent, di.BRIEF_BUDGET_MIN)
        out = sim["rendered"].decode("utf-8")
        self.assertIn(di.UNTRUSTED_MEMORY_NOTICE, out)
        self.assertIn("ai-memory:untrusted-history:start", out)
        self.assertIn("ai-memory:untrusted-history:end", out)
        self.assertIn("[truncated by `[briefing] max_chars`]", out)
        self.assertIn("Core pages omitted by budget", out)
        self.assertIn("`_rules/b.md`", out)
        self.assertNotIn("never truncated into view", out)
        self.assertIn("Recently updated pages", out)
        self.assertIn("concepts/q.md", out)
        self.assertEqual([item["status"] for item in sim["statuses"]], ["truncated", "omitted"])

        emoji = [self._core("_rules/e.md", "e", "\U0001f980" * 1_000)]
        rendered = di.simulate_session_brief(emoji, [], di.BRIEF_BUDGET_MIN)["rendered"]
        rendered.decode("utf-8")  # must remain valid UTF-8
        self.assertLessEqual(len(rendered), di.BRIEF_BUDGET_MIN)

        self.assertIsNone(di.simulate_session_brief([], [], di.BRIEF_BUDGET_DEFAULT))

    def test_render_session_brief_never_exceeds_budget(self) -> None:
        core = [
            self._core(
                "_rules/a-realistically-long-page-name-{}.md".format(i), "Rule number {}".format(i),
                di.UNTRUSTED_HISTORY_START * 40 + "y" * di.BRIEF_BUDGET_MAX, pinned=(i == 0),
            )
            for i in range(di.BRIEF_CORE_PAGES_LIMIT)
        ]
        recent = [
            {"path": "concepts/a-recently-updated-page-{}.md".format(i),
             "title": "A recently updated page titled {}".format(i), "kind": "fact",
             "updated_at": "2026-07-12T00:00:00Z"}
            for i in range(di.BRIEF_RECENT_PAGES_LIMIT)
        ]
        for budget in (di.BRIEF_BUDGET_MIN, di.BRIEF_BUDGET_DEFAULT, di.BRIEF_BUDGET_MAX):
            rendered = di.simulate_session_brief(core, recent, budget)["rendered"]
            self.assertLessEqual(len(rendered), budget)
            text = rendered.decode("utf-8")
            self.assertIn(di.UNTRUSTED_MEMORY_NOTICE, text)
            self.assertIn(di.UNTRUSTED_HISTORY_START, text)
            self.assertIn(di.UNTRUSTED_HISTORY_END, text)
            # Page bodies may not smuggle a second fence in.
            self.assertEqual(text.count(di.UNTRUSTED_HISTORY_START), 1)

    def test_scaffold_fits_under_the_budget_floor(self) -> None:
        sim = di.simulate_session_brief([self._core("_rules/a.md", "a", "x")], [], 20_000)
        scaffold = sim["preamble_bytes"] + sim["tail_bytes"]
        self.assertGreaterEqual(di.BRIEF_BUDGET_MIN - scaffold, 500)

    def test_min_budget_is_tight(self) -> None:
        core = [
            self._core("notes/a.md", "A", "中" * 700, pinned=True),
            self._core("_rules/b.md", "B", "b" * 900),
        ]
        recent = [{"path": "notes/r.md", "title": "R", "kind": "note",
                   "updated_at": "2026-07-12T00:00:00.5Z"}]
        needed = di.min_budget_for_full_core(core, recent)
        at = di.simulate_session_brief(core, recent, needed)
        below = di.simulate_session_brief(core, recent, needed - 1)
        self.assertTrue(all(item["status"] == "included" for item in at["statuses"]))
        self.assertFalse(all(item["status"] == "included" for item in below["statuses"]))
        self.assertEqual(di.min_budget_for_full_core([], recent), 0)


class RelativeTimeTests(unittest.TestCase):
    def _matches(self, text: str) -> List[str]:
        return [hit["match"] for hit in di.find_relative_time(text, max_snippets=50)["snippets"]]

    def test_english_phrases(self) -> None:
        for phrase in (
            "yesterday", "Tomorrow", "last week", "next sprint", "this quarter", "2 weeks ago",
            "a few days ago", "earlier this week", "currently", "right now", "as of now",
            "recently", "in 3 days",
        ):
            self.assertEqual(self._matches("We changed it {} for real.".format(phrase)), [phrase], phrase)

    def test_chinese_phrases(self) -> None:
        for phrase in ("昨天", "上周", "下个月", "去年", "前几天", "3天前", "两周后", "目前", "最近", "刚刚", "第二期"):
            self.assertEqual(self._matches("我们{}调整了方案".format(phrase)), [phrase], phrase)

    def test_non_relative_text_is_not_flagged(self) -> None:
        for text in (
            "The retry limit is 5 and the timeout is 30 seconds.",
            "Released on 2026-11-30 as v2.4.0.",
            "这个配置出现在网关里，体现在日志中，前端实现在另一个分支。",
            "2026年之后统一使用新接口。",
            "每个周期在星期一结算，学期内不变。",
            "The nowhere route and the lastWeekTotal field are unrelated.",
            "最近邻检索使用余弦距离。",
        ):
            self.assertEqual(self._matches(text), [], text)

    def test_code_is_skipped_and_dated_lines_are_marked_anchored(self) -> None:
        body = (
            "Use `--since yesterday` to filter.\n"
            "```bash\nrun --since last week\n```\n"
            "~~~\n上周\n~~~\n"
            "As of 2026-12-01 the gateway currently pins v3.\n"
            "The gateway currently pins v3.\n"
        )
        found = di.find_relative_time(body, max_snippets=10)
        self.assertEqual(found["hit_count"], 2)
        self.assertEqual(found["unanchored_hits"], 1)
        self.assertEqual([hit["anchored"] for hit in found["snippets"]], [False, True])
        self.assertEqual(found["snippets"][0]["line"], 9)
        self.assertEqual(found["unanchored_by_class"], {"state": 1})

    def test_snippets_are_bounded(self) -> None:
        body = "\n".join("line {} happened yesterday {}".format(i, "pad " * 80) for i in range(30))
        found = di.find_relative_time(body)
        self.assertEqual(found["hit_count"], 30)
        self.assertEqual(len(found["snippets"]), 3)
        self.assertTrue(all(len(hit["snippet"]) <= 120 for hit in found["snippets"]))


class ScopeResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dream-scope-test-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home = self.tmp / "home"
        self.home.mkdir()

    def _resolve(self, cwd: Path, **kwargs: Any) -> Dict[str, Any]:
        params: Dict[str, Any] = dict(home=self.home, env={}, use_git=False)
        params.update(kwargs)
        return di.resolve_scope(cwd, **params)

    def _repo(self, *parts: str) -> Path:
        repo = self.home.joinpath(*parts)
        (repo / ".git").mkdir(parents=True)
        return repo

    def test_home_marker_with_repo_root_strategy(self) -> None:
        (self.home / ".ai-memory.toml").write_text(
            '# global\nworkspace = "default"\nproject_strategy = "repo-root"\n', encoding="utf-8"
        )
        repo = self._repo("src", "showmaker-runtime")
        nested = repo / "packages" / "api"
        nested.mkdir(parents=True)
        scope = self._resolve(nested)
        self.assertEqual((scope["workspace"], scope["project"]), ("default", "showmaker-runtime"))
        self.assertEqual(scope["strategy"], "repo-root")
        self.assertEqual(scope["repo_root"], str(repo))
        self.assertEqual(scope["config_source"], str(self.home / ".ai-memory.toml"))
        # `repo_root` spelling is accepted too.
        (self.home / ".ai-memory.toml").write_text('project_strategy = "repo_root"\n', encoding="utf-8")
        self.assertEqual(self._resolve(nested)["project"], "showmaker-runtime")

    def test_repo_root_strategy_follows_a_worktree_to_the_main_repository(self) -> None:
        (self.home / ".ai-memory.toml").write_text('project_strategy = "repo-root"\n', encoding="utf-8")
        main = self._repo("src", "main-repo")
        admin = main / ".git" / "worktrees" / "feature"
        admin.mkdir(parents=True)
        (admin / "commondir").write_text("../..\n", encoding="utf-8")
        worktree = self.home / "src" / "feature-checkout"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: {}\n".format(admin), encoding="utf-8")
        scope = self._resolve(worktree / ".")
        self.assertEqual(scope["project"], "main-repo")
        self.assertEqual(scope["repo_root"], str(main))

    def test_marker_project_pin_and_workspace_only_basename(self) -> None:
        repo = self._repo("src", "checkout-dir")
        (repo / ".ai-memory.toml").write_text(
            'workspace = "acme"\nproject = "pinned-name"\n', encoding="utf-8"
        )
        (repo / "sub").mkdir()
        scope = self._resolve(repo / "sub")
        self.assertEqual((scope["workspace"], scope["project"]), ("acme", "pinned-name"))
        self.assertEqual(scope["strategy"], "marker-project")

        (repo / ".ai-memory.toml").write_text('workspace = "acme"\n', encoding="utf-8")
        scope = self._resolve(repo / "sub")
        self.assertEqual((scope["workspace"], scope["project"]), ("acme", "sub"))
        self.assertEqual(scope["strategy"], "basename")

    def test_capture_only_marker_is_transparent(self) -> None:
        (self.home / ".ai-memory.toml").write_text(
            'workspace = "team"\nproject_strategy = "repo-root"\n[briefing]\nmax_chars = 6000\n',
            encoding="utf-8",
        )
        repo = self._repo("src", "app")
        (repo / ".ai-memory.toml").write_text('[capture]\nignore_paths = ["secrets/**"]\n', encoding="utf-8")
        scope = self._resolve(repo)
        self.assertEqual(scope["config_source"], str(self.home / ".ai-memory.toml"))
        self.assertEqual((scope["workspace"], scope["project"]), ("team", "app"))
        self.assertEqual(di.parse_marker_flag(scope["_marker_text"], "max_chars"), "6000")

    def test_no_marker_falls_back_with_a_warning(self) -> None:
        repo = self._repo("src", "plain")
        nested = repo / "deep"
        nested.mkdir()
        scope = self._resolve(nested)
        self.assertEqual((scope["workspace"], scope["project"]), ("default", "plain"))
        self.assertEqual(scope["strategy"], "main-repo-root-fallback")
        self.assertIsNone(scope["config_source"])
        self.assertTrue(any("basename" in warning for warning in scope["warnings"]))
        loose = self.home / "notes"
        loose.mkdir()
        self.assertEqual(self._resolve(loose)["project"], "notes")

    def test_checkout_outside_home_ignores_markers_above_its_root(self) -> None:
        outer = self.tmp / "outside"
        repo = outer / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        (outer / ".ai-memory.toml").write_text('workspace = "wrong"\n', encoding="utf-8")
        scope = self._resolve(repo / "src")
        self.assertEqual(scope["workspace"], "default")
        self.assertIsNone(scope["config_source"])
        (repo / ".ai-memory.toml").write_text('workspace = "right"\n', encoding="utf-8")
        self.assertEqual(self._resolve(repo / "src")["workspace"], "right")

    def test_flags_env_and_ignore_marker(self) -> None:
        (self.home / ".ai-memory.toml").write_text('workspace = "marker-ws"\n', encoding="utf-8")
        repo = self._repo("src", "app")
        nested = repo / "pkg"
        nested.mkdir()
        scope = self._resolve(nested, workspace="w", project="p")
        self.assertEqual((scope["workspace"], scope["project"], scope["strategy"]), ("w", "p", "explicit"))
        self.assertEqual(scope["warnings"], [])
        half = self._resolve(nested, project="p")
        self.assertEqual(half["workspace"], "marker-ws")
        self.assertTrue(any("both together" in warning for warning in half["warnings"]))
        # Install-wide default strategy applies when the marker names none.
        scope = self._resolve(nested, env={"AI_MEMORY_PROJECT_STRATEGY": "repo-root"})
        self.assertEqual((scope["project"], scope["strategy"]), ("app", "repo-root"))
        ignored = self._resolve(nested, env={"AI_MEMORY_IGNORE_MARKER": "1"})
        self.assertEqual(ignored["workspace"], "default")
        self.assertIsNone(ignored["config_source"])

    def test_marker_line_parsing_matches_the_cli(self) -> None:
        text = (
            '  workspace = "acme" # trailing\nworkspaces = "nope"\nproject="svc"\n'
            "[briefing]\ninject_on_session_start = YeS\nmax_chars = 4000 # budget\n"
            'default_global = "true"\n'
        )
        self.assertEqual(di.parse_marker_key(text, "workspace"), "acme")
        self.assertEqual(di.parse_marker_key(text, "project"), "svc")
        self.assertIsNone(di.parse_marker_key(text, "project_strategy"))
        self.assertEqual(di.parse_marker_flag(text, "max_chars"), "4000")
        self.assertEqual(di.parse_marker_flag(text, "default_global"), "true")
        self.assertTrue(di.is_truthy(di.parse_marker_flag(text, "inject_on_session_start")))
        self.assertFalse(di.is_truthy("false"))
        self.assertFalse(di.is_truthy(None))

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_real_git_repository_and_worktree(self) -> None:
        (self.home / ".ai-memory.toml").write_text('project_strategy = "repo-root"\n', encoding="utf-8")
        repo = self.home / "src" / "real-repo"
        repo.mkdir(parents=True)
        env = dict(os.environ)
        env.update({
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(self.home),
            "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        })

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo)] + list(args), check=True, env=env,
                           capture_output=True, timeout=30)

        git("init", "-q")
        nested = repo / "a" / "b"
        nested.mkdir(parents=True)
        self.assertEqual(self._resolve(nested, use_git=True)["project"], "real-repo")
        git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "init")
        worktree = self.home / "src" / "wt-checkout"
        git("worktree", "add", "-q", str(worktree), "-b", "wt")
        self.assertEqual(self._resolve(worktree, use_git=True)["project"], "real-repo")
        self.assertEqual(self._resolve(worktree, use_git=False)["project"], "real-repo")
        self.assertEqual(self._resolve(self.home, use_git=True)["strategy"], "main-repo-root-fallback")


class SmallUnitTests(unittest.TestCase):
    def test_default_data_dir_per_platform(self) -> None:
        env = {"HOME": "/home/u"}
        self.assertEqual(
            di.default_data_dir(env, "darwin"), Path("/home/u/Library/Application Support/ai-memory")
        )
        self.assertEqual(di.default_data_dir(env, "linux"), Path("/home/u/.local/share/ai-memory"))
        self.assertEqual(
            di.default_data_dir({"HOME": "/home/u", "XDG_DATA_HOME": "/data"}, "linux"),
            Path("/data/ai-memory"),
        )
        self.assertEqual(
            di.default_data_dir({"HOME": "/home/u", "AI_MEMORY_DATA_DIR": "/srv/mem"}, "darwin"),
            Path("/srv/mem"),
        )

    def test_timestamps_and_ids_render_like_the_server(self) -> None:
        self.assertEqual(di.iso(0), "1970-01-01T00:00:00Z")
        self.assertEqual(di.iso(1_123_000), "1970-01-01T00:00:01.123Z")
        self.assertEqual(di.iso(1_000_001), "1970-01-01T00:00:01.000001Z")
        self.assertIsNone(di.iso(None))
        raw = uuid.UUID("01a1f25a-faf4-7691-bcaf-1cc8b69f30ed")
        self.assertEqual(di.uuid_str(raw.bytes), "01a1f25a-faf4-7691-bcaf-1cc8b69f30ed")
        self.assertIsNone(di.uuid_str(b"short"))
        self.assertEqual(di.normalize_uuid("01A1F25AFAF47691BCAF1CC8B69F30ED"), str(raw))

    def test_classify_ephemeral(self) -> None:
        cases = {
            "speak-human-eval-5_cmm1cf": "speak-human-eval-*",
            "distill-eval-02ci811s": "distill-eval-*",
            "skill-evals-abcd": "skill-eval-*",
            "tmp": "tmp*",
            "tmphyd6crb1": "tmp*",
            "tmp.Xa81kd0Zq2": "tmp*",
            "tmp-scratch": "tmp*",
            "eval": "eval*",
            "evals": "eval*",
            "eval-2026": "eval*",
            "pytest-of-reed": "pytest-*",
            "pytest-12": "pytest-*",
            "_global": None,
            "showmaker-runtime": None,
            "evaluation-service": None,
            "template-engine": None,
            "tmpl": None,
            "medieval-wiki": None,
            "ai-memory": None,
        }
        for name, expected in cases.items():
            self.assertEqual(di.classify_ephemeral(name), expected, name)
        self.assertEqual(di.classify_ephemeral("bench-7", ("bench-*",)), "bench-*")
        self.assertIsNone(di.classify_ephemeral("_global", ("*",)))

    def test_minimal_toml_parser_and_allowlist(self) -> None:
        parsed = di._parse_toml_minimal(
            'bind = "127.0.0.1:1"\n# comment\n[auto_improve]\nrequire_approval = true # x\n'
            "min_observations = 8\n[auto_improve.scheduler]\ninterval_secs = 3_600\n"
            '[decay]\nlambda = 0.02\n[handoff]\nauto = "inject"\nlist = ["a", "b"]\n'
        )
        self.assertEqual(parsed["auto_improve.require_approval"], True)
        self.assertEqual(parsed["auto_improve.min_observations"], 8)
        self.assertEqual(parsed["auto_improve.scheduler.interval_secs"], 3600)
        self.assertEqual(parsed["decay.lambda"], 0.02)
        self.assertEqual(parsed["handoff.auto"], "inject")
        self.assertNotIn("handoff.list", parsed)
        self.assertNotIn("bind", di.SAFE_CONFIG_KEYS)
        self.assertFalse(any("auth" in key or "token" in key for key in di.SAFE_CONFIG_KEYS))

    def test_title_normalisation(self) -> None:
        self.assertEqual(di.normalize_title("  Redis — Timeouts! "), di.normalize_title("redis — timeouts"))
        self.assertEqual(di.normalize_title("TAPD 工单：验收（流转）"), "tapd 工单 验收 流转")


def _rust_str_const(source: str, name: str) -> str:
    match = re.search(r"const\s+" + re.escape(name) + r"\s*:\s*&str\s*=\s*\"", source)
    assert match, name
    index = match.end()
    out: List[str] = []
    while source[index] != '"':
        char = source[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        escaped = source[index + 1]
        if escaped == "n":
            out.append("\n")
        elif escaped == "t":
            out.append("\t")
        elif escaped in "\"\\'":
            out.append(escaped)
        elif escaped == "\n":  # line continuation: skip the newline + indentation
            index += 2
            while source[index] in " \t\r\n":
                index += 1
            continue
        else:
            raise AssertionError("unhandled escape in {}: \\{}".format(name, escaped))
        index += 2
    return "".join(out)


def _rust_usize_const(source: str, name: str) -> int:
    match = re.search(r"const\s+" + re.escape(name) + r"\s*:\s*\w+\s*=\s*([0-9_]+)\s*;", source)
    assert match, name
    return int(match.group(1).replace("_", ""))


@unittest.skipUnless(REPO_ROOT is not None, "ai-memory repository checkout not found")
class SourceDriftTests(unittest.TestCase):
    """The script mirrors Rust constants; fail loudly when the source moves."""

    @classmethod
    def setUpClass(cls) -> None:
        assert REPO_ROOT is not None
        cls.router = (REPO_ROOT / "crates/ai-memory-hooks/src/router.rs").read_text(encoding="utf-8")
        cls.cli = (REPO_ROOT / "crates/ai-memory-cli/src/cli.rs").read_text(encoding="utf-8")

    def _read(self, relative: str) -> str:
        assert REPO_ROOT is not None
        return (REPO_ROOT / relative).read_text(encoding="utf-8")

    def test_brief_renderer_constants_match_router_rs(self) -> None:
        for name in (
            "UNTRUSTED_HISTORY_START", "UNTRUSTED_HISTORY_END", "BRIEF_AGENT_FOOTER",
            "BRIEF_OMITTED_HEADER", "BRIEF_RECENT_HEADER", "BRIEF_TRUNCATED_NOTICE",
            "BRIEF_PREAMBLE_TITLE", "BRIEF_PREAMBLE_BOUNDARY",
        ):
            self.assertEqual(getattr(di, name), _rust_str_const(self.router, name), name)
        for name in (
            "BRIEF_BUDGET_DEFAULT", "BRIEF_BUDGET_MIN", "BRIEF_BUDGET_MAX",
            "BRIEF_CORE_PAGES_LIMIT", "BRIEF_RECENT_PAGES_LIMIT",
        ):
            self.assertEqual(getattr(di, name), _rust_usize_const(self.router, name), name)
        self.assertEqual(
            di.UNTRUSTED_MEMORY_NOTICE,
            _rust_str_const(self._read("crates/ai-memory-core/src/workstream.rs"), "UNTRUSTED_MEMORY_NOTICE"),
        )
        self.assertIn('" \U0001f4cc"', self.router)  # the pin suffix in page headers

    def test_brief_core_page_query_still_has_the_mirrored_shape(self) -> None:
        reader = re.sub(r"\s+", " ", self._read("crates/ai-memory-store/src/reader.rs").replace("\\\n", ""))
        for fragment in (
            "path GLOB '_rules/*'",
            "(pinned = 1 AND path NOT GLOB '_slots/*')",
            "ORDER BY pinned DESC, path ASC",
            "expires_at IS NULL OR",
            "f.kind IN ('stale', 'wrong')",
        ):
            self.assertIn(fragment, reader, fragment)

    def test_cli_flags_used_in_generated_commands_exist(self) -> None:
        finalize = self.cli[self.cli.index("pub struct FinalizeSessionArgs"):]
        finalize = finalize[: finalize.index("\n}\n")]
        for field in ("pub agent:", "pub workspace:", "pub project:", "pub session_id:", "pub json:"):
            self.assertIn(field, finalize, field)
        self.assertIn('conflicts_with = "session_id"', finalize)  # --all vs --session-id
        purge = self.cli[self.cli.index("pub struct PurgeProjectArgs"):]
        purge = purge[: purge.index("\n}\n")]
        for field in ("pub workspace:", "pub project:", "pub confirm:"):
            self.assertIn(field, purge, field)

    def test_misc_mirrored_values(self) -> None:
        core_lib = self._read("crates/ai-memory-core/src/lib.rs")
        self.assertEqual(di.DEFAULT_WORKSPACE, _rust_str_const(core_lib, "DEFAULT_WORKSPACE_NAME"))
        self.assertEqual(di.GLOBAL_SCOPE_PROJECT, _rust_str_const(core_lib, "GLOBAL_SCOPE_PROJECT"))
        self.assertEqual(
            di.AUTO_IMPROVE_CLAIM_MAX_ATTEMPTS,
            _rust_usize_const(self._read("crates/ai-memory-store/src/auto_improve.rs"), "AUTO_IMPROVE_CLAIM_MAX_ATTEMPTS"),
        )
        hook = self._read("crates/ai-memory-cli/src/commands/hook.rs")
        self.assertIn("matches!(agent_kind, AgentKind::Devin | AgentKind::Zcode)", hook)
        marker = self._read("crates/ai-memory-cli/src/marker.rs")
        self.assertIn('["default_global", "inject_on_session_start", "max_chars"]', marker)
        self.assertIn('"1" | "true" | "yes" | "on"', marker)

    def _skill_docs(self) -> str:
        paths = [SKILL_DIR / "SKILL.md"] + sorted((SKILL_DIR / "references").glob("*.md"))
        return "\n".join(path.read_text(encoding="utf-8") for path in paths)

    def test_every_tool_and_subcommand_named_in_the_skill_exists(self) -> None:
        docs = self._skill_docs()
        server = self._read("crates/ai-memory-mcp/src/server.rs")
        tools = set(re.findall(r"\bmemory_[a-z_]+\b", docs))
        self.assertGreaterEqual(len(tools), 7)
        for tool in sorted(tools):
            self.assertIn("async fn {}(".format(tool), server, tool)
        # Commands as written in code spans and code blocks, not prose.
        subcommands = set(re.findall(r"(?m)(?:`|^\s+)ai-memory ([a-z]+(?:-[a-z]+)*)", docs))
        self.assertGreaterEqual(len(subcommands), 10, sorted(subcommands))
        for name in sorted(subcommands):
            variant = "".join(part.capitalize() for part in name.split("-"))
            self.assertTrue(
                re.search(r"\n    {}[ ({{]".format(variant), self.cli),
                "`ai-memory {}` is not a CLI subcommand".format(name),
            )

    def test_tool_arguments_named_in_the_skill_exist(self) -> None:
        server = self._read("crates/ai-memory-mcp/src/server.rs")

        def fields(struct: str) -> str:
            body = server[server.index("struct {} {{".format(struct)):]
            return body[: body.index("\n}\n")]

        expected = {
            "LintArgs": ("dry_run", "no_llm", "project", "workspace"),
            "SweepArgs": ("dry_run", "project", "workspace"),
            "AutoImproveArgs": ("session_id", "project", "workspace"),
            "ReadSessionObservationsArgs": (
                "session_id", "kinds", "limit", "offset", "query", "body_max_chars",
            ),
            "ReadPageArgs": ("path", "include_related", "project", "workspace"),
            "WritePageArgs": (
                "path", "body", "title", "tier", "tags", "pinned", "expires_at", "scope",
            ),
            "DeletePageArgs": ("path", "project", "workspace"),
        }
        for struct, names in expected.items():
            body = fields(struct)
            for name in names:
                self.assertRegex(body, r"\n    {}: ".format(name), "{}.{}".format(struct, name))
        # The contract Phase 3 depends on: a rewrite replaces tier and pin.
        self.assertIn('args.tier.as_deref().unwrap_or("semantic")', server)
        self.assertIn("pinned: args.pinned,", server)
        for status in ('"status": "pending"', '"status": "approved"', '"status": "conflict"'):
            self.assertIn(status, server)

    def test_project_scope_contract_matches_the_managed_skills(self) -> None:
        managed = self._read(
            "crates/ai-memory-core/src/routing_skills/ai-memory-learning-maintenance/SKILL.md"
        )
        skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        for line in managed.splitlines():
            if line.startswith("- **Session-aware MCP clients**") or line.startswith(
                "This rule applies only to project-scoped calls."
            ):
                self.assertIn(line, skill)
        static = next(
            line for line in managed.splitlines() if line.startswith("- **Static MCP clients**")
        )
        self.assertIn(static.split(" Read the exact names")[0], skill)
        self.assertIn("never rely on the server's last active project", skill)


class SkillPackagingTests(unittest.TestCase):
    """The skill directory itself: frontmatter, line endings, executables."""

    def test_skill_md_frontmatter(self) -> None:
        raw = (SKILL_DIR / "SKILL.md").read_bytes()
        self.assertNotIn(b"\r", raw, "LF line endings only")
        self.assertTrue(raw.endswith(b"\n") and not raw.endswith(b"\n\n"), "exactly one trailing newline")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("---\n"))
        frontmatter = text[4: text.index("\n---\n", 4)]
        fields = dict(
            (line.split(":", 1)[0], line.split(":", 1)[1].strip())
            for line in frontmatter.splitlines() if re.match(r"^[a-z-]+:", line)
        )
        self.assertEqual(fields["name"], "ai-memory-dream")
        self.assertEqual(fields["name"], SKILL_DIR.name)
        description = json.loads(fields["description"]) if fields["description"].startswith('"') else fields["description"]
        self.assertGreater(len(description), 80)
        self.assertLessEqual(len(description), 1024)
        self.assertNotIn("<", description)
        for trigger in ("/ai-memory-dream", "整理记忆", "memory consolidation", "fix memory rot"):
            self.assertIn(trigger, description)
        # Hosts truncate long descriptions; the triggers and exclusions must survive.
        head = description[:300]
        self.assertIn("/ai-memory-dream", head)
        self.assertIn("整理记忆", head)
        self.assertIn("Not for", description[:420])
        for sibling in (
            "ai-memory-retrieval", "ai-memory-durable-pages", "ai-memory-handoff",
            "ai-memory-learning-maintenance",
        ):
            self.assertIn(sibling, description)
        self.assertNotIn("ai-memory-managed: routing-skill", text, "not one of the six managed routing skills")

    def test_referenced_files_exist_and_script_is_executable(self) -> None:
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        for relative in set(re.findall(r"\b((?:scripts|references|tests)/[A-Za-z0-9_.\-/]+\.[a-z]+)", text)):
            self.assertTrue((SKILL_DIR / relative).is_file(), relative)
        self.assertTrue(os.access(str(SCRIPT), os.X_OK), "dream_inspect.py must be executable")
        self.assertTrue(SCRIPT.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n"))
        for path in SKILL_DIR.rglob("*"):
            if path.is_file() and path.suffix in (".md", ".py"):
                data = path.read_bytes()
                self.assertNotIn(b"\r", data, str(path))
                self.assertTrue(data.endswith(b"\n"), str(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
