#include "HybridDXD.h"
#include <fstream>
#include <iostream>
#include <stdexcept>

static void check(bool ok) {
    if (!ok) throw std::runtime_error("compact circuit check failed");
}

// Evaluate the actual circuit after the worker caches have been destroyed.
// Also verify that every successful decision covers the same columns on
// either branch, and each AND has disjoint supports.
int main(int argc, char** argv) {
    check(argc == 3);
    std::ifstream input(argv[1]);
    int n, m;
    input >> n >> m;
    std::vector<mpz_class> row(m);
    for (auto& mask : row) {
        int k; input >> k;
        while (k--) {
            int c; input >> c;
            mpz_setbit(mask.get_mpz_t(), c-1);
        }
    }
    Logger logger("");
    HybridDXD h(argv[1], logger, std::stoi(argv[2]), false);
    h.setThresholdRatio(0.025);
    check(h.runCompactBlocks());
    if (h.solutionCount == "0") {
        check(h.compactFactors.empty());
        return 0;
    }
    mpz_class total = 1, support = 0;
    for (const auto& f : h.compactFactors) {
        std::vector<mpz_class> count{0,1}, used{0,0};
        for (const auto& g : f.gates) {
            mpz_class value, cols;
            if (g.label >= 0) {
                check(g.right != 0 && (row.at(g.label) & used.at(g.right)) == 0);
                cols = row.at(g.label) | used.at(g.right);
                check(g.left == 0 || used.at(g.left) == cols);
                value = count.at(g.left) + count.at(g.right);
            } else {
                check(g.label == -3 && g.right > 1);
                value = 1;
                for (uint32_t j = 0; j < g.right; ++j) {
                    auto child = f.children.at(g.left+j);
                    check((cols & used.at(child)) == 0);
                    cols |= used.at(child);
                    value *= count.at(child);
                }
            }
            count.push_back(value);
            used.push_back(cols);
        }
        check((support & used.at(f.root)) == 0);
        support |= used.at(f.root);
        total *= count.at(f.root);
    }
    check(support == (mpz_class(1) << n) - 1);
    check(total.get_str() == h.solutionCount);
}
