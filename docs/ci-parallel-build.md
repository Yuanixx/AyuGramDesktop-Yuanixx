# 并行编译提速记录：4 vCPU / 16 GB runner 上的 Windows Release 构建

本文记录把 AyuGram Desktop 的 Windows x64 Release 构建从串行 `/MP1`（一次只编一个文件）
改成「主体 4 并发 + 尾部 1 并发」池化编译的完整过程：诊断依据、机制核实、两轮探测、
生产方案、首批生产实测数据，以及后续运维需要用到的参数和排查入口。

**验证依据**：分支 `ci/parallel-build`，提交 `5a274c0a1ae7732dc4f6bf4e6dc67251a468b11a`，
运行 [47636381150](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47636381150)，
2026-12-06，success。基线环境与依赖条件见 [ci-windows-x64-4c16g.md](ci-windows-x64-4c16g.md)，
本文只记录编译段的并行化。

## 1. 起点：慢在哪

### 1.1 基线数据

| 运行 | 模式 | 结果 | 主程序编译段 |
|---|---|---|---|
| [47544423468](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47544423468) | `/MP1` 串行 | success | 全流程 3h23m |
| [47596889337](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47596889337) | dev 分支 `/MP1` | success | build 步骤 186 min（04:06:39Z → 07:12:41Z） |
| [47515642542](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47515642542) | 裸 `/MP`（4 并发） | 失败 | 40 个文件 `C3859`/`C1076`，1 次 `C1060` |
| [47534024469](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47534024469) | `/MP3` | 失败 | 4 次 `C1060` |

`Telegram.vcxproj` 共 **1074 个真实编译单元**。串行日志解析结果：

- 主体（body）前 **1011** 个文件串行 147.7 min；
- 尾部（tail）从 `window/section_widget.cpp` 起 **63** 个文件串行 11.3 min；
- 编译器一次只跑一个 `cl.exe`，四个核心只用了一个；全部源文件合计约 3.19 核心小时（191 min）。

### 1.2 失败落在哪

把两次失败运行的报错文件对位回编译列表后确认：

- 失败文件**全部集中在编译列表最末尾**（旧日志视角第 2447–2502 个），前面的 2445 个文件
  在 4 并发下全部通过；
- 首个 `C1060` 出现在 `section_widget.cpp`，随后 56 个文件 `C3859`（PCH 内存提交失败）级联；
- `/MP3` 也死在同一区域。结论：**body 可以放心多并发，tail 这一段只能 1 并发。**

### 1.3 这台机器的实际算力上限

旧 bare `/MP` 运行在 body 段实测 65.8 min，对同批文件串行 147.7 min，**加速比 2.25×**。
4 个虚拟核心实际只相当于约 2.25 个核心的算力，继续增加编译器进程不会再提速，只会抬高内存峰值。

> 旧串行时间表对重文件的耗时归因不准（例如 `application.cpp` 旧表 16.5s，实测 257s；
> 旧表/实测中位比 0.56）。它只用来做 body/tail 分切，不拿来精确投影墙钟。可靠锚点只有：
> 旧串行全量 186 min、旧 bare `/MP` body 65.8 min、探测与生产各阶段实测墙钟。

## 2. 机制核实（本机 VS2026 / v180 targets + 玩具工程端到端验证）

在动生产脚本之前，先在本机 Visual Studio 目标文件和一个最小玩具工程上把 MSBuild 的
单文件编译机制逐条验证清楚。以下结论都是实测得到，不是文档推断：

1. **`SelectClCompile` 按 `Include` 原字符串 Identity 匹配**，选中项保留自身元数据。
2. **空 `SelectedFiles` = 全量编译**：编译列表只在选中项非空时被替换
   （`Microsoft.CppBuild.targets` 202 行附近）。`SelectedFiles` 不能用来"跳过编译"。
3. **链接的 obj 来自本次构建的 `ClCompile` 项**。玩具工程实测：只选中一个文件的构建
   只链接那一个 obj。所以收尾必须是不带 `SelectedFiles` 的标准 Build，靠 tlog 记录
   判定其余文件已最新、只做链接；单独 `/t:ClCompile` 不会创建 obj 目录，需要
   `/t:MakeDirsForCl;ClCompile`。
4. **工作实例不能重编 PCH**：必须传 `/p:SelectedFilesBuildPCH=false`。否则一个实例
   tlog 写坏会让其余实例判定 PCH 过期并同时重编，并发改写 PCH 触发 `C1083` 级联。
