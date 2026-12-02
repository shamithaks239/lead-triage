import asyncio
import html
import ipaddress
import re
import socket
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx

from app.config import settings
from app.llm import make_event

# ---------- 1. Constants ----------

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in",
    "ymail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
    "gmx.com", "mail.com", "zoho.com", "rediffmail.com", "yandex.com",
}

EMAIL_FORMAT_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# A valid public domain: labels separated by dots, ending in a letters-only TLD
DOMAIN_RE = re.compile(
    r"^(?=.{4,253}$)([a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$"
)

MAX_REDIRECTS = 3
MAX_BODY_BYTES = 100_000          # we only need the <title>, not the whole page
ALLOWED_PORTS = (None, 80, 443)   # block things like :5432 or :6379
USER_AGENT = "LeadTriageBot/1.0 (+lead verification)"


class UnsafeUrlError(Exception):
    """Raised when a URL points somewhere we must never connect to."""


class RedirectError(Exception):
    """Raised on redirect loops / too many redirects."""


# ---------- 2. SSRF protection ----------

def is_public_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str.split("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:      # ::ffff:127.0.0.1 trick
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def assert_safe_url(url: str) -> None:
    """Raise UnsafeUrlError unless the URL is http(s) and resolves ONLY to public IPs."""
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"scheme '{parsed.scheme}' not allowed")
    if not parsed.hostname:
        raise UnsafeUrlError("no hostname")
    if parsed.port not in ALLOWED_PORTS:
        raise UnsafeUrlError(f"port {parsed.port} not allowed")

    host = parsed.hostname

    # If the host is already an IP address, check it directly
    try:
        ipaddress.ip_address(host)
        if not is_public_ip(host):
            raise UnsafeUrlError(f"{host} is not a public IP")
        return
    except ValueError:
        pass  # it's a normal hostname, resolve it below

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ips = {info[4][0] for info in infos}
    if not ips:
        raise UnsafeUrlError("hostname did not resolve")
    for ip in ips:
        if not is_public_ip(ip):
            raise UnsafeUrlError(f"{host} resolves to non-public address {ip}")


# ---------- 3. DNS / MX check ----------

async def check_dns(domain: str) -> Tuple[bool, bool, Optional[str]]:
    """Returns (domain_valid, has_mx, error_message)."""
    if not DOMAIN_RE.match(domain):
        return False, False, f"invalid domain format: '{domain[:60]}'"

    try:
        resolver = dns.asyncresolver.Resolver()
    except dns.resolver.NoResolverConfiguration:
        resolver = dns.asyncresolver.Resolver(configure=False)
        resolver.nameservers = ["1.1.1.1", "8.8.8.8"]
    resolver.lifetime = 4  # total seconds allowed for the lookup

    # 1) Try MX records (mail servers)
    try:
        answers = await resolver.resolve(domain, "MX")
        real_mx = [r for r in answers if str(r.exchange).strip(".") != ""]
        if real_mx:
            return True, True, None
        return True, False, "domain publishes a null MX (does not accept email)"
    except dns.resolver.NXDOMAIN:
        return False, False, f"domain does not exist (NXDOMAIN): {domain}"
    except dns.resolver.NoAnswer:
        pass  # no MX, but the domain might still exist; check A records below
    except (dns.resolver.NoNameservers, dns.exception.Timeout) as err:
        return False, False, f"DNS lookup failed: {type(err).__name__}"
    except Exception as err:
        return False, False, f"DNS error: {type(err).__name__}"

    # 2) No MX: fall back to A record (email standards allow this)
    try:
        await resolver.resolve(domain, "A")
        return True, False, None
    except dns.resolver.NXDOMAIN:
        return False, False, f"domain does not exist (NXDOMAIN): {domain}"
    except dns.resolver.NoAnswer:
        return False, False, f"domain has no MX or A records: {domain}"
    except Exception as err:
        return False, False, f"DNS error: {type(err).__name__}"


# ---------- 4. Website check ----------

def extract_title(body: bytes) -> Optional[str]:
    text = body.decode("utf-8", errors="replace")
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    title = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
    return title[:200] or None


