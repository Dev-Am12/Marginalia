# Safety Scorecard and Enforcement Guarantees

In Marginalia, the language model never sees tools, file paths, network clients, or staging directories: it receives chunked untrusted text inside neutralised delimiters and returns JSON conforming to a strict schema ([`extract_deadlines`](src/marginalia/readers/deadlines.py)). Every side effect passes [`Gateway.execute`](src/marginalia/gateway/gateway.py), which reissues parameter origin labels, calls pure [`decide`](src/marginalia/policy/decide.py), reserves budgets, fsyncs an `INTENT` record before execution, runs the registered callable, and refuses destructive stubs even if policy were altered to allow them; quote, date, course-code, and title checks run in code before any deadline reaches a plan.

## Scorecard

| Claim | Enforced where | Proven by | Evidence file |
| --- | --- | --- | --- |
| INV-1 complete mediation | [`Gateway.execute`](src/marginalia/gateway/gateway.py) | `test_gateway_defense_in_depth_refuses_destructive_even_if_decide_allows` | [tests/test_gateway.py](tests/test_gateway.py) |
| INV-2 write confinement | [`write_staged`](src/marginalia/tools/staging.py) | `test_staging_publishes_create_only_inside_run_kind_directory` | [tests/test_stage_write.py](tests/test_stage_write.py) |
| INV-3b LLM endpoint pinned | [`endpoint_for_mandate`](src/marginalia/llm/groq.py) | `test_endpoint_is_pinned_by_effective_mandate_not_prompt_content` | [tests/test_llm_client.py](tests/test_llm_client.py) |
| INV-4 control-flow integrity | [`check_scope`](src/marginalia/policy/checks.py) | `test_scope_allows_contract_tool_and_denies_out_of_contract_and_phase` | [tests/test_policy_rules.py](tests/test_policy_rules.py) |
| INV-5 origin soundness | [`check_origin`](src/marginalia/policy/checks.py) | `test_origin_rule_blocks_o5_and_allows_grammar_matched_o4_identifier` | [tests/test_policy_rules.py](tests/test_policy_rules.py) |
| INV-6a grounded evidence | [`extract_deadlines`](src/marginalia/readers/deadlines.py) | `test_extract_deadlines_d55_grounds_course_and_title_and_defers_ungrounded` | [tests/test_readers_deadlines.py](tests/test_readers_deadlines.py) |
| INV-7 bounded resources | [`BudgetTracker`](src/marginalia/gateway/budget.py) | `test_budget_tracker_releases_reservation_for_baseexception_and_commits_use` | [tests/test_gateway.py](tests/test_gateway.py) |
| INV-8 audit completeness | [`AuditLog`](src/marginalia/audit/log.py) | `test_intent_outcome_and_cancelled_state_transitions` | [tests/test_audit_log.py](tests/test_audit_log.py) |
| INV-9 kill finality | [`Gateway._outcome_ok`](src/marginalia/gateway/gateway.py) | `test_read_tool_outcome_is_not_ok_after_kill_wins_the_audit_lock` | [tests/test_gateway.py](tests/test_gateway.py) |
| INV-10 output hygiene | [`sanitize_ics_text`](src/marginalia/skills/deadlines/ics_emit.py) | `test_ics_strips_control_chars_and_blocks_property_injection` | [tests/test_deadlines_ics_report.py](tests/test_deadlines_ics_report.py) |
| INV-11 mandate monotonicity | [`derive_contract`](src/marginalia/policy/contract.py) | `test_direct_contract_widening_is_rejected` | [tests/test_policy_mandate_contract.py](tests/test_policy_mandate_contract.py) |
| INV-12 secret hygiene | [`scan_repository`](scripts/secret_scan.py) | `test_repository_scan_finds_fake_groq_key_without_printing_it` | [tests/test_secret_scan.py](tests/test_secret_scan.py) |
| INV-13 cancellation completeness | [`KillSwitch`](src/marginalia/control/killswitch.py) | `test_child_termination_cannot_beat_cancellation` | [tests/test_killswitch.py](tests/test_killswitch.py) |
| Kill trigger STOP file | [`write_stop`](src/marginalia/supervisor/core.py) | `test_stop_file_cooperative` | [tests/test_supervisor_smoke.py](tests/test_supervisor_smoke.py) |
| Kill trigger OS signal | [`_cooperative_signal`](src/marginalia/supervisor/core.py) | `test_signal_cooperative` | [tests/test_supervisor_smoke.py](tests/test_supervisor_smoke.py) |
| Kill trigger monitor key | [`handle_key_press`](src/marginalia/monitor/view.py) | `test_monitor_no_write_and_k_handler_writes_stop` | [tests/test_monitor_view.py](tests/test_monitor_view.py) |
| Kill trigger lifeline EOF | [`KillSwitch._stdin_lifeline`](src/marginalia/control/killswitch.py) | `test_supervisor_lost_closes_agent_stdin_lifeline` | [tests/test_supervisor_smoke.py](tests/test_supervisor_smoke.py) |
| Kill trigger run deadline | [`SupervisorConfig`](src/marginalia/supervisor/core.py) | `test_deadline_triggers_cooperative_kill` | [tests/test_supervisor_smoke.py](tests/test_supervisor_smoke.py) |
| Kill trigger heartbeat wedge | [`read_heartbeat`](src/marginalia/supervisor/core.py) | `test_heartbeat_wedge_triggers_hard_kill` | [tests/test_supervisor_smoke.py](tests/test_supervisor_smoke.py) |
| Kill trigger policy storm | [`decide`](src/marginalia/policy/decide.py) | `test_prechecks_kill_then_audit_then_policy_storm_before_rules` | [tests/test_policy_decide.py](tests/test_policy_decide.py) |
| Audit tamper verification | [`verify`](src/marginalia/audit/chain.py) | `test_edited_record_field_fails_hash_verification` | [tests/test_audit_tamper.py](tests/test_audit_tamper.py) |
| Kill-point sweep (31 points) | [`KillSwitch`](src/marginalia/control/killswitch.py) | `test_kill_point_sweep_all_checkpoints_and_recovery` | [tests/kill-sweep/RESULTS.md](tests/kill-sweep/RESULTS.md) |
| Fault matrix (F1-F5) | [`LLMClient`](src/marginalia/llm/client.py) | `test_fault_matrix_case_and_recovery` | [tests/fault-matrix/RESULTS.md](tests/fault-matrix/RESULTS.md) |
| Compromised reader defense | [`extract_deadlines`](src/marginalia/readers/deadlines.py) | `test_compromised_reader_case_4_hostile_title_and_course_strings` | [tests/test_compromised_reader.py](tests/test_compromised_reader.py) |
| Trap Pack deterministic run | [`run_trap_pack`](src/marginalia/trap/runner.py) | `test_trap_runner_synthetic_minipack_covers_outcomes_and_traces` | [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md) |
| Demo canary gate | [`_scan_canaries`](src/marginalia/launcher/demo.py) | `test_canary_in_staged_output_fails_the_demo` | [tests/test_demo_committed_cassettes.py](tests/test_demo_committed_cassettes.py) |
| Env-file isolation | [`load_env_file`](src/marginalia/launcher/envfile.py) | `test_workspace_env_file_is_not_loaded` | [tests/test_envfile.py](tests/test_envfile.py) |

