# ADR 0001: Fail-closed document ingestion governance

- Status: Accepted
- Date: 2026-07-27

## Context

Parser success does not imply searchable content is complete, attributable, or
safe. Provider failures and low-quality revisions must not replace a working
index, while degraded output still needs an auditable review path.

## Decision

1. Governance is fail-closed. A hard quality or redaction failure cannot call
   Contextualizer, Embedding, Graph extraction, or current-version promotion.
2. Degraded output is redacted and persisted first as non-searchable candidate
   Chunks. Owner/admin approval resumes indexing; the decision is immutable.
3. A Knowledge Base is one permission domain. Document/Chunk ACLs require a
   separate design.
4. Original bytes stay inside the trusted parsing boundary. Remote providers
   receive only redacted text.
5. Version promotion is atomic and happens only after the new index is complete;
   the previous current version remains available on every other outcome.
6. Database evolution is additive and forward-only. Historical indexed versions
   are `unassessed`, not retroactively labelled `passed`.

## Consequences

- Candidate storage and review queues can grow and require operational alerts.
- Real antivirus, encrypted storage, anonymized benchmarks, and staging fault
  injection remain release gates.
- ClamAV, Presidio, and Docling are evaluated independently and require explicit
  dependency/service-change authorization before production adoption.
