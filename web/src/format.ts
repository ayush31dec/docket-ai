export const rupees = (v: string | number | null) =>
  Number(v ?? 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export const when = (iso: string) => new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

export const label = (s: string | null) => (s ? s.replaceAll("_", " ") : "-");
