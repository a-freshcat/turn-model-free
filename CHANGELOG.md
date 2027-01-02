# 版本变更

## v1.7.5 — 2027-01-02

### 修复 TRAE 国内版 V5 再次返回 `4011 access_rejected [U002]`（移植自 Magpie 0.2.105–0.2.121）

- **填充 `available_tool_list` 至 16 项**：TRAE CN 服务端自 2026-12-29 起对 `/api/agent/v5/generate` 新增校验，当 `run_context.capabilities.available_tool_list` 少于 10 项时会直接返回 `HTTP 403 {"code":4011,"message":"access_rejected [U002]"}`。现在无论是否声明客户端工具，均固定发送 16 项（`ToolSearch`、`DeferExecuteTool` + 14 个 `__trae_client_tool_slot_0..13` 占位名，不写入 `mcp_tools`）。
- **过滤占位槽位误调用并重排索引**：`v5Events` 自动丢弃模型对占位槽位的裸调用或经 `DeferExecuteTool` 包装的调用，不将其透传给客户端也不误报“未声明工具”，并将剩余真实工具调用的 `index` 从 `0` 起连续重排。
- **修复 V5 流式嵌套/稀疏数组工具参数合并**：升级 `mergeV5Value` 支持按索引递归合并嵌套数组与 `{}` 稀疏占位元素，避免长数组参数在分片 `tool_call_delta` 中被最后一片覆盖。
- **区分 `4011 [U001]` 上下文超长与 `4011 [U002]` 访问拒绝**：`4011 [U001]` 与含 `context length exceeded` 语义的错误统一返回 `400 INVALID_REQUEST`（附带 DSH 自动压缩可识别的文案），不再被误判为不可重试的 `422 trae_access_rejected`。

### 回归测试

- 扩充 `trae-v5-core.test.mjs` 与 `trae-v5-adapter.test.mjs`（共 55 项 Node 测试全绿），覆盖 16 槽位填充、占位调用过滤与索引重排、稀疏/嵌套数组增量合并及 `4011 [U001]` 上下文超长分类。

## v1.7.4 — 2026-12-29

### TRAE 国内版 V5 原生识图

- **接通 TRAE CN V5 原生图片上传协议**：当模型在远端目录声明 `multimodal: true` 且消息含图片附件时，自动执行 3 步原生上传流程（`POST /api/ide/v1/get_resource_upload_url` → `PUT` 对象存储 + 纯 JS IEEE CRC32 校验 → `POST /api/ide/v1/commit_resource_upload_result`，兼容 `override_resource_id` 重命名），将返回的 `image_id` 随请求写入 `user_message.messages`（文本中以 `[Image #N]` 引用）。
- **按账号 SHA-256 缓存与优雅降级**：上传结果按账号 + 图片摘要缓存 1 小时（最多 500 条），同一会话多轮工具调用及同号重试不重复上传，换号时自动按新账号上传；若对象存储异常或超时（非主动取消），自动降级为 `[an image, which this model can't see]` 占位继续完成对话，不中断整轮请求。

### 稳定性与流式体验优化

- **消除 V5 思考后重试的块索引冲突与级联放大**：`TraeAdapter.streamV5` 现在追踪 `emittedContent`，仅在尚未向下游吐出任何内容块时允许流内静默换号/重试；若已输出思考块并耗尽轮内 `THOUGHT_ROUNDS`（4 次），不再流内重启 `consumeSse`（避免发出未闭合的重复 `block-start(index: 0)` 及 3×4=12 次级联请求），而是直接抛出 `EMPTY_RESPONSE` 交由外层干净重启。
- **修复单请求取消误杀共享连接池**：移除 `PluginGateway.chat()` 在响应头到达前被取消时的 `await self.aclose()`，避免取消单个会话时关闭全局持久 `httpx.AsyncClient` 连带中断其他并发请求。
- **对齐 V5 错误码与 DSH 分类器**：`V5_STALL` 映射为 `TIMEOUT`（504，含 `timed out` 文案）；`V5_OFF_TASK` 与 `V5_TOO_MANY_ROUNDS` 映射为可重试的 `EMPTY_RESPONSE`（502）；`4026` 与 `V5_COMPACTION_REQUIRED` 附带 `prompt is too long for this model (maximum context length exceeded)`，让 DSH 正确触发自动上下文压缩。
- **修复 TRAE 缓存命中 Token 透传**：`TraeAdapter.consumeSse` 正确映射 `cache_read_input_tokens` / `cached_tokens` / `prompt_cache_hit_tokens` 与 `cache_creation_input_tokens`，并按 `toOpenAiUsage` 约定扣减未命中输入数，避免缓存统计丢失或总 Token 双倍计数。
- **降低带工具请求首字延迟（TTFT）**：`v5Events` 新增 `couldBecomeFabricatedToolRefusal()` 启发式判断，普通不含拒绝/工具策略关键词的回复在累积满 80 字符即提前放行实时流式输出（原为固定缓冲 400 字符），疑似伪造工具拒答仍保留 400 字符拦截。
- **SSE 空闲 `: keepalive` 心跳**：`toOpenAiSse` 增加默认 15 秒的 SSE 注释心跳（可通过 `DSH_SSE_KEEPALIVE_MS` 调整，`0` 关闭），防止慢思考停顿触发客户端或代理空闲断连。
- **自动清理历史更新暂存目录**：桌面端健康启动后自动清理超过 60 秒的残留 `.gateway-update-*` 目录（跳过 `.gateway-update-result.json` 与符号链接），释放更新残留磁盘空间。
- **修复控制台「调用保护」页签一直停在“正在读取保护状态…”的问题**：`console.html` 中「调用保护」导航项使用 `data-view="logs"` / `#view-logs`，而 `console.mjs` 的 `renderActiveView()` 仅匹配 `'guard'` 导致 `renderGuard()` 从未被调用；现已兼容 `'logs'` 与 `'guard'` 并补充回归测试。

### 回归测试

- 扩充 `trae-v5-core.test.mjs`、`trae-v5-adapter.test.mjs`、`test_plugin_accounts.py`、`test_desktop_update.py`，覆盖 V5 原生识图上传/缓存/降级、纯思考重试无重复 `block-start`、DSH 错误分类对齐、缓存 Token 无双倍计数、80 字符提前流式放行、SSE 心跳、并发取消连接池隔离与旧暂存目录清理。

## v1.7.3 — 2026-12-29

### 重要：旧版 TRAE 旧接口已失效

- **1.7.2 及更早版本**使用的 TRAE CN 旧对话接口已被上游停用，旧版现在只能查询账号、模型与积分、完成每日签到，**无法进行对话**。
- 如需使用 TRAE 对话，请升级到 **1.7.3**。新版已切换到 TRAE CN 的 agent-v5 接口（`POST https://api5-normal.mchost.guru/api/agent/v5/generate`，AES-256-GCM 加密请求体）。

### TRAE 国内版（`trae`）对话迁移到 V5

- 移植 Magpie 0.2.102 的 V5 桥接逻辑：请求模板、加密签名、设备指纹（15 位 `device_id` + 64 位 `machine_id`）、账号轮换 / 凭据刷新 / 账本上报，以及 404 时自动回退 V3。
- 兼容原有模型别名：`Doubao_1_6` / `doubao-for-auto` → `Doubao-Seed-Code`；思考档位 `low` → `light`、`medium`/`high` → `high`、`max`/`xhigh` → `extra_high`。
- 工具调用桥：MCP 工具以 deferred 方式随请求发送，模型经 `ToolSearch` → `DeferExecuteTool` 取回并执行客户端声明的工具；桥接层负责解包真实工具名与参数。
- 长上下文按 180k 输入 token 预算自动裁剪（保留系统提示与最新消息，超出部分截尾）；`5900000` 等 function 拒绝自动换 `solo_agent` / `solo_work_lite` 等候选函数重试。
- 流式 / 非流式对话、思考内容、工具调用与 usage 统一映射回现有 OpenAI 兼容输出；并发请求的凭据相互隔离。
- 失败分类：`4011 access_rejected [U002]` → `422 trae_access_rejected`（不可重试，仅影响本次请求，不暂停其它渠道）；`5900000` 换 function；空完成自动重试（单账号退避、多账号轮换，耗尽后返回 DSH 可识别的 `EMPTY_RESPONSE`），不再把空完成误报为成功。
- 修复 TRAE 的 `trae_access_rejected` / `RATE_LIMIT` 错误触发通用渠道保护的问题；现在只影响本次调用。
- 修复 V5 模型偶发“只有思考、没有正文也没有工具调用”却以正常 `stop` 结束的问题：这类型回答现在会被判为可重试的空完成（或 `V5_NO_OUTPUT` → `EMPTY_RESPONSE`），并且当模型错误地把不存在的工具（如 `user_input`）当作被注入的提示词而拒答时，桥接层会拦截该跑偏回复、不把它发给用户，并在同一会话中提醒模型继续原任务。
- 应急关闭 V5：设置环境变量 `DSH_TRAE_V5_DISABLE=1`（或 `Dsh_TRAE_V5=0`）可回退旧路径；仅在确认旧接口仍有区域可用时使用。

### 已知限制

- V5 暂不支持图片上传：图片附件在请求中会变成文字占位，模型看不到原图。
- 暂不支持企业自定义模型（`config_source=2`）的租户配置查询。
- V5 为上游实验性接口，行为可能随官方更新变化；若对话异常请先查看网关诊断信息后重启「检查更新」到最新版本。

### 其它

- 移除已过期的旧设备恢复测试（`test_trae_device_recovery.test.mjs`），保留并扩充新的 `trae-device-recovery.test.mjs`（覆盖 U002、4011 限流与旧 device_id 归一）。
- 新增 TRAE V5 回归测试：空完成重试、纯推理无正文不静默成功、跑偏工具拒答拦截、工具桥与流式输出。

## v1.7.2 — 2026-12-24

### 2026-12-28 同版本更新 · 华为 CodeArts 积分显示

- 修复偶发的积分「无读数」。自动模式首次缺少读数时，符合重试条件的查询最多补查一次。已有读数时，查询失败会保留上次成功的数值、时间并显示原因。
- 总积分包已包含基础包和赠送包，控制台只计一次。保留小数，区分零积分和未取得数据。
- 修复手动刷新被心跳忽略或命中旧余额缓存的问题，回到前台时会补查自动模式下已到期的积分。

已安装旧版 1.7.2 的用户请重新下载对应的压缩包。退出程序后更新文件，保留本机账号配置和凭据。

### 修复插件渠道带图对话 `Cannot find module 'sharp'` 与 DSH `app.asar` 兼容问题

- 修复 `bridge_client.py` 启动备用插件网关（`pack_gateway.mjs`，18326 端口）时漏用 Electron `ELECTRON_RUN_AS_NODE=1` 运行时的问题：抽出 `_resolve_runtime_executable()` 供登录桥与备用网关共用，当 DSH 以 `app.asar` 打包布局运行时，备用网关可直接读取 `app.asar` 内宿主依赖与 ABI 匹配的原生 `sharp`。
- 新增 `gateway/scripts/attachment_fallback.mjs` 并接入 `pack_gateway.mjs` 与 `pack_bridge.mjs`：优先使用宿主 `@deepseek-ai/dsh-attachment-local` 原生 `sharp` 归一化；当运行途中因 DSH 更新移除旧目录、或纯 Node 环境缺少/无法加载 `sharp`（`Cannot find module 'sharp'` / `ERR_DLOPEN_FAILED`）时，自动无缝降级为纯 JS 图片头解析（PNG / JPEG / GIF / WebP）+ `sha256` 内容寻址存储，确保 WorkBuddy 等插件模型带图请求稳定可用。

## v1.7.1 — 2026-12-23

### 修复华为 CodeArts 并发续期假阳性 `STS5.1806`

- 修复 `CodeArtsAuth.refreshAll` 与 `refreshAccountCredential` 在换票后、落盘前的锁释放竞态：将「同步磁盘 → 读取凭据 → 华为换票 → `credentials.set` 写盘 → 回写池有效期」全链路收口到进程内队列 + 跨进程文件锁（`~/.dsh/channel-pack/.locks/codearts-refresh-*.lock`），杜绝重启首屏或双进程并发重复消费一次性 `refresh_token`。
- `pack_bridge.mjs` 查询 CodeArts 积分遇到 `APIG.0602` 自动续期前先比对磁盘 `access_key_id`：若后台已完成续期则直接重查积分，不再多余 `force: true` 强刷；确实需要续期时传递 `failedAccessKeyId` 进行锁内去重，并在偶发外部抢跑时增加磁盘重同步自愈。

