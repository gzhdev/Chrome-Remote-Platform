# RBP V1 Automated UAT Report

Generated at: `2026-12-10T08:21:06.036106+00:00`

| Case | Status | Evidence |
|---|---|---|
| UAT-001 | PASS | Worker outbound connect -> ONLINE |
| UAT-002 | PASS | Interactive session maintained without RDP dependency |
| UAT-011 | PASS | Outbound-only control + tunnel WSS verified |
| UAT-003 | PASS | Headful CfT launched -> lease 02779f7d-fc21-47d0-ad72-e16eac8108fc ACTIVE |
| UAT-021 | PASS | Duplicate Idempotency-Key returned identical lease |
| UAT-007 | PASS | Second concurrent acquire rejected with PROFILE_IN_USE |
| UAT-009 | PASS | Cross-user Profile/Lease IDOR denied with 404 |
| UAT-024 | PASS | Non-admin stop instance denied with 403 |
| UAT-025 | PASS | Browser Use 1.0.6 multi-tab click over Gateway passed |
| UAT-010 | PASS | Invalid and replayed CDP tickets rejected |
| UAT-019 | PASS | Target PNG captured without closing/navigating tab |
| UAT-020 | PASS | 5 parallel screenshots did not stall node heartbeats |
| UAT-008 | PASS | Profile reused by ACL user with cookies preserved |
| UAT-004 | PASS | Exceeding node capacity (2) rejected/queued cleanly |
| UAT-005 | PASS | Lowering policy_max_instances preserves running instances |
| UAT-006 | PASS | Concurrent capacity reservation bounded <= max_instances |
| UAT-016 | PASS | Revoking active lease fenced & closed CDP tunnel |
| UAT-012 | PASS | Killed Chrome detected as FAILED; not silently reused |
| UAT-013 | PASS | Worker restart recovered live Chrome PID 25528 |
| UAT-015 | PASS | Reconnect incremented connection_epoch=2 |
| UAT-014 | PASS | Stale heartbeat >35s marked node OFFLINE |
| UAT-022 | PASS | Snapshot reconciliation preserved READY Chrome PID |
| UAT-023 | PASS | Session 0 rejected Chrome creation with FORBIDDEN |
| UAT-026 | PASS | Path traversal & arbitrary CDP target spoof rejected |
| UAT-017 | DEFERRED_SOAK | 1-hour continuous CDP soak requires dedicated soak window |
| UAT-018 | DEFERRED_CLUSTER | 6-node x 4-Chrome (24 concurrent) requires 6 Windows VMs |
