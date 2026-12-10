# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in Enterprise Knowledge Copilot, please report it responsibly through GitHub Security Advisories (private vulnerability reporting) instead of opening a public issue. Include reproduction steps, affected endpoints or components, and impact assessment.

## Production Deployment Hardening Checklist

The defaults in `.env.example` are intended strictly for isolated local development and evaluation. Before exposing any deployment to a shared network or the public internet:

1. **Secrets & Authentication**:
   - Set `DEBUG=false`.
   - Replace `JWT_SECRET` with a cryptographically strong random string (at least 32 bytes).
   - Change `ADMIN_EMAIL` and `ADMIN_PASSWORD` from the development defaults.
   - Configure `PROVIDER_CREDENTIALS_ENCRYPTION_KEY` (valid Fernet key) and `AGENT_EXECUTION_ENCRYPTION_KEY`.
2. **CORS & Transport**:
   - Restrict `CORS_ORIGINS` to your exact HTTPS origins.
   - Serve behind TLS (e.g., Caddy/Nginx reverse proxy) so `Secure + HttpOnly + SameSite=Lax` cookies and CSRF protections operate as designed.
3. **Upload & Parsing Boundaries**:
   - Enable `CLAMAV_ENABLED=true` for malware scanning on untrusted uploads.
   - Keep `MINERU_ALLOW_REMOTE=false` and `RAW_DOCUMENT_TRUSTED_BOUNDARY=false` unless the remote parsing or vision endpoint resides inside your trust boundary.
4. **Budget & Guest Demo Controls**:
   - Set explicit platform, workspace, and per-user daily model budgets (`MAX_DAILY_MODEL_COST`, `DEFAULT_USER_DAILY_BUDGET`).
   - If enabling guest Demo (`DEMO_BOOTSTRAP_ENABLED=true`), configure a dedicated `DEMO_PASSWORD` and keep `DEMO_USE_REAL_PROVIDER=false` unless you intend to fund real API usage under per-user budget caps.

See [docs/security.md](docs/security.md) for the full permission matrix, credential handling rules, and security boundaries.
