#!/usr/bin/env python3
"""Production parallel build for Telegram Desktop on the 4 vCPU / 16 GB runner.

Replaces the single-compiler (`/MP1`) `cmake --build` with a pool of MSBuild
instances, each compiling a slice of Telegram.vcxproj by file
(`/p:SelectedFiles`: one cl.exe per instance). Split, measured on the
2026-12-06 probe run (ci/parallel-probe, run 47629948499):

  * body  (everything before window/section_widget.cpp, ~1011 files): 4 workers,
    4 concurrent cl.exe measured 4.84 GB commit peak, lowest free commit
    10.88 GB, no memory errors. The earlier 4-way failures (C1060/C3859) all
    landed in the tail region, never in the body.
  * tail  (section_widget.cpp .. end, 63 files): 1 worker. This is the region
    where both the 4-way and 3-way runs died; it compiles serially.

Mechanism facts the build relies on (verified against the v180 targets and a
toy project end to end):
  * `SelectClCompile` matches the SelectedFiles Identity strings; selected items
    keep their own metadata.
  * A worker instance must not rebuild the PCH (`SelectedFilesBuildPCH=false`):
    one instance failing to save its tracker log otherwise damages the PCH
    record and the rest rebuild the PCH at once (C1083 cascade).
  * The link takes its objects from the ClCompile items of the same build, so
    the final step must be the ordinary Build without SelectedFiles: it skips
    every recorded file through the tracker logs and only links. A lost tlog
    entry costs at most one recompiled TU there.
  * `/MP1` does not imply `/FS`; several instances share the program database,
    so `/FS` is injected alongside `/MP1` (patch_mp handles both the CMake
    `<MultiProcessorCompilation>` form and a bare `/MP` text).

Phases (BUILD_PHASES, comma separated):
  deps   build every ProjectReference with bare /MP, run the app project's
         CustomBuild target alone (qrc rules, CMakeLists.txt), patch the app
         vcxproj to one cl child per instance, verify generated sources exist.
  pch    compile one regular TU so the PCH is built first; a worker then uses
         it without rebuilding it.
  body   all body files, `BUILD_WORKERS` workers pulling batches in project
         order; tracker/memory failures retry once, alone.
  tail   all tail files, one worker.
  state  every compiled file has its object and a CL.command.1.tlog record.
  final  ordinary Build (no SelectedFiles): link + post-build; nothing should
         be recompiled.

Report: $BUILD_OUT/report.json, report.md, invocations.json, logs/.
Exit 2 on any failed phase; 0 on success.
"""
import csv
import ctypes
import difflib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

NS = {"m": "http://schemas.microsoft.com/developer/msbuild/2003"}
FILE_RE = re.compile(r"^\s+(?:\d+>)?\s*(\S+\.(?:cpp|c|cc|cxx))\s*$")
ERR_RE = re.compile(r"(?:fatal error|error)\s+((?:C|LNK|MSB|D)\d+)\s*:\s*(.*)")
MEMORY_ERRORS = {"C1060", "C3859", "C1076", "C1090", "C1085", "C1002", "C1108"}
TAIL_ANCHOR = "section_widget.cpp"
GB = float(2 ** 30)
HERE = Path(__file__).resolve().parent


def env(name, default):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def env_int(name, default):
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def env_float(name, default):
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def basename(p):
    return os.path.basename(p.replace("\\", "/"))


