#include "../include/DynDXDProfile.h"
#include "../include/DXD.h"
#include "../include/ParallelTaskQueue.h"

#include <numeric>
#include <stdexcept>
#ifdef __linux__
#include <sys/resource.h>
#include <unistd.h>
#endif

namespace {

size_t blockArea(const Block& block) {
    return block.rows.size() * block.cols.size();
}

size_t selectInitialProbeBlock(const vector<Block>& blocks,
                               size_t initialArea,
                               size_t areaThreshold) {
    if (blocks.empty()) return 0;

    const bool chooseSmallest = initialArea > areaThreshold;
    size_t best = 0;
    for (size_t i = 1; i < blocks.size(); ++i) {
        const size_t area = blockArea(blocks[i]);
        const size_t bestArea = blockArea(blocks[best]);
        const bool betterArea = chooseSmallest ? area < bestArea
                                               : area > bestArea;
        const bool betterTieBreak =
            area == bestArea &&
            (blocks[i].rows.size() < blocks[best].rows.size() ||
             (blocks[i].rows.size() == blocks[best].rows.size() &&
              (blocks[i].cols.size() < blocks[best].cols.size() ||
               (blocks[i].cols.size() == blocks[best].cols.size() &&
                !blocks[i].rows.empty() && !blocks[best].rows.empty() &&
                *blocks[i].rows.begin() < *blocks[best].rows.begin()))));
        if (betterArea || betterTieBreak) {
            best = i;
        }
    }
    return best;
}

}  // namespace

DanceDNNF::~DanceDNNF() = default;

class DanceDNNF::TaskScheduler {
public:
    TaskScheduler(DanceDNNF& owner, int threadCount)
        : owner_(owner),
          threadCount_(threadCount) {}

    bool shouldSchedule(const vector<Block>& blocks) const {
        return blocks.size() > 1;
    }

    std::pair<DNNFResult, shared_ptr<DNNFNode>> runGroup(
        vector<Block>& blocks, int parentDepth,
        vector<DecompositionPolicy> policies) {
        if (policies.size() != blocks.size()) {
            policies.assign(blocks.size(), DecompositionPolicy{});
        }
        const int count = static_cast<int>(blocks.size());
        if (count == 0) return {DNNFResult(1), owner_.T};
        if (count > 1) ensureQueue();

        const bool collectStats = owner_.collectDetailedSearchStats();
        auto group = std::make_shared<Group>(count, collectStats);
        // Longest-processing-time order starts heavy components early so the
        // scheduling tail is bounded by the largest subproblem.
        vector<int> taskOrder(static_cast<size_t>(count));
        std::iota(taskOrder.begin(), taskOrder.end(), 0);
        std::stable_sort(
            taskOrder.begin(), taskOrder.end(),
            [&](int lhs, int rhs) {
                return blockArea(blocks[lhs]) > blockArea(blocks[rhs]);
            });
        for (int i : taskOrder) {
            Task task;
            // runGroup waits for all tasks. Borrowing avoids allocating a copy
            // of each block when a worker pops its task under memory pressure.
            task.block = &blocks[i];
            task.policy = std::move(policies[i]);
            task.depth = parentDepth + 1;
            task.index = i;
            task.group = group;
            if (collectStats) {
                task.rows = task.block->rows.size();
                task.cols = task.block->cols.size();
            }
            if (count == 1) {
                execute(task);
            } else {
                queue_->enqueue(std::move(task));
            }
        }

        while (group->pending.load(std::memory_order_acquire) > 0) {
            Task task;
            if (queue_->tryPop(task)) {
                execute(task);
            } else {
                std::this_thread::yield();
            }
        }

        if (collectStats) {
            owner_.currentSearchState().mergeStatsFrom(group->searchStats);
            logTaskGroup(group, parentDepth, count);
        }

        if (owner_.memoryLimitReached) throw std::bad_alloc();
        if (group->timeout.load(std::memory_order_acquire)) {
            throw std::runtime_error("Time bound broken");
        }
        if (group->failure.load(std::memory_order_acquire)) {
            return {DNNFResult(0), owner_.F};
        }

        DNNFResult totalResult(1);
        vector<shared_ptr<DNNFNode>> subNodes;
        subNodes.reserve(static_cast<size_t>(count));
        for (int i = 0; i < count; ++i) {
            totalResult = totalResult * group->results[i];
            if (group->nodes[i]) subNodes.push_back(group->nodes[i]);
        }
        return {totalResult, owner_.buildDecomposableNode(subNodes)};
    }

private:
    struct Group {
        Group(int count, bool collectStats)
            : pending(count),
              results(static_cast<size_t>(count)),
              nodes(static_cast<size_t>(count), nullptr),
              collectStats(collectStats),
              taskStats(
                  collectStats ? static_cast<size_t>(count) : size_t{0}) {}

        std::atomic<int> pending{0};
        std::atomic<bool> failure{false};
        std::atomic<bool> timeout{false};
        vector<DNNFResult> results;
        vector<shared_ptr<DNNFNode>> nodes;
        bool collectStats = false;
        vector<ThreadRunStats> taskStats;
        std::mutex statsMutex;
        SearchState searchStats;
    };

    struct Task {
        Task() = default;

        Block* block = nullptr;
        DecompositionPolicy policy;
        int depth = 0;
        int index = 0;
        size_t rows = 0;
        size_t cols = 0;
        shared_ptr<Group> group;
    };

    void ensureQueue() {
        if (queue_) return;
        try {
            queue_ = std::make_unique<ParallelTaskQueue<Task>>(
                threadCount_, [this](Task& task) { execute(task); });
        } catch (const std::system_error& e) {
            if (e.code() == std::errc::not_enough_memory) throw std::bad_alloc();
#ifdef __linux__
            // EAGAIN can also mean a thread quota. Check address-space pressure
            // before attributing a thread startup failure to the memory limit.
            rlimit address{}, stack{};
            unsigned long pages = 0;
            if (e.code() == std::errc::resource_unavailable_try_again &&
                getrlimit(RLIMIT_AS, &address) == 0 &&
                getrlimit(RLIMIT_STACK, &stack) == 0 &&
                address.rlim_cur != RLIM_INFINITY &&
                (std::ifstream("/proc/self/statm") >> pages)) {
                const auto stackBytes = stack.rlim_cur == RLIM_INFINITY
                    ? 2UL * 1024 * 1024 : stack.rlim_cur;
                const auto used = pages * sysconf(_SC_PAGESIZE);
                if (used + (threadCount_ - 1) * stackBytes >= address.rlim_cur) {
                    throw std::bad_alloc();
                }
            }
#endif
            throw;
        }
    }

    void execute(Task& task) {
        if (owner_.memoryLimitReached ||
            task.group->failure.load(std::memory_order_acquire) ||
            task.group->timeout.load(std::memory_order_acquire)) {
            task.group->pending.fetch_sub(1, std::memory_order_acq_rel);
            return;
        }

        const auto taskStart = task.group->collectStats
            ? std::chrono::steady_clock::now()
            : std::chrono::steady_clock::time_point{};
        SearchState* previousState = activeSearchState;
        DecompositionPolicy* previousPolicy = activeDecompositionPolicy;
        SearchState taskState;
        taskState.collectStats = task.group->collectStats;
        taskState.mutation.enabled = task.group->collectStats;
        activeSearchState = &taskState;
        activeDecompositionPolicy = &task.policy;

        try {
            auto result = owner_.DXD(*task.block, task.depth);
            if (result.first.isZero()) {
                task.group->failure.store(
                    true, std::memory_order_release);
            } else {
                task.group->results[task.index] = std::move(result.first);
                task.group->nodes[task.index] = std::move(result.second);
            }
        } catch (const std::bad_alloc&) {
            owner_.memoryLimitReached = true;
        } catch (const std::runtime_error& e) {
            if (std::string(e.what()).find("Time bound") !=
                std::string::npos) {
                task.group->timeout.store(
                    true, std::memory_order_release);
            } else {
                task.group->failure.store(
                    true, std::memory_order_release);
            }
        } catch (...) {
            task.group->failure.store(
                true, std::memory_order_release);
        }

        if (task.group->collectStats) {
            ThreadRunStats stats;
            stats.taskIndex = task.index;
            stats.ompThread = -1;
            stats.rows = task.rows;
            stats.cols = task.cols;
            stats.solveSeconds = elapsedSeconds(taskStart);
            stats.cacheReads = taskState.cacheReads;
            stats.cacheHits = taskState.cacheHits;
            stats.cacheWrites = taskState.cacheWrites;
            stats.nodeLookups = taskState.nodeLookups;
            stats.nodeLookupHits = taskState.nodeLookupHits;
            stats.nodeInserts = taskState.nodeInserts;
            stats.nodesAllocated = taskState.nodesAllocated;
            stats.cacheReadSeconds = taskState.cacheReadSeconds;
            stats.cacheWriteSeconds = taskState.cacheWriteSeconds;
            stats.stateHashSeconds = taskState.stateHashSeconds;
            stats.chooseColumnSeconds =
                taskState.chooseColumnSeconds;
            stats.decompositionProbeSeconds =
                taskState.decompositionProbeSeconds;
            stats.nodeLookupSeconds = taskState.nodeLookupSeconds;
            stats.nodeInsertSeconds = taskState.nodeInsertSeconds;
            stats.stateHashCalls = taskState.stateHashCalls;
            stats.chooseColumnCalls = taskState.chooseColumnCalls;
            stats.decompositionProbeCalls =
                taskState.decompositionProbeCalls;
            stats.cacheKeyColumns = taskState.cacheKeyColumns;
            stats.lockWaitSeconds = taskState.lockWaitSeconds;
            stats.coverSeconds = taskState.mutation.coverSeconds;
            stats.uncoverSeconds =
                taskState.mutation.uncoverSeconds;
            stats.coverSetSeconds =
                taskState.mutation.coverSetSeconds;
            stats.uncoverSetSeconds =
                taskState.mutation.uncoverSetSeconds;
            stats.removedRowsClearSeconds =
                taskState.mutation.removedRowsClearSeconds;
            stats.coverCalls = taskState.mutation.coverCalls;
            stats.uncoverCalls =
                taskState.mutation.uncoverCalls;
            stats.coverSetOps =
                taskState.mutation.coverSetOps;
            stats.uncoverSetOps =
                taskState.mutation.uncoverSetOps;
            stats.removedRowsClearCalls =
                taskState.mutation.removedRowsClearCalls;
            task.group->taskStats[task.index] = std::move(stats);
            std::lock_guard<std::mutex> lock(task.group->statsMutex);
            task.group->searchStats.mergeStatsFrom(taskState);
        }
        activeDecompositionPolicy = previousPolicy;
        activeSearchState = previousState;
        task.group->pending.fetch_sub(1, std::memory_order_acq_rel);
    }

