#include "../include/DynDXDProfile.h"
#include "../include/HybridDXD.h"
#include "../include/HybridNodePool.h"
#include "../include/ParallelTaskQueue.h"

#include <algorithm>
#include <cstdlib>
#include <ctime>
#include <exception>
#include <limits>
#include <stdexcept>
#include <thread>

class HybridDXD::TaskScheduler {
public:
    TaskScheduler(HybridDXD& owner, int threadCount)
        : owner_(owner),
          queue_(
              threadCount,
              [this](Task& task) { execute(task); }) {}
    ~TaskScheduler() = default;

    void offerHelp(std::function<void()> work) {
        Task task;
        task.help = std::move(work);
        queue_.tryEnqueue(task);
    }

    HybridDXD::SearchResult runGroup(
        vector<Block>& blocks,
        const vector<HybridSearchState>& states,
        int depth, bool nested) {
        const bool collectStats = owner_.statisticsEnabled();
        if (collectStats) {
            if (nested) {
                owner_.hybridStats_.innerParallelLaunches.fetch_add(
                    1, std::memory_order_relaxed);
            } else {
                owner_.hybridStats_.outerParallelLaunches.fetch_add(
                    1, std::memory_order_relaxed);
            }
        }
        const int count = static_cast<int>(blocks.size());
        if (count <= 1) {
            if (count == 0) return {DNNFResult(1), owner_.T};
            HybridSearchState taskState = states.front();
            if (taskState.activeRows == 0) {
                taskState.activeRows = blocks.front().rows.size();
            }
            return owner_.searchOneIndependentBlock(
                blocks.front(), taskState, depth + 1);
        }

        vector<uint64_t> blockRows;
        vector<uint64_t> blockCols;
        vector<HybridDXD::SearchMode> blockModes;
        vector<bool> blockSeeded;
        if (collectStats) {
            blockRows.resize(static_cast<size_t>(count));
            blockCols.resize(static_cast<size_t>(count));
            blockModes.resize(static_cast<size_t>(count));
            blockSeeded.resize(static_cast<size_t>(count), false);
            for (int i = 0; i < count; ++i) {
                blockRows[i] = blocks[i].rows.size();
                blockCols[i] = blocks[i].cols.size();
                blockModes[i] = states[i].mode;
                blockSeeded[i] = states[i].seed != nullptr;
            }
        }

        auto group = std::make_shared<Group>(count, collectStats);
        vector<int> taskOrder;
        taskOrder.reserve(static_cast<size_t>(count));
        for (int i = 0; i < count; ++i) {
            if (states[i].seed) taskOrder.push_back(i);
        }
        for (int i = 0; i < count; ++i) {
            if (!states[i].seed) taskOrder.push_back(i);
        }
        for (int i : taskOrder) {
            HybridSearchState taskState = states[i];
            if (taskState.activeRows == 0) {
                taskState.activeRows = blocks[i].rows.size();
            }
            queue_.enqueue(
                Task{std::move(blocks[i]), std::move(taskState),
                     depth + 1, i, group});
        }

        while (group->pending.load(std::memory_order_acquire) > 0) {
            Task task;
            if (queue_.tryPop(task)) {
                execute(task);
            } else {
                std::this_thread::yield();
            }
        }

        if (collectStats) {
            std::lock_guard<std::mutex> logLock(logMutex_);
            const bool timedOut =
                group->timeout.load(std::memory_order_acquire);
            const bool failed =
                group->failure.load(std::memory_order_acquire);
            double total = 0.0;
            double maximum = 0.0;
            size_t executed = 0;
            for (int i = 0; i < count; ++i) {
                const double seconds = group->seconds[i];
                const bool ran = seconds >= 0.0;
                owner_.logger.logLine(
                    "[hybrid-task] group_depth=" +
                    std::to_string(depth) +
                    " index=" + std::to_string(i) +
                    " rows=" + std::to_string(
                        blockRows[i]) +
                    " cols=" + std::to_string(
                        blockCols[i]) +
                    " mode=" + searchModeName(blockModes[i]) +
                    " seed=" + (blockSeeded[i] ? "1" : "0") +
                    " ran=" + (ran ? "1" : "0") +
                    " seconds=" + std::to_string(ran ? seconds : 0.0));
                if (!ran) continue;
                ++executed;
                total += seconds;
                maximum = std::max(maximum, seconds);
                const uint64_t nanoseconds =
                    static_cast<uint64_t>(seconds * 1e9);
                owner_.recordBlockTaskTiming(
                    blockSeeded[i], nanoseconds);
            }
            owner_.logger.logLine(
                "[hybrid-task-group] depth=" + std::to_string(depth) +
                " tasks=" + std::to_string(count) +
                " executed=" + std::to_string(executed) +
                " cpu=" + std::to_string(total) +
                " max=" + std::to_string(maximum) +
                " timed_out=" + (timedOut ? "1" : "0") +
                " failed=" + (failed ? "1" : "0"));
        }

        if (group->timeout.load(std::memory_order_acquire)) {
            throw std::runtime_error("Time bound broken");
        }
        if (group->error) std::rethrow_exception(group->error);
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
        Group(int n, bool collectStats)
            : pending(n), results(static_cast<size_t>(n)),
              nodes(static_cast<size_t>(n), nullptr),
              collectStats(collectStats),
              seconds(
                  collectStats ? static_cast<size_t>(n) : size_t{0},
                  -1.0) {}

        std::atomic<int> pending{0};
        std::atomic<bool> failure{false};
        std::once_flag firstError;
        std::exception_ptr error;

        void recordError() {
            std::call_once(firstError, [this] { error = std::current_exception(); });
            failure.store(true, std::memory_order_release);
        }
        std::atomic<bool> timeout{false};
        vector<DNNFResult> results;
        vector<shared_ptr<DNNFNode>> nodes;
        bool collectStats = false;
        vector<double> seconds;
    };

    struct Task {
        Task() = default;
        Task(Block b, HybridSearchState s, int d, int i,
             shared_ptr<Group> g)
            : block(std::move(b)), state(std::move(s)),
              depth(d), index(i), group(std::move(g)) {}

        std::function<void()> help;
        Block block;
        HybridSearchState state;
        int depth = 0;
        int index = 0;
        shared_ptr<Group> group;
    };

    static const char* searchModeName(HybridDXD::SearchMode mode) {
        switch (mode) {
            case HybridDXD::SearchMode::BfsProbe:
                return "BfsProbe";
            case HybridDXD::SearchMode::BfsNext:
                return "BfsNext";
            case HybridDXD::SearchMode::DynPath:
                return "DynPath";
            case HybridDXD::SearchMode::DynQuery:
                return "DynQuery";
            case HybridDXD::SearchMode::EttPath:
                return "EttPath";
            case HybridDXD::SearchMode::AdaptivePath:
                return "AdaptivePath";
            case HybridDXD::SearchMode::NoDecomposition:
                return "NoDecomposition";
        }
        return "Unknown";
    }

    void execute(Task& task) {
        if (task.help) {
            task.help();
            return;
        }
        const auto taskStart = task.group->collectStats
            ? std::chrono::steady_clock::now()
            : std::chrono::steady_clock::time_point{};
        if (task.group->failure.load(std::memory_order_acquire) ||
            task.group->timeout.load(std::memory_order_acquire)) {
            task.group->pending.fetch_sub(
                1, std::memory_order_acq_rel);
            return;
        }

        std::unique_ptr<DancingMatrix::ThreadLocalState> outerTls;
        if (owner_.isThreadLocal()) outerTls = std::move(owner_.tlsState);

        try {
            HybridDXD::SearchResult result =
                owner_.searchOneIndependentBlock(
                    task.block, task.state, task.depth);
            if (result.first.isZero()) {
                task.group->failure.store(
                    true, std::memory_order_release);
            } else {
                task.group->results[task.index] = result.first;
                task.group->nodes[task.index] = result.second;
            }
        } catch (const std::runtime_error& e) {
            if (std::string(e.what()).find("Time bound") !=
                std::string::npos) {
                task.group->timeout.store(
                    true, std::memory_order_release);
            } else {
                task.group->recordError();
            }
        } catch (...) {
            task.group->recordError();
        }

        owner_.cleanupThreadLocalState();
        owner_.tlsState = std::move(outerTls);
        if (task.group->collectStats) {
            task.group->seconds[task.index] =
                std::chrono::duration_cast<std::chrono::duration<double>>(
                    std::chrono::steady_clock::now() - taskStart)
                    .count();
        }
        task.group->pending.fetch_sub(1, std::memory_order_acq_rel);
    }

    HybridDXD& owner_;
    ParallelTaskQueue<Task> queue_;
    std::mutex logMutex_;
};

HybridDXD::HybridDXD(const string& file_path, Logger& logger,
                     int pool_size, bool debug)
    : DanceDNNF(file_path, logger, AlgorithmMode::HYBRID_DXD,
                pool_size, debug) {
}

HybridDXD::~HybridDXD() = default;

namespace {
uint64_t incidenceEdgeCode(int row, int column) {
    return (static_cast<uint64_t>(
                static_cast<uint32_t>(row))
            << 32) |
           static_cast<uint32_t>(column);
}

uint64_t subtractClamped(uint64_t value, uint64_t amount) {
    return value >= amount ? value - amount : 0;
}

set<int> mergedSet(const set<int>& first, const set<int>& second) {
    set<int> result = first;
    result.insert(second.begin(), second.end());
    return result;
}
}  // namespace

