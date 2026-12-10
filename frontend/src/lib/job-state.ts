import type { IngestJob } from "./api/types";

const activeStatuses = new Set<IngestJob["status"]>(["pending", "running", "cancel_requested"]);

export function isActiveJobStatus(status: IngestJob["status"]) {
  return activeStatuses.has(status);
}

export function mergeJobsPreservingOrder(current: IngestJob[], next: IngestJob[]) {
  const updated = new Map(next.map((job) => [job.id, job]));
  const known = new Set(current.map((job) => job.id));
  return [
    ...current.map((job) => {
      const candidate = updated.get(job.id);
      return candidate && candidate.progress_seq >= job.progress_seq ? candidate : job;
    }),
    ...next.filter((job) => !known.has(job.id)),
  ];
}
