import type { Metadata } from "next";

import { UsersView } from "./UsersView";

export const metadata: Metadata = {
  title: "用户 · ops-agent",
  description: "建号 / 改角色 / 重置密码 / 删号（admin only）。",
};

export default function UsersPage() {
  return <UsersView />;
}
