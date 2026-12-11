import type { components } from "./schema";

export type SessionOut = components["schemas"]["SessionOut"];
export type NodeOut = components["schemas"]["NodeOut"];
export type EnrollTokenCreateResponse = components["schemas"]["EnrollTokenCreateResponse"];
export type InstanceOut = components["schemas"]["InstanceOut"];
export type InstanceListResponse = components["schemas"]["InstanceListResponse"];
export type TargetOut = components["schemas"]["TargetOut"];
export type CaptureOut = components["schemas"]["CaptureOut"];
export type LeaseOut = components["schemas"]["LeaseOut"];
export type LeaseListResponse = components["schemas"]["LeaseListResponse"];
export type AcquisitionStatusOut = components["schemas"]["AcquisitionStatusOut"];
export type AcquisitionListResponse = components["schemas"]["AcquisitionListResponse"];
export type ProfileOut = components["schemas"]["ProfileOut"];
export type ProfileAclEntryOut = components["schemas"]["ProfileAclEntryOut"];
export type ProfileDetailOut = components["schemas"]["ProfileDetailOut"];
export type PrincipalOut = components["schemas"]["PrincipalOut"];
export type ProjectOut = components["schemas"]["ProjectOut"];
export type ApiKeyOut = components["schemas"]["ApiKeyOut"];
export type ApiKeyCreatedOut = components["schemas"]["ApiKeyCreatedOut"];
export type AuditEventListResponse = components["schemas"]["AuditEventListResponse"];

export class RbpApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export function readCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const m = document.cookie.match(new RegExp(`(?:^|;\\s*)${escaped}=([^;]*)`));
  return m ? decodeURIComponent(m[1]) : null;
}

let fallbackCsrfToken: string | null = null;
let onUnauthorizedHandler: (() => void) | null = null;

export function setFallbackCsrfToken(token: string | null): void {
  fallbackCsrfToken = token;
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorizedHandler = handler;
}

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export async function apiRequest<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const method = (init.method || "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (MUTATING_METHODS.has(method)) {
    const csrf = readCookie("rbp_csrf") || fallbackCsrfToken;
    if (csrf) {
      headers.set("X-CSRF-Token", csrf);
    }
  }

  const resp = await fetch(path, {
    ...init,
    method,
    headers,
    credentials: "include",
  });

  if (resp.status === 204) {
    return undefined as T;
  }

  let body: unknown = null;
  const contentType = resp.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    body = await resp.json();
  }

  if (!resp.ok) {
    if (resp.status === 401 && !(path === "/api/v1/auth/session" && method === "POST")) {
      setFallbackCsrfToken(null);
      onUnauthorizedHandler?.();
    }
    const errObj =
      body && typeof body === "object" && "error" in body
        ? (body as { error?: { code?: string; message?: string } }).error
        : undefined;
    throw new RbpApiError(
      resp.status,
      errObj?.code || `HTTP_${resp.status}`,
      errObj?.message || `Request failed with status ${resp.status}`,
    );
  }

  return body as T;
}

