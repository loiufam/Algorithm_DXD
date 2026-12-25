#ifndef DXZ_H
#define DXZ_H

#include "DancingMatrix.h"
#include "DXDTime.h"
#include <array>

using label_t = uint32_t;

// ZDD相关
struct ZDDNode {
    int label;
    shared_ptr<ZDDNode> lo;
    shared_ptr<ZDDNode> hi;
    bool isTerminal;

    ZDDNode(int label, shared_ptr<ZDDNode> lo, shared_ptr<ZDDNode> hi, bool isTerminal = false)
        : label(label), lo(lo), hi(hi), isTerminal(isTerminal) {}
    
    
    bool operator==(const ZDDNode& other) const {
        return label == other.label && lo == other.lo && hi == other.hi;
    }
    
    // 拷贝构造函数
    ZDDNode(const ZDDNode& other) : label(other.label), isTerminal(other.isTerminal), lo(other.lo), hi(other.hi) {}

};

// ZDD节点结构
struct Simple_ZDDNode {
    int option;  // 选项编号
    int lo, hi;  // low和high分支
};

// IDs 0 and 1 are the false and true terminals. Slots hold only IDs >= 2.
class ZDDNodePool {
public:
    int makeNode(int option, int lo, int hi,
                 double* lookupSeconds = nullptr, double* insertSeconds = nullptr);
    size_t size() const { return nextId_ - 2; }
    const Simple_ZDDNode& operator[](int id) const {
        return chunks_[id / chunkSize][id % chunkSize];
    }

private:
    // Grow the pool in fixed chunks. Rehash one partition at a time so large
    // tables never need two full copies inside the process memory limit.
    static constexpr size_t chunkSize = 1 << 16;
    struct Partition {
        vector<int> slots;
        size_t used = 0;
    };
    vector<unique_ptr<Simple_ZDDNode[]>> chunks_;
    std::array<Partition, 256> partitions_;
    size_t nextId_ = 2;

    static uint64_t hashNode(const Simple_ZDDNode& node);
    size_t findSlot(const vector<int>& slots, const Simple_ZDDNode& node,
                    uint64_t hash) const;
    void grow(Partition& partition);
};

class DanceZDD : DancingMatrix{
    public:
        DanceZDD(int rows, int cols, int** matrix, Logger& l) 
            : DancingMatrix(rows, cols, matrix), logger(l) {

            timer.setTimeBound(1500);
           
            T_ZDD = make_shared<ZDDNode>(-1, nullptr, nullptr, true); // ZDD的T节点
            F_ZDD = make_shared<ZDDNode>(-2, nullptr, nullptr, true); // ZDD的F节点
            zddRoot = 0;
        }

        DanceZDD(const string& file_path, Logger& l) 
        : DancingMatrix(file_path), logger(l) {

            timer.setTimeBound(1500);  
           
            T_ZDD = make_shared<ZDDNode>(-1, nullptr, nullptr, true); // ZDD的T节点
            F_ZDD = make_shared<ZDDNode>(-2, nullptr, nullptr, true); // ZDD的F节点
            zddRoot = 0;
        }
        
        ~DanceZDD() = default;

        shared_ptr<ZDDNode> T_ZDD; // ZDD的T节点
        shared_ptr<ZDDNode> F_ZDD; // ZDD的F节点
        vector<vector<label_t>> sols;
        CStopWatch timer;

        string cur_instance = ""; // 当前处理的实例名
        double searchTime = 0.0;
        string solutionCount;
        bool timeout = false;

        // ZDD 相关方法
        size_t hashFunction(int r, ZDDNode* x, ZDDNode* y);
        shared_ptr<ZDDNode> unique(int r, shared_ptr<ZDDNode> x, shared_ptr<ZDDNode> y);
        shared_ptr<ZDDNode> DXZ();
        int makeZDDNode(int r, int lo, int hi);
        int search();

        Result DLX(std::vector<label_t>& solution);
        void X(uint64_t& count);  // 搜索但不记录解
        
        void startDLX();
        void startDXZ();

        // 枚举所有解（深度优先遍历ZDD）
        void enumerate_solutions(std::shared_ptr<ZDDNode> node, 
                            std::vector<int>& current_solution,
                            std::vector<std::vector<int>>& all_solutions) const {
            if (!node || node->label == -2) {
                return;
            }
            
            if (node->label == -1) {
                all_solutions.push_back(current_solution);
                return;
            }
            
            // 不选择当前行（沿lo边）
            if (node->lo) {
                enumerate_solutions(node->lo, current_solution, all_solutions);
            }
            
            // 选择当前行（沿hi边）
            if (node->hi) {
                current_solution.push_back(node->label);
                enumerate_solutions(node->hi, current_solution, all_solutions);
                current_solution.pop_back();
            }
        }

        // 获取所有解
        std::vector<std::vector<int>> get_all_solutions(std::shared_ptr<ZDDNode> root) const {
            std::vector<std::vector<int>> solutions;
            std::vector<int> current_solution;
            enumerate_solutions(root, current_solution, solutions);
            return solutions;
        }
    
        // 统计ZDD节点数量
        size_t count_zdd_nodes(std::shared_ptr<ZDDNode> node, 
                            std::unordered_set<ZDDNode*>& visited) const {
            if (!node || visited.count(node.get())) {
                return 0;
            }
            
            visited.insert(node.get());
            size_t count = 1;
            
            if (node->lo) {
                count += count_zdd_nodes(node->lo, visited);
            }
            if (node->hi) {
                count += count_zdd_nodes(node->hi, visited);
            }
            
            return count;
        }
    
        size_t get_zdd_size(std::shared_ptr<ZDDNode> root) const {
            std::unordered_set<ZDDNode*> visited;
            return count_zdd_nodes(root, visited);
        }

        // 从ZDD计算解的数量
        Result countSolutions(int node, unordered_map<int, Result >& memo);

    private:
        Logger& logger;


        std::unordered_map<size_t, shared_ptr<ZDDNode>> Z; // ZDD缓存
        std::unordered_map<std::string, shared_ptr<ZDDNode>> Z_; // ZDD缓存（线程安全）

        // 备忘录缓存：活跃列集合 -> ZDD节点
        unordered_map<size_t, shared_ptr<ZDDNode>> memo_cache;
        unordered_map<size_t, int> Cache;

        // ZDD相关
        ZDDNodePool zddNodes;
        int zddRoot;
        
        // Memo Cache
        unordered_map<Signature, int, SignatureHash> memoCache;


};

#endif