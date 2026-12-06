# 在 4 vCPU / 16 GB 的 GitHub 托管 runner 上构建 AyuGram（Windows x64 Release）

本文记录在 GitHub 标准的 `windows-2025` runner 上把 AyuGram 的 Windows x64 Release 版编出来需要哪些条件、每条条件有什么证据，以及调试过程中遇到过的问题。

**验证依据**：提交 `1da7045` 上的运行 [47544423468](https://github.com/Yuanixx/AyuGramDesktop-Yuanixx/actions/runs/47544423468)，2026-12-05，结果 success，全程 3 小时 23 分。文中标注“未验证”的内容不在这次运行的覆盖范围内。

## 0. 最短路径

1. 仓库设为 public，在仓库的 Actions secrets 里配置 `TDESKTOP_API_ID` 和 `TDESKTOP_API_HASH`。
2. 缓存为空时，有两种做法。
   - 分两次运行：先跑 `mode=configure`，只构建依赖并保存缓存，约 1 小时 40 分；再跑 `mode=full`，约 3.5 小时。
   - 一次跑完 `mode=full`：估算约 4 小时 55 分，距离 6 小时的上限约 1 小时。
3. 缓存已有之后，每次只需要跑 `mode=full`，约 3.5 小时，产物是 `AyuGram-windows-x64-Release`。

```
gh workflow run build-windows.yml -R <owner>/<repo> --ref <branch> -f configuration=Release -f mode=configure
gh workflow run build-windows.yml -R <owner>/<repo> --ref <branch> -f configuration=Release -f mode=full
```

分两次运行更稳妥。先 `configure` 再 `full` 这个先后顺序还没有完整跑过一次，其中的各个步骤是分别验证过的（§6）。

## 1. 这台机器的实际约束

| 项 | 实测值 | 来源 |
|---|---|---|
| CPU / 内存 | 4 vCPU / 16 GB | `Report the commit limit` 步骤 |
| 内存提交上限 | **18.9 GB**，即 16 GB 内存加 2.9 GB 页面文件 | 同上，以及 `mode=probe` 的运行 `47532235097` |
| 留给编译器的内存 | 约 16 GB，系统自身占用约 2.9 GB | `mode=probe`：空闲时剩余可提交内存为 16 GB |
| 磁盘 | 工作区在 D 盘，编译前剩余 138.8 GB；C 盘剩余 49 GB | `Report disk` 步骤 |
| 单个作业的时长上限 | 6 小时 | GitHub 对托管 runner 的规定 |
| 仓库缓存总上限 | 10 GB | 同上 |

有两点和直觉不同：

- **卡住编译的是内存，不是 CPU。** 可提交内存只有约 16 GB，同时运行的编译器一多，申请内存就会失败。
- **磁盘不是问题，前提是构建目录在 D 盘。** 工作区 `D:\a\<repo>\<repo>` 本身就在 D 盘。早期版本用 `mklink` 把构建目录指到 C 盘的用户目录，才两次把 C 盘写满。

## 2. 结果数据

### 2.1 耗时（两个缓存都命中）

| 阶段 | 用时 |
|---|---|
| 清理镜像里用不到的组件、克隆仓库和子模块 | 约 3 分钟 |
| 恢复两个缓存 | 约 1 分钟 |
| configure | 43 秒 |
| 主程序编译，约 2500 个源文件，一次编译一个 | 约 3 小时 13 分 |
| 链接 | 约 4 分钟 |
| 上传产物 | 8 秒 |
| **合计** | **3 小时 23 分** |

### 2.2 产物

| 项 | 值 |
|---|---|
| 名称 | `AyuGram-windows-x64-Release`，保留 14 天 |
| 压缩包大小 | 77,461,054 字节 |
| 内容 | 只有 `AyuGram.exe` 一个文件，238,967,296 字节 |
| `AyuGram.exe` 的 SHA-256 | `d5adfca37293651ab97daa8e0b6727d2729a98099eba1667d48b4a4228a6678e` |

### 2.3 同时编译的文件数对进度的影响

下表是三次运行中，第 N 个源文件开始编译时距离编译开始的时间。

| 同时编译的文件数 | 运行 | 第 600 个 | 第 1200 个 | 第 1800 个 | 第 2400 个 | 全部派出 | 结果 |
|---|---|---|---|---|---|---|---|
| 4 | `47515642542` | 11 分钟 | 18 分钟 | 45 分钟 | 82 分钟 | 84 分钟 | 失败，40 个文件报 `C3859` 和 `C1076`，另有 1 次 `C1060` |
| 2 | `47534024469` | 12 分钟 | 19 分钟 | 50 分钟 | 93 分钟 | 98 分钟 | 失败，4 次 `C1060` |
| 1 | `47544423468` | 20 分钟 | 34 分钟 | 94 分钟 | 178 分钟 | 192 分钟 | 成功 |

同时编译 4 个文件并不比 2 个快多少，却会因为内存不足而失败。

### 2.4 编译列表末尾的大文件

`window_peer_menu.cpp`、`window_saved_windows.cpp`、`apiwrap.cpp`、`mainwidget.cpp` 等位于编译列表的末尾，是内存占用最大的几个文件。

- 同时编译 2 个文件时，它们两两一起编译，并且成对失败：`window_peer_menu.cpp` 和 `window_saved_windows.cpp` 的报错相隔 11 毫秒，`apiwrap.cpp` 和 `mainwidget.cpp` 相隔 51 毫秒。两个文件在同一时刻失败，说明是两个文件加起来超过了可用内存。
- 一次只编译 1 个文件时，`window_peer_menu.cpp`、`apiwrap.cpp`、`mainwidget.cpp` 各用了 24 到 27 秒，全部通过。

## 3. 必须满足的条件

### 3.1 编译器一次只编译一个文件

这是整条流程里最关键的一条。

- **原因**：仓库在 `cmake/options_win.cmake`（`cmake_helpers` 子模块）里给编译器传了不带数字的 `/MP`。`cl.exe` 会按逻辑 CPU 的数量自行开子进程，在这台机器上同时编译 4 个文件，加上调度进程一共是 5 个 `cl.exe`。`cmake --build --parallel` 管不到这件事，那个参数只决定 MSBuild 同时构建几个工程。
- **证据**：`mode=probe` 在 `--parallel 1` 下记录到 5 个 `cl.exe` 同时运行。同时编译 4 个文件时有 40 个文件失败；改成 2 个之后只剩 4 次 `C1060`；改成 1 个之后全部通过（§2.3）。
- **做法**：克隆之后，用一步 PowerShell 把 `cmake/options_win.cmake` 里的 `/MP` 替换成 `/MP1`，然后才开始配置。日志里会打印 `patched /MP occurrences: 1`。
- **适用范围**：这步替换只改本次运行的工作区，不进入提交。`cmake_helpers` 子模块更新后，要确认 `/MP` 仍然在这行配置里。

### 3.2 构建目录放在 D 盘，并且位于工作区内

- **做法**：把 `TBUILD` 设为 `GITHUB_WORKSPACE`，即 `D:\a\<repo>\<repo>`。`prepare.py` 会从仓库目录向上找到这个根目录，并在下面创建 `Libraries`。
- **原因**：见 §1。D 盘空间充足，C 盘不够。
- **`actions/checkout` 的 `path` 只能写工作区内部的路径。** 写成 `D:\TBuild\...` 这样的绝对路径，会报错 `Repository path ... is not under ...`。
- **缓存的版本号包含保存时的路径。** 构建目录从 C 盘换到 D 盘之后，旧缓存不再命中，依赖需要重建一次。路径定下来之后不要再改。

### 3.3 两个缓存

两个缓存都用 `actions/cache/restore` 读取，用单独的 `actions/cache/save` 步骤保存。

| 缓存 | 路径 | 键 |
|---|---|---|
| 依赖库 | `Libraries` | `Windows-<sha256(prepare.py)>-libs-pruned` |
| ThirdParty | `ThirdParty` | `Windows-<sha256(prepare.py)>-third-party-d` |

- **先保存，再编译主程序。** 这样主程序编译失败时，依赖构建的成果仍然保留。
- **缓存键不能重复保存。** 同一个键已经存在时，保存会报错。两个保存步骤都设了 `continue-on-error: true`。保存 ThirdParty 还要求创建 Python 环境的那一步成功，避免把不完整的环境存进去。
- **依赖库保存前要剪枝。** 原始的 `Libraries` 约 21 GB，超过 10 GB 的缓存上限。保存之前删掉 Qt 的构建目录 `Libraries\win64\qt_5.15.19` 和所有的 `*.pdb`、`*.pch`、`*.obj`，剩下 5.7 GB，压缩后 2.9 GB。
- **依赖库缓存命中时不能重跑 `win.bat`。** `prepare.py` 判断某个阶段要不要重做，第一步是看这个阶段的目录在不在。`qt_5.15.19` 已经被删掉，重跑会把 Qt 完整地重编一遍。所以流程在依赖库缓存命中时直接跳过依赖构建。
- **ThirdParty 的键带 `-d` 后缀。** 里面有一个 Python 虚拟环境，它换一个位置就不能用。旧缓存是在 C 盘的路径下创建的，换到 D 盘之后换了一个键，重新创建。
- **Python 虚拟环境要有单独的步骤来创建。** 仓库的 `CMakeLists.txt` 用普通变量给 `Python3_EXECUTABLE` 赋值，位置是 `ThirdParty\python\Scripts\python`。普通变量会盖掉命令行 `-D` 传入的值，所以这个环境必须真实存在。依赖库缓存命中时 `prepare.py` 不会运行，这个环境也就不会被创建。流程里用单独一步从 `C:\hostedtoolcache\windows\Python\3.*` 创建它，并安装 `pywin32`、`six`、`meson`。

### 3.4 工具链和依赖构建

这一节的几条只在依赖库缓存没有命中、需要构建依赖时起作用。

- **工具集固定为 MSVC 14.44。** 镜像默认使用新的工具集，它的预处理器不接受 `__has_include_next`，dav1d 会报 `C1017`。在 `ilammy/msvc-dev-cmd` 步骤里设置 `toolset: 14.44`。
- **gyp 要指向当前使用的 Visual Studio。** 用环境变量 `%VSINSTALLDIR%` 设置 `GYP_MSVS_OVERRIDE_PATH`，不要写固定的 VS 安装路径。
- **跳过 breakpad 和 stackwalk。** 镜像里没有 ATL，这两个阶段编不出来。流程同时用 `DESKTOP_APP_DISABLE_CRASH_REPORTS=ON` 关闭了崩溃上报，主程序不需要它们。跳过的办法是给 `prepare.py` 增加 `PREPARE_SKIP` 环境变量的支持，这是本分支对 `prepare.py` 的改动。
- **gperf 使用 `mingw-w64-x86_64-gperf`。** msys 版本的 gperf 依赖 `msys-2.0.dll`，直接运行会报 `0xC0000135`。

### 3.5 关闭调试信息

configure 时传入 `-D CMAKE_MSVC_DEBUG_INFORMATION_FORMAT=`，等号后面是空值。传 `None` 不是合法的取值，configure 会立刻失败。关闭调试信息减少了目标文件占用的磁盘空间；它对内存的影响没有单独对比过。

configure 失败时必须立即退出，否则后面的编译步骤会报 `MSB1009`，掩盖真正的原因。

### 3.6 不使用 `/Zm`

[微软对 `/Zm` 的说明](https://learn.microsoft.com/zh-cn/cpp/build/reference/zm-specify-precompiled-header-memory-allocation-limit)是：现在的编译器很少需要这个选项；设置它之后如果出现 `C1060`，可能是保留的内存过多，应当移除；`/MP` 下出现的 `C1076` 和 `C3859` 是虚拟内存压力造成的，应当减少并行进程的数量，而不是调整 `/Zm`。

验证通过的那次运行里仍然带着 `/Zm2000`，它是更早的一轮加上的。提交 `40e573d` 把它去掉了，这个提交还没有用完整构建验证过。

## 4. 问题清单

按出现的顺序：

| 现象 | 原因 | 处理 |
|---|---|---|
| msys64 里找不到 `mingw-w64-*` 包 | msys 的软件源没有初始化 | 先执行 `pacman-key --init` 和 `pacman-key --populate` |
| dav1d 报 `C1017` | 默认工具集的预处理器不接受 `__has_include_next` | 工具集固定为 14.44 |
| breakpad 的 gyp 找不到 `vcvarsall.bat` | 脚本按固定的 VS 安装路径查找 | 用 `%VSINSTALLDIR%` 设置 `GYP_MSVS_OVERRIDE_PATH` |
| breakpad 缺少 ATL | 镜像里没有 ATL | 跳过 breakpad 和 stackwalk，并关闭崩溃上报 |
| tde2e 阶段找不到 gperf | gperf 不在 PATH 里 | 安装 `mingw-w64-x86_64-gperf` |
| gperf 运行时报 `0xC0000135` | msys 版 gperf 依赖 `msys-2.0.dll` | 改用 `mingw-w64-x86_64-gperf` |
| mozjpeg 阶段 nasm 的参数解析失败 | 把整个 `msys64\usr\bin` 加进了 PATH | 撤销这个改动 |
| 报 `C1085`，写文件失败，共两次 | 构建目录在 C 盘，空间用完 | 先删除镜像里用不到的组件，最终把构建目录移到 D 盘 |
| configure 报 `MSVC_DEBUG_INFORMATION_FORMAT` 的取值不合法 | 传了 `None` | 传空值 |
| configure 找不到 Python | 依赖库缓存命中后跳过了 `prepare.py`，`ThirdParty\python` 不存在 | 增加单独创建 Python 环境的步骤，并为 ThirdParty 建立缓存 |
| checkout 报 `Repository path ... is not under ...` | `path` 写成了工作区以外的绝对路径 | `TBUILD` 设为 `GITHUB_WORKSPACE` |
| 缓存没有命中，依赖重新构建了约 1 小时 30 分 | 缓存的版本号包含路径，构建目录换了盘 | 接受这一次重建，之后不再改路径 |
| 40 个文件报 `C3859` 和 `C1076` | 同时编译 4 个文件，内存超过提交上限 | 把 `/MP` 改为 `/MP2` |
| 4 次 `C1060` | 同时编译 2 个文件，末尾的大文件两两一起编译 | 把 `/MP` 改为 `/MP1` |

## 5. 已知限制与后续

1. **缓存为空时，一次跑完的时间接近 6 小时的上限。** 在缓存未命中的运行 `47515642542` 里，依赖构建用了 1 小时 28 分，连同剪枝和保存缓存共约 1 小时 30 分。加上约 5 分钟的准备和主程序的 3 小时 23 分，估算约 4 小时 55 分。这是估算值，没有完整跑过一次，所以 §0 给出了分两次运行的做法。
2. **单个大文件的内存峰值没有测到。** 内存采样原来只在构建失败时打印，构建成功就没有记录。目前能确定的只有两点：两个大文件同时编译时会超过约 16 GB 的可用额度，单独编译可以通过。提交 `40e573d` 增加了一步，在每次完整构建结束时输出采样的汇总。
3. **提交 `40e573d` 还没有验证。** 它去掉了 `/Zm2000`，并增加了上面说的汇总步骤。汇总脚本在本地用示例文件测试过，没有在 runner 上跑过。
4. **Python 的版本可能和构建依赖时不同。** 流程创建 Python 环境时，用的是镜像里 `hostedtoolcache` 下最新的 3.x 版本，这次运行是 3.15.2。只要不重跑 `win.bat`，这一点没有影响。
5. **两个缓存可能不同时失效。** 它们的键都由 `prepare.py` 的哈希值生成，通常会一起失效。如果因为 10 GB 的上限只淘汰了其中一个，流程会按需重建对应的目录，这是按步骤条件得出的，没有实际遇到过。
6. **Actions 的 Node 20 弃用警告。** 运行日志里有一条提示：`actions/cache/restore@v4`、`actions/checkout@v4`、`actions/upload-artifact@v4`、`ilammy/msvc-dev-cmd@v1.13.0` 面向 Node 20，目前被强制运行在 Node 24 上。现在只是警告，这些 action 将来需要升级版本。
7. **还有提速的空间，尚未实现。** 同时编译 2 个文件时，除末尾的大文件外全部通过。如果让这几个大文件逐个编译，其余文件保持 2 个一起编译，估算一次构建可以缩短到 100 分钟左右。这需要修改 CMake 配置或生成的工程文件，并先做一次短时间的验证。
8. **同一分支上的运行会排队。** `concurrency` 设置为不取消正在进行的运行，重复触发只会排队。

## 6. 验证状态

| 内容 | 状态 | 依据 |
|---|---|---|
| 两个缓存命中时的完整构建 | 已验证 | `47544423468` |
| 缓存命中时的 `mode=configure` | 已验证 | `47504266131` |
| `mode=probe` | 已验证 | `47532235097` |
| 缓存未命中时的依赖构建、剪枝和缓存保存 | 已验证 | `47515642542`，11:43 到 13:12 共约 1 小时 30 分，随后的主程序编译失败 |
| 缓存为空时先跑 `mode=configure`，再跑 `mode=full` | 未验证 | 各步骤分别验证过，这个顺序没有完整跑过 |
| 提交 `40e573d`：去掉 `/Zm2000`，增加内存采样汇总 | 未验证 | 只做了语法检查和本地脚本测试 |
