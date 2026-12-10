"""应用配置。pydantic-settings 从环境变量 / .env 读取(字段名大小写不敏感)。"""
from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Enterprise Knowledge Copilot"
    debug: bool = True
    environment: str = "development"
    app_version: str = "0.1.0"
    git_sha: str = "unknown"
    metrics_enabled: bool = True
    worker_metrics_port: int = 9101
    worker_job_heartbeat_seconds: int = 15
    worker_stale_job_seconds: int = 120
    # Metrics are intentionally never proxied through the public web server.
    # Docker's private bridge range is included for Prometheus in Compose.
    # 默认仅信任本机回环。/metrics 的信任基于直接 socket 对端 IP,把 Docker
    # 网段放进默认值会让经 docker-proxy/反代进来的外部请求命中信任段。
    # compose 部署需要跨容器抓取时,由 .env 显式加入 172.16.0.0/12。
    metrics_trusted_networks: list[str] = ["127.0.0.1/32", "::1/128"]

    # 数据库 / Redis
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/ekc"
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)
    database_pool_timeout: float = Field(default=30.0, gt=0)
    redis_url: str = "redis://localhost:6379/0"
    chat_turn_lease_seconds: int = 600
    chat_turn_lease_heartbeat_seconds: int = 30
    chat_event_buffer_ttl_seconds: int = 900
    chat_event_buffer_poll_seconds: float = 0.25

    # 鉴权
    jwt_secret: str = "change-me-in-prod"
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "ekc-api"
    jwt_audience: str = "ekc-web"
    access_token_expire_minutes: int = 60 * 24
    auth_cookie_name: str = "ekc_access"
    csrf_cookie_name: str = "ekc_csrf"
    csrf_header_name: str = "X-CSRF-Token"
    # When true, cookie-authenticated unsafe requests must present an Origin
    # or Referer that matches cors_origins. Debug defaults to false so local
    # curl/scripts stay usable; production should keep the safer default.
    csrf_require_origin: bool | None = None
    auth_cookie_secure: bool | None = None
    login_rate_window_seconds: int = 300
    login_rate_account_limit: int = 5
    login_rate_ip_limit: int = 20
    login_lock_seconds: int = 300
    demo_session_expire_minutes: int = 60 * 2
    demo_cleanup_interval_seconds: int = 30 * 60
    demo_bootstrap_enabled: bool = False
    demo_access_enabled: bool | None = None
    # 审批 TTL：pending 审批在此时长后自动过期（由后台清理任务转 expired）。
    approval_ttl_hours: int = 24
    # G-11 / D-11: structured answer traces are kept this long; a trace whose
    # message has a feedback case stays until the case has been closed this long.
    message_trace_retention_days: int = 30
    # Online answer-quality sampling (Q-12, D-08, D-11). Off by default: when on,
    # a daily worker job samples delivered, cited answers and has the offline
    # evaluation judge (``eval_judge_*``, a different model family) score them.
    quality_sampling_enabled: bool = False
    quality_sample_rate: float = 0.01
    quality_sample_daily_cap: int = 20
    # A sample scoring below this on faithfulness or citation support, or
    # judged off-topic, opens a feedback case.
    quality_sample_min_score: float = 0.5
    quality_sample_retention_days: int = 30
    # 后台扫描过期审批的间隔（秒）。
    approval_reaper_interval_seconds: int = 15 * 60
    demo_email: str = "demo@example.com"
    demo_password: str = ""
    # 默认访客 Demo 走离线 dev provider；设为 true 后走工作区真实主备模型与向量模型（受单用户日预算保护）。
    demo_use_real_provider: bool = False
    default_user_daily_budget: float = 5.0
    user_budget_overdraft_percent: float = 20.0

    # 存储
    upload_dir: str = "/data/uploads"
    max_upload_bytes: int = 20 * 1024 * 1024
    max_archive_entries: int = 5000
    max_archive_uncompressed_bytes: int = 100 * 1024 * 1024
    max_archive_compression_ratio: int = 100
    allowed_upload_extensions: list[str] = [
        "pdf",
        "docx",
        "xlsx",
        "csv",
        "md",
        "markdown",
        "txt",
        "png",
        "jpg",
        "jpeg",
        "webp",
    ]
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # 切片 / 摄入
    chunk_max_tokens: int = 500
    chunk_overlap_tokens: int = 80
    embed_batch_size: int = 64

    # LLM provider
    llm_provider: str = "dev"  # dev | openai | ollama
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "dev-llm"
    llm_max_output_tokens: int = 4096
    llm_pricing_mode: str = "catalog"  # catalog | custom
    llm_input_cost_per_million: float = 0.0
    llm_output_cost_per_million: float = 0.0
    llm_catalog_provider_id: str = ""

    # 意图路由独立模型（留空默认沿用主会话 LLM 连接与模型；可单独配置本地 Ollama 或轻量小模型）
    router_provider: str = ""  # ""(继承主模型) | dev | openai | ollama
    router_base_url: str = ""
    router_api_key: str = ""
    router_model: str = ""
    provider_credentials_encryption_key: str = ""
    provider_retry_attempts: int = 3
    provider_retry_base_seconds: float = 0.25
    provider_retry_max_seconds: float = 2.0
    provider_circuit_failure_threshold: int = 5
    provider_circuit_window_seconds: int = 60
    provider_circuit_open_seconds: int = 30
    provider_circuit_max_open_seconds: int = 300
    provider_metadata_health_interval_seconds: int = 60
    provider_metadata_health_timeout_seconds: float = 5.0

    # Release evaluation defaults to a separate judge. The diagnostic CLI can
    # explicitly opt into self-scoring, which cannot pass an independent gate.
    eval_judge_provider: str = ""
    # Optional ready database connection; selects its approved model quote.
    eval_judge_connection_id: str = ""
    release_image_digest: str = ""
    release_source_tree_sha256: str = ""
    eval_judge_base_url: str = ""
    eval_judge_api_key: str = ""
    eval_judge_model: str = ""
    eval_judge_max_output_tokens: int = Field(default=512, ge=256, le=8192)
    eval_structured_reasoning_effort: Literal["low", "medium", "high", "xhigh"] | None = None
    eval_provider_timeout_seconds: float = Field(default=120, ge=1, le=600)
    eval_stream_generate: bool = False
    eval_judge_input_cost_per_million: float = 0.0
    eval_judge_output_cost_per_million: float = 0.0
    # Judge scoring is an offline batch workload, so it can wait much longer than
    # the user-facing provider policy. A gateway blip that outlasts the generic
    # ~4s retry window would otherwise fail the whole strict gate.
    eval_judge_retry_attempts: int = 4
    eval_judge_retry_base_seconds: float = 2.0
    eval_judge_retry_max_seconds: float = 20.0
    eval_max_cost_usd: float = 0.0

    # Embedding provider
    embedding_provider: str = "dev"  # dev | openai | ark_multimodal | ollama | local_bge
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_api_key: str = ""
    embedding_model: str = "dev-embedding"
    embedding_dim: int = 1024  # 必须与所选 embedding 模型维度一致
    embedding_catalog_provider_id: str = ""

    # Reranker
    rerank_provider: str = "none"  # none | dev | api | cohere | openai | local_bge
    rerank_base_url: str = "https://api.openai.com/v1"
    rerank_api_key: str = ""
    rerank_model: str = "bge-reranker-v2-m3"
    rerank_catalog_provider_id: str = ""

    # 外部价格目录只生成待审批候选；模型调用永不直接访问这些地址。
    price_catalog_models_dev_url: str = "https://models.dev/api.json"
    price_catalog_refresh_hours: int = 24
    price_catalog_max_bytes: int = 10 * 1024 * 1024

    # 检索参数
    vector_top_k: int = 30
    keyword_top_k: int = 30
    rrf_k: int = 60
    # 混合检索融合方式(批次四补充组 F):rrf 按名次,convex 按本次查询归一后的分数加权。
    # Batch 4 (2026-09-24): RRF let chunks ranked 6th-8th in both routes push
    # out the vector route's top hit; score-based convex fusion fixed it.
    fusion_method: Literal["rrf", "convex"] = "convex"
    fusion_vector_alpha: float = Field(default=0.7, ge=0.0, le=1.0)
    # 词法与上下文检索增强开关（R-101–R-104 及 arXiv:2611.20455 最佳实践默认值）。
    fts_index_mode: Literal["legacy_contextual", "weighted_clean"] = "weighted_clean"
    keyword_search_mode: Literal["legacy_ts_rank", "bm25_section"] = "bm25_section"
    keyword_section_weight: float = Field(default=0.35, ge=0.0, le=0.8)
    keyword_doc_weight: float = Field(default=0.12, ge=0.0, le=0.3)
    # 2026-12-03 真实 1024d DashScope A/B（n=58）：混合检索下 legacy_excerpt MRR 更高
    # （0.9353 vs 0.9216），纯向量/省 Token 场景可按需切换为 clean_heading。
    embedding_context_mode: Literal["legacy_excerpt", "clean_heading"] = "legacy_excerpt"
    enable_lexical_anchor_expansion: bool = True
    # 核验模型(Q-10,批次四 E7):同一连接上的另一个模型;空表示与回答模型相同。
    verifier_model: str = ""
    # D-09 B(批次四 E6):编号步骤整体豁免条数上限(最多 20 步);核验检查前提与例外。
    numbered_steps_complete: bool = False
    verifier_checks_conditions: bool = False
    rerank_top_k: int = 8
    # 批次四 E4:交给重排序的每个查询的候选数(默认 24; 0 表示沿用 rerank_top_k),以及是否带标题路径。
    rerank_pool_size: int = Field(default=24, ge=0, le=100)
    rerank_input: Literal["content", "heading_content"] = "heading_content"
    rerank_fusion_mode: Literal["replace", "rrf_blend"] = "rrf_blend"
    enable_query_rewrite: bool = True
    enable_verifier: bool = True
    enable_llm_contextualizer: bool = False
    enable_agentic: bool = False
    enable_graphrag: bool = False
    graph_auto_build: bool = False  # 文档索引完成后自动按 KB 后台重建知识图谱(带防抖)
    graph_auto_build_debounce_seconds: int = 15
    graph_max_entities_per_kb: int = 50000
    graph_max_relations_per_kb: int = 200000
    graph_query_relation_limit: int = 2000
    enable_regenerate: bool = False  # 校验不达标时重生成 + 显式拒答(默认关,保留真流式)
    parser_profile: str = "auto"  # auto | fast | balanced | high_accuracy | mineru_pipeline | mineru_vlm
    # MinerU runs in a separate service so the backend image stays lightweight.
    mineru_enabled: bool = False
    mineru_service_url: str = "http://mineru:8090"
    # MinerU receives original document bytes (CONTEXT.md trusted parsing
    # boundary). Default restricts the URL to localhost / RFC1918 / Docker
    # bridge / .internal hostnames. Setting this to True is an explicit
    # admin override that allows remote MinerU endpoints (e.g. shared team
    # instance) — only safe when the remote host is itself inside the
    # operator's trust boundary.
    mineru_allow_remote: bool = False
    mineru_backend: str = "pipeline"  # pipeline | remote
    mineru_remote_url: str = ""
    mineru_request_timeout_seconds: int = 900
    mineru_poll_seconds: float = 2.0
    mineru_max_pages_per_document: int = 500
    mineru_max_concurrent_jobs: int = 1
    mineru_artifact_ttl_seconds: int = 3600
    pdf_preflight_low_text_chars: int = 32
    pdf_preflight_garbled_ratio: float = 0.01
    pdf_preflight_image_area_ratio: float = 0.20
    pdf_preflight_column_gap_ratio: float = 0.15
    pdf_preflight_repeated_header_score: float = 0.50
    parse_quality_pass_threshold: float = 0.75
    parse_quality_fail_threshold: float = 0.50
    parse_quality_garbled_hard_ratio: float = 0.05
    parse_quality_weight_page_coverage: float = 0.30
    parse_quality_weight_text_consistency: float = 0.25
    parse_quality_weight_garbled_penalty: float = 0.20
    parse_quality_weight_structure_coverage: float = 0.15
    parse_quality_weight_mean_confidence: float = 0.10
    vision_provider: str = "dev"
    ocr_provider: str = "dev"
    enable_vision_fallback: bool = False
    # Original bytes may be sent to vision/OCR only when the configured
    # provider is inside the self-hosted trusted parsing boundary.
    raw_document_trusted_boundary: bool = False
    clamav_enabled: bool = False
    clamav_host: str = "clamav"
    clamav_port: int = 3310
    clamav_connect_timeout_seconds: float = 3.0
    clamav_scan_timeout_seconds: float = 60.0
    clamav_stream_chunk_bytes: int = 1024 * 1024
    max_vision_calls_per_document: int = 4
    max_generation_context_chunks: int = 6
    # Same-section neighbour chunks added next to the strongest hits before
    # packing (0 disables; they compete for max_generation_context_chunks).
    neighbor_expansion_chunks: int = 0
    max_daily_model_cost: float = 0.0

    # 受控 IT 服务台 Agent；生产中的外部凭据只从环境变量读取。
    agent_planner_timeout_seconds: int = Field(default=120, gt=0, le=600)
    agent_tool_timeout_seconds: int = 10
    agent_knowledge_timeout_seconds: int = 180
    agent_execution_encryption_key: str = ""
    ticket_provider: str = "local"  # local | jira
    jira_base_url: str = ""
    jira_api_token: str = ""
    jira_email: str = ""
    jira_project_key: str = "IT"

    @model_validator(mode="after")
    def validate_production_safety(self) -> "Settings":
        if self.demo_bootstrap_enabled and not self.effective_demo_access_enabled:
            raise ValueError("DEMO_BOOTSTRAP_ENABLED requires DEMO_ACCESS_ENABLED=true")
        if not self.debug and self.jwt_secret == "change-me-in-prod":
            raise ValueError("JWT_SECRET must be changed when DEBUG=false")
        if not self.debug and len(self.jwt_secret.encode("utf-8")) < 32:
            raise ValueError("JWT_SECRET must be at least 32 bytes when DEBUG=false")
        if not self.debug and not self.provider_credentials_encryption_key.strip():
            raise ValueError(
                "PROVIDER_CREDENTIALS_ENCRYPTION_KEY must be configured when DEBUG=false"
            )
        if not self.debug and not self.agent_execution_encryption_key.strip():
            raise ValueError(
                "AGENT_EXECUTION_ENCRYPTION_KEY must be configured when DEBUG=false"
            )
        # CONTEXT.md invariant G: only the trusted parsing boundary (self-hosted
        # MinerU, local OCR, backend storage) may receive original document bytes.
        # Remote vision/OCR providers must never be enabled together with the
        # raw-bytes flag, otherwise an admin can inadvertently route PII to an
        # external API. Fail-closed at startup.
        if self.raw_document_trusted_boundary:
            remote_providers = {"openai", "api"}
            vision = (self.vision_provider or "").strip().lower()
            ocr = (self.ocr_provider or "").strip().lower()
            if vision in remote_providers or ocr in remote_providers:
                raise ValueError(
                    "RAW_DOCUMENT_TRUSTED_BOUNDARY=true requires vision_provider "
                    "and ocr_provider to be self-hosted (e.g. 'dev' / 'ollama' / "
                    "'local_bge'); remote providers (openai/api) would receive "
                    "original document bytes and violate the trusted parsing "
                    "boundary."
                )
        # MinerU receives original document bytes; keep the endpoint inside the
        # trusted parsing boundary unless the operator explicitly overrides.
        if self.mineru_enabled and not self.mineru_allow_remote:
            self._validate_mineru_url_is_local(self.mineru_service_url)
        return self

    @staticmethod
    def _validate_mineru_url_is_local(url: str) -> None:
        import ipaddress
        from urllib.parse import urlparse

        parsed = urlparse(url.strip())
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(
                "MINERU_SERVICE_URL must use http/https when MINERU_ALLOW_REMOTE=false"
            )
        hostname = parsed.hostname
        if not hostname:
            raise ValueError("MINERU_SERVICE_URL has no hostname")
        lowered = hostname.lower()
        # Allow docker-compose service names and .internal hostnames (these
        # resolve inside the deployment's private network).
        if lowered.endswith(".internal"):
            return
        if lowered in {"localhost", "localhost.localdomain", "mineru"}:
            return
        try:
            address = ipaddress.ip_address(lowered)
        except ValueError:
            address = None
        if address is not None:
            allowed_networks = (
                ipaddress.ip_network("127.0.0.0/8"),
                ipaddress.ip_network("10.0.0.0/8"),
                ipaddress.ip_network("172.16.0.0/12"),
                ipaddress.ip_network("192.168.0.0/16"),
                ipaddress.ip_network("::1/128"),
                ipaddress.ip_network("fc00::/7"),
                ipaddress.ip_network("fe80::/10"),
            )
            if any(address in net for net in allowed_networks):
                return
            raise ValueError(
                f"MINERU_SERVICE_URL host {hostname!r} is not in a private/loopback "
                "range; set MINERU_ALLOW_REMOTE=true to override."
            )
        # Plain hostname without dots: only accept well-known private
        # service names. A bare "attacker" hostname would otherwise be
        # trusted just because it has no dot, letting a DNS-rebinding
        # attack route original bytes to an arbitrary host.
        _TRUSTED_BARE_HOSTS = frozenset({"localhost", "localhost.localdomain", "mineru"})
        if "." not in lowered:
            if lowered in _TRUSTED_BARE_HOSTS or lowered.startswith("mineru-"):
                return
            raise ValueError(
                f"MINERU_SERVICE_URL host {hostname!r} is not a recognised "
                "private service name; set MINERU_ALLOW_REMOTE=true to override."
            )
        raise ValueError(
            f"MINERU_SERVICE_URL host {hostname!r} looks like a public hostname; "
            "set MINERU_ALLOW_REMOTE=true to override."
        )

    @property
    def effective_demo_access_enabled(self) -> bool:
        """显式开关优先；未配置时仅开发模式允许 Demo 身份访问。"""
        return self.demo_access_enabled if self.demo_access_enabled is not None else self.debug

    @property
    def secure_auth_cookie(self) -> bool:
        return self.auth_cookie_secure if self.auth_cookie_secure is not None else not self.debug

    @property
    def require_csrf_origin(self) -> bool:
        if self.csrf_require_origin is not None:
            return self.csrf_require_origin
        return not self.debug


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
