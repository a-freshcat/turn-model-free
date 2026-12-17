# 验证清单（给审查者）

> 这份清单的对象是 **turn-model-free** 仓库：原创控制台 + 自包含的渠道运行时 + 演示页。

目标是**能证伪**：每条都给出命令与期望值，全部通过不代表代码无缺陷，但能证明"声明与事实一致"。

## 0. 准备

```bash
git clone https://github.com/a-freshcat/turn-model-free.git
cd turn-model-free
```

## 1. 一键总览

```bash
npm ci
node scripts/test-all.mjs
```

**期望**：末尾 `PASS 51/51 tests`，退出码 0（需要 Node 22+）。

## 2. 网关测试

```bash
cd gateway
python -m pytest tests -q
```

**期望**：除环境相关/需外部登录态的用例按测试自身标记跳过外，全部通过。

## 3. 演示页

- `node scripts/build-demo.mjs` 重新生成 `dist/`。
- 双击 `dist/index.html`：离线模拟，不联网、不登录、不读凭据。
- `node scripts/test-all.mjs` 覆盖全部 Node 套件（自包含、无需外部插件）。

## 4. 渠道运行时

- 随包分发：`gateway/vendor/channel-pack/`（`pack.js` 与 `qoder-auth-wasm.wasm` 同目录）。
- 需要宿主模块 `@deepseek-ai/cordis` 等时，由 `gateway/scripts/pack_loader.mjs` 指向本机已安装的 DSH 运行时。
- 发布包由 `scripts/prepare_release.py` 生成桌面版与网页版 zip，并附 `.sha256.txt`。

## 5. 已知边界

- 网关测试中需要外部 DSH 宿主或真实上游登录态的用例会跳过。
- 认证类上游能力以厂商当前接口为准，界面只展示实际支持的能力。

版本变化见 [CHANGELOG.md](CHANGELOG.md)。