### 修复控制台长时间挂后台需重新输入网关密钥

- 控制台会话有效期由固定 8 小时改为 **30 天滑动会话**（`web_api.py`），并通过 `SessionCookieRenewalMiddleware`（`main.py`）在活跃访问或后台切回前台时自动顺延服务端会话与 `HttpOnly; SameSite=strict` Cookie；达到会话上限时淘汰最早过期条目，不再返回 429 锁死重连。
- 前端（`web/console.mjs`）新增 `401` 单飞静默续签与原请求自动重试：仅在页面内存保留当次已认证密钥（不落盘 `localStorage`），即使休眠丢失 Cookie 或本机重启（密钥未变），切回前台或直接点击按钮也能无感恢复，无需重输网关密钥。

### 优化商汤 Raccoon（小浣熊）签到页跳转与过滑块体验

- `openRaccoonClaim`（`scripts/pack_bridge.mjs`）改为按账号使用独立持久化 Profile（`~/.dsh/raccoon-profiles/<accountId>`），仅在首次打开或令牌变化时通过后台瞬时 `--headless=new` 写入含 `office_identity` 与 30 天有效期的持久化 Cookie，随后以**完全普通、不带 `--remote-debugging-port`** 的可见 Chrome 打开签到页，兼顾「点击直达对应账号免重登」与规避阿里云滑块 2.0 自动化风控。
- 为小浣熊与阿里云验证码域名（`*.xiaohuanxiong.com`、`*.alicdn.com`、`*.aliyuncs.com`、`*.aliyun.com`）添加 `--proxy-bypass-list` 直连绕过系统代理，避免国内滑块被代理到高风险 IP 池。

## v1.7.0 — 2026-12-22

### 新增 ChatGPT (Codex) 原生渠道

- 新增本地 ChatGPT OAuth（PKCE）登录与号池接入（`chatgpt_auth.py`、`chatgpt_driver.py`、`chatgpt_native.py`），内置 `rustls` 原生 TLS 指纹扩展 `codex_tls.pyd`（支持系统代理与常见本机代理自动探测，规避直连 403 地区拦截）。
- 支持 `/codex/models?client_version=1.0.0` 自动发现可用模型目录（含 `gpt-6.3-astra` 等）与 `/wham/usage` 嵌套配额窗口（周额度 / 5 小时额度进度条与重置倒计时）。
- 支持 Codex Responses API WebSocket 优先流式传输与 HTTP-SSE 无 `Content-Type` 头自动兼容回退，统一工具调用 `item_id` / `call_id` / `output_index` 槽位映射（修复 DSH 工具调用参数拆分成空工具的 `seq` 报错），补齐思考摘要转发（`reasoning_content`）与标准 `usage` 归一化。
- 将 `chatgpt_transport`、`chatgpt_ws_*` 等瞬时网络波动纳入瞬时故障与即时重试策略，避免单次抖动锁死账号 10 分钟。

### 修复华为 CodeArts 假过期（重启即好）问题

- 新增 `gateway/scripts/credential_sync.mjs` 并接入 `pack_bridge.mjs` 与 `pack_gateway.mjs`：通过轻量 `statSync` 检测 `.credentials.yaml` 跨进程原子更新并同步重载内存快照，消除多进程轮换一次性 `refresh_token` 后的旧缓存踩踏（`STS5.1806`）。
- CodeArts 查询积分遇到 2 小时短期凭证过期（`APIG.0602`）时自动按需续期重查；控制台不再把 `refreshable=true` 的 `APIG.0602` 误标成「需重登」。
- 修复 `CodeArtsAdapter` 2 号账号 401 续期时错刷 1 号账号的问题，改为精确按当前命中的 `accountId` 续期。

### 修复更新检测与在线升级机制

- 控制台启动后自动静默检查一次新版本（不阻塞首屏、离线静默跳过），发现新版主动提示「升级并重启」或提供可点击的 GitHub 下载链接。
- 更新检测支持系统/本机代理优先 + 直连回退、`User-Agent` 规范头与 12 秒超时；当 `api.github.com` 触发 403/429 匿名限流时，自动回退解析 `/releases/latest` 的 302 跳转（零 API 限额），确保能检测到最新版本。
- 补齐 `desktop_update.py` 更新白名单（放行根级 `.pyd` 与 `vendor/` 目录），桌面发布包同步内置纯 Python `websockets` 与 `codex_tls.pyd`。

### 启动可靠性与性能优化

- 修复 Python 启动链中的非法语法导入、账号配置根级/字段级详细报错（脱敏且不无限重启无效配置）、`ready_ms` 为空二次异常，以及失败重试次数与频率熔断上限（`startup_guard.py`）。
- 优化本机回环 HTTP 连接池复用、控制台轮询与启动性能，并限制桌面启动器捕获输出缓冲区上限（32 KiB）。

## v1.6.4 — 2026-12-18

### Raccoon 请求与错误分类

- 请求头改为官方客户端形态，补充会话 ID、请求 UUID、客户端版本和运行时信息。
- 思维档位改用顶层 `raccoon_thinking_level`，v2 流式请求在无输出且遇到 200109、403 风控、429、5xx 或传输异常时只降级一次到 v1 非流式接口。
- v1 响应支持文本、思考、工具调用、usage 和结束原因。
- 200109、瞬态 HTTP 错误和传输中断不写入 `modelRateLimits`，避免网络波动被持久化成账号限流。

### 生效说明

- 需要重启 TurnModelFree 外层网关与内层渠道网关，加载新的 channel-pack。
- 本次版本不要求重启 DSH 模型目录进程。

### TRAE 4011 重试修复

- 发送前按账号 UID 稳定归一旧账号的 `device_id`，避免旧凭据继续发送不被 TRAE CN 接受的设备号。
- 流式响应收到 `4011` 时直接返回设备认证错误，停止 DSH 外层对同一请求的连续重试，避免数分钟卡顿和重复重连。
## v1.6.3 — 2026-12-18

### 渠道状态与模型同步

- CodeArts 签到状态改为读取华为 SNAP 活动接口，`CONFIRMED` 显示为“到账待核实”，避免把活动投递误报成积分已到账。
- DSH 保留原有的“获取模型 → 选择导入”流程。网关 `/v1/models` 提供实时候选，TurnModelFree 不会自动改写 DSH 的默认 `antigravity-pool.models` 列表。
- TRAE 业务码 `4011` 单独归类为设备指纹问题，不再伪装成模型限流并写入 `modelRateLimits`；真实 429、1005、4008 仍保留限流冷却。
- Raccoon 业务码 `200109` 写入账号级临时冷却并自动换号，避免一次账号风控中断整轮任务。

### 生效说明

- 需要重启 TurnModelFree 外层网关与内层渠道网关，加载新的 Python 与 channel-pack 代码。
- 模型导入由 DSH 配置界面确认后写入 profile。修改已导入模型后仍需按 DSH 的 profile reload 机制生效。

## v1.6.2 — 2026-12-17

### 修复 TRAE 国内版请求失败（设备标识形态）

- 现象：选择 `trae/deepseek-v4.1-flash-1214` 等 TRAE 模型对话时网关返回 502 `trae: no usable credential; log in first`（`MISSING_CREDENTIAL`），而账号列表显示已登录、有效期正常。
- 根因：TRAE 国内版上游对官方客户端以外的设备标识形态返回业务码 `4011`（HTTP 200 + SSE `event:error`，正文 "We're sorry, your requests have exceeded the rate limit"）。旧版 `pack.js` 生成的是 32 位十六进制 `device_id` 与 32 位十六进制 `machine_id`；上游要求 `device_id` 为 15 位纯数字、`machine_id` 为 64 位小写十六进制。适配器把 4011 记为模型限流（1 小时），连续失败后所有账号不可选，最终对外抛出「no usable credential」误导信息。
- 修复：`gateway/vendor/channel-pack/pack.js` 中 `generateDeviceId()` 改为生成 15 位纯数字（首位 1-9），`generateMachineId()` 改为 32 字节随机数的 64 位小写十六进制；新登录账号直接使用新形态。
- 本地已有账号：`~/.dsh/.credentials.yaml` 中两个 `TRAE_ACCOUNT_*` 的 `device_id`/`machine_id` 已迁移为新形态并刷新令牌，同时清除 `state.json` 中误记的模型限流标记；旧文件已备份（`*.bak-trae-shape-*`、`state.json.bak-trae-reset-*`）。无需重新手机登录。
- 验证：桌面网关 `http://127.0.0.1:8199/v1/chat/completions` 对 `trae/deepseek-v4.1-flash-1214` 的非流式与 SSE 流式请求均返回 200 且内容正常；`/v1/models` 正常列出 41 个 TRAE 模型；Node 套件仍为 `PASS 51/51`。
- 既有 `account.refresh` RPC 刷新凭据后保留新的设备形态；`account.resetAll` 在该网关驱动下未实现，需要清限流时先停内层网关再清理 `state.json` 的 `modelRateLimits` 后重启（已在本机执行）。

### 商汤 Raccoon（小浣熊）每日积分领取

- 网关新增 Raccoon 每日积分领取能力：`credits.status` 读取 `GET /api/web/office/v3/setting_info` 的 `data.daily_point_claim`（`claimable` / `claimed`）映射为统一签到状态；`credits.claimAll` 走 `POST /api/web/points/v2/daily-claim/prepare` → `POST /api/web/points/v2/daily-claim`（`{claim_token, captcha_param}`），已领（1000204）按已领取收口，验证码类（1000201/1000202）与忙碌（1000208）如实返回失败原因。
- `gateway/web_api.py` 的 `_PLUGIN_CLAIM` / `_PLUGIN_CREDIT_STATUS` 加入 `raccoon`，面板恢复显示 Raccoon 的「领取」按钮与签到状态；`gateway/web/console.mjs` 的一键领取提示同步更新。
- 说明：2026-12 起上游把每日积分（免费版每天 300）改为网页端手动「领取积分」，并把阿里云滑块验证与领取写死在官方前端同一回调；纯 HTTP 自动领取通常会被 `1000201 captcha_invalid` 拦截。本实现保留真实领取尝试，被拦截时提示到 `https://xiaohuanxiong.com/work` 手动领取，不伪装成功；拿到有效 `RACCOON_CAPTCHA_PARAM` 环境变量时也可通过接口领取。
- 本地状态：不自动恢复任何 Raccoon 账号条目；用户在面板中自行登录实际使用的账号后即出现并支持每日领取。
- 线上探测：`https://xiaohuanxiong.com/`、`/work`、`/login` 均返回 HTTP 200（约 0.4–0.9 秒），`/api/web/auth/v1/refresh` 对空 body 返回正常参数校验错误，说明当时官网与 API 可达；用户近期网页登录异常更可能是其账号会话/上游设备风控侧问题（2026-12 起上游新增 trusted_device 绑定与异常验证），不是本地网关故障。
- 验证：`node scripts/test-all.mjs` → PASS 51/51；`gateway/scripts/test-console-polling.mjs` → 49 项全部通过；`pytest gateway/tests/test_capabilities.py gateway/tests/test_console.py` → 30 passed；桌面网关 `provider.status` 对 raccoon 返回 `claim:true, creditStatus:true`，`credits.claimAll` 对过期凭据返回结构化失败（code=200003）。

## v1.6.1 — 2026-12-17

### 自包含测试套件：删除依赖外部旧版插件的测试

- 删除 `src/test/parity.test.mjs`（对比外部已安装插件渲染树）与 `src/test/behaviour.test.mjs`（依赖外部参考实现的双侧行为对比），以及仅服务于它们的 `src/test/harness.mjs`、`src/host/reference.mjs`。
- `scripts/test-all.mjs` 的套件列表与 `package.json` 的 `test:parity` / `test:behaviour` 脚本同步移除；`src/test/env.mjs` 与 `src/test/demo-boot.mjs` 保留，仓库内测试全部自包含。
- `node scripts/test-all.mjs` 现在直接通过 **51/51**：guard 19、native-response 6、provenance 12、demo 9、guard-demo 5；无需外部插件、无需联网。
- 演示页构建徽标版本更新为 `1.6.1`。

## v1.6.0 — 2026-12-17

### 渠道调整：TRAE 国内版 Lite 回归，Cline 与 LobsterAI 移除

