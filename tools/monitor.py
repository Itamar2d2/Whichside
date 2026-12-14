#!/usr/bin/env python3
"""Site monitor for whichside.info, run by .github/workflows/monitor.yml.

Checks the site, the domain registration and the SSL certificate every run;
with --heavy it also reads Lighthouse results and checks every external link.
If GOATCOUNTER_TOKEN is set it also pulls traffic stats from the GoatCounter API.
Writes status.json (read by the dashboard) and opens or closes GitHub issues
for problems, so the repo owner gets notified.
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SITE = "https://whichside.info"
HOST = "whichside.info"
GC_API = "https://whichside.goatcounter.com/api/v0"
OWNER = "Itamar2d2"
WARN_DAYS = 30
UA = "Mozilla/5.0 (compatible; whichside-monitor/1.0; +https://github.com/Itamar2d2/whichside)"
HISTORY_LEN = 24 * 7

now = dt.datetime.now(dt.timezone.utc)


def iso(d):
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http(url, method="GET", headers=None, data=None, timeout=30):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, method=method, headers=h, data=data)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return r.status, body, (time.monotonic() - t0) * 1000
    except urllib.error.HTTPError as e:
        return e.code, e.read(), (time.monotonic() - t0) * 1000


def check_site():
    try:
        status, body, ms = http(SITE)
        ok = 200 <= status < 400 and b"WhichSide" in body
        robots = re.search(rb'<meta name="robots" content="([^"]*)"', body)
        return {"status": status, "ms": round(ms), "ok": ok, "size_kb": round(len(body) / 1024),
                "robots": robots.group(1).decode() if robots else "", "checked_at": iso(now)}
    except Exception as e:  # network error, DNS, timeout
        return {"status": 0, "ms": None, "ok": False, "error": str(e)[:200], "checked_at": iso(now)}


def check_domain():
    try:
        status, body, _ = http(f"https://rdap.org/domain/{HOST}")
        r = json.loads(body)
        ev = {e["eventAction"]: e["eventDate"] for e in r.get("events", [])}
        exp = dt.datetime.fromisoformat(ev["expiration"].replace("Z", "+00:00"))
        registrar = None
        for ent in r.get("entities", []):
            if "registrar" in ent.get("roles", []):
                for v in ent.get("vcardArray", [None, []])[1]:
                    if v[0] == "fn":
                        registrar = v[3]
        return {"expires": iso(exp), "days": (exp - now).days, "registrar": registrar}
    except Exception as e:
        return {"error": str(e)[:200]}


def check_ssl():
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((HOST, 443), timeout=20) as s:
            with ctx.wrap_socket(s, server_hostname=HOST) as t:
                cert = t.getpeercert()
        exp = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), dt.timezone.utc)
        issuer = dict(x[0] for x in cert.get("issuer", ()))
        return {"expires": iso(exp), "days": (exp - now).days,
                "issuer": issuer.get("organizationName", "") + " " + issuer.get("commonName", "")}
    except Exception as e:
        return {"error": str(e)[:200]}


def read_lighthouse(path):
    try:
        with open(path) as f:
            r = json.load(f)
        cats = r["categories"]
        a = r["audits"]
        return {k.replace("-", "_"): round(v["score"] * 100) if v.get("score") is not None else None
                for k, v in cats.items()} | {
            "lcp": a.get("largest-contentful-paint", {}).get("displayValue"),
            "cls": a.get("cumulative-layout-shift", {}).get("displayValue"),
            "tbt": a.get("total-blocking-time", {}).get("displayValue"),
        }
    except Exception:
        return None


def check_links(html_path):
    with open(html_path, encoding="utf-8") as f:
        html = f.read()
    urls = set(re.findall(r"https?://[^\s\"'<>()\\`]+", html))
    skip = ("goatcounter.com", "gc.zgo.at", "whichside.info", "fonts.g", "w3.org", "schema.org")
    urls = sorted(u.rstrip(".,;") for u in urls if not any(s in u for s in skip))

    def one(u):
        for method in ("HEAD", "GET"):
            try:
                status, _, _ = http(u, method=method, timeout=25)
            except urllib.error.URLError as e:
                status = "DNS" if isinstance(e.reason, socket.gaierror) else "error"
            except Exception:
                status = "error"
            if status in (405, 403, 400, 429, 501) and method == "HEAD":
                continue
            return u, status
        return u, status

    broken, blocked = [], 0
    with cf.ThreadPoolExecutor(16) as ex:
        for u, status in ex.map(one, urls):
            if status in (404, 410, "DNS"):
                broken.append({"url": u, "status": str(status)})
            elif not (isinstance(status, int) and status < 400):
                blocked += 1
    return {"checked_at": iso(now), "total": len(urls), "broken": broken[:100],
            "broken_count": len(broken), "unverified": blocked}


def goatcounter(token):
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def get(path, **q):
        status, body, _ = http(GC_API + path + "?" + urllib.parse.urlencode(q), headers=h)
        if status != 200:
            raise RuntimeError(f"GoatCounter {path}: HTTP {status} {body[:200].decode('utf-8', 'replace')}")
        return json.loads(body)

    # The API wants RFC 3339 datetimes rounded to the hour, not bare dates.
    start = (now - dt.timedelta(days=29)).strftime("%Y-%m-%dT00:00:00Z")
    end = now.strftime("%Y-%m-%dT%H:00:00Z")
    total = get("/stats/total", start=start, end=end)
    refs = get("/stats/toprefs", start=start, end=end, limit=10)
    pages = get("/stats/hits", start=start, end=end, limit=10)
    locs = get("/stats/locations", start=start, end=end, limit=8)
    return {
        "updated_at": iso(now), "start": start[:10], "end": end[:10], "total_30d": total.get("total"),
        "daily": [{"day": s["day"], "count": s.get("daily", 0)} for s in total.get("stats", [])],
        "refs": [{"name": r.get("name") or "(ישיר)", "count": r.get("count", 0)} for r in refs.get("stats", [])],
        "pages": [{"path": p.get("path"), "title": p.get("title", ""), "count": p.get("count", 0)} for p in pages.get("hits", [])],
        "locations": [{"name": r.get("name"), "count": r.get("count", 0)} for r in locs.get("stats", [])],
    }


def read_scan(path):
    """Summary of the weekly scan that adds people to additions.json."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return {"error": str(e)[:200]}
    adds = sorted(d.get("additions", []), key=lambda x: (x.get("added", ""), x.get("name", "")), reverse=True)
    by_week = {}
    for x in adds:
        by_week[x.get("added")] = by_week.get(x.get("added"), 0) + 1
    return {
        "last": d.get("scan", {}).get("last"),
        "added_last_run": d.get("scan", {}).get("added_last_run"),
        "total": len(adds),
        "pro_palestinian": sum(1 for x in adds if x.get("side") == "P"),
        "pro_israeli": sum(1 for x in adds if x.get("side") == "I"),
        "by_week": [{"day": k, "count": v} for k, v in sorted(by_week.items()) if k],
        "recent": [{k: x.get(k) for k in ("added", "name", "prof", "side", "url")} for x in adds[:12]],
    }


