import type { AuditLog } from "../types";
import { apiGet } from "../transport";

export async function listAuditLogs(token: string): Promise<AuditLog[]> {
  return apiGet<AuditLog[]>("/audit-logs", token);
}