std::shared_ptr<HybridDXD::DynamicSeed>
HybridDXD::makeDynamicSeed(
    const Block& block, const IncidenceBfsResult& bfs) const {
    auto seed = std::make_shared<DynamicSeed>();
    seed->activeRows.insert(block.rows.begin(), block.rows.end());
    seed->activeCols.insert(block.cols.begin(), block.cols.end());
    seed->entries = block.activeEntriesValid
        ? block.activeEntries
        : bfs.metrics.graphEdges;
    seed->rowOffset = static_cast<uint64_t>(ROWS);
    seed->selectedBlockInitialArea =
        static_cast<uint64_t>(block.rows.size()) *
        static_cast<uint64_t>(block.cols.size());
    for (const IncidenceEdge& edge : bfs.treeEdges) {
        if (!block.rows.count(edge.row) ||
            !block.cols.count(edge.column)) {
            continue;
        }
        seed->treeEdges.push_back(edge);
        seed->treeEdgeSet.insert(
            incidenceEdgeCode(edge.row, edge.column));
    }
    for (const IncidenceEdge& edge : bfs.nonTreeEdges) {
        if (!block.rows.count(edge.row) ||
            !block.cols.count(edge.column)) {
            continue;
        }
        seed->nonTreeEdges.push_back(edge);
        seed->nonTreeEdgeSet.insert(
            incidenceEdgeCode(edge.row, edge.column));
    }
    seed->nonTreeEntries = seed->nonTreeEdges.size();
    return seed;
}

std::vector<HybridDXD::HybridSearchState>
HybridDXD::makePerBlockProbeStates(
    const vector<Block>& components,
    const IncidenceBfsResult* bfs) {
    vector<HybridSearchState> states;
    states.reserve(components.size());
    for (const Block& component : components) {
        const uint64_t area =
            static_cast<uint64_t>(component.rows.size()) * component.cols.size();
        if (isBelowDecompositionStopThreshold(area)) {
            states.push_back(HybridSearchState{SearchMode::NoDecomposition});
            continue;
        }
        HybridSearchState state;
        state.mode = SearchMode::BfsProbe;
        state.probeContext = std::make_shared<ProbeContext>();
        state.probeContext->initialArea = area;
        if (bfs) {
            state.seed = makeDynamicSeed(component, *bfs);
            state.skipInitialDecomposition = true;
        } else if (config_.incidenceDynOnly) {
            // Seed a fresh independent forest after an ETT split.
            const auto scan = runIncidenceBfs(component);
            state.seed = makeDynamicSeed(component, scan);
            state.skipInitialDecomposition = true;
        }
        states.push_back(std::move(state));
    }
    return states;
}

void HybridDXD::buildSeedEtt(
    const std::shared_ptr<DynamicSeed>& seed) {
    DynDXDProfile::Scope profile(DynPhase::Build);
    if (!seed || seed->ettBuilt || !tlsState) return;
    const bool collectStats = statisticsEnabled();
    const auto buildStart = collectStats
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    const std::clock_t cpuStart = collectStats
        ? std::clock()
        : std::clock_t{0};
    releaseThreadLocalDynamicCCStorage();

    // The incidence scan has already selected a spanning forest. Only the
    // component's tree edges are needed to construct its Euler tours.
    std::unordered_map<int, vector<int>> adjacency;
    for (const auto& edge : seed->treeEdges) {
        const int column = ROWS + edge.column;
        adjacency[edge.row].push_back(column);
        adjacency[column].push_back(edge.row);
    }

    std::unordered_set<int> visited;
    int nextTreeId = 0;
    for (int start : seed->activeRows) {
        if (!visited.insert(start).second) continue;
        auto tree = std::make_unique<splaytree::EulerTourTree>(
            nextTreeId++);
        tree->addVertex(start);
        std::queue<int> pending;
        pending.push(start);
        while (!pending.empty()) {
            const int vertex = pending.front();
            pending.pop();
            for (int neighbor : adjacency[vertex]) {
                if (!visited.insert(neighbor).second) continue;
                auto other =
                    std::make_unique<splaytree::EulerTourTree>(
                        nextTreeId++);
                other->addVertex(neighbor);
                tree->link(vertex, neighbor, other.get());
                pending.push(neighbor);
            }
        }
        tlsState->components.push_back(std::move(tree));
    }
    for (int column : seed->activeCols) {
        const int vertex = ROWS + column;
        if (visited.insert(vertex).second) {
            auto tree = std::make_unique<splaytree::EulerTourTree>(
                nextTreeId++);
            tree->addVertex(vertex);
            tlsState->components.push_back(std::move(tree));
        }
    }

    tlsState->nextTreeId = nextTreeId;
    seed->ettBuilt = true;
    if (collectStats) {
        hybridStats_.ettBuildCalls.fetch_add(
            1, std::memory_order_relaxed);
        const uint64_t elapsed = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                std::chrono::steady_clock::now() - buildStart).count());
        hybridStats_.ettBuildNanosecondsNew.fetch_add(
            elapsed, std::memory_order_relaxed);
        hybridStats_.dynCpuNanoseconds.fetch_add(
            cpuNanosecondsSince(cpuStart),
            std::memory_order_relaxed);
    }
}

HybridDXD::EttForestSnapshot HybridDXD::cloneLocalEttForest() const {
    EttForestSnapshot snapshot;
    if (!tlsState) return snapshot;
    snapshot.reserve(tlsState->components.size());
    for (const auto& tree : tlsState->components) {
        if (tree) snapshot.push_back(tree->clone());
    }
    return snapshot;
}

void HybridDXD::restoreLocalEttForest(const EttForestSnapshot& snapshot) {
    DynDXDProfile::Scope profile(DynPhase::Restore);
    releaseThreadLocalDynamicCCStorage();
    for (const auto& source : snapshot) {
        tlsState->nextTreeId = std::max(
            tlsState->nextTreeId, source->getTreeId() + 1);
        tlsState->components.push_back(source->clone());
    }
}

void HybridDXD::captureSeedTreeEdges(DynamicSeed& seed) const {
    seed.treeEdges.clear();
    seed.treeEdgeSet.clear();
    if (!tlsState) return;
    for (const auto& tree : tlsState->components) {
        if (!tree) continue;
        for (const auto& [u, edges] : tree->edgeNodes) {
            for (const auto& [v, node] : edges) {
                (void)node;
                if (u < v) continue;
                if (u < ROWS && v >= ROWS) {
                    const IncidenceEdge edge{u, v - ROWS};
                    seed.treeEdges.push_back(edge);
                    seed.treeEdgeSet.insert(
                        incidenceEdgeCode(edge.row, edge.column));
                } else if (v < ROWS && u >= ROWS) {
                    const IncidenceEdge edge{v, u - ROWS};
                    seed.treeEdges.push_back(edge);
                    seed.treeEdgeSet.insert(
                        incidenceEdgeCode(edge.row, edge.column));
                }
            }
        }
    }
}

std::vector<Block> HybridDXD::extractIncidenceComponents(
    const set<int>& targetCols) const {
    std::vector<Block> blocks;
    if (!tlsState) return blocks;
    for (const auto& tree : tlsState->components) {
        if (!tree || tree->isEmpty()) continue;
        Block block;
        for (int vertex : tree->vertices) {
            if (vertex < ROWS) {
                block.rows.insert(vertex);
            } else {
                const int column = vertex - ROWS;
                if (targetCols.count(column)) block.cols.insert(column);
            }
        }
        if (block.rows.empty() && block.cols.empty()) continue;
        block.activeEntries = 0;
        for (int row : block.rows) {
            auto it = row_to_cols.find(row);
            if (it == row_to_cols.end()) continue;
            for (int column : it->second) {
                if (block.cols.count(column)) ++block.activeEntries;
            }
        }
        block.activeEntriesValid = true;
        blocks.push_back(std::move(block));
    }
    std::sort(
        blocks.begin(), blocks.end(),
        [](const Block& lhs, const Block& rhs) {
            if (lhs.rows != rhs.rows) return lhs.rows < rhs.rows;
            return lhs.cols < rhs.cols;
        });
    return blocks;
}

bool HybridDXD::isTreeEdgeInForest(int row, int column) const {
    if (!tlsState) return false;
    for (const auto& tree : tlsState->components) {
        if (tree && tree->isTreeEdge(row, ROWS + column)) {
            return true;
        }
    }
    return false;
}

uint64_t HybridDXD::countTreeEdgesInForest() const {
    if (!tlsState) return 0;
    uint64_t directed = 0;
    for (const auto& tree : tlsState->components) {
        if (!tree) continue;
        for (const auto& [u, neighbors] : tree->edgeNodes) {
            for (const auto& [v, node] : neighbors) {
                (void)node;
                if (u < v) ++directed;
            }
        }
    }
    return directed;
}

uint64_t HybridDXD::countDeletedSeedEdges(
    const DynamicSeed& seed,
    const set<int>& deletedRows,
    const set<int>& deletedCols,
    uint64_t* deletedTreeEdges) const {
    std::unordered_set<uint64_t> deleted;
    for (int row : deletedRows) {
        auto it = row_to_cols.find(row);
        if (it == row_to_cols.end()) continue;
        for (int column : it->second) {
            if (seed.activeCols.count(column)) {
                deleted.insert(incidenceEdgeCode(row, column));
            }
        }
    }
    for (int column : deletedCols) {
        auto it = col_to_rows.find(column);
        if (it == col_to_rows.end()) continue;
        for (int row : it->second) {
            if (seed.activeRows.count(row)) {
                deleted.insert(incidenceEdgeCode(row, column));
            }
        }
    }
    uint64_t treeDeleted = 0;
    for (uint64_t code : deleted) {
        const int row = static_cast<int>(code >> 32);
        const int column = static_cast<int>(code & 0xffffffffULL);
        if (isTreeEdgeInForest(row, column) ||
            seed.treeEdgeSet.count(code)) {
            ++treeDeleted;
        }
    }
    if (deletedTreeEdges) *deletedTreeEdges = treeDeleted;
    return deleted.size();
}

