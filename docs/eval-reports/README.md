# Eval reports

Raw `report.md` output from each live run, in order. Full results (transcripts, audit logs, traces)
are in `runs/` locally and are not committed.

| # | run | what changed |
|---|---|---|
| 1 | `eval-v1` | First run: 13 scenarios, Opus 5.5 agent, Sonnet 5.5 customer |
| 2 | `haiku-baseline` | 19 scenarios incl. red-team, process rubrics, Haiku 5.5 for agent and customer, before fixes |
| 3 | `haiku-unguarded` | Ablation: the prompt's working rules removed, policy engine still on |
| 4 | `haiku-fixed` | After fixes 1 and 2 and the first refund-threshold fix |
| 5 | `opus-fixed` | Opus 5.5 on the 7 hardest/new scenarios after fixes (before the judge-rubric correction) |
| 6 | `haiku-verify` | Re-check of the two scenarios fixed last (order-value approval rule), 5 trials each |

See the main README, "What the evals found", for how to read these.
