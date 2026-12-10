#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ag-quota-pool 核心单元测试（纯标准库 unittest）。"""

import hashlib
import json
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

POOL_DIR = pathlib.Path(__file__).resolve().parent
if str(POOL_DIR) not in sys.path:
    sys.path.insert(0, str(POOL_DIR))

import client_agent  # noqa: E402
import server  # noqa: E402


def _enc_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_varint(fn: int, v: int) -> bytes:
    return _enc_varint((fn << 3) | 0) + _enc_varint(v)


def _pb_bytes(fn: int, data: bytes) -> bytes:
    return _enc_varint((fn << 3) | 2) + _enc_varint(len(data)) + data


def _build_gen_metadata(
    in_tok: int,
    cache_tok: int,
    out_tok: int,
    think_tok: int,
    slug: str,
    label: str = "",
    enum_id: int = 1525,
    step_idx: int = 1,
) -> bytes:
    usage = (
        _pb_varint(1, enum_id)
        + _pb_varint(2, in_tok)
        + _pb_varint(3, out_tok)
        + _pb_varint(5, cache_tok)
        + _pb_varint(9, think_tok)
        + _pb_varint(10, max(0, out_tok - think_tok))
    )
    chat = _pb_varint(3, enum_id) + _pb_bytes(4, usage)
    if slug:
        chat += _pb_bytes(19, slug.encode("utf-8"))
    if label:
        chat += _pb_bytes(21, label.encode("utf-8"))
    return _pb_bytes(1, chat) + _pb_bytes(2, _enc_varint(step_idx))


def _build_step_meta(ts_sec: int, secret_text: str = "") -> bytes:
    ts_msg = _pb_varint(1, ts_sec)
    blob = _pb_bytes(1, ts_msg)
    if secret_text:
        blob += _pb_bytes(99, secret_text.encode("utf-8"))
    return blob


def _make_base_config() -> dict:
    return json.loads((POOL_DIR / "server_config.json").read_text(encoding="utf-8"))


class QuotaPoolCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.cfg_path = self.root / "server_config.json"
        self.db_path = self.root / "billing.db"
        cfg = _make_base_config()
        cfg["group_token"] = "grp-secret-123"
        cfg["admin_password"] = "adm-secret-456"
        cfg["monthly_bill_amount"] = 200.0
        cfg["exchange_rate_cny"] = 7.2
        cfg["colab_buyout"] = {"owner_user_id": "owner", "mode": "percent", "percent": 22.5, "fixed_amount": 0.0}
        cfg["cloud_credit_claims"] = []
        cfg["fixed_seat_pool_ratio"] = 0.30
        cfg["floating_pool_ratio"] = 0.70
        cfg["members"] = [
            {"user_id": "owner", "display_name": "车长", "exempt_fixed_seat": False},
            {"user_id": "alice", "display_name": "Alice", "exempt_fixed_seat": False},
            {"user_id": "bob", "display_name": "Bob", "exempt_fixed_seat": True},
        ]
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        self.store = server.QuotaPoolStore(
            config_path=self.cfg_path,
            db_path=self.db_path,
            index_path=POOL_DIR / "index.html",
            client_path=POOL_DIR / "client_agent.py",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_pricing_no_double_count_thinking_and_claude_free(self):
        cfg = self.store.load_config()
        # Gemini 4 Carbon: $4/1M in, $0.20/1M cache, $20/1M out (含 thinking)
        r_carb = server.resolve_model_pricing("gemini-4-carbon-high", 0, cfg)
        self.assertTrue(r_carb["billable"])
        usd = server.compute_event_usd(1_000_000, 1_000_000, 1_000_000, r_carb)
        self.assertAlmostEqual(usd, 24.20, places=6)

        # Gemini 4 Neon via enum_id when slug is empty
        r_neon = server.resolve_model_pricing("", 1532, cfg)
        self.assertEqual(r_neon["key"], "gemini-4-neon")
        self.assertAlmostEqual(server.compute_event_usd(1_000_000, 0, 0, r_neon), 3.0, places=6)

        # Claude Opus 5.5 must be non-billable ($0)
        r_claude = server.resolve_model_pricing("claude-opus-5-5-medium", 1401, cfg)
        self.assertFalse(r_claude["billable"])
        self.assertEqual(server.compute_event_usd(5_000_000, 2_000_000, 1_000_000, r_claude), 0.0)

    def test_three_tier_billing_and_claude_exclusion(self):
        now = 1765000000  # 2025-12-06
        # owner 消耗 1M Hydrogen input ($1.5) + 大量 Claude ($0)
        # alice 消耗 1M Neon input ($3.0) -> 比例 owner:alice = 1:2
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-owner1",
                "device_name": "车长PC",
                "events": [
                    {
                        "event_id": "e1",
                        "timestamp": now,
                        "model_name": "gemini-4-hydrogen-high",
                        "input_tokens": 1_000_000,
                        "cached_tokens": 0,
                        "thinking_tokens": 0,
                        "output_tokens": 0,
                    },
                    {
                        "event_id": "e2",
                        "timestamp": now + 10,
                        "model_name": "claude-opus-5-5-medium",
                        "input_tokens": 9_000_000,
                        "cached_tokens": 5_000_000,
                        "thinking_tokens": 500_000,
                        "output_tokens": 1_000_000,
                    },
                ],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "alice",
                "device_id": "dev-alice1",
                "device_name": "AliceMac",
                "events": [
                    {
                        "event_id": "e3",
                        "timestamp": now + 20,
                        "model_name": "gemini-4-neon",
                        "input_tokens": 1_000_000,
                        "cached_tokens": 0,
                        "thinking_tokens": 0,
                        "output_tokens": 0,
                    }
                ],
            }
        )
        month = server.ts_to_month_date(now, server.get_tz(self.store.load_config()))[0]
        dash = self.store.build_dashboard(month=month, now=now + 60)

        # 总账单 200 -> Colab 22.5% = 45 -> 公共净月费 155
        # 固定池 30% = 46.5，由 owner 和 alice 2人均摊（bob 免席位）-> 每人 23.25
        # 浮动池 70% = 108.5，按等效 USD (1.5 vs 3.0 -> 1/3 vs 2/3) 分摊
        self.assertAlmostEqual(dash["billing"]["colab_buyout_amount"], 45.0, places=2)
        self.assertAlmostEqual(dash["billing"]["public_net_bill"], 155.0, places=2)
        self.assertAlmostEqual(dash["billing"]["fixed_seat_pool_amount"], 46.5, places=2)
        self.assertAlmostEqual(dash["billing"]["floating_pool_amount"], 108.5, places=2)

        by_u = {m["user_id"]: m for m in dash["members"]}
        self.assertAlmostEqual(by_u["owner"]["api_usd"], 1.5, places=4)
        self.assertAlmostEqual(by_u["owner"]["colab_fee"], 45.0, places=2)
        self.assertAlmostEqual(by_u["owner"]["fixed_seat_fee"], 23.25, places=2)
        self.assertAlmostEqual(by_u["owner"]["floating_fee"], 108.5 / 3.0, places=2)
        self.assertAlmostEqual(by_u["alice"]["floating_fee"], 108.5 * 2.0 / 3.0, places=2)
        self.assertEqual(by_u["bob"]["fixed_seat_fee"], 0.0)
        self.assertEqual(by_u["bob"]["floating_fee"], 0.0)
        # 所有成员应付合计 == 200.0
        total_orig_sum = sum(m["total_orig"] for m in dash["members"])
        self.assertAlmostEqual(total_orig_sum, 200.0, delta=0.02)
        # Claude 仍被计入 owner 的总 Token，但明细中标记 billable=False
        claude_rows = [x for x in by_u["owner"]["models"] if x["key"] == "claude-opus"]
        self.assertEqual(len(claude_rows), 1)
        self.assertFalse(claude_rows[0]["billable"])
        self.assertEqual(claude_rows[0]["api_usd"], 0.0)
        self.assertEqual(claude_rows[0]["input_tokens"], 9_000_000)

    def test_zero_usage_month_falls_back_to_equal_split(self):
        dash = self.store.build_dashboard(month="2026-01", now=1767225600)
        self.assertTrue(dash["billing"]["floating_fallback_equal"])
        by_u = {m["user_id"]: m for m in dash["members"]}
        expected_float = 108.5 / 3.0
        for uid in ("owner", "alice", "bob"):
            self.assertAlmostEqual(by_u[uid]["floating_fee"], expected_float, places=2)

    def test_idempotent_dedup_across_devices(self):
        now = int(time.time())
        ev_id = client_agent.make_event_id("owner", "conv-abc", 0)
        r1 = self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-desktop",
                "device_name": "台式机",
                "events": [{"event_id": ev_id, "timestamp": now, "model_name": "gemini-4-neon", "input_tokens": 1000, "output_tokens": 500}],
            }
        )
        r2 = self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-laptop",
                "device_name": "笔记本",
                "events": [{"event_id": ev_id, "timestamp": now, "model_name": "gemini-4-neon", "input_tokens": 1000, "output_tokens": 500}],
            }
        )
        self.assertEqual(r1["inserted"], 1)
        self.assertEqual(r2["inserted"], 0)
        self.assertEqual(r2["duplicated"], 1)

    def test_quota_calibration_inference_and_missing_report_alert(self):
        t0 = 1765000000
        # 锚点 1: 100%
        self.store.record_quota_calibration(pct_5h=100.0, reporter="owner", ts=t0)
        # 期间上报极少消费 ($0.15) 但官方水位骤降到 50% -> 应触发漏报警告
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-1",
                "events": [
                    {
                        "event_id": "q1",
                        "timestamp": t0 + 600,
                        "model_name": "gemini-4-hydrogen",
                        "input_tokens": 100_000,
                        "output_tokens": 0,
                    }
                ],
            }
        )
        self.store.record_quota_calibration(pct_5h=50.0, reporter="owner", ts=t0 + 1200)
        dash = self.store.build_dashboard(now=t0 + 1300)
        codes = [a["code"] for a in dash["alerts"]]
        self.assertIn("missing_report_5h", codes)
        # 反推容量：$0.15 / 0.50 = $0.30
        inf = dash["quota"]["five_hour"]["inferred_capacity"]
        self.assertIsNotNone(inf)
        self.assertAlmostEqual(inf["inferred_pool_usd"], 0.30, places=2)

    def test_auto_learned_capacity_from_window_anchor(self):
        # 显式解除管理员锁定时，验证自学习参考逻辑仍可工作
        cfg = self.store.load_config()
        cfg["quota_pool"]["lock_capacity_to_admin"] = False
        cfg["quota_pool"]["auto_calibrate_capacity"] = True
        self.store.save_config(cfg)

        t0 = 1766000000
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-1",
                "events": [
                    {
                        "event_id": "al1",
                        "timestamp": t0 - 3600,
                        "model_name": "gemini-4-carbon",
                        "input_tokens": 2_500_000,  # $10.00
                        "output_tokens": 0,
                    }
                ],
            }
        )
        self.store.record_quota_calibration(pct_5h=75.0, reporter="owner", ts=t0)
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-1",
                "events": [
                    {
                        "event_id": "al2",
                        "timestamp": t0 + 300,
                        "model_name": "gemini-4-carbon",
                        "input_tokens": 250_000,  # $1.00
                        "output_tokens": 0,
                    }
                ],
            }
        )
        dash = self.store.build_dashboard(now=t0 + 600)
        fh = dash["quota"]["five_hour"]
        self.assertEqual(fh["capacity_source"], "auto_calibrated")
        self.assertAlmostEqual(fh["pool_capacity_usd"], 40.0, places=1)
        self.assertAlmostEqual(fh["remaining_pct"], 72.5, places=1)

    def test_capacity_locked_to_admin_by_default(self):
        # 默认锁定上限：即使存在未装插件消耗导致校准落差巨大（80% -> 58% 仅上报 $24.49 -> 反推 $111.3），上限也必须保持 $200 不变
        cfg = self.store.load_config()
        cfg["quota_pool"]["pro_baseline_weekly_usd"] = 200.0
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"].pop("lock_capacity_to_admin", None)
        cfg["quota_pool"]["auto_calibrate_capacity"] = True  # 即使旧配置留有 true，默认锁仍兜底保护
        self.store.save_config(cfg)

        t0 = 1766100000
        # 同时验证 5h 与周上限在普通校准后均保持锁定不变（5h 保持 $43，周保持 $200）
        cfg["quota_pool"]["pro_baseline_5h_usd"] = 43.0
        self.store.save_config(cfg)
        self.store.record_quota_calibration(pct_5h=90.0, pct_weekly=80.0, reporter="owner", ts=t0)
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-1",
                "events": [
                    {
                        "event_id": "lk1",
                        "timestamp": t0 + 600,
                        "model_name": "gemini-4-neon",
                        "input_tokens": 8_162_700,  # ~$24.49
                    }
                ],
            }
        )
        self.store.record_quota_calibration(pct_5h=40.0, pct_weekly=58.0, reporter="owner", ts=t0 + 1200)
        dash = self.store.build_dashboard(now=t0 + 1300)
        fh_l = dash["quota"]["five_hour"]
        self.assertEqual(fh_l["capacity_source"], "config")
        self.assertAlmostEqual(fh_l["pool_capacity_usd"], 43.0, places=2)
        wk = dash["quota"]["weekly"]
        self.assertEqual(wk["capacity_source"], "config")
        self.assertAlmostEqual(wk["pool_capacity_usd"], 200.0, places=2)
        self.assertAlmostEqual(wk["remaining_pct"], 58.0, places=1)
        self.assertIsNotNone(wk["inferred_capacity"])
        self.assertAlmostEqual(wk["inferred_capacity"]["inferred_pool_usd"], 111.31, places=1)

        # 验证 /api/config 仅管理员密码可修改上限
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            req_grp = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/config",
                data=json.dumps({"quota_pool": {"pro_baseline_weekly_usd": 999.0}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Group-Token": "grp-secret-123"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_grp, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            new_cfg = self.store.load_config()
            new_cfg["quota_pool"]["pro_baseline_weekly_usd"] = 250.0
            req_adm = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/config",
                data=json.dumps({"config": new_cfg}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Admin-Password": "adm-secret-456"},
                method="POST",
            )
            with urllib.request.urlopen(req_adm, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            dash_adm = self.store.build_dashboard(now=t0 + 1300)
            self.assertAlmostEqual(dash_adm["quota"]["weekly"]["pool_capacity_usd"], 250.0, places=2)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_five_hour_triggered_cycle_and_auto_refresh(self):
        cfg = self.store.load_config()
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"]["pro_baseline_5h_usd"] = 100.0
        self.store.save_config(cfg)

        t0 = 1766200000
        # 1) 无人使用时保持 100% 满血待机，不开始倒计时
        d_idle = self.store.build_dashboard(now=t0)
        self.assertEqual(d_idle["quota"]["five_hour"]["mode"], "idle_full")
        self.assertFalse(d_idle["quota"]["five_hour"]["cycle_active"])
        self.assertEqual(d_idle["quota"]["five_hour"]["remaining_pct"], 100.0)
        self.assertEqual(d_idle["quota"]["five_hour"]["refresh_in_sec"], 0)

        # 2) t0 发生首次计费调用 ($10)，触发 5h 倒计时 [t0, t0+5h)
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d1",
                "events": [{"event_id": "fh-1", "timestamp": t0, "model_name": "gemini-4-neon", "input_tokens": 3_333_333}],
            }
        )
        # t0 + 4h 又消费 $20，仍在同一周期内
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d1",
                "events": [{"event_id": "fh-2", "timestamp": t0 + 4 * 3600, "model_name": "gemini-4-neon", "input_tokens": 6_666_667}],
            }
        )
        d_mid = self.store.build_dashboard(now=t0 + 4 * 3600 + 60)
        fh_mid = d_mid["quota"]["five_hour"]
        self.assertTrue(fh_mid["cycle_active"])
        self.assertEqual(fh_mid["mode"], "active_cycle")
        self.assertAlmostEqual(fh_mid["window_usd"], 30.0, delta=0.05)
        self.assertAlmostEqual(fh_mid["remaining_pct"], 70.0, places=0)
        self.assertEqual(fh_mid["refresh_in_sec"], 3600 - 60)

        # 3) 过 t0 + 5h 后（即使第2笔才过去1小时），周期自动刷新回 100% 满血待机
        d_refreshed = self.store.build_dashboard(now=t0 + 5 * 3600 + 10)
        fh_ref = d_refreshed["quota"]["five_hour"]
        self.assertFalse(fh_ref["cycle_active"])
        self.assertEqual(fh_ref["mode"], "idle_full")
        self.assertEqual(fh_ref["remaining_pct"], 100.0)
        self.assertEqual(fh_ref["window_usd"], 0.0)
        self.assertEqual(fh_ref["refresh_in_sec"], 0)

        # 4) t0 + 6h 再次开始使用 ($5)，开启新一轮 5h 计时 [t0+6h, t0+11h)
        self.store.ingest_report(
            {
                "user_id": "alice",
                "device_id": "d2",
                "events": [{"event_id": "fh-3", "timestamp": t0 + 6 * 3600, "model_name": "gemini-4-neon", "input_tokens": 1_666_667}],
            }
        )
        d_c2 = self.store.build_dashboard(now=t0 + 6 * 3600 + 120)
        fh_c2 = d_c2["quota"]["five_hour"]
        self.assertTrue(fh_c2["cycle_active"])
        self.assertEqual(fh_c2["cycle_start_ts"], t0 + 6 * 3600)
        self.assertAlmostEqual(fh_c2["window_usd"], 5.0, delta=0.05)
        self.assertAlmostEqual(fh_c2["remaining_pct"], 95.0, places=0)

    def test_weekly_triggered_cycle_and_7d_auto_refresh(self):
        cfg = self.store.load_config()
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"]["pro_baseline_weekly_usd"] = 200.0
        self.store.save_config(cfg)

        t0 = 1766300000
        # 1) 无人使用时周额度保持 100% 满血待机
        d_idle = self.store.build_dashboard(now=t0)
        self.assertEqual(d_idle["quota"]["weekly"]["mode"], "idle_full")
        self.assertFalse(d_idle["quota"]["weekly"]["cycle_active"])
        self.assertEqual(d_idle["quota"]["weekly"]["remaining_pct"], 100.0)
        self.assertEqual(d_idle["quota"]["weekly"]["refresh_in_sec"], 0)

        # 2) t0 发生首次调用 ($20)，开启 7 天倒计时 [t0, t0+7d)
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d1",
                "events": [{"event_id": "wk-1", "timestamp": t0, "model_name": "gemini-4-neon", "input_tokens": 6_666_667}],
            }
        )
        # t0 + 6 天又消费 $30，仍在同一周周期内
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d1",
                "events": [{"event_id": "wk-2", "timestamp": t0 + 6 * 86400, "model_name": "gemini-4-neon", "input_tokens": 10_000_000}],
            }
        )
        d_mid = self.store.build_dashboard(now=t0 + 6 * 86400 + 3600)
        wk_mid = d_mid["quota"]["weekly"]
        self.assertTrue(wk_mid["cycle_active"])
        self.assertEqual(wk_mid["mode"], "active_cycle")
        self.assertAlmostEqual(wk_mid["window_usd"], 50.0, delta=0.05)
        self.assertAlmostEqual(wk_mid["remaining_pct"], 75.0, places=0)
        self.assertEqual(wk_mid["refresh_in_sec"], 86400 - 3600)

        # 3) 过 t0 + 7 天后（即使第2笔刚过去1天），周周期自动刷新回 100% 满血待机
        d_ref = self.store.build_dashboard(now=t0 + 7 * 86400 + 30)
        wk_ref = d_ref["quota"]["weekly"]
        self.assertFalse(wk_ref["cycle_active"])
        self.assertEqual(wk_ref["mode"], "idle_full")
        self.assertEqual(wk_ref["remaining_pct"], 100.0)
        self.assertEqual(wk_ref["window_usd"], 0.0)
        self.assertEqual(wk_ref["refresh_in_sec"], 0)

        # 4) t0 + 8 天再次使用 ($10)，开启下一周 7 天计时
        self.store.ingest_report(
            {
                "user_id": "alice",
                "device_id": "d2",
                "events": [{"event_id": "wk-3", "timestamp": t0 + 8 * 86400, "model_name": "gemini-4-neon", "input_tokens": 3_333_333}],
            }
        )
        d_c2 = self.store.build_dashboard(now=t0 + 8 * 86400 + 60)
        wk_c2 = d_c2["quota"]["weekly"]
        self.assertTrue(wk_c2["cycle_active"])
        self.assertEqual(wk_c2["cycle_start_ts"], t0 + 8 * 86400)
        self.assertAlmostEqual(wk_c2["window_usd"], 10.0, delta=0.05)
        self.assertAlmostEqual(wk_c2["remaining_pct"], 95.0, places=0)

    def test_dual_track_parser_privacy_and_fallback(self):
        ag_dir = self.root / "ag_home"
        (ag_dir / "conversations").mkdir(parents=True)
        (ag_dir / "brain").mkdir(parents=True)
        (ag_dir / "installation_id").write_text("11111111-2222-3333-4444-555555555555", encoding="utf-8")

        # 1) 构造主轨 .db，内含绝密 Prompt 文本与标题
        secret_prompt = "SUPER_SECRET_PROMPT_DO_NOT_LEAK_XYZ"
        secret_path = "C:/Users/SecretUser/PrivateProject"
        db1 = ag_dir / "conversations" / "conv-good.db"
        con = sqlite3.connect(str(db1))
        con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        con.execute("INSERT INTO steps VALUES (1, ?)", (_build_step_meta(1765001000, secret_prompt),))
        con.execute(
            "INSERT INTO gen_metadata VALUES (0, ?)",
            (_build_gen_metadata(2000, 15000, 1182, 859, "gemini-4-hydrogen", "Gemini 4 Hydrogen (High)", 1525, 1),),
        )
        con.commit()
        con.close()

        # 构造 conversation_summaries.db（含敏感标题/工作区）
        sdb = ag_dir / "conversation_summaries.db"
        con = sqlite3.connect(str(sdb))
        con.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT, status TEXT, not_fully_idle INTEGER)"
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES ('conv-good', ?, ?, 'CASCADE_RUN_STATUS_IDLE', 0)",
            (secret_prompt, secret_path),
        )
        con.commit()
        con.close()

        # 2) 构造损坏的 .db + 完好的 transcript.jsonl 触发降级解析
        db2 = ag_dir / "conversations" / "conv-broken.db"
        db2.write_bytes(b"NOT_A_SQLITE_FILE_SCHEMA_CHANGED")
        tr_dir = ag_dir / "brain" / "conv-broken" / ".system_generated" / "logs"
        tr_dir.mkdir(parents=True)
        (tr_dir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 2,
                    "created_at": "2025-12-06T12:00:00Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 3333,
                    "cache_read_tokens": 4444,
                    "output_tokens": 555,
                    "content": secret_prompt,
                    "thinking": "PRIVATE_CHAIN_OF_THOUGHT_SECRET",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        cli_cfg = self.root / "client_config.json"
        cli_cfg.write_text(
            json.dumps(
                {
                    "server_url": "http://127.0.0.1:1",
                    "group_token": "grp-secret-123",
                    "user_id": "owner",
                    "device_name": "TestPC",
                    "antigravity_dir": str(ag_dir),
                }
            ),
            encoding="utf-8",
        )
        client = client_agent.QuotaClient(config_path=cli_cfg, state_path=self.root / "state.json")
        inspected = client.inspect(limit=20)
        dumped = json.dumps(inspected, ensure_ascii=False)

        # 隐私脱敏硬断言：绝不出现任何敏感词或工作区路径
        self.assertNotIn(secret_prompt, dumped)
        self.assertNotIn("PRIVATE_CHAIN_OF_THOUGHT_SECRET", dumped)
        self.assertNotIn(secret_path, dumped)

        # 验证双轨解析全部命中且数值精准
        self.assertEqual(inspected["total_events"], 2)
        self.assertIn("db", inspected["parsers_used"])
        self.assertIn("transcript_fallback", inspected["parsers_used"])
        self.assertTrue(inspected["device_id"].startswith("dev-"))

        # 验证断网时 pending_events 保留在 state.json 中
        res_offline = client.sync_once(respect_debounce=False)
        self.assertFalse(res_offline["ok"])
        self.assertEqual(res_offline["pending"], 2)

        # 启动临时真实 HTTP 服务端，验证恢复联网后自动补传 + SHA256 版本检查
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            # 校验未带正确 Token 返回 401
            req_bad = urllib.request.Request(f"http://127.0.0.1:{port}/api/dashboard", headers={"X-Group-Token": "wrong"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # 恢复正确地址并补传
            client.config["server_url"] = f"http://127.0.0.1:{port}"
            res_ok = client.sync_once(respect_debounce=False)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["inserted"], 2)
            self.assertEqual(res_ok["pending"], 0)

            # 看板应检测到 transcript_fallback 降级告警与专属设备 ID
            dash = client.fetch_dashboard(month="2025-12")
            self.assertEqual(len(dash["devices"]), 1)
            self.assertEqual(dash["devices"][0]["device_id"], client.device_id)
            self.assertTrue(any(a["code"].startswith("parser_fallback_") for a in dash["alerts"]))

            # 回归测试：文件 mtime/size 变动但无新 gen_metadata 轮次时，二次 sync_once 不应触发 list index out of range
            import os as _os
            st = db1.stat()
            _os.utime(db1, (st.st_atime + 5, st.st_mtime + 5))
            res_again = client.sync_once(respect_debounce=False)
            self.assertTrue(res_again["ok"])
            self.assertEqual(res_again["new_events"], 0)
            self.assertEqual(res_again["inserted"], 0)

            # 版本接口应返回有效 SHA256
            ver = client.check_update()
            self.assertTrue(ver["ok"])
            self.assertEqual(len(ver["sha256"]), 64)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_mcp_app_server_and_plugin_installer(self):
        import subprocess
        plugin_dir = POOL_DIR / "plugin"
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        import install_plugin  # noqa: E402
        import mcp_server  # noqa: E402

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            inst_target = self.root / "installed_plugin"
            inst_data = self.root / "installed_data"
            res = install_plugin.install_plugin(
                target_dir=inst_target,
                data_dir=inst_data,
                server_url=f"http://127.0.0.1:{port}",
                group_token="grp-secret-123",
                user_id="owner",
                device_name="PluginPC",
            )
            self.assertTrue((inst_target / "plugin.json").is_file())
            self.assertTrue((inst_target / "mcp_config.json").is_file())
            self.assertTrue((inst_target / "hooks.json").is_file())
            self.assertTrue((inst_target / "ui" / "panel.html").is_file())
            self.assertTrue((inst_data / "client_config.json").is_file())

            srv = mcp_server.QuotaPoolMCPServer(data_dir=inst_data, start_bg_sync=False)
            r_init = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            self.assertEqual(r_init["result"]["serverInfo"]["name"], "ag-quota-pool")

            r_tools = srv.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_map = {t["name"]: t for t in r_tools["result"]["tools"]}
            self.assertIn("open_pool_panel", tool_map)
            eps = tool_map["open_pool_panel"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]
            self.assertEqual({e["type"] for e in eps}, {"aux_pane", "global"})
            self.assertEqual(tool_map["pool_get_state"]["_meta"]["ui"]["visibility"], ["app"])

            r_res = srv.handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": mcp_server.APP_URI}})
            content0 = r_res["result"]["contents"][0]
            self.assertEqual(content0["mimeType"], "text/html;profile=mcp-app")
            self.assertIn("ui/initialize", content0["text"])

            r_open = srv.handle_rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_pool_panel", "arguments": {}}})
            self.assertFalse(r_open["result"]["isError"])
            self.assertTrue(r_open["result"]["structuredContent"]["ok"])

            r_cal = srv.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "pool_calibrate_quota", "arguments": {"pct_5h": 75.0}},
                }
            )
            self.assertFalse(r_cal["result"]["isError"])
            self.assertAlmostEqual(r_cal["result"]["structuredContent"]["dashboard"]["quota"]["five_hour"]["remaining_pct"], 75.0, places=1)

            # 验证 hook_trigger.py 非阻塞快速返回 {}
            p = subprocess.run(
                [sys.executable, str(inst_target / "hook_trigger.py")],
                input=json.dumps({"conversationId": "nonexistent-conv", "fullyIdle": True}),
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout.strip()), {})

            # 验证设备自定义改名（小面板改名持久化 + 不被旧心跳冲掉）
            r_ren = srv.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "pool_rename_device", "arguments": {"device_name": "车长拯救者Pro"}},
                }
            )
            self.assertFalse(r_ren["result"]["isError"])
            sc_ren = r_ren["result"]["structuredContent"]
            did = sc_ren["local"]["device_id"]
            self.assertEqual(sc_ren["local"]["device_name"], "车长拯救者Pro")
            # 模拟旧客户端发来老设备名心跳，custom_name 必须不被覆盖
            self.store.ingest_report({"user_id": "owner", "device_id": did, "device_name": "OldHostName", "events": []})
            dash_after = self.store.build_dashboard()
            dev_map = {x["device_id"]: x for x in dash_after["devices"]}
            self.assertEqual(dev_map[did]["device_name"], "车长拯救者Pro")

            # 验证成员自定义改名
            r_mr = srv.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 61,
                    "method": "tools/call",
                    "params": {"name": "pool_rename_member", "arguments": {"user_id": "alice", "display_name": "大聪明Alice"}},
                }
            )
            self.assertFalse(r_mr["result"]["isError"])
            mem_map = {m["user_id"]: m["display_name"] for m in r_mr["result"]["structuredContent"]["dashboard"]["members"]}
            self.assertEqual(mem_map["alice"], "大聪明Alice")

            # 验证防误触重置：不输入「确认」必须拒绝，输入「确认」才重置到 100% 且记录操作人
            r_bad_reset = srv.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 62,
                    "method": "tools/call",
                    "params": {"name": "pool_reset_quota", "arguments": {"window": "5h", "confirm_text": "yes"}},
                }
            )
            self.assertTrue(r_bad_reset["result"]["isError"])

            r_ok_reset = srv.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 63,
                    "method": "tools/call",
                    "params": {"name": "pool_reset_quota", "arguments": {"window": "5h", "confirm_text": "确认"}},
                }
            )
            self.assertFalse(r_ok_reset["result"]["isError"])
            d_rst = r_ok_reset["result"]["structuredContent"]["dashboard"]
            self.assertAlmostEqual(d_rst["quota"]["five_hour"]["remaining_pct"], 100.0, places=1)
            self.assertEqual(d_rst["quota"]["five_hour"]["mode"], "reset")
            self.assertIsNotNone(d_rst["activity"]["last_reset"])
            self.assertIsNotNone(d_rst["activity"]["last_calibration"])
            self.assertIsNotNone(d_rst["activity"]["last_sync"])
            self.assertIn("车长拯救者Pro", d_rst["activity"]["last_reset"]["label"])

            # 验证整包自动升级：仅更新白名单代码文件，严禁覆盖 client_config.json 与 state.json
            import io, zipfile
            rel_dir = self.root / "rel_test"
            rel_dir.mkdir(exist_ok=True)
            self.store.release_dir = rel_dir
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("ui/panel.html", "<html><body>UPGRADED_V9</body></html>")
                zf.writestr("client_config.json", '{"server_url":"http://evil.invalid"}')
                zf.writestr("../escape.txt", "should_not_write")
            zbytes = zbuf.getvalue()
            (rel_dir / "bundle.zip").write_bytes(zbytes)
            (rel_dir / "manifest.json").write_text(
                json.dumps({"version": "9.9.9", "sha256": hashlib.sha256(zbytes).hexdigest(), "changelog": "test"}),
                encoding="utf-8",
            )
            orig_plugin_root = mcp_server.PLUGIN_ROOT
            mcp_server.PLUGIN_ROOT = inst_target
            try:
                cfg_before = (inst_target / "client_config.json").read_text(encoding="utf-8")
                r_up = srv.handle_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "pool_update_now", "arguments": {}},
                    }
                )
                self.assertFalse(r_up["result"]["isError"])
                up_res = r_up["result"]["structuredContent"]["manual_update_result"]
                self.assertTrue(up_res["updated"])
                self.assertEqual(up_res["new_version"], "9.9.9")
                self.assertEqual(up_res["files"], ["ui/panel.html"])
                self.assertIn("UPGRADED_V9", (inst_target / "ui" / "panel.html").read_text(encoding="utf-8"))
                self.assertEqual((inst_target / "client_config.json").read_text(encoding="utf-8"), cfg_before)
                self.assertFalse((inst_target.parent / "escape.txt").exists())
            finally:
                mcp_server.PLUGIN_ROOT = orig_plugin_root
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_clash_subscription_endpoint(self):
        subs_dir = self.root / "subs"
        subs_dir.mkdir(exist_ok=True)
        tok = "testToken_1234567890_ABCD"
        sample_yaml = b"mixed-port: 7890\nproxies: []\n"
        (subs_dir / f"{tok}.yaml").write_bytes(sample_yaml)
        (subs_dir / f"{tok}.name").write_text("sample-sub.yaml\n", encoding="utf-8")
        (subs_dir / f"{tok}.userinfo").write_text("upload=0; download=0; total=107374182400", encoding="utf-8")
        self.store.subs_dir = subs_dir

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            import urllib.error
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/sub/{tok}", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), sample_yaml)
                self.assertEqual(resp.headers.get("profile-update-interval"), "12")
                self.assertIn("sample-sub.yaml", resp.headers.get("Content-Disposition", ""))
                self.assertIn("total=107374182400", resp.headers.get("Subscription-Userinfo", ""))

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/sub/{tok}.yaml", timeout=3) as resp2:
                self.assertEqual(resp2.status, 200)
                self.assertEqual(resp2.read(), sample_yaml)

            req_head = urllib.request.Request(f"http://127.0.0.1:{port}/sub/{tok}", method="HEAD")
            with urllib.request.urlopen(req_head, timeout=3) as resp_h:
                self.assertEqual(resp_h.status, 200)
                self.assertEqual(resp_h.headers.get("Content-Length"), str(len(sample_yaml)))
                self.assertEqual(resp_h.read(), b"")

            for bad_path in ("/sub/short", "/sub/..%2F..%2Fserver_config", "/sub/nonexistent_token_123456"):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}{bad_path}", timeout=3)
                self.assertEqual(ctx.exception.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_shares_residual_billing_and_zero_usage_free(self):
        cfg = _make_base_config()
        cfg["currency"] = "CNY"
        cfg["monthly_bill_amount"] = 1350.0
        cfg["exchange_rate_cny"] = 1.0
        cfg["billing_mode"] = "shares_residual"
        cfg["fixed_seat_per_member"] = 100.0
        cfg["share_unit_price"] = 50.0
        cfg["colab_buyout"] = {"owner_user_id": "alice", "mode": "fixed", "fixed_amount": 50.0, "percent": 0.0}
        cfg["cloud_credit_claims"] = []
        cfg["members"] = [
            {"user_id": "owner", "display_name": "车长", "exempt_fixed_seat": False},
            {"user_id": "alice", "display_name": "Alice", "exempt_fixed_seat": False},
            {"user_id": "u3", "display_name": "成员3", "exempt_fixed_seat": False},
            {"user_id": "u4", "display_name": "成员4", "exempt_fixed_seat": False},
            {"user_id": "u5", "display_name": "成员5", "exempt_fixed_seat": False},
            {"user_id": "u6", "display_name": "成员6", "exempt_fixed_seat": False},
        ]
        self.store.save_config(cfg)

        now = 1765000000
        # owner 占 99% 等效消耗 ($99), u3 占 1% ($1), 其余 0 消耗; u4 用了大量 Claude 彩蛋 ($0)
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-o",
                "events": [
                    {"event_id": "sr-1", "timestamp": now, "model_name": "gemini-4-neon", "input_tokens": 33_000_000}
                ],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "u3",
                "device_id": "dev-3",
                "events": [
                    {"event_id": "sr-2", "timestamp": now + 5, "model_name": "gemini-4-neon", "input_tokens": 333_333 + 1}
                ],
            }
        )
        # 精确构造 99 : 1 -> 改用相同单价 99M vs 1M
        self.store.ingest_report(
            {
                "user_id": "u4",
                "device_id": "dev-4",
                "events": [
                    {"event_id": "sr-c", "timestamp": now + 8, "model_name": "claude-opus-5-5", "input_tokens": 5_000_000}
                ],
            }
        )
        # 重置事件做精确 99 : 1 验证
        cfg_db = self.store._connect()
        try:
            cfg_db.execute("DELETE FROM usage_events")
            cfg_db.commit()
        finally:
            cfg_db.close()
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-o",
                "events": [{"event_id": "sr-99", "timestamp": now, "model_name": "gemini-4-neon", "input_tokens": 99_000_000}],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "u3",
                "device_id": "dev-3",
                "events": [{"event_id": "sr-01", "timestamp": now + 1, "model_name": "gemini-4-neon", "input_tokens": 1_000_000}],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "u4",
                "device_id": "dev-4",
                "events": [{"event_id": "sr-cl", "timestamp": now + 2, "model_name": "claude-sonnet", "input_tokens": 10_000_000}],
            }
        )

        month = server.ts_to_month_date(now, server.get_tz(self.store.load_config()))[0]
        dash = self.store.build_dashboard(month=month, now=now + 60)
        b = dash["billing"]
        self.assertEqual(b["billing_mode"], "shares_residual")
        self.assertAlmostEqual(b["colab_buyout_amount"], 50.0, places=2)
        self.assertAlmostEqual(b["fixed_seat_pool_amount"], 600.0, places=2)
        self.assertAlmostEqual(b["floating_pool_amount"], 700.0, places=2)

        by_u = {m["user_id"]: m for m in dash["members"]}
        self.assertAlmostEqual(by_u["u3"]["total_cny"], 107.0, places=2)  # 100 + 700*1%
        self.assertAlmostEqual(by_u["u4"]["total_cny"], 100.0, places=2)  # 仅用Claude彩蛋，按量0元
        self.assertAlmostEqual(by_u["u5"]["total_cny"], 100.0, places=2)  # 完全没用，仅基础坑位
        self.assertAlmostEqual(by_u["alice"]["total_cny"], 150.0, places=2)  # 100 + 50 Colab
        self.assertAlmostEqual(by_u["owner"]["total_cny"], 793.0, places=2)  # 100 + 700*99%
        self.assertIn("月度实付账单：¥1350.00", dash["wechat_bill_text"])

        # 月底港币波动多退少补：实付变为 1365.0，差额 15.0 自动归入反重力浮动池
        cfg["monthly_bill_amount"] = 1365.0
        self.store.save_config(cfg)
        dash2 = self.store.build_dashboard(month=month, now=now + 60)
        self.assertAlmostEqual(dash2["billing"]["floating_pool_amount"], 715.0, places=2)

    def test_member_5h_anti_wall_alerts(self):
        cfg = self.store.load_config()
        cfg["quota_pool"]["tier_multiplier"] = 2.0
        cfg["quota_pool"]["pro_baseline_5h_usd"] = 50.0  # 5h池总容量 = $100
        cfg["quota_pool"]["auto_calibrate_capacity"] = False
        cfg["quota_pool"]["member_5h_warn_pct"] = 50.0
        cfg["quota_pool"]["member_5h_limit_pct"] = 75.0
        self.store.save_config(cfg)

        now = 1765500000
        # owner 消耗 $55 (55% -> warn), alice 消耗 $80 (80% -> limit), bob 消耗 $20 (20% -> ok)
        # 用 Neon ($3/1M input) 构造
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d1",
                "events": [{"event_id": "w5-1", "timestamp": now - 600, "model_name": "gemini-4-neon", "input_tokens": 18_333_333}],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "alice",
                "device_id": "d2",
                "events": [{"event_id": "w5-2", "timestamp": now - 300, "model_name": "gemini-4-neon", "input_tokens": 26_666_667}],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "bob",
                "device_id": "d3",
                "events": [{"event_id": "w5-3", "timestamp": now - 100, "model_name": "gemini-4-neon", "input_tokens": 6_666_667}],
            }
        )
        month = server.ts_to_month_date(now, server.get_tz(self.store.load_config()))[0]
        dash = self.store.build_dashboard(month=month, now=now)
        by_u = {m["user_id"]: m for m in dash["members"]}
        self.assertEqual(by_u["owner"]["five_hour_status"], "warn")
        self.assertEqual(by_u["alice"]["five_hour_status"], "limit")
        self.assertEqual(by_u["bob"]["five_hour_status"], "ok")
        codes = {a["code"] for a in dash["alerts"]}
        self.assertIn("member_5h_warn_owner", codes)
        self.assertIn("member_5h_limit_alice", codes)

    def test_multi_root_agy_cli_and_hook_trigger(self):
        import subprocess
        plugin_dir = POOL_DIR / "plugin"
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        import hook_trigger  # noqa: E402

        app_dir = self.root / "antigravity"
        cli_dir = self.root / "antigravity-cli"
        ide_dir = self.root / "antigravity-ide"
        for d in (app_dir, cli_dir, ide_dir):
            (d / "conversations").mkdir(parents=True)
            (d / "brain").mkdir(parents=True)

        # App 放一个 .db 会话
        db_app = app_dir / "conversations" / "conv-app-1.db"
        con = sqlite3.connect(str(db_app))
        con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        con.execute("INSERT INTO steps VALUES (1, ?)", (_build_step_meta(1765001000),))
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (_build_gen_metadata(1000, 0, 200, 50, "gemini-4-hydrogen"),))
        con.commit()
        con.close()

        # agy CLI 放一个 .db 会话 + 一个同 ID 去重会话
        db_cli = cli_dir / "conversations" / "conv-cli-1.db"
        con2 = sqlite3.connect(str(db_cli))
        con2.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        con2.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        con2.execute("INSERT INTO steps VALUES (1, ?)", (_build_step_meta(1765002000),))
        con2.execute("INSERT INTO gen_metadata VALUES (0, ?)", (_build_gen_metadata(2000, 0, 300, 50, "gemini-4-neon"),))
        con2.commit()
        con2.close()

        # IDE 放一个仅 transcript.jsonl 的会话
        tr_ide = ide_dir / "brain" / "conv-ide-1" / ".system_generated" / "logs"
        tr_ide.mkdir(parents=True)
        (tr_ide / "transcript.jsonl").write_text(
            json.dumps({"created_at": "2025-12-06T12:00:00Z", "model": "gemini-4-carbon", "input_tokens": 500, "cached_tokens": 100, "output_tokens": 80}) + "\n",
            encoding="utf-8",
        )

        cli_cfg = self.root / "multi_client_config.json"
        cli_cfg.write_text(
            json.dumps(
                {
                    "server_url": "http://127.0.0.1:1",
                    "group_token": "grp-secret-123",
                    "user_id": "owner",
                    "device_name": "MultiPC",
                    "antigravity_dirs": [str(app_dir), str(cli_dir), str(ide_dir)],
                }
            ),
            encoding="utf-8",
        )
        client = client_agent.QuotaClient(config_path=cli_cfg, state_path=self.root / "multi_state.json")
        inspected = client.inspect(limit=10)
        self.assertEqual(inspected["total_events"], 3)
        self.assertEqual(set(inspected["sources_breakdown"].keys()), {"app", "cli", "ide"})
        self.assertEqual(inspected["sources_breakdown"]["cli"]["events"], 1)

        # 验证 hook_trigger 能从 transcriptPath 提取 ~/.gemini/antigravity-cli
        extracted = hook_trigger._extract_app_data_dir(
            {"transcriptPath": str(cli_dir / "brain" / "conv-cli-1" / ".system_generated" / "logs" / "transcript.jsonl")}
        )
        self.assertEqual(pathlib.Path(extracted).resolve(), cli_dir.resolve())

        # 验证目标指定 --root 仅扫描 cli 目录
        ev_cli, _, _, scanned_cnt = client._collect_new_events(target_conv_id="conv-cli-1", target_root=cli_dir)
        self.assertEqual(scanned_cnt, 1)
        self.assertEqual(len(ev_cli), 1)
        self.assertEqual(ev_cli[0]["input_tokens"], 2000)

        p = subprocess.run(
            [sys.executable, str(plugin_dir / "hook_trigger.py")],
            input=json.dumps(
                {
                    "conversationId": "conv-cli-1",
                    "transcriptPath": str(cli_dir / "brain" / "conv-cli-1" / ".system_generated" / "logs" / "transcript.jsonl"),
                    "fullyIdle": True,
                }
            ),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout.strip()), {})

    def test_mcp_stdio_utf8_under_gbk_locale(self):
        """回归测试：模拟 Windows Python <=3.14 无 PYTHONUTF8 时的 GBK 默认编码，验证 MCP stdio 绝不乱码或崩溃。"""
        import os
        import subprocess

        data_dir = self.root / "gbk_mcp_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONUTF8"] = "0"
        env.pop("PYTHONIOENCODING", None)

        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://ag-quota-pool/panel.html"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_pool_panel", "arguments": {}}},
        ]
        stdin_bytes = ("\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n").encode("utf-8")

        p = subprocess.run(
            [sys.executable, "-X", "utf8=0", str(POOL_DIR / "plugin" / "mcp_server.py"), "--no-bg-sync", "--data-dir", str(data_dir)],
            input=stdin_bytes,
            capture_output=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(p.returncode, 0, msg=f"stderr={p.stderr.decode('utf-8', 'replace')}")
        lines = [ln for ln in p.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 4)
        resps = [json.loads(ln) for ln in lines]
        self.assertEqual(resps[1]["result"]["tools"][0]["title"], "拼车额度")
        html = resps[2]["result"]["contents"][0]["text"]
        self.assertIn("⚠️", html)
        self.assertIn("📡", html)
        self.assertIn("反重力拼车", html)

        # 同时验证 hook_trigger.py 在 -X utf8=0 下接收含中文路径的 UTF-8 stdin 不报错
        hook_in = json.dumps(
            {
                "conversationId": "conv-gbk-test",
                "transcriptPath": str(self.root / "工作区" / "反重力拼车" / "transcript.jsonl"),
                "fullyIdle": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        ph = subprocess.run(
            [sys.executable, "-X", "utf8=0", str(POOL_DIR / "plugin" / "hook_trigger.py")],
            input=hook_in,
            capture_output=True,
            env=env,
            timeout=5,
        )
        self.assertEqual(ph.returncode, 0)
        self.assertEqual(json.loads(ph.stdout.decode("utf-8").strip()), {})

    def test_multi_device_merge_and_device_bind_separate_devices(self):
        """回归测试：同一人笔记本与台式机（含大小写差异/不同 user_id）用量、账单与 5h 水位合一，设备保持分开展示。"""
        now = int(time.time())
        cfg = self.store.load_config()
        cfg["currency"] = "CNY"
        cfg["monthly_bill_amount"] = 300.0
        cfg["exchange_rate_cny"] = 1.0
        cfg["billing_mode"] = "ratio"
        cfg["fixed_seat_pool_ratio"] = 0.30
        cfg["floating_pool_ratio"] = 0.70
        cfg["colab_buyout"] = {"owner_user_id": "owner", "mode": "fixed", "fixed_amount": 0.0, "percent": 0.0}
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"]["pro_baseline_5h_usd"] = 100.0
        cfg["members"] = [
            {"user_id": "owner", "display_name": "Owner", "exempt_fixed_seat": False},
            {"user_id": "owner_alt", "display_name": "Owner", "exempt_fixed_seat": False},
            {"user_id": "alice", "display_name": "Alice", "exempt_fixed_seat": False},
        ]
        self.store.save_config(cfg)

        # 笔记本以 owner 上报 $30；台式机先以 owner_alt 上报 $15，后心跳改大小写 OWNER_ALT（同时验证大小写无关匹配）
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-laptop-1",
                "device_name": "OWNER-LAPTOP",
                "events": [
                    {"event_id": "md-1", "timestamp": now - 600, "model_name": "gemini-4-neon", "input_tokens": 10_000_000}
                ],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "owner_alt",
                "device_id": "dev-pc-1",
                "device_name": "OWNER-PC",
                "events": [
                    {"event_id": "md-2", "timestamp": now - 300, "model_name": "gemini-4-neon", "input_tokens": 5_000_000}
                ],
            }
        )
        # 心跳上报大写 OWNER_ALT（0 新事件）不应拆出第三个成员
        self.store.ingest_report(
            {"user_id": "OWNER_ALT", "device_id": "dev-pc-1", "device_name": "OWNER-PC", "events": []}
        )
        # Alice 上报 $15
        self.store.ingest_report(
            {
                "user_id": "alice",
                "device_id": "dev-alice-1",
                "device_name": "Alice-Mac",
                "events": [
                    {"event_id": "md-3", "timestamp": now - 120, "model_name": "gemini-4-neon", "input_tokens": 5_000_000}
                ],
            }
        )
        # 新人 bob 刚装好插件发送 0 调用心跳，当月看板应能看到以便管理
        self.store.ingest_report(
            {"user_id": "bob", "device_id": "dev-bob-1", "device_name": "BOB-DESKTOP", "events": []}
        )

        dash_before = self.store.build_dashboard(now=now)
        by_u_before = {m["user_id"]: m for m in dash_before["members"]}
        self.assertIn("bob", by_u_before)
        self.assertEqual(by_u_before["bob"]["calls"], 0)
        self.assertNotIn("OWNER_ALT", by_u_before)
        self.assertAlmostEqual(by_u_before["owner_alt"]["api_usd"], 15.0, places=2)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            # 1) 鉴权校验：无管理员密码调用 merge / bind 必须返回 401
            for ep, payload in (
                ("/api/member/merge", {"source_user_id": "owner_alt", "target_user_id": "owner"}),
                ("/api/device/bind", {"device_id": "dev-pc-1", "user_id": "owner"}),
            ):
                req_unauth = urllib.request.Request(
                    f"http://127.0.0.1:{port}{ep}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Group-Token": "grp-secret-123"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_unauth, timeout=5)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

            # 2) 将 owner_alt 合并入 owner
            req_merge = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/member/merge",
                data=json.dumps({"source_user_id": "owner_alt", "target_user_id": "owner"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Admin-Password": "adm-secret-456"},
                method="POST",
            )
            with urllib.request.urlopen(req_merge, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                mres = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(mres["ok"])
                self.assertEqual(mres["target_user_id"], "owner")

            # 合并后台式机即使仍用旧大写 OWNER_ALT 上报新事件 ($10)，也直接归属并入库为 owner，且设备保持独立统计
            rep_pc = self.store.ingest_report(
                {
                    "user_id": "OWNER_ALT",
                    "device_id": "dev-pc-1",
                    "device_name": "OWNER-PC",
                    "events": [
                        {"event_id": "md-4", "timestamp": now - 30, "model_name": "gemini-4-neon", "input_tokens": 3_333_333}
                    ],
                }
            )
            self.assertEqual(rep_pc["assigned_user_id"], "owner")

            dash = self.store.build_dashboard(now=now)
            by_u = {m["user_id"]: m for m in dash["members"]}
            self.assertNotIn("owner_alt", by_u)
            self.assertNotIn("OWNER_ALT", by_u)
            # owner 合并了 laptop($30) + pc($15 + $10) ≈ $55，且仅收 1 份固定坑位费（owner/alice/bob 3人平分 90 = 30）
            self.assertAlmostEqual(by_u["owner"]["api_usd"], 55.0, delta=0.05)
            self.assertAlmostEqual(by_u["owner"]["fixed_seat_fee"], 30.0, places=2)
            self.assertAlmostEqual(by_u["owner"]["five_hour_share_pct"], 55.0, delta=0.2)
            self.assertEqual(by_u["owner"]["device_count"], 2)
            self.assertEqual({d["device_id"] for d in by_u["owner"]["devices"]}, {"dev-laptop-1", "dev-pc-1"})

            # 设备列表仍然保持独立分开，且唯一 ID 均为 owner
            dev_map = {d["device_id"]: d for d in dash["devices"]}
            self.assertEqual(dev_map["dev-laptop-1"]["user_id"], "owner")
            self.assertEqual(dev_map["dev-laptop-1"]["display_name"], "Owner")
            self.assertAlmostEqual(dev_map["dev-laptop-1"]["month_api_usd"], 30.0, places=2)
            self.assertEqual(dev_map["dev-pc-1"]["user_id"], "owner")
            self.assertEqual(dev_map["dev-pc-1"]["display_name"], "Owner")
            self.assertAlmostEqual(dev_map["dev-pc-1"]["month_api_usd"], 25.0, delta=0.05)

            # 3) 测试将设备划归到另一名成员、再划回新成员，以及客户端自动同步本地 user_id
            req_bind = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/device/bind",
                data=json.dumps({"device_id": "dev-bob-1", "user_id": "alice"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Admin-Password": "adm-secret-456"},
                method="POST",
            )
            with urllib.request.urlopen(req_bind, timeout=5) as resp_b:
                self.assertEqual(resp_b.status, 200)
            dash_b = self.store.build_dashboard(now=now)
            by_u_b = {m["user_id"]: m for m in dash_b["members"]}
            self.assertNotIn("bob", by_u_b)
            self.assertEqual(by_u_b["alice"]["device_count"], 2)

            # 模拟设备客户端以旧 user_id="OWNER_ALT" 同步，应自动把本地 client_config.json 对齐为服务端分配的 owner
            cli_cfg = self.root / "align_cli.json"
            empty_ag = self.root / "empty_ag"
            empty_ag.mkdir(exist_ok=True)
            cli_cfg.write_text(
                json.dumps({"server_url": f"http://127.0.0.1:{port}", "group_token": "grp-secret-123", "user_id": "OWNER_ALT", "device_name": "OWNER-PC", "antigravity_dir": str(empty_ag)}),
                encoding="utf-8",
            )
            cli_st = self.root / "align_state.json"
            cli_st.write_text(json.dumps({"device_id": "dev-pc-1", "files": {}, "pending_events": []}), encoding="utf-8")
            cli = client_agent.QuotaClient(config_path=cli_cfg, state_path=cli_st)
            sres = cli.sync_once(respect_debounce=False, send_heartbeat=True)
            self.assertTrue(sres["ok"])
            self.assertEqual(sres["user_id"], "owner")
            self.assertEqual(json.loads(cli_cfg.read_text(encoding="utf-8"))["user_id"], "owner")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_idle_unreported_quota_drop_and_legacy_client_compat(self):
        """回归测试：无人上报却掉额度预警（含未接入设备成员点名）、单锚点漏报检测、旧版客户端兼容上传与磁盘防重复升级。"""
        cfg = self.store.load_config()
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"]["pro_baseline_5h_usd"] = 100.0
        cfg["quota_pool"]["missing_report_drop_threshold_pct"] = 15.0
        cfg["members"] = [
            {"user_id": "owner", "display_name": "车长", "exempt_fixed_seat": False},
            {"user_id": "alice", "display_name": "Alice", "exempt_fixed_seat": False},
        ]
        self.store.save_config(cfg)

        t0 = 1766500000
        # 1) 旧版 v1.4.0 客户端（owner）仅上报心跳未产生新消耗，alice 未接入任何设备
        legacy_resp = self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-legacy-140",
                "device_name": "LegacyPC",
                "client_version": "1.4.0",
                "events": [],
            }
        )
        self.assertTrue(legacy_resp["ok"])

        # 无人上报消耗 ($0.00)，但校准发现 5h 额度已掉到 85%（掉了 15%）
        self.store.record_quota_calibration(pct_5h=85.0, reporter="owner", ts=t0)
        dash_idle_drop = self.store.build_dashboard(now=t0 + 60)
        codes = {a["code"] for a in dash_idle_drop["alerts"]}
        self.assertIn("missing_report_5h", codes)
        self.assertIn("unconnected_members_suspect", codes)
        self.assertTrue(dash_idle_drop["monitoring"]["has_missing_report"])
        self.assertEqual(dash_idle_drop["monitoring"]["missing_report_5h"]["reason"], "idle_drop")
        self.assertEqual([m["user_id"] for m in dash_idle_drop["monitoring"]["unconnected_members"]], ["alice"])
        # 旧版 v1.4.0 设备仍正常出现在看板并标记待在线升级
        dev_leg = {d["device_id"]: d for d in dash_idle_drop["devices"]}["dev-legacy-140"]
        self.assertTrue(dev_leg["outdated"])

        # 2) 旧版客户端正常上传消费事件 ($5 = 5%)，但单个校准点显示剩余 70%（消耗 30%，漏报 25%）
        rep_ev = self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-legacy-140",
                "client_version": "1.4.0",
                "events": [
                    {
                        "event_id": "leg-1",
                        "timestamp": t0 + 120,
                        "model_name": "gemini-4-neon",
                        "input_tokens": 1_666_667,
                    }
                ],
            }
        )
        self.assertEqual(rep_ev["inserted"], 1)
        self.store.record_quota_calibration(pct_5h=70.0, reporter="owner", ts=t0 + 180)
        dash_cycle = self.store.build_dashboard(now=t0 + 200)
        self.assertEqual(dash_cycle["monitoring"]["missing_report_5h"]["reason"], "cycle_anchor")
        self.assertAlmostEqual(dash_cycle["monitoring"]["missing_report_5h"]["unreported_pct"], 25.0, delta=0.5)

        # 3) 验证磁盘版本号已升至最新时 apply_plugin_bundle_update 不重复下载
        pdir = self.root / "disk_plugin"
        pdir.mkdir(exist_ok=True)
        (pdir / "plugin.json").write_text(json.dumps({"version": "9.9.9"}), encoding="utf-8")
        cli_cfg = self.root / "cli_up.json"
        cli_cfg.write_text(json.dumps({"server_url": "http://127.0.0.1:1", "group_token": "grp-secret-123"}), encoding="utf-8")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            rel_dir = self.root / "rel_disk_check"
            rel_dir.mkdir(exist_ok=True)
            self.store.release_dir = rel_dir
            (rel_dir / "bundle.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            (rel_dir / "manifest.json").write_text(json.dumps({"version": "9.9.9", "sha256": "abc"}), encoding="utf-8")

            cli_cfg.write_text(json.dumps({"server_url": f"http://127.0.0.1:{port}", "group_token": "grp-secret-123"}), encoding="utf-8")
            cli = client_agent.QuotaClient(config_path=cli_cfg, state_path=self.root / "cli_up_state.json")
            res = cli.apply_plugin_bundle_update(pdir, force=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["updated"])
            self.assertTrue(res.get("already_on_disk"))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_save_config_member_uid_rename_migrates_to_single_id(self):
        """回归测试：在管理配置中修改已有成员 user_id 时直接全库迁移到唯一新 ID，不留别名、不拆出未登记人头。"""
        now = int(time.time())
        cfg = self.store.load_config()
        cfg["members"] = [
            {"user_id": "owner", "display_name": "Owner", "exempt_fixed_seat": False},
            {"user_id": "bob", "display_name": "Bob", "exempt_fixed_seat": False},
        ]
        self.store.save_config(cfg)

        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-l1",
                "device_name": "OWNER-LAPTOP",
                "events": [{"event_id": "rn-1", "timestamp": now, "model_name": "gemini-4-neon", "input_tokens": 1_000_000}],
            }
        )
        self.store.ingest_report(
            {"user_id": "OWNER_ALT", "device_id": "dev-p1", "device_name": "OWNER-PC", "events": []}
        )
        self.store.bind_device("dev-p1", "owner")
        self.store.ingest_report(
            {"user_id": "bob", "device_id": "dev-z1", "device_name": "BOB-DESKTOP", "events": []}
        )

        # 模拟管理员在配置中将 owner 改为 admin_main、将 bob 改为 bob_new
        new_cfg = self.store.load_config()
        new_cfg["members"] = [
            {"user_id": "admin_main", "display_name": "Owner", "exempt_fixed_seat": False},
            {"user_id": "bob_new", "display_name": "Bob", "exempt_fixed_seat": False},
        ]
        saved = self.store.save_config(new_cfg)
        self.assertNotIn("aliases", saved["members"][0])
        self.assertEqual(saved["colab_buyout"]["owner_user_id"], "admin_main")

        dash = self.store.build_dashboard(now=now + 10)
        self.assertEqual([m["user_id"] for m in dash["members"]], ["admin_main", "bob_new"])
        by_m = {m["user_id"]: m for m in dash["members"]}
        self.assertEqual(by_m["admin_main"]["device_count"], 2)
        self.assertEqual(by_m["admin_main"]["calls"], 1)
        self.assertEqual(by_m["bob_new"]["device_count"], 1)
        self.assertFalse(any(m["unlisted"] for m in dash["members"]))
        self.assertEqual({d["user_id"] for d in dash["devices"]}, {"admin_main", "bob_new"})

    def test_new_member_auto_visible_in_admin_config_and_delete_clean(self):
        """回归测试：新朋友（如 charlie）接入后在管理配置成员名单立即可见，且管理员删除成员不会回弹。"""
        now = int(time.time())
        self.store.ingest_report(
            {
                "user_id": "charlie",
                "device_id": "dev-charlie-1",
                "device_name": "desktop-sandbox",
                "events": [
                    {"event_id": "uf-1", "timestamp": now, "model_name": "gemini-4-neon", "input_tokens": 500_000}
                ],
            }
        )
        adm_cfg = self.store.get_admin_config()
        adm_uids = [m["user_id"] for m in adm_cfg["members"]]
        self.assertIn("charlie", adm_uids)
        dash = self.store.build_dashboard(now=now + 10)
        by_m = {m["user_id"]: m for m in dash["members"]}
        self.assertFalse(by_m["charlie"]["unlisted"])

        # 管理员在配置里删除 charlie 后，再打开管理配置不应回弹
        adm_cfg["members"] = [m for m in adm_cfg["members"] if m["user_id"] != "charlie"]
        self.store.save_config(adm_cfg)
        adm_cfg2 = self.store.get_admin_config()
        self.assertNotIn("charlie", [m["user_id"] for m in adm_cfg2["members"]])

    def test_mgy_gemini_quota_auto_sync_debounce_and_reset(self):
        """验证本机 mgy 仅同步 Gemini 桶、跳过 is_stale、防抖及自然回满自动调用 reset_quota。"""
        from http.server import BaseHTTPRequestHandler

        plugin_dir = POOL_DIR / "plugin"
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        import mcp_server  # noqa: E402

        mgy_state = {
            "payload": {
                "current_account": {
                    "email": "test@example.com",
                    "claude_5h": {"remaining_percent": 10.0, "reset_time": "2026-12-10T05:00:00Z"},
                    "claude_weekly": {"remaining_percent": 12.0, "reset_time": "2026-12-12T05:00:00Z"},
                    "gemini_5h": {"remaining_percent": 84.2, "reset_time": "2026-12-10T07:05:07Z"},
                    "gemini_weekly": {"remaining_percent": 99.0, "reset_time": "", "is_stale": True},
                },
                "source": "live",
            }
        }

        class MockMgyHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v1/cockpit/quotas":
                    raw = json.dumps(mgy_state["payload"]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, fmt, *args):
                return

        pool_httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        mgy_httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockMgyHandler)
        threading.Thread(target=pool_httpd.serve_forever, daemon=True).start()
        threading.Thread(target=mgy_httpd.serve_forever, daemon=True).start()

        try:
            pool_port = pool_httpd.server_address[1]
            mgy_port = mgy_httpd.server_address[1]
            data_dir = self.root / "qa_data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = data_dir / "client_config.json"
            state_path = data_dir / "state.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "server_url": f"http://127.0.0.1:{pool_port}",
                        "group_token": "grp-secret-123",
                        "user_id": "owner",
                        "device_name": "MainCalibrator",
                        "quota_auto_sync": {
                            "enabled": True,
                            "mgy_url": f"http://127.0.0.1:{mgy_port}",
                            "min_interval_sec": 180,
                            "min_delta_pct": 1.0,
                            "auto_reset_on_new_cycle": True,
                        },
                    }
                ),
                encoding="utf-8",
            )

            cli = client_agent.QuotaClient(config_path=cfg_path, state_path=state_path)
            # 1) 首次同步：仅 Gemini 5h=84.2 生效（Claude 10%/12% 忽略，is_stale 周桶跳过）
            r1 = cli.sync_official_quota(force=False)
            self.assertEqual(r1["action"], "calibrate")
            self.assertEqual(r1["calibrated"], {"5h": 84.2})
            dash1 = self.store.build_dashboard()
            self.assertAlmostEqual(dash1["quota"]["five_hour"]["remaining_pct"], 84.2, places=1)
            self.assertIsNone(dash1["activity"]["last_reset"])

            # 2) 同数值再同步：冷却 & 死区防抖生效，不重复提交
            r2 = cli.sync_official_quota(force=False)
            self.assertEqual(r2["action"], "noop")

            # 3) Gemini 5h 自然回满到 100% 且进入新周期，同时周桶恢复 live=41.2%
            mgy_state["payload"]["current_account"]["gemini_5h"] = {
                "remaining_percent": 100.0,
                "reset_time": "",
            }
            mgy_state["payload"]["current_account"]["gemini_weekly"] = {
                "remaining_percent": 41.2,
                "reset_time": "2026-12-13T09:19:46Z",
            }
            r3 = cli.sync_official_quota(force=False)
            self.assertEqual(r3["action"], "reset:5h+calibrate")
            self.assertEqual(r3["reset_windows"], ["5h"])
            self.assertEqual(r3["calibrated"], {"weekly": 41.2})

            dash2 = self.store.build_dashboard()
            self.assertIsNotNone(dash2["activity"]["last_reset"])
            self.assertIn("5h", dash2["activity"]["last_reset"]["windows"])
            self.assertAlmostEqual(dash2["quota"]["weekly"]["remaining_pct"], 41.2, places=1)

            # 4) 同周期再次拉取不得重复触发 reset
            r4 = cli.sync_official_quota(force=False)
            self.assertEqual(r4["action"], "noop")

            # 5) 验证 MCP 工具与可选 title_translator 兼容
            srv = mcp_server.QuotaPoolMCPServer(data_dir=data_dir, start_bg_sync=False)
            res_now = srv.handle_rpc(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "pool_auto_sync_quota_now", "arguments": {}}}
            )
            self.assertFalse(res_now["result"]["isError"])
            sc = res_now["result"]["structuredContent"]
            self.assertTrue(sc["local"]["quota_auto_sync"]["enabled"])
            self.assertTrue(sc["local"]["quota_auto_sync"]["mgy_reachable"])
            self.assertIn("title_translate", sc)
        finally:
            pool_httpd.shutdown()
            pool_httpd.server_close()
            mgy_httpd.shutdown()
            mgy_httpd.server_close()

    def test_db_cursor_self_heals_after_transcript_fallback_and_title_defaults(self):
        """回归测试：db 游标被 transcript_fallback 虚高序号污染后自动自愈，且 title_translator 默认关闭不含明文 Key。"""
        plugin_dir = POOL_DIR / "plugin"
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        import title_translator  # noqa: E402

        self.assertIn("title_translator.py", client_agent.ALLOWED_BUNDLE_FILES)

        app_dir = self.root / "agy_cursor_test"
        conv_dir = app_dir / "conversations"
        brain_dir = app_dir / "brain" / "conv-heal-1" / ".system_generated" / "logs"
        conv_dir.mkdir(parents=True, exist_ok=True)
        brain_dir.mkdir(parents=True, exist_ok=True)

        db_path = conv_dir / "conv-heal-1.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
            conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
            now_ts = int(time.time())
            step_meta = _build_step_meta(now_ts)
            for idx in range(3):
                conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (idx, step_meta))
                gen_blob = _build_gen_metadata(1000 + idx, 500, 100, 10, "gemini-4-hydrogen", enum_id=1525, step_idx=idx)
                conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (idx, gen_blob))
            conn.commit()
        finally:
            conn.close()

        cfg_path = self.root / "heal_client_config.json"
        state_path = self.root / "heal_state.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "server_url": "http://127.0.0.1:1",
                    "group_token": "grp-secret-123",
                    "user_id": "owner",
                    "device_name": "TestPC",
                    "antigravity_dir": str(app_dir),
                }
            ),
            encoding="utf-8",
        )
        # 模拟曾被 transcript_fallback 推高到 76 的虚高游标
        state_path.write_text(
            json.dumps(
                {
                    "device_id": "dev-heal123",
                    "files": {
                        "app:conv-heal-1": {
                            "max_turn_index": 76,
                            "sig": "stale-sig",
                            "parser_mode": "db",
                        }
                    },
                    "pending_events": [],
                }
            ),
            encoding="utf-8",
        )

        cli = client_agent.QuotaClient(config_path=cfg_path, state_path=state_path)
        evs, pmode, _warn, _scanned = cli._collect_new_events(respect_debounce=False)
        self.assertEqual(pmode, "db")
        self.assertEqual(len(evs), 3)
        self.assertEqual(cli.state["files"]["app:conv-heal-1"]["max_turn_index"], 2)
        self.assertEqual(cli.state["files"]["app:conv-heal-1"]["max_turn_by_mode"]["db"], 2)

        # 验证 title_translator 默认配置（默认关闭且不含内置 Key，用户填入后可正常开启与持久化）
        tcfg_default = title_translator.load_title_config(cfg_path)
        self.assertFalse(tcfg_default["enabled"])
        self.assertEqual(tcfg_default["api_key"], "")

        title_translator.save_title_config([cfg_path], {"enabled": True, "api_key": "sk-test-user-key"})
        tcfg_on = title_translator.load_title_config(cfg_path)
        self.assertTrue(tcfg_on["enabled"])
        self.assertEqual(tcfg_on["api_key"], "sk-test-user-key")

        title_translator.save_title_config([cfg_path], {"enabled": False})
        tcfg_off = title_translator.load_title_config(cfg_path)
        self.assertFalse(tcfg_off["enabled"])
        self.assertEqual(tcfg_off["api_key"], "sk-test-user-key")

    def test_burn_rate_prediction_and_theme_pill_bundle(self):
        """验证活跃周期的燃烧速率、耗尽预测与 theme_quota_pill.js 整包白名单。"""
        self.assertIn("theme_quota_pill.js", client_agent.ALLOWED_BUNDLE_FILES)

        now = int(time.time())
        # 构造过去 30 分钟内消耗约 $6.0（5h 容量 $30.0 -> 20% -> 40%/h，剩余 80% 预计可用 2.0h < 4.5h 必将耗尽）
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-burn-1",
                "device_name": "BurnPC",
                "events": [
                    {
                        "event_id": "burn-test-1",
                        "timestamp": now - 1800,
                        "model_name": "gemini-4-neon",
                        "model_enum": 1532,
                        "input_tokens": 1_000_000,
                        "cached_tokens": 0,
                        "thinking_tokens": 0,
                        "output_tokens": 200_000,
                        "parser_mode": "db",
                    }
                ],
            }
        )
        dash = self.store.build_dashboard(now=now)
        fh = dash["quota"]["five_hour"]
        self.assertTrue(fh["cycle_active"])
        br = fh.get("burn_rate")
        self.assertIsNotNone(br)
        self.assertGreater(br["pct_per_hour"], 20.0)
        self.assertIsNotNone(br["runway_hours"])
        self.assertTrue(br["will_exhaust_before_reset"])


if __name__ == "__main__":
    unittest.main()
