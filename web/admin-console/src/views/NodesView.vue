<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { rbpApi, RbpApiError, type EnrollTokenCreateResponse, type NodeOut } from "@/api/client";

const router = useRouter();
const nodes = ref<NodeOut[]>([]);
const loading = ref(false);
const lastUpdated = ref("");

const drainDialogOpen = ref(false);
const drainTargetNode = ref<NodeOut | null>(null);
const drainReason = ref("");
const drainConfirmed = ref(false);
const canSubmitDrain = computed(() => drainReason.value.trim().length > 0 && drainConfirmed.value);

const enrollDialogOpen = ref(false);
const enrollName = ref("");
const enrollTags = ref("");
const createdToken = ref<EnrollTokenCreateResponse | null>(null);

let refreshTimer: ReturnType<typeof setInterval> | null = null;

async function fetchNodes() {
  loading.value = true;
  try {
    nodes.value = await rbpApi.listNodes();
    lastUpdated.value = new Date().toLocaleTimeString();
  } catch (err) {
    if (err instanceof RbpApiError) ElMessage.error(err.message);
  } finally {
    loading.value = false;
  }
}

function handleDrain(node: NodeOut) {
  drainTargetNode.value = node;
  drainReason.value = "";
  drainConfirmed.value = false;
  drainDialogOpen.value = true;
}

async function submitDrain() {
  if (!drainTargetNode.value || !canSubmitDrain.value) return;
  try {
    await rbpApi.drainNode(drainTargetNode.value.id, drainReason.value.trim());
    ElMessage.success(`Node ${drainTargetNode.value.name} drained`);
    drainDialogOpen.value = false;
    await fetchNodes();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Drain failed");
  }
}

async function handleResume(node: NodeOut) {
  try {
    await rbpApi.resumeNode(node.id);
    ElMessage.success(`Node ${node.name} resumed`);
    await fetchNodes();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Resume failed");
  }
}

async function createEnrollToken() {
  const tags = enrollTags.value
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);
  try {
    createdToken.value = await rbpApi.createEnrollToken({
      display_name: enrollName.value.trim() || undefined,
      tags,
      ttl_hours: 24,
    });
    ElMessage.success("Enrollment token created (one-time secret)");
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to create enroll token");
  }
}

onMounted(() => {
  void fetchNodes();
  refreshTimer = setInterval(() => {
    void fetchNodes();
  }, 10000);
});

onUnmounted(() => {
  if (refreshTimer !== null) {
    clearInterval(refreshTimer);
    refreshTimer = null;
  }
});
</script>

<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <div>
          <strong>Nodes</strong>
          <span style="margin-left: 12px; color: #909399; font-size: 12px">
            Auto-refresh every 10s (last: {{ lastUpdated || "-" }})
          </span>
        </div>
        <div style="display: flex; gap: 8px">
          <el-button size="small" data-testid="nodes-refresh-btn" :loading="loading" @click="fetchNodes">
            Refresh
          </el-button>
          <el-button
            size="small"
            type="primary"
            data-testid="open-enroll-token-btn"
            @click="
              createdToken = null;
              enrollDialogOpen = true;
            "
          >
            New Enroll Token
          </el-button>
        </div>
      </div>
    </template>

    <el-table :data="nodes" data-testid="nodes-table" stripe>
      <el-table-column prop="name" label="Name" min-width="140">
        <template #default="{ row }">
          <el-link type="primary" @click="router.push(`/nodes/${row.id}`)">
            {{ row.name }}
          </el-link>
        </template>
      </el-table-column>
      <el-table-column prop="status" label="Status" width="120">
        <template #default="{ row }">
          <el-tag :type="row.status === 'ONLINE' ? 'success' : row.status === 'OFFLINE' ? 'danger' : 'warning'">
            {{ row.status }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="Draining" width="110">
        <template #default="{ row }">
          <el-tag :data-testid="`node-draining-${row.id}`" :type="row.draining ? 'warning' : 'info'">
            {{ row.draining ? "DRAINING" : "ACTIVE" }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="Effective Max" width="120" prop="effective_max_instances" />
      <el-table-column label="CPU %" width="90">
        <template #default="{ row }">{{ row.cpu_percent.toFixed(1) }}%</template>
      </el-table-column>
      <el-table-column label="Free RAM (MB)" width="130" prop="memory_available_mb" />
      <el-table-column label="Free Disk %" width="110">
        <template #default="{ row }">{{ row.disk_free_percent.toFixed(1) }}%</template>
      </el-table-column>
      <el-table-column label="Tags" min-width="150">
        <template #default="{ row }">
          <el-tag v-for="t in row.tags" :key="t" size="small" style="margin-right: 4px">{{ t }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="Actions" width="220">
        <template #default="{ row }">
          <el-button
            v-if="!row.draining"
            size="small"
            type="warning"
            :data-testid="`drain-node-${row.id}`"
            @click="handleDrain(row)"
          >
            Drain
          </el-button>
          <el-button
            v-else
            size="small"
            type="success"
            :data-testid="`resume-node-${row.id}`"
            @click="handleResume(row)"
          >
            Resume
          </el-button>
          <el-button size="small" @click="router.push(`/nodes/${row.id}`)">Detail</el-button>
        </template>
      </el-table-column>
    </el-table>
  </el-card>

  <el-dialog v-model="enrollDialogOpen" title="Create Node Enroll Token" width="480px">
    <el-form label-position="top">
      <el-form-item label="Display Name (optional)">
        <el-input v-model="enrollName" placeholder="e.g. win-node-01" />
      </el-form-item>
      <el-form-item label="Tags (comma-separated)">
        <el-input v-model="enrollTags" placeholder="win10, chrome-stable" />
      </el-form-item>
    </el-form>
    <el-alert
      v-if="createdToken"
      type="success"
      :closable="false"
      title="One-time Enroll Token (copy now, shown only once):"
    >
      <template #default>
        <code data-testid="created-enroll-token" style="word-break: break-all">{{ createdToken.enroll_token }}</code>
      </template>
    </el-alert>
    <template #footer>
      <el-button @click="enrollDialogOpen = false">Close</el-button>
      <el-button type="primary" data-testid="submit-enroll-token" @click="createEnrollToken">
        Generate Token
      </el-button>
    </template>
  </el-dialog>

  <el-dialog v-model="drainDialogOpen" title="Confirm Node Drain" width="460px">
    <el-form label-position="top">
      <el-form-item label="Drain Reason (required)">
        <el-input
          v-model="drainReason"
          data-testid="drain-reason-input"
          placeholder="Explain why this node is being drained"
        />
      </el-form-item>
      <el-checkbox v-model="drainConfirmed" data-testid="drain-confirm-checkbox">
        I confirm I want to drain node {{ drainTargetNode?.name }} from scheduling.
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="drainDialogOpen = false">Cancel</el-button>
      <el-button
        type="warning"
        data-testid="confirm-drain-btn"
        :disabled="!canSubmitDrain"
        @click="submitDrain"
      >
        Drain Node
      </el-button>
    </template>
  </el-dialog>
</template>
