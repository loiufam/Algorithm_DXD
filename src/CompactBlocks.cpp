#include "DXD.h"
#include <algorithm>
#include <array>
#include <exception>
#include <numeric>
#include <omp.h>

// One-word specialization of the existing independent-component search.
// The same local column numbering, row IDs, memo keys and DNNF construction
// are used by all three policies. Each block owns its cache for both T1/T8.
namespace {
using Mask = uint64_t;
using NodePtr = std::shared_ptr<DNNFNode>;
struct Result {
    mpz_class count{0};
    NodePtr node;
    uint32_t gate = 0;
};
struct Part {
    vector<int> cols, rows;
    Result result;
    DanceDNNF::BlockCircuit circuit;
    size_t nodes = 0, probes = 0, maxBlocks = 1;
    exception_ptr error;
    bool forced = false;
};
enum class Policy { Always, Threshold, Hybrid };
struct Row { Mask bits; int id; };
int indexOf(Mask bits) { return __builtin_ctzll(bits); }
int width(Mask bits) { return __builtin_popcountll(bits); }

template<bool indexed>
class CompactSearch {
    DanceDNNF& owner;
    Part& part;
    const atomic<bool>& impossible;
    const Policy policy;
    const uint64_t cutoff;
    const NodePtr yes, no;
    vector<Row> rows;
    vector<vector<Row>> byColumn;
    // Hybrid maintains a per-depth live-row list. Reuse buffers across
    // siblings, never across workers. A strict submask has smaller width.
    array<vector<Row>, 65> liveRows;
    unordered_map<Mask, Result> memo;
    size_t nextId = 0, endId = 0;
    size_t allocateId() {
        if (nextId == endId) {
            nextId = DNNFNode::id_counter.fetch_add(1024, memory_order_relaxed);
            endId = nextId + 1024;
        }
        ++part.nodes;
        return nextId++;
    }

