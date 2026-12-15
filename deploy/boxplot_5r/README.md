# 2026-12-16 箱线图实验 · 四机五轮部署

本机 1 已完成十轮到五轮的迁移，正在运行 boxplot 和 `20261215_dxd_multi-thread`。**本机只需发布代码，无需重新编译、执行 seed 或重启实验。** 机器 2～4 按第 3 节拉取同一提交，分别编译并启动各自的分片。中断后直接看第 4 节。全部时间为北京时间。

## 1. 分工和完成时间

| 机器 | 清单 | 实例 | 其中 ROME | 最终记录 | 预计剩余计算日 |
|---|---|---:|---:|---:|---:|
| 本机 1 | [node1.txt](node1.txt) | 211 | 87 | 12,660 | 21.7 |
| 机器 2 | [node2.txt](node2.txt) | 168 | 91 | 10,080 | 22.7 |
| 机器 3 | [node3.txt](node3.txt) | 168 | 86 | 10,080 | 22.7 |
| 机器 4 | [node4.txt](node4.txt) | 169 | 86 | 10,140 | 22.7 |
| 合计 | [assignment.csv](assignment.csv) | 716 | 350 | 42,960 | 89.9 |

**如果四台机器在 12 月 16 日启动、速度接近本机且全天运行，预计 2027 年 1 月 3～8 日完成，排期建议留到 1 月 12 日。** 本机独立的 dxd_multi-thread 约在 12 月 18 日下午完成，和五轮实验分开收数。实际以最晚完成的分片为准。某台速度只有本机的 80% 时，22.7 天会变成约 28.4 天。

每个实例只在一台机器上跑，顺序为 Hybrid、DXD-Threshold、DXD，各跑 T8、T4、T2、T1，每组 5 轮，每次限时 1,500 秒、地址空间上限 24 GiB。某组五次全超时，当前算法更小的线程数自动记为继承超时。尽量使用相同 CPU 和系统，每台至少 8 个物理核，建议 32 GiB 以上可用内存。本机前几天并跑会产生资源竞争，保留各节点的 host.txt、run_id 和 started_at，分析时标记本机重叠时段，必要时独占复测。异构机器优先报告同一实例内的加速比。

**估算依据**　[plan.py](plan.py) 使用 12 月 4 日 multi-thread 和 single-thread_retry 的实测墙钟时间。按 T8、T1 几何插值估算 T4、T2，单次封顶 1,500 秒，历史 T8 超时按只跑五次 T8 估算。12 月 16 日 00:22 前已完成的前 37 例按零剩余计，前 44 例固定归本机。本机预留一天并跑损耗，其余实例按预计耗时从大到小分给当前负载最低的机器。约 90 个计算日是模型值，历史前段回测校正后约 70 天。历史单线程含统计开销，部分内存限制不同，ROME 和超时波动会影响预测。请勿按记录百分比直接外推。清单已固定，部署期间不要重新生成。

## 2. 本机 1 发布部署文件

