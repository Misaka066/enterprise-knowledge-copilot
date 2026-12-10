import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";
import { failureReasons, httpFailure, validateDocumentListResponse, validateStreamResponse } from "./sse-contract.js";

const baseUrl = (__ENV.K6_BASE_URL || "http://127.0.0.1").replace(/\/$/, "");
const email = __ENV.K6_EMAIL || "";
const password = __ENV.K6_PASSWORD || "";
const knowledgeBaseId = __ENV.K6_KB_ID || "";
const readQuestion = __ENV.K6_READ_QUESTION || "查询当前工单状态";
const ragQuestion = __ENV.K6_RAG_QUESTION || "请根据知识库说明 VPN 首次接入要求。";
const duration = __ENV.K6_PROFILE_DURATION || "30m";
const runManifest = __ENV.K6_RUN_MANIFEST ? JSON.parse(open(__ENV.K6_RUN_MANIFEST)) : null;
const externalSse = __ENV.K6_STREAM_DRIVER === "real_sse";
if (__ENV.K6_STREAM_DRIVER && !["buffered", "real_sse"].includes(__ENV.K6_STREAM_DRIVER)) {
  throw new Error("K6_STREAM_DRIVER must be buffered or real_sse");
}
const authStrategy = __ENV.K6_AUTH_STRATEGY || "per_vu";
if (!["per_vu", "per_request", "preauthenticated"].includes(authStrategy)) {
  throw new Error("K6_AUTH_STRATEGY must be per_vu, per_request or preauthenticated");
}
const declaredScope = __ENV.K6_RUN_SCOPE || "unspecified";
const sustained = duration === "30m";
const requiredLoadGate = __ENV.K6_REQUIRE_SUSTAINED_LOAD || "0";
if (!["0", "1"].includes(requiredLoadGate)) {
  throw new Error("K6_REQUIRE_SUSTAINED_LOAD must be 0 or 1");
}
const enforceLoadValidity = sustained || requiredLoadGate === "1";
if (__ENV.K6_HTTP_DEBUG) {
  throw new Error("K6_HTTP_DEBUG is forbidden because HTTP traces can expose credentials");
}
if (!sustained && (__ENV.K6_ALLOW_SHORT_PROFILE !== "1" || declaredScope === "unspecified")) {
  throw new Error("Short profiles require K6_ALLOW_SHORT_PROFILE=1 and an explicit K6_RUN_SCOPE");
}
// per_vu authenticates at first use. The explicit preauthenticated profile
// shares a setup token for API/stream traffic; login pressure remains 50 VUs.
let cachedToken = "";
let setupTokenUsed = false;

function positiveInteger(name, fallback) {
  const value = Number(__ENV[name] || fallback);
  if (!Number.isSafeInteger(value) || value < 1) throw new Error(`${name} must be a positive integer`);
  return value;
}

// The existing variable caps paired iterations: one RAG AND one Agent stream.
const maxStreamIterationsPerVu = positiveInteger("K6_MAX_STREAM_CALLS_PER_VU", 30);
const loginVus = positiveInteger("K6_LOGIN_VUS", 50);
const streamVus = positiveInteger("K6_STREAM_VUS", 10);
const readonlyRate = positiveInteger("K6_READONLY_RPS", 50);
const readonlyPreallocated = positiveInteger("K6_READONLY_PREALLOCATED_VUS", 50);
const readonlyMax = positiveInteger("K6_READONLY_MAX_VUS", 120);

// Legacy field: all buffered RAG responses, including failures. Raw values are
// seconds; never use this or http_req_waiting as token TTFT/final-event timing.
const legacyRagCompletion = new Trend("ekc_rag_completion_seconds");
const ragSuccessCompletion = new Trend("ekc_rag_success_completion_seconds");
const agentSuccessCompletion = new Trend("ekc_agent_success_completion_seconds");
const streamFailures = new Counter("ekc_stream_failures");
const intents = new Counter("ekc_flow_intents");
const attempts = new Counter("ekc_flow_attempts");
const successes = new Counter("ekc_flow_successes");
const failures = new Counter("ekc_flow_failures");
const skips = new Counter("ekc_flow_auth_skips");
const logicalSuccess = new Rate("ekc_flow_logical_success");
const authenticationRequests = new Counter("ekc_auth_requests");
const statusCounts = new Counter("ekc_http_status_counts");
const successDuration = new Trend("ekc_success_duration_seconds");
const failureDuration = new Trend("ekc_failure_duration_seconds");
const activeIterations = new Counter("ekc_stream_active_iterations");
const capSkips = new Counter("ekc_stream_cap_skips");

