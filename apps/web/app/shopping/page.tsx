import type { Metadata } from "next";

import { ShoppingScreen } from "@/components/shopping/shopping-screen";

export const metadata: Metadata = { title: "好物推荐" };

export default function ShoppingPage() {
  return <ShoppingScreen />;
}
