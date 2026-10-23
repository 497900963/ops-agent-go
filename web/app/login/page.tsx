"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";

import { apiFetch, ApiError, type SessionUser } from "@/lib/api";

/**
 * 登录页：账号由管理员建（ops-agent create-user），没有注册/OAuth。
 * 依据 docs/垂直Agent数据库-SQLite模式.md §表结构 users 注释。
 * 登录成功由后端下发 HttpOnly session cookie，前端只负责跳回总览。
 */
export default function LoginPage() {
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setPending(true);
    try {
      await apiFetch<{ user: SessionUser }>("/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      router.replace("/");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "登录失败，请稍后再试");
      setPending(false);
    }
  }

  return (
    <div className="auth-wrap">
      <form className="card auth-card" onSubmit={onSubmit}>
        <div className="brand" style={{ padding: 0 }}>
          <span className="brand-mark" aria-hidden="true">
            OA
          </span>
          <span>
            <span className="brand-name">ops-agent</span>
            <br />
            <span className="brand-sub">运维垂直 Agent</span>
          </span>
        </div>

        <div>
          <h1 className="auth-title">登录</h1>
          <p className="auth-sub">账号由管理员创建，没有注册入口。</p>
        </div>

        <label className="field">
          <span className="field-label">用户名</span>
          <input
            className="input"
            name="username"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
            autoFocus
          />
        </label>

        <label className="field">
          <span className="field-label">密码</span>
          <input
            className="input"
            name="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </label>

        {error ? <p className="form-error">{error}</p> : null}

        <button className="btn btn-primary" type="submit" disabled={pending}>
          {pending ? "登录中…" : "登录"}
        </button>
      </form>
    </div>
  );
}
