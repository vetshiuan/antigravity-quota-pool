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
import unittest.mock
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
        cfg["currency"] = "USD"
        cfg["fee_currency"] = ""
        cfg["billing_mode"] = "ratio"
        cfg["billing_start_ts"] = 0
        cfg["monthly_bill_amount"] = 200.0
        cfg["exchange_rate_cny"] = 7.2
        cfg["colab_buyout"] = {"owner_user_id": "owner", "mode": "percent", "percent": 22.5, "fixed_amount": 0.0}
        cfg["cloud_credit_claims"] = []
        cfg["fixed_seat_pool_ratio"] = 0.30
        cfg["floating_pool_ratio"] = 0.70
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"]["tier_name"] = "AI Pro 1x"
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

        # Gemini without "4" suffix + Helium by name and enum_id 1556
        r_neon_new = server.resolve_model_pricing("Gemini Neon (High)", 0, cfg)
        self.assertFalse(r_neon_new["is_fallback"])
        self.assertEqual(r_neon_new["key"], "gemini-4-neon")
        self.assertAlmostEqual(server.compute_event_usd(1_000_000, 0, 0, r_neon_new), 3.0, places=6)

        r_helium = server.resolve_model_pricing("Gemini Helium (High)", 0, cfg)
        self.assertFalse(r_helium["is_fallback"])
        self.assertEqual(r_helium["key"], "gemini-4-helium")
        self.assertAlmostEqual(server.compute_event_usd(1_000_000, 1_000_000, 1_000_000, r_helium), 9.075, places=6)

        r_helium_enum = server.resolve_model_pricing("", 1556, cfg)
        self.assertFalse(r_helium_enum["is_fallback"])
        self.assertEqual(r_helium_enum["key"], "gemini-4-helium")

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
        cfg["floating_unit_price_cap"] = 0.0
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

    def test_weekly_official_reset_anchor_and_last_weekly_reset_activity(self):
        """回归测试：官方 reset_at_ts 精确对齐周额度重置时间，且 last_weekly_reset 仅在周额度重置时更新。"""
        import datetime as dt

        now = int(time.time())
        official_end = now + 2 * 86400 + 20 * 3600
        official_start = official_end - 7 * 86400

        # 在官方 7 天周期内的第 2 天（official_start + 86400）写入约 $100 消费（对应剩余 50%）
        cfg = self.store.load_config()
        cfg["quota_pool"]["tier_multiplier"] = 1.0
        cfg["quota_pool"]["pro_baseline_weekly_usd"] = 200.0
        self.store.save_config(cfg)

        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d-wk-1",
                "events": [
                    {
                        "event_id": "wk-off-1",
                        "timestamp": official_start + 86400,
                        "model_name": "gemini-4-neon",
                        "input_tokens": 33_333_333,
                    }
                ],
            }
        )
        # 在官方周期之前 10 天放一笔旧事件（模拟旧周期滚动干扰）
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d-wk-1",
                "events": [
                    {
                        "event_id": "wk-old-1",
                        "timestamp": now - 7 * 86400 + 60,
                        "model_name": "gemini-4-neon",
                        "input_tokens": 1_000_000,
                    }
                ],
            }
        )

        # 仅重置 5h 时，last_weekly_reset 必须为 None
        self.store.reset_quota_window(window="5h", confirm_text="确认", reporter="owner", ts=now - 300)
        d0 = self.store.build_dashboard(now=now)
        self.assertIsNotNone(d0["activity"]["last_reset"])
        self.assertIsNone(d0["activity"]["last_weekly_reset"])

        # 提交官方周额度校准（携带 ISO 格式 reset_at_weekly）
        iso_end = dt.datetime.fromtimestamp(official_end, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.store.record_quota_calibration(
            pct_weekly=50.0,
            reporter="owner",
            ts=now - 10,
            reset_at_weekly=iso_end,
        )
        d1 = self.store.build_dashboard(now=now)
        wk = d1["quota"]["weekly"]
        self.assertTrue(wk["cycle_active"])
        self.assertEqual(wk["cycle_end_ts"], official_end)
        self.assertAlmostEqual(wk["refresh_in_sec"], 2 * 86400 + 20 * 3600, delta=5)
        self.assertIsNone(wk["missing_report"])

        # 官方重置时间点到达后自动回到满血待机
        d_after = self.store.build_dashboard(now=official_end + 10)
        self.assertEqual(d_after["quota"]["weekly"]["mode"], "idle_full")
        self.assertEqual(d_after["quota"]["weekly"]["remaining_pct"], 100.0)

        # 执行周额度重置后，即便之后又执行一次 5h 重置，last_weekly_reset 仍保留周重置记录
        self.store.reset_quota_window(window="weekly", confirm_text="确认", reporter="owner", ts=now + 10)
        self.store.reset_quota_window(window="5h", confirm_text="确认", reporter="owner", ts=now + 20)
        d2 = self.store.build_dashboard(now=now + 30)
        self.assertIn("5h", d2["activity"]["last_reset"]["windows"])
        self.assertNotIn("weekly", d2["activity"]["last_reset"]["windows"])
        self.assertIsNotNone(d2["activity"]["last_weekly_reset"])
        self.assertIn("weekly", d2["activity"]["last_weekly_reset"]["windows"])

    def test_title_translator_daemon_discovery_and_batch_error_message(self):
        """回归测试：无环境变量时从 daemon/hub_*.json 自动发现 LS，且批量失败绝不返回未知错误。"""
        import os
        from http.server import BaseHTTPRequestHandler

        plugin_dir = POOL_DIR / "plugin"
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        import mcp_server  # noqa: E402
        import title_translator  # noqa: E402

        class MockLSHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.headers.get("x-antigravity-csrf-token") != "tok-daemon-ok":
                    self.send_response(403)
                    self.end_headers()
                    return
                if self.path.endswith("/ListConversations"):
                    body = json.dumps(
                        {
                            "conversations": [
                                {"id": "c-en-1", "annotations": {"title": "Fix Batch Bug"}, "state": {"summary": "Fix"}}
                            ]
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        ls_httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockLSHandler)
        threading.Thread(target=ls_httpd.serve_forever, daemon=True).start()
        old_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        old_tok = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        title_translator._LS_CRED_CACHE.update({"addr": "", "token": "", "ts": 0.0})
        try:
            ls_port = ls_httpd.server_address[1]
            app_dir = self.root / "ag_ls_app"
            daemon_dir = app_dir / "daemon"
            data_dir = app_dir / "plugin_data" / "ag-quota-pool"
            daemon_dir.mkdir(parents=True, exist_ok=True)
            data_dir.mkdir(parents=True, exist_ok=True)

            # 写入无效 PID 旧文件与当前进程存活文件，验证优先命中存活文件
            (daemon_dir / "hub_1.json").write_text(
                json.dumps({"pid": 99999999, "httpPort": 1, "csrfToken": "bad"}), encoding="utf-8"
            )
            (daemon_dir / f"hub_{ls_port}.json").write_text(
                json.dumps({"pid": os.getpid(), "httpPort": ls_port, "csrfToken": "tok-daemon-ok"}),
                encoding="utf-8",
            )

            addr, tok = title_translator.resolve_ls_credentials(app_data_dir=app_dir)
            self.assertEqual(addr, f"127.0.0.1:{ls_port}")
            self.assertEqual(tok, "tok-daemon-ok")

            # 未配置 API Key 时调用 MCP pool_title_translate_batch 必须返回明确的 title_batch_result.error
            cfg_p = data_dir / "client_config.json"
            cfg_p.write_text(
                json.dumps({"server_url": "http://127.0.0.1:1", "group_token": "g", "user_id": "u"}),
                encoding="utf-8",
            )
            srv = mcp_server.QuotaPoolMCPServer(data_dir=data_dir, start_bg_sync=False)
            rpc_res = srv.handle_rpc(
                {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "pool_title_translate_batch", "arguments": {}}}
            )
            sc = rpc_res["result"]["structuredContent"]
            self.assertIn("title_batch_result", sc)
            self.assertFalse(sc["title_batch_result"]["ok"])
            self.assertIn("API Key", sc["title_batch_result"]["error"])

            # 配置无效 api_base 时全条失败也必须携带具体 error 字段
            title_translator.save_title_config(
                [cfg_p],
                {"enabled": True, "api_key": "sk-test", "api_base": "http://127.0.0.1:1/v1"},
            )
            br = title_translator.translate_batch(
                config_path=cfg_p,
                state_path=data_dir / "title_state.json",
                app_data_dir=app_dir,
            )
            self.assertFalse(br["ok"])
            self.assertEqual(br["error_count"], 1)
            self.assertTrue(br.get("error"))
        finally:
            if old_addr is not None:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = old_addr
            if old_tok is not None:
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = old_tok
            title_translator._LS_CRED_CACHE.update({"addr": "", "token": "", "ts": 0.0})
            ls_httpd.shutdown()
            ls_httpd.server_close()

    def test_account_email_allowlist_filtering_and_server_push(self):
        """回归测试：按登录邮箱白名单过滤上报、非拼车游标静默推进不补传、未知状态暂缓、mgy 水位校准同步隔离及服务端下发。"""
        import os
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        # 1. 匹配规则单元测试
        self.assertTrue(client_agent.email_matches_allowlist("any@example.com", []))
        self.assertTrue(client_agent.email_matches_allowlist("Owner.Demo@example.com", ["owner.demo@example.com"]))
        self.assertTrue(client_agent.email_matches_allowlist("100011234@example.org", ["owner.demo@example.com", "10001*@example.org"]))
        self.assertFalse(client_agent.email_matches_allowlist("personal@example.com", ["owner.demo@example.com", "10001*@example.org"]))
        self.assertFalse(client_agent.email_matches_allowlist("", ["owner.demo@example.com"]))

        # 2. 服务端配置白名单并启动 HTTP 服务
        cfg = self.store.load_config()
        cfg["quota_pool"]["allowed_account_emails"] = ["owner.demo@example.com", "10001*@example.org"]
        self.store.save_config(cfg)

        handler_cls = server.make_handler(self.store)
        pool_httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        threading.Thread(target=pool_httpd.serve_forever, daemon=True).start()
        pool_port = pool_httpd.server_address[1]

        state_box = {"ls_email": "personal@example.com", "ls_down": False, "mgy_email": "personal@example.com", "mgy_down": False}

        class MockLSAuthHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length) if length > 0 else b""
                if state_box["ls_down"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path.endswith("/GetUserStatus"):
                    body = json.dumps({"userStatus": {"email": state_box["ls_email"]}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        class MockMgyAuthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if state_box["mgy_down"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/api/v1/cockpit/quotas":
                    body = json.dumps(
                        {
                            "source": "cockpit",
                            "current_account": {
                                "email": state_box["mgy_email"],
                                "gemini_5h": {"remaining_percent": 77.0, "reset_time": "", "is_stale": False},
                                "gemini_weekly": {"remaining_percent": 88.0, "reset_time": "", "is_stale": False},
                            },
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        ls_httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockLSAuthHandler)
        mgy_httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockMgyAuthHandler)
        threading.Thread(target=ls_httpd.serve_forever, daemon=True).start()
        threading.Thread(target=mgy_httpd.serve_forever, daemon=True).start()

        old_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        old_tok = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)

        def write_conv_db(db_p: pathlib.Path, turns: int, base_ts: int):
            db_p.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(db_p))
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
            con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
            for i in range(turns):
                con.execute("INSERT INTO steps VALUES (?, ?)", (i + 1, _build_step_meta(base_ts + i * 10)))
                con.execute(
                    "INSERT INTO gen_metadata VALUES (?, ?)",
                    (i, _build_gen_metadata(1000, 5000, 500, 100, "gemini-4-neon", "Gemini 4 Neon", 1532, i + 1)),
                )
            con.commit()
            con.close()

        try:
            ls_port = ls_httpd.server_address[1]
            mgy_port = mgy_httpd.server_address[1]
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{ls_port}"
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "tok-test"

            ag_dir = self.root / "ag_email_filter"
            (ag_dir / "conversations").mkdir(parents=True, exist_ok=True)
            ccfg_p = self.root / "email_client_cfg.json"
            cstate_p = self.root / "email_client_state.json"
            ccfg_p.write_text(
                json.dumps(
                    {
                        "server_url": f"http://127.0.0.1:{pool_port}",
                        "group_token": cfg["group_token"],
                        "user_id": "owner",
                        "device_name": "mac-test",
                        "antigravity_dir": str(ag_dir),
                        "quota_auto_sync": {"enabled": True, "mgy_url": f"http://127.0.0.1:{mgy_port}"},
                    }
                ),
                encoding="utf-8",
            )
            cli = client_agent.QuotaClient(config_path=ccfg_p, state_path=cstate_p)

            # 首次心跳从服务端自动同步 allowed_account_emails
            r0 = cli.sync_once(send_heartbeat=True)
            self.assertTrue(r0["ok"])
            self.assertEqual(cli.get_allowed_account_emails(), ["owner.demo@example.com", "10001*@example.org"])

            # A. 当前登录非拼车账号 personal@example.com -> 产生 2 轮对话，应静默推进游标但不上传
            write_conv_db(ag_dir / "conversations" / "conv-other.db", 2, int(time.time()) - 60)
            r1 = cli.sync_once(send_heartbeat=True)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["new_events"], 0)
            self.assertEqual(r1["inserted"], 0)
            self.assertEqual(r1["account_filter"]["decision"], "skip_other")
            self.assertEqual(r1["account_filter"]["skipped_turns_total"], 2)

            # 非拼车账号下 mgy 水位自动校准必须跳过，不污染共享池
            qskip = cli.sync_official_quota(force=True)
            self.assertTrue(qskip["ok"])
            self.assertEqual(qskip["skipped"], "account_mismatch")

            # B. 切回拼车账号 owner.demo@example.com -> 之前的非拼车对话绝不补传，新对话正常上报
            state_box["ls_email"] = "owner.demo@example.com"
            state_box["mgy_email"] = "owner.demo@example.com"
            r2 = cli.sync_once(send_heartbeat=True)
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["inserted"], 0)

            write_conv_db(ag_dir / "conversations" / "conv-pool.db", 1, int(time.time()) - 10)
            r3 = cli.sync_once(send_heartbeat=True)
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["inserted"], 1)
            self.assertEqual(r3["account_filter"]["decision"], "allow")

            qok = cli.sync_official_quota(force=True)
            self.assertTrue(qok["ok"])
            self.assertEqual(qok["action"], "calibrate")

            # C. LS 与 mgy 同时不可达 -> fail-closed 暂缓，既不上传也不推进游标；恢复拼车账号后补传
            state_box["ls_down"] = True
            state_box["mgy_down"] = True
            write_conv_db(ag_dir / "conversations" / "conv-deferred.db", 1, int(time.time()) - 5)
            r4 = cli.sync_once(send_heartbeat=False)
            self.assertTrue(r4["ok"])
            self.assertEqual(r4["new_events"], 0)
            self.assertEqual(cli.state["account_filter"]["decision"], "defer_unknown")

            state_box["ls_down"] = False
            state_box["ls_email"] = "100019999@example.org"
            r5 = cli.sync_once(send_heartbeat=True)
            self.assertTrue(r5["ok"])
            self.assertEqual(r5["inserted"], 1)
            self.assertEqual(r5["account_filter"]["decision"], "allow")

            # 核对服务端总计只有 2 条拼车事件（按邮箱唯一 ID 分别归属 owner.demo@example.com 与 100019999@example.org 各 1 条）
            dash = cli.fetch_dashboard()
            self.assertEqual(dash["quota"]["allowed_account_emails"], ["owner.demo@example.com", "10001*@example.org"])
            self.assertEqual(dash["billing"]["total_calls"], 2)
            by_uid = {m["user_id"]: m for m in dash["members"]}
            self.assertEqual(by_uid["owner.demo@example.com"]["calls"], 1)
            self.assertEqual(by_uid["100019999@example.org"]["calls"], 1)
        finally:
            if old_addr is not None:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = old_addr
            else:
                os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            if old_tok is not None:
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = old_tok
            else:
                os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
            pool_httpd.shutdown()
            pool_httpd.server_close()
            ls_httpd.shutdown()
            ls_httpd.server_close()
            mgy_httpd.shutdown()
            mgy_httpd.server_close()

    def test_shared_title_translate_proxy_and_key_redaction(self):
        """回归测试：服务端共享免费标题翻译代理、管理接口脱敏不泄密、留空保存不丢 Key、本地免填 Key 自动回退服务端。"""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        pdir = str(pathlib.Path(__file__).resolve().parent / "plugin")
        if pdir not in sys.path:
            sys.path.insert(0, pdir)
        import title_translator

        captured = {"auth": "", "model": ""}

        class MockSiliconFlowHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                captured["auth"] = self.headers.get("Authorization") or ""
                captured["model"] = body.get("model") or ""
                if self.path.endswith("/chat/completions"):
                    resp = {"choices": [{"message": {"content": "修复共享标题翻译密钥"}}]}
                    b = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        sf_httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockSiliconFlowHandler)
        threading.Thread(target=sf_httpd.serve_forever, daemon=True).start()
        sf_port = sf_httpd.server_address[1]

        pool_httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        threading.Thread(target=pool_httpd.serve_forever, daemon=True).start()
        pool_port = pool_httpd.server_address[1]

        try:
            cfg = self.store.load_config()
            cfg["shared_title_translate"] = {
                "enabled": True,
                "provider": "siliconflow",
                "api_base": f"http://127.0.0.1:{sf_port}/v1",
                "api_key": "pk-test-shared-key-9999",
                "model": "deepseek-ai/DeepSeek-V3.2",
            }
            self.store.save_config(cfg)

            # 1. 管理配置必须脱敏且不返回明文 Key；再次留空保存必须保留原 Key
            adm = self.store.get_admin_config()
            self.assertEqual(adm["shared_title_translate"]["api_key"], "")
            self.assertTrue(adm["shared_title_translate"]["has_api_key"])
            self.assertIn("pk-tes", adm["shared_title_translate"]["api_key_masked"])
            self.store.save_config({"shared_title_translate": {"enabled": True, "api_key": "", "api_base": f"http://127.0.0.1:{sf_port}/v1", "model": "deepseek-ai/DeepSeek-V3.2"}})
            self.assertEqual(self.store.load_config()["shared_title_translate"]["api_key"], "pk-test-shared-key-9999")

            # 2. 本地未填 api_key 时，load_title_config + translate_title_with_llm 自动走服务端 /api/title/translate
            ccfg_p = self.root / "shared_tt_client.json"
            ccfg_p.write_text(
                json.dumps(
                    {
                        "server_url": f"http://127.0.0.1:{pool_port}",
                        "group_token": cfg["group_token"],
                        "user_id": "owner",
                        "title_translate": {"enabled": True, "api_key": ""},
                    }
                ),
                encoding="utf-8",
            )
            tcfg = title_translator.load_title_config(ccfg_p)
            self.assertTrue(title_translator.has_translation_backend(tcfg))
            out_title = title_translator.translate_title_with_llm(
                tcfg,
                en_title="Fix Shared Key Title Translation",
                user_prompt="帮我修复一下共享硅基流动 Key 自动翻译标题的问题",
            )
            self.assertEqual(out_title, "修复共享标题翻译密钥")
            self.assertEqual(captured["auth"], "Bearer pk-test-shared-key-9999")
            self.assertEqual(captured["model"], "deepseek-ai/DeepSeek-V3.2")

            # 3. 看板接口应广播 shared_title_translate.available=True 且绝不含明文 Key
            dash = self.store.build_dashboard()
            self.assertTrue(dash["shared_title_translate"]["available"])
            self.assertNotIn("api_key", dash["shared_title_translate"])
        finally:
            pool_httpd.shutdown()
            pool_httpd.server_close()
            sf_httpd.shutdown()
            sf_httpd.server_close()

    def test_hkd_cny_mixed_billing_and_ultra_5x_20x_plan_switch(self):
        """回归测试：799 HKD + CNY 坑位(¥75) + Colab(¥25) 精确核算，以及 5x↔20x (1588 HKD/¥100/¥50) 一键切换。"""
        cfg = self.store.load_config()
        cfg["members"] = [
            {"user_id": "owner", "display_name": "车长", "exempt_fixed_seat": False},
            {"user_id": "member_d", "display_name": "成员D", "exempt_fixed_seat": False},
            {"user_id": "member_a", "display_name": "成员A", "exempt_fixed_seat": False},
            {"user_id": "member_b", "display_name": "成员B", "exempt_fixed_seat": False},
        ]
        cfg["colab_buyout"]["owner_user_id"] = "member_a"
        cfg["exchange_rate_cny"] = 0.92
        self.store.save_config(cfg)

        # 切换到 Ultra 5x：799 HKD × 0.92 = ¥735.08；坑位 ¥75×4=¥300；Colab ¥25；反重力按量池 ¥410.08
        sw5 = self.store.switch_plan_profile("ultra_5x")
        self.assertTrue(sw5["ok"])
        self.assertEqual(sw5["plan_profile"], "ultra_5x")

        now = 1797444000  # 2026-12-17 02:00 +08:00
        # owner 用 $10，member_a 用 $30（比例 1:3），member_d 与 member_b 不用（按量 ¥0）
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d-owner",
                "events": [{"event_id": "m5-1", "timestamp": now, "model_name": "gemini-4-carbon", "input_tokens": 2_500_000}],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "member_a",
                "device_id": "d-mema",
                "events": [{"event_id": "m5-2", "timestamp": now + 10, "model_name": "gemini-4-carbon", "input_tokens": 7_500_000}],
            }
        )
        dash5 = self.store.build_dashboard(month="2026-12", now=now + 60)
        b5 = dash5["billing"]
        self.assertEqual(b5["currency"], "HKD")
        self.assertEqual(b5["fee_currency"], "CNY")
        self.assertAlmostEqual(b5["monthly_bill_amount"], 799.0, places=2)
        self.assertAlmostEqual(b5["monthly_bill_cny"], 735.08, places=2)
        self.assertAlmostEqual(b5["colab_buyout_amount"], 25.0, places=2)
        self.assertAlmostEqual(b5["fixed_seat_pool_amount"], 300.0, places=2)
        self.assertAlmostEqual(b5["floating_pool_amount"], 410.08, places=2)
        self.assertEqual(dash5["quota"]["tier_multiplier"], 5.0)
        self.assertIn("Google AI Ultra 5x", dash5["wechat_bill_text"])
        self.assertNotIn("Ultra 20x", dash5["wechat_bill_text"])

        by5 = {m["user_id"]: m for m in dash5["members"]}
        # v2.0 默认 ¥1.0/$1 封顶：总用 $40 吃掉 ¥40，剩余闲置残差 ¥370.08 由 4 人均摊每人 ¥92.52
        self.assertTrue(b5["floating_cap_triggered"])
        self.assertAlmostEqual(b5["floating_unit_price_cap"], 1.0, places=2)
        self.assertAlmostEqual(by5["member_d"]["total_cny"], 75.0 + 370.08 / 4, places=2)
        self.assertAlmostEqual(by5["member_b"]["total_cny"], 75.0 + 370.08 / 4, places=2)
        self.assertAlmostEqual(by5["owner"]["total_cny"], 75.0 + 10.0 + 370.08 / 4, places=2)
        self.assertAlmostEqual(by5["member_a"]["colab_fee"], 25.0, places=2)
        self.assertAlmostEqual(by5["member_a"]["total_cny"], 25.0 + 75.0 + 30.0 + 370.08 / 4, places=2)
        self.assertAlmostEqual(sum(m["total_cny"] for m in dash5["members"]), 735.08, delta=0.02)

        # 通过 HTTP /api/plan/switch 一键切到 Ultra 20x：1588 HKD × 0.92 = ¥1460.96；坑位 ¥100×4=¥400；Colab ¥50；反重力池 ¥1010.96
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            port = httpd.server_address[1]
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/plan/switch",
                data=json.dumps({"plan_profile": "ultra_20x"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Admin-Password": "adm-secret-456"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                sw20 = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(sw20["ok"])
            self.assertEqual(sw20["plan_profile"], "ultra_20x")
        finally:
            httpd.shutdown()
            httpd.server_close()

        dash20 = self.store.build_dashboard(month="2026-12", now=now + 60)
        b20 = dash20["billing"]
        self.assertAlmostEqual(b20["monthly_bill_amount"], 1588.0, places=2)
        self.assertAlmostEqual(b20["monthly_bill_cny"], 1460.96, places=2)
        self.assertAlmostEqual(b20["colab_buyout_amount"], 50.0, places=2)
        self.assertAlmostEqual(b20["fixed_seat_pool_amount"], 400.0, places=2)
        self.assertAlmostEqual(b20["floating_pool_amount"], 1010.96, places=2)
        self.assertEqual(dash20["quota"]["tier_multiplier"], 20.0)
        self.assertIn("Google AI Ultra 20x", dash20["wechat_bill_text"])
        by20 = {m["user_id"]: m for m in dash20["members"]}
        self.assertTrue(b20["floating_cap_triggered"])
        self.assertAlmostEqual(by20["member_a"]["colab_fee"], 50.0, places=2)
        self.assertAlmostEqual(by20["member_d"]["total_cny"], 100.0 + (1010.96 - 40.0) / 4, places=2)
        self.assertAlmostEqual(sum(m["total_cny"] for m in dash20["members"]), 1460.96, delta=0.02)

    def test_billing_start_ts_full_reset_and_old_event_blocking(self):
        """回归测试：全量重置清理起点前试跑数据、重置 5h/周至 100%，并拦截离线旧设备补传的起点前历史记录。"""
        start_ts = 1797440400  # 2026-12-17 01:00:00 +08:00
        # 写入起点前的试跑事件与旧水位锚点
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d-old",
                "device_name": "OldPC",
                "schema_warning": "账号白名单已启用但暂未检测到当前登录邮箱，已暂缓采集上报",
                "events": [{"event_id": "pre-1", "timestamp": start_ts - 3600, "model_name": "gemini-4-neon", "input_tokens": 5_000_000}],
            }
        )
        self.store.record_quota_calibration(pct_5h=40.0, pct_weekly=60.0, reporter="owner", ts=start_ts - 1800)

        # 未输入「确认」必须拒绝
        with self.assertRaises(ValueError):
            self.store.reset_billing_and_quota(start_ts=start_ts, confirm_text="ok")

        # 执行全量重置
        res = self.store.reset_billing_and_quota(start_ts=start_ts, confirm_text="确认", reporter="车长", prune_before=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["billing_start_ts"], start_ts)
        self.assertEqual(res["deleted_events"], 1)

        d0 = self.store.build_dashboard(month="2026-12", now=start_ts + 3600)
        self.assertEqual(d0["billing"]["total_calls"], 0)
        self.assertEqual(d0["billing"]["total_api_usd"], 0.0)
        self.assertEqual(d0["billing"]["billing_start_ts"], start_ts)
        self.assertEqual(d0["quota"]["five_hour"]["remaining_pct"], 100.0)
        self.assertEqual(d0["quota"]["weekly"]["remaining_pct"], 100.0)
        self.assertEqual(d0["devices"][0]["schema_warning"], "")

        # 模拟离线旧设备重连补传起点前事件（必须拦截）+ 起点后事件（必须正常入账）
        ing = self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "d-old",
                "events": [
                    {"event_id": "late-pre", "timestamp": start_ts - 120, "model_name": "gemini-4-neon", "input_tokens": 9_000_000},
                    {"event_id": "post-1", "timestamp": start_ts + 600, "model_name": "gemini-4-neon", "input_tokens": 1_000_000},
                ],
            }
        )
        self.assertEqual(ing["inserted"], 1)
        self.assertEqual(ing["skipped"], 1)

        d1 = self.store.build_dashboard(month="2026-12", now=start_ts + 1200)
        self.assertEqual(d1["billing"]["total_calls"], 1)
        self.assertAlmostEqual(d1["billing"]["total_api_usd"], 3.0, places=4)
        self.assertTrue(d1["quota"]["five_hour"]["cycle_active"])
        self.assertAlmostEqual(d1["quota"]["five_hour"]["window_usd"], 3.0, places=4)

    def test_account_defer_idle_no_false_alarm_warning_clears_and_mcp_version(self):
        """回归测试：无变动空闲不发白名单警告、恢复后 scanned==0 自动清除旧警告、服务端不误报降级解析、MCP 版本与共享翻译状态正常。"""
        import os
        from http.server import BaseHTTPRequestHandler

        plugin_dir = POOL_DIR / "plugin"
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        import mcp_server  # noqa: E402

        # 1) MCP 版本必须与客户端/服务端严格一致，且 _build_title_translate_status 不再触发 _ensure_client AttributeError
        self.assertEqual(mcp_server.SERVER_VERSION, client_agent.CLIENT_VERSION)
        self.assertEqual(server.SERVER_VERSION, client_agent.CLIENT_VERSION)
        m_data = self.root / "mcp_ver_data"
        m_data.mkdir(parents=True, exist_ok=True)
        (m_data / "client_config.json").write_text(
            json.dumps({"server_url": "http://127.0.0.1:1", "group_token": "g", "user_id": "owner"}),
            encoding="utf-8",
        )
        (m_data / "state.json").write_text(
            json.dumps({"device_id": "dev-mcp1", "server_shared_title_translate": {"available": True, "model": "deepseek-ai/DeepSeek-V3.2"}}),
            encoding="utf-8",
        )
        msrv = mcp_server.QuotaPoolMCPServer(data_dir=m_data, start_bg_sync=False)
        tt_st = msrv._build_title_translate_status()
        self.assertTrue(tt_st["shared_available"])
        self.assertTrue(tt_st["using_shared"])

        # 2) 服务端告警分类：parser_mode='db' 且有 schema_warning 时不能误写「已触发降级解析」
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-warn1",
                "device_name": "NiuPC",
                "parser_mode": "db",
                "schema_warning": "账号白名单已启用但暂未检测到当前登录邮箱，已暂缓采集上报",
                "events": [],
            }
        )
        d_warn = self.store.build_dashboard()
        w_alerts = [a for a in d_warn["alerts"] if a["code"] == "device_warning_dev-warn1"]
        self.assertEqual(len(w_alerts), 1)
        self.assertNotIn("降级解析", w_alerts[0]["message"])

        # 3) 客户端空闲无新文件时 defer_unknown 不产生警告；有新文件时触发告警；LS 恢复且 scanned==0 时自动清空旧告警
        state_box = {"ls_down": True, "ls_email": "owner.demo@example.com"}

        class MockLS(BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(ln) if ln > 0 else b""
                if state_box["ls_down"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps({"userStatus": {"email": state_box["ls_email"]}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        ls_httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockLS)
        threading.Thread(target=ls_httpd.serve_forever, daemon=True).start()
        old_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        old_tok = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        try:
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{ls_httpd.server_address[1]}"
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "tok-ok"
            ag_dir = self.root / "ag_idle_warn"
            (ag_dir / "conversations").mkdir(parents=True, exist_ok=True)
            cfg_p = self.root / "idle_cfg.json"
            st_p = self.root / "idle_st.json"
            cfg_p.write_text(
                json.dumps(
                    {
                        "server_url": "http://127.0.0.1:1",
                        "group_token": "g",
                        "user_id": "owner",
                        "antigravity_dir": str(ag_dir),
                        "allowed_account_emails": ["owner.demo@example.com"],
                        "quota_auto_sync": {"enabled": False, "mgy_url": "http://127.0.0.1:1"},
                    }
                ),
                encoding="utf-8",
            )
            cli = client_agent.QuotaClient(config_path=cfg_p, state_path=st_p)
            # 无任何变动会话时，即便 LS 不可达也不应发出告警
            r_idle = cli.sync_once(send_heartbeat=False)
            self.assertEqual(cli.state["account_filter"]["decision"], "defer_unknown")
            self.assertEqual(cli.state.get("last_schema_warning"), "")

            # 写入一个新会话但 LS 仍不可达 -> 触发告警并暂缓
            db_p = ag_dir / "conversations" / "c-new.db"
            con = sqlite3.connect(str(db_p))
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
            con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
            con.execute("INSERT INTO steps VALUES (1, ?)", (_build_step_meta(int(time.time())),))
            con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (_build_gen_metadata(1000, 0, 500, 0, "gemini-4-neon", enum_id=1532, step_idx=1),))
            con.commit()
            con.close()

            cli.sync_once(send_heartbeat=False)
            self.assertIn("暂未检测到当前登录邮箱", cli.state.get("last_schema_warning", ""))

            # 模拟已存在旧警告且当前无新变动文件（先删掉未扫描文件模拟 scanned==0），LS 恢复后旧警告必须立刻清空
            db_p.unlink()
            state_box["ls_down"] = False
            cli.sync_once(send_heartbeat=False)
            self.assertEqual(cli.state["account_filter"]["decision"], "allow")
            self.assertEqual(cli.state.get("last_schema_warning"), "")
        finally:
            if old_addr is not None:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = old_addr
            else:
                os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            if old_tok is not None:
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = old_tok
            else:
                os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
            ls_httpd.shutdown()
            ls_httpd.server_close()


class TestV2BillingAndHints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.cfg_path = self.root / "server_config.json"
        self.db_path = self.root / "billing.db"
        cfg = _make_base_config()
        cfg["currency"] = "HKD"
        cfg["fee_currency"] = "CNY"
        cfg["monthly_bill_amount"] = 799.0
        cfg["exchange_rate_cny"] = 0.92  # 735.08 CNY
        cfg["billing_mode"] = "shares_residual"
        cfg["fixed_seat_per_member"] = 75.0
        cfg["floating_unit_price_cap"] = 1.0
        cfg["colab_buyout"] = {"owner_user_id": "member_a", "mode": "fixed", "fixed_amount": 25.0, "percent": 0.0}
        cfg["cloud_credit_claims"] = []
        cfg["members"] = [
            {"user_id": "owner", "display_name": "车长", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_a", "display_name": "成员A", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_c", "display_name": "成员C", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_b", "display_name": "成员B", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_d", "display_name": "成员D", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "seat_user", "display_name": "仅坑位成员", "exempt_fixed_seat": False, "seat_only": True},
        ]
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        self.store = server.QuotaPoolStore(config_path=self.cfg_path, db_path=self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_v2_quiet_month_cap_and_seat_only_isolation(self):
        # 6 人 5x: 总账单 735.08, Colab 25, 固定坑位 6*75=450, 反重力池 = 260.08
        # 冷清月: 仅 member_b 用 $10 (3.3333M neon input -> $10), owner 用 $5
        now = 1797480000  # 2026-12-17 12:00 +08:00
        self.store.ingest_report(
            {
                "user_id": "member_b",
                "device_id": "dev-memb",
                "events": [
                    {"event_id": "q-memb-1", "timestamp": now, "model_name": "gemini-4-neon", "output_tokens": 666_667},
                ],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-owner",
                "events": [
                    {"event_id": "q-owner-1", "timestamp": now + 10, "model_name": "gemini-4-neon", "output_tokens": 333_333},
                ],
            }
        )
        month = server.ts_to_month_date(now, server.get_tz(self.store.load_config()))[0]
        dash = self.store.build_dashboard(month=month, now=now + 60)
        b = dash["billing"]
        self.assertTrue(b["floating_cap_triggered"])
        self.assertAlmostEqual(b["floating_pool_amount"], 260.08, places=2)
        self.assertAlmostEqual(b["effective_unit_price"], 1.0, places=2)
        self.assertEqual(b["active_pool_member_count"], 5)
        self.assertEqual(b["seat_only_member_count"], 1)
        self.assertEqual(b["seat_member_count"], 6)
        self.assertIn("model_pricing", dash)
        self.assertGreaterEqual(len(dash["model_pricing"]["rules"]), 3)
        self.assertAlmostEqual(b["floating_usage_total"], 15.0, places=2)
        self.assertAlmostEqual(b["floating_residual_pool"], 245.08, places=2)

        by_u = {m["user_id"]: m for m in dash["members"]}
        # seat_user 仅坑位：严格锁定 75.00，不参与闲置均摊
        self.assertTrue(by_u["seat_user"]["seat_only"])
        self.assertAlmostEqual(by_u["seat_user"]["total_cny"], 75.0, places=2)
        self.assertAlmostEqual(by_u["seat_user"]["residual_floating_fee"], 0.0, places=2)
        # 5 位反重力成员均摊 245.08 / 5 = 49.016
        self.assertAlmostEqual(by_u["member_b"]["usage_floating_fee"], 10.0, places=2)
        self.assertAlmostEqual(by_u["member_b"]["residual_floating_fee"], 49.02, places=2)
        self.assertAlmostEqual(by_u["member_b"]["total_cny"], 134.02, places=2)
        self.assertAlmostEqual(by_u["owner"]["total_cny"], 129.02, places=2)
        self.assertAlmostEqual(by_u["member_a"]["total_cny"], 149.02, places=2)  # 75 + 25 Colab + 49.02
        self.assertAlmostEqual(by_u["member_c"]["total_cny"], 124.02, places=2)
        # 总账单守恒
        self.assertAlmostEqual(sum(m["total_cny"] for m in dash["members"]), 735.08, places=1)
        # seat_user 不应出现在未接入设备监控列表中
        unconn_ids = {x["user_id"] for x in dash["monitoring"]["unconnected_members"]}
        self.assertNotIn("seat_user", unconn_ids)
        self.assertIn("member_c", unconn_ids)
        # 微信账单包含关键透明拆分文案
        self.assertIn("[仅坑位] 仅坑位成员", dash["wechat_bill_text"])
        self.assertIn("闲置均摊", dash["wechat_bill_text"])

    def test_v2_active_month_full_load_switches_to_pure_usage(self):
        # 活跃月：全组消费 $520.16（超过 $260.08 满载线）→ 闲置残差归 0，折合单价降至 ¥0.50/$1
        now = 1797480000
        # gemini-4-neon output $15/1M: 1M output = $15
        # member_b: $300 (20M output), owner: $220.16 (~14.677333M output)
        self.store.ingest_report(
            {
                "user_id": "member_b",
                "device_id": "dev-memb",
                "events": [{"event_id": "a-memb", "timestamp": now, "model_name": "gemini-4-neon", "output_tokens": 20_000_000}],
            }
        )
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-owner",
                "events": [{"event_id": "a-owner", "timestamp": now + 10, "model_name": "gemini-4-neon", "output_tokens": 14_677_333}],
            }
        )
        month = server.ts_to_month_date(now, server.get_tz(self.store.load_config()))[0]
        dash = self.store.build_dashboard(month=month, now=now + 60)
        b = dash["billing"]
        self.assertFalse(b["floating_cap_triggered"])
        self.assertAlmostEqual(b["floating_residual_pool"], 0.0, places=2)
        self.assertAlmostEqual(b["floating_activation_pct"], 100.0, places=1)
        self.assertAlmostEqual(b["effective_unit_price"], 0.50, places=2)
        self.assertLess(b["official_discount_fold"], 1.0)  # 约 0.7 折

        by_u = {m["user_id"]: m for m in dash["members"]}
        self.assertAlmostEqual(by_u["member_b"]["floating_fee"], 150.0, places=1)
        self.assertAlmostEqual(by_u["owner"]["floating_fee"], 110.08, places=1)
        # 没用的反重力成员在活跃月按量费直接为 0
        self.assertAlmostEqual(by_u["member_c"]["total_cny"], 75.0, places=2)
        self.assertAlmostEqual(by_u["seat_user"]["total_cny"], 75.0, places=2)
        self.assertAlmostEqual(by_u["member_a"]["total_cny"], 100.0, places=2)  # 75 + 25 Colab

    def test_v2_zero_usage_residual_excludes_seat_only(self):
        now = 1797480000
        month = server.ts_to_month_date(now, server.get_tz(self.store.load_config()))[0]
        dash = self.store.build_dashboard(month=month, now=now + 60)
        by_u = {m["user_id"]: m for m in dash["members"]}
        # 全员 $0 时，seat_user 依然锁定 75.00，其余 5 人均摊 260.08 / 5 = 52.016
        self.assertAlmostEqual(by_u["seat_user"]["total_cny"], 75.0, places=2)
        self.assertAlmostEqual(by_u["member_c"]["residual_floating_fee"], 52.02, places=2)
        self.assertAlmostEqual(sum(m["total_cny"] for m in dash["members"]), 735.08, places=1)

    def test_v2_five_hour_clearance_and_off_peak_hints(self):
        # 5h 容量 = 30 * 5 = $150; 消耗 $90 -> 占 60%（50%~75% 之间），剩余 40% >= 35%
        # 1) 白天 12:00，距刷新 4.5h -> 常规告警 (status='warn', severity='warning')
        day_start = 1797480000  # 2026-12-17 12:00 +08:00
        self.store.ingest_report(
            {
                "user_id": "member_b",
                "device_id": "dev-memb",
                "events": [{"event_id": "h-day", "timestamp": day_start, "model_name": "gemini-4-neon", "output_tokens": 6_000_000}],
            }
        )
        month = server.ts_to_month_date(day_start, server.get_tz(self.store.load_config()))[0]
        d_norm = self.store.build_dashboard(month=month, now=day_start + 1800)
        self.assertEqual(d_norm["quota"]["five_hour"]["smart_hint"]["mode"], "normal")
        self.assertEqual(d_norm["quota"]["member_5h_usage"]["member_b"]["status"], "warn")
        self.assertTrue(any(a["code"] == "member_5h_warn_member_b" and a["severity"] == "warning" for a in d_norm["alerts"]))

        # 2) 同一轮距 5h 刷新仅剩 30 分钟（4.5h 后），余量 40% >= 35% -> 触发清仓模式 (clearance) 且 50~75% 降级为 info
        d_clear = self.store.build_dashboard(month=month, now=day_start + 4 * 3600 + 1800)
        self.assertEqual(d_clear["quota"]["five_hour"]["smart_hint"]["mode"], "clearance")
        self.assertTrue(d_clear["quota"]["five_hour"]["smart_hint"]["relaxed_50"])
        self.assertEqual(d_clear["quota"]["member_5h_usage"]["member_b"]["status"], "relaxed")
        self.assertTrue(any(a["code"] == "member_5h_relaxed_member_b" and a["severity"] == "info" for a in d_clear["alerts"]))

        # 3) 凌晨 03:00 闲时错峰 -> 触发 off_peak
        night_start = day_start + 15 * 3600  # 次日 03:00 +08:00
        self.store.ingest_report(
            {
                "user_id": "owner",
                "device_id": "dev-owner",
                "events": [{"event_id": "h-night", "timestamp": night_start, "model_name": "gemini-4-neon", "output_tokens": 6_000_000}],
            }
        )
        d_night = self.store.build_dashboard(month=month, now=night_start + 600)
        self.assertEqual(d_night["quota"]["five_hour"]["smart_hint"]["mode"], "off_peak")
        self.assertEqual(d_night["quota"]["member_5h_usage"]["owner"]["status"], "relaxed")

    def test_v2_version_consistency_guard(self):
        import re

        expected = server.SERVER_VERSION
        self.assertEqual(expected, "2.0.1")
        self.assertEqual(client_agent.CLIENT_VERSION, expected)

        mcp_text = (POOL_DIR / "plugin" / "mcp_server.py").read_text(encoding="utf-8")
        m_mcp = re.search(r'SERVER_VERSION\s*=\s*"([^"]+)"', mcp_text)
        self.assertIsNotNone(m_mcp)
        self.assertEqual(m_mcp.group(1), expected)

        pj = json.loads((POOL_DIR / "plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(pj["version"], expected)

        panel_text = (POOL_DIR / "plugin" / "ui" / "panel.html").read_text(encoding="utf-8")
        self.assertIn(f"const UI_VER = '{expected}';", panel_text)
        self.assertIn(f"version: '{expected}'", panel_text)


class EmailIdentityAndQuotaSyncTests(unittest.TestCase):
    """v2.0.1: 邮箱唯一 ID、水位同步双校验与白名单新增一次性补传。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.cfg_path = self.root / "server_config.json"
        self.db_path = self.root / "billing.db"
        cfg = json.loads((POOL_DIR / "server_config.json").read_text(encoding="utf-8"))
        cfg["group_token"] = "g-tok"
        cfg["admin_password"] = "a-pwd"
        cfg["billing_start_ts"] = 1797440400  # 2026-12-17 01:00:00 +08:00
        cfg["quota_pool"]["allowed_account_emails"] = [
            "owner@example.com",
            "member_a@example.com",
            "member_b@example.com",
            "member_c@example.com",
        ]
        cfg["quota_pool"]["quota_sync_allowed_emails"] = ["owner@example.com"]
        cfg["members"] = [
            {"user_id": "owner@example.com", "display_name": "车长", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_a@example.com", "display_name": "成员A", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_b@example.com", "display_name": "成员B", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "member_c@example.com", "display_name": "成员C", "exempt_fixed_seat": False, "seat_only": False},
            {"user_id": "seat_user", "display_name": "仅坑位成员", "exempt_fixed_seat": False, "seat_only": True},
        ]
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        self.store = server.QuotaPoolStore(
            config_path=self.cfg_path,
            db_path=self.db_path,
            index_path=POOL_DIR / "index.html",
            client_path=POOL_DIR / "client_agent.py",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_email_overrides_device_binding_and_rejects_personal(self):
        ts = 1797450000
        # 1) 设备原本绑定给 owner@example.com
        self.store.ingest_report({
            "user_id": "owner@example.com",
            "account_email": "owner@example.com",
            "device_id": "shared-pc",
            "device_name": "SharedPC",
            "events": [{"event_id": "e1", "timestamp": ts, "model_name": "gemini-4-neon", "input_tokens": 1_000_000}],
        })
        self.store.bind_device("shared-pc", "owner@example.com")

        # 2) 同一台电脑切到 member_b@example.com（手填 user_id 仍是旧的 MemberB_Legacy，且带大写）
        r2 = self.store.ingest_report({
            "user_id": "MemberB_Legacy",
            "account_email": "Member_B@example.com",
            "device_id": "shared-pc",
            "events": [
                {"event_id": "e2", "timestamp": ts + 10, "model_name": "gemini-4-neon", "input_tokens": 1_000_000},
                # 混入一条离线队列里非白名单个人号事件 -> 必须被服务端跳过
                {"event_id": "e3", "timestamp": ts + 20, "model_name": "gemini-4-neon", "input_tokens": 1_000_000, "account_email": "personal@example.com"},
            ],
        })
        self.assertEqual(r2["inserted"], 1)
        self.assertEqual(r2["skipped"], 1)
        self.assertEqual(r2["assigned_user_id"], "member_b@example.com")

        # 3) 个人号心跳不得污染成员表或设备归属
        r3 = self.store.ingest_report({
            "user_id": "owner@example.com",
            "account_email": "personal@example.com",
            "device_id": "shared-pc",
            "events": [],
        })
        self.assertEqual(r3["assigned_user_id"], "owner@example.com")

        dash = self.store.build_dashboard(month="2026-12", now=ts + 100)
        by_u = {m["user_id"]: m for m in dash["members"]}
        self.assertNotIn("personal@example.com", by_u)
        self.assertNotIn("MemberB_Legacy", by_u)
        self.assertEqual(by_u["owner@example.com"]["calls"], 1)
        self.assertEqual(by_u["member_b@example.com"]["calls"], 1)

    def test_quota_sync_strict_email_guard_server_and_client(self):
        # 1) Server-side: ingest_report ignores quota_remaining_pct from non-owner email
        self.store.ingest_report({
            "user_id": "member_b@example.com",
            "account_email": "member_b@example.com",
            "device_id": "dev-memb",
            "quota_remaining_pct": {"5h": 12.0, "weekly": 34.0},
            "events": [],
        })
        with self.store._connect() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM quota_anchors").fetchone()[0]
        self.assertEqual(cnt, 0)

        # 2) Server-side HTTP: /api/quota/calibrate & /api/quota/reset block non-owner group token
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            def post(path, body, hdrs):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", **hdrs},
                    method="POST",
                )
                return urllib.request.urlopen(req, timeout=5)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post("/api/quota/calibrate", {"pct_5h": 50, "user_id": "member_b@example.com", "account_email": "member_b@example.com"}, {"X-Group-Token": "g-tok"})
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post("/api/quota/reset", {"window": "5h", "confirm_text": "确认", "account_email": "other@example.com"}, {"X-Group-Token": "g-tok"})
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # owner@example.com succeeds
            with post("/api/quota/calibrate", {"pct_5h": 88, "user_id": "owner@example.com", "account_email": "owner@example.com"}, {"X-Group-Token": "g-tok"}) as resp:
                self.assertEqual(resp.status, 200)

            # 3) Client-side sync_official_quota double check (mgy email AND LS email must both match owner)
            ccfg = self.root / "client_config.json"
            cstate = self.root / "state.json"
            ccfg.write_text(json.dumps({
                "server_url": f"http://127.0.0.1:{port}",
                "group_token": "g-tok",
                "user_id": "owner@example.com",
                "quota_auto_sync": {"enabled": True},
            }), encoding="utf-8")
            cli = client_agent.QuotaClient(ccfg, cstate)
            cli.state["server_quota_sync_allowed_emails"] = ["owner@example.com"]

            snap_box = {"email": "owner@example.com", "5h": {"pct": 80.0, "reset_time": "", "reset_at_ts": 0, "reset_friendly": ""}, "weekly": None, "source": "mgy"}
            ls_box = {"email": "personal@example.com"}

            with unittest.mock.patch.object(cli, "_fetch_mgy_gemini_quotas", side_effect=lambda *a, **kw: dict(snap_box)), \
                 unittest.mock.patch.object(client_agent, "_detect_ls_email_from_roots", side_effect=lambda *a, **kw: (ls_box["email"], "ls")):
                # LS logged into personal account -> blocked even though mgy shows owner!
                res1 = cli.sync_official_quota(force=True)
                self.assertEqual(res1["skipped"], "quota_sync_account_mismatch")

                # LS empty (not detected) -> fail-closed!
                ls_box["email"] = ""
                res2 = cli.sync_official_quota(force=True)
                self.assertEqual(res2["skipped"], "quota_sync_account_mismatch")

                # Both match owner, but mgy shows member_b -> blocked!
                ls_box["email"] = "owner@example.com"
                snap_box["email"] = "member_b@example.com"
                res3 = cli.sync_official_quota(force=True)
                self.assertEqual(res3["skipped"], "quota_sync_account_mismatch")

                # Both match owner -> allowed & calibrates!
                snap_box["email"] = "owner@example.com"
                res4 = cli.sync_official_quota(force=True)
                self.assertEqual(res4["action"], "calibrate")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_allowlist_expansion_and_backfill_rewind_once(self):
        # 模拟 MemberB_Legacy 之前在旧白名单下被 skip_other 跳过了今天 01:00 后的会话
        agy_dir = self.root / "agy_app"
        tr_dir = agy_dir / "brain" / "sess-memb-1" / ".system_generated" / "logs"
        tr_dir.mkdir(parents=True)
        tr_file = tr_dir / "transcript.jsonl"
        now_ts = int(time.time())
        start_ts = now_ts - 3600
        old_ts = now_ts - 7200
        tr_file.write_text("dummy\n", encoding="utf-8")

        ccfg = self.root / "memb_cfg.json"
        cstate = self.root / "memb_state.json"
        ccfg.write_text(json.dumps({
            "server_url": "http://127.0.0.1:1",
            "group_token": "g-tok",
            "user_id": "MemberB_Legacy",
            "antigravity_dirs": [str(agy_dir)],
        }), encoding="utf-8")
        cstate.write_text(json.dumps({
            "device_id": "dev-memb-1",
            "server_allowed_account_emails": ["owner@example.com"],
            "files": {"dir0:sess-memb-1": {"max_turn_index": 5, "sig": "old"}},
            "pending_events": [],
            "last_statuses": {},
            "account_filter": {},
        }), encoding="utf-8")

        cli = client_agent.QuotaClient(ccfg, cstate)
        uploaded = []

        def fake_parse(cid, db_p, transcript_path=None):
            return ([
                {"turn_index": 0, "timestamp": old_ts, "model_name": "gemini-4-neon", "model_enum": 1532, "input_tokens": 1000, "cached_tokens": 0, "thinking_tokens": 0, "output_tokens": 100, "parser_mode": "db"},
                {"turn_index": 1, "timestamp": now_ts - 60, "model_name": "gemini-4-neon", "model_enum": 1532, "input_tokens": 2000, "cached_tokens": 0, "thinking_tokens": 0, "output_tokens": 200, "parser_mode": "db"},
            ], "db", "")

        def fake_http(method, path, body=None, **kw):
            if path == "/api/report":
                evs = list((body or {}).get("events") or [])
                uploaded.extend(evs)
                return {
                    "ok": True,
                    "inserted": len(evs),
                    "duplicated": 0,
                    "skipped": 0,
                    "server_ts": now_ts,
                    "billing_start_ts": start_ts,
                    "assigned_user_id": "member_b@example.com",
                    "allowed_account_emails": ["owner@example.com", "member_b@example.com"],
                    "quota_sync_allowed_emails": ["owner@example.com"],
                    "latest_client_version": client_agent.CLIENT_VERSION,
                }
            return {"ok": True}

        with unittest.mock.patch.object(cli, "detect_current_account_email", return_value=("member_b@example.com", "ls")), \
             unittest.mock.patch.object(cli, "_parse_session", side_effect=fake_parse), \
             unittest.mock.patch.object(cli, "_http_json", side_effect=fake_http):
            res = cli.sync_once(respect_debounce=False, send_heartbeat=True)
            self.assertTrue(res["ok"])
            self.assertEqual(len(uploaded), 2)
            self.assertTrue(all(e["user_id"] == "member_b@example.com" for e in uploaded))
            self.assertTrue(all(e["account_email"] == "member_b@example.com" for e in uploaded))
            self.assertIn(f"member_b@example.com:{start_ts}", cli.state["allowlist_rewound_keys"])

            # 第二次同步不应再次回退重复补传
            uploaded.clear()
            res2 = cli.sync_once(respect_debounce=False, send_heartbeat=True)
            self.assertTrue(res2["ok"])
            self.assertEqual(len(uploaded), 0)

    def test_dashboard_exposes_public_pricing_and_web_rules_section(self):
        dash = self.store.build_dashboard()
        self.assertIn("model_pricing", dash)
        mp = dash["model_pricing"]
        self.assertIn("default_gemini_fallback", mp)
        self.assertGreaterEqual(len(mp["rules"]), 3)
        self.assertIn("off_peak_start_hour", dash["quota"])
        self.assertIn("clearance_before_reset_min", dash["quota"])
        self.assertIn("seat_member_count", dash["billing"])
        self.assertIn("usd_ref_in_fee_cur", dash["billing"])

        html_text = (POOL_DIR / "index.html").read_text(encoding="utf-8")
        for marker in ("billingRulesSection", "btnRules", "btnJumpRules", "simMyUsd", "rulesPricingBody"):
            self.assertIn(marker, html_text)


if __name__ == "__main__":
    unittest.main()
