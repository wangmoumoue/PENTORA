<template>
  <section class="card">
    <div class="section-head">
      <div><h2>探索图</h2><p>蓝色为 Intent，紫色为 Fact，红色为 Finding；边表示 yields / proves 等关系</p></div>
      <span class="small-text">{{ graph.nodes.length }} 节点 · {{ graph.edges.length }} 边</span>
    </div>
    <GraphView :nodes="nodes" :edges="edges" empty-text="还没有探索节点" @node-click="$emit('node-click', $event)" />
  </section>
  <div class="grid two">
    <section class="card">
      <div class="section-head"><h2>节点</h2></div>
      <div v-if="graph.nodes.length" class="table-wrap">
        <table>
          <thead><tr><th>ID</th><th>类型</th><th>状态</th><th>摘要</th></tr></thead>
          <tbody>
            <tr v-for="node in graph.nodes.slice(0, 120)" :key="node.id" @click="$emit('node-click', node)">
              <td>{{ node.id }}</td>
              <td><span class="badge">{{ node.kind }}</span></td>
              <td><span class="badge" :class="statusClass(node.state)">{{ node.state }}</span></td>
              <td>{{ node.payload && (node.payload.summary || node.payload.vulnclass) || "—" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">还没有探索节点</div>
    </section>
    <section class="card">
      <div class="section-head"><h2>边</h2></div>
      <div v-if="graph.edges.length" class="table-wrap">
        <table>
          <thead><tr><th>关系</th><th>源</th><th>目标</th></tr></thead>
          <tbody>
            <tr v-for="edge in graph.edges.slice(0, 120)" :key="`${edge.src_id}-${edge.dst_id}-${edge.rel}`">
              <td>{{ edge.rel }}</td><td>{{ edge.src_id }}</td><td>{{ edge.dst_id }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">还没有探索边</div>
    </section>
  </div>
</template>

<script>
import GraphView from "../components/GraphView.vue";
import { statusClass } from "../api";

export default {
  name: "ExplorationView",
  components: { GraphView },
  props: {
    graph: { type: Object, default: () => ({ nodes: [], edges: [] }) },
  },
  computed: {
    nodes() {
      return (this.graph.nodes || []).map((node) => ({
        id: node.id,
        label: `#${node.id} ${node.payload && node.payload.summary ? node.payload.summary : node.kind}`,
        kind: node.kind,
      }));
    },
    edges() {
      return (this.graph.edges || []).map((edge) => ({
        source: edge.src_id, target: edge.dst_id, label: edge.rel,
      }));
    },
  },
  methods: { statusClass },
};
</script>
