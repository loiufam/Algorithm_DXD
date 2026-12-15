# ROME 350 与新算法实验运行手册

本文档是后续实验的唯一运行入口。所有实验由用户在本机执行；脚本负责清单校验、命令构造、状态记录和结果汇总。

## 1. 测例范围

| 集合 | 数量 | 内容 |
| --- | ---: | --- |
| 旧测例 | 366 | dominoes 10、旧 exact-cover 217、旧 set-partition 52、Topology Zoo 87 |
| 新 ROME | 350 | `data/benchmarks/rome3_350/*.txt` |
| 当前全部 | 716 | 旧 366 + 新 ROME 350 |

旧集合从 `Final_Experiment_Report.xlsx` 选名，并排除 xlsx 中将被新 ROME 替换的旧 `grafo*`。具体名单位于：

- `data/benchmarks/manifests/old_all.txt`
- `data/benchmarks/manifests/old_dominoes.txt`
- `data/benchmarks/manifests/old_exact_cover.txt`
- `data/benchmarks/manifests/old_set_partition.txt`
- `data/benchmarks/manifests/old_topology.txt`
- `data/benchmarks/manifests/new_rome3.txt`
- `data/benchmarks/manifests/all_current.txt`
- `data/benchmarks/benchmark_manifest.csv`

精确覆盖求解器和模型计数器只跑新 ROME 350；DXD 三版本、CC 实验和最终箱线图实验跑当前全部 716。

## 2. 统一约定

- 单次求解超时默认 1500 秒，可用 `--timeout` 覆盖。
- 模型计数器实验的每个进程默认使用 40 GiB 地址空间上限，可用
  `--memory-gb` 覆盖；该限制按进程计算，不是整组总内存。
- 性能实验默认省略 DNNF Size；需要结构规模时从命令中删除 `--skip-dnnf-size`。
- `batch_runner.py` 的通用进程内存上限默认 12 GiB；exact 分组中的 DXZ
  和 `dxd-versions` 单线程分组中的 DXD、DXD-Threshold、Hybrid 默认使用
  24 GiB。可分别通过 `--dxz-memory-gb` 和
  `--single-thread-memory-gb` 覆盖。
- 超时、内存不足、崩溃、结果不完整和不同算法解数不一致分别记录，不伪造时间。
- 结果中 `time_s` 是求解器报告时间，`wall_time_s` 是进程墙钟时间。
- DXD 三版本固定为：`DXD`、`DXD-Threshold`
  （`dxd --dxd-threshold --threshold-ratio 0.5`）、`Hybrid`
  （`hybrid --hybrid-engine runtime`）。
- 单线程 DXD 三版本分组默认开启 CC 统计模式
  （`--enable-cc-stats`）；T8 分组为正常性能模式，不开启统计。
- 箱线图实验保留每次原始运行，每个测例、每个算法、每个线程配置默认各 5 个样本，不做平均。
- 当前模型计数器为 d4、SharpSAT-TD、ExactMC、GANAK、DeMoniaC、countAntom、DisCount。
- DisCount 的入口是 `MC_BINS/discount/build/discount`，必须通过 `mpirun -np 8` 运行；`MC_BINS/discount` 本身是源码目录，不是可执行文件。
- 模型计数器实验的 CNF 使用 Linux `memfd`，实验结束关闭描述符，不在工作区保存 CNF。

计划运行量用于检查是否遗漏：

| 实验 | 计算 | 运行数 |
| --- | --- | ---: |
| 新 ROME DLX/DXZ | 350 × 2 | 700 |
| 新 ROME D3X | 350 × 1 | 350 |
| 新 ROME 模型计数 | 350 × 7 × 4 | 9,800 |
| 全部 DXD 三版本 | 716 × 3 × 2 | 4,296 |
| CC 粗粒度 | 716 × 2 | 1,432 |
| CC 详细指标 | 716 × 2 | 1,432 |
| 箱线图 | 716 × 3 × 4 × 5 | 42,960 |

## 3. 首次准备与检查

1. 生成新测例：
```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 generate_hybrid_matrix.py \
  --graph-dir graphs_graphml/rome_3 \
  --output-dir ../Algorithm_DXD/data/benchmarks/rome3 \
  --count 0 \
  --seed 20261204 \
  --pivot \
  --max-row-width 3 \
  --hard-min-rows-per-block 850 --hard-max-rows-per-block 900 \
  --hard-min-cols-per-block 18 --hard-max-cols-per-block 20 \
  --filler-min-rows-per-block 2600 --filler-max-rows-per-block 2700 \
  --filler-min-cols-per-block 12 --filler-max-cols-per-block 14 \
  --filler-max-row-width 8
```

