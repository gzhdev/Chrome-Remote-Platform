<script setup lang="ts">
import { ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { RbpApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const route = useRoute();
const router = useRouter();

const apiKey = ref("");
const loading = ref(false);
const errorMsg = ref("");

async function submitLogin() {
  errorMsg.value = "";
  const trimmed = apiKey.value.trim();
  if (!trimmed) {
    errorMsg.value = "API key is required";
    return;
  }
  loading.value = true;
  try {
    const sess = await auth.loginWithApiKey(trimmed);
    apiKey.value = "";
    ElMessage.success(`Signed in as ${sess.name}`);
    const nextPath = typeof route.query.next === "string" ? route.query.next : "/";
    await router.push(nextPath);
  } catch (err) {
    errorMsg.value = err instanceof RbpApiError ? err.message : "Login failed";
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <div style="display: flex; justify-content: center; padding-top: 64px">
    <el-card style="width: 440px">
      <template #header>
        <strong>Sign In to RBP Console</strong>
      </template>
      <el-form label-position="top" @submit.prevent="submitLogin">
        <el-form-item label="API Key (rbp_...)">
          <el-input
            v-model="apiKey"
            data-testid="login-api-key"
            type="password"
            show-password
            placeholder="Paste your rbp_ API key"
            autocomplete="off"
          />
        </el-form-item>
        <el-alert v-if="errorMsg" :title="errorMsg" type="error" :closable="false" style="margin-bottom: 12px" />
        <el-button
          type="primary"
          :loading="loading"
          data-testid="login-submit"
          style="width: 100%"
          @click="submitLogin"
        >
          Sign In
        </el-button>
      </el-form>
    </el-card>
  </div>
</template>
