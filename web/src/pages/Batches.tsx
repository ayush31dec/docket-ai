import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";
import { api } from "../api";
import { StatusLabel } from "../components/StatusLabel";
import { rupees, when } from "../format";

export function Batches() {
  const [picked, setPicked] = useState<string>();
  const batches = useQuery({ queryKey: ["batches"], queryFn: api.batches, refetchInterval: 5_000 });
  const selected = picked ?? batches.data?.[0]?.id;
  const shipments = useQuery({
    queryKey: ["shipments", selected],
    queryFn: () => api.shipments(selected!),
    enabled: !!selected,
    refetchInterval: 5_000,
  });
  const batch = batches.data?.find((b) => b.id === selected);

  return (
    <>
      <h1>Batches</h1>
      <p className="sub">Refreshes every 5 seconds. Click a batch to see its shipments.</p>
      <div className="card">
        {batches.data?.length === 0 && <p className="muted">No batches yet. Upload some papers first.</p>}
        {!!batches.data?.length && (
          <table>
            <thead>
              <tr><th>Name</th><th>Status</th><th>Priority</th><th>Created by</th><th>Papers</th><th>Created</th></tr>
            </thead>
            <tbody>
              {batches.data.map((b) => (
                <tr key={b.id} className={`click ${b.id === selected ? "sel" : ""}`} onClick={() => setPicked(b.id)}>
                  <td>{b.name}</td>
                  <td><StatusLabel value={b.status} /></td>
                  <td><StatusLabel value={b.priority} /></td>
                  <td>{b.created_by || "-"}</td>
                  <td>{b.papers}</td>
                  <td>{when(b.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {batch && (
        <div className="card">
          <b>Shipments in {batch.name}</b>
          {shipments.data?.length === 0 && <p className="muted">None yet: the papers are still being read.</p>}
          {!!shipments.data?.length && (
            <table>
              <thead>
                <tr><th>PO</th><th>Status</th><th>Route</th><th>Pay</th><th>Debit note</th><th></th></tr>
              </thead>
              <tbody>
                {shipments.data.map((p) => (
                  <tr key={p.id}>
                    <td>{p.po_number || "(no PO found)"}</td>
                    <td><StatusLabel value={p.status} /></td>
                    <td><StatusLabel value={p.route} /></td>
                    <td>{rupees(p.payable_amount)}</td>
                    <td>{rupees(p.debit_note_amount)}</td>
                    <td>{["awaiting_approval", "needs_review"].includes(p.status) && <Link to="/review">Review &rarr;</Link>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </>
  );
}
