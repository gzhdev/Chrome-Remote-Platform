# RBP V1 PoC 验证汇总（已评审批准）

- **状态：** PASS（1.1–1.8 全部通过，已评审批准进入第 2 组正式工程实现）
- **冻结版本：**
  - `browser-use==1.0.6`（`cdp-use==1.4.5`、`websockets==15.0.1`）
  - Chrome for Testing Stable `157.0.8103.78`（win64）

## 各验证项进展

| 任务 | 验证项 | 状态 | 报告/产物 |
|---|---|---|---|
| 1.1 | 最小中继（`/cdp/connect?ticket=` + `/poc/tunnel` + Windows 出站转发） | PASS | [poc/README.md](../README.md)、[poc/relay.py](../relay.py)、[poc/node_forwarder.py](../node_forwarder.py) |
| 1.2 | PoC-1：`browser-use==1.0.6` `Browser(cdp_url=wss://...)` 操作与保活 | PASS | [poc-1.md](poc-1.md) |
| 1.3 | PoC-2：在 Windows 10 VM (`192.168.123.128`) 断开 RDP（不注销）后操作与截图，锁屏行为单列记录 | PASS | [poc-2.md](poc-2.md) |
| 1.4 | PoC-3：同会话 4 实例独立 Profile、Cookie 隔离、动态端口与资源 | PASS | [poc-3.md](poc-3.md) |
| 1.5 | PoC-4：在 Windows 10 VM 防火墙禁止全部入站下主动出站建立控制与数据双 WSS | PASS | [poc-4.md](poc-4.md)、[poc-4-firewall.png](assets/poc-4-firewall.png) |
| 1.6 | PoC-5：租约撤销 fencing 与额外截图会话非干扰 | PASS | [poc-5.md](poc-5.md) |
| 1.7 | PoC-6：经 Docker Nginx TLS 反向代理测试 ≥20 MiB 消息、连续截图、多标签、ping/pong 与重连 | PASS | [poc-6.md](poc-6.md)、[poc/nginx.conf](../nginx.conf) |
| 1.8 | 汇总评审与版本冻结签字 | PASS（已批准） | 本文件 |

## 实测发现与对 V1 设计的输入

1. **`browser-use==1.0.6` 兼容性确认：** `Browser(cdp_url="wss://...", keep_alive=True)` 直接由 `browser-harness` 守护进程连接浏览器级 CDP WSS，不依赖自定义握手 Header 或 `/json/version`，且 `Agent.run()` / `browser.stop()` 不会关闭远程 Chrome。
2. **TLS 与代理环境变量：** 当使用自签 CA 时，客户端与 `browser-harness` 均需配置 `SSL_CERT_FILE`；在存在 `HTTP_PROXY`/`HTTPS_PROXY` 的机器上访问本地回环测试服务需设置 `NO_PROXY=127.0.0.1,localhost`。
3. **Windows CfT 签名提示：** Chrome for Testing `win64` 二进制为未签名（`NotSigned`），在启用 SmartScreen / 应用控制策略的 Windows 节点上需提前配置信任策略或白名单（需写入 `docs/windows-node-setup.md`）。
4. **RDP 断开与锁屏：** 在真实 `rdp-tcp#` 会话断开（`tsdiscon`、`Disc` 态）后，Chrome 实例存活，CDP 点击与 `Page.captureScreenshot` 均产出非空白 PNG；在当前 VM 上通过 `vmrun` 调用 `LockWorkStation` 未拉起 `LogonUI`，生产部署文档需补充禁用自动锁屏/屏保超时建议。
5. **全入站封堵验证：** Windows VM 启用 `DefaultInboundAction=Block` 且 `AllowInboundRules=False` 后（宿主机探测 `3389` 为 `False`），节点仍可主动出站建立控制与数据两条 WSS 并完成 CDP 操作与截图。
6. **4 实例基线资源：** 空闲/轻量页面下 4 个 CfT 实例共 43 个进程、约 2467.7 MiB RSS。
7. **非破坏性截图确认：** 独立本地 CDP 会话调用 `Target.attachToTarget(flatten=True)` + `Page.captureScreenshot`（不调用 `Page.bringToFront`）+ `Target.detachFromTarget`，不会干扰正在运行的 `browser-use==1.0.6` 会话。
8. **Nginx TLS 反代与大消息：** 经 Nginx TLS 反向代理可完整传输 `21,294,096` 字节（`20.31 MiB`）`DOM.getOuterHTML` 响应、连续截图及重连；自定义 `log_format` 使用 `$uri` 可防止 query 中的 `ticket=` 写入访问日志。

## 评审签字（Task 1.8）

- **结论：** 正式冻结版本 `browser-use==1.0.6` 与 Chrome for Testing `157.0.8103.78`，现有 V1 架构与 Specs 无需回改。
- **评审签字：** `devman（用户批准）`  日期：`2026-11-17`