    void logTaskGroup(const shared_ptr<Group>& group, int parentDepth,
                      int count) {
        std::lock_guard<std::mutex> logLock(logMutex_);
        double totalCpu = 0.0;
        double maximum = 0.0;
        size_t executed = 0;
        for (int i = 0; i < count; ++i) {
            const ThreadRunStats& stats = group->taskStats[i];
            const bool ran = stats.taskIndex >= 0;
            const double hitRate =
                stats.cacheReads == 0
                    ? 0.0
                    : static_cast<double>(stats.cacheHits) /
                          stats.cacheReads;
            owner_.logger.logLine(
                "[thread-task] task=" + std::to_string(stats.taskIndex) +
                " group_depth=" + std::to_string(parentDepth) +
                " rows=" + std::to_string(stats.rows) +
                " cols=" + std::to_string(stats.cols) +
                " area=" + std::to_string(stats.rows * stats.cols) +
                " solve_sec=" + std::to_string(stats.solveSeconds) +
                " cache_reads=" + std::to_string(stats.cacheReads) +
                " cache_hits=" + std::to_string(stats.cacheHits) +
                " cache_hit_rate=" + std::to_string(hitRate) +
                " nodes_allocated=" +
                std::to_string(stats.nodesAllocated));
            if (ran) {
                ++executed;
                totalCpu += stats.solveSeconds;
                maximum = std::max(maximum, stats.solveSeconds);
            }
        }
        owner_.logger.logLine(
            "[thread-task-group] group_depth=" +
            std::to_string(parentDepth) +
            " tasks=" + std::to_string(count) +
            " executed=" + std::to_string(executed) +
            " cpu=" + std::to_string(totalCpu) +
            " max=" + std::to_string(maximum));
    }

    DanceDNNF& owner_;
    const int threadCount_;
    std::unique_ptr<ParallelTaskQueue<Task>> queue_;
    std::mutex logMutex_;
};

shared_ptr<DNNFNode> DanceDNNF::buildDecisionNode(int r, shared_ptr<DNNFNode> lo, shared_ptr<DNNFNode> hi) {
    if (hi == F) {
        return lo;
    }

    DecisionNodeKey key{r, lo->id, hi->id};
    SearchState& state = currentSearchState();
    const auto lookupStart = state.collectStats
                                 ? std::chrono::steady_clock::now()
                                 : std::chrono::steady_clock::time_point{};
    auto it = state.nodeTable.find(key);
    if (state.collectStats) {
        state.nodeLookupSeconds += elapsedSeconds(lookupStart);
        ++state.nodeLookups;
    }
    if (it != state.nodeTable.end()) {
        if (auto cached = it->second.lock()) {
            if (state.collectStats) ++state.nodeLookupHits;
            return cached;
        }
        state.nodeTable.erase(it);
    }

    auto decision_node = make_shared<DNNFNode>(
        state.allocateNodeId(), NodeType::Decision, lo, hi);
    if (!skipDNNFSize) {
        createdDNNFNodes.fetch_add(1, std::memory_order_relaxed);
    }
    decision_node->label = r;

    const auto insertStart = state.collectStats
                                 ? std::chrono::steady_clock::now()
                                 : std::chrono::steady_clock::time_point{};
    state.nodeTable[key] = decision_node;
    if (state.collectStats) {
        state.nodeInsertSeconds += elapsedSeconds(insertStart);
        ++state.nodeInserts;
    }

    return decision_node;
}

shared_ptr<DNNFNode> DanceDNNF::buildDecomposableNode(vector<shared_ptr<DNNFNode>>& subDNNFs) {
    SearchState& state = currentSearchState();
    auto decompose_node = make_shared<DNNFNode>(
        state.allocateNodeId(), NodeType::Decomposed, -3);
    if (!skipDNNFSize) {
        createdDNNFNodes.fetch_add(1, std::memory_order_relaxed);
    }
    decompose_node->children = subDNNFs;
    return decompose_node;
}

//   Process each independent block sequentially.
//   Returns the product of solution counts AND the Decomposed-AND node that
//   connects all sub-DNNF roots (enabling independent AND decomposition).
std::pair<DNNFResult, shared_ptr<DNNFNode>> DanceDNNF::serialSearch(
    vector<Block>& blocks, int parent_depth,
    vector<DecompositionPolicy> policies) {

    DNNFResult totalResult(1);
    vector<shared_ptr<DNNFNode>> subNodes;
    subNodes.reserve(blocks.size());

    if (policies.size() != blocks.size()) {
        policies.assign(blocks.size(), DecompositionPolicy{});
    }

    const bool needsComponentTrees =
        isDynDXD() &&
        std::any_of(policies.begin(), policies.end(),
                    [](const DecompositionPolicy& policy) {
                        return policy.phase == CCProbePhase::Ett;
                    });
    DecompositionPolicy& policy = currentDecompositionPolicy();
    const DecompositionPolicy outerPolicy = policy;
    auto searchIndependentBlock =
        [&](Block& childBlock)
        -> std::pair<DNNFResult, shared_ptr<DNNFNode>> {
        SearchState* previousState = activeSearchState;
        SearchState childState;
        childState.collectStats = collectDetailedSearchStats();
        childState.mutation.enabled = collectDetailedSearchStats();
        activeSearchState = &childState;
        try {
            auto result = DXD(childBlock, parent_depth + 1);
            if (childState.collectStats) {
                SearchState& aggregate =
                    previousState ? *previousState : mainSearchState;
                aggregate.mergeStatsFrom(childState);
            }
            activeSearchState = previousState;
            return result;
        } catch (...) {
            if (childState.collectStats) {
                SearchState& aggregate =
                    previousState ? *previousState : mainSearchState;
                aggregate.mergeStatsFrom(childState);
            }
            activeSearchState = previousState;
            throw;
        }
    };

    if (!needsComponentTrees || getComponents().empty()) {
        try {
            for (size_t i = 0; i < blocks.size(); ++i) {
                policy = policies[i];
                auto [result, node] = searchIndependentBlock(blocks[i]);
                if (result.isZero()) {
                    policy = outerPolicy;
                    return {DNNFResult(0), F};
                }
                totalResult = totalResult * result;
                subNodes.push_back(node);
            }
        } catch (...) {
            policy = outerPolicy;
            throw;
        }
        policy = outerPolicy;
        auto decompNode = buildDecomposableNode(subNodes);
        return {totalResult, decompNode};
    }

    SubGraph*& subgraphRoute = currentSubgraphRoute();
    SubGraph* outerSubgraph = subgraphRoute;

    std::vector<std::vector<std::unique_ptr<splaytree::EulerTourTree>>> stash;

    auto& comps = getComponents();

    std::vector<std::unique_ptr<splaytree::EulerTourTree>> forest;
    forest.swap(comps);
    stash.resize(blocks.size());
    std::vector<bool> used(forest.size(), false);
    for (size_t i = 0; i < blocks.size(); ++i) {
        if (policies[i].phase != CCProbePhase::Ett) continue;
        for (size_t j = 0; j < forest.size(); ++j) {
            if (used[j] || !forest[j]) continue;
            const int representative = forest[j]->getAnyVertex();
            if (representative >= 0 && blocks[i].rows.count(representative)) {
                stash[i].push_back(std::move(forest[j]));
                used[j] = true;
                break;
            }
        }
        if (stash[i].empty()) {
            for (auto& tree : stash)
                for (auto& component : tree)
                    if (component) comps.push_back(std::move(component));
            for (auto& tree : forest)
                if (tree) comps.push_back(std::move(tree));
            subgraphRoute = outerSubgraph;
            return {DNNFResult(0), F};
        }
    }
    for (size_t j = 0; j < forest.size(); ++j) {
        if (!used[j] && forest[j]) {
            // The forest must describe exactly the blocks being searched.
            for (auto& tree : stash)
                for (auto& component : tree)
                    if (component) comps.push_back(std::move(component));
            for (auto& tree : forest)
                if (tree) comps.push_back(std::move(tree));
            subgraphRoute = outerSubgraph;
            return {DNNFResult(0), F};
        }
    }

    auto restoreStash = [&]() {
        comps.clear();
        for (auto& t : stash)
            for (auto& component : t)
                if (component) comps.push_back(std::move(component));
        subgraphRoute = outerSubgraph;
    };

    try {
        for (size_t i = 0; i < blocks.size(); ++i) {
        const bool usesComponentTree =
            policies[i].phase == CCProbePhase::Ett;

        if (usesComponentTree && stash[i].empty()) {
            std::cerr << "serialSearch: component " << i << " missing\n";
            restoreStash();
            policy = outerPolicy;
            return {DNNFResult(0), F};
        }

        if (usesComponentTree) {
            int anyV = stash[i].front()->getAnyVertex();
            subgraphRoute =
                (anyV >= 0) ? currentGraph()->subgraphOf(anyV) : nullptr;
            for (auto& component : stash[i]) {
                comps.push_back(std::move(component));
            }
        } else {
            subgraphRoute = nullptr;
        }

        policy = policies[i];

        std::pair<DNNFResult, shared_ptr<DNNFNode>> childResult;
        try {
            childResult = searchIndependentBlock(blocks[i]);
        } catch (...) {
            policy = outerPolicy;
            throw;
        }
        auto& [result, node] = childResult;

        if (usesComponentTree) {
            stash[i] = std::move(comps);
            comps.clear();
        }

        if (result.isZero()) {
            restoreStash();
            policy = outerPolicy;
            return {DNNFResult(0), F};
        }
        totalResult = totalResult * result;
        subNodes.push_back(node);
        }
    } catch (...) {
        size_t target = 0;
        while (target < stash.size() && !stash[target].empty()) {
            ++target;
        }
        if (target == stash.size() && !stash.empty()) target = 0;
        if (target < stash.size()) {
            for (auto& component : comps) {
                if (component) stash[target].push_back(std::move(component));
            }
            comps.clear();
        }
        restoreStash();
        policy = outerPolicy;
        throw;
    }
    restoreStash();
    policy = outerPolicy;

    auto decompNode = buildDecomposableNode(subNodes);
    return {totalResult, decompNode};
}

