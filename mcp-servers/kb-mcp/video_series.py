"""
video_series.py — ``/kb-video-series``: YouTube scripts for one video or a series,
grounded in the library, handed to tubelab to make (2026-12).

myPub owns *what to say*; tubelab (Mark's video workshop) owns *how it looks and
sounds*. The contract between them is tubelab's own ``episode.yaml``: it is the
script, the storyboard and the render input, and its ``sources:`` block already
takes ``kind: mypub`` refs. So this generator writes episodes tubelab can
validate and render, and never calls tubelab.

Three stages, the middle one done by Claude:

1. **Plan (this generator, deterministic).** Resolve the topic in the KB and lay
   out the series: prerequisites first (REQUIRES), the topic itself, a hands-on
   episode when the KB has procedures, and a head-to-head when it has an
   alternative (CONTRASTS_WITH). Each episode gets a tubelab format, a scene
   skeleton that follows that format, host roles for its profile (duo, debate,
   solo, walkthrough), a source pack with excerpts, demo steps, a diagram, a
   brief, title candidates, and a writer prompt. Lines are ``TODO`` beats that
   say who says what and from which source.
2. **Write (a Claude subagent per episode, on the subscription).** Replaces each
   TODO with the line, in the hosts' voices, from the source pack.
3. **Check and hand off (deterministic).** ``check_series`` runs tubelab's
   rules plus checks for templated dialogue and unresolved sources, and writes a
   publish draft (estimated chapters, description); ``handoff`` copies the
   episodes into the tubelab repo.

Optional vidIQ research (keywords, outliers, questions) gathered by the slash
command is folded into titles, the brief and the writer prompt.

    <package>/
      README.md, series.yaml, series-plan.md
      episodes/<epNNN-slug>/
        episode.yaml        tubelab episode (status: draft), TODO lines
        sources.md          the source pack: excerpts, related concepts, continuity
        demo-steps.md       procedures from the KB, for the demo scenes
        diagram.mmd         the topic's neighbourhood, for the whiteboard
        brief.md            tubelab's brief template, filled
      research/vidiq.json, research/research.md     when research was given
      tubelab/channels/<channel>.yaml               when tubelab has no such channel
      _prompts/write-<id>.md, _prompts/review-episode.md
      _provenance.md, _validation.md
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Optional, Sequence

import duckdb
import yaml

import guided_conversation as gc
import kb_scaffold as ks
import tubelab_link as tl
from generator import GenFile, GenPlan, GenUnit, Generator, ValidationIssue

LOG = logging.getLogger("mypub-video-series")
GENERATOR_TYPE = "video_series"

PROFILES = ("duo", "debate", "solo", "walkthrough")
KIND_FORMAT = {"explain": "how_it_works", "hands_on": "setup_guide", "versus": "versus"}
DEFAULT_MINUTES = {"how_it_works": 8, "setup_guide": 12, "versus": 10}
DEFAULT_CHANNEL = "mark-karen"
DEFAULT_HOSTS = ("mark", "karen")
EXCERPT_CHARS = 600                 # per passage; two passages a source
MAX_SOURCES = 6

# Personas for the photoreal avatars when tubelab has no channel for them yet.
# tubelab's channel file is where Mark settles them; these are a starting point.
DEFAULT_PERSONAS: dict[str, dict[str, Any]] = {
    "mark": {
        "name": "Mark", "role": "lead", "color": "#E8A33D",
        "persona": "Data architect who has built and run these systems for years. Calm, dry "
                   "humour, explains the why and the trade-offs; happy to say \"it depends\" "
                   "and then say on what.",
        "owns": ["how it works", "trade-offs", "the test"],
        "avoid": ["hype words", "lecturing", "jargon without a picture"],
    },
    "karen": {
        "name": "Karen", "role": "co-host", "color": "#F06FA0",
        "persona": "Curious and playful; asks the question the viewer has (what do I get, and "
                   "when would I use it?) and keeps Mark concrete. Friendly banter welcome.",
        "owns": ["what it means for you", "the example", "the punchline"],
        "avoid": ["being the one who never knows anything", "filler reactions"],
    },
}

_WALK_RE = re.compile(r"\b(set ?up|install\w*|getting started|walk ?through|tutorial|build\w*|"
                      r"hands[- ]on|step[- ]by[- ]step|from scratch|deploy\w*)\b", re.I)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class SourceRef:
    key: str
    cite: ks.Citation
    url: Optional[str] = None
    excerpt: str = ""

    def entry(self) -> dict[str, str]:
        note = self.cite.label + (f" ({self.url})" if self.url else "")
        return {"kind": "mypub", "ref": f"{self.cite.source_type} {self.cite.source_id}", "note": note}


@dataclass
class Scene:
    type: str
    variant: str
    set: str
    shows: str
    lines: list[tuple[str, str, Optional[str]]]       # (role, beat, source key)
    part: Optional[int] = None


@dataclass
class Episode:
    kind: str                                   # explain | hands_on | versus
    focus: ks.TopicMaterial
    other: Optional[ks.TopicMaterial] = None    # the second side of a versus
    id: str = ""
    format: str = ""
    profile: str = "duo"
    title: str = ""
    titles: list[str] = field(default_factory=list)
    thumbnail: str = ""
    parts: list[str] = field(default_factory=list)
    scenes: list[Scene] = field(default_factory=list)
    sources: list[SourceRef] = field(default_factory=list)
    prereqs: list[gc.Prereq] = field(default_factory=list)
    alternatives: list[gc.Option] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    covers: list[str] = field(default_factory=list)
    callbacks: list[tuple[str, str]] = field(default_factory=list)   # (concept, earlier episode id)
    minutes: int = 8
    procs: list[Any] = field(default_factory=list)     # procedures this episode demonstrates

    @property
    def names(self) -> list[str]:
        return [self.focus.name] + ([self.other.name] if self.other else [])


@dataclass
class Series:
    topic: str
    name: str
    profile: str
    hosts: list[str]
    channel_id: str
    channel: dict[str, Any]
    channel_is_new: bool
    model: tl.TubelabModel
    episodes: list[Episode] = field(default_factory=list)
    research: dict[str, Any] = field(default_factory=dict)
    audience: Optional[str] = None
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def slug(text: str, limit: int = 32) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    if len(s) > limit:
        s = s[:limit]
        s = s[: s.rfind("-")] if "-" in s else s
    return s.strip("-") or "topic"


def detect_profile(topic: str, n_hosts: int, n_topics: int, hint: Optional[str] = None) -> str:
    if hint:
        h = hint.lower().strip()
        if h not in PROFILES:
            raise ValueError(f"profile must be one of {', '.join(PROFILES)}")
        return h
    if n_hosts == 1:
        return "solo"
    if gc.is_comparison(topic, n_topics):
        return "debate"
    if _WALK_RE.search(topic or ""):
        return "walkthrough"
    return "duo"


_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
# Words that mark a passage worth more than a chapter opening: examples, trade-offs.
_CUE_RE = re.compile(r"\b(for example|for instance|e\.g\.|consider|suppose|imagine|instead of|"
                     r"unlike|trade-?offs?|downside|drawback|benefit|advantage|cost|"
                     r"in practice|the problem|because)\b", re.IGNORECASE)


_SYMBOLS = set("(){}[]=_:;<>/\\|@#$%^*`~+")
_FURNITURE_RE = re.compile(r"^(figure|fig\.|table|listing|example)\s+\d", re.IGNORECASE)


def _prose(sentence: str) -> bool:
    """False for code that leaked into chapter text and for figure captions."""
    t = sentence.strip()
    chars = [c for c in t if not c.isspace()]
    if len(chars) < 15 or _FURNITURE_RE.match(t):
        return False
    if sum(c in _SYMBOLS for c in chars) / len(chars) > 0.06:
        return False
    # Tokenised code: "uow . AbstractUnitOfWork , x" (punctuation with spaces on both sides).
    return len(re.findall(r"\s[.,:]\s", t)) < 3


def _excerpt(content: Optional[str], terms: Sequence[str], limit: int = EXCERPT_CHARS,
             passages: int = 2) -> str:
    """The passages of a source that say the most about the terms.

    Sentences are grouped into windows of up to ``limit`` characters; each window is
    scored by mentions of the terms plus cues for examples and trade-offs, and the best
    ``passages`` non-overlapping windows are kept in reading order. Windows start and
    end on sentence boundaries, so an excerpt never stops mid-sentence (a single
    sentence longer than the limit is cut at a word)."""
    text = " ".join((content or "").split())
    if not text:
        return ""
    sents = [x for x in _SENT_RE.split(text) if x.strip() and _prose(x)]
    if not sents:
        return ""
    pats = [re.compile(r"\b" + re.escape(t.lower()).replace(r"\ ", r"[\s-]+") + r"\b")
            for t in terms if t and t.strip()]

    def score(chunk: str) -> float:
        low = chunk.lower()
        return 2.0 * sum(len(p.findall(low)) for p in pats) + len(_CUE_RE.findall(chunk))

    wins: list[tuple[float, int, int]] = []       # (score, first sentence, end sentence)
    for i in range(len(sents)):
        n, j = 0, i
        while j < len(sents) and (n == 0 or n + len(sents[j]) + 1 <= limit):
            n += len(sents[j]) + 1
            j += 1
        sc = score(" ".join(sents[i:j]))
        wins.append((sc - (0.5 if i == 0 else 0.0), i, j))   # a chapter's opening is rarely the point
    chosen: list[tuple[int, int]] = []
    for sc, i, j in sorted(wins, key=lambda w: (-w[0], w[1])):
        if len(chosen) >= passages or (chosen and sc <= 0):
            break
        if all(j <= a or i >= b for a, b in chosen):
            chosen.append((i, j))
    out = []
    for i, j in sorted(chosen):
        chunk = " ".join(sents[i:j])
        if len(chunk) > limit:
            chunk = chunk[:limit].rsplit(" ", 1)[0] + " …"
        out.append(("… " if i else "") + chunk + (" …" if j < len(sents) and not chunk.endswith("…") else ""))
    return "\n>\n> ".join(out)


def _source_text(conn: duckdb.DuckDBPyConnection, c: ks.Citation) -> tuple[Optional[str], Optional[str]]:
    """(content, url) of a chapter or doc section."""
    if c.source_type == "chapter":
        row = conn.execute("SELECT content FROM chapter WHERE chapter_id = ?", [c.source_id]).fetchone()
        return (row[0] if row else None), None
    if c.source_type == "doc_section":
        row = conn.execute(
            "SELECT s.content, sn.url FROM doc_section s JOIN doc_snapshot sn "
            "ON s.snapshot_id = sn.snapshot_id WHERE s.doc_section_id = ?", [c.source_id]).fetchone()
        return (row[0], row[1]) if row else (None, None)
    return None, None


def _key(label: str, taken: set[str]) -> str:
    """A short source key from the part of the label after the book or doc name."""
    tail = label.split(" — ", 1)[-1]
    words = [w for w in re.findall(r"[a-z0-9]+", tail.lower()) if w not in ks._STOP][:3]
    base = "_".join(words)[:24].strip("_") or "src"
    if base[0].isdigit():
        base = "s_" + base
    key, n = base, 2
    while key in taken:
        key, n = f"{base}_{n}", n + 1
    taken.add(key)
    return key


# ---------------------------------------------------------------------------
# Research (vidIQ results gathered by the slash command)
# ---------------------------------------------------------------------------


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def normalize_research(raw: Any) -> dict[str, Any]:
    """Accept the shapes vidIQ tools return (or a file path to them) and keep what the
    generator uses: keywords, questions, outliers, title ideas."""
    if isinstance(raw, str) and raw.strip():
        p = Path(raw).expanduser()
        raw = json.loads(p.read_text()) if p.exists() else json.loads(raw)
    if not isinstance(raw, dict):
        return {}
    kws = []
    for k in raw.get("keywords") or []:
        if isinstance(k, str):
            kws.append({"keyword": k})
        elif isinstance(k, dict):
            term = k.get("keyword") or k.get("term") or k.get("query") or k.get("text")
            if term:
                kws.append({"keyword": str(term),
                            "volume": _num(k.get("volume") or k.get("searchVolume")
                                           or k.get("estimatedMonthlySearch")),
                            "competition": _num(k.get("competition") or k.get("competitionScore")),
                            "overall": _num(k.get("overall") or k.get("overallScore") or k.get("score"))})
    qs = []
    for q in raw.get("questions") or []:
        t = q if isinstance(q, str) else (q.get("keyword") or q.get("question") or q.get("term")
                                          if isinstance(q, dict) else None)
        if t:
            qs.append(str(t))
    outs = []
    for o in raw.get("outliers") or []:
        if not isinstance(o, dict) or not (o.get("title")):
            continue
        vid = o.get("videoId") or o.get("id")
        outs.append({"title": o["title"],
                     "url": o.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None),
                     "views": int(_num(o.get("views") or o.get("viewCount"))),
                     "channel": o.get("channel") or o.get("channelTitle") or o.get("channelName"),
                     "breakout": _num(o.get("breakout") or o.get("breakoutScore") or o.get("outlierScore")
                                      or o.get("multiplier"))})
    titles = [t if isinstance(t, str) else t.get("title") for t in raw.get("titles") or []]
    kws.sort(key=lambda k: (-k.get("overall", 0), -k.get("volume", 0)))
    return {"query": raw.get("query"), "taken_at": raw.get("taken_at"), "keywords": kws,
            "questions": qs, "outliers": outs, "titles": [t for t in titles if t],
            "notes": list(raw.get("notes") or [])}


def keywords_for(research: dict[str, Any], names: Sequence[str], limit: int = 5) -> list[str]:
    want = set().union(*(ks.stems(n, drop_generic=False) for n in names)) if names else set()
    out = []
    for k in research.get("keywords", []) + [{"keyword": q} for q in research.get("questions", [])]:
        if want & ks.stems(k["keyword"], drop_generic=False) and k["keyword"] not in out:
            out.append(k["keyword"])
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Channel
# ---------------------------------------------------------------------------


def resolve_channel(model: tl.TubelabModel, channel_id: str,
                    hosts: Sequence[str]) -> tuple[dict[str, Any], bool, list[str]]:
    """(channel dict, is it new, notes). A channel tubelab doesn't have is proposed from
    the avatar registry, the default personas and the sets of an existing channel."""
    notes: list[str] = []
    if channel_id in model.channels:
        ch = model.channels[channel_id]
        missing = [h for h in hosts if h not in ch.get("hosts", {})]
        if missing:
            notes.append(f"channel {channel_id} has no host(s) {', '.join(missing)}")
        return ch, False, notes
    base = next(iter(model.channels.values()), {})
    host_block: dict[str, Any] = {}
    for h in hosts:
        p = dict(DEFAULT_PERSONAS.get(h, {"name": h.title(), "role": "co-host",
                                          "persona": "TODO: who they are and how they talk",
                                          "owns": [], "avoid": ["hype words"], "color": "#7AA2F7"}))
        av = model.avatars.get(h, {})
        p["voice"] = av.get("voice") or {"provider": "elevenlabs", "voice_id": "TODO"}
        if av:
            p["avatar"] = f"content/cast/avatars/avatars.yaml#{h}"
        p["poses"] = ["base", "explain", "point", "listen", "type"]
        host_block[h] = p
    pronounce: dict[str, str] = {}
    for c in model.channels.values():
        pronounce.update(c.get("pronounce") or {})
    ch = {
        "channel": {"id": channel_id,
                    "working_title": " & ".join(host_block[h]["name"] for h in hosts),
                    "niche": "Data and software ideas from a working library, explained and tested.",
                    "formats": list(model.formats), "evidence": ["test", "mypub", "docs"],
                    "render": "photoreal avatars (tubelab:avatar, Higgsfield intone)"
                    if all(h in model.avatars for h in hosts) else "puppets"},
        "sets": base.get("sets") or dict(tl.FALLBACK_SETS),
        "hosts": host_block,
        "pronounce": pronounce,
        "memory": [],
    }
    notes.append(f"tubelab has no channel {channel_id!r}: proposed one in "
                 f"tubelab/channels/{channel_id}.yaml (review the personas, then copy it in)")
    return ch, True, notes


# ---------------------------------------------------------------------------
# Series planning
# ---------------------------------------------------------------------------


def _material(conn, resolver, name: str, purpose: str) -> Optional[ks.TopicMaterial]:
    return ks.topic_material(conn, resolver, name, purpose=purpose, max_procedures=6,
                             max_sources=MAX_SOURCES + 4)


def plan_series(conn: duckdb.DuckDBPyConnection, resolver: Any, topic: str, *,
                episodes: int, profile_hint: Optional[str], topics: Sequence[str],
                hosts: Sequence[str]) -> tuple[list[Episode], str, list[str]]:
    """Choose the episodes, in viewing order. Returns (episodes, profile, notes)."""
    notes: list[str] = []
    names = list(topics) or ks.concepts_in_text(conn, resolver, topic, limit=3) or [topic]
    if not topics:
        notes.append("topics from the request: " + ", ".join(names))
    tms: list[ks.TopicMaterial] = []
    for n in names:
        tm = _material(conn, resolver, n, topic)
        if tm is None:
            notes.append(f"{n!r} is not in the knowledge base; skipped")
        elif all(t.concept_id != tm.concept_id for t in tms):
            tms.append(tm)
    profile = detect_profile(topic, len(hosts), len(tms), profile_hint)
    if not tms:
        return [], profile, notes
    main = tms[0]
    comparison = gc.is_comparison(topic, len(tms))
    alts, dropped = gc.alternatives(conn, main)
    if dropped:
        notes.append(f"topic gate and type check dropped {dropped} alternative(s) to {main.name}")
    prereqs, gated = gc.prerequisites(conn, [t.concept_id for t in tms], limit=max(2, episodes))
    if gated:
        notes.append(f"topic gate dropped {gated} off-topic prerequisite(s)")
    pre_names = {p.name.lower() for p in prereqs}
    both = [a.name for a in alts if a.name.lower() in pre_names]
    if both:
        # A concept can't be both what you need first and what you could use instead.
        alts = [a for a in alts if a.name.lower() not in pre_names]
        notes.append("listed as both prerequisite and alternative, kept as prerequisite only: "
                     + ", ".join(both))

    def alt_material() -> Optional[ks.TopicMaterial]:
        for a in alts:
            m = _material(conn, resolver, a.name, topic)
            if m is not None:
                return m
        return None

    # Candidates by priority; viewing order is decided afterwards.
    cands: list[tuple[int, Episode]] = []          # (arc position, episode)
    if comparison:
        cands.append((40, Episode("versus", tms[0], tms[1])))
    if profile == "walkthrough" and main.procedures:
        cands.append((30, Episode("hands_on", main)))
    if profile == "debate" and not comparison:
        alt = alt_material()
        if alt:
            cands.append((40, Episode("versus", main, alt)))
        else:
            notes.append(f"debate asked for, but the KB has no alternative to {main.name}")
    cands.append((20, Episode("explain", main)))
    if main.procedures and not any(e.kind == "hands_on" for _, e in cands):
        cands.append((30, Episode("hands_on", main)))
    if not comparison and not any(e.kind == "versus" for _, e in cands):
        alt = alt_material() if episodes > 1 else None
        if alt:
            cands.append((40, Episode("versus", main, alt)))
    for t in tms[1:]:
        cands.append((21, Episode("explain", t)))
    for p in prereqs:
        m = _material(conn, resolver, p.name, topic)
        if m is not None:
            cands.append((10 - p.depth, Episode("explain", m)))
    chosen = cands[:max(1, episodes)]
    if len(chosen) < episodes:
        notes.append(f"asked for {episodes} episodes; the KB supports {len(chosen)} on this topic "
                     "without padding (add --topics to widen it)")
    order = sorted(range(len(chosen)), key=lambda i: (chosen[i][0], i))
    eps = [chosen[i][1] for i in order]
    for e in eps:
        e.prereqs = [p for p in prereqs if p.name.lower() not in {n.lower() for n in e.names}]
        e.alternatives = [a for a in alts if a.name.lower() not in {n.lower() for n in e.names}]
    return eps, profile, notes


# ---------------------------------------------------------------------------
# Scene skeletons
# ---------------------------------------------------------------------------


def _rot(options: Sequence[str], i: int) -> str:
    return options[i % len(options)]


def _variants(model: tl.TubelabModel, scene_type: str, wanted: Sequence[str]) -> list[str]:
    have = list((model.scene_types.get(scene_type) or {}).get("variants") or {})
    return [w for w in wanted if w in have] or have or list(wanted)


def build_scenes(e: Episode, model: tl.TubelabModel, sets: dict[str, Any], i: int,
                 src: dict[str, Optional[str]], next_title: Optional[str]) -> None:
    """Fill ``e.parts`` and ``e.scenes`` for the episode's format. ``src`` maps a beat
    ('core', 'why', 'alt', 'other', 'proc0', ...) to a source key."""
    X = e.focus.name
    def_set = next(iter(sets), "room")

    def pick(name: str) -> str:
        return name if name in sets else def_set

    def V(t: str, wanted: Sequence[str], k: int = 0) -> str:
        return _rot(_variants(model, t, wanted), i + k)

    what = ks.first_sentence(e.focus.description, 160) or f"what {X} is"
    alt = e.alternatives[0].name if e.alternatives else None
    procs = list(e.procs)
    sc: list[Scene] = []
    nxt = f"; then tease the next episode, {next_title!r}" if next_title else ""
    intro = ("introduce both hosts by name in one line, then the outline in one sentence "
             "(lesson: a real introduction and an outline)")

    if e.kind == "versus":
        A, B = e.focus.name, e.other.name if e.other else "the alternative"
        e.parts = [f"{A} vs {B}", "Head to head", "The verdict"]
        sc.append(Scene("cold_open", V("cold_open", ["argument", "question", "result_first"]),
                        pick("room"), f"The two hosts mid-disagreement: {A} or {B}",
                        [("a", f"the one-line case for {A}, mid-argument", src.get("core")),
                         ("b", f"the one-line case for {B}, cutting in", src.get("other"))]))
        sc.append(Scene("hook_promise", V("hook_promise", ["stakes", "roadmap"]), pick("whiteboard"),
                        f"{A} and {B} side by side on the whiteboard",
                        [("a", f"what goes wrong if you pick badly between {A} and {B}", None),
                         ("b", intro, None)], part=1))
        rounds = ["how each one works", "what it costs to run and to change", "where each one breaks"]
        for k, r in enumerate(rounds):
            sc.append(Scene("versus_round", V("versus_round", ["prediction", "race", "live"], k),
                            pick("desk" if k != 2 else "screen"),
                            f"Round {k + 1}: {r}. Show the same job done both ways.",
                            [("b", f"round {k + 1}, {r}: predict the winner", None),
                             ("a", f"{A} on {r}, from the sources", src.get("core")),
                             ("b", f"{B} on {r}, from the sources", src.get("other")),
                             ("a", f"who wins round {k + 1} and why, in one sentence", None)],
                            part=2 if k == 0 else None))
        sc.append(Scene("explainer", V("explainer", ["diagram", "analogy"]), pick("whiteboard"),
                        f"Why they differ: the design choice under {A} and {B}",
                        [("a", "the one design choice that explains the rounds", src.get("core")),
                         ("b", "an everyday comparison that makes it stick", None)]))
        sc.append(Scene("fairness_check", "steelman", pick("desk"),
                        "Give the loser its best case",
                        [("b", "the strongest case for the side that lost most rounds", src.get("other")),
                         ("a", "answer it honestly: when that side really is the right pick", None)]))
        sc.append(Scene("verdict", "rule_of_thumb", pick("room"), "The rule on screen",
                        [("a", f"the rule: if this, pick {A}; if that, pick {B}", None),
                         ("b", "the takeaway that applies beyond these two tools", None)], part=3))
        sc.append(Scene("end_card", "question", pick("room"), "End card",
                        [("b", "one question viewers can answer in a comment" + nxt, None),
                         ("a", "a short sign-off with a little banter", None)]))
    elif e.kind == "hands_on":
        e.parts = [f"What we're building with {X}", "Set it up", "When it breaks", "What to remember"]
        p0 = procs[0] if procs else None
        sc.append(Scene("cold_open", V("cold_open", ["result_first", "question", "argument"]),
                        pick("screen"), f"The finished {X} setup running, or failing, on screen",
                        [("lead", "open on the result: it running, with one real detail", src.get("proc0")),
                         ("co", "the reaction a viewer would have, plus the question it raises", None)]))
        sc.append(Scene("hook_promise", V("hook_promise", ["roadmap", "stakes"]), pick("whiteboard"),
                        "The steps ahead, as an outline",
                        [("lead", "what the viewer will have working by the end", None),
                         ("co", intro, None)], part=1))
        sc.append(Scene("explainer", V("explainer", ["diagram", "analogy"]), pick("whiteboard"),
                        f"Diagram: the parts of {X} we are about to set up (diagram.mmd)",
                        [("lead", f"{what} One picture of the parts.", src.get("core")),
                         ("co", "what you need before you start (prerequisites), as a question", src.get("why")),
                         ("lead", "answer briefly; point back to an earlier episode if it covered it", None)]))
        for k, p in enumerate(procs or [None]):
            name = p.name if p else f"the first real {X} job"
            sc.append(Scene("demo", V("demo", ["live", "code"], k), pick("screen"),
                            f"Run for real: {name} (demo-steps.md); record the commands under recordings:",
                            [("lead", f"do the step: {name}; say what you type and why", src.get(f"proc{k}")),
                             ("co", "ask what the output means, or what to watch for", None),
                             ("lead", "the one detail that matters in that output", src.get(f"proc{k}"))],
                            part=2 if k == 0 else None))
        fail = p0.failure_modes if p0 and p0.failure_modes else None
        sc.append(Scene("demo", "catch", pick("screen"),
                        "Break it on purpose: " + (ks.first_sentence(fail, 120) if fail
                                                   else "the most common mistake"),
                        [("co", "try the shortcut a beginner would, and show it failing", src.get("proc0")),
                         ("lead", "why it failed, and the fix", src.get("proc0"))], part=3))
        sc.append(Scene("verdict", "rule_of_thumb", pick("room"), "The checklist on screen",
                        [("lead", "the rule of thumb for doing this in real projects", None),
                         ("co", "the takeaway that applies beyond this setup", None)], part=4))
        sc.append(Scene("end_card", "question", pick("room"), "End card",
                        [("co", "one question viewers can answer in a comment" + nxt, None),
                         ("lead", "a short sign-off with a little banter", None)]))
    else:
        e.parts = [f"What {X} is", f"{X} in practice", f"When to use {X}"]
        sc.append(Scene("cold_open", V("cold_open", ["question", "result_first", "argument"]),
                        pick("room"), f"The problem {X} solves, happening",
                        [("co", f"open on the question a viewer already has about {X}", None),
                         ("lead", "a short, surprising answer that makes them stay", src.get("core"))]))
        sc.append(Scene("hook_promise", V("hook_promise", ["stakes", "roadmap"]), pick("whiteboard"),
                        f"{X} written large on the whiteboard",
                        [("lead", f"name it: {X}, and the one-sentence idea", src.get("core")),
                         ("co", intro, None)], part=1))
        sc.append(Scene("explainer", "diagram", pick("whiteboard"),
                        f"Diagram: how {X} works (diagram.mmd)",
                        [("lead", f"how it works, as a picture: {what}", src.get("core")),
                         ("co", "the viewer's follow-up question", None),
                         ("lead", "answer it with one concrete example", src.get("core"))]))
        why = e.prereqs[0].name if e.prereqs else None
        sc.append(Scene("explainer", _rot(_variants(model, "explainer", ["analogy", "diagram"]), i),
                        pick("whiteboard"), f"Why {X} exists: life before it",
                        [("co", f"why bother? what was wrong before {X}", None),
                         ("lead", "the problem it fixes, as an everyday comparison"
                          + (f"; it builds on {why}" if why else ""), src.get("why")),
                         ("co", "say back what it buys you, in the viewer's words", None)]))
        for k, p in enumerate(procs[:2]):
            sc.append(Scene("demo", V("demo", ["live", "code"], k), pick("screen"),
                            f"Run for real: {p.name} (demo-steps.md); record the commands under recordings:",
                            [("lead", f"show it: {p.name}", src.get(f"proc{k}")),
                             ("co", "what to notice in the result", None),
                             ("lead", "the detail that makes it work", src.get(f"proc{k}"))],
                            part=2 if k == 0 else None))
        if not procs:
            rel = next((r[1] for r in e.focus.related if r[0] in ("USES", "EXTENDS", "PART_OF")), None)
            sc.append(Scene("demo", "code", pick("screen"),
                            f"A small real example of {X}" + (f" with {rel}" if rel else ""),
                            [("lead", f"a minimal real example of {X}", src.get("core")),
                             ("co", "what changes for the viewer's own code", None)], part=2))
        if alt:
            sc.append(Scene("fairness_check", "steelman", pick("desk"),
                            f"{X} against {alt}",
                            [("co", f"the strongest objection: why not just use {alt}?", src.get("alt")),
                             ("lead", f"when {alt} really is the better pick, and when it isn't", src.get("alt"))],
                            part=3))
        sc.append(Scene("verdict", "rule_of_thumb", pick("room"), "The rule on screen",
                        [("lead", f"when to use {X}, as if-this-then-that", None),
                         ("co", "the takeaway that applies beyond this topic", None)],
                        part=None if alt else 3))
        sc.append(Scene("end_card", "question", pick("room"), "End card",
                        [("co", "one question viewers can answer in a comment" + nxt, None),
                         ("lead", "a short sign-off with a little banter", None)]))
    e.scenes = sc


def episode_yaml(e: Episode, s: Series) -> dict[str, Any]:
    hosts = s.hosts
    lead, co = hosts[0], hosts[1] if len(hosts) > 1 else hosts[0]
    role_map = {"lead": lead, "co": co, "a": lead, "b": co}
    if e.profile == "solo":
        role_map = {k: lead for k in role_map}
    scenes = []
    for sc in e.scenes:
        lines = []
        for role, beat, key in sc.lines:
            ln: dict[str, Any] = {"who": role_map[role], "say": f"TODO {role}: {beat}"}
            if key:
                ln["source"] = key
            lines.append(ln)
        d: dict[str, Any] = {"type": sc.type, "variant": sc.variant, "set": sc.set}
        if sc.part:
            d["part"] = sc.part
        d["visual"] = {"kind": "planned", "shows": sc.shows}
        d["lines"] = lines
        scenes.append(d)
    fmt = s.model.formats.get(e.format, {})
    srcs = len(e.sources)
    return {
        "id": e.id, "title": e.title, "channel": s.channel_id, "format": e.format,
        "format_version": fmt.get("version", 1), "status": "draft",
        "novelty_note": (f"Scripted from {srcs} source(s) in Mark's library (myPub)"
                         + (f"; part of the series '{s.name}'" if len(s.episodes) > 1 else "")
                         + ". TODO: what is new in this episode."),
        "packaging": {"titles": e.titles[:3], "thumbnail": e.thumbnail},
        "sources": {r.key: r.entry() for r in e.sources},
        "parts": e.parts,
        "scenes": scenes,
    }


# ---------------------------------------------------------------------------
# Rendering the package files
# ---------------------------------------------------------------------------


_STOP = {"the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "with", "model", "pattern"}


def _titles(e: Episode) -> list[str]:
    X = e.focus.name
    if e.kind == "versus":
        B = e.other.name if e.other else "the alternative"
        base = [f"{X} vs {B}: which one should you use?", f"{X} or {B}? We tried both",
                f"Stop guessing between {X} and {B}"]
    elif e.kind == "hands_on":
        base = [f"Set up {X} from scratch (and watch it break)", f"{X}, step by step, on a real machine",
                f"Your first {X} project in {e.minutes} minutes"]
    else:
        base = [f"{X} explained: what it is and when you need it", f"What {X} actually does",
                f"{X} in {e.minutes} minutes, with a real example"]
    fits = {"explain": {"what", "explained", "pattern", "example", "architecture", "why", "how"},
            "hands_on": {"tutorial", "example", "how", "build", "setup", "install", "step"},
            "versus": {"vs", "versus", "or", "difference", "compare"}}[e.kind]
    name_words = set(re.findall(r"[a-z0-9]+", " ".join(e.names).lower()))
    focus_words = set(re.findall(r"[a-z0-9]+", X.lower()))
    other_words = (set(re.findall(r"[a-z0-9]+", e.other.name.lower())) - focus_words - _STOP
                   if e.other else set())

    def usable(k: str) -> bool:
        words = set(re.findall(r"[a-z0-9]+", k.lower()))
        if not fits & (words - name_words):
            return False
        if e.kind == "versus":
            # The keyword has to promise this comparison, not another one.
            return bool(other_words) and other_words <= words
        # Outside a versus, a keyword comparing against something else promises the wrong video.
        return not ({"vs", "versus"} & words)
    for k in [k for k in e.keywords if usable(k)][:1]:
        kt = k[:1].upper() + k[1:]
        if kt.lower() not in (b.lower() for b in base):
            base.insert(0, (kt + ("?" if re.match(r"(what|how|why|when|which|is|can|should|does)\b",
                                                    k, re.I) and not k.endswith("?") else ""))[:100])
    return [b[:100] for b in base]


def render_sources_md(e: Episode, s: Series) -> str:
    L = [f"# Source pack: {e.id}", "",
         "Everything a line states comes from here. Paraphrase: never quote more than a sentence "
         "of a book on screen or in a line. Keys match `sources:` in episode.yaml.", ""]
    for t in [e.focus] + ([e.other] if e.other else []):
        L += [f"## {t.name}" + (f" ({t.concept_type})" if t.concept_type else ""), "",
              (t.description or "_No description in the KB._").strip(), ""]
        if t.related:
            L += ["Related in the KB: " + "; ".join(f"{r[0].lower().replace('_', ' ')} {r[1]}"
                                                   for r in t.related[:10]), ""]
    if e.prereqs:
        L += ["## Prerequisites (REQUIRES)", ""]
        L += [f"- **{p.name}**: {ks.first_sentence(p.description, 200)}" for p in e.prereqs]
        L.append("")
    if e.callbacks:
        L += ["## Already covered in this series (call back, don't re-explain)", ""]
        L += [f"- {c} — {eid}" for c, eid in e.callbacks]
        L.append("")
    if e.alternatives:
        L += ["## Alternatives (CONTRASTS_WITH)", ""]
        L += [f"- **{a.name}**: {ks.first_sentence(a.description, 200)}" for a in e.alternatives[:3]]
        L.append("")
    L += ["## Sources", ""]
    for r in e.sources:
        L += [f"### `{r.key}`: {r.cite.label}", "",
              f"`{r.cite.source_type} {r.cite.source_id}`" + (f" · {r.url}" if r.url else ""), ""]
        if r.excerpt:
            L += ["> " + r.excerpt, ""]
    if not e.sources:
        L += ["_No chapters or doc sections are linked to this topic._", ""]
    return "\n".join(L)


def _format_steps(raw: Optional[str]) -> str:
    """A procedure's steps as a numbered list. Steps are stored as a JSON list of
    ``{"n", "action", "command"?, "notes"?}``; plain text passes through."""
    if not raw or not raw.strip():
        return "_No steps recorded._"
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return raw.strip()
    if not isinstance(parsed, list):
        return raw.strip()
    out: list[str] = []
    for k, st in enumerate(parsed, 1):
        if not isinstance(st, dict):
            out.append(f"{k}. {' '.join(str(st).split())}")
            continue
        action = " ".join(str(st.get("action") or "").split())
        out.append(f"{k}. {action or '(no description)'}")
        if st.get("command"):
            out += ["", "   ```", *("   " + ln for ln in str(st["command"]).strip().splitlines()), "   ```"]
        if st.get("notes"):
            out.append(f"   _{' '.join(str(st['notes']).split())}_")
    return "\n".join(out) if out else raw.strip()


def render_demo_steps(e: Episode, keymap: dict[int, str]) -> str:
    L = [f"# Demo steps: {e.id}", "",
         "Procedures the KB links to the topic. Run them for real on screen (tubelab lesson: real "
         "screen captures, real data); put the commands under `recordings:` in episode.yaml.", ""]
    procs = list(e.procs)
    if not procs:
        L.append("_The KB has no procedures for this topic; the demo scenes need a small example "
                 "written for the episode._")
    for p in procs[:6]:
        key = keymap.get(p.procedure_id)
        L += [f"## {p.name}", ""]
        if p.source:
            L += [f"Source: {p.source.label}" + (f" (`{key}`)" if key else ""), ""]
        if p.preconditions:
            L += [f"**Before you start:** {p.preconditions.strip()}", ""]
        L += [_format_steps(p.steps), ""]
        if p.failure_modes:
            L += [f"**What goes wrong:** {p.failure_modes.strip()}", ""]
    return "\n".join(L) + "\n"


def render_diagram(e: Episode) -> str:
    def nid(n: str) -> str:
        return re.sub(r"[^A-Za-z0-9]", "_", n)[:40] or "n"
    L = ["flowchart LR"]
    for t in [e.focus] + ([e.other] if e.other else []):
        L.append(f'  {nid(t.name)}["{t.name}"]')
        edges: dict[str, list[str]] = {}
        names: dict[str, str] = {}
        for rel, name, _c in t.related:
            if name.lower() == t.name.lower():
                continue
            k = name.lower()
            if k not in edges and len(edges) >= 8:
                continue
            names.setdefault(k, name)
            label = rel.lower().replace("_", " ")
            if label not in edges.setdefault(k, []):
                edges[k].append(label)
        for k, labels in edges.items():
            name = names[k]
            L.append(f'  {nid(t.name)} -- "{" / ".join(labels)}" --> {nid(name)}["{name}"]')
    return "\n".join(L) + "\n"


def render_brief(e: Episode, s: Series) -> str:
    fmt = s.model.formats.get(e.format, {})
    band = fmt.get("target_seconds")
    outs = s.research.get("outliers", [])[:5]
    return "\n".join([
        f"# Brief: {e.id} {e.title}", "",
        "- **Promise** (one sentence the viewer gets by the end): by the end you can "
        + {"versus": f"pick between {e.names[0]} and {e.names[-1]} for your own project.",
           "hands_on": f"set up {e.focus.name} yourself and spot the usual mistake.",
           "explain": f"explain {e.focus.name} and say when it is worth using."}[e.kind],
        f"- **Who it is for**: {s.audience or 'developers and data people who have heard the name'}",
        f"- **Format** and **length band**: {e.format}"
        + (f", {band[0]}-{band[1]} s" if band else "") + f"; aim for about {e.minutes} minutes",
        f"- **Why now / why us**: grounded in {len(e.sources)} source(s) from Mark's library "
        "(see sources.md); show it running for real",
        "- **Outliers it is modelled on**: "
        + ("; ".join(f"[{o['title']}]({o['url']}) {o['views']:,} views"
                     + (f", {o['breakout']:.1f}x its channel" if o.get("breakout") else "")
                     for o in outs) if outs else "TODO (run the vidIQ step of /kb-video-series)"),
        "- **Evidence to gather**: the demo steps in demo-steps.md, run on this Mac; "
        "every number from a run or a source",
        "- **Title ideas**: " + " / ".join(e.titles[:3]) + f"; **thumbnail idea**: {e.thumbnail}",
        "- **Hook** (first 15 seconds): see the cold_open scene",
        "- **Keywords to say early**: " + (", ".join(e.keywords) or "none researched"),
        "- **Risk**: too abstract without a real run on screen; check retention at the first demo.",
        "",
    ])


def render_write_prompt(e: Episode, s: Series, pkg_hint: str) -> str:
    ch = s.channel
    hosts = s.hosts if e.profile != "solo" else s.hosts[:1]
    persona = "\n".join(
        f"- **{h}** ({ch['hosts'].get(h, {}).get('name', h)}, {ch['hosts'].get(h, {}).get('role', '')}): "
        f"{' '.join(str(ch['hosts'].get(h, {}).get('persona', '')).split())} "
        f"Owns: {', '.join(ch['hosts'].get(h, {}).get('owns', []))}. "
        f"Avoid: {', '.join(ch['hosts'].get(h, {}).get('avoid', []))}."
        for h in hosts)
    lessons = s.model.lessons.get(s.channel_id) or []
    carried = ""
    if not lessons and s.model.lessons:
        other = next(iter(s.model.lessons.values()))
        lessons = [les for les in other if not (les.get("check") or {}).get("who")
                   and not re.search(r"\b(brian|grace)\b", les.get("rule", ""), re.I)]
        carried = " (carried over from the other channel; they apply to every channel)"
    lesson_md = "\n".join(f"- {les['id']}: {les['rule']}" for les in lessons) or "- (none yet)"
    words = int(e.minutes * 60 * tl.WORDS_PER_S)
    roles = {"duo": f"{hosts[0]} explains, {hosts[-1]} asks the viewer's questions and pushes for "
                    "the practical point. Both have opinions; banter is welcome.",
             "debate": f"{hosts[0]} argues for {e.names[0]}, {hosts[-1]} for {e.names[-1]}, in "
                       "good faith; they agree on the verdict at the end.",
             "solo": f"{hosts[0]} alone, talking to the viewer.",
             "walkthrough": f"{hosts[0]} drives the keyboard, {hosts[-1]} follows along as the "
                            "viewer would, asking what each step does."}[e.profile]
    calls = "\n".join(f"- {c} was explained in {eid}: one line of callback at most" for c, eid in e.callbacks)
    return f"""# Write the script: {e.id} — {e.title}

