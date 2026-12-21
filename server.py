#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google AI Ultra 20x 家庭拼车组 —— 零第三方依赖服务端与三段式计费引擎。

仅使用 Python 3.9+ 标准库。提供：
- SQLite (billing.db, WAL) 幂等入库与专属设备注册表
- Gemini 4 分层等效 API 单价折算（output_tokens 已含 thinking_tokens，防双倍计费）
- Claude 模型全量 Token 统计但免计费（billable=false）
- Ultra 20x 三段式分账算法（Colab 买断剥离 → 30% 固定席位 → 70% 浮动算力池）
- 5 小时 / 周水位滑动窗口估算、官方水位校准锚点、容量自动反推与漏报异常检测
- 客户端版本检查与 SHA256 托管升级接口
- 单文件前端看板 index.html 托管
"""

import argparse
import copy
import datetime as dt
import fnmatch
import hashlib
import hmac
import json
import os
import pathlib
import re
import sqlite3
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import urllib.error
import urllib.request

SERVER_VERSION = "2.0.2"
BASE_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "server_config.json"
DEFAULT_DB_PATH = BASE_DIR / "billing.db"
DEFAULT_INDEX_PATH = BASE_DIR / "index.html"
DEFAULT_CLIENT_PATH = BASE_DIR / "client_agent.py"
DEFAULT_RELEASE_DIR = BASE_DIR / "plugin_release"
DEFAULT_SUBS_DIR = BASE_DIR / "subs"
SUB_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

WINDOW_5H_SEC = 5 * 3600
WINDOW_WEEK_SEC = 7 * 86400
MAX_BODY_BYTES = 8 * 1024 * 1024  # 8 MiB

TITLE_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
DEFAULT_SHARED_TITLE_TRANSLATE = {
    "enabled": False,
    "provider": "siliconflow",
    "api_base": "https://api.siliconflow.cn/v1",
    "api_key": "",
    "model": "deepseek-ai/DeepSeek-V3.2",
}
DEFAULT_PLAN_PRESETS = {
    "ultra_5x": {
        "label": "AI Ultra 5x (799 HKD)",
        "currency": "HKD",
        "monthly_bill_amount": 799.0,
        "billing_mode": "shares_residual",
        "fee_currency": "CNY",
        "fixed_seat_per_member": 75.0,
        "floating_unit_price_cap": 1.0,
        "colab_fixed_amount": 25.0,
        "tier_name": "Google AI Ultra 5x",
        "tier_multiplier": 5.0,
    },
    "ultra_20x": {
        "label": "AI Ultra 20x (1588 HKD)",
        "currency": "HKD",
        "monthly_bill_amount": 1588.0,
        "billing_mode": "shares_residual",
        "fee_currency": "CNY",
        "fixed_seat_per_member": 100.0,
        "floating_unit_price_cap": 1.0,
        "colab_fixed_amount": 50.0,
        "tier_name": "Google AI Ultra 20x",
        "tier_multiplier": 20.0,
    },
}
TITLE_SYSTEM_PROMPT = """你是一个精准的对话标题命名助手。根据用户的原始首句需求（主要依据）和系统自动生成的英文标题（仅作辅助参考），生成1个简短、自然、准确的简体中文对话标题。

