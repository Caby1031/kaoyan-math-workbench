"""数据库层回归测试：迁移、CRUD、筛选、统计、streak、示例清理、备份恢复。

全部测试使用隔离临时目录数据库，绝不读写项目真实 data/workbench.db。
tearDown 以严格模式删除临时目录，用于验证 SQLite 句柄均已关闭（Windows WinError 32）。
"""

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db  # noqa: E402

BASE_DATE = date(2026, 12, 13)
TODAY = BASE_DATE.isoformat()
YESTERDAY = (BASE_DATE - timedelta(days=1)).isoformat()
BEFORE = (BASE_DATE - timedelta(days=2)).isoformat()


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wb-test-db-"))
        self.db_path = self.tmp / "workbench.db"
        db.init_db(self.db_path, today=BASE_DATE)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def empty_db(self):
        """清空演示数据，得到只含考纲与设置的干净库。"""
        db.clear_demo_data(self.db_path)
        return self.db_path

    def make_mistake(self, **overrides):
        payload = {
            "title": "测试错题",
            "subject": "高等数学",
            "chapter": "函数、极限与连续",
            "stem": "求 $\\lim_{x \\to 0} \\frac{\\sin x}{x}$",
            "difficulty": 3,
            "error_tags": ["计算失误"],
        }
        payload.update(overrides)
        return db.create_mistake(self.db_path, payload, today=BASE_DATE)

    def query(self, sql, params=()):
        with db.connect(self.db_path) as con:
            return [dict(row) for row in con.execute(sql, params).fetchall()]


class TestInitialization(DbTestCase):
    def test_all_tables_created(self):
        names = {row["name"] for row in self.query("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("schema_meta", "app_settings", "mistakes", "mistake_reviews",
                      "daily_plans", "study_logs", "syllabus_progress"):
            self.assertIn(table, names)

    def test_schema_version_recorded(self):
        rows = self.query("SELECT value FROM schema_meta WHERE key='schema_version'")
        self.assertEqual(rows[0]["value"], "1")

    def test_required_indexes_exist(self):
        names = {row["name"] for row in self.query("SELECT name FROM sqlite_master WHERE type='index'")}
        for index in ("idx_mistakes_subject_chapter", "idx_mistakes_status_next_review",
                      "idx_mistakes_updated_at", "idx_mistake_reviews_mistake_id",
                      "idx_mistake_reviews_reviewed_at", "idx_daily_plans_date_status",
                      "idx_study_logs_date", "idx_study_logs_subject"):
            self.assertIn(index, names)

    def test_settings_defaults(self):
        settings = db.get_settings(self.db_path)
        self.assertEqual(settings["exam_type"], "math1")
        self.assertEqual(settings["exam_date"], "2026-12-20")
        self.assertEqual(settings["daily_target_minutes"], 180)
        self.assertEqual(settings["daily_review_limit"], 15)
        self.assertEqual(settings["theme"], "light")
        self.assertEqual(settings["seed_status"], "active")

    def test_19_syllabus_chapters(self):
        rows = self.query("SELECT subject, chapter FROM syllabus_progress")
        self.assertEqual(len(rows), 19)
        counts = {}
        for row in rows:
            counts[row["subject"]] = counts.get(row["subject"], 0) + 1
        self.assertEqual(counts, {"高等数学": 8, "线性代数": 5, "概率论与数理统计": 6})

    def test_demo_seed_counts(self):
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 4)
        self.assertEqual(len(self.query("SELECT id FROM daily_plans")), 3)
        self.assertEqual(len(self.query("SELECT id FROM study_logs")), 3)

    def test_all_demo_rows_flagged(self):
        for table in ("mistakes", "daily_plans", "study_logs"):
            rows = self.query(f"SELECT is_demo FROM {table}")
            self.assertTrue(all(row["is_demo"] == 1 for row in rows), table)

    def test_demo_mistake_review_states(self):
        items = db.list_mistakes(self.db_path, today=BASE_DATE, page_size=50)["items"]
        by_subject = {item["subject"]: item for item in items if item["subject"] != "高等数学"}
        gaoshu = [item for item in items if item["subject"] == "高等数学"]
        limit = next(item for item in gaoshu if item["chapter"] == "函数、极限与连续")
        ode = next(item for item in gaoshu if item["chapter"] == "常微分方程")
        self.assertEqual(limit["mastery_status"], "unmastered")
        self.assertEqual(limit["next_review_date"], YESTERDAY)
        self.assertTrue(limit["is_starred"])
        self.assertEqual(ode["mastery_status"], "reviewing")
        self.assertEqual(ode["review_stage"], 1)
        self.assertEqual(ode["next_review_date"], TODAY)
        linear = by_subject["线性代数"]
        self.assertEqual(linear["mastery_status"], "reviewing")
        self.assertEqual(linear["review_stage"], 2)
        self.assertEqual(linear["next_review_date"], (BASE_DATE + timedelta(days=2)).isoformat())
        prob = by_subject["概率论与数理统计"]
        self.assertEqual(prob["mastery_status"], "mastered")
        self.assertEqual(prob["review_stage"], 4)
        self.assertEqual(prob["consecutive_correct"], 3)
        self.assertEqual(prob["next_review_date"], (BASE_DATE + timedelta(days=15)).isoformat())

    def test_demo_streak_is_three_days(self):
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 3)

    def test_demo_plans_one_done_two_todo(self):
        plans = db.list_plans(self.db_path, today=BASE_DATE)["items"]
        self.assertEqual(sum(1 for p in plans if p["status"] == "done"), 1)
        self.assertEqual(sum(1 for p in plans if p["status"] == "todo"), 2)

    def test_init_is_idempotent(self):
        db.init_db(self.db_path, today=BASE_DATE)
        db.init_db(self.db_path, today=BASE_DATE)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 4)
        self.assertEqual(len(self.query("SELECT id FROM syllabus_progress")), 19)
        self.assertEqual(len(self.query("SELECT key FROM app_settings")), 6)

    def test_seed_contains_math_formulas(self):
        items = db.list_mistakes(self.db_path, today=BASE_DATE, page_size=50)["items"]
        self.assertTrue(any("$" in item["stem"] for item in items))
        self.assertTrue(any("$$" in item["solution"] for item in items))
        self.assertTrue(any("\\begin{pmatrix}" in item["stem"] for item in items))


