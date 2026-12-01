<script setup lang="ts">
import { onMounted, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  rbpApi,
  RbpApiError,
  type ApiKeyCreatedOut,
  type ApiKeyOut,
  type PrincipalOut,
  type ProjectOut,
} from "@/api/client";

const principals = ref<PrincipalOut[]>([]);
const projects = ref<ProjectOut[]>([]);
const apiKeys = ref<ApiKeyOut[]>([]);

const newPrincipalName = ref("");
const newPrincipalType = ref<"user" | "service_account">("service_account");
const newPrincipalRole = ref<"platform_admin" | "project_admin" | "operator">("operator");

const newProjectName = ref("");
const keyPrincipalId = ref("");
const keyName = ref("automation");
const keyScopes = ref("browser:acquire, browser:screenshot, profile:read, profile:create");
const oneTimeKeyModal = ref<ApiKeyCreatedOut | null>(null);

async function loadAll() {
  try {
    const [ps, prs, ks] = await Promise.all([
      rbpApi.listPrincipals(),
      rbpApi.listProjects(),
      rbpApi.listApiKeys(),
    ]);
    principals.value = ps;
    projects.value = prs;
    apiKeys.value = ks;
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to load IAM data");
  }
}

async function createPrincipal() {
  if (!newPrincipalName.value.trim()) return;
  try {
    const created = await rbpApi.createPrincipal({
      name: newPrincipalName.value.trim(),
      type: newPrincipalType.value,
      role: newPrincipalRole.value,
    });
    keyPrincipalId.value = created.id;
    newPrincipalName.value = "";
    ElMessage.success("Principal created");
    await loadAll();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Create principal failed");
  }
}

async function disablePrincipal(id: string) {
  await ElMessageBox.confirm("Disable principal and revoke all active leases?", "Disable Principal", {
    type: "warning",
  });
  await rbpApi.disablePrincipal(id);
  ElMessage.success("Principal disabled");
  await loadAll();
}

async function createProject() {
  if (!newProjectName.value.trim()) return;
  await rbpApi.createProject({ name: newProjectName.value.trim() });
  newProjectName.value = "";
  ElMessage.success("Project created");
  await loadAll();
}

async function issueApiKey() {
  if (!keyPrincipalId.value.trim()) return;
  const scopes = keyScopes.value
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  try {
    oneTimeKeyModal.value = await rbpApi.createApiKey({
      principal_id: keyPrincipalId.value.trim(),
      name: keyName.value.trim() || "default",
      scopes,
    });
    await loadAll();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Issue API key failed");
  }
}

async function revokeKey(id: string) {
  await rbpApi.revokeApiKey(id);
  ElMessage.success("API key revoked");
  await loadAll();
}

onMounted(() => {
  void loadAll();
});
</script>

<template>
  <div style="display: flex; flex-direction: column; gap: 16px">
    <el-card header="Principals">
      <div style="display: flex; gap: 8px; margin-bottom: 12px">
        <el-input v-model="newPrincipalName" placeholder="Principal name" style="width: 200px" />
        <el-select v-model="newPrincipalType" style="width: 150px">
          <el-option label="user" value="user" />
          <el-option label="service_account" value="service_account" />
        </el-select>
        <el-select v-model="newPrincipalRole" style="width: 160px">
          <el-option label="operator" value="operator" />
          <el-option label="project_admin" value="project_admin" />
          <el-option label="platform_admin" value="platform_admin" />
        </el-select>
        <el-button type="primary" @click="createPrincipal">Create Principal</el-button>
      </div>
      <el-table :data="principals" stripe>
        <el-table-column prop="name" label="Name" width="160" />
        <el-table-column prop="id" label="ID" min-width="200" />
        <el-table-column prop="role" label="Role" width="140" />
        <el-table-column prop="status" label="Status" width="110" />
        <el-table-column label="Actions" width="140">
          <template #default="{ row }">
            <el-button
              v-if="row.status === 'ACTIVE'"
              size="small"
              type="danger"
              @click="disablePrincipal(row.id)"
            >
              Disable
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card header="API Keys (Plaintext Shown Once Only)">
      <div style="display: flex; gap: 8px; margin-bottom: 12px">
        <el-select v-model="keyPrincipalId" placeholder="Select principal" style="width: 240px">
          <el-option v-for="p in principals" :key="p.id" :label="`${p.name} (${p.role})`" :value="p.id" />
        </el-select>
        <el-input v-model="keyName" placeholder="Key name" style="width: 140px" />
        <el-input v-model="keyScopes" placeholder="Scopes comma-separated" style="flex: 1" />
        <el-button type="primary" data-testid="issue-api-key-btn" @click="issueApiKey">Issue Key</el-button>
      </div>
      <el-table :data="apiKeys" stripe>
        <el-table-column prop="name" label="Name" width="150" />
        <el-table-column prop="prefix" label="Prefix" width="120" />
        <el-table-column prop="principal_id" label="Principal ID" min-width="200" />
        <el-table-column prop="revoked_at" label="Revoked At" min-width="180" />
        <el-table-column label="Actions" width="120">
          <template #default="{ row }">
            <el-button v-if="!row.revoked_at" size="small" type="danger" @click="revokeKey(row.id)">
              Revoke
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card header="Projects">
      <div style="display: flex; gap: 8px; margin-bottom: 12px">
        <el-input v-model="newProjectName" placeholder="Project name" style="width: 220px" />
        <el-button type="primary" @click="createProject">Create Project</el-button>
      </div>
      <el-table :data="projects" stripe>
        <el-table-column prop="name" label="Name" width="180" />
        <el-table-column prop="id" label="Project ID" min-width="220" />
        <el-table-column prop="owner_id" label="Owner" min-width="200" />
      </el-table>
    </el-card>
  </div>

  <el-dialog
    :model-value="oneTimeKeyModal !== null"
    title="One-Time API Key Secret"
    width="520px"
    @close="oneTimeKeyModal = null"
  >
    <el-alert
      type="warning"
      :closable="false"
      title="Copy and store this secret safely. It cannot be retrieved again after closing."
      style="margin-bottom: 12px"
    />
    <code data-testid="one-time-api-key" style="word-break: break-all">{{ oneTimeKeyModal?.api_key }}</code>
    <template #footer>
      <el-button type="primary" @click="oneTimeKeyModal = null">Done</el-button>
    </template>
  </el-dialog>
</template>