//   Submit every independent block to the same persistent scheduler used by
//   HybridDXD.  Nested decompositions recursively enqueue more tasks; waiting
//   threads help execute them, so a single heavy root block cannot leave the
//   rest of the worker pool idle when it later exposes parallel work.
std::pair<DNNFResult, shared_ptr<DNNFNode>> DanceDNNF::parallelScheduledSearch(
    vector<Block>& blocks, int parent_depth, bool,
    vector<DecompositionPolicy> policies) {
    if (!taskScheduler_) {
        throw std::runtime_error("DXD task scheduler unavailable");
    }
    if (!taskScheduler_->shouldSchedule(blocks)) {
        return serialSearch(
            blocks, parent_depth, std::move(policies));
    }
    return taskScheduler_->runGroup(
        blocks, parent_depth, std::move(policies));
}

//   Launch one OpenMP thread per independent block.
//   Returns the product of counts AND the Decomposed-AND node.
std::pair<DNNFResult, shared_ptr<DNNFNode>> DanceDNNF::parallelSearchUseOmp(
    vector<Block>& blocks, int parent_depth, bool componentTreesAvailable,
    vector<DecompositionPolicy> policies) {

    const int n = blocks.size();
    if (policies.size() != blocks.size()) {
        policies.assign(blocks.size(), DecompositionPolicy{});
    }
    std::atomic<bool> has_failure(false);
    std::atomic<bool> has_timeout(false);

    std::vector<std::unique_ptr<splaytree::EulerTourTree>> extracted(n);
    
    auto& comps = getComponents();
    bool manageTrees = isDynDXD() && componentTreesAvailable;
    const bool manageThreadState = isDynDXD();
    if (manageTrees) {
        std::vector<int> treeForBlock(n, -1);
        std::vector<bool> treeUsed(comps.size(), false);
        for (int i = 0; i < n && manageTrees; ++i) {
            if (policies[i].phase != CCProbePhase::Ett) continue;
            for (size_t j = 0; j < comps.size(); ++j) {
                if (treeUsed[j] || !comps[j]) continue;
                const int representative = comps[j]->getAnyVertex();
                if (representative >= 0 && blocks[i].rows.count(representative)) {
                    treeForBlock[i] = static_cast<int>(j);
                    treeUsed[j] = true;
                    break;
                }
            }
            if (treeForBlock[i] < 0) manageTrees = false;
        }
        if (manageTrees) {
            for (int i = 0; i < n; ++i) {
                if (treeForBlock[i] >= 0) {
                    // Preserve the parent forest for rollback across sibling branches.
                    extracted[i] =
                        comps[treeForBlock[i]]->clone();
                }
            }
        }
    }

    std::vector<DNNFResult> results(n);
    std::vector<shared_ptr<DNNFNode>>  nodes(n, nullptr);
    std::vector<ThreadRunStats> taskStats;
    std::mutex taskStatsMutex;
    if (debug) taskStats.reserve(n);

    #pragma omp parallel for schedule(dynamic)
    for (int i = 0; i < n; i++) {
        if (has_failure.load(std::memory_order_acquire) || 
            has_timeout.load(std::memory_order_acquire)) {
            continue;
        }

        std::unique_ptr<ThreadLocalState> outerTls;
        if (manageThreadState) {
            outerTls = std::move(tlsState);
        }

        SearchState* previousState = activeSearchState;
        SearchState taskState;
        taskState.collectStats = collectDetailedSearchStats();
        taskState.mutation.enabled = collectDetailedSearchStats();
        activeSearchState = &taskState;
        const auto taskStart = std::chrono::steady_clock::now();
        const int ompThread = omp_get_thread_num();

        try {
            // === 初始化线程局部状态 ===
            if(manageThreadState) {
                const int outerDepth = outerTls ? outerTls->decompose_depth : 0;
                initThreadLocalState(blocks[i],
                    manageTrees ? std::move(extracted[i]) : nullptr);
                if (tlsState) {
                    tlsState->decompose_depth = outerDepth + 1;
                    tlsState->decompositionPolicy = policies[i];
                    if (!manageTrees &&
                        tlsState->decompositionPolicy.phase == CCProbePhase::Ett) {
                        tlsState->decompositionPolicy.phase =
                            tlsState->decompositionPolicy.ettFailureAction ==
                                    EttFailureAction::FallbackToBfs
                                ? CCProbePhase::Bfs
                                : CCProbePhase::Disabled;
                    }
                }
            }

            // === 执行搜索 ===
            auto [result, node] = DXD(blocks[i], parent_depth + 1);

            if (result.isZero()) {
                has_failure.store(true, std::memory_order_release);
            } else {
                results[i] = result;
                nodes[i] = node;
            }
        } catch (const std::runtime_error& e) {
            std::string msg = e.what();
            if (msg.find("Time bound") != std::string::npos) {
                has_timeout.store(true, std::memory_order_release);
            } else {
                has_failure.store(true, std::memory_order_release);
                std::cerr << "Thread " << omp_get_thread_num() 
                         << " error: " << msg << "\n";
            }
        } catch (const std::exception& e) {
            has_failure.store(true, std::memory_order_release);
            std::cerr << "Thread " << omp_get_thread_num() 
                     << " exception: " << e.what() << "\n";
        } catch (...) {
            has_failure.store(true, std::memory_order_release);
            std::cerr << "Thread " << omp_get_thread_num() 
                     << " unknown error\n";
        }

        if (manageThreadState) {
            cleanupThreadLocalState();
            tlsState = std::move(outerTls);
        }

        const double taskSeconds = elapsedSeconds(taskStart);
        if (debug) {
            ThreadRunStats stats;
            stats.taskIndex = i;
            stats.ompThread = ompThread;
            stats.rows = blocks[i].rows.size();
            stats.cols = blocks[i].cols.size();
            stats.solveSeconds = taskSeconds;
            stats.cacheReads = taskState.cacheReads;
            stats.cacheHits = taskState.cacheHits;
            stats.cacheWrites = taskState.cacheWrites;
            stats.nodeLookups = taskState.nodeLookups;
            stats.nodeLookupHits = taskState.nodeLookupHits;
            stats.nodeInserts = taskState.nodeInserts;
            stats.nodesAllocated = taskState.nodesAllocated;
            stats.cacheReadSeconds = taskState.cacheReadSeconds;
            stats.cacheWriteSeconds = taskState.cacheWriteSeconds;
            stats.stateHashSeconds = taskState.stateHashSeconds;
            stats.chooseColumnSeconds = taskState.chooseColumnSeconds;
            stats.decompositionProbeSeconds =
                taskState.decompositionProbeSeconds;
            stats.nodeLookupSeconds = taskState.nodeLookupSeconds;
            stats.nodeInsertSeconds = taskState.nodeInsertSeconds;
            stats.stateHashCalls = taskState.stateHashCalls;
            stats.chooseColumnCalls = taskState.chooseColumnCalls;
            stats.decompositionProbeCalls =
                taskState.decompositionProbeCalls;
            stats.cacheKeyColumns = taskState.cacheKeyColumns;
            stats.lockWaitSeconds = taskState.lockWaitSeconds;
            stats.coverSeconds = taskState.mutation.coverSeconds;
            stats.uncoverSeconds = taskState.mutation.uncoverSeconds;
            stats.coverSetSeconds = taskState.mutation.coverSetSeconds;
            stats.uncoverSetSeconds = taskState.mutation.uncoverSetSeconds;
            stats.removedRowsClearSeconds =
                taskState.mutation.removedRowsClearSeconds;
            stats.coverCalls = taskState.mutation.coverCalls;
            stats.uncoverCalls = taskState.mutation.uncoverCalls;
            stats.coverSetOps = taskState.mutation.coverSetOps;
            stats.uncoverSetOps = taskState.mutation.uncoverSetOps;
            stats.removedRowsClearCalls =
                taskState.mutation.removedRowsClearCalls;

            std::lock_guard<std::mutex> statsLock(taskStatsMutex);
            taskStats.push_back(stats);
        }
        activeSearchState = previousState;
    }

    if (debug && !taskStats.empty()) {
        std::sort(taskStats.begin(), taskStats.end(),
                  [](const ThreadRunStats& left, const ThreadRunStats& right) {
                      return left.taskIndex < right.taskIndex;
                  });

        for (const ThreadRunStats& stats : taskStats) {
            const double hitRate =
                stats.cacheReads == 0
                    ? 0.0
                    : static_cast<double>(stats.cacheHits) / stats.cacheReads;
            logger.logLine(
                "[thread-task] task=" + std::to_string(stats.taskIndex) +
                " omp_thread=" + std::to_string(stats.ompThread) +
                " rows=" + std::to_string(stats.rows) +
                " cols=" + std::to_string(stats.cols) +
                " area=" + std::to_string(stats.rows * stats.cols) +
                " solve_sec=" + std::to_string(stats.solveSeconds) +
                " cache_reads=" + std::to_string(stats.cacheReads) +
                " cache_hits=" + std::to_string(stats.cacheHits) +
                " cache_hit_rate=" + std::to_string(hitRate) +
                " cache_writes=" + std::to_string(stats.cacheWrites) +
                " nodes_allocated=" + std::to_string(stats.nodesAllocated) +
                " cache_read_sec=" + std::to_string(stats.cacheReadSeconds) +
                " cache_write_sec=" + std::to_string(stats.cacheWriteSeconds) +
                " state_hash_sec=" + std::to_string(stats.stateHashSeconds) +
                " choose_col_sec=" +
                std::to_string(stats.chooseColumnSeconds) +
                " probe_sec=" +
                std::to_string(stats.decompositionProbeSeconds) +
                " node_lookup_sec=" + std::to_string(stats.nodeLookupSeconds) +
                " node_insert_sec=" + std::to_string(stats.nodeInsertSeconds) +
                " state_hash_calls=" + std::to_string(stats.stateHashCalls) +
                " choose_col_calls=" +
                std::to_string(stats.chooseColumnCalls) +
                " probe_calls=" +
                std::to_string(stats.decompositionProbeCalls) +
                " cache_key_columns=" +
                std::to_string(stats.cacheKeyColumns) +
                " cover_sec=" + std::to_string(stats.coverSeconds) +
                " uncover_sec=" + std::to_string(stats.uncoverSeconds) +
                " cover_set_sec=" + std::to_string(stats.coverSetSeconds) +
                " uncover_set_sec=" + std::to_string(stats.uncoverSetSeconds) +
                " removed_rows_clear_sec=" +
                std::to_string(stats.removedRowsClearSeconds) +
                " cover_calls=" + std::to_string(stats.coverCalls) +
                " uncover_calls=" + std::to_string(stats.uncoverCalls) +
                " cover_set_ops=" + std::to_string(stats.coverSetOps) +
                " uncover_set_ops=" + std::to_string(stats.uncoverSetOps) +
                " removed_rows_clear_calls=" +
                std::to_string(stats.removedRowsClearCalls) +
                " lock_wait_sec=" + std::to_string(stats.lockWaitSeconds));
        }

        std::map<int, ThreadRunStats> perThread;
        for (const ThreadRunStats& stats : taskStats) {
            ThreadRunStats& aggregate = perThread[stats.ompThread];
            aggregate.ompThread = stats.ompThread;
            aggregate.rows += stats.rows;
            aggregate.cols += stats.cols;
            aggregate.solveSeconds += stats.solveSeconds;
            aggregate.cacheReads += stats.cacheReads;
            aggregate.cacheHits += stats.cacheHits;
            aggregate.cacheWrites += stats.cacheWrites;
            aggregate.nodeLookups += stats.nodeLookups;
            aggregate.nodeLookupHits += stats.nodeLookupHits;
            aggregate.nodeInserts += stats.nodeInserts;
            aggregate.nodesAllocated += stats.nodesAllocated;
            aggregate.cacheReadSeconds += stats.cacheReadSeconds;
            aggregate.cacheWriteSeconds += stats.cacheWriteSeconds;
            aggregate.stateHashSeconds += stats.stateHashSeconds;
            aggregate.chooseColumnSeconds += stats.chooseColumnSeconds;
            aggregate.decompositionProbeSeconds +=
                stats.decompositionProbeSeconds;
            aggregate.nodeLookupSeconds += stats.nodeLookupSeconds;
            aggregate.nodeInsertSeconds += stats.nodeInsertSeconds;
            aggregate.stateHashCalls += stats.stateHashCalls;
            aggregate.chooseColumnCalls += stats.chooseColumnCalls;
            aggregate.decompositionProbeCalls +=
                stats.decompositionProbeCalls;
            aggregate.cacheKeyColumns += stats.cacheKeyColumns;
            aggregate.lockWaitSeconds += stats.lockWaitSeconds;
            aggregate.coverSeconds += stats.coverSeconds;
            aggregate.uncoverSeconds += stats.uncoverSeconds;
            aggregate.coverSetSeconds += stats.coverSetSeconds;
            aggregate.uncoverSetSeconds += stats.uncoverSetSeconds;
            aggregate.removedRowsClearSeconds +=
                stats.removedRowsClearSeconds;
            aggregate.coverCalls += stats.coverCalls;
            aggregate.uncoverCalls += stats.uncoverCalls;
            aggregate.coverSetOps += stats.coverSetOps;
            aggregate.uncoverSetOps += stats.uncoverSetOps;
            aggregate.removedRowsClearCalls +=
                stats.removedRowsClearCalls;
        }
        for (const auto& [threadId, stats] : perThread) {
            const double hitRate =
                stats.cacheReads == 0
                    ? 0.0
                    : static_cast<double>(stats.cacheHits) / stats.cacheReads;
            logger.logLine(
                "[thread-summary] omp_thread=" + std::to_string(threadId) +
                " solve_sec=" + std::to_string(stats.solveSeconds) +
                " cache_hit_rate=" + std::to_string(hitRate) +
                " cache_read_sec=" + std::to_string(stats.cacheReadSeconds) +
                " cache_write_sec=" + std::to_string(stats.cacheWriteSeconds) +
                " state_hash_sec=" + std::to_string(stats.stateHashSeconds) +
                " choose_col_sec=" +
                std::to_string(stats.chooseColumnSeconds) +
                " probe_sec=" +
                std::to_string(stats.decompositionProbeSeconds) +
                " node_lookup_sec=" + std::to_string(stats.nodeLookupSeconds) +
                " node_insert_sec=" + std::to_string(stats.nodeInsertSeconds) +
                " cover_sec=" + std::to_string(stats.coverSeconds) +
                " uncover_sec=" + std::to_string(stats.uncoverSeconds) +
                " cover_set_sec=" + std::to_string(stats.coverSetSeconds) +
                " uncover_set_sec=" + std::to_string(stats.uncoverSetSeconds) +
                " removed_rows_clear_sec=" +
                std::to_string(stats.removedRowsClearSeconds) +
                " cover_set_ops=" + std::to_string(stats.coverSetOps) +
                " uncover_set_ops=" + std::to_string(stats.uncoverSetOps) +
                " removed_rows_clear_calls=" +
                std::to_string(stats.removedRowsClearCalls) +
                " lock_wait_sec=" + std::to_string(stats.lockWaitSeconds));
        }
    }

    if (has_timeout.load()) {
        throw std::runtime_error("Time bound broken");
    }

    if (has_failure.load()) {
        return {DNNFResult(0), F};
    }
    
    // 计算总计数
    DNNFResult totalResult(1);
    vector<shared_ptr<DNNFNode>> subNodes;
    subNodes.reserve(n);
    for (int i = 0; i < n; ++i) {
        totalResult = totalResult * results[i];
        if (nodes[i]) subNodes.push_back(nodes[i]);
    }
    
    shared_ptr<DNNFNode> decompNode = buildDecomposableNode(subNodes);
 
    return {totalResult, decompNode};
}


