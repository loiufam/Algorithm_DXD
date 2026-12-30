#include "../include/DancingMatrix.h"

#include <cstdlib>
#include <iostream>
#include <stdexcept>
#include <unordered_set>

namespace {

using splaytree::Edge;
using splaytree::EulerTourTree;
using splaytree::Node;

[[noreturn]] void fail(const std::string& message) {
    throw std::runtime_error(message);
}

void check(bool condition, const std::string& message) {
    if (!condition) fail(message);
}

void validateTree(EulerTourTree& tree, const std::string& stage = "") {
    auto message = [&](const std::string& detail) {
        return stage.empty() ? detail : stage + ": " + detail;
    };
    std::vector<Node*> nodes;
    tree.collectNodes(tree.root, nodes);

    std::unordered_set<Node*> seen;
    size_t vertexNodes = 0;
    size_t edgeNodes = 0;

    for (Node* node : nodes) {
        check(node != nullptr, message("null ETT node"));
        check(seen.insert(node).second, message("duplicate ETT node"));
        check(tree.vertices.count(node->u) == 1,
              message("ETT node endpoint is missing from vertices"));

        if (node->left) {
            check(node->left->parent == node,
                  message("broken left parent link"));
        }
        if (node->right) {
            check(node->right->parent == node,
                  message("broken right parent link"));
        }

        const int expectedSize =
            1 + tree.getSize(node->left) + tree.getSize(node->right);
        check(node->size == expectedSize,
              message("incorrect splay subtree size"));

        if (node->isEdge()) {
            ++edgeNodes;
            check(tree.vertices.count(node->v) == 1,
                  message("edge endpoint is missing from vertices"));
            check(tree.edgeNodes[node->u].at(node->v) == node,
                  message("edgeNodes forward mapping is incorrect"));
            check(tree.edgeNodes[node->v].at(node->u) != nullptr,
                  message("edgeNodes reverse mapping is missing"));
        } else {
            ++vertexNodes;
            check(tree.edgeNodes[node->u].at(node->u) == node,
                  message("vertex occurrence mapping is incorrect"));
        }
    }

    if (tree.root) {
        check(tree.root->parent == nullptr, message("ETT root has a parent"));
        check(tree.root->size == static_cast<int>(nodes.size()),
              message("ETT root size does not match node count"));
    }

    check(vertexNodes == tree.vertices.size(),
          message("vertex occurrence count differs from vertex set"));
    check(edgeNodes % 2 == 0,
          message("tree edge occurrences are not paired"));

    size_t mappedOccurrences = 0;
    for (const auto& [vertex, endpointMap] : tree.edgeNodes) {
        check(tree.vertices.count(vertex) == 1,
              message("edgeNodes contains an inactive vertex"));
        mappedOccurrences += endpointMap.size();
    }
    if (mappedOccurrences != vertexNodes + edgeNodes) {
        fail(message(
            "edgeNodes count differs from edge occurrences: mapped=" +
            std::to_string(mappedOccurrences) +
            " expected=" + std::to_string(vertexNodes + edgeNodes) +
            " vertices=" + std::to_string(tree.vertices.size()) +
            " keys=" + std::to_string(tree.edgeNodes.size())));
    }

    for (int vertex : tree.vertices) {
        check(tree.edgeNodes.count(vertex) == 1,
              message("vertex has no occurrence mapping"));
    }

    for (const Edge& edge : tree.nonTreeEdges) {
        check(tree.vertices.count(edge.u) == 1 &&
                  tree.vertices.count(edge.v) == 1,
              message("non-tree edge has an inactive endpoint"));
        check(tree.hasNonTreeEdge(Edge(edge.u, edge.v)),
              message("forward non-tree lookup failed"));
        check(tree.hasNonTreeEdge(Edge(edge.v, edge.u)),
              message("reverse non-tree lookup failed"));
        check(tree.nonTreeNeighbors.at(edge.u).count(edge.v) == 1 &&
                  tree.nonTreeNeighbors.at(edge.v).count(edge.u) == 1,
              message("non-tree adjacency mapping is inconsistent"));
    }
}

void linkSingleton(EulerTourTree& tree, int vertex) {
    auto other = std::make_unique<EulerTourTree>(1000 + vertex);
    other->addVertex(vertex);
    tree.link(*tree.vertices.begin(), vertex, other.get());
}

void validateDeepClone() {
    // A valid star tour in a deliberately skewed splay tree. Construct the
    // spine directly so this test is independent of the current link policy.
    EulerTourTree tree(42);
    constexpr int leaves = 60000;
    auto append = [&](Node* node) {
        node->left = tree.root;
        if (tree.root) tree.root->parent = node;
        tree.updateSize(node);
        tree.root = node;
        tree.edgeNodes[node->u][node->isEdge() ? node->v : node->u] = node;
    };
    tree.vertices.insert(0);
    for (int i = leaves; i > 0; --i) {
        tree.vertices.insert(i);
        append(new Node(0, i));
        append(new Node(i));
        append(new Node(i, 0));
    }
    append(new Node(0));
    auto copy = tree.clone();
    check(copy->root != tree.root, "clone shares its root");
    validateTree(*copy, "deep clone");
    std::vector<Node*> tour;
    copy->collectNodes(copy->root, tour);
    check(tour.size() == 3 * leaves + 1 && tour.back() == copy->root,
          "deep clone lost the tour");
    for (int i = 1; i <= leaves; ++i) {
        check(tour[3 * (leaves - i) + 1] == copy->getRepresentative(i) &&
              copy->getRepresentative(i) != tree.getRepresentative(i),
              "clone reordered or shared a vertex");
    }
    copy->reroot(leaves);
    check(tree.root->u == 0 && !tree.root->parent, "clone mutated source");
}

void validateExplicitSplaySets() {
    EulerTourTree tree(0);
    tree.addVertex(0);
    validateTree(tree, "after adding vertex 0");
    linkSingleton(tree, 1);
    validateTree(tree, "after linking vertex 1");
    linkSingleton(tree, 2);
    validateTree(tree, "after linking vertex 2");

    tree.addNonTreeEdge(Edge(0, 2));
    check(tree.hasNonTreeEdge(Edge(2, 0)),
          "non-tree edge was not normalized");
    validateTree(tree, "after adding non-tree edge");

    tree.removeNonTreeEdge(Edge(2, 0));
    check(tree.nonTreeEdges.empty() && tree.nonTreeNeighbors.empty(),
          "non-tree edge removal left stale entries");
    validateTree(tree, "after removing non-tree edge");

    tree.addNonTreeEdge(Edge(0, 2));
    validateTree(tree, "before replacement cut");
    tree.cutWithReplacement(0, 1);
    check(tree.vertices.size() == 3,
          "replacement cut lost vertices");
    check(tree.nonTreeEdges.empty(),
          "replacement edge remained in the non-tree set");
    validateTree(tree, "after replacement cut");

    EulerTourTree removalTree(2000);
    removalTree.addVertex(10);
    auto other = std::make_unique<EulerTourTree>(2001);
    other->addVertex(11);
    removalTree.link(10, 11, other.get());
    removalTree.cutBoundary(11, 10);
    removalTree.addNonTreeEdge(Edge(10, 11));
    removalTree.removeVertex(11);
    check(removalTree.hasVertex(11) == false,
          "vertex removal left the vertex active");
    check(removalTree.hasNonTreeEdge(Edge(10, 11)) == false,
          "vertex removal left an incident non-tree edge");
    validateTree(removalTree, "after vertex removal");
}

std::vector<std::pair<std::vector<int>, std::vector<int>>>
normalizedBlocks(const std::vector<Block>& blocks) {
    std::vector<std::pair<std::vector<int>, std::vector<int>>> result;
    for (const Block& block : blocks) {
        result.emplace_back(
            std::vector<int>(block.rows.begin(), block.rows.end()),
            std::vector<int>(block.cols.begin(), block.cols.end()));
    }
    std::sort(result.begin(), result.end());
    return result;
}

void checkPartitionsMatch(DancingMatrix& matrix, const Block& block) {
    for (auto& tree : matrix.getComponents()) {
        if (tree && !tree->isEmpty()) {
            validateTree(*tree, "dynamic matrix");
        }
    }

    auto ett = normalizedBlocks(matrix.getComponentsByETT(block.cols));
    auto bfs = normalizedBlocks(matrix.getComponentsByBFS(block.cols));
    check(ett == bfs, "ETT and BFS component partitions differ");
}

Block blockForTree(const DancingMatrix& matrix, const EulerTourTree& tree) {
    Block block;
    for (int row : tree.vertices) {
        block.rows.insert(row);
        auto rowIt = matrix.row_to_cols.find(row);
        if (rowIt == matrix.row_to_cols.end()) continue;
        for (int column : rowIt->second) {
            if (matrix.InitBlock.cols.count(column)) {
                block.cols.insert(column);
            }
        }
    }
    return block;
}

void validateThreadLocalGraphOwnership(const std::string& input) {
    DancingMatrix matrix(input, AlgorithmMode::DYNDXD);
    Block initialBlock = matrix.InitBlock;
    matrix.prepareDynamicCCForBlock(initialBlock);
    check(!matrix.components.empty(), "global ETT forest is empty");

    auto tree = std::move(matrix.components.front());
    Block localBlock = blockForTree(matrix, *tree);

    // The worker graph must remain usable after the global graph is destroyed.
    matrix.releaseDynamicCCStorage();
    matrix.initThreadLocalState(localBlock, std::move(tree));
    check(matrix.getGraph() != nullptr, "thread-local SubGraph route is null");
    checkPartitionsMatch(matrix, localBlock);

    const std::vector<int> columns(localBlock.cols.begin(), localBlock.cols.end());
    for (int column : columns) {
        std::set<int> removedRows;
        matrix.coverInBlock(column, localBlock, removedRows, true);
        matrix.DecUpdateCC(removedRows);
        checkPartitionsMatch(matrix, localBlock);

        matrix.uncoverInBlock(column, localBlock, true);
        matrix.IncUpdateCC(removedRows);
        checkPartitionsMatch(matrix, localBlock);
    }
    DancingMatrix::cleanupThreadLocalState();
}

void validateDynamicUpdates(const std::string& input) {
    DancingMatrix matrix(input, AlgorithmMode::DYNDXD);
    Block block = matrix.InitBlock;
    matrix.prepareDynamicCCForBlock(block);
    checkPartitionsMatch(matrix, block);

    const std::vector<int> columns(block.cols.begin(), block.cols.end());
    for (int column : columns) {
        std::set<int> removedRows;
        matrix.coverInBlock(column, block, removedRows, true);
        matrix.DecUpdateCC(removedRows);
        checkPartitionsMatch(matrix, block);

        matrix.uncoverInBlock(column, block, true);
        matrix.IncUpdateCC(removedRows);
        checkPartitionsMatch(matrix, block);
    }
}

}  // namespace

int main(int argc, char** argv) {
    try {
        check(argc == 2, "usage: test_ett_invariants <input>");
        if (std::string(argv[1]) == "--deep-clone") {
            validateDeepClone();
            return EXIT_SUCCESS;
        }
        validateExplicitSplaySets();
        validateThreadLocalGraphOwnership(argv[1]);
        validateDynamicUpdates(argv[1]);
        std::cout << "ETT invariants passed\n";
        return EXIT_SUCCESS;
    } catch (const std::exception& error) {
        std::cerr << "ETT invariant failure: " << error.what() << '\n';
        return EXIT_FAILURE;
    }
}
