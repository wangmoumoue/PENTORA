<template>
  <section class="card">
    <div class="section-head">
      <div><h2>资产关系图</h2><p>节点来自当前任务关联资产，边来自 Asset Graph</p></div>
      <span class="small-text">{{ assets.length }} 个资产 · {{ graph.relations.length }} 条关系</span>
    </div>
    <GraphView :nodes="nodes" :edges="edges" empty-text="当前任务还没有资产关系" @node-click="$emit('node-click', $event)" />
  </section>
  <section class="card">
    <div class="section-head"><h2>资产清单</h2></div>
    <div v-if="assets.length" class="table-wrap">
      <table>
        <thead><tr><th>ID</th><th>类型</th><th>标识</th><th>归属来源</th><th>标题/服务</th></tr></thead>
        <tbody>
          <tr v-for="asset in assets" :key="asset.id" @click="$emit('node-click', asset)">
            <td>{{ asset.id }}</td>
            <td><span class="badge">{{ asset.type }}</span></td>
            <td>{{ assetLabel(asset) }}</td>
            <td>{{ asset.company_source || "—" }}</td>
            <td>{{ asset.page_title || asset.service_name || "—" }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="empty">还没有任务资产</div>
  </section>
  <section class="card">
    <div class="section-head"><h2>资产关系</h2></div>
    <div v-if="graph.relations.length" class="table-wrap">
      <table>
        <thead><tr><th>关系</th><th>源资产</th><th>目标资产</th></tr></thead>
        <tbody>
          <tr v-for="rel in graph.relations" :key="rel.id">
            <td>{{ rel.rel }}</td><td>{{ rel.source_identifier }}</td><td>{{ rel.target_identifier }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="empty">还没有资产关系</div>
  </section>
</template>

<script>
import GraphView from "../components/GraphView.vue";

export default {
  name: "AssetsView",
  components: { GraphView },
  props: {
    assets: { type: Array, default: () => [] },
    graph: { type: Object, default: () => ({ assets: [], relations: [] }) },
  },
  computed: {
    nodes() {
      return this.assets.map((asset) => ({ id: asset.id, label: this.assetLabel(asset), kind: asset.type }));
    },
    edges() {
      return (this.graph.relations || []).map((rel) => ({
        source: rel.source_asset_id, target: rel.target_asset_id, label: rel.rel,
      }));
    },
  },
  methods: {
    assetLabel(asset) {
      return asset.identifier || asset.url || asset.domain || asset.ip || `#${asset.id}`;
    },
  },
};
</script>