    // Incidence BFS on live rows. The row count is needed only when
    // the area bound alone cannot settle the threshold decision.
    bool probe(Mask live) const {
        if (policy == Policy::Always) return true;
        const auto n = width(live);
        if (uint64_t(n) * rows.size() < cutoff) return false;
        if (!cutoff) return true;
        uint64_t area = 0;
        for (auto row : rows) {
            if ((row.bits & live) == row.bits) area += n;
            if (area >= cutoff) return true;
        }
        return false;
    }
    Mask component(Mask live) const {
        Mask seen = live & -live;
        Mask work = seen;
        while (work && seen != live) {
            int c = indexOf(work);
            work &= work - 1;
            for (auto row : byColumn[c]) {
                if ((row.bits & live) != row.bits) continue;
                work |= row.bits & ~seen;
                seen |= row.bits;
            }
        }
        return seen;
    }
    const Result& solve(Mask live, const vector<Row>& parent, bool connected = false,
                        bool stopped = false) {
        auto [where, inserted] = memo.try_emplace(live);
        Result& out = where->second; // references survive unordered_map rehash
        if (!inserted) return out;
        if ((memo.size() & 127) == 0 || rows.size() > 4096) {
            if (impossible.load(memory_order_relaxed)) return out;
            if (owner.timer.timeBoundBroken()) throw runtime_error("Time bound broken");
        }
        if constexpr (!indexed) out.node = no;
        const int n = width(live);
        int best = -1;
        const vector<Row>* active = &rows;
        if constexpr (indexed) {
            auto& current = liveRows[n];
            current.clear();
            array<unsigned, 64> sizes{};
            for (auto row : parent) {
                if ((row.bits & live) != row.bits) continue;
                current.push_back(row);
                for (Mask b = row.bits; b; b &= b - 1) ++sizes[indexOf(b)];
            }
            active = &current;
            best = indexOf(live);
            for (Mask b = live; b; b &= b - 1) {
                int c = indexOf(b);
                if (sizes[c] < sizes[best]) best = c;
            }
            if (sizes[best] == 0) return out;
        }
        // A child can only shrink. Once below the area threshold its
        // descendants never need to count live rows for a probe again.
        if constexpr (indexed) {
            stopped = n <= 24 || active->size() * n < cutoff;
        } else if (!stopped && policy == Policy::Threshold) {
            stopped = connected ? rows.size() * n < cutoff : !probe(live);
        }
        const bool check = !connected && !stopped;
        if (check) {
            ++part.probes;
            Mask rest = live;
            Mask first = component(rest);
            if (first != live) {
                vector<conditional_t<indexed, uint32_t, NodePtr>> children;
                mpz_class count = 1;
                do {
                    const auto& child = solve(first, *active, true);
                    if (!child.count) return out;
                    count *= child.count;
                    if constexpr (indexed) children.push_back(child.gate);
                    else children.push_back(child.node);
                    rest ^= first;
                    if (rest) first = component(rest);
                } while (rest);
                part.maxBlocks = max(part.maxBlocks, children.size());
                if constexpr (indexed) {
                    auto& edges = part.circuit.children;
                    if (edges.size() + children.size() > UINT32_MAX) throw bad_alloc();
                    out.gate = part.circuit.append(-3, edges.size(), children.size());
                    edges.insert(edges.end(), children.begin(), children.end());
                } else {
                    out.node = make_shared<DNNFNode>(allocateId(), NodeType::Decomposed, -3);
                    out.node->children = std::move(children);
                }
                out.count = std::move(count);
                return out;
            }
        }
        // Minimum live column, with ties broken by original column order.
        size_t minimum = rows.size() + 1;
        for (Mask cols = best < 0 ? live : 0; cols; cols &= cols - 1) {
            const int c = indexOf(cols);
            size_t degree = 0;
            for (auto row : byColumn[c]) {
                if ((row.bits & live) == row.bits && ++degree >= minimum) break;
            }
            if (degree == 0) return out;
            if (degree < minimum) { minimum = degree; best = c; }
        }
        const Mask chosen = Mask{1} << best;
        const bool scanLive = indexed && (byColumn.empty() || active->size() < byColumn[best].size());
        for (auto row : scanLive ? *active : byColumn[best]) {
            if (scanLive ? !(row.bits & chosen) : (row.bits & live) != row.bits) continue;
            const auto& child = solve(live ^ row.bits, *active, false, stopped);
            if (!child.count) continue;
            out.count += child.count;
            if constexpr (indexed) {
                out.gate = part.circuit.append(row.id, out.gate, child.gate);
            } else {
                out.node = make_shared<DNNFNode>(allocateId(), NodeType::Decision,
                                                 out.node, child.node);
                out.node->label = row.id;
            }
        }
        return out;
    }

public:
    CompactSearch(DanceDNNF& solver, Part& block, Policy mode, uint64_t threshold,
                  NodePtr t, NodePtr f, const atomic<bool>& cancel)
        : owner(solver), part(block), impossible(cancel), policy(mode), cutoff(threshold),
          yes(std::move(t)), no(std::move(f)) {
        if (!indexed || (block.cols.size() > 24 &&
                         block.cols.size() * block.rows.size() >= threshold))
            byColumn.resize(block.cols.size());
    }
    void run(const vector<Mask>& masks) {
        rows.reserve(part.rows.size());
        if constexpr (indexed) part.circuit.gates.reserve(part.rows.size());
        // With identity-hashed masks, a power-of-two bucket count in libc++
        // clusters states sharing their low columns. Request an odd count.
        memo.reserve(min<size_t>(part.rows.size(), 4096) | size_t{1});
        sort(part.rows.begin(), part.rows.end());
        for (int id : part.rows) {
            if (impossible.load(memory_order_relaxed)) return;
            const Mask mask = masks[id];
            rows.push_back({mask, id});
            if (byColumn.empty()) continue;
            for (Mask b = mask; b; b &= b - 1)
                byColumn[indexOf(b)].push_back({mask, id});
        }
        const auto n = part.cols.size();
        memo.emplace(0, Result{1, yes, 1});
        part.result = solve(n == 64 ? ~Mask{0} : (Mask{1} << n) - 1, rows, true);
        if constexpr (indexed) {
            part.circuit.root = part.result.gate;
            part.nodes = part.circuit.gates.size();
        }
    }
};
} // namespace

