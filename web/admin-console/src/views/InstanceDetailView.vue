<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { rbpApi, RbpApiError, type CaptureOut, type InstanceOut, type TargetOut } from "@/api/client";

const route = useRoute();
const router = useRouter();
const instanceId = String(route.params.id);

const instance = ref<InstanceOut | null>(null);
const targets = ref<TargetOut[]>([]);
const captures = ref<CaptureOut[]>([]);
const previewUrl = ref<string | null>(null);
const previewOpen = ref(false);

const stopDialogOpen = ref(false);
const stopReason = ref("");
const stopConfirmed = ref(false);
const canSubmitStop = computed(() => stopReason.value.trim().length > 0 && stopConfirmed.value);

function openStopDialog() {
  stopReason.value = "";
  stopConfirmed.value = false;
  stopDialogOpen.value = true;
}

async function submitStop() {
  if (!instance.value || !canSubmitStop.value) return;
  try {
    await rbpApi.stopInstance(instance.value.id, stopReason.value.trim());
    ElMessage.success("Instance stop requested");
    stopDialogOpen.value = false;
    await loadAll();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Stop failed");
  }
}

async function loadAll() {
  try {
    instance.value = await rbpApi.getInstance(instanceId);
    targets.value = await rbpApi.listTargets(instanceId);
    captures.value = await rbpApi.listInstanceCaptures(instanceId);
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Load instance failed");
  }
}

async function captureTarget(targetId: string, fullPage = false) {
  try {
    await rbpApi.takeScreenshot(instanceId, targetId, fullPage);
    ElMessage.success("Screenshot captured");
    captures.value = await rbpApi.listInstanceCaptures(instanceId);
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Screenshot failed");
  }
}

function openPreview(cap: CaptureOut) {
  previewUrl.value = cap.content_url || `/api/v1/captures/${encodeURIComponent(cap.id)}/content`;
  previewOpen.value = true;
}

onMounted(() => {
  void loadAll();
});
</script>

<template>
  <div style="display: flex; flex-direction: column; gap: 16px">
    <el-page-header @back="router.push('/instances')">
      <template #content>Instance Detail: {{ instanceId }}</template>
    </el-page-header>

    <el-card v-if="instance">
      <el-descriptions :column="3" border>
        <el-descriptions-item label="State">{{ instance.state }}</el-descriptions-item>
        <el-descriptions-item label="Node">{{ instance.node_id }}</el-descriptions-item>
        <el-descriptions-item label="Profile">{{ instance.profile_id }}</el-descriptions-item>
        <el-descriptions-item label="Generation">{{ instance.generation }}</el-descriptions-item>
        <el-descriptions-item label="Active Lease">{{ instance.active_lease_id || "-" }}</el-descriptions-item>
        <el-descriptions-item label="Last Error">{{ instance.last_error || "-" }}</el-descriptions-item>
      </el-descriptions>
      <div style="margin-top: 12px; display: flex; gap: 8px">
        <el-button size="small" @click="loadAll">Refresh</el-button>
        <el-button size="small" type="warning" @click="rbpApi.restartInstance(instance.id).then(loadAll)">
          Restart
        </el-button>
        <el-button size="small" type="danger" data-testid="detail-stop-instance-btn" @click="openStopDialog">
          Stop
        </el-button>
      </div>
    </el-card>

    <el-card header="Open Targets">
      <el-table :data="targets" stripe>
        <el-table-column prop="target_id" label="Target ID" min-width="180" />
        <el-table-column prop="type" label="Type" width="100" />
        <el-table-column prop="title" label="Title" min-width="180" />
        <el-table-column prop="url" label="URL" min-width="240" />
        <el-table-column label="Actions" width="220">
          <template #default="{ row }">
            <el-button size="small" type="primary" @click="captureTarget(row.target_id, false)">
              Viewport Shot
            </el-button>
            <el-button size="small" @click="captureTarget(row.target_id, true)">Full Page</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card header="Screenshot Captures History">
      <el-table :data="captures" stripe>
        <el-table-column prop="id" label="Capture ID" min-width="200" />
        <el-table-column prop="state" label="State" width="110" />
        <el-table-column label="Dimensions" width="120">
          <template #default="{ row }">{{ row.width ?? "-" }} x {{ row.height ?? "-" }}</template>
        </el-table-column>
        <el-table-column prop="size_bytes" label="Bytes" width="100" />
        <el-table-column prop="truncated" label="Truncated" width="100" />
        <el-table-column label="Preview" width="120">
          <template #default="{ row }">
            <el-button v-if="row.state === 'COMPLETED'" size="small" @click="openPreview(row)">
              View PNG
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>

  <el-dialog v-model="previewOpen" title="Capture Preview" width="760px">
    <img v-if="previewUrl" :src="previewUrl" alt="Screenshot preview" style="max-width: 100%; border: 1px solid #ddd" />
  </el-dialog>

  <el-dialog v-model="stopDialogOpen" title="Confirm Instance Stop" width="460px">
    <el-form label-position="top">
      <el-form-item label="Stop Reason (required)">
        <el-input
          v-model="stopReason"
          data-testid="detail-stop-reason-input"
          placeholder="Explain why this browser instance is being stopped"
        />
      </el-form-item>
      <el-checkbox v-model="stopConfirmed" data-testid="detail-stop-confirm-checkbox">
        I confirm I want to stop instance {{ instanceId }}.
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="stopDialogOpen = false">Cancel</el-button>
      <el-button
        type="danger"
        data-testid="confirm-detail-stop-btn"
        :disabled="!canSubmitStop"
        @click="submitStop"
      >
        Stop Instance
      </el-button>
    </template>
  </el-dialog>
</template>
