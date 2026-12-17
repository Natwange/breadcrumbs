"""Bounded, redacted diagnostic facts from a Sentry webhook body.

The webhook is the only source. Nothing here calls the Sentry API, and nothing
here stores the original payload. Missing fields stay missing.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.services.knowledge_builder.secret_redactor import redact_secrets

_MAX_FRAMES = 8
_MAX_BREADCRUMBS = 6
_TEXT_BUDGET = 1400
_VALUE_LIMIT = 240
_CONTEXT_LIMIT = 160
_CRUMB_LIMIT = 180
_TRUNCATION_NOTE = "\n[truncated]"

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

# Phrases that appear in formatted diagnostic text. Relevance and readiness
# use these as categories, not as scores.
_DIAGNOSTIC_MARKERS = (
    "exception chain",
    "stack:",
    "- in_app ",
    "- library ",
    "caused by",
    "request:",
    "breadcrumbs:",
)

_PLACEHOLDER_ALERTS = (
    "incoming sentry alert",
    "sentry alert",
    "incoming alert",
    "alert from sentry",
    "alert",
)


def text_has_diagnostic_detail(text: str) -> bool:
    """True when formatted evidence carries exception, stack, or request detail."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _DIAGNOSTIC_MARKERS)


def is_placeholder_alert_text(text: str) -> bool:
    """True when the alert text is only a generic title with no symptom."""
    cleaned = " ".join((text or "").lower().split())
    if not cleaned:
        return True
    for placeholder in _PLACEHOLDER_ALERTS:
        cleaned = cleaned.replace(placeholder, " ")
    return not cleaned.strip(" .:-")


def extract_sentry_diagnostics(body: dict[str, Any]) -> dict[str, Any]:
    """Return redacted diagnostic fields present on ``body``.

    Keys are omitted when the webhook did not include that fact. Frame order
    and exception order match the payload: oldest cause first, oldest frame
    first. Library frames are kept. Secrets are redacted before return.
    """
    if not isinstance(body, dict):
        return {}
    event, issue = _event_and_issue(body)
    field_cut = False
    chain, frame_omitted, field_cut = _exception_chain(event, issue)
    crumbs, crumb_omitted, crumb_cut = _breadcrumbs(event)
    field_cut = field_cut or crumb_cut
    request = _request(event)
    release, release_cut = _optional_text(event.get("release"), _VALUE_LIMIT)
    culprit, culprit_cut = _optional_text(event.get("culprit"), _VALUE_LIMIT)
    field_cut = field_cut or release_cut or culprit_cut

    text, truncated = _render(
        chain=chain,
        crumbs=crumbs,
        request=request,
        release=release,
        culprit=culprit,
        frame_omitted=frame_omitted,
        crumb_omitted=crumb_omitted,
        field_cut=field_cut,
    )

    extracted: dict[str, Any] = {}
    if chain:
        extracted["exception_chain"] = chain
    if crumbs:
        extracted["breadcrumbs"] = crumbs
    if request:
        extracted["request"] = request
    if text:
        extracted["diagnostic_text"] = text
        extracted["diagnostic_truncated"] = truncated
    omitted: dict[str, int] = {}
    if frame_omitted:
        omitted["frames"] = frame_omitted
    if crumb_omitted:
        omitted["breadcrumbs"] = crumb_omitted
    if omitted:
        extracted["diagnostic_omitted"] = omitted
    return extracted


