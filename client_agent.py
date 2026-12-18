#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google AI Ultra 20x 家庭拼车组 —— 零第三方依赖本地脱敏采集客户端。

严格隐私脱敏红线：
- 绝不读取、记录或上传任何提示词内容、回复文本、代码片段、文件名、会话标题或工作区路径。
- 仅提取纯数值与脱敏元数据（user_id, device_id, device_name, event_id, timestamp,
  model_raw, model_enum, input_tokens, cached_tokens, thinking_tokens, output_tokens）。

双轨抗升级解析：
- 主轨（db）：只读 URI 打开 ~/.gemini/antigravity/conversations/<conv_id>.db 解析 gen_metadata + steps 时间戳。
- 备轨（transcript_fallback）：当 .db 不可读、表结构变化或产出为 0 而 brain/<conv_id>/.system_generated/logs/transcript.jsonl
  存在带 token 数值的行时，自动降级为纯 JSON 数值提取，并在上报中标记 schema_warning。
"""

import argparse
import bisect
import datetime as dt
import fnmatch
import hashlib
import io
import json
import os
import pathlib
import platform
import re
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile


def _force_utf8_stdio():
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
            elif hasattr(stream, "buffer"):
                setattr(sys, name, io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace"))
        except Exception:
            pass


_force_utf8_stdio()

CLIENT_VERSION = "2.0.1"
BASE_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "client_config.json"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
BATCH_SIZE = 200
MAX_PENDING_EVENTS = 50000
DEFAULT_QUOTA_AUTO_SYNC_CONFIG = {
    "enabled": False,
    "mgy_url": "http://127.0.0.1:58900",
    "min_interval_sec": 180,
    "min_delta_pct": 1.0,
    "auto_reset_on_new_cycle": True,
}
ALLOWED_BUNDLE_FILES = {
    "client_agent.py",
    "mcp_server.py",
    "hook_trigger.py",
    "title_translator.py",
    "theme_quota_pill.js",
    "plugin.json",
    "ui/panel.html",
    "assets/logo.svg",
}


def _pb(buf: bytes) -> list:
    """极简纯标准库 Protobuf wire 解析器（仅解析 varint 和 length-delimited）。"""
    out = []
    if not buf:
        return out
    i = 0
    n = len(buf)
    while i < n:
        tag = 0
        s = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << s
            if not (b & 0x80):
                break
            s += 7
            if s > 63:
                return out
        fn, wt = tag >> 3, tag & 7
        if fn <= 0:
            break
        if wt == 0:
            v = 0
            s = 0
            while i < n:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << s
                if not (b & 0x80):
                    break
                s += 7
                if s > 63:
                    return out
            out.append((fn, 0, v))
        elif wt == 2:
            ln = 0
            s = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << s
                if not (b & 0x80):
                    break
                s += 7
                if s > 63:
                    return out
            if ln < 0 or i + ln > n:
                break
            out.append((fn, 2, bytes(buf[i : i + ln])))
            i += ln
        elif wt == 1:
            if i + 8 > n:
                break
            i += 8
        elif wt == 5:
            if i + 4 > n:
                break
            i += 4
        else:
            break
    return out


def _pb_first(fields: list, num: int):
    for f in fields:
        if f[0] == num:
            return f
    return None


def _pb_all(fields: list, num: int) -> list:
    return [f for f in fields if f[0] == num]


def _pb_str(fld) -> str:
    if fld and fld[1] == 2 and fld[2]:
        return fld[2].decode("utf-8", "replace")
    return ""


def _pb_int(fld) -> int:
    if fld and fld[1] == 0:
        return int(fld[2])
    return 0


def _pb_packed_varints(buf: bytes) -> list:
    out = []
    if not buf:
        return out
    i = 0
    n = len(buf)
    while i < n:
        v = 0
        s = 0
        while i < n:
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << s
            if not (b & 0x80):
                break
            s += 7
            if s > 63:
                return out
        out.append(v)
    return out


def _sqlite_ro_uri(path: pathlib.Path) -> str:
    return f"file:{path.resolve().as_posix()}?mode=ro"


def _file_sig_with_wal(path: pathlib.Path) -> tuple:
    """返回 (sig_str, latest_mtime)，包含 -wal 变化感知。"""
    st = path.stat()
    latest_mtime = st.st_mtime
    wal = pathlib.Path(str(path) + "-wal")
    if wal.exists():
        wst = wal.stat()
        wsig = f"{wst.st_mtime_ns}:{wst.st_size}"
        if wst.st_mtime > latest_mtime:
            latest_mtime = wst.st_mtime
    else:
        wsig = "0:0"
    return f"{st.st_mtime_ns}:{st.st_size}|{wsig}", latest_mtime


def _parse_iso_ts(val, fallback: int) -> int:
    if isinstance(val, (int, float)) and val > 1_000_000_000:
        return int(val)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return int(dt.datetime.fromisoformat(s).timestamp())
        except ValueError:
            pass
    return int(fallback)


def make_event_id(user_id: str, session_id: str, turn_index: int) -> str:
    raw = f"{user_id}:{session_id}:{turn_index}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def parse_conversation_db(db_path: pathlib.Path) -> list:
    """主轨解析：只读打开 conversations/<conv_id>.db 提取纯数值 Token 与模型元数据。

    严禁读取任何对话文本、标题或路径字段。
    """
    fallback_sec = int(db_path.stat().st_mtime)
    src = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=2)
    try:
        step_ts = {}
        for idx, meta in src.execute("SELECT idx, metadata FROM steps ORDER BY idx"):
            if not meta:
                continue
            for _fn, wt, val in _pb(meta):
                if wt == 2 and 2 <= len(val) <= 24:
                    sec = _pb_int(_pb_first(_pb(val), 1))
                    if 1_700_000_000 < sec < 2_100_000_000:
                        step_ts[idx] = sec
                        break

        sorted_steps = sorted(step_ts.keys())

        def lookup_ts(ref_step: int) -> int:
            if ref_step in step_ts:
                return step_ts[ref_step]
            if not sorted_steps:
                return fallback_sec
            pos = bisect.bisect_right(sorted_steps, ref_step) - 1
            if pos >= 0:
                return step_ts[sorted_steps[pos]]
            return step_ts[sorted_steps[0]]

        records = []
        for gen_idx, data in src.execute("SELECT idx, data FROM gen_metadata ORDER BY idx"):
            if not data:
                continue
            top = _pb(data)
            ch = _pb_first(top, 1)
            if not ch or ch[1] != 2:
                continue
            chat = _pb(ch[2])
            uf = _pb_first(chat, 4)
            if not uf or uf[1] != 2:
                continue
            usage = _pb(uf[2])

            in_tok = _pb_int(_pb_first(usage, 2))
            out_tok = _pb_int(_pb_first(usage, 3))
            cache_read = _pb_int(_pb_first(usage, 5))
            think_tok = _pb_int(_pb_first(usage, 9))
            if in_tok == 0 and cache_read == 0 and out_tok == 0 and think_tok == 0:
                continue

            si_fld = _pb_first(top, 2)
            step_indices = _pb_packed_varints(si_fld[2]) if (si_fld and si_fld[1] == 2) else []
            if step_indices:
                ref_step = step_indices[0]
            else:
                ref_step = 0
                for entry in _pb_all(chat, 20):
                    if entry[1] != 2:
                        continue
                    pair = _pb(entry[2])
                    if _pb_str(_pb_first(pair, 1)) == "last_step_index":
                        try:
                            ref_step = int(_pb_str(_pb_first(pair, 2)) or 0)
                        except ValueError:
                            ref_step = 0
                        break
            ts = lookup_ts(ref_step)

            raw_label = _pb_str(_pb_first(chat, 21)).strip()
            slug = _pb_str(_pb_first(chat, 19)).strip()
            enum_id = _pb_int(_pb_first(usage, 1)) or _pb_int(_pb_first(chat, 3))
            model_name = slug or raw_label or (f"model-{enum_id}" if enum_id else "unknown")

            # 注意：f3 (out_tok) 已包含 f9 (think_tok)，f2 (in_tok) 仅为未缓存输入
            records.append(
                {
                    "turn_index": int(gen_idx),
                    "timestamp": int(ts),
                    "model_name": model_name[:120],
                    "model_enum": int(enum_id),
                    "input_tokens": max(0, int(in_tok)),
                    "cached_tokens": max(0, int(cache_read)),
                    "thinking_tokens": max(0, int(think_tok)),
                    "output_tokens": max(0, int(out_tok)),
                    "parser_mode": "db",
                }
            )
        return records
    finally:
        src.close()


def parse_transcript_fallback(transcript_path: pathlib.Path) -> list:
    """备轨抗升级解析：只读提取 transcript.jsonl 中的纯数值字段，严格白名单不读任何正文。"""
    if not transcript_path.is_file():
        return []
    fallback_sec = int(transcript_path.stat().st_mtime)
    records = []
    turn_seq = 0
    with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            # 严格白名单字段，不访问 content / thinking / tool_calls 等任何文本内容
            has_usage = (
                ("input_tokens" in obj)
                or ("output_tokens" in obj)
                or ("cache_read_tokens" in obj)
                or ("cached_tokens" in obj)
            )
            if not has_usage:
                continue
            in_tok = max(0, int(obj.get("input_tokens") or 0))
            ca_tok = max(0, int(obj.get("cache_read_tokens") or obj.get("cached_tokens") or 0))
            out_tok = max(0, int(obj.get("output_tokens") or 0))
            th_tok = max(0, int(obj.get("thinking_tokens") or 0))
            if in_tok == 0 and ca_tok == 0 and out_tok == 0 and th_tok == 0:
                continue
            model_name = str(obj.get("model") or obj.get("model_name") or "unknown").strip()[:120]
            ts = _parse_iso_ts(obj.get("created_at") or obj.get("timestamp"), fallback_sec)
            records.append(
                {
                    "turn_index": turn_seq,
                    "timestamp": ts,
                    "model_name": model_name,
                    "model_enum": 0,
                    "input_tokens": in_tok,
                    "cached_tokens": ca_tok,
                    "thinking_tokens": th_tok,
                    "output_tokens": out_tok,
                    "parser_mode": "transcript_fallback",
                }
            )
            turn_seq += 1
    return records


def read_summary_statuses(summaries_db: pathlib.Path) -> dict:
    """只读查询 conversation_summaries.db 的运行状态，绝不读取 title/preview/workspace。"""
    if not summaries_db.is_file():
        return {}
    out = {}
    try:
        src = sqlite3.connect(_sqlite_ro_uri(summaries_db), uri=True, timeout=2)
        try:
            for cid, status, not_idle in src.execute(
                "SELECT conversation_id, status, not_fully_idle FROM conversation_summaries"
            ):
                if cid:
                    is_running = (str(status or "").upper() == "CASCADE_RUN_STATUS_RUNNING") or bool(not_idle)
                    out[str(cid)] = "running" if is_running else "idle"
        finally:
            src.close()
    except Exception:
        return {}
    return out


def version_tuple(v: str):
    parts = re.findall(r"\d+", v or "")
    return tuple(int(p) for p in parts[:4]) if parts else (0,)


def normalize_email_patterns(raw) -> list:
    """将邮箱白名单规范化为去重小写列表，支持 list 或逗号/分号/换行分隔字符串。"""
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
        s = str(it or "").strip().lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def email_matches_allowlist(email: str, patterns: list) -> bool:
    """判断邮箱是否命中白名单（空白名单默认放行；支持精确匹配与 * / ? 通配符）。"""
    pats = normalize_email_patterns(patterns)
    if not pats:
        return True
    em = str(email or "").strip().lower()
    if not em:
        return False
    for pat in pats:
        if ("*" in pat) or ("?" in pat):
            if fnmatch.fnmatchcase(em, pat):
                return True
        elif em == pat:
            return True
    return False


def mask_email(email: str) -> str:
    em = str(email or "").strip()
    if not em:
        return ""
    if "@" not in em:
        return em[:2] + "***"
    local, domain = em.split("@", 1)
    if len(local) <= 2:
        return local[:1] + "***@" + domain
    return local[:2] + "***@" + domain


def _is_pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                # ERROR_ACCESS_DENIED (5) 表示目标进程存在但处于更高权限/受保护上下文
                return ctypes.GetLastError() == 5
            try:
                code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True


def _probe_ls_user_email(addr: str, token: str, timeout: float = 1.5, scheme: str = "http") -> str:
    """向 Antigravity LanguageServer 查询当前登录邮箱（GetUserStatus，纯本地回环）。"""
    if not addr or not token:
        return ""
    proto = "https" if str(scheme).lower() == "https" else "http"
    url = f"{proto}://{addr}/exa.language_server_pb.LanguageServerService/GetUserStatus"
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-codeium-csrf-token": token,
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    handlers = [urllib.request.ProxyHandler({})]
    if proto == "https":
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    direct_opener = urllib.request.build_opener(*handlers)
    try:
        with direct_opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            us = data.get("userStatus")
            if isinstance(us, dict):
                em = str(us.get("email") or "").strip().lower()
                if em:
                    return em
            em = str(data.get("email") or "").strip().lower()
            if em:
                return em
    except Exception:
        return ""
    return ""


def _detect_ls_email_from_roots(roots: list = None, timeout: float = 1.5) -> tuple:
    """优先通过环境变量，其次扫描 <root>/daemon/*.json 发现本机 Antigravity 当前登录邮箱。"""
    env_addr = str(os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    env_csrf = str(os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if env_addr and env_csrf:
        for proto in ("http", "https"):
            em = _probe_ls_user_email(env_addr, env_csrf, timeout=timeout, scheme=proto)
            if em:
                return em, "antigravity_ls_env"

    daemon_dirs = []
    seen_dirs = set()

    def _add_dir(p: pathlib.Path):
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        key = str(rp).lower()
        if key not in seen_dirs and rp.is_dir():
            seen_dirs.add(key)
            daemon_dirs.append(rp)

    gemini_dir = pathlib.Path.home() / ".gemini"
    try:
        gemini_res = str(gemini_dir.resolve()).lower()
    except Exception:
        gemini_res = str(gemini_dir).lower()

    include_home_scan = not roots
    for item in (roots or []):
        root_p = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else item
        if root_p:
            rp_obj = pathlib.Path(root_p)
            _add_dir(rp_obj / "daemon")
            try:
                if str(rp_obj.resolve()).lower().startswith(gemini_res):
                    include_home_scan = True
            except Exception:
                pass
    if include_home_scan:
        env_app = str(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip()
        if env_app:
            _add_dir(pathlib.Path(env_app).expanduser() / "daemon")
        if gemini_dir.is_dir():
            try:
                for sub in gemini_dir.iterdir():
                    if sub.is_dir():
                        _add_dir(sub / "daemon")
            except Exception:
                pass

    cand_files = []
    for ddir in daemon_dirs:
        try:
            for f in ddir.glob("*.json"):
                if f.is_file():
                    cand_files.append((f.stat().st_mtime, f))
        except Exception:
            continue
    cand_files.sort(key=lambda x: x[0], reverse=True)

    alive_entries = []
    fallback_entries = []
    for _mtime, fpath in cand_files[:24]:
        try:
            obj = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        token = str(obj.get("csrfToken") or "").strip()
        if not token:
            continue
        endpoints = []
        http_port = obj.get("httpPort") or obj.get("port")
        https_port = obj.get("httpsPort")
        if http_port:
            try:
                endpoints.append((f"127.0.0.1:{int(http_port)}", "http"))
            except Exception:
                pass
        if https_port:
            try:
                endpoints.append((f"127.0.0.1:{int(https_port)}", "https"))
            except Exception:
                pass
        if not endpoints:
            continue
        pid = obj.get("pid")
        pid_ok = True
        if pid is not None:
            try:
                pid_ok = _is_pid_alive(int(pid))
            except Exception:
                pid_ok = True
        if pid_ok:
            alive_entries.append((endpoints, token))
        else:
            fallback_entries.append((endpoints, token))

    # 第一轮：优先探测 PID 存活的 daemon；第二轮：兜底探测最近 6 个候选回环端口（防跨权限 PID 检查误杀）
    for group in (alive_entries, fallback_entries[:6]):
        for endpoints, token in group:
            for addr, proto in endpoints:
                em = _probe_ls_user_email(addr, token, timeout=timeout, scheme=proto)
                if em:
                    return em, "antigravity_ls_daemon"
    return "", ""


class QuotaClient:
    """可独立运行、也可被 Antigravity MCP Server 直接复用的采集上报客户端。"""

    def __init__(
        self,
        config_path: pathlib.Path = DEFAULT_CONFIG_PATH,
        state_path: pathlib.Path = DEFAULT_STATE_PATH,
        readonly: bool = False,
    ):
        self.config_path = pathlib.Path(config_path)
        self.state_path = pathlib.Path(state_path)
        self.readonly = bool(readonly)
        self._lock = threading.RLock()
        self._last_detected_email = ""
        self._last_gate_decision = "open"
        self._in_backfill_rescan = False
        self.config = self._load_config()
        self.state = self._load_state()
        self.device_id = self._ensure_device_id()

    def _load_config(self) -> dict:
        if not self.config_path.is_file():
            raise FileNotFoundError(f"客户端配置文件不存在: {self.config_path}")
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        return cfg

    def reload_config(self) -> dict:
        with self._lock:
            self.config = self._load_config()
            self.device_id = self._ensure_device_id()
            return dict(self.config)

    @staticmethod
    def _infer_source_tag(root_path: pathlib.Path, idx: int = 0) -> str:
        name = root_path.name.lower()
        if name == "antigravity":
            return "app"
        if name == "antigravity-cli":
            return "cli"
        if name == "antigravity-ide":
            return "ide"
        return "app" if idx == 0 else f"dir{idx}"

    @property
    def agy_roots(self) -> list:
        """返回 [(source_tag, Path), ...]；默认同时探测 App、agy CLI 与 Antigravity IDE 目录。"""
        custom_list = self.config.get("antigravity_dirs")
        if isinstance(custom_list, list) and any(str(x or "").strip() for x in custom_list):
            out = []
            seen = set()
            for idx, item in enumerate(custom_list):
                s = str(item or "").strip()
                if not s:
                    continue
                p = pathlib.Path(s).expanduser()
                key = str(p.resolve()) if p.exists() else str(p)
                if key in seen:
                    continue
                seen.add(key)
                out.append((self._infer_source_tag(p, idx), p))
            if out:
                return out

        custom = str(self.config.get("antigravity_dir") or "").strip()
        if custom:
            p = pathlib.Path(custom).expanduser()
            return [(self._infer_source_tag(p, 0), p)]

        gemini_home = pathlib.Path.home() / ".gemini"
        candidates = [
            ("app", gemini_home / "antigravity"),
            ("cli", gemini_home / "antigravity-cli"),
            ("ide", gemini_home / "antigravity-ide"),
        ]
        found = [(tag, p) for tag, p in candidates if p.is_dir()]
        return found if found else [("app", gemini_home / "antigravity")]

    @property
    def agy_root(self) -> pathlib.Path:
        return self.agy_roots[0][1]

    @property
    def user_id(self) -> str:
        return str(self.config.get("user_id") or "owner").strip()

    @property
    def device_name(self) -> str:
        custom = str(self.config.get("device_name") or "").strip()
        return custom or socket.gethostname() or platform.node() or "unknown-device"

    @property
    def os_info(self) -> str:
        return f"{platform.system()} {platform.release()}"[:80]

    def _load_state(self) -> dict:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("files", {})
                    data.setdefault("pending_events", [])
                    data.setdefault("last_statuses", {})
                    data.setdefault("server_allowed_account_emails", [])
                    data.setdefault("server_quota_sync_allowed_emails", [])
                    data.setdefault("server_billing_start_ts", 0)
                    data.setdefault("allowlist_rewound_keys", [])
                    data.setdefault("account_filter", {})
                    return data
            except Exception:
                pass
        return {
            "device_id": "",
            "files": {},
            "pending_events": [],
            "last_statuses": {},
            "server_allowed_account_emails": [],
            "server_quota_sync_allowed_emails": [],
            "server_billing_start_ts": 0,
            "allowlist_rewound_keys": [],
            "account_filter": {},
            "last_sync_ts": 0,
            "last_error": "",
            "last_parser_mode": "db",
            "last_schema_warning": "",
        }

    def get_allowed_account_emails(self) -> list:
        """返回生效的拼车账号邮箱白名单：优先本地 client_config.json，其次服务端下发白名单。"""
        cfg = self.config or {}
        local_raw = cfg.get("allowed_account_emails")
        if local_raw is None:
            local_raw = cfg.get("allowed_emails")
        local_list = normalize_email_patterns(local_raw)
        if local_list:
            return local_list
        return normalize_email_patterns((self.state or {}).get("server_allowed_account_emails"))

    def get_quota_sync_allowed_emails(self) -> list:
        """返回允许同步 5h/周官方水位的账号邮箱白名单：优先本地配置，其次服务端下发。"""
        cfg = self.config or {}
        qa = cfg.get("quota_auto_sync") if isinstance(cfg.get("quota_auto_sync"), dict) else {}
        local_raw = qa.get("allowed_emails")
        if local_raw is None:
            local_raw = cfg.get("quota_sync_allowed_emails")
        local_list = normalize_email_patterns(local_raw)
        if local_list:
            return local_list
        return normalize_email_patterns((self.state or {}).get("server_quota_sync_allowed_emails"))

    def detect_current_account_email(self, roots: list = None) -> tuple:
        """探测本机 Antigravity 当前登录邮箱：优先 LS GetUserStatus，失败回退 mgy 回环接口。"""
        em, src = _detect_ls_email_from_roots(roots or self.agy_roots, timeout=1.5)
        if em:
            return em, src
        try:
            snap = self._fetch_mgy_gemini_quotas(timeout=2.0)
            mgy_em = str((snap or {}).get("email") or "").strip().lower()
            if mgy_em:
                return mgy_em, "mgy"
        except Exception:
            pass
        return "", ""

    def _evaluate_account_gate(self, roots: list = None) -> dict:
        allowlist = self.get_allowed_account_emails()
        if not allowlist:
            return {
                "enabled": False,
                "allowed": True,
                "decision": "open",
                "email": "",
                "email_masked": "",
                "source": "",
                "allowlist": [],
            }
        em, src = self.detect_current_account_email(roots=roots)
        if not em:
            return {
                "enabled": True,
                "allowed": False,
                "decision": "defer_unknown",
                "email": "",
                "email_masked": "",
                "source": "",
                "allowlist": allowlist,
            }
        matched = email_matches_allowlist(em, allowlist)
        return {
            "enabled": True,
            "allowed": matched,
            "decision": "allow" if matched else "skip_other",
            "email": em,
            "email_masked": mask_email(em),
            "source": src,
            "allowlist": allowlist,
        }

    def _save_state(self) -> None:
        if self.readonly:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _ensure_device_id(self) -> str:
        existing = str(self.state.get("device_id") or "").strip()
        if existing:
            return existing
        for _tag, root_dir in self.agy_roots:
            inst_file = root_dir / "installation_id"
            if inst_file.is_file():
                try:
                    raw_id = inst_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw_id:
                        digest = hashlib.sha256(f"ag-quota-pool-dev:{raw_id}".encode("utf-8")).hexdigest()[:10]
                        dev_id = f"dev-{digest}"
                        self.state["device_id"] = dev_id
                        self._save_state()
                        return dev_id
                except Exception:
                    pass
        dev_id = f"dev-{uuid.uuid4().hex[:10]}"
        self.state["device_id"] = dev_id
        self._save_state()
        return dev_id

    def _parse_session(self, conv_id: str, db_path: pathlib.Path, transcript_path: pathlib.Path = None):
        """对单个会话执行双轨解析：优先 conversations/<id>.db，失败或空产时降级 transcript.jsonl。"""
        if transcript_path is None:
            transcript_path = self.agy_root / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        db_err = ""
        records = []

        if db_path.is_file():
            try:
                records = parse_conversation_db(db_path)
            except Exception as exc:
                db_err = f"db解析异常: {str(exc)[:120]}"
                records = []
                low_err = str(exc).lower()
                # 数据库短暂锁竞争时不降级到备轨，等待下一轮重试主轨以避免游标污染
                if "locked" in low_err or "busy" in low_err:
                    return [], "db_retry", db_err

        if records:
            return records, "db", ""

        # 主轨无产出或非锁异常：尝试备轨 transcript.jsonl
        if transcript_path.is_file():
            fb_records = parse_transcript_fallback(transcript_path)
            if fb_records:
                warn = db_err or "conversations/*.db 未解析出 gen_metadata，已自动降级到 transcript.jsonl"
                return fb_records, "transcript_fallback", warn

        return [], "db", db_err

    def _has_dirty_conversation_files(self, roots: list, target_conv_id: str = None) -> bool:
        """检查本地是否存在相比上次扫描发生变动的会话文件，用于避免软件空闲关闭时误发白名单警告。"""
        files_state = self.state.get("files") or {}
        for tag, root_dir in roots:
            conv_dir = root_dir / "conversations"
            brain_dir = root_dir / "brain"
            candidates = {}
            if target_conv_id:
                db_p = conv_dir / f"{target_conv_id}.db"
                tr_p = brain_dir / target_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
                if db_p.is_file() or tr_p.is_file():
                    candidates[target_conv_id] = (db_p, tr_p)
            else:
                if conv_dir.is_dir():
                    for p in conv_dir.iterdir():
                        if p.is_file() and p.suffix == ".db":
                            cid = p.stem
                            candidates[cid] = (p, brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl")
                if brain_dir.is_dir():
                    for d in brain_dir.iterdir():
                        if d.is_dir() and d.name not in candidates:
                            tr_p = d / ".system_generated" / "logs" / "transcript.jsonl"
                            if tr_p.is_file():
                                candidates[d.name] = (conv_dir / f"{d.name}.db", tr_p)
            for cid, (db_p, tr_p) in candidates.items():
                sig_parts = []
                if db_p.is_file():
                    try:
                        s, _ = _file_sig_with_wal(db_p)
                        sig_parts.append("db:" + s)
                    except OSError:
                        continue
                if tr_p.is_file():
                    try:
                        tst = tr_p.stat()
                        sig_parts.append(f"tr:{tst.st_mtime_ns}:{tst.st_size}")
                    except OSError:
                        pass
                if not sig_parts:
                    continue
                combined_sig = ";".join(sig_parts)
                state_key = f"{tag}:{cid}"
                fstate = files_state.get(state_key) or (files_state.get(cid) if tag == "app" else None) or {}
                if fstate.get("sig") != combined_sig:
                    return True
        return False

    def _collect_new_events(
        self,
        target_conv_id: str = None,
        respect_debounce: bool = False,
        target_root: pathlib.Path = None,
    ) -> tuple:
        """扫描本地增量记录（兼容 App / agy CLI / IDE 多目录），返回 (new_events, parser_mode, schema_warning, scanned_files)。"""
        now = time.time()
        debounce_sec = float(self.config.get("idle_debounce_sec", 15))
        long_flush_sec = float(self.config.get("long_turn_flush_sec", 300))

        roots = list(self.agy_roots)
        if target_root is not None:
            tr_path = pathlib.Path(target_root).expanduser()
            tr_res = str(tr_path.resolve()) if tr_path.exists() else str(tr_path)
            matched = [
                (tag, p)
                for tag, p in roots
                if (str(p.resolve()) if p.exists() else str(p)) == tr_res
            ]
            roots = matched if matched else [(self._infer_source_tag(tr_path, 99), tr_path)]

        gate = self._evaluate_account_gate(roots=roots)
        self._last_detected_email = str(gate.get("email") or "").strip().lower()
        self._last_gate_decision = str(gate.get("decision") or "open")
        active_email = self._last_detected_email if self._last_gate_decision == "allow" else ""
        ev_uid = active_email or self.user_id
        af_prev = self.state.get("account_filter") if isinstance(self.state.get("account_filter"), dict) else {}
        skipped_total = int(af_prev.get("skipped_turns_total") or 0)
        af_snapshot = {
            "enabled": bool(gate["enabled"]),
            "allowed": bool(gate["allowed"]),
            "decision": gate["decision"],
            "email_masked": gate["email_masked"],
            "source": gate["source"],
            "allowlist": list(gate["allowlist"]),
            "skipped_turns_total": skipped_total,
            "last_skipped_turns": 0,
            "updated_ts": int(now),
        }
        self.state["account_filter"] = af_snapshot

        if gate["decision"] == "defer_unknown":
            has_dirty = self._has_dirty_conversation_files(roots, target_conv_id=target_conv_id)
            af_snapshot["has_dirty_files"] = bool(has_dirty)
            self.state["account_filter"] = af_snapshot
            warn_msg = "账号白名单已启用但暂未检测到当前登录邮箱，已暂缓采集上报" if has_dirty else ""
            return [], self.state.get("last_parser_mode", "db"), warn_msg, 0

        skip_non_pool = (gate["decision"] == "skip_other")

        statuses = {}
        for tag, root_dir in roots:
            st_map = read_summary_statuses(root_dir / "conversation_summaries.db")
            for cid, st_val in st_map.items():
                statuses[f"{tag}:{cid}"] = st_val
        prev_statuses = self.state.get("last_statuses") or {}

        # 收集候选会话：(source_tag, cid) -> (db_p, tr_p)
        candidates = {}
        for tag, root_dir in roots:
            conv_dir = root_dir / "conversations"
            brain_dir = root_dir / "brain"
            if target_conv_id:
                db_p = conv_dir / f"{target_conv_id}.db"
                tr_p = brain_dir / target_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
                if db_p.is_file() or tr_p.is_file():
                    candidates[(tag, target_conv_id)] = (db_p, tr_p)
            else:
                if conv_dir.is_dir():
                    for p in conv_dir.iterdir():
                        if p.is_file() and p.suffix == ".db":
                            cid = p.stem
                            tr_p = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                            candidates[(tag, cid)] = (p, tr_p)
                if brain_dir.is_dir():
                    for d in brain_dir.iterdir():
                        if d.is_dir() and (tag, d.name) not in candidates:
                            tr_p = d / ".system_generated" / "logs" / "transcript.jsonl"
                            if tr_p.is_file():
                                candidates[(tag, d.name)] = (conv_dir / f"{d.name}.db", tr_p)

        files_state = self.state.setdefault("files", {})
        new_events = []
        overall_parser = "db"
        warnings = []
        scanned = 0
        skipped_non_pool_turns = 0

        for (tag, cid), (db_p, tr_p) in sorted(candidates.items()):
            sig_parts = []
            latest_mtime = 0.0
            if db_p.is_file():
                try:
                    s, mt = _file_sig_with_wal(db_p)
                    sig_parts.append("db:" + s)
                    latest_mtime = max(latest_mtime, mt)
                except OSError:
                    continue
            if tr_p.is_file():
                try:
                    tst = tr_p.stat()
                    sig_parts.append(f"tr:{tst.st_mtime_ns}:{tst.st_size}")
                    latest_mtime = max(latest_mtime, tst.st_mtime)
                except OSError:
                    pass
            if not sig_parts:
                continue
            combined_sig = ";".join(sig_parts)
            state_key = f"{tag}:{cid}"
            # 向下兼容旧版无前缀游标（仅针对主 app 目录）
            if tag == "app" and state_key not in files_state and cid in files_state:
                files_state[state_key] = files_state.pop(cid)
            fstate = files_state.get(state_key) or {}
            cur_status = statuses.get(state_key, "idle")
            prev_status = prev_statuses.get(state_key, prev_statuses.get(cid, "idle"))
            just_finished = (prev_status == "running" and cur_status == "idle")

            if fstate.get("sig") == combined_sig and not just_finished:
                continue

            # 守护模式防抖：正在运行的对话等它结束或静默超过 debounce_sec，或长任务超过 long_flush_sec 再推
            # 注意：非拼车账号模式下跳过防抖，尽快推进本地游标，避免切回拼车账号时误补传
            if respect_debounce and not just_finished and not target_conv_id and not skip_non_pool:
                first_dirty = float(fstate.get("first_dirty_ts") or now)
                if cur_status == "running" and (now - latest_mtime) < debounce_sec and (now - first_dirty) < long_flush_sec:
                    fstate["first_dirty_ts"] = first_dirty
                    files_state[state_key] = fstate
                    continue

            scanned += 1
            records, pmode, warn = self._parse_session(cid, db_p, transcript_path=tr_p)
            if pmode == "db_retry":
                if warn:
                    warnings.append(warn)
                continue
            if pmode == "transcript_fallback":
                overall_parser = "transcript_fallback"
            if warn:
                warnings.append(warn)

            sent_turns = set(fstate.get("sent_turns") or [])
            by_mode = dict(fstate.get("max_turn_by_mode") or {})
            if pmode in by_mode:
                max_sent = int(by_mode[pmode])
            elif pmode == "db":
                max_sent = int(fstate.get("max_turn_index", -1))
            else:
                # 首次切换到备轨时，避免拿 db 游标阻断或覆盖，从当前记录重新核对（服务端会按 event_id 去重）
                max_sent = int(fstate.get("max_turn_index", -1)) if fstate.get("parser_mode") == pmode else -1

            # 自愈保护：db 模式下 gen_metadata.idx 单调递增，若游标高于实际最大 idx，说明曾被备轨虚高游标污染
            if pmode == "db" and records:
                max_rec_idx = max(int(rec["turn_index"]) for rec in records)
                if max_sent > max_rec_idx:
                    max_sent = -1
                    sent_turns.clear()

            added_this_file = 0

            for rec in records:
                tidx = int(rec["turn_index"])
                if tidx <= max_sent or tidx in sent_turns:
                    continue
                if skip_non_pool:
                    sent_turns.add(tidx)
                    skipped_non_pool_turns += 1
                    continue
                ev_id = make_event_id(ev_uid, cid, tidx)
                ev_obj = {
                    "event_id": ev_id,
                    "user_id": ev_uid,
                    "device_id": self.device_id,
                    "device_name": self.device_name,
                    "timestamp": rec["timestamp"],
                    "model_name": rec["model_name"],
                    "model_enum": rec["model_enum"],
                    "input_tokens": rec["input_tokens"],
                    "cached_tokens": rec["cached_tokens"],
                    "thinking_tokens": rec["thinking_tokens"],
                    "output_tokens": rec["output_tokens"],
                    "parser_mode": rec["parser_mode"],
                }
                if active_email:
                    ev_obj["account_email"] = active_email
                new_events.append(ev_obj)
                sent_turns.add(tidx)
                added_this_file += 1

            # 按 parser_mode 隔离游标，防止 transcript_fallback 行号膨胀污染 db 主轨游标
            if sent_turns:
                new_max = max(max_sent, max(sent_turns))
                by_mode[pmode] = new_max
                fstate["max_turn_by_mode"] = by_mode
                fstate["max_turn_index"] = new_max
                fstate.pop("sent_turns", None)
            elif pmode in by_mode or max_sent >= 0:
                by_mode[pmode] = max_sent
                fstate["max_turn_by_mode"] = by_mode
                fstate["max_turn_index"] = max_sent
            fstate["sig"] = combined_sig
            fstate["parser_mode"] = pmode
            fstate.pop("first_dirty_ts", None)
            files_state[state_key] = fstate

        if statuses:
            self.state["last_statuses"] = statuses

        if skipped_non_pool_turns > 0:
            af_snapshot["last_skipped_turns"] = skipped_non_pool_turns
            af_snapshot["skipped_turns_total"] = skipped_total + skipped_non_pool_turns
            self.state["account_filter"] = af_snapshot

        schema_warning = warnings[0] if warnings else ""
        return new_events, overall_parser, schema_warning, scanned

    def inspect(self, limit: int = 10) -> dict:
        """只读脱敏检查模式：不修改 state.json，不联网上传。"""
        all_events = []
        parsers = set()
        warnings = []
        sources_breakdown = {}
        seen_event_ids = set()
        total_sessions = 0

        for tag, root_dir in self.agy_roots:
            conv_dir = root_dir / "conversations"
            brain_dir = root_dir / "brain"
            conv_ids = set()
            if conv_dir.is_dir():
                for p in conv_dir.glob("*.db"):
                    conv_ids.add(p.stem)
            if brain_dir.is_dir():
                for d in brain_dir.iterdir():
                    if d.is_dir() and (d / ".system_generated" / "logs" / "transcript.jsonl").is_file():
                        conv_ids.add(d.name)

            total_sessions += len(conv_ids)
            src_events = 0
            for cid in sorted(conv_ids):
                tr_p = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                recs, pmode, warn = self._parse_session(cid, conv_dir / f"{cid}.db", transcript_path=tr_p)
                parsers.add(pmode)
                if warn:
                    warnings.append(warn)
                for rec in recs:
                    ev_id = make_event_id(self.user_id, cid, rec["turn_index"])
                    src_events += 1
                    if ev_id in seen_event_ids:
                        continue
                    seen_event_ids.add(ev_id)
                    all_events.append(
                        {
                            "event_id": ev_id,
                            "source": tag,
                            "user_id": self.user_id,
                            "device_id": self.device_id,
                            "device_name": self.device_name,
                            "timestamp": rec["timestamp"],
                            "model_name": rec["model_name"],
                            "model_enum": rec["model_enum"],
                            "input_tokens": rec["input_tokens"],
                            "cached_tokens": rec["cached_tokens"],
                            "thinking_tokens": rec["thinking_tokens"],
                            "output_tokens": rec["output_tokens"],
                            "parser_mode": rec["parser_mode"],
                        }
                    )
            sources_breakdown[tag] = {
                "dir": str(root_dir),
                "sessions": len(conv_ids),
                "events": src_events,
            }

        all_events.sort(key=lambda e: e["timestamp"], reverse=True)
        gate = self._evaluate_account_gate()
        return {
            "client_version": CLIENT_VERSION,
            "antigravity_dir": str(self.agy_root),
            "antigravity_dirs": [str(p) for _, p in self.agy_roots],
            "sources_breakdown": sources_breakdown,
            "user_id": self.user_id,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "account_filter": {
                "enabled": gate["enabled"],
                "decision": gate["decision"],
                "email_masked": gate["email_masked"],
                "source": gate["source"],
                "allowlist": gate["allowlist"],
            },
            "sessions_found": total_sessions,
            "total_events": len(all_events),
            "parsers_used": sorted(parsers),
            "warnings": warnings[:5],
            "totals": {
                "input_tokens": sum(e["input_tokens"] for e in all_events),
                "cached_tokens": sum(e["cached_tokens"] for e in all_events),
                "thinking_tokens": sum(e["thinking_tokens"] for e in all_events),
                "output_tokens": sum(e["output_tokens"] for e in all_events),
            },
            "sample_events": all_events[:limit],
        }

    def _urlopen_smart(self, req: urllib.request.Request, timeout: int = 15):
        """优先直连（绕过本机代理避免国内服务端 502），直连失败时回退系统代理。"""
        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            return direct_opener.open(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except Exception:
            return urllib.request.urlopen(req, timeout=timeout)

    def _http_json(self, method: str, path: str, body: dict = None, extra_headers: dict = None, timeout: int = 15) -> dict:
        base = str(self.config.get("server_url") or "").rstrip("/")
        if not base:
            raise ValueError("client_config.json 缺少 server_url")
        url = base + path
        headers = {
            "X-Group-Token": str(self.config.get("group_token") or ""),
            "User-Agent": f"ag-quota-pool-client/{CLIENT_VERSION}",
        }
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with self._urlopen_smart(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}

    def _rewind_files_since(self, since_ts: int) -> int:
        """回退 since_ts（含 60s 缓冲）之后改动过的会话游标，用于白名单新增邮箱后的一次性补采。"""
        if since_ts <= 0 or self.readonly:
            return 0
        files_state = self.state.get("files")
        if not isinstance(files_state, dict) or not files_state:
            return 0
        cutoff = float(since_ts) - 60.0
        rewound = 0
        for tag, root_dir in self.agy_roots:
            conv_dir = root_dir / "conversations"
            brain_dir = root_dir / "brain"
            cids = set()
            if conv_dir.is_dir():
                for p in conv_dir.iterdir():
                    if p.is_file() and p.suffix == ".db":
                        try:
                            _, mt = _file_sig_with_wal(p)
                            if mt >= cutoff:
                                cids.add(p.stem)
                        except OSError:
                            pass
            if brain_dir.is_dir():
                for d in brain_dir.iterdir():
                    if d.is_dir():
                        tr_p = d / ".system_generated" / "logs" / "transcript.jsonl"
                        if tr_p.is_file():
                            try:
                                if tr_p.stat().st_mtime >= cutoff:
                                    cids.add(d.name)
                            except OSError:
                                pass
            for cid in cids:
                for key in (f"{tag}:{cid}", cid):
                    if key in files_state:
                        files_state.pop(key, None)
                        rewound += 1
        return rewound

    def sync_once(
        self,
        target_conv_id: str = None,
        respect_debounce: bool = False,
        send_heartbeat: bool = True,
        target_root: pathlib.Path = None,
    ) -> dict:
        """执行一次增量扫描并推送 pending_events 队列（含断网保留）。"""
        with self._lock:
            new_events, pmode, warn, scanned = self._collect_new_events(
                target_conv_id=target_conv_id,
                respect_debounce=respect_debounce,
                target_root=target_root,
            )
            pending = list(self.state.get("pending_events") or [])
            if new_events:
                seen_ids = {e["event_id"] for e in pending if isinstance(e, dict) and e.get("event_id")}
                for ev in new_events:
                    if ev["event_id"] not in seen_ids:
                        pending.append(ev)
                        seen_ids.add(ev["event_id"])
                if len(pending) > MAX_PENDING_EVENTS:
                    pending = pending[-MAX_PENDING_EVENTS:]
                self.state["pending_events"] = pending

            af_dec = str((self.state.get("account_filter") or {}).get("decision") or "open")
            prev_warn = str(self.state.get("last_schema_warning") or "")
            is_prev_acct_warn = ("白名单" in prev_warn) or ("登录邮箱" in prev_warn)
            if pmode == "transcript_fallback" or warn:
                self.state["last_parser_mode"] = pmode
                self.state["last_schema_warning"] = warn
            elif scanned > 0:
                self.state["last_parser_mode"] = "db"
                self.state["last_schema_warning"] = ""
            elif is_prev_acct_warn and (af_dec in ("open", "allow", "skip_other") or not warn):
                self.state["last_schema_warning"] = ""

            # 保存新扫描出的队列，确保即使后续断网也不会丢游标
            self._save_state()

            if not pending and not send_heartbeat:
                return {
                    "ok": True,
                    "scanned": scanned,
                    "new_events": 0,
                    "inserted": 0,
                    "duplicated": 0,
                    "pending": 0,
                    "parser_mode": self.state.get("last_parser_mode", "db"),
                }

            total_inserted = 0
            total_duplicated = 0
            latest_ver = CLIENT_VERSION
            report_email = self._last_detected_email if self._last_gate_decision == "allow" else ""
            try:
                if not pending:
                    hb_body = {
                        "user_id": self.user_id,
                        "device_id": self.device_id,
                        "device_name": self.device_name,
                        "os_info": self.os_info,
                        "client_version": CLIENT_VERSION,
                        "parser_mode": self.state.get("last_parser_mode", "db"),
                        "schema_warning": self.state.get("last_schema_warning", ""),
                        "events": [],
                    }
                    if report_email:
                        hb_body["account_email"] = report_email
                    resp = self._http_json("POST", "/api/report", hb_body)
                    latest_ver = resp.get("latest_client_version", CLIENT_VERSION)
                else:
                    while pending:
                        batch = pending[:BATCH_SIZE]
                        batch_body = {
                            "user_id": self.user_id,
                            "device_id": self.device_id,
                            "device_name": self.device_name,
                            "os_info": self.os_info,
                            "client_version": CLIENT_VERSION,
                            "parser_mode": self.state.get("last_parser_mode", "db"),
                            "schema_warning": self.state.get("last_schema_warning", ""),
                            "events": batch,
                        }
                        if report_email:
                            batch_body["account_email"] = report_email
                        resp = self._http_json("POST", "/api/report", batch_body)
                        if not resp.get("ok"):
                            raise RuntimeError(resp.get("error") or "服务端拒绝上报")
                        total_inserted += int(resp.get("inserted") or 0)
                        total_duplicated += int(resp.get("duplicated") or 0)
                        latest_ver = resp.get("latest_client_version", CLIENT_VERSION)
                        pending = pending[len(batch) :]
                        self.state["pending_events"] = pending
                        self._save_state()

                assigned_uid = str(resp.get("assigned_user_id") or "").strip() if "resp" in locals() and isinstance(resp, dict) else ""
                if assigned_uid and assigned_uid != self.user_id and not self.readonly:
                    self._sync_assigned_user_id(assigned_uid)

                prev_server_allow = normalize_email_patterns(self.state.get("server_allowed_account_emails"))
                if "resp" in locals() and isinstance(resp, dict) and isinstance(resp.get("allowed_account_emails"), list):
                    self.state["server_allowed_account_emails"] = normalize_email_patterns(resp.get("allowed_account_emails"))
                if "resp" in locals() and isinstance(resp, dict) and isinstance(resp.get("quota_sync_allowed_emails"), list):
                    self.state["server_quota_sync_allowed_emails"] = normalize_email_patterns(resp.get("quota_sync_allowed_emails"))
                srv_start_ts = int(resp.get("billing_start_ts") or 0) if "resp" in locals() and isinstance(resp, dict) else 0
                if srv_start_ts > 0:
                    self.state["server_billing_start_ts"] = srv_start_ts
                if "resp" in locals() and isinstance(resp, dict) and isinstance(resp.get("shared_title_translate"), dict):
                    self.state["server_shared_title_translate"] = dict(resp.get("shared_title_translate"))

                # 白名单新增当前邮箱或服务端下发一次性补传指令时，回退该起点后的本地游标并立即补采
                rewound_sessions = 0
                if not self.readonly and not self._in_backfill_rescan and "resp" in locals() and isinstance(resp, dict):
                    new_server_allow = self.state.get("server_allowed_account_emails") or []
                    cur_em = str(self._last_detected_email or "").strip().lower()
                    if cur_em and (not new_server_allow or email_matches_allowlist(cur_em, new_server_allow)):
                        bf_target_ts = 0
                        if prev_server_allow and not email_matches_allowlist(cur_em, prev_server_allow) and srv_start_ts > 0:
                            bf_target_ts = srv_start_ts
                        srv_bf_ts = int(resp.get("backfill_since_ts") or 0)
                        srv_bf_emails = normalize_email_patterns(resp.get("backfill_emails"))
                        if srv_bf_ts > 0 and srv_bf_emails and email_matches_allowlist(cur_em, srv_bf_emails):
                            bf_target_ts = srv_bf_ts
                        if bf_target_ts > 0:
                            rkey = f"{cur_em}:{bf_target_ts}"
                            done_keys = list(self.state.get("allowlist_rewound_keys") or [])
                            if rkey not in done_keys:
                                rewound_sessions = self._rewind_files_since(bf_target_ts)
                                done_keys.append(rkey)
                                self.state["allowlist_rewound_keys"] = done_keys[-30:]
                                self._save_state()

                if rewound_sessions > 0 and not self._in_backfill_rescan:
                    self._in_backfill_rescan = True
                    try:
                        bf_res = self.sync_once(respect_debounce=False, send_heartbeat=False)
                        total_inserted += int(bf_res.get("inserted") or 0)
                        total_duplicated += int(bf_res.get("duplicated") or 0)
                        scanned += int(bf_res.get("scanned") or 0)
                    finally:
                        self._in_backfill_rescan = False

                self.state["last_sync_ts"] = int(time.time())
                self.state["last_error"] = ""
                self._save_state()
                auto_sync_res = None
                if send_heartbeat and self.get_quota_auto_sync_config().get("enabled"):
                    try:
                        auto_sync_res = self.sync_official_quota(force=False)
                    except Exception:
                        auto_sync_res = None
                return {
                    "ok": True,
                    "user_id": self.user_id,
                    "scanned": scanned,
                    "new_events": len(new_events),
                    "inserted": total_inserted,
                    "duplicated": total_duplicated,
                    "pending": len(pending),
                    "parser_mode": self.state.get("last_parser_mode", "db"),
                    "schema_warning": self.state.get("last_schema_warning", ""),
                    "latest_client_version": latest_ver,
                    "update_available": version_tuple(latest_ver) > version_tuple(CLIENT_VERSION),
                    "quota_auto_sync": auto_sync_res,
                    "account_filter": dict(self.state.get("account_filter") or {}),
                }
            except Exception as exc:
                self.state["last_error"] = str(exc)[:200]
                self._save_state()
                return {
                    "ok": False,
                    "error": str(exc)[:200],
                    "scanned": scanned,
                    "new_events": len(new_events),
                    "pending": len(pending),
                    "parser_mode": self.state.get("last_parser_mode", "db"),
                    "schema_warning": self.state.get("last_schema_warning", ""),
                }

    def _sync_assigned_user_id(self, assigned_uid: str) -> None:
        """当服务端将该设备归属或迁移到新的唯一成员 ID 时，静默同步本地 client_config.json。"""
        if not assigned_uid or assigned_uid == self.user_id or self.readonly:
            return
        self.config["user_id"] = assigned_uid
        targets = [self.config_path]
        alt = BASE_DIR / "client_config.json"
        if alt.is_file() and alt.resolve() != self.config_path.resolve():
            targets.append(alt)
        for cfg_p in targets:
            try:
                data = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else dict(self.config)
                data["user_id"] = assigned_uid
                tmp = cfg_p.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, cfg_p)
            except Exception:
                pass

    def fetch_dashboard(self, month: str = None) -> dict:
        path = "/api/dashboard" + (f"?month={month}" if month else "")
        return self._http_json("GET", path)

    def get_quota_auto_sync_config(self) -> dict:
        sec = (self.config or {}).get("quota_auto_sync")
        if not isinstance(sec, dict):
            sec = {}
        out = dict(DEFAULT_QUOTA_AUTO_SYNC_CONFIG)
        out["enabled"] = bool(sec.get("enabled", False))
        raw_url = str(sec.get("mgy_url") or DEFAULT_QUOTA_AUTO_SYNC_CONFIG["mgy_url"]).strip().rstrip("/")
        out["mgy_url"] = raw_url or DEFAULT_QUOTA_AUTO_SYNC_CONFIG["mgy_url"]
        try:
            out["min_interval_sec"] = max(30, int(sec.get("min_interval_sec", DEFAULT_QUOTA_AUTO_SYNC_CONFIG["min_interval_sec"])))
        except (TypeError, ValueError):
            out["min_interval_sec"] = DEFAULT_QUOTA_AUTO_SYNC_CONFIG["min_interval_sec"]
        try:
            out["min_delta_pct"] = max(0.1, float(sec.get("min_delta_pct", DEFAULT_QUOTA_AUTO_SYNC_CONFIG["min_delta_pct"])))
        except (TypeError, ValueError):
            out["min_delta_pct"] = DEFAULT_QUOTA_AUTO_SYNC_CONFIG["min_delta_pct"]
        out["auto_reset_on_new_cycle"] = bool(sec.get("auto_reset_on_new_cycle", True))
        return out

    def update_quota_auto_sync_config(self, patch: dict, extra_config_paths: list = None) -> dict:
        if not isinstance(patch, dict):
            patch = {}
        with self._lock:
            cur = self.get_quota_auto_sync_config()
            if "enabled" in patch and patch["enabled"] is not None:
                cur["enabled"] = bool(patch["enabled"])
            if patch.get("mgy_url"):
                cur["mgy_url"] = str(patch["mgy_url"]).strip().rstrip("/") or DEFAULT_QUOTA_AUTO_SYNC_CONFIG["mgy_url"]
            if "min_interval_sec" in patch and patch["min_interval_sec"] is not None:
                cur["min_interval_sec"] = max(30, int(patch["min_interval_sec"]))
            if "min_delta_pct" in patch and patch["min_delta_pct"] is not None:
                cur["min_delta_pct"] = max(0.1, float(patch["min_delta_pct"]))
            if "auto_reset_on_new_cycle" in patch and patch["auto_reset_on_new_cycle"] is not None:
                cur["auto_reset_on_new_cycle"] = bool(patch["auto_reset_on_new_cycle"])

            self.config["quota_auto_sync"] = cur
            targets = [self.config_path]
            for ep in (extra_config_paths or []):
                p = pathlib.Path(ep)
                if p.is_file() and p.resolve() != self.config_path.resolve():
                    targets.append(p)
            for cfg_p in targets:
                try:
                    data = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else dict(self.config)
                    data["quota_auto_sync"] = cur
                    tmp = cfg_p.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, cfg_p)
                except Exception:
                    pass
            return cur

    def _fetch_mgy_gemini_quotas(self, mgy_url: str = "", timeout: float = 3.0) -> dict:
        """从本机 Multigravity (mgy) 回环接口读取实时 Gemini 5h/周额度（不读取 Claude 桶）。"""
        base = str(mgy_url or self.get_quota_auto_sync_config()["mgy_url"]).strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("mgy_url 必须以 http:// 或 https:// 开头")
        req = urllib.request.Request(
            base + "/api/v1/cockpit/quotas",
            headers={"Accept": "application/json", "User-Agent": f"ag-quota-pool-client/{CLIENT_VERSION}"},
            method="GET",
        )
        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct_opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw) if raw.strip() else {}
        cur = data.get("current_account")
        if not isinstance(cur, dict):
            raise RuntimeError("mgy 当前无活跃账号快照")

        def parse_iso_ts(raw_str: str) -> int:
            s = str(raw_str or "").strip()
            if not s:
                return 0
            try:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                return max(0, int(dt.datetime.fromisoformat(s).timestamp()))
            except Exception:
                return 0

        def parse_bucket(raw_bucket):
            if not isinstance(raw_bucket, dict):
                return None
            if bool(raw_bucket.get("is_stale")):
                return None
            if raw_bucket.get("remaining_percent") is not None:
                pct = float(raw_bucket["remaining_percent"])
            elif raw_bucket.get("remaining_fraction") is not None:
                pct = float(raw_bucket["remaining_fraction"]) * 100.0
            else:
                return None
            pct = round(max(0.0, min(100.0, pct)), 1)
            r_str = str(raw_bucket.get("reset_time") or "").strip()
            return {
                "pct": pct,
                "reset_time": r_str,
                "reset_at_ts": parse_iso_ts(r_str),
                "reset_friendly": str(raw_bucket.get("reset_friendly") or "").strip(),
            }

        return {
            "ok": True,
            "source": str(data.get("source") or "").strip(),
            "email": str(cur.get("email") or "").strip(),
            "5h": parse_bucket(cur.get("gemini_5h")),
            "weekly": parse_bucket(cur.get("gemini_weekly")),
        }

    @staticmethod
    def _should_auto_reset_window(prev_win: dict, cur_pct: float, cur_reset: str) -> bool:
        if not isinstance(prev_win, dict) or cur_pct < 99.0:
            return False
        prev_pct = prev_win.get("last_pct")
        if prev_pct is None:
            return False
        prev_pct = float(prev_pct)
        prev_reset = str(prev_win.get("last_reset_time") or "").strip()
        marker = cur_reset or "__ready__"
        if str(prev_win.get("last_reset_marker") or "") == marker and prev_win.get("last_reset_triggered"):
            return False
        if prev_pct < 95.0:
            return True
        if prev_reset and cur_reset != prev_reset and prev_pct < 99.5:
            return True
        return False

    def sync_official_quota(self, force: bool = False) -> dict:
        """从本机 mgy 读取 Gemini 5h/周水位并按需自动校准或重置共享池。"""
        with self._lock:
            cfg = self.get_quota_auto_sync_config()
            if not force and not cfg["enabled"]:
                return {"ok": True, "skipped": "disabled", "action": "none"}

            st = self.state.setdefault("quota_auto_sync", {})
            now = int(time.time())
            try:
                snap = self._fetch_mgy_gemini_quotas(cfg["mgy_url"], timeout=3.0)
            except Exception as exc:
                err = str(exc)[:200]
                st["last_error"] = err
                st["last_probe_ts"] = now
                st["mgy_reachable"] = False
                self._save_state()
                if force:
                    raise RuntimeError(f"无法读取本机 mgy 水位 ({cfg['mgy_url']}): {err}") from exc
                return {"ok": False, "error": err, "action": "none"}

            st["last_error"] = ""
            st["last_probe_ts"] = now
            st["mgy_reachable"] = True
            st["last_source"] = snap.get("source") or ""

            snap_email = str(snap.get("email") or "").strip().lower()
            quota_sync_allow = self.get_quota_sync_allowed_emails()
            if quota_sync_allow:
                # 严格双校验：mgy 账号邮箱 + Antigravity 当前登录的 LS 邮箱均须命中指定水位同步账号
                ls_email, _ = _detect_ls_email_from_roots(self.agy_roots, timeout=1.5)
                ls_email = str(ls_email or "").strip().lower()
                if (
                    not snap_email
                    or not email_matches_allowlist(snap_email, quota_sync_allow)
                    or not ls_email
                    or not email_matches_allowlist(ls_email, quota_sync_allow)
                ):
                    st["last_action"] = "skipped_quota_sync_account_mismatch"
                    st["last_email_masked"] = mask_email(ls_email or snap_email)
                    self._save_state()
                    return {
                        "ok": True,
                        "skipped": "quota_sync_account_mismatch",
                        "action": "none",
                        "email_masked": mask_email(ls_email or snap_email),
                        "mgy_email_masked": mask_email(snap_email),
                    }
            else:
                allowlist = self.get_allowed_account_emails()
                if allowlist:
                    if not snap_email or not email_matches_allowlist(snap_email, allowlist):
                        st["last_action"] = "skipped_account_mismatch"
                        st["last_email_masked"] = mask_email(snap_email)
                        self._save_state()
                        return {
                            "ok": True,
                            "skipped": "account_mismatch",
                            "action": "none",
                            "email_masked": mask_email(snap_email),
                        }

            wins_state = st.setdefault("windows", {})
            reset_wins = []
            cal_payload = {}
            latest_vals = {}

            for wkey in ("5h", "weekly"):
                b = snap.get(wkey)
                if not b:
                    continue
                cur_pct = float(b["pct"])
                cur_reset = str(b["reset_time"] or "")
                cur_reset_ts = int(b.get("reset_at_ts") or 0)
                latest_vals[wkey] = {
                    "pct": cur_pct,
                    "reset_time": cur_reset,
                    "reset_at_ts": cur_reset_ts,
                    "reset_friendly": b.get("reset_friendly", ""),
                }
                prev_win = wins_state.get(wkey) if isinstance(wins_state.get(wkey), dict) else {}

                if cfg["auto_reset_on_new_cycle"] and self._should_auto_reset_window(prev_win, cur_pct, cur_reset):
                    reset_wins.append(wkey)
                    continue

                last_cal_pct = prev_win.get("last_cal_pct")
                last_cal_reset = str(prev_win.get("last_cal_reset_time") or "")
                last_cal_reset_sent = int(prev_win.get("last_cal_reset_at_sent") or 0)
                last_cal_ts = int(prev_win.get("last_cal_ts") or 0)
                need_reset_ts_sync = (
                    cur_pct < 100.0
                    and cur_reset_ts > now
                    and abs(cur_reset_ts - last_cal_reset_sent) >= 60
                )
                cooldown_ok = force or need_reset_ts_sync or ((now - last_cal_ts) >= cfg["min_interval_sec"])
                if not cooldown_ok:
                    continue

                changed = (
                    force
                    or need_reset_ts_sync
                    or last_cal_pct is None
                    or abs(cur_pct - float(last_cal_pct)) >= cfg["min_delta_pct"]
                    or (cur_reset != last_cal_reset and abs(cur_pct - float(last_cal_pct)) >= 0.1)
                    or ((now - last_cal_ts) >= 1800 and abs(cur_pct - float(last_cal_pct)) >= 0.5)
                )
                if changed:
                    cal_payload[wkey] = cur_pct

            reset_res = None
            cal_res = None
            actions_taken = []

            if reset_wins:
                win_arg = "both" if len(reset_wins) == 2 else reset_wins[0]
                reset_res = self.reset_quota(
                    window=win_arg,
                    confirm_text="确认",
                    note=f"auto-reset via mgy (Gemini {win_arg})",
                    account_email=snap_email,
                )
                actions_taken.append(f"reset:{win_arg}")
                st["last_reset_ts"] = now
                for wkey in reset_wins:
                    cur = latest_vals[wkey]
                    wins_state[wkey] = {
                        "last_pct": cur["pct"],
                        "last_reset_time": cur["reset_time"],
                        "last_cal_pct": 100.0,
                        "last_cal_reset_time": cur["reset_time"],
                        "last_cal_reset_at_sent": 0,
                        "last_cal_ts": now,
                        "last_reset_marker": cur["reset_time"] or "__ready__",
                        "last_reset_triggered": True,
                    }

            if cal_payload:
                r5 = latest_vals.get("5h", {}).get("reset_at_ts", 0) if ("5h" in cal_payload and cal_payload["5h"] < 100.0) else 0
                rw = latest_vals.get("weekly", {}).get("reset_at_ts", 0) if ("weekly" in cal_payload and cal_payload["weekly"] < 100.0) else 0
                cal_res = self.calibrate_quota(
                    pct_5h=cal_payload.get("5h"),
                    pct_weekly=cal_payload.get("weekly"),
                    note="auto-sync via mgy (Gemini)",
                    reset_at_5h=r5 if r5 > now else None,
                    reset_at_weekly=rw if rw > now else None,
                    account_email=snap_email,
                )
                actions_taken.append("calibrate")
                st["last_cal_ts"] = now
                for wkey, pct_val in cal_payload.items():
                    cur = latest_vals[wkey]
                    prev = wins_state.get(wkey) if isinstance(wins_state.get(wkey), dict) else {}
                    sent_rts = int(cur.get("reset_at_ts") or 0) if (pct_val < 100.0 and int(cur.get("reset_at_ts") or 0) > now) else 0
                    wins_state[wkey] = {
                        "last_pct": pct_val,
                        "last_reset_time": cur["reset_time"],
                        "last_cal_pct": pct_val,
                        "last_cal_reset_time": cur["reset_time"],
                        "last_cal_reset_at_sent": sent_rts,
                        "last_cal_ts": now,
                        "last_reset_marker": cur["reset_time"] or "__ready__",
                        "last_reset_triggered": False if pct_val < 99.0 else bool(prev.get("last_reset_triggered")),
                    }

            # 记录未触发上传的最新观测值，保证下次周期变化/回满时能正确比对
            for wkey, cur in latest_vals.items():
                if wkey in reset_wins or wkey in cal_payload:
                    continue
                prev = wins_state.get(wkey) if isinstance(wins_state.get(wkey), dict) else {}
                prev["last_pct"] = cur["pct"]
                prev["last_reset_time"] = cur["reset_time"]
                if cur["pct"] < 99.0:
                    prev["last_reset_triggered"] = False
                wins_state[wkey] = prev

            if actions_taken:
                st["last_sync_ts"] = now
                st["last_action"] = ",".join(actions_taken)
            self._save_state()
            return {
                "ok": True,
                "action": "+".join(actions_taken) if actions_taken else "noop",
                "reset_windows": reset_wins,
                "calibrated": cal_payload,
                "snapshot": latest_vals,
                "reset_result": reset_res,
                "calibration_result": cal_res,
            }

    def calibrate_quota(self, pct_5h=None, pct_weekly=None, note: str = "", reset_at_5h=None, reset_at_weekly=None, account_email: str = "") -> dict:
        body = {
            "pct_5h": pct_5h,
            "pct_weekly": pct_weekly,
            "reporter": f"{self.user_id} ({self.device_name})",
            "user_id": self.user_id,
            "device_id": self.device_id,
            "note": note,
        }
        if account_email:
            body["account_email"] = str(account_email).strip().lower()
        if reset_at_5h:
            body["reset_at_5h"] = int(reset_at_5h)
        if reset_at_weekly:
            body["reset_at_weekly"] = int(reset_at_weekly)
        return self._http_json("POST", "/api/quota/calibrate", body)

    def reset_quota(self, window: str = "both", confirm_text: str = "", note: str = "", account_email: str = "") -> dict:
        """重置 5h / 周水位至 100%，强制输入「确认」二字。"""
        if str(confirm_text or "").strip() != "确认":
            raise ValueError("必须输入「确认」二字才能重置额度")
        body = {
            "window": window,
            "confirm_text": str(confirm_text).strip(),
            "reporter": f"{self.user_id} ({self.device_name})",
            "user_id": self.user_id,
            "device_id": self.device_id,
            "note": note,
        }
        if account_email:
            body["account_email"] = str(account_email).strip().lower()
        return self._http_json("POST", "/api/quota/reset", body)

    def rename_device(self, new_name: str, extra_config_paths: list = None) -> dict:
        """修改本机设备名：持久化到本地 client_config.json 并实时同步到拼车服务端。"""
        cleaned = str(new_name or "").strip()[:80]
        if not cleaned:
            raise ValueError("设备名称不能为空")
        with self._lock:
            self.config["device_name"] = cleaned
            targets = [self.config_path]
            for ep in (extra_config_paths or []):
                p = pathlib.Path(ep)
                if p.is_file() and p.resolve() != self.config_path.resolve():
                    targets.append(p)
            for cfg_p in targets:
                try:
                    data = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else dict(self.config)
                    data["device_name"] = cleaned
                    tmp = cfg_p.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, cfg_p)
                except Exception:
                    pass
        remote_res = self._http_json(
            "POST",
            "/api/device/rename",
            {
                "device_id": self.device_id,
                "user_id": self.user_id,
                "device_name": cleaned,
            },
        )
        return {"ok": True, "device_id": self.device_id, "device_name": cleaned, "remote": remote_res}

    def rename_member(self, display_name: str, user_id: str = None) -> dict:
        """修改指定成员（默认当前用户）在服务端看板的显示名称。"""
        cleaned = str(display_name or "").strip()[:64]
        uid = str(user_id or self.user_id).strip()[:64]
        if not cleaned:
            raise ValueError("成员名称不能为空")
        return self._http_json(
            "POST",
            "/api/member/rename",
            {"user_id": uid, "display_name": cleaned},
        )

    def check_update(self) -> dict:
        meta = self._http_json("GET", "/api/client/version")
        latest = str(meta.get("version") or CLIENT_VERSION)
        return {
            "ok": True,
            "current_version": CLIENT_VERSION,
            "latest_version": latest,
            "sha256": meta.get("sha256", ""),
            "update_available": version_tuple(latest) > version_tuple(CLIENT_VERSION),
        }

    def check_plugin_update(self) -> dict:
        """优先检查服务端整包插件 manifest，若尚未发布整包则回退单文件检查。"""
        try:
            meta = self._http_json("GET", "/api/plugin/manifest")
            if meta.get("available"):
                latest = str(meta.get("version") or CLIENT_VERSION)
                return {
                    "ok": True,
                    "mode": "bundle",
                    "current_version": CLIENT_VERSION,
                    "latest_version": latest,
                    "sha256": meta.get("sha256", ""),
                    "changelog": meta.get("changelog", ""),
                    "update_available": version_tuple(latest) > version_tuple(CLIENT_VERSION),
                }
        except Exception:
            pass
        info = self.check_update()
        info["mode"] = "single"
        return info

    @staticmethod
    def _read_disk_plugin_version(plugin_dir: pathlib.Path) -> str:
        pdir = pathlib.Path(plugin_dir)
        pj = pdir / "plugin.json"
        if pj.is_file():
            try:
                data = json.loads(pj.read_text(encoding="utf-8"))
                ver = str(data.get("version") or "").strip()
                if ver:
                    return ver
            except Exception:
                pass
        ca = pdir / "client_agent.py"
        if ca.is_file():
            try:
                m = re.search(r'CLIENT_VERSION\s*=\s*["\']([^"\']+)["\']', ca.read_text(encoding="utf-8", errors="replace"))
                if m:
                    return m.group(1).strip()
            except Exception:
                pass
        return CLIENT_VERSION

    def apply_plugin_bundle_update(self, plugin_dir: pathlib.Path, force: bool = False) -> dict:
        """从服务端下载整包 plugin bundle.zip，严格校验 SHA256 与白名单后原子更新代码文件（绝不动配置/state）。"""
        info = self.check_plugin_update()
        if not force and not info.get("update_available"):
            return {"ok": True, "updated": False, "version": CLIENT_VERSION, "message": f"当前已是最新版本 v{CLIENT_VERSION}"}

        disk_ver = self._read_disk_plugin_version(plugin_dir)
        latest_ver = str(info.get("latest_version") or CLIENT_VERSION)
        if not force and version_tuple(disk_ver) >= version_tuple(latest_ver):
            return {
                "ok": True,
                "updated": True,
                "already_on_disk": True,
                "mode": info.get("mode", "bundle"),
                "old_version": CLIENT_VERSION,
                "new_version": disk_ver,
                "changelog": info.get("changelog", ""),
                "message": f"磁盘插件已升级至 v{disk_ver}，重开面板或刷新插件即生效",
            }

        if info.get("mode") != "bundle":
            target_agent = pathlib.Path(plugin_dir) / "client_agent.py"
            return self.self_update(target_script=target_agent if target_agent.is_file() else None)

        expected_sha = info.get("sha256") or ""
        base = str(self.config.get("server_url") or "").rstrip("/")
        req = urllib.request.Request(
            base + "/api/plugin/bundle.zip",
            headers={
                "X-Group-Token": str(self.config.get("group_token") or ""),
                "User-Agent": f"ag-quota-pool-client/{CLIENT_VERSION}",
            },
            method="GET",
        )
        with self._urlopen_smart(req, timeout=25) as resp:
            raw = resp.read()
            hdr_sha = resp.headers.get("X-Bundle-SHA256") or ""

        actual_sha = hashlib.sha256(raw).hexdigest()
        if expected_sha and actual_sha != expected_sha:
            raise RuntimeError(f"整包 SHA256 校验失败: expected={expected_sha[:12]} actual={actual_sha[:12]}")
        if hdr_sha and actual_sha != hdr_sha:
            raise RuntimeError("响应头 X-Bundle-SHA256 不一致，中止升级")

        pdir = pathlib.Path(plugin_dir).resolve()
        updated_files = []
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                norm = member.filename.replace("\\", "/").lstrip("/")
                if ".." in norm.split("/") or norm not in ALLOWED_BUNDLE_FILES:
                    continue
                dst = (pdir / norm).resolve()
                if not str(dst).startswith(str(pdir)):
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                content = zf.read(member.filename)
                tmp = dst.with_suffix(dst.suffix + ".new")
                tmp.write_bytes(content)
                os.replace(tmp, dst)
                updated_files.append(norm)

        if not updated_files:
            raise RuntimeError("升级包中未包含可更新的白名单代码文件")

        return {
            "ok": True,
            "updated": True,
            "mode": "bundle",
            "old_version": CLIENT_VERSION,
            "new_version": info["latest_version"],
            "changelog": info.get("changelog", ""),
            "files": sorted(updated_files),
        }

    def self_update(self, target_script: pathlib.Path = None) -> dict:
        """从服务端下载新版 client_agent.py，校验 SHA256 后原子替换。"""
        info = self.check_update()
        expected_sha = info.get("sha256") or ""
        if not info.get("update_available"):
            return {"ok": True, "updated": False, "message": f"当前已是最新版本 v{CLIENT_VERSION}"}
        base = str(self.config.get("server_url") or "").rstrip("/")
        req = urllib.request.Request(
            base + "/api/client/download",
            headers={"X-Group-Token": str(self.config.get("group_token") or "")},
            method="GET",
        )
        with self._urlopen_smart(req, timeout=20) as resp:
            raw = resp.read()
            hdr_sha = resp.headers.get("X-Client-SHA256") or ""
        actual_sha = hashlib.sha256(raw).hexdigest()
        if expected_sha and actual_sha != expected_sha:
            raise RuntimeError(f"SHA256 校验失败: expected={expected_sha[:12]} actual={actual_sha[:12]}")
        if hdr_sha and actual_sha != hdr_sha:
            raise RuntimeError("响应头 SHA256 不一致，中止更新")

        dst = pathlib.Path(target_script) if target_script else pathlib.Path(__file__).resolve()
        bak = dst.with_suffix(".py.bak")
        if dst.is_file():
            bak.write_bytes(dst.read_bytes())
        tmp = dst.with_suffix(".py.new")
        tmp.write_bytes(raw)
        os.replace(tmp, dst)
        return {
            "ok": True,
            "updated": True,
            "old_version": CLIENT_VERSION,
            "new_version": info["latest_version"],
            "path": str(dst),
        }

    def get_local_status(self) -> dict:
        with self._lock:
            qa_cfg = self.get_quota_auto_sync_config()
            qa_st = self.state.get("quota_auto_sync") or {}
            wins = qa_st.get("windows") or {}
            af_st = dict(self.state.get("account_filter") or {})
            allowlist = self.get_allowed_account_emails()
            af_st.setdefault("enabled", bool(allowlist))
            af_st["allowlist"] = allowlist
            af_st.setdefault("decision", "open" if not allowlist else "defer_unknown")
            af_st.setdefault("email_masked", "")
            af_st.setdefault("source", "")
            af_st.setdefault("skipped_turns_total", 0)
            return {
                "client_version": CLIENT_VERSION,
                "user_id": self.user_id,
                "device_id": self.device_id,
                "device_name": self.device_name,
                "server_url": str(self.config.get("server_url") or ""),
                "pending_count": len(self.state.get("pending_events") or []),
                "last_sync_ts": int(self.state.get("last_sync_ts") or 0),
                "last_error": str(self.state.get("last_error") or ""),
                "parser_mode": str(self.state.get("last_parser_mode") or "db"),
                "schema_warning": str(self.state.get("last_schema_warning") or ""),
                "antigravity_dir": str(self.agy_root),
                "antigravity_dirs": [str(p) for _, p in self.agy_roots],
                "sources": [tag for tag, _ in self.agy_roots],
                "account_filter": af_st,
                "shared_title_translate": dict(self.state.get("server_shared_title_translate") or {}),
                "quota_auto_sync": {
                    "enabled": bool(qa_cfg.get("enabled", False)),
                    "mgy_url": qa_cfg.get("mgy_url", "http://127.0.0.1:58900"),
                    "min_interval_sec": qa_cfg.get("min_interval_sec", 180),
                    "min_delta_pct": qa_cfg.get("min_delta_pct", 1.0),
                    "mgy_reachable": bool(qa_st.get("mgy_reachable", False)),
                    "last_sync_ts": int(qa_st.get("last_sync_ts") or 0),
                    "last_cal_ts": int(qa_st.get("last_cal_ts") or 0),
                    "last_reset_ts": int(qa_st.get("last_reset_ts") or 0),
                    "last_action": str(qa_st.get("last_action") or ""),
                    "last_error": str(qa_st.get("last_error") or ""),
                    "last_5h_pct": (wins.get("5h") or {}).get("last_pct"),
                    "last_weekly_pct": (wins.get("weekly") or {}).get("last_pct"),
                },
            }

    def run_daemon(self, stop_event: threading.Event = None):
        interval = max(10, int(self.config.get("poll_interval_sec", 60)))
        last_hb = 0.0
        while True:
            if stop_event and stop_event.is_set():
                break
            now = time.time()
            need_hb = (now - last_hb) >= max(interval, 60)
            res = self.sync_once(respect_debounce=True, send_heartbeat=need_hb)
            if res.get("ok") and need_hb:
                last_hb = now
            if res.get("ok") and res.get("update_available") and bool(self.config.get("auto_update", True)):
                try:
                    if (BASE_DIR / "plugin.json").is_file() or (BASE_DIR / "mcp_server.py").is_file():
                        up = self.apply_plugin_bundle_update(BASE_DIR, force=False)
                    else:
                        up = self.self_update()
                    if up.get("updated") and not up.get("already_on_disk"):
                        sys.stderr.write(f"[ag-quota-pool] 自动升级到 v{up['new_version']}，下次启动生效\n")
                except Exception as exc:
                    sys.stderr.write(f"[ag-quota-pool] 自动升级跳过: {exc}\n")
            if stop_event:
                if stop_event.wait(interval):
                    break
            else:
                time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="Antigravity Ultra 20x 本地脱敏用量采集器（纯标准库）")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="client_config.json 路径")
    parser.add_argument("--state", default=str(DEFAULT_STATE_PATH), help="state.json 路径")
    parser.add_argument("--inspect", action="store_true", help="仅在终端打印脱敏解析结果，不上传")
    parser.add_argument("--once", action="store_true", help="单次增量采集并上报后退出")
    parser.add_argument("--conv", default="", help="配合 --once，仅扫描指定 conversation_id")
    parser.add_argument("--root", default="", help="配合 --once，指定本次触发的 Antigravity 数据根目录（如 ~/.gemini/antigravity-cli）")
    parser.add_argument("--update", action="store_true", help="检查并从服务端校验 SHA256 升级客户端")
    parser.add_argument("--quiet", action="store_true", help="静默模式（不输出常规日志）")
    args = parser.parse_args()

    client = QuotaClient(
        config_path=pathlib.Path(args.config),
        state_path=pathlib.Path(args.state),
        readonly=bool(args.inspect),
    )

    if args.inspect:
        result = client.inspect(limit=10)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.update:
        result = client.self_update()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.once:
        root_hint = pathlib.Path(args.root.strip()).expanduser() if args.root.strip() else None
        result = client.sync_once(
            target_conv_id=args.conv.strip() or None,
            respect_debounce=False,
            send_heartbeat=True,
            target_root=root_hint,
        )
        if not args.quiet:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    if not args.quiet:
        print(
            f"[ag-quota-pool] client v{CLIENT_VERSION} started "
            f"(user={client.user_id}, device_id={client.device_id}, interval={client.config.get('poll_interval_sec', 60)}s)",
            flush=True,
        )
    try:
        client.run_daemon()
    except KeyboardInterrupt:
        if not args.quiet:
            print("\n[ag-quota-pool] client stopped.", flush=True)


if __name__ == "__main__":
    main()
