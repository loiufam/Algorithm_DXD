#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
p=deploy/boxplot_5r
sha256sum --quiet -c "$p/checksums.sha256"
tar -czf ../boxplot_5r.tar.gz CMakeLists.txt include src test bin/main bin/batch_runner.py \
    bin/validate_results.py bin/benchmark_catalog.py "$p" \
    -T <(cut -c67- "$p/checksums.sha256" | grep '^data/')
cd ..
sha256sum boxplot_5r.tar.gz > boxplot_5r.tar.gz.sha256
