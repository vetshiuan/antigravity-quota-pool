# 反重力拼车 (`ag-quota-pool`) 完整维护与交接手册

> 本文档面向**后续新开对话的 AI 助手与项目维护者**，一次性说清楚本项目的仓库结构、生产环境、计费与水位原理、账号白名单检测机制、发布流程和排障方法。  
> **安全红线**：本文档与 Git 仓库内**绝不存放任何明文 `group_token`、`admin_password`、`api_key` 或生产 `billing.db`**。真实密钥只保存在服务端 `/opt/ag-quota-pool/server_config.json` 与成员本机 `~/.gemini/antigravity/plugin_data/ag-quota-pool/client_config.json`。

---

## 1. 仓库与目录拓扑

- **本地工作目录**：`ag-quota-pool` 项目根目录
  - `origin` / `public`：按实际 Git 仓库配置（推公开前务必核验无私密信息与个人邮箱）
- **线上生产服务器（示例）**：
  - SSH 主机：`your-server`（例如 `~/.ssh/config` 中配置你的 VPS IP、User 与 Port）
  - 安装路径：`/opt/ag-quota-pool`
  - 系统服务：`systemd` 单元 `ag-quota-pool.service`（监听 `8765` 端口，健康检查 `http://127.0.0.1:8765/health`）
  - 持久化数据（发布代码时绝不覆盖）：
    - `/opt/ag-quota-pool/server_config.json`（生产配置：口令、管理员密码、成员名单、档位预设、白名单、共享翻译 Key）
    - `/opt/ag-quota-pool/billing.db`（SQLite WAL 数据库：`usage_events`、`devices`、`quota_anchors`）
    - `/opt/ag-quota-pool/subs/`（可选订阅托管目录）
- **成员本机插件安装路径**：
  - 代码目录：`~/.gemini/config/plugins/ag-quota-pool/`（支持通过服务端 `bundle.zip` 校验 SHA256 自动热更新）
  - 持久化数据目录：`~/.gemini/antigravity/plugin_data/ag-quota-pool/`（保存 `client_config.json`、`state.json`、`title_state.json`，升级绝不覆盖）

---

## 2. 核心文件速查表

| 文件 | 职责 | 关键版本号/常量 |
| --- | --- | --- |
| `server.py` | HTTP API、SQLite 持久化、三段式/固定坑位分账、5h/7d 触发周期水位、套餐切换、全量重置、OTA 托管、共享标题翻译代理 | `SERVER_VERSION` |
| `index.html` | 单文件 Web 大看板（4 套主题、实时双圆环、分账明细、全员可见计费公式与个人费用试算器、设备管理、管理配置热更新、Ultra 5x/20x 切换、全量重置） | — |
| `client_agent.py` | 零依赖本地脱敏采集端（主轨 Protobuf 解析 `conversations/*.db`，备轨 `transcript.jsonl`，账号邮箱白名单过滤，mgy 水位同步，SHA256 热升级） | `CLIENT_VERSION`、`ALLOWED_BUNDLE_FILES` |
| `plugin/mcp_server.py` | Antigravity 原生 MCP App Server（侧边栏 + 导航栏双入口、60s 后台同步线程、6h 自动升级检查、本地 `ws://127.0.0.1:58912` 水位桥接） | `SERVER_VERSION`（**必须与 `CLIENT_VERSION` 保持一致！**） |
| `plugin/ui/panel.html` | Antigravity 侧边栏小面板前端 | `UI_VER`、`appInfo.version`（**必须与 `CLIENT_VERSION` 一致！**） |
| `plugin/plugin.json` | 插件清单 | `"version"`（**必须与 `CLIENT_VERSION` 一致！**） |
| `plugin/hook_trigger.py` | Stop 生命周期钩子（5ms 异步脱离触发增量上报与标题翻译） | — |
| `plugin/title_translator.py` | 对话标题自动中文化模块（默认关闭，支持优先本地 Key / 自动回退服务端共享代理） | — |
| `plugin/theme_quota_pill.js` | 对话框底部 `tok/s` 右侧实时水位胶囊扩展（消费 `ws://127.0.0.1:58912`） | — |
| `publish_release.py` | 打包 `plugin_release/bundle.zip` + `manifest.json` 并通过单条 SSH 管道发布至远端 | `BUNDLE_ENTRIES` |
| `test_pool.py` | 纯标准库自动化单元测试（39 个核心用例） | `python3 -m unittest test_pool.py -v` |

