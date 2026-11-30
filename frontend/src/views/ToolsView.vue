<template>
  <div class="grid two">
    <section class="card">
      <div class="section-head"><div><h2>工具目录</h2><p>禁用后 Agent 无法通过统一执行入口调用</p></div></div>
      <div v-if="tools.length" class="table-wrap">
        <table>
          <thead><tr><th>工具</th><th>分类</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="tool in tools" :key="tool.key">
              <td><strong>{{ tool.key }}</strong><div class="small-text">{{ tool.description }}</div></td>
              <td>{{ tool.category || "—" }}</td>
              <td>
                <label class="row">
                  <input type="checkbox" :checked="tool.enabled" @change="$emit('toggle', { key: tool.key, enabled: $event.target.checked })">
                  {{ tool.enabled ? "启用" : "停用" }}
                </label>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">工具目录为空</div>
    </section>
    <section class="card">
      <div class="section-head"><div><h2>调用审计</h2><p>点击行查看原始结果</p></div><span class="small-text">{{ usage.length }} 次</span></div>
      <div v-if="usage.length" class="table-wrap">
        <table>
          <thead><tr><th>ID</th><th>工具</th><th>状态</th><th>Agent</th><th>耗时</th><th>错误</th></tr></thead>
          <tbody>
            <tr v-for="item in usage" :key="item.id" @click="$emit('detail', item)">
              <td>{{ item.id }}</td>
              <td><strong>{{ item.tool_key }}</strong></td>
              <td><span class="badge" :class="statusClass(item.status)">{{ item.status }}</span></td>
              <td>{{ item.agent_key || "—" }}</td>
              <td>{{ item.duration_ms != null ? `${item.duration_ms} ms` : "—" }}</td>
              <td>{{ item.error || "—" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">还没有工具调用</div>
    </section>
  </div>
</template>

<script>
import { statusClass } from "../api";

export default {
  name: "ToolsView",
  props: {
    tools: { type: Array, default: () => [] },
    usage: { type: Array, default: () => [] },
  },
  methods: { statusClass },
};
</script>
