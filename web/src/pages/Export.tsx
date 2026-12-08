import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { StatusLabel } from "../components/StatusLabel";
import { useIdentity } from "../identity";

export function Export() {
  const { username, role } = useIdentity();
  const qc = useQueryClient();
  const outbox = useQuery({ queryKey: ["outbox"], queryFn: api.outbox, refetchInterval: 5_000 });
  const run = useMutation({
    mutationFn: () => api.exportApproved(username, role),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["packs"] }),
  });

  return (
    <>
      <h1>Export to ERP</h1>
      <p className="sub">Records each approved invoice as exported, once. Nothing is sent anywhere.</p>
      <div className="card">
        <button disabled={run.isPending} onClick={() => run.mutate()}>Export approved</button>
        {run.isSuccess && <p className="ok">&#10004; Exported {run.data.exported} invoice(s).</p>}
        {run.isError && <p className="err">{run.error.message}</p>}
      </div>
      <div className="card">
        <b>Drafted supplier emails</b> <span className="muted">(written by the agent, never sent)</span>
        {outbox.data?.length === 0 && <p className="muted">None yet.</p>}
        {!!outbox.data?.length && (
          <table>
            <thead><tr><th>Pack</th><th>To</th><th>Subject</th><th>Body</th><th>Status</th></tr></thead>
            <tbody>
              {outbox.data.map((e) => (
                <tr key={e.id}>
                  <td>{e.pack_id.slice(0, 8)}</td><td>{e.to}</td><td>{e.subject}</td>
                  <td className="pre">{e.body}</td><td><StatusLabel value={e.status} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </>
  );
}
