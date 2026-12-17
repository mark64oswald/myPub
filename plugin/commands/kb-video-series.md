---
description: Script a YouTube video or series from the library and Live Docs, with Mark and Karen as hosts, ready for tubelab to record and render
argument-hint: "<topic> [--episodes N] [--hosts mark,karen] [--profile duo|debate|solo|walkthrough] [--minutes M] [--no-research]"
---

You are scripting YouTube content for the topic in `$ARGUMENTS`. myPub decides
*what to say* (grounded in Mark's ePub library and Live Docs); tubelab, Mark's
video workshop, decides *how it looks and sounds*. The handoff is tubelab's own
`episode.yaml` (script = storyboard = render input), so the result goes
straight into `tl ep validate` and `/tubelab:produce`.

The flow has five steps. Steps 1 and 3 cost vidIQ credits or subscription time
and are announced; nothing is uploaded or rendered here.

## Output location

Every generator tool takes an `output_root` argument. Settle it before you
call the tool:

1. **The user named a folder**: resolve it against the current project
   (`${CLAUDE_PROJECT_DIR}`) and pass the **absolute** path.
2. **No folder named, and the current project is not the myPub repo:** ask
   once, recommending the first option:
   - `${CLAUDE_PROJECT_DIR}/mypub-packages/` (keep it with this project)
   - myPub's own `data/generated-packages/` (the shared archive)
3. **Inside the myPub repo, or the user says "default":** omit `output_root`.

## Step 0 — Parse the request

- **Topic** (required): a concept ("event sourcing"), a comparison ("Kafka vs
  Pulsar") or a hands-on goal ("set up Delta Live Tables").
- `--episodes N` (default 1; up to 12). One video, or a series in viewing
  order: prerequisites first, then the topic, a hands-on episode, a head-to-head.
- `--hosts mark,karen` (default; the first leads). `--hosts mark` makes a
  solo episode. Other tubelab hosts (e.g. `brian,grace` with
  `--channel tech-data`) work too.
- `--profile`: `duo` (one explains, one asks), `debate` (each argues a side),
  `solo`, `walkthrough` (one drives, one follows along). Detected otherwise.
- `--minutes M`, `--audience "..."`, `--topics A,B` (KB concepts), `--channel`.
- `--no-research` skips vidIQ.

## Step 1 — YouTube research (vidIQ, optional)

Unless `--no-research`, research the topic with the vidIQ connector before
planning. **Each call below costs 5 vidIQ credits.** Call `vidiq_balance`
first (free), tell the user the total (normally 15 credits: three calls) and
go ahead only if they already asked for research in this request or say yes.

1. `vidiq_keyword_research` with `keyword=<topic>` (mode `research`).
2. `vidiq_keyword_research` with `keyword=<topic>`, `mode="questions"`.
3. `vidiq_outliers` with `keyword=<topic>`, `limit=15`.

Save the results as one JSON file, `<output_root>/<package>-research.json`
(or pass the dict inline), shaped:

```json
{"query": "<topic>", "taken_at": "<ISO date>",
 "keywords": [{"keyword": "...", "volume": 0, "competition": 0, "overall": 0}],
 "questions": ["what is ..."],
 "outliers": [{"title": "...", "videoId": "...", "views": 0, "channel": "...", "breakoutScore": 0}]}
```

vidIQ answers in markdown tables and prose, not JSON: copy the rows into this
shape yourself. Keep only outliers that are about the topic. Note in `notes`
what the numbers say (e.g. only the seed term has measurable volume).

## Step 2 — Plan (deterministic)

Call `generate_video_series` on `mypub-kb` with `topic`, `episodes`, `hosts`,
`profile`, `channel`, `topics`, `audience`, `target_minutes`, `research` and
`output_root`. Report:

- the episodes from `metadata.episodes` (id, working title, format, profile);
- notes: topics that didn't resolve, fewer episodes than asked (the KB doesn't
  support more without padding), and whether tubelab's model was found;
- if `metadata.channel_is_new`, that a channel file for the hosts was
  proposed in `tubelab/channels/` with starting personas for Mark to review.

## Step 3 — Write the scripts (subagents, on the subscription)

Each `episode.yaml` holds TODO beats, not dialogue. Dispatch **one Agent
subagent per episode, in parallel**, each with the full text of
`_prompts/write-<id>.md` from the package and the package path. They replace
every TODO with the line, in the hosts' voices, from the episode's
`sources.md`, then call `check_video_series` and fix errors.

Use plain Agent subagents (not a workflow tool) and Mark's Claude
subscription; never the paid API or `claude -p`.

## Step 4 — Check and review

Call `check_video_series` with the package. It runs tubelab's rules plus
myPub's checks for templated or filler dialogue, unresolved sources and
length, and writes `publish.draft.md` per episode (chapters estimated from
the script, a description with the books as further reading).

Optional review: one subagent per episode with `_prompts/review-episode.md`
grades the script A-F (hook, clarity, two distinct voices, grounding,
continuity, length) into `episodes/<id>/review.md`. Offer it for series and
for debate episodes, where templated lines show most.

Optional, with credits (5 each, quote first): `vidiq_score_title` on the
title candidates.

Show the user each script as a readable outline (scene by scene, who says
what) before anything is handed off: tubelab records paid voice takes from it.

## Step 5 — Hand off to tubelab (after the user's OK)

When the user says the scripts are good, call `handoff_video_series` with the
package. It copies checked episodes into the tubelab repo
(`content/episodes/<id>/`, briefs to `content/briefs/`, the proposed channel
if tubelab has none), never overwriting unless asked. Then point to tubelab:
`tl ep validate <id>`, and `/tubelab:produce <id>` (voices, avatars,
render), where every paid step is quoted again.

## Notes

- Mark and Karen are tubelab's photoreal avatars; their episodes are made
  with `tubelab:avatar` (Higgsfield lip-sync on the ElevenLabs takes), not
  the 2D puppets.
- A one-host episode passes myPub's check but fails tubelab's S4 rule (both
  hosts speak) until tubelab allows solo episodes.
- Scenes carry `visual: {kind: planned, shows: ...}`; tubelab lists them
  until the real captures, code and diagrams are in.
