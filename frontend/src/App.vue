<template>
  <div class="app-shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">P</span>
        <div>
          <strong>PENTORA</strong>
          <small>Python 版 ARTEX</small>
        </div>
      </div>
      <div class="topbar-right">
        <span class="badge" :class="systemEnabled ? 'ok' : 'warn'">{{ systemLabel }}</span>
        <button class="btn ghost" @click="refreshAll">刷新</button>
      </div>
    </header>

    <CreateTaskDialog v-if="showCreate" :busy="busy" @close="showCreate = false" @create="createTask" />

    <div class="shell">
      <TaskSidebar :tasks="tasks" :selected-id="selectedId" :version="system.version" @select="selectTask" @create="showCreate = true" />

      <main>
        <section v-if="!selectedId" class="welcome">
          <div class="welcome-card">
            <span class="eyebrow">AUTONOMOUS PENTEST LAB</span>
            <h1>从授权目标到可追溯的发现</h1>
            <p>创建任务、启动 Agent、观察 Planner 和 Worker 的探索过程，并在同一界面查看资产、发现项、证据和报告。</p>
            <button class="btn primary" @click="showCreate = true">创建第一个任务</button>
          </div>
        </section>

        <section v-else class="task-view">
          <div v-if="selectedTask">
            <div class="task-head">
              <div class="task-title-wrap">
                <div class="eyebrow">TASK #{{ selectedTask.id }}</div>
                <h1>{{ selectedTask.name || `任务 ${selectedTask.id}` }}</h1>
                <div class="task-meta">
                  <span class="badge" :class="statusClass(selectedTask.status)">{{ selectedTask.status }}</span>
                  <span>环境 {{ environmentName }}</span>
                  <span>探索 #{{ selectedTask.exploration_id }}</span>
                  <span>创建 {{ formatTime(selectedTask.created_at) }}</span>
                </div>
              </div>
              <div class="task-controls">
                <button v-if="selectedTask.status === 'created'" class="btn primary" :disabled="busy" @click="control('start')">启动</button>
                <button v-if="selectedTask.status === 'running'" class="btn" :disabled="busy" @click="control('pause')">暂停</button>
                <button v-if="selectedTask.status === 'paused'" class="btn primary" :disabled="busy" @click="control('resume')">恢复</button>
                <button v-if="['running', 'paused'].includes(selectedTask.status)" class="btn danger" :disabled="busy" @click="control('stop')">停止</button>
                <button class="btn ghost" :disabled="loading" @click="refreshSelected">刷新</button>
                <button class="btn danger" :disabled="busy" @click="deleteTask">删除</button>
              </div>
            </div>

            <nav class="tabs">
              <button v-for="item in tabs" :key="item.key" class="tab" :class="{ active: tab === item.key }" @click="tab = item.key">{{ item.label }}</button>
            </nav>

            <OverviewView
              v-if="tab === 'overview'"
              :dashboard="dashboard"
              :busy="busy"
              @agent="runAgent"
              @import-targets="importTargets"
            />
            <AssetsView
              v-else-if="tab === 'assets'"
              :assets="assets"
              :graph="assetGraph"
              @node-click="showJson('资产', $event)"
            />
            <ExplorationView
              v-else-if="tab === 'exploration'"
              :graph="exploration"
              @node-click="showJson('探索节点', $event)"
            />
            <FindingsView
              v-else-if="tab === 'findings'"
              :findings="findings"
              @verify="verifyFinding"
              @retest="retestFinding"
              @evidence="bindEvidence"
              @detail="showFindingDetail"
            />
            <ToolsView
              v-else-if="tab === 'tools'"
              :tools="tools"
              :usage="usage"
              @toggle="toggleTool"
              @detail="showJson('工具调用', $event)"
            />
            <ReportsView
              v-else-if="tab === 'reports'"
              :reports="reports"
              :busy="busy"
              @create="createReport"
              @view="viewReport"
              @download="downloadReport"
            />
            <ArchiveView
              v-else-if="tab === 'archive'"
              :archive="archive"
              :notifications="notifications"
              :busy="busy"
              @create="createArchive"
              @view="viewArchive"
            />
            <SettingsView
              v-else-if="tab === 'settings'"
              :key="settingsVersion"
              :system="system"
              :skills="skills"
              :mcp="mcp"
              :llm-calls="llmCalls"
              :busy="busy"
              @create-skill="createSkill"
              @create-mcp="createMcp"
            />
          </div>
          <div v-else class="empty">正在加载任务…</div>
        </section>
      </main>
    </div>

    <DetailDialog v-if="detail.open" :title="detail.title" :content="detail.content" @close="detail.open = false" />

    <div v-if="toast.visible" class="toast" :class="{ error: toast.error }">{{ toast.message }}</div>
  </div>
