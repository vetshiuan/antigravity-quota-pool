#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""车长一键发布脚本：自动打包 plugin bundle.zip 并通过单条 SSH 同步至远端服务器（不覆盖生产配置与数据库）。"""

import argparse
import hashlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile
import time
import zipfile

POOL_DIR = pathlib.Path(__file__).resolve().parent
PLUGIN_DIR = POOL_DIR / "plugin"
RELEASE_DIR = POOL_DIR / "plugin_release"

BUNDLE_ENTRIES = [
    (POOL_DIR / "client_agent.py", "client_agent.py"),
    (PLUGIN_DIR / "mcp_server.py", "mcp_server.py"),
    (PLUGIN_DIR / "hook_trigger.py", "hook_trigger.py"),
    (PLUGIN_DIR / "title_translator.py", "title_translator.py"),
    (PLUGIN_DIR / "theme_quota_pill.js", "theme_quota_pill.js"),
    (PLUGIN_DIR / "plugin.json", "plugin.json"),
    (PLUGIN_DIR / "ui" / "panel.html", "ui/panel.html"),
    (PLUGIN_DIR / "assets" / "logo.svg", "assets/logo.svg"),
]


def detect_version() -> str:
    raw = (POOL_DIR / "client_agent.py").read_text(encoding="utf-8")
    m = re.search(r'CLIENT_VERSION\s*=\s*["\']([^"\']+)["\']', raw)
    return m.group(1) if m else "1.0.0"


def build_plugin_release(out_dir: pathlib.Path = RELEASE_DIR, changelog: str = "") -> dict:
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    version = detect_version()

    buf = io.BytesIO()
    files = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src, arcname in BUNDLE_ENTRIES:
            if not src.is_file():
                raise FileNotFoundError(f"缺少打包文件: {src}")
            data = src.read_bytes()
            if arcname.endswith(".py"):
                data = data.replace(b"\r\n", b"\n")
            zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, data)
            files.append(arcname)

    zip_bytes = buf.getvalue()
    sha256 = hashlib.sha256(zip_bytes).hexdigest()
    (out_dir / "bundle.zip").write_bytes(zip_bytes)

    manifest = {
        "version": version,
        "sha256": sha256,
        "size": len(zip_bytes),
        "changelog": changelog or f"Release v{version}",
        "files": files,
        "updated_ts": int(time.time()),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def publish_to_remote(ssh_host: str = "", remote_dir: str = "/opt/ag-quota-pool", changelog: str = "") -> dict:
    if not ssh_host or not ssh_host.strip():
        raise ValueError("请指定 ssh_host（例如 --host user@your-server）")
    manifest = build_plugin_release(RELEASE_DIR, changelog=changelog)

    # 单条 SSH tar 管道上传代码与整包（绝不覆盖 server_config.json 与 billing.db）
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        uploads = [
            (POOL_DIR / "server.py", "server.py", 0o755, True),
            (POOL_DIR / "index.html", "index.html", 0o644, False),
            (POOL_DIR / "client_agent.py", "client_agent.py", 0o755, True),
            (RELEASE_DIR / "bundle.zip", "plugin_release/bundle.zip", 0o644, False),
            (RELEASE_DIR / "manifest.json", "plugin_release/manifest.json", 0o644, False),
        ]
        bg_asset = POOL_DIR / "assets" / "neon-gta6-skyline.jpg"
        if bg_asset.is_file():
            uploads.append((bg_asset, "assets/neon-gta6-skyline.jpg", 0o644, False))
        for src, arcname, mode, normalize_lf in uploads:
            data = src.read_bytes()
            if normalize_lf:
                data = data.replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))

    remote_cmd = (
        f"mkdir -p {remote_dir}/plugin_release {remote_dir}/assets && "
        f"tar xf - -C {remote_dir} && "
        "systemctl restart ag-quota-pool && sleep 1 && "
        "systemctl is-active ag-quota-pool && curl -fsS http://127.0.0.1:8765/health && echo ''"
    )
    p = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_host, remote_cmd],
        input=buf.getvalue(),
        capture_output=True,
        timeout=35,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace"))
    return {
        "ok": True,
        "manifest": manifest,
        "remote_output": p.stdout.decode("utf-8", "replace").strip(),
    }


def main():
    parser = argparse.ArgumentParser(description="一键打包并发布 ag-quota-pool 新版本到远端服务器（全组插件自动升级）")
    parser.add_argument("--host", default="", help="SSH 主机别名或 user@ip（必填，除非指定 --build-only）")
    parser.add_argument("--remote-dir", default="/opt/ag-quota-pool", help="远端安装目录，默认 /opt/ag-quota-pool")
    parser.add_argument("--changelog", default="", help="本次更新说明")
    parser.add_argument("--build-only", action="store_true", help="仅在本地生成 plugin_release/bundle.zip，不上传")
    args = parser.parse_args()

    if args.build_only:
        m = build_plugin_release(RELEASE_DIR, changelog=args.changelog)
        print(json.dumps(m, ensure_ascii=False, indent=2))
        return

    if not args.host.strip():
        parser.error("发布模式需要提供 --host（例如 --host user@your-server），或使用 --build-only 仅本地打包")

    res = publish_to_remote(ssh_host=args.host.strip(), remote_dir=args.remote_dir, changelog=args.changelog)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