const flows = externalSse ? ["login", "readonly_api"] : ["login", "readonly_api", "rag", "agent"];
const statuses = ["0", "200", "400", "401", "403", "404", "409", "422", "429", "500", "502", "503", "504", "other"];
const scenarioNames = externalSse ? ["login_users", "readonly_api"] : ["login_users", "rag_and_agent_read", "readonly_api"];
const authSources = [...scenarioNames, "setup"];
const thresholds = {
  http_req_failed: ["rate<0.005"],
  http_req_duration: ["p(95)<20000", "p(99)<45000"],
  ekc_rag_success_completion_seconds: ["p(95)<20", "p(99)<45"],
  ekc_stream_failures: ["count==0"],
};
if (externalSse) {
  delete thresholds.ekc_rag_success_completion_seconds;
  delete thresholds.ekc_stream_failures;
}
// Tagged submetrics must be declared to survive k6's aggregated JSON export.
// count>=0 only retains evidence; it does not add an acceptance gate.
for (const flow of flows) {
  for (const metric of ["ekc_flow_intents", "ekc_flow_attempts", "ekc_flow_failures", "ekc_flow_auth_skips"]) {
    thresholds[`${metric}{flow:${flow}}`] = ["count>=0"];
  }
  // No traffic or a completely failed login path must not produce a green run.
  thresholds[`ekc_flow_successes{flow:${flow}}`] = ["count>0"];
  // HTTP 200 without a token, invalid API bodies and auth skips are business
  // failures even when the built-in http_req_failed metric remains zero.
  thresholds[`ekc_flow_logical_success{flow:${flow}}`] = ["rate>0.995"];
  for (const metric of ["ekc_success_duration_seconds", "ekc_failure_duration_seconds"]) {
    thresholds[`${metric}{flow:${flow}}`] = ["p(95)>=0"];
  }
  for (const reason of failureReasons) {
    thresholds[`ekc_flow_failures{flow:${flow},reason:${reason}}`] = ["count>=0"];
  }
  for (const status of statuses) {
    thresholds[`ekc_http_status_counts{flow:${flow},status:${status}}`] = ["count>=0"];
  }
}
for (const source of authSources) {
  thresholds[`ekc_auth_requests{source:${source}}`] = ["count>=0"];
}
for (const scenario of scenarioNames) {
  thresholds[`iterations{scenario:${scenario}}`] = ["count>=0"];
  thresholds[`dropped_iterations{scenario:${scenario}}`] = ["count>=0"];
}
if (enforceLoadValidity) {
  thresholds.ekc_stream_cap_skips = [{ threshold: "count==0", abortOnFail: true }];
  thresholds.dropped_iterations = [{ threshold: "count==0", abortOnFail: true }];
}

const scenarioProfile = {
  login_users: { executor: "constant-vus", exec: "loginFlow", vus: loginVus, duration },
  rag_and_agent_read: {
    executor: "constant-vus", exec: "ragAndAgentRead", vus: streamVus, duration, gracefulStop: "55s",
  },
  readonly_api: {
    executor: "constant-arrival-rate", exec: "readOnlyApi", rate: readonlyRate, timeUnit: "1s",
    duration, preAllocatedVUs: readonlyPreallocated, maxVUs: readonlyMax,
  },
};

if (externalSse) delete scenarioProfile.rag_and_agent_read;

export const options = {
  scenarios: JSON.parse(JSON.stringify(scenarioProfile)),
  thresholds,
  summaryTrendStats: ["avg", "min", "med", "max", "p(95)", "p(99)"],
};

function recordOutcome(flow, response, result, elapsed) {
  const tags = { flow };
  logicalSuccess.add(result.ok, tags);
  const status = String(response.status);
  statusCounts.add(1, { flow, status: statuses.includes(status) ? status : "other" });
  if (result.ok) {
    successes.add(1, tags);
    successDuration.add(elapsed, tags);
  } else {
    failures.add(1, { flow, reason: result.reason });
    failureDuration.add(elapsed, { flow, reason: result.reason });
  }
  check(response, { [`${flow} succeeds`]: () => result.ok }, tags);
}

