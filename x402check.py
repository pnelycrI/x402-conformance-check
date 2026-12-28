#!/usr/bin/env python3
"""x402-conformance-check: does every paid URL answer an unpaid request with a valid x402 challenge?

Crawlers, conformance indexes and agents probe x402 resources WITHOUT a body and WITHOUT payment.
If a route validates its body (400), routes only POST (404/405), or is a template (/item/:id)
before it issues the 402, the probe records "no valid 402", and the seller gets a bad grade
and loses discovery, even though paid calls work.

Usage:
  python3 x402check.py --manifest https://api.example.com/.well-known/x402
  python3 x402check.py --url https://api.example.com/v1/thing --url https://api.example.com/v1/other
  python3 x402check.py --manifest ... --json report.json
  python3 x402check.py --b402 --workers 8            # Binance B402 Bazaar (BNB Chain) catalog
  python3 x402check.py --b402-payto 0xYourPayTo      # just your B402 listings
  python3 x402check.py --discovery https://facilitator.goplausible.xyz/discovery/resources --workers 8
Exit code 0 = every resource passed; 1 = at least one failed; 2 = usage/manifest error.
Standard library only.  v0.5.0
"""
__version__ = "0.5.3"
import argparse, base64, json, re, sys, time, urllib.parse, urllib.request, urllib.error
from urllib.parse import urlparse

UA = "x402-conformance-check/0.1 (+https://github.com/pnelycrI/x402-conformance-check)"
TEMPLATE = re.compile(r"/:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\}")


