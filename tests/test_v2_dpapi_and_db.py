"""V2 DPAPI 密钥存储、收件箱数据库、确认入库合并与 V1/V2 备份回归测试（全隔离临时库）。"""

import base64
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

import db  # noqa: E402
import dpapi_store  # noqa: E402
import server  # noqa: E402

SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
FIXED_DATE = "2026-06-15"


def _seed_v1_schema_only(db_path: Path) -> None:
    """构造仅含 V1 7张表的历史库（不含 V2 inbox_items/ai_settings/ai_usage_logs）。"""
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript("""
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE mistakes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL, subject TEXT NOT NULL, chapter TEXT NOT NULL,
            question_type TEXT NOT NULL DEFAULT '解答题', source TEXT NOT NULL DEFAULT '',
            difficulty INTEGER NOT NULL DEFAULT 3, stem TEXT NOT NULL,
            wrong_attempt TEXT NOT NULL DEFAULT '', solution TEXT NOT NULL DEFAULT '',
            key_takeaway TEXT NOT NULL DEFAULT '', error_tags TEXT NOT NULL DEFAULT '[]',
            images TEXT NOT NULL DEFAULT '[]', mastery_status TEXT NOT NULL DEFAULT 'unmastered',
            review_stage INTEGER NOT NULL DEFAULT 0, review_count INTEGER NOT NULL DEFAULT 0,
            consecutive_correct INTEGER NOT NULL DEFAULT 0, last_reviewed_at TEXT,
            next_review_date TEXT NOT NULL, is_starred INTEGER NOT NULL DEFAULT 0,
            is_demo INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE mistake_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mistake_id INTEGER NOT NULL REFERENCES mistakes(id) ON DELETE CASCADE,
            result TEXT NOT NULL, prev_status TEXT NOT NULL, new_status TEXT NOT NULL,
            prev_stage INTEGER NOT NULL, new_stage INTEGER NOT NULL,
            spent_minutes INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT NOT NULL,
            study_log_id INTEGER REFERENCES study_logs(id) ON DELETE SET NULL
        );
        CREATE TABLE daily_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_date TEXT NOT NULL, title TEXT NOT NULL, subject TEXT NOT NULL DEFAULT '综合',
            category TEXT NOT NULL DEFAULT '刷题', priority INTEGER NOT NULL DEFAULT 2,
            planned_minutes INTEGER NOT NULL DEFAULT 45, actual_minutes INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'todo', note TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0, is_demo INTEGER NOT NULL DEFAULT 0,
            completed_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE study_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            study_date TEXT NOT NULL, subject TEXT NOT NULL, chapter TEXT NOT NULL DEFAULT '',
            activity_type TEXT NOT NULL DEFAULT '刷题', duration_minutes INTEGER NOT NULL,
            problem_count INTEGER NOT NULL DEFAULT 0, efficiency INTEGER NOT NULL DEFAULT 4,
            summary TEXT NOT NULL DEFAULT '', plan_id INTEGER REFERENCES daily_plans(id) ON DELETE SET NULL,
            is_demo INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE syllabus_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL, chapter TEXT NOT NULL, exam_scopes TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0, round1_status TEXT NOT NULL DEFAULT 'not_started',
            round2_status TEXT NOT NULL DEFAULT 'not_started', round3_status TEXT NOT NULL DEFAULT 'not_started',
            mastery_percent INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL, UNIQUE(subject, chapter)
        );
        """)
        con.execute("INSERT INTO schema_meta(key, value) VALUES ('schema_version', '1')")
        con.execute("INSERT INTO app_settings(key, value, updated_at) VALUES ('seed_status', 'cleared', '2026-06-01 10:00:00')")
        con.execute(
            "INSERT INTO mistakes(title, subject, chapter, stem, next_review_date, created_at, updated_at)"
            " VALUES ('历史错题1', '高等数学', '函数、极限与连续', '$\\lim_{x\\to 0} x=0$', '2026-06-16', '2026-06-01 10:00:00', '2026-06-01 10:00:00')"
        )
        con.commit()
    finally:
        con.close()


