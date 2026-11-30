<template>
  <div class="modal-backdrop" @click.self="$emit('close')">
    <div class="modal wide">
      <div class="modal-head">
        <h2>{{ title }}</h2>
        <button type="button" class="icon-btn" @click="$emit('close')">×</button>
      </div>
      <div class="modal-body">
        <pre>{{ content }}</pre>
      </div>
    </div>
  </div>
</template>

<script>
export default {
  name: "DetailDialog",
  props: {
    title: { type: String, default: "详情" },
    content: { type: String, default: "" },
  },
};
</script>
