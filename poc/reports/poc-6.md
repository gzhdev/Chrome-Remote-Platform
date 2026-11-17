# PoC-6 验证报告：长 CDP 消息、连续截图、多标签页、Ping/Pong 与断线重连

- **验证时间：** 2026-11-17T16:40:37+08:00
- **测试通道：** Nginx TLS 反向代理
- **结论：** PASS
- **CfT 版本：** `157.0.8103.78`

## 测试项与结果

1. **WebSocket Ping/Pong：** 发送 `ping(b"rbp-poc6")` 在 5s 内收到 `pong`。
2. **多标签页：** 创建 `/big` 与 `/tab2` 两个页面目标均成功。
3. **长 CDP 消息（≥ 20 MiB）：** 调用 `DOM.getOuterHTML` 完整接收 `21294096` 字节（`20.31 MiB`）。
4. **连续截图：** 连续执行 5 次 `Page.captureScreenshot`，均返回有效 PNG（字节数 `[42463, 42463, 42463, 42463, 42463]`）。
5. **断线重连：** 主动断开第一条 CDP WSS 后，申请新票据重连 `/cdp/connect`，`Target.getTargets` 确认 `/big` 与 `/tab2` 均存活。

## Nginx 访问日志脱敏检查

```text
/docker-entrypoint.sh: /docker-entrypoint.d/ is not empty, will attempt to perform configuration
/docker-entrypoint.sh: Looking for shell scripts in /docker-entrypoint.d/
/docker-entrypoint.sh: Launching /docker-entrypoint.d/10-listen-on-ipv6-by-default.sh
10-listen-on-ipv6-by-default.sh: info: Getting the checksum of /etc/nginx/conf.d/default.conf
10-listen-on-ipv6-by-default.sh: info: /etc/nginx/conf.d/default.conf differs from the packaged version
/docker-entrypoint.sh: Sourcing /docker-entrypoint.d/15-local-resolvers.envsh
/docker-entrypoint.sh: Launching /docker-entrypoint.d/20-envsubst-on-templates.sh
/docker-entrypoint.sh: Launching /docker-entrypoint.d/30-tune-worker-processes.sh
/docker-entrypoint.sh: Configuration complete; ready for start up
172.17.0.1 - - [17/Nov/2026:08:40:14 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:14 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:15 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:15 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:15 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:15 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:16 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:16 +0000] "GET /healthz HTTP/1.1" 200 99 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:16 +0000] "GET /healthz HTTP/1.1" 200 98 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:16 +0000] "POST /poc/tickets HTTP/1.1" 200 72 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:33 +0000] "GET /cdp/connect HTTP/1.1" 101 216158 "-" "Python/3.13 websockets/15.0.1"
172.17.0.1 - - [17/Nov/2026:08:40:33 +0000] "GET /poc/tunnel HTTP/1.1" 101 404 "-" "Python/3.13 websockets/15.0.1"
172.17.0.1 - - [17/Nov/2026:08:40:33 +0000] "POST /poc/tickets HTTP/1.1" 200 72 "-" "python-httpx/0.28.1"
172.17.0.1 - - [17/Nov/2026:08:40:37 +0000] "GET /cdp/connect HTTP/1.1" 101 550 "-" "Python/3.13 websockets/15.0.1"
172.17.0.1 - - [17/Nov/2026:08:40:37 +0000] "GET /poc/tunnel HTTP/1.1" 101 53 "-" "Python/3.13 websockets/15.0.1"
2026/11/17 08:40:14 [error] 30#30: *1 connect() to [fdc4:f303:9324::254]:60187 failed (101: Network unreachable) while connecting to upstream, client: 172.17.0.1, server: localhost, request: "GET /healthz HTTP/1.1", upstream: "http://[fdc4:f303:9324::254]:60187/healthz", host: "localhost:60188"
2026/11/17 08:40:37 [error] 30#30: *23 connect() to [fdc4:f303:9324::254]:60187 failed (101: Network unreachable) while connecting to upstream, client: 172.17.0.1, server: localhost, request: "GET /poc/tunnel?tunnel_id=tun-fdf0112b HTTP/1.1", upstream: "http://[fdc4:f303:9324::254]:60187/poc/tunnel?tunnel_id=tun-fdf0112b", host: "localhost:60188"
```
