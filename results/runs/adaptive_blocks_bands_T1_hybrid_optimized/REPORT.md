# 单线程 Hybrid 优化验证

在 `adaptive_blocks_bands` 的 6 个实例上，优化后 Hybrid 的求解时间合计 97.57 秒。按原实验 DXD-Threshold 总耗时 1,435.74 秒计算，整体加速 14.72 倍。按两个版本的进程墙钟时间计算为 13.05 倍。

## 逐实例结果

时间单位为秒，取求解器日志中的 `Time`。前两列耗时来自[原实验](../adaptive_blocks_bands_T1/runs.csv)，第三列来自[本次复测](runs_Hybrid.csv)。加速比的分子是 DXD-Threshold 耗时。每种配置每个实例各跑一轮。

| 实例 | 停止面积 | DXD-Threshold | 原 Hybrid | 优化 Hybrid | 加速比 | 优化后 ETT 查询 |
|---|---:|---:|---:|---:|---:|---:|
| grafo10348.99 | 8075 | 508.62 | 562.28 | 30.11 | 16.89× | 2477 |
| grafo10390.95 | 8075 | 365.25 | 477.47 | 22.35 | 16.34× | 1676 |
| grafo10411.98 | 8084 | 160.39 | 289.42 | 12.68 | 12.65× | 853 |
| grafo10561.97 | 8094 | 201.30 | 363.95 | 16.61 | 12.12× | 1252 |
| grafo11174.91 | 8341 | 107.34 | 210.01 | 9.13 | 11.76× | 701 |
| grafo8189.85 | 8103 | 92.84 | 178.98 | 6.69 | 13.88× | 476 |
| 合计 | | 1435.74 | 2082.11 | 97.57 | 14.72× | 7435 |

[完整对比表](comparison.csv)包含进程耗时、查询次数、建树时间和精确计数校验状态。用同一个新编译的 Release 可执行文件额外对 [grafo8189.85](crosscheck/runs.csv) 串行复测，DXD-Threshold 为 93.51 秒，Hybrid 为 6.72 秒，均使用停止面积 8103。其余五个 DXD-Threshold 数值沿用原实验。

## 原版慢在哪里

- 初始扫描已分离出 16、20 或 24 个独立块。原实验中 DXD-Threshold 在每个实例只拆分成功一次。原 Hybrid 日志中也只有根任务组，且每个实例的缓存命中次数与 DXD-Threshold 相同。优化后每个实例的 `Hybrid Split Events` 仍为 1。后续维护没有带来额外的独立子问题。
- 原 Hybrid 的 BFS 加动态维护 CPU 计时为 52.99 秒，DXD-Threshold 的 BFS CPU 计时为 20.21 秒。这些计时未覆盖所有准备、复制和恢复工作。两者差值只占总耗时差 646.37 秒的一小部分。
- 旧版在停止分解之后还维护每一行的覆盖次数。普通搜索进入 `tryDecompose` 时，只要估算面积超过阈值就可能累加 BFS 次数，即使没有执行查询。实际 BFS 计时与这个计数口径不同。旧版还在单线程下为任务局部缓存之外的共享表复制结果，跨独立块复用机会很少。
- ETT 克隆或恢复时，替换边查询可能沿用父分支的种子，从而尝试连接本轮已删除的边。现实现先排除本轮删除的所有边，再绑定当前分支的替换边查询。直接复用初始扫描选出的树边，恢复时只克隆森林。连通时不再构造单元素的分块集合。六个实例的累计 ETT 建树时间从 34.86 秒降至 0.33 秒。

## 阈值和普通搜索

两版的首次拆分阈值都取最小块面积乘 0.5 后向下取整，逐实例核对过日志。两版原有的回溯策略仍有区别。DXD-Threshold 的 `decompositionStopped` 记录在块对象中，回溯时不会随列集合自动恢复。Hybrid 依据各分支的剩余面积判断。因此相同的停止面积不保证相同的查询次数。

Hybrid 保留了初始连通性扫描、代价决策和动态 ETT 更新。对于最多 20 列、行数至少为列数 4 倍的块，停止分解后的搜索使用块内列掩码。按子集和计算仍可用的行数，保留最小列启发式和原始行编号。候选分支的剩余面积也可直接算出，低于阈值时可以省去链表修改与恢复。每个掩码只编译一次，仍然构建 Decision-DNNF 并用 GMP 精确累加。直接表最多有 2^20 项，宽块或稀疏块继续使用原来的舞蹈链路径。

本组加速主要来自普通搜索和维护开销的降低。现有数据不能说明在相同的底层搜索实现中，单独启用 ETT 一定优于重新扫描。其他数据分布、阈值和多线程性能需要另测。

## 分步检查

另用 grafo10348.99 的前 20 列独立块，附加 850 行均覆盖第 21 到 39 列的独立块，将停止面积固定为 8075。该小样例打开 DNNF 节点计数。以下是逐步累加修改的单次实测，主要用于定位开销。

| 版本 | 时间（秒） | 记录的 BFS 次数 | ETT 查询 | 替换边重连 | DNNF 节点数 |
|---|---:|---:|---:|---:|---:|
| [原版](ablation/before.log) | 21.11 | 17033 | 131 | 61892 | 4354088 |
| [清理额外行跟踪和单线程共享缓存](ablation/plain.log) | 10.03 | 1 | 131 | 61892 | 4354088 |
| [加入残余列掩码缓存](ablation/compact.log) | 1.79 | 1 | 131 | 61892 | 4354088 |
| [优化 ETT 更新与恢复](ablation/ett.log) | 1.52 | 1 | 131 | 523 | 4354088 |
| [在修改链表前判断分支面积](ablation/optimized.log) | 1.04 | 1 | 131 | 523 | 4354088 |

## 验证与复现

[独立校验程序](verify_counts.py) 先按生成器清单检查每行所属的块，再固定选择最小编号的未覆盖列，用 Python 整数递归计数。6 个完整整数均与本次 Hybrid 输出逐位一致，详见[精确计数](exact_counts.txt)。历史运行只输出四位有效数字，和历史结果的比较限于该精度。

从仓库父目录 `Alg_DXD` 执行以下命令。输入和可执行文件的 SHA-256 记录在 [config.json](config.json)。复现循环仅重跑 Hybrid，原结果文件不会被覆盖。

```bash
cmake -S Algorithm_DXD -B Algorithm_DXD/build -DCMAKE_BUILD_TYPE=Release
cmake --build Algorithm_DXD/build -j 4
ctest --test-dir Algorithm_DXD/build --output-on-failure
for input in GMLToMat/experiments/test/adaptive_blocks_bands/*.txt; do
    prlimit --as=25769803776 -- Algorithm_DXD/bin/main \
        -a hybrid -i "$input" -t 1 --hybrid-engine runtime \
        --threshold-ratio 0.5 --time-limit 1500 --enable-cc-stats --skip-dnnf-size
done
python3 Algorithm_DXD/results/runs/adaptive_blocks_bands_T1_hybrid_optimized/verify_counts.py
```

最后一条命令校验本目录归档的 6 份日志。将循环中的 `-a hybrid` 改成 `-a dxd` 并将 `--hybrid-engine runtime` 换成 `--dxd-threshold` 可以复测纯 BFS 基线。
