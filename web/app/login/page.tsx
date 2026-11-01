"use client";

import { useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import { Logo } from "@/components/Logo";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";
import { apiFetch, ApiError, getSetupStatus, type SessionUser } from "@/lib/api";

/**
 * 登录页：账号由管理员建（ops-agent create-user），没有注册 / OAuth。
 * 依据 docs/垂直Agent数据库-SQLite模式.md §表结构 users 注释。
 * 登录成功由后端下发 HttpOnly session cookie，前端随后请求 `GET /opsapi/setup/status`
 * 分流（卡 t_32b83a4d）：`needs_setup=true` 进 `/setup` 向导，否则回总览 `/`。
 *
 * 视觉沿用上游 7442c5a 控制台：左侧品牌叙事（网格底 + 光晕 + 三条卖点），
 * 右侧登录表单（输入槽 + 渐变主按钮）。品牌只有一处画法：LogoMark。
 * 左下的版本号与右上药丸来自 `GET /opsapi/health`（公开接口），失败就显示占位。
 */

type Health = { status: string; service: string; version: string };

const FEATURES: Array<{ icon: "shield" | "bolt" | "lock"; title: string; text: string }> = [
  { icon: "shield", title: "每一步都留痕", text: "命令、审批、结果，完整审计" },
  { icon: "bolt", title: "危险操作先审批", text: "没经你同意，不动手" },
  { icon: "lock", title: "单进程、单文件", text: "SQLite MVP，装完即用" },
];

export default function LoginPage() {
  const router = useRouter();
  const toast = useToast();

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [pending, setPending] = useState(false);
  const [health, setHealth] = useState<Health | null>(null);
  const [healthFailed, setHealthFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    apiFetch<Health>("/health")
      .then((body) => {
        if (!cancelled) setHealth(body);
      })
      .catch(() => {
        if (!cancelled) setHealthFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setPending(true);
    try {
      await apiFetch<{ user: SessionUser }>("/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      // 卡 t_32b83a4d：登录成功后先问后端要不要初始化——needs_setup=true 直接进向导，
      // 否则才进总览。避免先跳 / 再被 (app)/layout 的守卫弹回（少一次闪屏）。
      const setup = await getSetupStatus();
      router.replace(setup.needs_setup ? "/setup/" : "/");
    } catch (err) {
      // 错误文案统一走右上角 toast（卡 t_0b1d548f），不再用弹窗内嵌错误条。
      toast.error(err instanceof ApiError ? err.message : "登录失败，请稍后再试");
      setPending(false);
    }
  }

  return (
    <main className="login-page">
      <section className="login-brand">
        <div className="login-brand-top">
          <Logo />
          <span className="edition-tag">SQLite MVP</span>
        </div>

        <div className="login-copy">
          <span className="eyebrow">OPERATIONS, WITHOUT THE NOISE</span>
          <h1>
            机器都好着，
            <br />
            <span>你才睡得着。</span>
          </h1>
          <p>
            一个安静、可审计的运维控制台。先看总览，再让 Agent
            把排查过程变成一条可回放的时间线；危险操作会停下来等你确认。
          </p>
        </div>

        <div className="login-features">
          {FEATURES.map((feature) => (
            <div className="feature-line" key={feature.title}>
              <span className="feature-icon">
                <Icon name={feature.icon} size={17} />
              </span>
              <div>
                <strong>{feature.title}</strong>
                <small>{feature.text}</small>
              </div>
            </div>
          ))}
        </div>

        <div className="login-brand-foot">
          <span>ops-agent / control plane</span>
          <span className="brand-foot-line" />
          <span>v{health?.version ?? "—"}</span>
        </div>
      </section>

      <section className="login-panel">
        <div className="login-panel-inner">
          <div className="login-panel-top">
            <span
              className={`status-pill ${health ? "is-online" : healthFailed ? "is-offline" : "is-loading"}`}
            >
              <span className="status-dot" aria-hidden="true" />
              {health
                ? `API 在线 · v${health.version}`
                : healthFailed
                  ? "控制面不可达"
                  : "检测中"}
            </span>
            <span className="secure-note">
              <Icon name="lock" size={13} /> 安全会话
            </span>
          </div>

          <div className="login-heading">
            <span className="eyebrow">WELCOME BACK</span>
            <h2>登录控制台</h2>
            <p>账号由管理员创建，没有注册入口。</p>
          </div>

          <form className="login-form" onSubmit={onSubmit}>
            <label className="field">
              <span>用户名</span>
              <div className="input-shell">
                <Icon name="user" size={17} />
                <input
                  autoComplete="username"
                  autoFocus
                  name="username"
                  placeholder="admin"
                  required
                  spellCheck={false}
                  type="text"
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                />
              </div>
            </label>

            <label className="field">
              <span>密码</span>
              <div className="input-shell">
                <Icon name="lock" size={17} />
                <input
                  autoComplete="current-password"
                  name="password"
                  placeholder="输入管理员密码"
                  required
                  type={showPassword ? "text" : "password"}
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                />
                <button
                  aria-label={showPassword ? "隐藏密码" : "显示密码"}
                  className="input-action"
                  onClick={() => setShowPassword((value) => !value)}
                  type="button"
                >
                  <Icon name={showPassword ? "eyeOff" : "eye"} size={17} />
                </button>
              </div>
            </label>

            <button className="primary-button" disabled={pending} type="submit">
              {pending ? <span className="spinner" aria-hidden="true" /> : null}
              <span>{pending ? "正在验证…" : "进入控制台"}</span>
              {!pending ? <Icon name="arrow" size={17} /> : null}
            </button>
          </form>

          <div className="login-footnote">
            <Icon name="lock" size={14} />
            <span>账号由管理员创建 · 登录凭据只以哈希形式存储 · 会话为 HttpOnly cookie</span>
          </div>
        </div>
      </section>
    </main>
  );
}
