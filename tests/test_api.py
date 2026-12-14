"""端到端 HTTP API 回归测试：静态资源 MIME、错题生命周期、上传安全、路径穿越与边界错误。

使用 ThreadingHTTPServer(("127.0.0.1", 0)) 与隔离临时数据库，
绝不读写项目真实 data/workbench.db。
"""

import base64
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import quote

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

import db  # noqa: E402
import server  # noqa: E402

# 1x1 透明 PNG（真实魔数头，用于合法上传用例）
PNG_1PX_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
UPLOAD_URL_RE = re.compile(r"^/uploads/[a-f0-9]{32}\.(png|jpg|webp)$")


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wb-test-api-"))
        self.ctx = server.AppContext(self.tmp / "workbench.db", web_dir=PROJECT_DIR / "web")
        db.init_db(self.ctx.db_path)
        self.httpd = server.create_server(self.ctx, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.today = date.today()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp)

    # -- 请求helper ---------------------------------------------------------
    def raw_request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            payload = None
            final_headers = dict(headers or {})
            if body is not None:
                if isinstance(body, (dict, list)):
                    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    final_headers.setdefault("Content-Type", "application/json; charset=utf-8")
                elif isinstance(body, str):
                    payload = body.encode("utf-8")
                    final_headers.setdefault("Content-Type", "application/json; charset=utf-8")
                else:
                    payload = body
            conn.request(method, quote(path, safe="/%?=&:@+$,!*'()~#"), body=payload, headers=final_headers)
            response = conn.getresponse()
            data = response.read()
            return response.status, {key.lower(): value for key, value in response.getheaders()}, data
        finally:
            conn.close()

    def call(self, method, path, body=None, headers=None):
        status, response_headers, data = self.raw_request(method, path, body, headers)
        try:
            parsed = json.loads(data.decode("utf-8")) if data else {}
        except ValueError:
            parsed = {"_raw": data}
        return status, response_headers, parsed

    def iso(self, offset=0):
        return (self.today + timedelta(days=offset)).isoformat()

    def create_mistake(self, **overrides):
        payload = {
            "title": "API 测试错题",
            "subject": "高等数学",
            "chapter": "函数、极限与连续",
            "stem": "求 $\\lim_{x \\to 0} \\frac{\\sin x}{x}$",
            "difficulty": 3,
            "error_tags": ["计算失误"],
        }
        payload.update(overrides)
        status, _, body = self.call("POST", "/api/mistakes", payload)
        self.assertEqual(status, 201, body)
        return body["mistake"]


