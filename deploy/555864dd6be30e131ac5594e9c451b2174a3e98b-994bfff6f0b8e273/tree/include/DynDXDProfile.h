#pragma once

#include <array>
#include <cstdint>
#include <cstddef>
#include <ctime>

enum class DynPhase {
    Build, Delete, Restore, Neighbors, Replacement, EttQuery, Bfs, Count
};

// --enable-cc-time supports one thread. Nested scopes report inclusive CPU time.
struct DynDXDProfile {
    struct Sample {
        uint64_t calls = 0;
        std::clock_t ticks = 0;
    };
    std::array<Sample, static_cast<size_t>(DynPhase::Count)> samples{};
    inline static thread_local DynDXDProfile* active = nullptr;

    const std::clock_t cpuStart;

    explicit DynDXDProfile(bool enabled) : cpuStart(enabled ? std::clock() : 0) {
        if (enabled) active = this;
    }
    ~DynDXDProfile() {
        if (active == this) active = nullptr;
    }

    struct Scope {
        Sample* sample;
        std::clock_t start;
        explicit Scope(DynPhase phase)
            : sample(active ? &active->samples[static_cast<size_t>(phase)] : nullptr),
              start(sample ? std::clock() : 0) {}
        ~Scope() {
            if (sample) {
                sample->ticks += std::clock() - start;
                ++sample->calls;
            }
        }
    };
};
