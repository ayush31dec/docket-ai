import { label } from "../format";

const COLOUR: Record<string, string> = {
  grouped: "g", approved: "g", auto_approved: "g", auto_approve: "g", exported: "g", sent: "g",
  awaiting_approval: "y", needs_review: "y", waiting_for_invoice: "y", draft: "y", normal: "n", bulk: "n",
  investigating: "b", processing: "b", grouping: "b", open: "b",
  investigate: "r", human_review: "r", rejected: "r", failed: "r", urgent: "r",
};

export function StatusLabel({ value }: { value: string | null }) {
  return <span className={`tag ${COLOUR[value ?? ""] ?? "n"}`}>{label(value)}</span>;
}