5. **tlog 写撞车**：多实例同时结束写 `CL.read/command/write.1.tlog` 会报 `MSB6003`。
   处置：实例错峰启动；撞车失败的批次在所有 worker 结束后串行重试一次。即使丢一条
   tlog 记录，标准收尾构建最多把那一个 TU 重编一遍，不会链接出错（自愈）。
6. **`/MP1` 不隐含 `/FS`**：多个实例共享同一个 PDB，必须显式注入 `/FS`。
7. **`/MP` 的两种落点都要处理**：CMake 把裸 `/MP` 映射成
   `<MultiProcessorCompilation>true</MultiProcessorCompilation>`（vcxproj 里没有 `/MP` 文本）；
   补丁同时关掉这个元素、在 ClCompile 定义里注入 `/MP1 /FS`。
8. **自定义步骤单独跑**：用 `/t:CustomBuild`，不拖入链接、清单、PostBuild 链条。
9. **tlog 是 UTF-16 编码**，解析时注意编码。
10. **`SelectedFiles` 模式不做"已最新则跳过"判断**：玩具工程连续编三次都重编了。
11. **依赖项目保留 bare `/MP`**：并行化只作用于 app 主工程；依赖库由 `cmake --build`
    的工程级并行（`--parallel 3`）调度，不在脚本池化范围内。

## 3. 探测阶段

### 3.1 两轮探测

| 运行 | 脚本版本 | 结果 |
|---|---|---|
| [47623328095](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47623328095) | 旧版 | deps 26.8 min 成功；编译阶段未执行（`MSB1011`），暴露调用方式问题 |
| [47629948499](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47629948499) | 修复后 | 成功，45.4 min |

探测脚本 `ci/probe/probe_parallel_compile.py` 只抽样子集，阶段：deps → 抽样 body4 /
body2 / body1 → tail 最重两个文件；全程采样内存；核对 `/MP` 补丁落地、生成源齐全、
obj 与 tlog 记录完整。

### 3.2 探测实测（47629948499）

| 阶段 | 墙钟 | 编译数 | 加速 vs 旧表 | 峰值 cl | cl commit | 最低余量 | 备注 |
|---|---|---|---|---|---|---|---|
| deps | 23.5 min | 295 项目 | — | 18 | 6.91 GB | 8.89 GB | 自定义步骤 6.7s，缺失源 0；补丁正确落地 |
| body 4 并发 | 12.2 min | 143 | 1.65× | 4 | 4.84 GB | 10.88 GB | 0 内存错误；1 次 tlog 撞车，串行重试成功；单 cl 峰值 2.03 GB |
| body 2 并发 | 4.7 min | 75 | 1.49× | 2 | 2.40 GB | 13.62 GB | 0 错误 |
| body 1 并发 | 2.0 min | 16 | 1.52× | 1 | 1.26 GB | 14.91 GB | 样本偏轻，仅参照 |
| tail 1 并发 | 0.6 min | 2 | — | 1 | 1.11 GB | 15.04 GB | 最重两个 tail 文件通过 |
| state | — | 243/243 obj 在，tlog 0 漏记 | | | | | |

**探测结论**：内存不是瓶颈，body 4 并发稳定；tail 必须 1 并发。池化实例的固定开销
把 4 并发拉到 1.65×，生产方案用更大批次（24 文件/实例）摊薄实例数。

**探测未覆盖**：4 个最重文件同时编译的并发内存峰值（stress4 批次配置成了单实例串行）；
收尾标准 Build 只在玩具工程验证过，没在真工程跑过。这两项由首批生产 run 补观测。

## 4. 生产方案

### 4.1 脚本与阶段

生产脚本 `ci/build/parallel_build.py`（自包含，复用探测脚本的工程定位、内存采样、
进程池与 `/MP` 补丁逻辑），按以下阶段顺序执行：

| 阶段 | 动作 | 并发 |
|---|---|---|
| deps | 用 bare `/MP` 构建全部 ProjectReference；单独跑 app 工程 `CustomBuild` 目标（qrc 规则等）；补丁 app vcxproj 为单 cl 子进程；核对生成源齐全 | 工程级 3 |
| pch | 先单独编出 PCH，后续工作实例只使用不重建 | 1 |
| body | body 文件按工程顺序分批，worker 池拉取批次；tlog/内存失败全部结束后串行重试一次 | 4，批次 24 |
| tail | tail 文件单 worker 串行编完 | 1，批次 12 |
| state | 逐文件核对 obj 存在且有 `CL.command.1.tlog` 记录 | — |
| final | 不带 `SelectedFiles` 的标准 Build：跳过已编文件，链接全部 obj + 收尾步骤；记录重编文件（应为 0） | 1 |

