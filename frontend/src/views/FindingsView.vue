<template>
  <section class="card">
    <div class="section-head">
      <div><h2>发现项</h2><p>工具结果只生成 unconfirmed 候选；确认、误报和复测分开记录</p></div>
      <span class="small-text">{{ findings.length }} 项</span>
    </div>
    <div v-if="findings.length" class="table-wrap">
      <table>
        <thead><tr><th>ID</th><th>发现</th><th>状态</th><th>置信度</th><th>摘要</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="finding in findings" :key="finding.id">
            <td>{{ finding.id }}</td>
            <td><strong>{{ finding.name || finding.vulnclass }}</strong><div class="small-text">{{ finding.vulnclass }} · {{ finding.severity || "—" }}</div></td>
            <td>
              <span class="badge" :class="statusClass(finding.status)">{{ finding.status }}</span>
              <div class="small-text"><span class="badge" :class="statusClass(finding.verification_status)">{{ finding.verification_status }}</span></div>
            </td>
            <td>{{ finding.confidence }}</td>
            <td>{{ finding.summary || "—" }}</td>
            <td>
              <div class="row">
                <button v-if="canVerify(finding)" class="btn small" @click="$emit('verify', { id: finding.id, decision: 'confirmed' })">确认</button>
                <button v-if="canVerify(finding)" class="btn small danger" @click="$emit('verify', { id: finding.id, decision: 'false_positive' })">误报</button>
                <button v-if="canVerify(finding)" class="btn small ghost" @click="$emit('verify', { id: finding.id, decision: 'inconclusive' })">不确定</button>
                <button class="btn small" @click="$emit('retest', finding.id)">复测</button>
                <button class="btn small ghost" @click="$emit('evidence', finding.id)">证据</button>
                <button class="btn small ghost" @click="$emit('detail', finding)">详情</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="empty">还没有发现项</div>
  </section>
</template>

<script>
import { statusClass } from "../api";

export default {
  name: "FindingsView",
  props: { findings: { type: Array, default: () => [] } },
  methods: {
    statusClass,
    canVerify(finding) {
      return !["confirmed", "false_positive"].includes(finding.status);
    },
  },
};
</script>
