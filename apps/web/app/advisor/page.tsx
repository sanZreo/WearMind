import type { Metadata } from "next";

import { AdvisorScreen } from "@/components/advisor/advisor-screen";

export const metadata: Metadata = { title: "穿搭顾问" };

export default function AdvisorPage() {
  return <AdvisorScreen />;
}