class TestMistakeCrud(DbTestCase):
    def test_create_and_get(self):
        created = self.make_mistake(title="新建错题", source="660题 第1题")
        self.assertGreater(created["id"], 0)
        self.assertEqual(created["mastery_status"], "unmastered")
        self.assertEqual(created["review_stage"], 0)
        self.assertEqual(created["next_review_date"], (BASE_DATE + timedelta(days=1)).isoformat())
        fetched = db.get_mistake(self.db_path, created["id"])
        self.assertEqual(fetched["title"], "新建错题")
        self.assertEqual(fetched["source"], "660题 第1题")
        self.assertEqual(fetched["error_tags"], ["计算失误"])

    def test_review_immediately_sets_today(self):
        created = self.make_mistake(review_immediately=True)
        self.assertEqual(created["next_review_date"], TODAY)

    def test_explicit_next_review_date_wins(self):
        created = self.make_mistake(next_review_date="2027-01-01", review_immediately=True)
        self.assertEqual(created["next_review_date"], "2027-01-01")

    def test_update_partial_fields(self):
        created = self.make_mistake()
        updated = db.update_mistake(self.db_path, created["id"], {"title": "改后标题", "difficulty": 5}, today=BASE_DATE)
        self.assertEqual(updated["title"], "改后标题")
        self.assertEqual(updated["difficulty"], 5)
        self.assertEqual(updated["stem"], created["stem"])

    def test_update_star_toggle(self):
        created = self.make_mistake()
        self.assertFalse(created["is_starred"])
        updated = db.update_mistake(self.db_path, created["id"], {"is_starred": True}, today=BASE_DATE)
        self.assertTrue(updated["is_starred"])

    def test_manual_status_transitions(self):
        created = self.make_mistake()
        mastered = db.update_mistake(self.db_path, created["id"], {"mastery_status": "mastered"}, today=BASE_DATE)
        self.assertEqual(mastered["review_stage"], 4)
        self.assertEqual(mastered["next_review_date"], (BASE_DATE + timedelta(days=15)).isoformat())
        reviewing = db.update_mistake(self.db_path, created["id"], {"mastery_status": "reviewing"}, today=BASE_DATE)
        self.assertGreaterEqual(reviewing["review_stage"], 1)
        unmastered = db.update_mistake(self.db_path, created["id"], {"mastery_status": "unmastered"}, today=BASE_DATE)
        self.assertEqual(unmastered["review_stage"], 0)
        self.assertEqual(unmastered["consecutive_correct"], 0)
        self.assertEqual(unmastered["next_review_date"], TODAY)

    def test_manual_status_with_explicit_date(self):
        created = self.make_mistake()
        updated = db.update_mistake(
            self.db_path, created["id"],
            {"mastery_status": "mastered", "next_review_date": "2027-02-02"}, today=BASE_DATE,
        )
        self.assertEqual(updated["next_review_date"], "2027-02-02")

    def test_delete_removes_row_and_reviews(self):
        created = self.make_mistake()
        db.add_review(self.db_path, created["id"], "good", today=BASE_DATE)
        self.assertTrue(db.delete_mistake(self.db_path, created["id"]))
        self.assertIsNone(db.get_mistake(self.db_path, created["id"]))
        self.assertEqual(self.query("SELECT id FROM mistake_reviews"), [])

    def test_delete_missing_raises_not_found(self):
        with self.assertRaises(db.NotFoundError):
            db.delete_mistake(self.db_path, 999999)

    def test_detail_missing_raises_not_found(self):
        with self.assertRaises(db.NotFoundError):
            db.get_mistake_detail(self.db_path, 999999, today=BASE_DATE)

    def test_validation_rejects_bad_payloads(self):
        cases = [
            {"title": "", "subject": "高等数学", "chapter": "x", "stem": "y"},
            {"title": "t", "subject": "英语", "chapter": "x", "stem": "y"},
            {"title": "t", "subject": "高等数学", "chapter": "", "stem": "y"},
            {"title": "t", "subject": "高等数学", "chapter": "x", "stem": ""},
            {"title": "t", "subject": "高等数学", "chapter": "x", "stem": "y", "difficulty": 9},
            {"title": "t", "subject": "高等数学", "chapter": "x", "stem": "y", "question_type": "判断题"},
            {"title": "t", "subject": "高等数学", "chapter": "x", "stem": "y", "images": [{"url": "/etc/passwd"}]},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(db.ValidationError):
                    db.create_mistake(self.db_path, payload, today=BASE_DATE)

    def test_title_length_limit(self):
        with self.assertRaises(db.ValidationError):
            self.make_mistake(title="长" * 121)

    def test_custom_chapter_allowed(self):
        created = self.make_mistake(chapter="自定义专题：中值定理证明")
        self.assertEqual(created["chapter"], "自定义专题：中值定理证明")

    def test_images_round_trip(self):
        url = "/uploads/" + "a" * 32 + ".png"
        created = self.make_mistake(images=[{"url": url, "caption": "题干截图"}])
        self.assertEqual(created["images"], [{"url": url, "caption": "题干截图"}])


class TestMistakeFilters(DbTestCase):
    def setUp(self):
        super().setUp()
        self.empty_db()
        self.a = self.make_mistake(title="极限计算失误", subject="高等数学", chapter="函数、极限与连续",
                                   error_tags=["计算失误"], difficulty=4, is_starred=True,
                                   next_review_date=YESTERDAY, stem="求 $\\lim_{x \\to 0} x$")
        self.b = self.make_mistake(title="矩阵秩的证明", subject="线性代数", chapter="矩阵及其运算",
                                   error_tags=["概念不清", "思路卡壳"], difficulty=5,
                                   next_review_date=TODAY, stem="设 $A$ 为 $n$ 阶矩阵")
        self.c = self.make_mistake(title="协方差填空", subject="概率论与数理统计", chapter="随机变量的数字特征",
                                   error_tags=["公式记错"], difficulty=2,
                                   next_review_date=(BASE_DATE + timedelta(days=5)).isoformat(),
                                   stem="已知 $D(X)=4$", source="2020数三真题")
        db.update_mistake(self.db_path, self.c["id"], {"mastery_status": "mastered"}, today=BASE_DATE)

    def test_filter_by_subject(self):
        result = db.list_mistakes(self.db_path, subject="线性代数", today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], self.b["id"])

    def test_filter_by_chapter(self):
        result = db.list_mistakes(self.db_path, chapter="随机变量的数字特征", today=BASE_DATE)
        self.assertEqual(result["total"], 1)

    def test_filter_by_status(self):
        result = db.list_mistakes(self.db_path, mastery_status="mastered", today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], self.c["id"])

    def test_filter_by_error_tag(self):
        result = db.list_mistakes(self.db_path, error_tag="概念不清", today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], self.b["id"])

    def test_filter_by_keyword(self):
        result = db.list_mistakes(self.db_path, q="矩阵", today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        by_source = db.list_mistakes(self.db_path, q="2020数三", today=BASE_DATE)
        self.assertEqual(by_source["total"], 1)
        by_stem = db.list_mistakes(self.db_path, q="D(X)", today=BASE_DATE)
        self.assertEqual(by_stem["total"], 1)

    def test_filter_due_variants(self):
        due = db.list_mistakes(self.db_path, due="due", today=BASE_DATE)
        self.assertEqual(due["total"], 2)
        overdue = db.list_mistakes(self.db_path, due="overdue", today=BASE_DATE)
        self.assertEqual(overdue["total"], 1)
        self.assertEqual(overdue["items"][0]["id"], self.a["id"])
        today_only = db.list_mistakes(self.db_path, due="today", today=BASE_DATE)
        self.assertEqual(today_only["total"], 1)
        self.assertEqual(today_only["items"][0]["id"], self.b["id"])

    def test_filter_invalid_due_raises(self):
        with self.assertRaises(db.ValidationError):
            db.list_mistakes(self.db_path, due="whenever", today=BASE_DATE)

    def test_filter_starred(self):
        result = db.list_mistakes(self.db_path, starred="1", today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], self.a["id"])

    def test_filter_difficulty_and_type(self):
        result = db.list_mistakes(self.db_path, difficulty=5, today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        typed = db.list_mistakes(self.db_path, question_type="解答题", today=BASE_DATE)
        self.assertEqual(typed["total"], 3)

    def test_combined_filters(self):
        result = db.list_mistakes(
            self.db_path, subject="高等数学", chapter="函数、极限与连续",
            mastery_status="unmastered", error_tag="计算失误", starred="1",
            due="overdue", q="极限", today=BASE_DATE,
        )
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], self.a["id"])

    def test_sort_modes(self):
        due_asc = db.list_mistakes(self.db_path, sort="due_asc", today=BASE_DATE)["items"]
        self.assertEqual(due_asc[0]["id"], self.a["id"])
        difficulty = db.list_mistakes(self.db_path, sort="difficulty_desc", today=BASE_DATE)["items"]
        self.assertEqual(difficulty[0]["id"], self.b["id"])
        created = db.list_mistakes(self.db_path, sort="created_desc", today=BASE_DATE)["items"]
        self.assertEqual(created[0]["id"], self.c["id"])
        review_count = db.list_mistakes(self.db_path, sort="review_count_asc", today=BASE_DATE)
        self.assertEqual(review_count["total"], 3)
        updated = db.list_mistakes(self.db_path, sort="updated_desc", today=BASE_DATE)
        self.assertEqual(updated["total"], 3)

    def test_invalid_sort_raises(self):
        with self.assertRaises(db.ValidationError):
            db.list_mistakes(self.db_path, sort="random", today=BASE_DATE)

    def test_pagination(self):
        page1 = db.list_mistakes(self.db_path, page=1, page_size=2, sort="created_desc", today=BASE_DATE)
        page2 = db.list_mistakes(self.db_path, page=2, page_size=2, sort="created_desc", today=BASE_DATE)
        self.assertEqual(page1["total"], 3)
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(len(page2["items"]), 1)
        self.assertEqual(page1["page"], 1)
        self.assertEqual(page2["page_size"], 2)
        ids1 = {item["id"] for item in page1["items"]}
        ids2 = {item["id"] for item in page2["items"]}
        self.assertFalse(ids1 & ids2)

    def test_invalid_page_raises(self):
        with self.assertRaises(db.ValidationError):
            db.list_mistakes(self.db_path, page=0, today=BASE_DATE)
        with self.assertRaises(db.ValidationError):
            db.list_mistakes(self.db_path, page_size=10000, today=BASE_DATE)

    def test_counts_accuracy(self):
        result = db.list_mistakes(self.db_path, today=BASE_DATE)
        counts = result["counts"]
        self.assertEqual(counts["by_status"], {"unmastered": 2, "reviewing": 0, "mastered": 1})
        self.assertEqual(counts["by_subject"]["高等数学"], 1)
        self.assertEqual(counts["by_subject"]["线性代数"], 1)
        self.assertEqual(counts["by_subject"]["概率论与数理统计"], 1)
        self.assertEqual(counts["starred"], 1)
        self.assertEqual(counts["due_today"], 1)
        self.assertEqual(counts["overdue"], 1)

    def test_counts_respect_filters(self):
        result = db.list_mistakes(self.db_path, subject="高等数学", today=BASE_DATE)
        self.assertEqual(result["counts"]["by_subject"]["高等数学"], 1)
        self.assertEqual(result["counts"]["by_subject"]["线性代数"], 0)


