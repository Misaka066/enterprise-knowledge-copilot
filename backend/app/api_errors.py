from typing import Any

from fastapi import HTTPException

from app.ingestion.redaction import AllowlistError


def api_error(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
    **details: Any,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, **details},
        headers=headers,
    )


_ALLOWLIST_LABELS = {
    "email_domains": "邮箱域名",
    "ip_cidrs": "IPv4 网段",
    "phone_numbers": "服务电话",
    "service_accounts": "服务账号",
}


def allowlist_error_detail(exc: AllowlistError) -> dict[str, Any]:
    """Names the list, never the rejected value: it may be personal data."""

    label = _ALLOWLIST_LABELS.get(exc.key)
    return {
        "code": "invalid_redaction_allowlist",
        "field": exc.key,
        "message": (
            f"脱敏白名单的“{label}”里有无法识别的条目，或条目超过 100 个。"
            if label
            else "脱敏白名单只接受邮箱域名、IPv4 网段、服务电话和服务账号。"
        ),
    }
