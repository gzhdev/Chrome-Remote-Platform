# RBP Node Control Protocol (`v1.0`)

## 1. Overview

Workers connect **outbound** to `rbp-hub` over TLS WebSocket (`WSS`) at `/ws/v1/nodes/control` using a Bearer node credential (`rbpn_<node_id>_<secret>`). The central control plane **never** initiates inbound connections to Windows Worker nodes.

- **Protocol Version:** `"1.0"` (`SUPPORTED_MAJOR_VERSION = 1`). Same-major minor differences ignore unknown optional fields; major mismatch rejects with `PROTOCOL_VERSION_UNSUPPORTED`.
- **Max Control Frame Size:** `256 KiB` (`262144` bytes). Larger frames fail with `MESSAGE_TOO_LARGE`.
- **Command Deadlines:** Every command envelope (`CREATE_BROWSER`, `STOP_BROWSER`, `GET_BROWSER`, `OPEN_TUNNEL`, `CLOSE_TUNNEL`, `SCREENSHOT`) **must** specify `deadline_at` (RFC 3339 UTC timestamp).

## 2. Connection Handshake & Reconnection Sequence

```text
Worker                                         rbp-hub (/ws/v1/nodes/control)
  |                                              |
  |--- HTTP Upgrade + Authorization: Bearer ---> |  (1) Verify rbpn_ credential; reject 4401 if invalid/revoked/expired
  |<-- 101 Switching Protocols -----------------|
  |                                              |
  |--- NODE_HELLO -----------------------------> |  (2) Worker reports version, session, Chrome, max_instances
  |<-- NODE_WELCOME ---------------------------- |  (3) Hub increments connection_epoch, replaces old WS, node=PENDING
  |                                              |
  |--- NODE_SNAPSHOT --------------------------> |  (4) Worker reports surviving local instances & profile bindings
  |                                              |      Hub reconciles orphans / missing / generation mismatches
  |<-- SNAPSHOT_ACK ---------------------------- |  (5) Node becomes ONLINE (or DEGRADED on soft-limit breach)
  |                                              |      Hub dispatches STOP_BROWSER for any orphan instances
  |                                              |
  |--- HEARTBEAT (every 10s) ------------------> |  (6) Hub updates last_seen_at & metrics; 35s silence -> OFFLINE
  |<-- HEARTBEAT_ACK --------------------------- |
```

If any non-handshake message arrives before `NODE_SNAPSHOT` completes, the Hub returns `ERROR` (`HANDSHAKE_INCOMPLETE`) and closes the socket.

## 3. Envelope Format & Validated Message Examples

Every control-plane frame follows `ControlEnvelope`:

```json
{
  "protocol_version": "1.0",
  "type": "NODE_HELLO",
  "message_id": "11111111-1111-4111-8111-111111111111",
  "request_id": "hello-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 0,
  "sent_at": "2026-11-18T00:00:00Z",
  "deadline_at": null,
  "payload": {
    "worker_version": "0.1.0",
    "protocol_version": "1.0",
    "os_version": "Windows-10-10.0.19045",
    "windows_session_id": 1,
    "windows_username": "devman",
    "interactive_session": true,
    "chrome_version": "157.0.8103.78",
    "max_instances": 4,
    "cpu_cores": 8,
    "total_memory_mb": 16384
  }
}
```

### `NODE_WELCOME`

```json
{
  "protocol_version": "1.0",
  "type": "NODE_WELCOME",
  "message_id": "22222222-2222-4222-8222-222222222222",
  "request_id": "hello-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 1,
  "sent_at": "2026-11-18T00:00:01Z",
  "deadline_at": null,
  "payload": {
    "assigned_node_id": "node-123456789abc",
    "connection_epoch": 1,
    "heartbeat_interval_seconds": 10,
    "offline_after_seconds": 35,
    "server_time": "2026-11-18T00:00:01Z",
    "max_control_message_bytes": 262144
  }
}
```

### `NODE_SNAPSHOT`

