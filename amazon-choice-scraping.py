import time
import random
import logging
import re
from dataclasses import dataclass, asdict
from typing import List, Iterable, Optional, Tuple
import requests
from bs4 import BeautifulSoup, Tag
import pandas as pd
from urllib.parse import quote_plus

# Configure logging once
if not logging.getLogger().handlers:
  logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("amazon_choice")

USER_AGENTS = [
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115 Safari/537.36",
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16 Safari/605.1.15",
  "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/117.0",
]

AMAZON_BASE = "https://www.amazon.in"
BADGE_PREFIX_ASCII = "amazon's choice"
BADGE_PREFIX_CURLY = "amazon’s choice"  # curly apostrophe variant


@dataclass
class ChoiceProduct:
  keyword: str
  asin: str
  title: Optional[str]
  price: Optional[str]
  url: Optional[str]
  badge_for: Optional[str]


def _normalize_text(s: str) -> str:
  if not s:
    return ""
  # normalize whitespace and quotes, lowercased
  s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201C", '"').replace("\u201D", '"')
  s = re.sub(r"\s+", " ", s).strip().lower()
  return s


class AmazonChoiceScraper:
  def __init__(
    self,
    session: Optional[requests.Session] = None,
    min_delay: float = 20.0,
    max_delay: float = 40.0,
    max_retries: int = 6,
  ):
    self.session = session or requests.Session()
    self.min_delay = min_delay
    self.max_delay = max_delay
    self.max_retries = max_retries

  def build_search_url(self, keyword: str) -> str:
    return f"{AMAZON_BASE}/s?k={quote_plus(keyword)}"

  def _pick_headers(self) -> dict:
    return {
      "User-Agent": random.choice(USER_AGENTS),
      "Accept-Language": "en-US,en;q=0.9",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      "Referer": AMAZON_BASE + "/",
      "Cache-Control": "no-cache",
    }

  def _request(self, url: str) -> BeautifulSoup:
    time.sleep(random.uniform(1.0, 3.0))  # small jitter before request

    headers = self._pick_headers()
    last_exc: Optional[Exception] = None

    for attempt in range(1, self.max_retries + 1):
      try:
        resp = self.session.get(url, headers=headers, timeout=20)
        status = resp.status_code

        if status in (429, 503):
          backoff = min(90, (2 ** attempt) + random.uniform(1, 6))
          logger.warning(f"Got {status} for {url} (attempt {attempt}/{self.max_retries}), backing off {backoff:.1f}s")
          time.sleep(backoff)
          headers = self._pick_headers()  # rotate headers/UA
          continue

        resp.raise_for_status()
        return BeautifulSoup(resp.text, "lxml")

      except requests.RequestException as e:
        last_exc = e
        backoff = min(90, (2 ** attempt) + random.uniform(1, 6))
        logger.warning(f"Request failed ({e}), attempt {attempt}/{self.max_retries}, retrying in {backoff:.1f}s...")
        time.sleep(backoff)
        headers = self._pick_headers()

    raise last_exc if last_exc else RuntimeError("Unknown request failure")

  def _extract_badge_for(self, text: str) -> Optional[str]:
    """
    Extract "for <keyword>" from badge text.
    Handles straight and curly apostrophes, and optional trailing punctuation.
    """
    if not text:
      return None
    # Normalize quotes for consistency
    t = text.replace("\u2019", "'")
    m = re.search(r"amazon['’]s\s+choice(?:\s+for\s+(.+?))?(?:[ .\"'»»]*)?$", t, flags=re.I)
    if not m:
      return None
    tail = m.group(1)
    if tail:
      return tail.strip(" .\u2019\"'")
    return None

  def _has_choice_badge(self, item: Tag) -> Tuple[bool, Optional[str]]:
    """
    Detect Amazon's Choice badge within a result item.
    Checks common text containers and aria-labels (on item and descendants).
    """
    # 1) Text tags likely to contain the badge string
    candidates = item.select(
      "span.a-badge-text, div.a-badge, span.a-size-small, span[aria-label], i[aria-label]"
    )

    for tag in candidates:
      raw = (str(tag.get("aria-label")) or tag.get_text(" ", strip=True) or "").strip() if tag.get("aria-label") else ""
      if not raw:
        continue

      norm = _normalize_text(raw)
      if (BADGE_PREFIX_ASCII in norm) or (BADGE_PREFIX_CURLY in norm):
        return True, self._extract_badge_for(raw)

    # 2) aria-label on container
    aria = item.get("aria-label", "")
    if aria:
      norm_aria = _normalize_text(aria) if isinstance(aria, str) else ""
      if (BADGE_PREFIX_ASCII in norm_aria) or (BADGE_PREFIX_CURLY in norm_aria):
        return True, self._extract_badge_for(aria) if isinstance(aria, str) else None

    return False, None

  def parse_products(self, soup: BeautifulSoup, keyword: str) -> List[ChoiceProduct]:
    products: List[ChoiceProduct] = []

    # Prefer canonical search result containers
    containers = soup.select("div.s-result-item[data-asin][data-component-type='s-search-result']")
    if not containers:
      # Fallback in case DOM changes
      containers = soup.select("div[data-asin].s-result-item, div[data-asin]")

    for item in containers:
      asin = (str(item.attrs.get("data-asin")) or "").strip() if item.attrs.get("data-asin") else ""
      if not asin:
        continue

      has_badge, badge_for = self._has_choice_badge(item)
      if not has_badge:
        continue

      title_tag = item.select_one("h2 a span") or item.select_one("h2 span.a-size-medium")
      price_tag = item.select_one("span.a-price > span.a-offscreen") or item.select_one("span.a-price-whole")
      link_tag = item.select_one("h2 a") or item.select_one("a.a-link-normal")

      href = link_tag.get("href") if link_tag else None
      url = (AMAZON_BASE + href) if isinstance(href, str) and href.startswith("/") else href

      products.append(
        ChoiceProduct(
          keyword=keyword,
          asin=asin,
          title=title_tag.get_text(strip=True) if title_tag else None,
          price=price_tag.get_text(strip=True) if price_tag else None,
          url=url if isinstance(url, str) else None,
          badge_for=badge_for,
        )
      )

    return products

  def scrape_keyword(self, keyword: str) -> List[ChoiceProduct]:
    url = self.build_search_url(keyword)
    soup = self._request(url)
    time.sleep(random.uniform(8, 18))  # polite pause
    return self.parse_products(soup, keyword)

  def scrape(self, keywords: Iterable[str]) -> List[ChoiceProduct]:
    all_items: List[ChoiceProduct] = []
    for kw in keywords:
      logger.info(f"Scraping: {kw}")
      try:
        items = self.scrape_keyword(kw)
        logger.info(f"Found {len(items)} items for '{kw}'")
        all_items.extend(items)
      except Exception as e:
        logger.warning(f"Error for '{kw}': {e}")
      time.sleep(random.uniform(self.min_delay, self.max_delay))
    return all_items

  def to_csv(self, products: List[ChoiceProduct], path: str) -> str:
    df = pd.DataFrame([asdict(p) for p in products])
    df.to_csv(path, index=False)
    return path


def main():
  keywords = ["Sunflower Oil"]
  scraper = AmazonChoiceScraper(min_delay=20, max_delay=40, max_retries=6)
  products = scraper.scrape(keywords)
  out = scraper.to_csv(products, "amazons_choice.csv")
  logger.info(f"Saved: {out}")


if __name__ == "__main__":
  main()
