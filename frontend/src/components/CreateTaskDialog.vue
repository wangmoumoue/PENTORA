<template>
  <div class="modal-backdrop" @click.self="$emit('close')">
    <div class="modal">
      <div class="modal-head">
        <h2>创建实验任务</h2>
        <button type="button" class="icon-btn" @click="$emit('close')">×</button>
      </div>
      <div class="modal-body">
        <div class="form-grid">
          <label>任务名称<input v-model="form.name" placeholder="例如：本地靶场资产发现"></label>
          <label>环境标识<input v-model="form.environment" placeholder="lab"></label>
          <label class="span-2">任务目标<textarea v-model="form.goal" rows="3" placeholder="例如：对本地授权靶场做基础信息收集"></textarea></label>
          <label class="span-2">授权说明<textarea v-model="form.scope" rows="2" placeholder="仅限本地隔离靶场、CTF 或明确授权目标"></textarea></label>
          <label class="span-2">描述<textarea v-model="form.description" rows="2"></textarea></label>
          <label>超时秒数<input v-model.number="form.timeout_seconds" type="number" min="0"></label>
          <label class="row"><input v-model="form.coverage_enabled" type="checkbox"> 覆盖率检查</label>
          <label class="span-2">环境配置 JSON<textarea v-model="form.environment_config" rows="3"></textarea></label>
        </div>
        <p v-if="error" class="badge bad">{{ error }}</p>
        <div class="modal-actions">
          <button type="button" class="btn ghost" @click="$emit('close')">取消</button>
          <button type="button" class="btn primary" :disabled="busy" @click="submit">创建任务</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
export default {
  name: "CreateTaskDialog",
  props: { busy: { type: Boolean, default: false } },
  data() {
    return {
      error: "",
      form: {
        name: "",
        goal: "",
        scope: "authorized local lab",
        description: "",
        environment: "lab",
        environment_config: "{}",
        timeout_seconds: 0,
        coverage_enabled: true,
      },
    };
  },
  methods: {
    submit() {
      this.error = "";
      if (!this.form.goal.trim()) {
        this.error = "任务目标不能为空";
        return;
      }
      if (!this.form.scope.trim()) {
        this.error = "授权说明不能为空";
        return;
      }
      let config = {};
      try {
        config = JSON.parse(this.form.environment_config || "{}");
      } catch {
        this.error = "环境配置必须是合法 JSON";
        return;
      }
      this.$emit("create", {
        name: this.form.name.trim(),
        goal: this.form.goal.trim(),
        scope: this.form.scope.trim(),
        description: this.form.description,
        environment: this.form.environment.trim() || "lab",
        environment_config: config,
        timeout_seconds: Number(this.form.timeout_seconds || 0),
        coverage_enabled: this.form.coverage_enabled,
      });
    },
  },
};
</script>
