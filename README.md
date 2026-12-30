# Exact Cover Solvers
 
This repository implements algorithms for solving the **exact cover problem** efficiently.

Key components include:
 
- **Dancing Links (DLX)** matrix representation for compact constraint encoding
- **Decision-DNNF / ZDD compilation** (DXD, DXZ) for knowledge compilation over exact cover instances
- **Dynamic connected-component detection** via Splay-tree Euler Tour Trees (SplayETT)
- **Parallel search** with OpenMP across independently decomposed sub-problems

---
 
## Table of Contents
 
1. [Requirements](#requirements)
2. [Build](#build)
3. [Usage](#usage)
   - [Examples](#examples)
4. [Benchmarks](#benchmarks)

---

## Requirements
 
| Component | Minimum version |
|-----------|----------------|
| OS | Ubuntu 22.04 |
| GCC / G++ | 11.4 |
| CMake | 3.22.1 |
| OpenMP | 4.0 |
 
**Verify OpenMP availability:**
 
```bash
echo | g++ -fopenmp -dM -E - | grep _OPENMP
```
 
The output is a date-coded integer.  Example: `_OPENMP 201511` → OpenMP 4.5.
 
**Install build dependencies:**
 
```bash
sudo apt update
sudo apt install -y build-essential cmake
```
 
**Install the `dxd` library:**
 
```
https://github.com/loiufam/Algorithm_DXD
```

---

## Build
 
```bash
mkdir build && cd build
 
# Debug build (assertions enabled, no optimisation)
cmake -DCMAKE_BUILD_TYPE=Debug -DCMAKE_EXPORT_COMPILE_COMMANDS=ON ..

# Release build (recommended for benchmarking)
cmake -DCMAKE_BUILD_TYPE=Release ..

make -j
```
 
The compiled binary is placed at `build/main`.
 
---


## Usage
 
```
./main -a <alg> -i <input> [-t <threads>] [-h]
```


### Examples
 
```bash
# Count solutions with single-thread DLX
./main -a dlx -i example.txt
 
# DXZ always runs on one thread. It accepts and ignores -t/--threads.
./main -a dxz -i example.txt
 
# Single-thread DXD (Decision-DNNF compilation)
./main -a dxd -i example.txt -t 1
 
# DynDXD with 8 threads (Dynamic connected-component)
./main -a ddxd -i example.txt -t 8
 
```

---
 
### Hybrid runtime defaults

Single-configuration CMake builds default to Release. To select a different
configuration, pass an explicit build type such as `-DCMAKE_BUILD_TYPE=Debug`.

```bash
./main -a hybrid --hybrid-engine runtime -t 16 -i example.txt
```

The runtime engine lets spare workers share a dense component's residual
memo table. Eligible components with 18–19 columns may use one helper,
and 20-column components may use two. All workers count toward `-t`.
Only the owner traverses dancing links and merges branches in row order.
Each mask is computed once per table. With `--enable-cc-stats`,
`Hybrid Residual Helper States` counts the subset of `Hybrid Residual Mask States`
computed by helpers.

Linux builds also pool decision nodes in 8 MiB slabs after the first
8192 nodes per worker in a residual search. Slabs request transparent
huge pages when available and remain mapped until their last control
block is released, which can increase peak memory.

Both optimizations are on by default. For controlled comparisons,
`DXD_HYBRID_INNER=0` disables residual helpers and
`DXD_HYBRID_NODE_POOL=0` restores standard node allocation.
Use the same settings for all thread counts in a scaling comparison.

## Benchmarks

Four dataset collections are stored under the `benchmark/` directory.
 
| Directory | Format | Description |
|-----------|--------|-------------|
| `benchmark/exact_cover_benchmark/` | Standard exact-cover format | Classic exact cover instances |
| `benchmark/run_set/` | Graph-derived format | Instances generated from network graphs (Topology Zoo and Rome) |

---
