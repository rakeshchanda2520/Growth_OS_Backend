"""Research Agent's eyes: read ONE public page the founder or agency pasted (a LinkedIn company page, an X
profile, a company website). Like a link preview: honest user agent, no login, no evasion. If a site refuses
automated reads (LinkedIn personal profiles answer HTTP 999), we say so and ask for pasted text instead."""
import html
import ipaddress
import json
import re
import socket
from urllib.parse import urljoin, urlparse

import httpx

UA = "Mozilla/5.0 (compatible; GrowthOS-LinkPreview/1.0)"
MAX_BYTES = 4_000_000
BLOCKED_NOTE = ("LinkedIn doesn't let apps read personal profiles automatically. Paste the profile's About "
                "section and 2-3 recent posts below, or add a company page, X or website link instead.")


def _check_public(url: str):
    """SSRF guard: only http(s) to public internet addresses.
    ponytail: resolve-then-connect leaves a DNS-rebinding window; pin the resolved IP if this ever runs
    somewhere with sensitive internal services."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Only http(s) links can be read")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror:
        raise ValueError(f"Couldn't find {p.hostname}")
    if any(not ipaddress.ip_address(i[4][0]).is_global for i in infos):
        raise ValueError("That link points to a private network address")


def fetch(url: str) -> tuple[str, int, str]:
    """(final_url, status, html). Follows up to 4 redirects, re-checking each hop."""
    for _ in range(5):
        _check_public(url)
        with httpx.stream("GET", url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=15,
                          follow_redirects=False) as r:
            if r.is_redirect and "location" in r.headers:
                url = urljoin(url, r.headers["location"])
                continue
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    break
            return url, r.status_code, body.decode(r.encoding or "utf-8", "replace")
    raise ValueError("Too many redirects")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _meta(page: str) -> dict:
    out = {}
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        key = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)', tag, re.I)
        val = re.search(r'content\s*=\s*["\']([^"\']*)', tag, re.I)
        if key and val:
            out.setdefault(key.group(1).lower(), html.unescape(val.group(1)).strip())
    return out


def _jsonld(page: str) -> list[dict]:
    nodes = []
    for raw in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            nodes += d.get("@graph", [d]) if isinstance(d, dict) else []
    return [n for n in nodes if isinstance(n, dict)]


def visible_text(page: str, limit: int = 5000) -> str:
    page = re.sub(r"<(script|style|noscript|svg|head|nav|footer)\b.*?</\1>", " ", page, flags=re.S | re.I)
    return _clean(page)[:limit]


def parse(url: str, status: int, page: str) -> dict:
    """Pure function (testable offline): page -> profile facts."""
    host = (urlparse(url).hostname or "").lower()
    meta, ld = _meta(page), _jsonld(page)
    out = {"url": url, "source": "website", "blocked": False, "note": "", "name": "", "headline": "", "about": "",
           "company": "", "website": "", "industry": "", "size": "", "posts": [], "text": ""}
    if "linkedin.com" in host:
        out["source"] = "linkedin_company" if "/company/" in url or "/school/" in url else "linkedin_profile"
    elif host.endswith("x.com") or host.endswith("twitter.com"):
        out["source"] = "x"
    if status in (401, 403, 429, 999) or "authwall" in url or (out["source"] == "linkedin_profile" and not meta):
        note = (BLOCKED_NOTE if out["source"] == "linkedin_profile" else
                "LinkedIn didn't let us read this company page right now. Try again later, or paste its About text and a few posts below."
                if out["source"] == "linkedin_company" else
                f"This site didn't allow an automated read (HTTP {status}). Paste the key text below instead.")
        return {**out, "blocked": True, "note": note}
    if status >= 400:
        return {**out, "blocked": True, "note": f"The page returned an error (HTTP {status}). Check the link."}

    tm = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    title = meta.get("og:title") or (_clean(tm.group(1)) if tm else "")
    desc = meta.get("og:description") or meta.get("description", "")
    org = next((n for n in ld if n.get("@type") == "Organization"), {})
    person = next((n for n in ld if n.get("@type") == "Person"), {})
    # posts/articles published as structured data (LinkedIn profiles do this for logged-out visitors)
    out["posts"] = [_clean(n.get("text") or n.get("articleBody") or "") for n in ld
                    if n.get("@type") in ("DiscussionForumPosting", "SocialMediaPosting") and (n.get("text") or n.get("articleBody"))][:10]
    articles = [_clean(n["headline"]) for n in ld if n.get("@type") == "Article" and n.get("headline")][:8]
    if person:
        jobs = person.get("jobTitle")
        works = [w.get("name", "").strip() for w in _as_list(person.get("worksFor")) if isinstance(w, dict)]
        out.update(name=person.get("name", ""), company=works[0] if works else "",
                   headline=" · ".join(_as_list(jobs)) + (f" at {', '.join(works[:2])}" if works else ""),
                   about=_clean(person.get("description", "")) or desc)
        if articles:
            out["about"] += "\nArticles they wrote: " + "; ".join(articles)
        return out
    if out["source"] == "linkedin_company":
        out["company"] = org.get("name") or title.split(" | ")[0]
        out["name"] = out["company"]
        out["headline"] = org.get("slogan") or desc
        out["about"] = org.get("description") or desc
        sa = org.get("sameAs")
        out["website"] = sa if isinstance(sa, str) else (sa or [""])[0]
        for label, key in (("Industry", "industry"), ("Company size", "size"), ("Website", "website")):
            m = re.search(rf"{label}\s*</dt>\s*<dd[^>]*>(.*?)</dd>", page, re.S)
            if m and not out[key]:
                out[key] = _clean(m.group(1)).replace("External link for " + out["company"], "").strip()
        out["posts"] = out["posts"] or [_clean(p) for p in re.findall(
            r'data-test-id="main-feed-activity-card__commentary"[^>]*>(.*?)</p>', page, re.S)][:10]
    elif out["source"] == "x":
        m = re.match(r"(.*?)\s*\(@(\w+)\)", title)
        out["name"] = m.group(1) if m else title.replace(" / X", "").replace(" on X", "")
        out["headline"] = out["about"] = desc
    else:  # any website: the brand's own words
        domain = host.removeprefix("www.").split(".")[0].capitalize()
        out["name"] = out["company"] = org.get("name") or meta.get("og:site_name") or domain
        out["headline"], out["about"] = desc, org.get("description") or desc
        out["website"] = url
        out["text"] = visible_text(page)
    return out


def _as_list(v) -> list:
    return v if isinstance(v, list) else [v] if v else []


def read_link(url: str, follow_website: bool = True) -> dict:
    """Read a public link; for a LinkedIn company page also skim the company's own website for brand voice."""
    final, status, page = fetch(url.strip())
    info = parse(final, status, page)
    if follow_website and info["source"] == "linkedin_company" and info["website"].startswith("http"):
        try:
            site = parse(*fetch(info["website"]))
            info["text"] = site["text"]
            info["about"] = info["about"] or site["about"]
        except (ValueError, httpx.HTTPError):
            pass  # the LinkedIn page alone is still useful
    return info


def to_profile(info: dict) -> dict:
    """Map what we read onto the onboarding fields (the founder confirms/edits before research runs)."""
    facts = [f"{k}: {info[k]}" for k in ("headline", "industry", "size", "website")
             if info.get(k) and info[k] != info.get("about")]
    text = "\n".join(filter(None, [info.get("about", ""), "; ".join(facts),
                                   f"From their website: {info['text'][:2500]}" if info.get("text") else ""]))
    return {"name": info.get("name", ""), "company": info.get("company") or info.get("name", ""),
            "bio": (info.get("headline") or info.get("about", ""))[:400], "profile_url": info["url"],
            "profile_text": text[:8000], "posts": info.get("posts", [])}
