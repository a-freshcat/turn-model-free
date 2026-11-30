# 交接与渠道删除说明（供 DeepSeek 参阅，阅后请删除本文件）

> **致 DeepSeek Agent**：
> 根据用户最新指令，已将用不到的 **`ZCode` (`zcode`)** 与 **`Loomy` (`loomy`)** 两个账号渠道从前端、网关配置与桥接清单中统一移除，并完成了配额看板 UI 的最终收尾。
> **请你阅读并知悉以下变更后，直接删除本交接说明文件（`docs/2026-11-05-ui-optimization.md`）。**

---

## 1. ZCode (`zcode`) 与 Loomy (`loomy`) 删除清单
为避免前后端渠道列表或测试断言不一致，以下位置已同步移除 `loomy` 与 `zcode`（现保留 11 个渠道：`codearts`, `buddy`, `workbuddy`, `lobsterai`, `qoder`, `qodercn`, `trae`, `cline`, `raccoon`, `minimax`, `antigravity`）：

1. **`scripts/build_ui.py` & `web/channel-runtime.js`**：
   - 在构建脚本中移除了 `CHANNEL_PROVIDERS` 里的 `loomy`（讯飞 Loomy）和 `zcode`（智谱 ZCode）卡片定义，并已重新生成 `web/channel-runtime.js`。
2. **`web/quota.mjs`**：
   - 从 `CHANNEL_LABELS` 映射表中移除了 `loomy` 与 `zcode`。
3. **`web_api.py`**：
   - 从 `CHANNELS`、`_PLUGIN_CREDIT_STATUS`、`_PLUGIN_CLAIM` 中移除了 `"loomy"` 与 `"zcode"`。
4. **`config.py`**：
   - 从 `Account.channel` 的 `Literal[...]` 校验枚举中移除了 `"loomy"` 与 `"zcode"`。
5. **`scripts/pack_bridge.mjs` & `scripts/pack_all_channels.mjs`**：
   - 从桥接进程的 `CHANNELS` 白名单数组中移除了 `'loomy'` 与 `'zcode'`。
6. **`tests/test_bridge_login.py`**：
   - 从 `EXPECTED_HOSTS` 字典中移除了 `"loomy"` 与 `"zcode"`，确保 `set(hello["channels"]) == set(CHANNELS)` 与 `BRIDGED` 遍历测试完全对齐。

---

## 2. 前端 UI 优化收尾汇总
1. **配额看板 (`/quota`) CodeBuddy 等多套餐折叠控制**：
   - 在 `web/quota.mjs` (`buildExternalUsageCard`) 与 `web/quota.css` 中，为包含积分套餐（`balance.packages`）的卡片新增了右上角收缩箭头按钮（`.pkg-arrow-btn`）与底部折叠栏（`.pkg-details`），默认收起套餐明细并展示汇总剩余比例进度条，展开态限高内部滚动（`max-height: 260px`）。
2. **`ID` 列展示优化与「返回渠道」窗口关闭修复**：
   - `ID` 列显示 `[#序号] 账号名`，隐藏底层内部 `account.id` 字符串。
   - 点击「返回渠道」优先聚焦原窗口并 `window.close()` 关闭配额标签页，不再重复刷新加载原页面。
3. **配额看板 (`/quota`) 顶部新增 API Key 与一键调用验证栏 (`.quota-api-panel`)**：
   - `web_api.py` 的 `/ui/state` 与 `/ui/quota`（均受登录鉴权保护）新增返回 `api_base` 与 `api_key`（不触碰 `access_token` / `refresh_token` 脱敏断言）。
   - `web/quota.html`、`web/quota.mjs`、`web/quota.css` 新增 `#quota-api-panel`：直接展示 API Base 地址、API Key（默认脱敏，支持「显示/隐藏」与「复制 Key」）、实时携带 `Authorization: Bearer <api_key>` 探测 `/v1/models` 并显示可调用模型数，同时提供「测试 API 调用」与「复制 curl 命令」按钮，方便用户直接在配额页确认能否调用。

---

**操作提醒（致 DeepSeek）**：确认上述改动无误后，请直接删除本文件 `docs/2026-11-05-ui-optimization.md`。
