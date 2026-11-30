<template>
  <div class="grid two">
    <section class="card">
      <div class="section-head">
        <div><h2>归档</h2><p>归档保存任务、探索图、资产、发现和证据 ID</p></div>
        <button class="btn primary" :disabled="busy" @click="$emit('create')">生成归档</button>
      </div>
      <dl v-if="archive" class="kv">
        <dt>归档状态</dt><dd><span class="badge" :class="statusClass(archive.archive.state)">{{ archive.archive.state }}</span></dd>
        <dt>归档时间</dt><dd>{{ formatTime(archive.archive.archived_at) }}</dd>
        <dt>SHA-256</dt><dd class="mono small-text">{{ archive.archive.sha256 }}</dd>
        <dt>节点/边</dt><dd>{{ archive.snapshot.nodes ? archive.snapshot.nodes.length : 0 }} / {{ archive.snapshot.edges ? archive.snapshot.edges.length : 0 }}</dd>
        <dt>资产/发现</dt><dd>{{ archive.snapshot.assets ? archive.snapshot.assets.length : 0 }} / {{ archive.snapshot.findings ? archive.snapshot.findings.length : 0 }}</dd>
      </dl>
      <div v-else class="empty">任务还没有归档</div>
      <div v-if="archive" class="row" style="margin-top:12px">
        <button class="btn" @click="$emit('view')">查看快照 JSON</button>
      </div>
    </section>
    <section class="card">
      <div class="section-head"><h2>通知</h2><span class="small-text">最近 10 条</span></div>
      <div v-if="notifications.length" class="table-wrap">
        <table>
          <thead><tr><th>类型</th><th>标题</th><th>时间</th></tr></thead>
          <tbody>
            <tr v-for="item in notifications" :key="item.id">
              <td>{{ item.kind }}</td><td>{{ item.title }}</td><td>{{ formatTime(item.created_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">暂无通知</div>
    </section>
  </div>
</template>

<script>
import { formatTime, statusClass } from "../api";

export default {
  name: "ArchiveView",
  props: {
    archive: { type: Object, default: null },
    notifications: { type: Array, default: () => [] },
    busy: { type: Boolean, default: false },
  },
  methods: { formatTime, statusClass },
};
</script>
