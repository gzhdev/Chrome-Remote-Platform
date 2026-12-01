<script setup lang="ts">
import { onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { rbpApi, RbpApiError, type AuditEventListResponse } from "@/api/client";

type AuditItem = AuditEventListResponse["items"][number];

const items = ref<AuditItem[]>([]);
const nextCursor = ref<string | null>(null);
const filterAction = ref("");
const filterResourceType = ref("");
const filterResult = ref("");
const filterActorId = ref("");

async function loadEvents(append = false) {
  try {
    const res = await rbpApi.listAuditEvents({
      action: filterAction.value.trim() || undefined,
      resource_type: filterResourceType.value.trim() || undefined,
      result: filterResult.value || undefined,
      actor_id: filterActorId.value.trim() || undefined,
      cursor: append ? nextCursor.value : null,
      limit: 50,
    });
    items.value = append ? [...items.value, ...res.items] : res.items;
    nextCursor.value = res.next_cursor ?? null;
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to load audit events");
  }
}

onMounted(() => {
  void loadEvents(false);
});
</script>

<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px">
        <strong>Audit Events (Hash-Chained)</strong>
        <div style="display: flex; gap: 8px">
          <el-input v-model="filterAction" placeholder="Action (e.g. node.drain)" size="small" style="width: 170px" />
          <el-input v-model="filterResourceType" placeholder="Resource type" size="small" style="width: 140px" />
          <el-input v-model="filterActorId" placeholder="Actor ID" size="small" style="width: 150px" />
          <el-select v-model="filterResult" placeholder="Result" size="small" clearable style="width: 120px">
            <el-option label="success" value="success" />
            <el-option label="denied" value="denied" />
            <el-option label="failed" value="failed" />
          </el-select>
          <el-button size="small" type="primary" @click="loadEvents(false)">Filter</el-button>
        </div>
      </div>
    </template>

    <el-table :data="items" stripe>
      <el-table-column prop="seq" label="Seq" width="80" />
      <el-table-column prop="occurred_at" label="Time" min-width="180" />
      <el-table-column prop="action" label="Action" min-width="150" />
      <el-table-column prop="actor_id" label="Actor" min-width="160" />
      <el-table-column label="Resource" min-width="180">
        <template #default="{ row }">{{ row.resource_type }} / {{ row.resource_id }}</template>
      </el-table-column>
      <el-table-column prop="result" label="Result" width="100" />
      <el-table-column prop="reason" label="Reason" min-width="140" />
    </el-table>

    <div v-if="nextCursor" style="margin-top: 12px; display: flex; justify-content: center">
      <el-button size="small" @click="loadEvents(true)">Load More</el-button>
    </div>
  </el-card>
</template>
