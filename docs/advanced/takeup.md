# Sprint Takeup

Sprint takeup is a sprint-level visibility signal. It records that an actor is
currently looking at or operating on a sprint, without reserving any item and
without blocking anyone else.

Use takeup when cockpit, operators, or coordinating agents need to answer "who
is on this sprint right now?" Use reservations when an actor needs to make
item-level coordination visible.

## Model

Takeup writes append-only events to the existing event stream:

- `sprint-taken-up`
- `sprint-released`

The current state is derived by pairing those events by sprint, actor, and
instance id. A release can omit `--instance-id`; in that case sprintctl matches
the most recent active takeup for the same actor.

Takeup has no TTL, heartbeat, token, or handoff protocol. It is not proof of
ownership.

## Commands

Mark yourself on a sprint:

```sh
sprintctl takeup take \
  --sprint-id <id> \
  --actor <name> \
  --instance-id "$SPRINTCTL_INSTANCE_ID" \
  --context remote-mode-prep
```

Release the takeup:

```sh
sprintctl takeup release \
  --sprint-id <id> \
  --actor <name> \
  --instance-id "$SPRINTCTL_INSTANCE_ID" \
  --reason done
```

Inspect current takeups:

```sh
sprintctl takeup list --json
sprintctl takeup show --sprint-id <id> --json
```

`sprintctl render` and `sprintctl sprint show --detail` include active takeups
when any exist.

### Recovery after native runtime termination

The ActionQ-backed `takeup sweep` is retired. Neither absence from the old
ActionQ session directory nor takeup age proves that a native runtime has
ended. The old command and its flags (`--sprint-id`, `--actionctl-bin`,
`--stale-after`, `--json`) remain as an explicit nonzero compatibility
refusal. No subprocess or store is opened, no release is recorded, and no
takeup is classified as stale by that invocation.

In an authorized local SQLite store, examine the recorded actor and instance
with `takeup list/show --json`. Confirm the holder's or native runtime's
termination evidence before making an explicit scoped release:

```sh
sprintctl takeup release --sprint-id <id> --actor <name> \
  --instance-id <reviewed-instance> --reason confirmed-ended --json
```

Existing historical sweep events and their `session-not-active` or
`no-session-stale` reason and matched event ID remain historical evidence;
the new command never rewrites or erases them. A reviewed manual release
continues to append a `sprint-released` event. Takeup commands, including
release, remain unavailable through the served catalog; do not switch
backend to manufacture a sweep or use a direct store without authorization.

## Force

`takeup take` rejects a second active takeup for the same actor and instance.
Use `--force` only for crash recovery when a prior session did not release:

```sh
sprintctl takeup take \
  --sprint-id <id> \
  --actor <name> \
  --instance-id "$SPRINTCTL_INSTANCE_ID" \
  --force
```

Force does not delete or modify the old event. It records a new
`sprint-taken-up` event with `forced=true`.

## Multiple Active Sprints

Sprintctl now allows more than one `active_sprint` with status `active`.
Commands that default to "the active sprint" continue to work when exactly one
active sprint exists. When more than one exists, those commands fail with a
message listing the candidate sprint IDs and require an explicit `--sprint-id`
or `--id`.

Use this to inspect active sprints:

```sh
sprintctl sprint list --active
```

## Reservations Versus Takeup

| Need | Use |
|---|---|
| Show that an actor is looking at a sprint | `takeup` |
| Make item-level coordination visible | `reservation reserve` |
| Transition item status | `item status --expected-revision` |
| Recover visibility after a crash | `takeup take --force` |
| Transfer item coordination to a new session | `reservation reassign` |