class TestReviews(DbTestCase):
    def setUp(self):
        super().setUp()
        self.empty_db()
        self.mistake = self.make_mistake(review_immediately=True)

    def test_good_review_advances(self):
        outcome = db.add_review(self.db_path, self.mistake["id"], "good", spent_minutes=6, note="独立做出", today=BASE_DATE)
        self.assertEqual(outcome["mistake"]["review_stage"], 1)
        self.assertEqual(outcome["mistake"]["review_count"], 1)
        self.assertEqual(outcome["mistake"]["consecutive_correct"], 1)
        self.assertEqual(outcome["mistake"]["mastery_status"], "reviewing")
        self.assertEqual(outcome["mistake"]["next_review_date"], (BASE_DATE + timedelta(days=1)).isoformat())
        self.assertEqual(outcome["review"]["prev_stage"], 0)
        self.assertEqual(outcome["review"]["new_stage"], 1)
        self.assertEqual(outcome["review"]["prev_status"], "unmastered")
        self.assertEqual(outcome["review"]["spent_minutes"], 6)
        self.assertIn("review_preview", outcome)

    def test_again_resets_to_unmastered(self):
        db.add_review(self.db_path, self.mistake["id"], "good", today=BASE_DATE)
        db.add_review(self.db_path, self.mistake["id"], "good", today=BASE_DATE)
        outcome = db.add_review(self.db_path, self.mistake["id"], "again", today=BASE_DATE)
        self.assertEqual(outcome["mistake"]["mastery_status"], "unmastered")
        self.assertEqual(outcome["mistake"]["review_stage"], 0)
        self.assertEqual(outcome["mistake"]["consecutive_correct"], 0)
        self.assertEqual(outcome["mistake"]["review_count"], 3)
        self.assertEqual(outcome["mistake"]["next_review_date"], (BASE_DATE + timedelta(days=1)).isoformat())

    def test_easy_review_marks_mastered(self):
        outcome = db.add_review(self.db_path, self.mistake["id"], "easy", today=BASE_DATE)
        self.assertEqual(outcome["mistake"]["mastery_status"], "mastered")
        self.assertEqual(outcome["mistake"]["review_stage"], 4)

    def test_invalid_result_raises(self):
        with self.assertRaises(db.ValidationError):
            db.add_review(self.db_path, self.mistake["id"], "perfect", today=BASE_DATE)

    def test_review_on_missing_mistake(self):
        with self.assertRaises(db.NotFoundError):
            db.add_review(self.db_path, 424242, "good", today=BASE_DATE)

    def test_log_study_creates_study_log(self):
        outcome = db.add_review(self.db_path, self.mistake["id"], "hard", spent_minutes=12,
                                note="复盘", log_study=True, today=BASE_DATE)
        self.assertIn("study_log", outcome)
        self.assertEqual(outcome["study_log"]["duration_minutes"], 12)
        self.assertEqual(outcome["study_log"]["activity_type"], "错题复盘")
        self.assertEqual(outcome["study_log"]["subject"], "高等数学")
        self.assertEqual(outcome["study_log"]["study_date"], TODAY)
        logs = db.list_study_logs(self.db_path, study_date=TODAY, today=BASE_DATE)
        self.assertEqual(logs["count"], 1)
        self.assertEqual(logs["total_minutes"], 12)

    def test_log_study_skipped_when_zero_minutes(self):
        outcome = db.add_review(self.db_path, self.mistake["id"], "good", spent_minutes=0,
                                log_study=True, today=BASE_DATE)
        self.assertNotIn("study_log", outcome)
        self.assertEqual(db.list_study_logs(self.db_path, today=BASE_DATE)["count"], 0)

    def test_detail_contains_history_and_preview(self):
        db.add_review(self.db_path, self.mistake["id"], "good", today=BASE_DATE)
        db.add_review(self.db_path, self.mistake["id"], "hard", today=BASE_DATE)
        detail = db.get_mistake_detail(self.db_path, self.mistake["id"], today=BASE_DATE)
        self.assertEqual(len(detail["reviews"]), 2)
        self.assertEqual(set(detail["review_preview"]), {"again", "hard", "good", "easy"})

    def test_queue_membership_and_counts(self):
        other = self.make_mistake(title="未来题", next_review_date=(BASE_DATE + timedelta(days=3)).isoformat())
        overdue = self.make_mistake(title="逾期题", next_review_date=YESTERDAY)
        queue = db.review_queue(self.db_path, today=BASE_DATE)
        ids = {item["id"] for item in queue["items"]}
        self.assertIn(self.mistake["id"], ids)
        self.assertIn(overdue["id"], ids)
        self.assertNotIn(other["id"], ids)
        self.assertEqual(queue["total_due"], 2)
        self.assertEqual(queue["overdue_count"], 1)
        self.assertEqual(queue["reviewed_today"], 0)
        self.assertTrue(all("review_preview" in item for item in queue["items"]))

    def test_queue_orders_overdue_first(self):
        self.make_mistake(title="逾期题", next_review_date=YESTERDAY, difficulty=1)
        queue = db.review_queue(self.db_path, today=BASE_DATE)
        self.assertEqual(queue["items"][0]["next_review_date"], YESTERDAY)

    def test_queue_subject_filter_and_limit(self):
        self.make_mistake(title="线代题", subject="线性代数", chapter="行列式", review_immediately=True)
        queue = db.review_queue(self.db_path, subject="线性代数", today=BASE_DATE)
        self.assertEqual(queue["total_due"], 1)
        limited = db.review_queue(self.db_path, limit=1, today=BASE_DATE)
        self.assertEqual(len(limited["items"]), 1)
        self.assertEqual(limited["total_due"], 2)

    def test_queue_invalid_subject_raises(self):
        with self.assertRaises(db.ValidationError):
            db.review_queue(self.db_path, subject="英语", today=BASE_DATE)

    def test_reviewed_today_counter(self):
        db.add_review(self.db_path, self.mistake["id"], "good", today=BASE_DATE)
        queue = db.review_queue(self.db_path, today=BASE_DATE)
        self.assertEqual(queue["reviewed_today"], 1)


