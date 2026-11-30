<template>
  <section class="card">
    <div class="section-head">
      <div><h2>任务报告</h2><p>报告由当前任务、资产、Finding、证据和活动生成</p></div>
      <button class="btn primary" :disabled="busy" @click="$emit('create')">生成报告</button>
    </div>
    <div v-if="reports.length" class="table-wrap">
      <table>
        <thead><tr><th>ID</th><th>格式</th><th>生成时间</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="report in reports" :key="report.id">
            <td>{{ report.id }}</td>
            <td>{{ report.format }}</td>
            <td>{{ formatTime(report.created_at) }}</td>
            <td>
              <div class="row">
                <button class="btn small" @click="$emit('view', report.id)">查看</button>
                <button class="btn small ghost" @click="$emit('download', report.id)">下载</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="empty">还没有报告</div>
  </section>
</template>

<script>
import { formatTime } from "../api";

export default {
  name: "ReportsView",
  props: {
    reports: { type: Array, default: () => [] },
    busy: { type: Boolean, default: false },
  },
  methods: { formatTime },
};
</script>
