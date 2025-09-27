import os
import time
import random
from typing import List, Dict, Optional
from urllib.parse import quote_plus, unquote

from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

GOOGLE_MAPS_URL = "https://www.google.com/maps"

class MapsScraper:
    """
    Scrapes Google Maps results for a given keyword + location using Playwright (sync API).

    Returns a list of dicts with: name, website, place_url.
    Implements infinite scroll, throttling, retries, and tolerant selectors.
    """

    def __init__(self, headless: bool = True, base_delay_s: float = 10.0):
        self.headless = headless
        self.base_delay_s = base_delay_s  # ~1 query per 10s guidance
        self.play = None
        self.browser = None
        self.context = None
        self.page = None

    # ---------- lifecycle ----------

    def start(self):
        """Launch a persistent context so cookie/consent persists across runs."""
        self.play = sync_playwright().start()
        try:
            # persistent profile keeps consent
            self.context = self.play.chromium.launch_persistent_context(
                user_data_dir="./.pw-user",
                headless=self.headless,
                viewport={"width": 1280, "height": 900},
                locale="en-US",
                user_agent=self._random_ua(),
            )
        except Exception as e:
            raise RuntimeError(
                "Playwright Chromium not installed. Run:\n  python3 -m pip install playwright\n  python3 -m playwright install chromium"
            ) from e

        # reuse existing page if any, otherwise create one
        if len(self.context.pages) > 0:
            self.page = self.context.pages[0]
        else:
            self.page = self.context.new_page()

        # Try to accept consent proactively (no-op if already accepted)
        try:
            self._pre_accept_google_consent()
        except Exception:
            pass

    def stop(self):
        try:
            if self.context:
                self.context.close()
        finally:
            if self.play:
                self.play.stop()

    def _random_ua(self) -> str:
        uas = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
        ]
        return random.choice(uas)

    # ---------- main search ----------

    @retry(
        reraise=True,
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=2, min=4, max=60),
        retry=retry_if_exception_type((PlaywrightTimeoutError, RuntimeError)),
    )
    def search(self, keyword: str, location: str) -> List[Dict[str, Optional[str]]]:
        if not self.page:
            raise RuntimeError("Call start() before search().")

        query = f"{keyword} in {location}"
        search_url = f"{GOOGLE_MAPS_URL}/search/{quote_plus(query)}?hl=en&gl=nl"
        self.page.goto(search_url, wait_until="domcontentloaded", timeout=60000)
        self._accept_cookies_if_present()
        self._wait_for_results()

        results: List[Dict[str, Optional[str]]] = []
        processed = 0
        stable_rounds = 0

        while True:
            self._check_captcha()

            # Find the results container (left pane)
            feed = self._results_feed()
            if feed is None:
                # capture debug and exit gracefully
                self._debug_dump("no_results_feed")
                break

            # Prefer grabbing anchors to places directly
            anchors = feed.locator('a[href*="/maps/place/"]')
            count = anchors.count()

            print(f"[Maps] Detected {count} cards (processed {processed}).")

            # Process newly appeared anchors
            for i in range(processed, count):
                anchor = anchors.nth(i)
                try:
                    entry = self._extract_from_anchor(anchor)
                    if entry is None:
                        continue

                    # Open details panel to try website extraction.
                    # Using modifier ensures the click focuses item in panel.
                    anchor.click(timeout=10000)
                    self.page.wait_for_timeout(800)

                    website = self._extract_website_from_sidebar()
                    if website:
                        entry["website"] = website

                    results.append(entry)
                    print(f"[Maps] Saved: {entry.get('name')} | website={bool(entry.get('website'))}")

                except PlaywrightTimeoutError:
                    continue
                except Exception:
                    # continue on per-item failures
                    continue
                finally:
                    self._throttle(0.6, 1.2)

            # update loop stability checks
            if count == processed:
                stable_rounds += 1
            else:
                stable_rounds = 0
            processed = count

            # scroll feed to load more; stop after several stable rounds
            self._scroll_results_panel(feed)
            if stable_rounds >= 3:
                break

        print(f"[Maps] Returning {len(results)} rows from this query.")
        return results

    # ---------- helpers: consent / waits / scroll ----------

    def _accept_cookies_if_present(self):
        selectors = [
            'button:has-text("Accept all")',
            'button:has-text("I agree")',
            'button:has-text("Accept")',
            'button:has-text("Agree")',
            'button:has-text("Alles accepteren")',
            'div[role="dialog"] button:has-text("Accept")',
            'div[role="dialog"] button:has-text("Akkoord")',
            'button[aria-label="Accept all"]',
        ]
        for sel in selectors:
            try:
                btn = self.page.locator(sel)
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=2000)
                    return
            except Exception:
                continue
        # also try inside iframes
        try:
            for frame in self.page.frames:
                for sel in selectors:
                    try:
                        btn = frame.locator(sel)
                        if btn.count() > 0 and btn.first.is_visible():
                            btn.first.click(timeout=2000)
                            return
                    except Exception:
                        continue
        except Exception:
            pass

    def _pre_accept_google_consent(self):
        url = (
            "https://consent.google.com/m?continue=https://www.google.com/maps"
            "&gl=nl&m=0&pc=shp&hl=en&src=1"
        )
        self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        for sel in (
            'button:has-text("Accept all")',
            'button:has-text("I agree")',
            'button:has-text("Accept")',
            'button:has-text("Akkoord")',
            'form [type=\"submit\"]:has-text(\"Accept\")',
        ):
            try:
                el = self.page.locator(sel)
                if el.count() > 0 and el.first.is_visible():
                    el.first.click()
                    self.page.wait_for_timeout(800)
                    break
            except Exception:
                continue

    def _wait_for_results(self):
        try:
            self.page.wait_for_selector(
                'div[role="feed"], div[aria-label*="Results"], div[aria-label*="Search results"], a[href*="/maps/place/"]',
                timeout=45000,
            )
        except PlaywrightTimeoutError:
            time.sleep(3)
            self.page.wait_for_selector(
                'div[role="feed"], div[aria-label*="Results"], div[aria-label*="Search results"], a[href*="/maps/place/"]',
                timeout=30000,
            )

    def _results_feed(self):
        for sel in ('div[role="feed"]',
                    'div[aria-label*="Results"]',
                    'div[aria-label*="Search results"]',
                    'section[aria-label*="Results"]'):
            try:
                feed = self.page.locator(sel)
                if feed.count() > 0:
                    return feed.first
            except Exception:
                continue
        return None

    def _scroll_results_panel(self, feed_locator):
        if feed_locator is None:
            return
        try:
            for _ in range(6):
                feed_locator.evaluate("el => el.scrollBy(0, el.scrollHeight)")
                self._throttle(0.6, 1.2)
        except Exception:
            pass

    # ---------- extraction ----------

    def _extract_from_anchor(self, anchor) -> Optional[Dict[str, Optional[str]]]:
        """Extract name + place_url from a result anchor inside the feed."""
        name, place_url = None, None
        try:
            href = anchor.get_attribute("href")
            if href:
                place_url = "https://www.google.com" + href if href.startswith("/") else href

            # name priority: aria-label -> innerText -> decode from href (/place/<Name>/)
            name = (anchor.get_attribute("aria-label") or "").strip()
            if not name:
                txt = (anchor.inner_text() or "").strip()
                if txt:
                    name = txt
            if not name and href:
                import re
                m = re.search(r"/place/([^/]+)/", href)
                if m:
                    name = unquote(m.group(1)).replace("+", " ").strip()
        except Exception:
            pass

        if not name:
            return None

        return {
            "name": name,
            "website": self._extract_card_website(anchor),
            "place_url": place_url,
        }

    def _extract_card_website(self, anchor) -> Optional[str]:
        """Pull website links that are rendered directly inside the result card."""
        try:
            card_locator = anchor.locator(
                "xpath=ancestor::div[contains(@class, 'Nv2PK') or contains(@class, 'lMbq3e')]"
            )
            if card_locator.count() == 0:
                return None
            card = card_locator.first
            links = card.locator("a[href^='http']")
        except Exception:
            return None

        try:
            count = links.count()
        except Exception:
            return None

        for idx in range(count):
            try:
                href = (links.nth(idx).get_attribute("href") or "").strip()
            except Exception:
                continue
            if not href:
                continue
            if not (href.startswith("http://") or href.startswith("https://")):
                continue
            if "google." in href:
                continue
            return href
        return None

    def _extract_website_from_sidebar(self) -> Optional[str]:
        # common website selectors (different locales)
        candidates = [
            'a:has-text("Website")',
            'a[aria-label*="Website"]',
            'a[href^="http"]:has-text("Website")',
            'a[href^="http"]:has([aria-label*="Website"])',
            # fallbacks by language (NL/DE/FR/ES/IT)
            'a:has-text("Website bezoeken")',
            'a:has-text("Webseite")',
            'a:has-text("Site internet")',
            'a:has-text("Sitio web")',
            'a:has-text("Sito web")',
        ]
        for sel in candidates:
            try:
                link = self.page.locator(sel).first
                if link and link.count() > 0 and link.is_visible():
                    href = link.get_attribute("href")
                    if href and href.startswith("http") and "google." not in href:
                        return href
            except Exception:
                continue

        return None

    # ---------- misc ----------

    def _check_captcha(self):
        try:
            content = self.page.content()
        except Exception:
            return
        markers = [
            "unusual traffic from your computer network",
            "detected unusual traffic",
            "To continue, please verify",
            "Our systems have detected",
            "solve the CAPTCHA",
        ]
        if any(m.lower() in content.lower() for m in markers):
            time.sleep(30)
            raise RuntimeError("Encountered captcha/rate limit page.")

    def _throttle(self, min_delay: float = None, max_delay: float = None):
        if min_delay is None:
            min_delay = max(0.5, self.base_delay_s - 1)
        if max_delay is None:
            max_delay = self.base_delay_s + 1
        time.sleep(random.uniform(min_delay, max_delay))


__all__ = ["MapsScraper"]
