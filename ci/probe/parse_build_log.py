"""Per-file compile timing from a Telegram Desktop build log (GitHub Actions job log).

Usage: python parse_build_log.py <job.log> <out_dir>

The runner prefixese every output line with an ISO timestamp. cl.exe prints a
source file name when it starts compiling it, MSBuild prints "Compiling..." when
it launches a cl.exe batch and "Creating library ..." when the link starts, so
inside one project compiled with /MP1 (one file at a time) the duration of a file
is the gap to the next file name in the same window.
"""
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path

TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+)Z\s?(.*)$")
FILE = re.compile(r"^\s+(\S+\.(?:cpp|c|cc|cxx|rc))\s*$")
MAIN_RULE = re.compile(r"Building Custom Rule (\S+)/Telegram/CMakeLists\.txt$")
OTHER_RULE = re.compile(r"Building Custom Rule (\S+)/CMakeLists\.txt$")
LIB = re.compile(r"^\s+(\d+>)?\s*Creating library .*?\\(\w+)\.lib")
GROUP = re.compile(r"##\[group\]Run (.*)")


def parse_ts(s):
    return datetime.strptime(s[:26], "%Y-%m-%dT%H:%M:%S.%f")


def main(log_path, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    events = []  # (ts, kind, text)
    lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    in_build = False
    build_start = build_end = None
    for raw in lines:
        m = TS.match(raw)
        if not m:
            continue
        ts, body = parse_ts(m.group(1)), m.group(2).rstrip()
        if body.startswith("##[group]Run cd %TBUILD%\\%REPO_NAME%\\Telegram"):
            in_build = True  # second occurrence is the build step; configure has no cmake --build output
            build_start = build_start or ts
            events.append((ts, "step", "build step start"))
            continue
        if in_build and body.startswith("##[group]Run set OUT="):
            build_end = ts
            break
        if not in_build:
            continue
        if body.startswith("##[error]") or body.startswith("##[endgroup]"):
            continue
        if FILE.match(body):
            events.append((ts, "file", FILE.match(body).group(1)))
        elif "Creating library" in body:
            events.append((ts, "lib", body.strip()))
        elif body.strip() == "Compiling...":
            events.append((ts, "cl", "Compiling..."))
        elif body.strip() == "Generating Code...":
            events.append((ts, "gen", "Generating Code..."))
        elif MAIN_RULE.search(body):
            events.append((ts, "main", MAIN_RULE.search(body).group(1)))
        elif OTHER_RULE.search(body):
            events.append((ts, "proj", OTHER_RULE.search(body).group(1)))
        elif ".vcxproj ->" in body:
            events.append((ts, "done", body.strip()))

    # Whole build step: compile coverage = sum of gaps between consecutive file lines
    # (all projects, --parallel 3 means several projects interleave early on).
    file_events = [e for e in events if e[0] >= build_start and e[1] in ("file", "lib")]
    whole = []
    for a, b in zip(file_events, file_events[1:]):
        if a[1] == "file":
            whole.append((a[2], (b[0] - a[0]).total_seconds()))
    # last file before "Creating library" closes the window
    whole_total = sum(d for _, d in whole)

    # Main Telegram project window: last "Building Custom Rule <repo>/Telegram/CMakeLists.txt"
    main_starts = [e for e in events if e[1] == "main"]
    if not main_starts:
        sys.exit("main Telegram project start not found")
    main_start = main_starts[-1]
    repo = main_start[2]
    lib_events = [e for e in events if e[1] == "lib"]
    link_start = next((e for e in lib_events if e[0] > main_start[0]), None)
    window_end = link_start[0] if link_start else build_end
    win = [e for e in events if main_start[0] < e[0] < window_end and e[1] in ("file", "cl", "gen", "done", "proj", "main")]
    # Anything from another project inside the window would show up as proj/done/main lines
    foreign = [e for e in win if e[1] in ("proj", "done", "main")]
    files = [e for e in win if e[1] == "file"]
    per_file = []
    for i, e in enumerate(files):
        nxt = files[i + 1][0] if i + 1 < len(files) else window_end
        per_file.append({"index": i + 1, "file": e[2], "start": e[0].strftime("%H:%M:%S"), "seconds": round((nxt - e[0]).total_seconds(), 2)})

    with open(out / "per_file_compile_times.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["index", "file", "start", "seconds"])
        w.writeheader()
        w.writerows(per_file)

    total = sum(p["seconds"] for p in per_file)
    by_time = sorted(per_file, key=lambda p: -p["seconds"])
    # duplicates by name
    names = {}
    for p in per_file:
        names.setdefault(p["file"], []).append(p["index"])
    dups = {k: v for k, v in names.items() if len(v) > 1}

    # LPT (longest processing time first) makespan for N workers - the optimistic bound
    def lpt(jobs, n):
        import heapq
        heap = [0.0] * n
        heapq.heapify(heap)
        for j in sorted(jobs, reverse=True):
            t = heapq.heappop(heap) + j
            heapq.heappush(heap, t)
        return max(heap)

    def list_order(jobs, n):
        # workers pull the next file in list order
        import heapq
        heap = [(0.0, i) for i in range(n)]
        heapq.heapify(heap)
        for j in jobs:
            t, i = heapq.heappop(heap)
            heapq.heappush(heap, (t + j, i))
        return max(t for t, _ in heap)

    secs = [p["seconds"] for p in per_file]
    tail_start = 2447
    body = secs[: tail_start - 1]
    tail = secs[tail_start - 1:]
    # tail candidates by threshold as well
    summary = {
        "log": str(log_path),
        "repo_path_in_log": repo,
        "build_step_start": build_start.isoformat(),
        "build_step_end": build_end.isoformat() if build_end else None,
        "build_step_minutes": round((build_end - build_start).total_seconds() / 60, 1) if build_end else None,
        "whole_step_compile_coverage_minutes": round(whole_total / 60, 1),
        "whole_step_file_lines": len(whole),
        "main_project_start": main_start[0].isoformat(),
        "main_project_link_start": link_start[0].isoformat() if link_start else None,
        "main_project_window_minutes": round((window_end - main_start[0]).total_seconds() / 60, 1),
        "main_project_files": len(per_file),
        "main_project_serial_compile_minutes": round(total / 60, 1),
        "first_file": per_file[0],
        "pch_line": next((p for p in per_file if "cmake_pch" in p["file"]), None),
        "foreign_project_lines_in_window": [(e[0].strftime("%H:%M:%S"), e[1], e[2][:120]) for e in foreign],
        "duplicates_by_name": dups,
        "tail_from_index": tail_start,
        "tail_files": len(tail),
        "tail_serial_minutes": round(sum(tail) / 60, 1),
        "body_serial_minutes": round(sum(body) / 60, 1),
        "top30_heaviest": by_time[:30],
        "makespan_minutes": {
            "lpt_1": round(lpt(secs, 1) / 60, 1),
            "lpt_2": round(lpt(secs, 2) / 60, 1),
            "lpt_3": round(lpt(secs, 3) / 60, 1),
            "lpt_4": round(lpt(secs, 4) / 60, 1),
            "list_order_4": round(list_order(secs, 4) / 60, 1),
            "body_list_order_4_plus_tail_1": round((list_order(body, 4) + sum(tail)) / 60, 1),
        },
        "tail_list": per_file[tail_start - 1:],
    }
    with open(out / "summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    print(f"build step: {summary['build_step_minutes']} min; compile coverage (all projects, serial-equivalent): {summary['whole_step_compile_coverage_minutes']} min over {len(whole)} file lines")
    print(f"main project window: {summary['main_project_window_minutes']} min ({main_start[0]:%H:%M:%S} -> {window_end:%H:%M:%S}), files: {len(per_file)}, serial compile: {summary['main_project_serial_compile_minutes']} min")
    print("first files:", [(p['file'], p['seconds']) for p in per_file[:4]])
    print("foreign lines in window:", summary["foreign_project_lines_in_window"][:10])
    print("duplicates:", dups)
    print(f"tail from #{tail_start}: {len(tail)} files, {summary['tail_serial_minutes']} min; body {summary['body_serial_minutes']} min")
    print("top 12 heaviest:", [(p['file'], p['seconds']) for p in by_time[:12]])
    print("makespan:", summary["makespan_minutes"])


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