You are writing the spoken lines of a tubelab episode. tubelab will validate it,
record a voice take per line and render it, so the YAML structure matters.

## Files

- Edit in place: `episodes/{e.id}/episode.yaml` (in the package `{pkg_hint}`).
- Read first: `episodes/{e.id}/sources.md` (the source pack), `demo-steps.md`,
  `brief.md`, and `series-plan.md` for where this episode sits.

## What to change

Replace every `say: "TODO <role>: <beat>"` with the line itself. The beat says what
the line must do. You may add or drop lines inside a scene, swap who speaks, and add
`view:` (wide, talk, solo, close, front, keys). The check refuses a view on the wrong set:

- `solo`: whiteboard only.
- `close`: whiteboard, desk or room (not screen).
- `over` and `screen`: only once the scene's visual is a browser, terminal, code or agent.

Leave `pose:` out unless the channel lists it. Keep each scene's `type`, `variant`, `set`, `part` and
`visual`; keep `parts:` and the `sources:` keys. Fill `novelty_note` (replace its
TODO) and improve `packaging.titles` (up to 3, under 100 characters, no episode
numbers) and `packaging.thumbnail`.

## Hosts

{persona}

Roles in this episode ({e.profile}): {roles}

## Grounding

- Every factual claim comes from sources.md. If the pack doesn't support a claim,
  leave it out rather than invent it.
