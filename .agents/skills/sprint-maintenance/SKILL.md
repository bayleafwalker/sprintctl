---
name: sprint-maintenance
description: Use to assess sprintctl health, reservations, references, and carryover. Start read-only; perform mutations only after the review identifies an approved action.
---

## Goal

Keep sprintctl execution state trustworthy by diagnosing health, stale reservations, takeup state, document references, dependencies, and stale active work before any maintenance mutation is made.

## Inputs

- A local/recovery project DB environment via `.envrc` or exported
  `SPRINTCTL_DB`. This skill is not a normal served blind-agent workflow:
  `maintain check`, sweep, carryover, integrity, and vacuum have no served
  catalog equivalents.
- The sprint ID when more than one active sprint exists.
- Operator authority for any state-changing cleanup, carryover, or backlog request.

## Steps

1. In served mode, stop before running this skill's maintenance commands and
   obtain an operator-approved recovery workflow. Do not bypass the boundary
   by opening a local or direct store. In local/recovery mode, start with
   read-only environment and repository diagnostics:
   ```bash
   sprintctl doctor --json
   sprintctl maintain check --sprint-id <sprint-id> --json
   ```
   Treat tool provenance, backend, schema, stale-item, and sprint-health warnings as findings to review, not automatic repair instructions.
2. Inspect reservations that have gone quiet before they become ambiguous:
   ```bash
   sprintctl reservation list --all --json
   ```
   A reservation flagged `stale` has merely been inactive; nothing expires and nothing is transferred automatically. Confirm with the holder before reassigning or releasing, and never do so on a label alone.
3. Inspect takeup state read-only. Confirm whether an apparently stale
   runtime session is inactive with its native holder or the operator; an old
   provider's missing session, age, or an absent heartbeat is not proof of
   release authority. The ActionQ-backed `takeup sweep` is retired. Do not
   invoke it, including on older installed clients:
   ```bash
   sprintctl takeup list --sprint-id <sprint-id> --json
   ```
4. Validate execution links:
   - List item document refs with `sprintctl item ref list --id <item-id> --json` and confirm local doc paths resolve to real files.
   - List dependencies with `sprintctl item dep list --id <item-id> --json` and identify dangling, cyclic, or status-inconsistent edges.
   - Compare stale active items and blocked dependencies with the `maintain check` report rather than trusting an old render.
5. Produce a reviewable findings list: diagnosis, affected sprint/item/reservation, evidence, proposed action, and whether it mutates state.
6. Only after review and authorization, apply the smallest necessary mutation:
   - For a confirmed stale local takeup, explicitly release the reviewed actor
     and instance using `sprintctl takeup release --sprint-id <sprint-id>
     --actor <actor> --instance-id <instance-id> --reason <reviewed-reason>`.
     Verify the selected active takeup first; do not omit the instance when
     multiple takeups may exist. This is not a served maintenance path.
   - `sprintctl maintain sweep --sprint-id <sprint-id> --json` for approved stale-item cleanup.
   - Add `--auto-close` only with explicit operator approval because it can close an overdue sprint.
7. At a real sprint boundary, use `sprintctl maintain carryover --from-sprint <source-id> --to-sprint <target-id> --json`, then verify the result and refresh the repository's shared sprint artifact if appropriate.
8. Run database maintenance when warranted: `sprintctl db integrity` (read-only structural and referential check; nonzero exit on failure) routinely, and `sprintctl db vacuum` after large deletions or sweeps. When recurring maintenance limitations surface, file a clearly scoped tooling-backlog request rather than inventing local workarounds.

## Output contract

- A diagnostic report distinguishes observed warnings from approved state changes.
- Claims, takeups, refs, dependencies, and active-item health have been checked against live state.
- Every mutation has an explicit rationale and result; `--auto-close` has operator approval.
- Carryover and tooling gaps are visible to the appropriate backlog rather than silently deferred.

## Do not

- Never run the retired ActionQ-backed `takeup sweep`. Do not run `maintain
  sweep` or `maintain carryover` before the read-only review.
- Do not present `maintain check` as a served preflight or install/database
  guidance. Its direct-store path is recovery-only.
- Do not use `--auto-close` as a convenience flag; it changes sprint lifecycle state.
- Do not treat a broken document reference or dangling dependency as harmless backlog metadata.
- Do not reassign, release, or interrupt another session's reservation without confirming with its holder. There is no ownership proof to check; the confirmation is the control.
- Do not run destructive database maintenance from this skill; use an explicitly approved tool capability when one exists.