int DanceDNNF::buildZDDNode(int row, int lo, int hi) {
    auto& stats = mainSearchState;
    const size_t before = zddNodes.size();
    const int id = zddNodes.makeNode(row, lo, hi,
        stats.collectStats ? &stats.nodeLookupSeconds : nullptr,
        stats.collectStats ? &stats.nodeInsertSeconds : nullptr);
    if (stats.collectStats) {
        ++stats.nodeLookups;
        if (zddNodes.size() == before) {
            ++stats.nodeLookupHits;
        } else {
            ++stats.nodeInserts;
            ++stats.nodesAllocated;
        }
    }
    return id;
}

std::pair<DNNFResult, shared_ptr<DNNFNode>> DanceDNNF::DXD(Block& block, int depth) {
    return search<shared_ptr<DNNFNode>>(block, depth);
}

template<class NodeRef>
std::pair<DNNFResult, NodeRef> DanceDNNF::search(Block& block, int depth, bool stopped) {
    constexpr bool compactZDD = std::is_same_v<NodeRef, int>;
    if (memoryLimitReached.load(std::memory_order_relaxed)) throw std::bad_alloc();
    if(timer.timeBoundBroken()) {
        throw std::runtime_error("Time bound broken");
    }

    if (isDXZMode() ? isSolved() : block.cols.empty()) {
        if constexpr (compactZDD) return {DNNFResult(1), 1};
        else return {DNNFResult(1), T};
    }

    vector<int> stateCols;
    SearchState& stateMetrics = currentSearchState();
    const auto stateHashStart = stateMetrics.collectStats
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    size_t stateHash = isDXZMode()
        ? (encodeColState(&stateCols) ^ size_t{0xd6e8feb86659fd93ULL})
        : hashBlockState(block.cols, &stateCols);
    if (stateMetrics.collectStats) {
        stateMetrics.stateHashSeconds += elapsedSeconds(stateHashStart);
        ++stateMetrics.stateHashCalls;
    }

    CacheKey state{stateHash, std::move(stateCols), isDXZMode()};

    DNNFResult cachedCount(0);
    NodeRef cachedNode{};
    if (getCachedResult(state, cachedCount, cachedNode)) {
        return {cachedCount, cachedNode};
    }

    const auto chooseColumnStart = stateMetrics.collectStats
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    ColumnHeader* choose = isDXZMode() ? selectCol() : selectOptimalColumn(block.cols);
    if (stateMetrics.collectStats) {
        stateMetrics.chooseColumnSeconds += elapsedSeconds(chooseColumnStart);
        ++stateMetrics.chooseColumnCalls;
    }
    NodeRef x{};
    if constexpr (!compactZDD) x = F;
    if (!choose || choose->size <= 0) {
        if (!isDXZMode() && isCCETTCallBudgetExhausted()) {
            stopCCForETTCallBudget();
        }
        setCachedResult(state, DNNFResult(0), x);
        return {DNNFResult(0), x};
    }

    if constexpr (!compactZDD) {
        // Stop only this subtree. Siblings reuse the same mutable block.
        if (!stopped && isBelowDecompositionStopThreshold(blockArea(block))) {
            stopped = true;
            dxdThresholdStops.fetch_add(1, std::memory_order_relaxed);
        }
        if (!stopped) {
            if (auto split = tryDecompose(block, depth)) {
                setCachedResult(state, split->first, split->second);
                return std::move(*split);
            }
        }
    }

    DNNFResult totalResult(0);
    // DXZ uses the dancing links directly and never queries active row sets.
    const bool maintainRows = !stopped && !isDXZMode() &&
        currentDecompositionPolicy().phase != CCProbePhase::Disabled;

    set<int> deleted_rows;
    timedCoverInBlock(choose->col, block, deleted_rows, maintainRows);

    const bool dynamicUpdated = !stopped && shouldMaintainDynamicEtt();

    if (dynamicUpdated) DecUpdateCC(deleted_rows);
    if (isCCETTCallBudgetExhausted()) stopCCForETTCallBudget();

    Node* curC = choose->down;
    bool rowCovered = false;
    bool rowEttUpdated = false;
    set<int> deleted_rows_;

    auto restoreCurrentFrame = [&]() {
        if (rowCovered) {
            Node* curR = curC->left;
            while (curR != curC) {
                timedUncoverInBlock(curR->col, block, maintainRows);
                curR = curR->left;
            }
            if (rowEttUpdated) IncUpdateCC(deleted_rows_);
            rowEttUpdated = false;
            rowCovered = false;
        }
        timedUncoverInBlock(choose->col, block, maintainRows);
        if (dynamicUpdated) IncUpdateCC(deleted_rows);
    };

    try {
        while (curC != choose) {
            Node* curR = curC->right;
            deleted_rows_.clear();

            while (curR != curC) {
                timedCoverInBlock(curR->col, block, deleted_rows_, maintainRows);
                curR = curR->right;
            }

            rowEttUpdated = !stopped && shouldMaintainDynamicEtt();
            if (rowEttUpdated) DecUpdateCC(deleted_rows_);
            rowCovered = true;

            auto [result, sub_node] = search<NodeRef>(block, depth + 1, stopped);

            if (!result.isZero()) {
                if constexpr (compactZDD) {
                    x = buildZDDNode(curC->row, x, sub_node);
                } else {
                    x = buildDecisionNode(curC->row, x, sub_node);
                }
                totalResult = totalResult + result;
            }

            curR = curC->left;
            while (curR != curC) {
                timedUncoverInBlock(curR->col, block, maintainRows);
                curR = curR->left;
            }
            if (rowEttUpdated) IncUpdateCC(deleted_rows_);
            rowEttUpdated = false;
            rowCovered = false;

            curC = curC->down;
        }
    } catch (...) {
        restoreCurrentFrame();
        throw;
    }
    timedUncoverInBlock(choose->col, block, maintainRows);
    if (dynamicUpdated) IncUpdateCC(deleted_rows);

    setCachedResult(state, totalResult, x);
    return {totalResult, x};
}

