from __future__ import annotations

import re

from selectolax.parser import HTMLParser

from app.family import RawSale
from app.http_client import PoliteClient

from app.family.parse import CAT_MAP

LIST_URL = "https://dealink.co.kr/familysale"
ID_RE = re.compile(r"/familysale/(\d+)")
DDAY_RE = re.compile(r"D-(\d+)|D-day", re.I)

# 앞쪽 페이지일수록 진행중·예정 세일. 뒤로 갈수록 종료분이라 3페이지면 충분.
PAGES = 3


class DealinkSource:
    name = "dealink"

    async def fetch_latest(self, client: PoliteClient) -> list[RawSale]:
        out: list[RawSale] = []
        seen: set[str] = set()
        for page in range(1, PAGES + 1):
            url = LIST_URL if page == 1 else f"{LIST_URL}?page={page}"
            try:
                result = await client.get(url)
            except Exception:
                break
            if result.not_modified:
                continue
            page_sales = parse_list(result.text)
            if not page_sales:
                break
            for sale in page_sales:
                if sale.source_post_id in seen:
                    continue
                seen.add(sale.source_post_id)
                out.append(sale)
        return out


def parse_list(html: str) -> list[RawSale]:
    tree = HTMLParser(html)
    sales: list[RawSale] = []
    seen: set[str] = set()

    # 새 Tailwind 기반 구조: <a href="/familysale/NNN" class="group ...">
    for card in tree.css('a[href*="/familysale/"]'):
        href = card.attributes.get("href") or ""
        m = ID_RE.search(href)
        if not m:
            continue
        post_id = m.group(1)
        if post_id in seen:
            continue

        # 제목: h3
        h3 = card.css_first("h3")
        title = " ".join((h3.text() or "").split()) if h3 else ""
        if not title:
            continue

        # 태그 span들 (상태, 카테고리, 브랜드 순서)
        spans = card.css("div span")
        status_txt = ""
        category_raw = None
        brand_txt = ""
        for span in spans:
            txt = " ".join((span.text() or "").split())
            if not txt:
                continue
            if any(kw in txt for kw in ("진행중", "예정", "종료", "D-")):
                status_txt = txt
            elif not category_raw:
                for name in list(CAT_MAP) + ["브랜드데이"]:
                    if name in txt:
                        category_raw = name
                        break
            elif not brand_txt and len(txt) < 30:
                brand_txt = txt

        # 할인율·날짜: 하단 div의 span들
        discount_hint = ""
        date_range = ""
        bottom_spans = card.css("div > div > span")
        for span in bottom_spans:
            txt = " ".join((span.text() or "").split())
            if "%" in txt and not discount_hint:
                discount_hint = txt
            elif re.search(r"\d{4}", txt) and not date_range:
                date_range = txt

        # 썸네일
        img_el = card.css_first("img[src]")
        thumb = (img_el.attributes.get("src") or "").strip() if img_el else None
        if thumb and thumb.startswith("/"):
            thumb = "https://dealink.co.kr" + thumb
        if thumb and not thumb.startswith("http"):
            thumb = None

        labels = [x for x in [status_txt, brand_txt] if x]
        seen.add(post_id)
        sales.append(
            RawSale(
                source_name="dealink",
                source_post_id=post_id,
                title=title,
                source_url=f"https://dealink.co.kr/familysale/{post_id}",
                category_raw=category_raw,
                date_range=date_range or None,
                discount_hint=discount_hint or None,
                labels=labels,
                thumbnail_url=thumb,
            )
        )
    return sales