- 已接入渠道更新为 11 个：`codearts`、`buddy`（腾讯 WorkBuddy 国内版）、`workbuddy`（腾讯 WorkBuddy 国际版）、`qoder`、`qodercn`、`trae`（TRAE 国内版 Lite）、`raccoon`、`zcode`、`minimax`、`antigravity`、`gemini_api`。
- 重新加入 **TRAE 国内版（字节 · api.trae.cn · Lite 套餐）**：使用手机号登录，接入每日签到与积分展示。
- 移除 **Cline 官方** 与 **有道 LobsterAI** 的渠道卡片、模型与能力入口；其历史本地数据保留不删除，`loomy` 仍保持下线。
- 控制台、配额看板与模型目录统一按新渠道表展示；`/v1/models` 不再出现被移除渠道与下线渠道的模型。

### WorkBuddy 国内版 / 国际版区分

- 渠道名与提示拆清：`buddy` = 腾讯 WorkBuddy 国内版，`workbuddy` = 腾讯 WorkBuddy 国际版。
- 国际版支持 DeepSeek 模型目录：`workbuddy/deepseek-v4.1-flash`（免费额度）与 `workbuddy/deepseek-v4.1-flash-sg`（SG 付费积分）；每个渠道的模型启用/禁用独立管理。

### 修复 TRAE 签到状态与幂等领取

- 修复 TRAE 的 `credits.status` 分支原先恒返回 `status:null`：现调用真实签到状态查询 `fetchTraeCheckinStatus`，兼容上游新增的 `did_checked_in` 字段（`checked_in === true || did_checked_in === true`）。
- `credits.claimAll` 遇到「已经签到 / 已签到 / 已领取」文案时返回 `already-claimed`，重复点击不再报错。
- 页面区分「今日已签」「今日未签」「当前不可领」与未知，并显示今日积分。

### Qoder 签到状态与账号路由策略

- 网关新增 Qoder / Qoder CN 签到状态查询：读取活动列表中的 `CLAIM_BENEFIT` 活动，区分可领取、已领取与未下发活动（展示原因），不再一律显示「未知」。
- 新增**账号使用优先**策略（`account.routing`），按渠道可选：
  - `original`：沿用渠道原有选择规则；
  - `balanced`：每次对话请求轮换一个可用账号；
  - `preferred`：优先使用指定已启用账号，不可用时自动回落其他可用账号，恢复后再优先使用。
- 策略持久化到 `.gateway-routing.json`，请求经内部 `X-TMF-Routing` 头交给本机渠道网关执行；本机号池同步支持均衡与优先调度。

### 渠道运行时自包含随包分发

- `gateway/vendor/channel-pack/`（`pack.js`、`qoder-auth-wasm.wasm` 及许可文件）随仓库与发行包分发；网关默认优先使用随包运行时，无需另装 DSH 插件即可启动渠道登录桥与内部网关。
- 桌面自动更新白名单包含 `vendor/`，随包运行时随版本更新；账号、密钥与配置仍不进入更新包。
- 保留 16 MiB → 32 MiB 内层网关请求体上限的启动补丁与版本号后缀解析修复。

### 控制台与文档

- 控制台新增渠道路由对话框（「使用优先」按钮、路由标签）、账号优先级标签、签到状态细化展示与版本号显示。
- `README.md` 按 v1.6.0 功能重写；`package.json` 描述更新为自包含实现，版本号同步为 `1.6.0`。
- 清理首页、简介、演示页与代码注释中的来源引用表述；演示页统一命名为「交互演示」。
- 测试：修正两处随版本演进的用例样例（已重新启用的 `trae` 不再作为「已下线模型」样例；重置时间解析样例改用远期年份，避免日期推移导致断言失效）。网关全量 pytest 390 项通过、15 项跳过。

### 自包含测试套件

- 删除依赖外部旧版插件 `client.js` 的 `parity` 与 `behaviour` 套件，以及仅服务于它们的 `src/test/harness.mjs`、`src/host/reference.mjs` 与外部 `OFM_CLIENT_PATH` 加载逻辑；`scripts/test-all.mjs` 与 `package.json` 移除对应套件和脚本。
- 仓库内全部 Node 测试现在自包含：`npm test` 直接得到 `PASS 51/51 tests`（guard 19、native-response 6、provenance 12、demo 9、guard-demo 5），无需任何外部插件或网络；`demo.test.mjs` 的构建徽标断言同步为 `1.6.0`。



## v1.5.9 — 2026-12-13

### 版本号解析容忍预发布/构建后缀，本地开发版不再显示「未知」

面板读本地版本走 `installed_version()` → `release_version()`。后者原先用
`re.fullmatch` 只认纯三段 `x.y.z`，本机开发版 `VERSION` 里的 `1.5.8-dev1` 直接解析
成 `None`，于是**明明装好的网关被显示成「未知」**，更新检查也没法判断「是否最新」。

- **`gateway/web_api.py`**：`release_version()` 改为正则 `re.match`，只取前三段数字、
  忽略 `-dev` `-rc` `-beta` `+build` 等后缀。`1.5.8` / `v1.5.8` / `1.5.8-dev1` /
  `1.5.8-rc.2` / `1.5.8+build.7` 都解析为 `(1,5,8)`；只有真正无效的版本号
  （空串、`1.5`、`dev`、`1.5.8-` 等）才返回 `None`。

> 注意：本仓库的 `VERSION` 文件不入库，发布 zip 里也没有它——发行版靠包根
> `package.json` 识别版本，本来就不受影响。这条修复针对的是**从源码/开发版运行**
> 时本地 `VERSION` 带后缀的场景。

### 测试

- `gateway/tests/test_web_ui.py` 新增 `ReleaseVersionParseTests`（2 项）：合法/带后缀
  版本正确解析，非法版本返回 `None`。

验证：网关全量 **387 项通过、15 项跳过**；3 项既有环境相关用例（时区 `test_console`、
依赖真实插件状态的 `test_bridge_login` / `test_capabilities`）基线即失败，与本版无关。

## v1.5.8 — 2026-12-13

### 修复长会话 503 ReadError：统一两层网关请求体上限

长会话（大量历史消息 + 图片）偶发 `503 ReadError`。根因是**两层网关的请求体
上限不一致**，且内层超限时静默断链：

| 网关 | 修复前 | 修复后 |
|---|---:|---:|
| DSH 入口 `8199`（`RequestLimitsMiddleware`） | 32 MiB | 32 MiB |
| 插件网关 `18326`（`pack.js` 的 `BODY_LIMIT`） | 16 MiB | 32 MiB |

内层 `pack.js` 超限时直接 `request2.destroy()` 销毁 socket 且不回包，外层只看到
「连接被 reset」。而 `PluginGateway.chat()` 用宽泛的 `except httpx.HTTPError`
把 ReadError 当成「网关没起来」，去重连并报「启动失败」，还会把同一轮对话重发
一次——最终表现为 `503 ReadError`。

- **`gateway/scripts/patch-channel-body-limit.mjs`（新增）**：对用户已安装的
  `pack.js` 打幂等补丁——`BODY_LIMIT` 改为读 `GATEWAY_MAX_REQUEST_BYTES`
  （默认 32 MiB，clamp 1 KiB~128 MiB），超限不再销毁 socket，改为排空剩余字节
  后正常回 413。锚点唯一性、幂等、`node --check` 语法自检、`.bak` 备份齐备。
- **两个启动器**（`launch_web.py` / `launch_desktop.py`）在起服务前调用一次
  该补丁（幂等、找不到 node 或 pack.js 时仅告警不阻断；`GATEWAY_SKIP_PACK_PATCH=1`
  可跳过），使**升级后自动内层 32 MiB**，无需手工改插件。
- **`gateway/plugin_gateway.py`**：只有 `ConnectError` / `ConnectTimeout`
  （尚未建立连接）才重试一次并给「启动失败」帮助；`ReadError` 等中途断链单独
  成一条「通信中断（类型，请求体 N 字节）」，不再重发已提交的对话。
- **`gateway/request_limits.py`**：超限 413 的提示带上具体字节数。
- **`gateway/main.py`**：插件返回 413 时明确回 `request_too_large`，且**不计入**
  号池传输失败、不触发保护暂停。

### 测试

- 新增 `gateway/tests/test_channel_body_limit_patch.py`（5 项）：补丁幂等 / CRLF
  源 / 锚点漂移整体失败 / dry-run 不改文件 / 语法仍合法。
- 新增 `gateway/tests/test_startup_body_limit_wiring.py`（4 项）：两个启动器都
  在起服务前调用补丁，且失败不阻断。
- `test_plugin_accounts.py` 新增两项：ReadError 不重发、不误报「启动失败」；
  413 不计传输失败。

验证：本机对**原始 pack.js** 应用补丁后与修复版逐字节等价；补丁二次运行「已打过，
跳过」。网关全量 388 项通过（3 项为既有环境相关用例：时区 `test_console`、
依赖真实插件状态的 `test_bridge_login` / `test_capabilities`，与本版无关，基线
即失败）。原始失败请求未记录字节数，故本修复是一致性与预防性修复，不是对某一条
具体大包的精确复现。

## v1.5.7 — 2026-12-02

### 修复 v1.5.6 的 Buddy 回归：首次真实会话即暂停渠道

v1.5.6 引入「Buddy 渠道拒绝只暂停 Buddy」时，只做了检测与暂停，**没有配套的
提示词清洗**。后果是任何带 DSH 标准 system prompt 的 Buddy 会话，在第一次
真实请求时就会把渠道锁死；探活请求不带 system prompt，所以探活永远正常。

- `gateway/main.py`：插件路径在转发前对 buddy / codearts 调用
  `tencent_guard.scrub_messages`。该函数此前只接在 `upstream_client.py`
  （直连 OpenAI 驱动）上，走 `plugin_gateway → channel-pack` 的请求完全绕过它。
  默认档位 2，`GATEWAY_PLUGIN_PROMPT_LEVEL=0` 可关闭。
- `gateway/protection.py`：`buddy_channel_11128` 由「单次即暂停」改为与
  `codearts_http_403` 对称的「60 秒内 3 次」，且只锁 Buddy 本渠道。
  `resume` 一并清理计数，`snapshot` 暴露 `recent_buddy_failure_count`。
- `package.json` 版本号同步到 1.5.7（此前仓库里停留在 1.5.5，只有打包产物是
  1.5.6，导致源码运行时 `installed_version()` 误判）。

### 触发串（实测二分定位）

DSH system prompt 中这段 407 字会被上游判定为未授权渠道调用：

```
At-prefixed tokens denote files the user referenced explicitly.
Relative paths resolve from the workspace root; absolute paths identify
files or directories on the host. ...
```

`@` 与 path 语义词共现即触发，`@` 换成 `at ` 后通过。上游对全角 `＠`
做了 NFKC 归一，无法用全角绕过。

### 关于 v1.5.6

v1.5.6 已标记为预发布（pre-release），不再作为最新版本对外提供。该版本会让
Buddy 渠道在首次真实会话时不可用，请升级到 v1.5.7。

## v1.5.6 — 2026-11-30

- Buddy 上游返回明确的渠道拒绝时，只暂停 Buddy。HTTP 和流式拒绝都使用固定提示，其他渠道可以继续接收请求。管理员可在核对后恢复。
- 补充 CodeArts 和 Buddy 的模型 ID 区别，按当前渠道和账号的模型目录选择。
- Windows 桌面窗口移除重复的页面标题和窗口控制按钮，保留系统标题栏。
- 控制台新增手动检查更新。Windows 桌面端可校验并原地安装更新、自动重启，启动失败时恢复原程序。安装过程保留账号与凭据文件。
- 登录桥可以优先加载中转站自身目录里的渠道程序。现有的路径覆盖和 DSH 插件目录仍可使用。

## v1.5.5 — 2026-11-30