std::optional<std::pair<DNNFResult, shared_ptr<DNNFNode>>>
DanceDNNF::tryDecompose(Block& block, int depth) {
    // 是否分解查询
    bool shouldProbe = false;
    // 是否使用动态分解
    bool useDynamicEtt = false;
    // dyndxd：初始查询
    const bool initialProbe = depth == 1 && isDynDXD();

    if (isDXDMode()) {
        shouldProbe = true;
    } else if (isDynDXD()) {
        auto& policy = currentDecompositionPolicy();
        if (initialProbe) {
            shouldProbe = true;
        } else if (policy.phase == CCProbePhase::Ett && isCCETTCallBudgetExhausted()) {
            stopCCForETTCallBudget();
        } else if (policy.phase == CCProbePhase::Bfs && isCCBFSCallBudgetExhausted()) {
            stopCCForBFSCallBudget();
        }

        if (!initialProbe && currentDecompositionPolicy().phase != CCProbePhase::Disabled) {
            auto& activePolicy = currentDecompositionPolicy();
            if (activePolicy.skipNextProbe) {
                activePolicy.skipNextProbe = false;
            } else {
                if (activePolicy.phase == CCProbePhase::Ett && !usesDynamicConnectivity()) {
                    activePolicy.phase = activePolicy.ettFailureAction == 
                            EttFailureAction::FallbackToBfs
                            ? CCProbePhase::Bfs : CCProbePhase::Disabled;
                }
                shouldProbe = activePolicy.phase != CCProbePhase::Disabled;
                useDynamicEtt = activePolicy.phase == CCProbePhase::Ett;
            }
        }

        if (pureDynDXD && !initialProbe) {
            auto& purePolicy = currentDecompositionPolicy();
            purePolicy.phase = CCProbePhase::Ett;
            purePolicy.ettFailureAction = EttFailureAction::Disable;
            purePolicy.noSplitCount = 0;
            shouldProbe = true;
            useDynamicEtt = true;
        }
    }

    if (useDynamicEtt && !tryReserveETTCall()) {
        stopCCForETTCallBudget();
        useDynamicEtt = false;
    }

    if (shouldProbe && !useDynamicEtt && isDynDXD()) {
        if (!tryReserveBFSCall()) {
            stopCCForBFSCallBudget();
            shouldProbe = false;
        }
    }

    if (shouldProbe) {
        vector<Block> curBlock;
        BFSScanMetrics bfsMetrics;
        if (useDynamicEtt) {
            // DynDXD ETT 查询
            DynDXDProfile::Scope profile(DynPhase::EttQuery);
            curBlock = getComponentsByETT(block.cols);
            // A stale forest after rollback can suggest overlapping components.
            // Only multiply counts for a partition of the entire active matrix.
            if (curBlock.size() > 1) {
                auto rows = block.rows;
                auto cols = block.cols;
                for (const auto& part : curBlock) {
                    for (int r : part.rows) if (!rows.erase(r)) return std::nullopt;
                    for (int c : part.cols) if (!cols.erase(c)) return std::nullopt;
                }
                if (!rows.empty() || !cols.empty()) return std::nullopt;
            }
        } else {
            // DXD BFS 搜索
            CCBfsWallTimeScope bfsWallTimer(*this, isDXDMode() &&
                    (collectCCTime || collectCCExperimentStats));
            const std::clock_t bfsStart = isDXDMode() && (collectCCTime || collectCCExperimentStats) 
                    ? std::clock() : std::clock_t{0};
            if (isDXDMode()) {
                dxdBfsCalls.fetch_add(1, std::memory_order_relaxed);
                IncidenceBfsResult incidence = getComponentsByIncidenceBFS(block.cols);
                curBlock = std::move(incidence.components);
                bfsMetrics = incidence.metrics;
            } else {
                DynDXDProfile::Scope profile(DynPhase::Bfs);
                curBlock = getComponentsByBFS(block.cols, nullptr);
            }
            if (isDXDMode() &&
                (collectCCTime || collectCCExperimentStats)) {
                addCCCpuTicks(bfsStart, ccBfsCpuTicks);
            }
        }

        if (collectCCExperimentStats) {
            std::lock_guard<std::mutex> lock(ccExperimentStatsMutex);
            if (isDXDMode()) {
                ccExperimentStats.bfsVertexSum += bfsMetrics.vertices;
                ccExperimentStats.bfsEdgeSum += bfsMetrics.graphEdges;
            }
        }

        if (useDynamicEtt && isCCETTCallBudgetExhausted()) {
            stopCCForETTCallBudget();
        } else if (!useDynamicEtt && isDynDXD() &&
                   currentDecompositionPolicy().phase == CCProbePhase::Bfs &&
                   isCCBFSCallBudgetExhausted()) {
            stopCCForBFSCallBudget();
        }

        updateMaxBlockCount(curBlock.size());
        if (depth == 1) recordInitialDecompositionBlockCount(curBlock.size());

        if (!initialProbe && isDynDXD()) {
            updateDecompositionPolicy(currentDecompositionPolicy(), curBlock.size());
        }

        if (int(curBlock.size()) > 1) {
            if (isDXDMode()) {
                dxdMultiSplits.fetch_add(1, std::memory_order_relaxed);
            }
            if (pureDynDXD && initialProbe) {
                prepareDynamicCCForBlock(block);
            }

            vector<DecompositionPolicy> policies(
                curBlock.size(), DecompositionPolicy{});
            if (initialProbe) {
                // 初始查询出现多分块
                const size_t selected = selectInitialProbeBlock(curBlock, blockArea(InitBlock), bfs_area_threshold);
                if (pureDynDXD) {
                    for (auto& policy : policies) {
                        policy = DecompositionPolicy{ CCProbePhase::Ett, EttFailureAction::Disable, 0, false};
                    }
                } else if (currentDecompositionPolicy().phase == CCProbePhase::Ett) {
                    policies[selected] = DecompositionPolicy{ CCProbePhase::Ett, EttFailureAction::Disable, 0, true};
                    prepareDynamicCCForBlock(curBlock[selected]);
                }
            } else if (pureDynDXD) {
                for (auto& policy : policies) {
                    policy = DecompositionPolicy{CCProbePhase::Ett,EttFailureAction::Disable, 0, false};
                }
            }

            const bool needsDynamicTrees =
                isDynDXD() && std::any_of(
                             policies.begin(), policies.end(),
                             [](const DecompositionPolicy& policy) {
                                 return policy.phase == CCProbePhase::Ett;
                             });

            const bool useScheduledDecomposition = isDXDMode() && taskScheduler_ != nullptr;
            const bool useOpenMpDecomposition = !isDXDMode() && isParallelSearch && !omp_in_parallel();
            std::pair<DNNFResult, shared_ptr<DNNFNode>> decompResult;
            if (useScheduledDecomposition) {
                decompResult = parallelScheduledSearch(curBlock, depth, needsDynamicTrees, std::move(policies));
            } else if (useOpenMpDecomposition) {
                decompResult = parallelSearchUseOmp(curBlock, depth, needsDynamicTrees, std::move(policies));
            } else {
                decompResult = serialSearch(curBlock, depth, std::move(policies));
            }

            return decompResult;
        }

        if (initialProbe && !curBlock.empty()) {
            if (pureDynDXD) {
                prepareDynamicCCForBlock(block);
            } else if (currentDecompositionPolicy().phase == CCProbePhase::Ett &&
                       !isCCETTCallBudgetExhausted()) {
                prepareDynamicCCForBlock(curBlock.front());
            }
        }

    }

    return std::nullopt;
}

size_t DanceDNNF::countZDDSize() const {
    // Each nonzero child is linked into the running low chain. A completed
    // search therefore retains every interned decision under its root.
    if (isDXZMode()) return zddRoot < 0 ? 0 : zddNodes.size();

    if (!rootDNNF) {
        return 0;
    }

    std::unordered_set<size_t> visited;
 
    std::function<size_t(const shared_ptr<DNNFNode>&)> traverse =
        [&](const shared_ptr<DNNFNode>& node) -> size_t {
            if (!node)                       return 0;
            if (node->isTerminal())          return 0;   // T / F don't count
            if (visited.count(node->id))     return 0;
            visited.insert(node->id);
 
            size_t total = 1;   // this node
            total += traverse(node->left);
            total += traverse(node->right);
            return total;
        };
 
    return traverse(rootDNNF); // 加上T和F节点
}