class V2DbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb-v2-db-"))
        self.ctx = server.AppContext(self.tmp / "workbench.db", web_dir=PROJECT_DIR / "web")
        self.ctx.ensure_database(today=FIXED_DATE)

    def tearDown(self) -> None:
        self.ctx.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _put_upload(self, ext: str = "png") -> str:
        name = f"{len(list(self.ctx.uploads_dir.iterdir())):032d}.{ext}"
        (self.ctx.uploads_dir / name).write_bytes(SAMPLE_PNG)
        return f"/uploads/{name}"


class TestDpapiSecretStore(V2DbTestCase):
    def test_origin_bound_dpapi_round_trip(self) -> None:
        self.assertTrue(dpapi_store.is_dpapi_available())
        secret = "sk-origin-bound-99887766"
        bound = dpapi_store.save_secret(
            self.ctx.secret_path, secret, bound_origin="https://Relay.Example.com:443/v1"
        )
        self.assertEqual(bound, "https://relay.example.com")
        raw = self.ctx.secret_path.read_bytes()
        self.assertNotIn(b"sk-origin-bound", raw)

        # 同源不同路径可读取，不同端口/域名严禁读取
        self.assertEqual(
            dpapi_store.load_secret_for_url(self.ctx.secret_path, "https://relay.example.com/custom/v2"),
            secret,
        )
        with self.assertRaises(dpapi_store.SecretOriginMismatchError):
            dpapi_store.load_secret_for_url(self.ctx.secret_path, "https://other.example.com/v1")
        with self.assertRaises(dpapi_store.SecretOriginMismatchError):
            dpapi_store.load_secret_for_url(self.ctx.secret_path, "http://relay.example.com:8080/v1")

        self.assertIn("••••", dpapi_store.mask_secret(secret))
        self.assertEqual(dpapi_store.scrub_secret(f"err: {secret}", secret), "err: [已隐藏密钥]")
        self.assertTrue(dpapi_store.delete_secret(self.ctx.secret_path))
        self.assertIsNone(dpapi_store.load_secret_for_url(self.ctx.secret_path, "https://relay.example.com/v1"))


