<template>
  <div class="grid two">
    <section class="card">
      <div class="section-head"><h2>系统</h2><a href="/docs" target="_blank" rel="noreferrer">Swagger</a></div>
      <dl class="kv">
        <dt>版本</dt><dd>{{ system.version || "—" }}</dd>
        <dt>迁移版本</dt><dd>{{ system.migration }}</dd>
        <dt>LLM</dt><dd><span class="badge" :class="system.llm && system.llm.enabled ? 'ok' : 'warn'">{{ system.llm && system.llm.enabled ? "启用" : "未配置" }}</span> {{ system.llm ? system.llm.model : "" }}</dd>
        <dt>任务/资产</dt><dd>{{ counts.tasks || 0 }} / {{ counts.assets || 0 }}</dd>
        <dt>发现/工具</dt><dd>{{ counts.findings || 0 }} / {{ counts.tools || 0 }}</dd>
      </dl>
    </section>
    <section class="card">
      <div class="section-head"><h2>LLM 调用</h2><span class="small-text">最近 10 次</span></div>
      <div v-if="llmCalls.length" class="table-wrap">
        <table>
          <thead><tr><th>用途</th><th>模型</th><th>状态</th><th>延迟</th></tr></thead>
          <tbody>
            <tr v-for="call in llmCalls.slice(-10)" :key="call.id">
              <td>{{ call.purpose }}</td><td>{{ call.model }}</td>
              <td><span class="badge" :class="statusClass(call.status)">{{ call.status }}</span></td>
              <td>{{ call.latency_ms }} ms</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">还没有模型调用记录</div>
    </section>
  </div>

  <div class="grid two">
    <section class="card">
      <div class="section-head"><div><h2>Skills</h2><p>启用的知识会进入 Agent 上下文</p></div></div>
      <div v-if="skills.length" class="table-wrap">
        <table>
          <thead><tr><th>Key</th><th>名称</th><th>描述</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="skill in skills" :key="skill.key">
              <td><strong>{{ skill.key }}</strong></td><td>{{ skill.name }}</td>
              <td>{{ skill.description || "—" }}</td>
              <td><span class="badge" :class="skill.enabled ? 'ok' : 'muted'">{{ skill.enabled ? "启用" : "停用" }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">还没有 Skills</div>
      <div class="form-grid" style="margin-top:14px">
        <label>Key<input v-model="skillForm.key" placeholder="basic-recon"></label>
        <label>名称<input v-model="skillForm.name" placeholder="基础资产发现"></label>
        <label class="span-2">描述<input v-model="skillForm.description" placeholder="何时使用这个技能"></label>
        <label class="span-2">内容<textarea v-model="skillForm.content" rows="3" placeholder="可复用的检查步骤或注意事项"></textarea></label>
        <div class="span-2 row"><button class="btn primary" :disabled="busy" @click="saveSkill">保存 Skill</button></div>
      </div>
    </section>
    <section class="card">
      <div class="section-head"><div><h2>MCP</h2><p>当前仅本地 MCP 发现与缓存</p></div></div>
      <div v-if="mcp.length" class="table-wrap">
        <table>
          <thead><tr><th>ID</th><th>名称</th><th>地址</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="server in mcp" :key="server.id">
              <td>{{ server.id }}</td><td>{{ server.name }}</td>
              <td class="mono small-text">{{ server.url }}</td>
              <td><span class="badge" :class="server.enabled ? 'ok' : 'muted'">{{ server.enabled ? "启用" : "停用" }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">还没有 MCP Server</div>
      <div class="form-grid" style="margin-top:14px">
        <label>名称<input v-model="mcpForm.name" placeholder="local-lab"></label>
        <label>地址<input v-model="mcpForm.url" placeholder="http://127.0.0.1:9000/mcp"></label>
        <div class="span-2 row"><button class="btn primary" :disabled="busy" @click="saveMcp">注册 MCP</button></div>
      </div>
    </section>
  </div>
</template>

<script>
import { statusClass } from "../api";

export default {
  name: "SettingsView",
  props: {
    system: { type: Object, default: () => ({}) },
    skills: { type: Array, default: () => [] },
    mcp: { type: Array, default: () => [] },
    llmCalls: { type: Array, default: () => [] },
    busy: { type: Boolean, default: false },
  },
  data() {
    return {
      skillForm: { key: "", name: "", description: "", content: "" },
      mcpForm: { name: "", url: "" },
    };
  },
  computed: {
    counts() { return this.system.counts || {}; },
  },
  methods: {
    statusClass,
    saveSkill() {
      if (!this.skillForm.key.trim() || !this.skillForm.name.trim()) return;
      this.$emit("create-skill", { ...this.skillForm });
    },
    saveMcp() {
      if (!this.mcpForm.name.trim() || !this.mcpForm.url.trim()) return;
      this.$emit("create-mcp", { ...this.mcpForm });
    },
  },
};
</script>
