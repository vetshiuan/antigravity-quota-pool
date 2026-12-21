# Antigravity Quota Pool (`ag-quota-pool`)

一套**零第三方依赖（仅 Python 3.9+ 标准库）、严格隐私脱敏、抗 Antigravity 客户端升级**的 Google AI Ultra 5x / 20x / AI Pro 拼车共享额度监控、水位预测与月底自动分账系统。

> 📘 **项目完整维护与交接手册**（含架构、分账公式、5x/20x 切档、周期重置、白名单排障与发布流程）：请优先阅读 [PROJECT_GUIDE.md](PROJECT_GUIDE.md)。

---

## 核心特性

- **零第三方依赖**：服务端、采集客户端、MCP App Server 与单元测试全部基于 Python 3.9+ 标准库构建，无需 `pip install`，支持 Windows / macOS / Linux。
- **严格隐私红线**：采集端仅读取 `Token 数值`、`模型名称/枚举 ID`、`时间戳` 与脱敏设备短哈希（`dev-xxxxxxxxxx`），**绝不读取、记录或上传**任何 Prompt、回复内容、代码片段、对话标题或工作区路径。提供 `--inspect` 离线核验命令。
- **抗升级双轨解析**：主轨以只读 URI 模式解析 `conversations/<conv_id>.db`（自研极简 Protobuf 解析器 + `steps` 时间戳）；当未来客户端改版导致 `.db` 结构变化时，自动无感降级到 `brain/<conv_id>/.system_generated/logs/transcript.jsonl` 纯数值字段，并在看板顶部触发 `schema_warning` 提醒。
- **精确计费与防冷清暴击（v2.0+）**：
  - 实测 Antigravity 本地数据中 `output_tokens` 已包含 `thinking_tokens`，`input_tokens` 为未命中缓存的新增输入，系统严格按此折算绝不双倍计费；
  - 支持多模型分层等效 API 单价（可在网页看板在线增改），支持将 Claude 等附属模型设为 `billable: false`（仅展示 Token 统计，不计入分账）；
  - 支持 **固定坑位 + 封顶单价 + 闲置残差均摊 (`shares_residual`)** 与 **按比例分摊 (`ratio`)** 两种月底分账模式：冷清月触发 `floating_unit_price_cap` 封顶保护（避免“第一个用的人扛全车池子”），活跃月满载后残差自动归零并越用越便宜；
  - 支持 `seat_only` 仅坑位角色（锁定固定坑位费、免装插件告警、不参与冷清月残差均摊）、Colab 固定买断剥离与 Cloud 抵扣认领，内置 **Ultra 5x ↔ 20x 预设一键切换** 与 **`billing_start_ts` 周期全量重置**；
  - **Web 看板全员可见计费说明**：任意成员用群口令登录后即可在页面直接查看四步实时算账公式、交互式个人费用试算器、模型单价表及 5h 防撞墙规则，一键生成微信群结算文本。
- **家庭组邮箱唯一 ID 归账与水位同步锁**：
  - 支持服务端下发 `allowed_account_emails` 白名单，以当前登录邮箱作为唯一归账 ID（切换个人号自动静默跳过且不污染账单；白名单扩充支持一次性回退补传）；
  - 支持 `quota_sync_allowed_emails` 双校验（本地网关与 LS 登录邮箱同时匹配才允许同步官方水位），防止切号误写共享水位。
- **5h / 周共享池水位与错峰预警**：
  - 触发周期式估算 5 小时与每周共享池消耗、燃烧速率与耗尽预测；
  - 支持在看板或侧边栏提交官方界面百分比进行「水位校准」与容量反推，也支持可选对接本机兼容网关 (`mgy`) 实现自动校准与新周期自动重置；
  - 内置单人 5h 50% 常规线 / 75% 红线预警、临近刷新清仓窗口与夜间错峰 (`01:00–08:00`) 柔性放宽提示。
- **原生 Antigravity 插件体验**：
  - 通过官方 `~/.gemini/config/plugins/` 机制安装，不修改 IDE 本体目录，升级软件不会丢失插件；
  - 提供左侧主导航栏 & 对话右侧边栏 `+` 菜单双入口内嵌小面板（自适应主题）；
  - 原生 `Stop` 生命周期钩子在每次对话结束时非阻塞增量上报（约 5ms 脱离返回），配合后台每 60s 低开销补传；
  - 支持通过服务端下发整包 `bundle.zip` 并校验 SHA256 后原子热更新。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Local["成员本机 (Windows / macOS / Linux)"]
        AG["Antigravity 数据目录<br/>conversations/*.db &amp; brain/*/transcript.jsonl"]
        HOOK["hook_trigger.py<br/>(Stop Hook 非阻塞触发)"]
        AGENT["client_agent.py<br/>(双轨脱敏解析 · 仅提取数值)"]
        MCP["mcp_server.py<br/>(stdio MCP App + 60s 补传)"]
        UI_SIDE["侧边栏小面板<br/>(ui/panel.html)"]
        AG --> AGENT
        HOOK --> AGENT
        MCP --> AGENT
        MCP <--> UI_SIDE
    end

    subgraph Server["服务端 (VPS / Linux / Docker)"]
        SRV["server.py<br/>(HTTP API + 计费引擎 + 水位估算)"]
        DB[("SQLite WAL<br/>billing.db")]
        WEB["Web 大看板<br/>(index.html)"]
        SRV <--> DB
        SRV --> WEB
    end

    AGENT -- "HTTPS POST /api/report<br/>(X-Group-Token)" --> SRV
    MCP -- "HTTPS GET/POST<br/>(看板查询/校准/改名/OTA)" --> SRV