HybridDXD::IncidenceBfsResult HybridDXD::runIncidenceBfs(const Block& block) {
    DynDXDProfile::Scope profile(DynPhase::Bfs);
    const bool collectStats = statisticsEnabled();
    const auto start = collectStats
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    const std::clock_t cpuStart = collectStats
        ? std::clock()
        : std::clock_t{0};

    IncidenceBfsResult result = getComponentsByIncidenceBFS(block.cols);
    updateMaxBlockCount(result.components.size());

    if (!collectStats) return result;

    const uint64_t elapsed = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start).count());
    const uint64_t cpuElapsed = static_cast<uint64_t>(
        static_cast<long double>(std::clock() - cpuStart) *
        1e9L / static_cast<long double>(CLOCKS_PER_SEC));
    hybridStats_.bfsCalls.fetch_add(1, std::memory_order_relaxed);
    hybridStats_.bfsVertexSum.fetch_add(result.metrics.vertices, std::memory_order_relaxed);
    hybridStats_.bfsEdgeSum.fetch_add(result.metrics.graphEdges, std::memory_order_relaxed);
    hybridStats_.bfsQueries.fetch_add(1, std::memory_order_relaxed);
    hybridStats_.bfsNanosecondsNew.fetch_add(elapsed, std::memory_order_relaxed);
    hybridStats_.componentQueryCalls.fetch_add(1, std::memory_order_relaxed);
    hybridStats_.componentQueryNanoseconds.fetch_add(
        elapsed, std::memory_order_relaxed);
    hybridStats_.componentQueryCpuNanoseconds.fetch_add(
        cpuElapsed, std::memory_order_relaxed);
    hybridStats_.bfsCpuNanoseconds.fetch_add(
        cpuElapsed, std::memory_order_relaxed);
    return result;
}

std::vector<Block> HybridDXD::runDynComponentQuery(Block& block) {
    DynDXDProfile::Scope profile(DynPhase::EttQuery);
    const bool collectStats = statisticsEnabled();
    const auto start = collectStats ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
    const std::clock_t cpuStart = collectStats ? std::clock() : std::clock_t{0};

    // A connected forest needs no materialization of row/column sets.
    vector<Block> components;
    if (tlsState && tlsState->components.size() > 1) {
        components = extractIncidenceComponents(block.cols);
        updateMaxBlockCount(components.size());
    }

    if (!collectStats) return components;

    const uint64_t elapsed = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - start).count());
    const uint64_t cpuElapsed = 
        static_cast<uint64_t>(static_cast<long double>(std::clock() - cpuStart) * 1e9L / static_cast<long double>(CLOCKS_PER_SEC));
    hybridStats_.componentQueryCalls.fetch_add(1, std::memory_order_relaxed);
    hybridStats_.componentQueryNanoseconds.fetch_add(elapsed, std::memory_order_relaxed);
    hybridStats_.componentQueryCpuNanoseconds.fetch_add(cpuElapsed, std::memory_order_relaxed);
    hybridStats_.dynCpuNanoseconds.fetch_add(cpuElapsed, std::memory_order_relaxed);
    hybridStats_.dynQueryCalls.fetch_add(1, std::memory_order_relaxed);
    hybridStats_.dynQueryNanoseconds.fetch_add(elapsed, std::memory_order_relaxed);
    return components;
}

HybridDXD::SearchResult HybridDXD::searchWithoutHybridDecomposition(
    Block& block, int depth) {
    if (tlsState) {
        tlsState->decompositionPolicy.phase = CCProbePhase::Disabled;
    }
    return DXD(block, depth);
}

void HybridDXD::recordInitialDynamicSeed(
    size_t componentCount,
    const std::shared_ptr<DynamicSeed>& seed) {
    if (!statisticsEnabled() || !seed) return;

    hybridStats_.initialBfsComponents.store(
        componentCount, std::memory_order_relaxed);
    hybridStats_.initialDynamicRows.store(
        seed->activeRows.size(), std::memory_order_relaxed);
    hybridStats_.initialDynamicCols.store(
        seed->activeCols.size(), std::memory_order_relaxed);
    hybridStats_.initialDynamicEntries.store(
        seed->entries, std::memory_order_relaxed);
    hybridStats_.initialDynamicTreeEdges.store(
        seed->treeEdges.size(), std::memory_order_relaxed);
    hybridStats_.initialDynamicNonTreeEdges.store(
        seed->nonTreeEdges.size(), std::memory_order_relaxed);
}

HybridDXD::CostDecisionRecord HybridDXD::evaluateCostDecision(
    int depth,
    uint64_t areaBeforeCover,
    uint64_t areaAfterCover,
    long double stopArea,
    const DynamicSeed& seed,
    const set<int>& deletedRows,
    const set<int>& deletedCols) {
    CostDecisionRecord decision;
    if (statisticsEnabled()) {
        decision.decisionId =
            decisionSequence_.fetch_add(1, std::memory_order_relaxed);
    }
    decision.depth = depth;
    decision.areaBeforeCover = areaBeforeCover;
    decision.areaAfterCover = areaAfterCover;
    decision.stopArea = static_cast<uint64_t>(stopArea);
    decision.verticesBefore = seed.activeRows.size() + seed.activeCols.size();
    decision.edgesBefore = seed.entries;
    decision.treeEdgesBefore =
        seed.entries >= seed.nonTreeEntries
            ? seed.entries - seed.nonTreeEntries
            : 0;
    decision.nonTreeEdgesBefore = seed.nonTreeEntries;

    for (int row : deletedRows) {
        if (seed.activeRows.count(row)) ++decision.deletedVertices;
    }
    for (int column : deletedCols) {
        if (seed.activeCols.count(column)) ++decision.deletedVertices;
    }

    decision.deletedEdges = countDeletedSeedEdges(
        seed, deletedRows, deletedCols, &decision.deletedTreeEdges);
    decision.deletedNonTreeEdges = subtractClamped(
        decision.deletedEdges, decision.deletedTreeEdges);
    decision.verticesAfter = subtractClamped(
        decision.verticesBefore, decision.deletedVertices);
    decision.edgesAfter = subtractClamped(
        seed.entries, decision.deletedEdges);
    decision.treeEdgesAfter = subtractClamped(
        decision.treeEdgesBefore, decision.deletedTreeEdges);
    decision.nonTreeEdgesAfter = subtractClamped(
        seed.nonTreeEntries, decision.deletedNonTreeEdges);

    decision.logVerticesAfter = std::log2(
        static_cast<long double>(std::max<uint64_t>(
            decision.verticesAfter, 2)));
    decision.dynCost =
        static_cast<long double>(decision.deletedTreeEdges) *
            decision.logVerticesAfter +
        static_cast<long double>(decision.deletedNonTreeEdges) +
        static_cast<long double>(decision.deletedVertices);
    decision.bfsCost =
        static_cast<long double>(decision.verticesAfter) +
        static_cast<long double>(decision.edgesAfter);
    decision.dynAvailable = !seed.treeEdges.empty();
    decision.dynLocked = false;
    decision.chooseDyn =
        decision.dynAvailable &&
        decision.dynCost < decision.bfsCost;
    decision.thresholdStop =
        static_cast<long double>(areaAfterCover) < stopArea;
    return decision;
}

void HybridDXD::recordDecrementStatistics(
    uint64_t elapsedNanoseconds,
    uint64_t verticesBefore,
    uint64_t edgesBefore,
    uint64_t treeEdgesBefore,
    uint64_t nonTreeEdgesBefore,
    uint64_t deletedVertices,
    uint64_t deletedEdges,
    uint64_t deletedTreeEdges,
    uint64_t replacementScans,
    uint64_t treeLinks) {
    hybridStats_.dynDecrementCalls.fetch_add(1, std::memory_order_relaxed);
    hybridStats_.dynDecrementNanoseconds.fetch_add(
        elapsedNanoseconds, std::memory_order_relaxed);
    hybridStats_.activeVertexSum.fetch_add(
        verticesBefore, std::memory_order_relaxed);
    hybridStats_.activeEdgeSum.fetch_add(
        edgesBefore, std::memory_order_relaxed);
    hybridStats_.activeTreeSum.fetch_add(
        treeEdgesBefore, std::memory_order_relaxed);
    hybridStats_.activeNonTreeSum.fetch_add(
        nonTreeEdgesBefore, std::memory_order_relaxed);
    hybridStats_.deletedVertexSum.fetch_add(
        deletedVertices, std::memory_order_relaxed);
    hybridStats_.deletedEdgeSum.fetch_add(
        deletedEdges, std::memory_order_relaxed);
    hybridStats_.deletedTreeSum.fetch_add(
        deletedTreeEdges, std::memory_order_relaxed);
    hybridStats_.deletedNonTreeSum.fetch_add(
        deletedEdges - deletedTreeEdges, std::memory_order_relaxed);
    hybridStats_.replacementScanSum.fetch_add(
        replacementScans, std::memory_order_relaxed);
    hybridStats_.treeCutSum.fetch_add(
        deletedTreeEdges, std::memory_order_relaxed);
    hybridStats_.treeLinkSum.fetch_add(
        treeLinks, std::memory_order_relaxed);
}

