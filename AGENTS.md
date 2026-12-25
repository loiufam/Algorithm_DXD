# 7950X 实验记忆

本项目 2026-12-24 起采用三机方案。新会话先读 deploy/7950x/README.md。用户决定保持 BIOS 原状，未经要求不要调整 Precision Boost 或 PBO，也不要把它们记为已关闭。Linux 使用 amd-pstate-epp active、performance、全 32 个逻辑 CPU 上下限 4500000 kHz。CPU 8–15 优先，同核 SMT 兄弟相差 16，16T 再加入 0–7。先核实拓扑。
三台均为 Ryzen 9 7950X，16 物理核、128 GiB。建议 611-2 作 multi，另两台 single-a、single-b。multi 串行跑多线程及同机加速比基线，单线程机各默认 4×24 GiB，预算 96 GiB。按汇总表中成功且未超时的测例与求解器组合规划后续实验，保留输入摘要、版本和原始记录，实验管理中台监控。不要自动启动全量任务。
本次 Hybrid 验证入口为 bin/build_freq_probe.sh 和 bin/hybrid_frequency.py。见 results/freq_hybrid_20261224_224512/verified.csv 和 summary.csv。旧 deploy/boxplot_5r 四机计划只用于复现历史批次。
