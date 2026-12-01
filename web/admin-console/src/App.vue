<script setup lang="ts">
import { useRoute, useRouter } from "vue-router";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const route = useRoute();
const router = useRouter();

async function handleLogout() {
  await auth.logout();
  await router.push("/login");
}
</script>

<template>
  <el-container style="min-height: 100vh">
    <el-aside
      v-if="auth.isAuthenticated"
      width="220px"
      style="border-right: 1px solid #e4e7ed; background: #fafafa"
    >
      <div style="padding: 16px; font-weight: 600; border-bottom: 1px solid #e4e7ed">
        RBP Admin Console
      </div>
      <el-menu
        data-testid="sidebar-menu"
        :default-active="route.path"
        router
        style="border-right: none; background: transparent"
      >
        <el-menu-item
          v-for="item in auth.visibleNavItems"
          :key="item.path"
          :index="item.path"
          :data-testid="`nav-${item.path.slice(1)}`"
        >
          {{ item.label }}
        </el-menu-item>
      </el-menu>
    </el-aside>

    <el-container>
      <el-header
        style="
          display: flex;
          align-items: center;
          justify-content: space-between;
          border-bottom: 1px solid #e4e7ed;
          background: #fff;
        "
      >
        <strong>Remote Browser Pool (RBP) Control Plane</strong>
        <div v-if="auth.session" style="display: flex; align-items: center; gap: 12px">
          <span data-testid="session-identity">{{ auth.session.name }}</span>
          <el-tag size="small" data-testid="session-role">{{ auth.session.role }}</el-tag>
          <el-button size="small" data-testid="logout-btn" @click="handleLogout">Logout</el-button>
        </div>
      </el-header>

      <el-main style="background: #f5f7fa">
        <router-view />
      </el-main>
    </el-container>
  </el-container>
</template>
