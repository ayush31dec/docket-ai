import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link } from "react-router";
import { api } from "../api";
import { useIdentity } from "../identity";
import type { Priority } from "../types";

const CHOICES: { value: Priority; title: string; hint: string }[] = [
  { value: "normal", title: "Normal", hint: "Default" },
  { value: "urgent", title: "Urgent", hint: "Jumps the queue" },
  { value: "bulk", title: "Bulk", hint: "Runs when workers are idle" },
];

export function Upload() {
  const { username } = useIdentity();
  const qc = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [files, setFiles] = useState<File[]>([]);
  const [priority, setPriority] = useState<Priority>("normal");
  const send = useMutation({
    mutationFn: () => api.upload(files, priority, username),
    onSuccess: () => {
      setFiles([]);
      qc.invalidateQueries({ queryKey: ["batches"] });
    },
  });

  return (
    <>
      <h1>Upload papers</h1>
      <p className="sub">Drop invoices, POs and goods receipts. Each paper is read, checked and matched.</p>
      <div className="card">
        <div
          className="drop"
          onClick={() => input.current?.click()}
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault();
            setFiles([...e.dataTransfer.files]);
          }}
        >
          Drop files here &nbsp;or&nbsp; <b>Browse</b>
          <input ref={input} type="file" multiple hidden onChange={(e) => setFiles([...(e.target.files ?? [])])} />
        </div>
        {files.length > 0 && (
          <p className="muted">{files.length} file(s) ready: {files.map((f) => f.name).join(", ")}</p>
        )}

        <div className="lbl">How fast?</div>
        <div className="radio">
          {CHOICES.map((c) => (
            <label key={c.value} className={priority === c.value ? "on" : ""}>
              <input type="radio" name="priority" checked={priority === c.value} onChange={() => setPriority(c.value)} />
              <b>{c.title}</b>
              <small>{c.hint}</small>
            </label>
          ))}
        </div>

        <button disabled={!files.length || send.isPending} onClick={() => send.mutate()}>
          {send.isPending ? "Uploading..." : "Upload and process"}
        </button>
        {!username && <p className="muted">Tip: enter your name in the sidebar so the batch shows who created it.</p>}
        {send.isSuccess && (
          <p className="ok">
            &#10004; {send.data.accepted} new
            {send.data.duplicate_files.length > 0 && `, ${send.data.duplicate_files.length} already seen`}.{" "}
            <Link to="/batches">View batches &rarr;</Link>
          </p>
        )}
        {send.isError && <p className="err">{send.error.message}</p>}
      </div>
    </>
  );
}
