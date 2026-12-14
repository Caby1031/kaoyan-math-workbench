"""V2 独立临时局域网传题通道、配对安全、设备隔离与静态白名单回归测试（仅本地隔离，不碰默认 18650/data）。"""

import base64
import http.client
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlparse

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

import db  # noqa: E402
import lan_bridge  # noqa: E402
import server  # noqa: E402

PNG_1PX_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class TestLanBridgeAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb-v2-lan-"))
        self.ctx = server.AppContext(
            self.tmp / "workbench.db",
            web_dir=PROJECT_DIR / "web",
            allow_loopback_lan_for_test=True,
        )
        self.ctx.ensure_database()
        self.httpd = server.create_server(self.ctx, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _http(host: str, port: int, method: str, path: str, body=None, headers=None):
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
        con = http.client.HTTPConnection(host, port, timeout=5)
        try:
            con.request(method, path, body=raw, headers=hdrs)
            resp = con.getresponse()
            data = resp.read()
            ct = resp.getheader("Content-Type", "")
            parsed = json.loads(data.decode("utf-8")) if "application/json" in ct and data else data
            return resp.status, ct, parsed
        finally:
            con.close()

    def _desktop(self, method: str, path: str, body=None):
        return self._http("127.0.0.1", self.port, method, path, body=body)

    def _pair_device(self, lan_host: str, lan_port: int, pair_url: str, name: str):
        parsed = urlparse(pair_url)
        self.assertTrue(parsed.fragment.startswith("pair="))
        token = parsed.fragment.split("=", 1)[1]
        st, _, data = self._http(
            lan_host, lan_port, "POST", "/mobile-api/pair",
            {"pair_token": token, "device_name": name},
        )
        self.assertEqual(st, 200, data)
        return token, data

    def test_private_ipv4_filter_and_production_rejects_loopback_or_tun(self) -> None:
        self.assertTrue(lan_bridge.is_rfc1918_private_ipv4("192.168.1.215"))
        self.assertTrue(lan_bridge.is_rfc1918_private_ipv4("10.0.0.8"))
        self.assertTrue(lan_bridge.is_rfc1918_private_ipv4("172.16.5.2"))
        for bad in ("0.0.0.0", "127.0.0.1", "169.254.1.1", "198.18.0.1", "8.8.8.8", "not-an-ip"):
            self.assertFalse(lan_bridge.is_rfc1918_private_ipv4(bad), bad)

        # 默认非测试管理器严格拒绝 127.0.0.1 和 198.18.0.1
        prod_mgr = lan_bridge.LanBridgeManager(self.ctx, allow_loopback_for_test=False)
        try:
            with self.assertRaises(db.ValidationError):
                prod_mgr.start(host="127.0.0.1")
            with self.assertRaises(db.ValidationError):
                prod_mgr.start(host="198.18.0.1")
        finally:
            prod_mgr.stop()

    def test_desktop_vendor_qr_single_allowlist_and_lan_isolation(self) -> None:
        st_qr, ct_qr, body_qr = self._desktop("GET", "/vendor/qrcode.js")
        self.assertEqual(st_qr, 200)
        self.assertIn("application/javascript", ct_qr)
        self.assertIn(b"qrcode", body_qr)

        for blocked in ("/vendor/other.js", "/vendor/../server.py", "/sub/app.js"):
            st, _, _ = self._desktop("GET", blocked)
            self.assertEqual(st, 404, blocked)

        # 局域网默认关闭
        st0, _, s0 = self._desktop("GET", "/api/v2/lan/status")
        self.assertEqual(st0, 200)
        self.assertFalse(s0["running"])

        # 开启临时局域网服务（强制测试绑定 127.0.0.1:0 避免碰真实网卡端口）
        st1, _, s1 = self._desktop("POST", "/api/v2/lan/start", {"host": "127.0.0.1", "port": 0})
        self.assertEqual(st1, 200, s1)
        self.assertTrue(s1["running"])
        lan_host, lan_port = s1["host"], s1["port"]

        # 局域网端必须 404 屏蔽主站静态页面与桌面 API 与 /vendor/qrcode.js
        for forbidden_on_lan in (
            "/api/health",
            "/api/v2/ai/config",
            "/api/mistakes",
            "/index.html",
            "/app.js",
            "/vendor/qrcode.js",
            "/../server.py",
        ):
            st, _, _ = self._http(lan_host, lan_port, "GET", forbidden_on_lan)
            self.assertEqual(st, 404, f"LAN 不应暴露 {forbidden_on_lan}")

        # 局域网端白名单内的 /math-render.js 可正常访问
        st_math, ct_math, _ = self._http(lan_host, lan_port, "GET", "/math-render.js")
        self.assertEqual(st_math, 200)
        self.assertIn("application/javascript", ct_math)

    def test_one_time_pair_isolation_multi_image_batch_and_stop_revocation(self) -> None:
        # 先在桌面传一张图，验证手机端既不能引用也不能下载桌面图片
        st_desk_up, _, desk_up = self._desktop("POST", "/api/uploads", {
            "mime_type": "image/png", "data_base64": PNG_1PX_B64,
        })
        self.assertEqual(st_desk_up, 201)
        desk_fname = desk_up["url"].split("/")[-1]

        st_start, _, lan = self._desktop("POST", "/api/v2/lan/start", {"host": "127.0.0.1", "port": 0})
        self.assertEqual(st_start, 200)
        lan_host, lan_port = lan["host"], lan["port"]

        # 设备 A 扫码配对
        token1, dev_a = self._pair_device(lan_host, lan_port, lan["pair_url"], "iPhone-A")
        auth_a = {"Authorization": f"Bearer {dev_a['session_token']}"}

        # 同一 pair_token 二次使用必须失败
        st_reuse, _, err_reuse = self._http(lan_host, lan_port, "POST", "/mobile-api/pair", {"pair_token": token1})
        self.assertEqual(st_reuse, 401)
        self.assertEqual(err_reuse["error"]["code"], "PAIR_INVALID")

        # 刷新二维码 -> 供设备 B 配对
        st_ref, _, lan2 = self._desktop("POST", "/api/v2/lan/refresh-pair", {})
        self.assertEqual(st_ref, 200)
        _, dev_b = self._pair_device(lan_host, lan_port, lan2["pair_url"], "Android-B")
        auth_b = {"Authorization": f"Bearer {dev_b['session_token']}"}

        # 设备 A 上传 2 张图并批量提交 2 道题（第 1 题 2 张图）
        up_a1 = self._http(lan_host, lan_port, "POST", "/mobile-api/uploads",
                           {"mime_type": "image/png", "data_base64": PNG_1PX_B64}, headers=auth_a)[2]
        up_a2 = self._http(lan_host, lan_port, "POST", "/mobile-api/uploads",
                           {"mime_type": "image/png", "data_base64": PNG_1PX_B64}, headers=auth_a)[2]

        st_sub, _, sub_res = self._http(
            lan_host, lan_port, "POST", "/mobile-api/submissions",
            {"items": [
                {
                    "title": "A 题1（多图）",
                    "source_type": "paper",
                    "subject_hint": "高等数学",
                    "note": "含草稿图",
                    "images": [
                        {"url": up_a1["url"], "caption": "题干", "role": "question"},
                        {"url": up_a2["url"], "caption": "草稿", "role": "draft"},
                    ],
                },
                {
                    "title": "A 题2（手写笔记）",
                    "source_type": "handwritten",
                    "raw_text": "验证定积分换元公式",
                    "images": [{"url": up_a1["url"], "caption": "附图", "role": "question"}],
                },
            ]},
            headers=auth_a,
        )
        self.assertEqual(st_sub, 201, sub_res)
        self.assertEqual(sub_res["count"], 2)
        sub_a_id = sub_res["items"][0]["id"]

        # 设备 A 可下载自己的图，不能用设备 B 的 token 查看 A 的图或提交，也不准看桌面图
        st_img_a, _, _ = self._http(
            lan_host, lan_port, "GET", f"{up_a1['mobile_url']}?token={dev_a['session_token']}"
        )
        self.assertEqual(st_img_a, 200)
        st_img_b, _, _ = self._http(lan_host, lan_port, "GET", up_a1["mobile_url"], headers=auth_b)
        self.assertEqual(st_img_b, 404)
        st_img_desk, _, _ = self._http(lan_host, lan_port, "GET", f"/mobile-api/uploads/{desk_fname}", headers=auth_a)
        self.assertEqual(st_img_desk, 404)

        # 设备 A 不能伪造提交桌面未授权图片
        st_forged, _, _ = self._http(
            lan_host, lan_port, "POST", "/mobile-api/submissions",
            {"images": [{"url": desk_up["url"], "role": "question"}]},
            headers=auth_a,
        )
        self.assertEqual(st_forged, 400)

        # 设备 B 查列表看不到设备 A 的提交，查单条返回 404
        st_lb, _, list_b = self._http(lan_host, lan_port, "GET", "/mobile-api/submissions", headers=auth_b)
        self.assertEqual(st_lb, 200)
        self.assertEqual(list_b["count"], 0)
        st_b_a, _, _ = self._http(lan_host, lan_port, "GET", f"/mobile-api/submissions/{sub_a_id}", headers=auth_b)
        self.assertEqual(st_b_a, 404)

        # 桌面编辑草稿并确认入库后，设备 A 可立即看到已入错题本状态与对应题解析
        self._desktop("POST", f"/api/v2/inbox/{sub_a_id}/confirm", {
            "questions": [{
                "title": "A 题1 入库版",
                "subject": "高等数学",
                "chapter": "一元函数积分学",
                "stem": "求 $\\int x e^x dx$",
                "solution": "用分部积分。",
                "derivation": "$\\int x de^x = (x-1)e^x + C$",
                "final_answer": "$(x-1)e^x + C$",
                "key_takeaway": "幂指乘积优先把指数凑进微分。",
            }],
        })
        st_la, _, list_a = self._http(lan_host, lan_port, "GET", "/mobile-api/submissions", headers=auth_a)
        self.assertEqual(st_la, 200)
        target_a = next(it for it in list_a["items"] if it["id"] == sub_a_id)
        self.assertEqual(target_a["status"], "imported")
        self.assertEqual(len(target_a["imported_mistakes_analysis"]), 1)
        self.assertIn("分部积分", target_a["imported_mistakes_analysis"][0]["solution"])

        # 吊销设备 B，A 仍可用，B 立即 401
        st_rev, _, _ = self._desktop("POST", f"/api/v2/lan/devices/{dev_b['device_id']}/revoke", {})
        self.assertEqual(st_rev, 200)
        self.assertEqual(
            self._http(lan_host, lan_port, "GET", "/mobile-api/session", headers=auth_b)[0], 401
        )
        self.assertEqual(
            self._http(lan_host, lan_port, "GET", "/mobile-api/session", headers=auth_a)[0], 200
        )

        # 停止局域网服务 -> 端口关闭且所有旧会话彻底作废（重开也不能用旧 token）
        self._desktop("POST", "/api/v2/lan/stop", {})
        with self.assertRaises(OSError):
            self._http(lan_host, lan_port, "GET", "/mobile-api/session", headers=auth_a)

        st_restart, _, lan3 = self._desktop("POST", "/api/v2/lan/start", {"host": "127.0.0.1", "port": 0})
        self.assertEqual(st_restart, 200)
        st_old_sess, _, _ = self._http(
            lan3["host"], lan3["port"], "GET", "/mobile-api/session", headers=auth_a
        )
        self.assertEqual(st_old_sess, 401)

    def test_expired_pair_token_rejected(self) -> None:
        now = [1000.0]
        mgr = lan_bridge.LanBridgeManager(
            self.ctx, allow_loopback_for_test=True, clock_fn=lambda: now[0]
        )
        try:
            st = mgr.start(host="127.0.0.1", port=0, pair_ttl=60)
            tok = urlparse(st["pair_url"]).fragment.split("=", 1)[1]
            now[0] += 61.0
            with self.assertRaises(lan_bridge.LanAuthError) as ctx_err:
                mgr.consume_pair_token(tok, "Phone")
            self.assertEqual(ctx_err.exception.code, "PAIR_EXPIRED")
        finally:
            mgr.stop()

    def test_mobile_displays_final_confirmed_stem_answer_and_manual_confirm_persists(self) -> None:
        _, _, lan = self._desktop("POST", "/api/v2/lan/start", {"host": "127.0.0.1", "port": 0})
        lan_host, lan_port = lan["host"], lan["port"]
        _, dev_a = self._pair_device(lan_host, lan_port, lan["pair_url"], "iPhone-FinalSync")
        auth_a = {"Authorization": f"Bearer {dev_a['session_token']}"}

        st_sub, _, sub_res = self._http(
            lan_host, lan_port, "POST", "/mobile-api/submissions",
            {"items": [
                {"title": "手机提交AI直改题", "source_type": "paper", "raw_text": "原始文本 1"},
                {"title": "手机提交纯手录题", "source_type": "handwritten", "raw_text": "原始文本 2"},
            ]},
            headers=auth_a,
        )
        self.assertEqual(st_sub, 201, sub_res)
        ai_item_id = sub_res["items"][0]["id"]
        manual_item_id = sub_res["items"][1]["id"]

        # 场景 1：AI 生成了旧题干与旧答案，桌面未经 PATCH 保存，直接在 confirm 传入最终修改版
        db.save_inbox_ai_result(self.ctx.db_path, ai_item_id, {
            "version": 2,
            "mode": "single",
            "summary": "AI 初稿",
            "questions": [{
                "title": "旧 AI 标题",
                "subject": "高等数学",
                "chapter": "函数、极限与连续",
                "stem": "AI误识别题干",
                "derivation": "AI旧推导",
                "final_answer": "$111$",
                "solution": "AI短解法",
            }],
        }, "mock-vision")

        st_c1, _, c1 = self._desktop("POST", f"/api/v2/inbox/{ai_item_id}/confirm", {
            "questions": [{
                "title": "用户最终标题",
                "subject": "高等数学",
                "chapter": "一元函数积分学",
                "stem": "用户最终题干",
                "derivation": "用户最终推导",
                "final_answer": "$222$",
                "solution": "用户简短解法",
            }],
        })
        self.assertEqual(st_c1, 201, c1)

        _, _, list_a = self._http(lan_host, lan_port, "GET", "/mobile-api/submissions", headers=auth_a)
        _, _, detail_ai = self._http(lan_host, lan_port, "GET", f"/mobile-api/submissions/{ai_item_id}", headers=auth_a)
        for view in (
            next(it for it in list_a["items"] if it["id"] == ai_item_id),
            detail_ai["item"],
        ):
            self.assertEqual(view["status"], "imported")
            self.assertEqual(view["imported_mistakes_analysis"][0]["stem"], "用户最终题干")
            imp_sol = view["imported_mistakes_analysis"][0]["solution"]
            self.assertIn("用户简短解法", imp_sol)
            self.assertIn("用户最终推导", imp_sol)
            self.assertIn("$222$", imp_sol)
            self.assertNotIn("$111$", imp_sol)
            self.assertNotIn("AI误识别题干", imp_sol)
            self.assertEqual(view["ai_draft"]["questions"][0]["stem"], "用户最终题干")
            self.assertEqual(view["ai_draft"]["questions"][0]["final_answer"], "$222$")
            self.assertEqual(view["ai_draft"]["questions"][0]["solution"], "用户简短解法")
            self.assertNotIn("_prev_refs", view["ai_draft"])

        # 场景 2：纯人工手录（未跑 AI，ai_draft 为 None）直接 confirm 入库，手机端同步显示且删 V1 错题后仍保留 ai_draft
        st_c2, _, c2 = self._desktop("POST", f"/api/v2/inbox/{manual_item_id}/confirm", {
            "questions": [{
                "title": "手录错题",
                "subject": "线性代数",
                "chapter": "矩阵及其运算",
                "stem": "人工手录题干",
                "derivation": "人工手录推导",
                "final_answer": "$99$",
                "solution": "人工短解法",
            }],
        })
        self.assertEqual(st_c2, 201, c2)
        manual_mid = c2["mistakes"][0]["id"]

        _, _, detail_manual = self._http(
            lan_host, lan_port, "GET", f"/mobile-api/submissions/{manual_item_id}", headers=auth_a
        )
        m_view = detail_manual["item"]
        self.assertEqual(m_view["status"], "imported")
        self.assertEqual(m_view["imported_mistakes_analysis"][0]["stem"], "人工手录题干")
        self.assertIn("$99$", m_view["imported_mistakes_analysis"][0]["solution"])
        self.assertEqual(m_view["ai_draft"]["questions"][0]["stem"], "人工手录题干")
        self.assertEqual(m_view["ai_draft"]["questions"][0]["final_answer"], "$99$")
        self.assertEqual(m_view["ai_draft"]["questions"][0]["solution"], "人工短解法")

        # 删掉对应 V1 错题后，收件箱/手机端 ai_draft 仍保留已确认内容作为回退展示
        st_del, _, _ = self._desktop("DELETE", f"/api/mistakes/{manual_mid}")
        self.assertEqual(st_del, 200)
        _, _, detail_after_del = self._http(
            lan_host, lan_port, "GET", f"/mobile-api/submissions/{manual_item_id}", headers=auth_a
        )
        self.assertEqual(detail_after_del["item"]["imported_mistakes_analysis"], [])
        self.assertEqual(detail_after_del["item"]["ai_draft"]["questions"][0]["stem"], "人工手录题干")
        self.assertEqual(detail_after_del["item"]["ai_draft"]["questions"][0]["final_answer"], "$99$")
        self.assertEqual(detail_after_del["item"]["ai_draft"]["questions"][0]["solution"], "人工短解法")


if __name__ == "__main__":
    unittest.main(verbosity=2)