2. 生成清单、构建并预检
```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD

python3 bin/benchmark_catalog.py --write
cmake --build build -j 16
make -C data/ToZdd -j 16
cmake --build ../D3X/build -j 16
python3 bin/check_experiment_setup.py --all-counters --memory-gb 40
```

必须看到清单为 350 个新 ROME 测例，且最后输出 preflight checks passed。

## 4. 新 ROME 精确覆盖：DLX、DXZ 并行执行

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD

python3 bin/batch_runner.py \
  --suite exact \
  --benchmark-set new \
  --timeout 1500 \
  --memory-gb 12 \
  --dxz-memory-gb 24 \
  --output-dir results/runs/20261204_exact_new \
  --dxz-stats \
  --save-logs
```

DLX 使用 12 GiB 上限，DXZ 使用 24 GiB 上限。两个算法仍各由一个 worker
线程并发执行，因此该分组的理论上限为 `12 + 24 = 36 GiB`。实验只启动一个
Python 父进程，组内并发由线程完成；Ctrl+C 或 SIGTERM 会终止当前 DLX/DXZ
进程树后再退出，不会留下孤儿进程。

调度方式为两个 worker 同时启动：DLX、DXZ 各占一个并发任务，并分别写入独立文件。只有两个算法都结束后，脚本才执行解数一致性检查和汇总。
`--dxz-stats` 仅对 DXZ 追加 `--enable-cc-stats`；命中率写入
`runs_DXZ.csv` 的 `cache_reads`、`cache_hits`、`cache_hit_rate` 列，完整输出保存在 `logs/`。

输出目录为 `results/runs/<时间>_exact_new/`：

- `runs_DLX.csv`：仅 DLX 的原始结果
- `runs_DXZ.csv`：仅 DXZ 的原始结果
- `runs.csv`：将上述两个文件合并后的兼容结果，供现有校验器读取
- `summary.csv`：按算法统计成功、超时和错误
- `config.json`：命令参数和运行配置

预期规模：350 个测例 × 2 个求解器 = 700 次。

续跑时指定原输出目录并加 `--resume`：

脚本按 `instance + variant + threads + repeat` 判断已有结果，不会重新执行已经记录的测例。旧版 exact 运行目录只有合并的 `runs.csv` 时也可以直接续跑：脚本会先把其中记录拆分到 `runs_DLX.csv` 和 `runs_DXZ.csv`，再只补缺失项。

## 5. 编译新 ROME ZDD 与 D3X 启动

先将 350 个新矩阵逐个编译为 ZDD。已存在且非空的 ZDD 会跳过；单个失败不会终止整批：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD

python3 bin/prepare_rome_zdd.py \
  --case-file data/benchmarks/manifests/new_rome3.txt \
  --timeout 1500

awk -F, 'NR>1 && $5!="success"{n++} END{print "failures=" n+0}' \
  data/ToZdd/rome3_output/compile_results.csv
```

输出：

- ZDD：`data/ToZdd/rome3_output/<instance>.zdd`
- 编译状态：`data/ToZdd/rome3_output/compile_results.csv`

确认failures = 0 后运行 D3X：

```bash
cd /home/lyh/projects/lyh/Alg_DXD

python3 D3X/bin/run_D3X.py \
  --case-file Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --input-dir Algorithm_DXD/data/ToZdd/rome3 \
  --timeout 1500
```

预期规模：350 次。DLX/DXZ/D3X 都完成后核对三份结果中的 `solutions`；成功记录必须一致。

## 6. 新 ROME 七个模型求解器跑四种 CNF 编码

模型计数器实验只启动一个 Python 父进程。父进程用线程管理
当前分组内的 solver 子进程；solver 子进程使用独立 session，退出或中断时由
父进程递归终止 solver 及其 MPI rank。

每个测例按以下顺序执行：

1. 读取一次精确覆盖矩阵；
2. 将指定编码编译到 Linux `memfd`，默认四种，也可只指定一种或多种；
3. 按固定分组顺序执行 solver；
4. 当前测例的全部组完成后关闭全部 `memfd`，释放 CNF 内存；
5. 写入下一测例。

分组固定为：

