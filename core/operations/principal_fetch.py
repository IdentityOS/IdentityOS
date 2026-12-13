"""Runtime-authorized web retrieval for principal (Aster Control) messages.

The model proposes; the runtime establishes reality. When the principal asks
Aster to look at one explicit public URL, the runtime executes at most one
registry-authorized ``web.fetch`` call, verifies the response, and hands the
model the actual retrieved text plus a receipt derived from that response.
The model never computes or invents the title or digest.

Security boundaries kept here:

* Only ``http``/``https`` URLs are considered.
* The host must be in the principal fetch allowlist
  (``ASTER_PRINCIPAL_FETCH_ALLOWLIST``, comma separated; ``example.com`` by
  default). A non-allowlisted host is denied without making any request.
* The identity must hold the capability's existing permission grant.
* At most one distinct URL per message is fetched. Multiple URLs are skipped
  rather than silently choosing one.
* Nothing here stores credentials or private data. The receipt contains the
  public URL, HTTP metadata, title, and digest only.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

from .models import utcnow

_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

#: Hosts permitted for principal-initiated retrievals when no explicit
#: environment allowlist is configured. Deliberately narrow: widening it is a
#: principal decision, not a model decision.
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("example.com",)

#: Bound on how much retrieved text is handed to the model. The receipt's
#: digest always covers the complete response, never this excerpt.
MODEL_TEXT_LIMIT = 4000


def allowed_hosts() -> tuple[str, ...]:
    """Return the configured principal fetch allowlist (lowercase host names)."""
    raw = os.environ.get("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "")
    hosts = {part.strip().lower().rstrip(".") for part in raw.split(",") if part.strip()}
    return tuple(sorted(hosts or DEFAULT_ALLOWED_HOSTS))


def host_allowed(host: str) -> bool:
    return (host or "").strip().lower().rstrip(".") in allowed_hosts()


def find_principal_urls(text: str) -> list[str]:
    """Return the distinct HTTP(S) URLs explicitly present in *text*."""
    found: list[str] = []
    for match in _URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,;:!?)]}")
        if url not in found:
            found.append(url)
    return found


def extract_title(text: str) -> str:
    """Extract a page title from retrieved HTML, without inventing one."""
    match = _TITLE_RE.search(text or "")
    if not match:
        return ""
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", match.group(1)))).strip()


def format_evidence_block(receipt: dict[str, Any], text: str) -> str:
    """Build the verified-evidence block appended to the model context."""
    lines = [
        "## Verified execution evidence (runtime-observed, do not alter)",
        "The runtime executed exactly one authorized capability call for this message.",
        f"capability: {receipt.get('skill', '')} (permission: {receipt.get('permission', '')})",
        f"url: {receipt.get('url', '')}",
        f"http_status: {receipt.get('http_status', '')}",
        f"content_type: {receipt.get('content_type', '')}",
        f"title: {receipt.get('title', '') or '(no html title)'}",
        f"sha256: {receipt.get('sha256', '')}",
        f"sha256_scope: {receipt.get('sha256_scope', '')}",
        f"fetched_at: {receipt.get('fetched_at', '')}",
        "Retrieved text (verbatim from the HTTP response, possibly truncated):",
        text or "(no textual content returned)",
        "",
        "Use only this evidence for claims about the page. Do not invent content, "
        "titles, or digests. The runtime will attach the verified receipt to the reply.",
    ]
    return "\n".join(lines)


def format_receipt_footer(receipt: dict[str, Any]) -> str:
    """Deterministic, machine-readable receipt attached to the reply."""
    return "\n".join([
        "Verified execution receipt",
        f"capability: {receipt.get('skill', '')} ({receipt.get('permission', '')})",
        f"url: {receipt.get('url', '')}",
        f"http: {receipt.get('http_status', '')} {receipt.get('content_type', '')}",
        f"title: {receipt.get('title', '') or '(no html title)'}",
        f"sha256: {receipt.get('sha256', '')}",
        f"sha256_scope: {receipt.get('sha256_scope', '')}",
        f"fetched_at: {receipt.get('fetched_at', '')}",
        "source: runtime-observed HTTP response; not model-generated",
    ])


def _denied(url: str, reason: str, *, permission: bool = False) -> dict[str, Any]:
    if permission:
        reply = (
            f"Fetch denied: {url} is not authorized for this identity ({reason}). "
            "No HTTP request was made."
        )
    else:
        hosts = ", ".join(allowed_hosts())
        reply = (
            f"Fetch denied: {url} is outside the principal-authorized fetch "
            f"allowlist ({hosts}). No HTTP request was made. Add the host to "
            "ASTER_PRINCIPAL_FETCH_ALLOWLIST if this retrieval is intended."
        )
    return {"status": "denied", "url": url, "reason": reason, "reply": reply}


def _failed(url: str, reason: str) -> dict[str, Any]:
    return {
        "status": "failed",
        "url": url,
        "reason": reason,
        "reply": (
            f"Fetch failed for {url}: {reason}. No verified content was "
            "retrieved, and I have not invented any."
        ),
    }


def fetch_for_principal(
    registry: Any,
    identity_id: str,
    body: str,
    *,
    allowed_hosts_override: Optional[tuple[str, ...]] = None,
) -> dict[str, Any]:
    """Execute at most one authorized ``web.fetch`` for a principal message.

    Returns a dict with ``status`` in ``skipped``, ``denied``, ``failed`` or
    ``ok``. Only ``ok`` carries a receipt and verified text.
    """
    urls = find_principal_urls(body)
    if not urls:
        return {"status": "skipped", "reason": "no_url"}
    if len(urls) > 1:
        return {
            "status": "skipped",
            "reason": "multiple_urls",
            "urls": urls,
        }
    url = urls[0]
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return _failed(url, "unsupported or malformed URL")
    host = parsed.hostname
    if allowed_hosts_override is not None:
        permitted = host.strip().lower().rstrip(".") in {
            h.strip().lower().rstrip(".") for h in allowed_hosts_override
        }
    else:
        permitted = host_allowed(host)
    if not permitted:
        return _denied(url, f"host '{host}' is not allowlisted")

    if registry is None:
        return _failed(url, "no capability registry is wired")

    try:
        allowed, reason = registry.can(identity_id, "web.fetch")
    except Exception as exc:
        return _failed(url, f"capability authorization failed: {type(exc).__name__}")
    if not allowed:
        return _denied(url, reason or "permission not granted", permission=True)

    started = time.monotonic()
    try:
        result = registry.call(identity_id, "web.fetch", url=url)
    except Exception as exc:
        return _failed(url, f"{type(exc).__name__}: {exc}")
    duration_ms = round((time.monotonic() - started) * 1000, 1)

    if not getattr(result, "success", False):
        error = getattr(result, "error", None) or {}
        if isinstance(error, dict):
            detail = f"{error.get('type', 'error')}: {error.get('message', '')}".strip()
        else:
            detail = str(error) or "capability returned failure"
        return _failed(url, detail)

    data = getattr(result, "data", None) or {}
    if not isinstance(data, dict):
        return _failed(url, "capability returned non-object data")
    if data.get("error"):
        return _failed(url, str(data.get("error")))

    text = str(data.get("text") or "")
    truncated = bool(data.get("truncated"))
    digest = str(data.get("sha256") or "")
    scope = "decoded_text"
    if not digest:
        # Older capability builds did not return a full-content digest. The
        # excerpt must not be presented as a digest of the whole response.
        if truncated:
            return _failed(url, "response was truncated and no full-content digest was returned")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        scope = "returned_text"

    receipt = {
        "capability": "web",
        "skill": "web.fetch",
        "permission": "public",
        "status": "ok",
        "url": url,
        "http_status": int(data.get("status") or 0),
        "content_type": str(data.get("content_type") or ""),
        "content_length": int(data.get("content_length") or len(text)),
        "title": extract_title(text),
        "sha256": digest,
        "sha256_scope": scope,
        "truncated": truncated,
        "duration_ms": duration_ms,
        "fetched_at": utcnow().isoformat(),
    }
    return {
        "status": "ok",
        "url": url,
        "receipt": receipt,
        "verified_text": text[:MODEL_TEXT_LIMIT],
    }
