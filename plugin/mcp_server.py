#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零第三方依赖 Antigravity MCP App Server（纯 Python 3.9+ 标准库 stdio JSON-RPC 2.0）。

功能：
- 提供左侧主导航栏 (global) 与对话右侧边栏 (aux_pane) 双入口拼车小面板 (ui://ag-quota-pool/panel.html)
- 提供 App-only 工具供小面板安全拉取拼车看板、手动立即同步、提交水位校准、设备/成员改名与整包升级
- 内置低开销后台同步线程：每 60s 静默增量扫描，每 6 小时自动校验 SHA256 静默整包升级
"""

import argparse
import base64
import hashlib
import io
import json
import os
import pathlib
import re
import socket
import struct
import sys
import threading
import time
import urllib.request


def _force_utf8_stdio():
    """Windows Python <= 3.14 默认 stdio 为 GBK，强制切到 UTF-8 以防 MCP 中文乱码或写入 emoji 崩溃。"""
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

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent
for _cand in (PLUGIN_ROOT, PLUGIN_ROOT.parent):
    if str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import client_agent  # noqa: E402
try:
    import title_translator  # noqa: E402
except ImportError:
    title_translator = None

SERVER_NAME = "ag-quota-pool"
SERVER_VERSION = "2.0.1"
APP_URI = "ui://ag-quota-pool/panel.html"
APP_MIME = "text/html;profile=mcp-app"
PANEL_HTML_PATH = PLUGIN_ROOT / "ui" / "panel.html"
AUTO_UPDATE_CHECK_SEC = 6 * 3600
WS_BRIDGE_HOST = "127.0.0.1"
WS_BRIDGE_PORT = 58912
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
THEME_PILL_MARKER = "AG_QUOTA_POOL_PILL_MANAGED"


def _ws_encode_text(text: str) -> bytes:
    payload = text.encode("utf-8")
    n = len(payload)
    if n < 126:
        header = bytes([0x81, n])
    elif n < 65536:
        header = struct.pack("!BBH", 0x81, 126, n)
    else:
        header = struct.pack("!BBQ", 0x81, 127, n)
    return header + payload


def _ws_read_frame(conn: socket.socket):
    hdr = b""
    while len(hdr) < 2:
        chunk = conn.recv(2 - len(hdr))
        if not chunk:
            return None, b""
        hdr += chunk
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = conn.recv(2)
        if len(ext) < 2:
            return None, b""
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = conn.recv(8)
        if len(ext) < 8:
            return None, b""
        length = struct.unpack("!Q", ext)[0]
    mask = b""
    if masked:
        while len(mask) < 4:
            chunk = conn.recv(4 - len(mask))
            if not chunk:
                return None, b""
            mask += chunk
    data = bytearray()
    while len(data) < length:
        chunk = conn.recv(min(4096, length - len(data)))
        if not chunk:
            return None, b""
        data.extend(chunk)
    if masked and mask:
        for i in range(len(data)):
            data[i] ^= mask[i & 3]
    return opcode, bytes(data)


class QuotaPoolMCPServer:
    def __init__(self, data_dir: pathlib.Path = None, start_bg_sync: bool = True):
        self.data_dir = pathlib.Path(data_dir) if data_dir else PLUGIN_ROOT
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self._locate_config()
        self.state_path = self.data_dir / "state.json"
        self.title_state_path = self.data_dir / "title_state.json"
        self._stop_event = threading.Event()
        self._client = None
        self._client_lock = threading.RLock()
        self._update_status = {"updated": False, "new_version": "", "changelog": "", "checked_ts": 0}
        self._last_refresh_req_ts = 0.0
        self._ws_sock = None
        self._ws_clients = set()
        self._ws_lock = threading.Lock()
        self._ws_cache = (0.0, None)
        if start_bg_sync:
            self._sync_theme_patch_pill()
            self._ensure_ws_server()
            t = threading.Thread(target=self._bg_sync_loop, daemon=True, name="ag-quota-pool-sync")
            t.start()

    def _locate_config(self) -> pathlib.Path:
        for cand in (self.data_dir / "client_config.json", PLUGIN_ROOT / "client_config.json", PLUGIN_ROOT.parent / "client_config.json"):
            if cand.is_file():
                return cand
        return self.data_dir / "client_config.json"

    def _get_client(self):
        with self._client_lock:
            self.config_path = self._locate_config()
            if not self.config_path.is_file():
                return None
            if self._client is None:
                self._client = client_agent.QuotaClient(config_path=self.config_path, state_path=self.state_path)
            else:
                try:
                    self._client.reload_config()
                except Exception:
                    pass
            return self._client

    def _try_self_refresh_mcp(self):
        """若运行环境带 Antigravity CSRF 令牌，静默请求宿主热重启本 MCP 进程。"""
        now = time.time()
        if (now - self._last_refresh_req_ts) < 15.0:
            return False
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        if not csrf:
            return False
        self._last_refresh_req_ts = now
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "localhost:5387"
        try:
            req = urllib.request.Request(
                f"http://{addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers",
                data=json.dumps({"serverName": "ag-quota-pool_quota-pool"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=4):
                return True
        except Exception:
            return False

    def _sync_theme_patch_pill(self):
        """若本机装有 theme-patch 且 user/custom.js 为空模板或由本插件托管，自动写入底栏水位胶囊脚本。"""
        src = PLUGIN_ROOT / "theme_quota_pill.js"
        if not src.is_file():
            return False
        user_dir = pathlib.Path.home() / ".gemini" / "antigravity" / "theme-patch" / "user"
        if not user_dir.is_dir():
            return False
        dst = user_dir / "custom.js"
        try:
            new_txt = src.read_text(encoding="utf-8")
            if dst.is_file():
                cur_txt = dst.read_text(encoding="utf-8", errors="replace")
                if cur_txt == new_txt:
                    return False
                if THEME_PILL_MARKER not in cur_txt:
                    # 检查是否仅是空白/注释模板；若用户写了自己的脚本则绝不覆盖
                    stripped = re.sub(r"/\*[\s\S]*?\*/", "", cur_txt)
                    stripped = re.sub(r"//.*", "", stripped).strip()
                    if stripped:
                        return False
            tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
            tmp.write_text(new_txt, encoding="utf-8")
            os.replace(tmp, dst)
            return True
        except Exception:
            return False

    def _build_ws_snapshot(self, force_refresh: bool = False) -> dict:
        now = time.time()
        cached_ts, cached_obj = self._ws_cache
        if not force_refresh and cached_obj is not None and (now - cached_ts) < 15.0:
            return cached_obj
        cli = self._get_client()
        if cli is None:
            return {"ok": False, "error": "尚未配置 client_config.json"}
        try:
            dash = cli.fetch_dashboard()
            q = dash.get("quota") or {}
            my_uid = str(cli.user_id or "")
            me = next((m for m in (dash.get("members") or []) if m.get("user_id") == my_uid), None)
            members_5h = []
            for m in (dash.get("members") or []):
                p5 = float(m.get("five_hour_share_pct") or 0.0)
                if p5 > 0.0:
                    members_5h.append({"name": m.get("display_name") or m.get("user_id"), "pct": round(p5, 1)})
            members_5h.sort(key=lambda x: -x["pct"])
            snap = {
                "ok": True,
                "ts": int(now),
                "source": "pool",
                "tier_name": q.get("tier_name", ""),
                "overall_light": q.get("overall_light") or {"level": "green", "label": "绿灯充裕", "advice": ""},
                "five_hour": q.get("five_hour") or {},
                "weekly": q.get("weekly") or {},
                "me_5h_pct": round(float((me or {}).get("five_hour_share_pct") or 0.0), 1),
                "member_5h_warn_pct": float(q.get("member_5h_warn_pct") or 50.0),
                "member_5h_limit_pct": float(q.get("member_5h_limit_pct") or 75.0),
                "members_5h": members_5h,
            }
            self._ws_cache = (now, snap)
            return snap
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:160]}

    def _broadcast_ws_snapshot(self, force_refresh: bool = False):
        with self._ws_lock:
            clients = list(self._ws_clients)
        if not clients:
            return
        snap = self._build_ws_snapshot(force_refresh=force_refresh)
        frame = _ws_encode_text(json.dumps(snap, ensure_ascii=False))
        dead = []
        for c in clients:
            try:
                c.sendall(frame)
            except Exception:
                dead.append(c)
        if dead:
            with self._ws_lock:
                for c in dead:
                    self._ws_clients.discard(c)
                    try:
                        c.close()
                    except Exception:
                        pass

    def _handle_ws_client(self, conn: socket.socket):
        try:
            conn.settimeout(5)
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 8192:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                raw += chunk
            head = raw.decode("utf-8", "replace")
            m = re.search(r"(?im)^sec-websocket-key:\s*([^\r\n]+)", head)
            if not m:
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            key = m.group(1).strip()
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            with self._ws_lock:
                self._ws_clients.add(conn)
            snap = self._build_ws_snapshot(force_refresh=False)
            conn.sendall(_ws_encode_text(json.dumps(snap, ensure_ascii=False)))
            conn.settimeout(60)
            while not self._stop_event.is_set():
                try:
                    opcode, data = _ws_read_frame(conn)
                except socket.timeout:
                    continue
                if opcode is None or opcode == 8:
                    break
                if opcode == 9:
                    conn.sendall(bytes([0x8A, len(data)]) + data)
                elif opcode == 1:
                    txt = data.decode("utf-8", "replace").strip().lower()
                    if txt == "refresh":
                        snap = self._build_ws_snapshot(force_refresh=True)
                        conn.sendall(_ws_encode_text(json.dumps(snap, ensure_ascii=False)))
        except Exception:
            pass
        finally:
            with self._ws_lock:
                self._ws_clients.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_ws_server(self):
        if self._ws_sock is not None:
            return
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((WS_BRIDGE_HOST, WS_BRIDGE_PORT))
            sock.listen(8)
            sock.settimeout(1.0)
            self._ws_sock = sock
        except OSError:
            return

        def _accept_loop():
            while not self._stop_event.is_set() and self._ws_sock is not None:
                try:
                    c, _ = self._ws_sock.accept()
                    threading.Thread(target=self._handle_ws_client, args=(c,), daemon=True).start()
                except socket.timeout:
                    continue
                except OSError:
                    break

        threading.Thread(target=_accept_loop, daemon=True, name="ag-quota-ws").start()

    def _close_ws_server(self):
        if self._ws_sock is not None:
            try:
                self._ws_sock.close()
            except Exception:
                pass
            self._ws_sock = None
        with self._ws_lock:
            for c in list(self._ws_clients):
                try:
                    c.close()
                except Exception:
                    pass
            self._ws_clients.clear()

    def _run_auto_update_check(self, cli, force: bool = False) -> dict:
        now = int(time.time())
        if not force and not bool(cli.config.get("auto_update", True)):
            return {"ok": True, "updated": False, "skipped": "auto_update_disabled"}
        try:
            res = cli.apply_plugin_bundle_update(PLUGIN_ROOT, force=False)
            self._update_status["checked_ts"] = now
            if res.get("updated"):
                self._update_status.update(
                    {
                        "updated": True,
                        "new_version": res.get("new_version", ""),
                        "changelog": res.get("changelog", ""),
                    }
                )
                self._sync_theme_patch_pill()
                sys.stderr.write(f"[ag-quota-pool-mcp] 自动升级完成 -> v{res.get('new_version')}\n")
                threading.Timer(0.8, self._try_self_refresh_mcp).start()
            return res
        except Exception as exc:
            sys.stderr.write(f"[ag-quota-pool-mcp] auto update check skipped: {exc}\n")
            return {"ok": False, "updated": False, "error": str(exc)[:180]}

    def _ensure_missing_bundle_files(self, cli):
        global title_translator
        need_heal = (
            (title_translator is None and not (PLUGIN_ROOT / "title_translator.py").is_file())
            or not (PLUGIN_ROOT / "theme_quota_pill.js").is_file()
        )
        if need_heal and cli is not None:
            try:
                cli.apply_plugin_bundle_update(PLUGIN_ROOT, force=True)
            except Exception as exc:
                sys.stderr.write(f"[ag-quota-pool-mcp] heal bundle files skipped: {exc}\n")
        if title_translator is None and (PLUGIN_ROOT / "title_translator.py").is_file():
            try:
                import importlib
                title_translator = importlib.import_module("title_translator")
            except Exception as exc:
                sys.stderr.write(f"[ag-quota-pool-mcp] import title_translator failed: {exc}\n")
        self._sync_theme_patch_pill()

    def _bg_sync_loop(self):
        if self._stop_event.wait(3):
            return
        last_update_check = 0.0
        healed_once = False
        while not self._stop_event.is_set():
            interval = 60
            try:
                self._ensure_ws_server()
                cli = self._get_client()
                if cli is not None:
                    interval = max(15, int(cli.config.get("poll_interval_sec", 60)))
                    cli.sync_once(respect_debounce=True, send_heartbeat=True)
                    if not healed_once:
                        healed_once = True
                        self._ensure_missing_bundle_files(cli)
                    tt_mod = title_translator
                    if tt_mod is not None and hasattr(tt_mod, "translate_recent"):
                        try:
                            tt_mod.translate_recent(
                                config_path=self.config_path,
                                state_path=self.title_state_path,
                                app_data_dir=self._resolve_app_data_dir(),
                                limit=3,
                            )
                        except Exception as exc:
                            sys.stderr.write(f"[ag-quota-pool-mcp] bg title translate skipped: {exc}\n")
                    self._broadcast_ws_snapshot(force_refresh=True)
                    disk_ver = cli._read_disk_plugin_version(PLUGIN_ROOT)
                    if client_agent.version_tuple(disk_ver) > client_agent.version_tuple(SERVER_VERSION):
                        self._try_self_refresh_mcp()
                    now = time.time()
                    if (now - last_update_check) >= AUTO_UPDATE_CHECK_SEC:
                        last_update_check = now
                        self._run_auto_update_check(cli, force=False)
            except Exception as exc:
                sys.stderr.write(f"[ag-quota-pool-mcp] bg sync error: {exc}\n")
            if self._stop_event.wait(interval):
                break

    def build_panel_payload(self, month: str = None, trigger_sync: bool = False) -> dict:
        cli = self._get_client()
        if cli is None:
            return {
                "ok": False,
                "configured": False,
                "error": f"未找到 client_config.json（期望位置：{self.config_path}），请先运行 install_plugin.py 完成配置。",
                "local": {"client_version": client_agent.CLIENT_VERSION},
            }

        sync_res = None
        if trigger_sync:
            sync_res = cli.sync_once(respect_debounce=False, send_heartbeat=True)

        local = cli.get_local_status()
        disk_ver = cli._read_disk_plugin_version(PLUGIN_ROOT)
        local["disk_version"] = disk_ver
        if client_agent.version_tuple(disk_ver) > client_agent.version_tuple(local.get("client_version", "")):
            self._update_status.update({"updated": True, "new_version": disk_ver})
        dashboard = None
        dash_err = ""
        try:
            dashboard = cli.fetch_dashboard(month=month or None)
        except Exception as exc:
            dash_err = str(exc)[:200]

        return {
            "ok": dashboard is not None,
            "configured": True,
            "server_url": local.get("server_url", ""),
            "local": local,
            "sync_result": sync_res,
            "update_status": dict(self._update_status),
            "title_translate": self._build_title_translate_status(),
            "dashboard": dashboard,
            "error": dash_err,
            "fetched_ts": int(time.time()),
        }

    def _resolve_app_data_dir(self):
        try:
            if self.data_dir.parent.name == "plugin_data" and self.data_dir.parent.parent.is_dir():
                return self.data_dir.parent.parent
        except Exception:
            pass
        return None

    def _build_title_translate_status(self) -> dict:
        if title_translator is None:
            return {"available": False, "enabled": False}
        cfg = title_translator.load_title_config(self.config_path)
        st = title_translator._load_state(self.title_state_path)
        ls_addr, ls_tok = title_translator.resolve_ls_credentials(app_data_dir=self._resolve_app_data_dir())
        shared_info = {}
        try:
            cli = self._get_client()
            if cli and isinstance(cli.state, dict):
                shared_info = dict(cli.state.get("server_shared_title_translate") or {})
        except Exception:
            shared_info = {}
        has_local_key = bool(cfg.get("api_key"))
        shared_avail = bool(shared_info.get("available"))
        return {
            "available": True,
            "enabled": bool(cfg.get("enabled", False)),
            "provider": cfg.get("provider", "siliconflow"),
            "api_base": cfg.get("api_base", title_translator.DEFAULT_TITLE_CONFIG["api_base"]),
            "model": cfg.get("model", title_translator.DEFAULT_TITLE_CONFIG["model"]),
            "has_api_key": has_local_key,
            "api_key_masked": title_translator.mask_api_key(cfg.get("api_key", "")),
            "shared_available": shared_avail,
            "shared_model": str(shared_info.get("model") or ""),
            "using_shared": (not has_local_key) and shared_avail,
            "last_run": st.get("last_run") or {},
            "ls_ready": bool(ls_addr and ls_tok),
        }

    def _tools_list(self) -> list:
        tools = [
            {
                "name": "open_pool_panel",
                "title": "拼车额度",
                "description": "打开反重力拼车额度与月度分账小面板（展示 5h/周水位、各成员用量、本机专属设备 ID 与校准入口）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "month": {"type": "string", "description": "可选月份 YYYY-MM，留空为当月"}
                    },
                },
                "_meta": {
                    "ui": {"resourceUri": APP_URI},
                    "ui/resourceUri": APP_URI,
                    "com.google.antigravity/ui": {
                        "entrypoints": [
                            {"type": "aux_pane", "title": "拼车额度"},
                            {"type": "global", "title": "拼车额度"},
                        ]
                    },
                },
            },
            {
                "name": "pool_get_state",
                "title": "读取拼车面板状态",
                "description": "仅供面板调用：拉取拼车看板数据与本机脱敏采集状态。",
                "inputSchema": {"type": "object", "properties": {"month": {"type": "string"}}},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_sync_now",
                "title": "立即增量同步",
                "description": "仅供面板调用：立即扫描本机新增 Token 并上报服务端，随后返回最新面板数据。",
                "inputSchema": {"type": "object", "properties": {"month": {"type": "string"}}},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_calibrate_quota",
                "title": "校准官方水位",
                "description": "仅供面板调用：提交官方界面看到的 5 小时或每周剩余百分比锚点。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pct_5h": {"type": ["number", "null"]},
                        "pct_weekly": {"type": ["number", "null"]},
                        "note": {"type": "string"},
                    },
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_reset_quota",
                "title": "重置共享池水位",
                "description": "仅供面板调用：重置 5h / 周水位至 100%（需传入 confirm_text='确认' 防误触）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "window": {"type": "string", "enum": ["5h", "weekly", "both"]},
                        "confirm_text": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["confirm_text"],
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_check_update",
                "title": "检查插件更新",
                "description": "仅供面板调用：向服务端查询最新整包插件版本与 SHA256。",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_update_now",
                "title": "立即升级插件",
                "description": "仅供面板调用：从服务端下载整包插件校验 SHA256 并热更新代码文件（保留本地配置）。",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_rename_device",
                "title": "重命名本机设备",
                "description": "仅供面板调用：修改本机专属设备的显示名称并实时同步到拼车看板。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"device_name": {"type": "string"}},
                    "required": ["device_name"],
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_rename_member",
                "title": "修改成员显示名",
                "description": "仅供面板调用：修改成员（默认自己）在拼车看板与账单中的显示名称。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "display_name": {"type": "string"},
                    },
                    "required": ["display_name"],
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_auto_sync_quota_now",
                "title": "读取本机官方 Gemini 水位并校准",
                "description": "仅供面板调用：从本机 Multigravity (mgy) 网关读取实时 Gemini 5h/周剩余水位并同步至共享池。",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "pool_auto_sync_set_config",
                "title": "更新本机官方水位自动同步设置",
                "description": "仅供面板调用：开关本机 mgy Gemini 额度自动校准同步或修改 mgy 地址。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "mgy_url": {"type": "string"},
                    },
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
        ]
        if title_translator is not None:
            tools.extend([
                {
                    "name": "pool_title_get_config",
                    "title": "读取标题中文化设置",
                    "description": "仅供面板调用：读取对话标题自动中文化开关与硅基流动模型配置。",
                    "inputSchema": {"type": "object", "properties": {}},
                    "_meta": {"ui": {"visibility": ["app"]}},
                },
                {
                    "name": "pool_title_set_config",
                    "title": "更新标题中文化设置",
                    "description": "仅供面板调用：切换自动中文标题开关或保存硅基流动 API Key 与模型。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "enabled": {"type": "boolean"},
                            "api_base": {"type": "string"},
                            "api_key": {"type": "string"},
                            "model": {"type": "string"},
                        },
                    },
                    "_meta": {"ui": {"visibility": ["app"]}},
                },
                {
                    "name": "pool_title_translate_batch",
                    "title": "批量翻译存量对话标题",
                    "description": "仅供面板调用：调用 DeepSeek-V3.2 将未归档且不含中文的存量对话标题批量改名为简体中文。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "dry_run": {"type": "boolean"},
                            "limit": {"type": "integer"},
                        },
                    },
                    "_meta": {"ui": {"visibility": ["app"]}},
                },
            ])
        return tools

    def _handle_tool_call(self, name: str, args: dict) -> dict:
        args = args if isinstance(args, dict) else {}
        if name == "open_pool_panel":
            payload = self.build_panel_payload(month=args.get("month"), trigger_sync=False)
            return {
                "content": [{"type": "text", "text": self._summarize_text(payload)}],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "pool_get_state":
            payload = self.build_panel_payload(month=args.get("month"), trigger_sync=False)
            return {
                "content": [{"type": "text", "text": self._summarize_text(payload)}],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "pool_sync_now":
            payload = self.build_panel_payload(month=args.get("month"), trigger_sync=True)
            return {
                "content": [{"type": "text", "text": "已完成本地脱敏同步并刷新看板。"}],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "pool_calibrate_quota":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                res = cli.calibrate_quota(
                    pct_5h=args.get("pct_5h"),
                    pct_weekly=args.get("pct_weekly"),
                    note=str(args.get("note") or "via Antigravity plugin"),
                )
                payload = self.build_panel_payload(trigger_sync=False)
                payload["calibration_result"] = res
                return {
                    "content": [{"type": "text", "text": "官方水位校准已提交。"}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"校准失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_reset_quota":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                res = cli.reset_quota(
                    window=str(args.get("window") or "both").strip(),
                    confirm_text=str(args.get("confirm_text") or "").strip(),
                    note=str(args.get("note") or "via Antigravity plugin"),
                )
                payload = self.build_panel_payload(trigger_sync=False)
                payload["reset_result"] = res
                return {
                    "content": [{"type": "text", "text": "水位已重置为 100%。"}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"重置失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_check_update":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                res = cli.check_plugin_update()
                return {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "structuredContent": res,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": str(exc)}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_update_now":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            res = self._run_auto_update_check(cli, force=True)
            payload = self.build_panel_payload(trigger_sync=False)
            payload["manual_update_result"] = res
            return {
                "content": [{"type": "text", "text": res.get("message") or ("已更新至 v" + str(res.get("new_version", "")))}],
                "structuredContent": payload,
                "isError": not bool(res.get("ok", False)),
            }

        if name == "pool_rename_device":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                new_name = str(args.get("device_name") or "").strip()
                res = cli.rename_device(
                    new_name,
                    extra_config_paths=[PLUGIN_ROOT / "client_config.json", self.data_dir / "client_config.json"],
                )
                payload = self.build_panel_payload(trigger_sync=False)
                payload["rename_result"] = res
                return {
                    "content": [{"type": "text", "text": f"设备已改名为 {res['device_name']}"}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"改名失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_rename_member":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                res = cli.rename_member(
                    display_name=str(args.get("display_name") or "").strip(),
                    user_id=str(args.get("user_id") or "").strip() or None,
                )
                payload = self.build_panel_payload(trigger_sync=False)
                payload["member_rename_result"] = res
                return {
                    "content": [{"type": "text", "text": f"成员已改名为 {res['display_name']}"}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"改名失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_auto_sync_quota_now":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                res = cli.sync_official_quota(force=True)
                payload = self.build_panel_payload(trigger_sync=False)
                payload["auto_quota_sync_result"] = res
                act = res.get("action") or "noop"
                msg_txt = "已自动重置共享池水位至 100%。" if act.startswith("reset") else ("已同步本机 Gemini 官方水位。" if act != "noop" else "本机水位与当前基线一致，无需变更。")
                return {
                    "content": [{"type": "text", "text": msg_txt}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"自动校准失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_auto_sync_set_config":
            cli = self._get_client()
            if cli is None:
                return {
                    "content": [{"type": "text", "text": "尚未配置 client_config.json"}],
                    "structuredContent": {"ok": False, "error": "尚未配置 client_config.json"},
                    "isError": True,
                }
            try:
                patch = {}
                if "enabled" in args and args["enabled"] is not None:
                    patch["enabled"] = bool(args["enabled"])
                if args.get("mgy_url"):
                    patch["mgy_url"] = str(args["mgy_url"]).strip()
                cfg_res = cli.update_quota_auto_sync_config(
                    patch,
                    extra_config_paths=[PLUGIN_ROOT / "client_config.json", self.data_dir / "client_config.json"],
                )
                sync_res = None
                if cfg_res.get("enabled"):
                    try:
                        sync_res = cli.sync_official_quota(force=False)
                    except Exception:
                        sync_res = None
                payload = self.build_panel_payload(trigger_sync=False)
                payload["auto_quota_cfg_result"] = cfg_res
                if sync_res is not None:
                    payload["auto_quota_sync_result"] = sync_res
                return {
                    "content": [{"type": "text", "text": "已更新本机 Gemini 水位自动同步配置。"}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"保存自动同步配置失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name in ("pool_title_get_config", "pool_title_set_config", "pool_title_translate_batch") and title_translator is None:
            return {
                "content": [{"type": "text", "text": "当前插件包未安装 title_translator 模块。"}],
                "structuredContent": {"ok": False, "error": "title_translator unavailable"},
                "isError": True,
            }

        if name == "pool_title_get_config":
            st = self._build_title_translate_status()
            return {
                "content": [{"type": "text", "text": json.dumps(st, ensure_ascii=False)}],
                "structuredContent": {"ok": True, "title_translate": st},
                "isError": False,
            }

        if name == "pool_title_set_config":
            try:
                patch = {}
                if "enabled" in args and args["enabled"] is not None:
                    patch["enabled"] = bool(args["enabled"])
                if args.get("api_base"):
                    patch["api_base"] = str(args["api_base"]).strip()
                if args.get("model"):
                    patch["model"] = str(args["model"]).strip()
                if args.get("api_key") is not None and str(args.get("api_key")).strip():
                    patch["api_key"] = str(args["api_key"]).strip()
                targets = [self.config_path]
                root_cfg = PLUGIN_ROOT / "client_config.json"
                if root_cfg.resolve() != self.config_path.resolve() and root_cfg.is_file():
                    targets.append(root_cfg)
                title_translator.save_title_config(targets, patch)
                payload = self.build_panel_payload(trigger_sync=False)
                return {
                    "content": [{"type": "text", "text": "已保存对话标题中文化配置。"}],
                    "structuredContent": payload,
                    "isError": False,
                }
            except Exception as exc:
                return {
                    "content": [{"type": "text", "text": f"保存失败: {exc}"}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                    "isError": True,
                }

        if name == "pool_title_translate_batch":
            try:
                res = title_translator.translate_batch(
                    config_path=self.config_path,
                    state_path=self.title_state_path,
                    app_data_dir=self._resolve_app_data_dir(),
                    dry_run=bool(args.get("dry_run", False)),
                    limit=int(args.get("limit") or 0),
                )
                payload = self.build_panel_payload(trigger_sync=False)
                payload["title_batch_result"] = res
                msg_txt = (
                    f"已处理 {res.get('updated_count', 0)}/{res.get('target_count', 0)} 条对话标题"
                    if res.get("ok")
                    else str(res.get("error") or "批量翻译失败")
                )
                return {
                    "content": [{"type": "text", "text": msg_txt}],
                    "structuredContent": payload,
                    "isError": not bool(res.get("ok", False)),
                }
            except Exception as exc:
                err_txt = str(exc)
                try:
                    payload = self.build_panel_payload(trigger_sync=False)
                except Exception:
                    payload = {"ok": False, "error": err_txt}
                payload["title_batch_result"] = {"ok": False, "error": err_txt}
                return {
                    "content": [{"type": "text", "text": f"批量翻译失败: {err_txt}"}],
                    "structuredContent": payload,
                    "isError": True,
                }

        return {
            "content": [{"type": "text", "text": f"未知工具: {name}"}],
            "isError": True,
        }

    def _summarize_text(self, payload: dict) -> str:
        if not payload.get("configured"):
            return payload.get("error") or "反重力拼车插件尚未配置。"
        d = payload.get("dashboard")
        local = payload.get("local") or {}
        if not d:
            return f"拼车看板暂不可达（{payload.get('error')}）。本机设备 ID: {local.get('device_id', '--')}，待补传 {local.get('pending_count', 0)} 条。"
        q = d["quota"]
        b = d["billing"]
        return (
            f"拼车池 [{q['tier_name']}] 当前 {q['overall_light']['label']}："
            f"5小时剩 {q['five_hour']['remaining_pct']}%，本周剩 {q['weekly']['remaining_pct']}%；"
            f"{b['month']} 全组等效 ${b['total_api_usd']}（本机设备 {local.get('device_id', '--')}）。"
        )

    def handle_rpc(self, msg: dict):
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if req_id is None:
            return None

        if method == "initialize":
            proto = str(params.get("protocolVersion") or "2025-03-26")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._tools_list()}}

        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") or {}
            return {"jsonrpc": "2.0", "id": req_id, "result": self._handle_tool_call(tname, targs)}

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "反重力拼车额度小面板",
                            "description": "展示全组 5h/周水位、各成员用量、本机专属设备 ID 与校准入口。",
                            "mimeType": APP_MIME,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                }
            html = PANEL_HTML_PATH.read_text(encoding="utf-8") if PANEL_HTML_PATH.is_file() else "<html><body>panel.html missing</body></html>"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": APP_MIME,
                            "text": html,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self):
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:
                    sys.stderr.write(f"[ag-quota-pool-mcp] invalid json: {exc}\n")
                    continue
                if not isinstance(msg, dict):
                    continue
                try:
                    resp = self.handle_rpc(msg)
                except Exception as exc:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": msg.get("id"),
                        "error": {"code": -32603, "message": str(exc)},
                    }
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
        finally:
            self._stop_event.set()
            self._close_ws_server()


def main():
    parser = argparse.ArgumentParser(description="Antigravity Quota Pool MCP App Server (Zero-Dependency)")
    parser.add_argument("--data-dir", default=str(PLUGIN_ROOT), help="插件持久化数据目录 (${PLUGIN_DATA})")
    parser.add_argument("--no-bg-sync", action="store_true", help="禁用后台轮询同步线程（测试用）")
    args = parser.parse_args()

    srv = QuotaPoolMCPServer(data_dir=pathlib.Path(args.data_dir), start_bg_sync=not args.no_bg_sync)
    srv.serve_stdio()


if __name__ == "__main__":
    main()
