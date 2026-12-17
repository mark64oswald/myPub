"""
tubelab_link.py — what myPub knows about tubelab, Mark's video workshop (2026-12).

tubelab turns one ``episode.yaml`` per episode into a rendered video: the file
is the script, the storyboard and the render input at once. ``/kb-video-series``
writes those files, so this module is the contract between the two projects:

* ``load_model`` reads tubelab's shared model (formats, scene types, style
  rules, camera views, the episode JSON Schema), its channels, lessons and the
  photoreal avatar registry from the tubelab repo when it is on this machine
  (``$TUBELAB_HOME`` or ``~/Developer/projects/tubelab``). Without it, a small
  built-in copy of the structural model is used, and the checks that need
  tubelab's own files say so.
* ``check_episode`` runs tubelab's own validation rules (schema, catalog,
  skeleton, S1-S10 that can be checked on text, lessons) plus the checks myPub
  adds for generated dialogue: TODO lines left, templated or filler lines,
  length against the format's band, and myPub sources that don't resolve.
* ``chapters`` and ``publish_draft`` estimate YouTube chapters and a
  description from the script (tubelab's publish skill redoes them from the
  real render).
* ``handoff`` copies a checked episode into the tubelab repo, never
  overwriting unless asked.

tubelab stays the owner of its format: nothing here edits tubelab's model.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

import yaml

WORDS_PER_S = 2.7                     # tubelab's own estimate (episode.py)
DEFAULT_HOME = Path("~/Developer/projects/tubelab")

NUMBER = re.compile(
    r"\d|\b(two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety|hundred|thousand|million|billion|half|tenth|percent)\b", re.IGNORECASE)
HYPE = re.compile(r"game.?changer|insane|mind.?blowing|revolutionary|unleash", re.IGNORECASE)
# Reactions that carry nothing: the known weakness of templated dialogue.
FILLER = re.compile(
    r"^\s*(great question|good question|exactly|absolutely|interesting|totally|right|wow|"
    r"that'?s (so )?(cool|interesting|amazing|great)|makes sense|i see|oh,? (nice|cool|wow))"
    r"[.!?,]*\s*$", re.IGNORECASE)
TODO = re.compile(r"^\s*TODO\b")
SCREENS = ("browser", "terminal", "code", "agent", "commands")   # visuals that fit on a monitor (views.py)

# The structural part of tubelab's model, used only when the tubelab repo is not on
# this machine. It mirrors content/model/ as of Dec 2026; the repo always wins.
FALLBACK_FORMATS: dict[str, Any] = {
    "versus": {"version": 1, "skeleton": ["cold_open", "hook_promise", "versus_round+", "explainer",
                                          "fairness_check?", "verdict", "end_card"],
               "target_seconds": [60, 600]},
    "how_it_works": {"version": 1, "skeleton": ["cold_open", "hook_promise", "explainer|demo+",
                                                "fairness_check?", "verdict", "end_card"],
                     "target_seconds": [60, 600]},
    "setup_guide": {"version": 1, "skeleton": ["cold_open", "hook_promise", "explainer|demo+",
                                               "fairness_check?", "demo?", "verdict", "end_card"],
                    "target_seconds": [420, 960]},
}
FALLBACK_SCENE_TYPES: dict[str, Any] = {
    "cold_open": {"purpose": "Stop the scroll. Show the surprising thing in the first seconds.",
                  "variants": {"result_first": "", "question": "", "argument": ""}},
    "hook_promise": {"purpose": "Say what the viewer will be able to do or decide by the end.",
                     "variants": {"stakes": "", "roadmap": ""}},
    "versus_round": {"purpose": "One measured comparison, one winner.",
                     "variants": {"race": "", "prediction": "", "live": ""}},
    "explainer": {"purpose": "Why the result happened, as a picture.",
                  "variants": {"diagram": "", "analogy": ""}},
    "demo": {"purpose": "The real thing running, on a real machine.",
             "variants": {"live": "", "code": "", "catch": "", "fix": "", "rebuild": ""}},
    "fairness_check": {"purpose": "The strongest objection, tested or answered.",
                       "variants": {"steelman": ""}},
    "verdict": {"purpose": "A usable rule, not a score.", "variants": {"rule_of_thumb": ""}},
    "end_card": {"purpose": "One ask or one next step.", "variants": {"question": ""}},
}
FALLBACK_SETS = {
    "whiteboard": {"art": "content/sets/whiteboard.png", "for": "drawing an idea or a result"},
    "desk": {"art": "content/sets/desk.png", "for": "trying something, with the output on the wall monitor"},
    "room": {"art": "content/sets/room.png", "for": "standing and talking"},
    "screen": {"art": None, "for": "a terminal, a real page in a browser, or the code that ran"},
}
FALLBACK_RULES = {
    "S1": {"severity": "error"}, "S2": {"severity": "error"}, "S3": {"severity": "error"},
    "S4": {"severity": "error"}, "S5": {"severity": "warning"}, "S6": {"severity": "warning"},
    "S7": {"severity": "warning"}, "S8": {"severity": "error"}, "S9": {"severity": "warning"},
    "S10": {"severity": "warning"},
}


@dataclass
class TubelabModel:
    home: Optional[Path]
    formats: dict[str, Any]
    scene_types: dict[str, Any]
    rules: dict[str, Any]
    views: dict[str, Any]
    schema: Optional[dict[str, Any]]
    channels: dict[str, Any] = field(default_factory=dict)
    lessons: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    avatars: dict[str, Any] = field(default_factory=dict)
    episode_ids: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return self.home is not None


def _yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text()) if path.exists() else None
    except (OSError, yaml.YAMLError):
        return None


def tubelab_home(home: Optional[str] = None) -> Optional[Path]:
    """The tubelab repo: the argument, ``$TUBELAB_HOME``, or ~/Developer/projects/tubelab,
    when it holds tubelab's model (content/model/formats.yaml)."""
    for cand in (home, os.environ.get("TUBELAB_HOME"), str(DEFAULT_HOME)):
        if not cand:
            continue
        p = Path(cand).expanduser()
        if (p / "content" / "model" / "formats.yaml").exists():
            return p.resolve()
    return None


