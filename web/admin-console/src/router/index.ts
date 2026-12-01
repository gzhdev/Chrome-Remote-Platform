import { createRouter, createWebHistory, type RouteMeta } from "vue-router";
import { canAccessMeta, useAuthStore, type PrincipalRole } from "@/stores/auth";

interface RbpRouteMeta extends RouteMeta {
  public?: boolean;
  requiredRoles?: PrincipalRole[];
  requiredScopes?: string[];
}

export const router = createRouter({
  history: createWebHistory("/console/"),
  routes: [
    {
      path: "/",
      redirect: () => {
        const auth = useAuthStore();
        if (!auth.session) return "/login";
        if (auth.session.role === "platform_admin") return "/nodes";
        if (auth.session.role === "project_admin") return "/instances";
        return "/leases";
      },
    },
    {
      path: "/login",
      name: "login",
      meta: { public: true } satisfies RbpRouteMeta,
      component: () => import("@/views/LoginView.vue"),
    },
    {
      path: "/nodes",
      name: "nodes",
      meta: { requiredRoles: ["platform_admin"], requiredScopes: ["admin:nodes"] } satisfies RbpRouteMeta,
      component: () => import("@/views/NodesView.vue"),
    },
    {
      path: "/nodes/:id",
      name: "node-detail",
      meta: { requiredRoles: ["platform_admin"], requiredScopes: ["admin:nodes"] } satisfies RbpRouteMeta,
      component: () => import("@/views/NodeDetailView.vue"),
    },
    {
      path: "/instances",
      name: "instances",
      meta: {
        requiredRoles: ["platform_admin", "project_admin"],
        requiredScopes: ["admin:instances"],
      } satisfies RbpRouteMeta,
      component: () => import("@/views/InstancesView.vue"),
    },
    {
      path: "/instances/:id",
      name: "instance-detail",
      meta: {
        requiredRoles: ["platform_admin", "project_admin"],
        requiredScopes: ["admin:instances"],
      } satisfies RbpRouteMeta,
      component: () => import("@/views/InstanceDetailView.vue"),
    },
    {
      path: "/leases",
      name: "leases",
      component: () => import("@/views/LeasesView.vue"),
    },
    {
      path: "/profiles",
      name: "profiles",
      component: () => import("@/views/ProfilesView.vue"),
    },
    {
      path: "/iam",
      name: "iam",
      meta: { requiredRoles: ["platform_admin"], requiredScopes: ["admin:principals"] } satisfies RbpRouteMeta,
      component: () => import("@/views/IamView.vue"),
    },
    {
      path: "/audit",
      name: "audit",
      meta: {
        requiredRoles: ["platform_admin", "project_admin"],
        requiredScopes: ["admin:audit"],
      } satisfies RbpRouteMeta,
      component: () => import("@/views/AuditView.vue"),
    },
  ],
});

router.beforeEach(async (to) => {
  const auth = useAuthStore();
  if (!auth.hydrated) {
    await auth.hydrate();
  }
  const meta = to.meta as RbpRouteMeta;
  if (meta.public) {
    if (to.path === "/login" && auth.session) {
      return auth.session.role === "platform_admin" ? "/nodes" : "/leases";
    }
    return true;
  }
  if (!auth.session) {
    return { path: "/login", query: { next: to.fullPath } };
  }
  if (!canAccessMeta(auth.session, meta.requiredRoles, meta.requiredScopes)) {
    return "/leases";
  }
  return true;
});
