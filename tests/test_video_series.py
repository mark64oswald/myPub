"""Tests for video_series.py and tubelab_link.py (/kb-video-series)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import duckdb
import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_FILE = PROJECT_ROOT / "schemas" / "catalog.sql"
KB_MCP = PROJECT_ROOT / "mcp-servers" / "kb-mcp"
if str(KB_MCP) not in sys.path:
    sys.path.insert(0, str(KB_MCP))

import tubelab_link as tl  # noqa: E402
import video_series as vs  # noqa: E402


# --- a catalog --------------------------------------------------------------

@pytest.fixture
def catalog(tmp_path):
    conn = duckdb.connect(str(tmp_path / "catalog.ddb"))
    conn.execute(SCHEMA_FILE.read_text())
    yield conn
    conn.close()


_N = [0]


def _concept(conn, name, ctype="Concept", desc=""):
    return conn.execute("INSERT INTO concept (name, concept_type, description) VALUES (?, ?, ?) "
                        "RETURNING concept_id", [name, ctype, desc]).fetchone()[0]


def _chapter(conn, title, content, book="Designing Event Systems"):
    bid = conn.execute("SELECT book_id FROM book WHERE title = ?", [book]).fetchone()
    if not bid:
        bid = conn.execute("INSERT INTO book (title, source_path) VALUES (?, ?) RETURNING book_id",
                           [book, f"/x/{book}.epub"]).fetchone()
    return conn.execute("INSERT INTO chapter (book_id, title, content) VALUES (?, ?, ?) "
                        "RETURNING chapter_id", [bid[0], title, content]).fetchone()[0]


def _rel(conn, a, b, rel, chapter_id):
    conn.execute("INSERT INTO concept_relation (from_concept_id, to_concept_id, relation_type, "
                 "source_type, source_id, confidence) VALUES (?, ?, ?, 'chapter', ?, 0.9)",
                 [a, b, rel, chapter_id])


def _proc(conn, cid, name, steps, chapter_id, failure=None):
    pid = conn.execute(
        "INSERT INTO procedure (name, steps, failure_modes, source_type, source_id) "
        "VALUES (?, ?, ?, 'chapter', ?) RETURNING procedure_id",
        [name, steps, failure, chapter_id]).fetchone()[0]
    conn.execute("INSERT INTO procedure_concept (procedure_id, concept_id) VALUES (?, ?)", [pid, cid])


def _resolver(conn):
    r = MagicMock()

    def look(n):
        row = conn.execute("SELECT concept_id FROM concept WHERE lower(name) = lower(?) "
                           "ORDER BY concept_id LIMIT 1", [n.strip()]).fetchone()
        return int(row[0]) if row else None
    r.resolve_lookup_only.side_effect = look
    return r


@pytest.fixture
def corpus(catalog):
    c1 = _chapter(catalog, "Event Sourcing", "Intro text. Event Sourcing stores every change as an "
                  "immutable event in an append-only log, so state can be rebuilt by replaying it. " * 3)
    c2 = _chapter(catalog, "Domain Events", "A domain event records a fact the business cares about.")
    c3 = _chapter(catalog, "CRUD and its limits", "CRUD overwrites the current state in place.",
                  book="Data Architecture")
    es = _concept(catalog, "Event Sourcing", "Pattern", "Store state as a log of events. More text.")
    de = _concept(catalog, "Domain Events", "Concept", "Facts that happened in the domain.")
    crud = _concept(catalog, "CRUD", "Pattern", "Overwrite current state in place.")
    _rel(catalog, es, de, "REQUIRES", c2)
    _rel(catalog, es, crud, "CONTRASTS_WITH", c3)
    _rel(catalog, es, de, "USES", c1)
    _proc(catalog, es, "Design an event store",
          "1. List the aggregates\n2. Define event schemas\n3. Choose a stream key", c1,
          failure="Events that store derived state break replays.")
    return {"es": es, "de": de, "crud": crud}


# --- a tubelab repo -----------------------------------------------------------

SCHEMA = {
    "type": "object", "required": ["id", "title", "channel", "format", "format_version", "status",
                                   "novelty_note", "packaging", "sources", "scenes"],
    "properties": {"status": {"enum": ["draft", "in_review", "approved", "produced", "published"]},
                   "sources": {"type": "object", "additionalProperties": {
                       "type": "object", "required": ["kind", "ref"],
                       "properties": {"kind": {"enum": ["test", "mypub", "docs", "web"]}}}}},
}


@pytest.fixture
def tubelab(tmp_path):
    home = tmp_path / "tubelab"
    m = home / "content" / "model"
    m.mkdir(parents=True)
    (m / "formats.yaml").write_text(yaml.safe_dump(tl.FALLBACK_FORMATS))
    (m / "scene-types.yaml").write_text(yaml.safe_dump(tl.FALLBACK_SCENE_TYPES))
    (m / "style-rules.yaml").write_text(yaml.safe_dump(tl.FALLBACK_RULES))
    (m / "views.yaml").write_text("wide: {shows: x}\n")
    (m / "episode.schema.json").write_text(json.dumps(SCHEMA))
    ch = home / "content" / "channels"
    ch.mkdir(parents=True)
    (ch / "tech-data.yaml").write_text(yaml.safe_dump({
        "channel": {"id": "tech-data", "formats": ["versus", "how_it_works", "setup_guide"]},
        "sets": tl.FALLBACK_SETS,
        "hosts": {"brian": {"name": "Brian", "poses": ["base"]}, "grace": {"name": "Grace", "poses": ["base"]}},
        "pronounce": {"SQL": "S-Q-L"}}))
    (ch / "tech-data.lessons.yaml").write_text(yaml.safe_dump({"lessons": [
        {"id": "L1", "rule": "Open with a real introduction."},
        {"id": "L4", "rule": "Avoid Ollama's", "after": "ep003-x", "check": {"avoid": "Ollama's"}},
        {"id": "L5", "rule": "Brian full sentences", "check": {"who": "brian", "min_words": 4}}]}))
    av = home / "content" / "cast" / "avatars"
    av.mkdir(parents=True)
    (av / "avatars.yaml").write_text(yaml.safe_dump({"avatars": {
        "mark": {"name": "Mark", "voice": {"provider": "elevenlabs", "voice_id": "V1"}},
        "karen": {"name": "Karen", "voice": {"provider": "elevenlabs", "voice_id": "V2"}}}}))
    (home / "content" / "episodes" / "ep004-old").mkdir(parents=True)
    return home


def _run(catalog, tmp_path, topic, **kw):
    g = vs.make_video_series_generator()
    return g.run_deterministic(catalog, _resolver(catalog), topic,
                               output_root=str(tmp_path / "out"), **kw)


# --- tests ------------------------------------------------------------------

def test_load_model_reads_tubelab(tubelab):
    m = tl.load_model(str(tubelab))
    assert m.found and "how_it_works" in m.formats and "tech-data" in m.channels
    assert m.lessons["tech-data"][0]["id"] == "L1" and "mark" in m.avatars
    assert tl.next_episode_number(m) == 5


def test_load_model_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("TUBELAB_HOME", str(tmp_path / "nope"))
    monkeypatch.setattr(tl, "DEFAULT_HOME", tmp_path / "nope2")
    m = tl.load_model()
    assert not m.found and m.formats["versus"]["skeleton"][0] == "cold_open"


@pytest.mark.parametrize("topic,hosts,expected", [
    ("event sourcing", 2, "duo"), ("Kafka vs Pulsar", 2, "debate"),
    ("set up Kafka from scratch", 2, "walkthrough"), ("event sourcing", 1, "solo")])
def test_detect_profile(topic, hosts, expected):
    assert vs.detect_profile(topic, hosts, 2 if "vs" in topic else 1) == expected


def test_single_episode_is_a_valid_tubelab_skeleton(catalog, corpus, tmp_path, tubelab):
    pid, report, issues = _run(catalog, tmp_path, "event sourcing", tubelab_home=str(tubelab))
    assert pid != -1, issues
    pkg = Path(report.output_root) / report.package_name
    manifest = yaml.safe_load((pkg / "series.yaml").read_text())
    (eid,) = [e["id"] for e in manifest["episodes"]]
    assert eid == "ep005-event-sourcing"
    ep = yaml.safe_load((pkg / "episodes" / eid / "episode.yaml").read_text())
    assert ep["format"] == "how_it_works" and ep["channel"] == "mark-karen"
    assert [s["type"] for s in ep["scenes"]][:2] == ["cold_open", "hook_promise"]
    assert {ln["who"] for s in ep["scenes"] for ln in s["lines"]} == {"mark", "karen"}
    refs = {v["ref"] for v in ep["sources"].values()}
    assert all(v["kind"] == "mypub" for v in ep["sources"].values())
    assert any(r.startswith("chapter ") for r in refs)
    # Structure is right: only TODO / planned / speech-dependent rules complain.
    model = tl.load_model(str(tubelab))
    ch = yaml.safe_load((pkg / "tubelab" / "channels" / "mark-karen.yaml").read_text())
    probs = tl.check_episode(ep, model, channel=ch, folder_name=eid)
    assert {p.rule for p in probs if p.severity == "error"} == {"todo"}
    # Channel proposal uses the avatar registry voices.
    assert ch["hosts"]["mark"]["voice"]["voice_id"] == "V1" and ch["pronounce"] == {"SQL": "S-Q-L"}
    # Source pack carries an excerpt around the topic.
    src = (pkg / "episodes" / eid / "sources.md").read_text()
    assert "> " in src and "append-only log" in src
    assert "Design an event store" in (pkg / "episodes" / eid / "demo-steps.md").read_text()
    prompt = (pkg / "_prompts" / f"write-{eid}.md").read_text()
    assert "Open with a real introduction." in prompt and "Brian full sentences" not in prompt


def test_series_orders_prerequisites_first_and_calls_back(catalog, corpus, tmp_path, tubelab):
    pid, report, _ = _run(catalog, tmp_path, "event sourcing", episodes=4, tubelab_home=str(tubelab))
    pkg = Path(report.output_root) / report.package_name
    eps = yaml.safe_load((pkg / "series.yaml").read_text())["episodes"]
    kinds = [(e["kind"], e["focus"]) for e in eps]
    assert kinds[0] == ("explain", ["Domain Events"])
    assert ("explain", ["Event Sourcing"]) in kinds and ("hands_on", ["Event Sourcing"]) in kinds
    assert ("versus", ["Event Sourcing", "CRUD"]) in kinds
    es = next(e for e in eps if e["focus"] == ["Event Sourcing"] and e["kind"] == "explain")
    assert {"concept": "Domain Events", "episode": eps[0]["id"]} in es["callbacks"]
    vs_ep = next(e for e in eps if e["kind"] == "versus")
    ep = yaml.safe_load((pkg / "episodes" / vs_ep["id"] / "episode.yaml").read_text())
    assert ep["format"] == "versus" and vs_ep["profile"] == "debate"
    assert sum(s["type"] == "versus_round" for s in ep["scenes"]) == 3


def test_research_feeds_titles_and_brief(catalog, corpus, tmp_path, tubelab):
    research = {"query": "event sourcing", "keywords": [
        {"keyword": "what is event sourcing", "volume": 900, "competition": 30, "overall": 70},
        {"keyword": "kubernetes", "volume": 99999, "overall": 99}],
        "outliers": [{"title": "Event Sourcing in 10 minutes", "videoId": "abc", "viewCount": 120000,
                      "channelTitle": "Some Channel", "breakoutScore": 6.2}]}
    _, report, _ = _run(catalog, tmp_path, "event sourcing", research=research,
                        tubelab_home=str(tubelab))
    pkg = Path(report.output_root) / report.package_name
    eid = yaml.safe_load((pkg / "series.yaml").read_text())["episodes"][0]["id"]
    ep = yaml.safe_load((pkg / "episodes" / eid / "episode.yaml").read_text())
    assert ep["packaging"]["titles"][0] == "What is event sourcing?"
    brief = (pkg / "episodes" / eid / "brief.md").read_text()
    assert "watch?v=abc" in brief and "120,000 views" in brief
    assert (pkg / "research" / "vidiq.json").exists()


WORDS = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
         "november oscar papa quebec romeo sierra tango uniform victor whiskey yankee zulu").split()


def _fill(ep):
    """Replace TODO lines with distinct sentences (no numbers, no filler)."""
    k = 0
    for sc in ep["scenes"]:
        for ln in sc["lines"]:
            w = [WORDS[(k * 7 + j * 3) % len(WORDS)] for j in range(6)]
            ln["say"] = f"{ln['who'].title()} talks {w[0]} {w[1]} while {w[2]} meets {w[3]} near {w[4]} {w[5]}."
            k += 1
    ep["novelty_note"] = "We rebuild a cart from its events on screen."
    return ep


def test_check_and_handoff(catalog, corpus, tmp_path, tubelab):
    _, report, _ = _run(catalog, tmp_path, "event sourcing", tubelab_home=str(tubelab))
    pkg = Path(report.output_root) / report.package_name
    eid = yaml.safe_load((pkg / "series.yaml").read_text())["episodes"][0]["id"]
    rep = vs.check_series(str(pkg), conn=catalog, tubelab_home=str(tubelab))
    assert rep["episodes"][0]["status"] == "skeleton" and rep["ready_for_handoff"] == []
    out = vs.handoff_series(str(pkg), tubelab_home=str(tubelab), conn=catalog)
    assert out["handed_off"] == [] and out["blocked"] == {eid: "skeleton"}

    path = pkg / "episodes" / eid / "episode.yaml"
    ep = yaml.safe_load(path.read_text())
    _fill(ep)
    path.write_text(yaml.safe_dump(ep, sort_keys=False))
    rep = vs.check_series(str(pkg), conn=catalog, tubelab_home=str(tubelab))
    assert rep["ready_for_handoff"] == [eid], rep["episodes"][0]["problems"]
    assert (pkg / "episodes" / eid / "publish.draft.md").exists()
    out = vs.handoff_series(str(pkg), tubelab_home=str(tubelab), conn=catalog)
    assert out["handed_off"] == [eid]
    assert (tubelab / "content" / "episodes" / eid / "episode.yaml").exists()
    assert (tubelab / "content" / "briefs" / f"{eid}.md").exists()
    assert (tubelab / "content" / "channels" / "mark-karen.yaml").exists()
    again = vs.handoff_series(str(pkg), tubelab_home=str(tubelab), conn=catalog)
    assert again["written"] == [] and again["kept"]


def test_check_flags_templated_filler_and_bad_sources(tubelab):
    model = tl.load_model(str(tubelab))
    ch = {"channel": {"formats": ["how_it_works"]}, "sets": tl.FALLBACK_SETS,
          "hosts": {"mark": {"poses": ["base"]}, "karen": {"poses": ["base"]}}}
    scenes = [{"type": t, "variant": v, "set": "room", "visual": {"kind": "talk"}, "lines": [
        {"who": "mark", "say": "So basically the log is the truth and state is derived from it."},
        {"who": "karen", "say": "Great question!"}]}
        for t, v in [("cold_open", "question"), ("hook_promise", "stakes"), ("explainer", "diagram"),
                     ("verdict", "rule_of_thumb"), ("end_card", "question")]]
    ep = {"id": "ep009-x", "title": "x", "channel": "c", "format": "how_it_works", "format_version": 1,
          "status": "draft", "novelty_note": "n", "packaging": {"titles": ["x"], "thumbnail": "t"},
          "sources": {"bad": {"kind": "mypub", "ref": "chapter 999"}}, "scenes": scenes}
    probs = tl.check_episode(ep, model, channel=ch, source_exists=lambda k, i: False)
    rules = {p.rule for p in probs}
    assert {"filler", "templated", "source"} <= rules


def test_chapters_need_three_parts_ten_seconds_apart():
    long = {"who": "a", "say": " ".join(["word"] * 60)}
    ep = {"parts": ["One", "Two", "Three"], "scenes": [
        {"lines": [long]}, {"part": 1, "lines": [long]}, {"part": 2, "lines": [long]},
        {"part": 3, "lines": [long]}]}
    ch = tl.chapters(ep)
    assert ch[0] == ("0:00", "Intro") and [t for _, t in ch] == ["Intro", "One", "Two", "Three"]
    assert tl.chapters({"parts": ["One"], "scenes": [{"part": 1, "lines": [long]}]}) == []


def test_unknown_topic_is_an_error(catalog, corpus, tmp_path, tubelab):
    pid, _, issues = _run(catalog, tmp_path, "quantum basket weaving", tubelab_home=str(tubelab))
    assert pid == -1 and any(i.severity == "error" for i in issues)


def test_normalize_research_accepts_loose_shapes(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"keywords": ["a b", {"term": "c d", "searchVolume": "12"}],
                             "questions": [{"question": "what is x"}], "titles": [{"title": "T"}]}))
    r = vs.normalize_research(str(p))
    assert [k["keyword"] for k in r["keywords"]] == ["c d", "a b"] or len(r["keywords"]) == 2
    assert r["questions"] == ["what is x"] and r["titles"] == ["T"]


# --- fixes from the first real-catalog trial (2026-12-17) --------------------

def _tm(cid, name, procs=(), related=()):
    import kb_scaffold as ks
    return ks.TopicMaterial(cid, name, "Pattern", f"{name} description.", list(related),
                            [ks.Procedure(i, f"{name} proc {i}", None, "[]", None, None) for i in procs])


def test_versus_title_keyword_must_name_the_other_side():
    e = vs.Episode("versus", _tm(1, "Event Sourcing"), _tm(2, "CRUD Model"))
    e.minutes = 10
    e.keywords = ["event sourcing vs event driven", "event sourcing vs crud"]
    titles = vs._titles(e)
    assert titles[0] == "Event sourcing vs crud"
    assert not any("event driven" in t.lower() for t in titles)
    e.keywords = ["event sourcing vs event driven"]
    assert all("event driven" not in t.lower() for t in vs._titles(e))
    x = vs.Episode("explain", _tm(1, "Event Sourcing"))
    x.minutes = 8
    x.keywords = ["event sourcing vs event driven"]
    assert all(" vs " not in t.lower() for t in vs._titles(x))


def test_demo_steps_are_numbered_not_json():
    raw = json.dumps([{"n": 1, "action": "Create the  table", "command": "CREATE TABLE t (id INT);"},
                      {"n": 2, "action": "Turn on CDC", "notes": "needs admin"}])
    out = vs._format_steps(raw)
    assert out.startswith("1. Create the table")
    assert "CREATE TABLE t (id INT);" in out and "2. Turn on CDC" in out and "_needs admin_" in out
    assert "{" not in out.replace("(id INT)", "")
    assert vs._format_steps("Just do it.") == "Just do it."


def test_procedures_are_shared_out_across_episodes():
    focus = _tm(1, "Event Sourcing", procs=range(1, 7))
    eps = [vs.Episode("explain", focus), vs.Episode("hands_on", focus),
           vs.Episode("versus", focus, _tm(2, "CRUD Model", procs=[9]))]
    vs._assign_procedures(eps)
    ids = [[p.procedure_id for p in e.procs] for e in eps]
    assert ids == [[4, 5], [1, 2, 3], [6, 9]]
    small = _tm(3, "Snapshots", procs=[1, 2])
    a, b = vs.Episode("explain", small), vs.Episode("hands_on", small)
    vs._assign_procedures([a, b])
    assert a.procs == [] and len(b.procs) == 2


def test_excerpt_picks_the_passage_that_matters_and_ends_on_a_sentence():
    opening = "This chapter covers many topics. " * 6
    body = ("Event sourcing stores every change as an event. For example, an order is created, "
            "an item is added, and the order ships; replaying event sourcing events rebuilds it. ")
    filler = "Unrelated material about deployment pipelines goes here. " * 20
    out = vs._excerpt(opening + filler + body + filler, ["event sourcing"], limit=300, passages=1)
    assert "For example" in out
    assert "This chapter covers" not in out
    assert out.rstrip(" …").endswith((".", "!", "?"))


def test_diagram_merges_edges_to_the_same_concept():
    t = _tm(1, "Event Sourcing", related=[("CITES", "Domain Event", 1.0), ("REQUIRES", "Domain Event", 1.0),
                                         ("IMPLEMENTS", "Domain Event", 1.0), ("USES", "Snapshot", 1.0)])
    d = vs.render_diagram(vs.Episode("explain", t))
    assert d.count("--> Domain_Event") == 1
    assert '"cites / requires / implements"' in d


def test_check_warns_when_written_demos_have_no_recordings(catalog, corpus, tmp_path, tubelab):
    _, report, _ = _run(catalog, tmp_path, "event sourcing", tubelab_home=str(tubelab))
    pkg = Path(report.output_root) / report.package_name
    eid = yaml.safe_load((pkg / "series.yaml").read_text())["episodes"][0]["id"]
    ep = _fill(yaml.safe_load((pkg / "episodes" / eid / "episode.yaml").read_text()))
    assert any(sc["type"] == "demo" for sc in ep["scenes"])
    model = tl.load_model(str(tubelab))
    probs = tl.check_episode(ep, model, folder_name=eid)
    assert [p.severity for p in probs if p.rule == "recordings"] == ["warning"]
    ep["recordings"] = {"run": {"command": "python run.py"}}
    assert "recordings" not in {p.rule for p in tl.check_episode(ep, model, folder_name=eid)}


def test_excerpt_skips_code_and_figure_captions():
    code = "def handle ( cmd : commands . CreateBatch , uow : unit_of_work . AbstractUnitOfWork ) : pass. "
    prose = "Event sourcing keeps every change, for example each order event, as the record. "
    out = vs._excerpt("Figure 4.11 Event sourcing flow. " + code * 3 + prose, ["event sourcing"])
    assert "AbstractUnitOfWork" not in out and "Figure 4.11" not in out
    assert "keeps every change" in out


def test_source_keys_are_stable_across_a_series(catalog, corpus, tmp_path, tubelab):
    _, report, _ = _run(catalog, tmp_path, "event sourcing", episodes=3, profile="walkthrough",
                        tubelab_home=str(tubelab))
    pkg = Path(report.output_root) / report.package_name
    seen: dict[str, str] = {}
    for e in yaml.safe_load((pkg / "series.yaml").read_text())["episodes"]:
        ep = yaml.safe_load((pkg / "episodes" / e["id"] / "episode.yaml").read_text())
        for key, src in ep["sources"].items():
            assert seen.setdefault(key, src["ref"]) == src["ref"], key
