# Lead token use

How many tokens the lead session uses, where they go, and how to cut them.
Numbers come from `tools/lead_usage.py` run on the lead transcripts in `~/.claude/projects/`. Only counts were read, never message text.

```
uv run python tools/lead_usage.py ~/.claude/projects/<project dir> [--session ID] [--since DAY] [--until DAY] [--json]
```

A project dir name that starts with a dash (for example `-home-me-projects-app`) must come after `--`, with the options before it: `uv run python tools/lead_usage.py --json -- -home-me-projects-app`. The full path form above avoids this.

Costs are in USD at assumed list prices (table `PRICES` in the tool, set 2026-12-18; cache read 0.1x, cache write 1.25x or 2x). The rates still need checking against current API pricing. Treat dollar figures as relative weights, not an invoice. Seat plans count tokens, not dollars.

## Before and after

| | Old lead (Opus) | Current lead (Sonnet) |
|---|---|---|
| Sample | 208 calls, 2026-12-13 18:53 to 21:19 UTC (the Opus batch) | 135 calls, 2026-12-18 (one session, no restart) |
| Cache-read tokens | 29.24M | 20.25M |
| Cache-write tokens | 0.27M | 0.32M |
| Output tokens | 102k | 72k |
| Context per call: median / min / max | 141k / 66k / 207k | 146k / 49k / 238k |
| Fixed prefix (context after a restart or compaction) | 66k | 49k |
| Cost at assumed list price (USD) | 19.9 | 9.1 |
| Cost per call (USD) | 0.096 | 0.067 |

Notes:

- The window match is exact: 208 calls, 29.24M cache-read, median 141k, min 66k, max 207k.
- The same 208 old calls priced as Sonnet would cost 11.9. So the model switch is worth about 40% on price. The rest of the gap (9.1 vs 11.9) is fewer calls (135 vs 208). Cost per call is not lower: 0.067 now vs 0.057 for the old calls at Sonnet price.
- Context per call did not improve. The Sonnet lead has a smaller prefix (49k vs 66k) but had no compaction in 135 calls, so its context grew to 238k.
- The whole old Opus session (3,487 calls over 4 days) cost 470 at list price, 96% of everything in this project dir. It compacted 16 times, each time back to a floor of about 62k to 77k. Peak before compaction was about 366k, so calls late in a window carried 200k+. The median over all calls is 141k (table above).
- Session `dcf0b74f` is an earlier copy of the current session (100 shared calls). Do not add the two together.
- "Prefix" is the context of the first call with usage in each session and model. In a resumed session it is not a clean prefix.

## Where the tokens go

Cache reads dominate: 29.24M of 29.5M input tokens in the old window (99%). Each call re-reads the whole context, so the cost is context size times number of calls.

| Part | Old window | Current lead |
|---|---|---|
| Fixed prefix, re-read every call | 66k x 208 = 13.7M (47%) | 49k x 135 = 6.6M (33%) |
| Growth after the prefix (history) | 15.5M (53%) | 13.6M (67%) |

What fills the history (characters added to the transcript, about 4 per token):

| Source | Old window | Current lead |
|---|---|---|
| Shell output (`Bash`) | 163k chars, 161 results | 18k chars, 37 results |
| Tracker and coordination tool results (`choreo`) | none | 63k chars, 89 results |
| Messages typed to the lead (including pasted worker reports) | 87k chars, 35 | 85k chars, 51 |
| Queued commands and attachments | 74k chars | 48k chars |
| Lead's own text | 20k chars | 44k chars |
| Worker reports (`SendMessage` results and agent results) | 16k chars | 9k chars |

What this shows:

- The whole window added only about 0.37M characters (about 90k tokens) to a context that was read 208 times. New text is cheap. Keeping old text alive is expensive.
- Shell output was the largest item for the Opus lead. For the Sonnet lead it is small; the `choreo` tool results and typed messages are now the largest.
- The fixed prefix is the single biggest block. In the current session it is mostly the tool list, the skill and agent listings (about 28k chars of skills alone), MCP instructions and project instructions. The prefix was 49k tokens at the first call.
- Worker reports themselves are small. The lead's cost comes from how long it lives, not from any one report.

## Levers, ranked

Savings are estimates on the current Sonnet lead. Cache-read tokens fall by about the same share as cost. They do not add up; levers overlap.

| # | Lever | Expected saving | Notes |
|---|---|---|---|
| 1 | Lower the auto-compact threshold to about 100k (now it never fired below 238k) | 45 to 50% of cache reads | Replayed on the real 135-call context curve: threshold 150k saves 30%, 120k saves 43%, 100k saves 50%, 80k saves 55% (6 compactions). Each compaction costs one summary call and loses detail, so do not go below 100k. |
| 2 | Restart the lead at milestones (batch merged, or every 80 to 100 calls) with a short handoff file | 40 to 55%, about the same as lever 1 | Restart drops to the 49k prefix, below the compaction floor. Needs the separate handoff item. Better than compaction because the handoff is written on purpose. |
| 3 | Slim the lead's tool and listing set: only the tracker and coordination tools, no browser, design, calendar or mail MCP servers; shorter skill and agent listings | 10 to 20% | The prefix is paid on every call. Cutting 49k to about 30k saves 40% of the prefix share (33%), so about 13%. Measure first: start a lead with the trimmed set and read the first-call context with this tool. |
| 4 | Keep worker reports to 5 lines plus a link or a PR number; run logs and test output stay in the worker | 3 to 8% | Reports are only about 3% of new characters today, but pasted logs are the one thing that can blow context in a single call. It is a guard, not a big saving. |
| 5 | Keep shell output out of the lead: no test runs or `git log` dumps in the lead; use `| tail` or a count | 5 to 10% on an Opus-style session, 1 to 2% now | Shell results were the largest source for the old lead. |
| 6 | Sonnet for routine coordination, Opus only for planning and review decisions | already taken: about 40% on price | Done. Keep Opus out of the loop except for single decisions in a fresh session. |
| 7 | Fewer calls: batch tracker reads, avoid polling workers | 5 to 15% | 135 calls for one session; each call costs the full context. Prefer waiting on a worker message over checking status. |

Suggested order: 1 and 2 first (large, cheap to do), then 3 after measuring the prefix, then 4 and 5 as brief rules.

## Limits of these numbers

- The transcript has per-call token counts but not a split of the prefix. The prefix parts above (tools, skills, instructions) are character counts from the attachments, not exact tokens.
- Compaction replay is a simulation on one session of 135 calls. Check it again after the change with `tools/lead_usage.py`.
- Dollar figures use the assumed list prices in `PRICES`. Check them in the tool before quoting them.
- Calls from sub-agents (sidechains) are not counted unless `--sidechains` is given.
