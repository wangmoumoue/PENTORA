<template>
  <div class="graph-wrap">
    <div v-if="!nodes.length" class="empty">{{ emptyText || "暂无图数据" }}</div>
    <svg v-else :viewBox="`0 0 ${width} ${height}`" role="img" aria-label="关系图" preserveAspectRatio="xMidYMid meet">
      <defs>
        <marker :id="markerId" viewBox="0 0 10 10" refX="18" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 0 L 10 5 L 0 10 z" fill="#33506f" />
        </marker>
      </defs>
      <g>
        <g v-for="edge in edgeLines" :key="edge.key">
          <line :x1="edge.x1" :y1="edge.y1" :x2="edge.x2" :y2="edge.y2" stroke="#33506f" stroke-width="1.4" :marker-end="`url(#${markerId})`" />
          <text v-if="showEdgeLabels && edge.label" :x="edge.lx" :y="edge.ly" fill="#6f89aa" font-size="9" text-anchor="middle">{{ edge.label }}</text>
        </g>
      </g>
      <g>
        <g v-for="node in nodeViews" :key="node.id" style="cursor:pointer" @click="$emit('node-click', node.raw)">
          <circle :cx="node.x" :cy="node.y" :r="radius" :fill="node.color" fill-opacity="0.9" stroke="#07101e" stroke-width="3">
            <title>{{ node.fullLabel }}</title>
          </circle>
          <text :x="node.x" :y="node.y + 25" fill="#cfe0f8" font-size="10" text-anchor="middle">{{ node.label }}</text>
        </g>
      </g>
    </svg>
  </div>
</template>

<script>
const COLORS = {
  root_domain: "#78a8ff",
  subdomain: "#5bc0ff",
  ip: "#56d8c8",
  cidr: "#9b8cff",
  url: "#f6c76b",
  service: "#ff9f6b",
  endpoint: "#ff8fb1",
  app: "#c4a7ff",
  begin: "#8ea3c1",
  goal: "#56d8c8",
  intent: "#78a8ff",
  fact: "#9b8cff",
  finding: "#ff6b7a",
  hint: "#f6c76b",
  digest: "#8ea3c1",
};

export default {
  name: "GraphView",
  props: {
    nodes: { type: Array, default: () => [] },
    edges: { type: Array, default: () => [] },
    emptyText: { type: String, default: "暂无图数据" },
    radius: { type: Number, default: 12 },
    showEdgeLabels: { type: Boolean, default: true },
  },
  data() {
    return {
      width: 900,
      height: 440,
      markerId: `graph-arrow-${this._uid}`,
    };
  },
  computed: {
    positions() {
      const nodes = this.nodes;
      if (!nodes.length) return {};
      const positions = {};
      nodes.forEach((node, index) => {
        const angle = (index / nodes.length) * Math.PI * 2 - Math.PI / 2;
        const ring = nodes.length === 1 ? 0 : Math.min(this.width, this.height) * 0.28;
        positions[node.id] = {
          x: this.width / 2 + Math.cos(angle) * ring + (index % 3) * 2,
          y: this.height / 2 + Math.sin(angle) * ring + (index % 4) * 2,
        };
      });
      const links = this.edges
        .map((edge) => [positions[edge.source], positions[edge.target]])
        .filter(([a, b]) => a && b);
      for (let step = 0; step < 100; step += 1) {
        const alpha = 1 - step / 110;
        for (let i = 0; i < nodes.length; i += 1) {
          const a = positions[nodes[i].id];
          for (let j = i + 1; j < nodes.length; j += 1) {
            const b = positions[nodes[j].id];
            let dx = b.x - a.x;
            let dy = b.y - a.y;
            let distance = Math.hypot(dx, dy) || 0.01;
            const force = (2400 * alpha) / (distance * distance);
            dx /= distance;
            dy /= distance;
            a.x -= dx * force;
            a.y -= dy * force;
            b.x += dx * force;
            b.y += dy * force;
          }
        }
        links.forEach(([a, b]) => {
          const dx = b.x - a.x;
          const dy = b.y - a.y;
          const distance = Math.hypot(dx, dy) || 0.01;
          const force = (distance - 135) * 0.018 * alpha;
          const ux = (dx / distance) * force;
          const uy = (dy / distance) * force;
          a.x += ux;
          a.y += uy;
          b.x -= ux;
          b.y -= uy;
        });
        nodes.forEach((node) => {
          const point = positions[node.id];
          point.x = Math.max(70, Math.min(this.width - 70, point.x));
          point.y = Math.max(44, Math.min(this.height - 44, point.y));
        });
      }
      return positions;
    },
    nodeViews() {
      return this.nodes.map((node) => {
        const point = this.positions[node.id] || { x: this.width / 2, y: this.height / 2 };
        const label = String(node.label || node.id);
        return {
          ...node,
          raw: node,
          x: point.x,
          y: point.y,
          color: COLORS[node.kind] || "#8ea3c1",
          fullLabel: label,
          label: label.length > 30 ? `${label.slice(0, 29)}…` : label,
        };
      });
    },
    edgeLines() {
      return this.edges
        .map((edge, index) => {
          const a = this.positions[edge.source];
          const b = this.positions[edge.target];
          if (!a || !b) return null;
          return {
            key: `${edge.source}-${edge.target}-${index}`,
            x1: a.x,
            y1: a.y,
            x2: b.x,
            y2: b.y,
            lx: (a.x + b.x) / 2,
            ly: (a.y + b.y) / 2 - 4,
            label: edge.label,
          };
        })
        .filter(Boolean);
    },
  },
};
</script>
