#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Antigravity Stop 生命周期钩子：5ms 内异步脱离启动增量上报，绝不阻塞对话。"""

import json
import io
import os
import pathlib
import subprocess
import sys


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

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent


def _resolve_paths():
    if os.environ.get("PLUGIN_DATA"):
        data_dir = pathlib.Path(os.environ.get("PLUGIN_DATA") or "").expanduser()
    else:
        default_data_dir = pathlib.Path.home() / ".gemini" / "antigravity" / "plugin_data" / "ag-quota-pool"
        data_dir = default_data_dir if (default_data_dir / "client_config.json").is_file() else PLUGIN_ROOT
    agent = PLUGIN_ROOT / "client_agent.py"
    if not agent.is_file():
        agent = PLUGIN_ROOT.parent / "client_agent.py"
    cfg = data_dir / "client_config.json"
    if not cfg.is_file():
        cfg = PLUGIN_ROOT / "client_config.json"
    state = data_dir / "state.json"
    return agent, cfg, state


def _extract_app_data_dir(payload: dict) -> str:
    """从 Stop Hook payload 的 transcriptPath / artifactDirectoryPath 提取对应的 <app_data_dir>（兼容 App / agy CLI / IDE）。"""
    for key in ("transcriptPath", "artifactDirectoryPath"):
        raw_p = str(payload.get(key) or "").strip()
        if not raw_p:
            continue
        try:
            p = pathlib.Path(raw_p).expanduser()
            parts = p.parts
            for idx, part in enumerate(parts):
                if part.lower() == "brain" and idx > 0:
                    return str(pathlib.Path(*parts[:idx]))
        except Exception:
            continue
    return ""


def _is_title_translate_enabled(cfg_path: pathlib.Path) -> bool:
    try:
        if not cfg_path.is_file():
            return False
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        sec = data.get("title_translate")
        if not isinstance(sec, dict):
            return False
        return bool(sec.get("enabled", False))
    except Exception:
        return False


def main():
    conv_id = ""
    root_dir = ""
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
            if isinstance(payload, dict):
                conv_id = str(payload.get("conversationId") or "").strip()
                root_dir = _extract_app_data_dir(payload)
    except Exception:
        pass

    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NO_WINDOW = 0x08000000
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    try:
        agent, cfg, state = _resolve_paths()
        if agent.is_file() and cfg.is_file():
            cmd = [
                sys.executable,
                str(agent),
                "--config",
                str(cfg),
                "--state",
                str(state),
                "--once",
                "--quiet",
            ]
            if conv_id:
                cmd.extend(["--conv", conv_id])
            if root_dir:
                cmd.extend(["--root", root_dir])
            subprocess.Popen(cmd, **kwargs)

        translator = PLUGIN_ROOT / "title_translator.py"
        if conv_id and translator.is_file() and cfg.is_file() and _is_title_translate_enabled(cfg):
            title_state = state.parent / "title_state.json"
            tcmd = [
                sys.executable,
                str(translator),
                "--hook",
                "--conv",
                conv_id,
                "--config",
                str(cfg),
                "--state",
                str(title_state),
            ]
            if root_dir:
                tcmd.extend(["--root", root_dir])
            subprocess.Popen(tcmd, **kwargs)
    except Exception:
        pass

    # Stop Hook 必须输出 JSON 对象且不阻断停止
    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
