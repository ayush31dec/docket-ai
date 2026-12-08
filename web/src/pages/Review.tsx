import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api";
import { StatusLabel } from "../components/StatusLabel";
import { rupees } from "../format";
import { useIdentity } from "../identity";
import type { Pack } from "../types";

const FILTERS = ["awaiting_approval", "needs_review", "investigating", "waiting_for_invoice", "approved", "rejected"];

export function Review() {
  const [shown, setShown] = useState(["awaiting_approval", "needs_review"]);
  const packs = useQuery({
    queryKey: ["packs", shown],
    queryFn: () => api.packs(shown),
    enabled: shown.length > 0,
    refetchInterval: 10_000,
  });
  const toggle = (s: string) => setShown(shown.includes(s) ? shown.filter((x) => x !== s) : [...shown, s]);

  return (
    <>
      <h1>Review queue</h1>
      <p className="sub">Shipments the agents could not settle alone. You decide.</p>
      <div className="filters">
        {FILTERS.map((s) => (
          <button key={s} className={`chip ${shown.includes(s) ? "on" : ""}`} onClick={() => toggle(s)}>
            {s.replaceAll("_", " ")}
          </button>
        ))}
      </div>
      {packs.data?.length === 0 && <p className="muted">Nothing here.</p>}
      {shown.length > 0 && packs.data?.map((p) => <PackCard key={p.id} pack={p} />)}
    </>
  );
}

function PackCard({ pack }: { pack: Pack }) {
  const { username, role } = useIdentity();
  const qc = useQueryClient();
  const canDecide = ["awaiting_approval", "needs_review"].includes(pack.status);
  const detail = useQuery({ queryKey: ["pack", pack.id, pack.status], queryFn: () => api.pack(pack.id) });
  const decide = useMutation({
    mutationFn: (type: "approve" | "reject") =>
      detail.data?.actions.some((a) => a.status === "pending")
        ? api.decideActions(detail.data, type, username, role) // the agent proposed something: decide on it
        : api.manualDecision(pack.id, type, username, role), // no proposal: decide directly
    onSuccess: () => qc.invalidateQueries({ queryKey: ["packs"] }),
  });

  return (
    <div className="card">
      <b>{pack.po_number || "(no PO found)"}</b> &nbsp; <StatusLabel value={pack.status} /> <StatusLabel value={pack.route} />
      &nbsp; Pay <b>{rupees(pack.payable_amount)}</b> &middot; Debit note {rupees(pack.debit_note_amount)}
      {pack.finding && <p><b>Finding:</b> {pack.finding}</p>}
      {detail.data?.actions.filter((a) => a.status === "pending").map((a) => (
        <div key={a.id}>
          <div className="lbl">{a.tool === "draft_supplier_email" ? "Drafted supplier email (not sent)" : "Proposed fix"}</div>
          <div className="quote">
            {a.tool === "draft_supplier_email"
              ? `To: ${a.args.to_address}\nSubject: ${a.args.subject}\n\n${a.args.body}`
              : a.description}
          </div>
        </div>
      ))}
      {canDecide && (
        <>
          <button disabled={decide.isPending} onClick={() => decide.mutate("approve")}>Approve</button>{" "}
          <button className="rej" disabled={decide.isPending} onClick={() => decide.mutate("reject")}>Reject</button>
          {!username && <span className="muted"> &nbsp;Enter your name in the sidebar first (it is recorded).</span>}
        </>
      )}
      {decide.isSuccess && <p className="ok">&#10004; Decision recorded.</p>}
      {decide.isError && <p className="err">{decide.error.message}</p>}
    </div>
  );
}
