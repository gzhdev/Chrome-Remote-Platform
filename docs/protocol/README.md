# RBP 控制协议与 Schema 说明（V1）

本目录由 `rbp-protocol` 包通过 `uv run python -m rbp_protocol.schema_export` 自动导出，与 Pydantic v2 模型保持严格一致。

## 协议约束摘要

- **协议版本：** `1.0`（`<major>.<minor>`）。同 major 内新增可选字段向后兼容（`extra="ignore"`），major 不一致时中央在 `NODE_HELLO` 阶段以 `ERROR(PROTOCOL_VERSION_UNSUPPORTED)` 拒绝并关闭连接。
- **消息上限：** 单条控制文本帧上限 `256 KiB`（`262144` 字节），超限返回 `ERROR(MESSAGE_TOO_LARGE)`。截图与 CDP 数据不得经控制通道传输。
- **信封字段：** `protocol_version`、`type`、`message_id`、`request_id`、`node_id`、`connection_epoch`、`sent_at`、`deadline_at`（命令类 `CREATE_BROWSER` / `STOP_BROWSER` / `GET_BROWSER` / `OPEN_TUNNEL` / `CLOSE_TUNNEL` / `SCREENSHOT` 必填）、`payload`。
- **安全约束：** `OPEN_TUNNEL` payload 严禁携带 `host`、`port`、`target_port`、`url`、`ws_url`、`path`、`cdp_url` 等地址字段；Worker 仅凭 `instance_id` 解析本地 loopback CDP 地址。

## 导出的 Schema 文件

- `control-envelope.schema.json`：统一控制消息信封
- `error-response.schema.json`：REST API 统一错误体
- `payload-*.schema.json`：16 种控制消息类型各自的 Payload Schema