class TestStaticAssets(ApiTestCase):
    def test_index_html(self):
        status, headers, body = self.raw_request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("charset=utf-8", headers["content-type"])
        self.assertIn("考研数学学习工作台", body.decode("utf-8"))

    def test_stylesheet(self):
        status, headers, body = self.raw_request("GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers["content-type"])
        self.assertIn("--accent", body.decode("utf-8"))

    def test_javascript_mime_types(self):
        for name in ("/app.js", "/api.js", "/math-render.js"):
            with self.subTest(name=name):
                status, headers, body = self.raw_request("GET", name)
                self.assertEqual(status, 200)
                self.assertIn("application/javascript", headers["content-type"])
                self.assertIn("charset=utf-8", headers["content-type"])
                self.assertGreater(len(body), 100)

    def test_missing_static_returns_404(self):
        status, _, _ = self.raw_request("GET", "/does-not-exist.js")
        self.assertEqual(status, 404)

    def test_static_path_traversal_blocked(self):
        for path in ("/../server.py", "/..%2Fserver.py", "/%2e%2e/db.py"):
            with self.subTest(path=path):
                status, _, _ = self.raw_request("GET", path)
                self.assertIn(status, (400, 404))

    def test_no_external_cdn_references(self):
        _, _, body = self.raw_request("GET", "/")
        text = body.decode("utf-8")
        self.assertNotIn("cdn.", text)
        self.assertNotIn("https://", text.replace("http://www.w3.org/2000/svg", ""))
        self.assertNotIn("<script src=\"http", text)

    def test_api_json_headers(self):
        _, headers, _ = self.raw_request("GET", "/api/health")
        self.assertIn("application/json", headers["content-type"])
        self.assertIn("charset=utf-8", headers["content-type"])
        self.assertEqual(headers.get("cache-control"), "no-store")


class TestHealthMetaDashboard(ApiTestCase):
    def test_health(self):
        status, _, body = self.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["db_ok"])
        self.assertEqual(body["version"], "1.0.0")
        self.assertEqual(body["today"], self.iso())

    def test_meta(self):
        status, _, body = self.call("GET", "/api/meta")
        self.assertEqual(status, 200)
        for key in ("settings", "subjects", "chapters_by_subject", "error_tags",
                    "question_types", "activity_types", "plan_templates", "has_demo_data"):
            self.assertIn(key, body)
        self.assertEqual(sum(len(v) for v in body["chapters_by_subject"].values()), 19)
        self.assertEqual(len(body["plan_templates"]), 3)
        self.assertTrue(body["has_demo_data"])
        self.assertEqual(body["settings"]["exam_type"], "math1")

    def test_dashboard(self):
        status, _, body = self.call("GET", "/api/dashboard")
        self.assertEqual(status, 200)
        for key in ("today", "countdown_days", "today_study_minutes", "daily_target_minutes",
                    "today_problem_count", "today_plan_total", "today_plan_done", "streak_days",
                    "mistakes_summary", "daily_trend", "subject_breakdown", "weak_chapters", "error_tag_stats"):
            self.assertIn(key, body)
        self.assertEqual(len(body["daily_trend"]), 7)
        self.assertEqual(body["streak_days"], 3)
        self.assertEqual(body["mistakes_summary"]["total"], 4)

    def test_dashboard_range_switch(self):
        for span in (7, 14, 30):
            status, _, body = self.call("GET", f"/api/dashboard?range={span}")
            self.assertEqual(status, 200)
            self.assertEqual(len(body["daily_trend"]), span)
        status, _, body = self.call("GET", "/api/dashboard?range=10")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "INVALID_INPUT")

    def test_settings_patch(self):
        status, _, body = self.call("PATCH", "/api/settings", {"exam_type": "math2", "daily_target_minutes": 240, "theme": "dark"})
        self.assertEqual(status, 200)
        self.assertEqual(body["settings"]["exam_type"], "math2")
        self.assertEqual(body["settings"]["daily_target_minutes"], 240)
        self.assertEqual(body["settings"]["theme"], "dark")
        _, _, meta = self.call("GET", "/api/meta")
        self.assertEqual(meta["settings"]["theme"], "dark")

    def test_settings_invalid_values(self):
        for patch in ({"exam_type": "math9"}, {"daily_target_minutes": 5}, {"daily_review_limit": 500},
                      {"theme": "neon"}, {"exam_date": "not-a-date"}, {"nope": 1}):
            with self.subTest(patch=patch):
                status, _, body = self.call("PATCH", "/api/settings", patch)
                self.assertEqual(status, 400)
                self.assertIn("message", body["error"])

    def test_unknown_api_route(self):
        status, _, body = self.call("GET", "/api/not-a-real-endpoint")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")

    def test_wrong_method_on_api(self):
        status, _, _ = self.call("POST", "/api/health", {})
        self.assertEqual(status, 404)


