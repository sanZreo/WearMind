import type { Metadata } from "next";

import { ForgotPassword } from "@/components/forgot-password";

export const metadata: Metadata = { title: "找回密码" };

export default function ForgotPasswordPage() {
  return <ForgotPassword />;
}