def load_model(home: Optional[str] = None) -> TubelabModel:
    root = tubelab_home(home)
    if root is None:
        return TubelabModel(home=None, formats=dict(FALLBACK_FORMATS),
                            scene_types=dict(FALLBACK_SCENE_TYPES), rules=dict(FALLBACK_RULES),
                            views={}, schema=None)
    model = root / "content" / "model"
    schema = None
    try:
        schema = json.loads((model / "episode.schema.json").read_text())
    except (OSError, ValueError):
        pass
    channels, lessons = {}, {}
    for p in sorted((root / "content" / "channels").glob("*.yaml")):
        if p.name.endswith(".lessons.yaml"):
            lessons[p.name[: -len(".lessons.yaml")]] = (_yaml(p) or {}).get("lessons", []) or []
        else:
            data = _yaml(p)
            if isinstance(data, dict) and "hosts" in data:
                channels[p.stem] = data
    avatars = (_yaml(root / "content" / "cast" / "avatars" / "avatars.yaml") or {}).get("avatars", {}) or {}
    eps = root / "content" / "episodes"
    ids = sorted(d.name for d in eps.iterdir() if d.is_dir()) if eps.exists() else []
    return TubelabModel(
        home=root,
        formats=_yaml(model / "formats.yaml") or dict(FALLBACK_FORMATS),
        scene_types=_yaml(model / "scene-types.yaml") or dict(FALLBACK_SCENE_TYPES),
        rules=_yaml(model / "style-rules.yaml") or dict(FALLBACK_RULES),
        views=_yaml(model / "views.yaml") or {},
        schema=schema, channels=channels, lessons=lessons, avatars=avatars, episode_ids=ids)