class TestV1MigrationAndInboxLifecycle(V2DbTestCase):
    def test_v1_db_migrates_cleanly_to_v2(self) -> None:
        v1_path = self.tmp / "legacy_v1.db"
        _seed_v1_schema_only(v1_path)
        info = db.init_db(v1_path, today=FIXED_DATE)
        self.assertEqual(info["schema_version"], "1")
        self.assertFalse(info["seeded"])
        mistakes = db.list_mistakes(v1_path, today=FIXED_DATE)
        self.assertEqual(mistakes["total"], 1)
        self.assertEqual(mistakes["items"][0]["title"], "历史错题1")
        cfg = db.get_ai_settings(v1_path)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["daily_call_limit"], 50)

    def test_confirm_merges_short_solution_and_preserves_all_non_duplicate_sections(self) -> None:
        u1 = self._put_upload()
        u2 = self._put_upload()
        item = db.create_inbox_item(self.ctx.db_path, {
            "title": "定积分奇偶性与分布积分",
            "source_type": "handwritten",
            "subject_hint": "高等数学",
            "note": "手写步骤卡住",
            "images": [
                {"url": u1, "caption": "正面", "role": "question"},
                {"url": u2, "caption": "草稿", "role": "draft"},
            ],
        })
        res = db.confirm_inbox_item(self.ctx.db_path, item["id"], {
            "questions": [{
                "title": "奇偶性化简后分部积分",
                "subject": "高等数学",
                "chapter": "一元函数积分学",
                "question_type": "解答题",
                "difficulty": 4,
                "stem": "计算 $\\int_{-1}^{1} (x^3 \\cos x + x e^x)\\,dx$。",
                "wrong_attempt": "直接全程分部积分算错了符号。",
                "solution": "先拆成奇函数与偶函数之和，奇函数在对称区间积分为 $0$。",
                "error_analysis": "未利用 $[-1, 1]$ 对称区间奇函数积分性质，计算冗长出错。",
                "derivation": "1. $x^3\\cos x$ 为奇函数故积分为 $0$；\n2. 仅剩 $2\\int_0^1 x e^x\\,dx$（分部积分可得）。",
                "final_answer": "$$2$$",
                "variants": ["若区间改为 $[0, 2]$，不可再用对称奇偶性。"],
                "doubts": ["题干左上角系数是否为 $1$ 请对照原图确认。"],
                "error_tags": ["方法不熟", "计算失误"],
                "key_takeaway": "对称区间先判奇偶性。",
                "image_indices": [0, 1],
            }],
        }, today=FIXED_DATE)
        m = res["mistakes"][0]
        sol = m["solution"]
        # 保留原本简短 solution 的同时保留所有解析部分且不重复
        self.assertIn("奇函数在对称区间积分为 $0$", sol)
        self.assertIn("【错因剖析】", sol)
        self.assertIn("【分步推导】", sol)
        self.assertIn("【参考答案】", sol)
        self.assertIn("【同类变式】", sol)
        self.assertIn("【待人工核对疑点】", sol)
        self.assertEqual(len(m["images"]), 2)
        self.assertEqual(res["inbox_item"]["status"], "imported")

        # 若 solution 本身已包含部分段落，再次合并不得重复
        merged_again = db.merge_solution_with_analysis({
            "solution": sol,
            "error_analysis": "未利用 $[-1, 1]$ 对称区间奇函数积分性质，计算冗长出错。",
            "derivation": "1. $x^3\\cos x$ 为奇函数故积分为 $0$；\n2. 仅剩 $2\\int_0^1 x e^x\\,dx$（分部积分可得）。",
            "final_answer": "$$2$$",
            "variants": ["若区间改为 $[0, 2]$，不可再用对称奇偶性。"],
            "doubts": ["题干左上角系数是否为 $1$ 请对照原图确认。"],
        })
        self.assertEqual(merged_again.count("【错因剖析】"), 1)
        self.assertEqual(merged_again.count("【参考答案】"), 1)

        # 已入库不允许重复确认
        with self.assertRaises(db.ValidationError):
            db.confirm_inbox_item(self.ctx.db_path, item["id"], {}, today=FIXED_DATE)

    def test_processing_lock_rejects_concurrent_and_confirm(self) -> None:
        item = db.create_inbox_item(self.ctx.db_path, {
            "source_type": "draft",
            "raw_text": "求 $\\lim_{x\\to 0} \\frac{\\sin x}{x}$",
        })
        locked = db.set_inbox_ai_processing(self.ctx.db_path, item["id"])
        self.assertEqual(locked["status"], "processing")
        with self.assertRaises(db.ConflictError):
            db.set_inbox_ai_processing(self.ctx.db_path, item["id"])
        with self.assertRaises(db.ConflictError):
            db.confirm_inbox_item(self.ctx.db_path, item["id"], {
                "questions": [{"title": "x", "subject": "高等数学", "chapter": "函数、极限与连续", "stem": "x"}],
            }, today=FIXED_DATE)

    def test_backup_v1_v2_round_trip_and_restart_persistence(self) -> None:
        u1 = self._put_upload()
        dpapi_store.save_secret(self.ctx.secret_path, "sk-backup-must-not-export", bound_origin="https://api.a.example")
        db.update_ai_settings(self.ctx.db_path, {
            "enabled": True,
            "base_url": "https://api.a.example/v1",
            "vision_model": "gpt-4o",
            "daily_call_limit": 25,
        })
        item = db.create_inbox_item(self.ctx.db_path, {
            "source_type": "paper",
            "raw_text": "矩阵特征值求解",
            "images": [{"url": u1, "caption": "", "role": "question"}],
        })
        db.record_ai_usage(self.ctx.db_path, action="test", model="gpt-4o", status="success", total_tokens=12, created_at=f"{FIXED_DATE} 10:00:00")

        exported = db.export_backup(self.ctx.db_path)
        self.assertEqual(exported["schema_version"], "1")
        self.assertIn("inbox_items", exported["tables"])
        self.assertIn("ai_settings", exported["tables"])
        self.assertIn("ai_usage_logs", exported["tables"])
        serialized = json.dumps(exported, ensure_ascii=False)
        self.assertNotIn("sk-backup-must-not-export", serialized)

        # 含非法 api_key 字段的备份必须被预校验拒绝，且不生成快照
        bad_payload = json.loads(serialized)
        bad_payload["tables"]["ai_settings"][0]["api_key"] = "leak"
        with self.assertRaises(db.ValidationError):
            db.import_backup(self.ctx.db_path, bad_payload, self.ctx.backups_dir)
        self.assertEqual(list(self.ctx.backups_dir.glob("*.db")), [])

        # 修改后恢复 V2 备份
        db.delete_inbox_item(self.ctx.db_path, item["id"])
        res = db.import_backup(self.ctx.db_path, exported, self.ctx.backups_dir)
        self.assertTrue(res["restored"])
        self.assertEqual(len(db.list_inbox_items(self.ctx.db_path)["items"]), 1)

        # V1 旧格式备份（无 V2 三张表）也可导入，且保留单例 ai_settings
        v1_only = json.loads(serialized)
        for tbl in db.OPTIONAL_BACKUP_TABLES:
            v1_only["tables"].pop(tbl, None)
        res_v1 = db.import_backup(self.ctx.db_path, v1_only, self.ctx.backups_dir)
        self.assertTrue(res_v1["restored"])
        self.assertFalse(db.get_ai_settings(self.ctx.db_path)["enabled"])

        # 模拟重启：新建 AppContext 指向同一路径仍可读取所有持久化数据与密钥
        ctx2 = server.AppContext(self.ctx.db_path, web_dir=PROJECT_DIR / "web")
        try:
            ctx2.ensure_database(today=FIXED_DATE)
            self.assertEqual(
                dpapi_store.load_secret_for_url(ctx2.secret_path, "https://api.a.example/v1"),
                "sk-backup-must-not-export",
            )
        finally:
            ctx2.close()

    def test_draft_solution_stays_independent_and_strips_legacy_auto_blocks_on_edit_and_confirm(self) -> None:
        # 预置一道已有 V1 用户错题，确认 V2 草稿编辑/清理/入库全程不改动原 V1 数据
        v1_existing = db.create_mistake(self.ctx.db_path, {
            "title": "原有 V1 用户错题",
            "subject": "线性代数",
            "chapter": "行列式",
            "stem": "计算四阶行列式",
            "solution": "按第一行展开即可。",
        }, today=FIXED_DATE)
        v1_snapshot = db.get_mistake(self.ctx.db_path, v1_existing["id"])

        # 1) save_inbox_ai_result 阶段：solution 仅保存独立短解法（未提供时保持为空，不预先拼装推导/答案）
        item1 = db.create_inbox_item(self.ctx.db_path, {"source_type": "paper", "raw_text": "独立字段测试"})
        saved = db.save_inbox_ai_result(self.ctx.db_path, item1["id"], {
            "version": 2,
            "mode": "single",
            "summary": "已识别",
            "questions": [{
                "title": "独立解法与独立推导",
                "subject": "高等数学",
                "chapter": "一元函数积分学",
                "stem": "求积分 $I$",
                "error_analysis": "初始错因",
                "derivation": "分步推导 A",
                "final_answer": "$111$",
                "solution": "短解法：先换元。",
                "variants": ["变式 1"],
                "doubts": ["疑点 1"],
            }],
        }, "mock-vision")
        q_saved = saved["ai_draft"]["questions"][0]
        self.assertEqual(q_saved["solution"], "短解法：先换元。")
        self.assertNotIn("【分步推导】", q_saved["solution"])
        self.assertNotIn("【参考答案】", q_saved["solution"])

        # 2) 模拟旧库行：ai_draft.questions[0]["solution"] 已含旧版自动拼装的 5 个块
        legacy_solution = (
            "短解法：先判奇偶性。\n\n"
            "【错因剖析】\n旧错因\n\n"
            "【分步推导】\n旧推导\n\n"
            "【参考答案】\n$111$\n\n"
            "【同类变式】\n- 旧变式\n\n"
            "【待人工核对疑点】\n- 旧疑点"
        )
        legacy_q = {
            "title": "旧库历史草稿",
            "subject": "高等数学",
            "chapter": "一元函数积分学",
            "question_type": "解答题",
            "difficulty": 3,
            "stem": "对称区间积分",
            "wrong_attempt": "",
            "error_analysis": "旧错因",
            "error_tags": [],
            "derivation": "旧推导",
            "final_answer": "$111$",
            "solution": legacy_solution,
            "key_takeaway": "对称化简",
            "variants": ["旧变式"],
            "doubts": ["旧疑点"],
            "confidence": "high",
            "image_indices": [],
        }
        with db.connect(self.ctx.db_path) as con:
            cur = con.execute(
                "INSERT INTO inbox_items"
                "(batch_id, origin, origin_device_id, origin_device_name, source_type,"
                " title, subject_hint, note, raw_text, images, status, ai_draft,"
                " ai_error, ai_model_used, ai_attempts, ai_updated_at,"
                " imported_mistake_ids, created_at, updated_at)"
                " VALUES ('', 'desktop', '', '', 'paper', '旧库行', '', '', '题干', '[]', 'ready', ?,"
                " '', 'old-model', 1, '2026-06-15 10:00:00', '[]', '2026-06-15 10:00:00', '2026-06-15 10:00:00')",
                (json.dumps({"version": 2, "mode": "single", "summary": "", "questions": [legacy_q]}, ensure_ascii=False),),
            )
            legacy_id = cur.lastrowid
            cur2 = con.execute(
                "INSERT INTO inbox_items"
                "(batch_id, origin, origin_device_id, origin_device_name, source_type,"
                " title, subject_hint, note, raw_text, images, status, ai_draft,"
                " ai_error, ai_model_used, ai_attempts, ai_updated_at,"
                " imported_mistake_ids, created_at, updated_at)"
                " VALUES ('', 'desktop', '', '', 'paper', '旧库行2', '', '', '题干2', '[]', 'ready', ?,"
                " '', 'old-model', 1, '2026-06-15 10:00:00', '[]', '2026-06-15 10:00:00', '2026-06-15 10:00:00')",
                (json.dumps({"version": 2, "mode": "single", "summary": "", "questions": [legacy_q]}, ensure_ascii=False),),
            )
            legacy_id_2 = cur2.lastrowid
            con.commit()

        # 读取旧行：自动去除自动拼装部分，只保留用户真实短解法
        loaded_legacy = db.get_inbox_item(self.ctx.db_path, legacy_id)
        self.assertEqual(loaded_legacy["ai_draft"]["questions"][0]["solution"], "短解法：先判奇偶性。")

        # 3) 模拟未读取新版、直接带着旧 auto-merged solution 提交改答案，并反复保存 3 次
        # 首先还原 DB 中旧库的 raw legacy_solution 模拟未先升级的存量场景
        with db.connect(self.ctx.db_path) as con:
            con.execute(
                "UPDATE inbox_items SET ai_draft = ? WHERE id = ?",
                (json.dumps({"version": 2, "mode": "single", "summary": "", "questions": [legacy_q]}, ensure_ascii=False), legacy_id),
            )
            con.commit()

        edited_payload = dict(legacy_q, derivation="新推导：换元 $u=x^2$", final_answer="$222$")
        for _ in range(3):
            edited_res = db.update_inbox_item(self.ctx.db_path, legacy_id, {
                "ai_draft": {"version": 2, "mode": "single", "summary": "已改答案", "questions": [edited_payload]},
            })
        edited_q = edited_res["ai_draft"]["questions"][0]
        self.assertEqual(edited_q["solution"], "短解法：先判奇偶性。")
        self.assertNotIn("_prev_refs", edited_res["ai_draft"])
        self.assertEqual(edited_q["final_answer"], "$222$")
        self.assertEqual(edited_q["derivation"], "新推导：换元 $u=x^2$")

        # 确认入库：即使直接带着旧草稿文本确认，也不应含有旧自动答案 $111$ 或 旧推导，短解法与新推导/新答案均留存且仅一次
        conf1 = db.confirm_inbox_item(self.ctx.db_path, legacy_id, {"questions": [edited_payload]}, today=FIXED_DATE)
        sol1 = conf1["mistakes"][0]["solution"]
        self.assertIn("短解法：先判奇偶性。", sol1)
        self.assertIn("新推导：换元 $u=x^2$", sol1)
        self.assertIn("$222$", sol1)
        self.assertNotIn("$111$", sol1)
        self.assertNotIn("旧推导", sol1)
        self.assertEqual(sol1.count("【参考答案】"), 1)
        self.assertEqual(sol1.count("【分步推导】"), 1)

        # 4) 未经保存草稿、直接带着旧 auto-merged solution + 改后 final_answer 确认入库 legacy_id_2，
        # 同时额外在 solution 中保留用户真实手写一段自定义提示，验证手写内容与新答案保留、旧自动段落剔除
        direct_q = dict(
            legacy_q,
            solution=legacy_solution + "\n\n【参考答案】\n用户手写补充结论",
            derivation="直改推导",
            final_answer="$333$",
        )
        conf2 = db.confirm_inbox_item(self.ctx.db_path, legacy_id_2, {"questions": [direct_q]}, today=FIXED_DATE)
        sol2 = conf2["mistakes"][0]["solution"]
        self.assertIn("短解法：先判奇偶性。", sol2)
        self.assertIn("用户手写补充结论", sol2)
        self.assertIn("直改推导", sol2)
        self.assertIn("$333$", sol2)
        self.assertNotIn("$111$", sol2)
        self.assertNotIn("旧推导", sol2)

        # 原 V1 用户数据完全未被修改
        v1_after = db.get_mistake(self.ctx.db_path, v1_existing["id"])
        self.assertEqual(v1_after, v1_snapshot)

    def test_imported_blocks_draft_status_patch_processing_blocks_edit_and_startup_recovers(self) -> None:
        base_q = {
            "title": "定积分基础确认题",
            "subject": "高等数学",
            "chapter": "一元函数积分学",
            "stem": "初始手录题干 $\\int_0^1 x\\,dx$",
            "derivation": "原函数 $\\frac{1}{2}x^2$",
            "final_answer": "$\\frac{1}{2}$",
            "solution": "短解法：直接积分。",
        }

        # 1) 人工手录（无 ai_draft）与 failed 状态下直接确认入库均保留已确认 ai_draft 并清空 ai_error
        manual_item = db.create_inbox_item(self.ctx.db_path, {
            "source_type": "draft",
            "raw_text": "纯人工手录素材",
        })
        manual_item = db.save_inbox_ai_error(self.ctx.db_path, manual_item["id"], "之前超时失败", "mock-v")
        self.assertEqual(manual_item["status"], "failed")
        self.assertIsNone(manual_item["ai_draft"])

        before_mistakes = db.list_mistakes(self.ctx.db_path, page_size=100)["total"]
        conf_manual = db.confirm_inbox_item(self.ctx.db_path, manual_item["id"], {
            "questions": [base_q],
        }, today=FIXED_DATE)
        self.assertEqual(conf_manual["inbox_item"]["status"], "imported")
        self.assertEqual(conf_manual["inbox_item"]["ai_error"], "")
        self.assertIsNotNone(conf_manual["inbox_item"]["ai_draft"])
        self.assertNotIn("_prev_refs", conf_manual["inbox_item"]["ai_draft"])
        saved_q = conf_manual["inbox_item"]["ai_draft"]["questions"][0]
        self.assertEqual(saved_q["stem"], base_q["stem"])
        self.assertEqual(saved_q["final_answer"], base_q["final_answer"])
        self.assertEqual(saved_q["derivation"], base_q["derivation"])
        self.assertEqual(saved_q["solution"], "短解法：直接积分。")
        reloaded_manual = db.get_inbox_item(self.ctx.db_path, manual_item["id"])
        self.assertEqual(reloaded_manual["ai_draft"]["questions"][0]["stem"], base_q["stem"])
        self.assertEqual(reloaded_manual["ai_draft"]["questions"][0]["final_answer"], base_q["final_answer"])

        # 2) 复现主理人场景：已入库条目禁止通过 PATCH 修改 ai_draft 或 status，且不影响元数据 note 更新
        tamper_q = dict(base_q, stem="企图重入库篡改题干", final_answer="$999$")
        for bad_patch in (
            {"ai_draft": {"questions": [tamper_q]}},
            {"status": "ready"},
            {"status": "pending"},
            {"note": "顺带改备注", "ai_draft": None},
        ):
            with self.assertRaises(db.ValidationError):
                db.update_inbox_item(self.ctx.db_path, manual_item["id"], bad_patch)
        with self.assertRaises(db.ValidationError):
            db.save_inbox_ai_result(self.ctx.db_path, manual_item["id"], {"questions": [tamper_q]}, "mock-v")
        with self.assertRaises(db.ValidationError):
            db.save_inbox_ai_error(self.ctx.db_path, manual_item["id"], "fake error", "mock-v")
        with self.assertRaises(db.ValidationError):
            db.confirm_inbox_item(self.ctx.db_path, manual_item["id"], {"questions": [tamper_q]}, today=FIXED_DATE)

        after_tamper = db.get_inbox_item(self.ctx.db_path, manual_item["id"])
        self.assertEqual(after_tamper["status"], "imported")
        self.assertEqual(after_tamper["ai_draft"]["questions"][0]["stem"], base_q["stem"])
        self.assertEqual(db.list_mistakes(self.ctx.db_path, page_size=100)["total"], before_mistakes + 1)

        note_updated = db.update_inbox_item(self.ctx.db_path, manual_item["id"], {"note": "已入库补充备注"})
        self.assertEqual(note_updated["status"], "imported")
        self.assertEqual(note_updated["note"], "已入库补充备注")

        # 3) 对照组条目 + 手机端 processing 条目：processing 期间禁止编辑与入库，读取接口绝不自动恢复
        pending_ctrl = db.create_inbox_item(self.ctx.db_path, {"source_type": "paper", "raw_text": "pending 对照"})
        ready_ctrl = db.save_inbox_ai_result(
            self.ctx.db_path,
            db.create_inbox_item(self.ctx.db_path, {"source_type": "paper", "raw_text": "ready 对照"})["id"],
            {"version": 2, "mode": "single", "summary": "ready", "questions": [base_q]},
            "mock-v",
        )
        proc_item = db.create_inbox_item(
            self.ctx.db_path,
            {"source_type": "paper", "raw_text": "中断恢复测试题"},
            origin="mobile",
            origin_device_id="dev_proc_1",
            origin_device_name="TestPhone",
        )
        proc_item = db.save_inbox_ai_result(
            self.ctx.db_path,
            proc_item["id"],
            {"version": 2, "mode": "single", "summary": "旧草稿", "questions": [base_q]},
            "mock-v",
        )
        locked = db.set_inbox_ai_processing(self.ctx.db_path, proc_item["id"])
        self.assertEqual(locked["status"], "processing")

        for blocked_patch in (
            {"note": "解析中改备注"},
            {"title": "解析中改标题"},
            {"ai_draft": {"questions": [tamper_q]}},
            {"status": "ready"},
        ):
            with self.assertRaises(db.ConflictError):
                db.update_inbox_item(self.ctx.db_path, proc_item["id"], blocked_patch)
        with self.assertRaises(db.ConflictError):
            db.confirm_inbox_item(self.ctx.db_path, proc_item["id"], {"questions": [base_q]}, today=FIXED_DATE)
        with self.assertRaises(db.ConflictError):
            db.set_inbox_ai_processing(self.ctx.db_path, proc_item["id"])

        # 正常运行期读接口反复调用后仍保持 processing（绝不在读路径偷偷恢复）
        self.assertEqual(db.get_inbox_item(self.ctx.db_path, proc_item["id"])["status"], "processing")
        listed_proc = next(
            it for it in db.list_inbox_items(self.ctx.db_path, page_size=50)["items"] if it["id"] == proc_item["id"]
        )
        self.assertEqual(listed_proc["status"], "processing")
        self.assertEqual(
            db.list_device_submissions(self.ctx.db_path, "dev_proc_1")["items"][0]["status"], "processing"
        )
        self.assertEqual(
            db.get_device_submission(self.ctx.db_path, "dev_proc_1", proc_item["id"])["item"]["status"], "processing"
        )

        # 4) 仅在服务真实启动初始化（ensure_database -> init_db）时将中断的 processing 恢复为 failed
        ctx2 = server.AppContext(self.ctx.db_path, web_dir=PROJECT_DIR / "web")
        try:
            restart_info = ctx2.ensure_database(today=FIXED_DATE)
            self.assertEqual(restart_info["recovered_processing"], 1)
            second_init = ctx2.ensure_database(today=FIXED_DATE)
            self.assertEqual(second_init["recovered_processing"], 0)
        finally:
            ctx2.close()

        recovered = db.get_inbox_item(self.ctx.db_path, proc_item["id"])
        self.assertEqual(recovered["status"], "failed")
        self.assertIn("重启中断", recovered["ai_error"])
        self.assertEqual(recovered["ai_draft"]["questions"][0]["stem"], base_q["stem"])
        # 对照组状态丝毫未变
        self.assertEqual(db.get_inbox_item(self.ctx.db_path, pending_ctrl["id"])["status"], "pending")
        self.assertEqual(db.get_inbox_item(self.ctx.db_path, ready_ctrl["id"])["status"], "ready")
        self.assertEqual(db.get_inbox_item(self.ctx.db_path, manual_item["id"])["status"], "imported")

        # 恢复后可重新编辑、发起 AI 解析或直接手动确认入库
        edited_after_recover = db.update_inbox_item(self.ctx.db_path, proc_item["id"], {"note": "重启后补充"})
        self.assertEqual(edited_after_recover["note"], "重启后补充")
        re_locked = db.set_inbox_ai_processing(self.ctx.db_path, proc_item["id"])
        self.assertEqual(re_locked["status"], "processing")
        re_saved = db.save_inbox_ai_result(
            self.ctx.db_path,
            proc_item["id"],
            {"version": 2, "mode": "single", "summary": "重试完成", "questions": [base_q]},
            "mock-v",
        )
        self.assertEqual(re_saved["status"], "ready")
        conf_recovered = db.confirm_inbox_item(self.ctx.db_path, proc_item["id"], {}, today=FIXED_DATE)
        self.assertEqual(conf_recovered["inbox_item"]["status"], "imported")


if __name__ == "__main__":
    unittest.main(verbosity=2)
