<script setup lang="ts">
import { onMounted, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { rbpApi, RbpApiError, type ProfileDetailOut, type ProfileOut } from "@/api/client";

const profiles = ref<ProfileOut[]>([]);
const newName = ref("");
const aclDialogOpen = ref(false);
const selectedProfile = ref<ProfileDetailOut | null>(null);
const aclPrincipalId = ref("");
const aclRole = ref<"user" | "manager">("user");

async function loadProfiles() {
  try {
    profiles.value = await rbpApi.listProfiles();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to load profiles");
  }
}

async function createProfile() {
  if (!newName.value.trim()) return;
  try {
    await rbpApi.createProfile(newName.value.trim());
    newName.value = "";
    ElMessage.success("Profile created");
    await loadProfiles();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Create failed");
  }
}

async function openAcl(id: string) {
  try {
    selectedProfile.value = await rbpApi.getProfile(id);
    aclDialogOpen.value = true;
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Load ACL failed");
  }
}

async function grantAcl() {
  if (!selectedProfile.value || !aclPrincipalId.value.trim()) return;
  const profileId = selectedProfile.value.id;
  try {
    await rbpApi.putProfileAcl(profileId, aclPrincipalId.value.trim(), aclRole.value);
    selectedProfile.value = await rbpApi.getProfile(profileId);
    aclPrincipalId.value = "";
    ElMessage.success("ACL updated");
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Grant ACL failed");
  }
}

async function revokeAcl(principalId: string) {
  if (!selectedProfile.value) return;
  const profileId = selectedProfile.value.id;
  try {
    await rbpApi.deleteProfileAcl(profileId, principalId);
    selectedProfile.value = await rbpApi.getProfile(profileId);
    ElMessage.success("ACL revoked");
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Revoke ACL failed");
  }
}

async function unbindHome(id: string) {
  await ElMessageBox.confirm("Unbind home node for this profile?", "Unbind Home Node", { type: "warning" });
  await rbpApi.unbindProfileHomeNode(id, "console_unbind");
  ElMessage.success("Home node unbound");
  await loadProfiles();
}

async function deleteProf(id: string) {
  try {
    const res = await ElMessageBox.prompt(
      `Type profile ID "${id}" to confirm permanent deletion`,
      "Confirm Delete",
      {
        type: "warning",
        inputPlaceholder: id,
        confirmButtonText: "Delete",
        inputValidator: (val: string) =>
          val && val.trim() === id ? true : "Entered text must match profile ID",
      },
    );
    await rbpApi.deleteProfile(id, res.value.trim());
    ElMessage.success("Profile deleted");
    await loadProfiles();
  } catch (err) {
    if (err === "cancel" || err === "close") return;
    ElMessage.error(err instanceof RbpApiError ? err.message : "Delete failed");
  }
}

onMounted(() => {
  void loadProfiles();
});
</script>

<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <strong>Browser Profiles &amp; ACL</strong>
        <div style="display: flex; gap: 8px">
          <el-input v-model="newName" placeholder="New profile name" size="small" style="width: 200px" />
          <el-button size="small" type="primary" @click="createProfile">Create Profile</el-button>
        </div>
      </div>
    </template>

    <el-table :data="profiles" stripe>
      <el-table-column prop="name" label="Name" min-width="150" />
      <el-table-column prop="id" label="Profile ID" min-width="200" />
      <el-table-column prop="mode" label="Mode" width="110" />
      <el-table-column prop="status" label="Status" width="110" />
      <el-table-column prop="home_node_id" label="Home Node" width="150" />
      <el-table-column label="Actions" width="280">
        <template #default="{ row }">
          <el-button size="small" @click="openAcl(row.id)">ACL</el-button>
          <el-button v-if="row.home_node_id" size="small" type="warning" @click="unbindHome(row.id)">
            Unbind
          </el-button>
          <el-button size="small" type="danger" @click="deleteProf(row.id)">Delete</el-button>
        </template>
      </el-table-column>
    </el-table>
  </el-card>

  <el-dialog v-model="aclDialogOpen" title="Profile Access Control (ACL)" width="540px">
    <div v-if="selectedProfile" style="display: flex; flex-direction: column; gap: 12px">
      <div style="display: flex; gap: 8px">
        <el-input v-model="aclPrincipalId" placeholder="Principal ID" style="flex: 1" />
        <el-select v-model="aclRole" style="width: 120px">
          <el-option label="user" value="user" />
          <el-option label="manager" value="manager" />
        </el-select>
        <el-button type="primary" @click="grantAcl">Grant</el-button>
      </div>
      <el-table :data="selectedProfile.acls" size="small">
        <el-table-column prop="principal_id" label="Principal" />
        <el-table-column prop="role" label="Role" width="100" />
        <el-table-column label="Remove" width="100">
          <template #default="{ row }">
            <el-button size="small" type="danger" @click="revokeAcl(row.principal_id)">Remove</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>
  </el-dialog>
</template>