void HybridDXD::recordCostDecision(
    const CostDecisionRecord& record,
    const DynUpdateMetrics* update) {
    std::lock_guard<std::mutex> lock(decisionLogMutex_);
    if (!decisionLog_.is_open()) return;
    const uint64_t replacementScans = update
        ? update->replacementScans
        : record.replacementScans;
    const uint64_t treeLinks = update
        ? update->treeLinks
        : record.treeLinks;
    decisionLog_
        << record.decisionId
        << ',' << record.decisionKind
        << ',' << record.depth
        << ',' << record.areaBeforeCover
        << ',' << record.areaAfterCover
        << ',' << record.stopArea
        << ',' << record.verticesBefore
        << ',' << record.edgesBefore
        << ',' << record.treeEdgesBefore
        << ',' << record.nonTreeEdgesBefore
        << ',' << record.verticesAfter
        << ',' << record.edgesAfter
        << ',' << record.treeEdgesAfter
        << ',' << record.nonTreeEdgesAfter
        << ',' << record.deletedVertices
        << ',' << record.deletedEdges
        << ',' << record.deletedTreeEdges
        << ',' << record.deletedNonTreeEdges
        << ',' << static_cast<double>(record.logVerticesAfter)
        << ',';
    if (record.costEvaluated) {
        decisionLog_ << static_cast<double>(record.dynCost);
    }
    decisionLog_ << ',';
    if (record.costEvaluated) {
        decisionLog_ << static_cast<double>(record.bfsCost);
    }
    decisionLog_
        << ',' << replacementScans
        << ',' << treeLinks
        << ',' << (record.dynAvailable ? 1 : 0)
        << ',' << (record.dynLocked ? 1 : 0)
        << ',' << (record.chooseDyn ? "Dyn" : "BFS")
        << ',' << (record.chooseDyn ? "Dyn" : "BFS")
        << ',' << (record.thresholdStop ? 1 : 0)
        << '\n';
    decisionLog_.flush();
}

void HybridDXD::recordBlockTaskTiming(
    bool seeded, uint64_t nanoseconds) {
    if (!statisticsEnabled()) return;
    hybridStats_.blockTaskCalls.fetch_add(
        1, std::memory_order_relaxed);
    if (seeded) {
        hybridStats_.seedBlockTaskCalls.fetch_add(
            1, std::memory_order_relaxed);
        hybridStats_.seedBlockNanoseconds.fetch_add(
            nanoseconds, std::memory_order_relaxed);
    } else {
        hybridStats_.ordinaryBlockTaskCalls.fetch_add(
            1, std::memory_order_relaxed);
        hybridStats_.ordinaryBlockNanoseconds.fetch_add(
            nanoseconds, std::memory_order_relaxed);
    }
}

void HybridDXD::markSeedDeleted(
    const std::shared_ptr<DynamicSeed>& seed,
    const set<int>& deletedRows,
    const set<int>& deletedCols) {
    if (!seed) return;
    for (int row : deletedRows) seed->activeRows.erase(row);
    for (int column : deletedCols) seed->activeCols.erase(column);
}

HybridDXD::DynUpdateMetrics HybridDXD::updateSeedEtt(
    const std::shared_ptr<DynamicSeed>& seed,
    const set<int>& deletedRows,
    const set<int>& deletedCols) {
    DynDXDProfile::Scope profile(DynPhase::Delete);
    DynUpdateMetrics metrics;
    if (!seed || !seed->ettBuilt ||
        (deletedRows.empty() && deletedCols.empty())) {
        return metrics;
    }
    const bool collectStats = statisticsEnabled();
    const auto started = collectStats
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    const std::clock_t cpuStart = collectStats
        ? std::clock()
        : std::clock_t{0};
    const uint64_t vBefore =
        seed->activeRows.size() + seed->activeCols.size();
    const uint64_t eBefore = seed->entries;
    const uint64_t etBefore = countTreeEdgesInForest();
    const uint64_t enBefore = seed->nonTreeEntries;
    std::unordered_set<uint64_t> deletedEdges;
    for (int row : deletedRows) {
        auto it = row_to_cols.find(row);
        if (it == row_to_cols.end()) continue;
        for (int column : it->second) {
            if (seed->activeCols.count(column)) {
                deletedEdges.insert(incidenceEdgeCode(row, column));
            }
        }
    }
    for (int column : deletedCols) {
        auto it = col_to_rows.find(column);
        if (it == col_to_rows.end()) continue;
        for (int row : it->second) {
            if (seed->activeRows.count(row)) {
                deletedEdges.insert(incidenceEdgeCode(row, column));
            }
        }
    }
    uint64_t deletedTree = 0;
    uint64_t replacementScans = 0;
    uint64_t treeLinks = 0;
    for (uint64_t code : deletedEdges) {
        seed->nonTreeEdgeSet.erase(code);
    }
    // Clones inherit their parent's provider. Rebind to this branch AFTER
    // excluding all deleted edges, or a cut can reconnect a deleted vertex.
    auto neighbors = [this, seed](int v, std::unordered_set<int>& out) {
        DynDXDProfile::Scope profile(DynPhase::Neighbors);
        if (v < ROWS) {
            for (int c : row_to_cols.at(v)) {
                if (seed->nonTreeEdgeSet.count(incidenceEdgeCode(v, c))) {
                    out.insert(ROWS + c);
                }
            }
        } else {
            for (int r : col_to_rows.at(v - ROWS)) {
                if (seed->nonTreeEdgeSet.count(incidenceEdgeCode(r, v - ROWS))) {
                    out.insert(r);
                }
            }
        }
    };
    for (auto& tree : tlsState->components) {
        tree->setReplacementNeighborProvider(neighbors);
    }
    for (uint64_t code : deletedEdges) {
        const int row = static_cast<int>(code >> 32);
        const int column = static_cast<int>(code & 0xffffffffULL);
        if (!isTreeEdgeInForest(row, column)) continue;
        ++deletedTree;
        seed->treeEdgeSet.erase(code);
        for (auto& tree : tlsState->components) {
            if (!tree || !tree->containsVertex(row)) continue;
            splaytree::ReplacementSearchMetrics searchMetrics;
            auto splitTree = tree->cutWithReplacement(
                row, ROWS + column, &searchMetrics);
            if (searchMetrics.searched) {
                replacementScans += searchMetrics.scanSteps;
            }
            if (searchMetrics.found) {
                ++treeLinks;
                int replacementRow = searchMetrics.replacementU;
                int replacementColumn = searchMetrics.replacementV;
                if (replacementRow >= ROWS) {
                    replacementRow -= ROWS;
                    std::swap(replacementRow, replacementColumn);
                } else {
                    replacementColumn -= ROWS;
                }
                const uint64_t replacementCode =
                    incidenceEdgeCode(
                        replacementRow, replacementColumn);
                seed->treeEdgeSet.insert(replacementCode);
                seed->nonTreeEdgeSet.erase(replacementCode);
            }
            if (splitTree && splitTree->vertices.size() == 1) {
                // A detached deleted leaf has no further incident edges.
                const int v = splitTree->getAnyVertex();
                if (v < ROWS ? deletedRows.count(v) : deletedCols.count(v - ROWS)) {
                    break;
                }
            }
            if (splitTree) {
                bool duplicateRoot = false;
                for (const auto& existing : tlsState->components) {
                    if (existing &&
                        existing->getRoot() == splitTree->getRoot()) {
                        duplicateRoot = true;
                        break;
                    }
                }
                if (duplicateRoot) splitTree->root = nullptr;
                splitTree->treeId = static_cast<int>(
                    tlsState->nextTreeId++);
                tlsState->components.push_back(std::move(splitTree));
            }
            break;
        }
    }
    uint64_t removedVertices = 0;
    for (int row : deletedRows) {
        if (seed->activeRows.count(row)) ++removedVertices;
    }
    for (int column : deletedCols) {
        if (seed->activeCols.count(column)) ++removedVertices;
    }
    markSeedDeleted(seed, deletedRows, deletedCols);
    seed->entries -= std::min<uint64_t>(seed->entries, deletedEdges.size());
    for (int row : deletedRows) {
        for (auto& tree : tlsState->components) {
            if (tree && tree->containsVertex(row)) {
                tree->removeVertex(row);
                break;
            }
        }
    }
    for (int column : deletedCols) {
        const int vertex = ROWS + column;
        for (auto& tree : tlsState->components) {
            if (tree && tree->containsVertex(vertex)) {
                tree->removeVertex(vertex);
                break;
            }
        }
    }
    tlsState->components.erase(
        std::remove_if(
            tlsState->components.begin(),
            tlsState->components.end(),
            [](const auto& tree) {
                return !tree || tree->isEmpty();
            }),
        tlsState->components.end());
    captureSeedTreeEdges(*seed);
    seed->nonTreeEntries = seed->nonTreeEdgeSet.size();
    uint64_t elapsed = 0;
    if (collectStats) {
        elapsed = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                std::chrono::steady_clock::now() - started).count());
        recordDecrementStatistics(
            elapsed,
            vBefore,
            eBefore,
            etBefore,
            enBefore,
            removedVertices,
            deletedEdges.size(),
            deletedTree,
            replacementScans,
            treeLinks);
        hybridStats_.dynCpuNanoseconds.fetch_add(
            cpuNanosecondsSince(cpuStart),
            std::memory_order_relaxed);
    }
    metrics.elapsedNanoseconds = elapsed;
    metrics.verticesBefore = vBefore;
    metrics.edgesBefore = eBefore;
    metrics.treeEdgesBefore = etBefore;
    metrics.nonTreeEdgesBefore = enBefore;
    metrics.deletedVertices = removedVertices;
    metrics.deletedEdges = deletedEdges.size();
    metrics.deletedTreeEdges = deletedTree;
    metrics.deletedNonTreeEdges =
        metrics.deletedEdges >= metrics.deletedTreeEdges
            ? metrics.deletedEdges - metrics.deletedTreeEdges
            : 0;
    metrics.verticesAfter = seed->activeRows.size() +
                            seed->activeCols.size();
    metrics.edgesAfter = seed->entries;
    metrics.treeEdgesAfter = countTreeEdgesInForest();
    metrics.nonTreeEdgesAfter = seed->nonTreeEntries;
    metrics.replacementScans = replacementScans;
    metrics.treeLinks = treeLinks;
    return metrics;
}

