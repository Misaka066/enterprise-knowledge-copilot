import { redirect } from "next/navigation";

export default async function KnowledgeBaseChatRedirect({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams?: Promise<{ q?: string }>;
}): Promise<never> {
  const search = await searchParams;
  const query = new URLSearchParams({ kb: (await params).id });
  if (search?.q) query.set("q", search.q);
  redirect(`/?${query.toString()}`);
}
