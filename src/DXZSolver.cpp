#include "../include/DXZ.h"
#include <limits>

Result DanceZDD::DLX(std::vector<label_t>& solution)
{

    if (timer.timeBoundBroken()) {
        throw std::runtime_error("Time OUT");
    }

    if( isSolved() ) {
        // count++;
        // sols.push_back(solution);  
        return Result(1);
    } 

    ColumnHeader* choose = selectCol();
    if( choose->size <= 0 ) {
        return Result(0);  
    }

    Result totalResult = Result(0);

    cover( choose->col );
    Node* curC = choose->down;  
    while( curC != choose )  // curC遍历选中列非零行
    {  
        
        // Node* noteR = curC;  
        Node* curR = curC->right;  
        while( curR != curC )  
        {  
            cover( curR->col );  
            curR = curR->right;  
        }  

        solution.push_back(curC->row + 1);  // 将当前行加入解集中
        // 递归搜索
        auto result = DLX(solution);
        if (!result.isZero()) {
            totalResult = totalResult + result;
        }
       
        solution.pop_back();  // 回溯，移除当前行
        curR = curC->left;  
        while( curR != curC )  
        {  
            uncover( curR->col );  
            curR = curR->left;  
        }  
        curC = curC->down;  
    }  
    uncover( choose->col );  
    return totalResult; 
}

void DanceZDD::X(uint64_t& count)  
{  
    if( isSolved() ) {
        count++;
        return;
    } 
    ColumnHeader* choose = selectCol();

    if( choose->size <= 0 ){
        return;  
    } 
          
    cover( choose->col );  
    Node* curC = choose->down;  
    while( curC != choose )  // curC遍历选中列非零行
    {  

        Node* noteR = curC;  
        Node* curR = curC->right;  
        while( curR != noteR )  
        {  
            cover( curR->col );  
            curR = curR->right;  
        }  

        X(count);  // 递归搜索
        
        curR = noteR->left;  
        while( curR != noteR )  
        {  
            uncover( curR->col );  
            curR = curR->left;  
        }  
        curC = curC->down;  
    }  
    uncover( choose->col );  
    return;  
}

size_t DanceZDD::hashFunction(int r, ZDDNode* x, ZDDNode* y)
{
    return std::hash<int>()(r) ^ (std::hash<int>()(x->label) << 1) ^ (std::hash<int>()(y->label) << 2);
}

shared_ptr<ZDDNode> DanceZDD::unique(int r, shared_ptr<ZDDNode> x, shared_ptr<ZDDNode> y)
{

    if (x == y || y == F_ZDD) {
        return x;
    }

    // NodeKey key{r, x, y};
    // auto it = node_table.find(key);
    // if (it != node_table.end()) {
    //     return it->second;
    // }

    // auto node = std::make_shared<ZDDNode>(r, x, y);
    // node_table[key] = node;
    // return node;

    std::size_t key = hashFunction(r, x.get(), y.get());
    if (Z.find(key) != Z.end()) {
        return Z[key];
    }

    auto zdd_node = make_shared<ZDDNode>(r, x, y);
    Z[key] = zdd_node;
    return zdd_node;
}

uint64_t ZDDNodePool::hashNode(const Simple_ZDDNode& node) {
    uint64_t h = static_cast<uint32_t>(node.option);
    h = h * 0x9e3779b97f4a7c15ULL + (uint64_t(node.lo) << 1);
    h ^= uint64_t(node.hi) + 0x9e3779b97f4a7c15ULL;
    h = (h ^ (h >> 30)) * 0xbf58476d1ce4e5b9ULL;
    h = (h ^ (h >> 27)) * 0x94d049bb133111ebULL;
    return h ^ (h >> 31);
}

size_t ZDDNodePool::findSlot(const vector<int>& slots,
                             const Simple_ZDDNode& node, uint64_t hash) const {
    const size_t mask = slots.size() - 1;
    size_t slot = hash & mask;
    while (slots[slot] != 0) {
        const auto& other = (*this)[slots[slot]];
        if (other.option == node.option && other.lo == node.lo &&
            other.hi == node.hi) break;
        slot = (slot + 1) & mask;
    }
    return slot;
}

void ZDDNodePool::grow(Partition& partition) {
    vector<int> larger(partition.slots.empty() ? 16 : partition.slots.size() * 2);
    for (int id : partition.slots) {
        if (id == 0) continue;
        const auto& node = (*this)[id];
        larger[findSlot(larger, node, hashNode(node))] = id;
    }
    partition.slots.swap(larger);
}

int ZDDNodePool::makeNode(int option, int lo, int hi,
                          double* lookupSeconds, double* insertSeconds) {
    if (hi == 0) return lo;
    using Clock = std::chrono::steady_clock;
    const auto start = lookupSeconds ? Clock::now() : Clock::time_point{};
    const Simple_ZDDNode node{option, lo, hi};
    const uint64_t hash = hashNode(node);
    auto& partition = partitions_[hash >> 56];
    if (partition.slots.empty()) grow(partition);
    size_t slot = findSlot(partition.slots, node, hash);
    if (lookupSeconds) {
        *lookupSeconds += std::chrono::duration<double>(Clock::now() - start).count();
    }
    if (partition.slots[slot]) return partition.slots[slot];

    const auto insertStart = insertSeconds ? Clock::now() : Clock::time_point{};
    if (nextId_ > static_cast<size_t>(std::numeric_limits<int>::max())) {
        throw std::overflow_error("ZDD node ID space exhausted");
    }
    if (partition.used * 4 >= partition.slots.size() * 3) {
        grow(partition);
        slot = findSlot(partition.slots, node, hash);
    }
    if (nextId_ / chunkSize == chunks_.size()) {
        chunks_.push_back(std::make_unique<Simple_ZDDNode[]>(chunkSize));
    }
    const int id = static_cast<int>(nextId_++);
    chunks_[id / chunkSize][id % chunkSize] = node;
    partition.slots[slot] = id;
    ++partition.used;
    if (insertSeconds) {
        *insertSeconds += std::chrono::duration<double>(Clock::now() - insertStart).count();
    }
    return id;
}

