"use client";

import { useEffect, useState } from "react";

import { Logo } from "./Logo";

/**
 * 启动屏：首屏渲染时盖住页面，等浏览器端挂载完成后淡出。
 *
 * 沿用早期版本的设计（用户 2026-10-26 指定保留）——三柱 logo + 进度条 + 一行提示。
 * 纯静态导出下每个 HTML 都带这一层，所以它是「挂载完成即撤」，不做真实网络探测：
 * 数据是否就绪由各页面自己的空状态/错误态表达（见总览页「暂时读不到」）。
 */
export function BootScreen() {
  const [fading, setFading] = useState(false);
  const [gone, setGone] = useState(false);

  useEffect(() => {
    const fadeTimer = window.setTimeout(() => setFading(true), 520);
    const removeTimer = window.setTimeout(() => setGone(true), 800);
    return () => {
      window.clearTimeout(fadeTimer);
      window.clearTimeout(removeTimer);
    };
  }, []);

  if (gone) return null;

  return (
    <div className="boot-screen" data-fading={fading ? "true" : "false"} aria-hidden="true">
      <div className="boot-mark">
        <Logo />
      </div>
      <div className="boot-bar">
        <span />
      </div>
      <p>正在连接 ops-agent…</p>
    </div>
  );
}
