"""Independent backend/DB/API regression checks for C2, R2, R4, and R5.

Runs strictly against isolated temporary directories and ephemeral port 0.
Never touches the target project's data/ directory or live port 18650.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path

DEFAULT_TARGET = Path(__file__).resolve().parents[2]
WORKBENCH_DIR = Path(os.environ.get("WORKBENCH_DIR") or DEFAULT_TARGET).resolve()
if str(WORKBENCH_DIR) not in sys.path:
    sys.path.insert(0, str(WORKBENCH_DIR))

import db  # noqa: E402
import server  # noqa: E402

# 固定日期仅用于注入型单元测试（today=INJECTED_BASE_DATE），确保时间边界可确定复现
INJECTED_BASE_DATE = date(2026, 12, 13)
INJECTED_TODAY = INJECTED_BASE_DATE.isoformat()
SHIFTED_DATE = (INJECTED_BASE_DATE + timedelta(days=12)).isoformat()


class IsolatedWorkbenchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="reverify-backend-"))
        self.db_path = self.tmp / "workbench.db"
        self.ctx = server.AppContext(self.db_path, web_dir=WORKBENCH_DIR / "web")
        db.init_db(self.ctx.db_path, today=INJECTED_BASE_DATE)
        self.httpd = server.create_server(self.ctx, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp)

    def api_call(self, method: str, path: str, body=None):
        headers = {}
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            con.request(method, path, body=raw, headers=headers)
            resp = con.getresponse()
            data = resp.read().decode("utf-8")
            parsed = json.loads(data) if data else {}
            return resp.status, parsed
        finally:
            con.close()

    def first_mistake_id(self) -> int:
        status, data = self.api_call("GET", "/api/mistakes")
        self.assertEqual(status, 200)
        self.assertTrue(data["items"])
        return int(data["items"][0]["id"])


class TestC2DoubleCountAndMigration(IsolatedWorkbenchTestCase):
    def test_c2_review_log_study_true_no_double_count_db(self) -> None:
        mid = self.first_mistake_id()
        before = db.get_dashboard(self.db_path, today=INJECTED_BASE_DATE)["today_study_minutes"]
        result = db.add_review(
            self.db_path,
            mid,
            "good",
            spent_minutes=15,
            note="独立做出",
            log_study=True,
            today=INJECTED_BASE_DATE,
        )
        self.assertIn("study_log", result)
        after = db.get_dashboard(self.db_path, today=INJECTED_BASE_DATE)["today_study_minutes"]
        self.assertEqual(after - before, 15, f"不应双倍计入：before={before}, after={after}")

    def test_c2_review_log_study_true_no_double_count_api(self) -> None:
        mid = self.first_mistake_id()
        st0, d0 = self.api_call("GET", "/api/dashboard")
        self.assertEqual(st0, 200)
        st_rev, rev = self.api_call(
            "POST",
            f"/api/mistakes/{mid}/review",
            {"result": "good", "spent_minutes": 12, "note": "API 复盘", "log_study": True},
        )
        self.assertEqual(st_rev, 200)
        self.assertIn("study_log", rev)
        st1, d1 = self.api_call("GET", "/api/dashboard")
        self.assertEqual(st1, 200)
        delta = d1["today_study_minutes"] - d0["today_study_minutes"]
        self.assertEqual(delta, 12, f"HTTP 接口复盘耗时不应双计：delta={delta}")

    def test_c2_review_mixed_logged_and_unlogged(self) -> None:
        st, listing = self.api_call("GET", "/api/mistakes")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(listing["items"]), 2)
        m1 = listing["items"][0]["id"]
        m2 = listing["items"][1]["id"]

        d0 = db.get_dashboard(self.db_path, today=INJECTED_BASE_DATE)
        db.add_review(
            self.db_path, m1, "good", spent_minutes=15, log_study=True, today=INJECTED_BASE_DATE
        )
        db.add_review(
            self.db_path, m2, "hard", spent_minutes=10, log_study=False, today=INJECTED_BASE_DATE
        )
        d1 = db.get_dashboard(self.db_path, today=INJECTED_BASE_DATE)

        delta = d1["today_study_minutes"] - d0["today_study_minutes"]
        self.assertGreaterEqual(delta, 15)
        self.assertLessEqual(delta, 25, f"不应将已入账的 15m 重复计为 40m：delta={delta}")
        self.assertEqual(
            d1["today_study_log_minutes"] - d0["today_study_log_minutes"],
            15,
        )

    def test_c2_legacy_v1_db_migration(self) -> None:
        legacy_db = self.tmp / "legacy_v1.db"
        stamp = f"{INJECTED_TODAY} 09:00:00"
        con = sqlite3.connect(str(legacy_db))
        try:
            con.executescript(
                """
                PRAGMA foreign_keys=ON;
                CREATE TABLE schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE mistakes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    question_type TEXT NOT NULL DEFAULT '解答题',
                    source TEXT NOT NULL DEFAULT '',
                    difficulty INTEGER NOT NULL DEFAULT 3 CHECK(difficulty BETWEEN 1 AND 5),
                    stem TEXT NOT NULL,
                    wrong_attempt TEXT NOT NULL DEFAULT '',
                    solution TEXT NOT NULL DEFAULT '',
                    key_takeaway TEXT NOT NULL DEFAULT '',
                    error_tags TEXT NOT NULL DEFAULT '[]',
                    images TEXT NOT NULL DEFAULT '[]',
                    mastery_status TEXT NOT NULL DEFAULT 'unmastered',
                    review_stage INTEGER NOT NULL DEFAULT 0,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    consecutive_correct INTEGER NOT NULL DEFAULT 0,
                    last_reviewed_at TEXT,
                    next_review_date TEXT NOT NULL,
                    is_starred INTEGER NOT NULL DEFAULT 0,
                    is_demo INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE mistake_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mistake_id INTEGER NOT NULL REFERENCES mistakes(id) ON DELETE CASCADE,
                    result TEXT NOT NULL,
                    prev_status TEXT NOT NULL,
                    new_status TEXT NOT NULL,
                    prev_stage INTEGER NOT NULL,
                    new_stage INTEGER NOT NULL,
                    spent_minutes INTEGER NOT NULL DEFAULT 0 CHECK(spent_minutes >= 0),
                    note TEXT NOT NULL DEFAULT '',
                    reviewed_at TEXT NOT NULL
                );
                CREATE TABLE daily_plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_date TEXT NOT NULL,
                    title TEXT NOT NULL,
                    subject TEXT NOT NULL DEFAULT '综合',
                    category TEXT NOT NULL DEFAULT '刷题',
                    priority INTEGER NOT NULL DEFAULT 2 CHECK(priority BETWEEN 1 AND 3),
                    planned_minutes INTEGER NOT NULL DEFAULT 45 CHECK(planned_minutes >= 0),
                    actual_minutes INTEGER NOT NULL DEFAULT 0 CHECK(actual_minutes >= 0),
                    status TEXT NOT NULL DEFAULT 'todo',
                    note TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    is_demo INTEGER NOT NULL DEFAULT 0,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE study_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    study_date TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    chapter TEXT NOT NULL DEFAULT '',
                    activity_type TEXT NOT NULL DEFAULT '刷题',
                    duration_minutes INTEGER NOT NULL CHECK(duration_minutes > 0 AND duration_minutes <= 1440),
                    problem_count INTEGER NOT NULL DEFAULT 0 CHECK(problem_count >= 0),
                    efficiency INTEGER NOT NULL DEFAULT 4 CHECK(efficiency BETWEEN 1 AND 5),
                    summary TEXT NOT NULL DEFAULT '',
                    plan_id INTEGER REFERENCES daily_plans(id) ON DELETE SET NULL,
                    is_demo INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE syllabus_progress (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    exam_scopes TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    round1_status TEXT NOT NULL DEFAULT 'not_started',
                    round2_status TEXT NOT NULL DEFAULT 'not_started',
                    round3_status TEXT NOT NULL DEFAULT 'not_started',
                    mastery_percent INTEGER NOT NULL DEFAULT 0 CHECK(mastery_percent BETWEEN 0 AND 100),
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(subject, chapter)
                );
                """
            )
            con.execute("INSERT INTO schema_meta(key, value) VALUES ('schema_version', '1')")
            con.execute(
                "INSERT INTO app_settings(key, value, updated_at) VALUES ('seed_status', 'cleared', ?)",
                (stamp,),
            )
            con.execute(
                "INSERT INTO mistakes(id, title, subject, chapter, stem, next_review_date, created_at, updated_at)"
                " VALUES (1, '旧库错题', '高等数学', '函数、极限与连续', '$x^2$', ?, ?, ?)",
                (INJECTED_TODAY, stamp, stamp),
            )
            con.execute(
                "INSERT INTO mistake_reviews(id, mistake_id, result, prev_status, new_status, prev_stage,"
                " new_stage, spent_minutes, note, reviewed_at)"
                " VALUES (1, 1, 'hard', 'unmastered', 'reviewing', 0, 1, 8, '旧记录', ?)",
                (stamp,),
            )
            con.execute(
                "INSERT INTO daily_plans(id, plan_date, title, created_at, updated_at)"
                " VALUES (1, ?, '旧计划', ?, ?)",
                (INJECTED_TODAY, stamp, stamp),
            )
            con.execute(
                "INSERT INTO study_logs(id, study_date, subject, duration_minutes, created_at, updated_at)"
                " VALUES (1, ?, '高等数学', 40, ?, ?)",
                (INJECTED_TODAY, stamp, stamp),
            )
            con.commit()
        finally:
            con.close()

        db.init_db(legacy_db, today=INJECTED_BASE_DATE)

        self.assertIsNotNone(db.get_mistake(legacy_db, 1))
        self.assertEqual(len(db.list_reviews(legacy_db, 1)), 1)
        self.assertEqual(db.list_plans(legacy_db, plan_date=INJECTED_TODAY)["summary"]["total"], 1)
        self.assertEqual(db.list_study_logs(legacy_db, study_date=INJECTED_TODAY)["total_minutes"], 40)

        baseline = db.get_dashboard(legacy_db, today=INJECTED_BASE_DATE)["today_study_minutes"]
        db.add_review(legacy_db, 1, "good", spent_minutes=15, log_study=True, today=INJECTED_BASE_DATE)
        after = db.get_dashboard(legacy_db, today=INJECTED_BASE_DATE)["today_study_minutes"]
        self.assertEqual(after - baseline, 15, f"旧库迁移后复盘不应双计：baseline={baseline}, after={after}")

    def test_c2_backup_round_trip_preserves_no_double_count(self) -> None:
        st, listing = self.api_call("GET", "/api/mistakes")
        self.assertEqual(st, 200)
        m1 = listing["items"][0]["id"]
        m2 = listing["items"][1]["id"]

        db.add_review(self.db_path, m1, "good", spent_minutes=15, log_study=True, today=INJECTED_BASE_DATE)
        db.add_review(self.db_path, m2, "hard", spent_minutes=10, log_study=False, today=INJECTED_BASE_DATE)
        before = db.get_dashboard(self.db_path, today=INJECTED_BASE_DATE)["today_study_minutes"]

        exported = db.export_backup(self.db_path)

        db_path2 = self.tmp / "roundtrip.db"
        backups_dir = self.tmp / "roundtrip_backups"
        db.init_db(db_path2, today=INJECTED_BASE_DATE)
        res = db.import_backup(db_path2, exported, backups_dir)
        self.assertTrue(res["restored"])

        after = db.get_dashboard(db_path2, today=INJECTED_BASE_DATE)["today_study_minutes"]
        self.assertEqual(after, before, f"备份恢复前后今日总时长不一致：before={before}, after={after}")

    def test_c2_legacy_backup_json_import_compatible(self) -> None:
        mid = self.first_mistake_id()
        db.add_review(self.db_path, mid, "good", spent_minutes=15, log_study=True, today=INJECTED_BASE_DATE)
        exported = db.export_backup(self.db_path)

        v1_review_cols = {
            "id", "mistake_id", "result", "prev_status", "new_status",
            "prev_stage", "new_stage", "spent_minutes", "note", "reviewed_at",
        }
        exported["tables"]["mistake_reviews"] = [
            {k: v for k, v in row.items() if k in v1_review_cols}
            for row in exported["tables"]["mistake_reviews"]
        ]

        db_path2 = self.tmp / "legacy_import.db"
        db.init_db(db_path2, today=INJECTED_BASE_DATE)
        res = db.import_backup(db_path2, exported, self.tmp / "legacy_backups")
        self.assertTrue(res["restored"])
        self.assertEqual(
            res["counts"]["mistake_reviews"],
            len(exported["tables"]["mistake_reviews"]),
        )


class TestR2AndR4PlanStudyLink(IsolatedWorkbenchTestCase):
    def test_r2_patch_plan_date_persists(self) -> None:
        st, created = self.api_call(
            "POST",
            "/api/plans",
            {"plan_date": INJECTED_TODAY, "title": "测试改期计划", "planned_minutes": 45},
        )
        self.assertEqual(st, 201)
        pid = created["plan"]["id"]

        new_date = SHIFTED_DATE
        st_patch, updated = self.api_call("PATCH", f"/api/plans/{pid}", {"plan_date": new_date})
        self.assertEqual(st_patch, 200)
        self.assertEqual(updated["plan"]["plan_date"], new_date)

        _, old_list = self.api_call("GET", f"/api/plans?date={INJECTED_TODAY}")
        _, new_list = self.api_call("GET", f"/api/plans?date={new_date}")
        self.assertNotIn(pid, [p["id"] for p in old_list["items"]])
        self.assertIn(pid, [p["id"] for p in new_list["items"]])

    def test_r4_delete_linked_study_log_decrements_plan_actual_minutes(self) -> None:
        st, pl = self.api_call(
            "POST",
            "/api/plans",
            {"plan_date": INJECTED_TODAY, "title": "高数刷题", "planned_minutes": 60},
        )
        self.assertEqual(st, 201)
        pid = pl["plan"]["id"]
        self.assertEqual(pl["plan"]["actual_minutes"], 0)

        st_log, sl = self.api_call(
            "POST",
            "/api/study-logs",
            {
                "study_date": INJECTED_TODAY,
                "subject": "高等数学",
                "duration_minutes": 25,
                "plan_id": pid,
            },
        )
        self.assertEqual(st_log, 201)
        lid = sl["study_log"]["id"]

        _, pls1 = self.api_call("GET", f"/api/plans?date={INJECTED_TODAY}")
        actual1 = next(p["actual_minutes"] for p in pls1["items"] if p["id"] == pid)
        self.assertEqual(actual1, 25)

        st_del, _ = self.api_call("DELETE", f"/api/study-logs/{lid}")
        self.assertEqual(st_del, 200)

        _, pls2 = self.api_call("GET", f"/api/plans?date={INJECTED_TODAY}")
        actual2 = next(p["actual_minutes"] for p in pls2["items"] if p["id"] == pid)
        self.assertEqual(actual2, 0, f"删除关联学习记录应回扣计划实际用时：actual2={actual2}")

    def test_r4_delete_linked_study_log_clamps_at_zero(self) -> None:
        _, pl = self.api_call(
            "POST",
            "/api/plans",
            {"plan_date": INJECTED_TODAY, "title": "边界回扣", "planned_minutes": 30},
        )
        pid = pl["plan"]["id"]
        _, sl = self.api_call(
            "POST",
            "/api/study-logs",
            {"study_date": INJECTED_TODAY, "subject": "高等数学", "duration_minutes": 25, "plan_id": pid},
        )
        lid = sl["study_log"]["id"]
        st_patch, _ = self.api_call("PATCH", f"/api/plans/{pid}", {"actual_minutes": 10})
        self.assertEqual(st_patch, 200)

        st_del, _ = self.api_call("DELETE", f"/api/study-logs/{lid}")
        self.assertEqual(st_del, 200)
        _, pls = self.api_call("GET", f"/api/plans?date={INJECTED_TODAY}")
        actual = next(p["actual_minutes"] for p in pls["items"] if p["id"] == pid)
        self.assertEqual(actual, 0)

    def test_r4_update_study_log_unlink_plan_id_null(self) -> None:
        _, pl = self.api_call(
            "POST",
            "/api/plans",
            {"plan_date": INJECTED_TODAY, "title": "解绑测试", "planned_minutes": 30},
        )
        pid = pl["plan"]["id"]
        _, sl = self.api_call(
            "POST",
            "/api/study-logs",
            {"study_date": INJECTED_TODAY, "subject": "线性代数", "duration_minutes": 20, "plan_id": pid},
        )
        lid = sl["study_log"]["id"]

        st_put, updated = self.api_call("PUT", f"/api/study-logs/{lid}", {"plan_id": None})
        self.assertEqual(st_put, 200)
        self.assertIsNone(updated["study_log"]["plan_id"])

        _, pls = self.api_call("GET", f"/api/plans?date={INJECTED_TODAY}")
        actual = next(p["actual_minutes"] for p in pls["items"] if p["id"] == pid)
        self.assertEqual(actual, 0)


class TestR5BackupValidation(IsolatedWorkbenchTestCase):
    def _assert_rejected_400_and_intact(self, mutate_fn) -> None:
        _, before_list = self.api_call("GET", "/api/mistakes")
        before_titles = [item["title"] for item in before_list["items"]]

        _, exp = self.api_call("GET", "/api/backup/export")
        mutate_fn(exp)
        status, body = self.api_call("POST", "/api/backup/import", exp)
        self.assertEqual(status, 400, f"非法备份应返回 400 而非 {status}：{body}")
        self.assertIn("error", body)
        self.assertTrue(body["error"].get("message"))

        _, after_list = self.api_call("GET", "/api/mistakes")
        after_titles = [item["title"] for item in after_list["items"]]
        self.assertEqual(after_titles, before_titles)

    def test_r5_invalid_constraint_returns_400_and_preserves_db(self) -> None:
        def mutate(exp):
            exp["tables"]["mistakes"][0]["difficulty"] = 99

        self._assert_rejected_400_and_intact(mutate)

    def test_r5_broken_foreign_key_returns_400_and_preserves_db(self) -> None:
        def mutate(exp):
            exp["tables"]["mistake_reviews"].append(
                {
                    "id": 9999,
                    "mistake_id": 999999,
                    "result": "good",
                    "prev_status": "unmastered",
                    "new_status": "reviewing",
                    "prev_stage": 0,
                    "new_stage": 1,
                    "spent_minutes": 5,
                    "note": "bad fk",
                    "reviewed_at": f"{INJECTED_TODAY} 12:00:00",
                }
            )

        self._assert_rejected_400_and_intact(mutate)

    def test_r5_non_whitelist_image_url_rejected_with_400(self) -> None:
        for bad_url in (
            "https://evil.example/x.png",
            "javascript:alert(1)",
            "/uploads/../../server.py",
        ):
            with self.subTest(bad_url=bad_url):
                def mutate(exp, url=bad_url):
                    exp["tables"]["mistakes"][0]["images"] = json.dumps(
                        [{"url": url, "caption": "bad"}]
                    )

                self._assert_rejected_400_and_intact(mutate)


if __name__ == "__main__":
    unittest.main(verbosity=2)
