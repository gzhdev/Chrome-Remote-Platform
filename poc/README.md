# RBP V1 PoC 验证指南

本目录用于验证 SRS §11.1 的 6 项 PoC 门禁，确保在正式进入平台开发前，远程控制链路、Browser Use 1.0.6 兼容性、Windows 多实例隔离与网关安全边界均经过实测验证。

## 1. 环境准备

1. 安装 PoC Python 依赖（包含 `browser-use==1.0.6`、`fastapi`、`uvicorn`、`websockets` 等）：

```powershell
uv sync --project poc
```

2. 下载并安装 Chrome for Testing（Stable win64）到 `poc/.cft/`：

```powershell
poc\.venv\Scripts\python.exe poc\install_cft.py
```

3. 生成本地自签 CA 与服务端 TLS 证书到 `poc/certs/`（`relay.py` 启动时也会自动生成）：

```powershell
poc\.venv\Scripts\python.exe poc\certs.py
```

## 2. 启动最小中继与 Windows 主动转发（任务 1.1）

### 终端 1：启动最小中继服务

提供 `GET /healthz`、`POST /poc/tickets`、`POST /poc/revoke`、`WS /poc/control`、`WS /poc/tunnel` 与 `WS /cdp/connect?ticket=`：

```powershell
poc\.venv\Scripts\python.exe poc\relay.py --host 127.0.0.1 --port 8443
```

### 终端 2：启动 Windows 端主动转发脚本（拉起 CfT 并出站连接中继）

方式 A（待命隧道模式，最简链路）：

```powershell
poc\.venv\Scripts\python.exe poc\node_forwarder.py --relay-ws wss://localhost:8443 --launch-cft --keep-chrome --mode standby
```

方式 B（控制面按需隧道模式，支持租约撤销与 fencing）：

```powershell
poc\.venv\Scripts\python.exe poc\node_forwarder.py --relay-ws wss://localhost:8443 --launch-cft --keep-chrome --mode control
```

### 终端 3：签发一次性票据并验证 CDP 连接

```powershell
$resp = Invoke-RestMethod -Method Post -Uri https://localhost:8443/poc/tickets -SkipCertificateCheck
$cdpUrl = "wss://localhost:8443/cdp/connect?ticket=$($resp.ticket)"
Write-Host $cdpUrl
```

## 3. PoC-2 / PoC-4（Windows VM 跨机联调）

若在独立 Windows VM（如 `192.168.123.128`，宿主机网关 `192.168.123.1`）上验证 RDP 断开（PoC-2）或全入站防火墙禁止（PoC-4）：

1. 在宿主机重新签发含宿主机局域网 IP SAN 的证书并启动中继：

```powershell
poc\.venv\Scripts\python.exe poc\certs.py --force --extra-ip 192.168.123.1
poc\.venv\Scripts\python.exe poc\relay.py --host 0.0.0.0 --port 8443
```

2. 在 Windows VM 中开启“阻止所有入站连接”防火墙规则后，拷贝 `poc/`（含 `certs/ca.crt`），运行出站转发脚本连接宿主机：

```powershell
poc\.venv\Scripts\python.exe poc\node_forwarder.py --relay-ws wss://192.168.123.1:8443 --mode control --launch-cft --keep-chrome --ca-file poc\certs\ca.crt
```

3. 在宿主机执行（分别在 RDP 连接中、断开 RDP 后、以及锁屏时测试）：

```powershell
poc\.venv\Scripts\python.exe poc\run_poc_remote_check.py --relay-https https://127.0.0.1:8443 --relay-wss wss://127.0.0.1:8443
```

## 4. PoC 用例脚本与报告

- `poc/reports/poc-1.md`：PoC-1（`browser-use==1.0.6` `Browser(cdp_url=wss://...)` 操作与保活）
- `poc/reports/poc-2.md`：PoC-2（RDP 断开与锁屏行为实测）
- `poc/reports/poc-3.md`：PoC-3（单会话 4 实例独立 Profile、Cookie 隔离、动态端口与资源占用）
- `poc/reports/poc-4.md`：PoC-4（Windows 防火墙禁止全部入站下主动出站 WSS 验证）
- `poc/reports/poc-5.md`：PoC-5（租约撤销 fencing 与额外截图会话干扰测试）
- `poc/reports/poc-6.md`：PoC-6（Nginx TLS 反代下 >=20 MiB 长消息、连续截图、ping/pong 与断线重连）
- `poc/reports/summary.md`：PoC 总结与版本冻结结论
