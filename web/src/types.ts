export type Priority = "urgent" | "normal" | "bulk";
export type Role = "ap_executive" | "finance_manager";

export interface Batch {
  id: string;
  name: string;
  status: string;
  priority: Priority;
  created_by: string;
  papers: number;
  created_at: string;
}

export interface Pack {
  id: string;
  po_number: string | null;
  status: string;
  route: string | null;
  invoice_total: string;
  payable_amount: string;
  debit_note_amount: string;
  finding: string;
}

export interface PendingAction {
  id: number;
  tool: string;
  args: Record<string, unknown>;
  description: string;
  status: string;
}

export interface PackDetail extends Pack {
  actions: PendingAction[];
}

export interface Email {
  id: number;
  pack_id: string;
  to: string;
  subject: string;
  body: string;
  status: string;
}

export interface UploadResult {
  batch_id: string;
  accepted: number;
  duplicate_files: string[];
}