```json
{
  "protocol_version": "1.0",
  "type": "NODE_SNAPSHOT",
  "message_id": "33333333-3333-4333-8333-333333333333",
  "request_id": "snap-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 1,
  "sent_at": "2026-11-18T00:00:01Z",
  "deadline_at": null,
  "payload": {
    "instances": [
      {
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "profile_mode": "persistent",
        "state": "READY",
        "generation": 1,
        "fenced_epoch": 0,
        "last_error": null
      }
    ],
    "profile_bindings": ["prof-1"]
  }
}
```

### `HEARTBEAT`

```json
{
  "protocol_version": "1.0",
  "type": "HEARTBEAT",
  "message_id": "44444444-4444-4444-8444-444444444444",
  "request_id": "hb-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 1,
  "sent_at": "2026-11-18T00:00:11Z",
  "deadline_at": null,
  "payload": {
    "cpu_percent": 12.5,
    "memory_used_mb": 4096,
    "memory_available_mb": 12288,
    "disk_free_mb": 65536,
    "disk_free_percent": 50.0,
    "instance_count": 1,
    "max_instances": 4,
    "interactive_session": true,
    "instance_states": {"READY": 1}
  }
}
```

### `CREATE_BROWSER` & `COMMAND_RESULT`

```json
{
  "protocol_version": "1.0",
  "type": "CREATE_BROWSER",
  "message_id": "55555555-5555-4555-8555-555555555555",
  "request_id": "cmd-create-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 1,
  "sent_at": "2026-11-18T00:00:12Z",
  "deadline_at": "2026-11-18T00:00:42Z",
  "payload": {
    "instance_id": "inst-2",
    "profile_id": "prof-2",
    "profile_mode": "ephemeral",
    "lease_epoch": 1
  }
}
```

```json
{
  "protocol_version": "1.0",
  "type": "COMMAND_RESULT",
  "message_id": "66666666-6666-4666-8666-666666666666",
  "request_id": "cmd-create-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 1,
  "sent_at": "2026-11-18T00:00:14Z",
  "deadline_at": null,
  "payload": {
    "ok": true,
    "command_type": "CREATE_BROWSER",
    "error_code": null,
    "error_message": null,
    "data": {"generation": 1}
  }
}
```

### `ROTATE_CREDENTIAL`

Worker requests credential rotation before expiration; Hub issues a new `rbpn_` credential, sets `grace_until` (default 300s) on the prior credential, and replies with `COMMAND_RESULT`:

```json
{
  "protocol_version": "1.0",
  "type": "ROTATE_CREDENTIAL",
  "message_id": "77777777-7777-4777-8777-777777777777",
  "request_id": "rot-1",
  "node_id": "node-123456789abc",
  "connection_epoch": 1,
  "sent_at": "2026-11-18T00:01:00Z",
  "deadline_at": null,
  "payload": {
    "reason": "expiring"
  }
}
```

## 4. Error Codes

| Code | Meaning | WebSocket Close / HTTP Action |
|---|---|---|
| `UNAUTHENTICATED` | Missing, malformed, revoked, or expired `rbpn_` credential | WS close `4401` |
| `PROTOCOL_VERSION_UNSUPPORTED` | Unsupported major version (not `1.x`) | `ERROR` + WS close `1008` |
| `HANDSHAKE_INCOMPLETE` | Unexpected frame or timeout before `SNAPSHOT_ACK` | `ERROR` + WS close `1008` / `4408` |
| `PROTOCOL_INVALID` | Malformed JSON or schema validation error | `ERROR` |
| `UNKNOWN_TYPE` | Unrecognized message `type` | `ERROR` |
| `MESSAGE_TOO_LARGE` | Frame exceeds 256 KiB | `ERROR` |
| `NODE_OFFLINE` | Node disconnected or Hub unreachable | HTTP `503` |
| `DEADLINE_EXCEEDED` | Command timed out waiting for `COMMAND_RESULT`; triggers reconciliation | HTTP `504` |
| `STALE_EPOCH` | Message or connection superseded by a higher `connection_epoch` | Dropped / WS close `4409` |
