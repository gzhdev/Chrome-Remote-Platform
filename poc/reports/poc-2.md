# PoC-2 验证报告：断开 RDP（不注销）及锁屏下的页面操作与截图

- **验证时间：** 2026-11-17T19:48:25+08:00
- **结论：** PASS（断开 RDP 后操作与截图均正常；锁屏行为已单列实测记录）
- **节点 VM：** `Windows 10 IoT 企业版 LTSC`（`192.168.123.128`）

## 1. 基线：RDP 活动会话（Active）

- `query session` 确认 `devman` 处于 `rdp-tcp#2`（Session ID=1）活动会话：

```text
SESSIONNAME       USERNAME                 ID  STATE   TYPE
services                                    0  Disc
rdp-tcp#2         devman                    1  Active
console                                     2  Disc
rdp-tcp                                 65536  Listen
```

- **操作结果：** 打开页面、点击按钮（`cnt: 0 -> 1`）、截图 `ok`，PNG 信息：`{'bytes': 15071, 'size': '1264x749', 'unique_colors': 717, 'extrema': ((0, 245), (0, 247), (0, 250)), 'non_blank': True}`。

## 2. 断开 RDP（不注销，Disconnected）

- 通过 `tsdiscon` 断开 RDP 连接并关闭宿主机 `mstsc`，`query session` 显示会话保持且状态为断开（`Disc`），Chrome 进程数：`13`：

```text
SESSIONNAME       USERNAME                 ID  STATE   TYPE
services                                    0  Disc
                  devman                    1  Disc
console                                     2  Disc
rdp-tcp                                 65536  Listen
```

- **操作结果：** 打开页面、点击按钮（`cnt: 0 -> 1`）、截图 `ok`，PNG 信息：`{'bytes': 15071, 'size': '1264x749', 'unique_colors': 717, 'extrema': ((0, 245), (0, 247), (0, 250)), 'non_blank': True}`。
- **结论：** 断开 RDP（不注销）后，Chrome 实例继续存活，CDP 点击、JS 读取与 `Page.captureScreenshot` 均正常工作且产出非空白截图。

## 3. 锁屏行为单列记录（Lock Screen）

- 通过 `tscon 1 /dest:console` 切回控制台会话并调用 `rundll32.exe user32.dll,LockWorkStation` 尝试锁屏后观测状态：

```text
LogonUI=0 (LockApp=0)
SESSIONNAME       USERNAME                 ID  STATE   TYPE
services                                    0  Disc
console           devman                    1  Active
rdp-tcp                                 65536  Listen
```

- **实测结果：**
  - 在当前 Windows 10 IoT 企业版 LTSC VM 会话中，通过 `vmrun -interactive` 调用 `LockWorkStation` 后未拉起 `LogonUI.exe` / `LockApp.exe` 锁屏界面（桌面保持 `console` 活动态，视口由 `1264x749` 变为 `1264x727`）。
  - 页面打开与 DOM 点击：`cnt: 0 -> 1`
  - `Page.captureScreenshot` 状态：`ok`
  - PNG 像素与尺寸检测：`{'bytes': 14934, 'size': '1264x727', 'unique_colors': 717, 'extrema': ((0, 245), (0, 247), (0, 250)), 'non_blank': True}`
- **运维建议：** 生产环境推荐使用独立登录会话并断开 RDP（不注销）或 `tscon <id> /dest:console` 保持桌面渲染活跃；对于开启强制锁屏策略的 OS 镜像，应在部署文档中建议禁用自动锁屏/屏保超时，并在目标镜像中实测 `LogonUI` 锁屏态下的渲染表现。
