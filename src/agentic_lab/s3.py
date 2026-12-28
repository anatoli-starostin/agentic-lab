"""S3 reads with nothing but the standard library: AWS Signature Version 4 for a GET (the
portal's gateway signs its reads with it), and a whole bucket's size by listing it
(secretary/storage.py). Works with any S3-compatible store (Nebius, AWS, …).
"""
import datetime as dt
import hashlib
import hmac
import json
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

LIST_TIMEOUT_S = 60             # one page of a listing


def _hmac(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sigv4_headers(url, region, access_key, secret_key, now=None, service="s3"):
    """Headers that sign a GET of `url` (AWS Signature Version 4, empty payload)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    u = urllib.parse.urlsplit(url)
    payload = hashlib.sha256(b"").hexdigest()
    query = "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
                     for k, v in sorted(urllib.parse.parse_qsl(u.query, keep_blank_values=True)))
    headers = {"host": u.netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
    signed = ";".join(sorted(headers))
    canonical = "\n".join(["GET", u.path or "/", query,
                           "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed,
                           payload])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service),
                "aws4_request")
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {"x-amz-content-sha256": payload, "x-amz-date": amz_date,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                             f"SignedHeaders={signed}, Signature={sig}"}


def key_pair(text):
    """An s3-key as the secret store keeps it (JSON {access_key_id, secret_access_key})."""
    try:
        d = json.loads(text or "")
    except ValueError:
        return None
    if isinstance(d, dict) and d.get("access_key_id") and d.get("secret_access_key"):
        return d
    return None


def _get(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=LIST_TIMEOUT_S) as r:
        return r.read()


def page(xml_bytes):
    """One ListObjectsV2 answer: ([(key, size)], the next continuation token or None)."""
    root = ET.fromstring(xml_bytes)
    ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
    keys = [(c.findtext(f"{ns}Key") or "", int(c.findtext(f"{ns}Size") or 0))
            for c in root.findall(f"{ns}Contents")]
    truncated = (root.findtext(f"{ns}IsTruncated") or "").lower() == "true"
    return keys, (root.findtext(f"{ns}NextContinuationToken") if truncated else None)


def bucket_sizes(url, bucket, region, keys, get=_get, now=None):
    """{bytes, objects, by: {top-level folder: bytes}} of a whole bucket, by listing it
    (1000 objects a request; a bucket of 160 thousand takes under a minute). A file at the
    top level counts under ""."""
    total = count = 0
    by, token = {}, None
    base = f"{url.rstrip('/')}/{bucket}/"
    while True:
        params = {"list-type": "2", "max-keys": "1000"}
        if token:
            params["continuation-token"] = token
        u = base + "?" + urllib.parse.urlencode(params)
        rows, token = page(get(u, sigv4_headers(u, region, keys["access_key_id"],
                                                keys["secret_access_key"], now=now)))
        for k, n in rows:
            top = k.split("/", 1)[0] if "/" in k else ""
            by[top] = by.get(top, 0) + n
            total += n
            count += 1
        if not token:
            return {"bytes": total, "objects": count, "by": by}
