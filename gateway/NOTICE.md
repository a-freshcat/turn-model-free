# NOTICE

turn-model-free 是一个本机模型账号管理与 OpenAI 兼容 API 网关。

- Python 网关、FastAPI 应用、账号池调度、协议转换与配额逻辑由本项目维护。
- 控制台界面（`gateway/web/console.*`）、桌面启动器与离线交互演示页（`src/demo/`、`dist/`）为本项目实现。
- 渠道登录、账号与积分管理所需的本地运行时随包分发在 `gateway/vendor/channel-pack/`，其自带 `LICENSE` 与 `NOTICE.md`。
- 打包进前端的 React、React DOM、Scheduler 遵循各自的 MIT 许可（见 `package-lock.json` 与 `node_modules/*/LICENSE`）。

账号配置、登录凭据与 API 密钥只保存在使用者本机，不包含在本仓库或发行包中。
