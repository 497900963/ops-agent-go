import Link from "next/link";

import { Logo } from "@/components/Logo";
import { Icon } from "@/components/Icon";

/**
 * 静态导出会把它打成 404.html；FastAPI 侧对未知路径返回该页。
 * 复用登录页的「品牌叙事 + 面板」两栏画法，不出现第二种视觉语言。
 */
export default function NotFound() {
  return (
    <main className="login-page">
      <section className="login-brand">
        <div className="login-brand-top">
          <Logo />
          <span className="edition-tag">NOT FOUND</span>
        </div>

        <div className="login-copy">
          <span className="eyebrow">PATH NOT RESOLVED</span>
          <h1>
            这个页面，
            <br />
            <span>不存在。</span>
          </h1>
          <p>链接可能已经变了。所有入口都在左侧导航（窄屏在底部标签栏）里，从总览出发就好。</p>
        </div>
      </section>

      <section className="login-panel">
        <div className="login-panel-inner">
          <div className="login-heading">
            <span className="eyebrow">BACK TO THE CONSOLE</span>
            <h2>回到控制台</h2>
            <p>从总览重新开始，机器状态与告警都在这。</p>
          </div>
          <Link className="primary-button" href="/">
            回到总览
            <Icon name="arrow" size={17} />
          </Link>
        </div>
      </section>
    </main>
  );
}