| 顺序 | 分组 | 组内执行方式 |
| ---: | --- | --- |
| 1 | `d4`、`sharpSAT-td` | 两个 solver 并发 |
| 2 | `exactMC`、`ganak` | 第一组全部完成后，两个 solver 并发 |
| 3 | `dmc`、`countAntom`、`discount` | 第二组全部完成后按 `dmc`、`countAntom`、`discount` 顺序串行，同一时刻只运行一个 solver |

组与组之间严格串行。组内每个 solver 的编码按
`pairwise`、`ladder`、`bitwise`、`matrix` 顺序逐个求解，避免一个 solver
同时持有四种编码的求解进程。每条记录完成后立即刷新并 `fsync` 到该 solver
独立 CSV。

第一、二组各只有两个 solver，组内并发度固定为 2。第三组中的 `dmc` 和
`discount` 本身已经通过 MPI 并行，因此三个 solver 必须串行执行，不能再互相
并发。

默认命令：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/MC_BINS

python3 run_counters.py \
  --case-file ../Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --timeout 1500 \
  --memory-gb 40 \
  --mpi-procs 8 \
  --output-dir results/rome3_counters_20261204
```

默认运行 7 个 solver 和 4 种编码，预期
350 × 7 × 4 = 9,800 条结果。`DeMoniaC` 和 `DisCount` 使用
`mpirun -np 8`；`countAntom` 固定 `--noThreads=1`。第三组严格按
`dmc` → `countAntom` → `discount` 执行，前一个 solver 及其 MPI rank 全部
退出后才启动下一个。

只运行一个或多个算法时重复传入 `--solver`。未覆盖的分组不会启动：

```bash
python3 run_counters.py \
  --solver d4 \
  --solver countAntom \
  --case-file ../Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --output-dir results/rome3_counters_selected
```

只运行一种 CNF 编码时传入 `--encoding`；也可重复传入多个：

```bash
python3 run_counters.py \
  --solver d4 \
  --solver sharpSAT-td \
  --encoding ladder \
  --case-file ../Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --output-dir results/rome3_counters_ladder
```

输出位于 `MC_BINS/results/rome3_counters_<时间>/`：

- `runs_d4.csv`、`runs_sharpSAT-td.csv`、`runs_exactMC.csv`、
  `runs_ganak.csv`、`runs_dmc.csv`、`runs_countAntom.csv`、
  `runs_discount.csv`：各 solver 实时写出的独立结果；
- `runs.csv`：全部 solver 的合并原始结果，在实验结束时更新，中断时保留已完成部分；
- `mc_best.csv`：每个测例和 solver 在成功且解数一致的编码中取最短求解时间；
- `mc_summary.csv`：每个 solver 的成功、超时、错误及获胜编码次数；
- `config.json`：分组、编码、命令模板、内存和 MPI 配置。

`mc_best.csv` 的 `best_time_s` 优先使用 solver 自报时间，缺失时使用墙钟时间。
不同编码的成功解数不一致时，该行标记为 `solution_mismatch`，不选择最快时间。

40 GiB 是每个 Python、solver 或 MPI rank 的
`RLIMIT_AS`/`prlimit --as` 上限，不是进程组总上限。机器总内存仍应能容纳当前
分组所有活动进程。使用 `--memory-gb 0` 可关闭该限制，但正式实验不建议关闭。

正常停止直接在当前终端按 `Ctrl+C`。父进程会停止当前组、终止 solver 子进程和
MPI descendants，关闭 `memfd`，并保留已完成的 CSV 行。若终端被强制关闭，
可先检查再清理精确的模型计数器路径：

```bash
pgrep -af '^(mpirun .*)?/home/lyh/projects/lyh/Alg_DXD/MC_BINS/(d4|sharpSAT|exactMC|ganak|DeMoniaC|countAntom|discount/build/discount)'

pkill -TERM -f '^(mpirun .*)?/home/lyh/projects/lyh/Alg_DXD/MC_BINS/(d4|sharpSAT|exactMC|ganak|DeMoniaC|countAntom|discount/build/discount)'
```

断点续跑必须指定原输出目录并保持相同的 solver、编码和分组选择：

```bash
python3 run_counters.py \
  --case-file ../Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --timeout 1500 \
  --memory-gb 40 \
  --mpi-procs 8 \
  --output-dir results/rome3_counters_20261204 \
  --resume
```

脚本以 `instance + solver + encoding` 判断完成项。所有已经写入终态的
`success`、`timeout`、`memout`、`error`、`encoding_error` 和
`incomplete` 都不会自动重跑；未写入结果的中断项会继续执行。`--rusume`
作为兼容别名同样可用。

最终一致性检查
```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD

