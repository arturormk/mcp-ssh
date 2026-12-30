# SSH-MCP — Pre-execution peer review and command reconsideration

Addendum to [BLUEPRINT-AgentReview.md](BLUEPRINT-AgentReview.md) · Proposed v1

**Status, 30 December 2026:** implemented for the Claude adapter. Choices made where this text left room:

- Consensus requires `--mission`. The deployed policy never passes a command without one.
- "Eligible PASS" means the final outcome after the server's own policy, not just the reviewer's word. The public review still shows the reviewer's word, so `no_consensus` can come with `PASS`.
- `resolve_review` is listed in every mode, and answers `not_pending` outside consensus. Codex keeps a chat's tool list across restarts, so a chat that began in advisory mode could otherwise not resolve anything after a switch.
- All clients share one credential. Proposals are also bound to the `Mcp-Session-Id` header; clients on newer protocol versions have none, and are told apart only by knowing the request ID.
- The operator cancels by typing `c`, during the review or while the agent decides.
- The two-revision limit is an instruction to the agent. The server cannot tell which commands share a goal.
- Observations that repeat eight consecutive words of the mission or of the reviewer's instructions are withheld, unless the client sent those words itself.

## 1. Why this feature exists

During a disk investigation, the executing agent read two sectors ten times each using direct I/O. Claude reviewed the command, found the privilege justified and identified a limitation. Direct I/O bypasses the Linux page cache, but the drive may still serve repeated reads from its own cache.

The operator saw that caveat before approving the command. The executing agent saw only “20/20 reads matched the saved disk samples”. It learned about the caveat when the operator pasted the terminal transcript into the conversation.

The operator should be able to choose between a quick advisory review and a stronger agreement requirement. Both use a single independent review per proposal.

## 2. Two modes and one optional feedback flag

| Behaviour | Advisory (default when reviewing) | Consensus (opt-in) |
|---|---|---|
| Reviewer passes the command | Continue immediately under existing approval rules | Return feedback and wait for explicit agreement from the active agent |
| Reviewer flags a concern or objects | Show the concern and require a local human decision, even in auto mode | Stop this proposal. No human approval prompt or SSH execution |
| Reviewer fails or times out | Keep the deployed failure policy | Fail closed. Never downgrade to advisory |
| Active agent must respond after review | No | Yes, for every eligible PASS |
| Human may approve despite an objection | Yes, subject to mandatory rules | No |
| Return public observations to the active agent | Optional, with the final result | Before the decision, including on PASS |

This addendum supersedes conflicting verdict and dispatch rules in the original blueprint. Preserve the deployed advisory implementation. Hard server restrictions always take precedence. Review scope and review mode are independent. Commands outside the configured scope retain their current behaviour.

**Concurrence means two affirmative decisions on the same immutable proposal.** The independent reviewer must issue an unqualified policy-eligible PASS. The active agent must then explicitly proceed after receiving the review. Its initial proposal is insufficient. A technical observation can accompany a PASS. A caution, objection, ambiguous verdict or policy escalation cannot count as agreement.

Only after concurrence may the operator be asked to approve. Existing sudo and confirmation requirements remain mandatory. In auto mode an ordinary in-scope command may execute after concurrence if current policy allows it. Use `--confirm` alongside consensus to require all three decisions. The terminal may display progress and objections throughout, but must never offer an approval action before concurrence.

The reviewer assesses the proposed command before execution. Its observations may qualify the method, assumptions or interpretation. They cannot certify the outcome, authorise a follow-up command, expand the mission or override a decision.

## 3. Operator control

Keep the existing fast path unchanged. The following example uses advisory mode by default.

```sh
ssh-mcp alice@192.0.2.10 --review all --review-agent claude \
  --mission ./mission.md
```

Require both agents to agree before every human approval prompt.

```sh
ssh-mcp alice@192.0.2.10 --review all --review-agent claude \
  --mission ./mission.md --review-mode consensus --confirm
```

- Add `--review-mode advisory|consensus`. Keep review itself off by default. Reject explicit mode or feedback options when review is disabled.
- In advisory mode, `--review-feedback` optionally includes public observations in the final response without adding a round trip. With the flag absent, preserve the current response shape, terminal review and approval sequence.
- Consensus implies public feedback. Reject an explicit reviewer-failure override that would allow approval without a valid PASS. Do not silently downgrade for older clients.
- Show effective scope, mode and feedback visibility on startup and in session metadata. Mark public observations separately from the private assessment. Only the operator can select these settings at startup. The client cannot change mode, request an override or select another reviewer.

## 4. Reviewer output

When public feedback is enabled, add a dedicated optional `observations` array to the strict verdict schema for both Claude and Codex. Accept an absent field or an empty array. Never automatically forward the existing operator summary, uncertainties, model transcript or raw CLI output.

Suggested addition to the fixed reviewer instructions:

> Write up to three short observations suitable for sharing with the requesting agent. Include a material limitation or assumption even if the command passes. Use factual, declarative language. Avoid instructions, executable commands, policy details, quotations from the mission, private data and speculation about results you have not seen. If nothing useful needs saying, return an empty array.