async def get_with_safe_redirects(url: str) -> Tuple[int, Optional[str]]:
    """GET a URL. Follows redirects manually so every hop is safety-checked."""
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.http_timeout_seconds),
        follow_redirects=False,                 # WE control redirects
        headers={"User-Agent": USER_AGENT},
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            await assert_safe_url(url)          # check BEFORE every request

            async with client.stream("GET", url) as resp:
                is_redirect = resp.status_code in (301, 302, 303, 307, 308)
                if is_redirect and "location" in resp.headers:
                    url = urljoin(url, resp.headers["location"])
                    continue

                title = None
                content_type = resp.headers.get("content-type", "")
                if resp.status_code < 400 and "html" in content_type.lower():
                    body = b""
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) >= MAX_BODY_BYTES:
                            break
                    title = extract_title(body)
                return resp.status_code, title

    raise RedirectError("too many redirects")


async def check_website(domain: str) -> Dict[str, Any]:
    """Try https first, then http. Never raises; returns result + errors."""
    result: Dict[str, Any] = {"live": False, "status": None, "title": None, "errors": []}

    if not DOMAIN_RE.match(domain):
        result["errors"].append(f"website check skipped: invalid domain '{domain[:60]}'")
        return result

    for scheme in ("https", "http"):
        url = f"{scheme}://{domain}/"
        try:
            status, title = await asyncio.wait_for(
                get_with_safe_redirects(url),
                timeout=settings.http_timeout_seconds + 3,   # hard cap for the whole attempt
            )
            result["status"] = status
            result["title"] = title
            # "live" = server answered and it is not a 404 / server error.
            # 401/403/429 mean "site exists but blocks bots", so still counts.
            result["live"] = status < 400 or status in (401, 403, 429)
            return result
        except UnsafeUrlError as err:
            result["errors"].append(f"blocked unsafe URL: {err}")
            return result                       # do NOT retry over http
        except asyncio.TimeoutError:
            result["errors"].append(f"{scheme}: timed out")
        except RedirectError as err:
            result["errors"].append(f"{scheme}: {err}")
        except (httpx.HTTPError, OSError) as err:
            result["errors"].append(f"{scheme}: {type(err).__name__}")

    return result


# ---------- 5. Main function ----------

async def enrich_lead(
    email: Optional[str], company_domain: Optional[str]
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Returns (enrichment_dict, trace_events). Never raises."""
    errors: List[str] = []
    trace: List[Dict[str, Any]] = []

    enrichment: Dict[str, Any] = {
        "domain_valid": False,
        "is_free_email": False,
        "website_live": False,
        "website_status_code": None,
        "website_title": None,
        "enrichment_errors": errors,
        # extra detail that helps the audit trail
        "email_domain": None,
        "has_mx": False,
        "checked_website_domain": None,
    }

    try:
        # --- Step A: email → domain, free-email flag ---
        email_domain = None
        if email:
            if EMAIL_FORMAT_RE.match(email):
                email_domain = email.split("@")[1].lower()
            else:
                errors.append(f"malformed email: '{email[:60]}'")
        enrichment["email_domain"] = email_domain
        enrichment["is_free_email"] = bool(email_domain and email_domain in FREE_EMAIL_DOMAINS)

        # --- Step B: DNS/MX on the email domain (or company domain if no email) ---
        domain_to_check = email_domain or company_domain
        if domain_to_check:
            valid, has_mx, dns_error = await check_dns(domain_to_check)
            enrichment["domain_valid"] = valid
            enrichment["has_mx"] = has_mx
            if dns_error:
                errors.append(dns_error)
        else:
            errors.append("no email or domain available to verify")

        # --- Step C: which website should we visit? ---
        website_domain = company_domain
        if not website_domain and email_domain and email_domain not in FREE_EMAIL_DOMAINS:
            website_domain = email_domain               # infer from business email
        if website_domain in FREE_EMAIL_DOMAINS:        # "company site: gmail.com" is not a site
            errors.append(f"'{website_domain}' is a free email provider, not a company website")
            website_domain = None

        if website_domain:
            enrichment["checked_website_domain"] = website_domain
            site = await check_website(website_domain)
            enrichment["website_live"] = site["live"]
            enrichment["website_status_code"] = site["status"]
            enrichment["website_title"] = site["title"]
            errors.extend(site["errors"])

        ok = enrichment["domain_valid"] or enrichment["website_live"]
        trace.append(make_event(
            "enrichment", ok,
            f"domain_valid={enrichment['domain_valid']}, free_email={enrichment['is_free_email']}, "
            f"website_live={enrichment['website_live']}, status={enrichment['website_status_code']}, "
            f"errors={len(errors)}",
        ))
    except Exception as err:   # last safety net: enrichment must never crash the pipeline
        errors.append(f"unexpected enrichment error: {type(err).__name__}")
        trace.append(make_event("enrichment", False, f"unexpected error: {type(err).__name__}"))

    return enrichment, trace