python3 bin/validate_results.py exact \
  --batch-runs results/runs/20261127_exact_new/runs.csv \
  --d3x-runs ../D3X/output/rome3_20261127/D3X_results.csv

python3 bin/validate_results.py mc \
  --best ../MC_BINS/results/rome3_counters_<run>/mc_best.csv
```

## 7. 全部 716 个测例的 DXD 三版本分组

### 7.1 单线程分组（并发）

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/batch_runner.py \
  --suite dxd-versions \
  --group single-thread \
  --benchmark-set all \
  --timeout 1500 \
  --output-dir results/runs/20261214_dxd_single-thread \
  --single-thread-memory-gb 32
```

该分组启动三个并发 worker：

| 算法 | 线程 | 固定参数 |
| --- | ---: | --- |
| `DXD` | 1 | 无 |
| `DXD-Threshold` | 1 | `--dxd-threshold --threshold-ratio 0.5` |
| `Hybrid` | 1 | `--hybrid-engine runtime` |

三个算法默认同时运行，每个算法内部按测例串行。单线程分组默认追加
`--enable-cc-stats`；要跑不计统计开销的版本，显式添加 `--no-stats`。
三个 T1 求解进程默认各自限制 24 GiB，可通过
`--single-thread-memory-gb` 覆盖。本分组使用一个 Python 父进程和
`ThreadPoolExecutor` 的三个组内线程，不创建 Python 子 worker；Ctrl+C 会由
父进程终止三个 solver 进程及其后代。本分组预期 716 × 3 = 2,148 次。

单线程串行实验命令
在项目根目录 Alg_DXD 下执行：
```bash
python3 Algorithm_DXD/bin/batch_runner.py \
    --suite dxd-versions \
    --group single-thread \
    --input-dir GMLToMat/experiments/test/adaptive_blocks_bands \
    --serial \
    --timeout 1500 \
    --single-thread-memory-gb 24 \
    --rounds 1 \
    --save-logs \
    --output-dir Algorithm_DXD/results/runs/adaptive_blocks_bands_T1
```
如需关闭统计，追加 --no-stats。如需断点续跑，追加 --resume

### 7.2 多线程分组（串行）

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/batch_runner.py \
  --suite dxd-versions \
  --group multi-thread \
  --benchmark-set all \
  --timeout 1500 \
  --memory-gb 24 \
  --output-dir results/runs/20261204_dxd_multi-thread
```

多线程分组固定为 T8，按 `DXD`、`DXD-Threshold`、`Hybrid` 顺序串行
执行。该分组为正常性能模式，不添加 `--enable-cc-stats`，并且不会与单线程
分组同时运行。T8 每个进程使用通用的 `--memory-gb`，默认 12 GiB。本分组
预期 716 × 3 = 2,148 次。

两个分组分别写入各自的输出目录，每个算法一个文件，避免并发 CSV 写冲突：

- `runs_DXD.csv`
- `runs_DXD-Threshold.csv`
- `runs_Hybrid.csv`
- `runs.csv`：三个算法合并后的兼容结果，供现有校验器读取
- `summary.csv`：三个算法完成一致性检查后的汇总统计，包含成功、超时、错误和耗时
- `config.json`：算法、线程、统计模式、子句参数和输出路径
- `logs/`：仅在指定 `--save-logs` 时保存每个 solver 的完整 stdout

`runs_*.csv` 的 `stats_mode` 列记录当前运行是否启用了 CC 统计。单线程分组默认为
`1`，多线程分组为 `0`。

如需在一次调用中跑完整实验，可省略 `--group` 或显式使用 `--group all`：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/batch_runner.py \
  --suite dxd-versions \
  --group all \
  --benchmark-set all \
  --timeout 1500
```

`all` 仍分成两个独立阶段：先并发完成全部 T1 算法，再串行执行全部 T8
算法；T1 与 T8 不会混合并发。完整实验预计 716 × 6 = 4,296 次。仅须补齐
某一分组时，应使用对应的 `--group single-thread` 或
`--group multi-thread`。

完成后必须检查三个 `runs_*.csv`：

- `status=success` 的记录可作为性能样本。
- `status=solution_mismatch` 表示同一测例不同版本/线程返回不同解数，不得进入性能结论。
- 原始 `solutions` 保留在 CSV 中，便于定位算法问题。
- 单线程统计分析应使用 `stats_mode=1` 的记录，不要和 T8 正常模式混合统计。