// After decomposition stops, the uncovered columns determine all legal rows.
// Keep one index per independent component so siblings share the same memo.
class HybridDXD::ResidualSearch {
    struct alignas(64) Lane {
        hybrid_detail::NodePool pool;
        SearchState ids;
        uint64_t queries = 0, states = 0, nodes = 0;
    };
    // Never share a node arena or an ID reservation between concurrent writers.
    Lane primary;
    std::unique_ptr<Lane[]> helpers;
    int helperCount = 0;
    std::once_flag failureOnce;
    std::exception_ptr failure;
    enum Status : unsigned char { Empty, Busy, Ready, Failed };
    std::unique_ptr<std::atomic<unsigned char>[]> status;

    struct Row {
        int id;
        uint32_t mask;
    };
    struct Entry {
        mpz_class count;
        shared_ptr<DNNFNode> node;
    };

    HybridDXD& owner;
    SearchState& stats;
    vector<int> columns;
    vector<vector<Row>> candidates;
    vector<uint32_t> rowCounts;
    vector<Entry> memo;

public:
    uint32_t maskOf(const set<int>& cols) const {
        uint32_t mask = 0;
        for (int col : cols) {
            auto it = std::lower_bound(columns.begin(), columns.end(), col);
            mask |= 1u << (it - columns.begin());
        }
        return mask;
    }

private:
    void initialize() {
        const uint32_t size = 1u << columns.size();
        memo.resize(size);
        if (helperCount) {
            helpers = std::make_unique<Lane[]>(helperCount);
            status = std::make_unique<std::atomic<unsigned char>[]>(size);
            for (uint32_t i = 0; i < size; ++i) {
                status[i].store(Empty, std::memory_order_relaxed);
            }
        }
        memo[0] = {1, owner.T};
        rowCounts.resize(size);
        for (size_t i = 0; i < candidates.size(); ++i) {
            for (const Row& row : candidates[i]) {
                // Count a row just once, at its lowest set bit.
                if ((row.mask & -row.mask) == (1u << i)) {
                    ++rowCounts[row.mask];
                }
            }
        }
        // Subset sums give the number of rows contained in each mask.
        for (uint32_t bit = 1; bit < size; bit <<= 1) {
            for (uint32_t base = 0; base < size; base += bit * 2) {
                for (uint32_t j = base; j < base + bit; ++j) {
                    rowCounts[j + bit] += rowCounts[j];
                }
            }
        }
    }

    // Every dependency removes at least one column. Waiting on a claimed
    // child cannot form a cycle, and no queued task owns an unfinished mask.
    template<bool Shared>
    const Entry& solve(uint32_t mask, Lane& lane) {
        Entry& result = memo[mask];
        if (!mask) return result;
        ++lane.queries;
        if constexpr (Shared) {
            auto& flag = status[mask];
            unsigned char state = flag.load(std::memory_order_acquire);
            if (state == Empty && flag.compare_exchange_strong(
                    state, Busy, std::memory_order_acq_rel)) {
                try {
                    compute<true>(mask, result, lane);
                } catch (...) {
                    std::call_once(failureOnce, [this] {
                        failure = std::current_exception();
                    });
                    flag.store(Failed, std::memory_order_release);
                    throw;
                }
                flag.store(Ready, std::memory_order_release);
                return result;
            }
            while (state == Busy) {
                std::this_thread::yield();
                state = flag.load(std::memory_order_acquire);
            }
            if (state == Failed) std::rethrow_exception(failure);
        } else if (!result.node) {
            compute<false>(mask, result, lane);
            return result;
        }

        return result;
    }

    const Entry& solve(uint32_t mask) {
        return status ? solve<true>(mask, primary) : solve<false>(mask, primary);
    }

    template<bool Shared>
    void compute(uint32_t mask, Entry& result, Lane& lane) {
        ++lane.states;
        if (owner.timer.timeBoundBroken()) {
            throw std::runtime_error("Time bound broken");
        }
        // Same minimum-column heuristic and tie order as selectOptimalColumn.
        uint32_t best = 0;
        uint32_t fewest = rowCounts[mask] + 1;
        for (uint32_t bits = mask; bits; bits &= bits - 1) {
            const uint32_t bit = bits & -bits;
            const uint32_t count = rowCounts[mask] - rowCounts[mask ^ bit];
            if (count < fewest) {
                best = bit;
                fewest = count;
            }
        }
        result.node = owner.F;
        if (!fewest) return;
        for (const Row& row : candidates[__builtin_ctz(best)]) {
            if ((row.mask & mask) != row.mask) continue;
            const auto& child = solve<Shared>(mask ^ row.mask, lane);
            if (child.count == 0) continue;
            result.count += child.count;
            // A successful high child covers precisely mask minus this row.
            // Thus (row, high) identifies the parent mask, compiled only once.
            // No second hash table is needed to intern these decisions.
            auto decision = lane.pool.make<DNNFNode>(lane.nodes,
                lane.ids.allocateNodeId(), NodeType::Decision, row.id);
            decision->left = std::move(result.node);
            decision->right = child.node;
            result.node = std::move(decision);
            ++lane.nodes;
        }
    }

public:
    ResidualSearch(HybridDXD& solver, const Block& block)
        : owner(solver), stats(solver.currentSearchState()),
          columns(block.cols.begin(), block.cols.end()), candidates(columns.size()) {
        // Small tables rarely repay synchronization. Permit one extra worker
        // on 18–19 columns and two on the largest (2^20) tables.
        const char* inner = std::getenv("DXD_HYBRID_INNER");
        if (columns.size() >= 18 && owner.taskScheduler_ &&
            (!inner || *inner != '0')) {
            helperCount = std::min(owner.config_.innerParallelThreads - 1,
                                   columns.size() == 20 ? 2 : 1);
        }
        // Capture rows before the first cover. Preserve the column traversal
        // order and keep distinct row IDs even for identical incidence masks.
        for (int id : block.rows) {
            const uint32_t mask = maskOf(owner.row_to_cols.at(id));
            for (uint32_t bits = mask; bits; bits &= bits - 1) {
                candidates[__builtin_ctz(bits)].push_back({id, mask});
            }
        }
    }

    SearchResult run(const Block& block) {
        if (memo.empty()) initialize();
        const auto& result = solve(maskOf(block.cols));
        return {DNNFResult(result.count), result.node};
    }

private:
    // A queued helper may start after the parent has consumed every root.
    // Each slot holds its gate while working. Closing both gates joins running
    // helpers and disarms queued ones without waiting for a free pool thread.
    struct Batch {
        explicit Batch(ResidualSearch* search) : search(search) {}
        ResidualSearch* search;
        vector<uint32_t> roots;
        std::atomic<size_t> next{0};
        std::mutex gates[2];
        std::exception_ptr errors[2];

        void drain(Lane& lane) {
            for (;;) {
                const auto i = next.fetch_add(1, std::memory_order_relaxed);
                if (i >= roots.size()) return;
                search->solve<true>(roots[i], lane);
                // tryBranch accounts for the root when merging in row order.
                --lane.queries;
            }
        }

        void help(int i) {
            std::lock_guard<std::mutex> lock(gates[i]);
            if (!search) return;
            try {
                drain(search->helpers[i]);
            } catch (...) {
                errors[i] = std::current_exception();
            }
        }

        void close() {
            std::scoped_lock lock(gates[0], gates[1]);
            search = nullptr;
            for (auto& error : errors) {
                if (error) std::rethrow_exception(error);
            }
        }
    };

    bool belowThreshold(uint32_t child, uint64_t threshold) const {
        return uint64_t(rowCounts[child]) * __builtin_popcount(child) < threshold;
    }

public:
    // Only the parent traverses dancing links. Workers see immutable masks
    // and candidates, and publish each count and DAG root together.
    void prepare(uint32_t remaining, ColumnHeader* choose) {
        if (!helperCount || choose->size < 8) return;
        const auto threshold = owner.decompositionStopThresholdValue();
        if (!threshold) return;
        if (memo.empty()) initialize();
        auto batch = std::make_shared<Batch>(this);
        for (Node* r = choose->down; r != choose; r = r->down) {
            const auto child = remaining & ~maskOf(owner.row_to_cols.at(r->row));
            if (!memo[child].node && belowThreshold(child, threshold)) {
                batch->roots.push_back(child);
            }
        }
        if (batch->roots.size() < 4) return;
        try {
            for (int i = 0; i < helperCount; ++i) {
                owner.taskScheduler_->offerHelp([batch, i] { batch->help(i); });
            }
            batch->drain(primary);
        } catch (...) {
            batch->close();
            throw;
        }
        batch->close();
    }

    // Below the same global threshold, both the area and the answer are
    // available without editing the dancing links or copying the ETT.
    std::optional<SearchResult> tryBranch(uint32_t remaining, int row) {
        const uint64_t threshold = owner.decompositionStopThresholdValue();
        if (!threshold) return std::nullopt;
        if (memo.empty()) initialize();
        const uint32_t child = remaining & ~maskOf(owner.row_to_cols.at(row));
        if (!belowThreshold(child, threshold)) return std::nullopt;
        const auto& result = solve(child);
        return SearchResult{DNNFResult(result.count), result.node};
    }

    ~ResidualSearch() {
        auto nodes = primary.nodes;
        auto queries = primary.queries;
        uint64_t helperStates = 0;
        for (int i = 0; helpers && i < helperCount; ++i) {
            nodes += helpers[i].nodes;
            queries += helpers[i].queries;
            helperStates += helpers[i].states;
        }
        const auto states = primary.states + helperStates;
        const auto hits = queries >= states ? queries - states : 0;
        stats.nodesAllocated += nodes;
        if (owner.statisticsEnabled()) {
            owner.hybridStats_.residualStates.fetch_add(
                states, std::memory_order_relaxed);
            owner.hybridStats_.residualHelperStates.fetch_add(
                helperStates, std::memory_order_relaxed);
        }
        if (owner.collectCCExperimentStats) {
            owner.cacheQueries.fetch_add(queries, std::memory_order_relaxed);
            owner.cacheHits.fetch_add(hits, std::memory_order_relaxed);
        }
        if (!owner.skipDNNFSize) {
            owner.createdDNNFNodes.fetch_add(nodes, std::memory_order_relaxed);
        }
        if (stats.collectStats) {
            stats.cacheReads += queries;
            stats.cacheHits += hits;
            stats.cacheWrites += states;
        }
    }
};