bool DanceDNNF::runCompactBlocks() {
    fixedInitialArea = true;
    compactFactors.clear();
    rootDNNF.reset();
    const Policy mode = isHybridDXD() ? Policy::Hybrid :
        (dxdBfsPolicy == DXDBfsPolicy::Always ? Policy::Always : Policy::Threshold);
    if (mode != Policy::Always && dxdBfsThresholdRatio != static_cast<long double>(0.025))
        throw invalid_argument("This release requires --threshold-ratio 0.025");
    const uint64_t cutoff = uint64_t(ROWS) * COLS / 40;
    // Create the team before timing, like the runtime Hybrid pool. All matrix
    // traversal, block packing, cache setup and DNNF assembly are timed.
    int team = 1;
    #pragma omp parallel num_threads(max_threads) if(max_threads > 1)
    {
        #pragma omp single
        team = omp_get_num_threads();
    }
    timer.reset();
    timer.markStartTime();
    const auto start = chrono::steady_clock::now();
    vector<Part> parts;
    vector<Mask> masks(ROWS);
    vector<unsigned char> seenRow(ROWS), seenCol(COLS + 1);
    // Traverse the column lists sequentially. On large matrices reconstruct
    // the row spans once instead of pointer-chasing millions of set nodes.
    vector<const vector<int>*> columns(COLS + 1);
    vector<int> offsets, flat;
    const bool useSpans = ONE_COUNT > 8192;
    if (useSpans) offsets.resize(ROWS + 1);
    for (const auto& entry : col_to_rows) {
        columns[entry.first] = &entry.second;
        if (useSpans) for (int r : entry.second) ++offsets[r+1];
    }
    if (useSpans) {
        partial_sum(offsets.begin(), offsets.end(), offsets.begin());
        flat.resize(offsets.back());
        auto cursor = offsets;
        for (const auto& entry : col_to_rows)
            for (int r : entry.second) flat[cursor[r]++] = entry.first;
    }
    for (int c = 1; c <= COLS; ++c) {
        if (seenCol[c]) continue;
        auto& p = parts.emplace_back();
        p.cols.push_back(c);
        seenCol[c] = 1;
        for (size_t i = 0; i < p.cols.size(); ++i) {
            const auto* list = columns[p.cols[i]];
            if (!list || list->size() <= 1) p.forced = true;
            if (!list) continue;
            for (int r : *list) {
                if (seenRow[r]) continue;
                seenRow[r] = 1;
                p.rows.push_back(r);
                auto visit = [&](int j) {
                    if (seenCol[j]) return;
                    seenCol[j] = 1;
                    p.cols.push_back(j);
                };
                if (useSpans) {
                    for (int k = offsets[r]; k < offsets[r+1]; ++k) visit(flat[k]);
                } else for (int j : row_to_cols.at(r)) visit(j);
            }
        }
        if (p.cols.size() > 64) break;
        sort(p.cols.begin(), p.cols.end());
        for (size_t i = 0; i < p.cols.size(); ++i) {
            if (!columns[p.cols[i]]) continue;
            for (int r : *columns[p.cols[i]]) masks[r] |= Mask{1} << i;
        }
    }
    if (parts.size() < 2 || parts.back().cols.size() > 64) {
        timer.markStopTime();
        logger.logLine("Compact Blocks: fallback");
        return false;
    }
    vector<int> order(parts.size());
    iota(order.begin(), order.end(), 0);
    // A component with a forced column can prove an AND false cheaply.
    // Prefer a small such task before committing to much larger siblings.
    stable_sort(order.begin(), order.end(), [&](int a, int b) {
        if (parts[a].forced != parts[b].forced) return parts[a].forced;
        if (parts[a].forced) return parts[a].rows.size() < parts[b].rows.size();
        return parts[a].cols.size() * parts[a].rows.size() >
               parts[b].cols.size() * parts[b].rows.size();
    });
    atomic<bool> impossible{false};
    auto execute = [&](int i) {
        if (impossible.load(memory_order_relaxed)) return;
        auto& p = parts[order[i]];
        try {
            if (mode == Policy::Hybrid)
                CompactSearch<true>(*this, p, mode, cutoff, T, F, impossible).run(masks);
            else
                CompactSearch<false>(*this, p, mode, cutoff, T, F, impossible).run(masks);
            if (!p.result.count) impossible.store(true, memory_order_relaxed);
        } catch (...) {
            p.error = current_exception();
        }
    };
    const int jobs = static_cast<int>(order.size());
    if (team == 1) {
        for (int i = 0; i < jobs; ++i) execute(i);
    } else {
        #pragma omp parallel for num_threads(team) schedule(dynamic,1)
        for (int i = 0; i < jobs; ++i) execute(i);
    }
    mpz_class total = 1;
    vector<NodePtr> children;
    size_t nodes = 0, probes = 1;
    MAX_B_COUNT.store(parts.size());
    for (auto& p : parts) {
        if (p.error) rethrow_exception(p.error);
        total *= p.result.count;
        if (mode == Policy::Hybrid) compactFactors.push_back(std::move(p.circuit));
        else children.push_back(p.result.node);
        nodes += p.nodes;
        probes += p.probes;
        updateMaxBlockCount(p.maxBlocks);
    }
    createdDNNFNodes.store(total == 0 ? 0 : nodes);
    if (total == 0) compactFactors.clear();
    if (mode == Policy::Hybrid) {
        if (total != 0) ++createdDNNFNodes;
        else rootDNNF = F;
    } else rootDNNF = total == 0 ? F : buildDecomposableNode(children);
    searchTime = chrono::duration<double>(chrono::steady_clock::now() - start).count();
    timer.markStopTime();
    if (timer.timeBoundBroken()) throw runtime_error("Time bound broken");
    solutionCount = total.get_str();
    logger.logLine("Compact Blocks: " + to_string(jobs));
    logger.logLine("Compact Team: " + to_string(team));
    logger.logLine("Compact BFS Calls: " + to_string(probes));
    logger.logLine("Time: " + to_string(searchTime) + " s");
    logger.logLine("Solutions: " + solutionCount);
    logger.logLine("Max Blocks: " + to_string(MAX_B_COUNT.load()));
    if (!skipDNNFSize) logger.logLine("DNNF Size: " + to_string(countDNNFNodes()));
    return true;
}
