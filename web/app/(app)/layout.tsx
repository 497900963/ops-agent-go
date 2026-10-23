import { Brand, SideNav, TabBar } from "@/components/Nav";

/**
 * 应用外壳：桌面左侧固定导航，窄屏隐藏侧栏 + 底部标签栏（设计三原则之二：移动端自适应）。
 * 页面与接口同源：页面在 `/`，数据全走 `/opsapi/`。
 */
export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="shell">
      <aside className="sidebar">
        <Brand />
        <SideNav />
        <div className="sidebar-foot">
          <span>页面 Next.js static export</span>
          <span>接口 /opsapi · 同一进程</span>
        </div>
      </aside>
      <div className="main">
        <header className="topbar">
          <Brand />
        </header>
        {children}
        <TabBar />
      </div>
    </div>
  );
}
