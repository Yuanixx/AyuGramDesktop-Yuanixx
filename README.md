# AyuGram Desktop (Yuanixx fork)

> **Personal fork — not an official build.**
> This is my own working copy of [AyuGram Desktop](https://github.com/AyuGram/AyuGramDesktop), kept to build a
> Windows client for myself. It is not affiliated with, endorsed by, or supported by the AyuGram team.
> For features, screenshots and documentation, see the
> [upstream repository](https://github.com/AyuGram/AyuGramDesktop).

## What this fork does

**I completed the first build of a Windows `exe` on a free public GitHub runner.**

A full Release build runs on GitHub-hosted `windows-2025` (4 vCPU / 16 GB) — no local toolchain, no paid
runner. The application's ~2500 source files are compiled by a pooled parallel build
(`ci/build/parallel_build.py`): 4 concurrent `cl.exe` for the body, one serial worker for the heavy tail
files that exhaust the runner's commit limit. That cuts the build step from ~186 min to ~106 min.

The resulting `AyuGram.exe` is published under [Releases](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/releases).
Full record of the diagnosis, probes and measurements: [`docs/ci-parallel-build.md`](docs/ci-parallel-build.md).

## Differences from upstream

- **Windows x64 built on GitHub Actions** — `.github/workflows/build-windows.yml`, manual trigger only, no
  push or pull request runs. The build uses my own Telegram API credentials, injected as repository secrets
  and never committed or logged.
- **Crash reporting and auto-update are off at configure time** (`DESKTOP_APP_DISABLE_CRASH_REPORTS=ON`,
  `DESKTOP_APP_DISABLE_AUTOUPDATE=ON`).
- `Telegram/build/prepare/prepare.py` installs the msys64 toolchain from the `msys` repository, because the
  `mingw64` mirror reachable from the runner no longer carries `mingw-w64-x86_64-diffutils`.

## Notes

This fork tracks upstream `dev`. Builds here are my own, not official AyuGram binaries: for the official
client use the [official releases](https://github.com/AyuGram/AyuGramDesktop/releases). Upstream credits and
the license (GPL-3.0 with the OpenSSL exception) are kept unchanged.
