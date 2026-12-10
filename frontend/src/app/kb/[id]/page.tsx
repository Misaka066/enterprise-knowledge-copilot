import { redirect } from "next/navigation";

export default async function KnowledgeBaseRedirect({ params }: { params: Promise<{ id: string }> }) {
  redirect(`/kb/${(await params).id}/documents`);
}