严格规则：
1. 只输出最终标题文本，禁止任何解释、前缀（如“标题：”“输出：”）、引号、书名号或结尾标点。
2. 长度控制在 6 到 18 个汉字左右（含英文专有名词），不要超过 24 个字符。
3. 必须以“用户原始需求”的语义为准；若英文标题出现明显误译（例如把“反重力”翻成 Fancapital、把“拼车”误译），一律以中文原始需求为准。
4. 保留关键专有名词和技术词（如：反重力、拼车、MCP、API、SSH、Docker、Nginx、PowerShell、DeepSeek、Git、Python、TypeScript、SQLite）。
5. 用动宾结构或主题短语概括核心任务，不要照抄长句，也不要保留 /plan 等斜杠命令前缀。"""


def utc_now_ts() -> int:
    return int(time.time())


def get_tz(config: dict) -> dt.timezone:
    offset = float(config.get("timezone_offset_hours", 8))
    return dt.timezone(dt.timedelta(hours=offset))


def ts_to_month_date(ts: int, tz: dt.timezone):
    d = dt.datetime.fromtimestamp(int(ts), tz=tz)
    return d.strftime("%Y-%m"), d.strftime("%Y-%m-%d")


def current_month_str(config: dict) -> str:
    return dt.datetime.now(tz=get_tz(config)).strftime("%Y-%m")


def safe_str(val, max_len: int = 128) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return s[:max_len]


def normalize_email_patterns(raw) -> list:
    if raw is None:
        return []
    items = []
    if isinstance(raw, str):
        items = re.split(r"[,;\s]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        for x in raw:
            if isinstance(x, str):
                items.extend(re.split(r"[,;\s]+", x))
    out = []
    seen = set()
    for it in items:
        s = safe_str(it, 160).lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def email_matches_allowlist(email: str, patterns: list) -> bool:
    """判断邮箱是否命中白名单（空白名单默认放行；支持精确匹配与 * / ? 通配符）。"""
    pats = normalize_email_patterns(patterns)
    if not pats:
        return True
    em = safe_str(email, 160).lower()
    if not em:
        return False
    for pat in pats:
        if ("*" in pat) or ("?" in pat):
            if fnmatch.fnmatchcase(em, pat):
                return True
        elif em == pat:
            return True
    return False


def normalize_user_id(raw, max_len: int = 128) -> str:
    """规范化成员唯一 ID：邮箱统一转小写，兼容非邮箱旧 ID。"""
    s = safe_str(raw, max_len)
    if s and "@" in s:
        return s.lower()
    return s


def mask_secret_key(key: str) -> str:
    k = safe_str(key, 256)
    if not k:
        return ""
    if len(k) <= 10:
        return k[:2] + "***"
    return k[:6] + "..." + k[-4:]


def normalize_plan_presets(raw) -> dict:
    out = copy.deepcopy(DEFAULT_PLAN_PRESETS)
    if isinstance(raw, dict):
        for key, item in raw.items():
            k = safe_str(key, 32)
            if not k or not isinstance(item, dict):
                continue
            base = dict(out.get(k) or out["ultra_5x"])
            if item.get("label"):
                base["label"] = safe_str(item.get("label"), 80)
            if item.get("currency"):
                base["currency"] = safe_str(item.get("currency"), 12).upper()
            if item.get("monthly_bill_amount") is not None:
                base["monthly_bill_amount"] = max(0.0, safe_float(item.get("monthly_bill_amount"), base["monthly_bill_amount"]))
            if item.get("billing_mode"):
                bm = safe_str(item.get("billing_mode"), 32).lower()
                if bm in ("ratio", "shares_residual"):
                    base["billing_mode"] = bm
            if item.get("fee_currency") is not None:
                base["fee_currency"] = safe_str(item.get("fee_currency"), 12).upper()
            if item.get("fixed_seat_per_member") is not None:
                base["fixed_seat_per_member"] = max(0.0, safe_float(item.get("fixed_seat_per_member"), base["fixed_seat_per_member"]))
            if item.get("floating_unit_price_cap") is not None:
                base["floating_unit_price_cap"] = max(0.0, safe_float(item.get("floating_unit_price_cap"), base.get("floating_unit_price_cap", 1.0)))
            if item.get("colab_fixed_amount") is not None:
                base["colab_fixed_amount"] = max(0.0, safe_float(item.get("colab_fixed_amount"), base["colab_fixed_amount"]))
            if item.get("tier_name"):
                base["tier_name"] = safe_str(item.get("tier_name"), 80)
            if item.get("tier_multiplier") is not None:
                base["tier_multiplier"] = max(0.01, safe_float(item.get("tier_multiplier"), base["tier_multiplier"]))
            out[k] = base
    return out


def normalize_shared_title_config(raw) -> dict:
    sec = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_SHARED_TITLE_TRANSLATE)
    out["enabled"] = bool(sec.get("enabled", False))
    if sec.get("provider"):
        out["provider"] = safe_str(sec.get("provider"), 64) or out["provider"]
    if sec.get("api_base"):
        out["api_base"] = safe_str(sec.get("api_base"), 256).rstrip("/") or out["api_base"]
    if sec.get("api_key"):
        out["api_key"] = safe_str(sec.get("api_key"), 256)
    if sec.get("model"):
        out["model"] = safe_str(sec.get("model"), 128) or out["model"]
    return out


def clean_translated_title(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S | re.I).strip()
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    s = lines[0] if lines else ""
    s = re.sub(r"^(?:输出|标题|中文标题|Title)\s*[:：]\s*", "", s, flags=re.I).strip()
    s = s.strip(" \"'“”‘’《》【】`")
    s = re.sub(r"[。！？!?.,;:；：]+$", "", s).strip()
    return s[:36]


def safe_int(val, default: int = 0, minimum: int = 0) -> int:
    try:
        v = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, v)


def safe_float(val, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def resolve_model_pricing(model_raw: str, model_enum: int, config: dict) -> dict:
    """将底层模型名 / enum_id 归一化到价格规则。

    规则：
    1. 按 rules 顺序做不区分大小写的子串匹配或 enum_id 匹配；
    2. 未命中时若含 'claude' 仍按免计费处理；
    3. 否则走 default_gemini_fallback 并标记 is_fallback=True 以便看板提醒管理员补充新模型。
    """
    pricing_cfg = config.get("model_pricing") or {}
    rules = pricing_cfg.get("rules") or []
    raw_low = (model_raw or "").strip().lower()
    enum_val = safe_int(model_enum, 0)

    for rule in rules:
        matches = [str(m).strip().lower() for m in (rule.get("match") or []) if str(m).strip()]
        enum_ids = [safe_int(x, 0) for x in (rule.get("enum_ids") or []) if safe_int(x, 0) > 0]
        hit_text = bool(raw_low) and any(tok in raw_low for tok in matches)
        hit_enum = enum_val > 0 and enum_val in enum_ids
        if hit_text or hit_enum:
            return {
                "key": safe_str(rule.get("key") or "unknown", 64),
                "label": safe_str(rule.get("label") or rule.get("key") or model_raw or "Unknown", 80),
                "billable": bool(rule.get("billable", True)),
                "input_per_1m": max(0.0, safe_float(rule.get("input_per_1m"), 0.0)),
                "cached_per_1m": max(0.0, safe_float(rule.get("cached_per_1m"), 0.0)),
                "output_per_1m": max(0.0, safe_float(rule.get("output_per_1m"), 0.0)),
                "is_fallback": False,
            }

    if "claude" in raw_low:
        return {
            "key": "claude-other",
            "label": "Claude (免计费)",
            "billable": False,
            "input_per_1m": 0.0,
            "cached_per_1m": 0.0,
            "output_per_1m": 0.0,
            "is_fallback": False,
        }

    fb = pricing_cfg.get("default_gemini_fallback") or {}
    return {
        "key": safe_str(fb.get("key") or "gemini-other", 64),
        "label": safe_str(fb.get("label") or "Gemini 其他(兜底单价)", 80),
        "billable": bool(fb.get("billable", True)),
        "input_per_1m": max(0.0, safe_float(fb.get("input_per_1m"), 3.0)),
        "cached_per_1m": max(0.0, safe_float(fb.get("cached_per_1m"), 0.15)),
        "output_per_1m": max(0.0, safe_float(fb.get("output_per_1m"), 15.0)),
        "is_fallback": True,
    }


def compute_event_usd(input_tokens: int, cached_tokens: int, output_tokens: int, rule: dict) -> float:
    """等效 API 美元计算。

    注意：经实测 Antigravity 本地数据的 output_tokens (f3) 已包含 thinking_tokens (f9)，
    且 input_tokens (f2) 仅为未命中缓存的纯新输入（与 cached_tokens f5 互斥）。
    因此绝不可再次加上 thinking_tokens。
    """
    if not rule.get("billable", True):
        return 0.0
    in_tok = max(0, int(input_tokens))
    ca_tok = max(0, int(cached_tokens))
    out_tok = max(0, int(output_tokens))
    return (
        in_tok * float(rule.get("input_per_1m", 0.0))
        + ca_tok * float(rule.get("cached_per_1m", 0.0))
        + out_tok * float(rule.get("output_per_1m", 0.0))
    ) / 1_000_000.0


def get_public_model_pricing(config: dict) -> dict:
    """提取脱敏后的公开模型单价表，供所有已登录成员在网页看板查看计费标准。"""
    pricing_cfg = config.get("model_pricing") or {}
    fb = pricing_cfg.get("default_gemini_fallback") or {}
    rules_out = []
    for rule in pricing_cfg.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        rules_out.append(
            {
                "key": safe_str(rule.get("key") or "unknown", 64),
                "label": safe_str(rule.get("label") or rule.get("key") or "Unknown", 80),
                "billable": bool(rule.get("billable", True)),
                "input_per_1m": round(max(0.0, safe_float(rule.get("input_per_1m"), 0.0)), 6),
                "cached_per_1m": round(max(0.0, safe_float(rule.get("cached_per_1m"), 0.0)), 6),
                "output_per_1m": round(max(0.0, safe_float(rule.get("output_per_1m"), 0.0)), 6),
            }
        )
    return {
        "default_gemini_fallback": {
            "key": safe_str(fb.get("key") or "gemini-other", 64),
            "label": safe_str(fb.get("label") or "Gemini 其他(兜底单价)", 80),
            "billable": bool(fb.get("billable", True)),
            "input_per_1m": round(max(0.0, safe_float(fb.get("input_per_1m"), 3.0)), 6),
            "cached_per_1m": round(max(0.0, safe_float(fb.get("cached_per_1m"), 0.15)), 6),
            "output_per_1m": round(max(0.0, safe_float(fb.get("output_per_1m"), 15.0)), 6),
        },
        "rules": rules_out,
    }


def quota_light(pct: float) -> dict:
    if pct > 50.0:
        return {
            "level": "green",
            "label": "绿灯充裕",
            "advice": "额度充裕，可正常使用 Carbon 与多智能体并发。",
        }
    if pct >= 20.0:
        return {
            "level": "yellow",
            "label": "黄灯注意",
            "advice": "建议关闭并发，主力切换为 Neon / Hydrogen。",
        }
    return {
        "level": "red",
        "label": "红灯预警",
        "advice": "预警保留区，仅限单轮轻量问答。",
    }


def read_client_meta(client_path: pathlib.Path) -> dict:
    """读取同目录 client_agent.py 的版本号与 SHA256，供客户端平滑升级。"""
    if not client_path.is_file():
        return {"available": False, "version": "0.0.0", "sha256": "", "size": 0}
    raw = client_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    ver = "1.0.0"
    m = re.search(rb'CLIENT_VERSION\s*=\s*["\']([^"\']+)["\']', raw)
    if m:
        ver = m.group(1).decode("utf-8", "replace")
    return {
        "available": True,
        "version": ver,
        "sha256": sha,
        "size": len(raw),
    }


def read_plugin_manifest(release_dir: pathlib.Path, client_path: pathlib.Path) -> dict:
    """读取服务端托管的整包插件 manifest（plugin_release/manifest.json + bundle.zip）。"""
    rdir = pathlib.Path(release_dir)
    bundle_path = rdir / "bundle.zip"
    manifest_path = rdir / "manifest.json"
    if bundle_path.is_file():
        raw = bundle_path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        meta = {}
        if manifest_path.is_file():
            try:
                meta = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        fallback_ver = read_client_meta(client_path).get("version", SERVER_VERSION)
        return {
            "available": True,
            "version": safe_str(meta.get("version") or fallback_ver, 32),
            "sha256": sha,
            "size": len(raw),
            "changelog": safe_str(meta.get("changelog") or "", 300),
            "files": meta.get("files") if isinstance(meta.get("files"), list) else [],
            "updated_ts": int(meta.get("updated_ts") or bundle_path.stat().st_mtime),
        }
    cmeta = read_client_meta(client_path)
    return {
        "available": False,
        "version": cmeta.get("version", SERVER_VERSION),
        "sha256": "",
        "size": 0,
        "changelog": "",
        "files": [],
        "updated_ts": 0,
    }


def version_tuple(v: str):
    parts = re.findall(r"\d+", v or "")
    return tuple(int(p) for p in parts[:4]) if parts else (0,)


class QuotaPoolStore:
    """封装配置热加载、SQLite 持久化与计费/水位核心逻辑。"""

    def __init__(
        self,
        config_path: pathlib.Path = DEFAULT_CONFIG_PATH,
        db_path: pathlib.Path = DEFAULT_DB_PATH,
        index_path: pathlib.Path = DEFAULT_INDEX_PATH,
        client_path: pathlib.Path = DEFAULT_CLIENT_PATH,
        release_dir: pathlib.Path = DEFAULT_RELEASE_DIR,
        subs_dir: pathlib.Path = DEFAULT_SUBS_DIR,
    ):
        self.config_path = pathlib.Path(config_path)
        self.db_path = pathlib.Path(db_path)
        self.index_path = pathlib.Path(index_path)
        self.client_path = pathlib.Path(client_path)
        self.release_dir = pathlib.Path(release_dir)
        self.subs_dir = pathlib.Path(subs_dir)
        self._cfg_lock = threading.RLock()
        self._db_lock = threading.RLock()
        self._cfg_mtime = -1.0
        self._config = {}
        self.load_config(force=True)
        self.init_db()

    def load_config(self, force: bool = False) -> dict:
        with self._cfg_lock:
            if not self.config_path.exists():
                raise FileNotFoundError(f"配置文件不存在: {self.config_path}")
            st = self.config_path.stat()
            if force or st.st_mtime != self._cfg_mtime:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                self._config = data
                self._cfg_mtime = st.st_mtime
            return copy.deepcopy(self._config)

    def save_config(self, new_cfg: dict) -> dict:
        if not isinstance(new_cfg, dict):
            raise ValueError("配置必须是 JSON 对象")
        with self._cfg_lock:
            current = self.load_config()
            merged = copy.deepcopy(current)
            # 保留未传入的密钥字段，防止前端误清空
            for k, v in new_cfg.items():
                if k in ("group_token", "admin_password") and not str(v or "").strip():
                    continue
                if k == "shared_title_translate" and isinstance(v, dict):
                    prev_st = normalize_shared_title_config(current.get("shared_title_translate"))
                    next_st = normalize_shared_title_config(v)
                    if not next_st["api_key"] and not bool(v.get("clear_api_key")):
                        next_st["api_key"] = prev_st["api_key"]
                    merged[k] = next_st
                    continue
                merged[k] = v
            # 基本校验
            if safe_float(merged.get("monthly_bill_amount"), -1) < 0:
                raise ValueError("monthly_bill_amount 不能为负数")
            if safe_float(merged.get("exchange_rate_cny"), 0) <= 0:
                raise ValueError("exchange_rate_cny 必须大于 0")
            if "billing_start_ts" in merged:
                merged["billing_start_ts"] = safe_int(merged.get("billing_start_ts"), 0, minimum=0)
            if "fee_currency" in merged:
                merged["fee_currency"] = safe_str(merged.get("fee_currency"), 12).upper()
            if "floating_unit_price_cap" in merged:
                merged["floating_unit_price_cap"] = max(0.0, safe_float(merged.get("floating_unit_price_cap"), 0.0))
            if "plan_presets" in merged:
                merged["plan_presets"] = normalize_plan_presets(merged.get("plan_presets"))
            if "plan_profile" in merged:
                merged["plan_profile"] = safe_str(merged.get("plan_profile"), 32)
            if isinstance(merged.get("quota_pool"), dict):
                qp = merged["quota_pool"]
                if "allowed_account_emails" in qp:
                    qp["allowed_account_emails"] = normalize_email_patterns(qp.get("allowed_account_emails"))
                if "quota_sync_allowed_emails" in qp:
                    qp["quota_sync_allowed_emails"] = normalize_email_patterns(qp.get("quota_sync_allowed_emails"))
                if "backfill_emails" in qp:
                    qp["backfill_emails"] = normalize_email_patterns(qp.get("backfill_emails"))
                if "backfill_since_ts" in qp:
                    qp["backfill_since_ts"] = safe_int(qp.get("backfill_since_ts"), 0, minimum=0)
            uid_migrations = self._reconcile_member_renames(current, merged)
            tmp_path = self.config_path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self.config_path)
            self._config = merged
            self._cfg_mtime = self.config_path.stat().st_mtime
        if self.db_path.exists():
            with self._db_lock:
                conn = self._connect()
                try:
                    for old_low, new_uid in uid_migrations.items():
                        conn.execute(
                            "UPDATE devices SET user_id=?, bound_user_id=? WHERE LOWER(user_id)=? OR LOWER(bound_user_id)=?",
                            (new_uid, new_uid, old_low, old_low),
                        )
                        conn.execute("UPDATE usage_events SET user_id=? WHERE LOWER(user_id)=?", (new_uid, old_low))
                        conn.execute("UPDATE quota_anchors SET user_id=? WHERE LOWER(user_id)=?", (new_uid, old_low))
                    kept_lows = {safe_str(m.get("user_id"), 64).lower() for m in merged.get("members") or [] if safe_str(m.get("user_id"), 64)}
                    for om in current.get("members") or []:
                        old_low = safe_str(om.get("user_id"), 64).lower()
                        if old_low and old_low not in kept_lows and old_low not in uid_migrations:
                            conn.execute("DELETE FROM devices WHERE LOWER(user_id)=? OR LOWER(bound_user_id)=?", (old_low, old_low))
                    conn.commit()
                finally:
                    conn.close()
        return copy.deepcopy(self._config)

    def _reconcile_member_renames(self, old_cfg: dict, merged: dict) -> dict:
        """统一单 ID 模型：管理员修改成员 ID 时，直接迁移数据库与关联配置到新唯一 ID（不保留多余别名）。"""
        raw_renames = merged.pop("_uid_renames", None)
        explicit_renames = {}
        if isinstance(raw_renames, dict):
            for k, v in raw_renames.items():
                sk, sv = normalize_user_id(k), normalize_user_id(v)
                if sk and sv and sk.lower() != sv.lower():
                    explicit_renames[sk.lower()] = sv

        new_members = []
        for m in merged.get("members") or []:
            if not isinstance(m, dict):
                continue
            uid = normalize_user_id(m.get("user_id"))
            if not uid:
                continue
            clean_m = {
                "user_id": uid,
                "display_name": safe_str(m.get("display_name") or uid, 128),
                "exempt_fixed_seat": bool(m.get("exempt_fixed_seat", False)),
                "seat_only": bool(m.get("seat_only", False)),
            }
            if m.get("auto_registered"):
                clean_m["auto_registered"] = True
            new_members.append(clean_m)
        merged["members"] = new_members

        new_uids_low = {m["user_id"].lower(): m["user_id"] for m in new_members}
        migrations = dict(explicit_renames)

        for om in old_cfg.get("members") or []:
            if not isinstance(om, dict):
                continue
            old_uid = safe_str(om.get("user_id"), 64)
            if not old_uid or old_uid.lower() in new_uids_low:
                continue
            if old_uid.lower() in migrations:
                continue
            old_dname = safe_str(om.get("display_name"), 64).lower()
            if old_dname:
                for nm in new_members:
                    if nm["display_name"].lower() == old_dname:
                        migrations[old_uid.lower()] = nm["user_id"]
                        break

        cb = merged.get("colab_buyout")
        if isinstance(cb, dict):
            cu = safe_str(cb.get("owner_user_id"), 64)
            if cu:
                if cu.lower() in migrations:
                    cb["owner_user_id"] = migrations[cu.lower()]
                elif cu.lower() in new_uids_low:
                    cb["owner_user_id"] = new_uids_low[cu.lower()]
        for cl in merged.get("cloud_credit_claims") or []:
            if isinstance(cl, dict):
                cu = safe_str(cl.get("user_id"), 64)
                if cu:
                    if cu.lower() in migrations:
                        cl["user_id"] = migrations[cu.lower()]
                    elif cu.lower() in new_uids_low:
                        cl["user_id"] = new_uids_low[cu.lower()]
        return migrations

    def _auto_register_members(self, user_ids: list) -> None:
        """将新上报接入的成员 ID 自动登记到 server_config.json（保留已有成员不变）。"""
        cands = [normalize_user_id(u) for u in (user_ids or []) if normalize_user_id(u)]
        if not cands:
            return
        with self._cfg_lock:
            cfg = self.load_config()
            members = list(cfg.get("members") or [])
            existing_low = {safe_str(m.get("user_id"), 64).lower() for m in members if safe_str(m.get("user_id"), 64)}
            changed = False
            for uid in cands:
                if uid.lower() not in existing_low:
                    existing_low.add(uid.lower())
                    members.append(
                        {
                            "user_id": uid,
                            "display_name": uid,
                            "exempt_fixed_seat": False,
                            "seat_only": False,
                            "auto_registered": True,
                        }
                    )
                    changed = True
            if changed:
                cfg["members"] = members
                tmp_path = self.config_path.with_suffix(".json.tmp")
                tmp_path.write_text(
                    json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                os.replace(tmp_path, self.config_path)
                self._config = cfg
                self._cfg_mtime = self.config_path.stat().st_mtime

    def get_admin_config(self) -> dict:
        """返回给管理配置弹窗的安全配置：补齐已注册设备中尚未入库配置的成员。"""
        cfg = self.load_config()
        safe_cfg = copy.deepcopy(cfg)
        safe_cfg["group_token"] = ""
        safe_cfg["admin_password"] = ""
        safe_cfg["fee_currency"] = safe_str(safe_cfg.get("fee_currency"), 12).upper()
        safe_cfg["billing_start_ts"] = safe_int(safe_cfg.get("billing_start_ts"), 0, minimum=0)
        safe_cfg["plan_profile"] = safe_str(safe_cfg.get("plan_profile"), 32)
        safe_cfg["plan_presets"] = normalize_plan_presets(safe_cfg.get("plan_presets"))
        st_cfg = normalize_shared_title_config(safe_cfg.get("shared_title_translate"))
        safe_cfg["shared_title_translate"] = {
            "enabled": bool(st_cfg["enabled"]),
            "provider": st_cfg["provider"],
            "api_base": st_cfg["api_base"],
            "model": st_cfg["model"],
            "api_key": "",
            "has_api_key": bool(st_cfg["api_key"]),
            "api_key_masked": mask_secret_key(st_cfg["api_key"]),
        }
        members = list(safe_cfg.get("members") or [])
        existing_low = {safe_str(m.get("user_id"), 64).lower() for m in members if safe_str(m.get("user_id"), 64)}
        if self.db_path.exists():
            with self._db_lock:
                conn = self._connect()
                try:
                    rows = conn.execute("SELECT DISTINCT user_id FROM devices WHERE user_id<>'' ORDER BY last_seen_ts DESC").fetchall()
                finally:
                    conn.close()
            for r in rows:
                uid = safe_str(r["user_id"], 64)
                if uid and uid.lower() not in existing_low:
                    existing_low.add(uid.lower())
                    members.append({"user_id": uid, "display_name": uid, "exempt_fixed_seat": False, "seat_only": False})
        for m in members:
            if isinstance(m, dict):
                m.pop("auto_registered", None)
                m["seat_only"] = bool(m.get("seat_only", False))
        safe_cfg["members"] = members
        return safe_cfg

    @staticmethod
    def _canonicalize_uid_from_cfg(raw_uid: str, cfg: dict) -> str:
        u = normalize_user_id(raw_uid)
        if not u:
            return ""
        low = u.lower()
        for m in cfg.get("members") or []:
            m_uid = normalize_user_id(m.get("user_id"))
            if m_uid and m_uid.lower() == low:
                return m_uid
        return u

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS usage_events (
                        event_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        device_id TEXT NOT NULL DEFAULT '',
                        device_name TEXT NOT NULL DEFAULT '',
                        ts INTEGER NOT NULL,
                        month_str TEXT NOT NULL,
                        date_str TEXT NOT NULL,
                        model_raw TEXT NOT NULL DEFAULT '',
                        model_enum INTEGER NOT NULL DEFAULT 0,
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        cached_tokens INTEGER NOT NULL DEFAULT 0,
                        thinking_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        parser_mode TEXT NOT NULL DEFAULT 'db',
                        created_ts INTEGER NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ue_month ON usage_events(month_str)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ue_ts ON usage_events(ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ue_user_month ON usage_events(user_id, month_str)")
                ue_cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_events)").fetchall()}
                if "account_email" not in ue_cols:
                    conn.execute("ALTER TABLE usage_events ADD COLUMN account_email TEXT NOT NULL DEFAULT ''")

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS devices (
                        device_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        device_name TEXT NOT NULL DEFAULT '',
                        custom_name TEXT NOT NULL DEFAULT '',
                        bound_user_id TEXT NOT NULL DEFAULT '',
                        os_info TEXT NOT NULL DEFAULT '',
                        client_version TEXT NOT NULL DEFAULT '',
                        parser_mode TEXT NOT NULL DEFAULT 'db',
                        schema_warning TEXT NOT NULL DEFAULT '',
                        last_seen_ts INTEGER NOT NULL DEFAULT 0,
                        last_event_ts INTEGER NOT NULL DEFAULT 0,
                        total_events INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                # 兼容旧库平滑迁移 custom_name / bound_user_id 列
                cols = {r[1] for r in conn.execute("PRAGMA table_info(devices)").fetchall()}
                if "custom_name" not in cols:
                    conn.execute("ALTER TABLE devices ADD COLUMN custom_name TEXT NOT NULL DEFAULT ''")
                if "bound_user_id" not in cols:
                    conn.execute("ALTER TABLE devices ADD COLUMN bound_user_id TEXT NOT NULL DEFAULT ''")
                if "account_email" not in cols:
                    conn.execute("ALTER TABLE devices ADD COLUMN account_email TEXT NOT NULL DEFAULT ''")

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS quota_anchors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER NOT NULL,
                        window_type TEXT NOT NULL,
                        reported_pct REAL NOT NULL,
                        source TEXT NOT NULL DEFAULT 'manual_calibrate',
                        reporter TEXT NOT NULL DEFAULT '',
                        user_id TEXT NOT NULL DEFAULT '',
                        device_id TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                qcols = {r[1] for r in conn.execute("PRAGMA table_info(quota_anchors)").fetchall()}
                if "user_id" not in qcols:
                    conn.execute("ALTER TABLE quota_anchors ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")
                if "device_id" not in qcols:
                    conn.execute("ALTER TABLE quota_anchors ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
                if "reset_at_ts" not in qcols:
                    conn.execute("ALTER TABLE quota_anchors ADD COLUMN reset_at_ts INTEGER NOT NULL DEFAULT 0")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_qa_win_ts ON quota_anchors(window_type, ts)")
                conn.commit()
            finally:
                conn.close()

    def switch_plan_profile(self, profile_key: str) -> dict:
        """一键切换套餐档位预设（如 ultra_5x ↔ ultra_20x），联动总账单、坑位费、Colab 金额与倍率。"""
        key = safe_str(profile_key, 32).lower()
        if not key:
            raise ValueError("缺少目标档位 plan_profile（如 ultra_5x / ultra_20x）")
        with self._cfg_lock:
            cfg = self.load_config()
            presets = normalize_plan_presets(cfg.get("plan_presets"))
            if key not in presets:
                raise ValueError(f"未知档位预设: {key}（可选：{', '.join(sorted(presets.keys()))}）")
            p = presets[key]
            prev_cur = safe_str(cfg.get("currency"), 12).upper()
            target_cur = safe_str(p.get("currency") or "HKD", 12).upper()
            cfg["plan_profile"] = key
            cfg["plan_presets"] = presets
            cfg["currency"] = target_cur
            cfg["monthly_bill_amount"] = float(p["monthly_bill_amount"])
            cfg["billing_mode"] = p.get("billing_mode") or "shares_residual"
            cfg["fee_currency"] = safe_str(p.get("fee_currency") or "CNY", 12).upper()
            cfg["fixed_seat_per_member"] = float(p["fixed_seat_per_member"])
            cfg["floating_unit_price_cap"] = max(0.0, safe_float(p.get("floating_unit_price_cap"), 1.0))
            if target_cur == "CNY":
                cfg["exchange_rate_cny"] = 1.0
            elif target_cur == "HKD" and (prev_cur != "HKD" or safe_float(cfg.get("exchange_rate_cny"), 0.0) <= 0.0):
                fx_cur = safe_float(cfg.get("exchange_rate_cny"), 0.92)
                if fx_cur <= 0.5 or fx_cur >= 1.5 or prev_cur != "HKD":
                    cfg["exchange_rate_cny"] = 0.92

            cb = dict(cfg.get("colab_buyout") or {})
            cb["mode"] = "fixed"
            cb["fixed_amount"] = float(p["colab_fixed_amount"])
            cfg["colab_buyout"] = cb

            qp = dict(cfg.get("quota_pool") or {})
            qp["tier_name"] = p["tier_name"]
            qp["tier_multiplier"] = float(p["tier_multiplier"])
            cfg["quota_pool"] = qp

            self.save_config(cfg)
        return {
            "ok": True,
            "plan_profile": key,
            "preset": p,
            "config": self.get_admin_config(),
        }

    def reset_billing_and_quota(
        self,
        start_ts=None,
        confirm_text: str = "",
        reporter: str = "admin",
        user_id: str = "",
        device_id: str = "",
        note: str = "",
        prune_before: bool = True,
    ) -> dict:
        """全员用量与套餐额度重置：设定 billing_start_ts 起点，清理起点前试跑记录并重置 5h/周至 100%。"""
        if str(confirm_text or "").strip() != "确认":
            raise ValueError("重置失败：必须完整输入「确认」二字才能执行全量重置")
        now = utc_now_ts()
        eff_start = self._parse_reset_ts(start_ts, now) if (start_ts is not None and start_ts != "") else now
        if eff_start <= 0:
            raise ValueError("无效的起算时间 start_ts")

        cfg = self.load_config()
        tz = get_tz(cfg)
        start_str = dt.datetime.fromtimestamp(eff_start, tz=tz).strftime("%Y-%m-%d %H:%M")

        cfg["billing_start_ts"] = int(eff_start)
        self.save_config(cfg)

        deleted_events = 0
        deleted_anchors = 0
        with self._db_lock:
            conn = self._connect()
            try:
                if prune_before:
                    c1 = conn.execute("DELETE FROM usage_events WHERE ts < ?", (int(eff_start),))
                    deleted_events = max(0, int(c1.rowcount or 0))
                    c2 = conn.execute("DELETE FROM quota_anchors WHERE ts < ?", (int(eff_start),))
                    deleted_anchors = max(0, int(c2.rowcount or 0))
                    dev_ids = [r[0] for r in conn.execute("SELECT device_id FROM devices").fetchall()]
                    for did in dev_ids:
                        stat = conn.execute(
                            "SELECT COUNT(*) AS cnt, COALESCE(MAX(ts), 0) AS max_ts FROM usage_events WHERE device_id=?",
                            (did,),
                        ).fetchone()
                        conn.execute(
                            "UPDATE devices SET total_events=?, last_event_ts=?, schema_warning='' WHERE device_id=?",
                            (int(stat["cnt"] or 0), int(stat["max_ts"] or 0), did),
                        )
                reset_note = safe_str(note or f"新周期全量重置（起点 {start_str}）", 160)
                for win_type in ("5h", "weekly"):
                    conn.execute(
                        """
                        INSERT INTO quota_anchors (ts, window_type, reported_pct, source, reporter, user_id, device_id, note, reset_at_ts)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            int(eff_start),
                            win_type,
                            100.0,
                            "manual_reset",
                            safe_str(reporter or "admin", 64),
                            safe_str(user_id, 64),
                            safe_str(device_id, 64),
                            reset_note,
                            0,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()

        return {
            "ok": True,
            "billing_start_ts": int(eff_start),
            "billing_start_str": start_str,
            "deleted_events": deleted_events,
            "deleted_anchors": deleted_anchors,
            "prune_before": bool(prune_before),
        }

    def ingest_report(self, payload: dict) -> dict:
        """幂等入库批量上报事件、更新专属设备状态并可选记录水位快照。"""
        cfg = self.load_config()
        tz = get_tz(cfg)
        now = utc_now_ts()
        billing_start_ts = safe_int(cfg.get("billing_start_ts"), 0, minimum=0)

        qcfg = cfg.get("quota_pool") or {}
        allowlist = normalize_email_patterns(qcfg.get("allowed_account_emails"))
        quota_sync_allow = normalize_email_patterns(qcfg.get("quota_sync_allowed_emails"))
        top_user = normalize_user_id(payload.get("user_id"))
        top_email = safe_str(payload.get("account_email"), 160).lower()
        top_email_allowed = bool(top_email and (not allowlist or email_matches_allowlist(top_email, allowlist)))
        top_device_id = safe_str(payload.get("device_id"), 64)
        top_device_name = safe_str(payload.get("device_name"), 80)
        os_info = safe_str(payload.get("os_info"), 80)
        client_version = safe_str(payload.get("client_version"), 32)
        parser_mode = safe_str(payload.get("parser_mode") or "db", 32)
        schema_warning = safe_str(payload.get("schema_warning"), 240)
        events = payload.get("events")
        if events is None:
            events = []
        if not isinstance(events, list):
            raise ValueError("events 必须为列表")

        inserted = 0
        duplicated = 0
        skipped = 0
        max_event_ts = 0
        seen_report_uids = []
        eff_top_user = ""

        with self._db_lock:
            conn = self._connect()
            try:
                dev_assigned_uid = ""
                if top_device_id:
                    drow = conn.execute(
                        "SELECT user_id, bound_user_id FROM devices WHERE device_id=?",
                        (top_device_id,),
                    ).fetchone()
                    if drow:
                        b_raw = normalize_user_id(drow["bound_user_id"])
                        if b_raw:
                            dev_assigned_uid = self._canonicalize_uid_from_cfg(b_raw, cfg)
                if top_email_allowed:
                    # 邮箱唯一 ID 优先：命中白名单的登录邮箱覆盖设备绑定与客户端手填 ID
                    eff_top_user = self._canonicalize_uid_from_cfg(top_email, cfg)
                else:
                    eff_top_user = dev_assigned_uid or self._canonicalize_uid_from_cfg(top_user, cfg)

                for item in events:
                    if not isinstance(item, dict):
                        skipped += 1
                        continue
                    ev_id = safe_str(item.get("event_id"), 128)
                    dev_id = safe_str(item.get("device_id") or top_device_id, 64)
                    raw_ev_uid = normalize_user_id(item.get("user_id") or top_user)
                    ev_email = safe_str(item.get("account_email") or top_email, 160).lower()
                    if ev_email:
                        if allowlist and not email_matches_allowlist(ev_email, allowlist):
                            skipped += 1
                            continue
                        uid = self._canonicalize_uid_from_cfg(ev_email, cfg)
                    elif dev_id and dev_id == top_device_id and eff_top_user:
                        uid = eff_top_user
                    elif dev_id:
                        dr = conn.execute("SELECT bound_user_id FROM devices WHERE device_id=?", (dev_id,)).fetchone()
                        uid = self._canonicalize_uid_from_cfg(dr["bound_user_id"], cfg) if (dr and normalize_user_id(dr["bound_user_id"])) else self._canonicalize_uid_from_cfg(raw_ev_uid, cfg)
                    else:
                        uid = self._canonicalize_uid_from_cfg(raw_ev_uid, cfg)
                    if not ev_id or not uid:
                        skipped += 1
                        continue
                    dev_name = safe_str(item.get("device_name") or top_device_name, 80)
                    ts = safe_int(item.get("timestamp"), default=now, minimum=0)
                    if ts <= 0:
                        ts = now
                    if billing_start_ts > 0 and ts < billing_start_ts:
                        skipped += 1
                        continue
                    month_str, date_str = ts_to_month_date(ts, tz)
                    model_raw = safe_str(item.get("model_name") or item.get("model_raw") or "unknown", 120)
                    model_enum = safe_int(item.get("model_enum"), 0)
                    in_tok = safe_int(item.get("input_tokens"), 0)
                    ca_tok = safe_int(item.get("cached_tokens"), 0)
                    th_tok = safe_int(item.get("thinking_tokens"), 0)
                    out_tok = safe_int(item.get("output_tokens"), 0)
                    ev_parser = safe_str(item.get("parser_mode") or parser_mode, 32)
                    if in_tok == 0 and ca_tok == 0 and out_tok == 0 and th_tok == 0:
                        skipped += 1
                        continue
                    # 防御性校正：若某些未来来源 output_tokens < thinking_tokens，不让数据出现负数
                    if out_tok < th_tok:
                        out_tok = th_tok

                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO usage_events (
                            event_id, user_id, device_id, device_name, ts, month_str, date_str,
                            model_raw, model_enum, input_tokens, cached_tokens, thinking_tokens,
                            output_tokens, parser_mode, created_ts, account_email
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            ev_id, uid, dev_id, dev_name, ts, month_str, date_str,
                            model_raw, model_enum, in_tok, ca_tok, th_tok,
                            out_tok, ev_parser, now, ev_email,
                        ),
                    )
                    if cur.rowcount == 1:
                        inserted += 1
                        if ts > max_event_ts:
                            max_event_ts = ts
                    else:
                        duplicated += 1
                    if uid and uid not in seen_report_uids:
                        seen_report_uids.append(uid)

                # 更新专属设备状态
                if top_device_id and eff_top_user:
                    prev = conn.execute(
                        "SELECT last_event_ts, total_events FROM devices WHERE device_id=?",
                        (top_device_id,),
                    ).fetchone()
                    prev_ev_ts = prev["last_event_ts"] if prev else 0
                    prev_total = prev["total_events"] if prev else 0
                    dev_acct_email = top_email if top_email_allowed else ""
                    conn.execute(
                        """
                        INSERT INTO devices (
                            device_id, user_id, device_name, os_info, client_version,
                            parser_mode, schema_warning, last_seen_ts, last_event_ts, total_events,
                            account_email
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(device_id) DO UPDATE SET
                            user_id=excluded.user_id,
                            device_name=CASE WHEN excluded.device_name<>'' THEN excluded.device_name ELSE devices.device_name END,
                            os_info=CASE WHEN excluded.os_info<>'' THEN excluded.os_info ELSE devices.os_info END,
                            client_version=CASE WHEN excluded.client_version<>'' THEN excluded.client_version ELSE devices.client_version END,
                            parser_mode=excluded.parser_mode,
                            schema_warning=excluded.schema_warning,
                            last_seen_ts=excluded.last_seen_ts,
                            last_event_ts=MAX(devices.last_event_ts, excluded.last_event_ts),
                            total_events=excluded.total_events,
                            account_email=CASE WHEN excluded.account_email<>'' THEN excluded.account_email ELSE devices.account_email END
                        """,
                        (
                            top_device_id,
                            eff_top_user,
                            top_device_name or top_device_id,
                            os_info,
                            client_version,
                            parser_mode,
                            schema_warning,
                            now,
                            max(prev_ev_ts, max_event_ts),
                            prev_total + inserted,
                            dev_acct_email,
                        ),
                    )

                # 可选：接收客户端上报的官方水位快照（若有，且受 quota_sync_allowed_emails 约束）
                quota_snap = payload.get("quota_remaining_pct")
                snap_identity = top_email or eff_top_user
                snap_allowed = (not quota_sync_allow) or bool(snap_identity and email_matches_allowlist(snap_identity, quota_sync_allow))
                if isinstance(quota_snap, dict) and snap_allowed:
                    for key, win_type in (("5h", "5h"), ("five_hour", "5h"), ("weekly", "weekly")):
                        if key in quota_snap and quota_snap[key] is not None:
                            pct = safe_float(quota_snap[key], -1.0)
                            if 0.0 <= pct <= 100.0:
                                conn.execute(
                                    """
                                    INSERT INTO quota_anchors (ts, window_type, reported_pct, source, reporter, note)
                                    VALUES (?,?,?,?,?,?)
                                    """,
                                    (now, win_type, round(pct, 2), "client_snapshot", top_user or top_device_id, ""),
                                )
                conn.commit()
            finally:
                conn.close()

        reg_uids = []
        if eff_top_user:
            reg_uids.append(eff_top_user)
        for su in seen_report_uids:
            if su not in reg_uids:
                reg_uids.append(su)
        if reg_uids:
            self._auto_register_members(reg_uids)

        client_meta = read_client_meta(self.client_path)
        plugin_meta = read_plugin_manifest(self.release_dir, self.client_path)
        latest_ver = plugin_meta["version"] if plugin_meta.get("available") else client_meta["version"]
        return {
            "ok": True,
            "inserted": inserted,
            "duplicated": duplicated,
            "skipped": skipped,
            "server_ts": now,
            "billing_start_ts": billing_start_ts,
            "assigned_user_id": eff_top_user,
            "allowed_account_emails": allowlist,
            "quota_sync_allowed_emails": quota_sync_allow,
            "backfill_since_ts": safe_int(qcfg.get("backfill_since_ts"), 0, minimum=0),
            "backfill_emails": normalize_email_patterns(qcfg.get("backfill_emails")),
            "shared_title_translate": self.get_shared_title_translate_public(cfg),
            "latest_client_version": latest_ver,
            "latest_client_sha256": client_meta["sha256"],
            "plugin_bundle_available": bool(plugin_meta.get("available")),
        }

    def get_shared_title_translate_public(self, cfg: dict = None) -> dict:
        c = cfg if isinstance(cfg, dict) else self.load_config()
        st = normalize_shared_title_config(c.get("shared_title_translate"))
        return {
            "available": bool(st["enabled"] and st["api_key"]),
            "provider": st["provider"],
            "model": st["model"],
        }

    def translate_shared_title(
        self,
        en_title: str = "",
        user_prompt: str = "",
        summary: str = "",
        model_override: str = "",
        timeout: int = 20,
    ) -> dict:
        cfg = self.load_config()
        st = normalize_shared_title_config(cfg.get("shared_title_translate"))
        if not st["enabled"] or not st["api_key"]:
            raise PermissionError("车队暂未开启共享标题翻译服务")

        context_parts = []
        et = safe_str(en_title, 200)
        up = safe_str(user_prompt, 320)
        sm = safe_str(summary, 320)
        if et:
            context_parts.append(f"英文参考：{et}")
        primary = up or sm
        if primary:
            context_parts.append(f"用户首句：{primary[:280]}")
        elif sm:
            context_parts.append(f"对话摘要：{sm[:280]}")
        if not context_parts:
            raise ValueError("缺少可用于翻译的标题或首句上下文")

        model = safe_str(model_override, 128) or st["model"]
        user_msg = "\n".join(context_parts) + "\n输出："
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": TITLE_SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            "temperature": 0.15,
            "max_tokens": 48,
            "enable_thinking": False,
        }
        req = urllib.request.Request(
            f"{st['api_base']}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {st['api_key']}",
                "Content-Type": "application/json",
                "User-Agent": f"ag-quota-pool-server/{SERVER_VERSION}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()[:200]
            except Exception:
                pass
            raise RuntimeError(f"共享翻译上游 HTTP {exc.code}: {detail or exc.reason}") from exc
        except Exception as exc:
            raise RuntimeError(f"共享翻译上游请求失败: {exc}") from exc

        content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        cleaned = clean_translated_title(content)
        if not cleaned or not TITLE_CJK_RE.search(cleaned):
            raise RuntimeError(f"共享翻译未返回有效中文标题: {content!r}")
        return {"ok": True, "title": cleaned, "model": model}

    def rename_device(self, device_id: str, new_name: str, user_id: str = "") -> dict:
        """为指定设备设置自定义名称（持久化在 custom_name 列，不被旧心跳覆盖）。"""
        did = safe_str(device_id, 64)
        cname = safe_str(new_name, 80)
        uid = safe_str(user_id, 64)
        if not did:
            raise ValueError("缺少 device_id")
        if not cname:
            raise ValueError("设备名称不能为空")
        now = utc_now_ts()
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT device_id FROM devices WHERE device_id=?", (did,)).fetchone()
                if row:
                    conn.execute(
                        "UPDATE devices SET custom_name=?, device_name=? WHERE device_id=?",
                        (cname, cname, did),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO devices (
                            device_id, user_id, device_name, custom_name, os_info,
                            client_version, parser_mode, schema_warning, last_seen_ts, last_event_ts, total_events
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (did, uid or "owner", cname, cname, "", "", "db", "", now, 0, 0),
                    )
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "device_id": did, "device_name": cname}

    def rename_member(self, user_id: str, display_name: str) -> dict:
        """修改成员显示名称并持久化至 server_config.json（支持别名与大小写无关匹配，不存在则登记）。"""
        uid = safe_str(user_id, 64)
        dname = safe_str(display_name, 64)
        if not uid:
            raise ValueError("缺少 user_id")
        if not dname:
            raise ValueError("成员名称不能为空")
        with self._cfg_lock:
            cfg = self.load_config()
            members = list(cfg.get("members") or [])
            uid_low = uid.lower()
            target_member = None
            for m in members:
                m_uid = safe_str(m.get("user_id"), 64)
                aliases = [safe_str(a, 64).lower() for a in (m.get("aliases") or []) if safe_str(a, 64)]
                if m_uid.lower() == uid_low or uid_low in aliases:
                    target_member = m
                    break
            if target_member is not None:
                target_member["display_name"] = dname
                canonical_uid = safe_str(target_member.get("user_id"), 64)
            else:
                canonical_uid = uid
                members.append({"user_id": uid, "display_name": dname, "exempt_fixed_seat": False, "seat_only": False})
            cfg["members"] = members
            self.save_config(cfg)
        return {"ok": True, "user_id": canonical_uid, "display_name": dname}

    def _build_identity_context(self, cfg: dict, conn: sqlite3.Connection) -> dict:
        """构建成员规范 ID、别名映射（大小写无关）与设备强绑定映射，实现多设备用量合一。"""
        member_order = []
        member_meta = {}
        alias_map = {}

        for m in cfg.get("members") or []:
            uid = safe_str(m.get("user_id"), 64)
            if not uid:
                continue
            canon = alias_map.get(uid.lower())
            if canon and canon in member_meta:
                continue
            raw_aliases = []
            seen_al = {uid.lower()}
            for a in m.get("aliases") or []:
                sa = safe_str(a, 64)
                if sa and sa.lower() not in seen_al:
                    seen_al.add(sa.lower())
                    raw_aliases.append(sa)
            member_order.append(uid)
            member_meta[uid] = {
                "user_id": uid,
                "display_name": safe_str(m.get("display_name") or uid, 64),
                "exempt_fixed_seat": bool(m.get("exempt_fixed_seat", False)),
                "seat_only": bool(m.get("seat_only", False)),
                "aliases": raw_aliases,
                "unlisted": False,
            }
            alias_map[uid.lower()] = uid
            for sa in raw_aliases:
                alias_map.setdefault(sa.lower(), uid)

        device_rows = conn.execute(
            """
            SELECT device_id, user_id, device_name, custom_name, bound_user_id, os_info, client_version,
                   parser_mode, schema_warning, last_seen_ts, last_event_ts, total_events
            FROM devices
            ORDER BY last_seen_ts DESC
            """
        ).fetchall()

        dev_name_map = {
            d["device_id"]: ((d["custom_name"] or "").strip() or (d["device_name"] or "").strip() or d["device_id"])
            for d in device_rows
        }
        dev_bound_map = {}
        for d in device_rows:
            b_raw = normalize_user_id(d["bound_user_id"])
            if b_raw:
                dev_bound_map[d["device_id"]] = alias_map.get(b_raw.lower(), b_raw)

        def resolve_uid(raw_uid: str, raw_did: str = "") -> str:
            u = normalize_user_id(raw_uid)
            if u and "@" in u:
                low = u.lower()
                if low in alias_map:
                    return alias_map[low]
                alias_map[low] = low
                return low
            did = safe_str(raw_did, 64)
            if did and did in dev_bound_map:
                return dev_bound_map[did]
            if not u:
                return ""
            low = u.lower()
            if low in alias_map:
                return alias_map[low]
            alias_map[low] = u
            return u

        return {
            "member_order": member_order,
            "member_meta": member_meta,
            "alias_map": alias_map,
            "device_rows": device_rows,
            "dev_name_map": dev_name_map,
            "dev_bound_map": dev_bound_map,
            "resolve_uid": resolve_uid,
        }

    def bind_device(self, device_id: str, target_user_id: str) -> dict:
        """将指定设备划归到目标成员唯一 ID，直接同步历史流水、设备表与水位记录。"""
        did = safe_str(device_id, 64)
        target = safe_str(target_user_id, 64)
        if not did:
            raise ValueError("缺少 device_id")
        if not target:
            raise ValueError("请选择目标成员 ID")

        cfg = self.load_config()
        resolved_target = self._canonicalize_uid_from_cfg(target, cfg)

        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT device_id, user_id FROM devices WHERE device_id=?", (did,)).fetchone()
                if not row:
                    raise ValueError(f"未找到设备 {did}")
                prev_uid = safe_str(row["user_id"], 64)
                conn.execute("UPDATE devices SET user_id=?, bound_user_id=? WHERE device_id=?", (resolved_target, resolved_target, did))
                conn.execute("UPDATE usage_events SET user_id=? WHERE device_id=?", (resolved_target, did))
                conn.execute("UPDATE quota_anchors SET user_id=? WHERE device_id=?", (resolved_target, did))
                conn.commit()

                prev_left_cnt = 0
                if prev_uid and prev_uid.lower() != resolved_target.lower():
                    d_cnt = conn.execute("SELECT COUNT(*) FROM devices WHERE LOWER(user_id)=?", (prev_uid.lower(),)).fetchone()[0]
                    e_cnt = conn.execute("SELECT COUNT(*) FROM usage_events WHERE LOWER(user_id)=?", (prev_uid.lower(),)).fetchone()[0]
                    prev_left_cnt = int(d_cnt) + int(e_cnt)
            finally:
                conn.close()

        if prev_uid and prev_uid.lower() != resolved_target.lower() and prev_left_cnt == 0:
            with self._cfg_lock:
                c2 = self.load_config()
                mems = list(c2.get("members") or [])
                new_mems = [
                    m for m in mems
                    if not (safe_str(m.get("user_id"), 64).lower() == prev_uid.lower() and bool(m.get("auto_registered", False)))
                ]
                if len(new_mems) != len(mems):
                    c2["members"] = new_mems
                    tmp_path = self.config_path.with_suffix(".json.tmp")
                    tmp_path.write_text(json.dumps(c2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp_path, self.config_path)
                    self._config = c2
                    self._cfg_mtime = self.config_path.stat().st_mtime

        return {"ok": True, "device_id": did, "user_id": resolved_target}

    def merge_member(self, source_user_id: str, target_user_id: str) -> dict:
        """将 source_user_id 直接合并入 target_user_id（库内统一改写为唯一目标 ID，名下设备保留独立）。"""
        src_raw = safe_str(source_user_id, 64)
        dst_raw = safe_str(target_user_id, 64)
        if not src_raw or not dst_raw:
            raise ValueError("源成员与目标成员 user_id 均不能为空")

        with self._cfg_lock:
            cfg = self.load_config()
            members = list(cfg.get("members") or [])

            def find_idx(uid_str: str) -> int:
                low = uid_str.lower()
                for idx, m in enumerate(members):
                    m_uid = safe_str(m.get("user_id"), 64)
                    if m_uid.lower() == low:
                        return idx
                return -1

            src_idx = find_idx(src_raw)
            dst_idx = find_idx(dst_raw)

            if dst_idx >= 0:
                dst_entry = copy.deepcopy(members[dst_idx])
                dst_canon = safe_str(dst_entry.get("user_id"), 64)
            else:
                dst_canon = dst_raw
                dst_entry = {"user_id": dst_canon, "display_name": dst_canon, "exempt_fixed_seat": False, "seat_only": False}

            src_canon = safe_str(members[src_idx].get("user_id"), 64) if src_idx >= 0 else src_raw
            if src_canon.lower() == dst_canon.lower():
                raise ValueError("源成员与目标成员相同，无需合并")

            if dst_idx >= 0:
                members[dst_idx] = dst_entry
            else:
                members.append(dst_entry)
            if src_idx >= 0:
                members = [m for i, m in enumerate(members) if i != src_idx]
            cfg["members"] = members

            src_lows = {src_raw.lower(), src_canon.lower()}
            cb = cfg.get("colab_buyout")
            if isinstance(cb, dict) and safe_str(cb.get("owner_user_id"), 64).lower() in src_lows:
                cb["owner_user_id"] = dst_canon
            for cl in cfg.get("cloud_credit_claims") or []:
                if isinstance(cl, dict) and safe_str(cl.get("user_id"), 64).lower() in src_lows:
                    cl["user_id"] = dst_canon

            self.save_config(cfg)

        with self._db_lock:
            conn = self._connect()
            try:
                for sl in src_lows:
                    conn.execute(
                        "UPDATE devices SET user_id=?, bound_user_id=? WHERE LOWER(user_id)=? OR LOWER(bound_user_id)=?",
                        (dst_canon, dst_canon, sl, sl),
                    )
                    conn.execute("UPDATE usage_events SET user_id=? WHERE LOWER(user_id)=?", (dst_canon, sl))
                    conn.execute("UPDATE quota_anchors SET user_id=? WHERE LOWER(user_id)=?", (dst_canon, sl))
                conn.commit()
            finally:
                conn.close()

        return {
            "ok": True,
            "source_user_id": src_canon,
            "target_user_id": dst_canon,
        }

    @staticmethod
    def _parse_reset_ts(val, now_ts: int) -> int:
        if val is None or val == "":
            return 0
        ts = 0
        if isinstance(val, (int, float)):
            ts = int(val)
        else:
            s = str(val).strip()
            if not s:
                return 0
            if s.isdigit():
                ts = int(s)
            else:
                try:
                    if s.endswith("Z"):
                        s = s[:-1] + "+00:00"
                    ts = int(dt.datetime.fromisoformat(s).timestamp())
                except Exception:
                    return 0
        if ts <= 0 or ts > int(now_ts) + 30 * 86400:
            return 0
        return ts

    def record_quota_calibration(
        self,
        pct_5h=None,
        pct_weekly=None,
        reporter: str = "admin",
        user_id: str = "",
        device_id: str = "",
        note: str = "",
        source: str = "manual_calibrate",
        ts: int = None,
        reset_at_5h=None,
        reset_at_weekly=None,
    ) -> dict:
        now = utc_now_ts() if ts is None else int(ts)
        recorded = []
        reset_map = {
            "5h": self._parse_reset_ts(reset_at_5h, now),
            "weekly": self._parse_reset_ts(reset_at_weekly, now),
        }
        with self._db_lock:
            conn = self._connect()
            try:
                for win_type, raw_val in (("5h", pct_5h), ("weekly", pct_weekly)):
                    if raw_val is None or raw_val == "":
                        continue
                    pct = safe_float(raw_val, -1.0)
                    if not (0.0 <= pct <= 100.0):
                        raise ValueError(f"{win_type} 百分比必须在 0~100 之间")
                    rts = reset_map.get(win_type, 0)
                    conn.execute(
                        """
                        INSERT INTO quota_anchors (ts, window_type, reported_pct, source, reporter, user_id, device_id, note, reset_at_ts)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            now,
                            win_type,
                            round(pct, 2),
                            safe_str(source, 32),
                            safe_str(reporter, 64),
                            safe_str(user_id, 64),
                            safe_str(device_id, 64),
                            safe_str(note, 160),
                            rts,
                        ),
                    )
                    item = {"window_type": win_type, "reported_pct": round(pct, 2)}
                    if rts > 0:
                        item["reset_at_ts"] = rts
                    recorded.append(item)
                if not recorded:
                    raise ValueError("至少需要提供 5 小时或周剩余百分比之一")
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "ts": now, "source": source, "recorded": recorded}

    def reset_quota_window(
        self,
        window: str = "both",
        confirm_text: str = "",
        reporter: str = "member",
        user_id: str = "",
        device_id: str = "",
        note: str = "",
        ts: int = None,
    ) -> dict:
        """手动重置 5h / 周水位至 100%，强制校验用户输入「确认」二字防止误操作。"""
        if str(confirm_text or "").strip() != "确认":
            raise ValueError("重置失败：必须完整输入「确认」二字才能执行重置")
        w = safe_str(window or "both", 16).lower()
        if w not in ("5h", "weekly", "both"):
            raise ValueError("window 仅支持 5h、weekly 或 both")
        return self.record_quota_calibration(
            pct_5h=100.0 if w in ("5h", "both") else None,
            pct_weekly=100.0 if w in ("weekly", "both") else None,
            reporter=reporter,
            user_id=user_id,
            device_id=device_id,
            note=note or f"手动重置({w})",
            source="manual_reset",
            ts=ts,
        )

    def _sum_billable_usd(self, conn: sqlite3.Connection, start_ts: int, end_ts: int, cfg: dict) -> float:
        total = 0.0
        for row in conn.execute(
            """
            SELECT model_raw, model_enum, input_tokens, cached_tokens, output_tokens
            FROM usage_events
            WHERE ts > ? AND ts <= ?
            """,
            (int(start_ts), int(end_ts)),
        ):
            rule = resolve_model_pricing(row["model_raw"], row["model_enum"], cfg)
            total += compute_event_usd(row["input_tokens"], row["cached_tokens"], row["output_tokens"], rule)
        return total

    def _resolve_actor_label(self, user_id: str, device_id: str, fallback: str, member_meta: dict, dev_name_map: dict) -> dict:
        uid = safe_str(user_id, 64)
        did = safe_str(device_id, 64)
        m_name = member_meta.get(uid, {}).get("display_name") if uid else ""
        d_name = dev_name_map.get(did) if did else ""
        if m_name and d_name:
            label = f"{m_name} · {d_name}"
        elif m_name:
            label = m_name
        elif d_name:
            label = d_name
        else:
            label = safe_str(fallback, 80) or "成员"
        return {
            "user_id": uid,
            "display_name": m_name or uid or safe_str(fallback, 64) or "成员",
            "device_id": did,
            "device_name": d_name,
            "label": label,
        }

    def _compute_triggered_cycle_window(
        self,
        conn: sqlite3.Connection,
        cfg: dict,
        now: int,
        wkey: str,
        wsec: int,
        cfg_cap_usd: float,
        base_usd: float,
        mult: float,
        drop_thresh: float,
        auto_learn: bool,
        lookback_days: int,
        refresh_fmt: str,
        tz: dt.timezone,
        member_meta: dict,
        dev_name_map: dict,
        resolve_uid=None,
    ) -> tuple:
        """统一周期窗口状态机（适用于 5h 与 7d 周额度）：
        无人使用或周期过期后保持 100% 满血待机，首次计费调用开始计时，过 wsec 后自动刷新。
        """
        if resolve_uid is None:
            resolve_uid = lambda u, d="": safe_str(u, 64)
        win_alerts = []
        anchors = conn.execute(
            """
            SELECT id, ts, reported_pct, source, reporter, user_id, device_id, note, COALESCE(reset_at_ts, 0) AS reset_at_ts
            FROM quota_anchors
            WHERE window_type=? AND ts <= ?
            ORDER BY ts DESC, id DESC
            LIMIT 20
            """,
            (wkey, int(now)),
        ).fetchall()

        latest_billable_ts = 0
        for r_chk in conn.execute(
            """
            SELECT ts, model_raw, model_enum, input_tokens, cached_tokens, output_tokens
            FROM usage_events
            WHERE ts > ? AND ts <= ?
            ORDER BY ts DESC
            """,
            (int(now - wsec), int(now)),
        ):
            rule_chk = resolve_model_pricing(r_chk["model_raw"], r_chk["model_enum"], cfg)
            if compute_event_usd(r_chk["input_tokens"], r_chk["cached_tokens"], r_chk["output_tokens"], rule_chk) > 0:
                latest_billable_ts = int(r_chk["ts"])
                break

        cycle_start = 0
        cycle_end = 0
        cycle_usd = 0.0
        cycle_active = False
        member_usd = {}
        last_reset_ts = 0

        reset_row = conn.execute(
            """
            SELECT ts FROM quota_anchors
            WHERE window_type=? AND source='manual_reset' AND ts <= ?
            ORDER BY ts DESC, id DESC LIMIT 1
            """,
            (wkey, int(now)),
        ).fetchone()
        if reset_row:
            last_reset_ts = int(reset_row["ts"])
        billing_start_ts = safe_int(cfg.get("billing_start_ts"), 0, minimum=0)
        if billing_start_ts > last_reset_ts and billing_start_ts <= now:
            last_reset_ts = billing_start_ts
        prev_cycle_end = last_reset_ts

        # 若校准锚点携带官方真实重置时间（如 mgy 返回的 Google reset_time），优先对齐官方周期边界
        official_anchor = next(
            (
                a for a in anchors
                if a["source"] != "manual_reset"
                and int(a["ts"]) >= last_reset_ts
                and int(a["reset_at_ts"] or 0) > 0
            ),
            None,
        )
        official_reset_ts = int(official_anchor["reset_at_ts"] or 0) if official_anchor is not None else 0
        official_active = (
            official_anchor is not None
            and now < official_reset_ts <= (now + wsec + 3600)
            and float(official_anchor["reported_pct"]) < 100.0
        )

        if official_active:
            cycle_end = official_reset_ts
            cycle_start = max(last_reset_ts, official_reset_ts - wsec)
            cycle_active = True
            prev_cycle_end = max(prev_cycle_end, cycle_start)
            for ev in conn.execute(
                """
                SELECT ts, user_id, device_id, model_raw, model_enum, input_tokens, cached_tokens, output_tokens
                FROM usage_events
                WHERE ts >= ? AND ts <= ?
                ORDER BY ts ASC, rowid ASC
                """,
                (int(cycle_start), int(now)),
            ):
                rule_ev = resolve_model_pricing(ev["model_raw"], ev["model_enum"], cfg)
                usd_ev = compute_event_usd(ev["input_tokens"], ev["cached_tokens"], ev["output_tokens"], rule_ev)
                if usd_ev <= 0:
                    continue
                u_ev = resolve_uid(ev["user_id"], ev["device_id"])
                cycle_usd += usd_ev
                member_usd[u_ev] = member_usd.get(u_ev, 0.0) + usd_ev
        else:
            event_floor = last_reset_ts
            if official_reset_ts > last_reset_ts and official_reset_ts <= now:
                event_floor = max(event_floor, official_reset_ts)
                prev_cycle_end = max(prev_cycle_end, official_reset_ts)

            if latest_billable_ts > 0 and latest_billable_ts >= event_floor:
                lookback_start = max(event_floor, now - lookback_days * 86400)
                for ev in conn.execute(
                    """
                    SELECT ts, user_id, device_id, model_raw, model_enum, input_tokens, cached_tokens, output_tokens
                    FROM usage_events
                    WHERE ts >= ? AND ts <= ?
                    ORDER BY ts ASC, rowid ASC
                    """,
                    (int(lookback_start), int(now)),
                ):
                    ev_ts = int(ev["ts"])
                    rule_ev = resolve_model_pricing(ev["model_raw"], ev["model_enum"], cfg)
                    usd_ev = compute_event_usd(ev["input_tokens"], ev["cached_tokens"], ev["output_tokens"], rule_ev)
                    if usd_ev <= 0:
                        continue
                    u_ev = resolve_uid(ev["user_id"], ev["device_id"])
                    if cycle_start == 0 or ev_ts >= cycle_end:
                        if cycle_end > 0:
                            prev_cycle_end = max(prev_cycle_end, cycle_end)
                        cycle_start = ev_ts
                        cycle_end = ev_ts + wsec
                        cycle_usd = usd_ev
                        member_usd = {u_ev: usd_ev}
                    else:
                        cycle_usd += usd_ev
                        member_usd[u_ev] = member_usd.get(u_ev, 0.0) + usd_ev

                if cycle_start > 0 and now < cycle_end:
                    cycle_active = True
                else:
                    if cycle_end > 0:
                        prev_cycle_end = max(prev_cycle_end, cycle_end)
                    cycle_start = 0
                    cycle_end = 0
                    cycle_usd = 0.0
                    member_usd = {}

        effective_cap = cfg_cap_usd
        cap_source = "config"
        valid_anchors = [
            a for a in anchors
            if 0 <= (now - a["ts"]) < wsec
            and (a["ts"] >= prev_cycle_end or a["source"] == "manual_reset")
        ]
        latest_valid = valid_anchors[0] if valid_anchors else None

        inferred = None
        missing_report_info = None
        wlabel = "5小时" if wkey == "5h" else "周"
        if cycle_active and len(valid_anchors) >= 2 and valid_anchors[0]["source"] != "manual_reset":
            curr_a, prev_a = valid_anchors[0], valid_anchors[1]
            span = curr_a["ts"] - prev_a["ts"]
            drop = float(prev_a["reported_pct"]) - float(curr_a["reported_pct"])
            if 0 < span < wsec and drop >= 5.0:
                p_usd = self._sum_billable_usd(conn, prev_a["ts"], curr_a["ts"], cfg)
                if p_usd >= 0.05:
                    inf_cap = round(p_usd / (drop / 100.0), 2)
                    inferred = {
                        "method": "anchor_span",
                        "sample_drop_pct": round(drop, 1),
                        "sample_usd": round(p_usd, 4),
                        "inferred_pool_usd": inf_cap,
                        "inferred_pro_baseline_usd": round(inf_cap / mult, 2),
                    }
                if drop >= 10.0:
                    exp_drop = (p_usd / effective_cap) * 100.0
                    if (drop - exp_drop) >= drop_thresh or (drop >= 15.0 and p_usd < 0.01):
                        missing_report_info = {
                            "reason": "anchor_span",
                            "unreported_pct": round(max(0.0, drop - exp_drop), 1),
                            "actual_drop_pct": round(drop, 1),
                            "expected_drop_pct": round(exp_drop, 1),
                            "reported_usd": round(p_usd, 4),
                        }
                        win_alerts.append(
                            {
                                "severity": "warning",
                                "code": f"missing_report_{wkey}",
                                "message": (
                                    f"🚨【漏报预警】{wlabel}窗口水位实际下降 {drop:.1f}%，"
                                    f"但期间入库 Token 仅折算下降 {exp_drop:.1f}%（${p_usd:.2f}），"
                                    "存在未上报消耗，请排查未装插件或离线设备。"
                                ),
                            }
                        )
        if inferred is None and cycle_active and latest_valid is not None and latest_valid["source"] != "manual_reset":
            used_pct = 100.0 - float(latest_valid["reported_pct"])
            a_usd = self._sum_billable_usd(conn, cycle_start - 1, latest_valid["ts"], cfg)
            if 8.0 <= used_pct <= 95.0 and a_usd >= 0.05:
                inf_cap = round(a_usd / (used_pct / 100.0), 2)
                inferred = {
                    "method": "cycle_anchor",
                    "sample_drop_pct": round(used_pct, 1),
                    "sample_usd": round(a_usd, 4),
                    "inferred_pool_usd": inf_cap,
                    "inferred_pro_baseline_usd": round(inf_cap / mult, 2),
                }
        if missing_report_info is None and cycle_active and latest_valid is not None and latest_valid["source"] != "manual_reset":
            used_pct = 100.0 - float(latest_valid["reported_pct"])
            a_usd = self._sum_billable_usd(conn, cycle_start - 1, latest_valid["ts"], cfg)
            exp_used_pct = (a_usd / effective_cap) * 100.0
            if (used_pct - exp_used_pct) >= drop_thresh or (used_pct >= 10.0 and a_usd < 0.01):
                missing_report_info = {
                    "reason": "cycle_anchor",
                    "unreported_pct": round(max(0.0, used_pct - exp_used_pct), 1),
                    "actual_drop_pct": round(used_pct, 1),
                    "expected_drop_pct": round(exp_used_pct, 1),
                    "reported_usd": round(a_usd, 4),
                }
                win_alerts.append(
                    {
                        "severity": "warning",
                        "code": f"missing_report_{wkey}",
                        "message": (
                            f"🚨【漏报预警】当前{wlabel}周期官方水位已消耗 {used_pct:.1f}%（剩 {float(latest_valid['reported_pct']):.1f}%），"
                            f"但期间入库 Token 仅折算 {exp_used_pct:.1f}%（${a_usd:.2f}），"
                            f"存在约 {max(0.0, used_pct - exp_used_pct):.1f}% 未统计消耗，请排查未装插件或离线设备。"
                        ),
                    }
                )
        if not cycle_active and latest_valid is not None and latest_valid["source"] != "manual_reset":
            idle_drop = 100.0 - float(latest_valid["reported_pct"])
            idle_thresh = max(1.0, min(5.0, drop_thresh))
            if idle_drop >= idle_thresh:
                missing_report_info = {
                    "reason": "idle_drop",
                    "unreported_pct": round(idle_drop, 1),
                    "actual_drop_pct": round(idle_drop, 1),
                    "expected_drop_pct": 0.0,
                    "reported_usd": 0.0,
                }
                win_alerts.append(
                    {
                        "severity": "warning",
                        "code": f"missing_report_{wkey}",
                        "message": (
                            f"🚨【疑似未装插件消耗】当前{wlabel}窗口插件记录消耗 $0.00（无人上报），"
                            f"但官方水位已降至 {float(latest_valid['reported_pct']):.1f}%（掉了 {idle_drop:.1f}%），"
                            "极可能有成员未安装插件或后台采集未运行！"
                        ),
                    }
                )
        if auto_learn and inferred is not None:
            cand_cap = float(inferred["inferred_pool_usd"])
            if max(1.0, cfg_cap_usd * 0.25) <= cand_cap <= cfg_cap_usd * 10.0 and float(inferred["sample_usd"]) >= 1.0:
                effective_cap = cand_cap
                cap_source = "auto_calibrated"

        if not cycle_active:
            if latest_valid is not None and latest_valid["source"] != "manual_reset" and float(latest_valid["reported_pct"]) < 100.0:
                est_pct = max(0.0, min(100.0, float(latest_valid["reported_pct"])))
                mode = "anchored"
                actor = self._resolve_actor_label(
                    resolve_uid(latest_valid["user_id"], latest_valid["device_id"]),
                    latest_valid["device_id"],
                    latest_valid["reporter"],
                    member_meta,
                    dev_name_map,
                )
                anchor_info = {
                    "ts": latest_valid["ts"],
                    "reported_pct": latest_valid["reported_pct"],
                    "source": latest_valid["source"],
                    "reporter": actor["label"],
                    "user_id": actor["user_id"],
                    "display_name": actor["display_name"],
                    "device_id": actor["device_id"],
                    "device_name": actor["device_name"],
                    "delta_usd_since_anchor": 0.0,
                }
            else:
                est_pct = 100.0
                mode = "reset" if (latest_valid is not None and latest_valid["source"] == "manual_reset") else "idle_full"
                anchor_info = None
                if latest_valid is not None and latest_valid["source"] == "manual_reset":
                    actor = self._resolve_actor_label(
                        resolve_uid(latest_valid["user_id"], latest_valid["device_id"]),
                        latest_valid["device_id"],
                        latest_valid["reporter"],
                        member_meta,
                        dev_name_map,
                    )
                    anchor_info = {
                        "ts": latest_valid["ts"],
                        "reported_pct": latest_valid["reported_pct"],
                        "source": latest_valid["source"],
                        "reporter": actor["label"],
                        "user_id": actor["user_id"],
                        "display_name": actor["display_name"],
                        "device_id": actor["device_id"],
                        "device_name": actor["device_name"],
                        "delta_usd_since_anchor": 0.0,
                    }
            refresh_in_sec = 0
            refresh_at_str = ""
        else:
            if latest_valid is not None and latest_valid["source"] != "manual_reset":
                delta_usd = self._sum_billable_usd(conn, latest_valid["ts"], now, cfg)
                est_pct = max(0.0, min(100.0, float(latest_valid["reported_pct"]) - (delta_usd / effective_cap) * 100.0))
                mode = "anchored"
                actor = self._resolve_actor_label(
                    resolve_uid(latest_valid["user_id"], latest_valid["device_id"]),
                    latest_valid["device_id"],
                    latest_valid["reporter"],
                    member_meta,
                    dev_name_map,
                )
                anchor_info = {
                    "ts": latest_valid["ts"],
                    "reported_pct": latest_valid["reported_pct"],
                    "source": latest_valid["source"],
                    "reporter": actor["label"],
                    "user_id": actor["user_id"],
                    "display_name": actor["display_name"],
                    "device_id": actor["device_id"],
                    "device_name": actor["device_name"],
                    "delta_usd_since_anchor": round(delta_usd, 4),
                }
            else:
                est_pct = max(0.0, min(100.0, 100.0 - (cycle_usd / effective_cap) * 100.0))
                mode = "active_cycle"
                anchor_info = None
            refresh_in_sec = max(0, cycle_end - now)
            refresh_at_str = dt.datetime.fromtimestamp(cycle_end, tz=tz).strftime(refresh_fmt)

        burn_rate = None
        if cycle_active and effective_cap > 0:
            rate_cap_sec = 3600 if wkey == "5h" else 4 * 3600
            active_elapsed = max(300, now - cycle_start) if cycle_start > 0 else rate_cap_sec
            lookback_sec = min(rate_cap_sec, active_elapsed)
            recent_usd = self._sum_billable_usd(conn, now - lookback_sec - 1, now, cfg)
            pct_per_hour = round(((recent_usd / effective_cap) * 100.0) / (lookback_sec / 3600.0), 2)
            usd_per_hour = round(recent_usd / (lookback_sec / 3600.0), 4)
            runway_hours = None
            runway_sec = None
            will_exhaust = False
            if pct_per_hour >= 0.05 and est_pct > 0:
                runway_sec = int((est_pct / pct_per_hour) * 3600)
                runway_hours = round(est_pct / pct_per_hour, 1)
                will_exhaust = bool(refresh_in_sec > 0 and runway_sec < refresh_in_sec)
            burn_rate = {
                "pct_per_hour": pct_per_hour,
                "usd_per_hour": usd_per_hour,
                "lookback_sec": int(lookback_sec),
                "runway_hours": runway_hours,
                "runway_sec": runway_sec,
                "will_exhaust_before_reset": will_exhaust,
            }

        win_obj = {
            "remaining_pct": round(est_pct, 1),
            "window_usd": round(cycle_usd, 4),
            "raw_window_usd": round(cycle_usd, 4),
            "pool_capacity_usd": round(effective_cap, 2),
            "configured_capacity_usd": round(cfg_cap_usd, 2),
            "capacity_source": cap_source,
            "pro_baseline_usd": round(base_usd, 2),
            "mode": mode,
            "cycle_active": cycle_active,
            "cycle_start_ts": cycle_start,
            "cycle_end_ts": cycle_end,
            "refresh_in_sec": refresh_in_sec,
            "refresh_at_str": refresh_at_str,
            "reset_ts": last_reset_ts,
            "light": quota_light(est_pct),
            "anchor": anchor_info,
            "inferred_capacity": inferred,
            "missing_report": missing_report_info,
            "burn_rate": burn_rate,
        }
        return win_obj, member_usd if cycle_active else {}, win_alerts

    def _build_quota_status(
        self,
        conn: sqlite3.Connection,
        cfg: dict,
        now: int,
        member_meta: dict = None,
        dev_name_map: dict = None,
        resolve_uid=None,
    ) -> tuple:
        member_meta = member_meta or {}
        dev_name_map = dev_name_map or {}
        qcfg = cfg.get("quota_pool") or {}
        mult = max(0.01, safe_float(qcfg.get("tier_multiplier"), 1.0))
        base_5h = max(0.1, safe_float(qcfg.get("pro_baseline_5h_usd"), 43.0))
        base_week = max(0.1, safe_float(qcfg.get("pro_baseline_weekly_usd"), 200.0))
        drop_thresh = max(1.0, safe_float(qcfg.get("missing_report_drop_threshold_pct"), 15.0))
        # 默认锁定 5h 与周池子上限：仅管理员通过 /api/config 修改上限，成员校准不自动覆写容量
        lock_cap_admin = bool(qcfg.get("lock_capacity_to_admin", True))
        auto_learn = (not lock_cap_admin) and bool(qcfg.get("auto_calibrate_capacity", False))
        warn_5h_pct = max(1.0, safe_float(qcfg.get("member_5h_warn_pct"), 50.0))
        limit_5h_pct = max(warn_5h_pct, safe_float(qcfg.get("member_5h_limit_pct"), 75.0))
        tz = get_tz(cfg)

        windows = {}
        alerts = []
        member_cycle_maps = {}
        specs = (
            ("5h", WINDOW_5H_SEC, base_5h * mult, base_5h, 14, "%H:%M"),
            ("weekly", WINDOW_WEEK_SEC, base_week * mult, base_week, 90, "%m-%d %H:%M"),
        )
        for wkey, wsec, cfg_cap_usd, base_usd, lookback_days, refresh_fmt in specs:
            wobj, musd, wal = self._compute_triggered_cycle_window(
                conn=conn,
                cfg=cfg,
                now=now,
                wkey=wkey,
                wsec=wsec,
                cfg_cap_usd=cfg_cap_usd,
                base_usd=base_usd,
                mult=mult,
                drop_thresh=drop_thresh,
                auto_learn=auto_learn,
                lookback_days=lookback_days,
                refresh_fmt=refresh_fmt,
                tz=tz,
                member_meta=member_meta,
                dev_name_map=dev_name_map,
                resolve_uid=resolve_uid,
            )
            windows[wkey] = wobj
            member_cycle_maps[wkey] = musd
            alerts.extend(wal)

        worst_pct = min(windows["5h"]["remaining_pct"], windows["weekly"]["remaining_pct"])
        overall_light = quota_light(worst_pct)
        last_update_ts = conn.execute("SELECT MAX(ts) FROM usage_events").fetchone()[0] or 0
        last_anchor_ts = conn.execute("SELECT MAX(ts) FROM quota_anchors").fetchone()[0] or 0

        # 5h 临近刷新清仓 + 夜间闲时错峰智能提示
        off_peak_start = safe_int(qcfg.get("off_peak_start_hour"), 1, minimum=0) % 24
        off_peak_end = safe_int(qcfg.get("off_peak_end_hour"), 8, minimum=0) % 24
        clearance_min = max(5, safe_int(qcfg.get("clearance_before_reset_min"), 60, minimum=1))
        clearance_rem_pct = max(5.0, min(95.0, safe_float(qcfg.get("clearance_min_remaining_pct"), 35.0)))
        local_hour = dt.datetime.fromtimestamp(int(now), tz=tz).hour
        if off_peak_start < off_peak_end:
            is_off_peak = off_peak_start <= local_hour < off_peak_end
        elif off_peak_start > off_peak_end:
            is_off_peak = (local_hour >= off_peak_start) or (local_hour < off_peak_end)
        else:
            is_off_peak = False

        fh_win = windows["5h"]
        fh_rem_pct = float(fh_win.get("remaining_pct", 100.0))
        fh_refresh_sec = int(fh_win.get("refresh_in_sec", 0))
        is_clearance = bool(
            fh_win.get("cycle_active")
            and 0 < fh_refresh_sec <= clearance_min * 60
            and fh_rem_pct >= clearance_rem_pct
        )
        if is_clearance:
            rem_min = max(1, (fh_refresh_sec + 59) // 60)
            smart_hint = {
                "mode": "clearance",
                "relaxed_50": True,
                "title": "🔥 临近刷新 · 放开清仓",
                "message": (
                    f"距 5h 刷新仅剩 {rem_min} 分钟且余量仍有 {fh_rem_pct:.1f}%，过期作废，"
                    f"在岗成员可放心多用（暂不卡 {warn_5h_pct:.0f}% 常规线，仍建议守住 {limit_5h_pct:.0f}% 红线）。"
                ),
            }
        elif is_off_peak and fh_rem_pct >= 25.0:
            smart_hint = {
                "mode": "off_peak",
                "relaxed_50": True,
                "title": f"🌙 夜间错峰 ({off_peak_start:02d}:00–{off_peak_end:02d}:00)",
                "message": (
                    f"当前为夜间闲时错峰时段且 5h 余量充裕（{fh_rem_pct:.1f}%），"
                    f"可适当放宽 {warn_5h_pct:.0f}% 常规线（仍建议不超过 {limit_5h_pct:.0f}% 红线）。"
                ),
            }
        else:
            smart_hint = {
                "mode": "normal",
                "relaxed_50": False,
                "title": "",
                "message": "",
            }
        fh_win["smart_hint"] = smart_hint

        # 单人 5 小时滚动消耗防撞墙统计（跟随当前 5h 触发周期，过期自动归零；50% 常规线 / 75% 报备红线）
        fh_cap = max(0.01, float(fh_win["pool_capacity_usd"]))
        member_5h_usd = member_cycle_maps.get("5h") or {}

        member_5h_usage = {}
        for uid, usd5 in sorted(member_5h_usd.items(), key=lambda x: -x[1]):
            pct5 = (usd5 / fh_cap) * 100.0
            dname = member_meta.get(uid, {}).get("display_name") or uid
            if pct5 >= limit_5h_pct:
                st5 = "limit"
                alerts.append(
                    {
                        "severity": "warning",
                        "code": f"member_5h_limit_{uid}",
                        "message": (
                            f"成员 {dname} 近 5h 已占用 5h 池额度的 {pct5:.1f}%"
                            f"（达到 {limit_5h_pct:.0f}% 报备上限），请立即错峰或暂停并发！"
                        ),
                    }
                )
            elif pct5 >= warn_5h_pct:
                if smart_hint["relaxed_50"]:
                    st5 = "relaxed"
                    scene_lbl = "临近刷新清仓窗口" if smart_hint["mode"] == "clearance" else "夜间闲时错峰时段"
                    alerts.append(
                        {
                            "severity": "info",
                            "code": f"member_5h_relaxed_{uid}",
                            "message": (
                                f"成员 {dname} 近 5h 已占用 {pct5:.1f}%（当前为{scene_lbl}，可放宽 {warn_5h_pct:.0f}% 常规线，"
                                f"注意别超过 {limit_5h_pct:.0f}% 红线即可）。"
                            ),
                        }
                    )
                else:
                    st5 = "warn"
                    alerts.append(
                        {
                            "severity": "warning",
                            "code": f"member_5h_warn_{uid}",
                            "message": (
                                f"成员 {dname} 近 5h 已占用 5h 池额度的 {pct5:.1f}%"
                                f"（超过 {warn_5h_pct:.0f}% 常规线），如需继续请在群内报备（可放宽至 {limit_5h_pct:.0f}%）。"
                            ),
                        }
                    )
            else:
                st5 = "ok"
            member_5h_usage[uid] = {
                "api_usd": round(usd5, 4),
                "share_pct": round(pct5, 1),
                "status": st5,
            }

        quota_obj = {
            "tier_name": safe_str(qcfg.get("tier_name") or f"Ultra {mult:g}x", 80),
            "tier_multiplier": mult,
            "allow_member_calibrate": bool(qcfg.get("allow_member_calibrate", True)),
            "lock_capacity_to_admin": lock_cap_admin,
            "allowed_account_emails": normalize_email_patterns(qcfg.get("allowed_account_emails")),
            "quota_sync_allowed_emails": normalize_email_patterns(qcfg.get("quota_sync_allowed_emails")),
            "member_5h_warn_pct": warn_5h_pct,
            "member_5h_limit_pct": limit_5h_pct,
            "off_peak_start_hour": off_peak_start,
            "off_peak_end_hour": off_peak_end,
            "clearance_before_reset_min": clearance_min,
            "clearance_min_remaining_pct": clearance_rem_pct,
            "member_5h_usage": member_5h_usage,
            "overall_light": overall_light,
            "last_updated_ts": max(last_update_ts, last_anchor_ts),
            "five_hour": windows["5h"],
            "weekly": windows["weekly"],
        }
        return quota_obj, alerts

    def build_dashboard(self, month: str = None, now: int = None) -> dict:
        cfg = self.load_config()
        now_ts = utc_now_ts() if now is None else int(now)
        target_month = safe_str(month, 7) or current_month_str(cfg)
        if not re.match(r"^\d{4}-\d{2}$", target_month):
            target_month = current_month_str(cfg)

        currency = safe_str(cfg.get("currency") or "USD", 12).upper()
        monthly_bill = max(0.0, safe_float(cfg.get("monthly_bill_amount"), 199.99))
        fx_cny = max(0.0001, safe_float(cfg.get("exchange_rate_cny"), 7.25))
        cur_month = current_month_str(cfg)
        tz = get_tz(cfg)
        billing_start_ts = safe_int(cfg.get("billing_start_ts"), 0, minimum=0)
        billing_start_month = ts_to_month_date(billing_start_ts, tz)[0] if billing_start_ts > 0 else ""
        billing_start_str = (
            dt.datetime.fromtimestamp(billing_start_ts, tz=tz).strftime("%Y-%m-%d %H:%M")
            if billing_start_ts > 0
            else ""
        )

        with self._db_lock:
            conn = self._connect()
            try:
                id_ctx = self._build_identity_context(cfg, conn)
                member_order = id_ctx["member_order"]
                member_meta = id_ctx["member_meta"]
                device_rows = id_ctx["device_rows"]
                dev_name_map = id_ctx["dev_name_map"]
                dev_bound_map = id_ctx["dev_bound_map"]
                resolve_uid = id_ctx["resolve_uid"]

                if billing_start_ts > 0 and target_month == billing_start_month:
                    month_rows = conn.execute(
                        """
                        SELECT event_id, user_id, device_id, device_name, ts, date_str,
                               model_raw, model_enum, input_tokens, cached_tokens,
                               thinking_tokens, output_tokens, parser_mode
                        FROM usage_events
                        WHERE month_str=? AND ts >= ?
                        ORDER BY ts ASC
                        """,
                        (target_month, billing_start_ts),
                    ).fetchall()
                else:
                    month_rows = conn.execute(
                        """
                        SELECT event_id, user_id, device_id, device_name, ts, date_str,
                               model_raw, model_enum, input_tokens, cached_tokens,
                               thinking_tokens, output_tokens, parser_mode
                        FROM usage_events
                        WHERE month_str=?
                        ORDER BY ts ASC
                        """,
                        (target_month,),
                    ).fetchall()

                available_months = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT month_str FROM usage_events ORDER BY month_str DESC"
                    ).fetchall()
                ]
                if target_month not in available_months:
                    available_months.insert(0, target_month)

                quota_obj, alerts = self._build_quota_status(
                    conn,
                    cfg,
                    now_ts,
                    member_meta=member_meta,
                    dev_name_map=dev_name_map,
                    resolve_uid=resolve_uid,
                )

                # 区分「最近同步」「最近校准」「最近重置」以及合并动态日志
                recent_anchors = conn.execute(
                    """
                    SELECT id, ts, window_type, reported_pct, source, reporter, user_id, device_id, note
                    FROM quota_anchors
                    ORDER BY ts DESC, id DESC
                    LIMIT 16
                    """
                ).fetchall()
                weekly_reset_row = conn.execute(
                    """
                    SELECT id, ts, window_type, reported_pct, source, reporter, user_id, device_id, note
                    FROM quota_anchors
                    WHERE window_type='weekly' AND source='manual_reset' AND ts <= ?
                    ORDER BY ts DESC, id DESC
                    LIMIT 1
                    """,
                    (now_ts,),
                ).fetchone()
            finally:
                conn.close()

        # 构造 activity（明确区分：谁同步了数据 vs 谁校准/重置了水位）
        last_sync = None
        if device_rows:
            top_d = max(device_rows, key=lambda x: (int(x["last_seen_ts"] or 0), int(x["last_event_ts"] or 0)))
            if int(top_d["last_seen_ts"] or 0) > 0:
                eff_top_uid = resolve_uid(top_d["user_id"], top_d["device_id"])
                s_actor = self._resolve_actor_label(eff_top_uid, top_d["device_id"], top_d["user_id"], member_meta, dev_name_map)
                last_sync = {
                    "ts": int(top_d["last_seen_ts"] or 0),
                    "last_event_ts": int(top_d["last_event_ts"] or 0),
                    "user_id": s_actor["user_id"],
                    "display_name": s_actor["display_name"],
                    "device_id": s_actor["device_id"],
                    "device_name": s_actor["device_name"],
                    "label": s_actor["label"],
                }

        # 同一次提交（同 ts + source）的 5h/weekly 合并成一条易读动态
        grouped_anchor_events = []
        seen_groups = {}
        for a in recent_anchors:
            a_uid = resolve_uid(a["user_id"], a["device_id"])
            gkey = (int(a["ts"]), str(a["source"]), str(a_uid or a["reporter"]))
            if gkey not in seen_groups:
                actor = self._resolve_actor_label(a_uid, a["device_id"], a["reporter"], member_meta, dev_name_map)
                ev = {
                    "action": "reset" if a["source"] == "manual_reset" else "calibrate",
                    "source": a["source"],
                    "ts": int(a["ts"]),
                    "user_id": actor["user_id"],
                    "display_name": actor["display_name"],
                    "device_id": actor["device_id"],
                    "device_name": actor["device_name"],
                    "label": actor["label"],
                    "windows": {},
                    "note": a["note"] or "",
                }
                seen_groups[gkey] = ev
                grouped_anchor_events.append(ev)
            seen_groups[gkey]["windows"][a["window_type"]] = float(a["reported_pct"])

        last_calibration = next((e for e in grouped_anchor_events if e["action"] == "calibrate"), None)
        last_reset = next((e for e in grouped_anchor_events if e["action"] == "reset"), None)
        last_weekly_reset = next(
            (e for e in grouped_anchor_events if e["action"] == "reset" and "weekly" in (e.get("windows") or {})),
            None,
        )
        if last_weekly_reset is None and weekly_reset_row is not None:
            wr_uid = resolve_uid(weekly_reset_row["user_id"], weekly_reset_row["device_id"])
            wr_actor = self._resolve_actor_label(
                wr_uid, weekly_reset_row["device_id"], weekly_reset_row["reporter"], member_meta, dev_name_map
            )
            last_weekly_reset = {
                "action": "reset",
                "source": weekly_reset_row["source"],
                "ts": int(weekly_reset_row["ts"]),
                "user_id": wr_actor["user_id"],
                "display_name": wr_actor["display_name"],
                "device_id": wr_actor["device_id"],
                "device_name": wr_actor["device_name"],
                "label": wr_actor["label"],
                "windows": {"weekly": float(weekly_reset_row["reported_pct"])},
                "note": weekly_reset_row["note"] or "",
            }

        recent_logs = []
        for e in grouped_anchor_events[:8]:
            wparts = []
            if "5h" in e["windows"]:
                wparts.append(f"5h→{e['windows']['5h']:.0f}%")
            if "weekly" in e["windows"]:
                wparts.append(f"周→{e['windows']['weekly']:.0f}%")
            recent_logs.append(
                {
                    "action": e["action"],
                    "ts": e["ts"],
                    "label": e["label"],
                    "detail": ("重置额度 " if e["action"] == "reset" else "校准水位 ") + " / ".join(wparts),
                }
            )
        for d in device_rows[:4]:
            if int(d["last_seen_ts"] or 0) > 0:
                d_uid = resolve_uid(d["user_id"], d["device_id"])
                s_actor = self._resolve_actor_label(d_uid, d["device_id"], d["user_id"], member_meta, dev_name_map)
                recent_logs.append(
                    {
                        "action": "sync",
                        "ts": int(d["last_seen_ts"] or 0),
                        "label": s_actor["label"],
                        "detail": f"数据同步（累计 {int(d['total_events'] or 0)} 条）",
                    }
                )
        recent_logs.sort(key=lambda x: x["ts"], reverse=True)
        activity_obj = {
            "last_sync": last_sync,
            "last_calibration": last_calibration,
            "last_reset": last_reset,
            "last_weekly_reset": last_weekly_reset,
            "recent_logs": recent_logs[:10],
        }

        # 聚合当月数据（同一人多台设备/别名全部合并到规范 user_id）
        member_stats = {}
        daily_map = {}  # date_str -> {user_id -> usd}
        model_totals = {}  # model_key -> dict
        device_month_stats = {}  # device_id -> {calls, tokens, billable_usd}
        fallback_models_seen = set()

        def ensure_member(uid: str):
            if uid not in member_meta:
                member_order.append(uid)
                member_meta[uid] = {
                    "user_id": uid,
                    "display_name": uid,
                    "exempt_fixed_seat": False,
                    "seat_only": False,
                    "aliases": [],
                    "unlisted": True,
                }
            if uid not in member_stats:
                member_stats[uid] = {
                    "calls": 0,
                    "billable_calls": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "thinking_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "api_usd": 0.0,
                    "models": {},
                }
            return member_stats[uid]

        for uid in member_order:
            ensure_member(uid)

        if target_month == cur_month:
            for d in device_rows:
                eff_uid = resolve_uid(d["user_id"], d["device_id"])
                if eff_uid:
                    ensure_member(eff_uid)

        for r in month_rows:
            uid = resolve_uid(r["user_id"], r["device_id"])
            if not uid:
                continue
            ms = ensure_member(uid)
            rule = resolve_model_pricing(r["model_raw"], r["model_enum"], cfg)
            usd = compute_event_usd(r["input_tokens"], r["cached_tokens"], r["output_tokens"], rule)
            if rule["is_fallback"]:
                fallback_models_seen.add(r["model_raw"] or f"enum:{r['model_enum']}")

            in_t = int(r["input_tokens"])
            ca_t = int(r["cached_tokens"])
            th_t = int(r["thinking_tokens"])
            out_t = int(r["output_tokens"])
            tot_t = in_t + ca_t + out_t

            ms["calls"] += 1
            if rule["billable"]:
                ms["billable_calls"] += 1
            ms["input_tokens"] += in_t
            ms["cached_tokens"] += ca_t
            ms["thinking_tokens"] += th_t
            ms["output_tokens"] += out_t
            ms["total_tokens"] += tot_t
            ms["api_usd"] += usd

            mkey = rule["key"]
            mm = ms["models"].setdefault(
                mkey,
                {
                    "key": mkey,
                    "label": rule["label"],
                    "billable": rule["billable"],
                    "calls": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "thinking_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "api_usd": 0.0,
                },
            )
            mm["calls"] += 1
            mm["input_tokens"] += in_t
            mm["cached_tokens"] += ca_t
            mm["thinking_tokens"] += th_t
            mm["output_tokens"] += out_t
            mm["total_tokens"] += tot_t
            mm["api_usd"] += usd

            gm = model_totals.setdefault(
                mkey,
                {
                    "key": mkey,
                    "label": rule["label"],
                    "billable": rule["billable"],
                    "calls": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "thinking_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "api_usd": 0.0,
                },
            )
            gm["calls"] += 1
            gm["input_tokens"] += in_t
            gm["cached_tokens"] += ca_t
            gm["thinking_tokens"] += th_t
            gm["output_tokens"] += out_t
            gm["total_tokens"] += tot_t
            gm["api_usd"] += usd

            dmap = daily_map.setdefault(r["date_str"], {})
            dmap[uid] = dmap.get(uid, 0.0) + usd

            did = r["device_id"]
            if did:
                ds = device_month_stats.setdefault(did, {"calls": 0, "total_tokens": 0, "api_usd": 0.0})
                ds["calls"] += 1
                ds["total_tokens"] += tot_t
                ds["api_usd"] += usd

        # ===== 分账算法（支持比例切分 ratio 与 固定坑位+Colab剥离+按量池 shares_residual） =====
        # 当 fee_currency == "CNY" 时，总账单按汇率折算为 CNY 后再扣除人民币固定坑位费与 Colab 买断费，避免外币汇率重复折算。
        billing_mode = safe_str(cfg.get("billing_mode") or "ratio", 32).lower()
        if billing_mode not in ("ratio", "shares_residual"):
            billing_mode = "ratio"

        fee_currency_cfg = safe_str(cfg.get("fee_currency"), 12).upper()
        fee_in_cny = (fee_currency_cfg == "CNY") or (currency == "CNY")
        fee_currency = "CNY" if fee_in_cny else currency
        monthly_bill_cny = monthly_bill * fx_cny
        bill_basis = monthly_bill_cny if fee_in_cny else monthly_bill

        colab_cfg = cfg.get("colab_buyout") or {}
        colab_owner_raw = safe_str(colab_cfg.get("owner_user_id") or (member_order[0] if member_order else "owner"), 64)
        colab_owner = resolve_uid(colab_owner_raw) if colab_owner_raw else ""
        colab_mode = safe_str(colab_cfg.get("mode") or "percent", 16).lower()
        if colab_mode == "fixed":
            colab_fee_total = min(bill_basis, max(0.0, safe_float(colab_cfg.get("fixed_amount"), 0.0)))
        else:
            colab_pct = max(0.0, min(100.0, safe_float(colab_cfg.get("percent"), 22.5)))
            colab_fee_total = bill_basis * colab_pct / 100.0

        cloud_claims_by_user = {}
        cloud_claims_total = 0.0
        for cl in cfg.get("cloud_credit_claims") or []:
            cuid = resolve_uid(safe_str(cl.get("user_id"), 64))
            camt = max(0.0, safe_float(cl.get("amount"), 0.0))
            if cuid and camt > 0:
                ensure_member(cuid)
                cloud_claims_by_user[cuid] = cloud_claims_by_user.get(cuid, 0.0) + camt
                cloud_claims_total += camt

        if colab_fee_total > 0 and colab_owner:
            ensure_member(colab_owner)

        if colab_fee_total + cloud_claims_total > bill_basis:
            # 防配置越界导致公共净月费为负
            public_net_bill = 0.0
        else:
            public_net_bill = bill_basis - colab_fee_total - cloud_claims_total

        seat_members = [u for u in member_order if not member_meta[u]["exempt_fixed_seat"]]
        if not seat_members and member_order:
            seat_members = list(member_order)

        fixed_seat_per_member = max(0.0, safe_float(cfg.get("fixed_seat_per_member"), 100.0))
        share_unit_price = max(0.0, safe_float(cfg.get("share_unit_price"), 50.0))

        if billing_mode == "shares_residual":
            raw_fixed_total = fixed_seat_per_member * len(seat_members)
            if raw_fixed_total >= public_net_bill:
                fixed_pool_amount = public_net_bill
                per_seat_fee = (public_net_bill / len(seat_members)) if seat_members else 0.0
                floating_pool_amount = 0.0
            else:
                fixed_pool_amount = raw_fixed_total
                per_seat_fee = fixed_seat_per_member
                floating_pool_amount = public_net_bill - fixed_pool_amount
            if public_net_bill > 0:
                norm_fixed_ratio = fixed_pool_amount / public_net_bill
                norm_float_ratio = floating_pool_amount / public_net_bill
            else:
                norm_fixed_ratio, norm_float_ratio = 0.0, 0.0
        else:
            fixed_ratio = max(0.0, safe_float(cfg.get("fixed_seat_pool_ratio"), 0.30))
            float_ratio = max(0.0, safe_float(cfg.get("floating_pool_ratio"), 0.70))
            ratio_sum = fixed_ratio + float_ratio
            if ratio_sum <= 0:
                norm_fixed_ratio, norm_float_ratio = 0.30, 0.70
            else:
                norm_fixed_ratio = fixed_ratio / ratio_sum
                norm_float_ratio = float_ratio / ratio_sum
            fixed_pool_amount = public_net_bill * norm_fixed_ratio
            floating_pool_amount = public_net_bill - fixed_pool_amount
            per_seat_fee = (fixed_pool_amount / len(seat_members)) if seat_members else 0.0

        total_api_usd = sum(member_stats[u]["api_usd"] for u in member_order)
        active_pool_members = [u for u in member_order if not member_meta[u].get("seat_only", False)]
        if not active_pool_members and member_order:
            active_pool_members = list(member_order)
        seat_only_count = sum(1 for u in member_order if member_meta[u].get("seat_only", False))

        # 封顶单价 + 剩余池均摊（默认 0.0 兼容旧配置；v2.0 档位预设与生产配置默认为 1.0 CNY/$1）
        # 冷清月（total_api_usd * cap < floating_pool）：按量部分 = 个人 USD * cap，未吃满的残差由非仅坑位成员均摊
        # 活跃月（total_api_usd * cap >= floating_pool）：残差 = 0，无缝切回纯按量比例，用越多实际单价越低
        floating_unit_price_cap = max(0.0, safe_float(cfg.get("floating_unit_price_cap"), 0.0))
        if billing_mode != "shares_residual":
            floating_unit_price_cap = 0.0

        floating_cap_triggered = False
        floating_fallback_equal = False
        if floating_pool_amount <= 0.0:
            floating_usage_total = 0.0
            floating_residual_pool = 0.0
            effective_unit_price = 0.0
            floating_full_load_usd = 0.0
            floating_activation_pct = 100.0
            floating_usd_to_full_load = 0.0
        elif floating_unit_price_cap > 0.0:
            floating_full_load_usd = floating_pool_amount / floating_unit_price_cap
            capped_usage_total = total_api_usd * floating_unit_price_cap
            if capped_usage_total < floating_pool_amount:
                floating_cap_triggered = True
                floating_usage_total = capped_usage_total
                floating_residual_pool = floating_pool_amount - floating_usage_total
                effective_unit_price = floating_unit_price_cap
                floating_activation_pct = (floating_usage_total / floating_pool_amount) * 100.0
                floating_usd_to_full_load = max(0.0, floating_full_load_usd - total_api_usd)
                floating_fallback_equal = total_api_usd <= 0.0
            else:
                floating_cap_triggered = False
                floating_usage_total = floating_pool_amount
                floating_residual_pool = 0.0
                effective_unit_price = (floating_pool_amount / total_api_usd) if total_api_usd > 0 else 0.0
                floating_activation_pct = 100.0
                floating_usd_to_full_load = 0.0
        else:
            floating_full_load_usd = 0.0
            if total_api_usd <= 0.0:
                floating_fallback_equal = True
                floating_usage_total = 0.0
                floating_residual_pool = floating_pool_amount
                effective_unit_price = 0.0
                floating_activation_pct = 0.0
                floating_usd_to_full_load = 0.0
            else:
                floating_usage_total = floating_pool_amount
                floating_residual_pool = 0.0
                effective_unit_price = floating_pool_amount / total_api_usd
                floating_activation_pct = 100.0
                floating_usd_to_full_load = 0.0

        # 换算官方 API 折扣（1 USD 官方 API 约合 ¥7.25 CNY）
        usd_ref_in_fee_cur = (fx_cny if currency == "USD" else 7.25) if fee_in_cny else 1.0
        official_discount_fold = (
            round((effective_unit_price / usd_ref_in_fee_cur) * 10.0, 2)
            if (effective_unit_price > 0 and usd_ref_in_fee_cur > 0)
            else 0.0
        )
        m5h_map = quota_obj.get("member_5h_usage") or {}

        # 先组装设备列表（保持各设备独立统计，同时归属到合并后的成员）
        client_meta = read_client_meta(self.client_path)
        plugin_meta = read_plugin_manifest(self.release_dir, self.client_path)
        latest_ver = plugin_meta["version"] if plugin_meta.get("available") else client_meta["version"]
        offline_warn_sec = max(1, safe_int((cfg.get("quota_pool") or {}).get("device_offline_warn_hours"), 48)) * 3600
        devices_out = []
        member_devices_map = {}
        for d in device_rows:
            age_sec = max(0, now_ts - int(d["last_seen_ts"] or 0))
            online = age_sec <= 600  # 10 分钟内有心跳视为在线
            stale = age_sec >= offline_warn_sec
            outdated = bool(
                latest_ver
                and d["client_version"]
                and version_tuple(d["client_version"]) < version_tuple(latest_ver)
            )
            shown_name = (d["custom_name"] or "").strip() or (d["device_name"] or "").strip() or d["device_id"]
            mstat = device_month_stats.get(d["device_id"], {"calls": 0, "total_tokens": 0, "api_usd": 0.0})
            eff_uid = resolve_uid(d["user_id"], d["device_id"])
            bound_uid = dev_bound_map.get(d["device_id"], "")
            eff_dname = member_meta.get(eff_uid, {}).get("display_name", eff_uid)
            if d["parser_mode"] == "transcript_fallback":
                alerts.append(
                    {
                        "severity": "warning",
                        "code": f"parser_fallback_{d['device_id']}",
                        "message": (
                            f"设备 {shown_name} ({d['device_id']}) 已触发降级解析 "
                            f"[{d['parser_mode']}]：{d['schema_warning'] or '可能因 Antigravity 升级改动了本地库结构，请留意更新客户端'}"
                        ),
                    }
                )
            elif d["schema_warning"]:
                alerts.append(
                    {
                        "severity": "warning",
                        "code": f"device_warning_{d['device_id']}",
                        "message": f"设备 {shown_name} ({d['device_id']}) 采集提醒：{d['schema_warning']}",
                    }
                )
            elif stale:
                alerts.append(
                    {
                        "severity": "info",
                        "code": f"device_stale_{d['device_id']}",
                        "message": f"设备 {shown_name} ({d['device_id']}) 已超过 {int(age_sec // 3600)} 小时未上报心跳，请确认后台采集脚本是否运行。",
                    }
                )
            dev_obj = {
                "device_id": d["device_id"],
                "user_id": eff_uid,
                "display_name": eff_dname,
                "device_name": shown_name,
                "custom_name": d["custom_name"] or "",
                "os_info": d["os_info"],
                "client_version": d["client_version"] or "unknown",
                "outdated": outdated,
                "parser_mode": d["parser_mode"] or "db",
                "schema_warning": d["schema_warning"] or "",
                "last_seen_ts": int(d["last_seen_ts"] or 0),
                "last_event_ts": int(d["last_event_ts"] or 0),
                "online": online,
                "stale": stale,
                "month_calls": mstat["calls"],
                "month_tokens": mstat["total_tokens"],
                "month_api_usd": round(mstat["api_usd"], 4),
                "total_events": int(d["total_events"] or 0),
            }
            devices_out.append(dev_obj)
            if eff_uid:
                member_devices_map.setdefault(eff_uid, []).append(
                    {
                        "device_id": dev_obj["device_id"],
                        "device_name": dev_obj["device_name"],
                        "online": dev_obj["online"],
                        "month_calls": dev_obj["month_calls"],
                        "month_tokens": dev_obj["month_tokens"],
                        "month_api_usd": dev_obj["month_api_usd"],
                    }
                )

        members_out = []
        for uid in member_order:
            meta = member_meta[uid]
            ms = member_stats[uid]
            m_colab = colab_fee_total if uid == colab_owner else 0.0
            m_cloud = cloud_claims_by_user.get(uid, 0.0)
            m_fixed = per_seat_fee if (uid in seat_members and seat_members) else 0.0
            is_seat_only = bool(meta.get("seat_only", False))
            if floating_pool_amount <= 0.0:
                m_usage_float = 0.0
                m_residual_float = 0.0
                m_float = 0.0
                float_share_pct = 0.0
            elif floating_cap_triggered:
                m_usage_float = ms["api_usd"] * floating_unit_price_cap
                m_residual_float = (floating_residual_pool / len(active_pool_members)) if (uid in active_pool_members and active_pool_members) else 0.0
                m_float = m_usage_float + m_residual_float
                float_share_pct = (m_float / floating_pool_amount) * 100.0
            elif floating_fallback_equal:
                m_usage_float = 0.0
                m_residual_float = (floating_pool_amount / len(active_pool_members)) if (uid in active_pool_members and active_pool_members) else 0.0
                m_float = m_residual_float
                float_share_pct = (m_float / floating_pool_amount) * 100.0
            else:
                share = ms["api_usd"] / total_api_usd
                m_usage_float = floating_pool_amount * share
                m_residual_float = 0.0
                m_float = m_usage_float
                float_share_pct = share * 100.0

            m_total_fee = m_colab + m_cloud + m_fixed + m_float
            if fee_in_cny:
                m_total_cny = m_total_fee
                m_total_orig = m_total_cny / fx_cny
            else:
                m_total_orig = m_total_fee
                m_total_cny = m_total_orig * fx_cny
            m5h = m5h_map.get(uid) or {"api_usd": 0.0, "share_pct": 0.0, "status": "ok"}

            models_list = sorted(
                (
                    {
                        **v,
                        "api_usd": round(v["api_usd"], 4),
                    }
                    for v in ms["models"].values()
                ),
                key=lambda x: (-x["api_usd"], -x["total_tokens"]),
            )
            m_devs = member_devices_map.get(uid, [])
            members_out.append(
                {
                    "user_id": uid,
                    "display_name": meta["display_name"],
                    "exempt_fixed_seat": meta["exempt_fixed_seat"],
                    "seat_only": is_seat_only,
                    "unlisted": meta["unlisted"],
                    "device_count": len(m_devs),
                    "devices": m_devs,
                    "calls": ms["calls"],
                    "billable_calls": ms["billable_calls"],
                    "input_tokens": ms["input_tokens"],
                    "cached_tokens": ms["cached_tokens"],
                    "thinking_tokens": ms["thinking_tokens"],
                    "output_tokens": ms["output_tokens"],
                    "total_tokens": ms["total_tokens"],
                    "api_usd": round(ms["api_usd"], 4),
                    "float_share_pct": round(float_share_pct, 2),
                    "colab_fee": round(m_colab, 2),
                    "cloud_claim_fee": round(m_cloud, 2),
                    "fixed_seat_fee": round(m_fixed, 2),
                    "usage_floating_fee": round(m_usage_float, 2),
                    "residual_floating_fee": round(m_residual_float, 2),
                    "floating_fee": round(m_float, 2),
                    "total_orig": round(m_total_orig, 2),
                    "total_cny": round(m_total_cny, 2),
                    "five_hour_api_usd": m5h["api_usd"],
                    "five_hour_share_pct": m5h["share_pct"],
                    "five_hour_status": m5h["status"],
                    "models": models_list,
                }
            )

        if fallback_models_seen:
            sample = ", ".join(sorted(fallback_models_seen)[:5])
            alerts.append(
                {
                    "severity": "info",
                    "code": "unknown_models_fallback",
                    "message": f"检测到未单独配置单价的新模型（{sample}），当前按兜底单价计费，可在右上角管理配置中补充映射。",
                }
            )

        unconnected_members = [
            m for m in members_out
            if not m["unlisted"] and not m.get("seat_only") and m["device_count"] == 0
        ]
        has_missing_report = any(str(a.get("code") or "").startswith("missing_report_") for a in alerts)
        stale_devs = [d for d in devices_out if d.get("stale")]
        fallback_devs = [d for d in devices_out if d.get("parser_mode") == "transcript_fallback"]
        warning_devs = [d for d in devices_out if d.get("schema_warning") and d.get("parser_mode") != "transcript_fallback"]
        if unconnected_members:
            names_str = "、".join(f"{m['display_name']}({m['user_id']})" for m in unconnected_members)
            if has_missing_report:
                alerts.insert(
                    0,
                    {
                        "severity": "warning",
                        "code": "unconnected_members_suspect",
                        "message": f"🚨 检测到存在未上报消耗，且以下成员尚未接入任何采集设备：{names_str}，请优先排查其是否未安装插件！",
                    },
                )
            else:
                alerts.append(
                    {
                        "severity": "info",
                        "code": "unconnected_members",
                        "message": f"成员 {names_str} 尚未接入任何采集设备，如已开始使用请尽快安装插件。",
                    }
                )

        monitoring_obj = {
            "status": "warning" if (has_missing_report or fallback_devs or warning_devs) else ("info" if (unconnected_members or stale_devs) else "ok"),
            "has_missing_report": has_missing_report,
            "missing_report_5h": quota_obj["five_hour"].get("missing_report"),
            "missing_report_weekly": quota_obj["weekly"].get("missing_report"),
            "unconnected_members": [{"user_id": m["user_id"], "display_name": m["display_name"]} for m in unconnected_members],
            "stale_device_count": len(stale_devs),
            "fallback_device_count": len(fallback_devs),
            "warning_device_count": len(warning_devs),
            "outdated_device_count": sum(1 for d in devices_out if d.get("outdated")),
            "online_device_count": sum(1 for d in devices_out if d.get("online")),
            "total_device_count": len(devices_out),
        }

        # 每日堆叠序列
        daily_dates = sorted(daily_map.keys())
        daily_series = []
        for ds in daily_dates:
            by_u = {u: round(daily_map[ds].get(u, 0.0), 4) for u in member_order if daily_map[ds].get(u, 0.0) > 0}
            daily_series.append(
                {
                    "date": ds,
                    "total_usd": round(sum(by_u.values()), 4),
                    "by_user": by_u,
                }
            )

        model_breakdown = sorted(
            ({**v, "api_usd": round(v["api_usd"], 4)} for v in model_totals.values()),
            key=lambda x: (-x["api_usd"], -x["total_tokens"]),
        )

        bill_summary = {
            "month": target_month,
            "currency": currency,
            "fee_currency": fee_currency,
            "plan_profile": safe_str(cfg.get("plan_profile"), 32),
            "plan_presets": normalize_plan_presets(cfg.get("plan_presets")),
            "billing_start_ts": billing_start_ts,
            "billing_start_str": billing_start_str,
            "billing_mode": billing_mode,
            "fixed_seat_per_member": round(fixed_seat_per_member, 2),
            "share_unit_price": round(share_unit_price, 2),
            "monthly_bill_amount": round(monthly_bill, 2),
            "monthly_bill_cny": round(monthly_bill_cny, 2),
            "exchange_rate_cny": fx_cny,
            "colab_owner_user_id": colab_owner,
            "colab_buyout_mode": colab_mode,
            "colab_buyout_amount": round(colab_fee_total, 2),
            "cloud_claims_total": round(cloud_claims_total, 2),
            "public_net_bill": round(public_net_bill, 2),
            "fixed_seat_pool_ratio": round(norm_fixed_ratio, 4),
            "fixed_seat_pool_amount": round(fixed_pool_amount, 2),
            "floating_pool_ratio": round(norm_float_ratio, 4),
            "floating_pool_amount": round(floating_pool_amount, 2),
            "floating_unit_price_cap": round(floating_unit_price_cap, 4),
            "floating_cap_triggered": floating_cap_triggered,
            "effective_unit_price": round(effective_unit_price, 4),
            "official_discount_fold": official_discount_fold,
            "floating_usage_total": round(floating_usage_total, 2),
            "floating_residual_pool": round(floating_residual_pool, 2),
            "floating_full_load_usd": round(floating_full_load_usd, 2),
            "floating_activation_pct": round(floating_activation_pct, 1),
            "floating_usd_to_full_load": round(floating_usd_to_full_load, 2),
            "active_pool_member_count": len(active_pool_members),
            "seat_member_count": len(seat_members),
            "seat_only_member_count": seat_only_count,
            "total_member_count": len(member_order),
            "usd_ref_in_fee_cur": round(usd_ref_in_fee_cur, 4),
            "floating_fallback_equal": floating_fallback_equal,
            "total_api_usd": round(total_api_usd, 4),
            "total_calls": sum(m["calls"] for m in members_out),
            "total_tokens": sum(m["total_tokens"] for m in members_out),
        }

        wechat_text = self._format_wechat_bill(bill_summary, members_out, tier_name=quota_obj.get("tier_name", ""))

        return {
            "ok": True,
            "server_version": SERVER_VERSION,
            "generated_ts": now_ts,
            "month": target_month,
            "available_months": available_months,
            "quota": quota_obj,
            "activity": activity_obj,
            "billing": bill_summary,
            "members": members_out,
            "devices": devices_out,
            "daily_series": daily_series,
            "model_breakdown": model_breakdown,
            "alerts": alerts,
            "monitoring": monitoring_obj,
            "client_release": client_meta,
            "plugin_release": plugin_meta,
            "shared_title_translate": self.get_shared_title_translate_public(cfg),
            "model_pricing": get_public_model_pricing(cfg),
            "wechat_bill_text": wechat_text,
        }

    def _format_wechat_bill(self, b: dict, members: list, tier_name: str = "") -> str:
        cur = b["currency"]
        fee_cur = safe_str(b.get("fee_currency") or cur, 12).upper()
        fee_is_cny = fee_cur == "CNY"
        is_cny = cur.upper() == "CNY" and abs(float(b["exchange_rate_cny"]) - 1.0) < 1e-4
        title_tier = safe_str(tier_name, 64) or "Google AI Ultra"

        def fmt_fee(val: float) -> str:
            return f"¥{val:.2f}" if fee_is_cny else f"{val:.2f} {fee_cur}"

        bill_line = (
            f"月度实付账单：¥{b['monthly_bill_cny']:.2f}"
            if is_cny
            else f"月度总账单：{b['monthly_bill_amount']:.2f} {cur}（汇率 {b['exchange_rate_cny']} ≈ ¥{b['monthly_bill_cny']:.2f}）"
        )
        start_lines = [f"周期起算：{b['billing_start_str']}"] if b.get("billing_start_str") else []
        if b.get("billing_mode") == "shares_residual":
            seat_unit = f"¥{b['fixed_seat_per_member']:.0f}/人" if fee_is_cny else f"{b['fixed_seat_per_member']:.0f} {fee_cur}/人"
            seat_note = f"共 {len(members)} 人" + (f"，含 {b.get('seat_only_member_count', 0)} 人仅坑位锁定固定价" if b.get("seat_only_member_count", 0) > 0 else "")
            seat_desc = f"① 基础坑位费：固定 {seat_unit}（{seat_note}，合计 {fmt_fee(b['fixed_seat_pool_amount'])}）"
            colab_desc = f"② Colab 固定认领：{fmt_fee(b['colab_buyout_amount'])}" + (
                f"（+ Cloud 抵扣 {fmt_fee(b['cloud_claims_total'])}）" if b["cloud_claims_total"] > 0 else ""
            )
            cap_val = float(b.get("floating_unit_price_cap") or 0.0)
            eff_price = float(b.get("effective_unit_price") or 0.0)
            fold = float(b.get("official_discount_fold") or 0.0)
            fold_str = f"≈官方{fold:.1f}折" if fold > 0 else ""
            if cap_val > 0.0:
                cap_str = f"¥{cap_val:g}/$1" if fee_is_cny else f"{cap_val:g} {fee_cur}/$1"
                eff_str = f"¥{eff_price:.2f}/$1" if fee_is_cny else f"{eff_price:.2f} {fee_cur}/$1"
                if b.get("floating_cap_triggered"):
                    act_pct = float(b.get("floating_activation_pct") or 0.0)
                    rem_usd = float(b.get("floating_usd_to_full_load") or 0.0)
                    active_cnt = int(b.get("active_pool_member_count") or len(members))
                    float_desc = (
                        f"③ 反重力按量池（封顶 {cap_str} + 闲置残差均摊）：{fmt_fee(b['floating_pool_amount'])}（"
                        f"已激活 {act_pct:.1f}%，按量 {fmt_fee(b.get('floating_usage_total', 0.0))} + "
                        f"闲置残差 {fmt_fee(b.get('floating_residual_pool', 0.0))} 由 {active_cnt} 位反重力成员均摊；"
                        f"全组再消费 ${rem_usd:.1f} 即满载切纯按量，{eff_str} {fold_str}）"
                    )
                else:
                    float_desc = (
                        f"③ 反重力按量池（已 100% 满载，闲置均摊 ¥0）：{fmt_fee(b['floating_pool_amount'])}（"
                        f"全组等效 ${b['total_api_usd']:.2f}，当前折算 {eff_str} {fold_str}，用越多越便宜，Claude 彩蛋免计费）"
                    )
            else:
                float_desc = (
                    f"③ 反重力按量池（扣除上述后剩余，0 门槛按量）：{fmt_fee(b['floating_pool_amount'])}（"
                    + ("本月无计费消耗，暂按反重力成员均摊" if b["floating_fallback_equal"] else f"全组等效 ${b['total_api_usd']:.2f}，不用 ¥0，Claude 彩蛋免计费")
                    + "）"
                )
            head_lines = [f"【{title_tier} 拼车账单 · {b['month']}】", *start_lines, bill_line, seat_desc, colab_desc, float_desc]
        else:
            head_lines = [
                f"【{title_tier} 拼车账单 · {b['month']}】",
                *start_lines,
                bill_line,
                f"① 独占剥离：Colab 买断 {fmt_fee(b['colab_buyout_amount'])}"
                + (f" + Cloud 抵扣认领 {fmt_fee(b['cloud_claims_total'])}" if b["cloud_claims_total"] > 0 else "")
                + f" → 公共净月费 {fmt_fee(b['public_net_bill'])}",
                f"② 固定席位池（{b['fixed_seat_pool_ratio']*100:.0f}%）：{fmt_fee(b['fixed_seat_pool_amount'])}（按非免除席位人头均摊）",
                f"③ 浮动算力池（{b['floating_pool_ratio']*100:.0f}%）：{fmt_fee(b['floating_pool_amount'])}（"
                + ("本月无计费消耗，自动均摊" if b["floating_fallback_equal"] else f"按等效 API 美元占比分摊，全组等效 ${b['total_api_usd']:.2f}，Claude 彩蛋免计费")
                + "）",
            ]
        lines = [*head_lines, "------------------------------"]
        for m in members:
            parts = []
            if m["colab_fee"] > 0:
                parts.append(f"Colab {fmt_fee(m['colab_fee'])}")
            if m["cloud_claim_fee"] > 0:
                parts.append(f"Cloud {fmt_fee(m['cloud_claim_fee'])}")
            parts.append(f"坑位 {fmt_fee(m['fixed_seat_fee'])}")
            u_flt = float(m.get("usage_floating_fee") or 0.0)
            r_flt = float(m.get("residual_floating_fee") or 0.0)
            if r_flt > 0.005:
                parts.append(f"按量 {fmt_fee(u_flt)} + 闲置均摊 {fmt_fee(r_flt)}")
            elif not m.get("seat_only") or u_flt > 0.005:
                parts.append(f"按量 {fmt_fee(m['floating_fee'])}({m['float_share_pct']:.1f}%)")
            amt_str = f"¥{m['total_cny']:.2f}" if (is_cny or fee_is_cny) else f"¥{m['total_cny']:.2f}（{m['total_orig']:.2f} {cur}）"
            role_tag = "[仅坑位] " if m.get("seat_only") else ""
            tail = "仅固定坑位" if (m.get("seat_only") and float(m.get("api_usd") or 0.0) <= 0.0) else f"等效 ${m['api_usd']:.2f}"
            lines.append(
                f"• {role_tag}{m['display_name']}：{amt_str}"
                f" = {' + '.join(parts)} | {tail}"
            )
        lines.append("------------------------------")
        lines.append("注：仅统计脱敏数值，不含任何对话内容；Claude 彩蛋仅计 Token 不计入分摊。")
        return "\n".join(lines)


def make_handler(store: QuotaPoolStore):
    class PoolHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("[%s] %s - %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), self.address_string(), fmt % args))

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict = None,
            send_body: bool = True,
        ):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                if "Cache-Control" not in extra_headers:
                    self.send_header("Cache-Control", "no-store")
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            else:
                self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def _handle_static_asset(self, path: str, head_only: bool = False):
            static_whitelist = {
                "/neon-gta6-skyline.jpg": ("neon-gta6-skyline.jpg", "image/jpeg"),
            }
            item = static_whitelist.get(path)
            if not item:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"not found\n",
                    "text/plain; charset=utf-8",
                    send_body=not head_only,
                )
                return
            filename, content_type = item
            candidates = [
                store.index_path.parent / "assets" / filename,
                BASE_DIR / "assets" / filename,
            ]
            target = next((p for p in candidates if p.is_file()), None)
            if not target:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"not found\n",
                    "text/plain; charset=utf-8",
                    send_body=not head_only,
                )
                return
            stat = target.stat()
            etag = f'"{stat.st_size:x}-{int(stat.st_mtime):x}"'
            inm = (self.headers.get("If-None-Match") or "").strip()
            headers = {
                "Cache-Control": "public, max-age=604800",
                "ETag": etag,
            }
            if inm and (inm == etag or inm == "*"):
                self._send_bytes(HTTPStatus.NOT_MODIFIED, b"", content_type, extra_headers=headers, send_body=False)
                return
            if head_only:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(stat.st_size))
                self.send_header("Cache-Control", headers["Cache-Control"])
                self.send_header("ETag", etag)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                return
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), content_type, extra_headers=headers, send_body=True)

        def _handle_sub(self, path: str, head_only: bool = False):
            raw_tok = path[len("/sub/"):]
            if raw_tok.endswith(".yaml"):
                raw_tok = raw_tok[:-5]
            if not SUB_TOKEN_RE.match(raw_tok):
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"not found\n",
                    "text/plain; charset=utf-8",
                    send_body=not head_only,
                )
                return
            sub_file = store.subs_dir / f"{raw_tok}.yaml"
            if not sub_file.is_file():
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"not found\n",
                    "text/plain; charset=utf-8",
                    send_body=not head_only,
                )
                return
            payload = sub_file.read_bytes()
            fname = "subscription.yaml"
            name_file = store.subs_dir / f"{raw_tok}.name"
            if name_file.is_file():
                cleaned = re.sub(r"[^A-Za-z0-9._-]", "", name_file.read_text(encoding="utf-8", errors="ignore"))
                if cleaned:
                    fname = cleaned
            headers = {
                "Content-Disposition": f'attachment; filename="{fname}"',
                "profile-update-interval": "12",
            }
            uinfo_file = store.subs_dir / f"{raw_tok}.userinfo"
            if uinfo_file.is_file():
                uinfo = re.sub(r"[^A-Za-z0-9=; _-]", "", uinfo_file.read_text(encoding="utf-8", errors="ignore"))
                if uinfo:
                    headers["Subscription-Userinfo"] = uinfo
            self._send_bytes(
                HTTPStatus.OK,
                payload,
                "text/yaml; charset=utf-8",
                extra_headers=headers,
                send_body=not head_only,
            )

        def _send_json(self, status: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _read_json_body(self) -> dict:
            length = safe_int(self.headers.get("Content-Length"), 0)
            if length <= 0:
                return {}
            if length > MAX_BODY_BYTES:
                raise ValueError("请求体超过限制")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _check_group_token(self, cfg: dict) -> bool:
            expected = str(cfg.get("group_token") or "")
            got = str(self.headers.get("X-Group-Token") or "")
            if not expected:
                return True
            return hmac.compare_digest(expected, got)

        def _check_admin_password(self, cfg: dict) -> bool:
            expected = str(cfg.get("admin_password") or "")
            got = str(self.headers.get("X-Admin-Password") or "")
            if not expected:
                return False
            return hmac.compare_digest(expected, got)

        def do_OPTIONS(self):
            self._send_bytes(HTTPStatus.NO_CONTENT, b"", "text/plain")

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path.startswith("/sub/"):
                self._handle_sub(path, head_only=True)
                return
            if path == "/neon-gta6-skyline.jpg":
                self._handle_static_asset(path, head_only=True)
                return
            self._send_bytes(HTTPStatus.NOT_FOUND, b"", "text/plain; charset=utf-8", send_body=False)

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                if not store.index_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "index.html 不存在"})
                    return
                self._send_bytes(HTTPStatus.OK, store.index_path.read_bytes(), "text/html; charset=utf-8")
                return

            if path == "/neon-gta6-skyline.jpg":
                self._handle_static_asset(path, head_only=False)
                return

            if path == "/health":
                try:
                    cfg = store.load_config()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "service": "ag-quota-pool",
                            "version": SERVER_VERSION,
                            "tier": (cfg.get("quota_pool") or {}).get("tier_name", ""),
                            "ts": utc_now_ts(),
                        },
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path.startswith("/sub/"):
                self._handle_sub(path, head_only=False)
                return

            try:
                cfg = store.load_config()
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/dashboard":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "群访问口令 (X-Group-Token) 无效"})
                    return
                month = (qs.get("month") or [None])[0]
                try:
                    data = store.build_dashboard(month=month)
                    self._send_json(HTTPStatus.OK, data)
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/config":
                if not self._check_admin_password(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员密码 (X-Admin-Password) 无效"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "config": store.get_admin_config()})
                return

            if path == "/api/client/version":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                meta = read_client_meta(store.client_path)
                self._send_json(HTTPStatus.OK, {"ok": True, **meta})
                return

            if path == "/api/plugin/manifest":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                meta = read_plugin_manifest(store.release_dir, store.client_path)
                self._send_json(HTTPStatus.OK, {"ok": True, **meta})
                return

            if path == "/api/plugin/bundle.zip":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                bundle_path = store.release_dir / "bundle.zip"
                if not bundle_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "服务端尚未发布整包插件 bundle.zip"})
                    return
                raw = bundle_path.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                self._send_bytes(
                    HTTPStatus.OK,
                    raw,
                    "application/zip",
                    {"X-Bundle-SHA256": sha, "Content-Disposition": 'attachment; filename="ag-quota-pool-bundle.zip"'},
                )
                return

            if path == "/api/client/download":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                if not store.client_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "client_agent.py 不可用"})
                    return
                raw = store.client_path.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                self._send_bytes(
                    HTTPStatus.OK,
                    raw,
                    "text/x-python; charset=utf-8",
                    {"X-Client-SHA256": sha, "Content-Disposition": 'attachment; filename="client_agent.py"'},
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"未知路径: {path}"})

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                cfg = store.load_config()
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/report":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.ingest_report(body)
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/quota/calibrate":
                allow_member = bool((cfg.get("quota_pool") or {}).get("allow_member_calibrate", True))
                is_admin = self._check_admin_password(cfg)
                is_group = self._check_group_token(cfg)
                if not (is_admin or (allow_member and is_group)):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "无权执行水位校准，请检查群口令或管理员密码"})
                    return
                try:
                    body = self._read_json_body()
                    if not is_admin:
                        qs_allow = normalize_email_patterns((cfg.get("quota_pool") or {}).get("quota_sync_allowed_emails"))
                        if qs_allow:
                            req_email = safe_str(body.get("account_email") or body.get("user_id"), 160).lower()
                            if not req_email or not email_matches_allowlist(req_email, qs_allow):
                                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "仅允许指定的水位同步账号执行校准"})
                                return
                    res = store.record_quota_calibration(
                        pct_5h=body.get("pct_5h"),
                        pct_weekly=body.get("pct_weekly"),
                        reporter=safe_str(body.get("reporter") or ("admin" if is_admin else "member"), 128),
                        user_id=normalize_user_id(body.get("account_email") or body.get("user_id")),
                        device_id=safe_str(body.get("device_id"), 64),
                        note=safe_str(body.get("note"), 160),
                        reset_at_5h=body.get("reset_at_5h"),
                        reset_at_weekly=body.get("reset_at_weekly"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/quota/reset":
                allow_member = bool((cfg.get("quota_pool") or {}).get("allow_member_calibrate", True))
                is_admin = self._check_admin_password(cfg)
                is_group = self._check_group_token(cfg)
                if not (is_admin or (allow_member and is_group)):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "无权执行重置，请检查群口令或管理员密码"})
                    return
                try:
                    body = self._read_json_body()
                    if not is_admin:
                        qs_allow = normalize_email_patterns((cfg.get("quota_pool") or {}).get("quota_sync_allowed_emails"))
                        if qs_allow:
                            req_email = safe_str(body.get("account_email") or body.get("user_id"), 160).lower()
                            if not req_email or not email_matches_allowlist(req_email, qs_allow):
                                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "仅允许指定的水位同步账号执行重置"})
                                return
                    res = store.reset_quota_window(
                        window=body.get("window") or "both",
                        confirm_text=body.get("confirm_text") or "",
                        reporter=safe_str(body.get("reporter") or ("admin" if is_admin else "member"), 128),
                        user_id=normalize_user_id(body.get("account_email") or body.get("user_id")),
                        device_id=safe_str(body.get("device_id"), 64),
                        note=safe_str(body.get("note"), 160),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/device/rename":
                if not (self._check_group_token(cfg) or self._check_admin_password(cfg)):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.rename_device(
                        device_id=body.get("device_id"),
                        new_name=body.get("device_name"),
                        user_id=body.get("user_id") or "",
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/member/rename":
                if not (self._check_group_token(cfg) or self._check_admin_password(cfg)):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.rename_member(
                        user_id=body.get("user_id"),
                        display_name=body.get("display_name"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/device/bind":
                if not self._check_admin_password(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员密码 (X-Admin-Password) 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.bind_device(
                        device_id=body.get("device_id"),
                        target_user_id=body.get("user_id") or "",
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/member/merge":
                if not self._check_admin_password(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员密码 (X-Admin-Password) 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.merge_member(
                        source_user_id=body.get("source_user_id"),
                        target_user_id=body.get("target_user_id"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/plan/switch":
                if not self._check_admin_password(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员密码 (X-Admin-Password) 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.switch_plan_profile(body.get("plan_profile") or body.get("profile") or "")
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/billing/reset":
                if not self._check_admin_password(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员密码 (X-Admin-Password) 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.reset_billing_and_quota(
                        start_ts=body.get("start_ts"),
                        confirm_text=body.get("confirm_text") or "",
                        reporter=safe_str(body.get("reporter") or "admin", 64),
                        user_id=safe_str(body.get("user_id"), 64),
                        device_id=safe_str(body.get("device_id"), 64),
                        note=safe_str(body.get("note"), 160),
                        prune_before=bool(body.get("prune_before", True)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/config":
                if not self._check_admin_password(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员密码 (X-Admin-Password) 无效"})
                    return
                try:
                    body = self._read_json_body()
                    new_cfg = body.get("config") if isinstance(body.get("config"), dict) else body
                    if isinstance(new_cfg, dict) and isinstance(new_cfg.get("members"), list):
                        for m in new_cfg["members"]:
                            if isinstance(m, dict):
                                m.pop("auto_registered", None)
                    saved = store.save_config(new_cfg)
                    saved["group_token"] = ""
                    saved["admin_password"] = ""
                    st_saved = normalize_shared_title_config(saved.get("shared_title_translate"))
                    saved["shared_title_translate"] = {
                        "enabled": bool(st_saved["enabled"]),
                        "provider": st_saved["provider"],
                        "api_base": st_saved["api_base"],
                        "model": st_saved["model"],
                        "api_key": "",
                        "has_api_key": bool(st_saved["api_key"]),
                        "api_key_masked": mask_secret_key(st_saved["api_key"]),
                    }
                    self._send_json(HTTPStatus.OK, {"ok": True, "config": saved})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if path == "/api/title/translate":
                if not self._check_group_token(cfg):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "X-Group-Token 无效"})
                    return
                try:
                    body = self._read_json_body()
                    res = store.translate_shared_title(
                        en_title=body.get("en_title") or "",
                        user_prompt=body.get("user_prompt") or "",
                        summary=body.get("summary") or "",
                        model_override=body.get("model") or "",
                    )
                    self._send_json(HTTPStatus.OK, res)
                except PermissionError as exc:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"未知路径: {path}"})

    return PoolHTTPHandler


def main():
    parser = argparse.ArgumentParser(description="Antigravity Ultra 20x 拼车计费服务端（纯标准库）")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="server_config.json 路径")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="billing.db 路径")
    parser.add_argument("--index", default=str(DEFAULT_INDEX_PATH), help="index.html 路径")
    parser.add_argument("--client", default=str(DEFAULT_CLIENT_PATH), help="client_agent.py 路径（用于托管升级）")
    parser.add_argument("--subs-dir", default=str(DEFAULT_SUBS_DIR), help="Clash 订阅托管目录")
    args = parser.parse_args()

    store = QuotaPoolStore(
        config_path=pathlib.Path(args.config),
        db_path=pathlib.Path(args.db),
        index_path=pathlib.Path(args.index),
        client_path=pathlib.Path(args.client),
        subs_dir=pathlib.Path(args.subs_dir),
    )
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(store))
    print(f"[ag-quota-pool] v{SERVER_VERSION} listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[ag-quota-pool] shutting down...", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