class TestPlans(DbTestCase):
    def setUp(self):
        super().setUp()
        self.empty_db()

    def make_plan(self, **overrides):
        payload = {"plan_date": TODAY, "title": "刷题 30 道", "planned_minutes": 60}
        payload.update(overrides)
        return db.create_plan(self.db_path, payload, today=BASE_DATE)

    def test_create_and_list(self):
        plan = self.make_plan()
        self.assertEqual(plan["status"], "todo")
        self.assertEqual(plan["subject"], "综合")
        self.assertEqual(plan["category"], "刷题")
        self.assertIsNone(plan["completed_at"])
        data = db.list_plans(self.db_path, today=BASE_DATE)
        self.assertEqual(data["date"], TODAY)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["summary"]["total"], 1)
        self.assertEqual(data["summary"]["planned_minutes"], 60)

    def test_done_sets_completed_at_and_todo_clears(self):
        plan = self.make_plan()
        done = db.update_plan(self.db_path, plan["id"], {"status": "done"}, today=BASE_DATE)
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["completed_at"])
        back = db.update_plan(self.db_path, plan["id"], {"status": "todo"}, today=BASE_DATE)
        self.assertIsNone(back["completed_at"])

    def test_sort_order_auto_increment(self):
        first = self.make_plan(title="任务一")
        second = self.make_plan(title="任务二")
        self.assertEqual(second["sort_order"], first["sort_order"] + 1)

    def test_priority_validation(self):
        with self.assertRaises(db.ValidationError):
            self.make_plan(priority=7)
        with self.assertRaises(db.ValidationError):
            self.make_plan(planned_minutes=-5)

    def test_missing_title_raises(self):
        with self.assertRaises(db.ValidationError):
            db.create_plan(self.db_path, {"plan_date": TODAY, "title": ""}, today=BASE_DATE)

    def test_delete_plan(self):
        plan = self.make_plan()
        self.assertTrue(db.delete_plan(self.db_path, plan["id"]))
        self.assertEqual(db.list_plans(self.db_path, today=BASE_DATE)["summary"]["total"], 0)
        with self.assertRaises(db.NotFoundError):
            db.delete_plan(self.db_path, plan["id"])

    def test_update_missing_plan_raises(self):
        with self.assertRaises(db.NotFoundError):
            db.update_plan(self.db_path, 999999, {"status": "done"}, today=BASE_DATE)

    def test_carry_over_moves_todo_and_marks_deferred(self):
        self.make_plan(plan_date=YESTERDAY, title="昨日未完成")
        done = self.make_plan(plan_date=YESTERDAY, title="昨日已完成")
        db.update_plan(self.db_path, done["id"], {"status": "done"}, today=BASE_DATE)
        result = db.carry_over_plans(self.db_path, YESTERDAY, TODAY, today=BASE_DATE)
        self.assertEqual(result["carried_count"], 1)
        self.assertEqual(result["items"][0]["title"], "昨日未完成")
        self.assertEqual(result["items"][0]["plan_date"], TODAY)
        self.assertEqual(result["items"][0]["status"], "todo")
        yesterday = db.list_plans(self.db_path, plan_date=YESTERDAY, today=BASE_DATE)["items"]
        self.assertEqual(next(p for p in yesterday if p["title"] == "昨日未完成")["status"], "deferred")

    def test_carry_over_is_idempotent(self):
        self.make_plan(plan_date=YESTERDAY, title="昨日未完成")
        first = db.carry_over_plans(self.db_path, YESTERDAY, TODAY, today=BASE_DATE)
        second = db.carry_over_plans(self.db_path, YESTERDAY, TODAY, today=BASE_DATE)
        self.assertEqual(first["carried_count"], 1)
        self.assertEqual(second["carried_count"], 0)
        self.assertEqual(db.list_plans(self.db_path, today=BASE_DATE)["summary"]["total"], 1)

    def test_carry_over_without_pending_returns_zero(self):
        result = db.carry_over_plans(self.db_path, YESTERDAY, TODAY, today=BASE_DATE)
        self.assertEqual(result["carried_count"], 0)
        self.assertEqual(result["items"], [])

    def test_carry_over_rejects_backward_date(self):
        with self.assertRaises(db.ValidationError):
            db.carry_over_plans(self.db_path, TODAY, YESTERDAY, today=BASE_DATE)

    def test_yesterday_unfinished_count(self):
        self.make_plan(plan_date=YESTERDAY, title="遗留任务")
        data = db.list_plans(self.db_path, today=BASE_DATE)
        self.assertEqual(data["yesterday_unfinished_count"], 1)
        self.assertEqual(data["yesterday"], YESTERDAY)

    def test_apply_all_templates(self):
        for template in db.PLAN_TEMPLATES:
            with self.subTest(template=template["id"]):
                result = db.apply_plan_template(self.db_path, TODAY, template["id"])
                self.assertEqual(result["created_count"], len(template["items"]))
                self.assertTrue(all(item["status"] == "todo" for item in result["items"]))
        total = db.list_plans(self.db_path, today=BASE_DATE)["summary"]["total"]
        self.assertEqual(total, sum(len(t["items"]) for t in db.PLAN_TEMPLATES))

    def test_apply_invalid_template_raises(self):
        with self.assertRaises(db.ValidationError):
            db.apply_plan_template(self.db_path, TODAY, "nope")

    def test_range_query(self):
        self.make_plan(plan_date=YESTERDAY, title="昨日")
        self.make_plan(plan_date=TODAY, title="今日")
        data = db.list_plans(self.db_path, start=YESTERDAY, end=TODAY, today=BASE_DATE)
        self.assertEqual(len(data["items"]), 2)
        with self.assertRaises(db.ValidationError):
            db.list_plans(self.db_path, start=TODAY, end=YESTERDAY, today=BASE_DATE)