def alerts_for(st):
    out = []
    s = st["site"]
    if not s.get("ok"):
        out.append(("site-down", "האתר whichside.info לא זמין",
                    f"בבדיקה ב־{s['checked_at']} האתר החזיר קוד {s.get('status')} {s.get('error', '')}."))
    d = st.get("domain", {})
    if "days" in d and d["days"] < WARN_DAYS:
        out.append(("domain-expiry", f"הדומיין whichside.info פג בעוד {d['days']} ימים",
                    f"תאריך פקיעה: {d['expires']}. לחדש ב־Porkbun: https://porkbun.com/account/domainsSpeedy"))
    c = st.get("ssl", {})
    if "days" in c and c["days"] < 14:
        out.append(("ssl-expiry", f"תעודת ה־SSL פגה בעוד {c['days']} ימים",
                    f"תאריך פקיעה: {c['expires']}. Cloudflare מחדש אותה לבד (Universal SSL); אם לא, בדוק ב־Cloudflare את SSL/TLS → Edge Certificates."))
    elif "error" in c:
        out.append(("ssl-expiry", "בעיה בתעודת ה־SSL", f"השגיאה: {c['error']}"))
    l = st.get("links") or {}
    if l.get("broken_count"):
        lines = "\n".join(f"- {b['url']} ({b['status']})" for b in l["broken"][:50])
        out.append(("broken-links", f"{l['broken_count']} קישורים שבורים באתר", lines))
    return out


