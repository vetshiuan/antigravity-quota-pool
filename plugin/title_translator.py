#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Antigravity 对话标题自动中文化模块（零第三方依赖，适配硅基流动 DeepSeek-V3.2）。

功能：
1. 读取 client_config.json 中的 title_translate 配置（默认关闭，可在面板填入硅基流动或其他 OpenAI 兼容 API Key 后开启）。
2. 提取对话的原始首句需求（优先读 transcript.jsonl 的首条 USER_INPUT，其次用 state.summary）
   与系统自动生成的英文标题，一并送给 DeepSeek-V3.2 生成 6~18 字简体中文标题。
3. 通过本地 ConversationService/UpdateConversation 写入 annotations.title。
4. 支持三种运行模式：
   - --hook --conv <id>：Stop Hook 异步后台调用，单条检查并翻译（含去重冷却状态）。
   - --batch [--dry-run]：批量扫描并翻译所有未归档且非中文标题的存量对话。
   - translate_recent()：供 mcp_server.py 后台同步线程按需兜底翻译未中文化对话。
"""

import argparse
import concurrent.futures
import io
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request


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

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)

DEFAULT_TITLE_CONFIG = {
    "enabled": False,
    "provider": "siliconflow",
    "api_base": "https://api.siliconflow.cn/v1",
    "api_key": "",
    "model": "deepseek-ai/DeepSeek-V3.2",
}

SYSTEM_PROMPT = """你是一个精准的对话标题命名助手。根据用户的原始首句需求（主要依据）和系统自动生成的英文标题（仅作辅助参考），生成1个简短、自然、准确的简体中文对话标题。

严格规则：
1. 只输出最终标题文本，禁止任何解释、前缀（如“标题：”“输出：”）、引号、书名号或结尾标点。
2. 长度控制在 6 到 18 个汉字左右（含英文专有名词），不要超过 24 个字符。
3. 必须以“用户原始需求”的语义为准；若英文标题出现明显误译（例如把“反重力”翻成 Fancapital、把“拼车”误译），一律以中文原始需求为准。
4. 保留关键专有名词和技术词（如：反重力、拼车、MCP、API、SSH、Docker、Nginx、PowerShell、DeepSeek、Git、Python、TypeScript、SQLite）。
5. 用动宾结构或主题短语概括核心任务，不要照抄长句，也不要保留 /plan 等斜杠命令前缀。

示例1：
英文参考：Fancapital Usage Pool Inquiry
用户首句：插件或者你能读到反重力的用量池吗？
输出：反重力用量池读取调研

示例2：
英文参考：Configure Nginx Reverse Proxy HTTPS
用户首句：帮我给反重力拼车服务端配一个 Nginx HTTPS 反向代理
输出：配置拼车服务端 Nginx HTTPS

示例3：
英文参考：Humanizing AI-Written Git READMEs
用户首句：本机装了git，请帮我修改所有仓库的README，全部重写
输出：重写所有 Git 仓库 README