- Any line with a number carries `source: <key>` from `sources:`. That includes
  number words ("six months later", "half", "two services"): reword everyday
  figures ("long after it ships", "a couple of services") or source them.
- Paraphrase; never put more than one sentence of a book in a line.
- Keep the source key on a line when its claim comes from that source.

## Continuity

{calls or '- Nothing earlier in the series covers this: explain from scratch.'}

## Length and rules

- About {words} words of speech (~{e.minutes} min at {tl.WORDS_PER_S} words/s). The cold
  open is under 40 words. Lines under 35 words; most well under.
- tubelab style rules: cold open within 15 s; at most 4 on-screen text items a
  scene; numbers carry a source; both hosts speak and neither has over 70% of
  the words; no hype words (game-changer, insane, mind-blowing, revolutionary,
  unleash); something new in `novelty_note`.
- No filler reactions ("Great question!", "Exactly!", "Interesting."): every line
  adds something. Don't open lines the same way over and over (watch "So..."
  say-backs), and give the co-host challenges and points of their own, not only
  questions.
- Demo scenes: write what the viewer will see, then add a `recordings:` entry per
  demo (`name: {{command: "...", show: "..."}}`, as in demo-steps.md) for the
  commands that produce it. The lines are checked against the real recording
  before rendering.

Mark's lessons from earlier cuts{carried}:
{lesson_md}

