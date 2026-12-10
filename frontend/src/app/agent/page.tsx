import { redirect } from "next/navigation";

export default async function AgentRedirect({
  searchParams,
}: {
  searchParams?: Promise<{ kb?: string; q?: string }>;
}): Promise<never> {
  const search = await searchParams;
  const query = new URLSearchParams();
  if (search?.kb) query.set("kb", search.kb);
  if (search?.q) query.set("q", search.q);
  redirect(`/?${query.toString()}`);
}