function login(source = "login_users") {
  if (!email || !password) throw new Error("K6_EMAIL and K6_PASSWORD are required");
  authenticationRequests.add(1, { source });
  intents.add(1, { flow: "login" });
  attempts.add(1, { flow: "login" });
  const started = Date.now();
  const response = http.post(`${baseUrl}/api/v1/auth/login`, { username: email, password }, {
    // Login also sets browser auth/CSRF cookies. Keep them in a request-local
    // jar so the following Bearer request does not enter the cookie-CSRF path.
    jar: new http.CookieJar(),
    tags: { purpose: "login", flow: "login" }, timeout: "50s", redirects: 0,
  });
  let token = "";
  if (response.status === 200) {
    try { token = response.json("access_token"); } catch (_) { /* classified below */ }
  }
  const ok = typeof token === "string" && token.trim().length > 0 && !response.error_code;
  recordOutcome("login", response, { ok, reason: response.status === 200 && !response.error_code ? "invalid_response" : httpFailure(response) },
    (Date.now() - started) / 1000);
  return ok ? token : "";
}

export function setup() {
  if (authStrategy !== "preauthenticated") return {};
  const token = login("setup");
  if (!token) throw new Error("Preauthenticated profile could not establish its test session");
  return { token };
}

function tokenForIteration(source, setupData) {
  if (authStrategy === "per_request") return login(source);
  if (authStrategy === "preauthenticated" && !setupTokenUsed) {
    cachedToken = setupData?.token || "";
    setupTokenUsed = true;
  }
  if (!cachedToken) cachedToken = login(source);
  return cachedToken;
}

function invalidateToken(response) {
  // Keep this HTTP attempt in the failure denominator. Reauthentication occurs
  // on the next iteration, never as a hidden retry of the failed request.
  if (response.status === 401) cachedToken = "";
}

function recordAuthSkip(flow) {
  skips.add(1, { flow });
  logicalSuccess.add(false, { flow });
}

function authHeaders(token) {
  return { Authorization: `Bearer ${token}`, "Content-Type": "application/json", Accept: "text/event-stream" };
}

export function loginFlow() {
  login();
  sleep(1);
}

function streamRequest(flow, path, question, token) {
  attempts.add(1, { flow });
  const started = Date.now();
  const response = http.post(`${baseUrl}/api/v1/knowledge-bases/${knowledgeBaseId}/${path}`,
    JSON.stringify({ question }), {
      jar: new http.CookieJar(),
      headers: authHeaders(token), tags: { purpose: `${flow}_stream`, flow }, timeout: "50s", redirects: 0,
    });
  const elapsed = (Date.now() - started) / 1000;
  const result = validateStreamResponse(response, flow);
  invalidateToken(response);
  if (flow === "rag") legacyRagCompletion.add(elapsed);
  if (!result.ok) streamFailures.add(1, { flow, reason: result.reason });
  else if (flow === "rag") ragSuccessCompletion.add(elapsed);
  else agentSuccessCompletion.add(elapsed);
  recordOutcome(flow, response, result, elapsed);
}

export function ragAndAgentRead(setupData) {
  if (!knowledgeBaseId) throw new Error("K6_KB_ID is required");
  if (__ITER >= maxStreamIterationsPerVu) {
    capSkips.add(1);
    sleep(5);
    return;
  }
  activeIterations.add(1);
  intents.add(1, { flow: "rag" });
  intents.add(1, { flow: "agent" });
  const token = tokenForIteration("rag_and_agent_read", setupData);
  if (!token) {
    recordAuthSkip("rag");
    recordAuthSkip("agent");
    return;
  }
  streamRequest("rag", "chat", ragQuestion, token);
  streamRequest("agent", "agent-runs", readQuestion, token);
}

export function readOnlyApi(setupData) {
  if (!knowledgeBaseId) throw new Error("K6_KB_ID is required");
  intents.add(1, { flow: "readonly_api" });
  const token = tokenForIteration("readonly_api", setupData);
  if (!token) { recordAuthSkip("readonly_api"); return; }
  attempts.add(1, { flow: "readonly_api" });
  const started = Date.now();
  const response = http.get(`${baseUrl}/api/v1/knowledge-bases/${knowledgeBaseId}/documents`, {
    jar: new http.CookieJar(),
    headers: authHeaders(token), tags: { purpose: "readonly_api", flow: "readonly_api" }, timeout: "50s", redirects: 0,
  });
  invalidateToken(response);
  recordOutcome("readonly_api", response, validateDocumentListResponse(response),
    (Date.now() - started) / 1000);
}

