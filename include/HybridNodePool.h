#pragma once

#include <cstdlib>
#include <memory>
#include <utility>
#ifdef __linux__
#include <sys/mman.h>
#endif

namespace hybrid_detail {

// One writer per residual search. The result DAG can outlive that search
// and be released by another thread. Each control block owns its slab via
// the allocator, so the last deallocation releases the mapping.
class NodePool {
#ifdef __linux__
    struct Slab {
        static constexpr std::size_t bytes = 8u << 20;
        void* const base = mmap(nullptr, bytes, PROT_READ | PROT_WRITE,
                                MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        void* next = base;
        std::size_t left = bytes;

        Slab() {
            if (base == MAP_FAILED) throw std::bad_alloc();
#ifdef MADV_HUGEPAGE
            // Best effort only. Ordinary pages work on the same path.
            madvise(base, bytes, MADV_HUGEPAGE);
#endif
        }
        Slab(const Slab&) = delete;
        Slab& operator=(const Slab&) = delete;
        ~Slab() { munmap(base, bytes); }
    };

    template<class T>
    struct Alloc {
        using value_type = T;
        std::shared_ptr<Slab> slab;

        explicit Alloc(const std::shared_ptr<Slab>& s) noexcept : slab(s) {}
        template<class U>
        Alloc(const Alloc<U>& other) noexcept : slab(other.slab) {}

        T* allocate(std::size_t n) {
            if (n > slab->left / sizeof(T)) throw std::bad_alloc();
            const auto bytes = n * sizeof(T);
            void* p = std::align(alignof(T), bytes, slab->next, slab->left);
            if (!p) throw std::bad_alloc();
            slab->next = static_cast<char*>(p) + bytes;
            slab->left -= bytes;
            return static_cast<T*>(p);
        }
        void deallocate(T*, std::size_t) noexcept {}
        template<class U>
        bool operator==(const Alloc<U>& rhs) const noexcept { return slab == rhs.slab; }
        template<class U>
        bool operator!=(const Alloc<U>& rhs) const noexcept { return !(*this == rhs); }
    };

    static bool enabled() {
        const char* value = std::getenv("DXD_HYBRID_NODE_POOL");
        return !value || value[0] != '0';
    }
    bool active_ = enabled();
    std::shared_ptr<Slab> current_;
#endif

public:
    template<class T, class... Args>
    std::shared_ptr<T> make(std::size_t priorNodes, Args&&... args) {
#ifdef __linux__
        // Avoid reserving a slab for small residuals. Leave room for the
        // shared_ptr control block and alignment in addition to the node.
        if (active_ && priorNodes >= 8192) {
            if (!current_ || current_->left < sizeof(T) + 512) {
                try {
                    current_ = std::make_shared<Slab>();
                } catch (const std::bad_alloc&) {
                    // A small allocation may still fit under RLIMIT_AS.
                    active_ = false;
                }
            }
            if (active_) {
                return std::allocate_shared<T>(Alloc<T>(current_),
                                               std::forward<Args>(args)...);
            }
        }
#endif
        return std::make_shared<T>(std::forward<Args>(args)...);
    }
};
} // namespace hybrid_detail
