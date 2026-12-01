<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { rbpApi, RbpApiError, type NodeOut } from "@/api/client";

const route = useRoute();
const router = useRouter();
const nodeId = String(route.params.id);

const node = ref<NodeOut | null>(null);
const policyMax = ref<number>(4);
const cpuSoftLimit = ref<number>(85);
const minFreeMem = ref<number>(2048);
const tagsInput = ref<string>("");

const drainDialogOpen = ref(false);
const drainReason = ref("");
const drainConfirmed = ref(false);
const canSubmitDrain = computed(() => drainReason.value.trim().length > 0 && drainConfirmed.value);

function openDrainDialog() {
  drainReason.value = "";
  drainConfirmed.value = false;
  drainDialogOpen.value = true;
}

async function submitDrain() {
  if (!node.value || !canSubmitDrain.value) return;
  try {
    await rbpApi.drainNode(node.value.id, drainReason.value.trim());
    ElMessage.success(`Node ${node.value.name} drained`);
    drainDialogOpen.value = false;
    await loadNode();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Drain failed");
  }
}

async function loadNode() {
  try {
    const data = await rbpApi.getNode(nodeId);
    node.value = data;
    policyMax.value = data.policy_max_instances ?? data.reported_max_instances;
    cpuSoftLimit.value = data.cpu_soft_limit_percent;
    minFreeMem.value = data.min_free_memory_mb;
    tagsInput.value = data.tags.join(", ");
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to load node");
  }
}

async function savePolicy() {
  try {
    await rbpApi.updateNodePolicy(nodeId, {
      policy_max_instances: policyMax.value,
      cpu_soft_limit_percent: cpuSoftLimit.value,
      min_free_memory_mb: minFreeMem.value,
    });
    ElMessage.success("Policy updated");
    await loadNode();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Update failed");
  }
}

async function saveTags() {
  const tags = tagsInput.value
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);
  try {
    await rbpApi.updateNodeTags(nodeId, tags);
    ElMessage.success("Tags updated");
    await loadNode();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Update tags failed");
  }
}

async function revokeCredentials() {
  await ElMessageBox.confirm(
    `Revoke credentials for node ${nodeId}? Active connection will be disconnected.`,
    "Confirm Credential Revocation",
    { type: "warning" },
  );
  await rbpApi.revokeNodeCredentials(nodeId);
  ElMessage.success("Credentials revoked");
  await loadNode();
}

onMounted(() => {
  void loadNode();
});
</script>

<template>
  <div style="display: flex; flex-direction: column; gap: 16px">
    <el-page-header @back="router.push('/nodes')">
      <template #content>
        <span>Node Detail: {{ node?.name || nodeId }}</span>
      </template>
    </el-page-header>

    <el-card v-if="node">
      <el-descriptions :column="3" border>
        <el-descriptions-item label="Node ID">{{ node.id }}</el-descriptions-item>
        <el-descriptions-item label="Status">{{ node.status }}</el-descriptions-item>
        <el-descriptions-item label="Draining">{{ node.draining ? "YES" : "NO" }}</el-descriptions-item>
        <el-descriptions-item label="Worker Version">{{ node.version || "-" }}</el-descriptions-item>
        <el-descriptions-item label="Chrome Version">{{ node.chrome_version || "-" }}</el-descriptions-item>
        <el-descriptions-item label="Windows Session">
          {{ node.windows_session_id ?? "-" }} ({{ node.windows_username || "-" }})
        </el-descriptions-item>
        <el-descriptions-item label="Connection Epoch">{{ node.connection_epoch }}</el-descriptions-item>
        <el-descriptions-item label="Effective Capacity">
          {{ node.effective_max_instances }} (reported: {{ node.reported_max_instances }})
        </el-descriptions-item>
        <el-descriptions-item label="Last Seen">{{ node.last_seen_at || "-" }}</el-descriptions-item>
      </el-descriptions>

      <div style="margin-top: 16px; display: flex; gap: 8px">
        <el-button v-if="!node.draining" type="warning" @click="openDrainDialog">
          Drain Node
        </el-button>
        <el-button v-else type="success" @click="rbpApi.resumeNode(node.id).then(loadNode)">
          Resume Node
        </el-button>
        <el-button type="danger" @click="revokeCredentials">Revoke Node Credentials</el-button>
      </div>
    </el-card>

    <el-row :gutter="16">
      <el-col :span="12">
        <el-card header="Scheduling Policy">
          <el-form label-position="top">
            <el-form-item label="Policy Max Instances">
              <el-input-number v-model="policyMax" :min="0" :max="64" />
            </el-form-item>
            <el-form-item label="CPU Soft Limit (%)">
              <el-input-number v-model="cpuSoftLimit" :min="10" :max="100" />
            </el-form-item>
            <el-form-item label="Min Free Memory (MB)">
              <el-input-number v-model="minFreeMem" :min="128" :step="256" />
            </el-form-item>
            <el-button type="primary" @click="savePolicy">Save Policy</el-button>
          </el-form>
        </el-card>
      </el-col>
      <el-col :span="12">
        <el-card header="Node Tags">
          <el-form label-position="top">
            <el-form-item label="Tags (comma-separated)">
              <el-input v-model="tagsInput" placeholder="win10, prod" />
            </el-form-item>
            <el-button type="primary" @click="saveTags">Save Tags</el-button>
          </el-form>
        </el-card>
      </el-col>
    </el-row>
  </div>

  <el-dialog v-model="drainDialogOpen" title="Confirm Node Drain" width="460px">
    <el-form label-position="top">
      <el-form-item label="Drain Reason (required)">
        <el-input
          v-model="drainReason"
          data-testid="detail-drain-reason-input"
          placeholder="Explain why this node is being drained"
        />
      </el-form-item>
      <el-checkbox v-model="drainConfirmed" data-testid="detail-drain-confirm-checkbox">
        I confirm I want to drain node {{ node?.name || nodeId }} from scheduling.
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="drainDialogOpen = false">Cancel</el-button>
      <el-button
        type="warning"
        data-testid="confirm-detail-drain-btn"
        :disabled="!canSubmitDrain"
        @click="submitDrain"
      >
        Drain Node
      </el-button>
    </template>
  </el-dialog>
</template>