def next_episode_number(model: TubelabModel, taken: Sequence[str] = ()) -> int:
    nums = [int(m.group(1)) for i in [*model.episode_ids, *taken]
            if (m := re.match(r"ep(\d{3})", i))]
    return max(nums) + 1 if nums else 1


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def all_lines(ep: dict) -> list[dict]:
    return [ln for sc in ep.get("scenes", []) for ln in sc.get("lines", [])]


def shingles(ep: dict, n: int = 5) -> set[tuple]:
    w = words(" ".join(ln.get("say", "") for ln in all_lines(ep) if not TODO.match(ln.get("say", ""))))
    return {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}


def skeleton_regex(skel: Sequence[str]) -> str:
    """'versus_round+' -> one or more, 'fairness_check?' -> optional, 'explainer|demo+' -> any mix."""
    def part(s: str) -> str:
        names = "|".join(re.escape(n) for n in s.rstrip("+?").split("|"))
        return f"(?:(?:{names}) ){s[-1] if s[-1] in '+?' else ''}"
    return "".join(part(s) for s in skel)


def est_seconds(ep: dict) -> float:
    return sum(len(words(ln.get("say", ""))) for ln in all_lines(ep)) / WORDS_PER_S


@dataclass
class Problem:
    severity: str          # error | warning | info
    rule: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"severity": self.severity, "rule": self.rule, "message": self.message}