```

---

## 目录结构

```text
ag-quota-pool/
├── server.py                  # 服务端主程序（HTTP API + SQLite 计费引擎 + 水位估算 + OTA 托管）
├── server_config.json         # 服务端配置模板（群口令、管理员密码、分账参数、单价表、成员）
├── index.html                 # 单文件暗色毛玻璃 Web 大看板（原生 HTML5 / CSS3 / Canvas / SVG）
├── client_agent.py            # 本地脱敏双轨采集与上报客户端
├── client_config.json         # 独立守护进程模式配置模板
├── publish_release.py         # 打包 plugin_release/bundle.zip 及通过 SSH 发布到远端服务端
├── start_client.vbs           # Windows 无黑框后台启动脚本
├── start_client.sh            # macOS / Linux 后台启动脚本
├── update_client.bat / .sh    # 校验 SHA256 一键更新独立客户端
├── test_pool.py               # 纯标准库自动化单元测试（39 个核心测试）
├── deploy/
│   ├── ag-quota-pool.service  # systemd 服务单元示例
│   └── nginx.conf.example     # Nginx HTTPS 反向代理示例
└── plugin/                    # Antigravity 原生 MCP App 插件
    ├── plugin.json            # 插件清单
    ├── mcp_config.json        # MCP Server 启动配置模板
    ├── mcp_server.py          # MCP Server（小面板后端 + 后台同步 + 本地 WS 桥接）
    ├── hooks.json             # Stop Hook 配置模板
    ├── hook_trigger.py        # 非阻塞 Stop Hook 入口
    ├── install_plugin.py      # 跨平台一键安装向导
    ├── title_translator.py    # [可选] 对话标题自动中文化模块（默认关闭）
    ├── theme_quota_pill.js    # [可选] 对话框底部 tok/s 右侧水位胶囊扩展
    ├── ui/panel.html          # 内嵌小面板前端
    └── assets/logo.svg        # 插件图标
