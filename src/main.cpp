#include "../include/main.h"
#include "../include/HybridDXD.h"
#include "../include/LegacyHybridDXD.h"

#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <new>
#include <sys/resource.h>
#include <thread>

namespace {
#ifdef __APPLE__
// Darwin can reject RLIMIT_AS even for small values. Explicit opt-in only.
class RssMonitor {
    std::atomic<bool> stop{false};
    std::thread worker;
public:
    void start(int mib) {
        std::cout << "macOS sampled RSS limit (MiB): " << mib << std::endl;
        worker = std::thread([this, mib] {
            while (!stop.load()) {
                rusage usage{};
                if (getrusage(RUSAGE_SELF, &usage) == 0 &&
                    usage.ru_maxrss > static_cast<long long>(mib) * 1048576) {
                    std::cerr << "Status: memory_limit" << std::endl;
                    std::_Exit(3);
                }
                std::this_thread::sleep_for(std::chrono::milliseconds(10));
            }
        });
    }
    ~RssMonitor() { stop.store(true); if (worker.joinable()) worker.join(); }
};
#endif
// Leave room for unwinding the search and writing statistics after a failed new.
std::atomic<void*> reportingReserve{nullptr};

void setProcessMemoryLimit(int limitMiB) {
    rlimit limit{};
    if (getrlimit(RLIMIT_AS, &limit) != 0) {
        throw std::runtime_error("Cannot read process address-space limit");
    }
    const rlim_t requested = static_cast<rlim_t>(limitMiB) * 1024 * 1024;
    limit.rlim_cur = std::min(limit.rlim_cur, requested);
    if (setrlimit(RLIMIT_AS, &limit) != 0) {
        throw std::runtime_error("Cannot set process address-space limit");
    }
    std::cout << "Memory limit (MiB): " << limit.rlim_cur / (1024 * 1024) << std::endl;
    reportingReserve = std::malloc(2 * 1024 * 1024);
    if (!reportingReserve.load()) throw std::bad_alloc();
    std::set_new_handler([] {
        std::free(reportingReserve.exchange(nullptr));
        throw std::bad_alloc();
    });
}

void reportMemory(bool exceeded) {
    std::free(reportingReserve.exchange(nullptr));
    if (exceeded) std::cout << "Status: memory_limit" << std::endl;
#ifdef __linux__
    // ru_maxrss may include the Python launcher's RSS before exec.
    if (FILE* status = std::fopen("/proc/self/status", "r")) {
        char line[256];
        long peakKiB = 0;
        while (std::fgets(line, sizeof(line), status)) {
            if (std::sscanf(line, "VmHWM: %ld", &peakKiB) == 1) break;
        }
        std::fclose(status);
        if (peakKiB > 0) {
            std::cout << "Peak RSS (KiB): " << peakKiB << std::endl;
            return;
        }
    }
#endif
    rusage usage{};
    if (getrusage(RUSAGE_SELF, &usage) == 0) {
#ifdef __APPLE__
        usage.ru_maxrss /= 1024;
#endif
        std::cout << "Peak RSS (KiB): " << usage.ru_maxrss << std::endl;
    }
}
}  // namespace

static Logger logger("");  // 全局日志
// const string muti_thread_dxd_log_file = "../muti_thread_dxd_log.csv";
static const int DEFAULT_THREADS = 8;  // 线程数

static std::string defaultHybridDecisionLogPath(
    const std::string& instance) {
    std::string safeInstance = instance;
    std::replace_if(
        safeInstance.begin(), safeInstance.end(),
        [](unsigned char ch) {
            return !std::isalnum(ch) && ch != '-' && ch != '_';
        },
        '_');
    const long long stamp =
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
            .count();
    const fs::path directory =
        fs::path(ALGORITHM_DXD_SOURCE_DIR) / "logs";
    fs::create_directories(directory);
    return (
        directory /
        ("hybrid_" + safeInstance + "_" +
         std::to_string(stamp) + ".log"))
        .string();
}

static DecomMode toMDLXMode(const std::string& s) {
    if (s == "d") return DecomMode::Dynamic;
    if (s == "s") return DecomMode::Static;
    throw std::invalid_argument("unknown mdlx-mode: '" + s +
        "'. Valid: d | s");
}

static AlgorithmMode toAlgorithmMode(const std::string& algorithm,
                                     const std::string& mdlx_mode) {
    if (algorithm == "dlx") return AlgorithmMode::DLX;
    if (algorithm == "dxz") return AlgorithmMode::DXZ;
    if (algorithm == "dxd") return AlgorithmMode::DXD;
    if (algorithm == "ddxd") return AlgorithmMode::DYNDXD;
    if (algorithm == "hybrid") {
        return AlgorithmMode::HYBRID_DXD;
    }
    if (algorithm == "mdlx") {
        return toMDLXMode(mdlx_mode) == DecomMode::Dynamic
                   ? AlgorithmMode::MDLX_DYNAMIC
                   : AlgorithmMode::MDLX_STATIC;
    }
    throw std::invalid_argument("unknown algorithm: " + algorithm);
}

