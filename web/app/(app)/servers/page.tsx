import type { Metadata } from "next";

import { ServersView } from "./ServersView";

export const metadata: Metadata = {
  title: "服务器 · ops-agent",
  description: "纳管与凭证：新增 / 编辑 / 删除服务器，录入凭证。",
};

export default function ServersPage() {
  return <ServersView />;
}