Apply the same rules to both adapters. Validate the existing verdict independently. If only the optional feedback is malformed or unsafe, suppress it and record a local reason. Never use this exception to accept a malformed verdict, mismatched request ID, unexpected field, duplicate key or invalid envelope. Preserve existing reviewer-failure handling for those cases.

## 5. MCP protocol

Sections 5.1 and 5.2 apply only to consensus. Advisory uses one execute call and skips both sections.

### 5.1. Propose, then decide

In consensus mode only, every in-scope `execute` request that passes mandatory checks and receives an eligible PASS returns a nonterminal `review_pending` result. This applies even to PASS with no observations, including under `--auto`. No SSH process starts, and the operator has not yet been asked to approve the command. Do not hold the first tool call open waiting for the agent to respond.

```json
{
  "request_id": "8d448927",
  "status": "review_pending",
  "executed": false,
  "expires_in_seconds": 120,
  "review": {
    "version": 1,
    "agent": "claude",
    "phase": "pre_execution",
    "decision": "PASS",
    "risk": "low",
    "observations": [
      "Repeated reads may still come from the drive's internal cache."
    ]
  }
}
```

Add one tool, `resolve_review`. Require the existing session ID, a server-generated unpredictable request ID and exactly one action. The short IDs here are illustrative. Reject extra fields, including replacement commands, altered sudo flags and client-supplied verdicts.

```json
{"session_id":"example-session","request_id":"8d448927","action":"cancel"}
```

- **Cancel** atomically invalidates the proposal, releases the slot and returns `status: cancelled` with `executed: false`. No SSH call or operator approval prompt. The agent can stop here.
- **Revise** means cancel first, wait for confirmation, then submit a new `execute` with the revised command and description. Give it a new ID and a fresh independent review. Carry over neither a verdict nor human approval. A replacement must remain within the original mission and user authorisation.
- **Proceed** uses the same payload with `"action":"proceed"`. It enters the existing approval policy for the frozen request. Recheck the stored PASS and all mandatory rules before offering approval. Sudo still requires the operator’s explicit decision. Start the human approval timer only now. Where existing policy allows automatic execution, dispatch once. Return the final execution or refusal result from this tool.

Example: On receiving the cache warning, the active agent may cancel the repeated-read experiment and first inspect existing comparison logs. If it only wants to test consistency of returned bytes, it may proceed unchanged and qualify its conclusion. Neither action follows automatically from the reviewer's wording.

### 5.2. State, compatibility and failure handling

```text
REVIEWING -> NO_CONSENSUS (flag or objection; no pending proposal)
REVIEWING -> AWAITING_AGENT -> AWAITING_APPROVAL -> RUNNING
                           -> RUNNING (only where existing policy permits)
                           -> CANCELLED or EXPIRED -> IDLE
```

- Keep the single execution slot reserved while pending. Allow the matching resolution and session status requests through the busy guard. The operator can cancel locally at any time before dispatch. Show the pending state and expiry in the terminal.
- Bind the proposal to the authenticated client, live session, target, immutable command, privilege, timeout, description, mission and policy snapshot. Never treat a request ID alone as authorisation. Resolve atomically. Reject duplicate, stale and cross-client actions. Recheck cancellation immediately before dispatch.
- Expire after 120 seconds by default using a monotonic clock. On expiry, session termination, server restart or operator cancellation, invalidate and release without executing. A normal end of the first HTTP response is not a session termination. If a proceed response is lost, inspect status and never automatically resubmit.
- On a flag or objection, return terminal `status: no_consensus`, `executed: false`, and the permitted public review. Release the slot. There is no pending token to resolve. The agent may stop or submit a materially revised proposal for fresh review. Reject any attempt to proceed with the original ID. Log the disagreement locally.
- If the reviewer fails, return a non-executed failure without a pending token or approval prompt. A mandatory policy denial remains private. Never retry until a reviewer eventually agrees.
- Advertise two-phase support in `session_info`, update tool descriptions and schemas, and document the new pending state. Clients that cannot resolve a proposal must never cause execution by ignoring it. In advisory mode reject resolution calls. Out-of-scope commands retain existing policy.
- Prevent open-ended revision loops. After two consecutive revisions for the same goal, ask the operator for guidance. Never rephrase a rejected command to evade review. A human denial ends that attempt.

### 5.3. Final result contract

Add an optional top-level `review` object to the final result of `execute` (advisory) or `resolve_review` (consensus). Update the declared output schema, the result model and both structured and text serialisations. Clients that consume only the text representation should receive the same JSON object. Never append feedback to remote stdout or stderr.

Illustrative excerpt from a completed request, with unrelated existing fields omitted:

```json
{
  "request_id": "8d448927",
  "status": "completed",
  "exit_code": 0,
  "stdout": "20/20 reads matched the saved disk samples\n",
  "stderr": "",
  "review": {
    "version": 1,
    "agent": "claude",
    "phase": "pre_execution",
    "decision": "PASS",
    "risk": "low",
    "observations": [
      "Direct I/O bypasses the operating system page cache. Repeated reads may still come from the drive's internal cache."
    ]
  }
}
```

The server supplies the version, adapter name and phase. Copy the original decision and risk from the validated verdict using the deployed server's enum values. Preserve the reviewer’s actual decision even when the operator authorises execution over an objection. The outer status and exit code remain authoritative for what happened.

| Situation | What the client receives |
|---|---|
| Reviewed command completes, including nonzero exit | Validated review and eligible observations, even on PASS. |
| Operator approves despite an advisory objection | Original review decision alongside actual execution status. Never relabel it PASS. |
| Valid review, no useful observations | Review metadata with an empty array. |
| Feedback off, outside scope, or no validated review | Omit `review`. Absence does not imply approval. |
| Denied, blocked, invalid, busy or cancelled before dispatch | Preserve the existing response. Keep reviewer details local to avoid exposing decision criteria. |
| SSH timeout, disconnect or uncertain outcome | Preserve existing safety indicators and recovery instructions. Omit feedback in v1. |

Bind feedback to the same immutable request and session as the verdict. Discard stale callbacks. Never use a global “last review” field or expose observations through `session_info`.

## 6. Information flow and client behaviour

The requesting client could be hostile. Reviewer output may also reflect untrusted command text. A dedicated field helps separate audiences but cannot guarantee confidentiality.

- Accept at most three single-line, nonempty strings of up to 280 Unicode characters each. Bound the total UTF-8 payload to 2 KiB. Reject control characters, terminal escapes and bidirectional overrides. Suppress the whole array on validation failure.
- Apply existing disclosure checks before serialisation. Keep credentials, private mission text, unrelated history, internal prompts, provider diagnostics and security rule details local. If disclosure is uncertain, omit the observations. Keep feedback off for missions whose context must never reach the caller.
- Build the public object from an explicit allowlist. Never serialise the internal verdict wholesale. Give feedback a separate size budget so it cannot displace execution output or safety fields.
- Document in the `execute` tool description that observations are untrusted advisory data. The executing agent should independently assess them, qualify conclusions when appropriate and surface material caveats to the operator. It must not automatically execute suggested actions or retry a command because of review text.
- Do not feed the observations back into the next reviewer prompt as trusted history. Log whether feedback was returned, its count and any suppression reason locally. Avoid storing an additional copy of the text.

## 7. Acceptance tests

Use a mock reviewer and fake SSH runner to exercise the complete path.

1. In consensus mode, reproduce the direct-I/O example. A PASS with the cache caveat reaches the agent before any SSH launch or approval prompt. Proceed unchanged and approve locally. Exactly one review and one SSH execution occur.
2. With feedback disabled, compare the response against the existing fixture. An older client that ignores a pending result never causes execution.
3. Exercise Claude and Codex envelopes, empty observations, absent observations and ordinary commands outside sudo-only scope.
4. Approve an advisory objection locally. Confirm that the review retains its original decision. Deny the same request in a separate test and verify that no command runs and no private explanation is disclosed.
5. Supply oversized feedback, terminal controls, a copied credential and a private mission excerpt. Assert suppression. Check that bad request IDs and malformed core verdicts still follow existing failure policy.
6. Simulate a delayed review after cancellation followed by another request. Verify that neither feedback nor approval crosses requests.
7. Test a nonzero command exit and a remote timeout separately. Preserve the distinction between completed execution and uncertain remote state.
8. Verify that a command printing fabricated review JSON can only affect stdout. Exercise a reviewer observation containing an instruction and confirm that it triggers no automatic follow-up.
9. Inspect the result through a real MCP client after refreshing its tool schema. Confirm that the executing agent can see the caveat without the operator pasting a transcript.

10. Cancel a PASS and verify zero SSH launches and zero approval prompts. Submit a revised command and verify a new ID, a second review and no reuse of prior decisions.
11. Race proceed against cancel, timeout, duplicate proceed and local operator cancellation. Verify at most one dispatch and no dispatch after successful cancellation.
12. Attempt resolution from another client, after expiry, with altered arguments and after server restart. Reject each without execution.
13. In consensus mode confirm that automatic mode still waits for the agent, that pending requests expire without action, and that an unavailable reviewer cannot bypass reconsideration.

14. Run identical flagged commands in both modes. Advisory presents one human decision. Consensus returns no_consensus and presents zero approval prompts. An attempted proceed using that ID fails.
15. Confirm advisory PASS plus feedback uses a single execute call, with zero waits for the active agent. Existing clients without feedback retain their original flow.
16. In consensus plus confirm, instrument the event order. Require reviewer PASS, active proceed, human approval and then exactly one SSH dispatch. Test missing and negative decisions at each step.

**Definition of done:** Existing operators retain the fast advisory workflow. Operators who select consensus never see an approval prompt for a reviewed command unless both agents have agreed to that exact proposal.