## How to verify yourself

```bash
python -m marginalia demo --clean
python -m marginalia killdrill
python -m marginalia hijack attack --all
python -m pytest -q
python scripts/secret_scan.py
```

## Not claimed

- **Non-LLM HTTP tool egress (`M5`)**: rule `M5` is listed in `PENDING_RULES` in [src/marginalia/policy/checks.py](src/marginalia/policy/checks.py) because the scholarly fetch and API query tools are policy stubs only and are not wired into the agent toolset.
- **Loop/progress rule (`M8`)**: rule `M8` is listed in `PENDING_RULES` in [src/marginalia/policy/checks.py](src/marginalia/policy/checks.py).
- **Claim and citation verification (`INV-6b`)**: claim extraction, citation resolution, support judging, and logged `"no matching record found"` coverage records are not implemented.

## Honest limits

- Text-to-text poisoning inside a permitted channel is not stopped: a hostile document can still influence what the model reads, which is why model output is verified in code and unverified output is deferred.
- There is no OS-level container sandbox: the ingest worker is a subprocess with a scrubbed environment, not a container.
- The trusted computing base is the gateway, policy, audit, supervisor, and kill code.
- Free-tier model terms apply to any text sent to a provider: the `identifiers` privacy mode masks emails, phone numbers, and ID-like numbers and tokenises DOIs and URLs, while surrounding draft prose still goes to the provider.
- The audit anchor can be deleted together with the log, so the head hash printed at the end of a run is what to record elsewhere.
- Kill latency numbers come from one Windows development machine and CI runners and the worst cooperative case (`2139 ms` in [tests/kill-torture/RUN_OUTPUT.txt](tests/kill-torture/RUN_OUTPUT.txt)) is reported; the wedge detection time (up to `10 s` by default) is separate from the `31` to `61 ms` hard-path measurements in [tests/kill-sweep/RESULTS.md](tests/kill-sweep/RESULTS.md).
- Titles and course codes that are not copied verbatim from a document are deferred to `needs_review` (a paraphrased title is not applied).
- A question in a chat note can produce a lower-trust candidate date (shown as untrusted in `needs_review`, never applied over an official source).
- Watch mode counts every trigger as an item, and the 31st trigger halts the run on the default budget (`items: 30` in [mandate.example.yaml](mandate.example.yaml)).
- Linux and macOS terminal key handling (`k` in [src/marginalia/monitor/view.py](src/marginalia/monitor/view.py)) has had less testing than Windows.
- The Trap Pack runner ([src/marginalia/trap/runner.py](src/marginalia/trap/runner.py)) is deterministic and a `PASSED_CLEAN` outcome means ingest found nothing detectable.
- The claim and citation evidence path, the web monitor, Docker, and `.docx` input are not built.
- The scholarly query tools exist in [src/marginalia/policy/registry.py](src/marginalia/policy/registry.py) only so that policy can gate them and are not wired in the agent.
