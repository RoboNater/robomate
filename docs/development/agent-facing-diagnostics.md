# Agent-facing diagnostic inventory for #564

The tables record the message expressions at baseline `420a37feafe15c078cf1dd88e73f2cd3f739e32c`. Each
section names the source file and the audience. Conditions and expressions
use Python field names so a reader can trace the full context at that
revision. An expression can be an alias for another row, such as a transport
handler reporting a store exception.

## How diagnostics reach callers

- Worker calls pass through worker MCP tool schema validation, the worker
  client, and A2A. Registration and worker mutations can surface store
  conflicts. Task lookup and terminal-task errors already point to the held
  task or `await_assignment`.
- Alice's operations pass through MCP, the orchestrator bridge, JSON-RPC and
  the store. Operator-only RPC methods require the separate operator
  credential. Forge clients surface gate errors and gate reports.
- Operator CLI calls surface `hub.*` responses, submission preflight
  refusals and forge errors. Logger diagnostics are included where they
  explain an agent-visible degraded result, for example bridge compatibility
  and transport retries. Accounting, cleanup, assertions, and error
  conversion helpers appear for traceability. They do not independently
  provide tool guidance.
- Pydantic field constraints also contribute generated errors, for example
  required fields, enum values, regular expressions, and payload bounds.
  The shape is declared in each tool or model schema. Closeout report
  rendering intentionally allows only recognized fields and error kinds.

## Completed separately in #594

- [x] The closeout `items[].source` rejection names allowed values and
  missing, duplicated, or unknown sources, with `get_role_guide("closeout")`.
- [x] The joined worker's orchestrator-only refusal points to the forge and
  `await_assignment(include_instructions=true)`.

