import type { Metadata } from "next";

import { LoginForm } from "@/components/login-form";

export const metadata: Metadata = { title: "登录" };

export default function LoginPage() {
  return (
    <div className="mx-auto w-full max-w-md px-5 pt-14 pb-16 sm:pt-20">
      <h1 className="text-2xl font-medium tracking-tight sm:text-3xl">登录 WearMind</h1>
      <p className="mt-2 text-[13px] leading-6 text-stone-500 dark:text-stone-400">
        账号只用于把你的衣柜和别人的分开。登录后即可上传、查看和删除自己的衣物。
      </p>

      <div className="mt-7">
        <LoginForm />
      </div>

      <p className="mt-6 rounded-lg border border-dashed border-stone-300 px-4 py-3 text-[12px] leading-6 text-stone-500 dark:border-stone-700 dark:text-stone-400">
        本版本的会话保存在 <code className="font-mono">HttpOnly</code> Cookie 里，
        关闭浏览器不会自动退出；如需退出请点右上角的「退出」。
      </p>
    </div>
  );
}