分切锚点：`section_widget.cpp`。CSV 中 `history_item.cpp`、`settings_main.cpp` 各重复
一次（vcxproj 顺序与日志顺序不同），去重后 tail 为 61 个唯一文件；state 核对按 1074 个
真实编译单元全覆盖。

### 4.2 可调环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `BUILD_PROJECT` | 探测到的 `out\Telegram\Telegram.vcxproj` | 主工程路径 |
| `BUILD_OUT` | `$TBUILD\build-report` | 报告产物目录 |
| `BUILD_CONFIG` | `Release` | 配置 |
| `BUILD_PLATFORM` | `x64` | 平台 |
| `BUILD_WORKERS` | `4` | body worker 数 |
| `BUILD_BATCH` | `24` | body 每批次文件数 |
| `TAIL_BATCH` | `12` | tail 每批次文件数 |
| `BUILD_STAGGER` | `2.0` | worker 错峰启动秒数 |
| `BUILD_PHASES` | `deps,pch,body,tail,state,final` | 逗号分隔，可只跑部分阶段 |
| `BUILD_TIMES` | 脚本旁 `per_file_compile_times.csv` | 串行时间表（分切用） |
| `BUILD_MSBUILD` | 自动定位 | MSBuild.exe 路径 |
| `MEM_LOG` | 工作流传入 `$TBUILD\mem.log` | 内存采样追加到旧格式日志，供原有报告步骤解析 |

脚本退出码：任一阶段失败为 2，成功为 0。

### 4.3 workflow 改动（`.github/workflows/build-windows.yml`）

- `full` 模式不再用 `cmake --build --parallel 3` 编主工程，改为调用
  `ci/build/parallel_build.py`（优先用 ThirdParty venv Python，缺失时回落镜像
  hostedtoolcache 下的 Python 3.x）。