export function handleSummary(data) {
  const count = (name) => data.metrics[name]?.values.count || 0;
  const elapsedSeconds = data.state.testRunDurationMs / 1000;
  const flowReports = {};
  for (const flow of flows) {
    const scheduled = count(`ekc_flow_intents{flow:${flow}}`);
    const attempted = count(`ekc_flow_attempts{flow:${flow}}`);
    const succeeded = count(`ekc_flow_successes{flow:${flow}}`);
    const failed = count(`ekc_flow_failures{flow:${flow}}`);
    flowReports[flow] = {
      logical_operations: scheduled, http_attempted: attempted, succeeded, failed,
      logical_failed: Math.max(0, scheduled - succeeded),
      skipped_login_failed: count(`ekc_flow_auth_skips{flow:${flow}}`),
      unfinished_http_requests: Math.max(0, attempted - succeeded - failed),
      success_rate_per_http_attempt: attempted ? succeeded / attempted : null,
      success_rate_per_logical_operation: scheduled ? succeeded / scheduled : null,
      actual_http_requests_per_second: elapsedSeconds ? attempted / elapsedSeconds : null,
      success_duration_seconds: succeeded ? data.metrics[`ekc_success_duration_seconds{flow:${flow}}`]?.values : null,
      failure_duration_seconds: failed ? data.metrics[`ekc_failure_duration_seconds{flow:${flow}}`]?.values : null,
      failure_reasons: Object.fromEntries(failureReasons.map((reason) =>
        [reason, count(`ekc_flow_failures{flow:${flow},reason:${reason}}`)])),
      http_status_counts: Object.fromEntries(statuses.map((status) =>
        [status, count(`ekc_http_status_counts{flow:${flow},status:${status}}`)])),
    };
  }
  const report = {
    stream_driver: externalSse ? "external_real_sse" : "buffered",
    schema_version: 1, created_at: new Date().toISOString(), run_manifest: runManifest,
    authentication: {
      strategy: authStrategy,
      transport: "bearer_only",
      cookie_jar: "isolated_per_http_request",
      login_pressure_scenario: "always_per_request",
      http_debug_logging: "disabled",
      initial_session: authStrategy === "preauthenticated"
        ? "one setup login shared by API/stream VUs before timed scenarios" : "login within timed scenario",
      login_requests_by_source: Object.fromEntries(authSources.map((source) =>
        [source, count(`ekc_auth_requests{source:${source}}`)])),
      on_401: "record failure, clear VU cache, authenticate on next iteration; no hidden retry",
    },
    load_validity: {
      profile_kind: sustained ? "sustained_30m" : "short_smoke",
      declared_scope: declaredScope,
      sustained_gates_required: enforceLoadValidity,
      cap_exhausted: count("ekc_stream_cap_skips") > 0,
      dropped_iterations: count("dropped_iterations"),
      sustained_gates_passed: count("ekc_stream_cap_skips") === 0
        && count("dropped_iterations") === 0,
      sustained_load_completed: sustained && elapsedSeconds >= 1800
        && count("ekc_flow_intents{flow:readonly_api}") >= readonlyRate * 1800
        && count("ekc_stream_cap_skips") === 0 && count("dropped_iterations") === 0,
      note: sustained
        ? externalSse ? "The full read-only profile requires 30 minutes without dropped iterations; the separate SSE report is required." : "The full profile requires 30 minutes without exhausting the stream cap."
        : "A short smoke profile is not evidence of sustained 30-minute load.",
    },
    timing_contract: {
      successful_stream_duration: "buffered client request start -> response EOF, after SSE success validation; not exact final done or TTFT",
      ekc_rag_completion_seconds: "legacy all-RAG buffered elapsed seconds, includes failures",
      ttft: externalSse ? "measured by the separate performance_streams.py driver" : "not measured by k6; use backend/scripts/measure_streams.py",
    },
    actual: {
      elapsed_seconds_including_graceful_stop: elapsedSeconds,
      http_requests: count("http_reqs"), active_stream_iterations: count("ekc_stream_active_iterations"),
      cap_sleep_iterations: count("ekc_stream_cap_skips"),
      vus_observed: data.metrics.vus?.values || null,
      vus_max: data.metrics.vus_max?.values || null,
      scenarios: Object.fromEntries(scenarioNames.map((scenario) => [scenario, {
        iterations: count(`iterations{scenario:${scenario}}`),
        dropped_iterations: count(`dropped_iterations{scenario:${scenario}}`),
      }])),
    },
    configured_load: scenarioProfile, flows: flowReports,
  };
  const lines = flows.map((flow) => `${flow}: ${flowReports[flow].succeeded}/${flowReports[flow].http_attempted} successful HTTP attempts; ${flowReports[flow].skipped_login_failed} skipped after login failure`);
  const output = { stdout: `${lines.join("\n")}\nAuth strategy: ${authStrategy}; profile: ${report.load_validity.profile_kind}; stream cap exhausted: ${report.load_validity.cap_exhausted}.\n` };
  if (__ENV.K6_FLOW_REPORT) output[__ENV.K6_FLOW_REPORT] = JSON.stringify(report, null, 2);
  return output;
}