# --------------------------------------------------------------------------- project model
class Project:
    def __init__(self, path: Path, cfg: str, plat: str):
        self.path, self.dir, self.cfg, self.plat = path, path.parent, cfg, plat
        root = ET.parse(path).getroot()
        self.root = root
        self.props, self.props_any = {}, {}
        want = ("IntDir", "OutDir", "TargetName", "ProjectName", "ConfigurationType")
        for pg in root.findall("m:PropertyGroup", NS):
            cond = pg.get("Condition") or ""
            if cond and f"{cfg}|{plat}" not in cond:
                continue
            for el in pg:
                tag = el.tag.split("}")[-1]
                if tag in want:
                    self.props.setdefault(tag, (el.text or "").strip())
            if not cond:
                for el in pg:
                    tag = el.tag.split("}")[-1]
                    if tag in want:
                        self.props_any.setdefault(tag, (el.text or "").strip())
        for k, v in self.props_any.items():
            self.props.setdefault(k, v)
        self.configs = [pc.get("Include") for pc in root.iter("{%s}ProjectConfiguration" % NS["m"])]
        self.items, self.refs = [], []
        self.custom_items, self.midl_items = [], []
        for ig in root.findall("m:ItemGroup", NS):
            for el in ig:
                tag = el.tag.split("}")[-1]
                inc = el.get("Include")
                if not inc:
                    continue
                if tag == "ClCompile":
                    meta = {c.tag.split("}")[-1]: (c.text or "").strip() for c in el}
                    excluded = False
                    for c in el:
                        if c.tag.split("}")[-1] == "ExcludedFromBuild" and (c.text or "").strip().lower() == "true":
                            cond = c.get("Condition") or ""
                            if not cond or f"{cfg}|{plat}" in cond:
                                excluded = True
                    self.items.append({"identity": inc, "meta": meta, "excluded": excluded, "element": el})
                elif tag == "ProjectReference":
                    self.refs.append(inc)
                elif tag == "CustomBuild":
                    self.custom_items.append(inc)
                elif tag == "Midl":
                    self.midl_items.append(inc)

    def source_steps(self):
        return self.custom_items + self.midl_items

    def expand(self, s, depth=0):
        if depth > 8:
            return s
        for k, v in self.props.items():
            if f"$({k})" in s:
                s = s.replace(f"$({k})", self.expand(v, depth + 1))
        s = s.replace("$(Configuration)", self.cfg).replace("$(Platform)", self.plat)
        s = s.replace("$(ProjectDir)", str(self.dir) + os.sep).replace("$(MSBuildProjectDirectory)", str(self.dir))
        return s

    def abspath(self, identity):
        p = self.expand(identity)
        return Path(p) if os.path.isabs(p) else (self.dir / p)

    def is_pch(self, it):
        return it["meta"].get("PrecompiledHeader") == "Create" or basename(it["identity"]).startswith("cmake_pch")

    def compile_list(self):
        return [it["identity"] for it in self.items if not self.is_pch(it) and not it["excluded"]]

    def pch_item(self):
        return next((it for it in self.items if self.is_pch(it)), None)

    def int_dir(self):
        d = self.expand(self.props.get("IntDir", ""))
        return Path(d) if os.path.isabs(d) else (self.dir / d)


# --------------------------------------------------------------------------- memory sampler
class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD), ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class MemorySampler(threading.Thread):
    """Once a second: system commit headroom, the cl.exe population, and a line
    in the legacy mem.log format the workflow's reporting step already parses."""

    def __init__(self, interval=1.0, mem_log=None):
        super().__init__(daemon=True)
        self.interval, self.samples, self.stop_flag = interval, [], threading.Event()
        self.mem_log = mem_log
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self.k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        self.k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        self.k32.OpenProcess.restype = wintypes.HANDLE
        self.k32.GetProcessMemoryInfo = self.k32.K32GetProcessMemoryInfo
        self.k32.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        self.k32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]

    def snapshot(self):
        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        self.k32.GlobalMemoryStatusEx(ctypes.byref(ms))
        total, avail = ms.ullTotalPageFile / GB, ms.ullAvailPageFile / GB
        n = commit = ws = peak = 0
        snap = self.k32.CreateToolhelp32Snapshot(0x2, 0)
        if snap not in (None, wintypes.HANDLE(-1).value):
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = self.k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                if pe.szExeFile.lower() == "cl.exe":
                    h = self.k32.OpenProcess(0x1000, False, pe.th32ProcessID)
                    if h:
                        pmc = PROCESS_MEMORY_COUNTERS()
                        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
                        if self.k32.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                            n, commit, ws = n + 1, commit + pmc.PagefileUsage, ws + pmc.WorkingSetSize
                            peak = max(peak, pmc.PagefileUsage)
                        self.k32.CloseHandle(h)
                ok = self.k32.Process32NextW(snap, ctypes.byref(pe))
            self.k32.CloseHandle(snap)
        return (time.monotonic(), total - avail, avail, n, commit / GB, ws / GB, peak / GB)

    def run(self):
        while not self.stop_flag.is_set():
            try:
                s = self.snapshot()
                self.samples.append(s)
                if self.mem_log and s[1] is not None:
                    line = f"{datetime.now():%H:%M:%S} cl={s[3]} ws={s[5]:.2f}GB commitFree={s[2]:.1f}GB"
                    with open(self.mem_log, "a", encoding="ascii") as lf:
                        lf.write(line + "\n")
            except Exception as e:
                self.samples.append((time.monotonic(), None, None, None, None, None, str(e)))
            self.stop_flag.wait(self.interval)

    def stats(self, t0, t1):
        rows = [s for s in self.samples if t0 <= s[0] <= t1 and s[1] is not None]
        if not rows:
            return {"samples": 0}
        return {"samples": len(rows),
                "min_commit_free_gb": round(min(r[2] for r in rows), 2),
                "max_commit_used_gb": round(max(r[1] for r in rows), 2),
                "max_cl_processes": max(r[3] for r in rows),
                "max_cl_commit_gb": round(max(r[4] for r in rows), 2),
                "max_cl_working_set_gb": round(max(r[5] for r in rows), 2),
                "max_single_cl_commit_gb": round(max(r[6] for r in rows), 2)}