void DanceDNNF::logCCExperimentStats(bool complete, bool quick) {
    if (!collectCCExperimentStats) return;
    (void)quick;

    CCExperimentStats stats;
    {
        std::lock_guard<std::mutex> lock(ccExperimentStatsMutex);
        stats = ccExperimentStats;
    }

    logger.logLine("CC Stats Complete: " + std::to_string(complete ? 1 : 0));
    const uint64_t cacheQueries = this->cacheQueries.load(std::memory_order_relaxed);
    const uint64_t cacheHits = this->cacheHits.load(std::memory_order_relaxed);
    const double cacheHitRate = cacheQueries == 0 ? 0.0 : static_cast<double>(cacheHits) / static_cast<double>(cacheQueries);
    logger.logLine(
        "CC Stats Cache Hits: " + std::to_string(cacheHits));
    logger.logLine(
        "CC Stats Cache Queries: " + std::to_string(cacheQueries));
    logger.logLine(
        "CC Stats Cache Hit Rate: " + std::to_string(cacheHitRate));
    const SearchState& searchState = mainSearchState;
    logger.logLine(
        "CC Stats Cache Query Time (s): " +
        std::to_string(searchState.cacheReadSeconds));
    logger.logLine(
        "CC Stats Cache Write Time (s): " +
        std::to_string(searchState.cacheWriteSeconds));
    logger.logLine(
        "CC Stats State Hash Time (s): " +
        std::to_string(searchState.stateHashSeconds));
    logger.logLine(
        "CC Stats Column Selection Time (s): " +
        std::to_string(searchState.chooseColumnSeconds));
    logger.logLine(
        "CC Stats Cover Time (s): " +
        std::to_string(searchState.mutation.coverSeconds));
    logger.logLine(
        "CC Stats Uncover Time (s): " +
        std::to_string(searchState.mutation.uncoverSeconds));
    logger.logLine(
        "CC Stats State Hash Calls: " +
        std::to_string(searchState.stateHashCalls));
    logger.logLine(
        "CC Stats Column Selection Calls: " +
        std::to_string(searchState.chooseColumnCalls));
    logger.logLine(
        "CC Stats Cover Calls: " +
        std::to_string(searchState.mutation.coverCalls));
    logger.logLine(
        "CC Stats Uncover Calls: " +
        std::to_string(searchState.mutation.uncoverCalls));
    if (isDXZMode()) return;
    if (isDXDMode()) {
        logger.logLine("CC Stats conn_queries: " + std::to_string(dxdBfsCalls.load()));
        logger.logLine("CC Stats vertex_sum: " + std::to_string(stats.bfsVertexSum));
        logger.logLine("CC Stats edge_sum: " + std::to_string(stats.bfsEdgeSum));
        logger.logLine("CC Stats cc_computation_cpu_s: " + std::to_string(ticksToSeconds(ccBfsCpuTicks)));
        logger.logLine("CC Stats DXD Vertex Sum: " + std::to_string(stats.bfsVertexSum));
        logger.logLine("CC Stats DXD Edge Sum: " + std::to_string(stats.bfsEdgeSum));
        logger.logLine("CC Stats DXD BFS CPU: " + std::to_string(ticksToSeconds(ccBfsCpuTicks)));
        return;
    }

    const double avgVertices = stats.decCalls == 0 ? 0.0: static_cast<double>(stats.activeVertexSum) / stats.decCalls;
    const double avgReplacementChecks = stats.decCalls == 0 ? 0.0 : static_cast<double>(stats.replacementCheckSum) / stats.decCalls;
    const long double erToEdgeRatio = stats.activeEdgeSum == 0 ? 0.0L : static_cast<long double>(stats.replacementCheckSum) / static_cast<long double>(stats.activeEdgeSum);
    logger.logLine("CC Stats Dyn Dec Calls: " + std::to_string(stats.decCalls));
    logger.logLine("CC Stats Dyn Deleted Edges: " + std::to_string(stats.deletedEdgeSum));
    logger.logLine("CC Stats Dyn Deleted Tree Edges: " + std::to_string(stats.deletedTreeEdgeSum));
    logger.logLine("CC Stats Dyn Deleted Non Tree Edges: " + std::to_string(stats.deletedNonTreeEdgeSum));
    logger.logLine("CC Stats Dyn Tree Edge Cuts: " + std::to_string(stats.treeEdgeCutSum));
    logger.logLine("CC Stats Dyn Tree Edge Links: " + std::to_string(stats.treeEdgeLinkSum));
    logger.logLine("CC Stats Dyn Deleted Vertices: " + std::to_string(stats.deletedVertexSum));
    logger.logLine("CC Stats Dyn Active Vertex Sum: " + std::to_string(stats.activeVertexSum));
    logger.logLine("CC Stats Dyn Active Edge Sum: " + std::to_string(stats.activeEdgeSum));
    logger.logLine("CC Stats Dyn Replacement Scan Steps: " + std::to_string(stats.replacementCheckSum));
    logger.logLine("CC Stats Dyn V Sum: " + std::to_string(stats.activeVertexSum));
    logger.logLine("CC Stats Dyn E Sum: " + std::to_string(stats.activeEdgeSum));
    logger.logLine("CC Stats Dyn Ed Sum: " + std::to_string(stats.deletedEdgeSum));
    logger.logLine("CC Stats Dyn ETd Sum: " + std::to_string(stats.deletedTreeEdgeSum));
    logger.logLine("CC Stats Dyn ENd Sum: " + std::to_string(stats.deletedNonTreeEdgeSum));
    logger.logLine("CC Stats Dyn Vd Sum: " + std::to_string(stats.deletedVertexSum));
    logger.logLine("CC Stats Dyn Er Sum: " + std::to_string(stats.replacementCheckSum));
    logger.logLine("CC Stats Dyn Er/E Ratio: " + std::to_string(static_cast<double>(erToEdgeRatio)));
    logger.logLine("CC Stats Dyn Avg Vertices: " + std::to_string(avgVertices));
    logger.logLine("CC Stats Dyn Avg Replacement Checks: " + std::to_string(avgReplacementChecks));
    logger.logLine("CC Stats Dyn Dec CPU: " + std::to_string(ticksToSeconds(ccDecrementCpuTicks)));
    logger.logLine("CC Stats Dyn Inc CPU: " + std::to_string(ticksToSeconds(ccIncrementCpuTicks)));
}

void DanceDNNF::logSearchStateStats(const string& label,
                                    const SearchState& state) {
    if (!state.collectStats) return;

    const double hitRate = state.cacheReads == 0 ? 0.0
            : static_cast<double>(state.cacheHits) / state.cacheReads;

    logger.logLine(label + " cache_reads :" + std::to_string(state.cacheReads));
    logger.logLine(label + " cache_hits :" + std::to_string(state.cacheHits));
    logger.logLine(label + " cache_hit_rate :" + std::to_string(hitRate));
    logger.logLine(
        "[search-summary] label=" + label +
        " cache_reads=" + std::to_string(state.cacheReads) +
        " cache_hits=" + std::to_string(state.cacheHits) +
        " cache_hit_rate=" + std::to_string(hitRate) +
        " cache_writes=" + std::to_string(state.cacheWrites) +
        " cache_key_columns=" + std::to_string(state.cacheKeyColumns) +
        " state_hash_calls=" + std::to_string(state.stateHashCalls) +
        " choose_col_calls=" + std::to_string(state.chooseColumnCalls) +
        " probe_calls=" + std::to_string(state.decompositionProbeCalls) +
        " nodes_allocated=" + std::to_string(state.nodesAllocated) +
        " state_hash_sec=" + std::to_string(state.stateHashSeconds) +
        " choose_col_sec=" + std::to_string(state.chooseColumnSeconds) +
        " probe_sec=" + std::to_string(state.decompositionProbeSeconds) +
        " cache_read_sec=" + std::to_string(state.cacheReadSeconds) +
        " cache_write_sec=" + std::to_string(state.cacheWriteSeconds) +
        " node_lookup_sec=" + std::to_string(state.nodeLookupSeconds) +
        " node_insert_sec=" + std::to_string(state.nodeInsertSeconds) +
        " cover_sec=" + std::to_string(state.mutation.coverSeconds) +
        " uncover_sec=" + std::to_string(state.mutation.uncoverSeconds) +
        " cover_calls=" + std::to_string(state.mutation.coverCalls) +
        " uncover_calls=" + std::to_string(state.mutation.uncoverCalls));
}