def _event_and_issue(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    event = data.get("event") if isinstance(data.get("event"), dict) else {}
    if not event and isinstance(body.get("event"), dict):
        event = body["event"]
    issue = data.get("issue") if isinstance(data.get("issue"), dict) else {}
    if not issue and isinstance(body.get("issue"), dict):
        issue = body["issue"]
    return event, issue


def _exception_chain(
    event: dict[str, Any], issue: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, bool]:
    values = _exception_values(event) or _exception_values(issue)
    parsed: list[dict[str, Any]] = []
    omitted = 0
    cut = False
    for item in values:
        if not isinstance(item, dict):
            continue
        exc_type = _clean(item.get("type"))
        exc_value, value_cut = _optional_text(item.get("value"), _VALUE_LIMIT)
        cut = cut or value_cut
        raw_frames = []
        stack = item.get("stacktrace")
        if isinstance(stack, dict) and isinstance(stack.get("frames"), list):
            raw_frames = stack["frames"]
        frames: list[dict[str, Any]] = []
        for raw_frame in raw_frames:
            frame, frame_cut = _parse_frame(raw_frame)
            cut = cut or frame_cut
            if frame is not None:
                frames.append(frame)
        if not exc_type and not exc_value and not frames:
            continue
        entry: dict[str, Any] = {"frames": frames}
        if exc_type:
            entry["type"] = exc_type
        if exc_value:
            entry["value"] = exc_value
        parsed.append(entry)

    if not parsed:
        meta = _metadata(event, issue)
        exc_type = _clean(meta.get("type"))
        exc_value, value_cut = _optional_text(meta.get("value"), _VALUE_LIMIT)
        cut = cut or value_cut
        if exc_type or exc_value:
            entry = {"role": "raised", "frames": []}
            if exc_type:
                entry["type"] = exc_type
            if exc_value:
                entry["value"] = exc_value
            parsed.append(entry)
        return parsed, 0, cut

    _assign_roles(parsed)
    for entry in parsed:
        kept, dropped = _select_frames(entry["frames"])
        entry["frames"] = kept
        omitted += dropped
    return parsed, omitted, cut


def _exception_values(container: dict[str, Any]) -> list[Any]:
    exc = container.get("exception")
    if not isinstance(exc, dict):
        return []
    values = exc.get("values")
    return values if isinstance(values, list) else []


def _metadata(event: dict[str, Any], issue: dict[str, Any]) -> dict[str, Any]:
    event_meta = event.get("metadata")
    if isinstance(event_meta, dict) and (event_meta.get("type") or event_meta.get("value")):
        return event_meta
    issue_meta = issue.get("metadata")
    if isinstance(issue_meta, dict):
        return issue_meta
    return {}


def _assign_roles(items: list[dict[str, Any]]) -> None:
    if len(items) == 1:
        items[0]["role"] = "raised"
        return
    last = len(items) - 1
    for index, item in enumerate(items):
        if index == 0:
            item["role"] = "cause"
        elif index == last:
            item["role"] = "raised"
        else:
            item["role"] = "intermediate"


def _select_frames(frames: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Keep in-app frames and the crash end of the stack, in original order."""
    if len(frames) <= _MAX_FRAMES:
        return list(frames), 0
    selected = {index for index, frame in enumerate(frames) if frame.get("in_app") is True}
    selected.add(len(frames) - 1)
    if len(selected) > _MAX_FRAMES:
        in_app = sorted(
            (index for index in selected if frames[index].get("in_app") is True),
            reverse=True,
        )
        selected = set(in_app[: _MAX_FRAMES - 1])
        selected.add(len(frames) - 1)
    for index in range(len(frames) - 1, -1, -1):
        if len(selected) >= _MAX_FRAMES:
            break
        selected.add(index)
    kept = [frames[index] for index in sorted(selected)]
    return kept, len(frames) - len(kept)


def _parse_frame(raw: Any) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(raw, dict):
        return None, False
    filename = _clean(raw.get("filename"))
    if filename is None:
        abs_path = _clean(raw.get("abs_path"))
        if abs_path:
            filename = abs_path.rsplit("/", 1)[-1]
    function = _clean(raw.get("function"))
    lineno = raw.get("lineno")
    if isinstance(lineno, bool) or not isinstance(lineno, int):
        lineno = None
    in_app = raw.get("in_app") if isinstance(raw.get("in_app"), bool) else None
    context, cut = _optional_text(raw.get("context_line"), _CONTEXT_LIMIT)
    if not any((filename, function, lineno is not None, context)):
        return None, cut
    frame: dict[str, Any] = {}
    if filename:
        frame["filename"] = filename
    if function:
        frame["function"] = function
    if lineno is not None:
        frame["lineno"] = lineno
    if in_app is not None:
        frame["in_app"] = in_app
    if context:
        frame["context_line"] = context
    return frame, cut


def _breadcrumbs(event: dict[str, Any]) -> tuple[list[dict[str, Any]], int, bool]:
    crumbs = event.get("breadcrumbs")
    values = crumbs.get("values") if isinstance(crumbs, dict) else None
    if not isinstance(values, list):
        return [], 0, False
    parsed: list[dict[str, Any]] = []
    cut = False
    for item in values:
        if not isinstance(item, dict):
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        entry: dict[str, Any] = {}
        category = _clean(item.get("category"))
        crumb_type = _clean(item.get("type"))
        if category:
            entry["category"] = category
        if crumb_type:
            entry["type"] = crumb_type
        message, message_cut = _optional_text(item.get("message"), _CRUMB_LIMIT)
        cut = cut or message_cut
        if message:
            entry["message"] = message
        method = _clean(data.get("method")) or _clean(data.get("http.method"))
        if method:
            entry["method"] = method.upper()
        url_value = data.get("url") if isinstance(data.get("url"), str) else data.get("http.url")
        if isinstance(url_value, str):
            sanitized = sanitize_url(url_value)
            if sanitized:
                entry["url"] = sanitized
        status = data.get("status_code")
        if isinstance(status, int) and not isinstance(status, bool):
            entry["status_code"] = status
        if entry:
            parsed.append(entry)
    if len(parsed) <= _MAX_BREADCRUMBS:
        return parsed, 0, cut
    omitted = len(parsed) - _MAX_BREADCRUMBS
    return parsed[-_MAX_BREADCRUMBS:], omitted, cut


def _request(event: dict[str, Any]) -> dict[str, str] | None:
    req = event.get("request")
    if not isinstance(req, dict):
        return None
    parsed: dict[str, str] = {}
    method = _clean(req.get("method"))
    if method:
        parsed["method"] = method.upper()
    url = req.get("url")
    if isinstance(url, str):
        sanitized = sanitize_url(url)
        if sanitized:
            parsed["url"] = sanitized
    return parsed or None


def sanitize_url(url: str) -> str:
    """Keep method-relevant URL parts and drop query, fragment, and userinfo."""
    text = url.strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        parts = None
    if parts is not None and parts.scheme and parts.hostname:
        host = parts.hostname
        if parts.port:
            host = f"{host}:{parts.port}"
        cleaned = urlunsplit((parts.scheme, host, parts.path, "", ""))
    else:
        cleaned = text.split("?", 1)[0].split("#", 1)[0]
    redacted, _ = _redact(cleaned, limit=300)
    return redacted


def _render(
    *,
    chain: list[dict[str, Any]],
    crumbs: list[dict[str, Any]],
    request: dict[str, str] | None,
    release: str | None,
    culprit: str | None,
    frame_omitted: int,
    crumb_omitted: int,
    field_cut: bool,
) -> tuple[str, bool]:
    lines: list[str] = []
    truncated = frame_omitted > 0 or crumb_omitted > 0 or field_cut
    limit = _TEXT_BUDGET - len(_TRUNCATION_NOTE)

    def add(line: str) -> bool:
        nonlocal truncated
        projected = len(line) if not lines else len("\n".join(lines)) + 1 + len(line)
        if projected > limit:
            truncated = True
            return False
        lines.append(line)
        return True

    if chain:
        if add("exception chain (oldest cause first):"):
            for index, exc in enumerate(chain, start=1):
                if not add(_exception_line(index, exc)):
                    break
                frames = exc.get("frames") or []
                if not frames:
                    continue
                if not add("   stack:"):
                    break
                for frame in frames:
                    if not add("   " + _frame_line(frame)):
                        break
    if release:
        add(f"release: {release}")
    if culprit:
        add(f"culprit: {culprit}")
    if request:
        bits = [request.get("method"), request.get("url")]
        request_line = " ".join(bit for bit in bits if bit)
        if request_line:
            add(f"request: {request_line}")
    if crumbs:
        if add("breadcrumbs:"):
            for crumb in crumbs:
                if not add("   " + _crumb_line(crumb)):
                    break
    if not lines:
        return "", False
    text = "\n".join(lines)
    if truncated:
        text += _TRUNCATION_NOTE
    return text, truncated


def _exception_line(index: int, exc: dict[str, Any]) -> str:
    role = exc.get("role") or "raised"
    exc_type = exc.get("type") or ""
    value = exc.get("value") or ""
    head = f"{index}. {role} {exc_type}".rstrip()
    if value:
        return f"{head}: {value}"
    return head


def _frame_line(frame: dict[str, Any]) -> str:
    if frame.get("in_app") is True:
        kind = "in_app"
    elif frame.get("in_app") is False:
        kind = "library"
    else:
        kind = "frame"
    call = frame.get("function") or ""
    if frame.get("lineno") is not None:
        call = f"{call}:{frame['lineno']}" if call else str(frame["lineno"])
    parts = [part for part in (kind, frame.get("filename"), call) if part]
    line = "- " + " ".join(parts)
    if frame.get("context_line"):
        line += f" | {frame['context_line']}"
    return line


def _crumb_line(crumb: dict[str, Any]) -> str:
    label = crumb.get("category") or crumb.get("type") or "breadcrumb"
    message = crumb.get("message") or ""
    url = crumb.get("url") or ""
    method = crumb.get("method") or ""
    bits = [label]
    if message and (not url or url in message):
        bits.append(message)
    else:
        if method:
            bits.append(method)
        if url:
            bits.append(url)
        if message:
            bits.append(message)
    if crumb.get("status_code") is not None:
        bits.append(f"status {crumb['status_code']}")
    return "- " + " ".join(bits)


def _optional_text(value: Any, limit: int) -> tuple[str | None, bool]:
    if not isinstance(value, str):
        return None, False
    cleaned = value.strip()
    if not cleaned:
        return None, False
    redacted, cut = _redact(cleaned, limit)
    return (redacted or None), cut


def _redact(value: str, limit: int) -> tuple[str, bool]:
    text = redact_secrets(value).redacted_text
    text = _EMAIL.sub("[REDACTED_EMAIL]", text)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text, False
    if limit <= 1:
        return "…", True
    return text[: limit - 1].rstrip() + "…", True


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None
