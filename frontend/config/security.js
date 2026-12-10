function apiConnectOrigin(apiBase) {
  try {
    const url = new URL(apiBase);
    return url.protocol === "http:" || url.protocol === "https:"
      ? url.origin
      : null;
  } catch {
    return null;
  }
}

function buildContentSecurityPolicy(apiBase, environment = "production") {
  const apiOrigin = apiConnectOrigin(apiBase);
  const connectSources = ["'self'", ...(apiOrigin ? [apiOrigin] : [])];
  const scriptSources = [
    "'self'",
    "'unsafe-inline'",
    ...(environment === "development" ? ["'unsafe-eval'"] : []),
  ];
  return [
    "default-src 'self'",
    `script-src ${scriptSources.join(" ")}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self'",
    `connect-src ${connectSources.join(" ")}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
}

module.exports = { apiConnectOrigin, buildContentSecurityPolicy };
