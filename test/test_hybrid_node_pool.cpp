// Build with C++17 and -pthread. Exercise lifetime beyond both pool and worker.
#include "../include/HybridNodePool.h"
#include <atomic>
#include <cstdlib>
#include <thread>
#include <vector>

namespace {
std::atomic<int> live{0};
struct alignas(64) Node {
    explicit Node(int i) : index(i) { ++live; }
    ~Node() { --live; }
    int index;
};
}

int main() {
    constexpr int count = 160000;
    std::vector<std::shared_ptr<Node>> nodes(count);
    std::thread producer([&] {
        hybrid_detail::NodePool pool;
        for (int i = 0; i < count; ++i) nodes[i] = pool.make<Node>(i, i);
    });
    producer.join();
    if (live != count) return 1;
    std::weak_ptr<Node> last = nodes.back();
    auto release = [&](int parity) {
        for (int i = parity; i < count; i += 2) {
            if (nodes[i]->index != i) std::abort();
            nodes[i].reset();
        }
    };
    std::thread worker(release, 1);
    release(0);
    worker.join();
    if (live != 0 || !last.expired()) return 1;
    last.reset();
}
