import type { Metadata } from "next";

import { SettingsView } from "./SettingsView";

export const metadata: Metadata = {
  title: "模型配置 · ops-agent",
  description: "全局模型池：可配多套模型，同一时刻单选启用。",
};

export default function SettingsPage() {
  return <SettingsView />;
}
