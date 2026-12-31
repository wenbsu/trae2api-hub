"""Shared classification and safe diagnostics for HTTP, SSE and probes."""
import json
import re
import time
from email.utils import parsedate_to_datetime

_FIELDS = re.compile(r"""(?ix)
    (["']?(?:authorization|(?:set-)?cookie|(?:x-)?api[-_]?key|password|secret|
    (?:[\w-]{1,32}[-_])?token|accessToken|refreshToken|messages|prompt|input|content)["']?\s*[:=]\s*)
    ("(?:\\.|[^"\\])*"|'[^']*'|[^\r\n,}]+)
""")
_SECRET = re.compile(r'(?i)\b(?:bearer|basic|cloud-ide-jwt)\s+[^\s,"]+|\beyJ[\w.-]+\.[\w.-]+|\b(?:sk-|ck_)[\w-]+|[\w+/=-]{48,}', re.ASCII)


def scrub(value, limit=800, *, _structured=True):
    text = str(value or "")[:65536]
    if _structured and text.lstrip().startswith("{"):
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            obj = None
        if isinstance(obj, dict):
            # Discard echoed request bodies and arbitrary upstream metadata.
            fields = ("code", "message", "msg", "type", "status", "statusCodeValue",
                      "retryAfterSeconds", "retry_after", "isQueued", "error", "detail")

            def select(source):
                result = {}
                for name in fields:
                    item = source.get(name)
                    if isinstance(item, str):
                        result[name] = scrub(item, 300, _structured=False)
                    elif isinstance(item, (int, float, bool)):
                        result[name] = item
                return result

            safe = select(obj)
            if isinstance(obj.get("error"), dict):
                safe["error"] = select(obj["error"])
            # Put the effective business code first even if the message is long.
            _, code = classify(None, text)
            if code is not None:
                safe.pop("code", None)
                safe = {"code": code, **safe}
            return json.dumps(safe, ensure_ascii=False)[:limit]
    # Header values such as cookies can contain multiple key/value pairs.
    text = re.sub(r'(?i)\b(?:set-)?cookie:\s*[^\r\n]+', 'Cookie: ***', text)
    text = _FIELDS.sub(lambda m: m[1] + '"***"', text)
    return ' '.join(_SECRET.sub('***', text).split())[:limit]


def classify(status, detail="", code=None):
    text = str(detail or "")
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        obj = None
    if isinstance(obj, dict):
        err = obj.get("error")
        code = code or obj.get("code") or (err.get("code") if isinstance(err, dict) else None)
        if isinstance(err, dict) and (code in ("0", 0, 403, "403", 429, "429") or isinstance(code, bool)):
            code = err.get("code") or code
        if obj.get("isQueued") is True and code in (None, 0, "0", 403, "403"):
            code = 10605
    if code is None and obj is None:
        match = re.match(r'^\s*\{\s*"code"\s*:\s*"?(\d{1,9})\b', text)
        code = match[1] if match else None
    if code is None:
        match = re.match(r'(?i)^trae\s+(\d{3,8})\b', text)
        code = match[1] if match else None
    code = int(code) if re.fullmatch(r'[0-9]{1,9}', str(code)) else None
    kind = {4015: "risk_control", 4019: "risk_control", 4008: "quota",
            4011: "rate_limited", 1001: "auth", 4001: "invalid_request",
            4023: "unavailable", 979: "content_policy", 10605: "queued",
            5100013: "context_scope"}.get(code)
    low = text.lower()
    if not kind:
        if any(m in low for m in ("datainspectionfailed", "inappropriate content",
                                  "content_policy", "sensitivecontent", "contentfilter",
                                  "input text data may contain", "content_filter")):
            kind = "content_policy"
        elif "context scope" in low:
            kind = "context_scope"
        elif "token_expire" in low:
            kind = "auth"
        elif str(status) == "403" and any(s in low for s in
                ("model_permission_denied", "no permission to use model", "model access denied")):
            kind = "model_denied"
        else:
            kind = {"401": "auth", "403": "forbidden", "429": "rate_limited",
                    "400": "invalid_request", "422": "invalid_request"}.get(str(status), "error")
    return kind, code


REQUEST_ONLY = {"context_scope", "content_policy", "invalid_request", "forbidden"}
MODEL_ONLY = {"model_denied", "unavailable"}


def retry_seconds(detail="", headers=None, default=60):
    value = (headers or {}).get("Retry-After")
    if value:
        try:
            if str(value).isdigit():
                return max(1, min(86400, int(value)))
            return max(1, min(86400, int(parsedate_to_datetime(value).timestamp() - time.time() + 1)))
        except (ValueError, TypeError, OverflowError):
            pass
    if isinstance(detail, dict):
        for row in (detail, detail.get("error")):
            if isinstance(row, dict):
                for name in ("retry_after", "retryAfterSeconds"):
                    value = str(row.get(name, ""))
                    if re.fullmatch(r"[0-9]{1,9}", value):
                        return max(1, min(86400, int(value)))
    match = re.search(r'(?i)\bretry(?:AfterSeconds|_after)["\s:=]+(\d{1,9})\b', str(detail))
    return max(1, min(86400, int(match[1]))) if match else default


def reason_4011(message, status=None):
    low = str(message or "").lower()
    if "access_rejected" in low or "u002" in low:
        return "gateway_rejected"
    if str(status) == "429" or "rate limit" in low or "too many requests" in low:
        return "rate_limited"
    if "conversation_busy" in low or "conversation is busy" in low:
        return "conversation_busy"
    return "unknown_4011"
