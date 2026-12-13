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
6. Keep the active task and plan revisions frozen for the duration of a run.
7. Bind the external executor before reporting that execution started.
8. Treat an unavailable external adapter as an explicit blocked observation, never as success.
9. Process exit is not completion; use primary Git, CI or runtime evidence for acceptance.
10. Never edit an active execution envelope.
11. Integrate implementation, review, merge and delivery in the same lane when they share
    a resource scope. Keep the actual exclusive technical operations protected; separate
    Bureau tasks are not required merely because the operations differ.
12. Remove a workspace only after a terminal run and a clean, merged status unless force is explicit.
13. AI or local model output is advisory; it cannot establish operational truth or authority.
14. Do not add a Bureau secretary, scout, queue assistant or daemon.

For a running task, persist each completed manual criterion immediately with
`bureau acceptance-record RUN CRITERION --worker-id WORKER --evidence ITEM.json`.
The item is staged in the existing run-bound evidence bundle. Its receipt is not
acceptance: have an independent observer authenticate the exact digest through
`acceptance-authenticate` while the run is still active. Do not postpone all
evidence until a final failure message. Disjoint items are preserved; changing a
criterion requires its previous digest. Failed/cancelled runs with journal
attestations retain their source bundle. A later active worker can stage the
exact, still-valid original item with `--reuse-from PRIOR_RUN_ID` on an
identical task and plan revision. Use the existing `bureau run RUN --progress` readback
for exact current and reusable criteria, rather than mining old error text.
This preserves the source identity and requires
the existing independent current-run authentication; it never reclaims a run,
transfers leases, or infers acceptance from a partial report.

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
