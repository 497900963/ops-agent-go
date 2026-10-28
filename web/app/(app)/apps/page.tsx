import type { Metadata } from "next";

import { AppsView } from "./AppsView";

export const metadata: Metadata = {
  title: "业务资产 · ops-agent",
  description: "应用与服务：列表 / 详情 / 依赖录入（机器·服务·中间件）、日志路径、健康地址。",
};

export default function AppsPage() {
  return <AppsView />;
}
