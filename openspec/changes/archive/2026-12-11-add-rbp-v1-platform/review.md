# RBP v1 平台审查结果

## 第三十二轮审查（最新复审）

复审了提交 `5e8a212` 上当前工作区针对第三十一轮的修复。第三十一轮的 DNS 回调死锁、首次重试和默认查询参数用例均已通过。本轮发现 3 项 P2，均已在本地复现。

### P2

- **两次超时仍可让 DNS 恢复后的轮询失败。** 两条旧解析会继续占用线程池。即使 DNS 已恢复，第三次截图也发不出元数据 GET。现有回归测试在第三次请求前主动放行了旧解析，因此没有覆盖这个场景。 [DNS 线程池](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L207) · [回归用例](../../../packages/rbp-sdk/tests/test_sdk.py#L1717)
- **一个轮询超时会连带取消另一个仍有时间预算的轮询。** 当共享的 DNS 查询仍在队列中，首个轮询超时会取消底层 `Future`，取消随后传给其他等待者。实测线程恢复空闲后，较长时限的轮询也没能继续。应分别管理每个等待者的取消状态。 [DNS 结果转发](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L321)
- **轮询收到的 `Set-Cookie` 没有传回原客户端。** 异步轮询会复制原客户端的 Cookie，但响应只更新副本，图片下载仍用原客户端。实测元数据已返回 `COMPLETED`，下载却因缺少新 Cookie 返回 403。同一服务使用共享同步客户端时下载成功。 [轮询客户端](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L545) · [图片下载](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L978)

### 审查验证结果

- 协议、SDK 和控制端测试共 242 项通过。本轮未运行两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第三十一轮审查

复审了提交 `5e8a212` 上当前工作区针对第三十轮的修复。本轮发现 1 项 P1 和 2 项 P2，均已在本地复现。**建议先修复 DNS 死锁再合入。**

### P1

- **DNS 合并可能让截图轮询和 `RbpClient.close()` 永久阻塞。** 代码持有条件锁时注册完成回调。如果 DNS 恰好在状态检查和注册之间完成，回调会立即在当前线程执行，并试图再次获取同一把锁。控制线程顺序后，已复现第二次轮询提交和客户端关闭同时卡住。应在释放锁后注册可能同步执行的回调。 [DNS 回调注册](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L279)

### P2

- **DNS 恢复后的第一次重试仍会超时。** 首次轮询超时后，底层解析仍在运行。下一次轮询会复用这次旧解析，即使另一个线程空闲。实测 DNS 恢复后，第二次截图没有发出元数据 GET，第三次启动新的解析后才成功。应避免让新请求继续等待已经超出上次轮询时限的解析。 [DNS 复用](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L279)
- **截图轮询丢失调用方配置的查询参数。** 直接传给 `BrowserSession` 的 HTTPX 客户端可以配置默认 `params`，但轮询新建的异步客户端没有继承它们。实测截图 POST 携带 `tenant=alpha` 并成功，随后元数据 GET 丢失该参数并收到 404。应保留原客户端的请求配置。 [轮询客户端构造](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L516)

### 审查验证结果

- 协议、SDK 和控制端测试共 241 项通过，Worker 停止相关测试 6 项通过。本轮未运行两项真实 Chrome 端到端用例。
- 真实 HTTP/2 本地验证通过。慢轮询超时后，另一条连接上的轮询正常完成。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第三十轮审查

复审了提交 `5e8a212` 上当前工作区针对第二十九轮的修复。本轮发现 1 项 P1 和 3 项 P2，均已在本地复现。**建议先修复旧 Worker 兼容路径的目录误删问题再合入。**

### P1

- **混合版本部署仍可能删除正在使用的 Profile。** 控制端对 1.0 Worker 将 `profile_id` 当作 `instance_id` 发送。旧 Worker 查不到对应实例时，会直接删除目录，跳过本地 Profile 锁检查。用 `5e8a212` 的 Worker 验证时，另一个持锁实例仍显示 `READY`，目录却已被删除。无法确认 Worker 会检查本地锁时，应保留待清理状态。 [兼容清理分支](../../../services/control-server/src/rbp_control/leases/service.py#L78)

### P2

- **创建取消时，旧 Worker 的停止回执仍可能被当作目录删除成功。** 调度器传入 `allow_legacy_instance_stop_confirm=True`。旧 Worker 缺少实例记录时会返回停止成功，但实际 Profile 目录仍在。实测该分支仍确认目录已删除，导致后续清理被跳过。应在收到目录删除确认前保留 `DELETING`。 [调度清理](../../../services/control-server/src/rbp_control/scheduling/service.py#L1206) · [回执判定](../../../services/control-server/src/rbp_control/leases/service.py#L147)
- **取消一次截图轮询会中断同一 HTTP/2 连接上的其他请求。** 超时处理找到带标记的请求后关闭整条连接。用同一连接上的两个 HTTP/2 流验证时，慢轮询超时使原本能完成的另一个请求收到 `ReadError`。取消应只作用于目标流，或将轮询放在独立连接上。 [连接关闭逻辑](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L78)
- **显式 `HTTPTransport` 的慢 DNS 仍会耗尽轮询线程。** DNS 尚未返回时，连接对象还没有可关闭的套接字。两次轮询超时后，两个线程仍被占用。实测 DNS 恢复后发起的第三次截图连元数据 GET 都没发出。连接建立阶段也需要纳入取消设计。 [超时取消](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L508)

### 审查验证结果

- 协议、SDK 和控制端测试共 239 项通过，Worker 停止相关测试 6 项通过。本轮未运行两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十九轮审查

复审了提交 `5e8a212` 上当前工作区针对第二十八轮的修复。本轮发现 1 项 P1 和 3 项 P2，均已在本地复现。**建议先修复目录误删再合入。**

### P1

- **清理旧实例时可能删掉另一实例正在使用的 Profile。** Worker 找不到命令中的 `instance_id` 时，会直接按 `profile_id` 删除目录。实测即使另一个 `READY` 实例持有该 Profile 的本地锁，目录仍被删除，实例仍显示为 `READY`。应在删除前检查 Profile 锁，并与同一 Profile 的实例启动互斥。 [Worker 停止逻辑](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1225)

### P2

- **新控制端搭配旧 Worker 时，目录仍可能被误报为已删除。** 旧 Worker 会忽略新增的 `profile_id`。历史实例记录缺失时，它仍按 `instance_id` 查找目录并返回成功。用 `5e8a212` 的协议解析器和 Worker 验证后，实际 Profile 目录仍在。控制端应根据 Worker 能力选择清理方式，并在无法确认目录已删除时保留 `DELETING`。 [清理命令](../../../services/control-server/src/rbp_control/leases/service.py#L850) · [协议兼容规则](../../../packages/rbp-protocol/src/rbp_protocol/messages.py#L21)
- **同步 transport 的超时请求仍会占满轮询线程。** 调用方按时收到超时，但已开始的同步 I/O 会继续运行。实测两次慢响应超时后，第三次截图未能发出元数据 GET，即使服务端已能正常响应。应让可取消的 transport 在超时时中断底层请求，并明确不可取消的 transport 会继续占用线程。 [同步轮询执行](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L424) · [超时处理](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L454)
- **直接构造公开的 `BrowserSession` 仍会绕过总时限。** 这条路径在完整 GET 返回后才检查截止时间。实测配置为 160 ms 的轮询在约 507 ms 后才报超时。应让直接构造的会话采用相同的轮询时限。 [会话轮询](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L609)

### 审查验证结果

- 协议、SDK 和控制端测试共 237 项通过，Worker 停止相关测试 5 项通过。本轮排除了两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十八轮审查

复审了提交 `5e8a212` 上当前工作区针对第二十七轮的修复。第二十七轮新增的回归用例全部通过。本轮发现 3 项 P2，均已在本地复现。

### P2

- **Profile 目录仍存在时，中央可能标记为 `DELETED`。** 如果 Worker 的本地实例记录丢失，清理扫描仍发送历史 `instance_id`。Worker 找不到这条记录时，会按该 ID 删除目录并返回成功，而实际目录以 `profile_id` 命名。用真实 Worker 停止逻辑验证后，中央状态已变为 `DELETED`，原目录仍在。目录清理命令应显式传递 `profile_id`。 [清理扫描](../../../services/control-server/src/rbp_control/leases/service.py#L847) · [Worker 停止逻辑](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1223)
- **显式传入同步 HTTP transport 时，截图仍可超出总时限。** 这条路径要等 `stream()` 收齐响应头才检查截止时间。使用 `httpx.HTTPTransport()` 连接缓慢发送响应头的本地服务时，设定为 200 ms 的轮询在约 561 ms 后才返回超时。应让这条路径遵守相同的轮询截止时间。 [同步 transport 轮询](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L328)
- **关闭客户端与任务入队并发时，轮询可能一直等到超时。** 提交在释放状态锁后才入队，关闭操作可抢先让全部线程退出。剩下的 `Future` 既未完成也未取消。控制并发顺序后，调用方在 `close()` 返回后仍等了约 655 ms，直到轮询自身超时。应让关闭判定和入队保持原子性，并在关闭时取消尚未执行的任务。 [任务提交](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L116) · [线程池关闭](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L143)

### 审查验证结果

- 协议、SDK 和控制端测试共 235 项通过，本轮排除两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十七轮审查

复审了提交 `5e8a212` 上当前工作区针对第二十六轮的修复。本轮发现 3 项 P2，均已在本地复现。

### P2

- **Profile 可能一直停在 `DELETING`。** Worker 已上报 `STOPPED` 时，如果重启流程没收到停止命令的回执，仍会把实例的 `cleanup_pending` 设为 `True`。随后删除 Profile 时，清理扫描跳过 `STOPPED` 实例，又因 `cleanup_pending` 阻止目录清理。实测节点恢复在线后，两轮扫描都没有发送清理命令。应保留已确认的停止状态，并让目录清理可以独立重试。 [重启错误处理](../../../services/control-server/src/rbp_control/instances/router.py#L424) · [清理扫描](../../../services/control-server/src/rbp_control/leases/service.py#L799)
- **同步截图轮询仍可能在截止后发出请求。** 代码先计算剩余时间，再同步创建 `AsyncClient`，随后用初始化前的预算发起 GET。模拟证书上下文初始化变慢时，200 ms 的轮询在约 449 ms 后才报超时，并且已发出 GET。应在发请求前重算预算，并让总时限覆盖客户端初始化。 [同步轮询](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L195)
- **慢 DNS 仍会拖延 Python 进程退出。** `RbpClient.close()` 可以先返回，但 `ThreadPoolExecutor` 的解析线程仍会在解释器退出时被等待。独立进程中，客户端约 0.27 s 关闭，退出处理直到 DNS 在约 1.42 s 返回后才开始。应让未完成的解析工作与进程退出解耦。 [DNS 线程池](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L59) · [关闭逻辑](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L150)

### 审查验证结果

- 协议、SDK 和控制端测试共 233 项通过，本轮排除两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十六轮审查

复审了提交 `5e8a212` 上当前工作区针对第二十五轮的修复。本轮发现 1 项 P1 和 2 项 P2，均已在本地复现。**建议暂缓合入。**

### P1

- **管理员重启实例仍可与节点快照对账死锁。** 重启先锁实例，再锁节点。快照对账先锁节点，再锁实例。并发调用实际重启入口和快照服务时，PostgreSQL 返回 `40P01`。应统一加锁顺序，并在取得锁后重新检查实例状态。 [重启入口](../../../services/control-server/src/rbp_control/instances/router.py#L364) · [快照对账](../../../services/control-server/src/rbp_control/nodes/service.py#L479)

### P2

- **清理扫描会在 Worker 确认停止前把临时 Profile 标为 `DELETED`。** 创建期间进入 Drain 后，调度先保存 `STOPPING` 和 `DELETING`。如果节点随后离线，扫描器会跳过实例清理，却因临时 Profile 的 `home_node_id` 为空而直接将其标为已删除。实测没有收到停止回执，实例仍在 `STOPPING`。扫描器应先检查关联实例，确认清理完成后再更新 Profile 状态。 [调度清理](../../../services/control-server/src/rbp_control/scheduling/service.py#L1189) · [清理扫描](../../../services/control-server/src/rbp_control/leases/service.py#L795)
- **DNS 解析仍可拖过同步截图轮询的总时限。** `asyncio.wait_for()` 到期后，`asyncio.run()` 退出时仍会等待默认线程池中的系统 DNS 查询。模拟慢 DNS 时，配置为 150 ms 的轮询在约 2.55 s 后才返回超时。应让调用方的等待时限独立于 DNS 清理，并限制仍在运行的解析任务数量。 [同步轮询](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L135)

### 审查验证结果

- 协议、SDK 和控制端测试共 231 项通过，本轮排除两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十五轮审查

复审了提交 `5e8a212` 上当前工作区针对第二十四轮的修复。本轮发现 2 项 P1 和 1 项 P2，均已在本地复现。**建议暂缓合入。**

### P1

- **重复释放租约仍可与节点快照对账死锁。** 租约已处于 `RELEASING` 或 `REVOKING` 时，释放和撤销入口会持有 `Lease` 锁，再进入 `complete_lease_fencing()` 等待实例锁。快照对账按相反顺序加锁。用实际释放入口复现了 PostgreSQL `40P01`。应让所有入口遵循同一锁顺序，或在进入隔离确认前结束持有租约锁的事务。 [释放入口](../../../services/control-server/src/rbp_control/leases/service.py#L385) · [快照对账](../../../services/control-server/src/rbp_control/nodes/service.py#L503)
- **临时实例清理会挡住自己等待的 Worker 回执。** 节点在创建期间进入 Drain 时，调度事务持有 `Node` 行锁并等待 `STOP_BROWSER`。Hub 处理回执时也需要同一把锁，导致命令超时，实例留在 `STOPPING` 等待后续清理。已用实际调度路径和独立 PostgreSQL 会话复现。应先提交待清理状态并释放行锁，再发送停止命令。 [调度清理](../../../services/control-server/src/rbp_control/scheduling/service.py#L1181) · [回执处理](../../../services/control-server/src/rbp_control/hub/control_ws.py#L423)

### P2

- **同步截图超时后，底层请求仍在运行。** 调用方按时收到 `CaptureTimeoutError`，但取消标志要等 HTTP 请求交回控制权后才会被读取。用本地 HTTP 服务缓慢返回响应头时，连续三次超时后，即使关闭 `RbpClient`，仍有三个轮询线程存活。应让超时取消底层 I/O，并限制在途轮询数量。 [轮询实现](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L152) · [客户端关闭](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L383)

### 审查验证结果

- 协议、SDK 和控制端测试共 230 项通过，本轮排除两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十四轮审查

复审范围为提交 `5e8a212` 上当前工作区针对第二十三轮发现的修复。新增回归用例均通过。本轮仍有 2 项 P1 和 2 项 P2，**建议暂缓合入。**

### P1

- **节点快照对账与租约释放仍可死锁。** 快照先锁 `BrowserInstance`，再更新关联的 `Lease`。租约释放和后台重试则先锁 `Lease`，再锁 `BrowserInstance`。用两条 PostgreSQL 事务调用实际服务函数，已复现 `40P01`。应统一两条路径的加锁顺序。 [节点快照](../../../services/control-server/src/rbp_control/nodes/service.py#L503) · [租约释放确认](../../../services/control-server/src/rbp_control/leases/service.py#L217)
- **凭据吊销后，旧连接仍能完成在途命令。** 断开 RPC 失败时，Hub 会在收到下一条心跳或实例事件时校验数据库代际，但 `COMMAND_RESULT` 仍只按注册表中的代际匹配。旧连接若先返回命令结果，中央仍可能据此确认租约隔离已完成。应把命令结果的有效性绑定到数据库中的连接代际。 [命令回执](../../../services/control-server/src/rbp_control/hub/control_ws.py#L423) · [隔离结果处理](../../../services/control-server/src/rbp_control/leases/service.py#L250)

### P2

- **同步申请持锁等待，阻碍它正在等待的租约释放。** 发现 Profile 仍有租约后，申请会进入重试休眠，同时持有实例和节点行锁。并发释放无法锁定该实例完成隔离，直到同步等待结束。已用 PostgreSQL `NOWAIT` 确认实例锁在休眠期间仍被持有。应在每次重试休眠前结束当前事务。 [实例检查](../../../services/control-server/src/rbp_control/scheduling/service.py#L575) · [同步重试](../../../services/control-server/src/rbp_control/scheduling/service.py#L1347)
- **同步截图轮询仍可能超过设定时限。** 流式读取会拒绝迟到的结果，但 `stream()` 要等完整响应头到达后才会交回控制权。本地服务逐段返回响应头时，设定为 0.200 秒的轮询在 0.565 秒后才抛出超时。总时限需要覆盖连接、响应头和响应体。 [同步截图轮询](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L172)

### 审查验证结果

- 协议、SDK 和控制端测试共 228 项通过，本轮排除两项真实 Chrome 端到端用例。
- Ruff、mypy 和 `git diff --check` 均通过。

## 第二十三轮审查

审查范围为提交 `5e8a212` 及当前工作区的修复。**建议暂缓合入。**

### P1

- **有空闲容量时，新申请可能返回 500，排队调度也可能中断。** 当节点只剩一个空位且已有等待请求时，新申请会回滚并准备入队。随后读取已被 SQLAlchemy 标记为过期的 `ctx.principal.id` 会触发 `MissingGreenlet`，使请求返回 500。排队调度也会在回滚后读取 `req_row.id`，中断本轮处理。两条路径均已在本地 PostgreSQL 复现。应在分配前保存标量 ID，回滚后显式重新查询。 [同步申请](../../../services/control-server/src/rbp_control/scheduling/service.py#L1374) · [排队调度](../../../services/control-server/src/rbp_control/scheduling/service.py#L1506)
- **吊销凭据后，断开 RPC 失败会让旧连接继续修改实例和租约。** 吊销事务推进了数据库中的 `connection_epoch`，但 `INSTANCE_EVENT` 仍只按节点 ID 和实例代际更新记录。旧连接的心跳会刷新 Hub 的内存心跳时间，即使数据库已拒绝写入，连接也会继续留在注册表。应在旧代际被拒绝时注销连接，并在写入实例事件时校验数据库中的连接代际。 [吊销入口](../../../services/control-server/src/rbp_control/nodes/router.py#L342) · [实例事件](../../../services/control-server/src/rbp_control/hub/control_ws.py#L472) · [节点凭据生命周期](specs/node-registry/spec.md#L27-L36)

### P2

- **仍在发送心跳的节点可能一直停在 `OFFLINE`。** 当数据库中的心跳记录落后，但 Hub 仍收到心跳时，扫描器会将节点标为离线并保留 WebSocket。后续心跳即使代际正确也会被丢弃，节点无法恢复调度。已在本地 PostgreSQL 复现。离线扫描应在写入时重新检查心跳时间，并为仍有效的连接保留恢复路径。 [心跳更新](../../../services/control-server/src/rbp_control/nodes/service.py#L728) · [离线扫描](../../../services/control-server/src/rbp_control/nodes/service.py#L804)
- **节点重连对账和实例复用仍有相反的加锁顺序。** 复用先锁实例，再锁节点。快照对账先锁节点，再更新实例。若恰好处理同一实例，PostgreSQL 可中止其中一个事务，导致申请或握手失败。应统一两条路径的加锁顺序，并在锁内复查状态。 [实例复用](../../../services/control-server/src/rbp_control/scheduling/service.py#L546-L583) · [快照对账](../../../services/control-server/src/rbp_control/nodes/service.py#L469-L551)
- **同步 SDK 的截图轮询仍可能超出总时限并返回成功。** HTTPX 的读取超时按每次读取计算。用本地 HTTP 服务分段返回元数据时，`poll_timeout_seconds=0.35` 的调用在约 1.12 秒后仍返回了截图。应按单调时钟约束整个轮询请求，并拒绝截止后收到的结果。 [同步截图轮询](../../../packages/rbp-sdk/src/rbp_sdk/sync_client.py#L152-L178)

### 审查验证结果

- Python 首轮测试 302 项通过。
- 4 项真实浏览器用例的失败在 `5e8a212` 上同样复现，涉及 SDK 与 Browser Use 端到端流程、截图流程中的页面目标查询、Worker 实例崩溃恢复及基准测试。另有一项节点注册与凭据轮换测试在单独复跑时通过。
- 控制台 5 项单测、Lint、类型检查和生产构建均通过。

## 第二十二轮审查

合并审查上次提交与未提交变更后，节点凭据吊销仍有竞态，排队与同步调度也可能发生数据库死锁，建议修复后再合入。

### P1

- **关闭节点凭据复验与连接注册之间的竞态。** `begin_node_connection()` 在数据库锁内复验凭据，但提交后才注册 WebSocket。如果吊销发生在两者之间，断开操作找不到新连接。吊销也没有推进 `connection_epoch`，随后的 `reconcile_node_snapshot()` 仍可把节点从 `OFFLINE` 改回 `ONLINE`。应让吊销同时使待注册握手失效，并在快照生效前校验连接代际。 [源码](../../../services/control-server/src/rbp_control/hub/control_ws.py#L223-L233) · [节点凭据吊销要求](specs/node-registry/spec.md#L27-L28)
- **统一排队调度和同步调度的加锁顺序。** 当同一主体的排队申请和同步申请同时尝试复用同一空闲 Profile 时，排队预检先锁 `Principal`，再由 `_attempt_allocate_once()` 锁 `BrowserProfile`。同步路径先锁 Profile，再锁 Principal。两个事务会互相等待，PostgreSQL 会中止其中一个，而当前路径没有捕获并重试死锁。应让排队预检不持有最终授予锁，或统一两条路径的锁顺序。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L1266-L1274)

### P2

- **在取得凭据锁后重新判断过期时间。** 最终授予在调用 `_verify_grant_auth()` 前就计算了 `grant_now`。如果主体锁被另一笔事务持有，且申请所用的 API Key 或控制台会话在等待期间到期，锁内读取虽能看到最新记录，却仍用等待前的时间判断有效性，最终可能授予新租约。应在取得凭据锁后重新读取时钟，再检查凭据及排队请求的截止时间。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L112-L120) · [凭据过期要求](specs/access-control/spec.md#L60-L61)
- **在候选节点回滚后重新加载 Profile。** 候选节点在加锁复查时失去调度资格，或容量刚好被占满时，`rollback()` 会使会话里的全部 ORM 对象过期，不只是 `locked_node`。下一轮仍直接读取 `profile.home_node_id`，因此指定持久 Profile 的申请会抛出 `MissingGreenlet`，无法检查下一个候选节点。回滚还释放了此前的 Profile 锁。应在新事务中用标量 ID 重新加载并校验 Profile。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L621-L628)
- **不要让同步申请插队获取同一资源。** 旧申请已经处于 `WAITING` 时，如果其 Profile 刚释放，而队列调度尚未运行，新到的同步请求会直接调用 `_attempt_allocate_once()` 抢占该实例。旧请求因此继续等待，甚至超时。队列内部按创建时间排序无法防止这种插队。应让同步分配也检查同一资源上更早的等待请求。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L1098-L1105) · [FIFO 要求](specs/browser-scheduling/spec.md#L99-L104)
- **轮换成功后让控制连接使用新凭据。** Worker 收到轮换结果后会保存新凭据，但保留当前 WebSocket。Hub 在后续每次轮换时继续校验握手时捕获的 `auth_cred_hash`。如果控制连接一直未断，到第二次轮换时，首次握手凭据的宽限期早已结束，Hub 会拒绝正常轮换并以 4401 断开节点。应在新凭据保存后主动重新认证，或定义连接凭据的安全交接。 [源码](../../../services/control-server/src/rbp_control/hub/control_ws.py#L395-L399) · [节点凭据生命周期](specs/node-registry/spec.md#L27-L32)
- **以条件更新标记截图超时。** `fetch_capture_meta()` 和 `purge_expired_captures()` 都先读取 `PENDING`，再无条件写入 `FAILED`。如果上传在令牌过期前已被接收，但在超时检查读到旧状态之后才提交，它写入的 `COMPLETED` 会被覆盖，导致已保存的 PNG 无法下载。并发删除写入的 `EXPIRED` 也可能被覆盖。应仅在数据库中的当前状态仍为 `PENDING` 时标记超时，并在更新未命中时读取实际状态。 [源码](../../../services/control-server/src/rbp_control/captures/service.py#L387-L390) · [截图下载与删除要求](specs/browser-screenshots/spec.md#L67-L75)
- **按实际宽限截止时间授权截图。** 租约扫描延迟时，超过宽限截止时间的租约仍可能存为 `ACTIVE` 或 `GRACE`。CDP 网关已按时间拒绝这种租约，但截图创建和上传仍只检查状态，因此原租户在扫描纠正状态前仍能发起截图并接收结果。应在两个环节使用与 CDP 网关一致的有效期判定，同时保留管理员的授权例外。 [源码](../../../services/control-server/src/rbp_control/captures/service.py#L139-L142) · [截图授权要求](specs/browser-screenshots/spec.md#L31-L36)
- **将截图轮询截止时间应用到 HTTP 请求。** 同步和异步 SDK 都只在休眠前检查剩余时间。若剩余时间短于轮询间隔，代码会睡到截止时间后仍发出一次 GET。该请求使用独立的 HTTP 超时，甚至可能在截止后仍返回截图成功。应在休眠后重新检查剩余预算，并限制正在执行的轮询请求，使 `poll_timeout_seconds` 真正约束总轮询时间。 [源码](../../../packages/rbp-sdk/src/rbp_sdk/async_client.py#L132-L140)
- **在直接返回的 Response 上续期会话 Cookie。** 会话依赖把续期 Cookie 写到 FastAPI 注入的临时 `Response` 上，但截图下载直接构造并返回另一个 `Response`，框架不会合并这些响应头。只通过控制台会话下载截图的客户端可能仍在首次登录的 Cookie 截止时间被登出，尽管服务端会话一直在续期。应把续期头应用到实际发送的响应，同时保留登出清除 Cookie 的行为。 [源码](../../../services/control-server/src/rbp_control/auth/dependencies.py#L96-L101) · [控制台空闲过期要求](specs/access-control/spec.md#L78-L79)
- **校验实际传给 pg_restore 的备份文件。** `backup-pg.sh` 把备份时的路径写入 `.sha256`，而 `sha256sum -c` 校验的是那个路径。将备份和校验文件一起迁往灾备主机或不同目录后，原路径不存在会导致恢复中止。若原文件仍在，则可能校验原件却恢复未经校验的副本。应使用校验文件中的摘要检查实际传给 `pg_restore` 的文件。 [源码](../../../deploy/scripts/restore-pg.sh#L13-L15)
- **在升级和回滚命令中使用实际注册的任务名。** Windows 安装脚本注册的是 `RBP-Browser-Worker`，但升级和回滚手册使用 `RBP-Worker`。按默认安装操作时，手册里的命令不会停止或启动实际 Worker。若管理员继续升级，就可能在旧 Worker 和 Chrome 仍运行时替换文件。应让运行手册使用安装脚本所注册的名称。 [源码](../../../docs/operations.md#L53-L58)

### P3

- **忽略工作区中的 pytest 浏览器产物。** 当前未提交的 `pytest-of-devman/` 下有 375 个未忽略文件，包括 Chrome 用户数据目录、缓存和 Worker 数据库。运行 `git add -A` 会将这些本地运行数据一并暂存。建议忽略这个测试输出目录，或把 pytest 的临时目录配置到仓库外。 [源码](../../../.gitignore#L246-L250)

### 审查验证结果

- Python 测试 299 项通过。
- 一项 SDK 端到端测试和前端测试启动因本地目录权限受阻，未将这些环境错误归因于补丁。

## 第二十一轮审查

**暂不建议合入。** 本轮记录 6 条 P1、16 条 P2。阻塞性问题集中在租约与节点凭据撤销、临时实例清理和截图隔离。

### P1

- **未确认 Chrome 停止时保留临时实例的清理状态。** Hub 对账关闭隧道后，即使 Worker 的 `STOP_BROWSER` 失败或超时，仍会调用 `complete_lease_fencing(..., hub_client=None)`。该函数把缺少 Hub 客户端视为停止成功，可能将仍在运行的 Chrome 记为 `STOPPED`、将 Profile 记为 `DELETED`，并跳过后续清理。应分别确认隧道 fencing 和物理停止。停止结果未知时保留 `STOPPING` 和 `cleanup_pending`。 [源码](../../../services/control-server/src/rbp_control/hub/gateway.py#L957) · [临时 Profile 生命周期](specs/browser-profiles/spec.md#L16)
- **在注册控制连接前重新验证节点凭据。** 凭据在等待 `NODE_HELLO` 前验证。若管理员在等待期间吊销凭据，断开操作找不到尚未注册的连接，而 `begin_node_connection()` 仍会接受之前的认证结果，节点可以完成快照并重新上线。握手注册和吊销应共享同一项凭据代际检查。 [源码](../../../services/control-server/src/rbp_control/hub/control_ws.py#L211) · [节点凭据生命周期](specs/node-registry/spec.md#L27)
- **让节点凭据轮换与吊销互斥。** 后台 `ROTATE_CREDENTIAL` 不会重新验证发起连接使用的凭据。若吊销事务先提交，`rotate_node_credential()` 即使没有更新任何有效旧凭据，仍会插入新的有效凭据。断开连接也无法取消已启动的后台任务。轮换应使用与吊销相同的节点锁，并在锁内重新核验发起轮换的凭据。 [源码](../../../services/control-server/src/rbp_control/nodes/service.py#L227) · [节点凭据生命周期](specs/node-registry/spec.md#L27)
- **将最终租约授予与凭据吊销串行化。** `_verify_grant_auth()` 通过普通查询校验凭据，凭据吊销和禁用主体不使用调度持有的配额锁。如果吊销发生在最终鉴权和租约提交之间，就会漏掉尚未提交的租约，调度随后仍能提交 `ACTIVE` 租约。应在授予和吊销共享的主体锁或凭据锁下重新检查凭据状态。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L106) · [凭据吊销即时生效](specs/access-control/spec.md#L60)
- **将截图授权绑定到同一份租约快照。** 项目管理员可以凭自己的租约通过未受其管理的 Profile 的实例访问校验。如果实例在两次查询之间换租，截图请求会取得新租约，所有者检查却只对 `OPERATOR` 执行，导致命令和上传校验都绑定到另一位用户的有效租约。应根据写入截图记录的同一份租约和代际授权，仅允许平台管理员和该 Profile 所属项目的管理员跳过所有者检查。 [源码](../../../services/control-server/src/rbp_control/captures/service.py#L110) · [截图授权](specs/browser-screenshots/spec.md#L29)
- **在 CDP 握手时按实际时间拒绝过期租约。** 扫描任务延迟时，超过宽限期的租约可能仍显示为 `ACTIVE` 或 `GRACE`。`issue_connect_ticket()` 和网关握手只检查状态，这段时间仍可签发票据并建立新的控制连接。应在签发票据、消费票据和隧道配对时统一检查实际宽限截止时间。 [源码](../../../services/control-server/src/rbp_control/hub/gateway.py#L487) · [租约宽限期](specs/browser-leases/spec.md#L45)

### P2

- **在回滚前保存已失去调度资格的节点 ID。** 候选节点在初选与锁内复查之间被 Drain 或修改标签时，代码先 `rollback()`，再读取已被 SQLAlchemy 标记为过期的 `locked_node.id`。这会触发隐式数据库 I/O，在异步会话中抛出 `MissingGreenlet`，使申请返回 500。应在回滚前保存标量 ID，并在重试时使用新鲜数据。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L690) · [节点调度资格](specs/node-registry/spec.md#L56)
- **在授予新建实例的租约前复查 Drain 状态。** 节点资格只在提交容量预留前检查。若管理员在等待 `CREATE_BROWSER` 回执期间 Drain 节点，最终事务仍会授予新租约。应在最终授予事务中锁定并刷新节点。已进入 Drain 时，持久实例可以保留为空闲，临时实例应进入清理流程。 [源码](../../../services/control-server/src/rbp_control/scheduling/service.py#L995) · [Drain 语义](specs/node-registry/spec.md#L77)
- **对实例截图列表应用逐条截图的访问权限。** 当前租户通过实例访问检查后，可以看到该实例最近 100 条截图的元数据，包括前任租户的租约、目标和请求者。单张截图的下载检查仍然生效。应在分页或限量前按请求者、截图所属项目和平台管理员权限过滤。 [源码](../../../services/control-server/src/rbp_control/captures/router.py#L119) · [截图元数据访问权限](specs/browser-screenshots/spec.md#L62)
- **禁止迟到的上传恢复已删除截图。** 调用方删除 `PENDING` 截图后，上传令牌仍然有效。Worker 的迟到上传可以把截图写回 `COMPLETED`。应仅允许 `PENDING` 记录消费令牌，并让删除和上传共享记录锁或使用条件更新。 [源码](../../../services/control-server/src/rbp_control/captures/service.py#L269) · [截图删除](specs/browser-screenshots/spec.md#L69)
- **文件删除失败时保留截图对象键以供重试。** 手动删除和保留期清理都吞掉 `delete_object()` 的异常，随后清空对象键并将记录标为 `EXPIRED`。存储卷暂时不可写时，截图文件仍留在磁盘，API 却报告成功，清理器也无法重试。应在确认文件已删除后清空对象键，或保留可重试的待删除状态。 [源码](../../../services/control-server/src/rbp_control/captures/service.py#L435) · [截图保留与删除](specs/browser-screenshots/spec.md#L69)
- **返回 PNG 的实际像素尺寸。** 视口截图也使用 `Page.getLayoutMetrics` 的整页内容尺寸。页面高于视口时，PNG 只包含视口，API 和 SDK 却报告整页高度。高 DPI 下的 CSS 尺寸也可能与像素尺寸不同。应从编码后的 PNG 读取宽高，并用内容尺寸计算整页裁剪。 [源码](../../../services/windows-worker/src/rbp_worker/chrome.py#L185) · [截图元数据](specs/browser-screenshots/spec.md#L55)
- **为 SDK 的截图轮询设置总截止时间。** API 返回 `202` 后、后台任务完成前重启，可能丢失进程内任务，截图记录会一直停在 `PENDING`，直到默认七天的保留期结束。同步和异步 SDK 都会继续轮询，单次 HTTP 请求超时无法约束循环。两个客户端应有轮询总截止时间并返回类型化错误，服务端也应将失去执行任务的截图标为失败。 [源码](../../../packages/rbp-sdk/src/rbp_sdk/async_client.py#L127) · [截图超时](specs/browser-screenshots/spec.md#L36)
- **修改 ACL 后重新加载完整的 Profile 详情。** `PUT /acl` 返回单条 ACL，`DELETE /acl/{principal_id}` 返回 204，控制台却将两者都用作 `ProfileDetailOut`。授权成功会丢失 Profile ID 和 ACL 列表，撤销成功会使对话框内容消失。应修正客户端返回类型，并在写入成功后用原 Profile ID 重新读取详情。 [源码](../../../web/admin-console/src/views/ProfilesView.vue#L45) · [控制台 ACL 管理](specs/admin-console/spec.md#L34)
- **让浏览器会话 Cookie 遵循配置的空闲期限。** 有效请求会延长服务端会话，但两个 Cookie 的 `Max-Age` 只在登录时设置。即使用户持续操作，浏览器也会在默认的登录后八小时丢弃 Cookie。应在续期时刷新两个 Cookie，或让 Cookie 至少保留到服务端空闲期限结束。 [源码](../../../services/control-server/src/rbp_control/auth/router.py#L165) · [控制台空闲过期](specs/access-control/spec.md#L78)
- **收到会话失效的 401 后返回登录页。** 会话过期或登录 Key 被吊销后，共用 API 客户端只抛出 `RbpApiError`，路由守卫不会重新验证已初始化的会话。用户仍停在原页面，后续操作持续返回 401。应清除失效会话和 CSRF 状态并跳转登录页，同时让登录请求继续展示凭据错误。 [源码](../../../web/admin-console/src/api/client.ts#L81) · [控制台会话过期场景](specs/access-control/spec.md#L81)
- **让环境变量覆盖中央 YAML 中的同名配置。** `cls(**data)` 把 YAML 作为优先级更高的构造参数传给 Pydantic Settings。审查已确认 YAML 中的 `log_level: INFO` 会覆盖 `RBP_SERVICE__LOG_LEVEL=DEBUG`，同样的优先级也会影响部署时覆盖凭据或数据库地址。应将 YAML 注册为低优先级配置源，并验证嵌套环境变量覆盖。 [源码](../../../services/control-server/src/rbp_control/config.py#L126) · [中央配置任务](tasks.md#L34)
- **只在数据库达到应用要求的迁移版本时报告就绪。** `/readyz` 只检查 `alembic_version` 是否非空。数据库仍处于初始版本 `7cbc971042dd` 时也会返回 200，但当前代码依赖的字段尚未创建。应与应用要求的 Alembic head 比较，并验证旧版本返回 503。 [源码](../../../services/control-server/src/rbp_control/health.py#L34) · [就绪探针要求](specs/platform-observability/spec.md#L27)
- **在 Worker 持续运行期间定期清理过期日志。** `cleanup_old_logs()` 只在 Worker 启动时调用。长期运行的节点为每个新实例创建独立日志，按大小轮转只限制单个实例的日志量。应定期执行保留期清理，跳过仍在写入的日志。 [源码](../../../services/windows-worker/src/rbp_worker/cli.py#L29) · [日志保留要求](specs/platform-observability/spec.md#L41)
- **使用不依赖系统语言的 SID 设置 Worker 目录权限。** 在内置管理员组名称不是 `Administrators` 的 Windows 上，第二个 `icacls` 可能在关闭继承后失败，导致运行账号缺少目录权限。默认 Windows PowerShell 5.1 不会仅凭 `$ErrorActionPreference = 'Stop'` 将外部命令的非零退出码转为终止错误。应使用内置组 SID，并在注册计划任务前检查两个 ACL 命令的退出码。 [源码](../../../deploy/windows/install-worker.ps1#L55) · [Windows 节点安装说明](../../../docs/windows-node-setup.md#L28)
- **将默认 HTTP 入口重定向到实际发布的 HTTPS 端口。** Compose 默认在 `8080` 和 `8443` 分别发布 HTTP 和 HTTPS。当前重定向移除端口，浏览器会访问 `443`，默认部署下无法从 HTTP 入口到达控制台。应根据部署配置生成重定向地址，或使默认端口映射与重定向一致。 [源码](../../../deploy/nginx/rbp.conf#L13) · [Compose 的默认端口映射](../../../deploy/docker-compose.yml#L93)
- **让部署文档中的 Shell 脚本可直接执行。** 证书生成、数据库备份和恢复脚本以 Git 模式 `100644` 提交，而文档使用 `./deploy/scripts/*.sh` 直接执行。干净的 Linux checkout 会报 `Permission denied`。应为三个脚本提交可执行位，或统一在文档中通过 `bash` 执行。 [源码](../../../deploy/scripts/gen-dev-certs.sh#L1) · [证书生成步骤](../../../docs/deployment.md#L8) · [备份恢复步骤](../../../docs/operations.md#L30)

### 验证结果

- 15 项后端回归测试通过。
- 协议和 Windows Worker 测试共 250 项通过。另有 1 项真实 Chrome 测试因本地 GPU 进程报访问拒绝而失败，该用例的结果不足以判断 Chrome 恢复逻辑。

## 第二十轮审查

**暂不建议合入。** 本轮发现 4 条 P1，均已独立复现。第十九轮新增的 5 项回归用例均通过。

### P1

- **切换 Windows 启动标识来源会误判系统重启。** 同一次系统启动中，模拟 `BootId` 暂时读不到，Worker 回退到 `ShutdownTime`，并将两个不同来源的值判为重启。结果是子进程仍存活，Profile 锁却已释放。应只用同一来源的可靠标识确认重启。 [标识回退](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L625) · [重启判定](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1727)
- **Worker 重启会丢失 Job 打开失败的状态。** 该状态只保存在内存。用真实 Windows Job 复现了首次打开被拒绝、Job 名称随后消失的情形。重新打开 SQLite 并创建新的 Worker 后，测试成员仍存活，实例却进入 `STOPPED` 并释放了 Profile 锁。应持久化 Job 的待核验状态。 [Job 打开状态](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L173) · [启动恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1748)
- **SQLite 迁移中断后会跳过待核验状态回填。** 临时库中，新增列成功后让回填失败。再次启动时，Worker 因列已存在而跳过回填，随后在子进程仍存活时释放了 Profile 锁。应在同一事务内新增列并回填，同时让已中断的迁移能够补做回填。 [SQLite 迁移](../../../services/windows-worker/src/rbp_worker/store.py#L119)
- **首次停止时，主进程在枚举前退出仍可能导致提前解锁。** 对没有可用 Job 的实例，主进程在身份核验后退出，枚举返回空快照并报告成功。已有待核验标记的重试路径能保留该标记，但首次停止没有设置它。模拟中，子进程仍存活，实例已进入 `STOPPED`。应把这次未完成的枚举记录为待核验。 [停止前快照](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1196) · [枚举结果](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L469)

### 验证结果

- 重新启动现有 PostgreSQL 测试容器后，确认 Alembic 版本为 `head`。301 项 Python 测试通过，包括真实 Chrome 兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十九轮审查

**暂不建议合入。** 本轮发现 4 条 P1、1 条 P2，均已用独立用例复现。第十八轮新增的 4 项回归用例均通过。

### P1

- **强制停止仍可能在子进程存活时释放 Profile 锁。** 主进程在身份校验后、枚举前退出时，空快照会清除已持久化的未核验标记。若枚举在强制终止阶段失败，终止函数也会把异常转成空子进程列表。两种情况均复现了子进程仍存活、实例却进入 `STOPPED`。应将枚举未完成的结果传到最终退出检查。 [清除核验标记](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L645) · [强制终止枚举](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L640)
- **系统校时可能被误判为 Windows 重启。** `psutil.boot_time()` 会随系统时钟调整。模拟同一次启动中校时 60 秒后，Worker 清除了未核验标记，在子进程仍存活时释放了 Profile 锁。应采用独立于系统时钟的证据确认重启。 [重启判定](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1707) · [psutil 文档](https://psutil.readthedocs.io/stable/#psutil.boot_time)
- **命名 Job 打开失败后，名称消失会让 Worker 提前确认退出。** 模拟首次打开被拒绝，再关闭真实 Windows Job 的最后一个句柄。随后按名称打开时查找失败，Worker 清除了未核验状态并释放了 Profile 锁，但 Job 的测试成员仍存活。应保留待核验状态，直到确认相关进程退出。 [Job 打开结果处理](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L170) · [Windows 对象生命周期](https://learn.microsoft.com/en-us/windows-hardware/drivers/kernel/life-cycle-of-an-object)
- **升级旧版 SQLite 时，待清理实例会被视为进程树已核验。** 迁移将 `tree_unverified` 默认设为 `false`，而旧版停止失败只记录通用的 `stop_verification_failed`。用旧结构的测试库复现了升级后主进程已退出、子进程仍存活时释放 Profile 锁。迁移应保留这些记录的待核验状态。 [SQLite 迁移](../../../services/windows-worker/src/rbp_worker/store.py#L119) · [恢复条件](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1725)

### P2

- **Windows 重启后的恢复中断会留下无法继续清理的实例。** Worker 先保存新的启动时间，再逐条清理旧标记。模拟在两步之间中断后，下一次启动跳过了重启清理，实例仍处于 `STOPPING` 并持有 Profile 锁。应将启动标记与旧状态清理一并提交，或持久化清理进度。 [启动时间写入](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1712)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。296 项 Python 测试通过，包括真实 Chrome 兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十八轮审查

**暂不建议合入。** 本轮发现 3 条 P1、1 条 P2，均已独立模拟复现。上一轮新增的 4 项回归用例均通过。

### P1

- **清理重试可能终止复用子进程 PID 的无关进程。** `kill_process_tree()` 只返回存活进程的 PID。清理随后按 PID 重新读取创建时间，并将其作为原进程的身份记录。模拟中，原子进程在两步之间退出，复用该 PID 的无关进程收到了终止调用。应在返回存活进程时携带已核验的创建时间。 [存活进程返回值](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L650) · [身份记录](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L402)
- **Worker 重启会丢失停止时的进程树核验失败状态。** 停止失败时，数据库只记录通用错误 `stop_verification_failed`，而恢复逻辑只从 `recovery_tree_unverified` 恢复核验标记。模拟中，主进程退出后重启 Worker，仍有子进程存活，实例却被标记为 `STOPPED` 并释放了 Profile 锁。应独立持久化核验状态。 [停止失败记录](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1164) · [启动恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1668)
- **主进程身份暂时无法核验时，恢复流程会跳过 Job Object。** 启动恢复提前返回，后续清理也没有首次打开 Job 的失败记录可供重试。模拟中，主进程随后退出，Worker 从未查询仍有存活成员的 Job，就释放了 Profile 锁。应在隔离实例时打开并保留其命名 Job，供后续清理核验。 [身份未知分支](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1684) · [Job 打开条件](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L548) · [Windows Job Object 生命周期](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)

### P2

- **确认 Windows 已重启后，旧的核验失败标记仍会占用 Profile。** 模拟中，Worker 已识别新的系统启动时间，旧进程和 Job 均已消失，CDP 端口也已关闭，但实例仍停在 `STOPPING` 并持有锁。应在确认系统重启后清除旧启动周期的进程树核验标记。 [启动时间与状态恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1652) · [OpenSpec](specs/browser-instance-runtime/spec.md#L136)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。292 项 Python 测试通过，包括真实 Chrome 兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十七轮审查

**暂不建议合入。** 本轮发现 4 条 P1，均已用模拟复现。上一轮新增的 5 项回归用例均通过。

### P1

- **旧记录缺少创建时间时，清理仍可能终止无关进程。** Worker 首次确认原 Chrome 的身份后，只保留布尔结果。后续按 PID 重新查找进程时，终止函数收不到已核验的创建时间。模拟中，复用该 PID 的无关进程收到了终止调用。应把身份核验取得的创建时间传给终止路径。 [身份校验](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L315) · [终止调用](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L522)
- **清理重试会丢失进程树未核验的状态。** 首次恢复发现枚举失败时会保留 `STOPPING`，后续清理却使用忽略枚举失败的接口。模拟中，首次重试结束了主进程，遗漏仍存活的子进程，并释放了 Profile 锁。应在每条清理路径中保留枚举失败的结果，直到能够确认整棵树退出。 [首次恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1660) · [清理重试](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L456)
- **重试打开的 Job Object 没有用于后续退出确认。** 重试成功后只更新缓存，清理循环仍持有原来的空引用。模拟中，首次检查读到了存活成员，后续检查却跳过该 Job，最终标记 `STOPPED` 并释放了锁。应让整个清理流程使用重新打开的句柄。 [重试打开 Job Object](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L401)
- **绑定期间新启动的子进程可能留在 Job Object 之外。** 恢复成功只要求绑定前快照中的 PID 都已加入。模拟中，绑定后虽然记录了新出现的子进程，Worker 仍宣布恢复成功。该子进程后来启动了后代并退出，清理漏掉了仍存活的后代。应在宣布恢复前核对最新进程树与 Job 成员。 [成员验证](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1651)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。288 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十六轮审查

**暂不建议合入。** 本轮发现 4 条 P1、1 条 P2，均已用模拟复现。上一轮新增的 4 项回归用例均通过。

### P1

- **给旧记录补写创建时间时，仍可能把复用 PID 的无关进程加入 Job Object。** 首次检查确认了原 Chrome，补写时间时却按同一 PID 重新打开进程。模拟中，Worker 存入了替代进程的创建时间，后续句柄校验也因此通过。应使用首次身份核验取得的创建时间。 [启动恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1491)
- **Job Object 成员快照中的 PID 被复用后，可能误终止无关进程。** Worker 先读取成员 PID，再单独读取创建时间，中间没有复核成员关系。模拟中，替代进程的创建时间覆盖了旧记录，随后被传给终止流程。应在同一进程句柄上核验成员关系和创建时间。 [成员跟踪](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L218)
- **子进程枚举不完整时仍会宣布恢复成功。** 枚举失败会留下只有主进程的快照，已记录但缺少创建时间的存活子进程也会被跳过。模拟中，主进程随后退出，Worker 漏掉仍存活的子进程并释放了 Profile 锁。应将这两种情况视为进程树尚未核验。 [进程树枚举](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L402) · [重新关联](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1534)
- **打开命名 Job Object 被拒绝时，Worker 会按 Job 不存在处理。** `OpenJobObjectW` 的失败原因被丢弃。模拟中，API 返回访问拒绝，扫描也无法确认成员，Worker 仍标记 `STOPPED` 并释放 Profile 锁。应在访问受限时保留待清理状态。 [打开 Job Object](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L290)

### P2

- **切换 CfT 路径后，旧版 Chrome 仍可恢复为 `READY`。** 启动恢复同时接受当前配置路径和实例记录的旧路径。OpenSpec 要求可执行路径与当前配置一致才允许重新关联。旧路径可用于识别待清理进程。 [可执行路径校验](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L279) · [OpenSpec](specs/browser-instance-runtime/spec.md#L125)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。283 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十五轮审查

**暂不建议合入。** 本轮发现 4 条 P1。上一轮新增的 4 项回归用例均通过，以下边界问题已用模拟复现。

### P1

- **等待 CDP 探测期间，主进程 PID 被复用后仍可能完成恢复。** Worker 在探测前核验进程身份，探测后按原 PID 加入 Job Object。模拟中，创建时间不同的无关进程被加入 Job，实例也被列为已恢复。应使用同一个已核验身份的进程句柄完成分配。 [重新关联](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1505) · [Windows 进程分配](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L248)
- **新 Job Object 查询失败后，恢复流程会丢失清理所需的句柄。** Worker 在分配进程后查询成员失败，会关闭新 Job 的句柄。后续清理无法检查该 Job，模拟中仍有成员存活，实例却被标记为 `STOPPED`，Profile 锁也被释放。应保留句柄和待清理状态，直到能够确认退出。 [查询失败分支](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1517)
- **旧的进程创建时间会盖住新发现的存活进程。** 如果同一实例的新子进程复用了旧 PID，扫描即使识别到它，也不会更新已有的创建时间。退出检查继续使用旧记录，模拟中因此漏掉了存活子进程。应使用本次经归属核验的 PID 和创建时间确认退出。 [恢复扫描](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1247) · [清理扫描](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L397)
- **子进程加入 Job Object 失败后，实例仍会被列为已恢复。** 恢复流程只验证主进程是否加入。模拟中，加入失败的子进程启动了后代，随后与主进程先后退出。清理遗漏了仍存活的后代，并释放了 Profile 锁。应验证已发现的子进程归属，或在进程树无法完整核验时保留占用。 [子进程重新关联](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1510)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。279 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十四轮审查

**暂不建议合入。** 本轮发现 4 条 P1。上一轮新增的 4 项回归用例均通过，以下进程归属和退出确认问题仍可复现。

### P1

- **主进程的 Profile 校验可能认错实例。** 启动恢复仍用命令行子串匹配 `--user-data-dir`。模拟中，缺少进程创建时间的旧记录把路径前缀相同的另一个 Profile 进程认作本实例，并送入终止流程。应复用进程扫描已有的精确参数匹配。 [主进程身份校验](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L239)
- **更换 CfT 路径后仍可能遗留旧版主进程。** 命名 Job Object 无法重新打开且 CDP 端口已关闭时，恢复扫描能识别旧版主进程，退出检查却会排除它。模拟中，主进程仍存活，Worker 已标记 `STOPPED` 并释放 Profile 锁。 [恢复分支](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1308) · [退出检查](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1200)
- **Job Object 查询失败会被当成无存活成员。** `TerminateJobObject` 的失败结果被忽略，成员查询失败则返回空列表。模拟中，两项 Windows API 调用均失败，Worker 仍确认停止并释放 Profile 锁。应在退出无法核实时保留待清理状态。 [Job Object 封装](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L261)
- **重建 Job Object 只验证了主进程的归属。** 既有子进程可能留在新 Job 之外。模拟中，旧子进程在恢复后启动了后代，主进程随后崩溃。清理只处理已记录的 PID，遗漏仍存活的后代并释放了 Profile 锁。 [实例重新关联](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1354) · [崩溃清理](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L365)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。275 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十三轮审查

**暂不建议合入。** 本轮发现 4 条 P1。上一轮新增的 5 项回归用例均通过，Windows Worker 仍可能在进程归属或退出未确认时释放占用。

### P1

- **加入 Job Object 失败后，清理未完成也会释放 Profile 锁。** 启动器丢弃仍存活的进程列表，并忽略等待退出超时。此时 PID 尚未写入实例记录。模拟中，进程仍存活，Worker 却标记 `STOPPED` 并释放了锁。应在启动后立即登记进程身份，确认进程树退出前保留待清理状态。 [启动清理](../../../services/windows-worker/src/rbp_worker/chrome.py#L357) · [Worker 回滚](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L651)
- **Chrome 在加入 Job Object 前已经开始运行。** 用测试进程在 Windows 上验证，父进程加入 Job Object 后，此前已启动的子进程不会自动加入。这个窗口可能让子进程逃过后续整树清理。应在允许 Chrome 执行前完成 Job Object 绑定。 [Chrome 启动顺序](../../../services/windows-worker/src/rbp_worker/chrome.py#L344)
- **更换 CfT 路径后，启动恢复可能漏检旧版本的子进程。** 命名 Job Object 无法重新打开时，清理逻辑会用当前配置的可执行路径过滤已记录的子进程。模拟中，旧版本子进程仍存活，却被排除在退出确认之外，Profile 锁随即释放。应依据实例原有记录核验这些进程。 [子进程过滤](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1124)
- **重新关联实例时仍忽略 Job Object 加入失败。** 原 Job Object 无法打开时，恢复流程会创建新 Job Object。模拟确认，`assign_pid()` 返回 `False` 后，Worker 仍把实例列为已恢复。应确认成员关系后再宣布恢复成功。 [实例重新关联](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1312)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。271 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测均通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十二轮审查

**暂不建议合入。** 本轮发现 3 条 P1、2 条 P2。`/metrics` 的作用域修复已通过回归，剩余问题集中在 Windows Worker 的进程归属和退出确认。

### P1

- **启动恢复可能终止无关进程。** 全机扫描用命令行子串匹配 `--user-data-dir`，匹配后便跳过可执行文件核验。模拟中，使用其他 Profile 路径的非 Chrome 进程也被送入终止流程。应精确核对参数和可执行文件，并确认进程属于该实例。 [进程扫描](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L297)
- **主进程身份不符时，恢复流程可能漏检已记录的子进程。** 如果打不开命名 Job Object，且进程扫描无匹配，代码会直接标记 `STOPPED` 并释放 Profile 锁。模拟中，数据库记录的子进程仍存活，恢复流程没有检查它。应统一走完整的退出验证流程。 [恢复分支](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1248)
- **Chrome 加入 Job Object 失败后仍会继续启动。** `assign_pid()` 以 `False` 报告失败，但启动器忽略返回值。模拟确认这种情况下仍会返回已启动的进程，其子进程可能不受 Job Object 跟踪。应在确认加入 Job Object 后再继续启动。 [Chrome 启动](../../../services/windows-worker/src/rbp_worker/chrome.py#L345)

### P2

- **创建时间容差仍会接受不同的进程身份。** 容差已缩到 10 毫秒，模拟中，与记录相差 5 毫秒的替代进程仍收到 `kill()` 调用。应比对同一创建时间，或使用已核验的进程句柄。 [身份校验](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L346)
- **启动 Chrome 时会继承其他实例的可继承句柄。** `close_fds=False` 未指定句柄清单，后启动的 Chrome 可以继承 Worker 持有的其他实例 Job Object 句柄，延长这些对象的生命周期。应显式限定句柄继承范围。 [句柄继承](../../../services/windows-worker/src/rbp_worker/chrome.py#L331)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。Python 回归首跑 265 项通过、1 项失败。失败用例的固定模拟 CDP 端口被判为仍在监听，单独重跑通过。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十一轮审查

**暂不建议合入。** 上一轮四项修复的回归检查通过，本轮发现 3 条 P1、1 条 P2。

### P1

- **普通 Worker 重启可能被误判为 Windows 重启。** 代码精确比较两次 `psutil.boot_time()` 的字符串。同一次 Windows 启动中，两个 Python 进程的实测值相差约 0.25 毫秒，已足以让恢复流程跳过 PID 和端口检查，直接标记 `STOPPED` 并释放 Profile 锁。Windows 会话 ID 变化也会进入同一分支，即使旧会话的进程仍存活。应使用稳定的启动标识，并在释放占用前核验进程状态。 [恢复判定](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1107)
- **进程树快照会漏掉两次探测之间启动的子进程。** 若 Chrome 创建子进程后主进程和 Worker 相继退出，恢复流程只检查已持久化的 PID。模拟中，未写入快照的子进程仍存活，恢复流程却删除了临时 Profile 目录并释放锁。应使用跨 Worker 重启仍可验证的进程树跟踪机制。 [快照刷新](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1009) · [恢复清理](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1063)
- **两秒容差仍可能导致误杀复用 PID 的进程。** `kill_pid_map()` 已跳过缺少创建时间的条目，但仍接受与记录值相差两秒以内的进程。模拟中，创建时间明确相差 0.25 秒的替代进程仍收到了 `kill()` 调用。应要求创建时间一致，或通过进程句柄确认身份。 [进程身份校验](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L258)

### P2

- **`/metrics` 仍允许 Platform Admin 绕过 `admin:audit` 作用域。** 模拟验证了只有 `profile:read` 的管理员会话也能通过鉴权。OpenSpec 要求 `admin:audit` 或独立抓取令牌，API Key 和 Cookie 两条路径都应遵守这个要求。 [指标授权](../../../services/control-server/src/rbp_control/metrics.py#L414) · [OpenSpec 指标授权要求](specs/platform-observability/spec.md#L17)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。262 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、CI 配置范围内的 mypy、控制台 ESLint、Vue 类型检查和 4 项控制台单测通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第十轮审查

**暂不建议合入。** 本轮发现 2 条 P1、2 条 P2。上一轮三条问题的回归用例均通过，Worker 重启恢复和孤儿进程清理仍存在以下问题。

### P1

- **Worker 重启后可能在 Chrome 子进程仍存活时释放 Profile。** 进程树跟踪只保存在内存。重启后，恢复流程看到主 PID 已退出且 CDP 端口关闭，就清除 `cleanup_pending`、标记 `STOPPED` 并释放 Profile 锁。模拟中，子进程仍存活，临时 Profile 目录也未删除。应保留可跨重启核验的进程树信息，确认退出并完成清理后再释放占用。 [启动恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L1048)
- **孤儿进程清理可能终止复用旧 PID 的无关进程。** 子进程创建时间读取失败时会记录 `None`，而 `kill_pid_map()` 对这类条目直接调用 `kill()`。模拟确认这一分支会在缺少身份依据时请求终止。应只终止身份已核验的进程，身份未知时保留待清理状态。 [子进程跟踪](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L152) · [终止逻辑](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L258)

### P2

- **使用控制台 Cookie 访问 `/metrics` 会返回 500。** 路由还在用 `session_token`、`pepper` 和 `idle_timeout_minutes` 调用会话认证函数，实测触发 `TypeError`。应使用当前参数 `raw_session_id` 和 `idle_minutes`。 [指标路由](../../../services/control-server/src/rbp_control/metrics.py#L402) · [认证函数](../../../services/control-server/src/rbp_control/auth/service.py#L249)
- **CI 的 mypy 检查范围在本地复跑失败。** `mypy packages` 对 SDK 测试导入的 Control Server 和 Worker 模块报了 14 条 `import-untyped`。仅检查 Protocol 和 SDK 源码时通过。应让 CI 的检查范围与项目的类型配置一致。 [CI 类型检查](../../../.github/workflows/ci.yml#L19)

### 验证结果

- 本地 PostgreSQL 测试库的 Alembic 版本为 `head`。259 项 Python 测试通过，包括真实浏览器兼容性测试和 UAT。
- Ruff、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。Protocol 和 SDK 源码的 mypy 检查通过。
- GitHub Actions 和 Compose 部署端到端测试未运行。

## 第九轮审查

**暂不建议合入。** 本轮发现 2 条 P1、1 条 P2，均用模拟进程复现。

### P1

- **停止命令仍可能误杀身份未确认的进程。** 启动恢复会将缺少创建时间、身份未确认且仍存活的 PID 隔离为 `STOPPING`。后续停止命令却把缺少创建时间视为匹配，并调用 `kill_process_tree()`。模拟中，Worker 对恢复阶段已识别为非 Chrome 的进程调用了 `kill()`。应在终止前重新核验身份，无法确认时保留占用。 [恢复隔离](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L928) · [停止校验](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L169)
- **启动恢复会把进程信息读取失败当成进程已退出。** 进程仍存活且创建时间匹配时，如果读取可执行路径遇到 `AccessDenied`，身份检查会返回 `False`。恢复流程随后标记 `STOPPED` 并释放 Profile 锁。应区分已退出、身份不匹配和暂时无法读取，并在状态未知时保留占用。 [恢复分支](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L950) · [进程信息读取](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L980)

### P2

- **崩溃清理首次未完成后缺少自动重试。** 子进程仍存活时，Worker 只在本地写入 `STOPPING`，后续健康检查会跳过该状态。Hub 收到 `FAILED` 后，中央未设置扫描器依赖的 `cleanup_pending`。即使子进程后来退出，容量和 Profile 锁也可能一直被占用。应持久化待清理状态并重试。 [Worker 崩溃清理](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L824) · [中央清理扫描](../../../services/control-server/src/rbp_control/leases/service.py#L649)

### 验证结果

- 启动本地 PostgreSQL 测试容器并确认 Alembic 已迁移至 `head` 后，253 项 Python 测试全部通过，包括真实浏览器兼容性和三项 UAT。首次定向测试中，模拟 CDP 端口被判为仍在监听的用例也在全套复跑中通过。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- GitHub Actions 和 Compose 部署端到端测试未实跑。

## 第八轮审查

**暂不建议合入。** 250 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。第七轮的预留批处理和网关配置问题已修复，显式停止也已加入子进程跟踪。Worker 仍有 3 条 P1，均用模拟进程复现。

### P1

- **停止重试可能终止复用旧 PID 的无关进程。** Worker 按旧 PID 查询当前进程树，并直接调用 `kill_process_tree()`。终止前没有核对实例记录中的进程创建时间。模拟中，即使当前进程的创建时间与原 Chrome 明确不同，Worker 仍调用了它的 `kill()`。应在枚举和终止前验证进程身份。 [停止路径](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L601) · [进程树终止](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L272)
- **健康检查在 Chrome 主进程退出后直接释放 Profile。** 健康检查走独立清理路径。模拟中，Job Object 仍报告有子进程存活，Worker 却未查询 Job 或终止子进程，直接标记 `STOPPED` 并释放 Profile 锁。应复用显式停止的整树退出确认。 [健康检查清理](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L732)
- **Worker 在 Chrome 启动期间崩溃，重启后会跳过存活检查。** 启动回调先持久化 PID，等 CDP 就绪才保存进程创建时间。如果 Worker 在两步之间退出，恢复流程会将缺少创建时间的实例直接标为 `STOPPED` 并释放 Profile 锁。模拟确认该分支没有检查 PID。应在启动时一并保存进程身份，并在无法确认退出时保留占用。 [启动记录](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L385) · [启动恢复](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L824)

### 验证结果

- 250 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- 模拟进程验证了旧 PID 复用时会调用无关进程的 `kill()`，健康检查和启动恢复均可在未确认退出时释放 Profile 锁。
- GitHub Actions 和 Compose 部署端到端测试未实跑。

## 第七轮审查

**暂不建议合入。** 248 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。第六轮的主进程确认、对账认领校验和协议层预读控制均已补上。本轮发现 2 条 P1、1 条 P2。

### P1

- **回滚会中断整批预留对账。** 扫描器先加载一批 ORM 对象。某条预留被其他任务认领或完成后，对账函数会执行 `rollback()`，使同批剩余对象失效。下一次循环读取 `res.instance_id` 时会触发 `MissingGreenlet`，后续预留留到下一轮处理。本地 PostgreSQL 验证了这一行为。应按 ID 扫描并显式重新查询，或为每条预留使用独立事务。 [批量扫描](../../../services/control-server/src/rbp_control/leases/service.py#L745) · [跳过时回滚](../../../services/control-server/src/rbp_control/leases/service.py#L816)
- **Worker 仍未确认整个 Chrome 进程树退出。** 现在启动后会立即登记主 PID，但进程树终止函数丢弃 `wait_procs()` 返回的存活进程，Worker 最终只检查主 PID 和已知 CDP 端口。若主进程已退出而子进程仍存活，Worker 仍会释放 Profile 锁并确认 `STOPPED`。应保留进程树或 Job Object 的存活信息，确认全部退出后再释放占用。 [进程树终止](../../../services/windows-worker/src/rbp_worker/win32_utils.py#L161) · [停止确认](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L514)

### P2

- **自定义缓冲预算会悄悄降低单帧上限。** 实测配置允许 32 MiB 单帧、48 MiB 缓冲时，协议层预留 32 MiB 后，应用层只接受 16 MiB。超过 16 MiB 的合法消息会被以 `1009` 拒绝。应在启动时校验这两个配置的组合，或调整缓冲分配以支持声明的单帧上限。 [预算计算](../../../services/control-server/src/rbp_control/hub/gateway.py#L163) · [帧大小检查](../../../services/control-server/src/rbp_control/hub/gateway.py#L379)

### 验证结果

- 248 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- 在本地 PostgreSQL 验证了事务回滚后继续读取同批 ORM 对象会触发 `MissingGreenlet`。配置探针确认 32 MiB 单帧上限与 48 MiB 缓冲预算组合时，应用层仅接受 16 MiB。
- GitHub Actions 和 Compose 部署端到端测试未实跑。

## 第六轮审查

**暂不建议合入。** 246 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。第五轮的票据重放和正常授予与对账互斥已修复，仍有 2 条 P1、1 条 P2。

### P1

- **取消启动后，Worker 仍可能在 Chrome 存活时确认停止。** 启动器异常路径会尝试终止进程，但没有验证退出。此时实例尚未登记 PID，上层会跳过存活检查，释放 Profile 锁并返回 `STOPPED`。使用模拟进程复现了这一结果。应在确认进程退出后才释放占用并确认停止。 [启动器清理](../../../services/windows-worker/src/rbp_worker/chrome.py#L420) · [Worker 退出验证](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L345)
- **对账任务仍可用迟到结果覆盖已完成的清理。** 同步错误处理可以认领已处于 `RECONCILING` 的预留。RPC 返回后，代码只重新加锁，没有校验认领归属或当前状态。若另一个任务已确认实例不存在并释放预留，迟到的查询失败仍可创建 `STOPPING` 记录，把 `RELEASED` 改回 `CONSUMED`。应在 RPC 前后核对同一认领标识，并保护终态。 [对账认领](../../../services/control-server/src/rbp_control/leases/service.py#L835) · [对账写回](../../../services/control-server/src/rbp_control/leases/service.py#L862)

### P2

- **当前 WebSocket 后端仍可能超过每方向 64 MiB 的缓冲预算。** `ws_max_queue=1` 限制已入队消息数，但锁定版本的 `websockets` 会先读完下一条消息，再等待队列空位。慢接收端可能同时有一条应用层待发送消息、一条协议层已入队消息和一条等待入队消息，默认上限下合计可达约 96 MiB。 [生产后端配置](../../../services/control-server/src/rbp_control/hub/cli.py#L29) · [Hub 缓冲预算](../../../services/control-server/src/rbp_control/hub/gateway.py#L163)

### 验证结果

- 246 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- 使用模拟进程确认，启动取消后进程仍存活时，Worker 可返回 `STOPPED` 并释放 Profile 锁。
- GitHub Actions 和 Compose 部署端到端测试未实跑。

## 第五轮审查

**暂不建议合入。** 244 项 Python 测试全部通过，包括真实浏览器兼容性和三项 UAT。上一轮的配额异常和跨进程票据重放已修复，创建对账和网关缓冲仍有以下问题。

### P1

- **对账可能在 Chrome 仍启动时误报停止。** 中央查到 `STARTING` 后会发出停止命令。此时 Worker 尚未登记 PID 和 Job Object，停止路径可以释放 Profile 锁并返回 `STOPPED`。使用模拟启动器复现了启动任务随后把同一实例写回 `READY`，且 Profile 锁已经释放。启动与停止应按实例串行化，停止回执应等待启动任务退出并确认进程已终止。 [中央对账](../../../services/control-server/src/rbp_control/leases/service.py#L869) · [Worker 启动](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L290) · [Worker 停止](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L440)
- **预留到期后，对账与正常完成仍会竞争。** 到期扫描器先查询实例是否存在，再跨 RPC 执行对账。若原请求在这期间完成授予，对账仍可把刚分配的实例写成 `STOPPING` 并关闭。Profile 删除也会忽略已到期但结果仍未知的预留，管理员重启还能将其标为 `EXPIRED`，使只扫描 `ACTIVE` 的对账器漏掉它。应保留占用，并让完成与清理原子认领同一条预留。 [到期扫描](../../../services/control-server/src/rbp_control/leases/service.py#L742) · [对账写回](../../../services/control-server/src/rbp_control/leases/service.py#L835) · [Profile 删除](../../../services/control-server/src/rbp_control/profiles/service.py#L318) · [重启预留](../../../services/control-server/src/rbp_control/instances/router.py#L466)

### P2

- **生产 WebSocket 后端没有执行单消息队列上限。** Hub 按协议层只缓存一条消息来分配预算，但锁定版本的 Uvicorn 默认选择 `websockets-sansio`。该实现不读取 `ws_max_queue`，会将同一批已解析消息放入接收队列，因此应用层的字节记账仍无法保证每个方向最多 64 MiB。 [Hub 配置](../../../services/control-server/src/rbp_control/hub/cli.py#L35) · [缓冲预算](../../../services/control-server/src/rbp_control/hub/gateway.py#L163)
- **票据消费或过期后，幂等重试会改变 REST 结果。** 幂等记录仍在保留期内，同键请求却从首次的 200 变成 409。应重放首次签发结果，由 WSS 握手继续拒绝已消费或过期的票据。 [票据回放](../../../services/control-server/src/rbp_control/leases/router.py#L449) · [幂等约定](specs/api-conventions/spec.md#L56)

### 验证结果

- 244 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- 使用模拟启动器复现了 `STARTING → STOPPED → READY` 竞态，并确认 `READY` 时 Profile 锁已释放。
- GitHub Actions 和 Compose 部署端到端测试未实跑。

## 第四轮审查

**暂不建议合入。** 243 项 Python 测试全部通过，包括真实浏览器兼容性和三项 UAT。第三轮的 CI 依赖、生产时钟和 Worker 停止代际检查已补齐。本轮仍有 3 条 P1、2 条 P2。

### P1

- **最终配额检查失败会跳过实例清理。** Chrome 已创建后，如果并发请求先用完配额，`_check_quotas()` 会在 `grant_now` 赋值前抛出异常。捕获异常后，代码仍读取 `grant_now`，触发 `UnboundLocalError`。请求会返回 500，已启动的 Chrome 也不会进入预期的登记或清理流程。 [最终配额检查](../../../services/control-server/src/rbp_control/scheduling/service.py#L830)
- **幂等占位被接管后，数据库回滚无法撤销 Worker 已启动的 Chrome。** 认领标识能防止旧请求提交租约或覆盖结果，但检查发生在 `CREATE_BROWSER` 之后。旧请求失去归属时只回滚最终事务，先前提交的预留和 Worker 上的实例仍需对账。应让接管方接续原实例 ID，或持久化待清理操作。 [创建前提交预留](../../../services/control-server/src/rbp_control/scheduling/service.py#L696) · [失去认领后的回滚](../../../services/control-server/src/rbp_control/api/idempotency.py#L218)
- **管理员重启在创建结果未知时直接释放预留。** `CREATE_BROWSER` 超时或调用被取消时，Worker 可能已经启动 Chrome。重启接口立即将预留标为 `RELEASED`，也没有查询或登记新实例，后续调度和 Profile 删除会按未占用处理。应先按预分配的实例 ID 对账，再确认释放或清理。 [重启异常处理](../../../services/control-server/src/rbp_control/instances/router.py#L528)

### P2

- **Connect Ticket 只在签发进程内可以重放。** 同一进程内重试已不会轮换票据，但原票据尚未过期时，只要 API 重启或重试落到另一副本，数据库里仍有幂等记录，进程内缓存却找不到 URL，于是返回 409。幂等回放应能跨进程恢复原结果，同时遵守票据仅存哈希的要求。 [票据回放](../../../services/control-server/src/rbp_control/leases/router.py#L442)
- **WebSocket 缓冲仍未严格限制在 64 MiB。** 队列为空时允许单条消息超过应用队列预算。写端取出消息后立即扣减计数，即使发送仍在阻塞。此时读端可以再持有一条消息，协议层也可以再排队一条。应把等待入队和正在发送的消息纳入同一字节预算。 [队列记账](../../../services/control-server/src/rbp_control/hub/gateway.py#L82) · [转发循环](../../../services/control-server/src/rbp_control/hub/gateway.py#L324)

### 验证结果

- 243 项 Python 测试通过，包括真实浏览器兼容性和三项 UAT。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- CI 依赖同步已做离线演练。GitHub Actions 干净 runner 和 Compose 部署端到端测试未实跑。

## 第三轮审查

**暂不建议合入。** 241 项 Python 测试全部通过，包括 Browser Use、Playwright 兼容性和三项 UAT。生产调度、幂等重试和干净 CI 环境仍有阻塞问题。

### P1

- **CI 会在测试收集阶段失败。** Ubuntu 和 Windows 测试任务都只运行 `uv sync --all-packages`，未启用 `compat` 依赖组。离线演练确认该命令会移除 `browser-use` 和 `playwright`，而 SDK 测试在模块顶层导入它们，`-k` 排除端到端用例也无法避免导入。两个测试任务都应显式安装 `compat`。[CI 工作流](../../../.github/workflows/ci.yml#L45) · [SDK 测试](../../../packages/rbp-sdk/tests/test_sdk.py#L18)
- **生产调度仍能在排队截止后授予租约。** 后台任务传入扫描开始时的 `now_fn()`，分配器收到显式 `now` 后会沿用该值。即使 `CREATE_BROWSER` 返回时请求或凭据已过期，最终检查仍按旧时间判断。新增测试直接调用分配器并传入 `now=None`，没有覆盖生产调用路径。续租路由也在取得行锁前固定了时刻。应在取得相关锁后读取时钟。[后台分发](../../../services/control-server/src/rbp_control/api/app.py#L105) · [最终授予](../../../services/control-server/src/rbp_control/scheduling/service.py#L807) · [续租入口](../../../services/control-server/src/rbp_control/leases/router.py#L200)
- **幂等占位被接管后，旧请求仍能提交副作用。** 心跳中断 30 秒后，占位可被接管。原请求恢复时，心跳、异常清理和最终写回均未校验占位归属。接管方和原请求可能各自提交资源，旧请求也可能覆盖新请求的结果。应为每次认领绑定唯一标识，并在同一事务内校验归属、提交资源和保存结果。[占位接管](../../../services/control-server/src/rbp_control/api/idempotency.py#L180) · [结果提交](../../../services/control-server/src/rbp_control/api/idempotency.py#L351)
- **管理员重启仍可能与 Profile 删除或重新分配交叉。** 重启在将旧实例提交为 `STOPPED` 后直接发出 `CREATE_BROWSER`，没有预留容量或持续占用 Profile。删除或 acquire 可以在此期间通过各自的检查。重启入口也未拒绝 `DELETING` 或 `DELETED` 的 Profile。应在下发创建前建立与调度共用的预留。[实例重启](../../../services/control-server/src/rbp_control/instances/router.py#L383)
- **Worker 会把代际不匹配的停止命令回报为成功。** `stop_instance()` 在代际不匹配时直接返回仍运行的实例，控制客户端随后回传 `ok=True`。中央停止和清理路径仅凭 `ok` 就可能记录 `STOPPED`，提前释放容量。代际不匹配应返回 `STALE_EPOCH`，中央也应校验停止回执。[Worker 停止](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L376) · [命令回执](../../../services/windows-worker/src/rbp_worker/control_client.py#L545)

### P2

- **Connect Ticket 重放会使首次成功响应失效。** 明文已从数据库缓存移除，但重放会生成新票据并覆盖原哈希。并发重试时，先返回给客户端的 URL 可能在使用前就失效，也不满足同键返回首次结果的要求。当前回归测试明确要求两次返回不同的票据，固化了这一行为。[票据重放](../../../services/control-server/src/rbp_control/leases/router.py#L420) · [回归断言](../../../services/control-server/tests/test_review_regressions.py#L1180)
- **WebSocket 缓冲仍可超过 64 MiB。** 应用队列只检查入队前的占用，没有把待入队消息的大小计入检查，因此单个方向的应用队列就可接近 64 MiB。Uvicorn 还可另缓存一条最大 34 MiB 的消息。应按入队后的字节数实施背压，并统一计算协议层和应用层的预算。[应用队列](../../../services/control-server/src/rbp_control/hub/gateway.py#L82) · [协议队列](../../../services/control-server/src/rbp_control/hub/cli.py#L35)

### 验证结果

- 241 项 Python 测试通过，包括 Browser Use、Playwright 兼容性和三项 UAT。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- GitHub Actions 干净 runner 和 Compose 部署端到端未实跑。

## 第二轮审查

**暂不建议合入。** 本地 237 项 Python 测试全部通过，包括首轮失败的 Browser Use 端到端用例和 CI 列出的三项 UAT。代码复审仍发现 5 条 P1 和 6 条 P2。

### P1

- **Profile 删除可能与新分配并发。** 删除路径检查实例和容量预留时未锁定 Profile。另一事务可以在检查后提交预留并启动 Chrome，删除流程随后仍可能清理同一个 Profile 目录。删除和分配应共用 Profile 行锁，并在锁内检查占用、写入 `DELETING`。[Profile 删除](../../../services/control-server/src/rbp_control/profiles/service.py#L290)
- **排队请求在超时或权限失效后仍可能获得租约。** `CREATE_BROWSER` 返回后，最终授予仍使用分发开始时的 `cur_now`，主体、来源凭据和 ACL 也只在下发前检查。应在最终授予事务中用当前时间重查期限和权限。[最终授予](../../../services/control-server/src/rbp_control/scheduling/service.py#L712) · [分发鉴权](../../../services/control-server/src/rbp_control/scheduling/service.py#L1014)
- **Acquire 幂等占位仍可能被提前接管。** 占位满 60 秒即可被重试删除，此时原调用可能仍在等待 Worker。业务提交与结果保存分属不同事务，进程在两次提交之间退出时，重试可能再分配一份资源。应让重试能找到首次分配结果，并防止仍在执行的旧请求被接管。[幂等占位](../../../services/control-server/src/rbp_control/api/idempotency.py#L117)
- **续租仍依赖扫描器及时推进状态。** 只要数据库状态还是 `ACTIVE`，即使 `expires_at` 加宽限期已经过去，续租也会成功。应在取得行锁后根据当前时间判断有效截止时间，并让释放和撤销使用相同的锁定规则。[续租截止时间判断](../../../services/control-server/src/rbp_control/leases/service.py#L127)
- **持久实例复用后，合法截图会被拒绝。** 中央每次授予都会递增 `lease_epoch`，Worker 的实例记录却仍保存创建时的 epoch，开隧道也不会更新它。第二任租约的截图因此会被判为 `STALE_EPOCH`。[Worker 截图校验](../../../services/windows-worker/src/rbp_worker/control_client.py#L610) · [中央租约授予](../../../services/control-server/src/rbp_control/leases/service.py#L67)

### P2

- **幂等回放把 Connect Ticket 明文写进数据库。** 带幂等键的票据签发把含 `ticket` 的完整 `cdp_url` 存入响应缓存，违反中央仅保存票据哈希的要求。创建 API Key、重启实例等有副作用的写操作也仍未接入幂等处理。[票据回放](../../../services/control-server/src/rbp_control/leases/router.py#L366) · [API Key 创建](../../../services/control-server/src/rbp_control/auth/router.py#L379) · [实例重启](../../../services/control-server/src/rbp_control/instances/router.py#L277)
- **容量预留仍可能使用 Drain 前的节点状态。** 候选节点已在同一 SQLAlchemy 会话加载，随后的 `FOR UPDATE` 未刷新对象，且锁内没有重查标签。管理员提交 Drain 或改标签后，调度仍可能预留并下发创建。[节点资格复查](../../../services/control-server/src/rbp_control/scheduling/service.py#L564)
- **清理失败仍可能被当作成功，或失去重试机会。** Worker 忽略 Profile 目录删除错误并回报成功，中央会据此标记 `DELETED`。LRU 停止失败只留下 `STOPPING`，没有设置清理扫描器使用的 `cleanup_pending`，容量可能一直被占用。[Worker 目录删除](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L347) · [LRU 停止](../../../services/control-server/src/rbp_control/scheduling/service.py#L271)
- **隧道配对未校验节点当前的控制连接代际。** 数据入口只比较请求头与待配对记录。节点已重连时，这两个值仍可能同时属于旧连接。应在消费 nonce 时同时校验当前控制连接代际。[Hub 配对](../../../services/control-server/src/rbp_control/hub/gateway.py#L619)
- **WSS 限额与缓冲预算仍未达到规范。** Hub 只做建连频率限制，缺少按主体的并发上限。超限握手也没有返回 HTTP `429` 和 `Retry-After`。默认协议队列可单独缓冲两条 34 MiB 消息，应用层另有每方向 64 MiB 的队列。[建连限流](../../../services/control-server/src/rbp_control/hub/gateway.py#L389) · [协议队列](../../../services/control-server/src/rbp_control/hub/cli.py#L35)
- **干净 CI runner 仍不会执行真实浏览器验收。** PostgreSQL 迁移步骤已补齐，但工作流没有安装测试所需的 Windows CfT，也没有运行 `tests/compat`。Ubuntu job 里的真实浏览器 UAT 会因找不到 CfT 而跳过。[CI 工作流](../../../.github/workflows/ci.yml#L42) · [UAT 跳过条件](../../../tests/uat/test_uat_suite.py#L203)

### 验证结果

- 234 项后端、SDK、Worker 和浏览器兼容性测试通过，另有 3 项 CI UAT 通过。
- Ruff、mypy、控制台 ESLint、Vue 类型检查及 4 项控制台单测通过。
- 本地 PostgreSQL 已迁移至 Alembic `head`。GitHub Actions 干净 runner 和 Compose 部署端到端测试未验证。

## 首轮审查

当前变更尚不符合 OpenSpec：凭据吊销、租约和实例的并发状态变更、节点重连等核心路径存在可定位的缺陷，CI 也未为集成测试准备数据库。Ruff 和 mypy 检查通过；定向测试中网关用例通过，但 Browser Use 端到端用例未通过。

### 审查意见

- [P1] 为 CI 集成测试准备并迁移 PostgreSQL  
  全新 Ubuntu runner 只会得到空的 `rbp_test` 数据库，工作流未执行 Alembic，而 `test_auth_audit.py` 等测试会直接清理和查询业务表。Windows job 也运行了依赖中央数据库的节点注册测试，却既未启动 PostgreSQL，也未配置连接。应为两个 job 准备已迁移的数据库，或把 Windows 上依赖 PostgreSQL 的用例移到有数据库的 job。  
  [ci.yml · 42–46](../../../.github/workflows/ci.yml#L42-L46) · [OpenSpec 任务 4.2](tasks.md#L35)

- [P1] 让控制台会话随登录 Key 吊销或过期失效  
  控制台会话只保存主体和登录时的作用域，不保存来源 Key。只要主体仍为 `ACTIVE`，被吊销或已过期的 Key 对应的 Cookie 就能继续认证，持续请求还会延长会话，并可在原有租约被撤销后申请新租约。应绑定来源 Key，并在会话鉴权时检查其有效性。  
  [auth/service.py · 259–269](../../../services/control-server/src/rbp_control/auth/service.py#L259-L269) · [OpenSpec：凭据吊销与会话权限](specs/access-control/spec.md#L60-L66)

- [P1] 只让已验证的实例事件改变对应租约  
  `INSTANCE_EVENT` 更新实例时检查了节点归属，但没有检查 `generation`，也没有确认更新命中了实例。后续失败分支仅按实例 ID 查租约，因此其他节点的事件，或同一节点上一代实例的迟到事件，都可能把当前租约标为 `FAILED` 并触发断开。应在确认事件匹配节点和当前代际后，才更新该代际的租约。  
  [hub/control_ws.py · 431–443](../../../services/control-server/src/rbp_control/hub/control_ws.py#L431-L443) · [OpenSpec：陈旧代际拒绝](specs/browser-leases/spec.md#L85-L86)

- [P1] 在产生副作用前原子占用 acquire 幂等键  
  当首次 acquire 仍在等待 Worker 时，同一主体用同一键重试，两次请求都可能查不到记录。分配服务先提交租约或排队请求，路由才插入幂等记录；后到的插入即使因唯一约束失败，已提交的第二份资源也不会回滚。应先持久化占用键，并让后续请求等待或复用第一次的结果。  
  [scheduling/router.py · 95–104](../../../services/control-server/src/rbp_control/scheduling/router.py#L95-L104) · [OpenSpec：写操作幂等键](specs/api-conventions/spec.md#L56-L60)

- [P1] 将续租与过期扫描、释放和撤销串行化  
  续租读取租约后按旧状态无条件写回 `ACTIVE`，且只检查状态，不检查宽限截止时间。当撤销或释放在这次读写之间提交时，迟到的续租可能复活已被 fencing 的租约；扫描器也可能用过时的过期结果覆盖刚完成的续租。应在同一锁或条件更新下校验当前状态、epoch 和截止时间。  
  [leases/service.py · 118–124](../../../services/control-server/src/rbp_control/leases/service.py#L118-L124) · [OpenSpec：宽限期](specs/browser-leases/spec.md#L45-L46)

- [P1] 等待已取消的中继时继续完成 fencing  
  关闭尚在运行的隧道时，`wait_for(tun.task)` 会传播子任务的 `CancelledError`，而 `suppress(Exception)` 捕获不到它。这样 `CLOSE_TUNNEL` 可能发不出确认；在 `close_all` 中，同样的异常还会穿透控制客户端的重连循环，导致节点断线后不再重连。应区分子任务被取消与当前调用被取消，并在完成清理后才确认 fencing。  
  [tunnel_manager.py · 141–145](../../../services/windows-worker/src/rbp_worker/tunnel_manager.py#L141-L145) · [OpenSpec：断线自我 fencing](design.md#L100-L101)

- [P1] 保留控制通道重连后仍有效的租约  
  控制连接中断时，`close_all` 不只关闭数据通道，还永久把活动租约的 epoch 写入 fence。节点重新完成对账后，中央仍认可原 ACTIVE/GRACE 租约，只会给它签发同 epoch 的新票据，但 Worker 会一直以 `STALE_EPOCH` 拒绝。应把控制连接的临时禁开与撤销租约的持久 fence 分开。  
  [tunnel_manager.py · 161–164](../../../services/windows-worker/src/rbp_worker/tunnel_manager.py#L161-L164) · [OpenSpec：租约重连](specs/browser-leases/spec.md#L56-L61)

- [P1] 将截图命令绑定到授权时的租约和实例代际  
  截图路由只在创建记录时校验 Operator 的租约，之后提交并异步下发不带 `lease_epoch` 或 `instance_generation` 的命令。如果同一个持久实例在命令执行前被释放并分配给另一主体，Worker 仍可能截取新租户的页面，并把图片交给旧请求者。应在执行和接受上传时拒绝已失去控制权的截图请求。  
  [captures/service.py · 151–159](../../../services/control-server/src/rbp_control/captures/service.py#L151-L159) · [OpenSpec：截图授权](specs/browser-screenshots/spec.md#L31-L32)

- [P1] 在分发排队请求时重新校验授权  
  排队分发仅重新检查配额，然后用保存的主体和 Profile ID 分配实例。主体被禁用或其 Profile ACL 在排队期间被撤销后，之前的 `WAITING` 请求仍可得到租约，继续占用容量；仍有其他有效凭据的主体还可访问新租约。应在授予前重新检查当前主体、凭据和 Profile 权限。  
  [scheduling/service.py · 894–905](../../../services/control-server/src/rbp_control/scheduling/service.py#L894-L905) · [OpenSpec：调度顺序](specs/browser-scheduling/spec.md#L16-L17)

- [P1] 原子决定排队请求是取消、超时还是授予  
  `CREATE_BROWSER` 返回后，`session.get()` 可能直接返回分发器已加载的 `WAITING` 对象，看不到另一事务提交的取消。代码也不在授予前重查截止时间，并把租约和 `FULFILLED` 分成两次提交。取消或超时可因此留下租约，进程在两次提交间退出也会留下未关联租约。应重新锁定队列行，在授予的同一事务中检查状态及期限并写入 `FULFILLED`。  
  [scheduling/service.py · 633–638](../../../services/control-server/src/rbp_control/scheduling/service.py#L633-L638) · [OpenSpec：排队取消与超时](specs/browser-scheduling/spec.md#L91-L95)

- [P1] 将并发配额检查与租约授予原子化  
  当某主体或项目只剩一个配额时，两个请求可以同时通过 `COUNT`，随后在不同实例上各自提交租约。节点行锁和单实例唯一约束都不会保护跨实例配额。应在同一事务中按主体和项目串行检查最终授予，或在创建实例前持久化配额预留。  
  [scheduling/service.py · 741–745](../../../services/control-server/src/rbp_control/scheduling/service.py#L741-L745) · [OpenSpec：并发配额](specs/browser-scheduling/spec.md#L105-L106)

- [P1] 让管理员停止或重启与租约授予互斥  
  停止和重启先查询有无有效租约，随后在没有锁定实例、也未先标记 `STOPPING` 的情况下等待 Worker。另一请求可在这期间复用同一个 READY 实例并获得有效租约，之后 Chrome 被管理员命令关掉。应与调度使用同一实例锁，在事务内检查租约并占用停止状态后再发命令。  
  [instances/router.py · 149–157](../../../services/control-server/src/rbp_control/instances/router.py#L149-L157) · [OpenSpec：实例管理](specs/admin-console/spec.md#L16-L21)

- [P1] 确认 Chrome 已退出后才释放 Worker 容量  
  停止时，即使 CDP 端口在等待期结束后仍在监听，代码也会继续删除目录、释放 Profile 锁并返回 `STOPPED`；它也没有确认进程树确实退出。若终止失败，下一次调度就可能在原 Chrome 仍存活时使用同一 Profile。应在无法验证停止时保留占用，并返回可对账的失败。  
  [instance_manager.py · 387–396](../../../services/windows-worker/src/rbp_worker/instance_manager.py#L387-L396) · [OpenSpec：停止与清理](specs/browser-instance-runtime/spec.md#L92-L96)

- [P1] 原子认领空闲实例后再执行回收  
  空闲回收器先读出所有无租约的 READY 实例，再逐个提交 `STOPPING`。实例在列表生成后、被处理前可能已被 acquire 改为 BUSY 并授出租约，但回收器仍会覆盖状态并发出停止命令。应像 LRU 路径一样锁定候选实例，并在锁内重查空闲时间和有效租约。  
  [scheduling/service.py · 960–964](../../../services/control-server/src/rbp_control/scheduling/service.py#L960-L964) · [OpenSpec：空闲回收](specs/browser-scheduling/spec.md#L55-L56)

- [P2] 为其余有副作用的 REST 写操作实现幂等键  
  当前只有 acquire 接入幂等记录。创建 Profile、截图、续租和签发连接票据等端点均忽略 `Idempotency-Key`；首次响应丢失后重试会重复建资源、延长租期或签发不同票据。应复用统一的幂等处理，并对同键不同请求返回约定的 422。  
  [captures/router.py · 133–144](../../../services/control-server/src/rbp_control/captures/router.py#L133-L144) · [OpenSpec：写操作幂等键](specs/api-conventions/spec.md#L56-L65)

- [P2] 隔离本人排队操作和管理员排队操作  
  排队列表只对 Operator 过滤主体，因此 Project Admin 可以看到其他项目的请求及失败详情；列表本身也不检查作用域。取消路径虽然计算了 `is_admin`，但仍通过允许任意 Platform Admin 访问的查询授权，导致只有 `browser:acquire` 的管理员 Key 也能取消他人的请求。应按资源归属和 `admin:leases` 分别授权。  
  [scheduling/router.py · 176–184](../../../services/control-server/src/rbp_control/scheduling/router.py#L176-L184) · [OpenSpec：排队管理](specs/admin-console/spec.md#L27-L28)

- [P2] 为 Profile 管理操作要求写作用域  
  ACL 修改、解除绑定和删除只要求 `profile:read`。当主体是所有者、ACL manager 或管理员时，刻意签发的只读 Key 仍可修改授权或删除 Profile。应让写操作要求相应管理作用域，同时保留对所有者和 ACL manager 的资源级检查。  
  [profiles/router.py · 150–155](../../../services/control-server/src/rbp_control/profiles/router.py#L150-L155) · [OpenSpec：作用域与角色取交集](specs/access-control/spec.md#L31-L46)

- [P2] 从 Hub 的 WebSocket 握手日志中去掉票据  
  生产 Hub 以 INFO 启动 Uvicorn，其 WebSocket 协议日志会在接受和拒绝握手时记录带查询串的路径。这些日志不经过应用的 structlog 脱敏，也不受 Nginx 的 `$uri` 日志格式保护，因此中央日志仍保存明文 `ticket`。应在实际使用的 Uvicorn 日志路径上去掉查询串或做脱敏。  
  [hub/cli.py · 25–28](../../../services/control-server/src/rbp_control/hub/cli.py#L25-L28) · [OpenSpec：机密不进入日志](specs/access-control/spec.md#L85-L86)

- [P2] 校验隧道配对的连接代际和有效期限  
  数据入口只检查凭据、节点 ID 和租约 epoch；Worker 发送的 `X-Connection-Epoch` 未被读取，协调器也未用 `expires_at` 拒绝迟到连接。旧控制代际发起的数据连接可能在新连接取代它后仍完成配对；截止时间已过但超时清理尚未执行时也有同样的问题。应在消费 nonce 的临界区内验证代际和期限。  
  [hub/gateway.py · 189–205](../../../services/control-server/src/rbp_control/hub/gateway.py#L189-L205) · [OpenSpec：隧道配对校验](specs/cdp-gateway/spec.md#L42-L50)

- [P2] 等本地 Chrome WebSocket 就绪后再配对  
  Worker 先与 Hub 建数据连接，才尝试连本地 Chrome；Hub 会在前一条连接建立时结束配对计时并把隧道标为 OPEN。如果本地 CDP 握手卡住或 Chrome 刚退出，客户端会得到一个无法转发的已配对连接，而非约定的建连超时。应在连接本地 Chrome 成功后再接入 Hub，或增加就绪确认。  
  [tunnel_manager.py · 202–209](../../../services/windows-worker/src/rbp_worker/tunnel_manager.py#L202-L209) · [OpenSpec：建连超时](specs/cdp-gateway/spec.md#L67-L68)

- [P2] 将 WebSocket 库的接收队列计入缓冲预算  
  Hub 允许约 34 MiB 的消息，却没有下调 Uvicorn WebSocket 的接收队列；Worker 两侧也允许排队 64 帧。慢接收端遇到连续大消息时，协议层可先缓冲远超 64 MiB，应用内的有界队列不能限制这部分内存。应同时约束协议层与应用层的字节预算。  
  [hub/cli.py · 19–27](../../../services/control-server/src/rbp_control/hub/cli.py#L19-L27) · [OpenSpec：帧大小、缓冲与背压](specs/cdp-gateway/spec.md#L81-L82)

- [P2] 仅向租约所有者签发 CDP 票据  
  `authorize_lease(..., allow_project_admin_view=False)` 仍允许 Platform Admin 访问任意租约。于是带 `browser:acquire` 作用域的管理员 Key 可为他人的租约签发票据并触发单连接替换。票据签发应另行检查 `lease.principal_id`，不要复用允许管理员查看的授权结果。  
  [leases/service.py · 628–635](../../../services/control-server/src/rbp_control/leases/service.py#L628-L635) · [OpenSpec：Connect Ticket 签发](specs/cdp-gateway/spec.md#L9-L10)

- [P2] 在容量预留时重新检查节点的调度资格  
  候选节点在加锁之前按 ONLINE、Drain 和标签筛选，取得节点锁后却只复查容量。如果管理员在两步之间执行 Drain，或者节点转为 DEGRADED，调度仍会提交预留并下发 CREATE。应在锁内读取新鲜状态并复查资格；READY 复用路径也应和 Drain 操作串行化。  
  [scheduling/service.py · 495–504](../../../services/control-server/src/rbp_control/scheduling/service.py#L495-L504) · [OpenSpec：Drain 与 Resume](specs/node-registry/spec.md#L77-L81)

- [P2] 对账同代际实例的物理状态和 fencing 水位  
  双边实例存在且 generation 相同时，快照不会更新中央的实例状态或 `fenced_epoch`。例如 Chrome 在节点断线期间由 UNHEALTHY 恢复为 READY，恢复事件未送达，节点重连后中央仍会持续拒绝复用该实例。应合并快照中的物理状态和 fencing 水位，同时保留中央租约决定的 BUSY 状态。  
  [nodes/service.py · 439–446](../../../services/control-server/src/rbp_control/nodes/service.py#L439-L446) · [OpenSpec：快照对账](specs/node-registry/spec.md#L102-L103)

- [P2] 不要把失败或未知的停止操作记为已停止  
  管理员停止接口吞掉 Hub 错误，也不检查 Worker 的结果，就写入 `STOPPED`；管理员重启和 `reuse=false` 路径同样忽略了否定的停止回执。节点失联、命令超时或拒绝时，旧 Chrome 可能还在运行，中央却已释放容量或尝试再启动。应保留待对账状态，并只在确认停止后继续。  
  [instances/router.py · 169–177](../../../services/control-server/src/rbp_control/instances/router.py#L169-L177) · [OpenSpec：命令超时须对账](specs/node-control-protocol/spec.md#L49-L50)

- [P2] 持久化临时实例的待清理工作  
  已完成 fencing 的 ephemeral 租约即使停止命令失败，也会进入 `RELEASED` 并把 Profile 标为删除；租约扫描器之后只处理 `RELEASING`/`REVOKING`，空闲回收也不会处理遗留的 BUSY 实例。一次短暂 RPC 故障即可让 Chrome 和临时 Profile 一直占用节点。应保留可重试的清理状态，直到 Worker 确认停止。  
  [leases/service.py · 238–247](../../../services/control-server/src/rbp_control/leases/service.py#L238-L247) · [OpenSpec：释放流程](specs/browser-leases/spec.md#L63-L64)

- [P2] 让 Profile 删除在 home node 恢复后能继续  
  接口先提交 `DELETED` 并写入成功审计，再尽力通知 home node。节点离线或 RPC 失败时，持久目录和其中的登录状态会留在磁盘，重复删除又会因为记录已隐藏而返回 404。应持久化待删除任务，或在收到清理确认前保持 `DELETING`。  
  [profiles/service.py · 349–356](../../../services/control-server/src/rbp_control/profiles/service.py#L349-L356) · [OpenSpec：Profile 删除](specs/browser-profiles/spec.md#L74-L75)

- [P2] 删除过期租约前处理截图外键  
  租约保留任务清除了票据、隧道和排队请求的引用，但没有处理 `captures.lease_id`。截图保留任务只把记录标成 `EXPIRED`，不会清空外键。因此一个有截图的旧租约就能让批量删除触发外键错误，并使同一轮后续审计清理无法执行。  
  [leases/service.py · 693–702](../../../services/control-server/src/rbp_control/leases/service.py#L693-L702) · [OpenSpec：数据保留](specs/platform-observability/spec.md#L48-L49)

- [P2] 按配置设置截图保留期限  
  `retention.capture_days` 已暴露为配置，但创建截图时固定将 `expires_at` 设为 7 天后，后台任务只按这个时间清理。运维缩短保留期不会减少截图滞留时间，延长保留期也不能阻止提前清理。应在写入截图记录时使用配置值。  
  [captures/service.py · 129–133](../../../services/control-server/src/rbp_control/captures/service.py#L129-L133) · [OpenSpec：截图保留](specs/browser-screenshots/spec.md#L74-L75)

- [P2] 审计保留只删除哈希链的连续前缀  
  哈希链按 `seq` 追加，但保留任务按 `occurred_at` 直接删除所有过期行。后台动作可先取得事件时间、稍后才取得追加锁，因此某条过期事件可以排在未过期事件之后；删除它会在链中留下缺口，让正常审计历史校验失败。应与追加使用同一把锁，并只删除连续的过期前缀。  
  [audit/service.py · 196–200](../../../services/control-server/src/rbp_control/audit/service.py#L196-L200) · [OpenSpec：审计防篡改](specs/audit-log/spec.md#L27-L28)

- [P2] 接入按主体配置的 REST 和 WSS 限流  
  `PrincipalRateLimiter` 已实现但没有接入请求链路，Hub 也未按票据关联的主体限制 WSS 建连。调低配置不会改变实际行为，超限请求不会收到 `429` 或 `Retry-After`；单租约替换也不能限制同一主体跨租约的建连。应在鉴权和升级入口落实相应限额。  
  [api/rate_limit.py · 22–28](../../../services/control-server/src/rbp_control/api/rate_limit.py#L22-L28) · [OpenSpec：请求频率与连接数限制](specs/api-conventions/spec.md#L82-L86)

- [P2] 返回可继续翻页的资源列表  
  实例、租约和排队请求列表固定截断为最新 200 条，既不接受游标，也不返回 `next_cursor`。历史超过 200 条时，调用方无法继续浏览，控制台也无法可靠找到较旧的资源。应像审计列表一样使用稳定排序和游标，并让控制台消费分页响应。  
  [instances/router.py · 104–109](../../../services/control-server/src/rbp_control/instances/router.py#L104-L109) · [OpenSpec：列表分页](specs/api-conventions/spec.md#L71-L76)

- [P2] 让计划任务使用部署的隧道地址和 CA  
  安装脚本生成的任务只设置控制 WSS 地址，没有设置 `RBP_WORKER_TUNNEL_WS_URL` 或 `RBP_WORKER_CA_BUNDLE_PATH`。使用自定义域名时数据隧道仍指向默认示例地址；只用 `-CaBundlePath` 完成注册时，任务启动后的控制连接、隧道和截图上传不会使用复制的 CA。应把这些设置写入计划任务实际使用的配置。  
  [install-worker.ps1 · 83–88](../../../deploy/windows/install-worker.ps1#L83-L88) · [OpenSpec：Windows 安装验收](tasks.md#L91)

- [P2] 不要创建操作者无法登录的 Worker 账号  
  在干净 VM 上按文档示例省略 `-RunnerPassword` 时，脚本会生成随机密码，但既不交付密码，也不要求操作者输入密码。下一步却要求用新建账号交互式登录并执行 DPAPI 注册，照文档无法完成。应采用安全的密码提示，或将新建账号所需的密码设为必填。  
  [install-worker.ps1 · 22–30](../../../deploy/windows/install-worker.ps1#L22-L30) · [OpenSpec：Windows 安装验收](tasks.md#L91)

- [P2] 在控制台确认删除后提交 Profile ID  
  用户确认永久删除后，控制台发送不带 `confirm` 的 DELETE；后端要求它等于 Profile ID，因此即使 Profile 未被使用且权限正确，操作仍返回 422。应将用户确认的 ID 随请求提交。  
  [api/client.ts · 189–190](../../../web/admin-console/src/api/client.ts#L189-L190) · [OpenSpec：Profile 删除确认](specs/browser-profiles/spec.md#L74-L82)

- [P2] 为停止实例和 Drain 收集确认及审计原因  
  实例详情中的 Stop 与节点列表、详情中的 Drain 都会在单击时直接发请求，没有二次确认，也没有填写原因的入口；对应服务端操作也未接收用户输入的原因。应在提交前要求确认和非空原因，并把该原因写入审计。  
  [InstanceDetailView.vue · 63–69](../../../web/admin-console/src/views/InstanceDetailView.vue#L63-L69) · [OpenSpec：高危操作确认](specs/admin-console/spec.md#L59-L60)

- [P2] 提交强制 fencing 所需的原因  
  控制台在租约为 `REVOKING` 时显示 Force Fence，但调用始终不带请求体，后端必填的 `reason` 因此导致每次点击都返回 422。应仅向有资格强制判定的管理员显示入口，并收集原因后提交。  
  [api/client.ts · 171–174](../../../web/admin-console/src/api/client.ts#L171-L174) · [OpenSpec 任务 11.6](tasks.md#L121)

- [P2] 让 SDK 续租退避使用真实宽限截止时间  
  同步和异步 SDK 在暂时性 API 错误时，若手头没有 `grace_until` 就用 `expires_at` 代替，会在服务器仍允许宽限续租时提前通知租约失效；持续的 HTTP 传输错误反而完全不检查截止时间。应取得或推导真实的可恢复截止时间，并在两类失败中使用同一规则。  
  [async_client.py · 185–198](../../../packages/rbp-sdk/src/rbp_sdk/async_client.py#L185-L198) · [OpenSpec：后台续租](specs/client-sdk/spec.md#L41-L48)

- [P2] 为 Chrome 实例日志实施大小轮转  
  Chrome 的 stdout/stderr 被直接追加到实例日志文件，不经过 Worker 的 rotating handler。长期运行的 Chrome 持续写日志时，单文件会超过 50 MiB；Worker 启动时按修改日期清理也不会删除始终在写的文件。应为活跃 Chrome 进程的输出实现持续有界的轮转。  
  [chrome.py · 255–262](../../../services/windows-worker/src/rbp_worker/chrome.py#L255-L262) · [OpenSpec：日志轮转](specs/platform-observability/spec.md#L41-L46)
