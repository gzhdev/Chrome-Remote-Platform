import { describe, expect, it, vi, beforeEach } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { canAccessMeta, computeVisibleNavItems, useAuthStore } from "@/stores/auth";
import { apiRequest, rbpApi, setFallbackCsrfToken, setUnauthorizedHandler } from "@/api/client";

describe("Admin Console RBAC & CSRF client", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    setFallbackCsrfToken(null);
    setUnauthorizedHandler(null);
  });

  it("hides admin menus and blocks admin routes when signed in as operator", () => {
    const operatorSession = {
      principal_id: "op-1",
      name: "operator-user",
      role: "operator" as const,
      scopes: ["browser:acquire", "browser:screenshot", "profile:read", "profile:create"],
      csrf_token: "csrf-op",
    };
    const items = computeVisibleNavItems(operatorSession).map((i) => i.path);
    expect(items).toEqual(["/leases", "/profiles"]);
    expect(items).not.toContain("/nodes");
    expect(items).not.toContain("/instances");
    expect(items).not.toContain("/iam");
    expect(items).not.toContain("/audit");

    expect(canAccessMeta(operatorSession, ["platform_admin"], ["admin:nodes"])).toBe(false);
    expect(canAccessMeta(operatorSession, ["platform_admin", "project_admin"], ["admin:audit"])).toBe(
      false,
    );
  });

  it("shows full navigation for platform_admin and scoped menus for project_admin", () => {
    const projectAdmin = {
      principal_id: "pa-1",
      name: "proj-admin",
      role: "project_admin" as const,
      scopes: ["admin:instances", "admin:leases", "admin:audit", "profile:admin"],
      csrf_token: "csrf-pa",
    };
    expect(computeVisibleNavItems(projectAdmin).map((i) => i.path)).toEqual([
      "/instances",
      "/leases",
      "/profiles",
      "/audit",
    ]);

    const platformAdmin = {
      principal_id: "adm-1",
      name: "root-admin",
      role: "platform_admin" as const,
      scopes: ["admin:nodes", "admin:instances", "admin:leases", "admin:principals", "admin:audit"],
      csrf_token: "csrf-adm",
    };
    expect(computeVisibleNavItems(platformAdmin).map((i) => i.path)).toEqual([
      "/nodes",
      "/instances",
      "/leases",
      "/profiles",
      "/iam",
      "/audit",
    ]);
  });

  it("attaches X-CSRF-Token on mutating requests after login", async () => {
    const fetchMock = vi.fn().mockImplementation(async () =>
      new Response(
        JSON.stringify({
          principal_id: "adm-1",
          name: "admin",
          role: "platform_admin",
          scopes: ["admin:nodes"],
          csrf_token: "csrf-token-xyz",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    const auth = useAuthStore();
    await auth.loginWithApiKey("rbp_test_admin_key");

    await apiRequest("/api/v1/nodes/n1/drain", { method: "POST" });
    const secondCallInit = fetchMock.mock.calls[1][1] as RequestInit;
    const hdrs = secondCallInit.headers as Headers;
    expect(hdrs.get("X-CSRF-Token")).toBe("csrf-token-xyz");
    expect(secondCallInit.credentials).toBe("include");
  });

  it("sends required confirm/reason parameters and cursor query strings", async () => {
    const fetchMock = vi.fn().mockImplementation(async () =>
      new Response(JSON.stringify({ items: [], next_cursor: null }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await rbpApi.listInstances({ node_id: "n1", cursor: "cur1", limit: 10 });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/instances?node_id=n1&limit=10&cursor=cur1");

    await rbpApi.listLeases({ state: "ACTIVE", cursor: "cur2", limit: 20 });
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/leases?state=ACTIVE&limit=20&cursor=cur2");

    await rbpApi.listAcquisitions({ cursor: "cur3", limit: 5 });
    expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/acquisition-requests?limit=5&cursor=cur3");

    await rbpApi.deleteProfile("prof-1", "prof-1");
    expect(fetchMock.mock.calls[3][0]).toBe("/api/v1/profiles/prof-1?confirm=prof-1");

    await rbpApi.stopInstance("inst-1", "maintenance");
    expect(fetchMock.mock.calls[4][0]).toBe("/api/v1/instances/inst-1?reason=maintenance");

    await rbpApi.drainNode("node-1", "patching");
    expect(fetchMock.mock.calls[5][0]).toBe("/api/v1/nodes/node-1/drain");
    expect(fetchMock.mock.calls[5][1].body).toBe(JSON.stringify({ reason: "patching" }));

    await rbpApi.forceFenceLease("lease-1", "hung worker");
    expect(fetchMock.mock.calls[6][0]).toBe("/api/v1/leases/lease-1/force-fence");
    expect(fetchMock.mock.calls[6][1].body).toBe(JSON.stringify({ reason: "hung worker" }));
  });

  it("triggers unauthorized handler on 401 for non-login requests but preserves login 401 errors", async () => {
    const onUnauth = vi.fn();
    setUnauthorizedHandler(onUnauth);
    const fetchMock = vi.fn().mockImplementation(async () =>
      new Response(
        JSON.stringify({ error: { code: "UNAUTHENTICATED", message: "Session expired" } }),
        { status: 401, headers: { "content-type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(rbpApi.login("bad-key")).rejects.toThrow("Session expired");
    expect(onUnauth).not.toHaveBeenCalled();

    await expect(rbpApi.listNodes()).rejects.toThrow("Session expired");
    expect(onUnauth).toHaveBeenCalledTimes(1);
  });
});