def check_episode(ep: dict, model: TubelabModel, *, channel: Optional[dict] = None,
                  folder_name: Optional[str] = None, solo: bool = False,
                  earlier: Sequence[dict] = (), source_exists: Any = None) -> list[Problem]:
    """tubelab's validation rules that can be checked on the text, plus myPub's own.

    ``channel``: the channel dict (tubelab's, or the package's proposed one).
    ``solo``: a one-host episode; tubelab's S4 (both hosts speak) is reported as a
    note, since tubelab would need a rule change to accept it.
    ``earlier``: earlier episodes of the series, for overlap.
    ``source_exists(kind, id) -> bool``: resolves ``kind: mypub`` refs in the catalog.
    """
    out: list[Problem] = []
    rules = model.rules or FALLBACK_RULES

    def flag(rule: str, msg: str) -> None:
        out.append(Problem(rules.get(rule, {}).get("severity", "warning"), rule, msg))

    if model.schema is not None:
        try:
            from jsonschema import Draft202012Validator  # pylint: disable=import-outside-toplevel
            errs = list(Draft202012Validator(model.schema).iter_errors(ep))
        except ImportError:
            errs = []
        if errs:
            return [Problem("error", "schema",
                            f"{'/'.join(map(str, e.absolute_path)) or 'episode'}: {e.message}")
                    for e in errs]
    else:
        for key in ("id", "title", "channel", "format", "format_version", "status", "novelty_note",
                    "packaging", "sources", "scenes"):
            if key not in ep:
                out.append(Problem("error", "schema", f"missing {key}"))
        if out:
            return out
    if not re.fullmatch(r"ep\d{3}-[a-z0-9-]+", ep["id"]):
        out.append(Problem("error", "schema", f"id {ep['id']!r} is not epNNN-words"))
    if folder_name and ep["id"] != folder_name:
        out.append(Problem("error", "id", f"id {ep['id']!r} does not match folder {folder_name!r}"))

    ch = channel or {}
    cast = ch.get("hosts", {})
    sets = ch.get("sets", {})
    types = model.scene_types
    for i, sc in enumerate(ep["scenes"], 1):
        if sc["type"] not in types:
            out.append(Problem("error", "catalog", f"scene {i}: unknown type {sc['type']!r}"))
        elif sc["variant"] not in (types[sc["type"]].get("variants") or {}):
            out.append(Problem("error", "catalog", f"scene {i}: {sc['type']} has no variant {sc['variant']!r}"))
        if sets and sc["set"] not in sets:
            out.append(Problem("error", "channel", f"scene {i}: channel has no set {sc['set']!r}"))
        if sc.get("part", 1) > len(ep.get("parts") or [None]):
            out.append(Problem("error", "part", f"scene {i}: there is no part {sc['part']}"))
        if sc.get("visual", {}).get("kind") == "planned":
            out.append(Problem("info", "planned",
                               f"scene {i} still needs: {sc['visual'].get('shows', 'a picture')}"))
        if len(sc.get("text", [])) > 4:
            flag("S2", f"scene {i} has {len(sc['text'])} text items")
        for j, ln in enumerate(sc["lines"], 1):
            say = ln.get("say", "")
            short = say[:50]
            where = f"line {i:02d}-{j}"
            if TODO.match(say):
                out.append(Problem("error", "todo", f"{where} is still a placeholder: {short!r}"))
                continue
            if cast and ln["who"] not in cast:
                out.append(Problem("error", "cast", f"{where}: unknown host {ln['who']!r}"))
            elif cast and ln.get("pose") and ln["pose"] not in (cast[ln["who"]].get("poses") or []):
                out.append(Problem("error", "cast", f"{where}: {ln['who']} has no pose {ln['pose']!r}"))
            for v in ([ln["view"]] if isinstance(ln.get("view"), str) else ln.get("view") or []):
                rule = model.views.get(v) if model.views else {}
                if model.views and rule is None:
                    out.append(Problem("error", "view", f"{where}: unknown view {v!r}"))
                elif rule and sc["set"] not in rule.get("sets", [sc["set"]]):
                    out.append(Problem("error", "view", f"{where}: view {v!r} does not work on the {sc['set']} set"))
                elif rule and rule.get("screen") and sc["visual"].get("kind") not in SCREENS:
                    out.append(Problem("warning" if sc["visual"].get("kind") == "planned" else "error", "view",
                                       f"{where}: view {v!r} needs a screen visual "
                                       f"({', '.join(SCREENS)})"))
            if ln.get("source") and ln["source"] not in ep["sources"]:
                out.append(Problem("error", "source", f"{where}: undefined source {ln['source']!r}"))
            if NUMBER.search(say) and not ln.get("source"):
                flag("S3", f"{where}: a number needs a source: {short!r}")
            if len(words(say)) > 35:
                flag("S5", f"{where}: {len(words(say))} words: {short!r}")
            if HYPE.search(say):
                flag("S6", f"{where}: {short!r}")
            if FILLER.match(say):
                out.append(Problem("warning", "filler", f"{where}: a reaction with no content: {say!r}"))

    lines = [ln for ln in all_lines(ep) if not TODO.match(ln.get("say", ""))]
    if ep["scenes"]:
        first = ep["scenes"][0]
        est = sum(len(words(ln.get("say", ""))) for ln in first["lines"]) / WORDS_PER_S
        if first["type"] != "cold_open" or est > 15:
            flag("S1", f"opens with {first['type']}, about {est:.0f}s")
    share: dict[str, int] = {}
    for ln in lines:
        share[ln["who"]] = share.get(ln["who"], 0) + len(words(ln["say"]))
    total = sum(share.values())
    if total:
        if solo:
            out.append(Problem("info", "S4", "one-host episode: tubelab's S4 (both hosts speak) "
                               "will fail until tubelab allows solo episodes"))
        elif len(share) < 2 or max(share.values()) / total > 0.70:
            flag("S4", ", ".join(f"{k} {v / total:.0%}" for k, v in share.items()))
    if ch and ep["format"] not in (ch.get("channel", {}).get("formats") or []):
        out.append(Problem("error", "channel", f"channel does not run {ep['format']!r}"))
    fmt = model.formats.get(ep["format"])
    if not fmt or fmt.get("version") != ep.get("format_version"):
        out.append(Problem("error", "format", f"no format {ep['format']} v{ep.get('format_version')}"))
    else:
        if not re.fullmatch(skeleton_regex(fmt["skeleton"]), "".join(s["type"] + " " for s in ep["scenes"])):
            flag("S8", f"{ep['format']} expects {' > '.join(fmt['skeleton'])}")
        lo, hi = (fmt.get("target_seconds") or [0, 10 ** 6])[:2]
        secs = est_seconds(ep)
        if lines and len(lines) == len(all_lines(ep)) and not lo <= secs <= hi:
            out.append(Problem("warning", "length",
                               f"about {secs:.0f}s of speech; {ep['format']} runs {lo}-{hi}s"))
    if not str(ep.get("novelty_note", "")).strip():
        flag("S10", "novelty_note is empty")
    demos = sum(1 for s in ep["scenes"] if s.get("type") == "demo")
    if demos and lines and len(lines) == len(all_lines(ep)) and not ep.get("recordings"):
        # A written demo describes output nobody has produced yet.
        out.append(Problem("warning", "recordings",
                           f"{demos} demo scene(s) but no recordings: add the commands under "
                           "`recordings:` and check the demo lines against the real output"))

    # Templated dialogue: the same opener over and over, or a line said twice.
    openers: dict[str, int] = {}
    seen: dict[str, int] = {}
    for ln in lines:
        w = words(ln["say"])
        if len(w) >= 2:
            openers[" ".join(w[:2])] = openers.get(" ".join(w[:2]), 0) + 1
        key = " ".join(w)
        seen[key] = seen.get(key, 0) + 1
    if len(lines) >= 8:
        top, n = max(openers.items(), key=lambda kv: kv[1], default=("", 0))
        if n / len(lines) > 0.2:
            out.append(Problem("warning", "templated",
                               f"{n} of {len(lines)} lines open with {top!r}"))
    for key, n in seen.items():
        if n > 1 and len(key.split()) > 3:
            out.append(Problem("warning", "templated", f"said {n} times: {key[:60]!r}"))

    mine = shingles(ep)
    for old in earlier:
        same = len(mine & shingles(old)) / max(len(mine), 1)
        if same > 0.10:
            flag("S9", f"{same:.0%} of 5-word phrases shared with {old['id']}")
    for old in earlier[-1:]:
        if old.get("format") == ep["format"] and \
                [(s["type"], s["variant"]) for s in old["scenes"]] == \
                [(s["type"], s["variant"]) for s in ep["scenes"]]:
            flag("S7", f"identical scene variants to {old['id']}")

    for name, src in (ep.get("sources") or {}).items():
        if src.get("kind") == "mypub" and source_exists is not None:
            m = re.match(r"(chapter|doc_section)\s+(\d+)", str(src.get("ref", "")))
            if not m:
                out.append(Problem("warning", "source", f"{name}: mypub ref {src.get('ref')!r} "
                                   "is not 'chapter N' or 'doc_section N'"))
            elif not source_exists(m.group(1), int(m.group(2))):
                out.append(Problem("error", "source", f"{name}: {src['ref']} is not in the catalog"))

    for les in model.lessons.get(ep["channel"], []):
        chk = les.get("check") or {}
        if not chk or (les.get("after") and ep["id"][: len(les["after"])] <= les["after"]):
            continue          # a lesson binds the episodes made after it (as in tubelab)
        for i, sc in enumerate(ep["scenes"], 1):
            for j, ln in enumerate(sc["lines"], 1):
                if TODO.match(ln.get("say", "")) or (chk.get("who") and ln["who"] != chk["who"]):
                    continue
                if chk.get("avoid") and re.search(chk["avoid"], ln["say"], re.IGNORECASE):
                    out.append(Problem(les.get("severity", "warning"), les["id"],
                                       f"line {i:02d}-{j}: {les['rule']}"))
                n = len(words(ln["say"]))
                if chk.get("min_words") and n < chk["min_words"]:
                    out.append(Problem(les.get("severity", "warning"), les["id"],
                                       f"line {i:02d}-{j} has {n} words: {les['rule']}"))
    return out


