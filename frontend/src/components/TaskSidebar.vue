<template>
  <aside class="sidebar">
    <div class="sidebar-head">
      <h2>任务</h2>
      <button class="btn small" @click="$emit('create')">+ 新建</button>
    </div>
    <div class="task-list">
      <div v-if="!tasks.length" class="empty">还没有任务</div>
      <button
        v-for="task in tasks"
        :key="task.id"
        class="task-item"
        :class="{ active: task.id === selectedId }"
        @click="$emit('select', task.id)"
      >
        <span class="name">{{ task.name || `任务 ${task.id}` }}</span>
        <span class="sub">
          <span class="badge" :class="statusClass(task.status)">{{ task.status }}</span>
          <span>#{{ task.id }}</span>
        </span>
      </button>
    </div>
    <div class="sidebar-foot">
      <a href="/docs" target="_blank" rel="noreferrer">API 文档</a>
      <span>{{ version ? `v${version}` : "" }}</span>
    </div>
  </aside>
</template>

<script>
import { statusClass } from "../api";

export default {
  name: "TaskSidebar",
  props: {
    tasks: { type: Array, default: () => [] },
    selectedId: { type: Number, default: null },
    version: { type: String, default: "" },
  },
  methods: { statusClass },
};
</script>