HybridDXD::SearchResult HybridDXD::searchComponent(
    Block& block, int depth, const HybridSearchState& state) {
    // Bound the direct table to 2^20 entries and avoid its setup on sparse
    // components. Wider blocks retain the dancing-links residual solver.
    if (!config_.incidenceDynOnly && block.cols.size() <= 20 && block.rows.size() >= 4 * block.cols.size()) {
        ResidualSearch residual(*this, block);
        return hybridSearchRuntime(block, depth, state, &residual);
    }
    return hybridSearchRuntime(block, depth, state, nullptr);
}

HybridDXD::SearchResult HybridDXD::hybridSearchRuntime(
    Block& block, int depth,
    const HybridSearchState& initialState, ResidualSearch* residual) {
    if (timer.timeBoundBroken()) {
        throw std::runtime_error("Time bound broken");
    }
    if (block.cols.empty()) return {DNNFResult(1), T};
    if (block.rows.empty()) return {DNNFResult(0), F};

    const uint64_t currentArea =
        static_cast<uint64_t>(block.rows.size()) * block.cols.size();
    if (isBelowDecompositionStopThreshold(currentArea) ||
        initialState.mode == SearchMode::NoDecomposition) {
        return residual ? residual->run(block)
                        : searchWithoutHybridDecomposition(block, depth);
    }

    HybridSearchState state = initialState;
    vector<int> stateCols;
    const size_t stateHash = hashBlockState(block.cols, &stateCols);
    CacheKey stateKey{stateHash, std::move(stateCols), false};
    DNNFResult cachedCount(0);
    shared_ptr<DNNFNode> cachedNode;
    if (getCachedResult(stateKey, cachedCount, cachedNode)) {
        return {cachedCount, cachedNode};
    }

    // All splits use the same block policy. Only a BFS split can reuse its
    // traversal to seed each child without another component scan.
    auto searchSplit = [&](vector<Block>& components, const IncidenceBfsResult* bfs) {
        if (statisticsEnabled()) {
            hybridStats_.splitEvents.fetch_add(1, std::memory_order_relaxed);
            if (state.mode == SearchMode::BfsProbe) {
                hybridStats_.initialBfsMultiSplits.fetch_add(1, std::memory_order_relaxed);
            }
        }
        auto states = makePerBlockProbeStates(components, bfs);
        if (depth == 1 && bfs) {
            recordInitialDynamicSeed(components.size(), states.front().seed);
        }
        auto result = searchIndependentBlocks(
            components, states, depth, state.mode == SearchMode::DynQuery);
        setCachedResult(stateKey, result.first, result.second);
        return result;
    };

    if (state.mode == SearchMode::DynQuery) {
        vector<Block> components = runDynComponentQuery(block);
        if (components.size() > 1) {
            return searchSplit(components, nullptr);
        }
        if (state.stopAfterQuery) {
            return searchWithoutHybridDecomposition(block, depth);
        }
        state.mode = SearchMode::DynPath;
        state.skipInitialDecomposition = false;
    } else if (state.mode == SearchMode::BfsNext ||
               (state.mode == SearchMode::BfsProbe && !state.skipInitialDecomposition)) {
        IncidenceBfsResult bfs = runIncidenceBfs(block);
        if (bfs.components.empty()) {
            setCachedResult(stateKey, DNNFResult(0), F);
            return {DNNFResult(0), F};
        }
        if (depth == 1) {
            recordInitialDecompositionBlockCount(bfs.components.size());
        }
        if (bfs.components.size() > 1) {
            return searchSplit(bfs.components, &bfs);
        }
        if (state.stopAfterQuery) {
            return searchWithoutHybridDecomposition(block, depth);
        }
        state.seed = makeDynamicSeed(bfs.components.front(), bfs);
        if (depth == 1) {
            recordInitialDynamicSeed(1, state.seed);
        }
        state.mode = SearchMode::BfsProbe;
        state.skipInitialDecomposition = false;
    }

    if (!state.seed) {
        return searchWithoutHybridDecomposition(block, depth);
    }

    ColumnHeader* choose = selectOptimalColumn(block.cols);
    if (!choose || choose->size <= 0) {
        setCachedResult(stateKey, DNNFResult(0), F);
        return {DNNFResult(0), F};
    }

    const uint64_t decisionAreaBeforeCover =
        static_cast<uint64_t>(block.rows.size()) *
        static_cast<uint64_t>(block.cols.size());
    set<int> commonDeletedRows;
    set<int> commonDeletedCols{choose->col};
    const bool commonMaintainRows = true;
    coverInBlock(choose->col, block, commonDeletedRows, commonMaintainRows);

    const bool enteredWithDyn =
        state.seed->ettBuilt &&
        hasLocalEttStorage();
    if (!state.probeContext) {
        state.probeContext = std::make_shared<ProbeContext>();
        state.probeContext->initialArea =
            state.seed->selectedBlockInitialArea;
    }
    bool chooseDyn = config_.incidenceDynOnly;
    if (!chooseDyn) {
        const long double frameStopArea =
            static_cast<long double>(decompositionStopThresholdValue());
        const uint64_t areaAfterCommonCover =
            static_cast<uint64_t>(block.rows.size()) * block.cols.size();
        const auto frameDecision = evaluateCostDecision(
            depth, decisionAreaBeforeCover, areaAfterCommonCover, frameStopArea,
            *state.seed, commonDeletedRows, commonDeletedCols);
        recordCostDecision(frameDecision);
        chooseDyn = frameDecision.chooseDyn;
    }

    DNNFResult totalResult(0);
    shared_ptr<DNNFNode> rootNode = F;
    EttForestSnapshot dynamicForestBaseline;
    bool dynamicBranchStarted = false;
    const uint32_t remaining = residual ? residual->maskOf(block.cols) : 0;
    auto addBranch = [&](int row, const SearchResult& branch) {
        if (branch.first.isZero()) return;
        rootNode = buildDecisionNode(row, rootNode, branch.second);
        totalResult.count += branch.first.count;
    };
    Node* curC = choose->down;
    while (curC != choose) {
        set<int> branchDeletedRows;
        set<int> branchDeletedCols;
        vector<int> coveredCols;
        const bool branchMaintainRows = true;
        try {
            if (residual) {
                if (curC == choose->down) residual->prepare(remaining, choose);
                if (auto result = residual->tryBranch(remaining, curC->row)) {
                    addBranch(curC->row, *result);
                    curC = curC->down;
                    continue;
                }
            }
            for (Node* curR = curC->right; curR != curC;
                 curR = curR->right) {
                branchDeletedCols.insert(curR->col);
                coverInBlock(
                    curR->col, block, branchDeletedRows,
                    branchMaintainRows);
                coveredCols.push_back(curR->col);
            }

            SearchResult branchResult;
            const uint64_t areaAfterCover =
                static_cast<uint64_t>(block.rows.size()) *
                static_cast<uint64_t>(block.cols.size());
            const bool thresholdStop =
                isBelowDecompositionStopThreshold(areaAfterCover);

            HybridSearchState childState = state;

            if (thresholdStop) {
                releaseLocalEtt();
                childState.seed.reset();
                childState.mode = SearchMode::NoDecomposition;
                childState.stopAfterQuery = false;
                childState.skipInitialDecomposition = false;
            } else if (chooseDyn) {
                auto branchSeed =
                    std::make_shared<DynamicSeed>(*state.seed);
                if (statisticsEnabled()) {
                    hybridStats_.dynStrategySelections.fetch_add(
                        1, std::memory_order_relaxed);
                }
                const bool collectStats = statisticsEnabled();
                auto snapshotStart = collectStats ? std::clock() : std::clock_t{0};
                if (dynamicBranchStarted) {
                    restoreLocalEttForest(dynamicForestBaseline);
                    branchSeed->ettBuilt = true;
                } else if (enteredWithDyn && hasLocalEttStorage()) {
                    dynamicForestBaseline =
                        cloneLocalEttForest();
                } else {
                    branchSeed->ettBuilt = false;
                    buildSeedEtt(branchSeed);
                    if (collectStats) snapshotStart = std::clock();
                    dynamicForestBaseline =
                        cloneLocalEttForest();
                }
                if (collectStats) {
                    hybridStats_.dynCpuNanoseconds.fetch_add(
                        cpuNanosecondsSince(snapshotStart), std::memory_order_relaxed);
                }
                dynamicBranchStarted = true;
                updateSeedEtt(branchSeed,
                              mergedSet(commonDeletedRows, branchDeletedRows),
                              mergedSet(commonDeletedCols, branchDeletedCols));
                childState.seed = std::move(branchSeed);
                childState.mode = SearchMode::DynQuery;
                childState.stopAfterQuery = false;
                childState.skipInitialDecomposition = false;
            } else {
                releaseLocalEtt();
                if (statisticsEnabled()) {
                    hybridStats_.bfsStrategySelections.fetch_add(
                        1, std::memory_order_relaxed);
                }
                childState.seed.reset();
                childState.mode = SearchMode::BfsNext;
                childState.stopAfterQuery = false;
                childState.skipInitialDecomposition = false;
            }
            branchResult = hybridSearchRuntime(block, depth + 1, childState, residual);
            releaseLocalEtt();
            addBranch(curC->row, branchResult);
        } catch (...) {
            releaseLocalEtt();
            for (auto it = coveredCols.rbegin();
                 it != coveredCols.rend(); ++it) {
                uncoverInBlock(*it, block, branchMaintainRows);
            }
            uncoverInBlock(choose->col, block, commonMaintainRows);
            throw;
        }

        for (auto it = coveredCols.rbegin();
             it != coveredCols.rend(); ++it) {
            uncoverInBlock(*it, block, branchMaintainRows);
        }
        curC = curC->down;
    }
    uncoverInBlock(choose->col, block, commonMaintainRows);
    setCachedResult(stateKey, totalResult, rootNode);
    return {totalResult, rootNode};
}

