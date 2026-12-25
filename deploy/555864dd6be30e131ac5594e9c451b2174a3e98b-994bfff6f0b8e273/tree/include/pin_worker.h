/* For solvers with their own worker pool. Call once on entry to each
   worker, including the participating main thread (index 0). */
#pragma once
#include <sched.h>
#include <stdlib.h>

static inline void pin_worker(unsigned index) {
    const char *p = getenv("EXPERIMENT_CPUS");
    if (!p || !*p) abort();
    for (;;) {
        char *end;
        long cpu = strtol(p, &end, 10);
        if (p == end || cpu < 0 || cpu >= 16) abort();
        if (index == 0) {
            cpu_set_t set;
            CPU_ZERO(&set);
            CPU_SET(cpu, &set);
            if (sched_setaffinity(0, sizeof(set), &set)) abort();
            return;
        }
        if (*end != ',') abort();
        --index;
        p = end + 1;
    }
}