# ---------------------------------------------------------------------------
# Publish draft: chapters and description from the script
# ---------------------------------------------------------------------------


def _clock(s: float) -> str:
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def chapters(ep: dict) -> list[tuple[str, str]]:
    """(m:ss, title) per part, from word counts at tubelab's speaking rate. YouTube needs the
    first at 0:00, at least three, each 10 s or longer; parts that break that are merged."""
    parts = ep.get("parts") or []
    t, starts = 0.0, []
    for sc in ep.get("scenes", []):
        if sc.get("part") and sc["part"] <= len(parts):
            starts.append((t, parts[sc["part"] - 1]))
        t += sum(len(words(ln.get("say", ""))) for ln in sc.get("lines", [])) / WORDS_PER_S
        t += 0.4 * len(sc.get("lines", []))
    out: list[tuple[float, str]] = [(0.0, "Intro")]
    for s, title in starts:
        if s - out[-1][0] >= 10:
            out.append((s, title))
    return [(_clock(s), title) for s, title in out] if len(out) >= 3 else []


def publish_draft(ep: dict, *, keywords: Sequence[str] = ()) -> str:
    src = ep.get("sources") or {}
    books = [v.get("note") or v.get("ref") for v in src.values() if v.get("kind") == "mypub"]
    docs = [v for v in src.values() if v.get("kind") == "docs"]
    lines = [f"# Publish draft: {ep['id']}", "",
             "Estimated from the script at 2.7 words a second. tubelab's publish skill "
             "redoes the chapters from the rendered video; nothing here is uploaded.", "",
             "## Titles", ""]
    lines += [f"- {t}" for t in (ep.get("packaging") or {}).get("titles", [])]
    lines += ["", "## Thumbnail", "", (ep.get("packaging") or {}).get("thumbnail", ""), "",
              "## Description", "", ep.get("novelty_note", "").strip(), ""]
    ch = chapters(ep)
    if ch:
        lines += ["Chapters:"] + [f"{c} {t}" for c, t in ch] + [""]
    else:
        lines += ["_Fewer than three parts at least 10 s apart: no chapters yet._", ""]
    if docs:
        lines += ["Docs:"] + [f"- {d.get('note') or d.get('ref')}: {d.get('ref')}" for d in docs] + [""]
    if books:
        lines += ["Further reading:"] + [f"- {b}" for b in dict.fromkeys(books)] + [""]
    lines += ["Made with AI help: scripted from Mark's library with myPub, voiced and "
              "animated with AI tools.", ""]
    if keywords:
        lines += ["## Keywords (from vidIQ research)", "", ", ".join(keywords), ""]
    lines += [f"Speech: about {_clock(est_seconds(ep))}.", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Handoff into the tubelab repo
# ---------------------------------------------------------------------------


def handoff(package_dir: Path, episode_ids: Sequence[str], home: Path, *,
            overwrite: bool = False) -> dict[str, list[str]]:
    """Copy episodes (episode.yaml, evidence) and briefs into tubelab, plus the package's
    proposed channel when tubelab has none of that name. Existing files are kept unless
    ``overwrite``."""
    written, kept = [], []

    def put(src: Path, dst: Path) -> None:
        if not src.exists():
            return
        if dst.exists() and not overwrite:
            kept.append(str(dst))
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        written.append(str(dst))

    for eid in episode_ids:
        src = package_dir / "episodes" / eid
        dst = home / "content" / "episodes" / eid
        put(src / "episode.yaml", dst / "episode.yaml")
        put(src / "sources.md", dst / "evidence" / "mypub-sources.md")
        put(src / "demo-steps.md", dst / "evidence" / "mypub-demo-steps.md")
        put(src / "diagram.mmd", dst / "evidence" / "diagram.mmd")
        put(src / "publish.draft.md", dst / "publish.draft.md")
        put(src / "brief.md", home / "content" / "briefs" / f"{eid}.md")
    for ch in sorted((package_dir / "tubelab" / "channels").glob("*.yaml")):
        dst = home / "content" / "channels" / ch.name
        if dst.exists():
            kept.append(str(dst))
        else:
            put(ch, dst)
    return {"written": written, "kept": kept}