class TestMistakeLifecycle(ApiTestCase):
    def test_full_lifecycle(self):
        created = self.create_mistake(title="生命周期错题", source="660题 第88题", review_immediately=True)
        mid = created["id"]
        self.assertEqual(created["next_review_date"], self.iso())

        status, _, detail = self.call("GET", f"/api/mistakes/{mid}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["mistake"]["title"], "生命周期错题")
        self.assertEqual(detail["reviews"], [])
        self.assertEqual(set(detail["review_preview"]), {"again", "hard", "good", "easy"})

        status, _, updated = self.call("PUT", f"/api/mistakes/{mid}", {"title": "改后标题", "difficulty": 5})
        self.assertEqual(status, 200)
        self.assertEqual(updated["mistake"]["title"], "改后标题")
        self.assertEqual(updated["mistake"]["difficulty"], 5)

        status, _, review = self.call("POST", f"/api/mistakes/{mid}/review",
                                      {"result": "good", "spent_minutes": 8, "note": "独立做出", "log_study": True})
        self.assertEqual(status, 200)
        self.assertEqual(review["mistake"]["review_count"], 1)
        self.assertEqual(review["mistake"]["review_stage"], 1)
        self.assertIn("study_log", review)
        self.assertEqual(review["study_log"]["duration_minutes"], 8)

        status, _, logs = self.call("GET", f"/api/study-logs?date={self.iso()}")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["activity_type"] == "错题复盘" and item["duration_minutes"] == 8 for item in logs["items"]))

        status, _, queue = self.call("GET", "/api/reviews/queue")
        self.assertEqual(status, 200)
        for key in ("items", "total_due", "overdue_count", "reviewed_today"):
            self.assertIn(key, queue)
        self.assertEqual(queue["reviewed_today"], 1)
        self.assertNotIn(mid, [item["id"] for item in queue["items"]])

        status, _, deleted = self.call("DELETE", f"/api/mistakes/{mid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["id"], mid)
        status, _, _ = self.call("GET", f"/api/mistakes/{mid}")
        self.assertEqual(status, 404)

    def test_review_again_resets(self):
        created = self.create_mistake(review_immediately=True)
        self.call("POST", f"/api/mistakes/{created['id']}/review", {"result": "easy"})
        status, _, body = self.call("POST", f"/api/mistakes/{created['id']}/review", {"result": "again"})
        self.assertEqual(status, 200)
        self.assertEqual(body["mistake"]["mastery_status"], "unmastered")
        self.assertEqual(body["mistake"]["review_stage"], 0)
        self.assertEqual(body["mistake"]["next_review_date"], self.iso(1))

    def test_review_invalid_result(self):
        created = self.create_mistake()
        status, _, body = self.call("POST", f"/api/mistakes/{created['id']}/review", {"result": "perfect"})
        self.assertEqual(status, 400)
        status, _, _ = self.call("POST", f"/api/mistakes/{created['id']}/review", {})
        self.assertEqual(status, 400)

    def test_list_filters_and_pagination(self):
        self.create_mistake(title="筛选甲", subject="线性代数", chapter="行列式", next_review_date=self.iso(-2))
        status, _, body = self.call("GET", "/api/mistakes?subject=线性代数")
        self.assertEqual(status, 200)
        self.assertTrue(all(item["subject"] == "线性代数" for item in body["items"]))
        status, _, overdue = self.call("GET", "/api/mistakes?due=overdue")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(overdue["total"], 1)
        status, _, page = self.call("GET", "/api/mistakes?page=1&page_size=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["page_size"], 2)
        self.assertIn("counts", page)

    def test_list_invalid_params(self):
        for query in ("sort=nope", "page=0", "page_size=9999", "due=whenever", "mastery_status=unknown", "difficulty=9"):
            with self.subTest(query=query):
                status, _, body = self.call("GET", f"/api/mistakes?{query}")
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], "INVALID_INPUT")

    def test_invalid_ids(self):
        for path in ("/api/mistakes/999999", "/api/mistakes/abc", "/api/mistakes/0"):
            with self.subTest(path=path):
                status, _, _ = self.call("GET", path)
                self.assertEqual(status, 404)
        status, _, _ = self.call("DELETE", "/api/mistakes/999999")
        self.assertEqual(status, 404)
        status, _, _ = self.call("PUT", "/api/mistakes/999999", {"title": "x"})
        self.assertEqual(status, 404)

    def test_create_invalid_payloads(self):
        for payload in ({}, {"title": "只有标题"}, {"title": "t", "subject": "英语", "chapter": "c", "stem": "s"},
                        {"title": "t", "subject": "高等数学", "chapter": "c", "stem": ""}):
            with self.subTest(payload=payload):
                status, _, body = self.call("POST", "/api/mistakes", payload)
                self.assertEqual(status, 400)
                self.assertIn("message", body["error"])

    def test_create_invalid_image_url_rejected(self):
        status, _, _ = self.call("POST", "/api/mistakes", {
            "title": "t", "subject": "高等数学", "chapter": "c", "stem": "s",
            "images": [{"url": "https://evil.example/x.png"}],
        })
        self.assertEqual(status, 400)

    def test_body_size_limit(self):
        huge = "数" * (600 * 1024)
        status, _, body = self.call("POST", "/api/mistakes", {
            "title": "t", "subject": "高等数学", "chapter": "c", "stem": huge,
        })
        self.assertEqual(status, 413)
        self.assertEqual(body["error"]["code"], "PAYLOAD_TOO_LARGE")

    def test_malformed_json_body(self):
        status, _, body = self.call("POST", "/api/mistakes", "{not-json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "INVALID_INPUT")

    def test_manual_mastery_update(self):
        created = self.create_mistake()
        status, _, body = self.call("PUT", f"/api/mistakes/{created['id']}", {"mastery_status": "mastered"})
        self.assertEqual(status, 200)
        self.assertEqual(body["mistake"]["review_stage"], 4)
        self.assertEqual(body["mistake"]["next_review_date"], self.iso(15))


class TestUploads(ApiTestCase):
    def test_valid_png_upload_and_download(self):
        status, _, body = self.call("POST", "/api/uploads", {
            "filename": "shot.png", "mime_type": "image/png", "data_base64": PNG_1PX_BASE64,
        })
        self.assertEqual(status, 201, body)
        self.assertRegex(body["url"], UPLOAD_URL_RE)
        self.assertGreater(body["size"], 0)
        status, headers, data = self.raw_request("GET", body["url"])
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/png")
        self.assertEqual(data, base64.b64decode(PNG_1PX_BASE64))

    def test_data_uri_prefix_accepted(self):
        status, _, body = self.call("POST", "/api/uploads", {
            "filename": "paste.png", "mime_type": "image/png",
            "data_base64": "data:image/png;base64," + PNG_1PX_BASE64,
        })
        self.assertEqual(status, 201, body)

    def test_jpeg_and_webp_magic_accepted(self):
        jpeg = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 64).decode()
        webp = base64.b64encode(b"RIFF" + (64).to_bytes(4, "little") + b"WEBP" + b"\x00" * 64).decode()
        for mime, data, ext in (("image/jpeg", jpeg, "jpg"), ("image/webp", webp, "webp")):
            with self.subTest(mime=mime):
                status, _, body = self.call("POST", "/api/uploads", {"filename": "x", "mime_type": mime, "data_base64": data})
                self.assertEqual(status, 201, body)
                self.assertTrue(body["url"].endswith("." + ext))

    def test_forged_magic_rejected(self):
        fake = base64.b64encode(b"GIF89a" + b"\x00" * 64).decode()
        status, _, body = self.call("POST", "/api/uploads", {"filename": "x.png", "mime_type": "image/png", "data_base64": fake})
        self.assertEqual(status, 400)
        self.assertIn("不匹配", body["error"]["message"])

    def test_unsupported_mime_rejected(self):
        for mime in ("image/gif", "image/svg+xml", "application/pdf", "text/html", ""):
            with self.subTest(mime=mime):
                status, _, _ = self.call("POST", "/api/uploads", {
                    "filename": "x", "mime_type": mime, "data_base64": PNG_1PX_BASE64,
                })
                self.assertEqual(status, 400)

    def test_empty_and_invalid_base64_rejected(self):
        for data in ("", "   ", "!!!not-base64!!!"):
            with self.subTest(data=data):
                status, _, _ = self.call("POST", "/api/uploads", {"filename": "x", "mime_type": "image/png", "data_base64": data})
                self.assertEqual(status, 400)

    def test_oversized_image_returns_413(self):
        big = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * (5 * 1024 * 1024)).decode()
        status, _, body = self.call("POST", "/api/uploads", {"filename": "big.png", "mime_type": "image/png", "data_base64": big})
        self.assertEqual(status, 413)
        self.assertEqual(body["error"]["code"], "PAYLOAD_TOO_LARGE")

    def test_upload_path_traversal_blocked(self):
        for path in ("/uploads/..%2Fserver.py", "/uploads/../server.py", "/uploads/..%5Cdb.py",
                     "/uploads/%2e%2e%2fserver.py", "/uploads/....//server.py"):
            with self.subTest(path=path):
                status, _, _ = self.raw_request("GET", path)
                self.assertIn(status, (400, 404))

    def test_upload_name_must_match_strict_pattern(self):
        for name in ("server.py", "a" * 32 + ".gif", "ABCDEF" + "a" * 26 + ".png", "x.png"):
            with self.subTest(name=name):
                status, _, _ = self.raw_request("GET", "/uploads/" + name)
                self.assertIn(status, (400, 404))

    def test_missing_upload_returns_404(self):
        status, _, _ = self.raw_request("GET", "/uploads/" + "b" * 32 + ".png")
        self.assertEqual(status, 404)

    def test_uploaded_image_can_attach_to_mistake(self):
        _, _, upload = self.call("POST", "/api/uploads", {"filename": "x.png", "mime_type": "image/png", "data_base64": PNG_1PX_BASE64})
        created = self.create_mistake(images=[{"url": upload["url"], "caption": "题干截图"}])
        self.assertEqual(created["images"][0]["url"], upload["url"])
        self.assertEqual(created["images"][0]["caption"], "题干截图")