class TestStudyLogs(DbTestCase):
    def setUp(self):
        super().setUp()
        self.empty_db()

    def make_log(self, **overrides):
        payload = {"study_date": TODAY, "subject": "高等数学", "duration_minutes": 45, "problem_count": 10}
        payload.update(overrides)
        return db.create_study_log(self.db_path, payload, today=BASE_DATE)

    def test_create_and_aggregate(self):
        self.make_log()
        self.make_log(duration_minutes=30, problem_count=5, subject="线性代数")
        data = db.list_study_logs(self.db_path, study_date=TODAY, today=BASE_DATE)
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["total_minutes"], 75)
        self.assertEqual(data["total_problems"], 15)

    def test_duration_bounds(self):
        with self.assertRaises(db.ValidationError):
            self.make_log(duration_minutes=0)
        with self.assertRaises(db.ValidationError):
            self.make_log(duration_minutes=1441)

    def test_efficiency_bounds(self):
        with self.assertRaises(db.ValidationError):
            self.make_log(efficiency=6)

    def test_plan_id_accumulates_actual_minutes(self):
        plan = db.create_plan(self.db_path, {"plan_date": TODAY, "title": "刷题", "planned_minutes": 60}, today=BASE_DATE)
        self.make_log(plan_id=plan["id"], duration_minutes=25)
        self.make_log(plan_id=plan["id"], duration_minutes=15)
        refreshed = db.list_plans(self.db_path, today=BASE_DATE)["items"][0]
        self.assertEqual(refreshed["actual_minutes"], 40)

    def test_invalid_plan_id_raises(self):
        with self.assertRaises(db.ValidationError):
            self.make_log(plan_id=999999)

    def test_update_adjusts_plan_minutes(self):
        plan = db.create_plan(self.db_path, {"plan_date": TODAY, "title": "刷题", "planned_minutes": 60}, today=BASE_DATE)
        log = self.make_log(plan_id=plan["id"], duration_minutes=40)
        db.update_study_log(self.db_path, log["id"], {"duration_minutes": 20}, today=BASE_DATE)
        refreshed = db.list_plans(self.db_path, today=BASE_DATE)["items"][0]
        self.assertEqual(refreshed["actual_minutes"], 20)

    def test_update_and_delete(self):
        log = self.make_log()
        updated = db.update_study_log(self.db_path, log["id"], {"summary": "收获很大", "problem_count": 12}, today=BASE_DATE)
        self.assertEqual(updated["summary"], "收获很大")
        self.assertEqual(updated["problem_count"], 12)
        self.assertTrue(db.delete_study_log(self.db_path, log["id"]))
        self.assertEqual(db.list_study_logs(self.db_path, today=BASE_DATE)["count"], 0)
        with self.assertRaises(db.NotFoundError):
            db.delete_study_log(self.db_path, log["id"])

    def test_filters(self):
        self.make_log(subject="高等数学", activity_type="刷题")
        self.make_log(subject="线性代数", activity_type="听课")
        by_subject = db.list_study_logs(self.db_path, subject="线性代数", today=BASE_DATE)
        self.assertEqual(by_subject["count"], 1)
        by_activity = db.list_study_logs(self.db_path, activity_type="刷题", today=BASE_DATE)
        self.assertEqual(by_activity["count"], 1)
        by_date = db.list_study_logs(self.db_path, study_date=YESTERDAY, today=BASE_DATE)
        self.assertEqual(by_date["count"], 0)

    def test_streak_today_only(self):
        self.make_log()
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 1)

    def test_streak_yesterday_only_counts_from_yesterday(self):
        self.make_log(study_date=YESTERDAY)
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 1)

    def test_streak_three_consecutive_days(self):
        for offset in (0, 1, 2):
            self.make_log(study_date=(BASE_DATE - timedelta(days=offset)).isoformat())
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 3)

    def test_streak_breaks_on_gap(self):
        self.make_log(study_date=TODAY)
        self.make_log(study_date=(BASE_DATE - timedelta(days=3)).isoformat())
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 1)

    def test_streak_zero_when_no_recent_activity(self):
        self.make_log(study_date=(BASE_DATE - timedelta(days=5)).isoformat())
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 0)

    def test_streak_counts_review_only_days(self):
        mistake = self.make_mistake(review_immediately=True)
        db.add_review(self.db_path, mistake["id"], "good", today=BASE_DATE)
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 1)

    def test_streak_merges_logs_and_reviews(self):
        mistake = self.make_mistake(review_immediately=True)
        db.add_review(self.db_path, mistake["id"], "good", today=BASE_DATE)
        self.make_log(study_date=YESTERDAY)
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 2)


class TestSyllabus(DbTestCase):
    def test_math1_has_19_chapters(self):
        data = db.list_syllabus(self.db_path, exam_type="math1")
        self.assertEqual(len(data["items"]), 19)
        self.assertEqual(data["exam_type"], "math1")

    def test_math2_excludes_probability_and_math1_only_chapters(self):
        data = db.list_syllabus(self.db_path, exam_type="math2")
        chapters = [item["chapter"] for item in data["items"]]
        subjects = {item["subject"] for item in data["items"]}
        self.assertEqual(len(chapters), 11)
        self.assertNotIn("概率论与数理统计", subjects)
        self.assertNotIn("无穷级数", chapters)
        self.assertNotIn("向量代数、三重积分与曲线曲面积分", chapters)

    def test_math3_excludes_math1_only_chapter(self):
        data = db.list_syllabus(self.db_path, exam_type="math3")
        chapters = [item["chapter"] for item in data["items"]]
        self.assertEqual(len(chapters), 18)
        self.assertIn("无穷级数", chapters)
        self.assertNotIn("向量代数、三重积分与曲线曲面积分", chapters)

    def test_show_all_returns_every_chapter(self):
        data = db.list_syllabus(self.db_path, exam_type="math2", show_all=True)
        self.assertEqual(len(data["items"]), 19)

    def test_default_exam_type_from_settings(self):
        db.update_settings(self.db_path, {"exam_type": "math2"})
        data = db.list_syllabus(self.db_path)
        self.assertEqual(len(data["items"]), 11)

    def test_invalid_exam_type_raises(self):
        with self.assertRaises(db.ValidationError):
            db.list_syllabus(self.db_path, exam_type="math4")

    def test_mistake_counts_per_chapter(self):
        self.empty_db()
        self.make_mistake(chapter="函数、极限与连续")
        self.make_mistake(chapter="函数、极限与连续")
        data = db.list_syllabus(self.db_path)
        target = next(item for item in data["items"] if item["chapter"] == "函数、极限与连续")
        self.assertEqual(target["mistake_total"], 2)
        self.assertEqual(target["unmastered_count"], 2)
        other = next(item for item in data["items"] if item["chapter"] == "行列式")
        self.assertEqual(other["mistake_total"], 0)

    def test_update_rounds_and_mastery(self):
        data = db.list_syllabus(self.db_path)
        item = data["items"][0]
        updated = db.update_syllabus(self.db_path, item["id"], {
            "round1_status": "done", "round2_status": "in_progress",
            "mastery_percent": 75, "note": "已刷完基础题",
        })
        self.assertEqual(updated["round1_status"], "done")
        self.assertEqual(updated["round2_status"], "in_progress")
        self.assertEqual(updated["mastery_percent"], 75)
        self.assertEqual(updated["note"], "已刷完基础题")

    def test_summary_percentages(self):
        data = db.list_syllabus(self.db_path)
        for item in data["items"][:5]:
            db.update_syllabus(self.db_path, item["id"], {"round1_status": "done"})
        refreshed = db.list_syllabus(self.db_path)
        self.assertEqual(refreshed["summary"]["rounds"]["round1_status"]["done"], 5)
        self.assertEqual(refreshed["summary"]["rounds"]["round1_status"]["percent"], round(5 * 100 / 19))
        self.assertTrue(refreshed["summary"]["by_subject"])

    def test_invalid_round_value_raises(self):
        item = db.list_syllabus(self.db_path)["items"][0]
        with self.assertRaises(db.ValidationError):
            db.update_syllabus(self.db_path, item["id"], {"round1_status": "finished"})
        with self.assertRaises(db.ValidationError):
            db.update_syllabus(self.db_path, item["id"], {"mastery_percent": 120})

    def test_update_missing_chapter_raises(self):
        with self.assertRaises(db.NotFoundError):
            db.update_syllabus(self.db_path, 999999, {"round1_status": "done"})