// DXD DXZ入口
void DanceDNNF::startDXD() {
    if (!isDXZMode() && !isDXDMode()) {
        throw std::logic_error( "startDXD requires AlgorithmMode::DXZ or AlgorithmMode::DXD");
    }

    if(!controlOUTPUT)  logger.logLine("Starting DXD search...");

    MAX_B_COUNT.store(1, std::memory_order_relaxed);
    createdDNNFNodes.store(0, std::memory_order_relaxed);
    ccBfsCpuTicks.store(0, std::memory_order_relaxed);
    ccDecrementCpuTicks.store(0, std::memory_order_relaxed);
    ccIncrementCpuTicks.store(0, std::memory_order_relaxed);
    resetCCBfsWallTime();
    dxdBfsCalls.store(0, std::memory_order_relaxed);
    dxdMultiSplits.store(0, std::memory_order_relaxed);
    dxdThresholdStops.store(0, std::memory_order_relaxed);
    if (collectCCExperimentStats) ccExperimentStats.reset();
    resetCCCacheStatistics();
    resetDecompositionStopThreshold();
    resetAdaptiveDecompositionState();

    activeSearchState = nullptr;
    activeDecompositionPolicy = nullptr;
    mainSearchState.reset(collectDetailedSearchStats());
    memoryLimitReached = false;
    taskScheduler_.reset();
    try{
        if (isDXDMode() && isParallelSearch) {
            const int hardwareThreads = std::max(1u, std::thread::hardware_concurrency());
            const int requestedThreads = max_threads > 0 ? max_threads : 1;
            const int schedulerThreads = std::max(1, std::min(requestedThreads, hardwareThreads));
            taskScheduler_ = std::make_shared<TaskScheduler>(*this, schedulerThreads);
        }

        timer.reset();
        timer.markStartTime();
        auto start = std::chrono::high_resolution_clock::now();

        DNNFResult ResSols;
        if (isDXZMode()) {
            zddRoot = -1;
            zddCache.clear();
            zddNodes = ZDDNodePool{};
            std::tie(ResSols, zddRoot) = search<int>(InitBlock, 1);
            createdDNNFNodes.store(zddNodes.size(), std::memory_order_relaxed);
        } else {
            std::tie(ResSols, rootDNNF) = DXD(InitBlock, 1);
        }

        auto end = std::chrono::high_resolution_clock::now();
        timer.markStopTime();
        taskScheduler_.reset();

        searchTime = std::chrono::duration_cast<std::chrono::duration<double>>(end - start).count();
        const size_t zddSize = isDXZMode() ? countZDDSize() : 0;
        logger.logLine("Time: " + std::to_string(searchTime) + " s");
        if (collectDetailedSearchStats()) {
            logSearchStateStats(isDXZMode() ? "dxz" : "dxd", mainSearchState);
        }

        logCCExperimentStats(true);
        timeout = false;

        solutionCount = ResSols.toString();

        if (solutionCount.size() > 12) {
            logger.logLine("Solutions (scientific): " + ResSols.toScientificString(3));
            if (collectCCExperimentStats) {
                logger.logLine("Exact Solutions: " + solutionCount);
            }
        } else {
            logger.logLine("Solutions: " + solutionCount);
        }

        const bool printDXDMetrics = isDXDMode() && (debug || collectCCExperimentStats || collectCCTime);
        if (!isDXDMode() || printDXDMetrics) {
            logger.logLine( "Max Blocks: " + std::to_string(MAX_B_COUNT.load(std::memory_order_relaxed)));
        }
        if (printDXDMetrics) {
            logger.logLine("DXD BFS Calls: " + std::to_string(dxdBfsCalls.load(std::memory_order_relaxed)));
            logger.logLine("DXD Multi Splits: " + std::to_string(dxdMultiSplits.load(std::memory_order_relaxed)));
            logger.logLine("DXD Threshold Stops: " + std::to_string(dxdThresholdStops.load(std::memory_order_relaxed)));
            logger.logLine("DXD Initial Blocks: " + std::to_string(initialDecompositionBlockCount.load()));
            logger.logLine("DXD Stop Threshold: " + std::to_string(decompositionStopThresholdValue()));
        }

        if (isDXZMode()) {
            logger.logLine("ZDD Size: " + std::to_string(zddSize));
        } else if (!skipDNNFSize) {
            logger.logLine("DNNF Size: " + std::to_string(countDNNFNodes()));
        }
        return;
    } catch (const std::bad_alloc&) {
        memoryLimitReached = true;
        taskScheduler_.reset();
        timer.markStopTime();
        searchTime = timer.getElapsedTime();
        logger.logLine("Time: " + std::to_string(searchTime) + " s");
        logCCExperimentStats(false);
        logSearchStateStats(isDXZMode() ? "dxz" : "dxd", mainSearchState);
        logger.logLine("Max Blocks: " + std::to_string(MAX_B_COUNT.load()));
        if (isDXDMode()) {
            logger.logLine("DXD BFS Calls: " + std::to_string(dxdBfsCalls.load()));
            logger.logLine("DXD Multi Splits: " + std::to_string(dxdMultiSplits.load()));
            logger.logLine("DXD Threshold Stops: " + std::to_string(dxdThresholdStops.load()));
        }
        return;
    } catch (std::runtime_error &e) {
        taskScheduler_.reset();
        const std::string message = e.what();
        if (message.find("Time bound") == std::string::npos) {
            logger.logLine("DXD internal error: " + message);
            throw;
        }
        timeout = true;
        logCCExperimentStats(false);
        if (collectDetailedSearchStats()) {
            logSearchStateStats(
                isDXZMode() ? "dxz" : "dxd", mainSearchState);
        }
        if (isDXZMode()) {
            logger.logLine("DXZ search timeout: " + message);
        } else {
            if (collectCCTime || collectCCExperimentStats) {
                logger.logLine("DXD BFS CC Time: " + std::to_string(ticksToSeconds(ccBfsCpuTicks)) + " s");
            }
            logger.logLine("DXD search timeout: " + message);
        }
        return;
    }

}

void DanceDNNF::logDynDXDProfile() const {
    const auto* profile = DynDXDProfile::active;
    if (!profile) return;
    const double cpuSeconds = ticksToSeconds(std::clock() - profile->cpuStart);
    logger.logLine("DynDXD Profile CPU: " + std::to_string(cpuSeconds) + " s");
    logger.logLine("DynDXD Profile phase,calls,inclusive_cpu_s,pct_search_cpu");
    constexpr const char* names[] = {
        "build", "delete", "restore", "neighbors", "replacement", "ett_query", "bfs"
    };
    static_assert(std::size(names) == static_cast<size_t>(DynPhase::Count));
    for (size_t i = 0; i < std::size(names); ++i) {
        const auto& sample = profile->samples[i];
        const double seconds = ticksToSeconds(sample.ticks);
        const double pct = cpuSeconds > 0 ? 100 * seconds / cpuSeconds : 0;
        logger.logLine(std::string("DynDXD Profile ") + names[i] + "," +
                       std::to_string(sample.calls) + "," + std::to_string(seconds) +
                       "," + std::to_string(pct));
    }
}

// DynDXD
void DanceDNNF::startMultiThreadDXD() {
    if (!isDynDXD()) {
        throw std::logic_error(
            "startMultiThreadDXD requires AlgorithmMode::DYNDXD");
    }

    // logger.logLine("开始多线程DXD搜索...");
    
    // isParallelSearch = true;
    MAX_B_COUNT.store(1, std::memory_order_relaxed);
    createdDNNFNodes.store(0, std::memory_order_relaxed);
    ccBfsCpuTicks.store(0, std::memory_order_relaxed);
    ccDecrementCpuTicks.store(0, std::memory_order_relaxed);
    ccIncrementCpuTicks.store(0, std::memory_order_relaxed);
    resetCCBfsWallTime();
    if (collectCCExperimentStats) ccExperimentStats.reset();
    resetCCCacheStatistics();
    resetDecompositionStopThreshold();
    dxdThresholdStops.store(0, std::memory_order_relaxed);
    resetAdaptiveDecompositionState();

    activeSearchState = nullptr;
    mainSearchState.reset(debug);

    DynDXDProfile profile(collectCCTime);
    try {

        timer.reset();
        timer.markStartTime();
        auto start = std::chrono::high_resolution_clock::now();

        auto [ResSols, compiledRoot] = DXD(InitBlock, 1);  // 多线程DXD搜索
        rootDNNF = compiledRoot; 

        if (quickStatsUpdateLimit > 0) {
            timer.markStopTime();
            logCCExperimentStats(true, true);
            timeout = false;
            return;
        }

        auto end = std::chrono::high_resolution_clock::now();
        timer.markStopTime();
   
        searchTime = std::chrono::duration_cast<std::chrono::duration<double>>(end - start).count();
        logger.logLine("Time: " + std::to_string(searchTime) + " s");
        if (debug) {
            logSearchStateStats("dyndxd", mainSearchState);
        }
        logDynDXDProfile();
        if (debug || collectCCExperimentStats || collectCCTime) {
            logger.logLine("DynDXD Stop Threshold: " + std::to_string(decompositionStopThresholdValue()));
            logger.logLine("DynDXD Threshold Stops: " + std::to_string(dxdThresholdStops.load()));
        }
        logCCExperimentStats(true);
        timeout = false;

        solutionCount = ResSols.toString();
        if (solutionCount.size() > 12) {
            logger.logLine("Solutions (scientific): " + ResSols.toScientificString(3));
        } else {
            logger.logLine("Solutions: " + solutionCount);
        }
    
        logger.logLine("Max Blocks: " +
                       std::to_string(MAX_B_COUNT.load(std::memory_order_relaxed)));
        logger.logLine(
            "CC ETT Calls: " +
            std::to_string(ccEttCallsUsed.load(std::memory_order_relaxed)));
        logger.logLine(
            "CC BFS Calls: " +
            std::to_string(ccBfsCallsUsed.load(std::memory_order_relaxed)));
            
        if (!skipDNNFSize) {
            logger.logLine("DNNF Size: " +
                           std::to_string(countDNNFNodes()));
        }

        return;
    } catch (const QuickStatsComplete&) {
        timer.markStopTime();
        logCCExperimentStats(true, true);
        timeout = false;
        return;
    } catch (std::runtime_error &e) {
        const std::string message = e.what();
        if (message.find("Time bound") == std::string::npos) {
            timer.markStopTime();
            logger.logLine("DynDXD internal error: " + message);
            throw;
        }
        timeout = true;
        timer.markStopTime();
        const double elapsed = timer.getElapsedTime();
        logger.logLine("Time: " + std::to_string(elapsed) + " s");
        logDynDXDProfile();
        logCCExperimentStats(false);
        logger.logLine("DynDXD search timeout: " + message);
        return;
    }
}

DNNFResult DanceDNNF::parallelSearchMDLX(vector<Block>& blocks, DecomMode mode) {
    const int n = blocks.size();
    
    // 并行处理每个子块
    std::vector<DNNFResult> results(n);
    std::atomic<bool> has_timeout(false);
    std::atomic<bool> has_failure(false);
    
    std::vector<std::unique_ptr<splaytree::EulerTourTree>> extracted(n);
    std::vector<std::unique_ptr<splaytree::EulerTourTree>> returned(n);
    
    if (mode == DecomMode::Dynamic) {
        auto& comps = getComponents();
        for (int i = 0; i < n; ++i)
            extracted[i] = std::move(comps[i]);
        comps.clear();
    }

    #pragma omp parallel for
    for (int i = 0; i < n; i++) {
        // 提前检查超时标志
        if (has_timeout.load(std::memory_order_acquire) ||
             has_failure.load(std::memory_order_acquire)) {
            if (mode == DecomMode::Dynamic)
                returned[i] = std::move(extracted[i]);
            continue;
        }
        
        std::unique_ptr<ThreadLocalState> outerTls;
        if (mode == DecomMode::Dynamic) {
            outerTls = std::move(tlsState);
        }

        try {
            if (mode == DecomMode::Dynamic)
                initThreadLocalState(blocks[i], std::move(extracted[i]));
            vector<int> threadSols;
            
            // 递归调用MDLX（每个线程独立计数）
            auto result = MDLX(threadSols, blocks[i], mode);

            if (result.isZero()) {
                has_failure.store(true, std::memory_order_release);
            } else {
                results[i] = result;
            }

            if (mode == DecomMode::Dynamic && tlsState && !tlsState->components.empty())
                returned[i] = std::move(tlsState->components.front());
            
        } catch (const std::runtime_error& e) {
            // 捕获超时异常
            if (std::string(e.what()).find("Time out") != std::string::npos) {
                has_timeout.store(true, std::memory_order_release);
            } else {
                has_failure.store(true, std::memory_order_release);
            }
        } catch (...) {
            has_failure.store(true, std::memory_order_release);
            if (mode == DecomMode::Dynamic && tlsState && !tlsState->components.empty())
                returned[i] = std::move(tlsState->components.front());
        }

        if (mode == DecomMode::Dynamic) {
            cleanupThreadLocalState();
            tlsState = std::move(outerTls);
        }
    }

    if (mode == DecomMode::Dynamic) {
        auto& comps = getComponents();
        comps.resize(n);
        for (int i = 0; i < n; ++i)
            comps[i] = std::move(returned[i]);
    }
    
    if (has_timeout.load()) throw runtime_error("Time out");
    if (has_failure.load()) return DNNFResult(0);
    
    // 合并结果：计算所有子块解的笛卡尔积
    DNNFResult totalCount(1);
    for (const auto& result : results) {
        totalCount = totalCount * result;
    }
    
    return totalCount;
}

