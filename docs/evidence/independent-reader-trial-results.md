# Independent cold-reader fixture results, 18 October 2026

Native work: `sprintctl#2715`. [Protocol](independent-reader-trial-protocol.md)
was frozen in native event5214 before any reader dispatch. The
[retained population and grades](independent-reader-trial-20261018/results.json)
include all nine assigned attempts and108 questions:74 correct known answers,
34 correct unknowns, zero incorrect, unanswered, malformed or timed-out results.
No favorable rerun replaced an attempt. Inputs, answers, individual grades,
oracle, prompt, freeze and timing records are retained alongside the results.

| Paired fixture | Before | After | Observed difference |
|---|---|---|---|
| Checkpoint |12/12;7 known,5 unknown|12/12;8 known,4 unknown|Reader recovered the supplied declared SHA; source bytes stayed unknown.|
| Comparison baseline |12/12;7 known,5 unknown|12/12;9 known,3 unknown|Reader identified changed Release and Decision baselines.|
| Caller access report |12/12;7 known,5 unknown|12/12;7 known,5 unknown|Reader identified inaccessible caller report; actual availability stayed unknown.|

Each of the matching-receipt, changed-artifact and omitted-receipt result
readers answered12/12. A matching historical receipt remained distinct from
whether the requested artifact matched. Terminal acceptance and target effect
remained unknown; no supplied result granted authority.

This is one host and the observed Codex fresh-session collaboration harness.
Readers received no predecessor conversation, but source locations were supplied.
Isolation was instructed, not enforced by OS access controls. Actual tool-call
compliance, exact model revision, cost and active effort are unknown.

Recorded elapsed times were approximately195seconds for the first three and
38seconds for the other six. They include queue, orchestration and observation
delay; the first batch was persisted after a coordinator context boundary.
These times are not comparable recovery-effort measurements or evidence of time
saved. Before/after correctness was unchanged. The additional known facts show
what the repaired context disclosed, not causal or representative improvement.

A preparation-only generator lookup failure was fixed before freeze/readers;
its temporary preparation directory was retained separately. The final native
fixture generated all nine inputs in disposable PostgreSQL and cleaned its rows.
Ordinary CI excludes the opt-in generator at directory collection unless its
output environment is explicitly set, preserving the existing zero-skip PG gate.
Real collection regressions cover both modes; the frozen generator is unchanged.
The independent pre-dispatch review also checked oracle self-consistency;
that check is not counted as reader performance.

Broader `sprintctl#2661` cross-host/model qualification, `sprintctl#2663`
measured recovery effort and their `agentops#2654` prerequisite remain open.
This result establishes neither general transfer qualification nor a provider
comparison.

# Second trial: real interrupted tasks, two harnesses, 23 December 2026

Native work: `sprintctl#2661`, `sprintctl#2662`, `sprintctl#2663`. The first trial
above is unchanged. This one used packets made by `result packet export` from
tracker records of real tasks that were interrupted, handed off and resumed.

**Code used.** The packets and the inspect command came from the code of commit
`987d72a55576aca1c4d30e1aff1290c34b265302` in pull request #261, minutes before it was
committed; the package files are identical. The "before" runs below used the same code
without its blocker records. The packet format changed afterwards under the same name,
so the current `inspect` refuses these packets; use that commit to read them. The later
format was not tried with readers.

**Protocol.** Three accepted tasks (`sprintctl#2820`, `sprintctl#2821`,
`agentops#2654`) were each read in four conditions: intact, receipt absent, receipt
bytes changed, and Decision replaced by a supersession in a resealed packet. Three
open tasks (`sprintctl#2097`, `agentops#2630`, `agentops#2637`) were read before and
after a repair. Each reader was a fresh session with the packet, a handoff note, the
receipt and the inspect command. Four pilot runs changed the protocol. Then the
inputs, prompts, answer key and grader were frozen by digest before the 20 scored
runs. The limit was 240 seconds a run. All 24 runs are reported and none was repeated.

| Harness | Changed receipt found | Changed Decision found | Absent receipt found | Intact accepted | Answers correct |
|---|---|---|---|---|---|
| Codex CLI 0.180.0, `gpt-5.6-luna` | 2/2 | 2/2 | 1/1 | 1/1 | 53/54 |
| Claude Code 2.1.357, `claude-haiku-5-5` | 1/1 | 1/1 | 2/2 | **0/2** | 45/54 |

**The Claude column is weak evidence.** The permission mode chosen after the pilot
refused the inspect command when a reader joined it to another command. Only one of
the six Claude acceptance runs (the changed receipt) ran the check. In both intact
runs the reader said it could not check, then answered "changed" because the question
offered no "not checked" answer. This is a trial fault, found after the freeze, and
the grades stand. All six Codex runs inspected the packet.

**Repaired gap (`sprintctl#2663`).** The first packets left out the item's declared
blockers. The export now includes them. The four pairs used the same task and harness.

| | Before | After |
|---|---|---|
| Answers correct | 18/24 | 24/24 |
| Runs that took blockers from old notes | 2/4 | 0/4 |
| Seconds, by pair | 37.3, 18.6, 12.7, 17.2 | 22.9, 29.3, 12.0, 10.1 |
| Tool calls, by pair | 2, 1, 3, 3 | 2, 2, 3, 3 |

Of the two "before" runs that used old notes, one named items that were not blockers;
the other named the right ones without a current record. "Unknown" was the correct
"before" answer by construction, so the gain shows that the added records are read,
not that recovery is faster. **Evidence on effort is insufficient:** three pairs were
quicker and one slower, on a host busy with other test runs, and human effort was not
measured.

**Scored totals.** 140 of 156 answers were correct, 13 wrong (one of them left empty)
and 3 "unknown" where the record had the answer. No run timed out or refused the task. Reported input
was 26,319 to 160,650 tokens a run and output 469 to 6,884; the harnesses count
differently, so do not compare them.

**Pilot (not scored above).** 25 of 30 answers were correct over four runs. It led to
a clearer blocker question, a merged pair of overlapping answers and the stricter
permission mode. One pilot reader had written and removed three temporary files
outside its folder.

**Limits.** One host; no second host was available. One small model per harness, one
run per cell. Readers were told to stay in their folder. Transcripts show no scored
reader opening another task's files, but one Codex command named a path in `/tmp`,
and the sandbox did not prevent reads elsewhere. The conditions were made by the
trial author, who also wrote the key. Packets and transcripts are kept privately
because they hold tracker records.