def sync_issues(alerts):
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("No GITHUB_TOKEN; skipping issues", file=sys.stderr)
        return
    api = f"https://api.github.com/repos/{repo}"
    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        status, resp, _ = http(api + path, method=method, headers=h, data=data)
        return status, json.loads(resp or b"null")

    _, open_issues = call("GET", "/issues?state=open&labels=monitor&per_page=100")
    by_key = {}
    for i in open_issues or []:
        m = re.search(r"<!-- monitor:([\w-]+) -->", i.get("body") or "")
        if m:
            by_key[m.group(1)] = i
    active = set()
    for key, title, body in alerts:
        active.add(key)
        if key in by_key:
            continue
        call("POST", "/issues", {"title": "⚠️ " + title, "labels": ["monitor"],
                                 "body": f"<!-- monitor:{key} -->\n@{OWNER}\n\n{body}\n\n"
                                         "_נפתח אוטומטית על ידי ניטור האתר. ייסגר לבד כשהבעיה תיפתר._"})
    for key, issue in by_key.items():
        if key not in active:
            call("POST", f"/issues/{issue['number']}/comments", {"body": "הבעיה נפתרה. סוגר אוטומטית."})
            call("PATCH", f"/issues/{issue['number']}", {"state": "closed"})



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", help="previous status.json")
    ap.add_argument("--out", required=True)
    ap.add_argument("--heavy", action="store_true")
    ap.add_argument("--html", default="index.html")
    ap.add_argument("--additions", default="additions.json")
    ap.add_argument("--lh-mobile")
    ap.add_argument("--lh-desktop")
    a = ap.parse_args()

    prev = {}
    if a.prev and os.path.exists(a.prev):
        try:
            with open(a.prev) as f:
                prev = json.load(f)
        except Exception:
            prev = {}

    st = {"updated_at": iso(now), "site": check_site(), "domain": check_domain(), "ssl": check_ssl()}
    hist = prev.get("history", []) + [{"t": iso(now), "ms": st["site"]["ms"], "status": st["site"]["status"]}]
    st["history"] = hist[-HISTORY_LEN:]
    up = [h for h in st["history"] if h["status"] and 200 <= h["status"] < 400]
    st["uptime_7d"] = round(100 * len(up) / len(st["history"]), 2)

    if a.heavy:
        mob = read_lighthouse(a.lh_mobile) if a.lh_mobile else None
        desk = read_lighthouse(a.lh_desktop) if a.lh_desktop else None
        st["pagespeed"] = {"checked_at": iso(now), "mobile": mob, "desktop": desk} if (mob or desk) else prev.get("pagespeed")
        st["links"] = check_links(a.html)
    else:
        st["pagespeed"] = prev.get("pagespeed")
        st["links"] = prev.get("links")

    token = os.environ.get("GOATCOUNTER_TOKEN")
    if token:
        try:
            st["goatcounter"] = goatcounter(token)
        except Exception as e:
            st["goatcounter"] = prev.get("goatcounter")
            st["goatcounter_error"] = str(e)[:200]
    else:
        st["goatcounter"] = prev.get("goatcounter")

    st["scan"] = read_scan(a.additions)

    alerts = alerts_for(st)
    st["alerts"] = [{"key": k, "title": t} for k, t, _ in alerts]
    with open(a.out, "w") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    print(json.dumps({k: v for k, v in st.items() if k not in ("history", "goatcounter", "links")}, ensure_ascii=False, indent=1))
    sync_issues(alerts)


if __name__ == "__main__":
    main()