</template>

<script>
import { api, formatTime, statusClass } from "./api";
import TaskSidebar from "./components/TaskSidebar.vue";
import CreateTaskDialog from "./components/CreateTaskDialog.vue";
import DetailDialog from "./components/DetailDialog.vue";
import OverviewView from "./views/OverviewView.vue";
import AssetsView from "./views/AssetsView.vue";
import ExplorationView from "./views/ExplorationView.vue";
import FindingsView from "./views/FindingsView.vue";
import ToolsView from "./views/ToolsView.vue";
import ReportsView from "./views/ReportsView.vue";
import ArchiveView from "./views/ArchiveView.vue";
import SettingsView from "./views/SettingsView.vue";

export default {
  name: "App",
  components: {
    TaskSidebar, CreateTaskDialog, DetailDialog, OverviewView, AssetsView,
    ExplorationView, FindingsView, ToolsView, ReportsView, ArchiveView, SettingsView,
  },
  data() {
    return {
      tabs: [
        { key: "overview", label: "概览" },
        { key: "assets", label: "资产" },
        { key: "exploration", label: "探索图" },
        { key: "findings", label: "发现项" },
        { key: "tools", label: "工具与审计" },
        { key: "reports", label: "报告" },
        { key: "archive", label: "归档" },
        { key: "settings", label: "配置" },
      ],
      tasks: [],
      selectedId: null,
      tab: "overview",
      system: {},
      tools: [],
      dashboard: null,
      assets: [],
      findings: [],
      usage: [],
      assetGraph: { assets: [], relations: [] },
      exploration: { nodes: [], edges: [] },
      reports: [],
      archive: null,
      skills: [],
      mcp: [],
      llmCalls: [],
      showCreate: false,
      busy: false,
      loading: false,
      settingsVersion: 0,
      pendingTab: null,
      detail: { open: false, title: "", content: "" },
      toast: { visible: false, message: "", error: false },
    };
  },
  computed: {
    selectedTask() { return this.dashboard ? this.dashboard.task : null; },
    environmentName() {
      if (!this.dashboard || !this.dashboard.environment) return "—";
      return this.dashboard.environment.environment || "—";
    },
    notifications() {
      return this.dashboard && this.dashboard.notifications ? this.dashboard.notifications : [];
    },
    systemEnabled() {
      return !!(this.system.llm && this.system.llm.enabled);
    },
    systemLabel() {
      if (!this.system || !this.system.llm) return "连接中…";
      return this.system.llm.enabled ? `${this.system.llm.model} · 迁移 ${this.system.migration}` : `LLM 未配置 · 迁移 ${this.system.migration}`;
    },
  },
  created() {
    const requested = new URLSearchParams(window.location.search).get("tab");
    if (requested && this.tabs.some((item) => item.key === requested)) {
      this.pendingTab = requested;
    }
    this.init();
  },
  methods: {
    formatTime,
    statusClass,
    notify(message, error = false) {
      this.toast = { visible: true, message, error };
      clearTimeout(this.toastTimer);
      this.toastTimer = setTimeout(() => { this.toast.visible = false; }, 4200);
    },
    async init() {
      try {
        await Promise.all([this.loadSystem(), this.loadTasks(), this.loadTools()]);
        if (this.tasks.length) await this.selectTask(this.tasks[0].id);
      } catch (error) {
        this.notify(`初始化失败：${error.message}`, true);
      }
    },
    async loadSystem() {
      this.system = await api("/system");
    },
    async loadTasks() {
      this.tasks = await api("/tasks?limit=100");
    },
    async loadTools() {
      this.tools = await api("/tools");
    },
    async refreshAll() {
      try {
        await Promise.all([this.loadSystem(), this.loadTasks(), this.loadTools()]);
        if (this.selectedId) await this.refreshSelected();
        this.notify("已刷新");
      } catch (error) {
        this.notify(error.message, true);
      }
    },
    async selectTask(id) {
      this.selectedId = id;
      this.tab = this.pendingTab || "overview";
      this.pendingTab = null;
      this.dashboard = null;
      await this.refreshSelected();
    },
    async refreshSelected() {
      if (!this.selectedId) return;
      this.loading = true;
      try {
        const safe = (promise) => promise.catch(() => null);
        const [dashboard, assets, findings, usage, assetGraph, exploration, reports, archive, skills, mcp, llmCalls] = await Promise.all([
          api(`/tasks/${this.selectedId}/dashboard`),
          safe(api(`/tasks/${this.selectedId}/assets`)),
          safe(api(`/tasks/${this.selectedId}/findings`)),
          safe(api(`/tasks/${this.selectedId}/tool-usage`)),
          safe(api(`/tasks/${this.selectedId}/asset-graph`)),
          safe(api(`/tasks/${this.selectedId}/exploration/graph`)),
          safe(api(`/tasks/${this.selectedId}/reports`)),
          safe(api(`/tasks/${this.selectedId}/archive`)),
          safe(api("/skills")),
          safe(api("/mcp/servers")),
          safe(api(`/llm/calls?task_id=${this.selectedId}`)),
        ]);
        this.dashboard = dashboard;
        this.assets = assets || [];
        this.findings = findings || [];
        this.usage = usage || [];
        this.assetGraph = assetGraph || { assets: [], relations: [] };
        this.exploration = exploration || { nodes: [], edges: [] };
        this.reports = reports || [];
        this.archive = archive;
        this.skills = skills || [];
        this.mcp = mcp || [];
        this.llmCalls = llmCalls || [];
      } catch (error) {
        this.notify(`加载任务失败：${error.message}`, true);
      } finally {
        this.loading = false;
      }
    },
    async createTask(payload) {
      this.busy = true;
      try {
        const task = await api("/tasks", { method: "POST", body: payload });
        this.showCreate = false;
        await this.loadTasks();
        await this.selectTask(task.id);
        this.notify(`任务 #${task.id} 创建成功`);
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async control(action) {
      this.busy = true;
      try {
        await api(`/tasks/${this.selectedId}/control`, { method: "POST", body: { action } });
        await this.loadTasks();
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async deleteTask() {
      if (!window.confirm("确定删除这个任务及其探索图？工具审计记录会保留。")) return;
      this.busy = true;
      try {
        await api(`/tasks/${this.selectedId}`, { method: "DELETE" });
        this.selectedId = null;
        this.dashboard = null;
        await this.loadTasks();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async runAgent(action) {
      this.busy = true;
      try {
        const body = action === "run"
          ? { max_rounds: 2, max_workers: 2, retries: 0 }
          : action === "round" ? { max_workers: 2, retries: 0 } : {};
        await api(`/tasks/${this.selectedId}/agents/${action}`, { method: "POST", body });
        this.notify(`Agent ${action} 执行完成`);
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async importTargets(targets) {
      this.busy = true;
      try {
        await api(`/tasks/${this.selectedId}/targets/import`, { method: "POST", body: { targets } });
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async verifyFinding({ id, decision }) {
      const reason = window.prompt("请输入验证说明：", decision === "confirmed" ? "在授权环境中复核确认" : "复核后未确认");
      if (!reason) return;
      this.busy = true;
      try {
        await api(`/tasks/${this.selectedId}/findings/${id}/verify`, { method: "POST", body: { decision, reason } });
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async retestFinding(id) {
      this.busy = true;
      try {
        const result = await api(`/tasks/${this.selectedId}/findings/${id}/retest`, { method: "POST", body: {} });
        this.notify(`复测完成：${result.verdict}`);
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async showFindingDetail(finding) {
      try {
        const [evidence, retests] = await Promise.all([
          api(`/tasks/${this.selectedId}/findings/${finding.id}/evidence`),
          api(`/tasks/${this.selectedId}/findings/${finding.id}/retests`),
        ]);
        this.showText(
          `Finding #${finding.id} 详情`,
          JSON.stringify({ finding, evidence, retests }, null, 2),
        );
      } catch (error) {
        this.notify(error.message, true);
      }
    },
    async bindEvidence(id) {
      const snapshotId = window.prompt("输入 32 位证据快照 ID：");
      if (!snapshotId) return;
      this.busy = true;
      try {
        await api(`/tasks/${this.selectedId}/findings/${id}/evidence`, {
          method: "POST",
          body: { snapshot_id: snapshotId.trim(), role: "supporting", note: "Web UI 绑定" },
        });
        this.notify("证据已绑定");
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async createReport() {
      this.busy = true;
      try {
        const report = await api(`/tasks/${this.selectedId}/reports`, { method: "POST", body: {} });
        this.notify(`报告 #${report.id} 已生成`);
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async viewReport(id) {
      try {
        const report = await api(`/tasks/${this.selectedId}/reports/${id}`);
        this.showText(`报告 #${report.id}`, report.content);
      } catch (error) {
        this.notify(error.message, true);
      }
    },
    async downloadReport(id) {
      try {
        const report = await api(`/tasks/${this.selectedId}/reports/${id}`);
        const blob = new Blob([report.content], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `pentora-task-${this.selectedId}-report-${report.id}.md`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (error) {
        this.notify(error.message, true);
      }
    },
    async createArchive() {
      this.busy = true;
      try {
        const result = await api(`/tasks/${this.selectedId}/archive`, { method: "POST", body: {} });
        this.notify(`归档 #${result.archive.id} 已生成`);
        await this.refreshSelected();
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    viewArchive() {
      if (this.archive) this.showJson("归档快照", this.archive.snapshot);
    },
    async createSkill(payload) {
      this.busy = true;
      try {
        await api("/skills", { method: "POST", body: { ...payload, enabled: true } });
        this.skills = await api("/skills");
        this.settingsVersion += 1;
        this.notify("Skill 已保存");
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async createMcp(payload) {
      this.busy = true;
      try {
        await api("/mcp/servers", { method: "POST", body: payload });
        this.mcp = await api("/mcp/servers");
        this.settingsVersion += 1;
        this.notify("MCP Server 已注册");
      } catch (error) {
        this.notify(error.message, true);
      } finally {
        this.busy = false;
      }
    },
    async toggleTool({ key, enabled }) {
      try {
        await api(`/tools/${encodeURIComponent(key)}/status`, { method: "PUT", body: { enabled } });
        await this.loadTools();
        this.notify(`${key} 已${enabled ? "启用" : "停用"}`);
      } catch (error) {
        this.notify(error.message, true);
        await this.loadTools();
      }
    },
    showJson(title, data) {
      this.detail = { open: true, title, content: JSON.stringify(data, null, 2) };
    },
    showText(title, content) {
      this.detail = { open: true, title, content };
    },
  },
};
</script>
