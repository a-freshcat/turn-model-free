# turn-model-free · 渠道页面与验证报告

> 对象：本仓库的原创控制台与自包含的渠道界面（`src/extracted/`、`src/guard/`、`src/mock/`、`src/demo/`）。

## 一、组成

| 目录 | 说明 |
|---|---|
| `gateway/web/console.*` | 生产控制台：淡粉纸感界面，账号、渠道、路由、配额与更新 |
| `src/extracted/` | 离线演示页使用的渠道页面组件、词典与样式子集（仓库内自包含，不再依赖外部文件） |
| `src/guard/` | 腾讯 11128 提示词防护层与生成脚本 |
| `src/mock/` | 离线模拟渠道包，不联网、不登录、不读真实凭据 |
| `src/demo/`、`dist/` | 独立演示页：双击 `dist/index.html` 即可离线运行 |
| `gateway/vendor/channel-pack/` | 随包分发的渠道运行时（登录、账号、积分、签到与模型目录） |

## 二、验证方式

- `node scripts/test-all.mjs`：构建演示包并跑全部 Node 套件（防护层、原生响应、来源校验、演示冒烟、防护实验台）——全部为仓库内自包含测试，不依赖任何外部插件或网络。
- `node scripts/merge-guard.mjs --check`：确认防护层产物与仓库内基线一致。
- `node scripts/build-demo.mjs --check`：确认演示产物与源码一致。
- 闸门（网关）测试：`pytest gateway/tests -q`（需要 Node 用于桥接用例）。
- 演示页为离线模拟：所有渠道卡片按钮都走 `src/mock/pack.mjs`，不产生真实网络请求。

## 三、当前行为要点

- 演示页渠道卡 13 张：覆盖 CodeArts、Buddy（WorkBuddy 国内版）、WorkBuddy 国际版、LobsterAI、Qoder、Qoder 中国版、TRAE、Cline、Loomy、Raccoon、MiniMax Code、ZCode、Gemini（离线模拟数据）。
- 生产控制台使用自有 `gateway/web/console.*`，实际接入 11 个渠道，支持账号优先/均衡/原始路由策略与多池配额展示。
- 防护层三档升级规则、预算默认 2 次，路径占位符逐字节保留。

版本变化见 [CHANGELOG.md](CHANGELOG.md)。