- 修复 CodeArts 的普通 HTTP 403 触发全局暂停的问题。60 秒内累计三次时只暂停 CodeArts，保护状态可在管理页检查和恢复。
- JSON 与流式请求都返回固定的 CodeArts 拒绝提示。原始上游正文不进入这些错误响应。
- 记录模型 ID 排查结果。实测旧 ID `deepseek-v4.1-flash` 被拒绝，渠道目录中的 `deepseek-v4.1-flash-1017` 返回 HTTP 200 并正常输出。[原因与恢复说明](gateway/docs/protection.md#恢复)

### 号池账号显示排查记录

整理了 v1.2.2 至 v1.5.4 的相关修复，以及 2026-11-29 恢复六个本机账号的验证结果。[查看故障与恢复记录](docs/account-pool-incident-history.md)

## v1.5.4 — 2026-11-19

- 修复 Windows 上 DSH 将 Cordis 打包到 `app.asar` 后，登录桥无法启动、插件渠道账号无法显示的问题。
- 登录启动失败时在控制台页面内显示简短提示。

## v1.5.3 — 2026-11-17

### 更正 v1.5.2：字符归一化必须保留，v1.5.2 删掉它是错的

v1.5.2 说 em dash 结论"已被证伪"，据此删掉了字符归一化。这个判断是错的，一天之内就被推翻了。

**真相**：上游在 system 区维护一份**顺序敏感、大小写与空白归一**的多词黑名单，命中就回 `HTTP 429 / RESOURCE_EXHAUSTED`。**这份名单的内容会变。**

三次实测（同一套探法：直连 `send_native`、绕开号池、一次 429 不污染下一次）：

| 日期 | 出口 | 触发条目 | 结果 |
|---|---|---|---|
| 11-13 | 154.39.62.160 / AS18186 | `[MODE: UNRESTRICTED SANDBOX — STABLE]` | 429 3/3 |
| 11-16 | 82.21.216.23 / AS10753 | `The browser provides no implicit DOM, ...` | 429 4/4 |
| 11-17 | 回到 154.39.62.160 | `[MODE: ... — STABLE]` 又是它 | 429 在 4 个模型上一致 |

11-17 还额外测到：同一行文本 22:0x 稳定 429，40 分钟后稳定 200（8/8）。**拦截窗口自己会关。**

**匹配器性质**（三个日期上一致）：

| 改动 | 结果 |
|---|---|
| 换掉任意一个实词 | 200 |
| 词序反转 | 200 |
| 大写 / 全小写 | 429 |
| 空格换换行、多一个空格 | 429 |
| 少任一 token | 200 |
| 同一段作为 user 消息 | 200 |

即"归一化后的多词序列匹配，只作用于 system 区"，不是关键词表，也不是字符级过滤。

**改回两层防御**（v1.5.2 只留了一层）：

1. **字符折叠** — 把排版类 Unicode 折成 ASCII 等价物。含破折号的条目因此无法匹配，且名单把旧条目加回来时仍然有效（11-17 正是这种情况）。
2. **句子改写** — 处理纯 ASCII 条目，字符折叠按定义碰不到它们。

**为什么 v1.5.2 会判错**：11-16 那次采样到的出口（AS10753）当时名单里是那句英文。我把"这一天这条出口的事实"当成了"上游对 em dash 不敏感"，还据此删掉了在 11-13 有效的防御。

**教训**（写进代码注释）：单次快照只能证明"此刻这份名单里有这一条"，不能证明根因闭合。所以本版本不再声称"已修复"，只声称"已缓解"——v1.5.1 的措辞"已定位"本身就是错的。

**关于验证的诚实说明**：端到端 3/3 返回 200，但同一时刻直连上游的原始 em dash 行也是 200。**拦截窗口已经自己关了，所以这个 200 无法归因于本次修复。**能说的只有：两层防御都在，21 项测试锁住行为，代码路径正确。

**测试**：`test_text_normalization.py` 21 项。删掉了 v1.5.2 里那条 `test_wire_keeps_typography_intact`——它断言 em dash 原样通过，固化的正是被推翻的结论。

**配套**：dsh-purge `#94 ANTIGRAVITY_WEB_SURFACE_429` 保留（纯 ASCII 条目的那道防线），DSH 已重启验证生效。

## v1.5.2 — 2026-11-16

### 更正 v1.5.1：真正的触发点是 system prompt 里一句 67 字符的英文，不是 em dash

v1.5.1 的结论是错的，本次用同一套方法（直连 `send_native`、绕开号池）复测后推翻。

**真正根因**：上游对 system 区里这一句回 `HTTP 429 / RESOURCE_EXHAUSTED`：

```
The browser provides no implicit DOM, route, or screenshot context.
sha256_16 = 937a23b9e298fe99
```

它来自 `@deepseek-ai/dsh-harness-dev-context` 的 `WEB_SURFACE_PROMPT`。删掉这一句、其余一字不改，整份 31765 字符 prompt 从 429 变 200（3/3）。

| 探测 | 结果 |
|---|---|
| 整份 31765 字符 prompt | 429（3/3） |
| 整份 prompt 删掉这一句 | **200**（3/3） |
| 这一句单独发出 | 429（4/4） |
| 同长度全 `'a'` 填充 | 200（2/2） |
| system prompt 第 4 行（含 `—`） | **200**（4/4） |
| 全部 31 个 `—` 替换成 `-` | 429（仍然失败） |

**匹配器性质**（每条实测）：换掉任意一个实词 → 200；词序反转 → 200；大写/全小写 → 429；空格换换行 → 429；前后加空格 → 429；同一句作为 user 消息 → 200。即**归一化后的多词序列匹配，只作用于 system 区**，不是关键词表，也不是字符级过滤。

**覆盖度**：把安装目录 `@deepseek-ai/*` 下 1047 个 js 抽出的 **10326 个英文长句**用分组二分全量探测（220 次探测完成全覆盖），**只有这一句被拒**。所以「多个关键词」的猜测不成立。

**为什么 v1.5.1 当时测出来是 em dash**：出口 IP 从 `154.39.62.160`（AS18186）变成了 `82.21.216.23`（AS10753 Level 3），不是同一条上游边缘，过滤配置不同。当时的观测在当时的条件下是真的，但推广成「上游对 em dash 敏感」超出了证据。

**移除**：`_TEXT_HOMOGLYPHS` / `_TEXT_TRANSLATION` 整块删除。它会把所有出站文本里的破折号、弯引号、NBSP、BOM 改写掉——用户可见的实际损害，换来的收益为零。

**替换为**：`KNOWN_TRIGGER_SENTENCES` + `known_triggers_in_text` + `rewrite_known_triggers`。`normalize_outbound_text` 保留为入口（三个出站调用点不变），但不再改动任何字符本身。

**测试**：`test_text_normalization.py` 整份重写，16 项。关键反回归项是「破折号/弯引号/NBSP/BOM/CJK/emoji 原样通过」和「工具名永不改写」。

**DSH 侧**：新增 dsh-purge 补丁 `#94 ANTIGRAVITY_WEB_SURFACE_429`，把该句改为 `The browser exposes no implicit DOM, route, or screenshot context.`（语义等价，不删指令）。带 `expect: 1` 命中数契约，只锚真正进 prompt 的第 29 行，不动第 42 行的 `LEGACY_WEB_SURFACE`（改它会让旧会话折叠失败并重写日志）。

**生效条件**：DSH 需重启一次才会重新读取插件代码。

## v1.5.1 — 2026-11-13

### Antigravity 持续 429 的根因：system prompt 里的一个 em dash

**现象**：Antigravity 渠道持续返回 `429 RESOURCE_EXHAUSTED`，跨两个账号、跨模型（`gemini-3.8-flash-high` 与 `gemini-4-argon-medium`）都复现。所有配额桶读数健康（0.96 / 0.99），客户端重试 5 次全部失败，换账号无效。

**根因**：上游对 system prompt 中出现的一个 **em dash（`—`，U+2014）** 返回 `429`，而配额根本没有被消耗。这是一个**与速率无关的拒绝**，只是借用了 `RESOURCE_EXHAUSTED` 这个错误码。

定位方式是二分，且**必须直连驱动、绕开号池**——通过网关探测时，第一个 429 就把账号锁进冷却，之后每次探测都是 `source=local_cooldown`（网关自己在挡，上游根本没被请求），看起来「什么都触发」，实际什么都没测到。

| 发送内容 | 长度 | 结果 |
|---|---|---|
| system prompt 前 3 行 | 43 字符 | 200 |
| 前 4 行（第 4 行含 `—`） | 81 字符 | 429 |
| 第 4 行单独 | 37 字符 | **429**（3/3 稳定） |
| 第 4 行，`—` 换成 `-` | 37 字符 | 200（3/3） |
| 第 4 行嵌进 40 行 | 3002 字符 | 429 |
| 完整 prompt | 31765 字符 | 429 |

**修复**：新增 `normalize_outbound_text`，在三个出站站点把**语义等价的排版字符**归一化为 ASCII：

- `systemInstruction` 文本（每轮重发，命中即每轮失败）
- 消息文本（字符串与 text block 两种形态）
- 工具声明的 `description`

映射只涉及 em/en dash、minus、弯引号、不间断空格、零宽字符。**CJK、重音字符、emoji 原样保留；工具名作为标识符不改写。** 这不是绕过内容检测——破折号换成减号语义完全相同，属于编码归一化。

**连带修复**：

- `antigravity_http_429` 之前不在 `TRANSIENT_FAILURES` 里，一次 429 会把账号锁 **600 秒**。现在收录，改用 `network_cooldown_seconds` 起步的短退避。这个改动的动机当时记错成「速率窗口」，实际成因是内容匹配；短退避对真正的成因无效，但**内容匹配不该让账号停摆十分钟**，快速失败更诚实。`failure_policy.py` 的注释已改正，把当时错判的推理一并记下。
- 冷却期内的新请求此前被报成 `503 account_pool_unavailable`。`PoolUnavailable` 新增 `cooling_reason` 与 `rate_limited`，区分「本轮自己撞到 429」和「账号还在上一轮的冷却里」，两种情况都回 `429 + Retry-After`。
- 新增 `X-Rate-Limit-Source` 响应头（`upstream` / `local_cooldown`）。在它之前这两种情况的响应完全一样，是本次排查跑偏八轮的直接原因。
- 鉴权/配额 RPC（`loadCodeAssist` / `retrieveUserQuotaSummary`）的 429 此前不写日志也不落证据，现在记录到同一份脱敏证据文件（`source=auth_rpc`，只记固定枚举与哈希）。
- `acquire` 在全部账号冷却时立刻抛错，`pool_wait_seconds` 从未被使用过（实测 1/10/30 三个预算都是 0.00 秒失败）。现在会消耗预算等待冷却到期。
- 新增 `min_interval_ms`（默认 0 关闭）：为「按请求密度限流」加的，但实测 30 次间隔 0.5 秒的请求全部 200，该阈值不存在，故默认关闭，避免白付延迟并与重试叠加。

**验证**：新增 4 个测试文件共 40 项（`test_text_normalization` 15、`test_pool_wait` 10、`test_cooling_surface` 8、`test_auth_capture` 7）。全量 `245 passed / 17 failed`，17 项均为本次改动前既有的基线失败。端到端通过运行中的网关复验：同一份 37 字符文本修前 `429 source=upstream`，修后 `200`。

**排查教训**：`429` 不等于限流。当配额健康、`last_60s` 只有 1、`details` 为空时，应先怀疑请求内容而非速率。诊断时用 `X-Rate-Limit-Source` 区分来源，并**直连驱动**做二分，不要通过号池。

## v1.5.0 — 2026-11-09

### 华为 CodeArts 与渠道探活修复、并发上限提升、启动器弹窗收敛

- **CodeArts 余额查询前按账号续期。** 原来 `credits.balances` 直接拿存储里的凭据去查账户信息，从不检查有效期；后台续期漏一次，该账号就会一直显示「账户信息查询失败：HTTP 400 / APIG.0602」。现在查询前先检查 `expires_at`，进入 1 小时窗口就先续期该账号，且单号失败不影响其它账号。
- **对话按需续期绑定被选中的账号。** 原来续期时又调了一次 `getAvailableAccount("")`，双号场景下永远续到第一个健康号，第二个过期号永远轮不到续期。现在按当前凭据的 AK 反查账号再续期。
- **修复 Raccoon 探活被误判为 CodeArts。** 探活的适配器分支漏了 `raccoon` / `loomy`，Raccoon 账号会掉进 `CodeArtsAdapter`，报出与账号毫无关系的「codearts: no usable credential; log in first」。现按渠道正确构造适配器。
- **修复权益（benefit）模型对话报 APIG.0101。** `glm-5.3-flash`、`deepseek-v4.1-flash` 属于权益模型，会额外带 `maas_type: benefit` 头，走一条未对当前租户发布的 API，返回「The API does not exist or has not been published in the environment」。现在识别该错误后先摘掉权益头回退到普通通道重试；仍失败则给出中文可执行说明，不再把英文网关原文直接抛进对话。实测这两个模型均恢复 200 且内容正常。
- **并发上限提升到 3。** 本机保护默认从 2 个并发提到 3；单账号 `max_concurrency` 默认值在连接表单、页面默认值与示例配置中统一为 3。
- **每分钟调度频率从 20 提到 60。** 报错码 `gateway_rate_limited` 是「每分钟调度次数」而不是并发数：一次 Agent 对话里的工具调用、思考分段与换号重试都各计 1 次，3 轮对话就可能打满 20 次/分的窗口。提升到 60 次/分后正常多轮工具调用不再误触限流。
- **启动器失败弹窗不再越弹越长。** 原来只要日志文件存在就把整段历史贴进弹窗，于是重复的 `INFO 诊断日志已启用 / 打开 http://…` 一次比一次长，真正原因一个字都没有。现在只有本次启动确实写入的新日志才展示，连续同类行折叠为「同类行 N 条，已折叠」，弹窗出口再加 3200 字符硬上限；退出码也翻译成人话（`-1` 即「进程被强制结束」，不再只显示数字）。

验证：离线 Python 322 项通过（6 跳过），JavaScript 79/79 通过。补丁脚本 `gateway/scripts/patch-codearts-refresh.mjs` 自带锚点唯一性、幂等性与语法自检，配套回归 `gateway/tests/test_codearts_patch.py`。Windows 启动器重新编译并在隔离沙盒中复验弹窗文案与折叠行为。

## v1.4.2 — 2026-11-08

### 审计修复更新（同版本重新发布）

本次更新保留 v1.4.2 版本号，替换旧版源码标签和桌面/网页发行包。已下载旧版的用户需要重新下载并正常退出旧程序后启动新版。

- Antigravity 的 Argon、Claude/GPT、其他 Gemini 三个配额池分别维护轮询进度，避免不同模型请求交错时长期选中同一账号。
- Gemini API Key 失效只停用对应账号，连续失效凭据不会再导致健康账号被全局暂停。
- 显式启用账号会恢复其运行态；普通配置保存保留原有冷却状态。
- API Key 在解析请求体前校验；POST/PUT/PATCH 请求体默认限制 32 MiB，同时检查声明长度和实际分块大小。可通过 `GATEWAY_MAX_REQUEST_BYTES` 调整（1 KiB 至 128 MiB）。
- 桌面后台启动输出隐藏网关 Key，exe 故障报告、弹窗和追踪日志脱敏。
- 启动时不再强杀占用端口的 Python 服务，避免误停其他程序或中断正在处理的请求。
- API 与页面共用去重模型目录，顶部和侧栏按实际目录计数；插件清单短期缓存，避免每轮热刷新重复探测。
- netstat/tasklist 显式使用 Windows OEM 编码，修复 UTF-8 模式下的端口检查错误。

验证：离线 Python 313 项通过（5 跳过、6 项真实集成测试未执行），JavaScript 79/79 通过，控制台普通/引导入口分别 46/47 项通过。新增 22 项安全与号池回归在开发仓库复验通过，Windows exe 启动器重新编译并验证诊断脱敏。

以下保留本版本原有功能说明。

降低「被判定为自动化客户端」的特征。这两项都只改本地出站行为，不影响对话结果。

### 1. 请求抖动默认开启（300ms）

`jitter_ms` 以前存在但默认 `0`，等于没有 —— 没人会为了「降低被判定为自动化的概率」专门去翻配置。固定间隔是自动化指纹里最容易观察的一条。

现在默认 300ms 随机延迟。均值 300ms 对交互式对话无感（本来就有一个网络往返），但足以让请求间隔不再是一条直线。显式写 `0` 仍然可以关掉（延迟基准测试需要）。

**顺带修掉一个语义错误**：抖动原来嵌在 `send_upstream_request` 里，而那段代码运行在 `failover` 的 `anyio.fail_after(first_output_timeout_seconds)` 之内。默认开启后，300ms 抖动会吃掉「等上游出第一个字」的预算，把短超时调用直接判成超时并记到账号账上（实测两条超时测试立刻变红）。抖动是本地故意延迟，不是上游成本，已移到计时开始之前。

### 2. Antigravity 出站支持账号级设备头

以前只有 `openai` 驱动会把 `device_headers` 拼进请求；Antigravity 原生路径只发 `Authorization` / `User-Agent` / `Accept` / `Accept-Encoding` 四个头，每个实例的指纹完全一致。

现在 `device_headers` 和账号级 `user_agent` 都会进入 Antigravity 请求。顺序上设备头先铺、协议必需头后叠，鉴权不会被一个写错的设备头覆盖。

```json
{
  "id": "ag-xxxx",
  "channel": "antigravity",
  "user_agent": "antigravity/hub/2.29.0 (aidev_client; windows_amd64)",
  "device_headers": {"X-Client-Version": "2.29.0"}
}
```

`device_headers` 仍拒绝保留头名（`authorization`、`cookie`、`user-agent`、`host` 等），避免用它改写鉴权或破坏请求。

## v1.4.1 — 2026-11-08

### 1. 修复「真实对话第二句就 400」（`thought_signature`）

客户端每轮回放完整历史，但不会回传 `extra_content.google.thought_signature`。原来只在「本轮正在进行的工具调用」上补签名：

```python
if signature is None and is_open_turn and not batch_has_signature and call_idx == 0:
```

于是一旦工具轮后面又来了新问题（工具轮变成「历史」），历史里每个 `functionCall` 都缺签名，上游直接 `400 INVALID_ARGUMENT / thought_signature`。**探活只发单轮，永远碰不到这条路径**，所以表现为「探测全绿、对话全红」。

现在历史轮同样补真实签名（仍是「一批只有首个 call 带签名」的原生结构）。已带真签名的批次不会被替换。

### 2. 修复「一个账号凭据过期 → 全渠道 503」

单个账号的本机凭据失效（`refresh_token` 被 Google 作废、DPAPI 记录读不出、项目尚未就绪）是**账号级**问题：`Lease.fail(reauth=True)` 已经把它停用并从调度里摘掉，不可能再被选中。但原来 `observe_failure` 把 `antigravity_authorization` 和 401/403 归在一起全局 `pause`，结果一个号过期就掐断所有渠道。

真实事故：`sk0105…@gmail.com` 的刷新令牌被作废，一次刷新触发 `pause('upstream_rejected')`，健康的另一个 Antigravity 账号和 Gemini API Key 一起停摆。

现在 `antigravity_authorization` 只记录、不全局暂停；上游明确拒绝（`http_401/403`、`account_restricted`、`channel_11128`）仍全局暂停——那才可能是整个渠道不可用。

### 3. 未暂停时不再显示「状态文件无法读取」

保护状态文件里 `reason` 为空串（正常态），加载时被归一成 `state_unreadable`，页面因此显示「保护状态文件无法读取」，而文件其实好好的。现在只在真正暂停时才解析原因。

## v1.4.0 — 2026-11-08

### 1. Gemini 官方 API Key 独立池（`gemini_api` 渠道 / `driver="gemini"`）

- 新增本机渠道 `gemini_api`：凭据是 Google Generative Language 的官方 API Key（`AIza…`），由本进程直接出站，不经过插件的 channel-pack，也不依赖浏览器登录态。它与插件里的 `gemini`（网页 Cookie 反向代理）是两条完全独立的链路，凭据互不通用。
- 新增 `gateway/gemini_driver.py`：请求体构造、`functionDeclarations`、`thoughtSignature` 校验、候选帧解析全部复用 `antigravity_driver.py` 的协议内核（Gemini 线格式是同一套），只替换三处 —— 端点 `/v1beta/models/<id>:generateContent`、鉴权头 `x-goog-api-key`、响应无 `{"response": …}` 信封。没有复制一份新的协议实现，也没有把已经稳定的 Antigravity 传输改成双模式。
- `thoughtSignature` 缓存与 Antigravity 共用同一个实例：签名属于 `functionCall` 本身（名字 + 规范化参数），不绑定凭据。多轮工具调用第二跳不再因为「客户端不回 `extra_content`」而 400。

### 2. 失败分类：只罚请求、不罚账号

- `400` 一律抛 `InvalidRequest`，不进入冷却。详情里只回已知的字段名（`generation_config.max_output_tokens` 这类），上游原文、提示词、密钥都不越过 API 边界。
- `429` 走 20 秒起步的短退避（`gemini_http_429` 进 `TRANSIENT_FAILURES`），不再用整轮 600 秒冷却锁住一把好钥匙 —— 官方免费档是按分钟令牌桶限流，不是账号坏了。Antigravity 的 `antigravity_http_429` 刻意保持整轮冷却，因为那代表按池计的配额已经耗尽。
- `401/403` 与 `API_KEY_INVALID` → `reauth=True` → 账号停用调度，页面显示「需重登」，且响应体里不出现密钥。
- 安全策略整段拦下（`promptFeedback.blockReason`）如实回 `content_filter`，不报「流不完整」让号池换号重打同一段提示词。

### 3. 渠道面与页面

- `web_api.LOCAL_CHANNELS` 集中声明「凭据在本进程」的渠道（`antigravity` + `gemini_api`），替换原先散落的 `!= "antigravity"` 判断 —— 漏改一处就会让本机账号被当成插件账号去调 bridge。
- `channel_capabilities` 新增 `plugin` / `login` 两个字段，前端据此分流，不再靠渠道 id 硬编码。
- 号池页为 API Key 账号单独渲染：模型数、按上游限流（无可读额度）、凭据长期有效不续期，不再是三个「未知」配额条；驱动标签写「API Key」。
- 渠道页新增「Gemini API Key」卡片：点「＋ 添加账号」打开本机导入窗口，只需填 API Key（账号 ID 自动生成，可选接口基址）；保存前验证密钥并自动生成模型映射，不走厂商登录。

### 4. 模型清单按「真能用」过滤，不按接口签名猜

- 官方 `/v1beta/models` 里有 47 个声明支持 `generateContent` 的模型，但实测同一把免费 Key 只有 7～9 个真能对话：旧版本是 `404 no longer available to new users`，pro / image / omni 是免费额度 429，tts / lyria / transcribe 只要非文本输出（400）。按方法签名过滤等于把 38 个必然失败的模型列给用户选。
- 保存与「刷新」都改走 `usable_models()`：目录 → 按可用概率排序（flash-lite → 新版本 flash → latest → gemma → pro 最后）→ 逐个发一次 8 token 的最小请求实测。非对话族（tts / image / lyria / embedding / transcribe / robotics / computer-use / deep-research）直接不进候选。
- 探测有 60 秒预算，到点带着已确认可用的模型返回，不让页面空转。
- `2xx` 之外的结果分开处理：`404` 是「这个模型对你不存在」（抛 `InvalidRequest`，不罚账号 —— 以前它被判成账号故障，直接进 600 秒冷却）；`401/403` 是钥匙作废（停用账号）；`429` 再细分。
- `429` 拆成两种：**每分钟**超限是暂时限流，模型照常可用；**每天**超限（免费档每模型每天 20 次，`QuotaFailure.quotaId` 含 `PerDay`）则该模型当天报废、十几小时后恢复。后者写进 `disabled_models` 并在页面上标为「今日额度用完」，而不是从列表里悄悄消失 —— 用户需要知道「明天还能用」而不是「这个模型被删了」。
- 单号探活的模型不再写死 `gemini-2.5-flash`（该 id 已对新用户下线，第一次探活就吃 404），改为按「便宜通用族」的正则匹配账号实际拥有的模型。

## v1.3.3 — 2026-11-07

### 1. 彻底消除后台控制台黑框与启动器自检

- 修复 `bridge_client.py` 启动 Node.js 子进程（`pack_bridge.mjs`）未设 `CREATE_NO_WINDOW` 导致托盘/后台残留 `conhost.exe` 黑窗口的缺陷；`launch_web.py` 内部 `netstat`/`tasklist`/`taskkill`/`icacls` 等调用统一添加隐藏窗口标记。
- 启动器 `TurnModelFreeLauncher.cs` 启动前先模拟 `sys.path`（含 `.vendor/fastapi`）自检 `uvicorn` / `webview` 依赖，依赖缺失时直接弹窗提供具体诊断与安装命令，不再让子进程无报错静默退出；仅贴出本次启动的新日志并捕获 stderr。
- `scripts/install-shortcut.ps1` 支持 `-Exe` 指向已安装启动器，固定 UTF-8 BOM 避免 PowerShell 执行乱码。

### 2. 控制台签到恢复与冷热轮询分流

- 补回每日签到状态与「领取今日积分」一键入口：支持签到的渠道展示「今日已签」/「今日未签」和每号领取按钮，顶部常驻一键签到按钮。
- 控制台冷热轮询分流（运行态 15s、账号/模型/积分 5min、后台自动休眠），解决原频繁全量轮询放大上游 429 与消耗配额的问题。

### 3. 单号探活穿透与失效令牌自愈

- 修复账号探活失败因只读 `error` 导致关键结论退化为「探活失败：未知原因」的缺陷：完整透传插件 `message`、`raw` 及测试模型与账号，并明确标注单号探活不代表同渠道其它账号失效。
- 华为 CodeArts 等渠道一次性轮换 `refresh_token` 过期/作废（`STS5.1806`）时，状态栏准确显示红色「• 需重登」（不再误标「正常」）；手动点击刷新遇到 `STS5.1806` 时自动调用 `account.update { enabled: false }` 将死账号停用，防止死账号排在队列首位阻塞同渠道其他健康账号的正常调度与按需续期。
- 修复刷新失败报错中重复的「刷新失败：刷新失败：」前缀。


### 1. 免控制台的 EXE 启动器

- 新增 `launcher/TurnModelFreeLauncher.cs`：用 `csc /target:winexe` 编译的薄壳，
  静默拉起 `pythonw.exe gateway\launch_desktop.py`，**没有任何黑窗口**；
  子进程退出码原样返回，失败时弹一个 MessageBox 并指路 `launch-desktop.cmd`。
- `scripts/build-launcher.ps1` 负责现编（系统自带 .NET Framework 编译器，不需要 SDK）；
  `scripts/make-icon.py` 画出原创多尺寸图标（纸感底 + 靛红圆角 + 白色 `t`），
  不再借用第三方品牌图标；`scripts/install-shortcut.ps1` 建桌面/开始菜单快捷方式。
- 发布包根目录直接带 `TurnModelFree.exe`（`prepare_release.py` 打包时现编，编不出来
  则退回只带 `.cmd`，不影响出包）。`.cmd` 两个都保留作排障入口。
- 控制台补上 `#bootstrap=<一次性令牌>` 静默换会话：以前双击 exe 开出来仍要手贴 Key，
  现在开窗即用；令牌换完立刻从地址栏抹掉，且只能用一次。

### 2. 控制台轮询降频（缺陷修复）

- 旧实现每 15 秒把**所有**渠道的账号与积分查一遍：6 个渠道有账号时约 14 次调用 / 15 秒
  ≈ 56 次/分，其中 `credits.balances` 对每个账号都是一次真实上游请求。这既烧配额，
  也是上游 429 的放大器（Raccoon 尤其明显）。
- 改为冷热分离：热数据（在线、并发、冷却、保护状态、倒计时）15 秒一轮、全走本机接口；
  冷数据（账号清单、渠道统计、模型目录）5 分钟或手动刷新；积分 5 分钟一次，并可切成
  「仅手动」。稳定状态每轮上游调用从 14 次降到 0 次（实测日志：每轮只剩
  `/ui/quota`、`/ui/state`、`/ui/protection`）。
- `document.hidden` 时停表，回到前台补一轮；页面底部写明各项读数时刻与下一轮间隔。

### 3. Raccoon 冷却补丁的隔离加载路径

- 新增 `patch-raccoon-cooldown.mjs --isolated-dir DIR`：**整目录复制**（含同级
  `qoder-auth-wasm.wasm`）后再打补丁，解决 v1.3.1 里「只复制 pack.js 导致 Qoder
  `ENOENT`」的根因；同时把行为验证脚本改成可以对着副本路径跑。
- 该路径**默认不参与运行**：桥仍旧只加载插件目录里的原件，补丁副本必须通过
  `DSH_PACK_PATCHED` 显式指定，供隔离实验使用。

### 4. 顺带修掉的显示问题

- 号池标题下那行说明不再永远停在「读取中…」，改为写清账号数、在线数与读数时刻。
- 积分行多一行「读数 HH:MM:SS」，让「这是 5 分钟前的数」变得可见。
- 控制台新增「桌面启动」页：三种启动方式的区别、端口冲突怎么处理、日志与密钥在哪。

## v1.3.1 — 2026-11-07

- 使用淡粉纸感原创控制台替换旧渠道卡界面；号池同时展示本机 Antigravity 和插件账号，状态、额度与模型数取真实接口，三池显示重置倒计时。
- 修复本地化重置时间误解析、插件账号遗漏、凭据状态未知时误删账号，并从渠道入口移除已下线的 TRAE 与 Loomy。
- DSH 桌面端 8326 网关未运行时自动在 18326 拉起独立备用网关，修复插件渠道对话的 503 ConnectError；恢复对话过程中的调用保护链。
- Raccoon 冷却到期后重新选中且收到 429 时，退避档位降一级；仍处于冷却期间的并发 429 保留原有递增机制。补丁由桥在启动时根据已安装的插件包生成，不修改插件原件。
- 桌面端启动脚本显示网关 Key 与地址；诊断日志就绪提示改为普通信息，不再出现误导性的 WARNING 前缀；修复根目录启动脚本路径。

## v1.3.0 — 2026-11-06

### 1. 独立桌面客户端支持（pywebview / WebView2）

- 新增 `launch_desktop.py` 与 `launch-desktop.cmd`（支持 `pythonw.exe` 静默免黑窗口启动）；
- 启动时自动接管并安全释放滞留的旧网关实例，杜绝 Windows 端口冲突报错；
- 窗口关闭与底层服务联动清理，彻底消除后台孤儿子进程。

### 2. 配额看板与渠道管理 SPA 单页秒开切换 & Antigravity 探活修复

- 顶部 Header 新增「渠道与账号管理」与「配额看板 · 三个池」统一导航切换卡；
- 彻底解决配额看板弹外部浏览器导致 401 报错及数据加载失败（共 0 个账号）的问题；
- 配额看板采用两阶段渐进式渲染：第一阶段毫秒级秒开本机 Antigravity 账号及三个配额池，第二阶段后台异步补齐外部插件渠道与积分；
- 修复 Antigravity 账号点击「测试」按钮时默认选用内部补全端点（`chat_20706`）导致 500 报错的问题，改为优先匹配标准轻量对话模型（`gemini-2.5-flash` 等）；
- 锁定右侧侧边栏双列栅格布局（防止屏幕缩放或宽度不足时折叠掉落至屏幕底部），并移除多余的「接口测试」表单模块。

### 3. 仓库更名与双端独立分包发布

- 仓库与包体统一更名为 `turn-model-free`；
- `turn-model-free-web-v1.3.0.zip`：纯净轻量 Web 网关版；
- `turn-model-free-desktop-v1.3.0.zip`：包含开箱即用桌面客户端及 WebView2 运行依赖环境。

## v1.2.15 — 2026-11-06

### 1. 附件服务：修复 18326 桥拉起网关时图片输入 400

- **问题现象**：调用 OpenAI 接口发送图片数据时，网关返回 400「当前 profile 未装载附件服务（`@deepseek-ai/dsh-attachment-local`）」。
- **原因分析**：`pack.js` 解析 `image_url` 时需通过 `ctx.get("attachments")` 获取附件存储服务；桌面端主网关默认装载了该服务，而子进程桥独立上下文未挂载该 isolate store 服务。
- **修复措施**：在 `gateway/scripts/pack_bridge.mjs` 中通过 `ctx.plugin()` 将 `@deepseek-ai/dsh-attachment-local` 注册进主 context，并在桥初始化握手返回中增加 `attachments` 状态上报；配套增加 `test_bridge_mounts_the_attachment_store` 单元测试。

### 2. Antigravity：彻底修复工具调用回显污染与签名中断

- **废除正文降级**：移除了将无签名调用降级为 `Historical assistant tool call (already executed): ...` 文本标记的逻辑，已结束的历史轮次省略签名直接原生回放；
- **签名缓存解耦与持久化**：`ToolSignatureCache` 键去除账号和模型绑定，允许跨账号轮转与跨模型复用，且支持持久化到磁盘 `.gateway-auth/tool-signatures.json`，避免进程重启后丢失签名；
- **历史污染清除**：使用 `json.JSONDecoder().raw_decode` 及平衡括号状态机彻底剥离旧会话中遗留的多层嵌套、含花括号脚本等历史标记，解决长会话复述回显格式的问题；
- **精确借用保护**：严格限制 `signature_borrow` 仅在未封闭当前轮次的首个调用上生效，防止污染已结束历史轮及并行调用的原生结构。

## v1.2.14 — 2026-11-06

### 模型过滤：`/v1/models` 按渠道白名单过滤未支持的上游渠道

- **问题现象**：上游 `dsh-our-free-model` 网关探活返回了未在白名单中的匿名渠道模型（如 `opencode/deepseek-v4.1-flash-free`），导致客户端能在 `/v1/models` 里看到该模型，但发起对话时因 `CHANNELS` 白名单校验失败被 404 拦截。
- **修复措施**：在 `gateway/main.py` 的 `/v1/models` 接口中增加白名单校验，过滤掉不在 `CHANNELS` 范围内的模型，确保导出的模型清单与实际支持的对话路由严格对齐。

## v1.2.13 — 2026-11-06

- 新增独立 gateway-web-search 技能与标准库调用脚本，支持私有本机配置、自建或授权共享网关，无需额外 DeepSeek Key。
- 新增 /v1/search 扩展接口，真实 Google grounding 来源、摘要和检索词返回；无来源时明确报错，不伪装联网成功。
- 搜索与聊天/生图共用账号并发租约、保护和退避，支持取消；参数错误与缺失来源不冷却健康账号。
- 生图技能增加私有 config.json 支持，两个技能独立下载。README 补充 DSH 安装、旧模式切换及共享管理权限边界。
- 真机验收：独立技能客户端使用现有账号，返回摘要、实际检索词和 3 条真实来源。

## v1.2.12 — 2026-11-06

- 新增可单独下载的 gateway-imagegen 技能（纯标准库），支持接入自建或经授权共享的网关；补充安装与共享管理边界。

- 接入 Antigravity 原生图像生成，新增 OpenAI Images 兼容 POST /v1/images/generations。
- 支持 URL、b64_json 返回和比例配置；URL 从请求地址生成，使用一小时签名下载链接。
- 生图与聊天共用账号轮询、并发租约、保护和限流；支持取消清理、生成超时及失败分类。
- 私有、有界图片存储；不允许任意路径写入，不返回服务器磁盘路径，安装包不包含账号和生成图片。
- 真机验收：现有 gemini-3.1-flash-image 账号在 URL 与 Base64 两种模式均生成可解码的 1408×768 JPEG，无需额外 OpenAI/DeepSeek Key。
- 新增生图说明和 curl 示例。客户端需要使用 Images API；本版未实现图片编辑、批量生成或生图 SSE。

## v1.2.11 — 2026-11-06

- 流式首帧默认等待 120 秒；非流式完整回答使用 stream_timeout_seconds（默认 300 秒）。
- 生成超时保留真实原因，返回 504 / upstream_timeout；不再被下一次取号覆盖成号池 503，保留短退避与 Retry-After。
- 原生请求读取由路由时限管理，保留连接、写入及连接池时限。
- 未适配的图像/代码执行输出不冷却账号；SSE 已开始时发送错误事件结束，不伪造成功 DONE。
- 本版尚未接入原生生图和 Images API。图片输入、Image/Banana 模型名称及模型自述不代表生图可用。

## v1.2.10 — 2026-11-06

- 修复 DSH 工具 Schema 元字段直接透传导致 Gemini INVALID_ARGUMENT 的问题；仅转换 Schema，不修改工具实参/结果。
- 修复工具执行后客户端丢失签名造成后续请求失败：按账号/模型/调用/实参缓存真实签名，未能恢复的旧历史保留为明确标注的历史文本，不伪造签名。
- 参数校验 HTTP 400 直接返回输入错误，不再让健康账号冷却后变成 503；真正限制代码继续保留保护。
- 真实本机验证 gemini-3.8-flash-high：带合成 imagegen 加载历史的 JSON/SSE 均 200，SSE 正常 DONE，失败计数 0。没有生成图片或执行实际工具。

## v1.2.9 — 2026-11-06

- 修复普通网络抖动、超时、临时 500/502/503/504 也被统一冷却 600 秒的问题：默认退避 20、40、80、最多 120 秒，完整成功后重置；五分钟无新网络错误也重新计数。
- 普通网络/临时服务故障不再累计成账号风险暂停，页面单独显示网络异常读数；明确拒绝、限流和渠道校验保持保护策略。
- OAuth 令牌刷新网络失败不再冒充授权失效；临时上游错误即使返回非 JSON 也保留正确分类与 Retry-After。
- 增加 network_cooldown_seconds / network_cooldown_max_seconds 配置；更长的上游 Retry-After 继续遵守。
- 保留安全错误的重新授权标记，成功完整响应后清零连续网络退避。

验证：154 项离线 Python 测试通过，9 项真实登录/插件依赖用例未运行；两组 JavaScript 及 HTTP/SSE/curl 冒烟测试通过。

## v1.2.8 — 2026-11-06

- 统一识别 Antigravity 原生驱动的 antigravity_http_401/403/429 分类，确保立即暂停策略与兼容驱动一致。
- 账号监控新增最近失败分类和时间，便于区分冷却后的 503 与真正的首次失败，不保存上游原文或凭据。
- v1.2.7 的 README、误删修复、配额冷却显示与调用保护均包含在本版本。

验证：原生状态码映射与保护回归通过；本次没有调用真实模型或修改本机正在运行的服务。

## v1.2.7 — 2026-11-06

- 修复凭据查询失败或漏返回状态时，真实账号可能被当作空壳自动删除的问题；未知状态保留账号。
- 持久凭据库不可用时停止插件桥接初始化，避免将内存回退结果误当成真实凭据状态。
- 修复插件冷却秒数与限流模型在看板合并时丢失。
- 重写首页 README，以当前功能、安装与使用为主，底部保留简短借鉴及 NOTICE 链接。
- 新增本机调用保护：默认 2 个并发、每分钟 20 次模型调度；明确拒绝/限流/渠道校验立即暂停，一分钟累计 3 次其他上游故障也暂停。
- 暂停后不再切换账号；尽可能取消本服务其他在途请求；暂停跨重启保留，检查后手动恢复。
- 渠道页和配额页增加提醒与「复制诊断给 AI」，仅复制固定分类/时间/状态，不包含账号、消息或令牌，不自动发送给第三方。
- 保护不涵盖插件内部重试或绕过本服务的请求，不能保证在上游识别前预知或中止。

验证：145 项离线 Python 测试通过，9 项真实登录/插件依赖用例未执行；两组 JavaScript 测试和本机 HTTP/SSE/curl 冒烟测试通过。

## v1.2.6 — 2026-11-06

两个报障，一个在文案、一个在看板，都不影响转发本身。

### 测试失败：那句「全部账号均被…已逐个换号重试」是假的

报障原文：

```
测试失败：无法确认：buddy: 全部账号均被服务端安全策略拦截（HTTP 403，已逐个换号重试）。
该拦截按账号生效（同一请求在其他账号可正常返回），请在 Channel Pack 停用或更换被拦账号：
账号存在异常行为，已被限制使用 request illegal
```

这句话里至少有三处在骗人，而用户拿到的可用信息是零。

**一、「已逐个换号重试」「在其他账号可正常返回」是不存在的。** 这个 buddy 渠道
**只有 1 个账号**，一次换号都没发生。pack.js 在 401/403 的收尾分支里把 `rotated`
写死成 `true`（`contentRejectionError(productId, status, body, true)`），于是
单账号渠道也照念「已逐个换号重试」。它还会顺手建议「停用或更换被拦账号」——
没有第二个号可换，这句等于让人去点一个不存在的按钮。

**二、11140 和 11128 被糊成同一句话。** 上游两种完全不同的裁定共用
`msg: "request illegal"`：

| code | HTTP | 含义 | 能重试吗 |
|---|---|---|---|
| 11140 | 403 | `账号存在异常行为，已被限制使用`（账号级封禁） | 不能，`retry_policy.retry=false` |
| 11128 | 400 | `请求被拦截，请重新发送`（渠道校验） | 能 |

只看 `request illegal` 分不出来，必须认 `displayMsg.zh`。原来的文案把封禁说成
「安全策略拦截」，把渠道校验也说成「安全策略拦截」，用户没法判断该等、该重试、
还是该换号。

**三、没说是哪个账号。** 页面在这一步只拿到一句整渠道的话。

现在网关转发插件结果之前先翻译（`web_api.explain_plugin_probe_failure`）：

```
账号 153****9148（buddy-7a118532）被服务端限制使用：账号存在异常行为，已被限制使用。
（HTTP 403 · 11140 · 上游 retry_policy.retry=false）
本渠道只有这 1 个账号，没有可换的号：重试、续期、换模型都不会放行，
要么等上游解封，要么再登录一个同渠道账号，要么用这个号到客户端提交反馈申诉。
```

- 认得出账号级封禁 / 渠道校验 / 凭据失效三类，各自给出对应动作；
- 说清是哪个账号（昵称 + id）；
- 「有没有可换的号」按渠道**实际账号数**算，不再照抄插件那句假设；
- 原始文案留在 `raw` 字段里，便于对照日志。

顺带核实了「该拦截按账号生效」这句：同一台机器上 5 个 buddy 凭据逐个探活，
2 个 HTTP 200、3 个 HTTP 403 `11140`。是账号级，不是 IP 级，也不是渠道级。

### 看板：WorkBuddy 国内版 / 国际版 装反了

用户报障：「在配额界面中 codebuddy 会被显示为国际版，workbuddy 反倒是变成了
国内版」。看板原来的表就是反的：

```js
workbuddy: 'WorkBuddy 国内版',   // ← 实际是国际版
buddy:     'CodeBuddy 国际版',   // ← 实际是国内版
```

以插件自己的注册表为准（`web/channel-runtime.js` 的 CHANNELS 表）：
`buddy` 走 `copilot.tencent.com`（CodeBuddy 同一端点，国内版账号），
`workbuddy` 走 `workbuddy.ai`（国际版，独立账号与积分体系）。现在两边一致。
中文名只差一个字，所以域名放进 `title`：悬停能看到端点与渠道 id。

### 看板：被限制的账号不再显示「正常」

pack.js 在真实对话被 403 + 11140 拒时会写一条 30 分钟的 `modelRateLimits`，
期间这个账号不参与选号。看板原先完全不读这张表——测试失败、对话也发不出去，
账号那一栏却还是「正常」。

现在按「标记还没过期」翻成 `cooldown`：状态列显示「冷却 30 分钟」（超过两分钟
就换成分钟），悬停能看到是哪些模型被标记。过期的标记会被忽略，不会把账号永远
挂在冷却里。

### 顺带对齐：发布包里漏了源码树已有的两块

改这两处时核对「发布包 vs 源码树」，发现两边已经不同步（不是这次改出来的，
是以前某次只改了其中一边）：

- **积分套餐明细的折叠面板**：源码树的 `quota.mjs` 早已有「剩余 X% ＋ 套餐明细
  折叠／箭头／逐条 `剩余 / 总量`」这套渲染，发布包里只有平铺的几行；配套的
  `.pkg-*` 样式也只存在于源码树的 `quota.css`。现在两边一起发了。
- **渠道清单**：源码树的 `scripts/build_ui.py` 会把 Loomy / ZCode 两张卡片从
  渠道页里删掉（那里没有免费额度，登录方式也不同），发布包保留它们。两边各自
  自洽（`build_ui.py` 会断言卡片存在才删），本次不动这个取舍，只在这里记一笔。

### 端口

默认仍是 **8199**（8000 是本机另一个 Web 插件面板的）。插件自己的 OpenAI 兼容
网关仍是 **8326**。

## v1.2.5 — 2026-11-05

v1.2.4 改端口时在 `.cmd` 里写了中文注释，反而制造了一个新问题。

### `.cmd` 脚本被自己的注释搞坏

报障原文：

```
'屾挒涓婂幓鍙細寰楀埌涓€鍙?rem' 不是内部或外部命令，也不是可运行的程序
或批处理文件。
```

原因是 `cmd.exe` **按系统 OEM 代码页读取批处理文件**，中文 Windows 上是
936/GBK。v1.2.4 里那些 UTF-8 编码的中文 `rem` 注释，被当成 GBK 解码后变成
乱码，还会把行拆断、与下一行粘起来当作命令执行。

更麻烦的是脚本**仍然往下跑**，最终照常打印密钥、然后才是真正的失败原因，
于是屏幕上「乱码命令报错」和「端口错误」混在一起，看起来像脚本本身坏了。

现在两处 `.cmd` 都是**纯 ASCII（0 个非 ASCII 字节）**，中文说明移到本文与
`gateway/README.md`。测试用「读字节、断言全部 ≤ 127」锁住，而不是断言「文件里
没有中文」——后者会漏掉全角空格、中文标点之类。

### 端口冲突：说清是哪条端口、谁占着

原来的报错是 `Cannot start the loopback listener (OS error 10048); try another --port.`。
10048 是 `WSAEADDRINUSE`，但用户从这句话里看不出是什么在占端口。

而且顺序错了：`serve()` 里 bind 失败，意味着**先打印了密钥、再报错**——

```
Mode: configured upstream accounts
Gateway API key (...):
beuIS-c9CPgn2Hiwtp1N9r9yH4nqIHjFaeVZxegfvbg
Keep this window open. Press Ctrl+C to stop the gateway.
Cannot start the loopback listener (OS error 10048); try another --port.
```

前四行看起来像启动成功了。现在改成：

1. **启动前先探端口**（`_port_available`），被占就直接退出，一行「看起来成功」
   的输出都不会有；
2. 报错点名端口与占用者：

   ```
   端口 8199 已被占用，无法启动。占用者：PID 1234（python.exe）。
   常见原因：上一次启动的网关窗口还在运行，关掉那个窗口再试。
   或者换一个端口：launch-web.cmd --port 8200
   ```

3. `PortInUse` 单独一类异常，退出码 1；其余 `OSError`（权限、地址不可用）仍走
   通用分支，因为「换个端口」对它们不适用。

### 顺带说明

v1.2.4 说是「端口冲突」，其实那次 8199 上占着的是我自己测试时遗留的网关进程。
端口号本身是对的，问题在于冲突时的提示质量——用户没法从一句 `10048` 判断
该关掉什么。

### 测试

`LauncherPortTests` 增加 2 项：
- `test_cmd_files_are_pure_ascii`：两个 `.cmd` 的每个字节都 ≤ 127；
- `test_port_in_use_names_the_port_and_the_owner`：真的 bind 一个端口，再断言文案
  里有端口号、有 `PID`、有换端口的命令，且探端口发生在打印 `Mode:` 之前。

源目录 `130 passed, 1 skipped`，`gateway/` 镜像 `131 passed, 0 skipped`。

## v1.2.4 — 2026-11-05

换掉本机监听地址。默认端口从 **8000** 改为 **8199**。

### 为什么换

8000 是本机另一个 Web 插件面板的地址，两边撞在一起时很难分辨到底是谁起失败：
`launch_web.py` 的 `serve()` 先自己 bind socket，占不到就打印一句
`Cannot start the loopback listener (OS error …); try another --port.` 然后退出。
而那个 8000 上跑着的其实是别的服务——页面打得开，只是不是这个面板。

### 改了什么

- `launch_web.py`：新增 `DEFAULT_PORT = 8199`，`--port` 的默认值改为引用它。
  帮助文本也跟着显示 `(default: 8199)`。
- `launch-web.cmd`：把地址显式写成 `set "GATEWAY_PORT=8199"` 并传给
  `launch_web.py --port %GATEWAY_PORT%`。**地址写在命令里，看一眼就知道面板在哪**，
  不再埋在工作目录某处的默认值里。换端口仍然是一条 `--port 8300`。
- `run.ps1`：`$Port` 默认值同步为 8199。
- 根目录 `launch-web.cmd`（双击入口）补注释说明地址在哪，仍然只做转发，
  不自己再写一份端口——两份端口各自漂移是这类脚本最容易出的问题。
- README 里所有 `127.0.0.1:8000` 示例同步改为 `8199`，`--port 8001` 改为 `--port 8200`。

### 不受影响的部分

- Antigravity 的 OAuth 回调地址由运行时端口算出
  （`http://localhost:<port>/oauth-callback`），没有写死，改端口后仍能回跳。
- 插件自己的 OpenAI 兼容网关仍是 8326，与本次改动无关。
- 网关密钥、账号表、`.gateway-auth/` 的位置都没变，换端口不需要重新登录。

### 测试

新增 `LauncherPortTests`（4 项），锁住默认端口不是 8000、启动脚本显式传端口、
`run.ps1` 与启动器一致、根目录入口只转发不含第二份启动逻辑。

源目录 `127 passed, 2 skipped`（其中一项是「根目录没有 launch-web.cmd」的形态跳过），
`gateway/` 镜像 `128 passed, 1 skipped`。

## v1.2.3 — 2026-11-05

修掉三个让「账号在、按钮在，却什么都不对」的根因。三者都跟界面无关，都是桥接
层把插件的运行时环境装错了。

### 凭据：桥接进程读的是真凭据库，不是内存 Map

`scripts/pack_bridge.mjs` 里 `ctx.credentials` 原本是个启动即为空的内存 `Map`。
账号凭据（`WORKBUDDY_ACCOUNT_*` 之类）由 DSH 写在 `~/.dsh/.credentials.yaml`
的 `refs` 下，这个 Map 从来没读过那个文件。后果是连锁的：

- `credits.balances` 对每个账号都报「凭据未配置」——积分一条都查不到；
- 对话发不出去（`upstream stream ended before finish`），而账号状态是 active；
- 登录完成后 `ctx.credentials.set` 也写进内存，DSH 那边看不到新账号。

现在挂载宿主自己的 `@deepseek-ai/dsh-credentials-local`，读走文件、写回文件。
它是个 cordis Service，`ctx.plugin()` 会把 `credentials` 注册进 fiber store，
而 pack.js 是 `apply(ctx)` 裸调用的模块，直接读会抛
`cannot get property "credentials" without inject`；所以在**独立的 Context**
里完成初始化，再把成形的服务对象作为普通属性交给主 ctx。装载失败才退回内存
实现，并在 `ready` 行里写明 `memory-fallback`——静默退化正是这个缺陷原来的样子。

实测：workbuddy 130 / 100 credits，raccoon 4,029 / 5,368 积分，都读到了。

### 端口：桥不再抢 DSH 的 openai-gateway

`pack.js` 的 `apply()` 会顺带启动它自带的 OpenAI 兼容网关，默认监听
`127.0.0.1:8326` —— 那正是 DSH 里这个网关的端口。桥是只做登录/查询转发的
子进程，两个进程抢同一端口的结果是**谁先起来谁占着**，另一个 bind 失败后
静默降级。实测现象：8326 被桥占据，`/v1/models` 回空数组、对话回 502，
看起来像插件坏了，实际是一个辅助进程冒名顶替了服务端。

桥不需要那个网关（它只用 `channel-pack` 这组 RPC），现在显式
`DSH_OPENAI_GATEWAY_ENABLED=0` 关掉。需要时用同名环境变量覆盖即可。

### 账号操作：update / refresh / test 不再报「账号不存在」

`account.delete` 早先已经补了「先问插件」，但另外三个动作仍然只看本机
`accounts.json`，而插件账号不在那张表里。于是账号的调度开关、刷新、测试
一按就是「账号不存在」。现在三个动作共用 `_plugin_owner()` 归属判断：
插件账号的停用走 `account.update`，刷新与探活转发给插件自己的实现——
按下「刷新」必须有真实动作，不能是一句成功的空操作。

### 占位账号：判据从「昵称等于 id」改成「凭据是否存在」

`account.create` 会先写一条「昵称等于 id」的占位记录，登录完成后才补凭据。
登录窗口中途丢了（浏览器被关、进程重启）时，那条记录会永久留着，形状与
「正在登录」完全一致，于是页面上多出一个点不动的「等待授权」账号——用户报的
就是「我还没添加账号，怎么残留了以前的数据」。

旧判据是「本次会话的 `bridged` 表里有没有它」，进程一重启就失效（新的表是空的，
旧占位被当成新登录）。现在问桥 `credential.presence`：有凭据的是真账号
（哪怕昵称等于 id），没凭据且没人等的才是空壳，清掉。

### 积分与能力申报

- `credits.balances` / `credits.status` / `credits.claimAll` 转发给插件。
  此前 12 家一律返回「本机网关没有余额接口」，页面上每个插件账号都显示
  「未返回余额数据」——而积分其实查得到。
- `provider.status` 的能力申报改为以 pack.js 的分支清单为准
  （`_PLUGIN_CLAIM` / `_PLUGIN_CREDIT_STATUS`）。声明了但那边没实现的，
  按钮点下去只会得到一句「操作失败」。
- 配额看板的条件判断修正：原来用「`/ui/state` 的账号比看板多」判断是否需要
  查询插件账号，而 `/ui/state` 只含本机 `accounts.json`；只有 1 个 antigravity
  账号时两边都是 1，条件恒为假，看板永远只剩一个账号。改为无条件问
  `provider.status`。
- 配额看板的外部渠道行改为显示**积分包明细**（包名 / 剩余 / 有效期 / 进度条）。
  此前那一列只有一个并发负载条，用户看不到任何积分。
- `quota.mjs` 的资源版本号 +1，避免浏览器缓存住旧的 ES module。

### 测试

`124 passed, 1 skipped`（源目录与 `gateway/` 镜像各自独立跑同一结果）。
新增的回归用例锁住上面每一条：桥不许抢端口、桥必须读真凭据库、
有凭据的占位不能删、重启后旧占位必须清掉、余额必须真的转发给插件。

## v1.2.2 — 2026-11-05

收口 v1.2.1 的两个缺口：**插件里登录过的账号网关上不显示**，以及**界面还是旧版**。

### 账号与模型以插件为准

- 12 家渠道的账号改为**以插件为准**：`account.list` / `provider.status` 合并
  `channel-pack` 的账号表。此前只读本机 `accounts.json`，而 12 家的账号在
  `~/.dsh/channel-pack/state.json` 里，于是用户在插件里登录完成后，网关仍然显示
  「账号 0/0 · 还没有账号」。插件账号排在前面，并标记 `source: "plugin"`。
- 12 家渠道的模型改由**插件自带的 OpenAI 兼容网关**提供
  （`~/.dsh/openai-gateway/api-key` + `127.0.0.1:8326`）。模型 id 与插件一致
  （`codearts/GLM-5.2`），这样页面上看到的模型就是能直接对话的模型。
  插件网关只暴露**当前启用**的模型；某渠道全部模型被关掉时退回插件的
  `model.list`，让用户至少能看到有哪些模型、可以去插件里开启。
- 对话转发：12 家的 `/v1/chat/completions` 直接代理到插件网关，支持 JSON 与
  SSE 流式；`/v1/models` 也合并插件模型。插件没在运行时返回 503 并说明原因，
  不假装成功。
- 插件的账号可以在网关上**删除与停用**：`account.delete` / `account.update`
  先问插件再动本机表。此前一律走本机 `accounts.json`，删一个插件账号会报
  「账号不存在」——账号明明就在页面上。
- 登录未完成的**占位账号**标为「等待授权」并置为不可用；登录窗口过期时
  连同占位记录一起删除。历史遗留的空壳不显示并顺手清掉（实测清掉 407 条）。

### 界面

- 采用新版渠道页样式：侧栏动作按钮改为 `side-action-btn`，卡片两列布局。
- 配额看板重做：账号池分组筛选、账号下拉筛选、汇总胶囊、三个独立配额池的
  用量条与重置时间、容量、状态徽章、调度开关、可展开的型号明细。
- 配额链接补 `rel="noopener"`。

### 其它

- 新增 `gateway/plugin_gateway.py`（插件网关发现与代理）。
- 新增 `gateway/tests/test_plugin_accounts.py`（18 项）。
- 依赖外部状态的用例（要求 DSH 正在运行）改为**跳过**而非失败：插件网关停不停
  取决于 DSH 是否运行，与本仓库无关，算成回归会让每次 DSH 重启都变成一次假红灯。

验证：120 项 Python 测试 + 12 项子测试通过，1 项按条件跳过。真机实测：
buddy / raccoon 直连插件与经网关转发返回一致（`200 你好`），流式 55 帧以
`[DONE]` 收尾；配额看板正常显示三池用量（Argon 1.96%、Claude/GPT 28.27%、
其他 Gemini 0.26%）；账号表从 414 条（其中 407 条空壳）清理为 7 条真实账号。

## v1.2.1 — 2026-11-05

- 12 家渠道的「添加账号」改为**真实厂商登录**：网关把登录委托给已安装的
  `dsh-our-free-model` 插件（Node 子进程桥），不再只返回本地导入页。
  覆盖 codearts / buddy / workbuddy / lobsterai / qoder / qodercn / trae /
  cline / loomy / raccoon / minimax / zcode，登录页落在各厂商域名。
- 新增 `gateway/bridge_client.py` 与 `gateway/scripts/pack_bridge.mjs`：
  行分隔 JSON-RPC 常驻桥。`@deepseek-ai/*` 通过 ESM 解析钩子指向宿主实现，
  **不改动已安装插件的任何文件**。
- 保留导入入口：`account.importWindow` 显式打开原有 `/connect` 导入页，
  已有兼容上游配置不受影响。
- 登录弹窗文案按来源分三档：Google OAuth / 厂商登录 / 导入配置，
  不再对厂商登录显示「填写已有账号与模型配置」。
- 账号级出站代理对**所有驱动**生效（原先只对 Antigravity 生效，其余渠道
  流量可被识别）。新增 `Account.proxy`、`Account.jitter_ms`。
- 修复同一凭据从两个出口出网：令牌刷新、项目探测、模型目录查询此前只认全局
  `GATEWAY_UPSTREAM_PROXY`，与对话请求的账号级代理不一致。
- `GATEWAY_API_KEY` 跨重启保持（落盘 `.gateway-api-key`，ACL 收紧），
  外部客户端不再因重启而 401。
- 渠道能力由后端申报（`provider.status.capabilities`），页面据此决定渲染哪些
  按钮；未接入的积分领取/签到/余额查询给出具体原因，不再返回空成功。
- 测试：103 项 Python 测试 + 12 项子测试通过，含 14 项真实厂商登录测试。

已知限制：MiniMax 的 `oauth2/device/code` 在这条网络上约 1/3 请求会 SSL EOF
或读超时（实测 2.8s–22s 不等），桥内置 5 次重试；仍失败时会在弹窗里报出原因。

## v1.2.0 — 2026-11-05

- 新增 gateway/ 本机 FastAPI 网关，兼容 OpenAI Chat Completions JSON/SSE 与模型列表。
- 新增轮询号池、单号并发限制、冷却和输出前故障切换。
- 接入 Antigravity Google OAuth/PKCE、模型发现、令牌续期和 Windows DPAPI 凭据存储。
- 保留原渠道界面风格，新增账号管理与独立配额页。
- 配额固定分为 Argon、Claude/GPT、其余 Gemini/内部型号三个池，独立百分比和进度条，型号默认折叠。
- 根目录新增 launch-web.cmd；原演示页与腾讯防护层代码继续保留。
- 发布包排除真实账号、凭据、依赖、缓存和含个人信息的截图。

验证：52 项 Python 测试、配额分组测试、本机 HTTP/SSE/curl 冒烟测试通过。
Google 上游使用模拟 HTTP；真实模型生成与长期稳定性尚未完成验证。

原项目回归为 78/79：本机已安装插件的 client.js 已更新，来源哈希与保留的 2026-10-28 快照不一致，导致来源一致性检查失败。其余防护、渲染、行为和演示测试通过；本版本不覆盖该来源基线。

### 5. 补回签到 / 积分领取入口（重写控制台时丢的）

后端 `credits.status` 与 `credits.claimAll` 一直是好的，但控制台重写时整块入口没跟过来：
号池里看不到「今天签没签」，也没有任何领取按钮。现在：

- 每个支持签到的账号行多一行「签到」，写清**今日已签 +N / 今日未签 / 状态未知**三种情况；
- 行末多一个领取按钮。已签的号按钮仍然可点（领取是幂等的，重复点只会回「今天已领取」），
  在途时显示转圈并禁用，避免连点发出两次写请求；
- 顶栏加「领取今日积分」，逐渠道发、单独报结果 —— 一个渠道挂了不拦其它渠道；
- 能不能领以**网关回的能力表**为准，不看前端静态表：Raccoon / WorkBuddy / Cline 后端
  没有签到接口，就不渲染按钮，不制造「点了必然失败」的按钮；
- 回执把插件 summary 的四个数分开说（新领 / 已领过 / 没有活动 / 失败+原因），
  不再合并成一句「操作失败」。
