<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { rbpApi, RbpApiError, type AcquisitionStatusOut, type LeaseOut } from "@/api/client";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const leases = ref<LeaseOut[]>([]);
const leasesNextCursor = ref<string | null>(null);
const acquisitions = ref<AcquisitionStatusOut[]>([]);
const acqNextCursor = ref<string | null>(null);
const filterState = ref("");

const actionDialogOpen = ref(false);
const actionKind = ref<"revoke" | "force-fence">("revoke");
const targetLease = ref<LeaseOut | null>(null);
const actionReason = ref("");
const actionConfirmed = ref(false);

const canAdminRevoke = computed(
  () =>
    auth.session !== null &&
    (auth.session.role === "platform_admin" || auth.session.role === "project_admin") &&
    auth.session.scopes.includes("admin:leases"),
);

const canSubmitAction = computed(
  () => actionReason.value.trim().length > 0 && actionConfirmed.value,
);

async function loadLeases(append = false) {
  const res = await rbpApi.listLeases({
    state: filterState.value || undefined,
    cursor: append ? leasesNextCursor.value : null,
    limit: 50,
  });
  leases.value = append ? [...leases.value, ...res.items] : res.items;
  leasesNextCursor.value = res.next_cursor ?? null;
}

async function loadAcquisitions(append = false) {
  const res = await rbpApi.listAcquisitions({
    cursor: append ? acqNextCursor.value : null,
    limit: 50,
  });
  acquisitions.value = append ? [...acquisitions.value, ...res.items] : res.items;
  acqNextCursor.value = res.next_cursor ?? null;
}

async function loadAll() {
  try {
    await Promise.all([loadLeases(false), loadAcquisitions(false)]);
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Failed to load leases");
  }
}

async function selfRelease(leaseId: string) {
  try {
    await rbpApi.releaseLease(leaseId);
    ElMessage.success("Lease released");
    await loadAll();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Release failed");
  }
}

function openLeaseActionDialog(lease: LeaseOut, kind: "revoke" | "force-fence") {
  actionKind.value = kind;
  targetLease.value = lease;
  actionReason.value = "";
  actionConfirmed.value = false;
  actionDialogOpen.value = true;
}

async function submitLeaseAction() {
  if (!targetLease.value || !canSubmitAction.value) return;
  const reason = actionReason.value.trim();
  try {
    if (actionKind.value === "force-fence") {
      await rbpApi.forceFenceLease(targetLease.value.id, reason);
      ElMessage.success("Lease force-fenced");
    } else {
      await rbpApi.revokeLease(targetLease.value.id, reason);
      ElMessage.success("Lease revoked");
    }
    actionDialogOpen.value = false;
    await loadAll();
  } catch (err) {
    ElMessage.error(
      err instanceof RbpApiError
        ? err.message
        : actionKind.value === "force-fence"
          ? "Force-fence failed"
          : "Revoke failed",
    );
  }
}

async function cancelAcq(id: string) {
  try {
    await rbpApi.cancelAcquisition(id);
    ElMessage.success("Queued request cancelled");
    await loadAll();
  } catch (err) {
    ElMessage.error(err instanceof RbpApiError ? err.message : "Cancel failed");
  }
}

onMounted(() => {
  void loadAll();
});
</script>

