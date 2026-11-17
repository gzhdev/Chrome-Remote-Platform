# PoC-3 验证报告：同会话 4 实例独立 Profile、Cookie 隔离与资源占用

- **验证时间：** 2026-11-17T14:38:07+08:00
- **结论：** PASS
- **CfT 版本：** `157.0.8103.78`

## 验证结果摘要

| 实例 | 主进程 PID | 动态 CDP 端口 | `/whoami` Cookie | 进程树数 | RSS 内存 | CPU% (采样) |
|---|---:|---|---|---:|---:|---:|
| instance-1 | 23308 | `127.0.0.1:51786` | `rbp_test=user_alpha` | 11 | 619.7 MiB | 6.2% |
| instance-2 | 15356 | `127.0.0.1:64545` | `rbp_test=user_beta` | 10 | 612.2 MiB | 0.0% |
| instance-3 | 12096 | `127.0.0.1:51049` | `(none)` | 11 | 622.4 MiB | 3.1% |
| instance-4 | 22264 | `127.0.0.1:49707` | `(none)` | 11 | 613.4 MiB | 121.7% |

- **动态端口冲突检查：** 4 个实例分配端口 `[51786, 64545, 51049, 49707]`，全部唯一且仅监听 `127.0.0.1`。
- **Cookie 隔离检查：** `instance-1` 持有 `rbp_test=user_alpha`，`instance-2` 持有 `rbp_test=user_beta`，`instance-3`/`instance-4` Cookie 为空，无串 Cookie 现象。
- **汇总资源占用：** 4 实例合计 43 个子孙进程，总 RSS 约 **2467.7 MiB**（本地 `about:blank`/轻量测试页基线）。
