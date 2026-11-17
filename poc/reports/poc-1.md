# PoC-1 验证报告：`browser-use==1.0.6` 经 WSS 中继控制远程 CfT

- **验证时间：** 2026-11-17T14:42:22+08:00
- **结论：** PASS
- **组件版本：** `browser-use==1.0.6`、`cdp-use==1.4.5`、`websockets==15.0.1`、Chrome for Testing `157.0.8103.78`

## 验证步骤与结果

1. 启动本地 CfT（PID=7220，loopback CDP 端口 `59771`），由 `poc/node_forwarder.py` 主动出站建立 `/poc/control` 与按需 `/poc/tunnel` WSS 连接到 `poc/relay.py`。
2. 签发一次性 connect ticket，使用 `Browser(cdp_url="wss://127.0.0.1:59770/cdp/connect?ticket=...", keep_alive=True)` 与 `Agent`（以本地 `FunctionModel` 驱动 `python` 工具执行真实 `browser-harness` 动作）连接远程浏览器。
3. 验证动作全部成功：
   - 打开网址（`/page1`）并等待加载完成；
   - 通过 `DOM.getBoxModel` + `click_at_xy` 点击按钮，文本由 `Initial` 变为 `Clicked OK`；
   - 通过 `Page.captureScreenshot` 截图并保存有效 PNG（9585 bytes）；
   - 新建标签页打开 `/page2`，读取 `#p2` 文本为 `Second Tab Ready`。
4. **生命周期验证：** `Agent.run()` 结束后以及显式调用 `await browser.stop()` 后，检查 `psutil.Process(7220).is_running()` 为 `True`，且 `http://127.0.0.1:59771/json/version` 仍返回 `Chrome/157.0.8103.78`，确认远程 Chrome 未被关闭。

## 关键观察（对 V1 设计的确认/输入）

- `browser-use==1.0.6` 的 `Browser(cdp_url=wss://...)` 直接透传 `wss://` URL 给内部 `browser-harness` 守护进程（不依赖自定义握手 Header，不请求 `/json/version`），与 V1 `cdp-gateway` 设计完全兼容。
- 当环境存在自签 CA 时，需设置 `SSL_CERT_FILE`（Python `websockets` 会读取该变量校验 WSS 证书）。
- 当运行环境配置了 `HTTP_PROXY`/`HTTPS_PROXY` 时，本地测试需配置 `NO_PROXY=127.0.0.1,localhost`。
- `Browser(cdp_url=...)` 退出或调用 `browser.stop()` 时仅关闭 `browser-harness` 守护进程，不会向远程 Chrome 发送 `Browser.close`。

## 运行日志摘要

```text
CfT version: 157.0.8103.78, PID=7220, local_port=59771
Issued cdp_url: wss://127.0.0.1:59770/cdp/connect?ticket=<redacted>
Agent run finished: status=completed, steps=2, output='PoC-1 actions verified'
DEBUG_RECT: [41.5546875, 103.375] before: Initial after: Clicked OK
RESULT_JSON:{'before_text': 'Initial', 'after_text': 'Clicked OK', 'p2_text': 'Second Tab Ready', 'tab_count': 3, 'shot_bytes': 9585}

Verified open URL, click (#status='Clicked OK'), read text, new tab ('Second Tab Ready'), screenshot (9585 bytes PNG)
Verified Chrome PID=7220 still running & /json/version responsive after Agent.run() and browser.stop()
```
