import type { Metadata } from "next";
import "./globals.css";
import AppShell from "@/components/app-shell";

export const metadata: Metadata = {
  title: "Enterprise Knowledge Copilot",
  description: "企业级 AI 知识库系统",
  icons: {
    icon: "/favicon.svg",
  },
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="zh-CN" className="font-sans">
      <body>
        <AppShell>{children}</AppShell>
      </body>
    </html>
  );
}
