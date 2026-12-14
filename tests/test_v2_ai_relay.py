"""V2 AI 中转接入、来源主机密钥隔离、LaTeX JSON 修复、用量与防重并发回归测试（仅本地 mock 中转，不发真实外网）。"""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

import ai_relay  # noqa: E402
import db  # noqa: E402
import dpapi_store  # noqa: E402
import server  # noqa: E402

PNG_1PX_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class MockRelayHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        body = json.loads(raw.decode("utf-8"))
        rec = {
            "path": self.path,
            "auth": self.headers.get("Authorization", ""),
            "model": body.get("model"),
            "messages": body.get("messages"),
        }
        state = self.server.mock_state
        with state["lock"]:
            state["requests"].append(rec)
            handler_fn = state["responder"]
        status, resp_obj = handler_fn(rec, state)
        data = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _start_mock_relay(responder):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockRelayHandler)
    srv.daemon_threads = True
    srv.mock_state = {"lock": threading.Lock(), "requests": [], "responder": responder}
    thr = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thr.start()
    return srv, thr, srv.server_address[1]


class TestAiRelayAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb-v2-ai-"))
        self.ctx = server.AppContext(self.tmp / "workbench.db", web_dir=PROJECT_DIR / "web")
        self.ctx.ensure_database()
        self.httpd = server.create_server(self.ctx, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

        self.mock_mode = "ok"
        self.fail_once = False
        self.block_event = None
        self.entered_event = None

        def default_responder(rec, state):
            if self.entered_event is not None:
                self.entered_event.set()
            if self.block_event is not None:
                self.block_event.wait(timeout=5)
            model = rec["model"]
            if rec["auth"] == "Bearer sk-bad-key":
                return 401, {"error": {"message": "invalid sk-bad-key token"}}
            if self.fail_once:
                self.fail_once = False
                return 503, {"error": {"message": "upstream busy"}}
            messages = rec["messages"] or []
            last_text = str(messages[-1].get("content"))
            if "请仅回复 OK" in last_text:
                return 200, {
                    "choices": [{"message": {"content": "OK"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                }
            if model == "r1-reasoner":
                content = (
                    "<think>检查极限定理与洛必达条件。</think>\n"
                    "```json\n"
                    + json.dumps({
                        "version": 2,
                        "mode": "single",
                        "summary": "推理模型深化完成",
                        "questions": [{
                            "title": "洛必达法则求极限（深化）",
                            "subject": "高等数学",
                            "chapter": "函数、极限与连续",
                            "question_type": "解答题",
                            "difficulty": 4,
                            "stem": "求极限 $$\\lim_{x\\to 0} \\frac{\\sin x - x}{x^3}$$",
                            "wrong_attempt": "直接约分导致漏项",
                            "error_analysis": "展开阶数不够",
                            "error_tags": ["计算失误"],
                            "derivation": "泰勒展开 $\\sin x = x - \\frac{x^3}{6} + o(x^3)$，代入可得结果。",
                            "final_answer": "$$-\\frac{1}{6}$$",
                            "key_takeaway": "加减项求极限优先用泰勒展开到抵消后首项。",
                            "variants": ["将分子改为 $\\tan x - \\sin x$"],
                            "doubts": ["确认手写角标是否为 3 次幂"],
                            "confidence": "high",
                            "image_indices": [0],
                        }],
                    }, ensure_ascii=False)
                    + "\n```"
                )
                return 200, {
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 120, "total_tokens": 200},
                }
            if self.mock_mode == "split":
                payload = {
                    "version": 2,
                    "mode": "split",
                    "summary": "拆出 2 道题",
                    "questions": [
                        {
                            "title": "拆分子题 1",
                            "subject": "高等数学",
                            "chapter": "一元函数微分学",
                            "question_type": "选择题",
                            "difficulty": 2,
                            "stem": "求 $(x^2)'$",
                            "error_analysis": "幂函数求导疏忽",
                            "derivation": "由公式得 $2x$",
                            "final_answer": "$2x$",
                            "error_tags": ["公式记错"],
                            "image_indices": [0],
                        },
                        {
                            "title": "拆分子题 2",
                            "subject": "线性代数",
                            "chapter": "行列式",
                            "question_type": "填空题",
                            "difficulty": 3,
                            "stem": "二阶行列式计算",
                            "error_analysis": "主副对角线符号颠倒",
                            "derivation": "$ad-bc$",
                            "final_answer": "$1$",
                            "error_tags": ["计算失误"],
                            "image_indices": [0],
                        },
                    ],
                }
                return 200, {
                    "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 60, "total_tokens": 100},
                }
            # 单题多图视觉默认返回：故意夹带规范与常见单反斜杠风格测试
            raw_content = (
                '{"version":2,"mode":"single","summary":"识别 1 道积分题","questions":[{'
                '"title":"分式积分识别","subject":"高等数学","chapter":"一元函数积分学",'
                '"question_type":"解答题","difficulty":4,'
                '"stem":"求 $\\frac{1}{2}$ 与 $\\\\theta$ 极限",'
                '"wrong_attempt":"错将符号写反","error_analysis":"符号疏漏",'
                '"error_tags":["计算失误"],"derivation":"第1步\\\\n第2步\\n完成",'
                '"final_answer":"$\\\\frac{1}{2}$","key_takeaway":"看清符号",'
                '"variants":["替换积分上下限"],"doubts":["手写数字待确认"],'
                '"image_indices":[0,1]}]}'
            )
            return 200, {
                "choices": [{"message": {"content": raw_content}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 70, "total_tokens": 120},
            }

        self.mock1, self.mock1_thr, self.mock1_port = _start_mock_relay(default_responder)
        self.mock2, self.mock2_thr, self.mock2_port = _start_mock_relay(default_responder)
        self.base1 = f"http://127.0.0.1:{self.mock1_port}/v1"
        self.base2 = f"http://127.0.0.1:{self.mock2_port}/v1"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.mock1.shutdown()
        self.mock1.server_close()
        self.mock2.shutdown()
        self.mock2.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _call(self, method: str, path: str, body=None):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            con.request(method, path, body=raw, headers=headers)
            resp = con.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data
        finally:
            con.close()

    def _upload_png(self) -> str:
        st, data = self._call("POST", "/api/uploads", {"mime_type": "image/png", "data_base64": PNG_1PX_B64})
        self.assertEqual(st, 201)
        return data["url"]

    def test_latex_fraction_single_and_double_backslash_parsing(self) -> None:
        # 1) 未双写单反斜杠 \frac{1}{2}、\forall、\theta、\text{条件}、\begin{pmatrix}、\rightarrow、\nabla，以及真换行 \n
        single_raw = (
            r'{"questions":[{"stem":"计算 \frac{1}{2} + \theta \times \text{条件}\n下一行",'
            r'"derivation":"\forall x, \begin{pmatrix}1&0\\0&1\end{pmatrix} \rightarrow \nabla f \neq 0"}]}'
        )
        parsed_single = ai_relay.parse_json_with_latex_repair(single_raw)
        q1 = parsed_single["questions"][0]
        self.assertNotIn("\x0c", q1["stem"], "绝不能把 \\frac 变成换页符 U+000C")
        self.assertNotIn("\x08", q1["derivation"], "绝不能把 \\begin 变成退格符 U+0008")
        self.assertNotIn("\t", q1["stem"], "绝不能把 \\theta/\\text/\\times 变成制表符")
        self.assertIn(r"\frac{1}{2}", q1["stem"])
        self.assertIn(r"\theta", q1["stem"])
        self.assertIn(r"\text{条件}", q1["stem"])
        self.assertIn("\n下一行", q1["stem"])
        self.assertIn(r"\forall", q1["derivation"])
        self.assertIn(r"\begin{pmatrix}", q1["derivation"])
        self.assertIn(r"\rightarrow", q1["derivation"])
        self.assertIn(r"\nabla", q1["derivation"])
        self.assertIn(r"\neq", q1["derivation"])

        # 2) 标准 JSON 双写反斜杠 \\frac{1}{2}
        double_raw = json.dumps({
            "questions": [{
                "stem": r"计算 \frac{1}{2} 与 \text{极限}" + "\n第2行",
                "derivation": r"\frac{d}{dx} x^2 = 2x",
            }]
        }, ensure_ascii=False)
        parsed_double = ai_relay.parse_json_with_latex_repair(double_raw)
        q2 = parsed_double["questions"][0]
        self.assertNotIn("\x0c", q2["stem"])
        self.assertIn(r"\frac{1}{2}", q2["stem"])
        self.assertIn("\n第2行", q2["stem"])
        self.assertEqual(q2["derivation"], r"\frac{d}{dx} x^2 = 2x")

    def test_no_auto_outbound_and_origin_bound_key_boundaries(self) -> None:
        # 保存配置 + 上传 + 创建收件箱，Mock 中转必须收到 0 请求
        st, cfg = self._call("PUT", "/api/v2/ai/config", {
            "enabled": True,
            "base_url": self.base1,
            "vision_model": "gpt-4o",
            "reasoning_model": "r1-reasoner",
            "api_key": "sk-origin1-secret",
            "daily_call_limit": 10,
        })
        self.assertEqual(st, 200, cfg)
        self.assertTrue(cfg["has_api_key"])
        self.assertTrue(cfg["key_matches_base_url"])
        self.assertEqual(cfg["key_bound_origin"], f"http://127.0.0.1:{self.mock1_port}")

        img1 = self._upload_png()
        self._call("POST", "/api/v2/inbox", {"images": [{"url": img1, "role": "question"}], "raw_text": "求极限"})
        self.assertEqual(len(self.mock1.mock_state["requests"]), 0)

        # 同源修改路径（同 host:port）允许且保留密钥
        st_same, cfg_same = self._call("PUT", "/api/v2/ai/config", {"base_url": f"http://127.0.0.1:{self.mock1_port}/proxy/v1"})
        self.assertEqual(st_same, 200)
        self.assertTrue(cfg_same["key_matches_base_url"])

        # 更换来源主机但不重填 Key -> 400 KEY_REENTRY_REQUIRED，且原 base_url 未被篡改
        st_chg, err_chg = self._call("PUT", "/api/v2/ai/config", {"base_url": self.base2})
        self.assertEqual(st_chg, 400)
        self.assertEqual(err_chg["error"]["code"], "KEY_REENTRY_REQUIRED")
        self.assertEqual(len(self.mock2.mock_state["requests"]), 0)
        self.assertIn(str(self.mock1_port), self._call("GET", "/api/v2/ai/config")[1]["config"]["base_url"])

        # /api/v2/ai/test 覆盖到另一来源而不带 api_key -> 400 KEY_REENTRY_REQUIRED，且 mock2 收到 0 请求
        st_test2, err_test2 = self._call("POST", "/api/v2/ai/test", {"base_url": self.base2})
        self.assertEqual(st_test2, 400)
        self.assertEqual(err_test2["error"]["code"], "KEY_REENTRY_REQUIRED")
        self.assertEqual(len(self.mock2.mock_state["requests"]), 0)

        # 恢复了一份指向 mock2 的备份：导入后 key_bound_origin 仍属于 mock1，不得把 mock1 密钥自动转带到 mock2
        backup = db.export_backup(self.ctx.db_path)
        backup["tables"]["ai_settings"][0]["base_url"] = self.base2
        st_imp, _ = self._call("POST", "/api/backup/import", backup)
        self.assertEqual(st_imp, 200)

        st_cfg_after, cfg_after = self._call("GET", "/api/v2/ai/config")
        self.assertEqual(st_cfg_after, 200)
        self.assertEqual(cfg_after["key_bound_origin"], f"http://127.0.0.1:{self.mock1_port}")
        self.assertFalse(cfg_after["key_matches_base_url"])

        st_test_after, err_after = self._call("POST", "/api/v2/ai/test", {})
        self.assertEqual(st_test_after, 400)
        self.assertEqual(err_after["error"]["code"], "KEY_REENTRY_REQUIRED")
        self.assertEqual(len(self.mock2.mock_state["requests"]), 0)

    def test_explicit_test_counts_usage_and_scrubs_errors(self) -> None:
        # 1) 失败的测试调用（错误密钥）也必须计入用量且不泄露密钥
        self._call("PUT", "/api/v2/ai/config", {
            "enabled": False,
            "base_url": self.base1,
            "vision_model": "gpt-4o",
            "reasoning_model": "r1-reasoner",
            "api_key": "sk-bad-key",
        })
        st_bad, err_bad = self._call("POST", "/api/v2/ai/test", {})
        self.assertEqual(st_bad, 502)
        self.assertEqual(err_bad["error"]["code"], "AI_AUTH_ERROR")
        self.assertNotIn("sk-bad-key", err_bad["error"]["message"])

        # 2) 重设有效密钥并在 test_reasoning=True 下显式测试 -> 两条测试均计入用量
        self._call("PUT", "/api/v2/ai/config", {"api_key": "sk-valid-123"})
        st_ok, ok_res = self._call("POST", "/api/v2/ai/test", {"test_reasoning": True})
        self.assertEqual(st_ok, 200, ok_res)
        self.assertTrue(ok_res["ok"])
        self.assertTrue(ok_res["reasoning_test"]["ok"])
        self.assertEqual(ok_res["usage"]["today_test_calls"], 3)
        self.assertEqual(ok_res["usage"]["today_calls"], 3)

        st_u, usage = self._call("GET", "/api/v2/ai/usage?days=7")
        self.assertEqual(st_u, 200)
        self.assertEqual(usage["summary"]["today_test_calls"], 3)
        self.assertTrue(all("sk-bad-key" not in r["error_message"] for r in usage["recent"]))

    def test_vision_reasoning_retry_limit_split_confirm_and_concurrent_lock(self) -> None:
        self._call("PUT", "/api/v2/ai/config", {
            "enabled": True,
            "base_url": self.base1,
            "vision_model": "gpt-4o",
            "reasoning_model": "r1-reasoner",
            "use_reasoning_model": False,
            "max_retries": 1,
            "daily_call_limit": 4,
            "api_key": "sk-live-secret",
        })
        u1 = self._upload_png()
        u2 = self._upload_png()
        item1 = self._call("POST", "/api/v2/inbox", {
            "source_type": "paper",
            "note": "两张图合一题",
            "images": [{"url": u1, "role": "question"}, {"url": u2, "role": "draft"}],
        })[1]["item"]

        # 模拟一次 503 瞬态故障并重试成功
        self.fail_once = True
        st_an, an_res = self._call("POST", f"/api/v2/inbox/{item1['id']}/ai-analyze", {"mode": "single"})
        self.assertEqual(st_an, 200, an_res)
        self.assertEqual(an_res["item"]["status"], "ready")
        # 尚未人工确认入库时，V1 错题本不应新增自定义错题（仅有演示4题）
        self.assertEqual(self._call("GET", "/api/mistakes")[1]["total"], 4)

        # 两段推理流水线（use_reasoning=True）
        st_r, r_res = self._call("POST", f"/api/v2/inbox/{item1['id']}/ai-analyze", {"use_reasoning": True})
        self.assertEqual(st_r, 200, r_res)
        self.assertIn("r1-reasoner", r_res["item"]["ai_model_used"])
        self.assertIn("泰勒展开", r_res["item"]["ai_draft"]["questions"][0]["derivation"])

        # 多题拆分 + 人工确认入库
        item2 = self._call("POST", "/api/v2/inbox", {
            "source_type": "screenshot",
            "images": [{"url": u1, "role": "question"}],
        })[1]["item"]
        self.mock_mode = "split"
        st_sp, sp_res = self._call("POST", f"/api/v2/inbox/{item2['id']}/ai-analyze", {"mode": "split"})
        self.assertEqual(st_sp, 200, sp_res)
        self.assertEqual(len(sp_res["item"]["ai_draft"]["questions"]), 2)
        st_conf, conf_res = self._call("POST", f"/api/v2/inbox/{item2['id']}/confirm", {})
        self.assertEqual(st_conf, 201, conf_res)
        self.assertEqual(len(conf_res["mistakes"]), 2)
        self.assertEqual(self._call("GET", "/api/mistakes")[1]["total"], 6)

        # 并发重复请求防重付费：当 item3 正在解析阻塞时，第二个并发请求必须立刻被 409 拒绝且不再发往 mock
        self.mock_mode = "ok"
        item3 = self._call("POST", "/api/v2/inbox", {"raw_text": "并发测试题"})[1]["item"]
        self.entered_event = threading.Event()
        self.block_event = threading.Event()
        before_reqs = len(self.mock1.mock_state["requests"])
        first_res = {}

        def run_first():
            first_res["out"] = self._call("POST", f"/api/v2/inbox/{item3['id']}/ai-analyze", {})

        t1 = threading.Thread(target=run_first, daemon=True)
        t1.start()
        self.assertTrue(self.entered_event.wait(timeout=3))

        st_dup, dup_err = self._call("POST", f"/api/v2/inbox/{item3['id']}/ai-analyze", {})
        self.assertEqual(st_dup, 409, dup_err)
        self.assertEqual(dup_err["error"]["code"], "AI_IN_PROGRESS")
        # mock 只收到了第1个请求
        self.assertEqual(len(self.mock1.mock_state["requests"]) - before_reqs, 1)

        self.block_event.set()
        t1.join(timeout=5)
        self.assertEqual(first_res["out"][0], 200)
        self.block_event = None
        self.entered_event = None

        # 此时已用 4 次 analyze，达到 daily_call_limit=4；再触发必须被 429 拦截且 0 请求外发
        before_limit_reqs = len(self.mock1.mock_state["requests"])
        st_lim, err_lim = self._call("POST", f"/api/v2/inbox/{item3['id']}/ai-analyze", {})
        self.assertEqual(st_lim, 429)
        self.assertEqual(err_lim["error"]["code"], "AI_RATE_LIMIT")
        self.assertEqual(len(self.mock1.mock_state["requests"]), before_limit_reqs)

        # 批量触发同样拦截超限
        st_bat, bat_res = self._call("POST", "/api/v2/inbox/ai-analyze-batch", {"ids": [item1["id"], item3["id"]]})
        self.assertEqual(st_bat, 200)
        self.assertEqual(bat_res["skipped_limit"], 2)

    def test_ai_draft_edit_answer_no_stale_block_and_repeated_save_idempotent(self) -> None:
        self._call("PUT", "/api/v2/ai/config", {
            "enabled": True,
            "base_url": self.base1,
            "vision_model": "gpt-4o",
            "api_key": "sk-draft-edit",
            "daily_call_limit": 10,
        })
        # 让 mock 返回带 \frac 与明确独立 short solution + 独立 derivation/final_answer
        def responder_with_short_sol(rec, state):
            payload = (
                '{"version":2,"mode":"single","summary":"识别 1 题","questions":[{'
                '"title":"定积分换元计算",'
                '"subject":"高等数学",'
                '"chapter":"一元函数积分学",'
                '"question_type":"解答题",'
                '"difficulty":4,'
                '"stem":"计算 \\frac{1}{2} I",'
                '"wrong_attempt":"旧错误思路",'
                '"error_analysis":"边界漏变换",'
                '"error_tags":["计算失误"],'
                '"derivation":"初始分步推导",'
                '"final_answer":"$111$",'
                '"solution":"核心短解法：先换元再求值。",'
                '"key_takeaway":"换元必改上下限",'
                '"variants":["区间改对称"],'
                '"doubts":["确认被积函数符号"]'
                '}]}'
            )
            return 200, {
                "choices": [{"message": {"content": payload}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
            }

        self.mock1.mock_state["responder"] = responder_with_short_sol
        item = self._call("POST", "/api/v2/inbox", {"raw_text": "求积分 \\frac{1}{2} I"})[1]["item"]

        st_an, an_res = self._call("POST", f"/api/v2/inbox/{item['id']}/ai-analyze", {})
        self.assertEqual(st_an, 200, an_res)
        q = an_res["item"]["ai_draft"]["questions"][0]
        self.assertNotIn("\x0c", q["stem"])
        self.assertIn(r"\frac{1}{2}", q["stem"])
        # 草稿阶段 solution 必须独立，不含自动拼接的【分步推导】/【参考答案】
        self.assertEqual(q["solution"], "核心短解法：先换元再求值。")
        self.assertNotIn("【分步推导】", q["solution"])
        self.assertNotIn("【参考答案】", q["solution"])

        # 修改答案与推导后反复保存草稿（模拟并发或连点保存两次）
        updated_q = dict(q, final_answer="$222$", derivation="修订后推导步骤")
        for _ in range(3):
            st_p, p_res = self._call("PATCH", f"/api/v2/inbox/{item['id']}", {
                "ai_draft": {"version": 2, "mode": "single", "summary": "人工已改答案", "questions": [updated_q]},
            })
            self.assertEqual(st_p, 200, p_res)
            pq = p_res["item"]["ai_draft"]["questions"][0]
            self.assertEqual(pq["solution"], "核心短解法：先换元再求值。")
            self.assertEqual(pq["final_answer"], "$222$")

        # 最终确认入库：后端拼接并去重，含短解法、修订推导、新答案 $222$，无旧答案 $111$
        st_c, c_res = self._call("POST", f"/api/v2/inbox/{item['id']}/confirm", {})
        self.assertEqual(st_c, 201, c_res)
        final_sol = c_res["mistakes"][0]["solution"]
        self.assertIn("核心短解法：先换元再求值。", final_sol)
        self.assertIn("修订后推导步骤", final_sol)
        self.assertIn("$222$", final_sol)
        self.assertNotIn("$111$", final_sol)
        self.assertNotIn("初始分步推导", final_sol)
        self.assertEqual(final_sol.count("【参考答案】"), 1)
        self.assertEqual(final_sol.count("【分步推导】"), 1)

    def test_http_processing_blocks_patch_confirm_imported_blocks_patch_and_restart_recovers(self) -> None:
        self._call("PUT", "/api/v2/ai/config", {
            "enabled": True,
            "base_url": self.base1,
            "vision_model": "gpt-4o",
            "api_key": "sk-http-state-guard",
            "daily_call_limit": 10,
        })
        item = self._call("POST", "/api/v2/inbox", {"raw_text": "HTTP 状态机保护测试"})[1]["item"]

        # 1) AI 解析阻塞在 processing 期间：PATCH 与 confirm 均返回 409 CONFLICT
        self.entered_event = threading.Event()
        self.block_event = threading.Event()
        analyze_out = {}

        def run_analyze():
            analyze_out["res"] = self._call("POST", f"/api/v2/inbox/{item['id']}/ai-analyze", {})

        worker = threading.Thread(target=run_analyze, daemon=True)
        worker.start()
        self.assertTrue(self.entered_event.wait(timeout=3))

        st_pn, err_pn = self._call("PATCH", f"/api/v2/inbox/{item['id']}", {"note": "并发中禁改"})
        self.assertEqual(st_pn, 409, err_pn)
        self.assertEqual(err_pn["error"]["code"], "CONFLICT")

        st_pd, err_pd = self._call("PATCH", f"/api/v2/inbox/{item['id']}", {"ai_draft": {"questions": []}})
        self.assertEqual(st_pd, 409, err_pd)
        self.assertEqual(err_pd["error"]["code"], "CONFLICT")

        st_cf, err_cf = self._call("POST", f"/api/v2/inbox/{item['id']}/confirm", {})
        self.assertEqual(st_cf, 409, err_cf)
        self.assertEqual(err_cf["error"]["code"], "CONFLICT")

        self.block_event.set()
        worker.join(timeout=5)
        self.block_event = None
        self.entered_event = None
        self.assertEqual(analyze_out["res"][0], 200)
        self.assertEqual(analyze_out["res"][1]["item"]["note"], "")

        # 2) 确认入库后，禁止 PATCH 修改 ai_draft 或 status，且无法重复 confirm
        before_total = self._call("GET", "/api/mistakes")[1]["total"]
        st_conf, conf_res = self._call("POST", f"/api/v2/inbox/{item['id']}/confirm", {})
        self.assertEqual(st_conf, 201, conf_res)

        st_imp_draft, err_imp_draft = self._call("PATCH", f"/api/v2/inbox/{item['id']}", {
            "ai_draft": {"questions": [{"title": "tamper", "subject": "高等数学", "chapter": "行列式", "stem": "篡改题干"}]},
        })
        self.assertEqual(st_imp_draft, 400, err_imp_draft)
        self.assertEqual(err_imp_draft["error"]["code"], "INVALID_INPUT")

        st_imp_status, err_imp_status = self._call("PATCH", f"/api/v2/inbox/{item['id']}", {"status": "ready"})
        self.assertEqual(st_imp_status, 400, err_imp_status)
        self.assertEqual(err_imp_status["error"]["code"], "INVALID_INPUT")

        st_reconf, _ = self._call("POST", f"/api/v2/inbox/{item['id']}/confirm", {})
        self.assertEqual(st_reconf, 400)
        detail = self._call("GET", f"/api/v2/inbox/{item['id']}")[1]["item"]
        self.assertEqual(detail["status"], "imported")
        self.assertNotEqual(detail["ai_draft"]["questions"][0]["stem"], "篡改题干")
        self.assertEqual(self._call("GET", "/api/mistakes")[1]["total"], before_total + 1)

        # 3) 模拟服务重启恢复中断的 processing 条目并可重新发起 HTTP AI 解析
        item2 = self._call("POST", "/api/v2/inbox", {"raw_text": "模拟重启中断恢复"})[1]["item"]
        db.set_inbox_ai_processing(self.ctx.db_path, item2["id"])
        self.assertEqual(self._call("GET", f"/api/v2/inbox/{item2['id']}")[1]["item"]["status"], "processing")

        self.httpd.shutdown()
        self.httpd.server_close()
        self.ctx = server.AppContext(self.tmp / "workbench.db", web_dir=PROJECT_DIR / "web")
        info_restart = self.ctx.ensure_database()
        self.assertEqual(info_restart["recovered_processing"], 1)
        self.httpd = server.create_server(self.ctx, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

        after_restart = self._call("GET", f"/api/v2/inbox/{item2['id']}")[1]["item"]
        self.assertEqual(after_restart["status"], "failed")
        self.assertTrue(after_restart["ai_error"])

        st_retry, retry_res = self._call("POST", f"/api/v2/inbox/{item2['id']}/ai-analyze", {})
        self.assertEqual(st_retry, 200, retry_res)
        self.assertEqual(retry_res["item"]["status"], "ready")


if __name__ == "__main__":
    unittest.main(verbosity=2)
