# myPub v2

This project is a knowledge base system indexing ~541 technical ePubs,
with live-doc augmentation (Context7 / DeepWiki / GitHub) and a
generator program covering 13+ output types built on a shared Phase 7
framework.

## Key locations

- Local DuckDB: `data/catalog.ddb`
- ePub collection: `~/Documents/eBooks`
- Generated packages (all generators): `data/generated-packages/` by default
  (`$MYPUB_OUTPUT` overrides; commands can target the current project)
- Claude Code plugin: `plugin/` (+ marketplace at `.claude-plugin/`)
- Architecture spec: `docs/mypub-v2-architecture.md`
- Generator spec: `docs/mypub-v2-generators.md`
- Execution plan: `docs/mypub-v2-execution-plan.md`

## How to interact with the knowledge base

There are two surfaces. Most queries go through MCP tools — talk to
Claude in natural language and the tool routing happens automatically.
Slash commands are reserved for multi-step workflows that benefit from
deterministic orchestration.

### MCP tools (talk to Claude in natural language)

The `mypub-kb` server (registered in `.mcp.json`) exposes:

- **`search_chapters(query, mode, limit, weight_profile, auto_discover, selection_strategy)`** —
  hybrid retrieval over book chapters + live doc sections. `mode="interactive"`
  returns `{primary, corroborations, conflicts, all_scored, by_modality, discovery}`;
  `mode="generation"` returns a curated list under one of three §8.3
  selection strategies.
- **`compare_concept_across_authors(concept_name, limit_per_author)`** —
  per-author roll-up of chapters that discuss a concept.
- **`find_prerequisites(concept_name, max_depth)`** — recursive walk
  over `REQUIRES` edges, returning each prerequisite at its shortest
  depth.
- **`disambiguate_discovery(source, identifier, display_name, query_term)`** —
  closes the auto-discovery loop when search returns an `asked_user`
  outcome (multiple candidate libraries with similar scores). Idempotent.

Most natural-language queries — "search the kb for event sourcing",
"compare how my authors discuss CQRS", "what are the prerequisites for
Kafka Streams" — route automatically to the right tool. There's no
slash command needed for these.

### Slash commands (workflow shortcuts)

The commands ship as the **`mypub` Claude Code plugin** in `plugin/`, so
they work from any project on this Mac and are invoked as
`/mypub:kb-<name>` (e.g. `/mypub:kb-concept-map`). Install once with
`/plugin marketplace add ~/Developer/projects/myPub` then
`/plugin install mypub@mypub-local`; see `plugin/README.md`. The plugin
also registers `mypub-kb`, and generator commands ask where to write
their package (current project or `data/generated-packages/`).

A slash command is here only when it composes multiple tools, drives an
interactive multi-step flow, or carries workflow context that natural
language wouldn't reliably reproduce.

**Search + admin:**
- **`/kb-discover <term>`** — hybrid search with the explicit discovery
  loop wired in. If discovery returns `asked_user`, presents candidates,
  waits for the user to pick, runs `disambiguate_discovery`, and
  re-runs the search.
- **`/kb-review-concepts`** — interactive review of borderline
  entity-resolution items in the EntityResolver queue.

**Generators (Phases 5, 7-16) — the substrate's product surface:**

All generators land in `data/generated-packages/<package_name>/` and
persist provenance to `generated_*` tables (or `skill_*` for the
original Skills Factory). Each is fully deterministic except where
noted; sub-agent dispatch is layered on top for those that need prose.

