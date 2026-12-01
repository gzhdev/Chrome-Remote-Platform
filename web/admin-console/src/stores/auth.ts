import { defineStore } from "pinia";
import { rbpApi, setFallbackCsrfToken, type SessionOut } from "@/api/client";

export type PrincipalRole = "platform_admin" | "project_admin" | "operator";

export interface NavItem {
  path: string;
  label: string;
  requiredRoles?: PrincipalRole[];
  requiredScopes?: string[];
}

export const ALL_NAV_ITEMS: NavItem[] = [
  { path: "/nodes", label: "Nodes", requiredRoles: ["platform_admin"], requiredScopes: ["admin:nodes"] },
  {
    path: "/instances",
    label: "Instances",
    requiredRoles: ["platform_admin", "project_admin"],
    requiredScopes: ["admin:instances"],
  },
  { path: "/leases", label: "Leases & Queue" },
  { path: "/profiles", label: "Profiles & ACL" },
  {
    path: "/iam",
    label: "Principals & Keys",
    requiredRoles: ["platform_admin"],
    requiredScopes: ["admin:principals"],
  },
  {
    path: "/audit",
    label: "Audit Events",
    requiredRoles: ["platform_admin", "project_admin"],
    requiredScopes: ["admin:audit"],
  },
];

export function canAccessMeta(
  session: SessionOut | null,
  requiredRoles?: PrincipalRole[],
  requiredScopes?: string[],
): boolean {
  if (!session) return false;
  if (requiredRoles && !requiredRoles.includes(session.role)) {
    return false;
  }
  if (requiredScopes && !requiredScopes.every((s) => session.scopes.includes(s))) {
    return false;
  }
  return true;
}

export function computeVisibleNavItems(session: SessionOut | null): NavItem[] {
  if (!session) return [];
  return ALL_NAV_ITEMS.filter((item) =>
    canAccessMeta(session, item.requiredRoles, item.requiredScopes),
  );
}

export const useAuthStore = defineStore("auth", {
  state: (): { session: SessionOut | null; hydrated: boolean } => ({
    session: null,
    hydrated: false,
  }),
  getters: {
    isAuthenticated: (state) => state.session !== null,
    isAdmin: (state) => state.session?.role === "platform_admin",
    visibleNavItems: (state) => computeVisibleNavItems(state.session),
  },
  actions: {
    setSession(session: SessionOut | null) {
      this.session = session;
      this.hydrated = true;
      setFallbackCsrfToken(session?.csrf_token ?? null);
    },
    async hydrate(): Promise<void> {
      if (this.hydrated) return;
      try {
        const s = await rbpApi.getSession();
        this.setSession(s);
      } catch {
        this.setSession(null);
      }
    },
    async loginWithApiKey(apiKey: string): Promise<SessionOut> {
      const s = await rbpApi.login(apiKey);
      this.setSession(s);
      return s;
    },
    async logout(): Promise<void> {
      try {
        await rbpApi.logout();
      } finally {
        this.setSession(null);
      }
    },
  },
});