## Keywords (vidIQ research)

{(', '.join(e.keywords) + ': say the first one naturally in the first 30 seconds; never stuff.') if e.keywords else 'None researched.'}

If the vidIQ connector is available, call `vidiq_before_scripts_outlines_and_edits`
(free) with this brief and a two-host conversation format, and follow its guidance
where it doesn't conflict with the rules above.

## Finish

Run the `check_video_series` tool on the package and fix every error. Report the
estimated length and any warnings you chose to keep, with a reason.
"""


REVIEW_PROMPT = """# Review a generated episode script

Grade `episodes/<id>/episode.yaml` against `episodes/<id>/sources.md` and write
`episodes/<id>/review.md`. Be a tough editor; the dialogue is AI-written and the
known failure is templated, interchangeable lines.

Grade each A-F with one sentence of evidence (quote the line key, e.g. 04-2):

1. **Hook**: would the first 15 seconds stop a scroll?
2. **Clarity**: one idea per scene; the diagram/demo carries the explanation.
3. **Two voices**: could you tell who speaks with the names hidden? Any filler,
   repeated openers or lines that just agree?
4. **Grounding**: every claim traceable to the source pack; numbers sourced;
   no long quotes.
5. **Continuity**: no re-explaining what an earlier episode covered.
6. **Length**: inside the format's band (`check_video_series` reports it).