示例4：
英文参考：Customizing AI Generated Chinese Titles
用户首句：现在有一个小问题，对话的标题（左侧状态栏）现在出现的标题大多数都是英文，能让模型以后主动生成中文标题吗？
输出：定制对话自动生成中文标题"""


def has_chinese(text: str) -> bool:
    return bool(text and CJK_RE.search(text))


def normalize_title_config(raw_cfg: dict) -> dict:
    sec = (raw_cfg or {}).get("title_translate")
    if not isinstance(sec, dict):
        sec = {}
    out = dict(DEFAULT_TITLE_CONFIG)
    if "enabled" in sec and sec["enabled"] is not None:
        out["enabled"] = bool(sec["enabled"])
    if sec.get("provider"):
        out["provider"] = str(sec["provider"]).strip()
    if sec.get("api_base"):
        out["api_base"] = str(sec["api_base"]).strip().rstrip("/")
    if str(sec.get("api_key") or "").strip():
        out["api_key"] = str(sec["api_key"]).strip()
    if sec.get("model"):
        out["model"] = str(sec["model"]).strip()
    return out


def load_title_config(config_path: pathlib.Path) -> dict:
    if not config_path or not config_path.is_file():
        return dict(DEFAULT_TITLE_CONFIG)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        return normalize_title_config(raw)
    except Exception:
        return dict(DEFAULT_TITLE_CONFIG)


def save_title_config(config_paths: list, patch: dict) -> dict:
    updated = None
    for p in config_paths:
        if not p:
            continue
        path = pathlib.Path(p)
        if not path.parent.exists():
            continue
        data = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        cur = normalize_title_config(data)
        for k in ("enabled", "provider", "api_base", "api_key", "model"):
            if k in patch and patch[k] is not None:
                if k == "enabled":
                    cur[k] = bool(patch[k])
                elif k == "api_base":
                    cur[k] = str(patch[k]).strip().rstrip("/") or DEFAULT_TITLE_CONFIG["api_base"]
                elif k == "model":
                    cur[k] = str(patch[k]).strip() or DEFAULT_TITLE_CONFIG["model"]
                else:
                    cur[k] = str(patch[k]).strip()
        data["title_translate"] = cur
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        if updated is None:
            updated = cur
    return updated or dict(DEFAULT_TITLE_CONFIG)


def mask_api_key(key: str) -> str:
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) <= 10:
        return k[:2] + "***"
    return k[:6] + "..." + k[-4:]


def _localhost_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call_conversation_service(method: str, payload: dict, ls_addr: str = "", csrf: str = "", timeout: int = 8) -> dict:
    addr = (ls_addr or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    token = (csrf or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not addr or not token:
        raise RuntimeError("缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN 环境变量，无法调用 ConversationService")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    with _localhost_opener().open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def list_all_conversations(ls_addr: str = "", csrf: str = "", include_archived: bool = False) -> list:
    out = []
    token = ""
    while True:
        body = {"pageSize": 100, "includeArchived": bool(include_archived)}
        if token:
            body["pageToken"] = token
        res = call_conversation_service("ListConversations", body, ls_addr=ls_addr, csrf=csrf, timeout=12)
        convs = res.get("conversations") or []
        out.extend(convs)
        token = str(res.get("nextPageToken") or "").strip()
        if not token:
            break
    return out


def _default_app_data_dir() -> pathlib.Path:
    return pathlib.Path.home() / ".gemini" / "antigravity"


def extract_first_user_prompt(conv_id: str, app_data_dir: pathlib.Path = None, max_chars: int = 260) -> str:
    if not conv_id:
        return ""
    base = pathlib.Path(app_data_dir) if app_data_dir else _default_app_data_dir()
    tr = base / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tr.is_file():
        return ""
    try:
        with tr.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx > 15:
                    break
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("type") != "USER_INPUT":
                    continue
                content = str(obj.get("content") or "")
                m = USER_REQ_RE.search(content)
                text = m.group(1) if m else content
                text = re.sub(r"\s+", " ", text).strip()
                text = re.sub(r"^/[a-zA-Z0-9_-]+\s+", "", text).strip()
                if text:
                    return text[:max_chars]
    except Exception:
        return ""
    return ""


def clean_generated_title(raw_text: str) -> str:
    if not raw_text:
        return ""
    line = ""
    for part in str(raw_text).splitlines():
        s = part.strip()
        if s:
            line = s
            break
    if not line:
        return ""
    line = re.sub(r"^(?:输出|标题|中文标题|Title)\s*[:：]\s*", "", line, flags=re.I)
    line = line.strip(" \"'“”‘’「」『』《》【】`")
    line = line.rstrip("。.;；，,：:！!？?")
    line = re.sub(r"\s+", " ", line).strip()
    if len(line) > 36:
        line = line[:36].strip()
    return line


def translate_title_with_llm(
    cfg: dict,
    en_title: str = "",
    user_prompt: str = "",
    summary: str = "",
    timeout: int = 20,
) -> str:
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("未配置硅基流动 API Key")
    api_base = str(cfg.get("api_base") or DEFAULT_TITLE_CONFIG["api_base"]).rstrip("/")
    model = str(cfg.get("model") or DEFAULT_TITLE_CONFIG["model"]).strip()

    context_parts = []
    if en_title:
        context_parts.append(f"英文参考：{en_title.strip()}")
    primary = (user_prompt or "").strip() or (summary or "").strip()
    if primary:
        context_parts.append(f"用户首句：{primary[:280]}")
    elif summary:
        context_parts.append(f"对话摘要：{summary.strip()[:280]}")
    if not context_parts:
        return ""

    user_msg = "\n".join(context_parts) + "\n输出："
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.15,
        "max_tokens": 48,
        "enable_thinking": False,
    }
    req = urllib.request.Request(
        f"{api_base}/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    cleaned = clean_generated_title(content)
    if not has_chinese(cleaned):
        raise RuntimeError(f"模型未返回有效中文标题: {content!r}")
    return cleaned


def _load_state(state_path: pathlib.Path) -> dict:
    if state_path and state_path.is_file():
        try:
            obj = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {"processed": {}, "last_run": {}}


def _save_state(state_path: pathlib.Path, state: dict):
    if not state_path:
        return
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)
    except Exception:
        pass


def _append_log(log_path: pathlib.Path, msg: str):
    if not log_path:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def process_single_conversation(
    conv_id: str,
    config_path: pathlib.Path,
    state_path: pathlib.Path = None,
    app_data_dir: pathlib.Path = None,
    force: bool = False,
) -> dict:
    cfg = load_title_config(config_path)
    log_path = state_path.parent / "title_translate.log" if state_path else None
    if not force and not cfg.get("enabled"):
        return {"ok": True, "skipped": "disabled"}
    if not cfg.get("api_key"):
        _append_log(log_path, f"conv={conv_id[:8]} skip: missing api_key")
        return {"ok": False, "error": "missing api_key"}

    state = _load_state(state_path)
    proc = state.setdefault("processed", {})
    prev = proc.get(conv_id)

    # 冷却防抖：同一会话若 30 秒内刚失败过，避免连环重试
    if not force and isinstance(prev, dict) and prev.get("status") == "error" and (time.time() - float(prev.get("ts", 0))) < 30:
        return {"ok": True, "skipped": "cooldown"}

    cur_title = ""
    try:
        conv = call_conversation_service("GetConversation", {"conversationId": conv_id}, timeout=8)
        annotations = conv.get("annotations") or {}
        cur_title = str(annotations.get("title") or "").strip()
        if has_chinese(cur_title):
            return {"ok": True, "skipped": "already_chinese", "title": cur_title}

        summary = str((conv.get("state") or {}).get("summary") or "").strip()
        first_prompt = extract_first_user_prompt(conv_id, app_data_dir=app_data_dir)
        if not cur_title and not first_prompt and not summary:
            return {"ok": True, "skipped": "empty_context"}

        new_title = translate_title_with_llm(cfg, en_title=cur_title, user_prompt=first_prompt, summary=summary)
        call_conversation_service(
            "UpdateConversation",
            {"conversationId": conv_id, "annotations": {"title": new_title}},
            timeout=8,
        )
        proc[conv_id] = {"status": "done", "old": cur_title, "new": new_title, "ts": int(time.time())}
        state["last_run"] = {"ts": int(time.time()), "conv_id": conv_id, "old": cur_title, "new": new_title}
        _save_state(state_path, state)
        _append_log(log_path, f"conv={conv_id[:8]} '{cur_title}' -> '{new_title}'")
        return {"ok": True, "updated": True, "old_title": cur_title, "new_title": new_title}
    except Exception as exc:
        proc[conv_id] = {"status": "error", "error": str(exc)[:180], "ts": int(time.time())}
        _save_state(state_path, state)
        _append_log(log_path, f"conv={conv_id[:8]} error: {exc}")
        return {"ok": False, "error": str(exc)}


def translate_recent(
    config_path: pathlib.Path,
    state_path: pathlib.Path = None,
    app_data_dir: pathlib.Path = None,
    limit: int = 3,
    ls_addr: str = "",
    csrf: str = "",
) -> dict:
    """供 mcp_server.py 后台同步线程调用的轻量级兜底扫描：仅处理非中文且未处理过的闲置对话。"""
    cfg = load_title_config(config_path)
    if not cfg.get("enabled") or not cfg.get("api_key"):
        return {"ok": True, "skipped": "disabled"}

    addr = (ls_addr or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    token = (csrf or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not addr or not token:
        return {"ok": True, "skipped": "ls_unavailable"}

    res = call_conversation_service(
        "ListConversations",
        {"pageSize": 30, "includeArchived": False},
        ls_addr=addr,
        csrf=token,
        timeout=8,
    )
    convs = res.get("conversations") or []
    state = _load_state(state_path)
    proc = state.setdefault("processed", {})
    log_path = state_path.parent / "title_translate.log" if state_path else None
    now = time.time()
    updated = 0

    for c in convs:
        if updated >= max(1, int(limit or 3)):
            break
        cid = str(c.get("id") or "").strip()
        if not cid:
            continue
        cur_title = str((c.get("annotations") or {}).get("title") or "").strip()
        if has_chinese(cur_title):
            continue
        # 跳过正在生成首标题的运行中对话
        st_obj = c.get("state") or {}
        run_st = str(st_obj.get("status") or c.get("status") or "").upper()
        if "RUNNING" in run_st:
            continue
        prev = proc.get(cid)
        if isinstance(prev, dict):
            if prev.get("status") == "done" and (now - float(prev.get("ts", 0))) < 86400:
                continue
            if prev.get("status") == "error" and (now - float(prev.get("ts", 0))) < 300:
                continue

        summary = str(st_obj.get("summary") or "").strip()
        first_prompt = extract_first_user_prompt(cid, app_data_dir=app_data_dir)
        if not cur_title and not first_prompt and not summary:
            continue
        try:
            new_title = translate_title_with_llm(cfg, en_title=cur_title, user_prompt=first_prompt, summary=summary)
            call_conversation_service(
                "UpdateConversation",
                {"conversationId": cid, "annotations": {"title": new_title}},
                ls_addr=addr,
                csrf=token,
                timeout=8,
            )
            proc[cid] = {"status": "done", "old": cur_title, "new": new_title, "ts": int(time.time())}
            state["last_run"] = {"ts": int(time.time()), "conv_id": cid, "old": cur_title, "new": new_title}
            _append_log(log_path, f"bg conv={cid[:8]} '{cur_title}' -> '{new_title}'")
            updated += 1
        except Exception as exc:
            proc[cid] = {"status": "error", "error": str(exc)[:180], "ts": int(time.time())}
            _append_log(log_path, f"bg conv={cid[:8]} error: {exc}")

    if updated > 0 or proc:
        _save_state(state_path, state)
    return {"ok": True, "updated": updated}


def translate_batch(
    config_path: pathlib.Path,
    state_path: pathlib.Path = None,
    app_data_dir: pathlib.Path = None,
    dry_run: bool = False,
    limit: int = 0,
    ls_addr: str = "",
    csrf: str = "",
) -> dict:
    cfg = load_title_config(config_path)
    if not cfg.get("api_key"):
        return {"ok": False, "error": "未配置硅基流动 API Key"}

    convs = list_all_conversations(ls_addr=ls_addr, csrf=csrf, include_archived=False)
    targets = []
    for c in convs:
        title = str((c.get("annotations") or {}).get("title") or "").strip()
        if not has_chinese(title):
            targets.append(c)

    if limit and limit > 0:
        targets = targets[:limit]

    results = []
    updated_count = 0
    skipped_count = 0
    error_count = 0
    state = _load_state(state_path)
    proc = state.setdefault("processed", {})

    def _work(c):
        cid = c.get("id") or ""
        cur_title = str((c.get("annotations") or {}).get("title") or "").strip()
        summary = str((c.get("state") or {}).get("summary") or "").strip()
        first_prompt = extract_first_user_prompt(cid, app_data_dir=app_data_dir)
        if not cur_title and not first_prompt and not summary:
            return {"id": cid, "old": cur_title, "new": "", "status": "skipped_empty"}
        try:
            new_title = translate_title_with_llm(cfg, en_title=cur_title, user_prompt=first_prompt, summary=summary)
            if not dry_run:
                call_conversation_service(
                    "UpdateConversation",
                    {"conversationId": cid, "annotations": {"title": new_title}},
                    ls_addr=ls_addr,
                    csrf=csrf,
                    timeout=8,
                )
            return {
                "id": cid,
                "old": cur_title,
                "new": new_title,
                "status": "preview" if dry_run else "updated",
            }
        except Exception as exc:
            return {
                "id": cid,
                "old": cur_title,
                "new": "",
                "status": "error",
                "error": str(exc)[:160],
            }

    if targets:
        workers = min(5, len(targets))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_work, targets))

    now_ts = int(time.time())
    for item in results:
        st = item.get("status")
        if st == "skipped_empty":
            skipped_count += 1
        elif st in ("updated", "preview"):
            updated_count += 1
            if st == "updated":
                proc[item["id"]] = {
                    "status": "done",
                    "old": item.get("old", ""),
                    "new": item.get("new", ""),
                    "ts": now_ts,
                }
        else:
            error_count += 1

    if not dry_run:
        state["last_run"] = {
            "ts": int(time.time()),
            "mode": "batch",
            "updated": updated_count,
            "errors": error_count,
        }
        _save_state(state_path, state)

    return {
        "ok": error_count == 0 or updated_count > 0,
        "dry_run": dry_run,
        "total_scanned": len(convs),
        "target_count": len(targets),
        "updated_count": updated_count,
        "skipped_count": skipped_count,
        "error_count": error_count,
        "items": results,
    }


def main():
    parser = argparse.ArgumentParser(description="Antigravity 对话标题自动中文化工具")
    parser.add_argument("--config", required=True, help="client_config.json 路径")
    parser.add_argument("--state", default="", help="title_state.json 路径")
    parser.add_argument("--root", default="", help="Antigravity app_data_dir 路径")
    parser.add_argument("--hook", action="store_true", help="Stop Hook 单条模式（受 enabled 开关控制）")
    parser.add_argument("--conv", default="", help="目标 conversationId")
    parser.add_argument("--batch", action="store_true", help="批量翻译存量非中文对话")
    parser.add_argument("--dry-run", action="store_true", help="仅预览翻译结果，不写入")
    parser.add_argument("--limit", type=int, default=0, help="批量模式下最多处理条数")
    parser.add_argument("--force", action="store_true", help="忽略开关强行处理单条")
    args = parser.parse_args()

    cfg_path = pathlib.Path(args.config)
    st_path = pathlib.Path(args.state) if args.state else (cfg_path.parent / "title_state.json")
    root_dir = pathlib.Path(args.root) if args.root else None

    if args.batch:
        res = translate_batch(
            config_path=cfg_path,
            state_path=st_path,
            app_data_dir=root_dir,
            dry_run=args.dry_run,
            limit=args.limit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.hook or args.conv:
        if not args.conv:
            print(json.dumps({"ok": False, "error": "missing --conv"}, ensure_ascii=False))
            return
        res = process_single_conversation(
            conv_id=args.conv,
            config_path=cfg_path,
            state_path=st_path,
            app_data_dir=root_dir,
            force=args.force,
        )
        print(json.dumps(res, ensure_ascii=False))
        return

    parser.print_help()


if __name__ == "__main__":
    main()
