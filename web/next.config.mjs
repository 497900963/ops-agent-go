/**
 * Next.js 配置：纯静态导出。
 *
 * 依据 docs/垂直Agent数据库-SQLite模式.md §打包：
 * - `output: 'export'` → `npm run build` 产出 out/ 纯静态目录（无 Node 服务端）；
 * - 产物由 FastAPI 一个 uvicorn 进程挂载：`/` 走页面、`/opsapi/` 走接口；
 * - 运行期不需要 Node（Node 只在构建时用一次）。
 *
 * trailingSlash: 每个路由导出成 `<route>/index.html`，Starlette StaticFiles(html=True)
 * 直接按目录找 index.html，刷新 /audit/ 不会 404。
 */
/** @type {import('next').NextConfig} */
const nextConfig = {
  output: 'export',
  trailingSlash: true,
  // 静态导出没有图片优化服务端；图片原样输出
  images: { unoptimized: true },
  reactStrictMode: true,
};

export default nextConfig;
