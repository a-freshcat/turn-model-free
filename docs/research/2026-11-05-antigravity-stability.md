# Antigravity 网关与官方 CLI 包装：稳定性证据核查

核查日期：2026-11-05（Asia/Singapore，UTC+8）。方法：优先通过 GitHub 连接器读取仓库 README、源码、release、issue 及后续评论；官方文档通过网页读取。未安装或登录任何候选项目，未读取本机账号凭据，未抓包或进行真实请求压测。因此，下文区分“源码存在机制”“项目方报告”“本次推断”，不提供成功率、吞吐或封号概率排名。

## 可以直接采用的结论

1. **CLIProxyAPI 当前仍直接支持 Antigravity OAuth。** 当前 README 明列 Antigravity accounts，源码具有独立认证、刷新、执行器与协议转换模块；执行器直接使用 `cloudcode-pa.googleapis.com` / `daily-cloudcode-pa.googleapis.com` 的 `v1internal` 路径。不能把“支持 Gemini”当成支持 Antigravity 的证明，但这个项目有更直接的源码证据。[README](https://github.com/router-for-me/CLIProxyAPI/blob/main/README.md)、[执行器](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor.go#L32)、[刷新实现](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor_auth.go#L107)
2. **官方 `agy` 包装减少了第三方维护私有上游协议的范围，但不等于已证实更高可用性。** Google 正式文档支持 headless、JSON/NDJSON、会话继续及退出状态；`cliproxy-antigravity` 通过子进程调用这些接口，账号登录和上游通信交给官方 CLI。这支持“协议维护负担较少”的架构推断，不能推导性能、账号安全或服务可用性保证。[Google headless 文档](https://antigravity.google/docs/cli/headless/)、[包装项目 README](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/README.md)、[进程调用源码](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/agy.go#L742)
3. **这个具体包装插件存在宿主集成风险。** 开放的 issue #5 报告 v0.1.3 在 CPA v8.0.3/v8.0.8 能列出模型，但请求在启动 `agy` 前返回 `503 auth_not_found`，并讨论重复 SSE framing。当前注册源码确为 static executor scope，未见 ModelRouter 注册。该报告说明必须验证插件与宿主版本组合；它不证明所有版本都失败。[issue #5 原文](https://github.com/adeebahmad01/cliproxy-antigravity/issues/5)、[注册源码](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/plugin.go#L276)
4. **多账号网关有明确的故障缓解机制，但“账号多”不能单独保证稳定。** 实际可用池仍受模型权限、物理模型配额、刷新失败、冷却、会话粘性、上游容量及网络断流影响。三个直接代理项目的源码都说明调度和协议兼容本身需要持续维护；不能从 star、issue 数或 README 宣传语得出真实成功率。[CPA 冷却状态](https://github.com/router-for-me/CLIProxyAPI/blob/main/sdk/cliproxy/auth/conductor_cooldown.go)、[lbjlaq token manager](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/token_manager.rs)、[Draculabo 调度契约](https://github.com/Draculabo/AntigravityManager/blob/main/docs/modules/proxy-gateway/compatibility.md#account-scheduling-and-stream-completion)

## 仓库身份、历史与本次快照

| 项目 | 本次核实状态 | 可审计快照/版本 |
| --- | --- | --- |
| router-for-me/CLIProxyAPI | 当前直接支持 Antigravity；不要以旧版行为代替现状 | main 递归树 SHA `585f97deac9aa57c700301221fb1a7085e1827cc`；最近读取的 release 为 [v8.0.56](https://github.com/router-for-me/CLIProxyAPI/releases/tag/v8.0.56)，2026-11-05 发布 |
| lbjlaq/Antigravity-Manager | 主仓本次可访问；账号管理及直接反代实现均存在 | main 递归树 SHA `0067fe045ddd77f4462ea8e2c25384839d869f32`；release 列表读取到 [v5.0.3-beta.2](https://github.com/lbjlaq/Antigravity-Manager/releases/tag/v5.0.3-beta.2)，2026-11-05 发布 |
| whitespur/antigravity-manager | GitHub 仓库元数据确认是 lbjlaq 主仓的 fork；最后 push 为 2026-02-10；不是本次最新主仓的替代证据 | [GitHub 仓库元数据](https://api.github.com/repos/whitespur/antigravity-manager) |
| Draculabo/AntigravityManager | 独立项目，含本地 API gateway；并非只切换 IDE 账号 | main 递归树 SHA `ef3eda8e387f6024ad98efac9cab4340170d325d`；[v0.30.0](https://github.com/Draculabo/AntigravityManager/releases/tag/v0.30.0)，2026-11-04 发布 |
| adeebahmad01/cliproxy-antigravity | 社区插件，包装官方 `agy`；“官方”指被调用 CLI，不指该插件获 Google 背书 | [v0.1.3](https://github.com/adeebahmad01/cliproxy-antigravity/releases/tag/v0.1.3)，2026-09-23 发布；[README](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/README.md) |

下文源码链接指向本次读取的 main 路径，之后可能变化；递归树 SHA 用于识别本次目录快照，不是 commit SHA。这些版本号是本次读取的结果，不宣称所有安装渠道或二进制镜像同步到了它们。历史方面，CPA 2026-04-23 的提交已存在 Antigravity conductor 级配额/credits 重试，2026-10-03 又加入 Claude CAQS 签名 replay；本次未找到可据以声称“当前已永久移除 Antigravity”的证据。移除失效模型或重构某个分支也不等于移除 provider。[2026-04-23 提交](https://github.com/router-for-me/CLIProxyAPI/commit/14d46a0a5dedb338d5e64bd8660d4ac7f2909bcd)、[2026-10-03 提交](https://github.com/router-for-me/CLIProxyAPI/commit/9b9c2bdf54b01944248047133c7f79aea8250021)、[移除失效模型的提交](https://github.com/router-for-me/CLIProxyAPI/commit/35e3d97daccde82d093c4d8c331add6742438a22)

## 关键稳定性机制逐项比较

### Token 刷新与凭据归属

- **CPA 直接代理**：执行器自行处理 refresh token；使用 singleflight 合并同一 refresh token 的并发刷新，应用旋转后的 refresh token，并设置请求前安全窗口。这是直接控制账号状态的能力，也意味着代理要维护 OAuth 与上游细节。[刷新源码](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor_auth.go#L107)、[安全窗口](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor.go#L43)
- **lbjlaq**：有账号级刷新锁、30 秒扫描任务及提前 600 秒主动刷新；请求路径还有提前刷新判断，刷新结果会更新内存和账号存储。源码存在这些机制不保证每次 Google 刷新都成功。[token manager](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/token_manager.rs#L346)
- **Draculabo**：account lease 获得的刷新 token/project 状态先进入内存，再按账号串行异步持久化，避免旧写覆盖新写。文档刻意区分内存更新与 durable write，不能把前者当作进程崩溃后必然恢复。[account leases](https://github.com/Draculabo/AntigravityManager/blob/main/docs/modules/proxy-gateway/account-leases.md#token-and-project-persistence)
- **agy 包装**：插件不自己提取或刷新 Antigravity OAuth；官方 headless 使用已缓存凭据，无可用登录时退出报错。该插件不是已实现多账号 OAuth 池调度器；如另加多个 CLI profile/实例，那是另一层需要验证的系统设计。[Google 文档](https://antigravity.google/docs/cli/headless/)、[插件架构](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/README.md)

### 模型级冷却与 429 提示解析

| 路径 | 本次读到的机制与边界 |
| --- | --- |
| CPA | `decideAntigravity429` 先读 Google `RetryInfo.retryDelay` 和 `ErrorInfo.reason`，区分速率限制与配额耗尽；速率提示按短延迟/短冷却/长耗尽分类。流式执行器把短冷却记录到 auth + base model，再交 conductor 换凭据；不能把所有 429 都视为账号永久失效。[429 分类](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor_credits.go#L232)、[解析器](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/helps/json_retry_helpers.go#L34)、[流式冷却](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor_stream.go#L169) |
| lbjlaq | 解析 Retry-After、递归结构化 retryDelay/quotaResetDelay 及文字时长；当前解析器会比较 header 与 body 提示，避免短防护 header 遮住长配额等待。rate limiter 支持账号/模型维度及长配额恢复。所读 header 分支覆盖秒数/时长字符串，未据此宣称完整覆盖 HTTP-date。[解析器](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/upstream/retry.rs#L103)、[rate limiter](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/rate_limit.rs#L448) |
| Draculabo | Retry-After 处理数字秒数及 HTTP 日期；之后处理结构化字段与文字。锁定 key 可含物理模型，图像模型按配额 family 聚合。明确 QUOTA_EXHAUSTED 且长 reset 会保留真实期限，普通推断退避有短期上限；请求模型和实际路由模型都检查，防止别名绕过冷却。[解析/锁 key](https://github.com/Draculabo/AntigravityManager/blob/main/src/modules/proxy-gateway/server/shared/services/rate-limit-tracker.service.ts#L350)、[契约](https://github.com/Draculabo/AntigravityManager/blob/main/docs/modules/proxy-gateway/compatibility.md#account-scheduling-and-stream-completion) |
| agy 包装 | 本次源码的错误映射依赖 CLI 错误文字，将 quota/rate limit 等映射为 429；未见与以上三个直接代理同等的账号×模型冷却池或 Google RetryInfo 解析。官方 CLI 内部如何恢复不由该插件源码证明。[错误分类](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/agy.go#L823) |

### 工具调用、思考签名与流中断

**CPA** 有独立 Antigravity translators、签名校验和 reasoning replay。流式 handler 在尚未取得首个可交付 payload 时允许有上限的 bootstrap retry；Home 模式该层重试设为 0，因此不能脱离配置说“首帧前总会自动换号”。输出后中断与首帧前失败是不同状态。[签名 replay 提交](https://github.com/router-for-me/CLIProxyAPI/commit/9b9c2bdf54b01944248047133c7f79aea8250021)、[bootstrap retry](https://github.com/router-for-me/CLIProxyAPI/blob/main/sdk/api/handlers/handlers_stream.go#L542)、[stream 扫描错误处理](https://github.com/router-for-me/CLIProxyAPI/blob/main/internal/runtime/executor/antigravity_executor_stream.go#L409)

**lbjlaq** 的签名缓存按会话/tool ID 隔离，具有模型 family 检查及 SQLite 后备。特别需要注意其当前流式收尾策略：共享 lifecycle 对“已有正文或工具输出之后”的上游读错/idle timeout 会保留部分输出并进入正常 finalize；源码注释明确以 Claude `end_turn` / `message_stop` 避免客户端丢弃部分结果；“只有思考、没有正文”的中断则报错。Claude 的流式路径在上游 HTTP 200 后立即回 SSE 与心跳，后面的 peek 轮换主要用于非流式请求。因此不能把“HTTP 200/合法终结帧比例”直接视为“上游完整生成比例”，也不能仅根据旧注释声称流式首个正文前始终有账号轮换。[签名缓存](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/signature_cache.rs#L40)、[中断后的 finalize](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/pipeline/stream_lifecycle.rs#L237)、[Claude 流式立即返回路径](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/handlers/claude.rs#L2174)

**Draculabo** 文档显式规定：首个响应事件发送后不跨账号重放，防止重复正文或工具副作用；真实传输错误/空闲超时应报错，干净 EOF 在已有有效内容时可按协议正常结束。签名带物理模型/family provenance；某些明确分类的 thought-signature 400 允许同账号同模型修复后重试一次，但建立流之后不再 replay。这是文档/回归契约，不是本次 live provider 测试。[流式与签名兼容契约](https://github.com/Draculabo/AntigravityManager/blob/main/docs/modules/proxy-gateway/compatibility.md#missing-thought-signatures-on-tool-calls)

**agy 包装** 解析官方 `stream-json`，且 OpenAI `tools[]` 属于插件侧工具调用模拟，并非所有 OpenAI 原生语义都由官方 CLI 直接提供。进程有 print timeout 加缓冲的外部超时，stdin 传 prompt；仍需承担子进程启动、取消、终态解析与 SSE 宿主接口的兼容工作。README 中约 800ms–1.2s 的启动耗时是作者陈述，本次没有复测，不能据此做性能结论。[执行实现](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/agy.go#L734)、[工具模拟与限制](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/README.md#client-side-tool-calling)、[宿主兼容报告](https://github.com/adeebahmad01/cliproxy-antigravity/issues/5)

### 重启恢复不是一个开关

- CPA 有 CooldownStateStore 的保存/恢复接口；实际跨重启恢复取决于配置和 store 接线，不应因为代码存在 `RestoreCooldownStates` 就宣称所有部署默认完整恢复。[冷却保存/恢复源码](https://github.com/router-for-me/CLIProxyAPI/blob/main/sdk/cliproxy/auth/conductor_cooldown.go#L229)
- lbjlaq 能从持久化账号状态恢复长配额等待，tool signature 还可回读 SQLite；这并不意味着所有内存中的短期调度、传输流和未落盘会话都能恢复。[加载长限流](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/token_manager.rs#L1415)、[签名回读](https://github.com/lbjlaq/Antigravity-Manager/blob/main/src-tauri/src/proxy/signature_cache.rs#L136)
- Draculabo 文档说明长配额 lock 在账号 reload/重启后恢复；Responses 的 durable 会话有 TTL、数量和完成写盘前提，不保证恢复中断流或未完成写入。[恢复契约](https://github.com/Draculabo/AntigravityManager/blob/main/docs/modules/proxy-gateway/compatibility.md)
- agy 官方支持 `--conversation` / `--continue`；插件传入 conversation ID 继续会话。这个能力不同于恢复插件进程已经断开的 SSE、客户端工具结果或一个自行设计的多账号调度队列。[官方会话继续](https://antigravity.google/docs/cli/headless/)、[插件会话接口](https://github.com/adeebahmad01/cliproxy-antigravity/blob/main/README.md#conversation-resumption)

## 近期 issue 能证明什么

| 证据 | 可以确认的失败模式 | 不能推出的结论 |
| --- | --- | --- |
| [CPA #7263](https://github.com/router-for-me/CLIProxyAPI/issues/7263)，2026-11-05 创建，读取时已关闭 | 长上下文思考/工具参数阶段发生 unexpected EOF；维护者解释已输出后不重放；报告者后续把其环境归因到代理隧道长静默空闲断流，并调整本地 keepalive。[维护者评论](https://github.com/router-for-me/CLIProxyAPI/issues/7263#issuecomment-6648465852)、[报告者后续](https://github.com/router-for-me/CLIProxyAPI/issues/7263#issuecomment-6648928176) | 不能把 EOF 一律归因到 Google、CPA、OAuth 或账号冷却；不能宣称调整参数后已完成独立长期验证 |
| [lbjlaq #3838](https://github.com/lbjlaq/Antigravity-Manager/issues/3838)，维护者署名调查 | 某个有限账号池/时窗中，网关自产错误、池耗尽、模型档位容量和超时预算会混淆归因；报告本身也批评缺少对照 | 不转述其百分比为全体用户失败率，不把单环境档位扫描当作全球容量事实或封号概率 |
| [Draculabo #404](https://github.com/Draculabo/AntigravityManager/issues/404) | 报告涉及 Argon 模型 User-Agent gating、目录配额组遗漏及 404 导致池内模型不可用状态 | 不是所有现版已验证仍有此问题，更不是整个网关的成功率 |
| [agy 包装 #5](https://github.com/adeebahmad01/cliproxy-antigravity/issues/5) | 特定 CPA v8 与插件组合的 routing/auth 及 SSE ABI 兼容问题，甚至发生于启动官方 CLI 之前 | 官方 CLI 自身不可用、全部版本都失败、任何补丁已获上游确认 |

Issue 是带上下文的故障线索；即使作者附日志、局部 n 值或百分比，也没有覆盖全体请求的共同分母、随机样本和可比负载。本次没有足够证据给任一方案标注“99% 稳定”“封号低于某概率”或“多个账号线性提升吞吐”。

## One-API / New-API 的 Gemini 支持不能替代 Antigravity 认证证据

One-API README 列 Google PaLM/Gemini，New-API README 列 Gemini/Vertex 等上游和协议。这只证明相应 Gemini 接口支持，不能自动证明能把 Google Antigravity OAuth 账号直接加入池中。父任务读取的当前递归树分别为 One-API `8df4a2670b98266bd287c698243fff327d9748cf`、New-API `706144769e5bed5a47b78721e3bb11da3cf4c0b9`：能看到 Gemini 适配路径，而没有 Antigravity 命名路径。这是“尚未取得直接实现证据”，不是逻辑上证明绝对不可能通过自定义兼容上游接入。将 Antigravity 网关再接入 OpenAI-compatible channel 是两层集成，也不等于这两个项目原生维护 Antigravity OAuth。[One-API README](https://github.com/songquanpeng/one-api/blob/main/README.md)、[New-API README](https://github.com/QuantumNous/new-api/blob/main/README.md)、[One-API 源码树](https://api.github.com/repos/songquanpeng/one-api/git/trees/8df4a2670b98266bd287c698243fff327d9748cf?recursive=1)、[New-API 源码树](https://api.github.com/repos/QuantumNous/new-api/git/trees/706144769e5bed5a47b78721e3bb11da3cf4c0b9?recursive=1)

## Node 证书环境变量的准确区别

`NODE_EXTRA_CA_CERTS=<PEM 文件>` 是在 Node 的信任 CA 集合中添加受信任证书，仍然做证书验证；只在 Node 进程启动时读取。显式传入 TLS/HTTPS `ca` 选项时，默认及 extra CA 不参与该连接。`NODE_TLS_REJECT_UNAUTHORIZED=0` 则关闭 TLS 证书验证；它不是“使用自定义证书”的等价替代方案。若企业代理/本地代理确需自有根证书，应使用经过确认的 CA 文件并重启 Node 进程，而不是以关闭校验处理。这些变量描述的是 Node 运行时；不能假定它们自动影响 Go 编译的 CPA 或独立 `agy` 二进制。[Node 官方 CLI 文档：extra CA](https://nodejs.org/api/cli.html#node_extra_ca_certsfile)、[Node 官方 CLI 文档：关闭校验](https://nodejs.org/api/cli.html#node_tls_reject_unauthorizedvalue)

## 选择建议与可验证的验收口径

若目标是减少私有协议维护，官方 CLI headless 是合理的优先架构候选；先验证特定 CLIProxyAPI/插件版本能够正确 dispatch、输出单层 SSE、取消子进程并恢复会话，再谈部署。若目标是多个 Antigravity OAuth 账号的自动池调度，CPA/lbjlaq/Draculabo 已有更直接的现成机制，但应依据模型冷却和真实终态语义选择，不能只按 GUI、账号数量或宣传指标排序。这个取舍来自上述源码与接口边界，不是本次性能实测。

后续真实稳定性验收应固定版本、模型、输入规模、工具 schema、并发、账号配额、网络和超时，分别记录：首帧前失败、完整终态、保留部分输出的收尾、中途断流、刷新失败、池耗尽、真实上游拒绝、网关自产错误、每个逻辑请求的上游尝试次数。重启验收应拆开验证凭据、长冷却、签名、完整会话与未完成流。本次未执行这些测试。

