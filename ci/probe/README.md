# Parallel compile probe (windows-2025, 4 vCPU / 16 GB)

Facts from the /MP1 build of 2026-12-05 (job 145749721694) and the bare /MP
run that died (job 145660467065):

- `Telegram.vcxproj` compiles 1074 files; the body (everything before
  `window/section_widget.cpp`, 1011 files) costs 147.7 min serial, the tail
  (63 files) 11.3 min.
- With 4 compilers (/MP) the body finished in 65.8 min (2.25x). Every failure
  of that run, and of the /MP3 run, sits inside the tail.
- /MP1 means one compiler for the whole application, 186 min for the build
  step (2026-12-06 run 47596889337).

`probe_parallel_compile.py` compiles the application project through several
MSBuild instances at once, each one handed a slice of files:

    msbuild out\Telegram\Telegram.vcxproj /t:MakeDirsForCl;ClCompile ^
      /p:Configuration=Release /p:Platform=x64 /p:BuildProjectReferences=false ^
      /p:SelectedFiles="<identity;identity;...>" /p:SelectedFilesBuildPCH=false

`SelectedFiles` names items by their `Include` string (Microsoft.CppBuild.targets,
`SelectClCompile`). Per-item metadata survives the selection. Three rules were
measured on a toy project and in the targets files:

- An empty selection is a full compile: the list is only replaced when
  something was selected. SelectedFiles is never the way to skip compilation.
- `/p:SelectedFilesBuildPCH=false` keeps the PCH item out of the list. Without
  it, one instance failing to save its tracker log (MSB6003: two instances
  finishing in the same instant) makes the other instances rebuild the PCH all
  at once (C1083).
- The link takes its objects from the ClCompile items of the same build, so a
  SelectedFiles build cannot be the last step. The last step is the ordinary
  Build, which skips all files through the tracker logs the workers wrote
  (`TrackFileAccess` stays on); a lost record costs one recompiled file.

Phases: deps (references with bare /MP, then the project's CustomBuild target
alone, then the /MP patch: `<MultiProcessorCompilation>` false plus
`/MP1 /FS` in the ClCompile definition), pch, single, batch, body4 / body2 /
body1 (stratified samples, 4 / 2 / 1 compilers), stress4 (four heaviest body
files at once), tail1 (heaviest tail files on one compiler), state (every
compiled file has an object and a tracker record), final (ordinary Build: no
compile, link everything; only when every file was compiled).

    python ci/probe/probe_parallel_compile.py          # on the runner, after configure
    PROBE_DRY_RUN=1 python ci/probe/probe_parallel_compile.py   # plan only

Environment: `PROBE_PROJECT`, `PROBE_OUT`, `PROBE_TIMES`, `PROBE_BUDGET_MIN`
(wall minutes for body4+body2+body1, default 15), `PROBE_TAIL` (`all` or N
heaviest, default 2), `PROBE_WORKERS`, `PROBE_BATCH`, `PROBE_PHASES`,
`PROBE_STAGGER` (seconds between the first launch of each worker, default 3),
`PROBE_TRACKING` (1: workers write tracker logs).

Outputs: `$TBUILD/probe/report.md`, `report.json`, `invocations.json`, `logs/`
(one MSBuild log and response file per invocation). Workflow:
`build-windows.yml`, mode `parallel-probe`, artifact `parallel-probe-report`.

`parse_build_log.py <job.log> <out_dir>` rebuilds `per_file_compile_times.csv`
from a job log.

Trigger:

    gh workflow run build-windows.yml --ref ci/parallel-probe -f configuration=Release -f mode=parallel-probe