// ./main -a ddxd -i ../data/exact_cover_benchmark/instance1.txt -t 4 --debug
int main(int argc, char *argv[]){

    ArgParser args;
    if (!args.parse(argc, argv)) return 1;

    const std::string filename  = fs::path(args.input).stem().string();
    const AlgorithmMode algorithmMode =
        toAlgorithmMode(args.alg, args.dep_mode);
    const bool limitMemory = algorithmMode == AlgorithmMode::DXZ ||
                             (args.compact_blocks && algorithmMode == AlgorithmMode::HYBRID_DXD) ||
                             algorithmMode == AlgorithmMode::DXD;

    try
    {
#ifdef __APPLE__
        RssMonitor monitor;
        if (std::getenv("DXD_MAC_RSS_MONITOR")) monitor.start(args.memory_limit_mib);
        else
#endif
        if (limitMemory) setProcessMemoryLimit(args.memory_limit_mib);
        switch (algorithmMode) {
            case AlgorithmMode::DLX:
                {
                    logger.logLine("Starting DLX: " + filename);
                    DanceZDD danceZDD(args.input, logger);
                    danceZDD.startDLX();
                    logger.logLine("DLX finished: " + filename);
                    break;
                }
            case AlgorithmMode::DXZ:
                {
                    logger.logLine("Starting DXZ: " + filename);
                    DanceDNNF danceDNNF(
                        args.input, logger, AlgorithmMode::DXZ,
                        args.threads > 0 ? args.threads : 1,
                        args.debug);
                    if (args.enable_cc_stats) {
                        danceDNNF.enableCCStatistics();
                    }
                    danceDNNF.setTimeLimit(args.time_limit);
                    danceDNNF.runDXZ();
                    if (!danceDNNF.timeout && !danceDNNF.memoryLimitReached) std::cout << "Exact Solutions: " << danceDNNF.solutionCount << std::endl;
                    reportMemory(danceDNNF.memoryLimitReached);
                    if (danceDNNF.memoryLimitReached) return 3;
                    logger.logLine("DXZ finished: " + filename);
                    break;
                }
            case AlgorithmMode::DXD:
                {
                    int threads = args.threads > 0 ? args.threads : 1;
                    logger.logLine("Instance: " + filename);
                    logger.logLine("Starting DXD: " + filename);
                    DanceDNNF danceDNNF(
                        args.input, logger, AlgorithmMode::DXD, threads,
                        args.debug);
                    if (args.enable_cc_stats) danceDNNF.enableCCStatistics();
                    if (args.enable_cc_time) danceDNNF.enableCCTiming();
                    danceDNNF.setThresholdRatio(args.threshold_ratio);
                    danceDNNF.setSkipDNNFSize(args.skip_dnnf_size);
                    danceDNNF.setTimeLimit(args.time_limit);
                    if (!args.compact_blocks || !danceDNNF.runCompactBlocks()) danceDNNF.startDXD();
                    if (args.compact_blocks && !danceDNNF.timeout && !danceDNNF.memoryLimitReached) {
                        std::cout << "Exact Solutions: " << danceDNNF.solutionCount << std::endl;
                    }
                    reportMemory(danceDNNF.memoryLimitReached);
                    if (danceDNNF.memoryLimitReached) return 3;
                    logger.logLine("DXD finished: " + filename);
                    break;
                }
            case AlgorithmMode::DYNDXD:
                {
                    logger.logLine("Instance: " + filename);
                    logger.logLine("Starting DynDXD: " + filename);
                    if (!args.dyndxd_projected && args.quick_stats_updates == 0) {
                        logger.logLine("DynDXD Engine: incidence ETT");
                        HybridDXD solver(args.input, logger, args.threads, args.debug);
                        solver.setIncidenceDynOnly();
                        if (args.enable_cc_time) solver.enableCCTiming();
                        if (args.enable_cc_stats) solver.enableCCStatistics();
                        solver.setThresholdRatio(args.threshold_ratio);
                        solver.setSkipDNNFSize(args.skip_dnnf_size);
                        solver.setTimeLimit(args.time_limit);
                        solver.startHybridDXD();
                        break;
                    }
                    DanceDNNF danceDNNF(
                        args.input, logger, AlgorithmMode::DYNDXD,
                        args.threads, args.debug);
                    if (args.quick_stats_updates > 0) {
                        danceDNNF.enableQuickStatistics(args.quick_stats_updates);
                    } else if (args.enable_cc_stats) {
                        danceDNNF.enableCCStatistics();
                    }
                    if (args.enable_cc_time) danceDNNF.enableCCTiming();
                    danceDNNF.setCCETTMaxCalls(args.cc_ett_max_calls);
                    danceDNNF.setCCBFSMaxCalls(args.cc_bfs_max_calls);
                    danceDNNF.setBFSAreaThreshold(args.bfs_area_threshold);
                    danceDNNF.setThresholdRatio(args.threshold_ratio);
                    danceDNNF.setPureDynDXD(args.pure_dyndxd);
                    danceDNNF.setSkipDNNFSize(args.skip_dnnf_size);
                    danceDNNF.setTimeLimit(args.time_limit);
                    danceDNNF.startMultiThreadDXD();
                    if (args.quick_stats_updates > 0) {
                        logger.logLine("DynDXD quick statistics finished: " + filename);
                    } else {
                        logger.logLine("DynDXD finished: " + filename);
                    }
                    break;
                }
            case AlgorithmMode::HYBRID_DXD:
                {
                    logger.logLine("Instance: " + filename);
                    logger.logLine(
                        "Starting HybridDXD: " + filename);
                    if (args.hybrid_engine == "legacy") {
                        logger.logLine(
                            "Hybrid Engine: legacy min-ETT/max-BFS");
                        LegacyHybridDXD hybrid(
                            args.input, logger, args.threads, args.debug);
                        if (args.enable_cc_stats) {
                            hybrid.enableCCStatistics();
                        }
                        hybrid.setEttAreaDivisor(
                            args.hybrid_ett_area_divisor);
                        hybrid.setDecisionLog(
                            args.hybrid_decision_log);
                        hybrid.setSkipDNNFSize(args.skip_dnnf_size);
                        hybrid.setTimeLimit(args.time_limit);
                        hybrid.startHybridDXD();
                        logger.logLine(
                            "HybridDXD finished: " + filename);
                        break;
                    }
                    logger.logLine("Hybrid Engine: runtime");
                    std::string decisionLogPath =
                        args.hybrid_decision_log;
                    if (decisionLogPath.empty() && args.debug) {
                        decisionLogPath =
                            defaultHybridDecisionLogPath(filename);
                    }
                    HybridDXD hybrid(
                        args.input, logger, args.threads, args.debug);
                    if (args.enable_cc_stats) {
                        hybrid.enableCCStatistics();
                    }
                    hybrid.setThresholdRatio(args.threshold_ratio);
                    hybrid.setEttStopRatio(args.hybrid_stop_ratio);
                    hybrid.setEttAlwaysOn(args.hybrid_ett_always);
                    hybrid.setAdaptiveDecomposition(
                        args.hybrid_adaptive);
                    if (args.hybrid_runtime_policy) {
                        hybrid.setRuntimePolicy(true);
                    }
                    hybrid.setMaxSeedBlock(args.hybrid_max_seed);
                    hybrid.setDecisionLog(decisionLogPath);
                    hybrid.setTreeOperationProbability(
                        args.hybrid_tree_op_ratio);
                    hybrid.setSkipDNNFSize(args.skip_dnnf_size);
                    hybrid.setTimeLimit(args.time_limit);
                    if (!args.compact_blocks || !hybrid.runCompactBlocks()) hybrid.startHybridDXD();
                    if (args.compact_blocks && !hybrid.timeout) {
                        std::cout << "Exact Solutions: " << hybrid.solutionCount << std::endl;
                    }
                    logger.logLine(
                        "HybridDXD finished: " + filename);
                    break;
                }
            case AlgorithmMode::MDLX_DYNAMIC:
            case AlgorithmMode::MDLX_STATIC:
                {
                    DecomMode mode = toMDLXMode(args.dep_mode);

                    logger.logLine("Starting MDLX [mode=" + args.dep_mode + "]: " + filename);
                    DanceDNNF danceDNNF(
                        args.input, logger, algorithmMode, args.threads,
                        args.debug);
                    danceDNNF.setSkipDNNFSize(args.skip_dnnf_size);
                    danceDNNF.start_MDLX(mode);
                    logger.logLine("MDLX finished: " + filename);

                    break;
                }
            default:
                std::cout << "Unknowed algorithm type" << std::endl;
                return 1;
        }
    }
    catch (const std::bad_alloc& e) {
        if (limitMemory) {
            reportMemory(true);
            return 3;
        }
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }
    catch (const std::exception& e) {
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }

    return 0;
}