# --------------------------------------------------------------------------- msbuild runner
class Runner:
    def __init__(self, project: Project, msbuild: str, out: Path):
        self.p, self.msbuild, self.out = project, msbuild, out
        out.mkdir(parents=True, exist_ok=True)
        self.invocations, self.lock, self.counter = [], threading.Lock(), 0

    def run(self, args, cwd, log_name):
        """Run msbuild through a response file; return (rc, wall, [(t_rel, line), ...])."""
        rsp = self.out / f"{log_name}.rsp"
        project_arg = f'"{self.p.path}"' if " " in str(self.p.path) else str(self.p.path)
        rsp.write_text("\n".join([project_arg] + args) + "\n", encoding="utf-8")
        log_path = self.out / f"{log_name}.log"
        lines, buf = [], b""
        t0 = time.monotonic()
        with open(log_path, "wb") as lf:
            proc = subprocess.Popen([self.msbuild, "@" + str(rsp)], cwd=str(cwd),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                t = time.monotonic() - t0
                lf.write(chunk)
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    lines.append((t, raw.decode("utf-8", "replace").rstrip("\r")))
            rc = proc.wait()
        return rc, time.monotonic() - t0, lines

    def compile(self, files, tag, wid, worker=True):
        with self.lock:
            self.counter += 1
            n = self.counter
        args = ["/nologo", "/v:m", "/nr:false", "/m:1",
                f"/p:Configuration={self.p.cfg}", f"/p:Platform={self.p.plat}",
                "/p:BuildProjectReferences=false",
                "/t:MakeDirsForCl;ClCompile",
                '/p:SelectedFiles="%s"' % ";".join(files)]
        if worker:
            args.append("/p:SelectedFilesBuildPCH=false")
        rc, wall, lines = self.run(args, self.p.dir, f"cl-{tag}-w{wid}-{n:04d}")
        seen, errors = [], []
        for t, text in lines:
            m = FILE_RE.match(text)
            if m:
                seen.append((m.group(1), t))
                continue
            e = ERR_RE.search(text)
            if e:
                errors.append((e.group(1), e.group(2).strip()[:160]))
        pch_seen = [s for s in seen if s[0].startswith("cmake_pch")]
        seen = [s for s in seen if not s[0].startswith("cmake_pch")]
        durations = []
        for i, (name, t) in enumerate(seen):
            end = seen[i + 1][1] if i + 1 < len(seen) else wall
            durations.append({"file": name, "start": round(t, 2), "seconds": round(end - t, 2)})
        inv = {"tag": tag, "worker": wid, "requested": len(files), "seen": len(seen), "rc": rc,
               "wall": round(wall, 2), "batch": list(files),
               "first_file_after": round(seen[0][1], 2) if seen else None,
               "tail_after_last_file": round(wall - seen[-1][1], 2) if seen else None,
               "pch_compiled": bool(pch_seen),
               "files": durations, "errors": [{"code": c, "msg": m} for c, m in errors],
               "memory_errors": sorted({c for c, _ in errors if c in MEMORY_ERRORS})}
        with self.lock:
            self.invocations.append(inv)
        return inv


RETRY_ERRORS = {"MSB6003", "MSB6006", "MSB3401", "MSB3402"}
STAGGER = env_float("BUILD_STAGGER", 2.0)


def needs_retry(inv):
    if inv["rc"] == 0:
        return False
    if inv["memory_errors"]:
        return True
    return any(e["code"] in RETRY_ERRORS or "tlog" in e["msg"].lower() for e in inv["errors"])


def run_pool(runner, files, workers, batch, tag, retry=True):
    chunks = [files[i:i + batch] for i in range(0, len(files), batch)]
    q = queue.Queue()
    for c in chunks:
        q.put(c)
    invs, lock = [], threading.Lock()
    t0 = time.monotonic()

    def worker(wid):
        if wid and STAGGER > 0:
            time.sleep(wid * STAGGER)
        while True:
            try:
                chunk = q.get_nowait()
            except queue.Empty:
                return
            inv = runner.compile(chunk, tag, wid)
            with lock:
                invs.append(inv)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if retry:
        for inv in [i for i in invs if needs_retry(i)]:
            log(f"  retry {len(inv['batch'])} files after {sorted({e['code'] for e in inv['errors']})}")
            inv2 = runner.compile(inv["batch"], tag + "-retry", 0)
            inv2["retries"] = True
            with lock:
                invs.append(inv2)
    return invs, time.monotonic() - t0


def sln_targets(build_dir: Path):
    names = set()
    for sln in build_dir.glob("*.sln"):
        for line in sln.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r'^Project\("\{[^}]+\}"\)\s*=\s*"([^"]+)"', line)
            if m:
                names.add(m.group(1))
    return names


