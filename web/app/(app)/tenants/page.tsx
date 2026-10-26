import type { Metadata } from "next";

import { TenantsView } from "./TenantsView";

export const metadata: Metadata = {
  title: "租户 · ops-agent",
  description: "租户空间管理：新增 / 改名 / 删除（admin only）。",
};

export default function TenantsPage() {
  return <TenantsView />;
}
