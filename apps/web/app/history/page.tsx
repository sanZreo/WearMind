import type { Metadata } from "next";

import { HistoryScreen } from "@/components/history/history-screen";

export const metadata: Metadata = { title: "穿搭历史" };

export default function HistoryPage() {
  return <HistoryScreen />;
}
