# RBP V1 Fault Injection Report (Task 19.2)

Generated at: `2026-12-10T08:20:26.452239+00:00`

| Scenario | Status | Invariants (I1-I4) Verified |
|---|---|---|
| Restart rbp-api only | PASS | Active Playwright CDP uninterrupted; renew succeeded after recovery (I1/I4) |
| Dropped RPC + missed NOTIFY | PASS | Convergence closed tunnel and completed fencing -> RELEASED (I1/I4) |
| Restart rbp-hub only | PASS | Worker reconnected cleanly; READY Chrome PID 27224 preserved (I1/I3) |
| Restart both rbp-api & rbp-hub | PASS | Both planes recovered from PG; node reconciled READY Chrome (I2/I3) |
| Node network disconnect | PASS | Worker self-fencing closes active data tunnels on disconnect (I1) |
| Worker process killed & restarted | PASS | Recovered live Chrome PID 27224 without duplicate spawn (I2/I3) |
| Chrome process killed | PASS | Instance marked FAILED cleanly without silent reuse (I3) |
| Windows interactive session loss (Session 0) | PASS | Rejected Chrome spawn in Session 0 with FORBIDDEN (I2) |
