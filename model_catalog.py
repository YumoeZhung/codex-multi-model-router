"""Fetch official model metadata using caller auth, with an account-scoped cache."""
import copy
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

OFFICIAL_MODELS_URL = "https://chatgpt.com/backend-api/codex/models"
HEADER_ALLOWLIST = {"authorization", "chatgpt-account-id", "originator", "user-agent"}
CACHE_TTL = 300
MAX_CATALOG_BYTES = 16 * 1024 * 1024
LOCK = threading.Lock()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_catalog(document):
    models = document.get("models") if isinstance(document, dict) else None
    if not isinstance(models, list) or not models:
        raise ValueError("Model catalog is empty or malformed")
    seen = set()
    for model in models:
        slug = model.get("slug") if isinstance(model, dict) else None
        if not isinstance(slug, str) or not slug or slug in seen:
            raise ValueError("Model catalog has an invalid or duplicate slug")
        seen.add(slug)
    return seen


def merge_catalog(document, additions):
    """Preserve official visibility and metadata; append only local templates."""
    seen = validate_catalog(document)
    result = copy.deepcopy(document)
    for slug, original in additions.items():
        if slug in seen or original.get("slug") != slug:
            raise ValueError("Local provider model conflicts with model catalog")
        model = copy.deepcopy(original)
        model["visibility"] = "list"
        result["models"].append(model)
        seen.add(slug)
    return result


def official_catalog(cache_path, incoming_headers, request_path, opener=None):
    """Return official data or its last good cache; None requests bundled fallback.

    Never reads auth.json, changes Codex configuration, or stores credentials.
    Cache identity includes the caller account, token and client version.
    """
    headers = {key.lower(): value for key, value in incoming_headers.items()
               if key.lower() in HEADER_ALLOWLIST}
    if not headers.get("authorization"):
        return None
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(request_path).query)
    version = query.get("client_version", [""])[0]
    identity = hashlib.sha256(json.dumps([
        headers["authorization"], headers.get("chatgpt-account-id", ""), version
    ]).encode()).hexdigest()
    path = Path(cache_path).with_suffix(".official.json")
    with LOCK:
        cached = None
        try:
            record = json.loads(path.read_text())
            if isinstance(record, dict) and record.get("identity") == identity:
                validate_catalog(record["catalog"])
                cached = record["catalog"]
                age = time.time() - float(record["fetched_at"])
                if 0 <= age < CACHE_TTL:
                    return cached
        except (OSError, ValueError, KeyError, TypeError):
            pass
        headers.update({"accept": "application/json", "accept-encoding": "identity"})
        url = OFFICIAL_MODELS_URL
        if version:
            url += "?" + urllib.parse.urlencode({"client_version": version})
        request = urllib.request.Request(url, headers=headers)
        try:
            client = opener or urllib.request.build_opener(NoRedirect())
            with client.open(request, timeout=10) as response:
                data = response.read(MAX_CATALOG_BYTES + 1)
            if len(data) > MAX_CATALOG_BYTES:
                raise ValueError("Official model catalog is too large")
            document = json.loads(data)
            validate_catalog(document)
        except urllib.error.HTTPError as exc:
            exc.close()
            return cached
        except (OSError, ValueError, HTTPException):
            return cached
        record = {"identity": identity, "fetched_at": time.time(), "catalog": document}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent,
                                             prefix=".official-catalog-", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(record, stream, ensure_ascii=False)
                stream.write("\n")
            temporary.replace(path)
        except OSError:
            # A read-only cache must not discard a successful network result.
            pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return document