export const rbpApi = {
  login: (apiKey: string) =>
    apiRequest<SessionOut>("/api/v1/auth/session", {
      method: "POST",
      body: JSON.stringify({ api_key: apiKey }),
    }),
  getSession: () => apiRequest<SessionOut>("/api/v1/auth/session"),
  logout: () => apiRequest<void>("/api/v1/auth/session", { method: "DELETE" }),

  listNodes: () => apiRequest<NodeOut[]>("/api/v1/nodes"),
  getNode: (id: string) => apiRequest<NodeOut>(`/api/v1/nodes/${encodeURIComponent(id)}`),
  drainNode: (id: string, reason: string) =>
    apiRequest<NodeOut>(`/api/v1/nodes/${encodeURIComponent(id)}/drain`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  resumeNode: (id: string) =>
    apiRequest<NodeOut>(`/api/v1/nodes/${encodeURIComponent(id)}/resume`, { method: "POST" }),
  updateNodePolicy: (
    id: string,
    payload: {
      policy_max_instances: number | null;
      cpu_soft_limit_percent: number;
      min_free_memory_mb: number;
    },
  ) =>
    apiRequest<NodeOut>(`/api/v1/nodes/${encodeURIComponent(id)}/policy`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  updateNodeTags: (id: string, tags: string[]) =>
    apiRequest<NodeOut>(`/api/v1/nodes/${encodeURIComponent(id)}/tags`, {
      method: "PUT",
      body: JSON.stringify({ tags }),
    }),
  revokeNodeCredentials: (id: string) =>
    apiRequest<NodeOut>(`/api/v1/nodes/${encodeURIComponent(id)}/credentials/revoke`, {
      method: "POST",
    }),
  createEnrollToken: (payload: { display_name?: string; tags?: string[]; ttl_hours?: number }) =>
    apiRequest<EnrollTokenCreateResponse>("/api/v1/nodes/enroll-tokens", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listInstances: (params?: { node_id?: string; state?: string; limit?: number; cursor?: string | null }) => {
    const qs = new URLSearchParams();
    if (params?.node_id) qs.set("node_id", params.node_id);
    if (params?.state) qs.set("state", params.state);
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.cursor) qs.set("cursor", params.cursor);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return apiRequest<InstanceListResponse>(`/api/v1/instances${suffix}`);
  },
  getInstance: (id: string) => apiRequest<InstanceOut>(`/api/v1/instances/${encodeURIComponent(id)}`),
  stopInstance: (id: string, reason: string) =>
    apiRequest<InstanceOut>(
      `/api/v1/instances/${encodeURIComponent(id)}?reason=${encodeURIComponent(reason)}`,
      { method: "DELETE" },
    ),
  restartInstance: (id: string) =>
    apiRequest<InstanceOut>(`/api/v1/instances/${encodeURIComponent(id)}/restart`, {
      method: "POST",
    }),
  listTargets: (instanceId: string) =>
    apiRequest<TargetOut[]>(`/api/v1/instances/${encodeURIComponent(instanceId)}/targets`),
  listInstanceCaptures: (instanceId: string) =>
    apiRequest<CaptureOut[]>(`/api/v1/instances/${encodeURIComponent(instanceId)}/captures`),
  takeScreenshot: (instanceId: string, targetId: string, fullPage = false) =>
    apiRequest<CaptureOut>(
      `/api/v1/instances/${encodeURIComponent(instanceId)}/targets/${encodeURIComponent(targetId)}/screenshots`,
      {
        method: "POST",
        body: JSON.stringify({ format: "png", full_page: fullPage, max_height_px: 16384 }),
      },
    ),

  listLeases: (params?: { state?: string; limit?: number; cursor?: string | null }) => {
    const qs = new URLSearchParams();
    if (params?.state) qs.set("state", params.state);
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.cursor) qs.set("cursor", params.cursor);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return apiRequest<LeaseListResponse>(`/api/v1/leases${suffix}`);
  },
  releaseLease: (id: string) =>
    apiRequest<LeaseOut>(`/api/v1/leases/${encodeURIComponent(id)}`, { method: "DELETE" }),
  revokeLease: (id: string, reason: string) =>
    apiRequest<LeaseOut>(`/api/v1/leases/${encodeURIComponent(id)}/revoke`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  forceFenceLease: (id: string, reason: string) =>
    apiRequest<LeaseOut>(`/api/v1/leases/${encodeURIComponent(id)}/force-fence`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),

  listAcquisitions: (params?: { limit?: number; cursor?: string | null }) => {
    const qs = new URLSearchParams();
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.cursor) qs.set("cursor", params.cursor);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return apiRequest<AcquisitionListResponse>(`/api/v1/acquisition-requests${suffix}`);
  },
  cancelAcquisition: (id: string) =>
    apiRequest<AcquisitionStatusOut>(`/api/v1/acquisition-requests/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
    }),

  listProfiles: () => apiRequest<ProfileOut[]>("/api/v1/profiles"),
  createProfile: (name: string, projectId?: string | null) =>
    apiRequest<ProfileOut>("/api/v1/profiles", {
      method: "POST",
      body: JSON.stringify({ name, project_id: projectId || null }),
    }),
  getProfile: (id: string) => apiRequest<ProfileDetailOut>(`/api/v1/profiles/${encodeURIComponent(id)}`),
  deleteProfile: (id: string, confirm: string) =>
    apiRequest<ProfileOut>(
      `/api/v1/profiles/${encodeURIComponent(id)}?confirm=${encodeURIComponent(confirm)}`,
      { method: "DELETE" },
    ),
  putProfileAcl: (profileId: string, principalId: string, role: "user" | "manager") =>
    apiRequest<ProfileAclEntryOut>(`/api/v1/profiles/${encodeURIComponent(profileId)}/acl`, {
      method: "PUT",
      body: JSON.stringify({ principal_id: principalId, role }),
    }),
  deleteProfileAcl: (profileId: string, principalId: string) =>
    apiRequest<void>(
      `/api/v1/profiles/${encodeURIComponent(profileId)}/acl/${encodeURIComponent(principalId)}`,
      { method: "DELETE" },
    ),
  unbindProfileHomeNode: (profileId: string, reason: string) =>
    apiRequest<ProfileDetailOut>(
      `/api/v1/profiles/${encodeURIComponent(profileId)}/unbind-home-node`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),

  listPrincipals: () => apiRequest<PrincipalOut[]>("/api/v1/principals"),
  createPrincipal: (payload: {
    name: string;
    type: "user" | "service_account";
    role: "platform_admin" | "project_admin" | "operator";
    max_concurrent_leases?: number | null;
  }) =>
    apiRequest<PrincipalOut>("/api/v1/principals", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  disablePrincipal: (id: string) =>
    apiRequest<PrincipalOut>(`/api/v1/principals/${encodeURIComponent(id)}/disable`, {
      method: "POST",
    }),
  listProjects: () => apiRequest<ProjectOut[]>("/api/v1/projects"),
  createProject: (payload: { name: string; max_concurrent_leases?: number | null }) =>
    apiRequest<ProjectOut>("/api/v1/projects", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  addProjectMember: (projectId: string, principalId: string, role: "project_admin" | "operator") =>
    apiRequest<{ project_id: string; principal_id: string; role: string }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/members`,
      { method: "POST", body: JSON.stringify({ principal_id: principalId, role }) },
    ),
  listApiKeys: (principalId?: string) =>
    apiRequest<ApiKeyOut[]>(
      principalId
        ? `/api/v1/api-keys?principal_id=${encodeURIComponent(principalId)}`
        : "/api/v1/api-keys",
    ),
  createApiKey: (payload: { principal_id: string; name: string; scopes: string[] }) =>
    apiRequest<ApiKeyCreatedOut>("/api/v1/api-keys", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  revokeApiKey: (id: string) =>
    apiRequest<ApiKeyOut>(`/api/v1/api-keys/${encodeURIComponent(id)}/revoke`, { method: "POST" }),

  listAuditEvents: (params: {
    action?: string;
    resource_type?: string;
    actor_id?: string;
    result?: string;
    cursor?: string | null;
    limit?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params.action) qs.set("action", params.action);
    if (params.resource_type) qs.set("resource_type", params.resource_type);
    if (params.actor_id) qs.set("actor_id", params.actor_id);
    if (params.result) qs.set("result", params.result);
    if (params.cursor) qs.set("cursor", params.cursor);
    if (params.limit) qs.set("limit", String(params.limit));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return apiRequest<AuditEventListResponse>(`/api/v1/audit-events${suffix}`);
  },
};