<template>
  <div style="display: flex; flex-direction: column; gap: 16px">
    <el-card>
      <template #header>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <strong>Leases</strong>
          <div style="display: flex; gap: 8px">
            <el-select v-model="filterState" placeholder="State" size="small" clearable style="width: 140px">
              <el-option label="ACTIVE" value="ACTIVE" />
              <el-option label="GRACE" value="GRACE" />
              <el-option label="REVOKING" value="REVOKING" />
              <el-option label="RELEASED" value="RELEASED" />
            </el-select>
            <el-button size="small" type="primary" @click="loadAll">Refresh</el-button>
          </div>
        </div>
      </template>

      <el-table :data="leases" data-testid="leases-table" stripe>
        <el-table-column prop="id" label="Lease ID" min-width="200" />
        <el-table-column prop="state" label="State" width="110" />
        <el-table-column prop="node_id" label="Node" width="150" />
        <el-table-column prop="profile_id" label="Profile" min-width="180" />
        <el-table-column prop="principal_id" label="Principal" min-width="150" />
        <el-table-column prop="revoke_reason" label="Reason" min-width="130" />
        <el-table-column label="Actions" width="260">
          <template #default="{ row }">
            <el-button
              v-if="auth.session && row.principal_id === auth.session.principal_id && (row.state === 'ACTIVE' || row.state === 'GRACE')"
              size="small"
              :data-testid="`release-lease-${row.id}`"
              @click="selfRelease(row.id)"
            >
              Release
            </el-button>
            <el-button
              v-if="canAdminRevoke && (row.state === 'ACTIVE' || row.state === 'GRACE')"
              size="small"
              type="danger"
              :data-testid="`revoke-lease-${row.id}`"
              @click="openLeaseActionDialog(row, 'revoke')"
            >
              Revoke
            </el-button>
            <el-button
              v-if="canAdminRevoke && row.state === 'REVOKING'"
              size="small"
              type="warning"
              :data-testid="`force-fence-lease-${row.id}`"
              @click="openLeaseActionDialog(row, 'force-fence')"
            >
              Force Fence
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div v-if="leasesNextCursor" style="margin-top: 12px; display: flex; justify-content: center">
        <el-button size="small" data-testid="leases-load-more-btn" @click="loadLeases(true)">
          Load More
        </el-button>
      </div>
    </el-card>

    <el-card header="Queued Acquisition Requests">
      <el-table :data="acquisitions" stripe>
        <el-table-column prop="id" label="Request ID" min-width="200" />
        <el-table-column prop="state" label="State" width="120" />
        <el-table-column prop="deadline_at" label="Deadline" min-width="180" />
        <el-table-column prop="error_code" label="Error" width="160" />
        <el-table-column label="Actions" width="120">
          <template #default="{ row }">
            <el-button
              v-if="row.state === 'WAITING'"
              size="small"
              type="danger"
              @click="cancelAcq(row.id)"
            >
              Cancel
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div v-if="acqNextCursor" style="margin-top: 12px; display: flex; justify-content: center">
        <el-button size="small" data-testid="acquisitions-load-more-btn" @click="loadAcquisitions(true)">
          Load More
        </el-button>
      </div>
    </el-card>
  </div>

  <el-dialog
    v-model="actionDialogOpen"
    :title="actionKind === 'force-fence' ? 'Confirm Force Fence' : 'Confirm Lease Revocation'"
    width="460px"
  >
    <el-form label-position="top">
      <el-form-item
        :label="actionKind === 'force-fence' ? 'Force-Fence Reason (required)' : 'Revocation Reason (required)'"
      >
        <el-input
          v-model="actionReason"
          data-testid="revoke-reason-input"
          :placeholder="
            actionKind === 'force-fence'
              ? 'Explain why this lease is being force-fenced'
              : 'Explain why this active lease is being revoked'
          "
        />
      </el-form-item>
      <el-checkbox v-model="actionConfirmed" data-testid="revoke-confirm-checkbox">
        {{
          actionKind === "force-fence"
            ? "I confirm I want to force-fence this revoking lease now."
            : "I confirm I want to forcibly close this browser lease immediately."
        }}
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="actionDialogOpen = false">Cancel</el-button>
      <el-button
        type="danger"
        data-testid="confirm-revoke-btn"
        :disabled="!canSubmitAction"
        @click="submitLeaseAction"
      >
        {{ actionKind === "force-fence" ? "Force Fence Lease" : "Revoke Lease" }}
      </el-button>
    </template>
  </el-dialog>
</template>
