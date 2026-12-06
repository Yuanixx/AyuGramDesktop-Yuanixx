# Parallel compile probe (windows-2025, 4 vCPU / 16 GB)

Facts from the /MP1 build of 2026-12-05 (job 145749721694) and the bare /MP
run that died (job 145660467065):

- `Telegram.vcxproj` compiles 1074 files; the body (everything before
  `window/section_widget.cpp`, 1011 files) costs 147.7 min serial, the tail
  (63 files) 11.3 min.
- With 4 compilers (/MP) the body finished in 65.8 min (2.25x). Every failure
  of that run, and of the /MP3 run, sits inside the tail.
- /MP1 means one compiler for the whole application, 198 min for the build step.

`probe_parallel_compile.py` compiles the application project through several
MSBuild instances at once, each one handed a slice of files:

    msbuild out\Telegram\Telegram.vcxproj /t:MakeDirsForCl;ClCompile ^
      /p:Configuration=Release /p:Platform=x64 /p:BuildProjectReferences=false ^
      /p:SelectedFiles="<identity;identity;...>"

`SelectedFiles` names items by their `Include` string; MSBuild adds the PCH
item itself and only rebuilds it when out of date (Microsoft.CppBuild.targets,
`SelectClCompile`). Per-item metadata survives the selection.

Phases: deps (references with bare /MP, then the project's own custom build
steps), pch, single, batch, body4 / body2 / body1 (stratified samples, 4 / 2 / 1
compilers), stress4 (four heaviest body files at once), tail1 (whole tail on
one compiler), noop (re-run a batch: nothing may compile; checks the tracker
logs after concurrent writers).

    python ci/probe/probe_parallel_compile.py          # on the runner, after configure
    PROBE_DRY_RUN=1 python ci/probe/probe_parallel_compile.py   # plan only

Environment: `PROBE_PROJECT`, `PROBE_OUT`, `PROBE_TIMES`, `PROBE_BUDGET_MIN`
(wall minutes for body4+body2+body1, default 18), `PROBE_TAIL` (`all` or N
heaviest), `PROBE_WORKERS`, `PROBE_BATCH`, `PROBE_PHASES`.

Outputs: `$TBUILD/probe/report.md`, `report.json`, `logs/` (one MSBuild log
and response file per invocation). Workflow: `build-windows.yml`,
mode `parallel-probe`, artifact `parallel-probe-report`.

`parse_build_log.py <job.log> <out_dir>` rebuilds `per_file_compile_times.csv`
from a job log.

Trigger:

    gh workflow run build-windows.yml --ref ci/parallel-probe -f configuration=Release -f mode=parallel-probe
