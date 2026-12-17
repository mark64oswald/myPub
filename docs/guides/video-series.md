# YouTube video series: myPub writes, tubelab makes

## Why it is split this way

A good technical video needs two different things: something true and worth
saying, and a way of showing it that holds attention. myPub is good at the
first (621 books and the Live Docs, with the concept graph between them);
tubelab is good at the second (formats, hosts, voices, avatars, render, QA).
`/kb-video-series` lets each do its own job and meet at one file.

Scripts take several drafts. If writing ran straight into rendering, every
draft would cost voice and render time. With a file in between, the script
can be written, checked, reviewed and edited for free, and tubelab never needs
to know about the knowledge base.

```
                 myPub                                          tubelab
 ┌─────────────────────────────────────────────┐    ┌──────────────────────────────┐
 │ topic ──► KB: concepts, REQUIRES,           │    │ tl ep validate               │
 │           CONTRASTS_WITH, procedures,       │    │ voice takes (ElevenLabs)     │
 │           chapters, doc sections            │    │ avatars (Higgsfield) or      │
 │   + vidIQ research (optional)               │    │   puppets                    │
 │        │                                    │    │ render, QA, publish package  │
 │        ▼                                    │    │                              │
 │ series plan ──► episode.yaml (TODO beats)   │    │                              │
 │                 + sources.md, brief, demo   │    │                              │
 │        │                                    │    │                              │
 │        ▼  writer subagents (subscription)   │    │                              │
 │ episode.yaml (lines) ──► check ──► review ──┼───►│ content/episodes/<id>/       │
 │                                  handoff    │    │ content/briefs/<id>.md       │
 └─────────────────────────────────────────────┘    └──────────────────────────────┘
```

## What the contract is

tubelab's `episode.yaml` is already the script, the storyboard and the render
input, and its `sources:` block already accepts `kind: mypub`. So the generator
writes tubelab episodes directly rather than inventing a new format:

```yaml
id: ep005-event-sourcing
channel: mark-karen
format: how_it_works              # from tubelab's content/model/formats.yaml
status: draft
sources:
  event_sourcing: {kind: mypub, ref: chapter 27902, note: "Book — Chapter"}
parts: [What Event Sourcing is, Event Sourcing in practice, When to use Event Sourcing]
scenes:
  - type: explainer               # from tubelab's scene-type catalog
    variant: diagram
    set: whiteboard
    visual: {kind: planned, shows: "Diagram: how Event Sourcing works (diagram.mmd)"}
    lines:
      - {who: mark,  say: "TODO lead: how it works, as a picture: ...", source: event_sourcing}
      - {who: karen, say: "TODO co: the viewer's follow-up question"}
```

The generator reads tubelab's model (formats, scene types, style rules, views,
schema, channels, lessons and the avatar registry) from the tubelab repo when
it is on the machine (`$TUBELAB_HOME` or `~/Developer/projects/tubelab`), so a
change to tubelab's formats is picked up without touching myPub. tubelab stays
the owner of the format.

## How a series is planned

Episodes come from the concept graph, in viewing order:

| Position | Episode | From | tubelab format |
|---|---|---|---|
| 1 | A prerequisite of the topic | `REQUIRES` (topic-gated, nearest first) | `how_it_works` |
| 2 | The topic itself | the resolved concept | `how_it_works` |
| 3 | Hands-on | procedures linked to the topic | `setup_guide` |
| 4 | Head-to-head | `CONTRASTS_WITH` alternative (or "A vs B" in the request) | `versus` |

When the KB can't support as many episodes as asked, the series is shorter and
the notes say so, rather than padding. `series.yaml` records what each episode
covers; a later episode gets "call back, don't re-explain" notes for anything
an earlier one covered.

## Hosts and profiles

| Profile | Who does what | Used for |
|---|---|---|
| `duo` | Lead explains; co-host asks the viewer's questions and pushes for the practical point | explainers |
| `debate` | Each host argues one side in good faith; they agree on the verdict | head-to-heads |
| `walkthrough` | Lead drives the keyboard; co-host follows along as the viewer would | hands-on |
| `solo` | One host to camera | `--hosts mark` |

Mark and Karen are tubelab's photoreal avatars (`content/cast/avatars/`). tubelab
has no channel for them yet, so the generator proposes one
(`tubelab/channels/mark-karen.yaml`): the avatars' ElevenLabs voices, the sets of
the existing channel, and starting personas (Mark leads with the why and the
trade-offs; Karen asks what it means for the viewer). Mark reviews the personas
before handoff copies the file in.

## Checks that target the known weakness

Dialogue written from templates sounds templated (the overview PDF's verdict on
`/kb-dialog`). So the lines are written by a Claude subagent per episode from
the source pack, and `check_video_series` looks for what templating leaves
behind, on top of tubelab's own rules:

| Check | Catches |
|---|---|
| `todo` | a beat that was never written |
| `filler` | "Great question!", "Exactly!": lines that add nothing |
| `templated` | over 20% of lines opening the same way; a line said twice |
| `recordings` | written demo scenes with no `recordings:` yet (the lines describe output nobody has produced) |
| `S9` | over 10% of 5-word phrases shared with an earlier episode |
| `source` | a `kind: mypub` ref that isn't in the catalog |
| `length` | speech outside the format's time band |
| tubelab S1-S10, lessons | cold open, sources on numbers, host balance, hype words, Mark's notes on earlier cuts |

An optional reviewer subagent grades each script A-F on hook, clarity, two
distinct voices, grounding, continuity and length.

## vidIQ research

Three calls (15 credits, quoted first): keyword research, search questions and
outliers for the topic. Keywords that match an episode's concepts become its
first title candidate and "say it in the first 30 seconds" in the writer
prompt; outliers go into the brief as "modelled on". Free vidIQ calls are used
too: `vidiq_before_scripts_outlines_and_edits` gives the writer the channel's
script guidance. Chapters and the description are estimated from the script in
`publish.draft.md`; tubelab's publish skill redoes them from the real render.

## Run it

```
/mypub:kb-video-series event sourcing --episodes 3
/mypub:kb-video-series Kafka vs Pulsar
/mypub:kb-video-series set up Delta Live Tables --hosts mark --no-research
```

Then, in tubelab: `tl ep validate ep005`, `/tubelab:produce ep005`.
