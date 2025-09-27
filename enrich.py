import re
import time
import random
from dataclasses import dataclass
from typing import Optional, Tuple, List

import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import urllib.robotparser as robotparser
import tldextract


LINKEDIN_RE = re.compile(r"https?://(?:www\.)?linkedin\.com/company/[A-Za-z0-9\-._/]+", re.IGNORECASE)


@dataclass
class Enriched:
    linkedin_url: Optional[str]
    team_size_bucket: Optional[str]


class RateLimiter:
    def __init__(self, min_delay_s: float = 10.0):
        self.min_delay_s = min_delay_s
        self._last = 0.0

    def wait(self):
        now = time.time()
        elapsed = now - self._last
        if elapsed < self.min_delay_s:
            time.sleep(self.min_delay_s - elapsed)
        self._last = time.time()


def normalize_domain(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        parts = tldextract.extract(url)
        if parts.registered_domain:
            return parts.registered_domain.lower()
    except Exception:
        pass
    try:
        host = urlparse(url).hostname or ""
        return host.lower() if host else None
    except Exception:
        return None


def can_fetch(url: str, user_agent: str = "LeadBot/1.0") -> bool:
    try:
        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        rp = robotparser.RobotFileParser()
        rp.set_url(robots_url)
        # Use short timeout fetch via httpx (robotparser can fetch itself, but no timeout control)
        try:
            with httpx.Client(timeout=httpx.Timeout(8.0)) as client:
                resp = client.get(robots_url)
                if resp.status_code >= 400:
                    # Conservatively allow if robots missing/unavailable
                    return True
                rp.parse(resp.text.splitlines())
        except Exception:
            return True
        return rp.can_fetch(user_agent, url)
    except Exception:
        return True


def fetch(url: str, client: httpx.Client, limiter: RateLimiter) -> Optional[str]:
    if not can_fetch(url):
        return None
    limiter.wait()
    try:
        r = client.get(url, headers={"User-Agent": _ua()}, follow_redirects=True)
        if r.status_code >= 400:
            return None
        return r.text
    except Exception:
        return None


def _ua() -> str:
    uas = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    ]
    return random.choice(uas)


def find_linkedin(html: str) -> Optional[str]:
    if not html:
        return None
    m = LINKEDIN_RE.search(html)
    return m.group(0) if m else None


def count_team_members(html: str) -> int:
    if not html:
        return 0
    soup = BeautifulSoup(html, "lxml")

    # Heuristics: look for blocks that often denote people/team members
    candidate_selectors = [
        '[class*="team"] [class*="member"]',
        '[class*="team"] .card',
        '[class*="team"] [class*="person"]',
        '[class*="member"]',
        '[class*="people"] [class*="person"]',
        'section[id*="team"] [class*="person"]',
        'section[id*="team"] article',
    ]

    candidates = []
    for sel in candidate_selectors:
        candidates.extend(soup.select(sel))

    # Extract name-like texts from candidates (two words with letters)
    names: List[str] = []
    for el in candidates:
        text = " ".join(
            t.strip() for t in el.get_text(" ", strip=True).split() if t.strip()
        )
        if not text:
            continue
        # simple heuristic: 2+ words and at least one space
        words = [w for w in re.split(r"\s+", text) if re.search(r"[A-Za-zÀ-ÖØ-öø-ÿ]", w)]
        if len(words) >= 2:
            # avoid very long blocks
            if len(text) <= 80:
                names.append(text)

    # Deduplicate by normalized value
    norm = set()
    for n in names:
        s = re.sub(r"[^a-z]+", " ", n.lower()).strip()
        if s:
            norm.add(s)
    return len(norm)


def bucket_team_size(n: int) -> Optional[str]:
    if n <= 0:
        return None
    if n <= 10:
        return "1–10"
    if n <= 50:
        return "11–50"
    if n <= 200:
        return "51–200"
    return "200+"


def enrich_website(base_url: str, client: Optional[httpx.Client] = None, limiter: Optional[RateLimiter] = None) -> Enriched:
    if not base_url:
        return Enriched(None, None)
    if client is None:
        client = httpx.Client(timeout=httpx.Timeout(12.0))
    if limiter is None:
        limiter = RateLimiter(10.0)

    try:
        homepage_html = fetch(base_url, client, limiter)
        linkedin = find_linkedin(homepage_html) if homepage_html else None

        # Probe common team/about pages
        if homepage_html:
            paths = [
                "",  # already fetched
                "team",
                "our-team",
                "people",
                "about",
                "about-us",
                "over-ons",
                "ons-team",
            ]

            total_found = 0
            for p in paths:
                if p == "":
                    html = homepage_html
                else:
                    url = urljoin(base_url.rstrip("/") + "/", p)
                    html = fetch(url, client, limiter)
                if not html:
                    continue
                if not linkedin:
                    linkedin = find_linkedin(html)
                total_found = max(total_found, count_team_members(html))

            bucket = bucket_team_size(total_found)
            return Enriched(linkedin, bucket)
        else:
            return Enriched(linkedin, None)
    except Exception:
        return Enriched(None, None)


__all__ = [
    "Enriched",
    "RateLimiter",
    "normalize_domain",
    "enrich_website",
]