> **发版版本一致性铁律**：每次发版必须同时更新 4 处版本号：
> 1. `server.py` 的 `SERVER_VERSION`
> 2. `client_agent.py` 的 `CLIENT_VERSION`
> 3. `plugin/mcp_server.py` 的 `SERVER_VERSION`
> 4. `plugin/plugin.json` 的 `"version"` 及 `plugin/ui/panel.html` 的 `UI_VER` / `appInfo.version`
>
> 否则 `mcp_server.py` 会因 `disk_ver > SERVER_VERSION` 每 60 秒反复触发 `_try_self_refresh_mcp()`。

---

## 3. 拼车账单算法与 Ultra 5x ↔ 20x 切换机制

### 3.1 港币账单 + 人民币固定项统一核算（`fee_currency: "CNY"`）

当 `currency = "HKD"` 且 `fee_currency = "CNY"` 时，服务端严格按人民币口径核算，绝不对人民币坑位费/Colab 重复乘汇率：

1. **月度折合人民币总账单**：
   $$\text{TotalCNY} = \text{monthly\_bill\_amount (HKD)} \times \text{exchange\_rate\_cny}$$
2. **Colab 固定买断剥离**（可绑定到指定 `owner_user_id`，如主号 `member_a`）：
   - Ultra 5x：`¥25.00`
   - Ultra 20x：`¥50.00`
3. **固定基础坑位池**（`billing_mode = "shares_residual"`，按未勾选 `exempt_fixed_seat` 的人头数 $N$）：
   - Ultra 5x：`¥75 / 人`（6 人合计 `¥450.00`）
   - Ultra 20x：`¥100 / 人`（6 人合计 `¥600.00`）
   - **仅坑位角色 (`seat_only: true`)**：适用于只用网页/云盘、不用反重力、不装插件的成员；照常计入固定坑位费，**免除未装插件监控告警**，且**不参与冷清月反重力残差均摊**（严格锁定固定价）。
4. **反重力按量池（v2.0 封顶单价 + 残差均摊防冷清月暴击）**：
   $$\text{FloatingCNY} = \max(0,\; \text{TotalCNY} - \text{FixedSeatCNY} - \text{ColabCNY} - \text{CloudClaimsCNY})$$
   - 默认封顶单价 `floating_unit_price_cap = 1.0`（`¥1.0 / $1`，约官方 API 1.4 折；设为 `0` 可关闭封顶退回纯按量）。
   - **冷清月（全组等效 USD × 封顶单价 < FloatingCNY）**：使用者仅按 `个人等效USD × 封顶单价` 付按量费（绝不当冤大头），未吃满的闲置残差由**非 `seat_only` 的反重力成员**均摊。
   - **活跃月（全组消耗吃满池子）**：闲置残差自动归 `¥0`，无缝切回纯按量比例，且全车用得越多、实际折算单价越低（看板实时展示折合单价、官方折扣与激活进度条）。
   - **5h 清仓与夜间错峰提示**：保留日间 50% 常规线 / 75% 硬红线；当距 5h 刷新 ≤ 60 分钟且余量 ≥ 35%，或处于凌晨 `01:00–08:00` 闲时错峰时段，50%~75% 区间柔性放宽为 `info` 提示，减少 5h 额度白白过期。
   - **防双倍计费红线**：Antigravity 本地 `.db` 中 `output_tokens (f3)` **已包含** `thinking_tokens (f9)`，`input_tokens (f2)` 为纯未命中缓存的新输入（与 `cached_tokens (f5)` 互斥），`compute_event_usd()` 严禁额外累加 `thinking_tokens`。
   - **Claude 模型默认免计费**（`billable: false`），仅统计 Token 数量。

### 3.2 内置档位预设（`plan_presets`）与一键切换

| 档位键 (`plan_profile`) | 套餐名 | 账单原币 | 坑位费 (CNY/人) | Colab 固定 (CNY) | 水位倍率 |
| --- | --- | --- | --- | --- | --- |
| `ultra_5x` | `Google AI Ultra 5x` | `799 HKD` | `¥75` | `¥25` | `5x` |
| `ultra_20x` | `Google AI Ultra 20x` | `1588 HKD` | `¥100` | `¥50` | `20x` |