End with the three changes that would most improve the episode. Don't edit the
script yourself.
"""


def render_readme(s: Series) -> str:
    rows = "\n".join(f"| {e.id} | {e.title} | {e.format} | {e.profile} | {len(e.sources)} |"
                     for e in s.episodes)
    return f"""# {s.name}

YouTube {'series' if len(s.episodes) > 1 else 'episode'} on **{s.topic}**, scripted from
Mark's library (myPub) for tubelab to record and render. Hosts:
{', '.join(s.hosts)}; channel `{s.channel_id}`{' (proposed here, not in tubelab yet)' if s.channel_is_new else ''}.

| Episode | Working title | Format | Profile | Sources |
|---|---|---|---|---:|
{rows}

## Next steps

1. **Write**: one Claude subagent per episode with `_prompts/write-<id>.md`
   (the `/kb-video-series` command does this). Lines start as TODO beats.
2. **Check**: `check_video_series` runs tubelab's rules plus myPub's checks
   (templated lines, filler, unresolved sources, length) and writes
   `publish.draft.md` per episode.
3. **Review** (optional): a subagent with `_prompts/review-episode.md` grades
   each script A-F.
4. **Hand off**: `handoff_video_series` copies episodes and briefs into tubelab;
   then `tl ep validate <id>` and `/tubelab:produce <id>`.

