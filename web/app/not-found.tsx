import Link from "next/link";

/** 静态导出会把它打成 404.html；FastAPI 侧对未知路径返回该页。 */
export default function NotFound() {
  return (
    <div className="auth-wrap">
      <div className="card auth-card">
        <h1 className="auth-title">页面不存在</h1>
        <p className="auth-sub">链接可能已经变了，回总览看看。</p>
        <Link className="btn" href="/">
          回到总览
        </Link>
      </div>
    </div>
  );
}
