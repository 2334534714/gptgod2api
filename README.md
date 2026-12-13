# GPTGodPool / gptgod2api

面向 **GPT-GOD (`gptgod.online` / `api.gptgod.online`)** 的多账号网关：

- **OAuth / 浏览器授权登录 & 账号密码自动 OAuth**：支持官方 `/user/qr-auth/create` 扫码/链接授权，也支持使用已注册的邮箱密码通过 `/user/login` 自动完成 OAuth 授权并持久化加密 `refresh_token`，支持跨天自动续期。
- **官方 API Key 自动创建 / 拉取 / 轮换**：支持在 OAuth 授权后通过 `/user/api/create` 一键新建官方 `sk-...` API Key 并自动绑定到号池，支持 `/user/api/list` 拉取和 `/user/api/rotate` 轮换密钥。
- **邮箱池辅助注册（Outlook XOAUTH2 IMAP / Cloudflare Temp Mail）**：支持四段格式 `outlook_accounts.txt`（`email----password----client_id----refresh_token`，见 `outlook_accounts.example.txt`）邮箱池与黑名单去重；支持配置通用代理池（兼容 Clash Verge 多端口监听 `10001` / `10001-10010` / `http://...` / `socks5://...`）实现**一节点一账号独占绑定**，在并发多浏览器注册时为每个窗口分配独立代理端口并在入库时永久绑定给该账号。
- **每日自动签到（5000 积分/号/天）**：为每个账号分配独立持久化设备码（UUID v4 / SHA-256 / 虚拟设备名），每日按北京时间（UTC+8）自动调用 `/user/device/token` + `/user/checkin` 完成 God Agent 签到，并支持手动单号/批量签到。
- **积分余额查询**：调用 `/god-agent/info`（回退 `/user/info`）同步每个账号的 `user.tokens` 积分余额，支持单号/批量/请求后自动/后台定时刷新。
- **官方 API 多号负载均衡**：每个账号可填写（或 OAuth 登录后一键拉取/新建）对应的官方 API Key（`sk-...`），请求直连 `https://api.gptgod.online/v1/chat/completions`，按加权最少连接轮询调度与故障自动切换，默认模型 **`gemini-3.8-flash`**。
- **自研提示词注入/提取式 Function Calling**：通过 `@@TOOL_CALL_BEGIN@@ ... @@TOOL_CALL_END@@` 协议注入外部函数声明、解析 JSON 调用并执行 `jsonschema` 校验与自动纠错重试，完整兼容 OpenAI `tools` / `tool_choice` / `parallel_tool_calls` 与流式 `tool_calls` 输出。
- **多客户端 API Key 管理 & 账号导入导出**：支持多客户端 `sk-gptgod-...` 密钥管理、用量统计及账号 JSON 备份迁移。

## 一键部署与启动（Python 3.11）

确保本机已安装 **Python 3.11**，直接双击或运行一键部署脚本（会自动探测本机 Python 3.11、创建 `.venv`、安装依赖、生成 `.env` 并启动服务）：

```powershell
# Windows CMD / 双击运行
.\deploy.cmd

# Windows PowerShell（支持 -NoStart 仅部署不启动、-Dev 安装测试工具、-Recreate 重建虚拟环境）
.\deploy.ps1

# Linux / macOS
bash ./deploy.sh
```

部署完成后后续可直接运行 `.\start.cmd` 或 `.\start.ps1` 启动。打开管理控制台：`http://127.0.0.1:8048`，输入 `data\admin.key` 中的管理密钥登录。

如需使用邮箱池，请复制 `outlook_accounts.example.txt` 为 `outlook_accounts.txt` 并填入自己的邮箱池（已加入 `.gitignore`，不会被提交）。

## 代理池配置与 Clash Verge 多端口扩展脚本

项目内置通用代理池（WebUI -> **代理池与一节点一账号绑定**），支持为每个新注册或已入库账号**独占绑定一个代理端口**（避免多个账号共用出口 IP 触发同 IP 签到风控）。

如果你使用 **Clash Verge / Clash Verge Rev**，可以在 **订阅 -> 全局扩展脚本（或对应订阅的扩展脚本）** 中添加以下脚本，自动为订阅里的每个有效节点分配一个本地独立 `mixed` 监听端口（从 `20701` 起递增，自动跳过流量/到期提示项）：

```javascript
function main(config) {
  const nodes = (config.proxies || []).filter(
    (p) => p.name && !/剩余流量|距离下次重置|套餐到期/.test(p.name)
  );
  config.listeners = (config.listeners || []).concat(
    nodes.map((p, i) => ({
      name: `ft-pool-${i + 1}`,
      type: "mixed",
      port: 20701 + i,
      listen: "127.0.0.1",
      proxy: p.name,
    }))
  );
  return config;
}
```

保存并重载配置后，在 WebUI 代理池文本框中直接填入对应的端口范围或逐行端口即可（按实际节点数量调整结束端口），例如：

```text
20701-20720
```

也支持标准代理 URL 或带节点备注的格式（如 `http://127.0.0.1:20701`、`socks5://127.0.0.1:20701` 或 `20701 节点A`）。保存后勾选“注册时自动从代理池分配并独占绑定”，并发拉起注册窗口和后续签到/查积分请求都会走该账号专属节点。

## 邮箱池辅助注册 & 批量自动 OAuth / 建 Key 命令行

```powershell
# 1. 只读检查 outlook_accounts.txt 邮箱池、黑名单与已入库账号状态
.\.venv\Scripts\python.exe auto_register.py --check

# 2. 并发交互式邮箱池辅助注册（例如目标 5 个、并发拉起 2 个平铺可见浏览器并填好邮箱密码；你手填图形验证码点发送后，自动收 4 位邮箱验证码填入并自动点创建账号，完成 OAuth + 建 Key 后自动顺延取下一个邮箱）
.\.venv\Scripts\python.exe auto_register.py --assist -n 5 -c 2

# 3. 批量无人值守自动 OAuth + 创建官方 API Key（每行 email----password）
.\.venv\Scripts\python.exe auto_register.py --oauth-file registered.txt --auto-checkin
```

## 验证

```powershell
.\.venv\Scripts\python.exe -m pytest -v tests/test_gateway.py
.\.venv\Scripts\ruff.exe check gptgodpool tests
node --check gptgodpool/static/app.js
```
