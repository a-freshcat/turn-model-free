# turn-model-free

本机模型账号管理与 OpenAI 兼容 API 网关。提供独立桌面客户端与网页端双模式：统一管理多家模型渠道的账号、查看积分与配额用量、设置账号使用策略，并把可用模型以统一的 OpenAI 兼容接口提供给任意客户端。

**当前版本 v1.7.5** · [下载最新版本](https://github.com/a-freshcat/turn-model-free/releases/latest) · [更新记录](CHANGELOG.md)

---

> **TRAE 国内版升级提醒（v1.7.5）**：TRAE CN 服务端自 2026-12-29 起要求 V5 请求的 `available_tool_list` 不少于 10 项，旧版（v1.7.4 及以前）会触发 `4011 access_rejected [U002]`。请升级到 **v1.7.5**（已自动填充 16 项并过滤占位调用）。升级时请保留本机账号配置和凭据，退出程序后再替换文件。

## 1.7.5 更新

- **修复 TRAE CN V5 `4011 access_rejected [U002]`（移植自 Magpie 0.2.121）**：无论是否携带工具，请求均固定填充 16 项 `available_tool_list`（`ToolSearch`、`DeferExecuteTool` + 14 个占位名，不进入 `mcp_tools`），流解析自动丢弃占位槽位误调用并从 `0` 连续重排真实工具调用索引。
- **V5 参数合并与错误分类完善**：`mergeV5Value` 支持嵌套数组与 `{}` 稀疏占位按索引增量合并（Magpie 0.2.105）；区分 `4011 [U001]` 上下文超长（返回 400 触发 DSH 自动压缩）与 `4011 [U002]` 入口拒绝（422）。
- **已包含 v1.7.4 控制台修复**：修复点击「调用保护」页签停在“正在读取保护状态…”的问题。

## 1.7.4 更新

- **TRAE CN V5 原生识图**：多模态模型（远端目录声明 `multimodal: true`）现已接通 TRAE 原生 3 步图片上传协议（申请上传凭证 → 对象存储 `PUT` + CRC32 校验 → 提交取回 `image_id`），支持按账号 SHA-256 去重缓存（1h / 500 条），上传失败自动降级文本占位不中断对话。
- **V5 稳定性与错误分类修复**：修复纯思考耗尽后流内重启导致的重复 `block-start(0)` 与 12 次级联请求；`V5_STALL` → `TIMEOUT`（504）、`V5_OFF_TASK` / `V5_TOO_MANY_ROUNDS` → `EMPTY_RESPONSE`（502）、`4026` / `V5_COMPACTION_REQUIRED` 对齐 DSH 自动上下文压缩识别。
- **并发与流式体验优化**：修复单请求取消误关共享 `PluginGateway` 连接池的问题；修复 TRAE `cache_read_input_tokens` / `cache_creation_input_tokens` 透传（不双倍计数）；带工具请求普通正文满 80 字符即提前放行降低首字延迟；SSE 流新增 15 秒 `: keepalive` 心跳（`DSH_SSE_KEEPALIVE_MS` 可调）。
- **更新器清理**：桌面端健康启动后自动清理超过 60 秒的历史 `.gateway-update-*` 暂存目录。

## 1.7.3 更新

- **TRAE 国内版（`trae`）对话升级到 V5**：改用 agent-v5 接口（AES-256-GCM 加密请求、模型别名与思考档位映射、设备指纹、账号轮换 / 刷新 / 账本）。支持流式与非流式对话、思维内容、工具调用（`ToolSearch` → `DeferExecuteTool` 工具桥）和 usage；`404` 自动回退 V3，`5900000` 自动换 function；空完成与“纯思考无正文”不再静默成功，自动重试 / 换号，耗尽后按 `EMPTY_RESPONSE` 交给 DSH 重试。
- **兼容与修复**：保留旧版模型别名（`Doubao_1_6` / `doubao-for-auto` → `Doubao-Seed-Code`）；长会话按 180k token 预算裁剪；`4011 access_rejected [U002]` 返回不可重试的 `422 trae_access_rejected`，不暂停其它渠道；修复模型偶发“只有思考没有回答”或把不存在的工具（如 `user_input`）误当提示词注入而拒答的问题（拦截跑偏回复并在同一会话提醒模型继续任务）。
- **已知限制（v1.7.3）**：v1.7.3 暂不支持图片上传（**已在 v1.7.4 接通原生识图**）；暂不支持企业自定义模型（`config_source=2`）。
- **其它更新**：CodeArts 积分显示修复（重复计数、无读数、手动刷新，2026-12-28 同版本更新已含）；WorkBuddy / CodeArts 渠道保护与 TRAE 错误隔离；`trae_access_rejected` / `RATE_LIMIT` 只影响本次调用。
- **应急开关**：`DSH_TRAE_V5_DISABLE=1` 或 `Dsh_TRAE_V5=0` 可临时关闭 V5（仅当旧接口仍可用时才有意义）。

## 1.6.4 更新

- **11 个统一渠道**：华为云 CodeArts、腾讯 WorkBuddy 国内版（`buddy`）、腾讯 WorkBuddy 国际版（`workbuddy`）、阿里 Qoder、阿里 Qoder CN（`qodercn`）、TRAE 国内版 Lite（`trae`）、Raccoon、ZCode、MiniMax Code、Google Antigravity 以及 Gemini API Key（`gemini_api`）。
- **渠道运行时随包分发**：`gateway/vendor/channel-pack/` 随仓库与发行包分发，开箱即用，无需另装外部插件即可启动渠道登录桥与内部网关（仅解析宿主模块时使用本机 DSH 运行时）。
- **原创控制台**：淡粉纸感界面，账号状态、渠道卡片、模型开关、签到积分、三配额池与更新全部集中在一页；夜间模式自动适配。
- **账号使用优先**：每个渠道可选「原始规则 / 均衡轮流 / 优先账号」。均衡模式下每次对话请求轮换一个可用账号；优先账号不可用时自动回落，恢复后再优先使用。
- **签到状态精细化**：TRAE 国内版 Lite 与 Qoder 系的每日签到状态实时可见，区分「今日已签」「今日未签」「当前不可领（附原因）」；重复签到幂等返回 `already-claimed`。
- **WorkBuddy 双版本 + DeepSeek 双模型**：国内版 `buddy` 与国际版 `workbuddy` 分开管理；国际版提供 `workbuddy/deepseek-v4.1-flash`（免费额度）与 `workbuddy/deepseek-v4.1-flash-sg`（SG 付费积分），逐模型独立启停。
- **模型别名与内置优先级**：CodeArts 模型别名反向映射与内置模型优先级已随源码提供补丁脚本（`gateway/scripts/patch-codearts-model-alias.mjs`、`patch-codearts-builtin-priority.mjs`），可按需对渠道运行时应用。
- **桌面 / 网页双模式**：桌面端基于 WebView2，使用 `TurnModelFree.exe` 一键启动、无控制台黑框；网页端默认 `http://127.0.0.1:8199/`，也可从命令行指定端口或仅启动后台服务。
- **协议与保护**：OpenAI 兼容 `/v1/models`、`/v1/chat/completions`（JSON 与 SSE 流式）、生图 `/v1/images/generations` 与网页搜索 `/v1/search`；内置请求并发与频率上限、故障冷却、上游拒绝保护、诊断信息复制与统一健康探测。
- **自包含测试**：`npm test` 直接运行仓库内全部 Node 套件（51 项全绿），不依赖任何外部已安装插件或网络；`pytest` 全量 390 项通过。
- **TRAE 国内版修复**：新登录生成的设备标识改为官方客户端形态（15 位数字 `device_id` + 64 位十六进制 `machine_id`），解决上游返回 4011「requests have exceeded the rate limit」、网关却误报 `trae: no usable credential; log in first` 的问题；已有本地 TRAE 账号凭证已同步迁移。
- **商汤 Raccoon 每日签到**：恢复本地 Raccoon 账号展示，并新增 `credits.status` / `credits.claimAll` 的 Raccoon 分支（`setting_info.daily_point_claim` → `daily-claim/prepare` → `daily-claim`）；每日 300 积分，2026-12 起上游要求网页端手动过阿里云滑块，纯接口领取被拦截时会如实提示去网页端领取。
- **Raccoon 请求兼容**：使用官方客户端请求头和顶层思维档位，v2 流式异常时降级到 v1 非流式；网络波动和 200109 不再写入本地账号限流。

---

## 功能详解

### 统一 OpenAI 兼容 API

| 配置项 | 值 |
| --- | --- |
| Base URL | `http://127.0.0.1:8199/v1` |
| API Key | 启动窗口显示的网关密钥（默认保存在 `gateway/.gateway-api-key`，也可用 `GATEWAY_API_KEY` 指定） |
| Model | 从模型列表或 `GET /v1/models` 读取 |

- `/v1/models` 汇总本机账号池与随包渠道运行时的可用模型，自动去重并过滤已下线渠道。
- `/v1/chat/completions` 支持非流式 JSON 与 SSE 流式；长会话默认请求体上限 **32 MiB**，内层网关在启动时自动对齐同一上限并正常返回 `413 request_too_large`，不再出现中途断链。
- 调试页：`http://127.0.0.1:8199/docs`。

### 渠道与模型管理

| 渠道 ID | 说明 | 账号方式 | 积分 / 签到 |
| --- | --- | --- | --- |
| `codearts` | 华为云 CodeArts | 浏览器登录 | 积分、签到 |
| `buddy` | 腾讯 WorkBuddy 国内版 | 浏览器登录 | 积分查询 |
| `workbuddy` | 腾讯 WorkBuddy 国际版 | 浏览器登录 | 积分查询；含 DeepSeek-V4.1-Flash 免费额度与 SG 付费积分双模型 |
| `qoder` | 阿里 Qoder（国际版） | 浏览器 / 设备授权 | 签到状态：可领 / 已领 / 不可领（附原因） |
| `qodercn` | 阿里 Qoder CN | 浏览器 / 设备授权 | 签到状态：可领 / 已领 / 不可领（附原因） |
| `trae` | 字节 TRAE 国内版 Lite（对话已升级 V5，需 v1.7.3 及以上） | 手机号登录 | 每日签到、积分查询与领取 |
| `raccoon` | Raccoon | 本地登录页 | 积分查询 |
| `zcode` | ZCode（bigmodel / zai） | 浏览器登录 | 积分查询 |
| `minimax` | MiniMax Code | 浏览器 / 设备授权 | 积分、签到 |
| `antigravity` | Google Antigravity | Google OAuth | 三个配额池，可读剩余百分比 |
| `gemini_api` | Google Gemini API Key | 官方 API Key | 无积分；按 RPM/TPM 限流 |

- 账号的添加、启停、刷新、测试、模型启停与模型目录查询都在控制台内完成；模型能力、签到与积分领取以渠道实际支持情况为准。
- 在账号使用策略对话框中可为每个渠道选择：**沿用原有规则**（`original`）、**均衡轮流**（`balanced`，每次对话请求轮换可用账号）或 **优先使用**（`preferred`，指定已启用账号优先，失效时自动回落，恢复后再优先使用）。
- 路由策略保存在网关目录的 `.gateway-routing.json`，重启后保留；每次请求由网关在内部头 `X-TMF-Routing` 中透传给本机渠道网关执行。

### 原创控制台

- **首页概览**：渠道卡片汇总账号数、在线/冷却状态与今日签到；「领取今日积分」一次对全部支持签到的渠道执行领取。
- **账号折叠区**：查看到期时间、并发占用、冷却倒计时、当日签到标签与每个账号的单独操作（刷新、测试、启停、删除）。
- **模型折叠区**：查看每个渠道已启用/已禁用/已下架模型，单独开关或一键全部启停，恢复已下架模型。
- **渠道路由 dialog**：标题栏「使用优先」按钮打开，选择渠道与策略并保存，当前生效策略直接标在账号行上。
- **三个独立配额池**：Antigravity 的额度分为 Gemini 4 Argon、Claude / GPT、其他 Gemini / 内部型号三个池，分别显示用量条、百分比与重置倒计时，不跨池相加；型号明细可折叠。其他渠道按各自积分套餐显示剩余量、总量和有效期。
- **版本与更新**：状态接口返回当前版本号，桌面端显示「当前版本 vX.Y.Z」并支持从 GitHub Release 检查更新、校验并安装桌面更新包。
- **刷新分档**：运行态（在线、并发、冷却、调用保护、倒计时）15 秒刷新，只读本机状态；账号清单、渠道统计与模型目录 5 分钟或手动刷新；积分余额 5 分钟或切到「积分 仅手动」，窗口不可见时停表，切回前台补一轮。

### 渠道接入

- **Antigravity**：在渠道卡点击添加，打开 Google 授权页完成登录。账号模型以实际返回目录为准；首次尚无项目的账号需先在官方客户端完成初始化。
- **Gemini API Key**：在渠道卡粘贴 [Google AI Studio](https://aistudio.google.com/apikey) 生成的密钥（`AIza…`），保存时自动验证并读取支持 `generateContent` 的官方模型；同一个渠道可放多把 Key 组成独立号池，429 时退避换钥匙，被撤销的 Key 自动停用。
- **随包渠道（登录桥）**：使用 `gateway/vendor/channel-pack/pack.js` 提供的浏览器/设备/手机号登录，凭据保存在本机凭据库；登录、续期、账号、积分、签到与模型开关统一通过本机桥接进程转发。
- **已有兼容上游**：按 [accounts.example.json](gateway/accounts.example.json) 配置接口地址、凭据与模型映射后导入。

### 数据与安全边界

- 账号配置与登录凭据只保存在本机，不包含在源码或发布包中；Antigravity 凭据在 Windows 上使用当前用户 DPAPI 加密。
- 默认只监听 `127.0.0.1`。账号池状态保存在单个进程内，使用一个 worker；多主机部署应为每台主机分配独立账号池；单机高并发请通过 `GATEWAY_MAX_ACTIVE_CHATS`、`GATEWAY_MAX_DISPATCH_PER_MINUTE` 调整。
- 上游返回 401/403/429、11128 或明确账号限制时，网关暂停后续调用并尽可能取消正在转发的请求；一分钟内累计 3 次协议解析等非网络故障也会暂停。页面显示原因、时间及「复制诊断给 AI」，暂停状态跨重启保留，检查后可点「检查后恢复」。
- 普通网络抖动、超时与临时 5xx 采用 20 → 40 → 80 → 最多 120 秒的退避；完整成功后重置，较长的 `Retry-After` 仍然遵守；可在 `accounts.json` 配置 `network_cooldown_seconds` 与 `network_cooldown_max_seconds`。

---

## 环境要求

- **Python 3.10+**（桌面发行包已带运行依赖 `.vendor`，可零安装直接运行）。
- 使用随包渠道时需 **Node.js 22+**（用于登录桥与内部渠道网关）。
- 仅使用 Antigravity、Gemini API Key 或导入的 OpenAI 兼容上游时，无需 Node.js。

## 安装与启动

从 [Releases](https://github.com/a-freshcat/turn-model-free/releases/latest) 下载对应发行包并解压，或从源码运行：

```powershell
git clone https://github.com/a-freshcat/turn-model-free.git
cd turn-model-free
npm ci
python -m venv gateway/.venv
gateway/.venv/Scripts/python.exe -m pip install -r gateway/requirements.txt
gateway/.venv/Scripts/python.exe gateway/launch_desktop.py
```

发行包内直接使用：

- 双击包根目录 **`TurnModelFree.exe`**：独立原生桌面窗口（WebView2），无控制台黑框；关闭窗口即回收本地服务。
- 双击 **`launch-desktop.cmd`**：同一桌面窗口，同时显示网关地址和密钥，便于排障。
- 双击 **`launch-web.cmd`**：启动网页端并打开系统浏览器（默认 `http://127.0.0.1:8199/`）。

可选命令：

```cmd
launch-web.cmd --port 8200
launch-web.cmd --no-browser
```

在桌面和开始菜单创建快捷方式：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install-shortcut.ps1
powershell -ExecutionPolicy Bypass -File scripts/install-shortcut.ps1 -StartMenu
```

默认加载 `gateway/accounts.json`；尚未配置真实账号时使用演示号池，不会调用真实模型。

## 离线演示页

无需安装依赖或运行网关，直接双击仓库 `dist/index.html` 即可打开离线交互演示：可切换渠道场景、语言与主题，查看每一次模拟 RPC，并体验腾讯 11128 防护实验台。演示后端为 `src/mock/pack.mjs`，不联网、不登录、不读任何真实凭据。

```powershell
node scripts/build-demo.mjs        # 重新生成 dist/
node scripts/test-all.mjs          # Node 全量测试
```

---

## 工具调用兼容说明

DSH 的工具声明与历史工具调用会自动做协议兼容转换；工具已执行后仍出现参数错误的处理方式与字段细节，参见[工具历史兼容说明](gateway/docs/tool-compatibility.md)。

## 生图、搜索与独立技能

- **图像生成**：`POST /v1/images/generations`，接入与 curl 示例见[生图说明](docs/image-generation.md)；也可单独下载 **gateway-imagegen** 技能（见 [Releases](https://github.com/a-freshcat/turn-model-free/releases/latest)）。
- **网页搜索**：独立 `/v1/search` API 与 **gateway-web-search** 技能，安装与旧模式切换见[搜索说明](docs/web-search.md)。
- 两个技能支持能加载 `SKILL.md` 并执行 Python 的客户端（如 DSH、Codex）；无需下载整个项目或额外配置 OpenAI/DeepSeek Key。独立技能不附送账号或配额，共享服务时消耗提供方账号的实际配额；核心网关密钥含管理权限，共享部署前应使用反向代理隔离管理路由并发放独立调用凭据。详见[单独安装技能与共享网关](docs/standalone-skills-and-sharing.md)。
- 生成超时与能力边界见[生成超时说明](docs/generation-timeouts.md)。

## 进一步文档

- 网关配置与账号策略细节：[gateway/README.md](gateway/README.md)
- 网关侧自带许可说明：[gateway/vendor/channel-pack/NOTICE.md](gateway/vendor/channel-pack/NOTICE.md)
- 版本变更：[CHANGELOG.md](CHANGELOG.md)
- 验证清单：[CHECKLIST.md](CHECKLIST.md)
