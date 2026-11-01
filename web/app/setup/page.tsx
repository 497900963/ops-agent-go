"use client";

/**
 * 首次配置向导（看板卡 t_32b83a4d）：登录后若需要初始化，整站进入向导模式。
 *
 * 三种状态（后端 `GET /opsapi/setup/status` 是唯一数据源，前端不做业务判断）：
 * - `reason="no_tenant"`：还没有任何租户 → 表单只有「租户名称」一个字段（默认「默认租户」）；
 * - `reason="unbound_user"`：已有租户、当前账号未绑定 → 列出已有租户供选择；
 * - `reason="no_environment"`：已绑租户但租户下还没有环境 → 表单只有「环境名称」一个字段
 *   （系统不代建默认环境，名称必须用户提供，默认「默认环境」）。
 *
 * 提交成功 → toast「已创建租户/环境 X」→ 跳 `/`（后端会话已带 tenant_id，不用重新登录）。
 * 视觉沿用登录页那套 `.login-page` / `.login-panel` 卡片风格，不新造组件。
 *
 * 向导模式由路由守卫（(app)/layout.tsx）与 409 全局拦截（lib/api.ts）兜着，
 * 本页只需要渲染三种表单：正常访问业务页会被弹回这里。
 */

import { useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import { Logo } from "@/components/Logo";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";
import {
  ApiError,
  bindSetupTenant,
  createSetupEnvironment,
  createSetupTenant,
  getSetupStatus,
  type SetupStatus,
} from "@/lib/api";

type LoadState = "loading" | "ready" | "error";

const DEFAULT_TENANT_NAME = "默认租户";
const DEFAULT_ENV_NAME = "默认环境";

export default function SetupPage() {
  const router = useRouter();
  const toast = useToast();

  const [loadState, setLoadState] = useState<LoadState>("loading");
  const [loadError, setLoadError] = useState("");
  const [status, setStatus] = useState<SetupStatus | null>(null);
  const [name, setName] = useState(DEFAULT_TENANT_NAME);
  const [envName, setEnvName] = useState(DEFAULT_ENV_NAME);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getSetupStatus()
      .then((body) => {
        if (cancelled) return;
        // 后端说不需要初始化 → 正常进总览（向导不渲染）。
        if (!body.needs_setup) {
          router.replace("/");
          return;
        }
        setStatus(body);
        setLoadState("ready");
      })
      .catch((err) => {
        if (cancelled) return;
        setLoadError(err instanceof ApiError ? err.message : "初始化状态读取失败，请稍后再试");
        setLoadState("error");
      });
    return () => {
      cancelled = true;
    };
  }, [router]);

  async function onCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    try {
      const tenant = await createSetupTenant(name);
      toast.success(`已创建租户 ${tenant.name}`);
      router.replace("/");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "创建租户失败，请稍后再试");
      setPending(false);
    }
  }

  async function onCreateEnvironment(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    try {
      const env = await createSetupEnvironment(envName);
      toast.success(`已创建环境 ${env.name}`);
      router.replace("/");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "创建环境失败，请稍后再试");
      setPending(false);
    }
  }

  async function onSelect(tenantId: number) {
    if (pending) return;
    setPending(true);
    try {
      const tenant = await bindSetupTenant(tenantId);
      toast.success(`已切换到租户 ${tenant.name}`);
      router.replace("/");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "选择租户失败，请稍后再试");
      setPending(false);
    }
  }

  const reason = status?.reason ?? "no_tenant";
  const tenants = status?.tenants ?? [];

  return (
    <main className="login-page">
      <section className="login-brand">
        <div className="login-brand-top">
          <Logo />
          <span className="edition-tag">首次配置</span>
        </div>

        <div className="login-copy">
          <span className="eyebrow">ONE-TIME SETUP</span>
          <h1>
            先建空间，
            <br />
            <span>再开始工作。</span>
          </h1>
          <p>
            还没有就绪。创建第一个租户（或选择一个已有租户），再补一个环境，
            完成之后才能进入总览使用其他功能——这一步只需要做一次。
          </p>
        </div>

        <div className="login-features">
          <div className="feature-line">
            <span className="feature-icon">
              <Icon name="book" size={17} />
            </span>
            <div>
              <strong>租户 = 一个独立空间</strong>
              <small>服务器、排查记录、审计日志都按租户隔离</small>
            </div>
          </div>
          <div className="feature-line">
            <span className="feature-icon">
              <Icon name="shield" size={17} />
            </span>
            <div>
              <strong>会话自动绑定</strong>
              <small>完成后不用重新登录，直接进总览</small>
            </div>
          </div>
        </div>

        <div className="login-brand-foot">
          <span>ops-agent / setup wizard</span>
          <span className="brand-foot-line" />
          <span>一次性</span>
        </div>
      </section>

      <section className="login-panel">
        <div className="login-panel-inner">
          <div className="login-panel-top">
            <span className="status-pill is-online">
              <span className="status-dot" aria-hidden="true" />
              初始化配置
            </span>
            <span className="secure-note">
              <Icon name="lock" size={13} /> 安全会话
            </span>
          </div>

          {loadState === "loading" ? (
            <div className="login-heading">
              <span className="eyebrow">CHECKING</span>
              <h2>正在检查空间…</h2>
              <p>确认当前账号是否需要首次配置。</p>
            </div>
          ) : loadState === "error" ? (
            <div className="login-heading">
              <span className="eyebrow">ERROR</span>
              <h2>初始化状态读取失败</h2>
              <p>{loadError}</p>
            </div>
          ) : reason === "no_tenant" ? (
            <>
              <div className="login-heading">
                <span className="eyebrow">CREATE CUSTOMER</span>
                <h2>创建你的租户</h2>
                <p>还没有任何租户，先创建一个作为开始空间。</p>
              </div>

              <form className="login-form" onSubmit={onCreate}>
                <label className="field">
                  <span>租户名称</span>
                  <div className="input-shell">
                    <Icon name="book" size={17} />
                    <input
                      autoFocus
                      name="name"
                      placeholder={DEFAULT_TENANT_NAME}
                      required
                      spellCheck={false}
                      type="text"
                      value={name}
                      onChange={(event) => setName(event.target.value)}
                    />
                  </div>
                </label>

                <button className="primary-button" disabled={pending} type="submit">
                  {pending ? <span className="spinner" aria-hidden="true" /> : null}
                  <span>{pending ? "正在创建…" : "创建并进入"}</span>
                  {!pending ? <Icon name="arrow" size={17} /> : null}
                </button>
              </form>
            </>
          ) : reason === "no_environment" ? (
            <>
              <div className="login-heading">
                <span className="eyebrow">CREATE ENVIRONMENT</span>
                <h2>创建你的环境</h2>
                <p>租户已就绪，先建第一个环境作为开始空间。</p>
              </div>

              <form className="login-form" onSubmit={onCreateEnvironment}>
                <label className="field">
                  <span>环境名称</span>
                  <div className="input-shell">
                    <Icon name="server" size={17} />
                    <input
                      autoFocus
                      name="envName"
                      placeholder={DEFAULT_ENV_NAME}
                      required
                      spellCheck={false}
                      type="text"
                      value={envName}
                      onChange={(event) => setEnvName(event.target.value)}
                    />
                  </div>
                </label>

                <button className="primary-button" disabled={pending} type="submit">
                  {pending ? <span className="spinner" aria-hidden="true" /> : null}
                  <span>{pending ? "正在创建…" : "创建并进入"}</span>
                  {!pending ? <Icon name="arrow" size={17} /> : null}
                </button>
              </form>
            </>
          ) : (
            <>
              <div className="login-heading">
                <span className="eyebrow">SELECT CUSTOMER</span>
                <h2>选择你的租户</h2>
                <p>当前账号还没有绑定租户，选一个已有的进入。</p>
              </div>

              {tenants.length === 0 ? (
                <p className="setup-empty-hint">暂无可选租户，请联系管理员创建。</p>
              ) : (
                <div className="setup-tenant-list">
                  {tenants.map((tenant) => (
                    <button
                      key={tenant.id}
                      className="setup-tenant-option"
                      disabled={pending}
                      onClick={() => void onSelect(tenant.id)}
                      type="button"
                    >
                      <span className="setup-tenant-orb" aria-hidden="true" />
                      <span className="setup-tenant-copy">
                        <strong>{tenant.name}</strong>
                        <small>租户 #{tenant.id}</small>
                      </span>
                      <Icon name="chevron" size={16} />
                    </button>
                  ))}
                </div>
              )}
            </>
          )}

          <div className="login-footnote">
            <Icon name="lock" size={14} />
            <span>首次配置只做一次 · 完成后整站进入总览 · 会话自动绑定租户</span>
          </div>
        </div>
      </section>
    </main>
  );
}