class TestSettings(DbTestCase):
    def test_update_and_read_back(self):
        settings = db.update_settings(self.db_path, {
            "exam_type": "math3", "exam_date": "2027-12-25",
            "daily_target_minutes": 240, "daily_review_limit": 25, "theme": "dark",
        })
        self.assertEqual(settings["exam_type"], "math3")
        self.assertEqual(settings["exam_date"], "2027-12-25")
        self.assertEqual(settings["daily_target_minutes"], 240)
        self.assertEqual(settings["daily_review_limit"], 25)
        self.assertEqual(settings["theme"], "dark")
        self.assertEqual(db.get_settings(self.db_path)["theme"], "dark")

    def test_bounds_validation(self):
        for patch in ({"daily_target_minutes": 10}, {"daily_target_minutes": 800},
                      {"daily_review_limit": 0}, {"daily_review_limit": 101},
                      {"exam_type": "math9"}, {"theme": "blue"}, {"exam_date": "2026-13-45"}):
            with self.subTest(patch=patch):
                with self.assertRaises(db.ValidationError):
                    db.update_settings(self.db_path, patch)

    def test_unknown_key_rejected(self):
        with self.assertRaises(db.ValidationError):
            db.update_settings(self.db_path, {"unknown": "1"})
        with self.assertRaises(db.ValidationError):
            db.update_settings(self.db_path, {"seed_status": "active"})

    def test_empty_patch_rejected(self):
        with self.assertRaises(db.ValidationError):
            db.update_settings(self.db_path, {})


class TestDashboard(DbTestCase):
    def test_dashboard_fields(self):
        data = db.get_dashboard(self.db_path, today=BASE_DATE)
        for key in ("today", "countdown_days", "today_study_minutes", "daily_target_minutes",
                    "today_problem_count", "today_plan_total", "today_plan_done", "streak_days",
                    "mistakes_summary", "daily_trend", "subject_breakdown", "weak_chapters", "error_tag_stats"):
            self.assertIn(key, data)
        self.assertEqual(data["today"], TODAY)
        self.assertEqual(data["countdown_days"], 7)
        self.assertEqual(data["streak_days"], 3)
        self.assertEqual(data["today_study_minutes"], 90)
        self.assertEqual(data["today_plan_total"], 3)
        self.assertEqual(data["today_plan_done"], 1)

    def test_trend_ranges(self):
        for span in (7, 14, 30):
            data = db.get_dashboard(self.db_path, days=span, today=BASE_DATE)
            self.assertEqual(len(data["daily_trend"]), span)
            self.assertEqual(data["daily_trend"][-1]["date"], TODAY)
        with self.assertRaises(db.ValidationError):
            db.get_dashboard(self.db_path, days=10, today=BASE_DATE)

    def test_weak_chapters_and_tags(self):
        data = db.get_dashboard(self.db_path, today=BASE_DATE)
        self.assertTrue(data["weak_chapters"])
        self.assertLessEqual(len(data["weak_chapters"]), 5)
        tags = {row["tag"]: row["count"] for row in data["error_tag_stats"]}
        self.assertEqual(tags.get("公式记错"), 2)
        self.assertEqual(tags.get("概念不清"), 2)

    def test_mistakes_summary(self):
        summary = db.mistakes_summary(self.db_path, today=BASE_DATE)
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["unmastered"], 1)
        self.assertEqual(summary["reviewing"], 2)
        self.assertEqual(summary["mastered"], 1)
        self.assertEqual(summary["overdue"], 1)
        self.assertEqual(summary["due_today"], 1)
        self.assertEqual(summary["due"], 2)


class TestDemoClear(DbTestCase):
    def test_clear_only_demo_rows(self):
        user_mistake = self.make_mistake(title="我自己的错题")
        user_plan = db.create_plan(self.db_path, {"plan_date": TODAY, "title": "我的计划"}, today=BASE_DATE)
        user_log = db.create_study_log(self.db_path, {"study_date": TODAY, "subject": "高等数学", "duration_minutes": 30}, today=BASE_DATE)
        result = db.clear_demo_data(self.db_path)
        self.assertEqual(result["cleared_mistakes"], 4)
        self.assertEqual(result["cleared_plans"], 3)
        self.assertEqual(result["cleared_logs"], 3)
        remaining_mistakes = db.list_mistakes(self.db_path, today=BASE_DATE)["items"]
        self.assertEqual([item["id"] for item in remaining_mistakes], [user_mistake["id"]])
        self.assertEqual(db.list_plans(self.db_path, today=BASE_DATE)["summary"]["total"], 1)
        self.assertEqual(db.list_study_logs(self.db_path, today=BASE_DATE)["count"], 1)
        self.assertFalse(db.has_demo_data(self.db_path))
        self.assertIsNotNone(db.get_mistake(self.db_path, user_mistake["id"]))
        self.assertEqual(user_plan["title"], "我的计划")
        self.assertEqual(user_log["duration_minutes"], 30)

    def test_reinit_does_not_reseed_after_clear(self):
        db.clear_demo_data(self.db_path)
        db.init_db(self.db_path, today=BASE_DATE)
        db.init_db(self.db_path, today=BASE_DATE)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 0)
        self.assertEqual(len(self.query("SELECT id FROM daily_plans")), 0)
        self.assertEqual(len(self.query("SELECT id FROM study_logs")), 0)
        self.assertEqual(db.get_settings(self.db_path)["seed_status"], "cleared")

    def test_syllabus_survives_clear(self):
        db.clear_demo_data(self.db_path)
        self.assertEqual(len(self.query("SELECT id FROM syllabus_progress")), 19)

    def test_clear_is_idempotent(self):
        db.clear_demo_data(self.db_path)
        again = db.clear_demo_data(self.db_path)
        self.assertEqual(again, {"cleared_mistakes": 0, "cleared_plans": 0, "cleared_logs": 0})


