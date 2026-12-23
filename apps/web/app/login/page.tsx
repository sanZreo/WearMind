import type { Metadata } from "next";
import Image from "next/image";

import { LoginForm } from "@/components/login-form";

export const metadata: Metadata = { title: "登录与注册" };

export default function LoginPage() {
  return (
    <div className="wm-entry">
      <div className="wm-entry-art" aria-hidden="true" />
      <section className="wm-entry-panel">
        <Image src="/wm-comic.svg" alt="" width={56} height={49} unoptimized />
        <LoginForm />
        <p className="wm-entry-note">关闭浏览器后会保持登录。使用共用设备时，请在离开前退出。</p>
      </section>
    </div>
  );
}
