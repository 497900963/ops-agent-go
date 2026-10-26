/**
 * 品牌标识：三柱 logo + 字标。
 *
 * 这套标记沿用早期版本的启动屏设计（用户 2026-10-26 指定保留，比原来的
 * 方块字「OA」更好看），BootScreen 与侧栏 Brand 共用同一份，避免两处画两样。
 */

export function LogoMark() {
  return (
    <span className="logo-mark" aria-hidden="true">
      <span />
      <span />
      <span />
    </span>
  );
}

export function Logo() {
  return (
    <span className="logo" aria-label="ops-agent">
      <LogoMark />
      <span className="logo-word">
        ops<span>-agent</span>
      </span>
    </span>
  );
}
