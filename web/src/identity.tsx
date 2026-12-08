// "Who is using the screen": a name (recorded as uploader / approver) and a role (decides what may be approved).
// Kept in localStorage so it survives a refresh. The role rule itself is enforced by the API, not here.
import { createContext, type ReactNode, useContext, useEffect, useState } from "react";
import type { Role } from "./types";

interface Identity {
  username: string;
  role: Role;
  setUsername: (v: string) => void;
  setRole: (v: Role) => void;
}

const Ctx = createContext<Identity>(null!);
export const useIdentity = () => useContext(Ctx);

export function IdentityProvider({ children }: { children: ReactNode }) {
  const [username, setUsername] = useState(() => localStorage.getItem("username") ?? "");
  const [role, setRole] = useState<Role>(() => (localStorage.getItem("role") as Role) ?? "finance_manager");
  useEffect(() => localStorage.setItem("username", username), [username]);
  useEffect(() => localStorage.setItem("role", role), [role]);
  return <Ctx.Provider value={{ username, role, setUsername, setRole }}>{children}</Ctx.Provider>;
}