class TestPlansApi(ApiTestCase):
    def test_plan_crud_and_completion(self):
        status, _, body = self.call("POST", "/api/plans", {
            "plan_date": self.iso(), "title": "极限专题 25 题", "subject": "高等数学",
            "category": "刷题", "priority": 1, "planned_minutes": 90,
        })
        self.assertEqual(status, 201, body)
        pid = body["plan"]["id"]
        self.assertEqual(body["plan"]["status"], "todo")

        status, _, listing = self.call("GET", f"/api/plans?date={self.iso()}")
        self.assertEqual(status, 200)
        self.assertIn("summary", listing)
        self.assertIn("yesterday_unfinished_count", listing)
        self.assertTrue(any(item["id"] == pid for item in listing["items"]))

        status, _, done = self.call("PATCH", f"/api/plans/{pid}", {"status": "done"})
        self.assertEqual(status, 200)
        self.assertEqual(done["plan"]["status"], "done")
        self.assertTrue(done["plan"]["completed_at"])

        status, _, back = self.call("PATCH", f"/api/plans/{pid}", {"status": "todo"})
        self.assertEqual(status, 200)
        self.assertIsNone(back["plan"]["completed_at"])

        status, _, deleted = self.call("DELETE", f"/api/plans/{pid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])

    def test_plan_invalid_payloads_and_ids(self):
        status, _, _ = self.call("POST", "/api/plans", {"title": "缺少日期"})
        self.assertEqual(status, 400)
        status, _, _ = self.call("POST", "/api/plans", {"plan_date": self.iso(), "title": ""})
        self.assertEqual(status, 400)
        status, _, _ = self.call("POST", "/api/plans", {"plan_date": self.iso(), "title": "t", "priority": 9})
        self.assertEqual(status, 400)
        status, _, _ = self.call("PATCH", "/api/plans/999999", {"status": "done"})
        self.assertEqual(status, 404)
        status, _, _ = self.call("DELETE", "/api/plans/999999")
        self.assertEqual(status, 404)

    def test_carry_over_and_idempotency(self):
        self.call("POST", "/api/plans", {"plan_date": self.iso(-1), "title": "昨日遗留任务"})
        status, _, body = self.call("POST", "/api/plans/carry-over", {"from_date": self.iso(-1), "to_date": self.iso()})
        self.assertEqual(status, 200)
        self.assertEqual(body["carried_count"], 1)
        status, _, again = self.call("POST", "/api/plans/carry-over", {"from_date": self.iso(-1), "to_date": self.iso()})
        self.assertEqual(status, 200)
        self.assertEqual(again["carried_count"], 0)

    def test_carry_over_invalid_payload(self):
        status, _, _ = self.call("POST", "/api/plans/carry-over", {"from_date": self.iso()})
        self.assertEqual(status, 400)
        status, _, _ = self.call("POST", "/api/plans/carry-over", {"from_date": self.iso(), "to_date": self.iso(-1)})
        self.assertEqual(status, 400)

    def test_apply_template(self):
        for template in ("standard", "mock", "review"):
            with self.subTest(template=template):
                status, _, body = self.call("POST", "/api/plans/apply-template", {"plan_date": self.iso(), "template_id": template})
                self.assertEqual(status, 201, body)
                self.assertGreater(body["created_count"], 0)
        status, _, _ = self.call("POST", "/api/plans/apply-template", {"plan_date": self.iso(), "template_id": "nope"})
        self.assertEqual(status, 400)
        status, _, _ = self.call("POST", "/api/plans/apply-template", {"plan_date": self.iso()})
        self.assertEqual(status, 400)


class TestStudyLogsApi(ApiTestCase):
    def test_log_crud_and_aggregates(self):
        status, _, body = self.call("POST", "/api/study-logs", {
            "study_date": self.iso(), "subject": "高等数学", "duration_minutes": 50,
            "problem_count": 12, "efficiency": 5, "activity_type": "刷题", "summary": "状态不错",
        })
        self.assertEqual(status, 201, body)
        lid = body["study_log"]["id"]

        status, _, listing = self.call("GET", f"/api/study-logs?date={self.iso()}")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(listing["total_minutes"], 50)
        self.assertIn("total_problems", listing)
        self.assertIn("count", listing)

        status, _, updated = self.call("PUT", f"/api/study-logs/{lid}", {"duration_minutes": 30, "problem_count": 6})
        self.assertEqual(status, 200)
        self.assertEqual(updated["study_log"]["duration_minutes"], 30)

        status, _, deleted = self.call("DELETE", f"/api/study-logs/{lid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])

    def test_log_with_plan_accumulates_minutes(self):
        _, _, plan = self.call("POST", "/api/plans", {"plan_date": self.iso(), "title": "关联计划", "planned_minutes": 60})
        pid = plan["plan"]["id"]
        self.call("POST", "/api/study-logs", {
            "study_date": self.iso(), "subject": "高等数学", "duration_minutes": 25, "plan_id": pid,
        })
        _, _, listing = self.call("GET", f"/api/plans?date={self.iso()}")
        target = next(item for item in listing["items"] if item["id"] == pid)
        self.assertEqual(target["actual_minutes"], 25)

    def test_log_invalid_payloads(self):
        for payload in ({"study_date": self.iso(), "subject": "高等数学"},
                        {"subject": "高等数学", "duration_minutes": 30},
                        {"study_date": self.iso(), "subject": "高等数学", "duration_minutes": 0},
                        {"study_date": self.iso(), "subject": "高等数学", "duration_minutes": 2000},
                        {"study_date": self.iso(), "subject": "英语", "duration_minutes": 30},
                        {"study_date": self.iso(), "subject": "高等数学", "duration_minutes": 30, "plan_id": 999999}):
            with self.subTest(payload=payload):
                status, _, _ = self.call("POST", "/api/study-logs", payload)
                self.assertEqual(status, 400)
        status, _, _ = self.call("PUT", "/api/study-logs/999999", {"duration_minutes": 30})
        self.assertEqual(status, 404)
        status, _, _ = self.call("DELETE", "/api/study-logs/999999")
        self.assertEqual(status, 404)

    def test_log_filters(self):
        self.call("POST", "/api/study-logs", {"study_date": self.iso(), "subject": "线性代数", "duration_minutes": 20, "activity_type": "听课"})
        status, _, body = self.call("GET", f"/api/study-logs?date={self.iso()}&subject=线性代数")
        self.assertEqual(status, 200)
        self.assertTrue(all(item["subject"] == "线性代数" for item in body["items"]))
        status, _, by_activity = self.call("GET", f"/api/study-logs?date={self.iso()}&activity_type=听课")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(by_activity["count"], 1)


class TestSyllabusDemoBackup(ApiTestCase):
    def test_syllabus_listing_and_exam_filter(self):
        status, _, body = self.call("GET", "/api/syllabus")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["items"]), 19)
        self.assertIn("summary", body)
        self.assertTrue(all("mistake_total" in item for item in body["items"]))

        self.call("PATCH", "/api/settings", {"exam_type": "math2"})
        status, _, math2 = self.call("GET", "/api/syllabus")
        self.assertEqual(status, 200)
        self.assertEqual(len(math2["items"]), 11)
        self.assertFalse(any(item["subject"] == "概率论与数理统计" for item in math2["items"]))

        status, _, all_items = self.call("GET", "/api/syllabus?all=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(all_items["items"]), 19)

    def test_syllabus_update(self):
        _, _, body = self.call("GET", "/api/syllabus")
        item = body["items"][0]
        status, _, updated = self.call("PATCH", f"/api/syllabus/{item['id']}", {
            "round1_status": "done", "round2_status": "in_progress", "mastery_percent": 80, "note": "基础轮完成",
        })
        self.assertEqual(status, 200)
        self.assertEqual(updated["item"]["round1_status"], "done")
        self.assertEqual(updated["item"]["mastery_percent"], 80)
        status, _, _ = self.call("PATCH", f"/api/syllabus/{item['id']}", {"round1_status": "finished"})
        self.assertEqual(status, 400)
        status, _, _ = self.call("PATCH", "/api/syllabus/999999", {"round1_status": "done"})
        self.assertEqual(status, 404)

    def test_demo_clear(self):
        status, _, body = self.call("POST", "/api/demo/clear", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["cleared_mistakes"], 4)
        self.assertEqual(body["cleared_plans"], 3)
        self.assertEqual(body["cleared_logs"], 3)
        _, _, meta = self.call("GET", "/api/meta")
        self.assertFalse(meta["has_demo_data"])
        _, _, mistakes = self.call("GET", "/api/mistakes")
        self.assertEqual(mistakes["total"], 0)

    def test_backup_export(self):
        status, headers, data = self.raw_request("GET", "/api/backup/export")
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers.get("content-disposition", ""))
        payload = json.loads(data.decode("utf-8"))
        self.assertEqual(payload["schema_version"], "1")
        self.assertTrue(payload["exported_at"])
        self.assertEqual(len(payload["tables"]["mistakes"]), 4)
        self.assertEqual(len(payload["tables"]["syllabus_progress"]), 19)

    def test_backup_import_restores_and_snapshots(self):
        _, _, exported = self.raw_request("GET", "/api/backup/export")
        payload = json.loads(exported.decode("utf-8"))
        self.create_mistake(title="导入前新增")
        _, _, before = self.call("GET", "/api/mistakes")
        self.assertEqual(before["total"], 5)

        status, _, body = self.call("POST", "/api/backup/import", payload)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["restored"])
        self.assertTrue(body["backup_snapshot"])
        self.assertTrue((self.ctx.backups_dir / body["backup_snapshot"]).exists())
        self.assertEqual(body["counts"]["mistakes"], 4)
        _, _, after = self.call("GET", "/api/mistakes")
        self.assertEqual(after["total"], 4)

    def test_backup_import_rejects_bad_payloads(self):
        _, _, before = self.call("GET", "/api/mistakes")
        for bad in ("{not-json", {"schema_version": "1", "tables": {"mistakes": []}},
                    {"schema_version": "99", "tables": {}}, []):
            with self.subTest(bad=str(bad)[:40]):
                status, _, _ = self.call("POST", "/api/backup/import", bad)
                self.assertEqual(status, 400)
        _, _, after = self.call("GET", "/api/mistakes")
        self.assertEqual(after["total"], before["total"])

    def test_review_queue_endpoint(self):
        status, _, body = self.call("GET", "/api/reviews/queue")
        self.assertEqual(status, 200)
        self.assertEqual(body["total_due"], 2)
        self.assertEqual(body["overdue_count"], 1)
        self.assertTrue(all("review_preview" in item for item in body["items"]))
        status, _, filtered = self.call("GET", "/api/reviews/queue?subject=高等数学&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(filtered["items"]), 1)
        status, _, _ = self.call("GET", "/api/reviews/queue?subject=英语")
        self.assertEqual(status, 400)


class TestAuditFixes(ApiTestCase):
    """C2 / R4 / R5 的 HTTP 层回归。"""

    def _dashboard(self):
        _, _, body = self.call("GET", "/api/dashboard")
        return body

    def test_c2_linked_review_counts_once(self):
        before = self._dashboard()["today_study_minutes"]
        created = self.create_mistake(review_immediately=True)
        status, _, review = self.call("POST", f"/api/mistakes/{created['id']}/review",
                                      {"result": "good", "spent_minutes": 15, "log_study": True})
        self.assertEqual(status, 200)
        self.assertIn("study_log", review)
        after = self._dashboard()
        self.assertEqual(after["today_study_minutes"], before + 15)
        self.assertEqual(after["today_review_count"], 1)
        self.assertEqual(after["today_review_minutes"], 15)

    def test_c2_unlinked_review_adds_minutes(self):
        before = self._dashboard()["today_study_minutes"]
        created = self.create_mistake(review_immediately=True)
        self.call("POST", f"/api/mistakes/{created['id']}/review",
                  {"result": "good", "spent_minutes": 10, "log_study": False})
        self.assertEqual(self._dashboard()["today_study_minutes"], before + 10)

    def test_r4_delete_log_rebates_plan(self):
        _, _, plan = self.call("POST", "/api/plans", {"plan_date": self.iso(), "title": "回扣计划", "planned_minutes": 60})
        pid = plan["plan"]["id"]
        _, _, log = self.call("POST", "/api/study-logs", {
            "study_date": self.iso(), "subject": "高等数学", "duration_minutes": 25, "plan_id": pid,
        })
        _, _, listing = self.call("GET", f"/api/plans?date={self.iso()}")
        self.assertEqual(next(p for p in listing["items"] if p["id"] == pid)["actual_minutes"], 25)
        status, _, _ = self.call("DELETE", f"/api/study-logs/{log['study_log']['id']}")
        self.assertEqual(status, 200)
        _, _, listing = self.call("GET", f"/api/plans?date={self.iso()}")
        self.assertEqual(next(p for p in listing["items"] if p["id"] == pid)["actual_minutes"], 0)

    def test_r4_unbind_plan_with_null(self):
        _, _, plan = self.call("POST", "/api/plans", {"plan_date": self.iso(), "title": "解绑计划", "planned_minutes": 60})
        pid = plan["plan"]["id"]
        _, _, log = self.call("POST", "/api/study-logs", {
            "study_date": self.iso(), "subject": "高等数学", "duration_minutes": 25, "plan_id": pid,
        })
        status, _, updated = self.call("PUT", f"/api/study-logs/{log['study_log']['id']}", {"plan_id": None})
        self.assertEqual(status, 200)
        self.assertIsNone(updated["study_log"]["plan_id"])
        _, _, listing = self.call("GET", f"/api/plans?date={self.iso()}")
        self.assertEqual(next(p for p in listing["items"] if p["id"] == pid)["actual_minutes"], 0)

    def _snapshots(self):
        return sorted(p.name for p in self.ctx.backups_dir.glob("*.db"))

    def test_r5_invalid_difficulty_import_returns_400_without_snapshot(self):
        _, _, raw = self.raw_request("GET", "/api/backup/export")
        payload = json.loads(raw.decode("utf-8"))
        payload["tables"]["mistakes"][0]["difficulty"] = 99
        before = self._snapshots()
        _, _, mistakes_before = self.call("GET", "/api/mistakes")
        status, _, body = self.call("POST", "/api/backup/import", payload)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["code"], "INVALID_INPUT")
        self.assertEqual(self._snapshots(), before)
        _, _, mistakes_after = self.call("GET", "/api/mistakes")
        self.assertEqual(mistakes_after["total"], mistakes_before["total"])

    def test_r5_invalid_image_url_import_returns_400(self):
        _, _, raw = self.raw_request("GET", "/api/backup/export")
        payload = json.loads(raw.decode("utf-8"))
        payload["tables"]["mistakes"][0]["images"] = [{"url": "https://evil.example/x.png", "caption": ""}]
        before = self._snapshots()
        status, _, body = self.call("POST", "/api/backup/import", payload)
        self.assertEqual(status, 400, body)
        self.assertEqual(self._snapshots(), before)

    def test_r5_valid_import_still_restores(self):
        _, _, raw = self.raw_request("GET", "/api/backup/export")
        payload = json.loads(raw.decode("utf-8"))
        status, _, body = self.call("POST", "/api/backup/import", payload)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["restored"])
        self.assertEqual(len(self._snapshots()), 1)


class TestServerBinding(ApiTestCase):
    """端口隔离与 Windows 独占绑定回归。"""

    def test_default_port_avoids_vocab_ports(self):
        self.assertEqual(server.DEFAULT_PORT, 18650)

    def test_occupied_port_raises_oserror_no_hijack(self):
        other = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        occupied_port = other.server_address[1]
        try:
            with self.assertRaises(OSError):
                server.create_server(self.ctx, "127.0.0.1", occupied_port)
        finally:
            other.server_close()

        if os.name == "nt":
            with self.assertRaises(OSError):
                HTTPServer(("127.0.0.1", self.port), BaseHTTPRequestHandler)


if __name__ == "__main__":
    unittest.main(verbosity=2)
