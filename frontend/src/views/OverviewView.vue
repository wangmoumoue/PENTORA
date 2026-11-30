<template>
  <div v-if="dashboard">
    <div class="grid">
      <div class="card"><div class="metric">{{ assetCount }}<small>个</small></div><div class="small-text">任务资产</div></div>
      <div class="card"><div class="metric">{{ intentCount }}<small>个</small></div><div class="small-text">Intent</div></div>
      <div class="card"><div class="metric">{{ findingCount }}<small>个</small></div><div class="small-text">发现项</div></div>
      <div class="card"><div class="metric">{{ usageCount }}<small>次</small></div><div class="small-text">工具调用</div></div>
    </div>

    <div class="grid two">
      <section class="card">
        <h3>任务信息</h3>
        <dl class="kv">
          <dt>目标</dt><dd>{{ task.goal || "—" }}</dd>
          <dt>描述</dt><dd>{{ task.description || "—" }}</dd>
          <dt>环境</dt><dd>{{ environment.environment || "—" }} <span class="small-text">{{ environment.config ? JSON.stringify(environment.config) : "" }}</span></dd>
          <dt>超时</dt><dd>{{ task.timeout_seconds || 0 }} 秒</dd>
          <dt>覆盖率检查</dt><dd>{{ task.coverage_enabled ? "开启" : "关闭" }}</dd>
          <dt>探索轮次</dt><dd>{{ exploration ? exploration.round_no : 0 }}</dd>
        </dl>
      </section>
      <section class="card">
        <h3>Agent 控制</h3>
        <div class="row">
          <button class="btn" :disabled="!isRunning || busy" @click="$emit('agent', 'goals')">拆解目标</button>
          <button class="btn" :disabled="!isRunning || busy" @click="$emit('agent', 'plan')">规划一轮</button>
          <button class="btn" :disabled="!isRunning || busy" @click="$emit('agent', 'round')">规划 + 执行</button>
          <button class="btn primary" :disabled="!isRunning || busy" @click="$emit('agent', 'run')">自动运行</button>
        </div>
        <p class="small-text">Goals 拆解目标；Planner 规划 Intent；Round 执行一轮；Run 连续规划与执行。</p>
        <div class="row">
          <span v-for="(value, key) in dashboard.intent_counts" :key="key" class="badge">{{ key }} {{ value }}</span>
          <span v-if="!Object.keys(dashboard.intent_counts || {}).length" class="muted small-text">暂无 Intent</span>
        </div>
      </section>
    </div>

    <div class="grid two">
      <section class="card">
        <div class="section-head"><div><h3>授权范围</h3><p>导入目标会进行范围校验</p></div></div>
        <ul>
          <li v-for="(rule, index) in dashboard.scope" :key="index">{{ scopeText(rule) }}</li>
          <li v-if="!dashboard.scope.length" class="muted">未配置结构化范围</li>
        </ul>
        <div class="inline-form" style="margin-top:12px">
          <label>追加目标<input v-model="targetText" placeholder="域名、IP、CIDR 或 URL，逗号分隔"></label>
          <button class="btn" :disabled="busy || !targetText.trim()" @click="importTargets">导入</button>
        </div>
      </section>
      <section class="card">
        <h3>约束</h3>
        <ul>
          <li v-for="(item, index) in dashboard.constraints" :key="index">{{ item.kind }} {{ item.text }}</li>
          <li v-if="!dashboard.constraints.length" class="muted">暂无约束</li>
        </ul>
      </section>
    </div>

    <div class="grid two">
      <section class="card">
        <div class="section-head"><h2>Agent 事件</h2><span class="small-text">最近 12 条</span></div>
        <div class="timeline">
          <div v-for="event in dashboard.events.slice(0, 12)" :key="event.id" class="timeline-item">
            <time>{{ formatTime(event.created_at) }}<br><span class="small-text">{{ formatRelative(event.created_at) }}</span></time>
            <div><strong>{{ event.kind }}</strong><span>{{ eventPreview(event.payload) }}</span></div>
          </div>
          <div v-if="!dashboard.events.length" class="empty">还没有 Agent 事件</div>
        </div>
      </section>
      <section class="card">
        <div class="section-head"><h2>运行记录</h2><span class="small-text">最近 5 次</span></div>
        <div class="timeline">
          <div v-for="run in dashboard.runs" :key="run.id" class="timeline-item">
            <time>{{ formatTime(run.started_at) }}</time>
            <div><strong>Run #{{ run.id }} <span class="badge" :class="statusClass(run.state)">{{ run.state }}</span></strong><span>轮次 {{ run.round_no }}/{{ run.max_rounds }} · worker {{ run.max_workers }}</span></div>
          </div>
          <div v-if="!dashboard.runs.length" class="empty">还没有 Engine 运行记录</div>
        </div>
      </section>
    </div>
  </div>
  <div v-else class="empty">正在加载任务…</div>
</template>

<script>
import { formatRelative, formatTime, statusClass } from "../api";

export default {
  name: "OverviewView",
  props: {
    dashboard: { type: Object, default: null },
    busy: { type: Boolean, default: false },
  },
  data() {
    return { targetText: "" };
  },
  computed: {
    task() { return this.dashboard.task; },
    environment() { return this.dashboard.environment || {}; },
    exploration() { return this.dashboard.exploration || null; },
    isRunning() { return this.task.status === "running"; },
    assetCount() { return Object.values(this.dashboard.asset_counts || {}).reduce((sum, value) => sum + Number(value), 0); },
    intentCount() { return Object.values(this.dashboard.intent_counts || {}).reduce((sum, value) => sum + Number(value), 0); },
    findingCount() { return Object.values(this.dashboard.finding_counts || {}).reduce((sum, value) => sum + Number(value), 0); },
    usageCount() { return Object.values(this.dashboard.tool_usage_counts || {}).reduce((sum, value) => sum + Number(value), 0); },
  },
  methods: {
    formatTime,
    formatRelative,
    statusClass,
    scopeText(rule) {
      if (!rule || typeof rule !== "object") return String(rule || "");
      return rule.raw || rule.value || rule.domain || rule.net || rule.url || rule.cidr || rule.text || JSON.stringify(rule);
    },
    eventPreview(payload) {
      if (!payload) return "";
      const text = JSON.stringify(payload);
      return text.length > 150 ? `${text.slice(0, 149)}…` : text;
    },
    importTargets() {
      const targets = this.targetText.split(/[\n,]+/).map((item) => item.trim()).filter(Boolean);
      if (!targets.length) return;
      this.$emit("import-targets", targets);
      this.targetText = "";
    },
  },
};
</script>
