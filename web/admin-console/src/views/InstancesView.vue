<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { rbpApi, RbpApiError, type InstanceOut } from "@/api/client";

const router = useRouter();
const instances = ref<InstanceOut[]>([]);
const nextCursor = ref<string | null>(null);
const filterState = ref("");
const filterNodeId = ref("");

const stopDialogOpen = ref(false);
const stopTargetId = ref<string | null>(null);
const stopReason = ref("");
const stopConfirmed = ref(false);
const canSubmitStop = computed(() => stopReason.value.trim().length > 0 && stopConfirmed.value);

async function loadInstances(append = false) {
  try {
    const res = await rbpApi.listInstances({
      state: filterState.value || undefined,
      node_id: filterNodeId.value.trim() || undefined,
      cursor: append ? nextCursor.value : null,
      limit: 50,
    });
    instances.value = append ? [...instances.value, ...res.items] : res.items;
    nextCursor.value = res.next_cursor ?? null;
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to load instances");
  }
}

async function restartInst(id: string) {
  try {
    await rbpApi.restartInstance(id);
    ElMessage.success("Instance restart requested");
    await loadInstances(false);
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Restart failed");
  }
}

function openStopDialog(id: string) {
  stopTargetId.value = id;
  stopReason.value = "";
  stopConfirmed.value = false;
  stopDialogOpen.value = true;
}

async function submitStop() {
  if (!stopTargetId.value || !canSubmitStop.value) return;
  try {
    await rbpApi.stopInstance(stopTargetId.value, stopReason.value.trim());
    ElMessage.success("Instance stop requested");
    stopDialogOpen.value = false;
    await loadInstances(false);
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Stop failed");
  }
}

onMounted(() => {
  void loadInstances(false);
});
</script>

<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <strong>Browser Instances</strong>
        <div style="display: flex; gap: 8px">
          <el-input v-model="filterNodeId" placeholder="Filter by node_id" size="small" style="width: 180px" />
          <el-select v-model="filterState" placeholder="State" size="small" clearable style="width: 140px">
            <el-option label="READY" value="READY" />
            <el-option label="BUSY" value="BUSY" />
            <el-option label="UNHEALTHY" value="UNHEALTHY" />
            <el-option label="STOPPED" value="STOPPED" />
          </el-select>
          <el-button size="small" type="primary" @click="loadInstances(false)">Query</el-button>
        </div>
      </div>
    </template>

    <el-table :data="instances" stripe>
      <el-table-column label="Instance ID" min-width="200">
        <template #default="{ row }">
          <el-link type="primary" @click="router.push(`/instances/${row.id}`)">{{ row.id }}</el-link>
        </template>
      </el-table-column>
      <el-table-column prop="node_id" label="Node" width="160" />
      <el-table-column prop="profile_id" label="Profile" min-width="180" />
      <el-table-column prop="state" label="State" width="120" />
      <el-table-column prop="generation" label="Gen" width="70" />
      <el-table-column prop="active_lease_id" label="Active Lease" min-width="180" />
      <el-table-column label="Actions" width="240">
        <template #default="{ row }">
          <el-button size="small" @click="router.push(`/instances/${row.id}`)">Detail</el-button>
          <el-button size="small" type="warning" @click="restartInst(row.id)">Restart</el-button>
          <el-button size="small" type="danger" @click="openStopDialog(row.id)">Stop</el-button>
        </template>
      </el-table-column>
    </el-table>

    <div v-if="nextCursor" style="margin-top: 12px; display: flex; justify-content: center">
      <el-button size="small" data-testid="instances-load-more-btn" @click="loadInstances(true)">
        Load More
      </el-button>
    </div>
  </el-card>

  <el-dialog v-model="stopDialogOpen" title="Confirm Instance Stop" width="460px">
    <el-form label-position="top">
      <el-form-item label="Stop Reason (required)">
        <el-input
          v-model="stopReason"
          data-testid="stop-instance-reason-input"
          placeholder="Explain why this browser instance is being stopped"
        />
      </el-form-item>
      <el-checkbox v-model="stopConfirmed" data-testid="stop-instance-confirm-checkbox">
        I confirm I want to stop instance {{ stopTargetId }}.
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="stopDialogOpen = false">Cancel</el-button>
      <el-button
        type="danger"
        data-testid="confirm-stop-instance-btn"
        :disabled="!canSubmitStop"
        @click="submitStop"
      >
        Stop Instance
      </el-button>
    </template>
  </el-dialog>
</template>
