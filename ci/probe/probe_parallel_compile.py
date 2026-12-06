#!/usr/bin/env python3
"""Parallel single-file compile probe for Telegram Desktop on the 4 vCPU / 16 GB runner.

Mechanism (Microsoft.CppBuild.targets, target SelectClCompile): passing
/p:SelectedFiles="a;b;c" makes MSBuild compile exactly those ClCompile items
(matched by Identity, i.e. the Include string written in the vcxproj). The selected
items keep their own metadata. Three properties shape it:
  /p:SelectedFilesBuildPCH=false  the PCH item is not added to the list, so a worker
                                  never rebuilds it (otherwise one instance failing to
                                  save its tracker log makes the others rebuild it at once).
  an empty selection is a full compile: the list is only replaced when something was
                                  selected (line 202), so SelectedFiles is never used to
                                  skip compilation.
  the link takes its objects from the ClCompile items of the same build, so the
                                  final step cannot be a SelectedFiles build; it is the
                                  ordinary Build, which skips all files through the
                                  tracker logs the workers wrote.
Four SelectedFiles invocations in parallel give four compilers; the normal build
with /MP1 gives one.

Phases (PROBE_PHASES, comma separated):
  deps    build every ProjectReference of Telegram.vcxproj with bare /MP (the main
          project stays untouched), then run the main project's CustomBuild target
          alone (qrc rules, CMakeLists.txt); finally patch the vcxproj so each
          compiler handles one file: <MultiProcessorCompilation>true -> false and
          /MP1 /FS in the ClCompile definition (/MP text -> /MP1 /FS when present).
  pch     delete the PCH and compile one file: the PCH must be rebuilt first, and
          a worker must then be able to use it without rebuilding it.
  single  one file alone (per-invocation overhead, SelectedFiles matching).
  batch   a small batch on one worker (serial baseline measured by the driver).
  body4   stratified sample of the body (everything before window/section_widget.cpp),
          4 workers pulling batches in list order.
  body2   another sample, 2 workers.
  body1   another sample, 1 worker.
  stress4 the four heaviest body files, one per worker (peak memory).
  tail1   the heaviest tail files (window/section_widget.cpp .. end) on one worker.
  state   every compiled file has an object and a record in CL.command.1.tlog.
  final   the ordinary Build without SelectedFiles: nothing may be compiled, and
          the link must consume every object (skipped unless everything was compiled).

Report: $PROBE_OUT/report.json, report.md, logs/. Serial reference times come from
per_file_compile_times.csv next to this script (the /MP1 build of 2026-12-05).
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
NONE_FILE = "__probe_none__"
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
        """Identities of the custom build / MIDL items: with SelectedFiles set, MSBuild
        removes every CustomBuild and Midl item that is not selected
        (Microsoft.CppBuild.targets, SelectCustomBuild/SelectMidl), so the generated
        sources only get produced when these names are in the list."""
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
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD), ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class MemorySampler(threading.Thread):
    """Once a second: system commit headroom and the cl.exe population."""

    def __init__(self, interval=1.0):
        super().__init__(daemon=True)
        self.interval, self.samples, self.stop_flag = interval, [], threading.Event()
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
                self.samples.append(self.snapshot())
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
            proc = subprocess.Popen([self.msbuild, "@" + str(rsp)], cwd=str(cwd), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, bufsize=0)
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
        """Compile exactly `files` through SelectedFiles.
        worker=True (production body/tail instances): SelectedFilesBuildPCH=false, so this
                     instance never rebuilds the PCH. Without it, one instance failing to
                     save its tracker log (MSB6003, two instances finishing in the same
                     instant) leaves the PCH record damaged and the other instances all
                     rebuild the PCH at once (C1083).
        worker=False: build the PCH in this instance (phase pch).
        Tracking stays on unless PROBE_TRACKING=0: the final step is the ordinary Build
        without SelectedFiles, and it skips the 1074 files only because the tracker logs
        record them (the link takes its objects from the ClCompile items of that build,
        so a SelectedFiles build can never be the final step). A lost tlog entry costs
        one recompiled file there, nothing worse."""
        with self.lock:
            self.counter += 1
            n = self.counter
        args = ["/nologo", "/v:m", "/nr:false", "/m:1",
                f"/p:Configuration={self.p.cfg}", f"/p:Platform={self.p.plat}",
                "/p:BuildProjectReferences=false",
                "/t:MakeDirsForCl;ClCompile",  # ClCompile alone does not create the object directories
                '/p:SelectedFiles="%s"' % ";".join(files)]
        if worker and not TRACKING:
            args.append("/p:TrackFileAccess=false")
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
        # The PCH item is compiled by whichever invocation finds it out of date; it
        # is not one of the requested files, so keep its time apart.
        pch_seen = [s for s in seen if s[0].startswith("cmake_pch")]
        seen = [s for s in seen if not s[0].startswith("cmake_pch")]
        durations = []
        for i, (name, t) in enumerate(seen):
            end = seen[i + 1][1] if i + 1 < len(seen) else wall
            durations.append({"file": name, "start": round(t, 2), "seconds": round(end - t, 2)})
        inv = {"tag": tag, "worker": wid, "requested": len(files), "seen": len(seen), "rc": rc, "wall": round(wall, 2),
               "batch": list(files),
               "first_file_after": round(seen[0][1], 2) if seen else None,
               "tail_after_last_file": round(wall - seen[-1][1], 2) if seen else None,
               "pch_compiled": bool(pch_seen),
               "pch_seconds": round((seen[0][1] if seen else wall) - pch_seen[0][1], 2) if pch_seen else None,
               "files": durations, "errors": [{"code": c, "msg": m} for c, m in errors],
               "memory_errors": sorted({c for c, _ in errors if c in MEMORY_ERRORS})}
        with self.lock:
            self.invocations.append(inv)
        return inv


RETRY_ERRORS = {"MSB6003", "MSB6006", "MSB3401", "MSB3402"}  # tracker / tlog collisions between instances
STAGGER = env_float("PROBE_STAGGER", 3.0)  # seconds between the first launch of each worker
TRACKING = env_int("PROBE_TRACKING", 1) == 1  # workers write tracker logs (see Runner.compile)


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
        # Every MSBuild instance rewrites <project>.lastbuildstate when it starts
        # (InitializeBuildStatus); instances launched in the same instant can collide on it.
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
    # Instances that hit each other (tracker log write, memory) get their batch once more, alone.
    if retry:
        for inv in [i for i in invs if needs_retry(i)]:
            log(f"  retry {len(inv['batch'])} files after {sorted({e['code'] for e in inv['errors']})}")
            inv2 = runner.compile(inv["batch"], tag + "-retry", 0)
            inv2["retries"] = True
            with lock:
                invs.append(inv2)
    return invs, time.monotonic() - t0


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
        "memory_errors": [e for inv in invs if not inv.get("retries") for e in inv["errors"] if e["code"] in MEMORY_ERRORS][:20],
        "failed": bool(failed_inv),
        "invocation_tail_median": med([inv["tail_after_last_file"] for inv in invs if inv["tail_after_last_file"] is not None]),
        "startup_median": med([inv["first_file_after"] for inv in invs if inv["first_file_after"] is not None]),
        "per_invocation": [{k: v for k, v in inv.items() if k not in ("files", "batch")} for inv in invs],
        "per_file": files,
    }


# --------------------------------------------------------------------------- helpers
def load_table(path: Path):
    rows = []
    if path.exists():
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                r["seconds"], r["index"] = float(r["seconds"]), int(r["index"])
                rows.append(r)
    return [r for r in rows if not r["file"].startswith("cmake_pch")]


def align(table_names, list_names):
    """Map table rows (in order) to positions in the vcxproj list. Tolerates items that
    exist on only one side (files added/removed between branches, excluded items)."""
    sm = difflib.SequenceMatcher(None, table_names, list_names, autojunk=False)
    pos = {}
    for i, j, n in sm.get_matching_blocks():
        for k in range(n):
            pos[i + k] = j + k
    return pos


def stratified_sample(rows, target_seconds, strata=16, seed=0):
    """Cover the range evenly: split into strata of equal file count, take a contiguous
    run from each until ~its share of target_seconds is used. Keeps project order.
    Different seeds start at different offsets so several samples stay disjoint."""
    n = len(rows)
    if not n:
        return []
    bounds = [int(n * i / strata) for i in range(strata + 1)]
    per = target_seconds / min(strata, n)
    picked = []
    for si in range(strata):
        seg = rows[bounds[si]:bounds[si + 1]]
        if not seg:
            continue
        off, acc = (si * 7 + seed * (len(seg) // 3)) % len(seg), 0.0
        for k in range(len(seg)):
            r = seg[(off + k) % len(seg)]
            picked.append(r)
            acc += r["seconds"]
            if acc >= per * 0.85:
                break
    picked.sort(key=lambda r: r["index"])
    return picked


def sample_to(rows, target_seconds, seed=0):
    """stratified_sample with the target adjusted until the realized serial time is
    within +25% of the target (heavy files make a stratum overshoot)."""
    t = target_seconds
    s = []
    for _ in range(5):
        s = stratified_sample(rows, t, seed=seed)
        got = sum(r["seconds"] for r in s)
        if not s or got <= target_seconds * 1.25 or t < 1:
            return s
        t *= target_seconds / got * 0.9
    return s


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
    if env_int("PROBE_DRY_RUN", 0) == 1:
        return "MSBuild.exe"
    sys.exit("MSBuild.exe not found; set PROBE_MSBUILD")


def sln_targets(build_dir: Path):
    names = set()
    for sln in build_dir.glob("*.sln"):
        for line in sln.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r'^Project\("\{[^}]+\}"\)\s*=\s*"([^"]+)"', line)
            if m:
                names.add(m.group(1))
    return names


def patch_mp(project_path: Path, cfg: str = "Release", plat: str = "x64"):
    """One cl.exe child per MSBuild instance (/MP1) and /FS (compilers from several
    MSBuild instances share the program database; /MP with several processes implies
    /FS, /MP1 does not).
    CMake maps a bare /MP from the compile options to
    <MultiProcessorCompilation>true</MultiProcessorCompilation>, and MSBuild then
    passes /MP = one child per logical CPU; a numbered /MPn stays in AdditionalOptions.
    Both forms are handled. Returns a dict for the report."""
    text = project_path.read_text(encoding="utf-8")
    res = {"multi_processor_compilation": 0, "mp_text": 0, "additional_options_inserted": False}
    text, res["multi_processor_compilation"] = re.subn(
        r"(<MultiProcessorCompilation>)true(</MultiProcessorCompilation>)", r"\1false\2", text, flags=re.I)
    text, res["mp_text"] = re.subn(r"(?<![\w/])/MP(?![\w/])", "/MP1 /FS ", text)
    if not res["mp_text"]:
        # no /MP text to rewrite: add the numbered form to the ClCompile definition of
        # this configuration (harmless where nothing else sets /MP)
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
    res["additional_options_lines"] = [l[:300] for l in re.findall(r"<AdditionalOptions>.*?</AdditionalOptions>", text, flags=re.S)[:10]]
    m = re.search(r"<ItemDefinitionGroup[^>]*Condition=\"[^\"]*" + re.escape(cfg) + r"\|" + re.escape(plat) + r"[^>]*>\s*<ClCompile[^>]*>", text)
    res["cl_block_head"] = text[m.start():m.start() + 700] if m else None
    return res


# --------------------------------------------------------------------------- main
def main():
    t_build = Path(env("TBUILD", "."))
    repo_name = env("REPO_NAME", "")
    default_project = t_build / repo_name / "out" / "Telegram" / "Telegram.vcxproj" if repo_name else HERE / "Telegram.vcxproj"
    project_path = Path(env("PROBE_PROJECT", str(default_project)))
    cfg, plat = env("PROBE_CONFIG", "Release"), env("PROBE_PLATFORM", "x64")
    out_dir = Path(env("PROBE_OUT", str(t_build / "probe")))
    out_dir.mkdir(parents=True, exist_ok=True)
    phases = [p for p in env("PROBE_PHASES", "deps,pch,single,batch,body4,body2,body1,stress4,tail1,state,final").split(",") if p]
    workers, batch = env_int("PROBE_WORKERS", 4), env_int("PROBE_BATCH", 12)
    budget = env_float("PROBE_BUDGET_MIN", 15.0)  # wall minutes for body4 + body2 + body1
    dry = env_int("PROBE_DRY_RUN", 0) == 1
    table = load_table(Path(env("PROBE_TIMES", str(HERE / "per_file_compile_times.csv"))))
    msbuild = find_msbuild(env("PROBE_MSBUILD", None))

    report = {"started": datetime.now().isoformat(timespec="seconds"), "phases": {}, "project": str(project_path),
              "msbuild": msbuild, "budget_min": budget, "workers": workers, "batch": batch}
    log(f"project: {project_path}")
    if not project_path.exists():
        sys.exit("vcxproj not found")
    project = Project(project_path, cfg, plat)
    compile_list = project.compile_list()
    pch = project.pch_item()
    report["configurations"] = project.configs
    report["compile_list_size"] = len(compile_list)
    report["include_form_sample"] = compile_list[:3]
    report["project_references"] = project.refs
    log(f"configurations: {project.configs} | ClCompile items {len(project.items)} -> compile list {len(compile_list)}")
    log(f"Include form: {compile_list[:2]}")

    # Align the compile list with the serial table (basenames, in order). Items on one
    # side only are tolerated. r["pos"] = position in the compile list, None if unmatched.
    table_names = [r["file"] for r in table]
    list_names = [basename(i) for i in compile_list]
    pos = align(table_names, list_names) if table else {}
    for i, r in enumerate(table):
        r["pos"] = pos.get(i)
    matched_rows = [r for r in table if r["pos"] is not None]
    aligned = len(matched_rows) >= 0.9 * len(table) if table else False
    report["table_aligned"] = aligned
    report["table_rows"] = len(table)
    report["table_matched_rows"] = len(matched_rows)
    report["list_extra_items"] = [list_names[k] for k in range(len(list_names)) if k not in set(pos.values())][:30]
    report["table_unmatched_rows"] = [r["file"] for r in table if r["pos"] is None][:30]
    # Tail boundary: last file named section_widget.cpp, in compile (log) order.
    hits = [r["pos"] for r in table if r["file"] == TAIL_ANCHOR and r["pos"] is not None]
    if not hits:
        hits = [i for i, n in enumerate(list_names) if n == TAIL_ANCHOR]
    cut = hits[-1] if hits else int(len(compile_list) * 0.94)
    report["cut_source"] = "table anchor" if hits else "fallback 94%"
    # The compile order of the log is not the item order of the vcxproj (at the end of
    # the project seven files sit in a different relative order). Rows the alignment
    # could not place are assigned by name to the list items not used yet, so every
    # file lands on the side of the boundary its log position says.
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
    report["order_differs_from_vcxproj"] = [r["file"] for r in unmatched][:30]
    report["table_unplaced_rows"] = [r["file"] for r in table if r["pos"] is None][:30]
    anchor_row = next((i for i, r in enumerate(table) if r["file"] == TAIL_ANCHOR), len(table))
    body_rows = [r for r in table[:anchor_row] if r["pos"] is not None]
    tail_rows = [r for r in table[anchor_row:] if r["pos"] is not None]
    tail_list = [compile_list[r["pos"]] for r in tail_rows]
    tail_set = set(tail_list)
    body_list = [c for c in compile_list if c not in tail_set]
    report.update({"cut_index": cut, "body_files": len(body_list), "tail_files": len(tail_list),
                   "tail_start_file": list_names[cut] if cut < len(list_names) else None,
                   "body_serial_min": round(sum(r["seconds"] for r in body_rows) / 60, 1),
                   "tail_serial_min": round(sum(r["seconds"] for r in tail_rows) / 60, 1)})
    log(f"cut at #{cut + 1} {report['tail_start_file']}: body {len(body_list)} files / {report['body_serial_min']} min serial, "
        f"tail {len(tail_list)} files / {report['tail_serial_min']} min serial")

    # Sample sizing: budget = wall minutes for the body/stress phases (deps and the
    # tail are fixed cost). body4 at ~2.2x, body2 at ~1.9x, body1 at 1x.
    sample4 = sample_to(body_rows, budget * 0.55 * 60 * 2.2, seed=0) if body_rows else []
    sample2 = sample_to(body_rows, budget * 0.25 * 60 * 1.9, seed=1) if body_rows else []
    sample1 = sample_to(body_rows, budget * 0.07 * 60, seed=2) if body_rows else []
    used = {r["index"] for r in sample4}
    sample2 = [r for r in sample2 if r["index"] not in used]
    used |= {r["index"] for r in sample2}
    sample1 = [r for r in sample1 if r["index"] not in used]
    if body_rows:
        files4 = [compile_list[r["pos"]] for r in sample4]
        files2 = [compile_list[r["pos"]] for r in sample2]
        files1 = [compile_list[r["pos"]] for r in sample1]
        heavy = sorted(body_rows, key=lambda r: -r["seconds"])[:workers]
        files_heavy = [compile_list[r["pos"]] for r in heavy]
    else:
        k4, k2, k1 = max(4, len(body_list) // 8), max(2, len(body_list) // 16), max(1, len(body_list) // 32)
        files4, files2, files1 = body_list[:k4], body_list[k4:k4 + k2], body_list[k4 + k2:k4 + k2 + k1]
        files_heavy, heavy = body_list[-workers:], []
    # Tail: all of it, or only the N heaviest (PROBE_TAIL=N). The two heaviest are
    # settings_main.cpp and window_themes_cloud_list.cpp, both from the region where
    # the 4-way runs died, so they double as the "tail compiles one at a time" check.
    tail_mode = env("PROBE_TAIL", "2")
    tail_rows_sel = tail_rows
    if tail_mode != "all" and tail_rows:
        n_tail = int(tail_mode)
        tail_rows_sel = sorted(tail_rows, key=lambda r: -r["seconds"])[:n_tail]
        tail_rows_sel.sort(key=lambda r: r["index"])
        tail_list = [compile_list[r["pos"]] for r in tail_rows_sel]
    sm = lambda rows: round(sum(r["seconds"] for r in rows) / 60, 1)
    plan = {"body4": {"files": len(files4), "serial_min": sm(sample4), "workers": workers},
            "body2": {"files": len(files2), "serial_min": sm(sample2), "workers": 2},
            "body1": {"files": len(files1), "serial_min": sm(sample1), "workers": 1},
            "stress4": {"files": [basename(f) for f in files_heavy], "serial_min": sm(heavy)},
            "tail1": {"files": len(tail_list), "serial_min": sm(tail_rows_sel), "workers": 1}}
    report["plan"] = plan
    log("plan: " + json.dumps(plan))
    if dry:
        (out_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        log("dry run: nothing executed")
        return

    runner = Runner(project, msbuild, out_dir / "logs")
    sampler = MemorySampler(1.0)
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
        build_dir = project.dir.parent  # out/
        targets = sln_targets(build_dir)
        names = []
        for ref in project.refs:
            n = Path(ref.replace("\\", "/")).stem
            if n in ("Telegram", "ZERO_CHECK", "ALL_BUILD") or n in names:
                continue
            if targets and n not in targets:
                log(f"  reference {n} is not in the solution, skipped")
                continue
            names.append(n)
        res = {"targets": names, "build_dir": str(build_dir)}
        cmd = [cmake, "--build", str(build_dir), "--config", cfg, "--parallel", "3", "--target"] + names
        log(f"  deps: cmake --build --target {len(names)} projects with bare /MP (log deps.log)")
        t0, done = time.monotonic(), 0
        with open(out_dir / "deps.log", "wb") as lf:
            p = subprocess.Popen(cmd, cwd=str(project.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
            for raw in p.stdout:
                lf.write(raw)
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if ".vcxproj ->" in line:
                    done += 1
                    log(f"  [{time.monotonic() - t0:5.0f}s] {line.strip()[:110]}")
            rc = p.wait()
        res.update({"deps_rc": rc, "deps_wall": round(time.monotonic() - t0, 1), "projects_done": done})
        if rc != 0:
            res["failed"] = True
            return res
        # The main project's own custom steps (qrc_*.cpp rules, CMakeLists.txt) without
        # compiling or linking: invoking the CustomBuild target by name runs just those
        # items and their prerequisites (Microsoft.CppCommon.targets 193). /t:Build with
        # SelectedFiles would drag in the manifest and post-build steps without an exe.
        res["source_steps"] = project.source_steps()
        args = ["/nologo", "/v:m", "/nr:false", "/m:1", "/t:CustomBuild",
                f"/p:Configuration={cfg}", f"/p:Platform={plat}",
                "/p:BuildProjectReferences=false"]
        rc, wall, lines = runner.run(args, project.dir, "custom-steps")
        errs = [l for _, l in lines if ERR_RE.search(l)]
        ran = sum(1 for _, l in lines if "Performing Custom Build Tools" in l)
        res.update({"custom_rc": rc, "custom_wall": round(wall, 1), "custom_errors": [e[:160] for e in errs[:10]],
                    "custom_build_steps_run": ran})
        missing = [i for i in compile_list if not project.abspath(i).exists()]
        res["missing_sources"] = missing[:20]
        res["mp_patch"] = patch_mp(project_path, cfg, plat)
        mp = res["mp_patch"]
        log(f"  custom steps rc={rc} in {wall:.0f}s ({ran} ran), missing sources {len(missing)}; /MP patch: {json.dumps({k: v for k, v in mp.items() if k not in ('cl_block_head', 'additional_options_lines')})}")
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
        res["first_file"] = inv["files"]
        res["pch_rebuilt"] = rebuilt
        if rebuilt:
            m1 = pchf.stat().st_mtime
            # a worker instance (PCH excluded) must be able to use the PCH just built
            inv2 = runner.compile([compile_list[1]], "pch2", 0)
            res["second_invocation"] = {k: v for k, v in inv2.items() if k != "files"}
            res["second_file"] = inv2["files"]
            res["pch_rebuilt_again"] = pchf.stat().st_mtime > m1 + 0.5
            res["pch_size_mb"] = round(pchf.stat().st_size / 2 ** 20, 1)
            if inv2["rc"] != 0 or inv2["seen"] == 0:
                res["failed"] = True
        if inv["rc"] != 0 or not rebuilt:
            res["failed"] = True
        return res

    def phase_single():
        f = compile_list[2]
        inv = runner.compile([f], "single", 0)
        res = {k: v for k, v in inv.items() if k != "files"}
        res["file"] = f
        if inv["rc"] != 0 or inv["seen"] == 0:
            alt = str(project.abspath(f))
            log(f"  nothing compiled; retry with the absolute path form: {alt}")
            inv2 = runner.compile([alt], "single-alt", 0)
            res["absolute_path_form"] = {k: v for k, v in inv2.items() if k != "files"}
            res["failed"] = inv2["rc"] != 0 or inv2["seen"] == 0
        return res

    batch_files = compile_list[3:3 + batch]

    def phase_batch():
        invs, wall = run_pool(runner, batch_files, 1, batch, "batch")
        res = summarize(invs, wall)
        res["files"] = [basename(f) for f in batch_files]
        return res

    def make_body_phase(name, files, nworkers, serial_min):
        def fn():
            invs, wall = run_pool(runner, files, nworkers, batch, name)
            res = summarize(invs, wall)
            res.update({"workers": nworkers, "serial_min": serial_min})
            if serial_min and res["compiled"] and not res["failed"]:
                res["speedup_vs_serial_table"] = round(serial_min / (wall / 60), 2)
            res["files"] = [basename(f) for f in files]
            return res
        return fn

    def phase_tail():
        invs, wall = run_pool(runner, tail_list, 1, 6, "tail1")
        res = summarize(invs, wall)
        res.update({"workers": 1, "serial_min": plan["tail1"]["serial_min"]})
        if plan["tail1"]["serial_min"] and res["compiled"] and not res["failed"]:
            res["speedup_vs_serial_table"] = round(plan["tail1"]["serial_min"] / (wall / 60), 2)
        return res

    def obj_path(identity):
        it = items_by_id[identity]
        meta = it["meta"].get("ObjectFileName", "")
        p = project.abspath(meta) if meta else project.int_dir() / (Path(identity).stem + ".obj")
        return Path(p)

    def compiled_identities():
        return {f for inv in runner.invocations if inv["rc"] == 0 and inv["seen"]
                for f in inv["batch"] if not project.is_pch(items_by_id.get(f, {"meta": {}}))}

    def phase_state():
        # The lasting state of the parallel compile is the object files plus the
        # tracker records; the final Build relies on the records to skip the files.
        done = sorted(compiled_identities())
        res = {"compiled_files": len(done), "tracking": TRACKING}
        missing, total, unrecorded = [], 0, []
        cmd = project.int_dir() / f"{project.props.get('TargetName', 'Telegram')}.tlog" / "CL.command.1.tlog"
        raw = cmd.read_bytes() if cmd.exists() else b""  # tlogs are UTF-16
        text = (raw.decode("utf-16", errors="replace") if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
                else raw.decode("utf-8", errors="replace")).upper()
        for f in done:
            o = obj_path(f)
            if o.exists():
                total += o.stat().st_size
            else:
                missing.append(basename(f))
            if TRACKING and text and basename(f).upper() not in text:
                unrecorded.append(basename(f))
        res.update({"objs_found": len(done) - len(missing), "objs_missing": len(missing), "missing": missing[:20],
                    "obj_mb_total": round(total / 2 ** 20, 1), "tlog_file": str(cmd),
                    "tlog_unrecorded": len(unrecorded), "unrecorded": unrecorded[:20]})
        if missing:
            res["failed"] = True
        return res

    def phase_final():
        # The production build ends with the ordinary Build target, no SelectedFiles:
        # every file is already recorded in the tracker logs, so ClCompile skips all of
        # them and the build goes on to link and the post-build step. Only meaningful
        # once every file was compiled. (SelectedFiles cannot be used here: the link
        # takes its objects from the ClCompile items of the same build, so a build that
        # selected one file would link that object alone -- measured on the toy.)
        done = compiled_identities()
        pending = [f for f in compile_list if f not in done]
        if pending:
            return {"skipped_reason": f"{len(pending)} of {len(compile_list)} files not compiled in this probe"}
        args = ["/nologo", "/v:m", "/nr:false", "/m:1", "/t:Build",
                f"/p:Configuration={cfg}", f"/p:Platform={plat}", "/p:BuildProjectReferences=false"]
        rc, wall, lines = runner.run(args, project.dir, "final-build")
        errs = [l for _, l in lines if ERR_RE.search(l)]
        compiled = [m.group(1) for _, l in lines for m in [FILE_RE.match(l)] if m]
        outputs = [l.strip() for _, l in lines if " -> " in l and (".exe" in l or ".lib" in l or ".dll" in l)]
        res = {"rc": rc, "recompiled": compiled[:30], "recompiled_count": len(compiled), "outputs": outputs[-3:],
               "errors": [e[:160] for e in errs[:10]], "args": args}
        if rc != 0 or compiled or not outputs:
            res["failed"] = True
        return res

    items_by_id = {it["identity"]: it for it in project.items}
    timed("deps", phase_deps)
    if not report["phases"].get("deps", {}).get("failed"):
        timed("pch", phase_pch)
        timed("single", phase_single)
        timed("batch", phase_batch)
        timed("body4", make_body_phase("body4", files4, workers, plan["body4"]["serial_min"]))
        timed("body2", make_body_phase("body2", files2, 2, plan["body2"]["serial_min"]))
        timed("body1", make_body_phase("body1", files1, 1, plan["body1"]["serial_min"]))
        timed("stress4", make_body_phase("stress4", files_heavy, workers, plan["stress4"]["serial_min"]))
        timed("tail1", phase_tail)
        timed("state", phase_state)
        timed("final", phase_final)
    else:
        log("deps phase failed; compile phases skipped")

    sampler.stop_flag.set()
    report["total_wall_min"] = round((time.monotonic() - t_start) / 60, 1)
    report["memory_all"] = sampler.stats(t_start, time.monotonic())
    report["failed"] = state["failed"]

    # ---- projection for the production build
    ph, proj = report["phases"], {}
    if ph.get("deps", {}).get("deps_wall"):
        proj["deps_min"] = round(ph["deps"]["deps_wall"] / 60, 1)
    b4, b2, t1 = ph.get("body4", {}), ph.get("body2", {}), ph.get("tail1", {})
    if b4.get("speedup_vs_serial_table") and not b4.get("failed"):
        proj["body_speedup_4w"] = b4["speedup_vs_serial_table"]
        proj["body_min_4w"] = round(report["body_serial_min"] / b4["speedup_vs_serial_table"], 1)
    if b2.get("speedup_vs_serial_table") and not b2.get("failed"):
        proj["body_speedup_2w"] = b2["speedup_vs_serial_table"]
        proj["body_min_2w"] = round(report["body_serial_min"] / b2["speedup_vs_serial_table"], 1)
    t1 = ph.get("tail1", {})
    if t1.get("wall") and t1.get("serial_min") and t1.get("compiled"):
        # scale the measured tail sample up to the whole tail
        proj["tail_min_1w"] = round(report["tail_serial_min"] * (t1["wall"] / 60) / t1["serial_min"], 1)
        proj["tail_sample_serial_min"] = t1["serial_min"]
    proj["link_and_setup_min"] = 9  # 4 min link + ~5 min job setup, from the 2026-12-05 run
    if "body_min_4w" in proj and "tail_min_1w" in proj and "deps_min" in proj:
        proj["total_min_4w"] = round(proj["deps_min"] + proj["body_min_4w"] + proj["tail_min_1w"] + 9, 1)
        proj["total_min_2w"] = round(proj["deps_min"] + proj.get("body_min_2w", proj["body_min_4w"]) + proj["tail_min_1w"] + 9, 1)
    proj["current_total_min"] = 203  # 2026-12-05 run: 198.6 min build step + setup
    report["projection"] = proj

    (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "invocations.json").write_text(json.dumps(runner.invocations, indent=1), encoding="utf-8")
    md = render_markdown(report)
    (out_dir / "report.md").write_text(md, encoding="utf-8")
    print("\n" + md)
    sys.exit(2 if state["failed"] else 0)


def render_markdown(r):
    lines = ["# Parallel compile probe", ""]
    lines.append(f"- project `{r['project']}`: {r.get('compile_list_size')} files, cut at #{(r.get('cut_index') or 0) + 1} `{r.get('tail_start_file')}`")
    lines.append(f"- body {r.get('body_files')} files / {r.get('body_serial_min')} min serial; tail {r.get('tail_files')} files / {r.get('tail_serial_min')} min serial; table aligned: {r.get('table_aligned')}")
    lines.append(f"- probe wall {r.get('total_wall_min')} min; failed: {r.get('failed')}")
    lines.append("")
    lines.append("| phase | wall min | compiled | speedup vs table | max cl | cl commit GB | min free commit GB | notes |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for name, p in r["phases"].items():
        if p.get("skipped"):
            lines.append(f"| {name} | skipped | | | | | | |")
            continue
        m = p.get("memory", {})
        notes = []
        if p.get("deps_wall"):
            mp = p.get("mp_patch", {})
            notes.append(f"deps {p['deps_wall'] / 60:.1f} min ({p.get('projects_done')} projects), custom steps {p.get('custom_wall', 0)}s, /MP patch {json.dumps({k: v for k, v in mp.items() if k != 'cl_block_head'})}, missing {len(p.get('missing_sources', []))}")
        if name == "pch":
            notes.append(f"PCH rebuilt={p.get('pch_rebuilt')} rebuilt_again={p.get('pch_rebuilt_again')} size={p.get('pch_size_mb')} MB")
        if name == "state":
            notes.append(f"objs {p.get('objs_found')}/{p.get('compiled_files')} present, {p.get('obj_mb_total')} MB; unrecorded in CL.command tlog: {p.get('tlog_unrecorded')}")
        if name == "final":
            notes.append(p.get("skipped_reason") or f"ordinary Build, no SelectedFiles: rc={p.get('rc')} recompiled={p.get('recompiled_count')} outputs={p.get('outputs')}")
        if p.get("invocations"):
            notes.append(f"{p['invocations']} invocations, startup {p.get('startup_median')}s, tail {p.get('invocation_tail_median')}s, retried {p.get('retried')}")
        if p.get("error_codes"):
            notes.append("errors " + ",".join(p["error_codes"]))
        lines.append(f"| {name} | {p['wall'] / 60:.1f} | {p.get('compiled', '')} | {p.get('speedup_vs_serial_table', '')} | {m.get('max_cl_processes', '')} | {m.get('max_cl_commit_gb', '')} | {m.get('min_commit_free_gb', '')} | {'; '.join(notes)} |")
    lines.append("")
    if r.get("projection"):
        lines.append("## Projection for the production build")
        lines.append("")
        lines += [f"- {k}: {v}" for k, v in r["projection"].items()]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
