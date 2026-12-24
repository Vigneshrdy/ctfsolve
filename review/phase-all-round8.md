# Phase all-round8 review

Reviewer: Codex `gpt-6-luna`, effort max. Reviewed `52bb544..b3a5f88` on 2026-12-24.

VERDICT: PASS

## Blocking

- None.

## Non-blocking

- **Resolved: remote budget race.** If another challenge reaches the global budget while a worker command is running, [`StageRun._tool()`](/tmp/tmp.zMKZCRsFro/repo/ctfsolve/play/worker.py:353) now checks admission before returning the tool result. The worker asks the orchestrator for the current budget reason, after any pause ([`remote.py:187`](/tmp/tmp.zMKZCRsFro/repo/ctfsolve/play/remote.py:187), [`remote.py:941`](/tmp/tmp.zMKZCRsFro/repo/ctfsolve/play/remote.py:941)). The regression test suppresses the heartbeat and reaches the budget while a command is running ([`test_remote.py:555`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_remote.py:555)).

- **Resolved: handoff text in untrusted output bypassing the budget check.** The check no longer searches output for the handoff prompt ([`worker.py:356`](/tmp/tmp.zMKZCRsFro/repo/ctfsolve/play/worker.py:356)); the regression test covers both exact and embedded prompt text ([`test_engine.py:503`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_engine.py:503)).

- The named baseline checks are present: the nine platform problems ([`test_platform.py:44`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_platform.py:44)), placeholder and invented-flag rejection ([`test_gate.py:110`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_gate.py:110)), caps and resume ([`test_engine.py:172`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_engine.py:172), [`test_engine.py:556`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_engine.py:556)), and network isolation ([`test_box.py:256`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_box.py:256), [`test_end_to_end.py:99`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_end_to_end.py:99)). The solver uses an internal per-challenge macvlan network and scoped forwarders ([`box.py:397`](/tmp/tmp.zMKZCRsFro/repo/ctfsolve/play/box.py:397)). The internet/DNS test skips when its host is offline ([`test_box.py:292`](/tmp/tmp.zMKZCRsFro/repo/tests/play/test_box.py:292)), so that check is conditional on the test environment.