- **切换方式**：
  - Web 大看板右上角「管理配置」→ 点击 `Ultra 5x` / `Ultra 20x` 按钮 → 点击「保存并热更新」；
  - 或直接调用 `POST /api/plan/switch`（请求头 `X-Admin-Password`，请求体 `{"plan_profile": "ultra_20x"}`）。
- 切换时自动保留当前的 `exchange_rate_cny`（HKD 汇率）、`colab_buyout.owner_user_id`、成员名单、模型价格表与白名单。

---

## 4. 计费起点 (`billing_start_ts`) 与全量重置

- **配置字段**：`server_config.json` 中的 `billing_start_ts`（Unix 秒级时间戳，例如 `2026-12-17 01:00:00 +08:00` 对应 `1797440400`）。
- **三重隔离保护**：
  1. `ingest_report()`：丢弃所有 `timestamp < billing_start_ts` 的上报事件（计入 `skipped`），**彻底杜绝离线旧电脑重连后把上个周期试跑记录灌回数据库**；
  2. `build_dashboard()`：统计起点所在月份时强制 `WHERE ts >= billing_start_ts`；
  3. `_compute_triggered_cycle_window()`：5h 与 7d 周期的 `event_floor` 取 `max(last_reset_ts, billing_start_ts)`。
- **全量重置接口**：`POST /api/billing/reset`（需 `X-Admin-Password` 且 `confirm_text == "确认"`），同时支持在大看板「管理配置」底部的「新拼车周期重置」卡片里可视化操作。

---

## 5. 账号邮箱白名单检测与排障指南

### 5.1 生效逻辑（`v2.0.1` 邮箱唯一 ID + 水位同步锁）
- 拼车家庭组每人使用**自己的 Google 邮箱**登录，白名单配置在服务端 `quota_pool.allowed_account_emails`（例如 `["owner@example.com", "member_a@example.com"]`），每次心跳通过 `/api/report` 自动下发到所有成员端。
- **邮箱唯一 ID 归账**：客户端在 `allow` 状态下会将当前登录邮箱写入 `/api/report` 顶层与每条 `event` 的 `account_email` 并直接作为事件 `user_id`；服务端 `ingest_report()` 与 `resolve_uid()` 均以命中白名单的邮箱为最高优先级（覆盖 `devices.bound_user_id` 与手填 `user_id`），同时做服务端二次白名单拦截；非白名单个人号心跳不携带 `account_email`，不会污染成员表。
- **水位同步单账号双校验 (`quota_sync_allowed_emails`)**：服务端 `quota_pool.quota_sync_allowed_emails` 建议锁定为车长主号（例如 `["owner@example.com"]`）。客户端 `sync_official_quota()` 要求 `mgy` 快照邮箱 **与** Antigravity 当前 LS 登录邮箱**同时**命中该白名单（任一不匹配或 LS 未检出即失败关闭跳过）；服务端 `/api/quota/calibrate`、`/api/quota/reset`（非管理员口令）及 `/api/report` 的 `quota_remaining_pct` 同样校验该白名单，防止切个人号或其他成员开启 `mgy` 时写入错误水位。
- **白名单新增一次性补传**：当服务端新增了某成员邮箱（或配置了 `quota_pool.backfill_since_ts` + `backfill_emails`）时，客户端会自动回退该起点后改动过的会话本地游标并立即补采一次（按 `email:since_ts` 记录在 `state.json["allowlist_rewound_keys"]` 防重复；服务端通过 `event_id` 幂等去重并拦截 `ts < billing_start_ts`）。
- 客户端检测优先级：
  1. 环境变量 `ANTIGRAVITY_LS_ADDRESS` + `ANTIGRAVITY_CSRF_TOKEN`（同时尝试 HTTP / HTTPS，携带 `x-codeium-csrf-token` 与 `x-antigravity-csrf-token`）；
  2. 扫描 `~/.gemini/*/daemon/*.json`（第一轮按 PID 存活筛选，Windows 下使用 `PROCESS_QUERY_LIMITED_INFORMATION` 并将 `ERROR_ACCESS_DENIED (5)` 视为存活；第二轮对最近 6 个文件做无 PID 门槛回环探测兜底）；
  3. 回退本机 `mgy` 网关（`http://127.0.0.1:58900/api/v1/cockpit/quotas`）。
