cmake_minimum_required(VERSION 3.16)

project(AlgorithmDXD VERSION 1.0)

if(NOT CMAKE_CONFIGURATION_TYPES AND NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Build configuration" FORCE)
endif()


# 设置 C++ 标准版本
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# ─────────────────────────────────────────────
# macOS / Homebrew 友好：自动补全 GMP / libomp / TBB 搜索路径
# ─────────────────────────────────────────────
if(APPLE)
    # 检测 Homebrew 安装根目录（Apple Silicon: /opt/homebrew，Intel: /usr/local）
    if(EXISTS "/opt/homebrew")
        set(HOMEBREW_PREFIX "/opt/homebrew" CACHE PATH "Homebrew prefix")
    elseif(EXISTS "/usr/local")
        set(HOMEBREW_PREFIX "/usr/local" CACHE PATH "Homebrew prefix")
    endif()

    if(DEFINED HOMEBREW_PREFIX)
        list(APPEND CMAKE_PREFIX_PATH
            "${HOMEBREW_PREFIX}"
            "${HOMEBREW_PREFIX}/opt/libomp"
            "${HOMEBREW_PREFIX}/opt/tbb"
            "${HOMEBREW_PREFIX}/opt/gmp"
        )
        include_directories(SYSTEM "${HOMEBREW_PREFIX}/include")
        link_directories("${HOMEBREW_PREFIX}/lib")

        # AppleClang 不会默认启用 OpenMP；这里通过 libomp 手工接入
        if(CMAKE_CXX_COMPILER_ID STREQUAL "AppleClang" OR CMAKE_CXX_COMPILER_ID STREQUAL "Clang")
            set(OpenMP_CXX_FLAGS "-Xpreprocessor -fopenmp -I${HOMEBREW_PREFIX}/opt/libomp/include"
                CACHE STRING "" FORCE)
            set(OpenMP_CXX_LIB_NAMES "omp" CACHE STRING "" FORCE)
            set(OpenMP_omp_LIBRARY "${HOMEBREW_PREFIX}/opt/libomp/lib/libomp.dylib"
                CACHE FILEPATH "" FORCE)
        endif()
    endif()
endif()

# Add include directories
include_directories(${PROJECT_SOURCE_DIR}/include)

# Common sources
set(COMMON_SOURCES
    src/DancingMatrix.cpp
    src/DXZSolver.cpp
    src/DXDSolver.cpp
    src/CompactBlocks.cpp
    src/HybridDXD.cpp
    src/LegacyHybridDXD.cpp
    # DynamicGraph.cpp 通过 #include 在 DancingMatrix.cpp 中引入，故不再单独参与编译
    # src/TreapETT.cpp
    src/DXDTime.cpp
    src/SplayTree.cpp
)

# Add executable target
# Main target
add_executable(main src/main.cpp ${COMMON_SOURCES})

# Keep the conventional build/main output and mirror it next to the experiment
# scripts.  This prevents an old build/main from being mistaken for a fresh
# binary while still letting bin/*.py use bin/main.
target_compile_definitions(main PRIVATE
    ALGORITHM_DXD_SOURCE_DIR="${PROJECT_SOURCE_DIR}"
)
set(ALGORITHM_DXD_BIN_DIR "${PROJECT_SOURCE_DIR}/bin"
    CACHE PATH "Directory where scripts expect the main executable")
add_custom_command(TARGET main POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E make_directory "${ALGORITHM_DXD_BIN_DIR}"
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
            "$<TARGET_FILE:main>" "${ALGORITHM_DXD_BIN_DIR}/main"
    COMMENT "Mirroring main to ${ALGORITHM_DXD_BIN_DIR}/main"
)

# ==========================================
# 1. 配置 GMP 高精度库链接 (处理超大模型计数)
# ==========================================
# 查找系统的 gmp 和 gmpxx 动态/静态库
find_library(GMP_LIB NAMES gmp REQUIRED)
find_library(GMPXX_LIB NAMES gmpxx REQUIRED)

if(GMP_LIB AND GMPXX_LIB)
    message(STATUS "Found GMP: ${GMP_LIB}")
    message(STATUS "Found GMPXX: ${GMPXX_LIB}")
    # 必须先链接 gmpxx (C++封装)，再链接 gmp (C底层库)
    target_link_libraries(main PUBLIC ${GMPXX_LIB} ${GMP_LIB})
endif()

# ==========================================
# 2. 配置 OpenMP (支持并行计算)
# ==========================================
find_package(OpenMP REQUIRED)
if(OpenMP_CXX_FOUND)
    target_link_libraries(main PUBLIC OpenMP::OpenMP_CXX)
endif()

# ==========================================
# 2.5 配置 TBB (支持任务并行)
# ==========================================
find_package(TBB QUIET)
if(TBB_FOUND)
    message(STATUS "Found TBB: ${TBB_VERSION}")
    target_link_libraries(main PUBLIC TBB::tbb)
else()
    message(STATUS "TBB not found; continuing because current targets do not require TBB")
endif()

# ==========================================
# 3. 配置 AddressSanitizer (仅 Debug 模式)
# ==========================================
# AddressSanitizer only in Debug mode
if(CMAKE_BUILD_TYPE STREQUAL "Debug")
    message(STATUS "Building with AddressSanitizer (Debug mode)")
    target_compile_options(main PRIVATE -fsanitize=address -fno-omit-frame-pointer -g)
    # macOS clang 不支持 static-libasan
    if(APPLE)
        target_link_options(main PRIVATE -fsanitize=address)
    else()
        target_link_options(main PRIVATE -fsanitize=address -static-libasan)
    endif()
endif()

# ==========================================
# 4. P1 修复回归测试
# ==========================================
add_executable(
    test_improved_bfs
    test/test_improved_bfs.cpp
    test/improved_bfs.cpp
)
enable_testing()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    find_package(Threads REQUIRED)
    add_executable(test_hybrid_node_pool test/test_hybrid_node_pool.cpp)
    target_link_libraries(test_hybrid_node_pool PRIVATE Threads::Threads)
    add_test(NAME hybrid_node_pool COMMAND test_hybrid_node_pool)
endif()

add_test(
    NAME improved_bfs_unit
    COMMAND test_improved_bfs
)

find_package(Python3 COMPONENTS Interpreter QUIET)
if(Python3_Interpreter_FOUND)
    add_executable(test_compact test/compact_check.cpp ${COMMON_SOURCES})
    target_link_libraries(test_compact PRIVATE ${GMPXX_LIB} ${GMP_LIB} OpenMP::OpenMP_CXX)
    target_compile_definitions(test_compact PRIVATE ALGORITHM_DXD_SOURCE_DIR="${PROJECT_SOURCE_DIR}")
    add_test(NAME compact_blocks COMMAND ${Python3_EXECUTABLE}
             ${PROJECT_SOURCE_DIR}/test/compact_check.py $<TARGET_FILE:main> $<TARGET_FILE:test_compact>)
    add_test(
        NAME hybrid_residual_memo
        COMMAND ${Python3_EXECUTABLE}
                ${PROJECT_SOURCE_DIR}/test/test_hybrid_residual.py $<TARGET_FILE:main>
    )
    add_test(
        NAME hybrid_runtime_small
        COMMAND ${Python3_EXECUTABLE}
                ${PROJECT_SOURCE_DIR}/test/test_hybrid_runtime.py
    )
endif()

add_executable(
    test_ett_invariants
    test/test_ett_invariants.cpp
    ${COMMON_SOURCES}
)
target_compile_definitions(test_ett_invariants PRIVATE
    ALGORITHM_DXD_SOURCE_DIR="${PROJECT_SOURCE_DIR}"
)
target_link_libraries(
    test_ett_invariants PUBLIC ${GMPXX_LIB} ${GMP_LIB}
)
if(OpenMP_CXX_FOUND)
    target_link_libraries(
        test_ett_invariants PUBLIC OpenMP::OpenMP_CXX
    )
endif()
if(TBB_FOUND)
    target_link_libraries(test_ett_invariants PUBLIC TBB::tbb)
endif()
add_test(NAME ett_deep_clone COMMAND test_ett_invariants --deep-clone)
add_test(
    NAME ett_invariants
    COMMAND test_ett_invariants
            ${PROJECT_SOURCE_DIR}/test/parallel_components.ec
)

# add_executable(test_p1_fixes test/test_p1_fixes.cpp ${COMMON_SOURCES})
# if(GMP_LIB AND GMPXX_LIB)
#     target_link_libraries(test_p1_fixes PUBLIC ${GMPXX_LIB} ${GMP_LIB})
# endif()
# if(OpenMP_CXX_FOUND)
#     target_link_libraries(test_p1_fixes PUBLIC OpenMP::OpenMP_CXX)
# endif()
# if(TBB_FOUND)
#     target_link_libraries(test_p1_fixes PUBLIC TBB::tbb)
# endif()

# enable_testing()
# add_test(NAME p1_fixes COMMAND test_p1_fixes)

# mkdir build && cd build
# cmake .. -DCMAKE_BUILD_TYPE=Release
# make -j