class TestBackup(DbTestCase):
    def test_export_structure(self):
        payload = db.export_backup(self.db_path)
        self.assertEqual(payload["schema_version"], "1")
        self.assertTrue(payload["exported_at"])
        for table in db.BACKUP_TABLES:
            self.assertIn(table, payload["tables"])
        self.assertEqual(len(payload["tables"]["mistakes"]), 4)
        self.assertEqual(len(payload["tables"]["syllabus_progress"]), 19)

    def test_import_restores_identical_data(self):
        payload = db.export_backup(self.db_path)
        self.make_mistake(title="备份后新增的错题")
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 5)
        result = db.import_backup(self.db_path, payload, self.tmp / "backups")
        self.assertTrue(result["restored"])
        self.assertEqual(result["counts"]["mistakes"], 4)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 4)
        self.assertEqual(db.compute_streak(self.db_path, today=BASE_DATE), 3)

    def test_import_creates_snapshot_file(self):
        payload = db.export_backup(self.db_path)
        backups = self.tmp / "backups"
        result = db.import_backup(self.db_path, payload, backups)
        self.assertTrue(result["backup_snapshot"])
        self.assertTrue((backups / result["backup_snapshot"]).exists())
        self.assertGreater((backups / result["backup_snapshot"]).stat().st_size, 0)

    def test_snapshot_retention_keeps_ten(self):
        payload = db.export_backup(self.db_path)
        backups = self.tmp / "backups"
        for _ in range(12):
            db.import_backup(self.db_path, payload, backups)
        snapshots = list(backups.glob("workbench-*.db"))
        self.assertLessEqual(len(snapshots), 10)

    def test_import_missing_table_rejected_and_data_intact(self):
        before = len(self.query("SELECT id FROM mistakes"))
        bad = {"schema_version": "1", "tables": {"mistakes": []}}
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.db_path, bad, self.tmp / "backups")
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), before)

    def test_import_invalid_payload_rejected(self):
        for bad in ([], "not-json", {}, {"schema_version": "1"},
                    {"schema_version": "99", "tables": {}}):
            with self.subTest(bad=bad):
                with self.assertRaises(db.ValidationError):
                    db.import_backup(self.db_path, bad, self.tmp / "backups")
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 4)

    def test_import_invalid_json_string_rejected(self):
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.db_path, "{not json", self.tmp / "backups")

    def test_import_preserves_user_rows_in_round_trip(self):
        self.make_mistake(title="用户自建错题")
        payload = db.export_backup(self.db_path)
        db.clear_demo_data(self.db_path)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 1)
        db.import_backup(self.db_path, payload, self.tmp / "backups")
        titles = {row["title"] for row in self.query("SELECT title FROM mistakes")}
        self.assertIn("用户自建错题", titles)
        self.assertEqual(len(titles), 5)

    def test_import_accepts_flat_table_layout(self):
        payload = db.export_backup(self.db_path)
        flat = {"schema_version": payload["schema_version"], "exported_at": payload["exported_at"]}
        flat.update(payload["tables"])
        result = db.import_backup(self.db_path, flat, self.tmp / "backups")
        self.assertTrue(result["restored"])
        self.assertEqual(result["counts"]["mistakes"], 4)

    def test_export_is_json_serializable(self):
        payload = db.export_backup(self.db_path)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertEqual(json.loads(text)["schema_version"], "1")


class TestConnectionSafety(DbTestCase):
    def test_foreign_keys_enabled(self):
        with db.connect(self.db_path) as con:
            value = con.execute("PRAGMA foreign_keys").fetchone()[0]
        self.assertEqual(value, 1)

    def test_journal_mode_is_wal(self):
        with db.connect(self.db_path) as con:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_parameterized_query_blocks_injection(self):
        self.empty_db()
        evil = "'; DROP TABLE mistakes; --"
        self.make_mistake(title=evil)
        result = db.list_mistakes(self.db_path, q=evil, today=BASE_DATE)
        self.assertEqual(result["total"], 1)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 1)

    def test_concurrent_writes_are_serialized(self):
        import threading
        errors = []

        def worker(index):
            try:
                for n in range(5):
                    self.make_mistake(title=f"并发 {index}-{n}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 24)


class TestReviewStudyLogLink(DbTestCase):
    """C2 回归：复习自动记入学习记录后，总览时长只计一次。"""

    def setUp(self):
        super().setUp()
        self.empty_db()
        self.mistake = self.make_mistake(review_immediately=True)

    def test_study_log_id_recorded_on_review(self):
        outcome = db.add_review(self.db_path, self.mistake["id"], "good",
                                spent_minutes=15, note="复盘", log_study=True, today=BASE_DATE)
        rows = self.query("SELECT study_log_id FROM mistake_reviews")
        self.assertEqual(rows[0]["study_log_id"], outcome["study_log"]["id"])

    def test_linked_review_counts_once_in_dashboard(self):
        before = db.get_dashboard(self.db_path, today=BASE_DATE)["today_study_minutes"]
        db.add_review(self.db_path, self.mistake["id"], "good",
                      spent_minutes=15, log_study=True, today=BASE_DATE)
        after = db.get_dashboard(self.db_path, today=BASE_DATE)
        self.assertEqual(after["today_study_minutes"], before + 15)
        self.assertEqual(after["today_study_log_minutes"], before + 15)

    def test_unlinked_review_adds_minutes(self):
        before = db.get_dashboard(self.db_path, today=BASE_DATE)["today_study_minutes"]
        db.add_review(self.db_path, self.mistake["id"], "good",
                      spent_minutes=10, log_study=False, today=BASE_DATE)
        after = db.get_dashboard(self.db_path, today=BASE_DATE)
        self.assertEqual(after["today_study_minutes"], before + 10)

    def test_review_count_and_minutes_keep_real_values(self):
        db.add_review(self.db_path, self.mistake["id"], "good",
                      spent_minutes=15, log_study=True, today=BASE_DATE)
        db.add_review(self.db_path, self.mistake["id"], "hard",
                      spent_minutes=5, log_study=False, today=BASE_DATE)
        data = db.get_dashboard(self.db_path, today=BASE_DATE)
        self.assertEqual(data["today_review_count"], 2)
        self.assertEqual(data["today_review_minutes"], 20)
        self.assertEqual(data["today_study_minutes"], 15 + 5)

    def test_deleting_linked_log_nulls_fk_and_recounts(self):
        outcome = db.add_review(self.db_path, self.mistake["id"], "good",
                                spent_minutes=15, log_study=True, today=BASE_DATE)
        db.delete_study_log(self.db_path, outcome["study_log"]["id"])
        rows = self.query("SELECT study_log_id FROM mistake_reviews")
        self.assertIsNone(rows[0]["study_log_id"])
        data = db.get_dashboard(self.db_path, today=BASE_DATE)
        self.assertEqual(data["today_study_minutes"], 15)

    def test_trend_and_dashboard_share_same_minutes(self):
        db.add_review(self.db_path, self.mistake["id"], "good",
                      spent_minutes=15, log_study=True, today=BASE_DATE)
        linked_only = db.daily_trend(self.db_path, days=7, today=BASE_DATE)[-1]
        self.assertEqual(linked_only["study_minutes"], 15)
        db.add_review(self.db_path, self.mistake["id"], "hard",
                      spent_minutes=5, log_study=False, today=BASE_DATE)
        dash = db.get_dashboard(self.db_path, today=BASE_DATE)
        today_row = db.daily_trend(self.db_path, days=7, today=BASE_DATE)[-1]
        self.assertEqual(today_row["study_minutes"], 20)
        self.assertEqual(dash["today_study_minutes"], 20)
        self.assertEqual(today_row["review_minutes"], 20)
        self.assertEqual(today_row["review_count"], 2)
        self.assertEqual(dash["today_review_minutes"], 20)


class TestDeleteLogRebatesPlan(DbTestCase):
    """R4 回归：删除关联计划的学习记录需回扣实际用时。"""

    def _plan_actual(self, plan_id):
        items = db.list_plans(self.db_path, today=BASE_DATE)["items"]
        return next(item for item in items if item["id"] == plan_id)["actual_minutes"]

    def test_delete_rebates_actual_minutes(self):
        plan = db.create_plan(self.db_path, {"plan_date": TODAY, "title": "关联计划", "planned_minutes": 60}, today=BASE_DATE)
        log = db.create_study_log(self.db_path, {
            "study_date": TODAY, "subject": "高等数学", "duration_minutes": 25, "plan_id": plan["id"],
        }, today=BASE_DATE)
        self.assertEqual(self._plan_actual(plan["id"]), 25)
        db.delete_study_log(self.db_path, log["id"])
        self.assertEqual(self._plan_actual(plan["id"]), 0)

    def test_rebate_never_negative(self):
        plan = db.create_plan(self.db_path, {"plan_date": TODAY, "title": "关联计划", "planned_minutes": 60}, today=BASE_DATE)
        log = db.create_study_log(self.db_path, {
            "study_date": TODAY, "subject": "高等数学", "duration_minutes": 25, "plan_id": plan["id"],
        }, today=BASE_DATE)
        db.update_plan(self.db_path, plan["id"], {"actual_minutes": 5}, today=BASE_DATE)
        db.delete_study_log(self.db_path, log["id"])
        self.assertEqual(self._plan_actual(plan["id"]), 0)

    def test_delete_unlinked_log_leaves_plan(self):
        plan = db.create_plan(self.db_path, {"plan_date": TODAY, "title": "无关计划", "planned_minutes": 60}, today=BASE_DATE)
        db.update_plan(self.db_path, plan["id"], {"actual_minutes": 30}, today=BASE_DATE)
        log = db.create_study_log(self.db_path, {
            "study_date": TODAY, "subject": "高等数学", "duration_minutes": 25,
        }, today=BASE_DATE)
        db.delete_study_log(self.db_path, log["id"])
        self.assertEqual(self._plan_actual(plan["id"]), 30)


class TestBackupPreValidation(DbTestCase):
    """R5 回归：非法备份在快照前被拒绝，现有库与备份目录不受影响。"""

    def _snapshot_names(self):
        folder = self.tmp / "backups"
        return sorted(p.name for p in folder.glob("*.db")) if folder.exists() else []

    def test_invalid_difficulty_rejected_before_snapshot(self):
        payload = db.export_backup(self.db_path)
        payload["tables"]["mistakes"][0]["difficulty"] = 99
        before = self._snapshot_names()
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.db_path, payload, self.tmp / "backups")
        self.assertEqual(self._snapshot_names(), before)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 4)

    def test_invalid_image_url_rejected_before_snapshot(self):
        payload = db.export_backup(self.db_path)
        payload["tables"]["mistakes"][0]["images"] = [{"url": "https://evil.example/x.png", "caption": ""}]
        before = self._snapshot_names()
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.db_path, payload, self.tmp / "backups")
        self.assertEqual(self._snapshot_names(), before)
        self.assertEqual(len(self.query("SELECT id FROM mistakes")), 4)

    def test_invalid_duration_and_priority_rejected(self):
        payload = db.export_backup(self.db_path)
        payload["tables"]["study_logs"][0]["duration_minutes"] = 0
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.db_path, payload, self.tmp / "backups")
        payload = db.export_backup(self.db_path)
        payload["tables"]["daily_plans"][0]["priority"] = 9
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.db_path, payload, self.tmp / "backups")
        self.assertEqual(len(self.query("SELECT id FROM study_logs")), 3)

    def test_valid_import_still_snapshots_and_restores(self):
        payload = db.export_backup(self.db_path)
        result = db.import_backup(self.db_path, payload, self.tmp / "backups")
        self.assertTrue(result["restored"])
        self.assertEqual(len(self._snapshot_names()), 1)
        self.assertEqual(result["counts"]["mistakes"], 4)

    def test_old_backup_without_study_log_id_imports(self):
        payload = db.export_backup(self.db_path)
        for row in payload["tables"]["mistake_reviews"]:
            row.pop("study_log_id", None)
        result = db.import_backup(self.db_path, payload, self.tmp / "backups")
        self.assertTrue(result["restored"])
        rows = self.query("SELECT study_log_id FROM mistake_reviews")
        self.assertTrue(all(row["study_log_id"] is None for row in rows))