- 三种决策：
  - `allow`：当前登录邮箱命中白名单 → 正常采集上报；
  - `skip_other`：检测到其他个人邮箱 → 静默推进本地游标但不上传（切回拼车号也不会误补传）；
  - `defer_unknown`：未检测到任何邮箱 → 失败关闭（不上传、不推进游标）。仅当本地确实存在未同步变动会话时才上报提醒；空闲无变动时静默；一旦恢复 `allow/skip_other`，即使 `scanned == 0` 也会立即清除旧告警。

### 5.2 常见故障速查
1. **某台电脑提示 `暂未检测到当前登录邮箱`**：
   - 先确认该电脑已升级到 `v1.4.9+`（小面板点「检查更新」→「立即升级」）；
   - 离线运行自检命令查看 `account_filter` 字段（不联网、不泄露隐私）：
     ```bash
     python3 ~/.gemini/config/plugins/ag-quota-pool/client_agent.py --inspect
     ```
2. **个人号（如 `personal@example.com`）被跳过是正常的**：说明白名单过滤正在工作，不会把个人号用量算进拼车账单。
3. **本机 `client_config.json` 覆盖服务端白名单**：客户端读取白名单时「本地 `allowed_account_emails` 优先于服务端下发」。若希望统一由大看板管理，可将本机 `client_config.json` 中的 `allowed_account_emails` 删掉或留空数组 `[]`。

---

## 6. 核心 HTTP API 清单

| 方法与路径 | 鉴权 | 说明 |
| --- | --- | --- |
| `GET /health` | 无 | 服务健康与版本号检查 |
| `GET /api/dashboard?month=YYYY-MM` | `X-Group-Token` | 看板全量数据（水位、分账、成员、设备、告警、微信账单文本） |
| `POST /api/report` | `X-Group-Token` | 客户端增量事件幂等上报与心跳 |
| `POST /api/quota/calibrate` | 群口令或管理员 | 提交官方 5h/周剩余百分比校准锚点 |
| `POST /api/quota/reset` | 群口令或管理员 | 重置 5h/周水位至 100%（需 `confirm_text: "确认"`） |
| `POST /api/device/rename` / `POST /api/member/rename` | 群口令或管理员 | 自定义设备名 / 成员昵称 |
| `GET/POST /api/config` | `X-Admin-Password` | 读取 / 热更新服务端配置 |
| `POST /api/plan/switch` | `X-Admin-Password` | 一键切换 `ultra_5x` ↔ `ultra_20x` |
| `POST /api/billing/reset` | `X-Admin-Password` | 全员用量 + 套餐额度重置并设置 `billing_start_ts`（需 `confirm_text: "确认"`） |
| `POST /api/device/bind` / `POST /api/member/merge` | `X-Admin-Password` | 设备强绑定 / 同人多号合并 |
| `GET /api/plugin/manifest` / `/api/plugin/bundle.zip` | `X-Group-Token` | 插件整包 OTA 检查与下载 |
| `POST /api/title/translate` | `X-Group-Token` | 车队共享免费标题翻译代理 |

---

## 7. 日常开发、测试与发布命令

```bash
# 1. 运行全量单元测试（纯标准库，无需虚拟环境）
python3 -m unittest test_pool.py -v

# 2. 仅本地打包插件 bundle.zip
python3 publish_release.py --build-only --changelog "v2.0.1: 描述"

# 3. 一键打包并发布到生产服务器（自动重启服务，绝不覆盖生产配置与数据库）
python3 publish_release.py --host user@your-server --changelog "v2.0.1: 描述"

# 4. 查看线上服务状态与最近日志
ssh user@your-server "systemctl status ag-quota-pool --no-pager && journalctl -u ag-quota-pool -n 30 --no-pager"

# 5. 生产备份（修改数据库或配置前务必执行）
ssh user@your-server "cp /opt/ag-quota-pool/billing.db /opt/ag-quota-pool/billing.db.bak-$(date +%Y%m%d) && cp /opt/ag-quota-pool/server_config.json /opt/ag-quota-pool/server_config.json.bak-$(date +%Y%m%d)"
```