int DanceZDD::makeZDDNode(int r, int lo, int hi) {
    return zddNodes.makeNode(r, lo, hi);
}

shared_ptr<ZDDNode> DanceZDD::DXZ()
{

    if (timer.timeBoundBroken()) {
        throw std::runtime_error("Time OUT");
    }

    if(isSolved()){
        return T_ZDD;
    }


    size_t columnState = getColumnState();
    if (memo_cache.find(columnState) != memo_cache.end()) {
        return memo_cache[columnState]; 
    }


    ColumnHeader* choose = selectCol();

    if( choose->size <= 0 ){
        memo_cache[columnState] = F_ZDD;
        return F_ZDD;  
    } 

    shared_ptr<ZDDNode> x = F_ZDD;

    cover(choose->col);  //将选中列移出列表
    Node* curC = choose->down;  //curC用来遍历选中列的所有非零行(从下往上)
    while(curC != choose)  //相当于for r such that A[r, c]=1 do
    {
        // Node* noteR = curC;  
        Node* curR = curC->right;  
        while( curR != curC )  
        {  
            cover( curR->col );  
            curR = curR->right;  
        }

        shared_ptr<ZDDNode> y = DXZ();
        x = unique(curC->row, x, y);

        curR = curC->left;  
        while( curR != curC )  
        {  
            uncover( curR->col );  
            curR = curR->left;  
        }  


        curC = curC->down;
    }
    uncover(choose->col);  //回溯
    // 存入缓存
    memo_cache[columnState] = x; 

    return x;
}

int DanceZDD::search() {
    
    if (timer.timeBoundBroken()) {
        throw std::runtime_error("Time OUT");
    }

    if(isSolved()){
        return 1;
    } 


    // size_t columnState = getColumnState();
    // if (Cache.find(columnState) != Cache.end()) {
    //     return Cache[columnState]; 
    // }

    // 生成当前状态的签名
    Signature sig = getColumnSignature();
    
    // 检查Memo Cache
    auto it = memoCache.find(sig);
    if (it != memoCache.end()) {
        return it->second;
    }

    ColumnHeader* choose = selectCol();

    if( choose->size <= 0 ){
        memoCache[sig] = 0;
        // Cache[columnState] = 0;
        return 0;  
    } 

    int resZDD = 0;

    cover(choose->col);  
    Node* curC = choose->down; 
    while(curC != choose)  
    {
        // Node* noteR = curC;  
        Node* curR = curC->right;  
        while( curR != curC )  
        {  
            cover( curR->col );  
            curR = curR->right;  
        }

        int highZDD = search();

        curR = curC->left;  
        while( curR != curC )  
        {  
            uncover( curR->col );  
            curR = curR->left;  
        }  

        resZDD = makeZDDNode(curC->row, highZDD, resZDD);

        curC = curC->down;
    }
    uncover(choose->col);  //回溯
    
    // 存入缓存
    memoCache[sig] = resZDD;
    // Cache[columnState] = resZDD;

    return resZDD;

}

// 从ZDD计算解的数量
Result DanceZDD::countSolutions(int node, unordered_map<int, Result >& memo) {
    if (node == 0) return Result(0);
    if (node == 1) return Result(1);
    
    auto it = memo.find(node);
    if (it != memo.end()) return it->second;

    Result lo = countSolutions(zddNodes[node].lo, memo);
    Result hi = countSolutions(zddNodes[node].hi, memo);
    
    Result result = lo + hi;
    memo[node] = result;
    return result;
}

void DanceZDD::startDLX(){

    logger.logLine("Starting DLX search...");

    try{
        vector<label_t> solution;
        timer.reset();
        timer.markStartTime();
        auto start = std::chrono::high_resolution_clock::now();
        // X(sol);
        auto res = DLX(solution);
        auto end = std::chrono::high_resolution_clock::now();

        searchTime = std::chrono::duration_cast<std::chrono::duration<double>>(end - start).count();
        logger.logLine("Time: " + std::to_string(searchTime) + " s");

        timeout = false;

        solutionCount = res.toString();
        logger.logLine("Solutions: " + solutionCount);

        return;
    } catch (std::runtime_error& e) {
        timeout = true;
        logger.logLine("DLX search timeout: " + std::string(e.what()));
        return;
    }
}


void DanceZDD::startDXZ(){

    logger.logLine("Starting DXZ search...");

    try{
        timer.reset();
        timer.markStartTime();
        auto startDXZ = std::chrono::high_resolution_clock::now();
        // auto root = DXZ();
        auto root = search();
        auto endDXZ = std::chrono::high_resolution_clock::now();

        searchTime = std::chrono::duration_cast<std::chrono::duration<double>>(endDXZ - startDXZ).count();

        logger.logLine("Time: " + std::to_string(searchTime) + " s");
        timeout = false;

        unordered_map<int, Result> countMemo;
        auto count = countSolutions(root, countMemo);

        solutionCount = count.toString();
        logger.logLine("Solutions: " + solutionCount);

        return;
    } catch (std::runtime_error &e) {
        timeout = true;
        logger.logLine("DXZ search timeout: " + std::string(e.what()));
        return;
    }

}