Scenes have `visual: {{kind: planned}}` with what each should show; tubelab's
validator lists them until the real visuals (captures, code, diagrams) are in.
"""


# ---------------------------------------------------------------------------
# Generator components
# ---------------------------------------------------------------------------


class SeriesDecomposer:
    def decompose(self, conn: duckdb.DuckDBPyConnection, resolver: Any, query: str,
                  **kw: Any) -> Series:
        topic = " ".join(query.split())
        hosts = [h.strip().lower() for h in (kw.get("hosts") or DEFAULT_HOSTS) if h and h.strip()]
        hosts = list(dict.fromkeys(hosts)) or list(DEFAULT_HOSTS)
        model = tl.load_model(kw.get("tubelab_home"))
        notes = [f"tubelab model from {model.home}" if model.found
                 else "tubelab repo not found: used the built-in copy of its model"]
        channel_id = kw.get("channel") or DEFAULT_CHANNEL
        channel, is_new, ch_notes = resolve_channel(model, channel_id, hosts)
        notes += ch_notes
        n = max(1, min(int(kw.get("episodes") or 1), 12))
        eps, profile, plan_notes = plan_series(conn, resolver, topic, episodes=n,
                                               profile_hint=kw.get("profile"),
                                               topics=kw.get("topics") or [], hosts=hosts)
        notes += plan_notes
        if profile != "solo" and len(hosts) < 2:
            profile = "solo"
        research = normalize_research(kw.get("research")) if kw.get("research") else {}
        name = kw.get("series_title") or (f"{eps[0].focus.name}" + (" series" if len(eps) > 1 else "")
                                          if eps else topic)
        s = Series(topic=topic, name=name, profile=profile, hosts=hosts, channel_id=channel_id,
                   channel=channel, channel_is_new=is_new, model=model, episodes=eps,
                   research=research, audience=kw.get("audience"), notes=notes)
        _assign_procedures(eps)
        formats_ok = set((channel.get("channel") or {}).get("formats") or model.formats)
        first = int(kw.get("first_number") or tl.next_episode_number(model))
        covered: dict[str, str] = {}
        for k, e in enumerate(eps):
            e.format = KIND_FORMAT[e.kind]
            if e.format not in formats_ok:
                notes.append(f"channel {channel_id} does not run {e.format}; using how_it_works")
                e.format = "how_it_works" if e.kind != "versus" else e.format
            e.profile = ("solo" if profile == "solo" else
                         "debate" if e.kind == "versus" and profile in ("debate", "duo") else
                         "walkthrough" if e.kind == "hands_on" else
                         "duo" if profile in ("debate", "walkthrough") else profile)
            e.minutes = int(kw.get("target_minutes") or DEFAULT_MINUTES[e.format])
            e.id = f"ep{first + k:03d}-{slug('-vs-'.join(e.names) if e.kind == 'versus' else ('setup-' if e.kind == 'hands_on' else '') + e.focus.name)}"
            e.keywords = keywords_for(research, e.names)
            e.titles = _titles(e)
            e.title = e.titles[0]
            e.thumbnail = {"versus": f"{e.names[0]} and {e.names[-1]} logos facing off, one host on each side",
                           "hands_on": f"A real terminal with {e.focus.name} running, host pointing at the one line that matters",
                           "explain": f"A hand-drawn diagram of {e.focus.name}, one host circling the key box"}[e.kind]
            e.callbacks = [(c, covered[c.lower()]) for c in
                           e.names + [p.name for p in e.prereqs] + [r[1] for r in e.focus.related]
                           if c.lower() in covered]
            e.callbacks = list(dict.fromkeys(e.callbacks))
            e.covers = e.names
            for c in e.covers:
                covered.setdefault(c.lower(), e.id)
        return s


def _assign_procedures(eps: Sequence[Episode]) -> None:
    """Share a concept's procedures out so episodes don't repeat the same demos.

    A hands-on episode gets the first three (the setup path). An explainer on the same
    concept gets the next two, or none when the hands-on episode used them all (its demo
    scene then asks for a small example of its own). A versus gets one procedure per side
    that no other episode uses, for its on-screen round."""
    used: set[int] = set()
    for e in sorted(eps, key=lambda e: {"hands_on": 0, "explain": 1, "versus": 2}[e.kind]):
        if e.kind == "hands_on":
            e.procs = list(e.focus.procedures[:3])
        elif e.kind == "explain":
            e.procs = [p for p in e.focus.procedures if p.procedure_id not in used][:2]
        else:
            # Only a procedure that names one of the sides belongs in a head-to-head.
            e.procs = [q for t in (e.focus, e.other) if t
                       for q in [p for p in t.procedures if p.procedure_id not in used
                                 and t.name.lower() in p.name.lower()][:1]]
        used.update(p.procedure_id for p in e.procs)


def _gather_sources(conn: duckdb.DuckDBPyConnection, e: Episode,
                    used: Optional[set[tuple[str, int]]] = None,
                    keys: Optional[dict[tuple[str, int], str]] = None,
                    ) -> tuple[dict[str, Optional[str]], dict[int, str]]:
    """Source refs for the episode, and which key backs which beat. Returns (beat -> key,
    procedure_id -> key). Sources an earlier episode already used go to the back of the
    queue, so each episode reads from its own material where the KB has enough; the
    hands-on episode leads with the sources behind its procedures."""
    used = used if used is not None else set()
    keys = keys if keys is not None else {}         # series-wide: one key per source
    taken: set[str] = set(keys.values())
    by_cite: dict[tuple[str, int], SourceRef] = {}

    def add(c: Optional[ks.Citation], terms: Sequence[str]) -> Optional[str]:
        if c is None:
            return None
        k = (c.source_type, c.source_id)
        if k not in by_cite:
            if len(by_cite) >= MAX_SOURCES + 3:
                return None
            content, url = _source_text(conn, c)
            ex = _excerpt(content, terms)
            sig = re.sub(r"\W+", " ", ex.lower()).strip()[:160]
            twin = next((r for r in by_cite.values() if sig and
                         re.sub(r"\W+", " ", r.excerpt.lower()).strip()[:160] == sig), None)
            if twin is not None:
                return twin.key          # the same text in another edition or chapter
            if k not in keys:
                keys[k] = _key(c.label, taken)
            by_cite[k] = SourceRef(keys[k], c, url, ex)
        return by_cite[k].key

    def fresh_first(cites: Sequence[ks.Citation]) -> list[ks.Citation]:
        return sorted(cites, key=lambda c: (c.source_type, c.source_id) in used)

    beat: dict[str, Optional[str]] = {}
    terms = e.names
    pkeys: dict[int, str] = {}
    if e.kind == "hands_on":
        for p in e.procs:
            if p.source and (key := add(p.source, terms + [p.name])):
                pkeys[p.procedure_id] = key
    # A versus splits its sources between the sides instead of re-reading the explainer's.
    n_focus = 3 if e.kind == "versus" else MAX_SOURCES
    focus_srcs = [k for k in (add(c, terms) for c in fresh_first(e.focus.sources)[:n_focus]) if k]
    beat["core"] = focus_srcs[0] if focus_srcs else None
    beat["why"] = focus_srcs[1] if len(focus_srcs) > 1 else beat["core"]
    if e.other:
        other = [k for k in (add(c, [e.other.name, e.focus.name]) for c in fresh_first(e.other.sources)[:4]) if k]
        beat["other"] = other[0] if other else None
    if e.alternatives:
        alt = e.alternatives[0]
        cite = gc._first_source(conn, alt.concept_id)
        beat["alt"] = add(cite, [alt.name, e.focus.name])
    for k, p in enumerate(e.procs):
        key = pkeys.get(p.procedure_id) or (add(p.source, terms + [p.name]) if p.source else None)
        beat[f"proc{k}"] = key or beat["core"]
        if key:
            pkeys[p.procedure_id] = key
    e.sources = list(by_cite.values())
    used.update(by_cite)
    return beat, pkeys


class SeriesPlanner:
    def plan(self, conn: duckdb.DuckDBPyConnection, s: Series, *,
             package_name: Optional[str] = None, **_: Any) -> GenPlan:
        pkg = package_name or ("video-" + slug(s.name, 40))
        sets = s.channel.get("sets") or tl.FALLBACK_SETS
        plan = GenPlan(generator_type=GENERATOR_TYPE, package_name=pkg,
                       domain=", ".join(dict.fromkeys(n for e in s.episodes for n in e.names)) or s.topic,
                       source_query=s.topic, target_audience=s.audience, notes=list(s.notes))
        files: list[tuple[str, str, str, str]] = []
        problems: dict[str, list[dict[str, str]]] = {}
        earlier: list[dict] = []
        used_sources: set[tuple[str, int]] = set()
        source_keys: dict[tuple[str, int], str] = {}
        for i, e in enumerate(s.episodes):
            beat, pkeys = _gather_sources(conn, e, used_sources, source_keys)
            nxt = s.episodes[i + 1].title if i + 1 < len(s.episodes) else None
            build_scenes(e, s.model, sets, i, beat, nxt)
            ep = episode_yaml(e, s)
            probs = [p for p in tl.check_episode(ep, s.model, channel=s.channel, folder_name=e.id,
                                                 solo=e.profile == "solo", earlier=earlier)
                     if p.rule not in ("todo", "planned", "S1", "S3", "S4", "length", "templated")]
            problems[e.id] = [p.as_dict() for p in probs]
            earlier.append(ep)
            d = f"episodes/{e.id}"
            files += [
                (f"{d}/episode.yaml", "# Written by myPub /kb-video-series. Lines are TODO beats for the writer.\n"
                 + yaml.safe_dump(ep, sort_keys=False, allow_unicode=True, width=110), "episode", e.id),
                (f"{d}/sources.md", render_sources_md(e, s), "source_pack", e.id),
                (f"{d}/demo-steps.md", render_demo_steps(e, pkeys), "demo", e.id),
                (f"{d}/diagram.mmd", render_diagram(e), "diagram", e.id),
                (f"{d}/brief.md", render_brief(e, s), "brief", e.id),
                (f"_prompts/write-{e.id}.md", render_write_prompt(e, s, pkg), "subagent_prompt", e.id),
            ]
            plan.units.append(GenUnit(
                unit_type="video_episode", name=e.id, ordinal=i + 1, logical_key=e.id,
                content_markdown=e.title,
                metadata={"kind": e.kind, "format": e.format, "profile": e.profile,
                          "focus": e.names, "keywords": e.keywords},
                sources=[(r.cite.source_type, r.cite.source_id, 1.0, 1.0, None) for r in e.sources]
                + [("concept", e.focus.concept_id, 1.0, 1.0, None)]
                + [("procedure", p.procedure_id, 1.0, 1.0, None) for p in e.procs]))
        manifest = {
            "series": s.name, "topic": s.topic, "profile": s.profile, "hosts": s.hosts,
            "channel": s.channel_id, "channel_is_new": s.channel_is_new,
            "tubelab_home": str(s.model.home) if s.model.home else None,
            "created": date.today().isoformat(), "audience": s.audience,
            "episodes": [{"id": e.id, "title": e.title, "kind": e.kind, "format": e.format,
                          "profile": e.profile, "focus": e.names, "covers": e.covers,
                          "callbacks": [{"concept": c, "episode": eid} for c, eid in e.callbacks],
                          "keywords": e.keywords, "minutes": e.minutes, "status": "skeleton"}
                         for e in s.episodes],
        }
        files.append(("series.yaml", yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True,
                                                     width=110), "manifest", ""))
        plan_md = [f"# Series plan: {s.name}", "", f"Request: {s.topic}", "",
                   f"Profile: **{s.profile}**; hosts {', '.join(s.hosts)}; channel `{s.channel_id}`.", ""]
        for e in s.episodes:
            plan_md += [f"## {e.id}: {e.title}", "",
                        f"- {e.kind} ({e.format}, {e.profile}, ~{e.minutes} min) on "
                        + " vs ".join(f"**{n}**" for n in e.names),
                        f"- Parts: {' / '.join(e.parts)}",
                        f"- Sources: {len(e.sources)}; demos from procedures: "
                        + (", ".join(p.name for p in e.procs) or "none"),
                        "- Calls back to: " + (", ".join(f"{c} ({eid})" for c, eid in e.callbacks) or "nothing"),
                        ""]
        plan_md += ["## Notes", ""] + [f"- {n}" for n in s.notes] + [""]
        files.append(("series-plan.md", "\n".join(plan_md), "plan", ""))
        files.append(("README.md", render_readme(s), "readme", ""))
        files.append(("_prompts/review-episode.md", REVIEW_PROMPT, "subagent_prompt", ""))
        if s.channel_is_new:
            files.append((f"tubelab/channels/{s.channel_id}.yaml",
                          "# Proposed by myPub /kb-video-series: review the personas, then copy to\n"
                          "# tubelab content/channels/ (handoff_video_series does it if missing).\n"
                          + yaml.safe_dump(s.channel, sort_keys=False, allow_unicode=True, width=110),
                          "channel", ""))
        if s.research:
            files.append(("research/vidiq.json", json.dumps(s.research, indent=2), "research", ""))
            r = s.research
            files.append(("research/research.md", "\n".join(
                ["# vidIQ research", "", f"Query: {r.get('query') or s.topic}; taken {r.get('taken_at') or 'n/a'}", "",
                 "## Keywords", ""]
                + [f"- {k['keyword']}: volume {k.get('volume', 0):.0f}, competition {k.get('competition', 0):.0f}, "
                   f"overall {k.get('overall', 0):.0f}" for k in r.get("keywords", [])[:20]]
                + ["", "## Questions people search", ""] + [f"- {q}" for q in r.get("questions", [])[:15]]
                + ["", "## Outliers", ""]
                + [f"- [{o['title']}]({o['url']}) — {o['views']:,} views, {o.get('channel') or ''}"
                   + (f", {o['breakout']:.1f}x" if o.get("breakout") else "") for o in r.get("outliers", [])[:15]]
                + [""]), "research", ""))
        cites = {(r.cite.source_type, r.cite.source_id): r.cite for e in s.episodes for r in e.sources}
        files.append(("_provenance.md", "\n".join(
            [f"# Provenance: {pkg}", "", f"Request: {s.topic}", ""]
            + [f"- {e.id}: " + ", ".join(f"{n} (`concept:{t.concept_id}`)" for n, t in
                                         zip(e.names, [e.focus] + ([e.other] if e.other else [])))
               for e in s.episodes]
            + ["", "Notes:"] + [f"- {n}" for n in s.notes] + [""])
            + "\n" + ks.render_citations(list(cites.values()), "Knowledge-base sources"), "provenance", ""))
        val = ["# Structure check (generation time)", "",
               "Lines are TODO beats until the writer fills them; `check_video_series` checks the "
               "finished scripts.", ""]
        for eid, ps in problems.items():
            val += [f"## {eid}", ""] + ([f"- {p['severity']} {p['rule']}: {p['message']}" for p in ps]
                                        or ["- structure follows the format and the channel"]) + [""]
        files.append(("_validation.md", "\n".join(val), "validation", ""))
        for path, content, purpose, unit in files:
            plan.files.append(GenFile(filename=path, content=content, purpose=purpose,
                                      unit_logical_key=unit))
        plan.package_metadata = {
            "series": s.name, "profile": s.profile, "hosts": s.hosts, "channel": s.channel_id,
            "channel_is_new": s.channel_is_new, "tubelab_found": s.model.found,
            "episodes": [{"id": e.id, "title": e.title, "format": e.format, "kind": e.kind,
                          "profile": e.profile, "sources": len(e.sources)} for e in s.episodes],
            "structure_problems": problems, "research": bool(s.research),
        }
        return plan


class SeriesValidator:
    def validate(self, conn: duckdb.DuckDBPyConnection, plan: GenPlan) -> list[ValidationIssue]:
        meta = plan.package_metadata
        out: list[ValidationIssue] = []
        if not meta.get("episodes"):
            out.append(ValidationIssue("", "error", "no episode: the topic did not resolve in the KB "
                                                    "(try /kb-discover or --topics)"))
            return out
        for eid, ps in (meta.get("structure_problems") or {}).items():
            for p in ps:
                sev = "error" if p["rule"] in ("schema", "catalog", "S8", "format", "part") else "warning"
                out.append(ValidationIssue(eid, sev, f"{p['rule']}: {p['message']}"))
        for e in meta["episodes"]:
            if e["sources"] == 0:
                out.append(ValidationIssue(e["id"], "warning", "no chapters or doc sections linked"))
        return out


def make_video_series_generator() -> Generator:
    return Generator(generator_type=GENERATOR_TYPE, decomposer=SeriesDecomposer(),
                     planner=SeriesPlanner(), ranking_mode="generation",
                     validator=SeriesValidator(), materializer=ks.TreeMaterializer())


# ---------------------------------------------------------------------------
# After writing: check, publish drafts, handoff
# ---------------------------------------------------------------------------


def _load_package(package_dir: Path) -> tuple[dict, list[tuple[Path, dict]]]:
    manifest = yaml.safe_load((package_dir / "series.yaml").read_text())
    eps = []
    for e in manifest.get("episodes", []):
        p = package_dir / "episodes" / e["id"] / "episode.yaml"
        if p.exists():
            eps.append((p, yaml.safe_load(p.read_text())))
    return manifest, eps


def _channel_for(manifest: dict, model: tl.TubelabModel, package_dir: Path) -> Optional[dict]:
    ch = model.channels.get(manifest["channel"])
    if ch is None:
        p = package_dir / "tubelab" / "channels" / f"{manifest['channel']}.yaml"
        ch = yaml.safe_load(p.read_text()) if p.exists() else None
    return ch


def check_series(package_dir: str, *, conn: Optional[duckdb.DuckDBPyConnection] = None,
                 tubelab_home: Optional[str] = None) -> dict[str, Any]:
    """Check every episode of a package; write ``_check.md`` and a publish draft per episode."""
    root = Path(package_dir).expanduser().resolve()
    manifest, eps = _load_package(root)
    model = tl.load_model(tubelab_home or manifest.get("tubelab_home"))
    channel = _channel_for(manifest, model, root)
    research = {}
    if (root / "research" / "vidiq.json").exists():
        research = json.loads((root / "research" / "vidiq.json").read_text())

    def exists(kind: str, sid: int) -> bool:
        table = "chapter" if kind == "chapter" else "doc_section"
        col = "chapter_id" if kind == "chapter" else "doc_section_id"
        return conn.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", [sid]).fetchone() is not None

    by_id = {e["id"]: e for e in manifest.get("episodes", [])}
    report: dict[str, Any] = {"package": str(root), "tubelab_found": model.found, "episodes": []}
    md = [f"# Script check: {manifest.get('series')}", "",
          f"tubelab model: {model.home or 'built-in copy (tubelab repo not found)'}", ""]
    earlier: list[dict] = []
    for path, ep in eps:
        meta = by_id.get(ep.get("id"), {})
        probs = tl.check_episode(ep, model, channel=channel, folder_name=path.parent.name,
                                 solo=meta.get("profile") == "solo", earlier=earlier,
                                 source_exists=exists if conn is not None else None)
        earlier.append(ep)
        todo = sum(1 for p in probs if p.rule == "todo")
        errors = [p for p in probs if p.severity == "error"]
        status = "skeleton" if todo else ("written" if errors else "checked")
        meta["status"] = status
        (path.parent / "publish.draft.md").write_text(
            tl.publish_draft(ep, keywords=meta.get("keywords") or [k["keyword"] for k in
                                                                    research.get("keywords", [])[:5]]))
        secs = tl.est_seconds(ep)
        report["episodes"].append({
            "id": ep.get("id"), "status": status, "todo_lines": todo, "seconds": round(secs),
            "errors": len(errors), "warnings": sum(1 for p in probs if p.severity == "warning"),
            "problems": [p.as_dict() for p in probs if p.severity != "info"],
            "planned_visuals": sum(1 for p in probs if p.rule == "planned"),
            "chapters": tl.chapters(ep)})
        md += [f"## {ep.get('id')}: {status}", "",
               f"About {secs / 60:.1f} min of speech; {todo} TODO line(s); "
               f"{sum(1 for p in probs if p.rule == 'planned')} scene(s) still need visuals.", ""]
        md += [f"- {p.severity} {p.rule}: {p.message}" for p in probs
               if p.severity != "info" and p.rule != "todo"] or ["- no problems"]
        md.append("")
    (root / "_check.md").write_text("\n".join(md))
    (root / "series.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True, width=110))
    report["ready_for_handoff"] = [e["id"] for e in report["episodes"] if e["status"] == "checked"]
    return report


def handoff_series(package_dir: str, *, tubelab_home: Optional[str] = None,
                   episodes: Optional[Sequence[str]] = None, overwrite: bool = False,
                   force: bool = False, conn: Optional[duckdb.DuckDBPyConnection] = None) -> dict[str, Any]:
    root = Path(package_dir).expanduser().resolve()
    home = tl.tubelab_home(tubelab_home)
    if home is None:
        return {"error": "tubelab repo not found: pass tubelab_home or set $TUBELAB_HOME"}
    rep = check_series(str(root), conn=conn, tubelab_home=str(home))
    ready = set(rep["ready_for_handoff"])
    wanted = list(episodes or [e["id"] for e in rep["episodes"]])
    blocked = [e for e in wanted if e not in ready and not force]
    go = [e for e in wanted if e not in blocked]
    out = tl.handoff(root, go, home, overwrite=overwrite)
    out.update({"tubelab_home": str(home), "handed_off": go,
                "blocked": {e: next((x["status"] for x in rep["episodes"] if x["id"] == e), "missing")
                            for e in blocked}})
    return out
