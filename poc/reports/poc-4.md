# PoC-4 验证报告：Windows 防火墙禁止全部入站下主动出站 WSS

- **验证时间：** 2026-11-17T19:45:43+08:00
- **结论：** PASS
- **节点 VM：** `Windows 10 IoT 企业版 LTSC`（`192.168.123.128`）
- **宿主机中继：** `https://192.168.123.1:49326` / `wss://192.168.123.1:49326`
- **Browser 版本：** `Chrome/157.0.8103.78`

## 1. 防火墙禁止全部入站配置与入站封堵验证

在 VM 内对 `Domain`、`Private`、`Public` 全部配置文件执行：
`Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True -DefaultInboundAction Block -AllowInboundRules False`

```text
Name    Enabled DefaultInboundAction AllowInboundRules DefaultOutboundAction
----    ------- -------------------- ----------------- ---------------------
Domain     True                Block             False         NotConfigured
Private    True                Block             False         NotConfigured
Public     True                Block             False         NotConfigured
```

- **宿主机探测 VM `3389` 入站端口：** `tcp_open("192.168.123.128", 3389) == False`（全部入站已阻断）。
- **防火墙规则截图：**

![Windows Defender Firewall Inbound Blocked](assets/poc-4-firewall.png)

## 2. 控制与数据两条 WSS 主动出站建立验证

VM 端 `node_forwarder.py` 在无任何入站端口的条件下：
1. 主动出站建立控制通道 `wss://192.168.123.1:49326/poc/control`；
2. 收到 `OPEN_TUNNEL` 后主动出站建立数据通道 `wss://192.168.123.1:49326/poc/tunnel?tunnel_id=...`；
3. 宿主机经 `/cdp/connect?ticket=...` 成功执行 `Browser.getVersion`、访问页面并读取 `#h = "PoC-4 Outbound OK"`、完成 `Page.captureScreenshot`（`8904 bytes` PNG）。

### VM 侧出站 TCP 连接快照（两条 Established 出站连接至 `192.168.123.1:49326`）

```text
LocalAddress    LocalPort RemoteAddress RemotePort       State OwningProcess
------------    --------- ------------- ----------       ----- -------------
192.168.123.128     49723 192.168.123.1      49326 Established          7908
192.168.123.128     49722 192.168.123.1      49326 Established          7908
```

### VM 转发器连接日志（`fwd.log`）

```text
2026-11-17 19:45:34,866 INFO [node_forwarder] Launched CfT 157.0.8103.78 (PID=3584) at ws://127.0.0.1:49720/devtools/browser/23d5b6de-02ac-4a2b-be57-bbcb9abffb6c
2026-11-17 19:45:34,868 INFO [node_forwarder] Connecting outbound control WSS: wss://192.168.123.1:49326/poc/control
2026-11-17 19:45:35,230 INFO [node_forwarder] Control WSS connected
2026-11-17 19:45:35,278 INFO [node_forwarder] Connecting outbound to relay tunnel: wss://192.168.123.1:49326/poc/tunnel?tunnel_id=tun-802aa7b7
2026-11-17 19:45:35,340 INFO [node_forwarder] Tunnel paired with local Chrome WS: ws://127.0.0.1:49720/devtools/browser/23d5b6de-02ac-4a2b-be57-bbcb9abffb6c
2026-11-17 19:45:42,598 INFO [node_forwarder] relay->chrome ended
```

### 中继连接日志（`relay.log`）

```text
INFO:     Started server process [22120]
INFO:     Waiting for application startup.
INFO:     Application startup complete.
INFO:     Uvicorn running on https://192.168.123.1:49326 (Press CTRL+C to quit)
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.128:49722 - "WebSocket /poc/control" [accepted]
INFO:     connection open
2026-11-17 19:45:35,009 INFO [relay] Node control WSS connected from Address(host='192.168.123.128', port=49722)
INFO:     192.168.123.1:49391 - "GET /healthz HTTP/1.1" 200 OK
INFO:     192.168.123.1:49391 - "POST /poc/tickets HTTP/1.1" 200 OK
INFO:     192.168.123.1:49683 - "WebSocket /cdp/connect?ticket=8OTcuGXRNUaD3LIZbcfVNFh7vtDBQnhs" [accepted]
INFO:     connection open
INFO:     192.168.123.128:49723 - "WebSocket /poc/tunnel?tunnel_id=tun-802aa7b7" [accepted]
INFO:     connection open
2026-11-17 19:45:35,109 INFO [relay] Node tunnel connected from Address(host='192.168.123.128', port=49723) (tunnel_id=tun-802aa7b7)
2026-11-17 19:45:42,413 INFO [relay] [tun-802aa7b7] Tunnel closed
```
