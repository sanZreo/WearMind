import type { Metadata } from "next";

import { WardrobeScreen } from "@/components/wardrobe/wardrobe-screen";

export const metadata: Metadata = { title: "衣柜" };

export default function WardrobePage() {
  return <WardrobeScreen />;
}
