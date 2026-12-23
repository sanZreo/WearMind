import type { Metadata } from "next";
import { AdvisorScreen } from "@/components/advisor/advisor-screen";

export const metadata: Metadata = { title: "全服装搭配" };

export default function OpenAdvisorPage() {
  return <AdvisorScreen mode="free" />;
}
