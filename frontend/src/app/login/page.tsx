"use client";

import { FormEvent, useState } from "react";
import { useRouter } from "next/navigation";
import { login } from "@/lib/api/domains/auth";
import { useAppSession } from "@/components/app-session-provider";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { BrandMark } from "@/components/ui/brand-mark";
import { IconButton } from "@/components/ui/icon";

function safeNextPath(requestedNext: string): string {
  if (!requestedNext || requestedNext.includes("\\") || !requestedNext.startsWith("/") || requestedNext.startsWith("//")) {
    return "/";
  }

  try {
    const target = new URL(requestedNext, window.location.origin);
    if (target.origin !== window.location.origin) return "/";
    return `${target.pathname}${target.search}${target.hash}`;
  } catch {
    return "/";
  }
}

export default function LoginPage() {
  const router = useRouter();
  const { refreshSession } = useAppSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [passwordVisible, setPasswordVisible] = useState(false);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setLoading(true);
    try {
      await login(email, password);
      await refreshSession();
      const requestedNext = new URLSearchParams(window.location.search).get("next") ?? "";
      router.push(safeNextPath(requestedNext));
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setLoading(false);
    }
  }

  return (
    <main className="auth-page">
      <div className="w-full max-w-[24rem] rounded-xl border border-slate-200/90 bg-white p-7 shadow-card sm:p-8">
        <div className="mb-7">
          <BrandMark size="lg" />
          <h1 className="mt-4 text-[22px] font-semibold leading-7 text-slate-950">登录 Enterprise Knowledge</h1>
        </div>
        <form onSubmit={handleSubmit} className="space-y-4">
          <Input
            label="电子邮箱"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            placeholder="name@company.com"
            type="email"
            autoComplete="username"
            required
          />
          <div className="flex flex-col gap-1.5">
            <label htmlFor="login-password" className="text-xs font-medium text-slate-700">密码</label>
            <div className="relative">
              <input
                id="login-password"
                aria-label="密码"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                placeholder="请输入密码"
                type={passwordVisible ? "text" : "password"}
                autoComplete="current-password"
                required
                className="h-10 w-full rounded-lg border border-slate-300 bg-white pl-3 pr-11 text-sm text-slate-950 placeholder:text-slate-500 transition-[border-color,box-shadow] duration-150 hover:border-slate-400 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none"
              />
              <span className="pointer-events-none absolute inset-y-0 right-1.5 flex items-center">
                <IconButton
                  label={passwordVisible ? "隐藏密码" : "显示密码"}
                  icon={passwordVisible ? "eye-off" : "eye"}
                  className="pointer-events-auto h-8 w-8 rounded-md text-slate-500"
                  onClick={() => setPasswordVisible((visible) => !visible)}
                />
              </span>
            </div>
          </div>
          {error ? <Alert variant="error" className="text-xs">{error}</Alert> : null}
          <Button type="submit" loading={loading} className="mt-2 w-full">登录</Button>
        </form>
      </div>
    </main>
  );
}