class TestLegacyMigration(DbTestCase):
    """C2 回归：既有旧库启动自动补列并按唯一匹配回填 study_log_id。"""

    def _build_legacy(self, duplicate_log=False):
        legacy_sql = db.SCHEMA_SQL.replace(
            "    reviewed_at    TEXT NOT NULL,\n"
            "    study_log_id   INTEGER REFERENCES study_logs(id) ON DELETE SET NULL\n);",
            "    reviewed_at    TEXT NOT NULL\n);",
        )
        self.assertNotEqual(legacy_sql, db.SCHEMA_SQL)
        path = self.tmp / "legacy.db"
        with db.connect(path) as con:
            con.executescript(legacy_sql)
            con.execute("INSERT INTO schema_meta(key, value) VALUES ('schema_version', '1')")
            con.execute(
                "INSERT INTO app_settings(key, value, updated_at)"
                " VALUES ('seed_status', 'active', '2026-12-13 09:00:00')"
            )
            cur = con.execute(
                "INSERT INTO mistakes(title, subject, chapter, stem, difficulty, mastery_status,"
                " review_stage, next_review_date, created_at, updated_at)"
                " VALUES ('旧库错题', '高等数学', '函数、极限与连续', '题干', 3, 'reviewing', 1,"
                " '2026-12-14', '2026-12-13 09:00:00', '2026-12-13 09:00:00')"
            )
            mid = cur.lastrowid
            cur = con.execute(
                "INSERT INTO mistake_reviews(mistake_id, result, prev_status, new_status, prev_stage,"
                " new_stage, spent_minutes, note, reviewed_at)"
                " VALUES (?, 'good', 'unmastered', 'reviewing', 0, 1, 15, '复盘笔记', '2026-12-13 10:00:00')",
                (mid,),
            )
            rid = cur.lastrowid
            log_ids = []
            for _ in range(2 if duplicate_log else 1):
                cur = con.execute(
                    "INSERT INTO study_logs(study_date, subject, chapter, activity_type, duration_minutes,"
                    " problem_count, efficiency, summary, is_demo, created_at, updated_at)"
                    " VALUES ('2026-12-13', '高等数学', '函数、极限与连续', '错题复盘', 15, 1, 4,"
                    " '复盘笔记', 0, '2026-12-13 10:00:00', '2026-12-13 10:00:00')"
                )
                log_ids.append(cur.lastrowid)
            con.commit()
        return path, rid, log_ids

    def _review_row(self, path, rid):
        with db.connect(path) as con:
            return dict(con.execute("SELECT * FROM mistake_reviews WHERE id = ?", (rid,)).fetchone())

    def test_migration_adds_column_and_backfills_unique_match(self):
        path, rid, log_ids = self._build_legacy()
        db.init_db(path, today=BASE_DATE)
        row = self._review_row(path, rid)
        self.assertEqual(row["study_log_id"], log_ids[0])
        data = db.get_dashboard(path, today=BASE_DATE)
        self.assertEqual(data["today_study_minutes"], 15)
        self.assertEqual(data["today_review_count"], 1)
        self.assertEqual(data["today_review_minutes"], 15)

    def test_ambiguous_match_not_bound(self):
        path, rid, log_ids = self._build_legacy(duplicate_log=True)
        db.init_db(path, today=BASE_DATE)
        row = self._review_row(path, rid)
        self.assertIsNone(row["study_log_id"])

    def test_migration_is_idempotent(self):
        path, rid, log_ids = self._build_legacy()
        db.init_db(path, today=BASE_DATE)
        db.init_db(path, today=BASE_DATE)
        row = self._review_row(path, rid)
        self.assertEqual(row["study_log_id"], log_ids[0])
        with db.connect(path) as con:
            columns = [r["name"] for r in con.execute("PRAGMA table_info(mistake_reviews)").fetchall()]
        self.assertEqual(columns.count("study_log_id"), 1)

    def test_mismatched_summary_not_bound(self):
        path, rid, log_ids = self._build_legacy()
        with db.connect(path) as con:
            con.execute("UPDATE study_logs SET summary = '手动写的其它总结' WHERE id = ?", (log_ids[0],))
            con.commit()
        db.init_db(path, today=BASE_DATE)
        self.assertIsNone(self._review_row(path, rid)["study_log_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