## 8. 单线程动态连通实验

粗粒度 DXD 与 Hybrid CC 时间对比：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/run_cc_experiment.py \
  --benchmark-set all \
  --timeout 1500
```

每个测例生成 DXD、Hybrid 两行，预期 1,432 次运行。结果为 `results/cc_cpu_experiment_<时间>.csv`，同时记录总时间、BFS、ETT 构建/减量/抽取/释放时间和解数一致性。

详细 CC 指标分两次执行：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/run_cc_dynamics_experiment.py \
  --algorithm dxd \
  --benchmark-set all \
  --timeout 1500

python3 bin/run_cc_dynamics_experiment.py \
  --algorithm hybrid \
  --benchmark-set all \
  --timeout 1500
```

每次 716 次，共 1,432 次。结果分别为 `results/cc_metrics_dxd_<时间>.csv` 和 `results/cc_metrics_hybrid_<时间>.csv`。

运行脚本：
在 Algorithm_DXD 目录下执行：
```bash
python3 bin/run_ec_solver_experiment.py \
  --benchmark-set all \
  --algorithms dxd_threshold hybrid \
  --dxd-threshold-threads 1 \
  --hybrid-threads 1 \
  --stats-mode \
  --dxd-process-timeout 1530 \
  --hybrid-process-timeout 1530
```

## 9. DXD/DXD-Threshold/Hybrid 箱线图数据

**2026-12-16 四机五轮实验** 请使用[四机部署与合并手册](../deploy/boxplot_5r/README.md)，其中包含本机十轮数据迁移、三台新机器的启动命令和最终验收步骤。不要将旧十轮目录直接用作五轮输出目录。

以下仅演示另起一次单机全量实验，在项目根目录运行。四机实验请跳过本节的单机命令。

```bash
python3 bin/batch_runner.py \
  --suite thread-compare \
  --benchmark-set all \
  --timeout 1500 \
  --output-dir results/runs/boxplot_5r_standalone \
  --rounds 5 \
  --memory-gb 24
```

`thread-compare` 默认每配置运行 5 次。每个测例严格按以下顺序执行：

1. `Hybrid`：T8、T4、T2、T1；
2. `DXD-Threshold`：T8、T4、T2、T1；
3. `DXD`：T8、T4、T2、T1。

每个线程配置内部按 `repeat=1..5` 顺序执行。完整配置为 3 个算法 ×
4 个线程数 × 5 次；每个测例最多 60 条结果，全部 716 个测例最多
42,960 条记录。可用 `--rounds` 修改重复次数，但不建议在正式箱线图中修改。

超时提前截断只作用于当前测例的当前算法：如果某个线程配置的 5 次全部为
`timeout`，该算法更小线程数的 5 个 repeat 不再启动，而是写入
`status=timeout`、`inherited_timeout=1` 的记录，
`error=inherited_timeout: ...`。例如 `Hybrid T8` 五次全部超时，则
`Hybrid T4/T2/T1` 均记为继承超时，然后继续执行 `DXD-Threshold T8`。
不会因为 `Hybrid` 超时而跳过其他算法。

输出文件：

- `runs_Hybrid.csv`：Hybrid 的逐次原始数据；
- `runs_DXD-Threshold.csv`：DXD-Threshold 的逐次原始数据；
- `runs_DXD.csv`：DXD 的逐次原始数据；
- `runs.csv`：三个算法合并后的原始数据；
- `summary.csv`：按算法和线程数统计运行数、成功、超时、继承超时、错误和耗时；
- `config.json`：算法顺序、线程顺序、repeat 数、超时截断规则和输出路径；
- `logs/`：仅在指定 `--save-logs` 时保存完整求解器输出。

`runs.csv` 直接保留每一轮的 `variant, threads, repeat, time_s, status`，
不得再按测例或线程数平均后保存。画图时建议：

- 只把 `status=success` 的 `time_s` 放入时间箱线图；
- 单独统计 `timeout`、`inherited_timeout=1`、`error` 和
  `solution_mismatch`；
- 按 `variant × threads` 分组；
- 使用 `instance` 和 `repeat` 保留配对关系。

上述单机示例的断点续跑命令如下。

```bash
python3 bin/batch_runner.py \
  --suite thread-compare \
  --benchmark-set all \
  --timeout 1500 --rounds 5 --memory-gb 24 \
  --output-dir results/runs/boxplot_5r_standalone \
  --resume
```

续跑键为 `instance + variant + threads + repeat`。已经写入的继承超时记录
也会被视为完成项。