```

---

## 一、服务端部署（Linux + systemd + Nginx）

1. 将代码上传到服务器目录（例如 `/opt/ag-quota-pool`）：
   ```bash
   sudo mkdir -p /opt/ag-quota-pool
   # 上传 server.py、server_config.json、index.html、client_agent.py 及 deploy/
   ```

2. 修改 `/opt/ag-quota-pool/server_config.json`：
   - **务必修改** `group_token`（群访问口令）和 `admin_password`（管理员密码）；
   - 按实际成员名单配置 `members`（`user_id`、`display_name`、`exempt_fixed_seat`）及 `colab_buyout.owner_user_id`；
   - 按需调整 `billing_mode`（`ratio` 或 `shares_residual`）、`monthly_bill_amount`、`exchange_rate_cny` 和 `model_pricing`。
   - **默认 Gemini 定价表（USD / 1M tokens）**：已兼容带 `4` 与无 `4` 后缀的新旧命名（`Carbon` `$4.0/$0.20/$20.0`、`Neon` `$3.0/$0.15/$15.0` `[1532, 1533]`、`Helium` `$1.50/$0.075/$7.50` `[1556]`、`Hydrogen` `$1.50/$0.075/$7.50` `[1525, 1526, 1528, 1530]`），保留既有 `key` 以兼容历史数据；新增 `Helium` 后避免其误落入 `default_gemini_fallback`（`$3.0/$0.15/$15.0`）。

3. 注册并启动 systemd 服务（参考 [deploy/ag-quota-pool.service](deploy/ag-quota-pool.service)）：
   ```bash
   sudo cp /opt/ag-quota-pool/deploy/ag-quota-pool.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ag-quota-pool
   curl -fsS http://127.0.0.1:8765/health
   ```

4. 配置 Nginx HTTPS 反向代理（参考 [deploy/nginx.conf.example](deploy/nginx.conf.example)）：
   - 强烈建议通过 HTTPS 暴露服务，保护请求头中的 `X-Group-Token` 与 `X-Admin-Password`。

### 档位切换（AI Pro `1x` ↔ Ultra `5x` / `20x`）

- 默认模板配置了 `ultra_5x`（`799 HKD` / 坑位 `¥75` / Colab `¥25`）与 `ultra_20x`（`1588 HKD` / 坑位 `¥100` / Colab `¥50`）两套预设；
- 打开 Web 大看板右上角 **「管理配置」**，点击 `Ultra 5x` 或 `Ultra 20x` 一键切换并保存热更新即可实时生效（或通过 `POST /api/plan/switch` 接口）。

---

## 二、成员接入指南（Windows / macOS / Linux）

前置要求：本机已安装 **Python 3.9+**（无需额外安装任何第三方库）。

### 方式一：安装 Antigravity 原生小面板插件（推荐）

1. 在项目根目录运行跨平台安装向导：
   ```bash
   python plugin/install_plugin.py
   ```
   也支持通过命令行参数免交互安装：
   ```bash
   python plugin/install_plugin.py \
     --server-url https://pool.example.com \
     --group-token YOUR_GROUP_TOKEN \
     --user-id member_a \
     --device-name my-laptop
   ```

2. 重启或刷新 Antigravity：
   - 在 **左侧主导航栏** 与 **对话右侧边栏 `+` 菜单** 中即可打开 **「拼车额度」** 小面板；
   - 每次对话结束由原生 `Stop` Hook 非阻塞增量上报，同时插件后台每 60s 低开销补传；
   - 同一人有多台电脑时，只需在每台电脑填写相同的 `user_id`（服务端按大小写无关归并），即可在看板汇总账单同时保留各自独立设备明细。

3. **隐私脱敏自检（不联网）**：
   ```bash
   python ~/.gemini/config/plugins/ag-quota-pool/client_agent.py --inspect
   ```
   终端会直接输出即将提取的 JSON 样例，可亲自确认其中仅含数值、模型名与脱敏哈希，没有任何对话内容或本地路径。

### 方式二：独立后台守护脚本（不打开 Antigravity 时也能持续补传）

1. 编辑 `client_config.json` 中的 `server_url`、`group_token`、`user_id`、`device_name`；
2. Windows 双击 `start_client.vbs`（无黑框后台运行，可放入开机启动目录 `shell:startup`）；macOS / Linux 执行 `./start_client.sh`；
3. 浏览器打开服务端 Web 大看板地址，输入群口令即可查看全组实时水位、设备状态与月底分账明细。

---

## 三、可选扩展功能说明

1. **对话标题自动中文化（默认关闭）**
   - 源码位于 `plugin/title_translator.py`，支持在对话结束时将纯英文会话标题转为简短简体中文。
   - **默认关闭且未内置任何 API Key**。如需启用，可在 Antigravity 侧边栏「拼车额度」面板底部展开设置，填入你自己的硅基流动或任意 OpenAI 兼容接口的 `API Base`、`Model` 与 `API Key` 后点击开启。

2. **本机官方水位自动同步 (`mgy_url`)**
   - 默认关闭。若本机运行了兼容 Multigravity (`/api/v1/cockpit/quotas`) 的回环网关（默认 `http://127.0.0.1:58900`），可在侧边栏面板开启自动校准与跨周期自动重置。

3. **对话框底部水位胶囊 (`theme_quota_pill.js`)**
   - `mcp_server.py` 会在本机启动 `ws://127.0.0.1:58912` 轻量级 WebSocket 桥接；若使用了兼容 `custom.js` 注入的主题补丁，可加载 `plugin/theme_quota_pill.js` 在状态栏实时显示 5h / 周剩余水位胶囊。

4. **打包发布与客户端热升级 (`publish_release.py`)**
   - 仅本地生成 `plugin_release/bundle.zip` 与 `manifest.json`：
     ```bash
     python publish_release.py --build-only --changelog "Release v2.0.1"
     ```
   - 通过 SSH 同步代码与插件更新包到远端服务器（不会覆盖远端 `server_config.json` 与 `billing.db`）：
     ```bash
     python publish_release.py --host user@your-server --changelog "Release v2.0.1"
     ```

---

## 四、运行单元测试

项目内置 39 个纯标准库单元测试，覆盖计费口径、HKD+CNY 混合分账、封顶单价与残差均摊、`seat_only` 隔离、5x/20x 切换、周期起点全量重置、邮箱唯一 ID 与水位同步双校验、5h 清仓与夜间错峰提示、双轨降级、网页公开规则与 OTA 校验等核心路径：

```bash
python -m unittest test_pool.py -v
```

---

## 安全与开源使用提醒

- 请勿将填有真实 `group_token`、`admin_password`、`api_key` 或生产 `billing.db` 的文件提交到公开仓库。
- `server.py` 与 `client_agent.py` 均使用 `X-Group-Token` 和 `X-Admin-Password` 请求头鉴权，生产环境请务必配合 Nginx / Caddy 等反向代理开启 HTTPS。
- 插件面板中的 WebSocket 桥接与本地 ConversationService 调用仅监听或访问 `127.0.0.1` 回环地址。

## License

[MIT License](LICENSE)