def patch_mp(project_path: Path, cfg: str = "Release", plat: str = "x64"):
    """One cl.exe child per MSBuild instance (/MP1) and /FS (several MSBuild
    instances share the program database; /MP with several processes implies
    /FS, /MP1 does not). CMake maps a bare /MP to
    <MultiProcessorCompilation>true</MultiProcessorCompilation>; both forms
    are handled."""
    text = project_path.read_text(encoding="utf-8")
    res = {"multi_processor_compilation": 0, "mp_text": 0, "additional_options_inserted": False}
    text, res["multi_processor_compilation"] = re.subn(
        r"(<MultiProcessorCompilation>)true(</MultiProcessorCompilation>)", r"\1false\2", text, flags=re.I)
    text, res["mp_text"] = re.subn(r"(?<![\w/])/MP(?![\w/])", "/MP1 /FS ", text)
    if not res["mp_text"]:
        cond = re.escape("'$(Configuration)|$(Platform)'=='%s|%s'" % (cfg, plat))
        m = re.search(r'(<ItemDefinitionGroup[^>]*Condition="' + cond + r'"[^>]*>)(\s*)(<ClCompile[^>]*>)', text)
        if m:
            if m.group(3).endswith("/>"):
                tag = "<ClCompile><AdditionalOptions>/MP1 /FS %(AdditionalOptions)</AdditionalOptions></ClCompile>"
                text = text[:m.start(3)] + tag + text[m.end(3):]
            else:
                end = text.find("</ClCompile>", m.end(3))
                block = text[m.end(3):end if end > 0 else m.end(3)]
                if "<AdditionalOptions>" in block:
                    block2 = block.replace("<AdditionalOptions>", "<AdditionalOptions>/MP1 /FS ", 1)
                else:
                    block2 = "<AdditionalOptions>/MP1 /FS %(AdditionalOptions)</AdditionalOptions>" + block
                text = text[:m.start(3)] + m.group(3) + block2 + (text[end:] if end > 0 else "")
            res["additional_options_inserted"] = True
    res["fs_present"] = "/FS" in text
    res["mp_bare_left"] = len(re.findall(r"(?<![\w/])/MP(?![\w])", text))
    res["mp_true_left"] = len(re.findall(r"<MultiProcessorCompilation>true", text, flags=re.I))
    if text != project_path.read_text(encoding="utf-8"):
        project_path.write_text(text, encoding="utf-8")
    return res


def load_table(path: Path):
    rows = []
    if path.exists():
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                r["seconds"], r["index"] = float(r["seconds"]), int(r["index"])
                rows.append(r)
    return [r for r in rows if not r["file"].startswith("cmake_pch")]


