// One function per backend route. The browser only talks to /api/*, which app/ui/server.py forwards to the API.
import type { Batch, Email, Pack, PackDetail, Priority, Role, UploadResult } from "./types";

export class ApiError extends Error {}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api${path}`, init);
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(`${res.status}: ${body.detail ?? "request refused"}`);
  return body as T;
}

const who = (actor: string, role: Role) => `actor=${encodeURIComponent(actor || "unknown")}&role=${role}`;
const post = (body?: unknown): RequestInit => ({
  method: "POST",
  headers: { "content-type": "application/json" },
  body: body === undefined ? undefined : JSON.stringify(body),
});

export const api = {
  batches: () => call<Batch[]>("/batches"),
  shipments: (batchId: string) => call<Pack[]>(`/batches/${batchId}/shipments`),
  packs: (statuses: string[]) => call<Pack[]>(`/packs?status=${statuses.join(",")}`),
  pack: (id: string) => call<PackDetail>(`/packs/${id}`),
  outbox: () => call<Email[]>("/outbox"),

  upload: (files: File[], priority: Priority, username: string) => {
    const form = new FormData();
    files.forEach((f) => form.append("files", f));
    return call<UploadResult>(`/batches?priority=${priority}&username=${encodeURIComponent(username)}`, {
      method: "POST",
      body: form,
    });
  },
  // The agent proposed something: approve or reject every action it is holding.
  decideActions: (pack: PackDetail, type: "approve" | "reject", actor: string, role: Role) =>
    call(`/packs/${pack.id}/decisions?${who(actor, role)}`, post({
      decisions: pack.actions.filter((a) => a.status === "pending").map((a) => ({ action_id: a.id, type })),
    })),
  // No agent proposal (needs_review): a person decides directly.
  manualDecision: (id: string, decision: "approve" | "reject", actor: string, role: Role) =>
    call(`/packs/${id}/manual-decision?${who(actor, role)}`, post({ decision })),
  exportApproved: (actor: string, role: Role) =>
    call<{ export_id: string; exported: number }>(`/exports?${who(actor, role)}`, post()),
};