- 新增 **Upload build report** 步骤：产物 `parallel-build-report`（`$TBUILD\build-report\`，
  保留 14 天），含 `report.md` / `report.json` / `invocations.json` / `logs/`。
- "Cap cl.exe at one child process" 步骤的触发条件从 `!= parallel-probe` 改为
  `== probe`：`full` 与 `parallel-probe` 都保留依赖项目的 bare `/MP`，由脚本自行补丁
  app 工程。
- 脚本内存采样直接写旧版 `mem.log` 格式，复用原有峰值占用报告步骤。

## 5. 首批生产实测（47636381150）

### 5.1 总览

- job 墙钟 **112.2 min**（10:03:37Z → 11:55:47Z）；脚本阶段墙钟 **106.1 min**。
- 旧 dev run 同一步骤 186 min → **步骤级 1.75×，省约 80 分钟**。
- body 段 67.3 min，对串行 147.7 min 实测 **2.19×**，落在预估 66–85 min 区间内。

### 5.2 分阶段数据

| 阶段 | 墙钟 | 编译数 | 调用批次 | 重试 | 峰值 cl | cl commit | 最低余量 | 备注 |
|---|---|---|---|---|---|---|---|---|
| deps | 19.5 min | 295 项目 | — | — | 18 | 5.05 GB | 10.66 GB | 缺失源 0，裸 `/MP` 残留 0 |
| pch | 0.2 min | — | — | — | 1 | 0.72 GB | 15.18 GB | PCH 重建 513.1 MB |
| body | 67.3 min | 1011 | 43 | 0 | 4 | 7.27 GB | 8.51 GB | 0 内存错误；启动中位 7.21s，批次尾中位 24.33s |
| tail | 7.7 min | 61（去重；列表 63） | 6 | 0 | 1 | 2.85 GB | 13.31 GB | 0 错误；启动中位 2.16s，批次尾中位 45.14s |
| state | 0.0 min | 1074/1074 obj 在（10846.4 MB），tlog 0 漏记 | | | | | | |
| final | 11.4 min | — | — | — | 0 | 0 | 4.84 GB | rc=0，recompiled=0，产出 `Release\AyuGram.exe` |

全程 6124 个采样：max cl commit 7.27 GB，max cl working set 5.08 GB，单 cl 峰值
2.88 GB，最多同时 18 个 `cl.exe`（deps 阶段）。最紧的内存点在链接阶段（最低余量
4.84 GB，链接器提交，不是 cl）。

### 5.3 完整性核对

- body / tail 全部批次 rc=0，无 `C1060`/`C3859`/`C1076` 等内存错误，无 tlog 撞车重试。
- state：1074/1074 个 obj 存在，`CL.command.1.tlog` 0 漏记。
- final：`recompiled_count=0`，标准 Build 只做了链接和收尾；exe 产物
  `AyuGram-windows-x64-Release` 77,461,054 字节上传成功。
- 探测期未覆盖的两项在本次得到验证：body 4 并发全量内存峰值安全（7.27 GB cl commit，
  余量 8.51 GB）；真工程收尾 Build 0 重编、链接全部 obj。

## 6. 运维与排查

### 6.1 报告怎么读

下载 `parallel-build-report` 产物后：

- `report.md`：分阶段墙钟、编译数、并发数、内存峰值与备注，先看这张表。
- `report.json`：`phases.<body|tail|...>` 下有 `per_invocation`（每个批次的 worker、
  请求/实际文件数、rc、墙钟、首文件等待、批次尾耗时、错误列表）和 `per_file`；
  顶层 `memory_all` 是全程采样汇总。
- `invocations.json`：逐批次原始记录。
- `logs/`：每个批次的 `cl-*.log` 与 `.rsp` 响应文件；失败时先看
  `per_invocation[].errors` / `memory_errors` 的错误码，再翻对应日志。

### 6.2 常见失败入口

| 现象 | 先看哪里 |
|---|---|
| 某批次 `C1060`/`C3859`/`C1076` | 该批次 `memory_errors` 与内存采样；降 `BUILD_WORKERS` 或减小 `BUILD_BATCH` 后重跑 |
| `MSB6003` tlog 占用 | 脚本已内置串行重试；重试仍失败时查 `CL.*.1.tlog` 占用与 `BUILD_STAGGER` |
| `C1083` 找不到 PCH | 检查 worker 是否带了 `SelectedFilesBuildPCH=false`；PCH 是否被并发重建 |
| final 出现重编文件 | `phases.final.recompiled` 列表；通常是某条 tlog 漏记，丢一条最多重编一个 TU |
| 生成源缺失 | deps 阶段 notes 里的 `missing` 计数；查 `CustomBuild` 目标日志 |

### 6.3 参数复核原则

- 当前 `BUILD_WORKERS=4` / `BUILD_BATCH=24` / `TAIL_BATCH=12` 是首批实测值，body 内存
  余量 8.51 GB。工程文件或依赖版本大改后，先用 `parallel-probe` 模式复测 body 并发
  内存峰值，再调整生产参数。
- 4 vCPU 的实际算力约 2.25 核算力，worker 数超过 4 不会再提速；内存允许的前提下，
  瓶颈是 CPU 而不是并发数。

## 7. 已知限制与后续

1. **链接 11.4 min 是现在最大的非并行段**：单线程链接，与编译并发无关，本次未优化。
2. **deps 19.5 min** 由依赖库工程级并行决定，不在主工程脚本范围内；缓存命中时这段
   不重复付出。
3. **分支 `ci/parallel-build` 尚未合回 `dev`**；合入前建议再跑一次 full 确认稳定性。
4. 旧串行时间表（`per_file_compile_times.csv`）只用于 body/tail 分切；重文件精确耗时
   应以新报告 `per_file` 为准。

## 8. 相关文件与运行索引

### 仓库内文件

| 路径 | 说明 |
|---|---|
| `ci/build/parallel_build.py` | 生产并行构建脚本 |
| `ci/build/per_file_compile_times.csv` | 串行时间表（1075 行，含 `cmake_pch.cxx`） |
| `ci/probe/probe_parallel_compile.py` | 探测脚本 |
| `ci/probe/README.md` | 探测用法 |
| `ci/probe/parse_build_log.py` | 串行日志解析脚本 |
| `.github/workflows/build-windows.yml` | 工作流（full 调用生产脚本，上传 build-report） |

### 运行记录

| 运行 | 作用 |
|---|---|
| [47544423468](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47544423468) | 旧 `/MP1` 跑通基线 |
| [47515642542](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47515642542) | 裸 `/MP` 4 并发失败（内存） |
| [47534024469](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47534024469) | `/MP3` 失败（内存） |
| [47596889337](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47596889337) | dev 串行 186 min 基线 |
| [47623328095](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47623328095) | 首轮探测（调用方式问题） |
| [47629948499](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47629948499) | 修复后探测，方案依据 |
| [47636381150](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47636381150) | 首批生产 full 构建，success |