void HybridDXD::startHybridDXD() {
    if (!isHybridDXD()) {
        throw std::logic_error(
            "startHybridDXD requires AlgorithmMode::HYBRID_DXD");
    }

    MAX_B_COUNT.store(1, std::memory_order_relaxed);
    createdDNNFNodes.store(0, std::memory_order_relaxed);
    ccBfsCpuTicks.store(0, std::memory_order_relaxed);
    ccDecrementCpuTicks.store(0, std::memory_order_relaxed);
    ccIncrementCpuTicks.store(0, std::memory_order_relaxed);
    hybridStats_.reset();
    if (collectCCExperimentStats) ccExperimentStats.reset();
    resetCCCacheStatistics();
    resetDecompositionStopThreshold();

    activeSearchState = nullptr;
    mainSearchState.reset(debug);
    decisionSequence_.store(0, std::memory_order_relaxed);
    decisionLog_.close();
    if (!config_.decisionLogPath.empty()) {
        const fs::path path(config_.decisionLogPath);
        if (!path.parent_path().empty()) {
            fs::create_directories(path.parent_path());
        }
        decisionLog_.open(
            config_.decisionLogPath, std::ios::out | std::ios::trunc);
        if (!decisionLog_) {
            throw std::runtime_error(
                "cannot open Hybrid decision log: " +
                config_.decisionLogPath);
        }
        decisionLog_
            << "decision_id,decision_kind,depth,area_before_cover,area_after_cover,"
               "stop_area,V_before,E_before,ET_before,EN_before,"
               "V_after,E_after,ET_after,EN_after,Vd,Ed,ETd,ENd,"
               "log2_V_after,C_dyn,C_bfs,Er,tree_links,can_use_dyn,"
               "dyn_locked,choice,operative_mode,threshold_stop\n";
        decisionLog_.flush();
        logger.logLine(
            "Hybrid Decision Log: " + config_.decisionLogPath);
    }

    DynDXDProfile profile(collectCCTime && config_.incidenceDynOnly);
    try {
        const int hardwareThreads = std::max(
            1u, std::thread::hardware_concurrency());
        const int requestedThreads = max_threads > 0 ? max_threads : 8;
        config_.outerParallelThreads =
            std::max(1, std::min(requestedThreads, hardwareThreads));
        config_.innerParallelThreads =
            std::max(1, std::min(
                config_.innerParallelThreads,
                config_.outerParallelThreads));
        // At T1 each component already has a local memo table. A global
        // table would retain disjoint components and repeat every insertion.
        if (config_.outerParallelThreads > 1) {
            sharedDNNCache = std::make_shared<LockFreeDNNCache>();
        }
        taskScheduler_ = std::make_unique<TaskScheduler>(
            *this, config_.outerParallelThreads);
        initThreadLocalState(InitBlock, nullptr);

        timer.reset();
        timer.markStartTime();
        const auto start = std::chrono::high_resolution_clock::now();

        auto [result, compiledRoot] =
            searchComponent(InitBlock, 1, HybridSearchState{});
        rootDNNF = compiledRoot;

        const auto end = std::chrono::high_resolution_clock::now();
        timer.markStopTime();
        searchTime =
            std::chrono::duration_cast<std::chrono::duration<double>>(
                end - start)
                .count();

        taskScheduler_.reset();
        sharedDNNCache.reset();
        releaseLocalEtt();
        cleanupThreadLocalState();
        decisionLog_.close();

        timeout = false;
        solutionCount = result.toString();
        logger.logLine("Time: " + std::to_string(searchTime) + " s");
        if (debug) {
            logSearchStateStats("hybrid", mainSearchState);
        }
        if (solutionCount.size() > 12) {
            logger.logLine("Solutions (scientific): " +
                           result.toScientificString(3));
            if (collectCCExperimentStats) {
                logger.logLine("Hybrid Exact Solutions: " + solutionCount);
            }
        } else {
            logger.logLine("Solutions: " + solutionCount);
        }
        logger.logLine(
            "Max Blocks: " +
            std::to_string(MAX_B_COUNT.load(std::memory_order_relaxed)));
        logDynDXDProfile();
        logCCExperimentStats(true);
        if (!skipDNNFSize) {
            logger.logLine(
                "DNNF Size: " + std::to_string(countDNNFNodes()));
        }
        if (collectCCExperimentStats) logComparableCCStats();
        if (debug || collectCCExperimentStats) logSummary();
    } catch (const std::runtime_error& e) {
        taskScheduler_.reset();
        sharedDNNCache.reset();
        releaseLocalEtt();
        cleanupThreadLocalState();
        decisionLog_.close();
        timer.markStopTime();

        const std::string message = e.what();
        if (message.find("Time bound") == std::string::npos) {
            logger.logLine("HybridDXD internal error: " + message);
            throw;
        }

        timeout = true;
        logger.logLine("Time: " + std::to_string(timer.getElapsedTime()) + " s");
        logger.logLine(
            "Max Blocks: " +
            std::to_string(MAX_B_COUNT.load(std::memory_order_relaxed)));
        logger.logLine("HybridDXD search timeout: " + message);
        logDynDXDProfile();
        logCCExperimentStats(false);
        if (collectCCExperimentStats) logComparableCCStats();
        if (debug || collectCCExperimentStats) logSummary();
    }
}

HybridDXD::SearchResult HybridDXD::searchIndependentBlocks(
    vector<Block>& blocks,
    const vector<HybridSearchState>& states, int depth,
    bool nestedEttParallel) {
    const int count = static_cast<int>(blocks.size());
    if (states.size() != blocks.size()) {
        throw std::logic_error("HybridDXD state count mismatch");
    }
    if (taskScheduler_ && count > 1) {
        return taskScheduler_->runGroup(
            blocks, states, depth, nestedEttParallel);
    }

    if (count <= 1) {
        vector<DNNFResult> results(count);
        vector<shared_ptr<DNNFNode>> nodes(count);
        const bool collectStats = statisticsEnabled();
        for (int i = 0; i < count; ++i) {
            const auto taskStart = collectStats
                ? std::chrono::steady_clock::now()
                : std::chrono::steady_clock::time_point{};
            auto [result, node] =
                searchOneIndependentBlock(blocks[i], states[i], depth + 1);
            if (collectStats) {
                const uint64_t elapsed =
                    static_cast<uint64_t>(
                        std::chrono::duration_cast<std::chrono::nanoseconds>(
                            std::chrono::steady_clock::now() - taskStart)
                            .count());
                recordBlockTaskTiming(
                    states[i].seed != nullptr, elapsed);
                logger.logLine(
                    "[hybrid-task] group_depth=" +
                    std::to_string(depth) +
                    " index=" + std::to_string(i) +
                    " rows=" + std::to_string(blocks[i].rows.size()) +
                    " cols=" + std::to_string(blocks[i].cols.size()) +
                    " mode=serial seed=" +
                    (states[i].seed ? "1" : "0") +
                    " ran=1 seconds=" +
                    std::to_string(
                        static_cast<double>(elapsed) / 1e9));
            }
            releaseLocalEtt();
            results[i] = result;
            nodes[i] = node;
            if (result.isZero()) break;
        }

        DNNFResult totalResult(1);
        vector<shared_ptr<DNNFNode>> subNodes;
        subNodes.reserve(count);
        for (int i = 0; i < count; ++i) {
            if (results[i].isZero()) return {DNNFResult(0), F};
            totalResult = totalResult * results[i];
            if (nodes[i]) subNodes.push_back(nodes[i]);
        }
        return {totalResult, buildDecomposableNode(subNodes)};
    }

    throw std::runtime_error("Hybrid task scheduler unavailable");
}

HybridDXD::SearchResult HybridDXD::searchOneIndependentBlock(
    Block& block, const HybridSearchState& state, int depth) {
    initThreadLocalState(block, nullptr);

    DanceDNNF::SearchState* previousState = activeSearchState;
    DanceDNNF::SearchState childState;
    childState.collectStats = debug;
    childState.mutation.enabled = debug;
    activeSearchState = &childState;

    try {
        SearchResult result = searchComponent(block, depth, state);
        releaseLocalEtt();
        if (debug) {
            DanceDNNF::SearchState& aggregate =
                previousState ? *previousState : mainSearchState;
            aggregate.mergeStatsFrom(childState);
        }
        activeSearchState = previousState;
        return result;
    } catch (...) {
        releaseLocalEtt();
        activeSearchState = previousState;
        throw;
    }
}

void HybridDXD::releaseLocalEtt() {
    if (!hasLocalEttStorage()) return;
    const bool collectStats = statisticsEnabled();
    const auto releaseStart = collectStats
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    releaseThreadLocalDynamicCCStorage();
    if (collectStats) {
        addElapsedNanoseconds(
            hybridStats_.ettReleaseNanoseconds, releaseStart);
        hybridStats_.ettReleases.fetch_add(
            1, std::memory_order_relaxed);
    }
}

bool HybridDXD::hasLocalEttStorage() const {
    return tlsState && tlsState->initialized &&
           (tlsState->graphContext || !tlsState->components.empty());
}

