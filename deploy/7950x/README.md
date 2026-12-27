# 三台 7950X 的实验配置

2026-12-24 本机 611-2，Ryzen 9 7950X，16 核 32 线程，128 GiB 标配，系统识别 125 GiB，swap 2 GiB。Ubuntu 22.04.5，Linux 6.8.0-138-generic，GCC 11.4，Release 使用 -O3 -DNDEBUG -fopenmp -std=gnu++17。保持 BIOS 不变，未确认 PBO 或 Precision Boost 关闭。Linux amd-pstate-epp active，performance，全 32 CPU 上下限 4500000 kHz。本机历史 turbostat 标准负载 Bzy_MHz 为 4466–4467 MHz，TSC_MHz 为 4492。其他机器必须分别验证计数器基准。

## 同步

将本目录复制到同型号主机，在本目录按角色执行下列一条。去掉 sudo 和 --apply 即为只读检查。仅显式应用时写 Linux CPUFreq，重启后重新核验。检查型号、内存、拓扑、驱动和频率范围，拓扑不同会停止。输出角色供中台登记，角色由启动参数指定。

```bash
sudo python3 profile.py multi --apply
sudo python3 profile.py single-a --apply
sudo python3 profile.py single-b --apply
```

角色建议如下，尚未远程部署。

| 角色 | 并发与 CPU | 地址空间 |
|---|---|---|
| multi，建议 611-2 | 1 个前台任务，1/2/4/8T 按 8–15 前缀，16T 增加 0–7 | 每任务最高 96 GiB |
| single-a、single-b | 各最多 4 个 1T，依次用 8、1、12、5 | 默认每任务 24 GiB |

96 GiB 预算给系统、缓存和中台留出约 29 GiB。32 GiB 任务最多 3 个，40 或 48 GiB 最多 2 个，64 GiB 可搭配 1 个 32 GiB。求解器内部限制同步设定，保持同组参数一致。加速比的 T1 对照放 multi 串行跑，避免混入并发干扰。

## 中台任务入口

以同一普通用户、相同 XDG_CACHE_HOME 在每台主机调用 slot.py，单进程前台运行。资源不足退出 75，中台应排队重试。锁文件与 4 GiB 额度在进程退出时自动释放。单进程地址空间上限不覆盖子进程合计，多进程求解器另由中台配置 cgroup MemoryMax。工具设置 CPU 集合与 OpenMP 亲和性，C++ 线程逐核绑定仍需程序支持。探针特制二进制只在 multi 使用，避免覆盖单线程槽的 CPU。

```bash
python3 deploy/7950x/slot.py single-a 1 24 bin/main -a dxd -t 1 --memory-limit-mib 24576 -i data/benchmarks/dominoes_set/dominoes_8x8.txt
```

后续由中台合并各汇总表，按输入哈希、求解器、变体、线程数和重复编号去重，只将对应成功且无超时的记录加入队列。缺失、继承超时、OOM 和解数冲突单列。两台单线程机按历史时间降序分配给当前预计总耗时较短者。每台采集当前任务、启动时间、退出码、计时、峰值内存、解数和日志。保留原始状态，按计划数、完成数、正确数、超时、OOM 和待核对数展示。当前探针写 current.json、runs.csv、samples.csv，报告脚本生成 progress.json、verified.csv、summary.csv，供中台读取，未向远程项目发布。

## 复现本次探针

在仓库根目录运行。仅本机已校准 4492 MHz。其他节点先测 TSC_MHz 并通过环境变量 TSC_MHZ 传给主脚本。

```bash
bash bin/build_freq_probe.sh
python3 bin/hybrid_frequency.py
```

主脚本结束后自动生成报告。手动复核时用实际输出目录替换以下路径。独立计数程序在测量后执行以免影响频率。

```bash
python3 bin/check_small_counts.py results/freq_hybrid_20261224_224512
python3 bin/report_hybrid_frequency.py results/freq_hybrid_20261224_224512
```

## Hybrid 节点池实验（8T 与 16T）

当前 runtime Hybrid 保留独立块之间的并行调度。每个残余搜索由一个线程完成，独享节点池和记忆表。实验采用当前面积阈值 0.0015。目录 `deploy/7950x/freq_hybrid_20261225_120320/` 保存原批次的输入 SHA-256 和从 DXD 行提取的参考解数。同步代码和仓库内的测例即可复测。

在空闲的 7950X 上独占运行。按前文核对该机的 TSC_MHZ 和 4.5 GHz 设置。从仓库根目录执行以下命令。

```bash
python3 deploy/7950x/profile.py multi
bash bin/build_freq_probe.sh
python3 bin/hybrid_frequency.py --hybrid-pair --plan
python3 deploy/7950x/slot.py multi 16 96 python3 bin/hybrid_frequency.py --hybrid-pair
```

预检应显示 25 个测例、50 次串行运行。每个测例先 8T 后 16T，各一次。输出在 `results/hybrid_pool_only_时间戳/`。结束后自动核对 `runs.csv`、`logs/` 和参考解数。检查 `progress.json` 的 passed 为 50，再查看 `paired.csv`。加速比 `speedup_16_vs_8` 为求解器报告的 8T 时间除以 16T 时间，大于 1 表示 16T 更快。

## 初始面积阈值对比

DXD、DynDXD、运行时 HybridDXD 共用 `--threshold-ratio`，默认 0.0015。当前块行数乘列数严格小于原始矩阵行数乘列数乘系数时，当前子树停止分解，继续计数。阈值日志打印向上取整的整数边界。系数 0 关闭面积限制。历史参数 `--dxd-threshold` 仍可使用。

在仓库根目录编译并检查原批次 25 个输入的摘要和参考解数。

```bash
bash bin/build_freq_probe.sh
python3 bin/hybrid_frequency.py --compare-from results/freq_hybrid_20261225_120320/runs.csv --plan
```

以下命令在 multi 独占槽前台串行运行 300 次。依次执行 DXD、DynDXD（默认行列关联图，根 BFS 后使用 ETT）、HybridDXD（runtime）。每个算法依次按 16、8、2、1 线程各跑一遍全部测例。追加 `--smoke` 只运行 dominoes_8x8 的 12 个配置。

```bash
python3 deploy/7950x/slot.py multi 16 96 python3 bin/hybrid_frequency.py --compare-from results/freq_hybrid_20261225_120320/runs.csv
```

结果在 `results/compare_threshold_时间戳/`。中台读取 current.json 和 progress.json，逐次结果见 runs.csv。任何解数不一致记为 mismatch，整轮结束时返回非零退出码。

`ddxd` 默认使用行列关联图。`--dyndxd-projected` 可复现历史行投影图后端。旧的 `--quick-stats` 仍使用行投影图。