def request(method, url, timeout=15, limit=65536):
    data = b"" if method in ("POST", "PUT", "PATCH") else None
    req = urllib.request.Request(url, method=method, data=data, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read(limit)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read(limit)
    except Exception as e:  # network error
        return None, {}, str(e).encode()


def b64json(s):
    s = s.strip()
    s += "=" * (-len(s) % 4)
    for dec in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            return json.loads(dec(s))
        except Exception:
            pass
    return None


def parse_challenge(status, headers, body):
    """Return (ok, version, accepts, problem)."""
    if status != 402:
        return False, None, [], f"HTTP {status} instead of 402"
    h = {k.lower(): v for k, v in headers.items()}
    if h.get("x-vercel-error"):
        return False, None, [], f"hosting 402, not x402: Vercel {h['x-vercel-error']} (deployment disabled, so the whole service is offline)"
    pr = h.get("payment-required") or h.get("x-payment-required")
    obj, version = None, None
    if pr:
        obj = b64json(pr)
        if obj is None:
            return False, None, [], "PAYMENT-REQUIRED header is not base64 JSON"
    else:
        if body and b"DEPLOYMENT_DISABLED" in body[:400]:
            return False, None, [], "hosting 402, not x402: Vercel has disabled this deployment (billing/usage limit), so the whole service is down"
        try:
            obj = json.loads(body or b"{}")
        except Exception:
            return False, None, [], "402 without PAYMENT-REQUIRED header and body is not JSON"
    if not isinstance(obj, dict):
        return False, None, [], "402 challenge is not a JSON object"
    version = obj.get("x402Version")
    accepts = obj.get("accepts") or []
    if not accepts:
        if "siwx" in json.dumps(obj).lower() or "sign-in-with-x" in json.dumps(obj).lower():
            return False, version, [], "SIWX auth challenge (identity-gated route, no price): mark it as auth-only in the manifest"
        return False, version, [], "402 challenge has no accepts[]"
    # A client pays with ANY one usable entry; extra rails (e.g. Nevermined card plans with no payTo)
    # must not fail the whole challenge. Fail only when no entry is usable.
    need = ("scheme", "network", "payTo", "asset")
    usable, first_problem = [], None
    for a in accepts:
        if not isinstance(a, dict):
            continue
        miss = [k for k in need if not a.get(k)]
        if miss:
            first_problem = first_problem or f"accepts entry ({a.get('scheme')}) missing {','.join(miss)}"
        elif not (a.get("amount") or a.get("maxAmountRequired")):
            first_problem = first_problem or "accepts entry has no amount/maxAmountRequired"
        else:
            usable.append(a)
    if not usable:
        return False, version, accepts, first_problem or "no usable accepts entry"
    return True, version, usable, None


DELAY = 0.0
METHOD_HINT = {}  # url -> declared non-GET/POST method from a manifest ("PATCH /path")


def challenge_obj(headers, body):
    h = {k.lower(): v for k, v in (headers or {}).items()}
    if h.get("payment-required"):
        return b64json(h["payment-required"])
    try:
        o = json.loads(body or b"{}")
        return o if isinstance(o, dict) else None
    except Exception:
        return None


def _schema_issues(value, schema, path):
    """Small JSON-schema subset (type/enum/pattern/required/properties): enough to catch examples that fail their own schema."""
    out = []
    if not isinstance(schema, dict):
        return out
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: {json.dumps(value)[:40]} not in enum {schema['enum'][:6]}")
    if "const" in schema and value != schema["const"]:
        out.append(f"{path}: must be {json.dumps(schema['const'])}")
    if isinstance(value, str) and schema.get("pattern"):
        try:
            if not re.search(schema["pattern"], value):
                out.append(f"{path}: {json.dumps(value)[:40]} does not match pattern {schema['pattern']}")
        except re.error:
            pass
    if isinstance(value, dict):
        for r in schema.get("required") or []:
            if r not in value:
                out.append(f"{path}.{r}: required by the schema but missing from the example")
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                out += _schema_issues(value[k], sub, f"{path}.{k}")
    return out


_CAIP2 = re.compile(r"^[-a-z0-9]{3,8}:[-_a-zA-Z0-9]{1,32}$")


def caip2_network(net):
    """Canonical CAIP-2 spelling of a network id, or None if it can't be derived.
    Algorand's namespace uses the first 32 chars of the URL-safe base64 genesis hash."""
    net = net or ""
    if net.startswith("algorand:"):
        ref = net[9:].replace("+", "-").replace("/", "_").rstrip("=")
        return "algorand:" + ref[:32]
    return net if _CAIP2.match(net) else None


def caip2_issue(net):
    """Warning text if `net` is a namespaced id that isn't valid CAIP-2 (e.g. a full Algorand genesis hash)."""
    if not net or ":" not in net or _CAIP2.match(net):
        return None
    canon = caip2_network(net)
    if canon and canon != net:
        return (f"network {net!r} is not valid CAIP-2 (reference must match [-_a-zA-Z0-9]{{1,32}}); "
                f"the canonical id is {canon!r}: clients that compare networks as strings will not match it")
    return f"network {net!r} is not valid CAIP-2 (reference must match [-_a-zA-Z0-9]{{1,32}})"


def lint_bazaar(obj, method):
    """Offline checks for what Coinbase's validator reports as 'invalid discovery configuration'."""
    if not isinstance(obj, dict):
        return []
    w = []
    for n in sorted({a.get("network") for a in (obj.get("accepts") or []) if isinstance(a, dict) and a.get("network")}):
        issue = caip2_issue(n)
        if issue:
            w.append(issue)
    res = obj.get("resource") if isinstance(obj.get("resource"), dict) else {}
    if len(res.get("description") or "") > 500:
        w.append(f"resource.description is {len(res['description'])} chars (Coinbase validator max 500)")
    b = (obj.get("extensions") or {}).get("bazaar")
    if not isinstance(b, dict):
        return w + ["no extensions.bazaar block: Bazaar can't describe this route (no input/output metadata)"]
    info = b.get("info") if isinstance(b.get("info"), dict) else {}
    inp = info.get("input") if isinstance(info.get("input"), dict) else None
    if inp is None:
        return w + ["extensions.bazaar.info.input missing"]
    if inp.get("type", "http") == "http":
        if not inp.get("method"):
            w.append("bazaar info.input.method missing (required for HTTP resources)")
    sch = b.get("schema") if isinstance(b.get("schema"), dict) else {}
    props = sch.get("properties") or {}
    # input.method vs the schema's method enum is not enforced when the validator probes with the declared
    # method (SDK templates often ship a GET/HEAD/DELETE enum on POST routes), so skip that one path.
    w += [i for i in _schema_issues(inp, props.get("input"), "input") if not i.startswith("input.method:")]
    out = info.get("output") if isinstance(info.get("output"), dict) else None
    if out is not None and isinstance(props.get("output"), dict):
        w += _schema_issues(out, props["output"], "output")
    rt = b.get("routeTemplate")
    if isinstance(rt, str) and rt and isinstance(res.get("url"), str):
        path = re.sub(r"^https?://[^/]+", "", res["url"]).split("?")[0] or "/"
        rx = "^" + re.sub(r":[A-Za-z_]\w*|\\\{[^}]*\\\}|\\\*", "[^/]+", re.escape(rt)) + "/?$"
        if not re.match(rx, path):
            w.append(f"bazaar.routeTemplate {json.dumps(rt)[:40]} does not match resource.url path {path[:60]}")
    ph = [f"{k}.{pk}={pv}" for k in ("pathParams", "queryParams") for pk, pv in (inp.get(k) or {}).items()
          if isinstance(pv, str) and re.fullmatch(r":[A-Za-z_]\w*|\{[^}]+\}", pv)]
    if ph:
        w.append("info.input uses route placeholders instead of example values: " + ", ".join(ph[:5]))
    return w


def check(url):
    res = {"url": url, "templated": bool(TEMPLATE.search(url)), "tries": []}
    for m in ((METHOD_HINT[url],) if url in METHOD_HINT else ()) + ("GET", "POST"):
        if DELAY:
            time.sleep(DELAY)
        st, hd, bd = request(m, url)
        if st == 429:  # back off once, honouring Retry-After (capped)
            ra = {k.lower(): v for k, v in hd.items()}.get("retry-after", "2")
            time.sleep(min(float(ra) if str(ra).replace(".", "", 1).isdigit() else 2.0, 10.0))
            st, hd, bd = request(m, url)
        ok, ver, acc, prob = parse_challenge(st, hd, bd)
        res["tries"].append({"method": m, "status": st, "ok": ok, "problem": prob,
                             "body": None if ok else bd[:160].decode("utf-8", "replace")})
        if ok:
            res.update(ok=True, method=m, x402Version=ver,
                       networks=sorted({a.get("network") for a in acc}))
            res["_accepts"] = [{k: a.get(k) for k in ("scheme", "network", "asset", "payTo")} for a in acc]
            lint = lint_bazaar(challenge_obj(hd, bd), m)
            if lint:
                res["lint"] = lint
            return res
    if any("SIWX auth challenge" in (t.get("problem") or "") for t in res["tries"]):
        res.update(ok=True, auth="siwx")
        return res
    if any(t["status"] == 200 for t in res["tries"]):
        res.update(ok=True, free=True, method="GET" if res["tries"][0]["status"] == 200 else "POST")
        return res
    sts = [t["status"] for t in res["tries"]]
    if re.search(r"/mcp/?(?:[?#].*)?$", url) and all(x in (400, 405, 406, 415) for x in sts):
        # MCP Streamable HTTP: x402 payment rides inside JSON-RPC tool calls, not on a bare 402
        res.update(ok=None, inconclusive=True, mcp=True,
                   hint=["MCP endpoint: paid per tool call over JSON-RPC, not testable with a bare HTTP probe"])
        return res
    if all(x in (429, None, 502, 503, 504) for x in sts):
        res.update(ok=None, inconclusive=True,
                   hint=["rate-limited / unreachable during the probe: re-run with --delay"])
        return res
    res["ok"] = False
    hint = []
    if res["templated"]:
        hint.append("route template listed as a URL: list a concrete example (e.g. /stock/AAPL) or answer templates with the 402")
    if 400 in sts or 422 in sts or 415 in sts:
        hint.append("body/params validated before payment: return the 402 first when no payment header is present, validate on the paid retry")
    if 404 in sts or 405 in sts:
        hint.append("route not reachable with this method: answer GET/HEAD with the same 402, or list the method in the manifest")
    if None in sts:
        hint.append("network error/timeout")
    for t in res["tries"]:
        if t["status"] == 402 and t.get("problem") and t["problem"] not in hint:
            hint.append(t["problem"])  # 402 that is not a usable x402 challenge: say why
    res["hint"] = hint
    return res


def _find_path_params(obj, depth=0):
    """Return the first dict found under a key named pathParams (Bazaar-style discovery examples)."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        pp = obj.get("pathParams")
        if isinstance(pp, dict) and pp and all(isinstance(v, (str, int, float)) for v in pp.values()):
            return pp
        for v in obj.values():
            r = _find_path_params(v, depth + 1)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_path_params(v, depth + 1)
            if r:
                return r
    return None


def _fill(u, pp):
    if not pp:
        return u
    u = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: str(pp.get(m.group(1), m.group(0))), u)
    return re.sub(r"/:([A-Za-z_][A-Za-z0-9_]*)", lambda m: "/" + str(pp[m.group(1)]) if m.group(1) in pp else m.group(0), u)


CDP_VALIDATE = "https://api.cdp.coinbase.com/platform/v2/x402/validate"


def cdp_validate(url, method="GET"):
    """Ask Coinbase's public x402 validator (no key) for its verdict on one resource."""
    body = json.dumps({"resource": url, "method": method}).encode()
    req = urllib.request.Request(CDP_VALIDATE, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read())
        except Exception:
            return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": str(e)}
    failed = [f"{c.get('check')}: {c.get('detail')}" for c in d.get("preflight", [])
              if not c.get("passed") and c.get("severity") == "required" and not str(c.get("detail", "")).startswith("Skipped")]
    return {"valid": d.get("valid"), "statusCode": d.get("statusCode"),
            "outcome": (d.get("simulation") or {}).get("outcome"),
            "rejection": (d.get("simulation") or {}).get("rejectionReason"),
            "bazaar_indexed": bool((d.get("index") or {}).get("active")), "failed_required": failed}


def manifest_urls(murl):
    if not re.match(r"https?://", murl):
        # local draft manifest (path or file://): test it before you deploy it
        path = murl[7:] if murl.startswith("file://") else murl
        with open(path, "rb") as fh:
            j = json.loads(fh.read())
        cands = [j.get("url"), j.get("baseUrl"), j.get("resource") if isinstance(j.get("resource"), str) else None]
        for key in ("endpoints", "items", "resources", "data"):
            for e in (j.get(key) or [])[:5] if isinstance(j.get(key), list) else []:
                cands.append(e.get("resource") or e.get("url") if isinstance(e, dict) else e)
        base = ""
        for c in cands:
            m = re.match(r"https?://[^/]+", c or "")
            if m:
                base = m.group(0)
                break
        if not base:
            raise SystemExit("local manifest: no absolute URL found to infer the host; add a top-level \"url\"")
    else:
        st, hd, bd = request("GET", murl, timeout=30, limit=20_000_000)
        if st != 200:
            raise SystemExit(f"manifest {murl} -> HTTP {st}")
        j = json.loads(bd)
        base = re.match(r"https?://[^/]+", murl).group(0)
    out = []
    entries = []
    for key in ("resources", "items", "data", "endpoints"):
        if isinstance(j.get(key), list):
            entries = j[key]
            break
    for x in entries:
        if isinstance(x, str):
            u, pp = x, None
        elif isinstance(x, dict):
            u = x.get("resource") or x.get("url") or x.get("path") or x.get("endpoint")
            if isinstance(u, dict):  # e.g. {"resource": {"url": ...}}
                u = u.get("url") or u.get("resource")
            pp = _find_path_params(x)  # use the seller's own example values for templates
        else:
            continue
        if not isinstance(u, str) or not u:
            continue
        mh = re.match(r"^(GET|POST|PUT|PATCH|DELETE) ", u)
        u = u.split(" ", 1)[1] if mh else u
        u = _fill(u, pp)
        if isinstance(x, dict) and re.search(r"\{[^}]+\}|/:[A-Za-z_]", u):
            ex = x.get("example") if isinstance(x.get("example"), dict) else {}
            concrete = ex.get("url") or ex.get("path")  # e.g. endpoints[].example.path = "/v2/reputation/0xd8dA..."
            if isinstance(concrete, str) and concrete.startswith(("/", "http")):
                u = concrete.split(" ", 1)[1] if re.match(r"^(GET|POST|PUT|PATCH|DELETE) ", concrete) else concrete
        u = u if u.startswith("http") else base + u
        meth = mh.group(1) if mh else (x.get("method") if isinstance(x, dict) and isinstance(x.get("method"), str) else None)
        if meth and meth.upper() in ("PUT", "PATCH", "DELETE"):
            METHOD_HINT[u] = meth.upper()  # probe with the declared method, not just GET/POST
        out.append(u)
    if not out and j.get("services"):
        raise SystemExit("manifest uses a custom 'services' shape with no resource URLs; pass --url for each paid route")
    return out


def send(method, url, body=None, timeout=15, limit=65536):
    """One request with an optional JSON body (used by --openapi to replay documented examples)."""
    data = json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None)
    hdr = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None:
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(url, method=method, data=data, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read(limit)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read(limit)
    except Exception as e:
        return None, {}, str(e).encode()


def _deref(spec, o, depth=0):
    while isinstance(o, dict) and "$ref" in o and depth < 8:
        ref = o["$ref"]
        if not ref.startswith("#/"):
            return {}
        cur = spec
        for part in ref[2:].split("/"):
            cur = cur.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(cur, dict) else {}
        o, depth = cur, depth + 1
    return o if isinstance(o, dict) else {}


def _example(spec, sch, depth=0):
    """A value the seller documented for this schema, or a type-shaped placeholder."""
    sch = _deref(spec, sch or {})
    for k in ("example", "default", "const"):
        if k in sch:
            return sch[k]
    if isinstance(sch.get("examples"), list) and sch["examples"]:
        return sch["examples"][0]
    if isinstance(sch.get("enum"), list) and sch["enum"]:
        return sch["enum"][0]
    for k in ("oneOf", "anyOf", "allOf"):
        if isinstance(sch.get(k), list) and sch[k]:
            return _example(spec, sch[k][0], depth + 1)
    t = sch.get("type")
    t = t[0] if isinstance(t, list) else t
    if t == "object" or "properties" in sch:
        if depth > 4:
            return {}
        req = sch.get("required") or []
        props = sch.get("properties") or {}
        return {k: _example(spec, props[k], depth + 1) for k in req if k in props}
    if t == "array":
        return [_example(spec, sch.get("items") or {}, depth + 1)][: max(1, sch.get("minItems", 1))]
    if t in ("integer", "number"):
        return sch.get("minimum", 1)
    if t == "boolean":
        return True
    fmt = sch.get("format", "")
    return {"uri": "https://example.com/", "email": "test@example.com", "date": "2026-01-01"}.get(fmt, "example")


def openapi_ops(spec_url):
    """Paid operations from an OpenAPI document, each filled with the seller's own documented example input."""
    st, hd, bd = request("GET", spec_url, timeout=30, limit=30_000_000)
    if st != 200:
        raise SystemExit(f"openapi {spec_url} -> HTTP {st}")
    spec = json.loads(bd)
    base = ((spec.get("servers") or [{}])[0].get("url") or re.match(r"https?://[^/]+", spec_url).group(0)).rstrip("/")
    if not base.startswith("http"):
        base = re.match(r"https?://[^/]+", spec_url).group(0) + base
    ops = []
    for path, item in (spec.get("paths") or {}).items():
        common = item.get("parameters") or []
        for m, op in item.items():
            if m.upper() not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not isinstance(op, dict):
                continue
            paid = "x-payment-info" in op or "402" in (op.get("responses") or {})
            ops.append((paid, m.upper(), path, op, common))
    if any(o[0] for o in ops):
        ops = [o for o in ops if o[0]]  # only paid operations when the spec marks them
    out = []
    for _, m, path, op, common in ops:
        url, q = path, {}
        for prm in [_deref(spec, x) for x in common + (op.get("parameters") or [])]:
            v = prm.get("example", _example(spec, prm.get("schema")))
            if prm.get("in") == "path":
                url = url.replace("{" + prm["name"] + "}", urllib.parse.quote(str(v), safe=""))
            elif prm.get("in") == "query" and prm.get("required"):
                q[prm["name"]] = v
        body = None
        rb = _deref(spec, op.get("requestBody") or {})
        js = (rb.get("content") or {}).get("application/json")
        if js is not None:
            body = js.get("example")
            if body is None and isinstance(js.get("examples"), dict) and js["examples"]:
                body = _deref(spec, next(iter(js["examples"].values()))).get("value")
            if body is None:
                body = _example(spec, js.get("schema"))
        full = base + url + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
        # bare = same concrete path, but no query and no body: what a catalog crawler or validator sends
        out.append({"method": m, "path": path, "bare": base + url, "url": full, "body": body})
    return out


def check_openapi(spec_url):
    rows = []
    for o in openapi_ops(spec_url):
        if DELAY:
            time.sleep(DELAY)
        bst = send(o["method"], o["bare"])[0]
        st, hd, bd = send(o["method"], o["url"], o["body"])
        ok, ver, acc, prob = parse_challenge(st, hd, bd)
        rows.append({**o, "bare_status": bst, "status": st, "ok": ok, "problem": None if ok else (prob or f"HTTP {st}"),
                     "detail": None if ok else bd[:160].decode("utf-8", "replace")})
    return rows

def emit_fix(rows, outdir):
    """Write drop-in fix files from rows whose documented example gets a valid 402:
    well-known-x402.json lists each such route with input a crawler can replay,
    and bazaar-info-input.json holds the extensions.bazaar info.input block to add to each route's 402."""
    import os
    os.makedirs(outdir, exist_ok=True)
    good = [r for r in rows if r["ok"]]
    resources, inputs = [], []
    for r in good:
        u = urllib.parse.urlsplit(r["url"])
        q = dict(urllib.parse.parse_qsl(u.query))
        inp = {"type": "http", "method": r["method"]}
        if q:
            inp["queryParams"] = q
        if r["body"] is not None:
            inp["bodyType"] = "json"
            inp["body"] = r["body"]
        inputs.append({"method": r["method"], "path": r["path"], "bare_status": r["bare_status"],
                       "extensions": {"bazaar": {"info": {"input": inp}}}})
        if r["method"] in ("GET", "HEAD") or r["bare_status"] == 402:
            resources.append(r["url"])
    json.dump({"x402Version": 2, "resources": resources}, open(os.path.join(outdir, "well-known-x402.json"), "w"), indent=2)
    json.dump(inputs, open(os.path.join(outdir, "bazaar-info-input.json"), "w"), indent=2)
    post = sum(1 for r in good if r["method"] not in ("GET", "HEAD") and r["bare_status"] != 402)
    print(f"\nwrote {outdir}/well-known-x402.json ({len(resources)} replayable resources) and "
          f"{outdir}/bazaar-info-input.json ({len(inputs)} info.input blocks)"
          + (f"; {post} body-taking routes also need the 402-first change (a manifest URL can't carry a body)" if post else ""))

# ---------------------------------------------------------------------------------------------
# Binance B402 Bazaar (BNB Chain). Public, keyless catalog of x402 v2 resources settled through
# Binance's B402 facilitator. Coinbase's validator rejects these outright (eip155:56, schemes
# eip3009 / permit2-*), so CDP-based tools cannot check them; this profile lints them against
# Binance's own rules (developers.binance.com/docs/onchainpay-x402/b402-bazaar).
B402_API = "https://www.binance.com/bapi/ramp/v1/public/ramp/b402"
B402_SCHEMES = {"eip3009", "permit2-exact", "permit2-upto"}
BSC_ASSETS = {  # lower-case address -> symbol (B402 supported stablecoins seen on BNB Chain)
    "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d": "USD1",
    "0x55d398326f99059ff775485246999027b3197955": "USDT",
    "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": "USDC",
    "0xce24439f2d9c6a2289f741120fe202248b666666": "U",
}
_ADDR = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def b402_items(payto=None, cap=10000):
    """All B402 Bazaar listings (or one merchant's, by payTo). Pages of 100."""
    out, off = [], 0
    while off < cap:
        if payto:
            d = _get_json(f"{B402_API}/bazaar/merchant?payTo={urllib.parse.quote(payto)}&limit=100&offset={off}")
            page = (d.get("data") or {}).get("resources") or []
        else:
            d = _get_json(f"{B402_API}/bazaar/resources?limit=100&offset={off}")
            page = (d.get("data") or {}).get("items") or []
        if not page:
            break
        out += page
        off += 100
        if DELAY:
            time.sleep(DELAY)
    return out


def lint_b402_listing(it):
    """Offline checks on one B402 catalog entry. Returns a list of findings (empty = clean)."""
    w = []
    url = it.get("resource") or ""
    desc = (it.get("description") or "").strip()
    if not desc or desc == url:
        w.append("no description in the settled bazaar blob: B402 fell back to the URL, so agents searching the catalog get no text to match")
    elif len(desc) > 500:
        w.append(f"description is {len(desc)} chars (keep it under 500; CDP rejects longer ones if you also list there)")
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost", "0.0.0.0", "::1") or host.startswith(("127.", "10.", "192.168.")) or host.endswith(".local"):
        w.append(f"listed URL points at {host}: a dev/loopback address got indexed (settle from production, or set resource to the public URL)")
    elif url.startswith("http://"):
        w.append("listed URL is plain http://: agents will send signed payment headers in clear text; list the https URL")
    if TEMPLATE.search(url):
        w.append("listed URL is a route template; list a concrete URL and put the pattern in bazaar.routeTemplate")
    seen = set()
    for a in it.get("accepts") or []:
        sch, net, asset, pay = a.get("scheme"), a.get("network") or "", a.get("asset") or "", a.get("payTo") or ""
        if sch not in B402_SCHEMES:
            w.append(f"scheme {sch!r} is not one B402 settles ({', '.join(sorted(B402_SCHEMES))})")
        if not net.startswith("eip155:"):
            w.append(f"network {net!r} is not CAIP-2 eip155:<chainId>")
        if net == "eip155:56" and asset and asset.lower() not in BSC_ASSETS:
            w.append(f"asset {asset} is not a known B402 stablecoin on BNB Chain (USD1, USDT, USDC, U)")
        if asset and asset == asset.lower() and any(c in asset for c in "abcdef"):
            w.append(f"asset address {asset[:10]}... is all lower-case (not EIP-55 checksummed): clients that compare addresses as strings see a different token than your other listings")
        if pay and not _ADDR.match(pay):
            w.append(f"payTo {pay!r} is not a 0x address")
        key = (sch, net, asset.lower())
        if key in seen:
            w.append(f"duplicate accepts entry for {sch} on {net}")
        seen.add(key)
    return w



TESTNETS = {"eip155:84532", "eip155:11155111", "eip155:97", "eip155:80002", "eip155:43113", "eip155:421614",
            "base-sepolia", "avalanche-fuji", "polygon-amoy", "solana-devnet",
            "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1", "algorand:SGO1GKSzyE7IEPItTxCByw9x8FmnrCDexi9/cOUJOiI=",
            "algorand:SGO1GKSzyE7IEPItTxCByw9x8FmnrCDe"}
_UNSAFE_HOST = re.compile(r"(^|\.)(localhost|rbndr\.us|oast\.(fun|pro|live|site|online|me)|interact\.sh|burpcollaborator\.net|"
                          r"webhook\.site|pipedream\.net|tinyurl\.com|bit\.ly|t\.co|is\.gd|rb\.gy|invalid|test|example|local|internal)$")
_PRIV_IP = re.compile(r"^(0\.|10\.|127\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)")
_WILD = re.compile(r"(^|\.)(sslip\.io|nip\.io|xip\.io|traefik\.me)$")
_WILD_IP = re.compile(r"(\d{1,3})[.-](\d{1,3})[.-](\d{1,3})[.-](\d{1,3})\.[a-z.]+$")


def unsafe_host(url):
    """Why a catalog URL should not be fetched (private/loopback, DNS-rebinding, OOB catcher, shortener), or None.
    Catalogs are self-reported; some entries are SSRF bait aimed at whoever crawls them."""
    p = urlparse(url)
    h = (p.hostname or "").lower()
    if not h:
        return "no host"
    if h in ("0.0.0.0", "::1") or _PRIV_IP.match(h + ".") or h.startswith("[") or re.fullmatch(r"\d+", h):
        return f"private/loopback address {h}"
    if _WILD.search(h):
        m = _WILD_IP.search(h)
        if not m or _PRIV_IP.match(".".join(m.groups()) + "."):
            return f"wildcard DNS name {h} resolves to a private address"
        return None
    if _UNSAFE_HOST.search(h):
        return f"{h} is a loopback, rebinding, callback-catcher, shortener or reserved name"
    return None


def payers(it):
    """30-day unique payers from the catalog's `quality` object (Coinbase CDP discovery), else None."""
    q = it.get("quality") or (it.get("metadata") or {}).get("quality") or {}
    v = q.get("l30DaysUniquePayers") if isinstance(q, dict) else None
    return v if isinstance(v, int) else None


def discovery_items(url, cap=100000, pause=0.15, keep=None):
    """Page through a facilitator's /discovery/resources ({items, pagination:{limit,offset,total}}).
    `keep` filters while paging, so a large catalog (CDP: about 60k items, about 200 MB of JSON) never sits in memory whole."""
    out, off, seen = [], 0, 0
    base = url + ("&" if "?" in url else "?")
    page = 1000 if "api.cdp.coinbase.com" in url else 100
    while seen < cap:
        d = _get_json(f"{base}limit={page}&offset={off}")
        items = d.get("items") or d.get("resources") or (d.get("data") or {}).get("items") or []
        seen += len(items)
        out += [i for i in items if keep is None or keep(i)]
        total = (d.get("pagination") or {}).get("total") or 0
        off += len(items) or page
        if not items or (total and off >= total) or (not total and len(items) < page):
            break
        time.sleep(pause)
    return out


def _desc(it):
    d = it.get("description") or ((it.get("metadata") or {}).get("description"))
    if not d:
        for a in it.get("accepts") or []:
            if a.get("description"):
                return a["description"].strip()
    return (d or "").strip()


def lint_listing(it):
    """Offline checks on one generic discovery-catalog entry (CDP / PayAI / GoPlausible shape)."""
    w = []
    url = it.get("resource") or ""
    desc = _desc(it)
    if not desc or desc == url:
        w.append("no description: catalog search has no text to match")
    elif len(desc) > 500:
        w.append(f"description is {len(desc)} chars (Coinbase's validator rejects over 500)")
    why = unsafe_host(url)
    if why:
        w.append(f"listed URL is not publicly reachable: {why}")
    elif url.startswith("http://"):
        w.append("listed URL is plain http://: list the https URL")
    if TEMPLATE.search(url):
        w.append("listed URL is a route template; list a concrete URL and put the pattern in bazaar.routeTemplate")
    if it.get("x402Version") == 1:
        w.append("x402Version 1 listing: v2 clients and Coinbase's validator expect v2")
    acc = it.get("accepts") or []
    nets = [a.get("network") or "" for a in acc]
    if not acc:
        w.append("listing has no accepts[]")
    if nets and all(n in TESTNETS for n in nets):
        w.append(f"testnet-only listing ({', '.join(sorted(set(nets)))}): no production payment possible")
    legacy = sorted({n for n in nets if n and ":" not in n})
    if legacy:
        w.append(f"network name(s) {', '.join(legacy)} are v1 aliases, not CAIP-2 (e.g. base -> eip155:8453)")
    for n in sorted(set(nets)):
        issue = caip2_issue(n)
        if issue:
            w.append(issue)
    seen = set()
    for a in acc:
        pay = a.get("payTo") or ""
        if not pay:
            w.append(f"accepts entry on {a.get('network')} has no payTo")
        # Same scheme/network/asset/payTo twice is legitimate when the entries differ
        # (e.g. EIP-3009 and Permit2 transfer methods, or two price tiers); flag only exact copies.
        key = json.dumps(a, sort_keys=True, default=str)
        if key in seen:
            w.append(f"identical accepts entry repeated for {a.get('scheme')} on {a.get('network')}")
        seen.add(key)
    return w

B402_SCHEME_FAMILY = {"eip3009": "exact", "permit2-exact": "exact", "permit2-upto": "upto"}


def check_listing(it, linter=None):
    """Live probe of one catalog listing: does the URL still answer with a 402 that offers what the catalog lists?"""
    url = it.get("resource") or ""
    row = {"url": url, "type": it.get("type"), "listing": (linter or lint_listing)(it),
           "lastUpdated": it.get("lastUpdated"), "payers": payers(it)}
    if it.get("type") == "mcp":
        row.update(ok=None, hint=["MCP listing: paid per tool call over JSON-RPC, not testable with a bare HTTP probe"])
        return row
    why = unsafe_host(url)
    if why:
        row.update(ok=None, hint=[f"not probed: {why}"])
        return row
    r = check(url)
    row.update({k: r.get(k) for k in ("ok", "method", "x402Version", "networks", "hint", "lint", "free", "auth", "inconclusive")})
    row["tries"] = [{"method": t["method"], "status": t["status"]} for t in r.get("tries", [])]
    if r.get("ok") and r.get("_accepts") is not None:
        live = {((a.get("scheme") or ""), (a.get("network") or ""), (a.get("asset") or "").lower(), (a.get("payTo") or "").lower())
                for a in r["_accepts"]}
        live_canon = {(k[0], caip2_network(k[1]) or k[1], k[2], k[3]) for k in live}
        stale, spelled = [], []
        for a in it.get("accepts") or []:
            # B402 records the transfer method (eip3009 / permit2-exact / permit2-upto) where the
            # live 402 carries the x402 scheme (exact / upto); compare on the scheme family.
            k = (B402_SCHEME_FAMILY.get(a.get("scheme") or "", a.get("scheme") or ""), (a.get("network") or ""), (a.get("asset") or "").lower(), (a.get("payTo") or "").lower())
            if k not in live and (k[0], caip2_network(k[1]) or k[1], k[2], k[3]) in live_canon:
                spelled.append(f"catalog lists {k[1]!r}, the live 402 says {next(l[1] for l in live if (caip2_network(l[1]) or l[1]) == (caip2_network(k[1]) or k[1]))!r} (same chain, different spelling)")
            elif k not in live:
                stale.append(f"{k[0]} {k[1]} {BSC_ASSETS.get(k[2], k[2][:10])} -> {k[3][:10]}...")
        if stale:
            row["stale"] = stale
        if spelled:
            row["network_spelling"] = sorted(set(spelled))
    return row


def check_b402(it):
    return check_listing(it, lint_b402_listing)


def run_b402(a):
    if a.b402_payto and not re.fullmatch(r"0x[0-9a-fA-F]{40}", a.b402_payto):
        print(f"--b402-payto {a.b402_payto!r} is not a 0x address (40 hex chars)", file=sys.stderr)
        return 2
    try:
        items = b402_items(payto=a.b402_payto)
    except (urllib.error.URLError, ValueError) as e:
        print(f"B402 Bazaar API unavailable: {e}", file=sys.stderr)
        return 2
    label = "B402 Bazaar" + (f" (payTo {a.b402_payto})" if a.b402_payto else "")
    return run_catalog(a, items, label, lint_b402_listing)


def run_discovery(a):
    try:
        keep = (lambda i: (payers(i) or 0) >= a.min_payers) if a.min_payers else None
        items = discovery_items(a.discovery, keep=keep)
        if a.min_payers:
            items.sort(key=lambda i: -(payers(i) or 0))
    except (urllib.error.URLError, ValueError) as e:
        print(f"discovery catalog unavailable: {e}", file=sys.stderr)
        return 2
    if a.b402_payto:
        items = [i for i in items if any((x.get("payTo") or "").lower() == a.b402_payto.lower() for x in i.get("accepts") or [])]
    return run_catalog(a, items, urlparse(a.discovery).netloc, lint_listing)


def run_catalog(a, items, label, linter):
    if a.b402_host:
        items = [i for i in items if re.sub(r"^https?://", "", i.get("resource", "")).split("/")[0] == a.b402_host]
    if a.limit:
        items = items[: a.limit]
    print(f"{label}: {len(items)} listing(s)\n")
    if a.offline:
        rows = [{"url": i.get("resource"), "type": i.get("type"), "listing": linter(i), "ok": None} for i in items]
    elif a.workers > 1:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(a.workers) as ex:
            rows = list(ex.map(lambda i: check_listing(i, linter), items))
    else:
        rows = [check_listing(i, linter) for i in items]
    for r in rows:
        if a.offline:
            mark = "WARN" if r["listing"] else "OK"
        else:
            mark = "SKIP" if r.get("ok") is None else ("FREE" if r.get("free") else "PASS") if r.get("ok") else "FAIL"
            if mark == "PASS" and (r.get("stale") or r.get("listing") or r.get("lint")):
                mark = "WARN"
        tail = ""
        if not a.offline and r.get("ok") is False:
            tail = "  " + " / ".join(f"{t['method']} {t['status']}" for t in r.get("tries", [])) + (" -> " + "; ".join(r.get("hint") or []) if r.get("hint") else "")
        pc = f"  [{r['payers']} payers/30d]" if r.get("payers") is not None else ""
        print(f"{mark:4}  {r['url']}{pc}{tail}")
        for m in r.get("listing") or []:
            print(f"      listing: {m}")
        for m in r.get("stale") or []:
            print(f"      stale:   catalog lists {m}, but the live 402 no longer offers it")
        for m in (r.get("lint") or [])[:3]:
            print(f"      bazaar:  {m}")
    n = len(rows)
    lst = sum(1 for r in rows if r.get("listing"))
    if a.offline:
        print(f"\n{n - lst}/{n} listings clean; {lst} with listing findings")
    else:
        bad = sum(1 for r in rows if r.get("ok") is False)
        stale = sum(1 for r in rows if r.get("stale"))
        skip = sum(1 for r in rows if r.get("ok") is None)
        print(f"\n{n - bad - skip}/{n} listings answer an unpaid request with a usable x402 challenge"
              + (f", {bad} FAIL" if bad else "") + (f", {skip} skipped (MCP/unreachable/unsafe host)" if skip else "")
              + (f"; {stale} stale (live 402 no longer offers what the catalog lists)" if stale else "")
              + (f"; {lst} with listing findings" if lst else ""))
    if a.json:
        json.dump(rows, open(a.json, "w"), indent=1)
    return 1 if any(r.get("ok") is False for r in rows) else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", action="append", default=[], help="manifest URL, or a local JSON file to test a draft before deploying")
    ap.add_argument("--url", action="append", default=[])
    ap.add_argument("--json")
    ap.add_argument("--delay", type=float, default=0.0, help="seconds between requests (be polite to rate-limited hosts)")
    ap.add_argument("--cdp", choices=["fail", "all"], help="also ask Coinbase's public x402 validator (Bazaar preflight) about failing (or all) resources")
    ap.add_argument("--openapi", help="OpenAPI URL: replay each paid operation with the seller's own documented example input, next to a bare probe")
    ap.add_argument("--emit-fix", metavar="DIR", help="with --openapi: write a corrected well-known-x402.json and per-route bazaar info.input blocks to DIR")
    ap.add_argument("--b402", action="store_true", help="check the Binance B402 Bazaar (BNB Chain) catalog instead of a manifest")
    ap.add_argument("--discovery", metavar="URL", help="check a facilitator discovery catalog, e.g. https://facilitator.goplausible.xyz/discovery/resources")
    ap.add_argument("--b402-payto", "--payto", dest="b402_payto", metavar="ADDR", help="with --b402/--discovery: only one merchant's listings (payTo address)")
    ap.add_argument("--b402-host", "--host", dest="b402_host", metavar="HOST", help="with --b402/--discovery: only listings on this host")
    ap.add_argument("--min-payers", type=int, default=0, metavar="N", help="with --discovery: only listings with at least N unique payers in 30 days (uses the catalog's quality.l30DaysUniquePayers, e.g. Coinbase CDP); sorted by payers")
    ap.add_argument("--offline", action="store_true", help="with --b402/--discovery: lint catalog entries only, no live probes")
    ap.add_argument("--limit", type=int, default=0, help="with --b402/--discovery: check at most N listings")
    ap.add_argument("--workers", type=int, default=1, help="with --b402/--discovery: parallel live probes (default 1)")
    a = ap.parse_args()
    global DELAY
    DELAY = a.delay
    if a.discovery:
        return run_discovery(a)
    if a.b402 or a.b402_payto or a.b402_host:
        return run_b402(a)
    if a.openapi:
        rows = check_openapi(a.openapi)
        for r in rows:
            mark = "PASS" if r["ok"] else "FAIL"
            tail = "" if r["ok"] else f"  -> {r['problem']}: {(r['detail'] or '')[:90]}"
            print(f"{mark}  {r['method']:4} {r['url']}  (bare: {r['bare_status']}, with example: {r['status']}){tail}")
        ok = sum(1 for r in rows if r["ok"])
        bare_bad = sum(1 for r in rows if r["ok"] and r["bare_status"] != 402)
        print(f"\n{ok}/{len(rows)} paid operations return a valid 402 with their documented example input"
              + (f"; {bare_bad} of those do NOT return a 402 to a bare unpaid probe (crawlers and validators see a failure)" if bare_bad else ""))
        if a.json:
            json.dump(rows, open(a.json, "w"), indent=1)
        if a.emit_fix:
            emit_fix(rows, a.emit_fix)
        return 0 if ok == len(rows) else 1
    urls = list(a.url)
    for m in a.manifest:
        urls += manifest_urls(m)
    if not urls:
        if a.manifest:
            print("no resource URLs found in the manifest(s)"); return 2
        ap.print_usage(); return 2
    results = [check(u) for u in urls]
    bad = [r for r in results if r["ok"] is False]
    unk = [r for r in results if r["ok"] is None]
    for r in results:
        if r["ok"] is None:
            print(f"SKIP  {r['url']}  " + " / ".join(f"{t['method']} {t['status']}" for t in r["tries"]) + " -> " + r["hint"][0])
            continue
        mark = ("AUTH" if r.get("auth") else "FREE" if r.get("free") else "PASS") if r["ok"] else "FAIL"
        detail = "SIWX identity challenge (auth-only route, not a payment failure)" if r.get("auth") else \
            "answers 200 without payment (free route listed in manifest)" if r.get("free") else \
            f"{r.get('method')} v{r.get('x402Version')} {','.join(r.get('networks', []))}" if r["ok"] else \
            " / ".join(f"{t['method']} {t['status']}" for t in r["tries"]) + (" -> " + "; ".join(r["hint"]) if r["hint"] else "")
        print(f"{mark}  {r['url']}  {detail}")
        for wmsg in r.get("lint", [])[:4]:
            print(f"      WARN bazaar: {wmsg}")
    if a.cdp:
        print("\nCoinbase x402 validator (Bazaar preflight):")
        for r in results:
            if a.cdp == "fail" and r["ok"] is not False:
                continue
            m = r.get("method") or ("POST" if any(t["method"] == "POST" and t["status"] not in (404, 405) for t in r["tries"]) else "GET")
            v = cdp_validate(r["url"], m)
            r["cdp"] = v
            if "error" in v:
                print(f"  ?     {r['url']}  validator error: {v['error']}")
                continue
            tag = "VALID" if v["valid"] else "REJECT"
            extra = "" if v["valid"] else "  " + "; ".join(v["failed_required"][:2] or [v.get("rejection") or ""])
            print(f"  {tag:6} {m:4} {r['url']}  http={v['statusCode']} bazaar_indexed={v['bazaar_indexed']}{extra}")
            if r["ok"] and v.get("statusCode") in (401, 403, 429, 503) and not v["valid"]:
                print(f"         -> you get a 402 but Coinbase's crawler gets {v['statusCode']}: a CDN/WAF rule (e.g. Cloudflare Bot Fight Mode)"
                      " is blocking cloud-hosted clients before your x402 middleware; add a skip rule for the paid paths")
    free = sum(1 for r in results if r.get("free") or r.get("auth"))
    linted = sum(1 for r in results if r.get("lint"))
    print(f"\n{len(results) - len(bad) - free - len(unk)}/{len(results)} resources return a valid unpaid x402 challenge"
          + (f", {free} free/auth-only" if free else "") + (f", {len(bad)} FAIL" if bad else "") + (f", {len(unk)} inconclusive (rate-limited, unreachable or MCP)" if unk else "")
          + (f"; {linted} with bazaar discovery warnings (Coinbase's validator may reject them as 'invalid discovery configuration')" if linted else ""))
    if a.json:
        json.dump([{k: v for k, v in r.items() if not k.startswith("_")} for r in results], open(a.json, "w"), indent=1)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
