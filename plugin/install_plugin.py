#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""群友一键安装 Antigravity 官方拼车插件向导（零第三方依赖）。

将 ag-quota-pool 插件安装到 ~/.gemini/config/plugins/ag-quota-pool/，
自动写入本机 Python 绝对路径到 mcp_config.json / hooks.json，并生成脱敏采集配置。
"""

import argparse
import io
import json
import pathlib
import shutil
import socket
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

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
POOL_ROOT = SCRIPT_DIR.parent
DEFAULT_PLUGIN_DIR = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "ag-quota-pool"
DEFAULT_DATA_DIR = pathlib.Path.home() / ".gemini" / "antigravity" / "plugin_data" / "ag-quota-pool"


def install_plugin(
    target_dir: pathlib.Path,
    data_dir: pathlib.Path,
    server_url: str,
    group_token: str,
    user_id: str,
    device_name: str,
    python_exe: str = None,
) -> dict:
    py = python_exe or sys.executable
    target_dir = pathlib.Path(target_dir).expanduser().resolve()
    data_dir = pathlib.Path(data_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "assets").mkdir(exist_ok=True)
    (target_dir / "ui").mkdir(exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    # 复制插件静态文件与核心 client_agent.py
    copies = [
        (SCRIPT_DIR / "plugin.json", target_dir / "plugin.json"),
        (SCRIPT_DIR / "assets" / "logo.svg", target_dir / "assets" / "logo.svg"),
        (SCRIPT_DIR / "mcp_server.py", target_dir / "mcp_server.py"),
        (SCRIPT_DIR / "hook_trigger.py", target_dir / "hook_trigger.py"),
        (SCRIPT_DIR / "title_translator.py", target_dir / "title_translator.py"),
        (SCRIPT_DIR / "theme_quota_pill.js", target_dir / "theme_quota_pill.js"),
        (SCRIPT_DIR / "ui" / "panel.html", target_dir / "ui" / "panel.html"),
        (POOL_ROOT / "client_agent.py", target_dir / "client_agent.py"),
    ]
    for src, dst in copies:
        shutil.copy2(src, dst)

    # 写入绑定本机 Python 路径的 mcp_config.json（强制 UTF-8，兼容 Windows Python < 3.15）
    mcp_cfg = {
        "mcpServers": {
            "quota-pool": {
                "command": py,
                "args": [
                    "${PLUGIN_ROOT}/mcp_server.py",
                    "--data-dir",
                    "${PLUGIN_DATA}",
                ],
                "env": {
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                },
            }
        }
    }
    (target_dir / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 写入绑定本机 Python 路径与绝对脚本路径的 hooks.json（兼容 App / agy CLI / IDE）
    hook_script = str(target_dir / "hook_trigger.py")
    hooks_cfg = {
        "ag-quota-pool-sync": {
            "Stop": [
                {
                    "type": "command",
                    "command": f'"{py}" "{hook_script}"',
                    "timeout": 5,
                }
            ]
        }
    }
    (target_dir / "hooks.json").write_text(
        json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 写入 client_config.json 到持久化数据目录与插件目录（双位置兜底）
    client_cfg = {
        "server_url": server_url.rstrip("/"),
        "group_token": group_token,
        "user_id": user_id,
        "device_name": device_name or socket.gethostname(),
        "poll_interval_sec": 60,
        "idle_debounce_sec": 15,
        "long_turn_flush_sec": 300,
        "auto_update": True,
        "antigravity_dir": "",
        "title_translate": {
            "enabled": False,
            "provider": "siliconflow",
            "api_base": "https://api.siliconflow.cn/v1",
            "api_key": "",
            "model": "deepseek-ai/DeepSeek-V3.2",
        },
    }
    cfg_txt = json.dumps(client_cfg, ensure_ascii=False, indent=2) + "\n"
    (data_dir / "client_config.json").write_text(cfg_txt, encoding="utf-8")
    (target_dir / "client_config.json").write_text(cfg_txt, encoding="utf-8")

    return {
        "plugin_dir": str(target_dir),
        "data_dir": str(data_dir),
        "python": py,
        "user_id": user_id,
        "device_name": client_cfg["device_name"],
    }


def main():
    parser = argparse.ArgumentParser(description="安装 Antigravity 官方反重力拼车插件")
    parser.add_argument("--server-url", default="", help="拼车服务端看板地址，例如 https://pool.example.com")
    parser.add_argument("--group-token", default="", help="拼车群口令 X-Group-Token")
    parser.add_argument("--user-id", default="", help="你的成员 ID（与服务端 server_config.json 一致）")
    parser.add_argument("--default-user-id", default="", help="交互输入 user_id 时的默认值")
    parser.add_argument("--device-name", default=None, help="本机别名，如 笔记本 / 台式机")
    parser.add_argument("--plugin-dir", default=str(DEFAULT_PLUGIN_DIR), help="插件安装目录")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="持久化数据目录")
    args = parser.parse_args()

    server_url = args.server_url.strip() or input("1/4 请输入拼车服务端地址 (如 https://pool.example.com): ").strip()
    group_token = args.group_token.strip() or input("2/4 请输入群访问口令 (X-Group-Token): ").strip()
    if args.user_id.strip():
        user_id = args.user_id.strip()
    else:
        def_uid = args.default_user_id.strip()
        prompt_uid = (
            f"请输入你的成员 ID（由车长分配，直接回车默认 {def_uid}）: "
            if def_uid
            else "3/4 请输入你的成员 ID（同一人多台电脑请填相同的 user_id，如 owner / alice）: "
        )
        user_id = input(prompt_uid).strip() or def_uid
    default_dev = socket.gethostname()
    if args.device_name is None:
        device_name = input(f"请输入你的设备名称（如 笔记本/台式机，直接回车默认 {default_dev}）: ").strip() or default_dev
    else:
        device_name = args.device_name.strip() or default_dev

    if not server_url or not group_token or not user_id:
        print("错误：服务端地址、群口令与 user_id 均不能为空。", file=sys.stderr)
        sys.exit(1)

    res = install_plugin(
        target_dir=pathlib.Path(args.plugin_dir),
        data_dir=pathlib.Path(args.data_dir),
        server_url=server_url,
        group_token=group_token,
        user_id=user_id,
        device_name=device_name,
    )
    print("\n安装完成！")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    print("\n下一步：")
    print("  1. 重新打开或刷新 Antigravity，左侧导航栏与对话右侧边栏「+」菜单中会出现「拼车额度」小面板；")
    print("  2. 可先运行以下命令核验严格脱敏输出（不上传）：")
    print(f'     "{res["python"]}" "{pathlib.Path(res["plugin_dir"]) / "client_agent.py"}" --inspect')


if __name__ == "__main__":
    main()