void HybridDXD::addElapsedNanoseconds(
    std::atomic<uint64_t>& target,
    const std::chrono::steady_clock::time_point& start) {
    target.fetch_add(
        static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                std::chrono::steady_clock::now() - start)
                .count()),
        std::memory_order_relaxed);
}

uint64_t HybridDXD::cpuNanosecondsSince(std::clock_t start) {
    return static_cast<uint64_t>(
        static_cast<long double>(std::clock() - start) *
        1e9L / static_cast<long double>(CLOCKS_PER_SEC));
}

void HybridDXD::logComparableCCStats() const {
    auto count = [&](const char* key, const std::atomic<uint64_t>& value) {
        logger.logLine(std::string("CC Stats ") + key + ": " + std::to_string(value.load()));
    };
    count("conn_queries", hybridStats_.componentQueryCalls);
    count("ed_sum", hybridStats_.deletedEdgeSum);
    count("vd_sum", hybridStats_.deletedVertexSum);
    count("er_sum", hybridStats_.replacementScanSum);
    if (!config_.incidenceDynOnly) {
        count("dyn_selections", hybridStats_.dynStrategySelections);
        count("dyn_vertex_sum", hybridStats_.activeVertexSum);
        count("dyn_edge_sum", hybridStats_.activeEdgeSum);
        count("bfs_selections", hybridStats_.bfsStrategySelections);
        count("bfs_queries", hybridStats_.bfsCalls);
        count("bfs_vertex_sum", hybridStats_.bfsVertexSum);
        count("bfs_edge_sum", hybridStats_.bfsEdgeSum);
    }
    const double seconds = (static_cast<double>(hybridStats_.bfsCpuNanoseconds.load()) +
                            static_cast<double>(hybridStats_.dynCpuNanoseconds.load())) / 1e9;
    logger.logLine("CC Stats cc_computation_cpu_s: " + std::to_string(seconds));
}

void HybridDXD::logSummary() const {
    const double componentQuerySeconds =
        static_cast<double>(hybridStats_.componentQueryNanoseconds.load(
            std::memory_order_relaxed)) / 1e9;
    const double dynSeconds =
        static_cast<double>(
            hybridStats_.dynQueryNanoseconds.load(
                std::memory_order_relaxed) +
            hybridStats_.dynDecrementNanoseconds.load(
                std::memory_order_relaxed) +
            hybridStats_.dynIncrementNanoseconds.load(
                std::memory_order_relaxed)) / 1e9;
    const double bfsSeconds =
        static_cast<double>(hybridStats_.bfsNanosecondsNew.load(
            std::memory_order_relaxed)) / 1e9;
    const double bfsCpuSeconds =
        static_cast<double>(hybridStats_.bfsCpuNanoseconds.load(
            std::memory_order_relaxed)) / 1e9;
    const double dynCpuSeconds =
        static_cast<double>(hybridStats_.dynCpuNanoseconds.load(
            std::memory_order_relaxed)) / 1e9;
    logMetric("Runtime Policy", config_.runtimePolicy ? 1 : 0);
    logMetric("Split Events", hybridStats_.splitEvents.load(std::memory_order_relaxed));
    logMetric("Residual Mask States", hybridStats_.residualStates.load(std::memory_order_relaxed));
    logMetric("Residual Helper States", hybridStats_.residualHelperStates.load(std::memory_order_relaxed));
    logger.logLine("Hybrid Decomposition Strategy: per-block-incidence-bfs-dyn-cost");
    logger.logLine("Hybrid Seed Policy: per-block-dynamic-seed");
    logMetric(
        "Threshold Ratio",
        static_cast<double>(thresholdRatio));
    logMetric(
        "Initial Blocks",
        initialDecompositionBlockCount.load(
            std::memory_order_relaxed));
    logMetric(
        "Stop Threshold",
        decompositionStopThresholdValue());
    logMetric(
        "Initial BFS Components",
        hybridStats_.initialBfsComponents.load(std::memory_order_relaxed));
    logMetric(
        "Initial BFS Multi Splits",
        hybridStats_.initialBfsMultiSplits.load(std::memory_order_relaxed));
    logMetric(
        "Initial Dynamic Rows",
        hybridStats_.initialDynamicRows.load(std::memory_order_relaxed));
    logMetric(
        "Initial Dynamic Cols",
        hybridStats_.initialDynamicCols.load(std::memory_order_relaxed));
    logMetric(
        "Initial Dynamic Entries",
        hybridStats_.initialDynamicEntries.load(std::memory_order_relaxed));
    logMetric(
        "Initial Dynamic Tree Edges",
        hybridStats_.initialDynamicTreeEdges.load(std::memory_order_relaxed));
    logMetric(
        "Initial Dynamic Non Tree Edges",
        hybridStats_.initialDynamicNonTreeEdges.load(
            std::memory_order_relaxed));
    logMetric(
        "Block Task Calls",
        hybridStats_.blockTaskCalls.load(std::memory_order_relaxed));
    logMetric(
        "Seed Block Task Calls",
        hybridStats_.seedBlockTaskCalls.load(
            std::memory_order_relaxed));
    logSeconds(
        "Seed Block Task Time",
        static_cast<double>(
            hybridStats_.seedBlockNanoseconds.load(
                std::memory_order_relaxed)) / 1e9);
    logMetric(
        "Ordinary Block Task Calls",
        hybridStats_.ordinaryBlockTaskCalls.load(
            std::memory_order_relaxed));
    logSeconds(
        "Ordinary Block Task Time",
        static_cast<double>(
            hybridStats_.ordinaryBlockNanoseconds.load(
                std::memory_order_relaxed)) / 1e9);

    logMetric(
        "Component Query Calls",
        hybridStats_.componentQueryCalls.load(std::memory_order_relaxed));
    logSeconds("Component Query Time", componentQuerySeconds);
    logSeconds(
        "Component Query CPU",
        static_cast<double>(
            hybridStats_.componentQueryCpuNanoseconds.load(
                std::memory_order_relaxed)) / 1e9);
    logMetric(
        "Dyn Decrement Calls",
        hybridStats_.dynDecrementCalls.load(std::memory_order_relaxed));
    logMetric(
        "Dyn Increment Calls",
        hybridStats_.dynIncrementCalls.load(std::memory_order_relaxed));
    logMetric(
        "Dyn Query Calls",
        hybridStats_.dynQueryCalls.load(std::memory_order_relaxed));
    logMetric(
        "ETT Calls",
        hybridStats_.dynQueryCalls.load(std::memory_order_relaxed));
    logSeconds("Dyn Time", dynSeconds);
    logMetric(
        "BFS Calls",
        hybridStats_.bfsCalls.load(std::memory_order_relaxed));
    logSeconds("BFS Time", bfsSeconds);
    logSeconds("BFS CPU", bfsCpuSeconds);
    logSeconds("Dyn CPU", dynCpuSeconds);
    logSeconds("BFS+Dyn CPU", bfsCpuSeconds + dynCpuSeconds);
    logMetric(
        "ETT Build Calls",
        hybridStats_.ettBuildCalls.load(std::memory_order_relaxed));
    logSeconds(
        "ETT Build Time",
        static_cast<double>(hybridStats_.ettBuildNanosecondsNew.load(
            std::memory_order_relaxed)) / 1e9);
    logMetric(
        "V Before Sum",
        hybridStats_.activeVertexSum.load(std::memory_order_relaxed));
    logMetric(
        "E Before Sum",
        hybridStats_.activeEdgeSum.load(std::memory_order_relaxed));
    logMetric(
        "ET Before Sum",
        hybridStats_.activeTreeSum.load(std::memory_order_relaxed));
    logMetric(
        "EN Before Sum",
        hybridStats_.activeNonTreeSum.load(std::memory_order_relaxed));
    logMetric(
        "Vd Sum",
        hybridStats_.deletedVertexSum.load(std::memory_order_relaxed));
    logMetric(
        "Ed Sum",
        hybridStats_.deletedEdgeSum.load(std::memory_order_relaxed));
    logMetric(
        "ETd Sum",
        hybridStats_.deletedTreeSum.load(std::memory_order_relaxed));
    logMetric(
        "ENd Sum",
        hybridStats_.deletedNonTreeSum.load(std::memory_order_relaxed));
    logMetric(
        "Er Sum",
        hybridStats_.replacementScanSum.load(std::memory_order_relaxed));
    logMetric(
        "Tree Edge Cuts",
        hybridStats_.treeCutSum.load(std::memory_order_relaxed));
    logMetric(
        "Tree Edge Links",
        hybridStats_.treeLinkSum.load(std::memory_order_relaxed));
    logger.logLine("Hybrid Strategy: runtime-bipartite-dyn-bfs");
    logMetric(
        "Max BFS Stop Ratio",
        thresholdRatio);
    logMetric(
        "Outer Parallel Launches",
        hybridStats_.outerParallelLaunches.load(std::memory_order_relaxed));
    logMetric(
        "Inner Parallel Launches",
        hybridStats_.innerParallelLaunches.load(std::memory_order_relaxed));
    logMetric(
        "ETT Releases",
        hybridStats_.ettReleases.load(std::memory_order_relaxed));
    logMetric(
        "Adaptive Comparisons",
        hybridStats_.adaptiveComparisons.load(std::memory_order_relaxed));
    logMetric(
        "BFS Strategy Selections",
        hybridStats_.bfsStrategySelections.load(std::memory_order_relaxed));
    logMetric(
        "Dyn Strategy Selections",
        hybridStats_.dynStrategySelections.load(std::memory_order_relaxed));
    logSeconds(
        "ETT Release Time",
        static_cast<double>(hybridStats_.ettReleaseNanoseconds.load(
            std::memory_order_relaxed)) / 1e9);
}
