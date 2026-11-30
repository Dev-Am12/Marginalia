# Kill Torture Output

`RUN_OUTPUT.txt` stores the captured console output from a 200-trial run of [`test_kill_torture_randomised_trials`](../test_kill_torture.py).

## Provenance and summary

- **Command:** `TORTURE_TRIALS=200 pytest -q -s tests/test_kill_torture.py -k test_kill_torture_randomised_trials`
- **Host:** Author's Windows development machine.
- **Counts and latencies recorded in [`RUN_OUTPUT.txt`](RUN_OUTPUT.txt):**
  - `Kill latency summary (cooperative): count=150 p50=140.0ms p95=238.0ms max=2139ms`
  - `Kill latency summary (hard_path/FORCED_EXIT): count=50 p50=45.0ms p95=47.0ms max=62ms`
- **Preserved outliers:** Trial `116/200` (`trigger=stop_file path=coop exit=130 latency_ms=2139`) and trial `146/200` (`trigger=deadline path=coop exit=130 latency_ms=2139`) are kept unedited in the log.
- **Pass/fail verdict source:** The shell redirection captured the per-trial stdout lines and latency summaries without pytest's final pass summary line. The pass/fail verdict for [`test_kill_torture_randomised_trials`](../test_kill_torture.py) comes from the CI workflow (`.github/workflows/ci.yml`), which runs the suite with the default `TORTURE_TRIALS=25` defined in `tests/test_kill_torture.py`.
