# Bureau agent contract

Bureau coordinates durable goals, cross-project dependencies, interrupted work and genuinely
shared resources. It is not a mandatory intermediary for routine technical operations.
Direct work uses the responsible native Git/GitHub, runtime and Grabowski protections.
Do not create a Bureau task merely to make a routine fix, review, merge, deployment, restart
or status read admissible. Do not generate work to meet a queue-size target.

For work already coordinated by Bureau:

1. Reconcile the relevant existing bindings before claiming or resuming work.
2. Keep one stable worker identity and one integration lane per conflicting resource scope.
3. Respect live resource reservations; expand authority before expanding scope.
4. Mutating Git work uses the recorded run-specific worktree unless explicitly exempted.
5. Never overwrite, clean or remove an unknown dirty worktree.
6. Freeze the plan for the entire run. Freeze the task revision except for the
   pre-executor file addition defined below.
7. Bind the external executor before reporting that execution started.
8. Treat an unavailable external adapter as an explicit blocked observation, never as success.
9. Process exit is not completion; use primary Git, CI or runtime evidence for acceptance.
10. Never edit an issued execution envelope in place. Only Bureau may install a new
    generation under the pre-executor contract below.
11. Integrate implementation, review, merge and delivery in the same lane when they share
    a resource scope. Keep the actual exclusive technical operations protected; separate
    Bureau tasks are not required merely because the operations differ.
12. Remove a workspace only after a terminal run and a clean, merged status unless force is explicit.
13. AI or local model output is advisory; it cannot establish operational truth or authority.
14. Do not add a Bureau secretary, scout, queue assistant or daemon.

### One additional file before executor binding

An owner-authorized change may append exactly one tracked file to an assigned run
with no external binding. The reviewed TaskSpec must be a direct child of the
assigned revision. Only the added path and intake provenance may differ. The plan,
goal, acceptance criteria, worker, attempt, checkout and existing reservations stay
fixed. Running, externally bound and terminal runs are ineligible.

Use only the coordinated Bureau and Grabowski transition. Bind the preview to the
original envelope, retained changes, current PR scope and exact live owner leases.
Reject changes outside the original grant, including edits to the requested file.
Require the journaled successor lease generation and recheck the run by compare
and swap. Record the complete previous envelope and both digests in the same
transaction as the new assignment. Preserve the original issuance and all evidence.
A proposal, a lease receipt or this contract alone grants no permission to edit the
added path. Wait for matching Bureau and Grabowski readback. If either component
lacks the transition or the outcome is uncertain, stop writes and reconcile.

### Acceptance and evidence

For a running task, persist each completed manual criterion immediately with
`bureau acceptance-record RUN CRITERION --worker-id WORKER --evidence ITEM.json`.
The item is staged in the existing run-bound evidence bundle. Its receipt is not
acceptance: have an independent observer authenticate the exact digest through
`acceptance-authenticate` while the run is still active. Do not postpone all
evidence until a final failure message. Disjoint items are preserved; changing a
criterion requires its previous digest. Failed/cancelled runs with journal
attestations retain their source bundle. A later active worker can stage the
exact, still-valid original item with `--reuse-from PRIOR_RUN_ID` on an
identical task and plan revision. Reuse preserves the source identity and requires
the existing independent current-run authentication; it never reclaims a run,
transfers leases, or infers acceptance from a partial report.
Use `bureau run RUN --progress` for current and reusable criteria rather than
mining old error text.

A verifying PR run whose writer is retired and released can outlive the agent
session that produced it. When its active producer has been silent for at
least a day, an operator hands the remaining manual acceptance to a successor
with `bureau verification-successor-bind RUN --successor-worker-id NEW
--expected-producer CURRENT --approval-source SOURCE`. The original worker,
envelope and run stay unchanged; the successor may stage items with
`acceptance-record --worker-id NEW`, but no earlier or current producer may
authenticate them. When further commits were merged after the handoff,
`bureau pr-head-successor-bind RUN --approval-source SOURCE` journals the merged
final head, only after GitHub's compare API proves the bound head its ancestor
on the same PR. Neither command confers acceptance.

Preserve existing valid TaskSpecs, claims and reservations until their regular termination
or migration. A direct lane never overrides a foreign reservation or authorizes destructive
cleanup. Independent work may proceed without a global queue or repository-wide serial gate.

For new TaskSpecs separate technical facts from semantic or client observations. Use
`code_merged` and `required_ci_green` for GitHub facts. If the task itself will publish
through a coordinated native PR handoff, set `verifier_config` to
`{"repository":"owner/repo","base_ref":"main","binding":"run_pr"}` and include
`required_checks` for CI. Freeze the exact required check names at intake. Bureau
derives PR number and head only from the released run and observes the real merge.
Supply no bundle items for these criteria. For known PRs and direct work keep the
explicit `pull_request` and `head_sha` instead of `binding`. Keep functional acceptance
independent. Never infer it from a merge, a CI result or an earlier run's progress text.