## 10. 断点续跑

DXD 分组续跑必须使用原输出目录、相同 `--group`、相同统计模式和
`--resume`。单线程分组默认统计模式；若首次使用了 `--no-stats`，续跑也必须
保留 `--no-stats`。例如：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/batch_runner.py \
  --suite dxd-versions \
  --group single-thread \
  --benchmark-set all \
  --timeout 1500 \
  --output-dir results/runs/20261117_120000_dxd_single-thread \
  --resume

python3 bin/batch_runner.py \
  --suite dxd-versions \
  --group multi-thread \
  --benchmark-set all \
  --timeout 1500 \
  --output-dir results/runs/20261117_120000_dxd_multi-thread \
  --resume
```

batch runner 的续跑以 `instance + variant + threads + repeat` 作为完成键。
`success`、`timeout`、`error` 等终态默认跳过；`memout` 会被视为可重试项，
使用 `--resume` 时会再次执行。重跑完成后，同一键的新结果替换旧 `memout`
记录，不会在最终 CSV 中重复。

exact 分组在原目录重跑内存不足项：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/batch_runner.py \
  --suite exact \
  --benchmark-set new \
  --timeout 1500 \
  --memory-gb 12 \
  --dxz-memory-gb 24 \
  --dxz-stats \
  --save-logs \
  --output-dir results/runs/20261204_exact_new \
  --resume
```

此时 DXZ 的旧 `memout` 会重新运行，`timeout` 不会自动重跑。

模型计数器续跑：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/MC_BINS
python3 run_counters.py \
  --case-file ../Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --memory-gb 40 \
  --mpi-procs 8 \
  --output-dir results/rome3_counters_20261113_120000 \
  --resume
```

CC 实验续跑：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/run_cc_experiment.py \
  --benchmark-set all \
  --timeout 1500 \
  --output-dir results \
  --resume

python3 bin/run_cc_dynamics_experiment.py \
  --algorithm dxd \
  --benchmark-set all \
  --timeout 1500 \
  --output-dir results \
  --resume
```

ZDD 编译会自然跳过已存在文件。D3X 续跑时用 `--run-dir` 指定原运行目录并加 `--resume`：

```bash
cd /home/lyh/projects/lyh/Alg_DXD
python3 D3X/bin/run_D3X.py \
  --input-dir Algorithm_DXD/data/ToZdd/rome3_output \
  --case-file Algorithm_DXD/data/benchmarks/manifests/new_rome3.txt \
  --run-dir D3X/output/rome3_20261113_120000 \
  --resume
```

batch runner 用 `--output-dir` 指定原运行目录；DXD 三版本还必须保持与首次运行相同的 `--group`。

## 11. DisCount 集成

DisCount 已接入统一计数器实验：

1. 可执行文件为 `MC_BINS/discount/build/discount`；
2. 运行命令默认为 `mpirun -np 8 <discount> -m counter -i <cnf>`；
3. 模型数解析 `^s <整数>$`，成功退出码为 0；
4. DisCount 不自报总时间，汇总排名使用 `wall_time_s`；
5. `--all-counters` 已覆盖 DisCount 的小 CNF 端到端探针。

## 12. 最终验收

每次全量实验完成后至少检查：

1. 清单计数仍为 10/217/52/87/366/350/716。
2. 每个计划的测例、算法、线程配置和 repeat 都有记录。
3. 成功记录的模型数在不同算法、线程和编码之间一致。
4. 超时、错误和 mismatch 有独立计数。
5. DLX、DXZ、D3X 在新 ROME 上的成功解数一致。
6. `thread-compare` 每个测例每个算法/线程配置恰好 5 条记录；
   `inherited_timeout=1` 表示该次运行由更高线程配置的超时结果继承。
7. 工作区没有因模型计数器产生持久化 CNF。

可直接运行结果校验器：

```bash
cd /home/lyh/projects/lyh/Alg_DXD/Algorithm_DXD
python3 bin/validate_results.py exact \
  --batch-runs results/runs/<exact_run>/runs.csv \
  --d3x-runs ../D3X/output/<d3x_run>/D3X_results.csv

python3 bin/validate_results.py dxd \
  --runs results/runs/<dxd_run>/runs.csv

python3 bin/validate_results.py thread \
  --runs results/runs/<thread_run>/runs.csv \
  --rounds 5

python3 bin/validate_results.py mc \
  --best ../MC_BINS/results/rome3_counters_<run>/mc_best.csv
```