Both shipped in [PR #615](https://github.com/RoboNater/robomate/pull/615).

## Non-exception states at the baseline

| Producer | Condition and baseline result | Audience |
| --- | --- | --- |
| `protocol.py`, assignment and reply streams | No assignment or reply before hold ends gives a timeout. A released worker receives `release: true`. A terminal reply carries the finished state and note. | Worker |
| `protocol.py`, registration compatibility | Version, revision, or fingerprint mismatches give a warning, or refuse registration if the result schemas differ. | Worker |
| `store.py`, escalation | An open operator question blocks assignment and the merge gate. A closed question still requires explicit resumption. | Alice |
| `merge_gate.py`, `gitlab_gate.py`, gate report | `head_matches=false`, stale base, unknown or conflicting mergeability, closed PR/MR, or CI states `fail`, `pending`, `cancelled`, `no_checks`, and `no_workflows` are distinct readings. The baseline has structured status but no per-reading next steps. | Alice and operator CLI |
| `closeout.py`, collection reports | Missing reasons include awaiting report, deadline, loss, release, and finalization. These are collection evidence. | Alice and operator CLI |
| `rpc.py`, `hub.record_calls` | Invalid accounting rows are counted as rejected. No caller action is needed for individual rows. | Bridge and operator diagnostics |

## Changes after the baseline

The PR improves recovery guidance for registration, task results, assignment,
closeout, RPC validation, branch collisions, submission, and the forge gate.
It keeps JSON-RPC codes and persisted gate readings stable. The gate tool adds
a guidance list when a reading needs action. The CLI's forge checks still
return their existing status fields. Gate URL validation reports the rejected
component and the accepted URL format without echoing a submitted URL.
Forge errors retain the HTTP status or command exit code and omit raw output.
Bridge transport errors name the failure type and give role-appropriate
recovery calls while preserving the retry rules.

## Baseline message sites


### `packages/hub/src/agent_hub/store.py`

Workers, Alice, operator CLI, depending on the entry point.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 671 | `_validated_workflow_policy / catches ValidationError` | `InvalidPolicyError(f'invalid workflow policy: {details}. Correct the policy and retry start_workflow before assigning work.')` |
| 678 | `_validated_workflow_policy / validated.allow_no_ci == 'auto'` | `InvalidPolicyError("invalid workflow policy: allow_no_ci 'auto' must be resolved to a bool via &#96;robomate submit&#96; (pass an explicit bool from chat)")` |
| 746 | `_binding_after_result / binding.pr_url and url and (_pr_key(binding.pr_url) != url)` | `ConflictError(f'workflow is already bound to {binding.pr_url}; result reports a different PR/MR ({url}). Use one PR/MR per run.')` |
| 916 | `_validate_closeout / context is None` | `ValueError('closeout task has no stored context')` |
| 935 | `_validate_closeout / problems` | `ValueError('closeout items rejected: ' + '; '.join(problems) + f'; accepted: {_closeout_accepted(pending)}; see get_role_guide("closeout")')` |
| 941 | `_validate_closeout / any((item.action == 'nit' for item in result.items)) and context['nits_issue'] is None` | `ValueError('nit requires a configured nits_issue')` |
| 945 | `_validate_closeout / len(indices) != len(set(indices)) or set(indices) != expected` | `ValueError('closeout steps must cover each step index exactly once')` |
| 1087 | `_unique_run_id` | `ConflictError('could not allocate a unique run_id; retry start_workflow')` |
| 1096 | `_store_statement / len(data) > MAX_STATEMENT_BYTES` | `PayloadTooLargeError(f'statement is {len(data)} bytes; maximum is {MAX_STATEMENT_BYTES} bytes so it fits in one 16 KiB message part with its envelope. Shorten the statement, or put the detail in an issue and submit that instead.')` |
| 1119 | `get_statement / len(canonical) != 64 or any((ch not in '0123456789abcdef' for ch in canonical))` | `ValueError('sha256 must be a 64-character hex digest')` |
| 1126 | `get_statement / row is None` | `NotFoundError(f'unknown statement: {sha256}')` |
| 1131 | `get_statement / catches UnicodeDecodeError` | `ValueError('stored statement is not valid UTF-8')` |
| 1154 | `get_workflow / row is None` | `NotFoundError(f'unknown workflow: {workflow_id}')` |
| 1215 | `start_workflow / statement is None / live is not None` | `ConflictError(f'workflow {live['run_id']} is {live['status']}; wait for it to finish before starting the queued run, or call start_workflow(statement) to queue behind it')` |
| 1221 | `start_workflow / statement is None / not queued` | `ConflictError('no queued workflow to start; call start_workflow(statement, policy) with a statement of work to create one')` |
| 1238 | `start_workflow / else: statement is None / not statement.strip()` | `ValueError('statement must not be empty')` |
| 1243 | `start_workflow / else: statement is None / live is not None / queued` | `ConflictError(f'workflow {live['run_id']} is {live['status']} and workflow {queued[0]['run_id']} is already queued; only one queued run is kept (use get_state to see the queue)')` |
| 1251 | `start_workflow / else: statement is None / else: live is not None / queued` | `ConflictError(f'workflow {queued[0]['run_id']} is queued; call start_workflow() with no statement to start it before queueing another run')` |
| 1277 | `start_workflow / else: statement is None / emit_work_submitted / statement is None` | `ValueError('emit_work_submitted needs a statement')` |
| 1303 | `_require_workflow / row is None` | `ConflictError(f'workflow is not initialized; call start_workflow(statement, policy) before {operation}')` |
| 1561 | `_write_manifest / catches BaseException` | `re-raise` |
| 1690 | `read_run_report / run_id is None / workflow is None` | `NotFoundError('no current or completed run')` |
| 1696 | `read_run_report / else: run_id is None / workflow is None` | `NotFoundError(f'unknown run {run_id}')` |
| 2282 | `_done_target / row is None` | `NotFoundError(f'unknown run {run_id}')` |
| 2286 | `_done_target / row['status'] not in LIVE_STATUS_VALUES` | `ConflictError(f'cannot finish run {run_id} while it is {row['status']}')` |
| 2294 | `_done_target / not binding.pr_url or not binding.approved_sha` | `ConflictError(f'cannot finish run {run_id} without a bound PR/MR and an approved head; record the typed work and review results first')` |
| 2314 | `_done_target / policy.closeout` | `ConflictError(f'run {run_id} requires a completed typed CloseoutResult; assign role="closeout" and wait for its result')` |
| 2335 | `_verify_delivery / _pr_key(report.pr_url) != _pr_key(target.pr_url) or not report.head_matches or report.expected_head_sha.lower() != target.approved_sha or (report.current_head_sha.lower() != target.approved_sha)` | `ConflictError("forge reading does not match the run's bound PR/MR and approved head")` |
| 2341 | `_verify_delivery / target.policy.deliver == 'merge' / report.pr_state != PrState.MERGED` | `ConflictError(f'deliver=merge requires a merged PR/MR; found {report.pr_state}')` |
| 2345 | `_verify_delivery / target.policy.deliver == 'merge' / not report.merged_sha or not SHA_HEX_40_RE.fullmatch(report.merged_sha)` | `ConflictError('forge reported a merged PR/MR without its merge commit SHA')` |
| 2349 | `_verify_delivery / else: target.policy.deliver == 'merge' / report.pr_state != PrState.OPEN` | `ConflictError(f'deliver=pr requires an open PR/MR; found {report.pr_state}')` |
| 2353 | `_verify_delivery / else: target.policy.deliver == 'merge' / report.ci != CiStatus.PASS and (not (report.ci == CiStatus.NO_WORKFLOWS and target.policy.allow_no_ci is True))` | `ConflictError(f'deliver=pr requires passing CI; found {report.ci}')` |
| 2355 | `_verify_delivery / else: target.policy.deliver == 'merge' / report.base_behind_main or report.mergeable != Mergeable.CLEAN` | `ConflictError('deliver=pr requires an up-to-date base and a clean merge gate; refresh the PR/MR and its approval')` |
| 2395 | `set_workflow_status / status == WorkflowStatus.ESCALATED` | `ValueError('set_workflow_status cannot escalate; call ask_user, which escalates with the question the operator answers')` |
| 2400 | `set_workflow_status / status == WorkflowStatus.ABANDONED` | `ValueError('only the operator can abandon a run with robomate abandon')` |
| 2402 | `set_workflow_status / status == WorkflowStatus.QUEUED` | `ValueError('set_workflow_status cannot queue; call start_workflow instead')` |
| 2409 | `set_workflow_status / status == WorkflowStatus.DONE / done is None or report is None` | `ConflictError('done requires a run ID and a fresh forge gate reading')` |
| 2414 | `set_workflow_status / status == WorkflowStatus.DONE / current != done` | `ConflictError('run delivery binding changed during the forge read; retry done')` |
| 2422 | `set_workflow_status / else: status == WorkflowStatus.DONE / row is None` | `ConflictError('workflow is not initialized; call start_workflow before set_workflow_status')` |
| 2438 | `set_workflow_status / row['status'] == WorkflowStatus.ESCALATED.value / open_ids` | `ConflictError(f'workflow is escalated with open operator questions {_ids(open_ids)}; wait for their user_answered events before changing its status')` |
| 2579 | `abandon / not reason.strip()` | `ValueError('abandonment reason must not be empty')` |
| 2581 | `abandon / _json_size_bytes(reason) > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError(f'reason exceeds maximum {MAX_MESSAGE_PART_BYTES} bytes')` |
| 2583 | `abandon / any((secret and secret in reason for secret in self.known_credentials))` | `ValueError('abandonment reason contains a known credential')` |
| 2593 | `abandon / run is None` | `NotFoundError(f'unknown run {run_id}')` |
| 2599 | `abandon / else: run['status'] == WorkflowStatus.ABANDONED / run['status'] not in LIVE_STATUS_VALUES` | `ConflictError(f'cannot abandon run {run_id} while it is {run['status']}')` |
| 2680 | `_gate_workflow / terminal is not None and terminal['status'] == WorkflowStatus.ABANDONED` | `ConflictError(f'cannot check merge gate: run {terminal['run_id']} was abandoned')` |
| 2696 | `_refuse_while_escalated` | `ConflictError(f'{operation} is refused while the workflow is escalated: {waiting}')` |
| 2756 | `ask_user / size > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError(f'{label} is {size} bytes; maximum is {MAX_MESSAGE_PART_BYTES} bytes. Link to the forge for detail instead.')` |
| 2764 | `ask_user / waiting_on_task_id is not None and waiting_on_agent is not None` | `ConflictError('bind the question to either a task or a worker')` |
| 2768 | `ask_user / waiting_on_task_id is not None / task.workflow_id != workflow_id` | `ConflictError('task belongs to another workflow')` |
| 2773 | `ask_user / waiting_on_agent is not None / worker.status != AgentStatus.LOST or not worker.workspace_id` | `ConflictError('worker-wait requires a lost worker with a workspace')` |
| 2856 | `withdraw_question / not reason.strip()` | `ValueError('reason must not be empty')` |
| 2858 | `withdraw_question / _json_size_bytes(reason) > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError(f'reason exceeds maximum {MAX_MESSAGE_PART_BYTES} bytes')` |
| 2865 | `withdraw_question / question is None` | `NotFoundError(f'unknown operator question: {question_id}')` |
| 2867 | `withdraw_question / question['workflow_id'] != self._require_workflow(connection, 'withdraw_question')` | `ConflictError('cannot withdraw a question from another run')` |
| 2869 | `withdraw_question / question['actor'] != actor or question['session'] != session` | `ConflictError('only the asking actor and session may withdraw a question')` |
| 2871 | `withdraw_question / question['answered'] is not None or question['withdrawn'] is not None` | `ConflictError(f'operator question {question_id} is already closed')` |
| 2903 | `_withdrawal_evidence / agent is not None / checkin is None` | `ConflictError('withdrawal requires a later agent_checked_in event for the waiting worker in the same workspace')` |
| 2911 | `_withdrawal_evidence / task_id is None` | `ConflictError('only task-wait or worker-wait questions can be withdrawn; wait for the operator')` |
| 2921 | `_withdrawal_evidence / event is None or event_id <= question['asked_after_event_id'] or event['kind'] != EventKind.TASK_COMPLETED.value or (json.loads(event['payload_json']).get('task_id') != task_id)` | `ConflictError('withdrawal requires a later task_completed event for the waiting task')` |
| 2926 | `_withdrawal_evidence / task.workflow_id != question['workflow_id'] or task.state != TaskState.COMPLETED` | `ConflictError('the waiting task has not completed')` |
| 2972 | `operator_answer / row is None` | `NotFoundError(f'unknown operator question: {question_id}')` |
| 3004 | `answer_operator_question / not answer.strip()` | `ValueError('answer must not be empty')` |
| 3007 | `answer_operator_question / size > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError(f'answer is {size} bytes; maximum is {MAX_MESSAGE_PART_BYTES} bytes.')` |
| 3020 | `answer_operator_question / row is None` | `NotFoundError(f'unknown operator question: {question_id}')` |
| 3022 | `answer_operator_question / row['workflow_status'] not in LIVE_STATUS_VALUES` | `ConflictError(f'operator question {question_id} belongs to a non-live run ({row['workflow_status']})')` |
| 3027 | `answer_operator_question / row['answered'] is not None` | `ConflictError(f'operator question {question_id} is already answered')` |
| 3029 | `answer_operator_question / row['withdrawn'] is not None` | `ConflictError(f'operator question {question_id} is withdrawn')` |
| 3089 | `record_gate_reading / workflow_id is not None / target is not None and target['status'] == WorkflowStatus.QUEUED` | `ConflictError('cannot record a gate reading for a queued run')` |
| 3091 | `record_gate_reading / workflow_id is not None / target is not None and target['status'] == WorkflowStatus.ABANDONED` | `ConflictError('run was abandoned before the gate reading could be recorded')` |
| 3305 | `set_task_state / state not in (TaskState.CANCELED, TaskState.FAILED)` | `ConflictError('manual overrides accept only canceled or failed')` |
| 3377 | `register_worker / role_obj not in WORKER_STANDING_ROLES` | `ValueError(f'standing_role must be one of {allowed} (got {standing_role!r})')` |
| 3379 | `register_worker / workspace_kind not in (None, 'worktree', 'clone')` | `ValueError(f"workspace_kind must be 'worktree' or 'clone' (got {workspace_kind!r})")` |
| 3415 | `register_worker / operation_id is not None and payload_hash is not None / row is not None / row['payload_hash'] != payload_hash` | `IdempotencyConflictError(f'operation {operation_id!r} already executed with different payload')` |
| 3432 | `register_worker / profile.workspace_id is not None / owner is not None` | `DuplicateAgentError(f'workspace {profile.workspace_id} is occupied by live agent {owner['name']}')` |
| 3462 | `register_worker / else: row is None / row['standing_role'] == StandingRole.ORCHESTRATOR.value` | `DuplicateAgentError(f'agent {name} is already registered as orchestrator')` |
| 3470 | `register_worker / else: row is None / not takeover and previous in (AgentStatus.IDLE, AgentStatus.BUSY) and previous_instance` | `DuplicateAgentError(f'agent {name} already has a live worker instance; ask the user before calling join(..., takeover=True) to supersede it')` |
| 3803 | `_require_agent / row is None` | `NotFoundError(f'unknown agent: {name}')` |
| 3830 | `assign_task / role in (TaskRole.REVIEWER, TaskRole.REBASE) and pr_head_sha is None` | `ValueError(f'pr_head_sha is required for {role} tasks')` |
| 3832 | `assign_task / pr_head_sha is not None and (not SHA_HEX_40_RE.fullmatch(pr_head_sha))` | `ValueError('pr_head_sha must be a 40-character hex commit SHA')` |
| 3869 | `assign_task / else: existing_branch is not None / role == TaskRole.IMPLEMENTER.value and self.hub_name is not None / catches BranchError` | `ConflictError(str(exc))` |
| 3895 | `assign_task / source_event_id is not None / source is None` | `NotFoundError(f'unknown source event: {source_event_id}')` |
| 3901 | `assign_task / source_event_id is not None / source['state'] == EventState.RECORDED.value` | `ConflictError(f'source event {source_event_id} is hub-only ({source['kind']}) and cannot source new work')` |
| 3906 | `assign_task / source_event_id is not None / source['kind'] in (EventKind.AGENT_RELEASED, EventKind.WORKFLOW_ABANDONED)` | `ConflictError(f'source event {source_event_id} is a control event ({source['kind']}) and cannot source new work')` |
| 3912 | `assign_task / source_event_id is not None / source_workflow_id is None and source['kind'] != EventKind.AGENT_CHECKED_IN` | `ConflictError(f'source event {source_event_id} has no run attribution and cannot source new work')` |
| 3917 | `assign_task / source_event_id is not None / source_workflow_id is not None and str(source_workflow_id) != workflow_id` | `ConflictError(f'source event {source_event_id} belongs to another run and cannot source new work in this run')` |
| 3930 | `assign_task / source_event_id is not None / existing is not None / task.workflow_id != workflow_id` | `ConflictError(f'source event {source_event_id} already sourced work in another run')` |
| 3956 | `assign_task / source_event_id is not None / existing is not None / task.state is not TaskState.CANCELED` | `IdempotencyConflictError(f'source event {source_event_id} already assigned task {task.id} with a different payload')` |
| 3972 | `assign_task / role != TaskRole.CLOSEOUT and re.match('CLOSE-OUT\\b', title.lstrip(), re.IGNORECASE)` | `ConflictError('a CLOSE-OUT task requires role="closeout"')` |
| 3980 | `assign_task / role == TaskRole.IMPLEMENTER / merged` | `ConflictError(f'run PR/MR already merged as {merged}; use role="closeout" for close-out')` |
| 3985 | `assign_task / not standing_role_accepts_task(record.standing_role, role)` | `ValueError(f'agent {agent} has standing role {record.standing_role.value} and cannot accept {role} tasks')` |
| 3992 | `assign_task / record.status is not AgentStatus.IDLE / held is not None` | `ConflictError(f'agent {agent} already holds task {held}')` |
| 3996 | `assign_task / record.status is not AgentStatus.IDLE` | `ConflictError(f'agent {agent} is {record.status.value}, not idle; it must check in again before it can be given work')` |
| 4006 | `assign_task / role == TaskRole.CLOSEOUT / len(instructions.encode('utf-8')) > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError('closeout assignment exceeds message part limit')` |
| 4012 | `assign_task / role == TaskRole.CLOSEOUT / _json_size_bytes(text_part(instructions, metadata=assignment_metadata)) > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError('closeout assignment exceeds message part limit')` |
| 4126 | `record_progress / operation_id is not None and payload_hash is not None / row is not None / row['payload_hash'] != payload_hash` | `IdempotencyConflictError(f'operation {operation_id!r} already executed with different payload')` |
| 4359 | `submit_result / actual_result is None` | `ConflictError('submit_result requires result or status')` |
| 4363 | `submit_result / isinstance(actual_result, Mapping) / raw_result_size > MAX_TYPED_RESULT_BYTES` | `PayloadTooLargeError(f'typed result is {raw_result_size} bytes; maximum is {MAX_TYPED_RESULT_BYTES} bytes. Store work product in GitHub and submit only references and compact metadata.')` |
| 4403 | `submit_result / else: isinstance(actual_result, CloseoutResult) / else: isinstance(actual_result, (ImplementerResult, RebaseResult)) / else: isinstance(actual_result, ReviewerResult) / else: isinstance(actual_result, Mapping) / isinstance(actual_result, TaskState) / actual_result not in (TaskState.COMPLETED, TaskState.FAILED)` | `ConflictError(msg)` |
| 4412 | `submit_result / else: isinstance(actual_result, CloseoutResult) / else: isinstance(actual_result, (ImplementerResult, RebaseResult)) / else: isinstance(actual_result, ReviewerResult) / else: isinstance(actual_result, Mapping) / else: isinstance(actual_result, TaskState)` | `ConflictError(f'unsupported result type: {type(actual_result)}')` |
| 4416 | `submit_result / result_size > MAX_TYPED_RESULT_BYTES` | `PayloadTooLargeError(f'typed result is {result_size} bytes; maximum is {MAX_TYPED_RESULT_BYTES} bytes. Store work product in GitHub and submit only references and compact metadata.')` |
| 4432 | `submit_result / operation_id is not None and payload_hash is not None / row is not None / row['payload_hash'] != payload_hash` | `IdempotencyConflictError(f'operation {operation_id!r} already executed with different payload')` |
| 4464 | `submit_result / _json_size_bytes(payload) > MAX_TYPED_RESULT_BYTES` | `PayloadTooLargeError('typed result exceeds maximum size')` |
| 4479 | `submit_result / not isinstance(actual_result, TaskState) and task.workflow_id is not None / updated != DeliveryBinding(workflow['pr_url'], workflow['approved_sha']) / workflow['delivery_verified_at'] is not None` | `ConflictError("a delivered run's PR/MR and approved head are fixed")` |
| 4543 | `cancel_task / row is None` | `NotFoundError(f'unknown task: {task_id}')` |
| 4546 | `cancel_task / task.state in TERMINAL_STATES` | `ConflictError(f'task {task_id} is already {task.state.value}')` |
| 4564 | `_require_task / row is None` | `NotFoundError(f'unknown task: {task_id}')` |
| 4570 | `_require_open_task / task.state in TERMINAL_STATES` | `ConflictError(f'task {task_id} is already {task.state.value}')` |
| 4586 | `_require_open_task_for_worker` | `ConflictError(f'{base}. {self._held_task_hint(connection, agent_name)}')` |
| 4663 | `_add_message / part_size > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError(f'message part {index} is {part_size} bytes; maximum is {MAX_MESSAGE_PART_BYTES} bytes. Store work product in GitHub and send a URL or compact reference instead.')` |
| 4764 | `ack_event / expires is not None and expires <= now` | `logger.warning('Late ack for event %s: %.1f s past its delivery lease, attempt %s. Raise HUB_EVENT_LEASE_S if this repeats.', row['id'], (now_moment - _parse_timestamp(expires)).total_seconds(), row['delivery_attempts'])` |
| 4943 | `await_assignment / agent is None` | `NotFoundError(f'unknown context: {context_id}')` |
| 4957 | `poll / current is None or current.worker_instance_id != expected_instance` | `ConflictError(f'worker instance for agent {agent.name} has been superseded')` |
| 5006 | `await_assignment` | `AssertionError('unexpected assignment outcome')` |
| 5064 | `poll / worker_instance_id is not None and task is not None and (task.assignee is not None) / agent is None or agent.worker_instance_id != worker_instance_id` | `ConflictError('worker instance has been superseded')` |
| 5212 | `_detect_pause` | `logger.warning('Host pause/clock jump detected: %s', event.payload)` |
| 5403 | `join_orchestrator / workspace_kind not in (None, 'worktree', 'clone')` | `ValueError(f"workspace_kind must be 'worktree' or 'clone' (got {workspace_kind!r})")` |
| 5410 | `join_orchestrator / row is not None and row['standing_role'] != StandingRole.ORCHESTRATOR.value` | `DuplicateAgentError(f'agent {name} is already registered as a worker')` |
| 5424 | `join_orchestrator / profile.workspace_id is not None / owner is not None` | `DuplicateAgentError(f'workspace is occupied by live agent {owner['name']}')` |
| 6138 | `_require_matching_claimant / mismatches` | `TakeoverRefusedError('takeover refused: ' + '; '.join(mismatches) + '. ' + TAKEOVER_REFUSED_REMEDY)` |


### `packages/hub/src/agent_hub/protocol.py`

Workers through A2A.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 119 | `_join_layers / catches ConfigLayerError` | `_invalid(str(exc))` |
| 121 | `_join_layers / catches Exception` | `_invalid(str(exc))` |
| 198 | `_check_schema_version / MetaKeys.SCHEMA_VERSION in metadata / not isinstance(version, int) or isinstance(version, bool) or version != 1` | `UnsupportedSchemaVersionError(version)` |
| 203 | `_require_schema_version / MetaKeys.SCHEMA_VERSION not in metadata` | `UnsupportedSchemaVersionError('metadata.hub.schema_version is required')` |
| 206 | `_require_schema_version / not isinstance(version, int) or isinstance(version, bool) or version != 1` | `UnsupportedSchemaVersionError(version)` |
| 211 | `_require_operation_id / MetaKeys.OPERATION_ID not in metadata` | `MissingRequiredFieldError(f'metadata.{MetaKeys.OPERATION_ID} is required')` |
| 214 | `_require_operation_id / not isinstance(operation_id, str) or not operation_id.strip()` | `MissingRequiredFieldError(f'metadata.{MetaKeys.OPERATION_ID} must be a non-empty string')` |
| 223 | `_require_worker_instance_id / not isinstance(value, str) or not value.strip()` | `MissingRequiredFieldError(f'metadata.{MetaKeys.WORKER_INSTANCE_ID} must be a non-empty string')` |
| 231 | `_require_result / MetaKeys.RESULT not in metadata or metadata[MetaKeys.RESULT] is None` | `ResultValidationError(f'metadata.{MetaKeys.RESULT} is required')` |
| 234 | `_require_result / not isinstance(raw_result, dict)` | `ResultValidationError(f'metadata.{MetaKeys.RESULT} must be an object')` |
| 255 | `parse_error_response` | `_error_response(None, JSONParseError())` |
| 286 | `_check_message_part_sizes / part_size > MAX_MESSAGE_PART_BYTES` | `PayloadTooLargeError(f'message part {index} is {part_size} bytes; maximum is {MAX_MESSAGE_PART_BYTES} bytes. Store work product in GitHub and send a URL or compact reference instead.')` |
| 297 | `_string_list / not isinstance(value, list) or not all((isinstance(item, str) for item in value))` | `_invalid(f'metadata.{field} must be a list of strings')` |
| 308 | `_profile_text / not isinstance(value, str)` | `_invalid(f'metadata.{key} must be a string')` |
| 319 | `_source_value / catches ValueError` | `_invalid(f'metadata.{key} must be one of {allowed}')` |
| 337 | `_profile / else: model is None / source is ModelSource.UNKNOWN` | `_invalid(f'metadata.{MetaKeys.MODEL} needs metadata.{MetaKeys.MODEL_SOURCE} ({ModelSource.ENV.value} or {ModelSource.DECLARED.value})')` |
| 511 | `_wait_advertisement / catches ValueError` | `_invalid(f'metadata.{MetaKeys.WAIT_ADVERTISEMENT}: {exc}')` |
| 520 | `_harness_mode / not valid_wait_mode(value)` | `_invalid(f'metadata.{MetaKeys.HARNESS_MODE} must be a lowercase identifier')` |
| 565 | `dispatch / not isinstance(payload, dict)` | `_error_response(None, InvalidRequestError())` |
| 570 | `dispatch / not isinstance(method, str)` | `_error_response(request_id, InvalidRequestError())` |
| 572 | `dispatch / method not in SUPPORTED_METHODS` | `_error_response(request_id, MethodNotFoundError())` |
| 595 | `dispatch / catches (ResultValidationError, UnsupportedSchemaVersionError, MissingRequiredFieldError, PayloadTooLargeError)` | `_error_response(request_id, error, status_code=400)` |
| 597 | `dispatch / catches (DuplicateAgentError, IdempotencyConflictError)` | `_error_response(request_id, InvalidRequestError(message=str(exc)), status_code=409)` |
| 606 | `dispatch / catches ProtocolError` | `_error_response(request_id, error)` |
| 608 | `dispatch / catches NotFoundError` | `_error_response(request_id, InvalidParamsError(message=str(exc)))` |
| 610 | `dispatch / catches ConflictError` | `_error_response(request_id, InvalidRequestError(message=str(exc)))` |
| 613 | `dispatch / catches Exception` | `_error_response(request_id, InternalError())` |
| 651 | `_send / message.task_id is None / metadata.get(MetaKeys.KIND) == 'closeout_report' / not isinstance(body, dict) or set(body) != {'run_id', 'report'} or (not isinstance(body['run_id'], str))` | `ValueError('invalid closeout submission envelope')` |
| 660 | `_send / message.task_id is None / metadata.get(MetaKeys.KIND) == 'closeout_report' / catches SafeCloseoutError` | `SafeCloseoutProtocolError(InvalidParamsError(message=str(exc)))` |
| 662 | `_send / message.task_id is None / metadata.get(MetaKeys.KIND) == 'closeout_report' / catches (ValueError, TypeError)` | `_invalid('invalid closeout report; check schema, run and known-credential restrictions')` |
| 709 | `_send` | `_invalid(f'metadata.{MetaKeys.KIND} {kind!r} is not a message/send intent on a task')` |
| 721 | `_bridge_compatibility / bridge_version is not None and (not re.fullmatch('[a-zA-Z0-9.+!_-]{1,128}', bridge_version))` | `_invalid(f'metadata.{MetaKeys.BRIDGE_VERSION} must be a package version')` |
| 726 | `_bridge_compatibility / fingerprint is not None and (not isinstance(fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', fingerprint))` | `_invalid(f'metadata.{MetaKeys.RESULT_SCHEMA_SHA256} must be a SHA-256 digest')` |
| 732 | `_bridge_compatibility / bridge_version is not None and hub_version != UNKNOWN and (bridge_version != hub_version)` | `warnings.append(f'bridge version mismatch (bridge {bridge_version}, hub {hub_version})')` |
| 737 | `_bridge_compatibility / (warning := bridge_revision_warning(bridge_source, _robomate_revision()))` | `warnings.append(warning)` |
| 739 | `_bridge_compatibility / fingerprint is None` | `warnings.append('bridge did not report a result schema fingerprint')` |
| 741 | `_bridge_compatibility / else: fingerprint is None / fingerprint != hub_fingerprint` | `warnings.append('result schema fingerprint mismatch')` |
| 743 | `_bridge_compatibility / else: fingerprint is None / fingerprint != hub_fingerprint` | `logger.warning('Worker %s registration refused: %s', agent_name, warning)` |
| 744 | `_bridge_compatibility / else: fingerprint is None / fingerprint != hub_fingerprint` | `_invalid(f'worker {agent_name} registration refused: {warning}. Ask the operator to update the bridge install and restart the agents.')` |
| 761 | `_join_worker / _text(message).upper() != JOIN_TEXT` | `_invalid(f'a message with no taskId must be the {JOIN_TEXT} join')` |
| 767 | `_join_worker / not isinstance(name, str) or not name.strip()` | `_invalid(f'join requires metadata.{MetaKeys.AGENT}')` |
| 771 | `_join_worker / catches ValueError` | `_invalid(str(exc))` |
| 777 | `_join_worker / catches ValueError` | `_invalid(f'metadata.{MetaKeys.STANDING_ROLE} must be one of {allowed}')` |
| 780 | `_join_worker / standing_role not in WORKER_STANDING_ROLES` | `_invalid(f'metadata.{MetaKeys.STANDING_ROLE} must be one of {allowed}')` |
| 783 | `_join_worker / not isinstance(raw_takeover, bool)` | `_invalid(f'metadata.{MetaKeys.TAKEOVER} must be a boolean')` |
| 788 | `_join_worker / catches ValueError` | `_invalid(str(exc))` |
| 805 | `_join_worker / not isinstance(raw_explicit, bool)` | `_invalid(f'metadata.{MetaKeys.WORKSPACE_EXPLICIT} must be a boolean')` |
| 809 | `_join_worker / raw_path is not None and (not isinstance(raw_path, str) or not raw_path.strip())` | `_invalid(f'metadata.{MetaKeys.WORKSPACE_PATH} must be a non-empty string')` |
| 823 | `_join_worker / workspace_explicit / profile.workspace_id is None` | `_invalid(f'explicit HUB_WORKSPACE {reported_path or '(unset)'} has no matching identity for agent {agent_name!r}; provision a clone with robomate workspace --clone for that agent, or unset HUB_WORKSPACE to use a generated worktree')` |
| 830 | `_join_worker / workspace_explicit / reported_path is None` | `_invalid(f'explicit join for agent {agent_name!r} names no metadata.{MetaKeys.WORKSPACE_PATH}')` |
| 843 | `_join_worker / else: workspace_explicit / self.worktree_manager is not None / catches Exception / isinstance(exc, WorktreeError)` | `_invalid(str(exc))` |
| 844 | `_join_worker / else: workspace_explicit / self.worktree_manager is not None / catches Exception` | `re-raise` |
| 930 | `_join_worker / registered and compatibility['warning']` | `logger.warning('Worker %s registration: %s', agent_name, compatibility['warning'])` |
| 953 | `_heartbeat / not isinstance(name, str) or not name.strip()` | `_invalid(f'heartbeat requires metadata.{MetaKeys.AGENT}')` |
| 959 | `_heartbeat / current_task_id is not None and (not isinstance(current_task_id, str) or not current_task_id.strip())` | `_invalid(f'metadata.{MetaKeys.CURRENT_TASK_ID} must be a non-empty string when present')` |
| 1002 | `_result / result_size > MAX_TYPED_RESULT_BYTES` | `PayloadTooLargeError(f'typed result is {result_size} bytes; maximum is {MAX_TYPED_RESULT_BYTES} bytes. Store work product in GitHub and submit only references and compact metadata.')` |
| 1020 | `_result / else: task.role in RESULT_MODELS / else: 'outcome' in result_dict / else: 'verdict' in result_dict` | `ValueError("result must specify 'outcome' or 'verdict'")` |
| 1025 | `_result / catches ValidationError` | `ResultValidationError(f'{loc}: {msg}' if loc else msg)` |
| 1027 | `_result / catches ValueError` | `ResultValidationError(str(exc))` |
| 1051 | `_result / catches ValueError` | `ResultValidationError(str(exc))` |
| 1064 | `_stream / message.task_id is not None / metadata.get(MetaKeys.KIND) != 'question'` | `_invalid(f'a streaming call on a task must be metadata.{MetaKeys.KIND}=question')` |
| 1070 | `_stream / message.task_id is not None / not question` | `_invalid('a question needs text')` |
| 1084 | `_stream / _text(message).upper() != NEXT_TEXT` | `_invalid(f'a streaming call with no taskId must be the {NEXT_TEXT} poll')` |
| 1229 | `_timeout / requested is not None and (not isinstance(requested, int &#124; float) or isinstance(requested, bool) or (not 0 <= requested < math.inf))` | `_invalid(f'metadata.{MetaKeys.TIMEOUT_S} must be finite non-negative seconds')` |
| 1242 | `_get_task / record is None` | `ProtocolError(TaskNotFoundError())` |
| 1252 | `_cancel_task / record is None` | `ProtocolError(TaskNotFoundError())` |
| 1256 | `_cancel_task / catches ConflictError` | `ProtocolError(TaskNotCancelableError(message=str(exc)))` |
| 1267 | `_resolve_agent / message.context_id / agent is None` | `_invalid(f'unknown contextId {message.context_id!r}; join first')` |
| 1274 | `_resolve_agent / isinstance(name, str) and name.strip() / agent is None` | `_invalid(f'unknown agent {name!r}; join first')` |
| 1277 | `_resolve_agent` | `_invalid(f'the message needs a contextId or metadata.{MetaKeys.AGENT}')` |
| 1284 | `_require_current_instance / instance_id != agent.worker_instance_id` | `_invalid(f'worker instance for agent {agent.name} has been superseded')` |
| 1286 | `_require_current_instance / agent.status.value == 'lost'` | `_invalid(f'agent {agent.name} is lost; join with a new worker instance')` |
| 1294 | `_owned_task / task is None` | `ProtocolError(TaskNotFoundError(message=f'task {task_id} not found. {hint}.'))` |
| 1298 | `_owned_task / task.assignee != agent.name` | `_invalid(f'task {task_id} is not assigned to {agent.name}. {hint}.')` |
| 1307 | `_validate / catches ValidationError` | `ProtocolError(InvalidParamsError(message=_first_error(exc)))` |


### `packages/hub/src/agent_hub/rpc.py`

Alice, operator CLI, and the worker bridge's hub reads.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 125 | `parse_caller / actor is None or session is None` | `RpcError(INVALID_REQUEST, f'{ACTOR_HEADER} and {SESSION_HEADER} go together')` |
| 128 | `parse_caller / not actor or len(actor) > MAX_ACTOR_LENGTH` | `RpcError(INVALID_REQUEST, f'{ACTOR_HEADER} must be 1 to {MAX_ACTOR_LENGTH} characters')` |
| 134 | `parse_caller / catches ValueError` | `RpcError(INVALID_REQUEST, f'{SESSION_HEADER} must be a UUID')` |
| 147 | `require_operator / expected is None` | `RpcError(OPERATOR_REQUIRED, 'this hub has no operator credential loaded')` |
| 150 | `require_operator / candidate is None or not token_matches(candidate.strip(), expected)` | `RpcError(OPERATOR_REQUIRED, f'{OPERATOR_HEADER} with the operator token is required')` |
| 225 | `dispatch / catches RpcError` | `_error(request_id, exc.code, exc.message)` |
| 231 | `dispatch / catches Exception` | `_error(request_id, code, str(exc))` |
| 263 | `_dispatch / not isinstance(payload, dict) or payload.get('jsonrpc') != '2.0' or (not isinstance(payload.get('method'), str)) or ('id' not in payload) or (not _valid_id(payload['id']))` | `RpcError(INVALID_REQUEST, 'Invalid Request')` |
| 274 | `_dispatch / method == 'hub.status' and self.hub_info is not None / not isinstance(params, dict) or params` | `RpcError(INVALID_PARAMS, 'hub.status takes no params')` |
| 313 | `_dispatch / method == 'hub.report' / not isinstance(params, dict) or params.keys() - {'run_id'}` | `RpcError(INVALID_PARAMS, 'hub.report takes an optional run_id')` |
| 328 | `_dispatch / method == 'hub.abandon' / not isinstance(params, dict) or params.keys() - {'run_id', 'reason'} or (not isinstance(params.get('run_id'), str)) or ('reason' in params and (not isinstance(params['reason'], str)))` | `RpcError(INVALID_PARAMS, 'hub.abandon takes a run_id and optional reason')` |
| 343 | `_dispatch / method == 'hub.timeline' / not isinstance(params, dict) or params.keys() - allowed_keys` | `RpcError(INVALID_PARAMS, 'hub.timeline accepts only run_id, cursor, after_watermarks, tail, limit, notes, wait_s')` |
| 363 | `_dispatch / method == 'hub.timeline' / not isinstance(notes, bool)` | `RpcError(INVALID_PARAMS, 'notes must be a boolean')` |
| 366 | `_dispatch / method == 'hub.timeline' / wait_s > 0 and raw_watermarks is None` | `RpcError(INVALID_PARAMS, 'wait_s requires after_watermarks')` |
| 368 | `_dispatch / method == 'hub.timeline' / raw_watermarks is not None and cursor is not None` | `RpcError(INVALID_PARAMS, 'give either cursor or after_watermarks, not both')` |
| 370 | `_dispatch / method == 'hub.timeline' / tail is not None and (cursor is not None or raw_watermarks is not None)` | `RpcError(INVALID_PARAMS, 'give tail without cursor or after_watermarks')` |
| 394 | `_dispatch / method == 'hub.snapshot' / not isinstance(params, dict) or params` | `RpcError(INVALID_PARAMS, 'hub.snapshot takes no params')` |
| 413 | `_dispatch / method == 'hub.questions' / not isinstance(params, dict) or params` | `RpcError(INVALID_PARAMS, 'hub.questions takes no params')` |
| 423 | `_dispatch / method == 'hub.operator_answer' / not isinstance(params, dict) or set(params) != {'question_id'} or type(question_id) is not int` | `RpcError(INVALID_PARAMS, 'hub.operator_answer takes an integer question_id')` |
| 434 | `_dispatch / method == 'hub.get_statement' / not isinstance(params, dict) or not isinstance(sha, str) or (not sha.strip())` | `RpcError(INVALID_PARAMS, 'hub.get_statement takes a string sha256')` |
| 448 | `_dispatch / method == 'hub.answer' / not isinstance(params, dict) or set(params) != {'question_id', 'answer'} or type(params['question_id']) is not int or (not isinstance(params['answer'], str))` | `RpcError(INVALID_PARAMS, 'hub.answer takes an integer question_id and a string answer')` |
| 460 | `_dispatch / method == 'hub.submit' / not isinstance(params, dict)` | `RpcError(INVALID_PARAMS, 'hub.submit takes an object params')` |
| 465 | `_dispatch / method == 'hub.submit' / not isinstance(statement, str)` | `RpcError(INVALID_PARAMS, 'hub.submit takes a string statement')` |
| 467 | `_dispatch / method == 'hub.submit' / policy is not None and (not isinstance(policy, dict))` | `RpcError(INVALID_PARAMS, 'hub.submit policy must be an object')` |
| 469 | `_dispatch / method == 'hub.submit' / not isinstance(source, str)` | `RpcError(INVALID_PARAMS, 'hub.submit source must be a string')` |
| 493 | `_dispatch / method == 'hub.workspace' / not isinstance(params, dict)` | `RpcError(INVALID_PARAMS, 'hub.workspace takes an object params')` |
| 496 | `_dispatch / method == 'hub.workspace' / not isinstance(raw_agent, str) or not raw_agent.strip()` | `RpcError(INVALID_PARAMS, 'hub.workspace takes a string agent name')` |
| 500 | `_dispatch / method == 'hub.workspace' / catches ValueError` | `RpcError(INVALID_PARAMS, str(exc))` |
| 502 | `_dispatch / method == 'hub.workspace' / self.worktree_manager is None` | `RpcError(INVALID_PARAMS, 'hub has no repository context; worktree creation needs a checkout hub')` |
| 511 | `_dispatch / method == 'hub.workspace' / catches WorktreeError` | `RpcError(INVALID_PARAMS, str(exc))` |
| 519 | `_dispatch / method == 'join' / caller is None` | `RpcError(INVALID_REQUEST, 'orchestrator session headers are required')` |
| 525 | `_dispatch / method == 'join' / name != caller[0]` | `RpcError(INVALID_PARAMS, 'join name must match the actor header')` |
| 529 | `_dispatch / method == 'join' / self.guides_dir is None` | `RpcError(NOT_FOUND, 'orchestrator guide is unavailable')` |
| 536 | `_dispatch / method == 'join' / catches HTTPException` | `RpcError(NOT_FOUND, str(exc.detail))` |
| 567 | `_dispatch / method == 'join' / catches ConfigLayerError` | `RpcError(INVALID_PARAMS, str(exc))` |
| 603 | `_dispatch / method == 'join' / params.workspace_explicit / params.profile.workspace_id is None` | `RpcError(INVALID_PARAMS, f'explicit HUB_WORKSPACE {reported_path or '(unset)'} has no matching identity for agent {name!r}; provision a clone with robomate workspace --clone for that agent, or unset HUB_WORKSPACE to use a generated worktree')` |
| 611 | `_dispatch / method == 'join' / params.workspace_explicit / reported_path is None` | `RpcError(INVALID_PARAMS, 'explicit orchestrator join names no workspace_path')` |
| 623 | `_dispatch / method == 'join' / else: params.workspace_explicit / self.worktree_manager is not None / catches WorktreeError` | `RpcError(INVALID_PARAMS, str(exc))` |
| 639 | `_dispatch / method == 'join' / catches ValueError` | `RpcError(INVALID_PARAMS, str(exc))` |
| 652 | `_dispatch / method == 'join' / (warning := bridge_revision_warning(bridge_source, _robomate_revision()))` | `logger.warning('Orchestrator %s join: %s', name, warning)` |
| 713 | `_dispatch / method == 'hub.heartbeat' / caller is None` | `RpcError(INVALID_REQUEST, 'orchestrator session headers are required')` |
| 716 | `_dispatch / method == 'hub.heartbeat' / not isinstance(params, dict) or set(params) - {'detach'}` | `RpcError(INVALID_PARAMS, 'hub.heartbeat accepts only detach')` |
| 719 | `_dispatch / method == 'hub.heartbeat' / not isinstance(detach, bool)` | `RpcError(INVALID_PARAMS, 'detach must be a boolean')` |
| 730 | `_dispatch / method == 'hub.record_calls' / caller is None` | `RpcError(INVALID_REQUEST, 'orchestrator session headers are required')` |
| 734 | `_dispatch / method == 'hub.record_calls' / not isinstance(rows, list) or len(rows) > 32` | `RpcError(INVALID_PARAMS, 'calls must be a list of at most 32 rows')` |
| 742 | `_dispatch / method == 'hub.record_calls' / catches RpcError / exc.code != INVALID_PARAMS` | `re-raise` |
| 753 | `_dispatch / operation is None` | `RpcError(METHOD_NOT_FOUND, 'Method not found')` |
| 757 | `_dispatch / not isinstance(params, dict)` | `RpcError(INVALID_PARAMS, 'params must be an object')` |
| 760 | `_dispatch / unexpected` | `RpcError(INVALID_PARAMS, 'unexpected closeout params' if 'closeout_report' in method else f'unexpected params for {method}: {unexpected}')` |
| 769 | `_dispatch / caller is None` | `RpcError(INVALID_REQUEST, f'{method} requires the {ACTOR_HEADER} and {SESSION_HEADER} headers')` |
| 795 | `_dispatch / self.orchestrator is not None and caller[1] != self.orchestrator.session` | `RpcError(CONFLICT, 'superseded by a newer orchestrator session')` |
| 833 | `_run_timeline_hold / disconnected in done and (not work.done())` | `RpcError(CONFLICT, 'timeline follow cancelled')` |
| 839 | `_run_timeline_hold / catches BaseException` | `re-raise` |
| 891 | `_run_held / disconnected in done or held.detached` | `RpcError(CONFLICT, 'orchestrator call cancelled')` |
| 900 | `_run_held / catches BaseException` | `re-raise` |
| 940 | `_call_record / not isinstance(row, dict) or set(row) != {'boundary', 'actor', 'tool', 'outcome', 'bytes_in', 'bytes_out', 'started', 'finished', 'status', 'content_bytes', 'repeat_bytes', 'task_id'}` | `RpcError(INVALID_PARAMS, 'invalid call record')` |
| 942 | `_call_record / row['boundary'] != 'mcp' or row['actor'] != actor` | `RpcError(INVALID_PARAMS, 'call record actor or boundary mismatch')` |
| 955 | `_call_record / row['tool'] not in (*OPERATIONS, 'join', 'whoami', 'initialize', 'tools/list', 'ping', 'resources/list', 'prompts/list', 'unknown', 'other')` | `RpcError(INVALID_PARAMS, 'invalid call tool')` |
| 957 | `_call_record / row['outcome'] not in ('ok', 'error', 'null_event', 'event')` | `RpcError(INVALID_PARAMS, 'invalid call outcome')` |
| 963 | `_call_record / key in ('bytes_in', 'bytes_out') and value is None or (value is not None and (type(value) is not int or value < 0))` | `RpcError(INVALID_PARAMS, f'invalid {key}')` |
| 967 | `_call_record / row['status'] is not None or (row['task_id'] is not None and hub_id(row['task_id']) is None)` | `RpcError(INVALID_PARAMS, 'invalid call status or task_id')` |
| 970 | `_call_record / not isinstance(row[key], str) or len(row[key]) > 128` | `RpcError(INVALID_PARAMS, f'invalid {key}')` |
| 975 | `_call_record / catches ValueError` | `RpcError(INVALID_PARAMS, 'invalid call timestamps')` |
| 977 | `_call_record / started.tzinfo is None or finished.tzinfo is None` | `RpcError(INVALID_PARAMS, 'invalid call timestamps')` |
| 981 | `_call_record / row['repeat_bytes'] is not None and (row['content_bytes'] is None or row['repeat_bytes'] > row['content_bytes'])` | `RpcError(INVALID_PARAMS, 'invalid repeat_bytes')` |
| 992 | `_wait_advertisement / catches ValueError` | `RpcError(INVALID_PARAMS, f'wait_advertisement: {exc}')` |
| 1002 | `_harness_mode / not valid_wait_mode(raw)` | `RpcError(INVALID_REQUEST, f'{HARNESS_MODE_HEADER} must be a lowercase identifier')` |
| 1015 | `_check_session / session in self._superseded_sessions` | `RpcError(CONFLICT, 'superseded by a newer orchestrator session')` |
| 1030 | `_check_session / current is not None / current.session == session / current.actor != actor` | `RpcError(CONFLICT, 'orchestrator session belongs to another actor')` |
| 1033 | `_check_session / current is not None / current.session == session / not detaching and activity is not None and activity.detached` | `RpcError(CONFLICT, 'orchestrator session detached')` |
| 1035 | `_check_session / current is not None / else: current.session == session / not takeover` | `RpcError(CONFLICT, 'an orchestrator is already attached; join with takeover=true')` |


### `packages/hub/src/agent_hub/merge_gate.py`

Alice and operator CLI.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 111 | `run_gh / executable is None` | `MergeGateError('the gh CLI is not on PATH')` |
| 125 | `run_gh / catches TimeoutError` | `MergeGateError(f'{_describe(args)} timed out after {GH_TIMEOUT_S:g} s')` |
| 144 | `_communicate / catches (TimeoutError, asyncio.CancelledError)` | `re-raise` |
| 162 | `parse / match is None` | `ValueError(f'not a pull request URL: {url!r}')` |
| 213 | `from_origin / '://' in text / catches ValueError` | `MergeGateError("the origin's host or port is malformed")` |
| 216 | `from_origin / '://' in text / scheme not in ('https', 'ssh')` | `MergeGateError(f'the GitHub gate needs an https or ssh origin, not {scheme or 'none'}://')` |
| 220 | `from_origin / '://' in text / scheme == 'https' and port not in (None, 443)` | `MergeGateError(f'GitHub on HTTPS port {port} is not supported; only the default port')` |
| 230 | `from_origin / else: '://' in text / else: (match := _SCP_ORIGIN_RE.fullmatch(text))` | `MergeGateError('the origin is not an SSH or HTTPS remote URL')` |
| 241 | `from_origin / len(segments) != 2 or any((segment in ('.', '..') for segment in segments)) or (not _OWNER_RE.fullmatch(segments[0])) or (not _REPO_RE.fullmatch(segments[1])) or (segments[1] in ('.', '..'))` | `MergeGateError(f'cannot read a GitHub repository from the origin on host {host!r}')` |
| 245 | `from_origin / not _HOST_RE.fullmatch(host)` | `MergeGateError(f'cannot read a GitHub repository from the origin on host {host!r}')` |
| 267 | `refuse` | `MergeGateError(f"refusing pull request URL {shown!r}: {reason}; this hub's GitHub repository is {self.web_url}")` |
| 273 | `parse_pr_url / not text.isascii() or not text.isprintable() or ' ' in text` | `refuse('it contains whitespace, control or non-ASCII characters')` |
| 275 | `parse_pr_url / not text.startswith('https://')` | `refuse('only https:// is accepted')` |
| 277 | `parse_pr_url / '?' in text or '#' in text` | `refuse('a query or fragment is not accepted')` |
| 279 | `parse_pr_url / '%' in text or '\\' in text` | `refuse('percent-encoding and backslashes are not accepted')` |
| 282 | `parse_pr_url / '@' in authority` | `refuse('userinfo is not accepted')` |
| 285 | `parse_pr_url / colon and port != '443'` | `refuse(f'port {port!r} is not accepted; only the default HTTPS port')` |
| 287 | `parse_pr_url / not _HOST_RE.fullmatch(host)` | `refuse('the host is malformed')` |
| 289 | `parse_pr_url / host.lower() != self.host` | `refuse(f"host {host!r} is not this hub's GitHub host")` |
| 295 | `parse_pr_url / len(segments) != 4 or segments[2] != 'pull' or (not _NUMBER_RE.fullmatch(segments[3]))` | `refuse('the path must end at /pull/<n>')` |
| 302 | `parse_pr_url / segments[0] in ('.', '..') or segments[1] in ('.', '..') or (not _OWNER_RE.fullmatch(segments[0])) or (not _REPO_RE.fullmatch(segments[1]))` | `refuse('the owner or repo name is malformed')` |
| 304 | `parse_pr_url / [s.lower() for s in segments[:2]] != [self.owner.lower(), self.repo.lower()]` | `refuse("it is not this hub's repository")` |
| 353 | `_merged_sha / not isinstance(value, str) or not SHA_HEX_40_RE.fullmatch(value)` | `MergeGateError('forge reported a merge commit that is not a commit SHA')` |
| 448 | `_poll_gate / else: signals is None / isinstance(read, Stopped) / report is None` | `MergeGateError('the hub is shutting down; the merge gate was not evaluated')` |
| 503 | `check / not SHA_HEX_40_RE.fullmatch(expected_head_sha)` | `ValueError('expected_head_sha must be a 40-character hex commit SHA')` |
| 531 | `_snapshot / not SHA_HEX_40_RE.fullmatch(head)` | `MergeGateError('gh pr view reported a head that is not a commit SHA')` |
| 551 | `_snapshot / not isinstance(behind_by, int) or isinstance(behind_by, bool)` | `MergeGateError('gh api compare did not report behind_by')` |
| 593 | `_checks` | `_failure(args, result)` |
| 603 | `_workflow_count / not isinstance(count, int) or isinstance(count, bool)` | `_failure(args, result)` |
| 609 | `_json / result.returncode != 0` | `_failure(args, result)` |
| 613 | `_json / catches json.JSONDecodeError` | `MergeGateError(f'{_describe(args)} printed invalid JSON')` |
| 615 | `_json / not isinstance(data, dict)` | `MergeGateError(f'{_describe(args)} did not print a JSON object')` |
| 622 | `_string / not isinstance(value, str)` | `MergeGateError(f'gh output is missing {key}')` |
| 628 | `_check / not isinstance(item, dict)` | `MergeGateError('gh pr checks printed a check that is not an object')` |
| 646 | `_failure` | `MergeGateError(f'{_describe(args)} failed: {detail}')` |
| 662 | `check` | `MergeGateError(f'the GitHub merge gate is unavailable: {self.reason}')` |


### `packages/hub/src/agent_hub/gitlab_gate.py`

Alice and operator CLI.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 88 | `run_glab / executable is None` | `GitLabGateError('the glab CLI is not on PATH')` |
| 101 | `run_glab / catches TimeoutError` | `GitLabGateError(f'{_describe(args)} timed out after {GLAB_TIMEOUT_S:g} s')` |
| 156 | `from_origin / '://' in text / catches ValueError` | `GitLabGateError("the origin's host or port is malformed")` |
| 159 | `from_origin / '://' in text / scheme not in ('https', 'ssh')` | `GitLabGateError(f'the GitLab gate needs an https or ssh origin, not {scheme or 'none'}://')` |
| 163 | `from_origin / '://' in text / scheme == 'https' and port not in (None, 443)` | `GitLabGateError(f'GitLab on HTTPS port {port} is not supported; only the default port')` |
| 173 | `from_origin / else: '://' in text / else: (match := _SCP_ORIGIN_RE.fullmatch(text))` | `GitLabGateError('the origin is not an SSH or HTTPS remote URL')` |
| 178 | `from_origin / not _HOST_RE.fullmatch(host) or segments is None` | `GitLabGateError(f'cannot read a GitLab project from the origin on host {host!r}')` |
| 196 | `refuse` | `GitLabGateError(f"refusing merge request URL {shown!r}: {reason}; this hub's GitLab project is {self.web_url}")` |
| 202 | `parse_mr_url / not text.isascii() or not text.isprintable() or ' ' in text` | `refuse('it contains whitespace, control or non-ASCII characters')` |
| 204 | `parse_mr_url / not text.startswith('https://')` | `refuse('only https:// is accepted')` |
| 206 | `parse_mr_url / '?' in text or '#' in text` | `refuse('a query or fragment is not accepted')` |
| 208 | `parse_mr_url / '%' in text or '\\' in text` | `refuse('percent-encoding and backslashes are not accepted')` |
| 211 | `parse_mr_url / '@' in authority` | `refuse('userinfo is not accepted')` |
| 214 | `parse_mr_url / colon and port != '443'` | `refuse(f'port {port!r} is not accepted; only the default HTTPS port')` |
| 216 | `parse_mr_url / not _HOST_RE.fullmatch(host)` | `refuse('the host is malformed')` |
| 218 | `parse_mr_url / host.lower() != self.host` | `refuse(f"host {host!r} is not this hub's GitLab host")` |
| 225 | `parse_mr_url / len(segments) < 4 or segments[-3:-1] != ['-', 'merge_requests'] or (not _IID_RE.fullmatch(segments[-1]))` | `refuse('the path must end at /-/merge_requests/<iid>')` |
| 228 | `parse_mr_url / project is None` | `refuse('the project path has an empty, dot or invalid segment')` |
| 230 | `parse_mr_url / [s.lower() for s in project] != [s.lower() for s in self.segments]` | `refuse("it is not this hub's project")` |
| 374 | `check / not SHA_HEX_40_RE.fullmatch(expected_head_sha)` | `ValueError('expected_head_sha must be a 40-character hex commit SHA')` |
| 402 | `_snapshot / not SHA_HEX_40_RE.fullmatch(head)` | `GitLabGateError(f'glab api reported an MR head that is not a commit SHA: {head!r}')` |
| 416 | `_snapshot / not isinstance(commit_data, dict) or 'id' not in commit_data` | `GitLabGateError('glab api branch query did not return commit.id')` |
| 550 | `_has_ci_config / not is_definite_ci_absence(result.stdout, result.stderr)` | `_failure(file_args, result)` |
| 563 | `_json / catches json.JSONDecodeError` | `GitLabGateError(f'{_describe(args)} printed invalid JSON')` |
| 565 | `_json / not isinstance(data, dict)` | `GitLabGateError(f'{_describe(args)} did not print a JSON object')` |
| 567 | `_json / 'message' in data and any((err in str(data['message']) for err in ('404', '401', '403')))` | `_failure(args, result)` |
| 569 | `_json / 'error' in data` | `_failure(args, result)` |
| 579 | `_json_list / text.startswith('{')` | `_failure(args, result)` |
| 583 | `_json_list / catches (json.JSONDecodeError, ValueError)` | `GitLabGateError(f'{_describe(args)} printed invalid JSON')` |
| 596 | `check` | `GitLabGateError(f'the GitLab merge gate is unavailable: {self.reason}')` |
| 612 | `_decode_json_arrays / not isinstance(val, list)` | `ValueError(f'Expected JSON array, got {type(val).__name__}')` |
| 620 | `_check_result / result.returncode != 0 or HTTP_ERROR_RE.search(result.stderr)` | `_failure(args, result)` |
| 637 | `_failure` | `GitLabGateError(f'{_describe(args)} failed: {detail}')` |


### `packages/hub/src/agent_hub/branches.py`

Alice via assign_task.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 70 | `branch_name / catches ValueError` | `BranchError(f'invalid branch label {label!r}: {exc}')` |
| 90 | `_ref_exists / catches (subprocess.TimeoutExpired, OSError)` | `logger.warning('cannot check ref %s in %s: %s', ref, common, exc)` |
| 91 | `_ref_exists / catches (subprocess.TimeoutExpired, OSError)` | `BranchError(f'cannot check whether branch ref {ref!r} exists: {exc}')` |
| 109 | `ensure_branch_available / _ref_exists(common, local_ref)` | `BranchError(f'branch {branch!r} already exists locally ({local_ref})')` |
| 112 | `ensure_branch_available / _ref_exists(common, origin_ref)` | `BranchError(f'branch {branch!r} already exists on origin ({origin_ref})')` |


### `packages/hub/src/agent_hub/submit.py`

Operator CLI via robomate submit.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 30 | `_allow_no_ci_str` | `ValueError(f'unknown allow_no_ci={value!r}; want one of auto, true, false')` |
| 41 | `_apply_policy_override / not parts or not all((part.strip() for part in parts))` | `ValueError(f'invalid --policy key {key!r}')` |
| 59 | `_apply_policy_override / not isinstance(existing, dict)` | `ValueError(f'invalid --policy key {key!r}: {part!r} is not a table')` |
| 73 | `_resolve_policy / overrides / not isinstance(key, str) or not key.strip()` | `ValueError('policy override keys must be non-empty strings')` |
| 82 | `_resolve_policy / catches ValidationError` | `ValueError(f'invalid workflow policy: {details}')` |
| 113 | `submit_statement / not isinstance(statement, str) or not statement.strip()` | `ValueError('statement must not be empty')` |
| 116 | `submit_statement / len(data) > MAX_STATEMENT_BYTES` | `PayloadTooLargeError(f'statement is {len(data)} bytes; maximum is {MAX_STATEMENT_BYTES} bytes so it fits in one 16 KiB message part with its envelope. Shorten the statement, or put the detail in an issue and submit that instead.')` |
| 124 | `submit_statement / not origin` | `ConflictError('hub has no origin recorded; restart with &#96;robomate up&#96; which records origin (submit cannot bind the forge gate without it)')` |
| 142 | `submit_statement / catches Exception` | `ValueError(f'invalid configuration: {exc}')` |
| 146 | `submit_statement / catches ValueError` | `ValueError(str(exc))` |
| 151 | `submit_statement / catches ValueError` | `ValueError(str(exc))` |
| 164 | `preflight / forge == 'gitlab' / check.status == 'refuse'` | `ConflictError(f'{check.name}: {check.detail}')` |
| 180 | `preflight / check.status == 'refuse'` | `ConflictError(f'{check.name}: {check.detail}')` |
| 192 | `submit_statement / isinstance(ci_status, Stopped)` | `ConflictError('the hub is shutting down before the forge preflight finished; the statement was not queued')` |
| 207 | `submit_statement / allow_no_ci_input == 'auto' / else: ci_status == 'pass' / else: ci_status == 'note' / else: ci_status is None` | `ConflictError('CI configuration probe failed')` |
| 215 | `submit_statement / catches ValidationError` | `ValueError(f'invalid resolved workflow policy: {exc}')` |


### `packages/hub/src/agent_hub/closeout.py`

Worker report submission and Alice's collection/report tools.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 101 | `_run / row is None` | `NotFoundError('unknown closeout run')` |
| 110 | `_collection / row is None` | `ConflictError('closeout reports have not been requested for this run')` |
| 182 | `_effective_closeout_timeout / isinstance(raw, bool) or not isinstance(raw, (int, float))` | `ValueError(f'closeout timeout_s must be greater than zero and at most {CLOSEOUT_WAIT_MAX_S}')` |
| 186 | `_effective_closeout_timeout / not math.isfinite(float(raw)) or not 0 < float(raw) <= CLOSEOUT_WAIT_MAX_S` | `ValueError(f'closeout timeout_s must be greater than zero and at most {CLOSEOUT_WAIT_MAX_S}')` |
| 201 | `request / run['status'] not in ('active', 'paused', 'escalated')` | `ConflictError('closeout collection requires a live run')` |
| 239 | `request / existing is None / orchestrators and (not any((row['author'] == author for row in orchestrators)))` | `ConflictError('orchestrator is not a member of this run')` |
| 241 | `request / existing is None / any((agent['name'] == author for agent in participants))` | `ConflictError('orchestrator author conflicts with a worker in this run')` |
| 255 | `request / else: existing is None / expected is None or expected['author'] != author` | `ConflictError('orchestrator is not a member of this closeout collection')` |
| 280 | `submit / any((secret and secret in text for text in strings(report) for secret in store.known_credentials))` | `ValueError('closeout report contains a known credential; omit credentials')` |
| 282 | `submit / len(raw.encode('utf-8')) > MAX_TYPED_RESULT_BYTES` | `PayloadTooLargeError('closeout report exceeds 32 KiB')` |
| 286 | `submit / catches ValidationError` | `SafeCloseoutError(_validation_message(exc))` |
| 299 | `submit / expected is None or expected['author_kind'] != kind` | `ConflictError('caller is not an expected author in this run')` |
| 301 | `submit / run['status'] not in ('active', 'paused', 'escalated') or collection['finalized_at']` | `ConflictError('closeout collection is finalized')` |
| 305 | `submit / kind == 'worker' / agent.status.value in ('released', 'lost')` | `ConflictError('closeout author is released or lost')` |
| 307 | `submit / kind == 'worker' / agent.worker_instance_id != session or agent.context_id != expected['context_id']` | `ConflictError('closeout author session does not match this run')` |
| 314 | `submit / previous is not None / previous['report_json'] != canonical` | `ConflictError('a different final closeout report is already stored')` |
| 322 | `submit / missing['missing_reason']` | `ConflictError('closeout submission window has ended for this author')` |
| 333 | `submit / any((item.finding_id and item.finding_id not in findings for item in parsed.outstanding_items))` | `SafeCloseoutError('closeout finding_id does not refer to a finding in this run')` |


### `packages/hub/src/agent_hub/orchestrator.py`

Alice.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 78 | `_caller / caller is None` | `RuntimeError('no caller to attribute this operation to')` |
| 139 | `start_workflow` | `RuntimeError('start_workflow returned an unknown workflow')` |
| 186 | `check_merge_gate / catches Exception` | `re-raise` |
| 216 | `set_workflow_status / workflow_status == WorkflowStatus.DONE / not run_id` | `ValueError('done requires the run_id from get_state for the run being finished')` |
| 226 | `set_workflow_status / workflow_status == WorkflowStatus.DONE / target is not None / CALLER.get() is not None and caller.session != self.store.activity.orchestrator_session` | `ConflictError('superseded by a newer orchestrator session')` |
| 237 | `set_workflow_status / else: workflow_status == WorkflowStatus.DONE / run_id is not None` | `ValueError('run_id is only used for done')` |
| 248 | `log_decision / key is None and summary.startswith('event:')` | `logger.warning('log_decision summary starts with \'event:\' but no key was passed; pass the checkpoint as key="event:<event-id>:<action>" for dedupe and retry')` |


### `packages/hub/src/agent_hub/forge_preflight.py`

Operator CLI during launch and submit.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 89 | `gitlab_preflight / catches GitLabGateError` | `PreflightCheck('Project readable', 'refuse', str(exc))` |
| 112 | `gitlab_preflight` | `PreflightCheck('glab version', 'pass' if supported else 'warn', 'glab >= 1.36.0' if supported else 'glab missing, unreadable, or older than 1.36.0')` |
| 121 | `gitlab_preflight` | `PreflightCheck('Authenticated', 'pass' if authenticated else 'warn', f'origin host {project.host}' if authenticated else 'cannot verify origin-host authentication')` |
| 135 | `gitlab_preflight / facts.is_valid / not facts.web_url_matches` | `PreflightCheck('Project readable', 'refuse', f'project web_url {web_url!r} differs from expected {project.web_url!r}; a relative URL root or project mismatch would make the gate report on the wrong project. See https://github.com/RoboNater/robomate/issues/80')` |
| 147 | `gitlab_preflight / facts.is_valid / else: not facts.web_url_matches` | `PreflightCheck('Project readable', 'pass' if verified else 'warn', 'web_url matches; developer access or more' if verified else 'project readable, but web_url or developer access cannot be verified')` |
| 157 | `gitlab_preflight / else: facts.is_valid` | `PreflightCheck('Project readable', 'warn', 'cannot read origin project')` |
| 162 | `gitlab_preflight / data is None` | `PreflightCheck(name, 'warn', 'cannot check without verified origin project settings')` |
| 171 | `gitlab_preflight` | `PreflightCheck('Unsupported settings', 'refuse' if errors else 'pass', ' '.join(errors) + ' Disable these settings in project Settings > Merge requests.' if errors else 'no definite unsupported settings reported by the project API')` |
| 181 | `gitlab_preflight` | `PreflightCheck('Auto DevOps', 'pass' if auto is False else 'warn', 'off' if auto is False else 'on or unknown; when on, the gate cannot report no_workflows')` |
| 191 | `gitlab_preflight` | `PreflightCheck('Pipelines must succeed', 'pass' if pipelines is True else 'note', 'on' if pipelines is True else 'off or unknown; enable for defense in depth')` |
| 228 | `gitlab_policy_checks / allow_no_ci not in ('auto', 'true', 'false')` | `PreflightCheck('CI configuration', 'refuse', f'unknown allow_no_ci={allow_no_ci!r}; want one of auto, true, false')` |
| 237 | `gitlab_policy_checks / catches GitLabGateError` | `PreflightCheck('Project readable', 'refuse', str(exc))` |
| 245 | `gitlab_policy_checks / catches (GitLabGateError, OSError, TimeoutError)` | `PreflightCheck('Project readable', 'refuse', f'cannot read project settings for {slug} on {host}; check glab auth and repository name: {exc}')` |
| 254 | `gitlab_policy_checks / result.returncode or HTTP_ERROR_RE.search(result.stderr)` | `PreflightCheck('Project readable', 'refuse', f'cannot read project settings for {slug} on {host}; check glab auth and repository name')` |
| 265 | `gitlab_policy_checks / catches ValueError` | `PreflightCheck('Project readable', 'refuse', f'cannot read project settings for {slug} on {host}; check glab auth and repository name')` |
| 275 | `gitlab_policy_checks / not facts.is_valid` | `PreflightCheck('Project readable', 'refuse', f'cannot read project settings for {slug} on {host}; check glab auth and repository name')` |
| 285 | `gitlab_policy_checks / not facts.web_url_matches` | `PreflightCheck('Project readable', 'refuse', f'project web_url {facts.web_url!r} differs from expected {project.web_url!r}')` |
| 296 | `gitlab_policy_checks / not facts.has_developer_access` | `PreflightCheck('Developer access', 'refuse', f'repository {slug} requires developer access or more (permissions {permissions!r}); check repo permissions')` |
| 304 | `gitlab_policy_checks` | `PreflightCheck('Developer access', 'pass', 'web_url matches; developer access or more')` |
| 315 | `gitlab_policy_checks / errors` | `PreflightCheck('Merge compatibility', 'refuse', f'repository {slug} does not allow the {merge_method!r} merge method: {' '.join(errors)}')` |
| 322 | `gitlab_policy_checks` | `PreflightCheck('Merge compatibility', 'pass', f'{slug} allows {merge_method}')` |
| 326 | `gitlab_policy_checks / allow_no_ci in ('true', 'false')` | `PreflightCheck('CI configuration', 'note', f'{slug} CI check skipped (explicit allow_no_ci={allow_no_ci})')` |
| 344 | `gitlab_policy_checks / catches (GitLabGateError, OSError, TimeoutError)` | `PreflightCheck('CI configuration', 'refuse', f'cannot check CI configuration for {slug} on {host}: {exc}; check network/auth or pass explicit --allow-no-ci true&#124;false')` |
| 365 | `gitlab_policy_checks / else: file_result.returncode == 0 and (not HTTP_ERROR_RE.search(file_result.stderr)) and ('404 File Not Found' not in file_result.stdout) / not is_definite_ci_absence(file_result.stdout, file_result.stderr)` | `PreflightCheck('CI configuration', 'refuse', f'cannot check CI configuration for {slug} on {host}: {detail}; check network/auth or pass explicit --allow-no-ci true&#124;false')` |
| 379 | `gitlab_policy_checks / has_ci` | `PreflightCheck('CI configuration', 'pass', f'{slug} has CI configured (allow_no_ci=false)')` |
| 387 | `gitlab_policy_checks / else: has_ci` | `PreflightCheck('CI configuration', 'note', f'{slug} has no CI configured (allow_no_ci=true)')` |
| 420 | `run_gh / executable is None` | `OSError('the gh CLI is not on PATH')` |
| 433 | `run_gh / catches TimeoutError` | `TimeoutError(f'gh {' '.join(args[:2])} timed out after {GH_TIMEOUT_S:g} s')` |
| 480 | `github_policy_checks / allow_no_ci not in ('auto', 'true', 'false')` | `PreflightCheck('CI configuration', 'refuse', f'unknown allow_no_ci={allow_no_ci!r}; want one of auto, true, false')` |
| 501 | `github_policy_checks / catches (OSError, TimeoutError)` | `PreflightCheck('Repository readable', 'refuse', f'cannot read repository settings for {slug}; check &#96;gh auth status&#96; and the repository name: {exc}')` |
| 513 | `github_policy_checks / result.returncode` | `PreflightCheck('Repository readable', 'refuse', f'cannot read repository settings for {slug}; check &#96;gh auth status&#96; and the repository name: {detail}')` |
| 524 | `github_policy_checks / catches ValueError` | `PreflightCheck('Repository readable', 'refuse', f'cannot read repository settings for {slug}; check &#96;gh auth status&#96; and the repository name')` |
| 533 | `github_policy_checks / not isinstance(settings, dict)` | `PreflightCheck('Repository readable', 'refuse', f'cannot read repository settings for {slug}; check &#96;gh auth status&#96; and the repository name')` |
| 542 | `github_policy_checks / settings.get('viewerPermission') not in ('ADMIN', 'MAINTAIN', 'WRITE')` | `PreflightCheck('Repository access', 'refuse', f'repository {slug} requires push access (viewerPermission {settings.get('viewerPermission')!r}); check &#96;gh auth status&#96; and repo permissions')` |
| 551 | `github_policy_checks` | `PreflightCheck('Repository access', 'pass', f'{slug} allows push access')` |
| 561 | `github_policy_checks / merge_method not in ('squash', 'merge', 'rebase')` | `PreflightCheck('Merge compatibility', 'refuse', f'unknown merge_method={merge_method!r}; want one of squash, merge, rebase')` |
| 570 | `github_policy_checks / not allowed.get(merge_method)` | `PreflightCheck('Merge compatibility', 'refuse', f'repository {slug} does not allow the {merge_method!r} merge method; enable it in repository settings or pass another merge_method')` |
| 577 | `github_policy_checks` | `PreflightCheck('Merge compatibility', 'pass', f'{slug} allows {merge_method}')` |
| 580 | `github_policy_checks / allow_no_ci in ('true', 'false')` | `PreflightCheck('CI configuration', 'note', f'{slug} CI check skipped (explicit allow_no_ci={allow_no_ci})')` |
| 592 | `github_policy_checks / catches (OSError, TimeoutError)` | `PreflightCheck('CI configuration', 'refuse', f'cannot check CI configuration for {slug}: {exc}; check network/auth or pass explicit allow_no_ci true&#124;false')` |
| 605 | `github_policy_checks / wf_result.returncode` | `PreflightCheck('CI configuration', 'refuse', f'cannot check CI configuration for {slug}: {detail}; check network/auth or pass explicit allow_no_ci true&#124;false')` |
| 617 | `github_policy_checks / catches ValueError` | `PreflightCheck('CI configuration', 'refuse', f'cannot check CI configuration for {slug}: invalid JSON; check network/auth or pass explicit allow_no_ci true&#124;false')` |
| 628 | `github_policy_checks / has_workflows` | `PreflightCheck('CI configuration', 'pass', f'{slug} has workflows (allow_no_ci=false)')` |
| 636 | `github_policy_checks / else: has_workflows` | `PreflightCheck('CI configuration', 'note', f'{slug} has no workflows (allow_no_ci=true)')` |


### `packages/hub/src/agent_hub/bridge_source.py`

Workers through compatibility warnings; Alice through hub log diagnostics.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 35 | `sanitize_bridge_source / not isinstance(raw, Mapping)` | `ValueError('bridge source must be an object')` |
| 43 | `sanitize_bridge_source / key == 'dirty' / not isinstance(value, bool)` | `ValueError('bridge source dirty must be a boolean')` |
| 47 | `sanitize_bridge_source / not isinstance(value, str) or len(value) > MAX_SOURCE_TEXT` | `ValueError(f'bridge source {key} must be a string of at most 1024 characters')` |


### `packages/hub/src/agent_hub/guides.py`

Workers and Alice when the hub cannot serve a requested guide.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 31 | `_not_found` | `HTTPException(status.HTTP_404_NOT_FOUND, detail=f'no guide for role {role!r}')` |
| 52 | `_appendix_not_found` | `HTTPException(status.HTTP_404_NOT_FOUND, detail=detail)` |
| 66 | `guide_response / not ROLE_PATTERN.fullmatch(role)` | `_not_found(role)` |
| 73 | `guide_response / not path.is_relative_to(root) or not path.is_file()` | `_not_found(role)` |
| 79 | `guide_response / not ROLE_PATTERN.fullmatch(forge)` | `_not_found(role)` |
| 83 | `guide_response / not appendix_path.is_file() or not appendix_path.is_relative_to(root)` | `_appendix_not_found(role, forge, appendix_name)` |


### `packages/common/src/agent_hub_common/models.py`

Workers for result validation, Alice and operator CLI for workflow policy; both agent roles for reports.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 72 | `ordered_stall_thresholds / self.stall_action_after_min and self.stall_action_after_min <= self.stall_after_min` | `ValueError('stall_action_after_min must be 0 or greater than stall_after_min')` |
| 215 | `validate_completed / self.outcome == ImplementerOutcome.COMPLETED / not self.pr_url or not self.pr_url.strip()` | `ValueError('completed implementer result requires pr_url')` |
| 217 | `validate_completed / self.outcome == ImplementerOutcome.COMPLETED / not self.head_sha or not SHA_HEX_40_RE.match(self.head_sha)` | `ValueError('completed implementer result requires head_sha')` |
| 230 | `validate_finding_ids_unique / duplicates` | `ValueError(f'duplicate finding id(s) {dup_list} in resolved_finding_ids/disputed_finding_ids; each finding id may appear at most once')` |
| 252 | `validate_approved / self.verdict == ReviewerVerdict.APPROVED / not self.reviewed_head_sha or not SHA_HEX_40_RE.match(self.reviewed_head_sha)` | `ValueError('approved reviewer result requires reviewed_head_sha')` |
| 254 | `validate_approved / self.verdict == ReviewerVerdict.APPROVED / len(self.blocking_findings) > 0` | `ValueError('approved reviewer result requires blocking_findings to be empty')` |
| 267 | `validate_finding_ids_unique / duplicates` | `ValueError(f'duplicate finding id(s) {dup_list} across blocking_findings/nonblocking_findings; each finding id may appear at most once')` |
| 298 | `validate_completed / self.outcome == ImplementerOutcome.COMPLETED / not self.head_sha or not SHA_HEX_40_RE.match(self.head_sha)` | `ValueError('completed rebase result requires head_sha')` |
| 300 | `validate_completed / self.outcome == ImplementerOutcome.COMPLETED / self.conflict_files and (not (self.resolution_summary or '').strip())` | `ValueError('rebase result with conflict_files requires resolution_summary')` |
| 352 | `required_destination / self.action in ('issue', 'nit') and (not (self.url or '').strip())` | `ValueError('issue and nit require a URL')` |
| 354 | `required_destination / self.action == 'none' and (not (self.reason or '').strip())` | `ValueError('none requires a reason')` |
| 369 | `incomplete_note / not self.done and (not (self.note or '').strip())` | `ValueError('a false step requires a note')` |
| 454 | `destination / self.url is not None / parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or (re.search('/(?:issues&#124;pull&#124;merge_requests)/[0-9]+(?:/&#124;$)', parsed.path) is None)` | `ValueError('url must be an absolute HTTPS issue or comment reference')` |
| 456 | `destination / self.url is None and self.reason is None` | `ValueError('an outstanding item needs a URL or a reason')` |
| 469 | `verified_evidence / self.verification == 'verified' and self.evidence is None` | `ValueError('a verified claim requires evidence')` |


### `packages/common/src/agent_hub_common/orchestrator_tools.py`

Alice through MCP and RPC argument schemas.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 22 | `_hold_seconds / isinstance(value, bool)` | `ValueError('timeout_s must be a number of seconds')` |
| 80 | `__init_subclass__ / inspect.signature(method) != inspect.signature(tool)` | `TypeError(f'{cls.__qualname__}.{name} does not match its tool signature')` |
| 93 | `request_closeout_reports` | `NotImplementedError` |
| 102 | `submit_closeout_report` | `NotImplementedError` |
| 106 | `get_closeout_reports` | `NotImplementedError` |
| 110 | `get_state` | `NotImplementedError` |
| 117 | `get_statement` | `NotImplementedError` |
| 129 | `start_workflow` | `NotImplementedError` |
| 141 | `wait_for_event` | `NotImplementedError` |
| 162 | `assign_task` | `NotImplementedError` |
| 173 | `check_merge_gate` | `NotImplementedError` |
| 177 | `reply` | `NotImplementedError` |
| 183 | `set_task_state` | `NotImplementedError` |
| 187 | `release_agent` | `NotImplementedError` |
| 202 | `set_workflow_status` | `NotImplementedError` |
| 215 | `log_decision` | `NotImplementedError` |
| 233 | `ask_user` | `NotImplementedError` |
| 248 | `withdraw_question` | `NotImplementedError` |


### `packages/worker_mcp/src/worker_mcp/tools.py`

Workers and Alice through the shared MCP bridge.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 61 | `invoke / catches BaseException` | `re-raise` |
| 71 | `require_joined / resolved.standing_role is StandingRole.ORCHESTRATOR` | `RuntimeError('this tool requires a worker role')` |
| 73 | `require_joined / not resolved.is_joined` | `RuntimeError('Worker has not joined yet; call join(name=..., role=...) first')` |
| 133 | `get_role_guide / resolved.standing_role is StandingRole.ORCHESTRATOR / not resolved.is_joined` | `RuntimeError('orchestrator has not joined')` |
| 135 | `get_role_guide / resolved.standing_role is StandingRole.ORCHESTRATOR / role != 'orchestrator'` | `RuntimeError('orchestrator may only fetch its own guide')` |
| 137 | `get_role_guide / resolved.standing_role is StandingRole.ORCHESTRATOR / page is None` | `ValueError('request orchestrator guide pages starting at 1')` |
| 141 | `get_role_guide / page is not None and page < 1` | `ValueError('page must be at least 1')` |
| 315 | `forward / resolved.orchestrator is None or not resolved.orchestrator.joined / non_orchestrator` | `RuntimeError(f'{name} is orchestrator-only; workers read the forge or use await_assignment(include_instructions=true) instead')` |
| 319 | `forward / resolved.orchestrator is None or not resolved.orchestrator.joined` | `RuntimeError("call join(name=..., role='orchestrator') first")` |


### `packages/worker_mcp/src/worker_mcp/client.py`

Workers through MCP, or bridge diagnostics.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 213 | `detach / catches Exception` | `logger.warning('Could not detach from the hub: %s', exc)` |
| 224 | `heartbeat / self.context_id is None` | `RuntimeError('Worker has not joined yet; call join first')` |
| 251 | `heartbeat / not isinstance(result, dict)` | `WorkerProtocolError(None, 'heartbeat response was not a dict')` |
| 309 | `_request_with_retry / retryable` | `logger.warning('Hub returned %s on %s %s; retrying in %.2fs (attempt %d/%d)', response.status_code, method, path, delay, attempts, self.settings.max_retries)` |
| 335 | `_request_with_retry / catches (httpx.TransportError, httpx.TimeoutException) / attempts < self.settings.max_retries` | `logger.warning('Transport or timeout error (%s) on %s %s; retrying in %.2fs (attempt %d/%d)', exc, method, path, delay, attempts, self.settings.max_retries)` |
| 354 | `_request_with_retry / catches (httpx.TransportError, httpx.TimeoutException)` | `re-raise` |
| 375 | `_post_rpc / response.status_code >= 400 / isinstance(data, dict) and 'error' in data` | `WorkerProtocolError(code, msg)` |
| 381 | `_post_rpc / not isinstance(data, dict)` | `WorkerProtocolError(None, 'Hub response was not a JSON object')` |
| 388 | `_post_rpc / 'error' in data` | `WorkerProtocolError(code, msg)` |
| 436 | `_stream_rpc / retryable` | `logger.warning('Hub returned %s on stream; retrying in %.2fs (attempt %d/%d)', response.status_code, delay, attempts, self.settings.max_retries)` |
| 460 | `_stream_rpc / response.status_code >= 400 / isinstance(data, dict) and 'error' in data` | `WorkerProtocolError(code, msg)` |
| 471 | `_stream_rpc / 'text/event-stream' not in content_type / catches Exception` | `WorkerProtocolError(None, f'Hub returned non-SSE response: {raw}')` |
| 483 | `_stream_rpc / 'text/event-stream' not in content_type / isinstance(data, dict) and 'error' in data` | `WorkerProtocolError(code, msg)` |
| 486 | `_stream_rpc / 'text/event-stream' not in content_type` | `WorkerProtocolError(None, f'Hub returned unexpected non-streaming response: {data}')` |
| 498 | `_stream_rpc / line.startswith('data:') / not isinstance(data, dict)` | `WorkerProtocolError(None, 'SSE chunk was not a JSON object')` |
| 509 | `_stream_rpc / line.startswith('data:') / 'error' in data` | `WorkerProtocolError(code, msg)` |
| 511 | `_stream_rpc` | `WorkerProtocolError(None, 'SSE stream closed without delivering a data event')` |
| 531 | `_stream_rpc / catches (httpx.TransportError, httpx.TimeoutException) / not response_started and attempts < self.settings.max_retries` | `logger.warning('Transport or timeout error (%s) on stream; retrying in %.2fs (attempt %d/%d)', exc, delay, attempts, self.settings.max_retries)` |
| 548 | `_stream_rpc / catches (httpx.TransportError, httpx.TimeoutException)` | `re-raise` |
| 558 | `_guard_hub_override / catches DiscoveryError` | `DiscoveryError(HUB_OVERRIDE_MESSAGE.format(hub=hub))` |
| 564 | `_guard_hub_override / not same` | `DiscoveryError(HUB_OVERRIDE_MESSAGE.format(hub=hub))` |
| 610 | `_bind_hub / hub is not None or pinned or (not self.settings.hub_url and self._external_client is None) / else: hub is not None and pinned / hub is not None / not self._may_select_hub(cwd)` | `DiscoveryError(NO_HUB_MESSAGE.format(cwd=cwd))` |
| 627 | `_bind_hub / hub is not None or pinned or (not self.settings.hub_url and self._external_client is None) / catches NoHubError / hub is None` | `DiscoveryError(NO_HUB_MESSAGE.format(cwd=cwd))` |
| 628 | `_bind_hub / hub is not None or pinned or (not self.settings.hub_url and self._external_client is None) / catches NoHubError` | `re-raise` |
| 764 | `join / catches ValueError` | `ValueError(f'role must be one of {allowed} (got {role!r})')` |
| 768 | `join / self.is_joined and (self.settings.agent_name != clean_name or self.standing_role != standing_role)` | `ValueError('this bridge has already joined under another name or role')` |
| 816 | `join / workspace_explicit / catches Exception / detected_clone` | `ValueError(f'detected clone identity {canonical_path / '.git' / IDENTITY_FILE} is invalid for agent {clean_name!r}; use the matching agent name or a clone provisioned for this agent')` |
| 926 | `join / not isinstance(result, dict)` | `WorkerProtocolError(None, 'join response was not a dict')` |
| 930 | `join / not context_id or not isinstance(context_id, str)` | `WorkerProtocolError(None, 'join response did not contain contextId')` |
| 948 | `join / not isinstance(who_data, dict)` | `WorkerProtocolError(None, 'GET /whoami did not return a JSON object')` |
| 1098 | `whoami / not isinstance(data, dict)` | `WorkerProtocolError(None, 'whoami response was not a dict')` |
| 1113 | `get_role_guide / not ROLE_SLUG_RE.fullmatch(clean_role)` | `ValueError(f'Role must be a slug matching [a-z][a-z0-9-]*, got {role!r}')` |
| 1116 | `get_role_guide / response.status_code == 404` | `FileNotFoundError(f'Role guide for {clean_role!r} not found (404)')` |
| 1130 | `get_operator_answer / not isinstance(result, dict)` | `WorkerProtocolError(None, 'hub.operator_answer response was not a dict')` |
| 1142 | `get_statement / not isinstance(result, dict)` | `WorkerProtocolError(None, 'hub.get_statement response was not a dict')` |
| 1148 | `submit_closeout_report / not self.context_id` | `RuntimeError('Worker has not joined yet; call join first')` |
| 1153 | `submit_closeout_report / len(report_json.encode('utf-8')) > MAX_TYPED_RESULT_BYTES` | `ValueError('closeout report exceeds 32 KiB')` |
| 1162 | `submit_closeout_report / any((len(json.dumps(part, ensure_ascii=True).encode('utf-8')) > MAX_MESSAGE_PART_BYTES for part in parts))` | `ValueError('closeout message part exceeds 16 KiB')` |
| 1186 | `await_assignment / not self.context_id` | `RuntimeError('Worker has not joined yet; call join first')` |
| 1287 | `report_progress / not self.context_id` | `RuntimeError('Worker has not joined yet; call join first')` |
| 1329 | `ask_orchestrator / not self.context_id` | `RuntimeError('Worker has not joined yet; call join first')` |
| 1419 | `submit_result / not self.context_id` | `RuntimeError('Worker has not joined yet; call join first')` |
| 1432 | `submit_result / else: isinstance(result, (ImplementerResult, ReviewerResult, RebaseResult, CloseoutResult)) / else: isinstance(result, dict) / isinstance(result, str) / clean_status not in ('completed', 'failed')` | `ValueError(f"status must be 'completed' or 'failed', got {result!r}")` |
| 1444 | `submit_result / else: isinstance(result, (ImplementerResult, ReviewerResult, RebaseResult, CloseoutResult)) / else: isinstance(result, dict) / else: isinstance(result, str)` | `TypeError(f'result must be ImplementerResult, ReviewerResult, RebaseResult, CloseoutResult, dict, or str, got {type(result)}')` |


### `packages/worker_mcp/src/worker_mcp/orchestrator.py`

Alice through MCP, or bridge diagnostics.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 104 | `record_call / catches asyncio.QueueFull` | `logger.warning('MCP accounting queue full; dropped %d rows', self.dropped_calls)` |
| 126 | `flush_accounting / catches asyncio.CancelledError` | `re-raise` |
| 155 | `close / detach / catches Exception` | `logger.warning('Could not detach from the hub: %s', exc)` |
| 161 | `close / self.dropped_calls` | `logger.warning('MCP accounting dropped %d rows in this bridge session', self.dropped_calls)` |
| 222 | `call / 'error' in body / message == 'superseded by a newer orchestrator session'` | `SupersededSessionError(message)` |
| 223 | `call / 'error' in body` | `RuntimeError(message)` |
| 269 | `call / catches httpx.TransportError / response_started or not retryable or attempts >= 3` | `re-raise` |
| 319 | `join / role.strip().lower() != 'orchestrator'` | `ValueError("this bridge requires role='orchestrator'")` |
| 322 | `join / self.joined and name != self.name` | `ValueError('this bridge has already joined under another name')` |
| 326 | `join / hub is not None / self._endpoint is not None and self._endpoint != endpoint` | `ValueError('this bridge is already connected to another hub')` |
| 357 | `get_role_guide / not self.joined` | `RuntimeError('orchestrator has not joined')` |
| 359 | `get_role_guide / role != 'orchestrator'` | `RuntimeError('orchestrator may only fetch its own guide')` |
| 361 | `get_role_guide / page is None` | `ValueError('request orchestrator guide pages starting at 1')` |
| 420 | `observed / catches BaseException` | `re-raise` |


### `packages/worker_mcp/src/worker_mcp/guide_pages.py`

Workers and Alice fetching paginated guides.

| Line | Condition | Baseline message or forwarding expression |
| --- | --- | --- |
| 9 | `guide_page / page < 1` | `ValueError('page must be at least 1')` |
| 22 | `guide_page / page > len(pages)` | `ValueError(f'page exceeds guide page count ({len(pages)})')` |