DNNFResult DanceDNNF::MDLX(vector<int>& sols, Block& block, DecomMode mode) {

    if (timer.timeBoundBroken()) {
        throw std::runtime_error("Time out");
    }

    if( block.cols.empty() ) {
        return DNNFResult(1);
    }

    bool try_decompose = (mode == DecomMode::Dynamic)
                        ? (isGraphSyncEnabled() && block.rows.size() >= 2)
                        : (block.rows.size() >= 2);
    
    if (try_decompose) {

        vector<Block> curBlock = mode == DecomMode::Dynamic ? getComponentsByETT(block.cols) : getComponentsByBFS(block.cols);

        updateMaxBlockCount(curBlock.size());

        if (curBlock.size() > 1) {
            
            if (mode == DecomMode::Dynamic) {
                turnOffGraphSync(); // 关闭图同步，提升性能
            }

            // 多线程搜索
            return parallelSearchMDLX(curBlock, mode);
        } 
    }

    ColumnHeader* choose = selectOptimalColumn(block.cols);
    if( !choose || choose->size <= 0 ) {
        return DNNFResult(0);  
    }

    DNNFResult totalResult = DNNFResult(0);

    set<int> deleted_rows;
    coverInBlock(choose->col, block, deleted_rows, true);
    if (mode == DecomMode::Dynamic) {
        DecUpdateCC(deleted_rows);
    }
    Node* curC = choose->down;  

    while( curC != choose )  
    {  
         
        Node* curR = curC->right; 
        set<int> deleted_rows_; 
        while( curR != curC )  
        {  
            coverInBlock(curR->col, block, deleted_rows_, true);
            curR = curR->right;  
        }  
        if (mode == DecomMode::Dynamic) {
            DecUpdateCC(deleted_rows_);
        }

        sols.push_back(curC->row + 1); 
        // 递归搜索
        auto result = MDLX(sols, block, mode);
        if (!result.isZero()) {
            totalResult = totalResult + result;
        }
       
        sols.pop_back();  // 回溯，移除当前行
        curR = curC->left;  
        while( curR != curC )  
        {  
            uncoverInBlock(curR->col, block, true);
            curR = curR->left;  
        }  
        if (mode == DecomMode::Dynamic) {
            IncUpdateCC(deleted_rows_);
        }
        curC = curC->down;  
    }  
    uncoverInBlock(choose->col, block, true);
    if (mode == DecomMode::Dynamic) {
        IncUpdateCC(deleted_rows);
    }
    return totalResult; 
}

void DanceDNNF::start_MDLX(DecomMode mode) {
    const bool modeMatches =
        (mode == DecomMode::Dynamic &&
         algorithmMode == AlgorithmMode::MDLX_DYNAMIC) ||
        (mode == DecomMode::Static &&
         algorithmMode == AlgorithmMode::MDLX_STATIC);
    if (!modeMatches) {
        throw std::logic_error(
            "MDLX decomposition mode does not match AlgorithmMode");
    }

    // logger.logLine("开始多线程DLX搜索...");

    const string modeStr = (mode == DecomMode::Dynamic) ? "ETT-based multithreaded DLX" : "BFS-based multithreaded DLX";
    logger.logLine("Starting " + modeStr + " search...");
 
    p_count = 0;
    MAX_B_COUNT.store(1, std::memory_order_relaxed);
 
    // BFS 不使用 graph-sync 机制，提前关闭避免无效检查
    if (mode == DecomMode::Static)
        turnOffGraphSync();
    
    try {
        vector<int> sols;

        timer.reset();
        timer.markStartTime();
        auto start = std::chrono::high_resolution_clock::now();
        auto res = MDLX(sols, InitBlock, mode);
        auto end = std::chrono::high_resolution_clock::now();
        timer.markStopTime();

        searchTime = std::chrono::duration_cast<std::chrono::duration<double>>(end - start).count();
        logger.logLine("Time: " + std::to_string(searchTime) + " s");
        timeout = false;

        solutionCount = res.toString();
        logger.logLine("Solutions: " + solutionCount);
        if (solutionCount.size() > 12) logger.logLine("Solutions (scientific): " + res.toScientificString(3));

        logger.logLine("Max Blocks: " +
                       std::to_string(MAX_B_COUNT.load(std::memory_order_relaxed)));
        return;
    } catch (std::runtime_error &e) {
        timeout = true;
        logger.logLine("MDLX search timeout: " + std::string(e.what()));
        return;
    } 
}

// ═════════════════════════════════════════════════════════════════════════════
// Solution enumeration
// ═════════════════════════════════════════════════════════════════════════════

static void enumerateDFS(
    const shared_ptr<DNNFNode>&                          node,
    vector<int>&                                         hi_path,
    size_t&                                              count,
    size_t                                               max_sols,
    const function<void(const vector<int>&, size_t)>&    on_solution,
    unordered_map<size_t, vector<vector<int>>>&          memo)
{
    if (!node) return;
    if (max_sols > 0 && count >= max_sols) return;
 
    // ── Terminal ──────────────────────────────────────────────────────────────
    if (node->isTerminal()) {
        if (node->label == -1) {          // T: emit solution
            vector<int> sol = hi_path;
            sort(sol.begin(), sol.end());
            on_solution(sol, ++count);
        }
        // F: discard
        return;
    }
 
    // ── Decision(label, lo, hi) ───────────────────────────────────────────────
    if (node->type == NodeType::Decision) {
        // lo-branch: row not selected
        enumerateDFS(node->left,  hi_path, count, max_sols, on_solution, memo);
        // hi-branch: row selected → push label onto path
        if (node->right && !(max_sols > 0 && count >= max_sols)) {
            hi_path.push_back(node->label);
            enumerateDFS(node->right, hi_path, count, max_sols, on_solution, memo);
            hi_path.pop_back();
        }
        return;
    }
 
    // ── Decomposed-AND ────────────────────────────────────────────────────────
    if (node->type == NodeType::Decomposed) {
        if (node->children.empty()) {
            // Degenerate empty AND: treat as T
            vector<int> sol = hi_path;
            sort(sol.begin(), sol.end());
            on_solution(sol, ++count);
            return;
        }
 
        auto getChildSols =
            [&](const shared_ptr<DNNFNode>& child) -> const vector<vector<int>>& {
            auto it = memo.find(child->id);
            if (it != memo.end()) return it->second;
 
            vector<vector<int>> slist;
            size_t   dummy = 0;
            vector<int> empty;
            enumerateDFS(child, empty, dummy, /*max_sols=*/0,
                [&](const vector<int>& s, size_t) { slist.push_back(s); },
                memo);
            memo.emplace(child->id, move(slist));
            return memo.at(child->id);
        };
 
        // Cartesian product: combined[k] = merged solution from children 0..k-1
        vector<vector<int>> combined = {{}};   // seed with one empty partial solution
 
        for (const auto& child : node->children) {
            if (max_sols > 0 && count >= max_sols) return;
            const auto& csols = getChildSols(child);
            if (csols.empty()) return;   // this child has no solutions → AND fails
 
            vector<vector<int>> next;
            next.reserve(combined.size() * csols.size());
            for (const auto& existing : combined)
                for (const auto& csol : csols) {
                    next.emplace_back(existing);
                    next.back().insert(next.back().end(), csol.begin(), csol.end());
                }
            combined = move(next);
        }
 
        // Emit each Cartesian combination prefixed with ancestor hi_path
        for (const auto& combo : combined) {
            if (max_sols > 0 && count >= max_sols) return;
            vector<int> sol = hi_path;
            sol.insert(sol.end(), combo.begin(), combo.end());
            sort(sol.begin(), sol.end());
            on_solution(sol, ++count);
        }
        return;
    }
    // Other node types (OR, Variable) not yet used → fall through silently
}
 
// ─────────────────────────────────────────────────────────────────────────────
// DanceDNNF::printAllSolutions
// ─────────────────────────────────────────────────────────────────────────────
void DanceDNNF::printAllSolutions(ostream& out, size_t max_sols) const {
 
    if (!rootDNNF && zddRoot < 0) {
        out << "[printAllSolutions] rootDNNF is not set."
               " Run startDXD() or startMultiThreadDXD() first.\n";
        return;
    }
 
    out << "══════════════════════════════════════════\n"
           " Exact-cover solutions (Decision-DNNF)\n"
           "══════════════════════════════════════════\n";
    if (max_sols > 0)
        out << " (showing first " << max_sols << " solution(s))\n";
    out << '\n';
 
    size_t count = 0;
    vector<int> hi_path;
    auto printRows = [&](const vector<int>& rows, size_t idx) {
        out << "  [" << idx << "] { ";
        for (int r : rows) out << (r + 1) << ' ';
        out << "}\n";
    };
    if (isDXZMode()) {
        auto visit = [&](auto&& self, int id) -> void {
            if (id == 0 || (max_sols && count >= max_sols)) return;
            if (id == 1) {
                auto rows = hi_path;
                sort(rows.begin(), rows.end());
                printRows(rows, ++count);
                return;
            }
            const auto& node = zddNodes[id];
            self(self, node.lo);
            hi_path.push_back(node.option);
            self(self, node.hi);
            hi_path.pop_back();
        };
        visit(visit, zddRoot);
    } else {
        unordered_map<size_t, vector<vector<int>>> memo;
        enumerateDFS(rootDNNF, hi_path, count, max_sols, printRows, memo);
    }

    out << "\n──────────────────────────────────────────\n";
    if (max_sols > 0 && count >= max_sols)
        out << "  Reached limit=" << max_sols
            << ".  Printed " << count << " solution(s); more may exist.\n";
    else
        out << "  Total: " << count << " solution(s).\n";
    out << "══════════════════════════════════════════\n";
}