当前仓库为 [loiufam/Algorithm_DXD](https://github.com/loiufam/Algorithm_DXD)，部署分支为 `main`。在本机项目根目录执行。提交前检查文件列表，下面的 `--only` 可避免将其他已暂存的工作带入本次提交。

```bash
cd /home/moyu/exact_cover/Algorithm_DXD
git branch --show-current
git add -- .gitignore deploy/boxplot_5r test/test_ett_invariants.cpp docs/EXPERIMENT_RUNBOOK.md
git diff --cached --stat -- .gitignore deploy/boxplot_5r test/test_ett_invariants.cpp docs/EXPERIMENT_RUNBOOK.md
```

确认分支是 `main`，清单、脚本和测试源码都已包含，再执行以下命令。记下最后输出的提交号，供三台机器核对。

```bash
git commit --only -m "Deploy the four-node five-round boxplot experiment" -- \
  .gitignore deploy/boxplot_5r test/test_ett_invariants.cpp docs/EXPERIMENT_RUNBOOK.md &&
git push origin main &&
git rev-parse HEAD
```

仓库已经包含 716 个测例、清单、求解器源码和 Python 脚本。CMake 配置阶段会读取 `test/test_ett_invariants.cpp`，即使只构建 main 也要提交该文件。`.gitignore` 已放行该源码，并忽略本地编译产物、日志、Python 缓存及本批五轮结果目录。其他历史结果可能仍在 Git 状态中显示，按上面的路径提交即可。

**本机迁移记录**　旧数据保存在 `results/runs/20261215_boxplot/`。首次切换时已停止旧十轮任务，执行过一次 `python3 -B deploy/boxplot_5r/manage.py seed`，只复用本机分片第 1～5 轮的实测 success 和 timeout，由 runner 重新生成继承超时。五轮输出在 `results/runs/20261216_boxplot_5r/node1/`。不要对旧目录直接五轮续跑，也不要在其他节点执行 seed。

## 3. 机器 2、3、4 拉取代码、编译和运行

以下命令按 Ubuntu 24.04、Bash、Python 3.10+ 编写。每台机器在本地磁盘上单独构建，建议使用相同的系统和编译器版本。已经运行分片的机器请跳到第 4 节，避免在运行过程中更新源码或覆盖 `bin/main`。

### 3.1 安装依赖

```bash
sudo apt-get update
sudo apt-get install -y git build-essential cmake libgmp-dev python3 procps util-linux coreutils
```

### 3.2 获取同一版本

**首次部署**，默认放在 `~/exact_cover/Algorithm_DXD`。

```bash
mkdir -p "$HOME/exact_cover"
cd "$HOME/exact_cover"
git clone --branch main https://github.com/loiufam/Algorithm_DXD.git
cd Algorithm_DXD
```

**已有仓库**，改用以下命令。若目录不同，请替换路径，并同步修改第 5 节的回收路径。先检查工作区，若有本地源码修改或分支分叉，先处理差异，避免强制覆盖。

```bash
cd "$HOME/exact_cover/Algorithm_DXD"
git status --short
git switch main && git pull --ff-only origin main
```

对照第 2 节的提交号，确认三台机器的 `git rev-parse HEAD` 均一致。若 main 已前进，使用 `git switch --detach <部署提交号>` 固定到本次版本。以下命令均在仓库根目录执行。

### 3.3 编译 Release 版本

```bash
git rev-parse HEAD
g++ --version
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release &&
cmake --build build --target main -j 4 &&
test -x bin/main
```

构建完成后 CMake 自动将可执行文件复制到 `bin/main`。若原 build 目录属于其他路径或编译器，可把两条命令中的 `build` 目录名都改为 `build/boxplot_5r`。构建失败时先处理报错，避免启动旧程序。

### 3.4 预检并启动本机分片

**每台只设置自己的编号**。机器 2 用 `N=2`，机器 3 用 `N=3`，机器 4 用 `N=4`。在同一终端中设置变量并运行预检。

```bash
N=2  # 机器 3 改为 3，机器 4 改为 4
set -o pipefail
bash deploy/boxplot_5r/run.sh "$N" --dry-run | sed -n '1p'
```

预检会校验 716 个输入、runner、清单及分片文件，并检查二进制能否启动。若报错或未输出计划行，请先排查。机器 2、3 应显示 `benchmarks=168` 和 `planned_runs=10080`，机器 4 应显示 `benchmarks=169` 和 `planned_runs=10140`。各机均为 `variants=12 rounds=5`。

确认编号和预检结果后启动。日志写入项目根目录，终端只打印后台作业号和 PID 属于正常现象。

```bash
nohup bash deploy/boxplot_5r/run.sh "$N" >> "boxplot-node$N.log" 2>&1 </dev/null &
tail -f "boxplot-node$N.log"
```

按 Ctrl+C 退出 tail，后台实验继续运行。启动后不要修改分片、重新生成清单或重新构建程序。

## 4. 巡检、停止和断点续跑

在对应机器的项目根目录执行，N 改为本机编号（本机 1 用 `N=1`）。单机查询只显示该机器拥有的数据，未回收的其他节点显示 0。CSV 含多行输出，不能用 wc -l 统计。单次超时约 25 分钟，日志短时不动是正常的。

```bash
N=1  # 其他机器改为自己的编号
base=results/runs/20261216_boxplot_5r
tail -n 10 "boxplot-node$N.log"
python3 -B deploy/boxplot_5r/manage.py status
ps -p "$(cat "$base/node$N.pid")" -o pid,etime,args
```

需要停止时，先核对上面 PID 对应本分片的 batch_runner.py，再执行 `kill -INT "$(cat "$base/node$N.pid")"`，等待退出。PID 文件可能在退出后残留。再次启动只需运行原编号的命令，不再 seed。

```bash
nohup bash deploy/boxplot_5r/run.sh "$N" >> "boxplot-node$N.log" 2>&1 </dev/null &
```

[run.sh](run.sh) 始终指定 --resume，同一分片用 flock 防止并发写入。runner 按 instance、variant、threads、repeat 跳过已记录项，memout 会在下次启动时重试，结束时去重。出现 error、incomplete 或 solution_mismatch 时先排查原因，普通续跑不会重试这些键。需要重跑时先备份整个节点目录，按实例用 CSV 解析器从三个原始分表中移出该实例的全部行，再运行原分片，避免沿用错误的超时链。已正常结束的节点无需重启。

## 5. 回收和合并

等每台日志末尾出现 summary，进程已退出且目录下生成 config.json。若曾重启，以最后一次运行结束为准。结果不通过 Git 同步。在本机将 H2、H3、H4 替换为实际 SSH 地址，remote_dir 为远端相对用户主目录的仓库路径。同一台机器只收对应编号，避免旧目录和 dxd_multi-thread 混入。

```bash
cd /home/moyu/exact_cover/Algorithm_DXD
H2=user@host2
H3=user@host3
H4=user@host4
remote_dir=exact_cover/Algorithm_DXD
base=results/runs/20261216_boxplot_5r
scp -r "$H2:$remote_dir/$base/node2" "$base/"
scp -r "$H3:$remote_dir/$base/node3" "$base/"
scp -r "$H4:$remote_dir/$base/node4" "$base/"
python3 -B deploy/boxplot_5r/manage.py status
python3 -B deploy/boxplot_5r/manage.py merge &&
python3 -B bin/validate_results.py thread --runs "$base/merged/runs.csv" --rounds 5
```

[manage.py](manage.py) 只读各节点的三个算法分表，核对配置、所属节点、完整键集合、重复、继承超时和成功解数。缺项或异常会中止，不会写出半份合并结果。memout 保留并单独计数，summary 的 errors 包含 memout。若需重新合并，先归档已有 merged 目录。

最终文件在 `results/runs/20261216_boxplot_5r/merged/`。runs.csv 共 42,960 条，每个算法 14,320 条，每个算法与线程组合 3,580 条。另有三个算法分表、summary.csv、各节点配置汇总 config.json 和实例归属表 assignment.csv。作箱线图只取 success 的 time_s，超时、继承超时和内存超限分开报告。按 instance 关联 assignment.csv 可追踪机器编号。