def align(table_names, list_names):
    sm = difflib.SequenceMatcher(None, table_names, list_names, autojunk=False)
    pos = {}
    for i, j, n in sm.get_matching_blocks():
        for k in range(n):
            pos[i + k] = j + k
    return pos


def summarize(invs, wall):
    files = [f for inv in invs for f in inv["files"]]
    failed_inv = [inv for inv in invs if inv["rc"] != 0 and not inv.get("retries") and not any(
        r.get("retries") and r["rc"] == 0 and r["batch"] == inv["batch"] for r in invs)]
    med = lambda xs: (sorted(xs)[len(xs) // 2] if xs else None)
    return {
        "invocations": len(invs), "compiled": len({f["file"] for f in files}),
        "compile_seconds": round(sum(f["seconds"] for f in files), 1),
        "failed_invocations": len(failed_inv),
        "retried": sum(1 for inv in invs if inv.get("retries")),
        "error_codes": sorted({e["code"] for inv in failed_inv for e in inv["errors"]}),
        "memory_errors": [e for inv in invs if not inv.get("retries") for e in inv["errors"]
                          if e["code"] in MEMORY_ERRORS][:20],
        "failed": bool(failed_inv),
        "invocation_tail_median": med([inv["tail_after_last_file"] for inv in invs if inv["tail_after_last_file"] is not None]),
        "startup_median": med([inv["first_file_after"] for inv in invs if inv["first_file_after"] is not None]),
        "per_invocation": [{k: v for k, v in inv.items() if k not in ("files", "batch")} for inv in invs],
        "per_file": files,
    }


def find_msbuild(explicit):
    candidates = [explicit] if explicit else []
    if os.environ.get("VSINSTALLDIR"):
        candidates.append(os.path.join(os.environ["VSINSTALLDIR"], "MSBuild", "Current", "Bin", "MSBuild.exe"))
    vswhere = os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                           "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if os.path.exists(vswhere):
        try:
            out = subprocess.run([vswhere, "-latest", "-products", "*", "-requires", "Microsoft.Component.MSBuild",
                                  "-find", r"MSBuild\**\Bin\MSBuild.exe"], capture_output=True, text=True, timeout=30)
            candidates += [l.strip() for l in out.stdout.splitlines() if l.strip()]
        except Exception:
            pass
    if shutil.which("msbuild"):
        candidates.append(shutil.which("msbuild"))
    for c in candidates:
        if c and os.path.exists(c):
            return c
    sys.exit("MSBuild.exe not found; set BUILD_MSBUILD")


def main():
    t_build = Path(env("TBUILD", "."))
    repo_name = env("REPO_NAME", "")
    default_project = t_build / repo_name / "out" / "Telegram" / "Telegram.vcxproj" if repo_name else HERE / "Telegram.vcxproj"
    project_path = Path(env("BUILD_PROJECT", str(default_project)))
    cfg, plat = env("BUILD_CONFIG", "Release"), env("BUILD_PLATFORM", "x64")
    out_dir = Path(env("BUILD_OUT", str(t_build / "build-report")))
    out_dir.mkdir(parents=True, exist_ok=True)
    phases = [p for p in env("BUILD_PHASES", "deps,pch,body,tail,state,final").split(",") if p]
    workers, batch = env_int("BUILD_WORKERS", 4), env_int("BUILD_BATCH", 24)
    tail_batch = env_int("TAIL_BATCH", 12)
    table = load_table(Path(env("BUILD_TIMES", str(HERE / "per_file_compile_times.csv"))))
    msbuild = find_msbuild(env("BUILD_MSBUILD", None))

    report = {"started": datetime.now().isoformat(timespec="seconds"), "phases": {}, "project": str(project_path),
              "msbuild": msbuild, "workers": workers, "batch": batch}
    log(f"project: {project_path}")
    if not project_path.exists():
        sys.exit("vcxproj not found")
    project = Project(project_path, cfg, plat)
    compile_list = project.compile_list()
    pch = project.pch_item()
    report["compile_list_size"] = len(compile_list)
    report["project_references"] = project.refs
    log(f"configurations: {project.configs} | ClCompile items {len(project.items)} -> compile list {len(compile_list)}")

    # ---- body/tail split (same alignment as the probe; CSV optional) ----
    table_names = [r["file"] for r in table]
    list_names = [basename(i) for i in compile_list]
    pos = align(table_names, list_names) if table else {}
    for i, r in enumerate(table):
        r["pos"] = pos.get(i)
    matched = [r for r in table if r["pos"] is not None]
    aligned = len(matched) >= 0.9 * len(table) if table else False
    report["table_aligned"] = aligned
    hits = [r["pos"] for r in table if r["file"] == TAIL_ANCHOR and r["pos"] is not None]
    if not hits:
        hits = [i for i, n in enumerate(list_names) if n == TAIL_ANCHOR]
    cut = hits[-1] if hits else int(len(compile_list) * 0.94)
    used_pos = set(pos.values())
    unmatched = [r for r in table if r["pos"] is None]
    by_name = {}
    for k, n in enumerate(list_names):
        if k not in used_pos:
            by_name.setdefault(n, []).append(k)
    for r in unmatched:
        cands = by_name.get(r["file"])
        if cands:
            r["pos"] = cands.pop(0)
    anchor_row = next((i for i, r in enumerate(table) if r["file"] == TAIL_ANCHOR), len(table))
    tail_rows = [r for r in table[anchor_row:] if r["pos"] is not None]
    tail_list = [compile_list[r["pos"]] for r in tail_rows]
    if not tail_list:
        # No serial table: fall back to vcxproj order from the anchor onward.
        tail_list = [c for c in compile_list if basename(c) == TAIL_ANCHOR]
        ai = compile_list.index(tail_list[0]) if tail_list else cut
        tail_list = compile_list[ai:]
    tail_set = set(tail_list)
    body_list = [c for c in compile_list if c not in tail_set]
    report.update({"body_files": len(body_list), "tail_files": len(tail_list),
                   "tail_start_file": list_names[cut] if cut < len(list_names) else None})
    log(f"split: body {len(body_list)} files, tail {len(tail_list)} files (anchor {report['tail_start_file']})")

    runner = Runner(project, msbuild, out_dir / "logs")
    mem_log = os.environ.get("MEM_LOG")
    sampler = MemorySampler(1.0, mem_log)
    sampler.start()
    t_start = time.monotonic()
    state = {"failed": False}

    def timed(name, fn):
        if name not in phases:
            report["phases"][name] = {"skipped": True}
            return None
        log(f"=== phase {name} ===")
        t0 = time.monotonic()
        res = fn() or {}
        res["wall"] = round(time.monotonic() - t0, 1)
        res["memory"] = sampler.stats(t0, time.monotonic())
        report["phases"][name] = res
        log(f"phase {name}: {res['wall'] / 60:.1f} min | {json.dumps(res['memory'])}")
        if res.get("failed"):
            state["failed"] = True
        return res

    def phase_deps():
        cmake = shutil.which("cmake")
        build_dir = project.dir.parent
        targets = sln_targets(build_dir)
        names = []
        for ref in project.refs:
            n = Path(ref.replace("\\", "/")).stem
            if n in ("Telegram", "ZERO_CHECK", "ALL_BUILD") or n in names:
                continue
            if targets and n not in targets:
                continue
            names.append(n)
        res = {"targets": names, "build_dir": str(build_dir)}
        cmd = [cmake, "--build", str(build_dir), "--config", cfg, "--parallel", "3", "--target"] + names
        log(f"  deps: {len(names)} reference projects, bare /MP (log deps.log)")
        t0, done = time.monotonic(), 0
        with open(out_dir / "deps.log", "wb") as lf:
            p = subprocess.Popen(cmd, cwd=str(project.dir), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, bufsize=0)
            for raw in p.stdout:
                lf.write(raw)
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if ".vcxproj ->" in line:
                    done += 1
            rc = p.wait()
        res.update({"deps_rc": rc, "deps_wall": round(time.monotonic() - t0, 1), "projects_done": done})
        if rc != 0:
            res["failed"] = True
            return res
        args = ["/nologo", "/v:m", "/nr:false", "/m:1", "/t:CustomBuild",
                f"/p:Configuration={cfg}", f"/p:Platform={plat}", "/p:BuildProjectReferences=false"]
        rc, wall, lines = runner.run(args, project.dir, "custom-steps")
        errs = [l for _, l in lines if ERR_RE.search(l)]
        ran = sum(1 for _, l in lines if "Performing Custom Build Tools" in l)
        missing = [i for i in compile_list if not project.abspath(i).exists()]
        res.update({"custom_rc": rc, "custom_wall": round(wall, 1), "custom_errors": [e[:160] for e in errs[:10]],
                    "custom_build_steps_run": ran, "missing_sources": missing[:20]})
        res["mp_patch"] = patch_mp(project_path, cfg, plat)
        mp = res["mp_patch"]
        log(f"  custom steps rc={rc} in {wall:.0f}s ({ran} ran), missing sources {len(missing)}")
        if missing or rc != 0 or mp["mp_bare_left"] or mp["mp_true_left"]:
            res["failed"] = True
        return res

    def phase_pch():
        res = {}
        if not pch:
            res["note"] = "no PCH item"
            return res
        pchf = project.abspath(pch["meta"].get("PrecompiledHeaderOutputFile", "")) if pch["meta"].get("PrecompiledHeaderOutputFile") else None
        objf = project.abspath(pch["meta"].get("ObjectFileName", "")) if pch["meta"].get("ObjectFileName") else None
        res["pch_file"] = str(pchf) if pchf else None
        if pchf and pchf.exists():
            pchf.unlink()
        if objf and objf.exists():
            objf.unlink()
        inv = runner.compile([compile_list[0]], "pch", 0, worker=False)
        rebuilt = bool(inv["pch_compiled"] or (pchf and pchf.exists()))
        res["first_invocation"] = {k: v for k, v in inv.items() if k != "files"}
        res["pch_rebuilt"] = rebuilt
        if rebuilt and pchf:
            res["pch_size_mb"] = round(pchf.stat().st_size / 2 ** 20, 1)
            inv2 = runner.compile([compile_list[1]], "pch2", 0)
            res["second_invocation"] = {k: v for k, v in inv2.items() if k != "files"}
            if inv2["rc"] != 0 or inv2["seen"] == 0:
                res["failed"] = True
        if inv["rc"] != 0 or not rebuilt:
            res["failed"] = True
        return res

    def phase_body():
        invs, wall = run_pool(runner, body_list, workers, batch, "body")
        res = summarize(invs, wall)
        res["workers"] = workers
        res["files"] = [basename(f) for f in body_list]
        return res

    def phase_tail():
        invs, wall = run_pool(runner, tail_list, 1, tail_batch, "tail")
        res = summarize(invs, wall)
        res["workers"] = 1
        res["files"] = [basename(f) for f in tail_list]
        return res

    items_by_id = {it["identity"]: it for it in project.items}

    def obj_path(identity):
        it = items_by_id[identity]
        meta = it["meta"].get("ObjectFileName", "")
        p = project.abspath(meta) if meta else project.int_dir() / (Path(identity).stem + ".obj")
        return Path(p)

    def compiled_identities():
        return {f for inv in runner.invocations if inv["rc"] == 0 and inv["seen"]
                for f in inv["batch"] if not project.is_pch(items_by_id.get(f, {"meta": {}}))}

    def phase_state():
        done = sorted(compiled_identities())
        res = {"compiled_files": len(done)}
        missing, total, unrecorded = [], 0, []
        cmd = project.int_dir() / f"{project.props.get('TargetName', 'Telegram')}.tlog" / "CL.command.1.tlog"
        raw = cmd.read_bytes() if cmd.exists() else b""
        text = (raw.decode("utf-16", errors="replace") if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
                else raw.decode("utf-8", errors="replace")).upper()
        for f in done:
            o = obj_path(f)
            if o.exists():
                total += o.stat().st_size
            else:
                missing.append(basename(f))
            if text and basename(f).upper() not in text:
                unrecorded.append(basename(f))
        res.update({"objs_found": len(done) - len(missing), "objs_missing": len(missing), "missing": missing[:20],
                    "obj_mb_total": round(total / 2 ** 20, 1), "tlog_file": str(cmd),
                    "tlog_unrecorded": len(unrecorded), "unrecorded": unrecorded[:20]})
        if missing:
            res["failed"] = True
        return res

    def phase_final():
        pending = [f for f in compile_list if f not in compiled_identities()]
        if pending:
            return {"skipped_reason": f"{len(pending)} of {len(compile_list)} files not compiled", "failed": True}
        args = ["/nologo", "/v:m", "/nr:false", "/m:1", "/t:Build",
                f"/p:Configuration={cfg}", f"/p:Platform={plat}", "/p:BuildProjectReferences=false"]
        rc, wall, lines = runner.run(args, project.dir, "final-build")
        errs = [l for _, l in lines if ERR_RE.search(l)]
        compiled = [m.group(1) for _, l in lines for m in [FILE_RE.match(l)] if m]
        outputs = [l.strip() for _, l in lines if " -> " in l and (".exe" in l or ".lib" in l or ".dll" in l)]
        res = {"rc": rc, "recompiled": compiled[:30], "recompiled_count": len(compiled),
               "outputs": outputs[-3:], "errors": [e[:160] for e in errs[:10]], "args": args}
        if rc != 0 or not outputs:
            res["failed"] = True
        return res

    timed("deps", phase_deps)
    if not report["phases"].get("deps", {}).get("failed"):
        timed("pch", phase_pch)
        timed("body", phase_body)
        timed("tail", phase_tail)
        timed("state", phase_state)
        timed("final", phase_final)
    else:
        log("deps phase failed; compile phases skipped")

    sampler.stop_flag.set()
    report["total_wall_min"] = round((time.monotonic() - t_start) / 60, 1)
    report["memory_all"] = sampler.stats(t_start, time.monotonic())
    report["failed"] = state["failed"]

    (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "invocations.json").write_text(json.dumps(runner.invocations, indent=1), encoding="utf-8")
    md = render_markdown(report)
    (out_dir / "report.md").write_text(md, encoding="utf-8")
    print("\n" + md)
    sys.exit(2 if state["failed"] else 0)


def render_markdown(r):
    lines = ["# Parallel production build", ""]
    lines.append(f"- project `{r['project']}`: {r.get('compile_list_size')} files, body {r.get('body_files')} / tail {r.get('tail_files')}")
    lines.append(f"- build wall {r.get('total_wall_min')} min; failed: {r.get('failed')}")
    lines.append("")
    lines.append("| phase | wall min | compiled | invocations | retried | max cl | cl commit GB | min free GB | notes |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for name, p in r["phases"].items():
        if p.get("skipped"):
            lines.append(f"| {name} | skipped | | | | | | | |")
            continue
        m = p.get("memory", {})
        notes = []
        if p.get("deps_wall"):
            mp = p.get("mp_patch", {})
            notes.append(f"deps {p['deps_wall'] / 60:.1f} min ({p.get('projects_done')} projects), missing {len(p.get('missing_sources', []))}, mp_bare_left={mp.get('mp_bare_left')}")
        if name == "pch":
            notes.append(f"PCH rebuilt={p.get('pch_rebuilt')} size={p.get('pch_size_mb')} MB")
        if name == "state":
            notes.append(f"objs {p.get('objs_found')}/{p.get('compiled_files')} present, {p.get('obj_mb_total')} MB; unrecorded {p.get('tlog_unrecorded')}")
        if name == "final":
            notes.append(p.get("skipped_reason") or f"rc={p.get('rc')} recompiled={p.get('recompiled_count')} outputs={p.get('outputs')}")
        if p.get("invocations"):
            notes.append(f"{p['invocations']} invocations, startup {p.get('startup_median')}s, tail {p.get('invocation_tail_median')}s")
        if p.get("error_codes"):
            notes.append("errors " + ",".join(p["error_codes"]))
        lines.append(f"| {name} | {p['wall'] / 60:.1f} | {p.get('compiled', '')} | {p.get('invocations', '')} | {p.get('retried', '')} | "
                     f"{m.get('max_cl_processes', '')} | {m.get('max_cl_commit_gb', '')} | {m.get('min_commit_free_gb', '')} | {'; '.join(notes)} |")
    lines.append("")
    if r.get("memory_all"):
        lines.append("## Overall memory")
        lines += [f"- {k}: {v}" for k, v in r["memory_all"].items()]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
