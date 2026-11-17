# PoC-5 验证报告：租约撤销 Fencing 与额外截图连接非干扰验证

- **验证时间：** 2026-11-17T14:39:53+08:00
- **结论：** PASS
- **组件版本：** `browser-use==1.0.6`、Chrome for Testing `157.0.8103.78`

## 1. 租约撤销与 Epoch Fencing 验证

1. 使用 `epoch=1` 票据建立旧客户端 CDP WSS 连接，执行 `Browser.getVersion` 成功。
2. 调用 `POST /poc/revoke` 将最小有效代际提升至 `min_valid_epoch=2`，中继下发 `CLOSE_TUNNEL{fence_epoch: 1}` 并主动关闭旧隧道。
3. **验证结果：**
   - 旧客户端连接被强制断开（关闭码 `4403`），后续 `send()` 抛出连接关闭异常，无法继续发送 CDP 命令；
   - 使用旧 `epoch=1` 票据重新连接 `/cdp/connect` 被网关以关闭码 `4403` 拒绝。

## 2. 额外独立截图 CDP 会话与 Browser Use 非干扰验证

1. 使用 `epoch=2` 票据通过 `Browser(cdp_url=wss://..., keep_alive=True)` 启动 `Agent`，打开页面并点击按钮（计数 `0 -> 1`）。
2. 在 Agent 执行过程中，另起一条直连本地 CfT 的独立 CDP WebSocket，对页面目标执行 `Target.attachToTarget(flatten=True)` → `Page.captureScreenshot`（不调用 `Page.bringToFront`）→ `Target.detachFromTarget`，成功采集 2 份有效 PNG（字节数 `[5180, 4966]`）。
3. 截图完成后，Browser Use Agent 继续在同一会话点击按钮，页面 URL 未变更，计数由 `1` 正常递增为 `2`。

## 结论

- 中继关闭 + `fence_epoch` 校验可有效阻断旧客户端继续发送 CDP，满足 I1 单控要求；
- 独立局部 CDP 截图（不调用 `bringToFront`）在实测中不干扰 `browser-use==1.0.6` 的已有控制会话。
