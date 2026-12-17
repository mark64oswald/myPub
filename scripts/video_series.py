#!/usr/bin/env python3
"""Run /kb-video-series from a terminal, without the MCP server.

    scripts/video_series.py plan "event sourcing" --episodes 3 [--research r.json] [--out DIR]
    scripts/video_series.py check <package dir>
    scripts/video_series.py handoff <package dir> [--episodes ep005-x ...] [--overwrite]

Uses the same tools as the plugin (generate_video_series, check_video_series,
handoff_video_series). ``$MYPUB_CATALOG`` points at another catalog file, e.g. an
APFS clone for a trial run (plan writes provenance rows to it).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp-servers" / "kb-mcp"))

import server  # noqa: E402


def _call(tool, **kw):
    fn = getattr(tool, "fn", tool)
    return fn(**kw)


def main() -> None:
    ap = argparse.ArgumentParser(prog="video_series")
    ap.add_argument("cmd", choices=["plan", "check", "handoff"])
    ap.add_argument("target", help="plan: the topic; check/handoff: the package folder")
    ap.add_argument("--episodes", nargs="*", help="plan: a count; handoff: episode ids")
    ap.add_argument("--hosts", default="mark,karen")
    ap.add_argument("--profile")
    ap.add_argument("--channel")
    ap.add_argument("--minutes", type=int)
    ap.add_argument("--research", help="vidIQ research JSON file")
    ap.add_argument("--tubelab-home")
    ap.add_argument("--out", help="output root")
    ap.add_argument("--package-name")
    ap.add_argument("--overwrite", action="store_true")
    a = ap.parse_args()
    server._load_model()
    if a.cmd == "plan":
        res = _call(server.generate_video_series, topic=a.target,
                    episodes=int(a.episodes[0]) if a.episodes else 1,
                    hosts=a.hosts.split(","), profile=a.profile, channel=a.channel,
                    target_minutes=a.minutes, research=a.research, tubelab_home=a.tubelab_home,
                    package_name=a.package_name,
                    output_root=str(Path(a.out).resolve()) if a.out else None)
    elif a.cmd == "check":
        res = _call(server.check_video_series, package=a.target, tubelab_home=a.tubelab_home)
    else:
        res = _call(server.handoff_video_series, package=a.target, episodes=a.episodes,
                    tubelab_home=a.tubelab_home, overwrite=a.overwrite)
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