| Slash command | Generator | Notes |
|---|---|---|
| `/kb-generate-skills` | Skills Factory (Phase 5) | Sub-agent driven; ranking_mode=generation |
| `/kb-concept-map` | Concept Neighborhood Map (7.2) | Mermaid + Graphviz |
| `/kb-learning-path` | Learning Path (8) | Prereq traversal + reading list |
| `/kb-cheatsheet` | Cheatsheet (9.4) | One-page procedure reference |
| `/kb-slides` | Slide-deck Outline (9.5) | 15-60 min talk skeleton |
| `/kb-content-brief` | Content Brief (9.1-9.3) | Blog/talk/design-doc/chapter outline |
| `/kb-tutorial` | Tutorial (10) | Procedure-backed exercise track |
| `/kb-pattern-catalog` | Pattern + Anti-Pattern Catalog (11) | Foundational for Bootstrap |
| `/kb-adr` | Architecture Decision Record (12) | CONTRASTS_WITH-driven options |
| `/kb-tech-assessment` | Tech Assessment (12) | Comparison matrix + recommendation |
| `/kb-migration-guide` | Migration Guide (13) | CONTRADICTS-driven; data-starved until alignment surfaces contradictions |
| `/kb-currency-report` | Currency Report (13) | doc_snapshot history audit |
| `/kb-refresh` | Live-doc refresh | On-demand: plan (dry run) → sync changed pages of doc sites (`doc_sites.py`) and stale single sources; optional extraction prep |
| `/kb-dialog` | Dialog (14) | Architect/Practitioner divergence |
| `/kb-author-panel` | Author Panel (14) | N≥2 characters, per-topic positions |
| `/kb-bootstrap` | Project Bootstrap (15) | **User #1.** Composes Concept→Pattern→Procedure into a project tree + sub-agent prompts. Stack-aware: detects target language (python/rust/node/typescript/java/go/csharp/ruby) from the request keywords; explicit `stack` param overrides; generic skeleton if no signal. Profiles (`profile`, also detected): `databricks` bundle, `healthsim` test-data project, `lexa` agent, `data-product` (Open Data Product spec files: ODPS + ODPC + ODPG + ODPR + ODCS, validated by the `open-data-products` SDK); `claude-plugin` / `mcp-server` / `mcp-app` route to the scaffold generators |
| `/kb-refactoring` | Refactoring Playbook (15) | Anti-pattern → refactor target |
| `/kb-curriculum` | Curriculum (16) | Multi-week composite |
| `/kb-landscape` | Library Landscape (17) | Multi-job × multi-candidate orientation; rarity-weighted scoring, keyword + vector job seeding |
| `/kb-quickstart` | Quickstart (18) | First-contact for one library: install + hello-world + verify |
| `/kb-skill-from-kb` | Agent Skill (2026-11) | One spec-valid Agent Skill (SKILL.md + references/) from a KB concept |
| `/kb-mcp-server` | MCP Server (2026-11) | MCP 2026-07-28 server skeleton; python or typescript; `ui` adds an MCP App, `skill_topics` serves skills |
| `/kb-plugin-scaffold` | Plugin Scaffold (2026-11) | Claude Code plugin as a local marketplace: KB skills, workflow skills, hooks, optional MCP server |
| `/kb-guided-conversation` | Guided Conversation (2026-11) | Workflow skill that drives a chat from a goal to an output: frame → prerequisite checks (REQUIRES) → decisions (CONTRASTS_WITH) → procedures → produce → review; topic-gated; `conversation.json` for other hosts |
| `/kb-data-contract` | Data Contract (2026-11) | ODCS v3.1.0 contract for an existing table (DDL or columns): schema, quality, SLA, servers; checked against the ODCS JSON Schema |
| `/kb-dp-portfolio` | Data Product Portfolio (2026-11) | Ideas → ODPS products + ODCS contracts, ODPC catalog, ODPG value graph, recipe; built and validated with the `open-data-products` SDK |
| `/kb-dp-recipe` | Data Product Recipe (2026-11) | ODPR `ci` + `agent` recipes for an ODPS product, KB-grounded build plan, handoff brief; passes `recipe validate` |
| `/kb-dp-review` | Data Product Review (2026-11) | Grades an ODPS file A–F by section against the specs and *Data Product Portfolios*; SDK/ODCS/graph checks + fix list |
| `/kb-model-review` | Data Model Review (2026-11) | Grades a data model (Databricks `model.json`, DDL, or a loaded reference model) against the library's patterns: Party/Role, one owner per concept, contact mechanisms, status history, classification, LLM-invented FKs, structure, Silverston/OMOP coverage; writes paste-ready `vibes.txt` |
| `/kb-dp-from-model` | Data Products from a Model (2026-11) | Slices an industry model (Databricks gallery, DDL, loaded reference model) into ODPS products: per-table ODCS contracts, KPIs from metric views, UC DDL, model-review notes, ODPC/ODPG portfolio, HealthSim sample-data request; built-in healthcare example (3 products) |
| `/kb-domain-model` | Domain Model (2026-11) | Pattern-first rewrite of a base industry model scoped to a business description: Party/Role, contact mechanisms, one owner per concept, status history; emits Databricks `model.json`, UC DDL, DBML, `changes.md` with books, before/after review grade |
| `/kb-ui` | UI (2026-11) | Working shadcn/ui app from a data product (KPI dashboard + read-only lists) or a schema (DDL / ODCS / model.json: lists + record sheet + zod forms); `stack` vite (default) or nextjs, `base` Base UI (default) or radix; `ui-spec.json`, `setup.sh --build`, design notes citing shadcn docs + books; sample data only, restricted columns masked |
| `/kb-video-series` | YouTube Video Series (2026-12) | One video or a series scripted from the library for tubelab: series plan (REQUIRES first, hands-on from procedures, head-to-head from CONTRASTS_WITH), tubelab `episode.yaml` per episode with TODO beats for Mark/Karen (profiles duo, debate, solo, walkthrough), source packs, briefs; optional vidIQ research; writer subagents fill the lines; `check_video_series` (tubelab rules + templated-dialogue checks, publish drafts) and `handoff_video_series` into the tubelab repo |

## Other MCP servers

- **`context7`** (local stdio) — primary live-doc source: vendor docs +
  well-documented OSS
- **`deepwiki`** (hosted HTTPS) — complementary doc source: AI-generated
  docs for any public GitHub repo
- **`github`** (raw fetch) — long-tail fallback for repos not in
  Context7 or DeepWiki

The auto-discovery probe order (Context7 → DeepWiki → GitHub) and
authority defaults (0.60 / 0.50 / 0.40 respectively) live in
`mcp-servers/kb-mcp/discovery.py`.

## Conventions

When generating Skills packages (Phase 5), default to **recent-doc
anchored** strategy for any domain with live doc coverage. Use
**consensus synthesis** for foundational topics. Confirm strategy choice
at the decomposition stage. For OSS libraries, link concepts to whichever
doc sources are available — Context7 where indexed, DeepWiki for
architectural grounding, GitHub raw as a last resort. Multiple sources
per concept are encouraged; the ranking engine merges them.

When in doubt about query weighting, leave `weight_profile` at the
`currency_critical_interactive` default. Use `foundational_interactive`
only when the query is explicitly about timeless concepts (algorithms,
classical CS, design pattern theory) where authority and corroboration
matter more than recency.
