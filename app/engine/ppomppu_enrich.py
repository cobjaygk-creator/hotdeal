"""Background mall-url enrich for every community source.

Fetch detail HTML → parse buy URL → store. Runs outside the collect tick.
Ppomppu (and other blocked hosts) use PPOMPPU_PROXY_URL when set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter, defaultdict

from app.config import PPOMPPU_ENRICH_BATCH, PPOMPPU_PROXY_URL
from app.db import set_meta, utcnow_iso
from app.http_client import soft_block_reason
from app.engine.category import classify
from app.parse.links import prefers_mall
from app.parse.sanitize_html import prefers_body_html
from app.parse.title import parse_title
from app.pipeline import fetch_deal_card
from app.sources.detail import enrich_post

log = logging.getLogger(__name__)

_ENRICH_TIMEOUT_SEC = 90.0
# Quasarzone list sometimes attaches this ancient shared placeholder as data-preview.
_STALE_QZ_THUMB = "%dc9345db51f5b6aa0e363ed2cfbe9358%"
# Don't re-fetch a deal's detail page (a proxied request) more than once per
# this window during the background sweep — a deal that can't be enriched was
# re-tried every tick, which was a big chunk of the residential-proxy GB.
_ATTEMPT_COOLDOWN_SEC = 45 * 60
_last_attempt: dict[int, float] = {}

# Per background tick, how many recent deals to re-fetch solely to refresh the
# source comment count. Small: these are extra detail fetches (proxied for
# ppomppu) on top of the mall-url gap fills.
_COUNT_REFRESH_SLICE = 4

_IMG_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")


def _looks_like_image(raw: bytes | None) -> bool:
    if not raw or len(raw) < 512:
        return False
    if any(raw.startswith(m) for m in _IMG_MAGIC):
        return True
    return raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"


async def _first_live_thumb(client, candidates: list[str]) -> str | None:
    """First candidate URL that actually returns image bytes. Images are rarely
    IP-blocked, so this goes direct — no residential-proxy GB."""
    tried: set[str] = set()
    for url in candidates[:4]:
        if not url or url in tried:
            continue
        tried.add(url)
        try:
            r = await client.get(url, timeout=6.0, max_retries=1, curl_fallback=False)
        except Exception:  # noqa: BLE001
            continue
        if getattr(r, "status", 0) == 200 and _looks_like_image(
            getattr(r, "content", b"")
        ):
            return url
    return None


_OG_IMG_BAD = re.compile(
    r"(icon|logo|badge|avatar|placeholder|blank|1x1|spacer|/emo/|/skin/)",
    re.I,
)


async def _og_image_from_mall(client, url: str) -> str | None:
    """Quick og:image extract from a mall product page (direct, no proxy)."""
    try:
        r = await client.get(url, timeout=6.0, max_retries=1, curl_fallback=False)
    except Exception:  # noqa: BLE001
        return None
    text = getattr(r, "text", None) or ""
    if len(text) < 200:
        return None
    from selectolax.parser import HTMLParser as _HP
    tree = _HP(text)
    for sel in (
        'meta[property="og:image"]',
        "meta[property='og:image']",
        'meta[name="twitter:image"]',
    ):
        node = tree.css_first(sel)
        if node:
            src = (node.attributes.get("content") or "").strip()
            if src and src.startswith("http") and not _OG_IMG_BAD.search(src):
                return src
    return None


async def _recent_count_refresh_rows(
    conn, exclude: set[int], limit: int
) -> list[dict]:
    """Recent deals (last 24h) to re-fetch only for a fresh comment count."""
    if limit <= 0:
        return []
    cur = await conn.execute(
        """
        SELECT d.id AS deal_id,
               p.id AS post_id,
               p.url AS post_url,
               p.source AS source,
               d.mall_url AS mall_url,
               d.thumbnail_url AS thumbnail_url,
               p.body_html AS body_html,
               IFNULL(p.comments, 0) AS comments
        FROM deals d
        JOIN deal_posts dp ON dp.deal_id = d.id
        JOIN posts p ON p.id = dp.post_id
        WHERE p.url IS NOT NULL
          AND d.last_seen_at >= datetime('now', '-1 day')
          AND p.id = (
            SELECT p2.id
            FROM deal_posts dp2
            JOIN posts p2 ON p2.id = dp2.post_id
            WHERE dp2.deal_id = d.id AND p2.url IS NOT NULL
            ORDER BY CASE WHEN p2.source = 'ppomppu' THEN 1 ELSE 0 END, p2.id
            LIMIT 1
          )
        ORDER BY d.last_seen_at DESC
        LIMIT ?
        """,
        (max(1, limit) * 5,),
    )
    out: list[dict] = []
    for r in await cur.fetchall():
        row = dict(r)
        if int(row["deal_id"]) in exclude:
            continue
        out.append(row)
        if len(out) >= limit:
            break
    return out


def _cooldown_ok(deal_id: int) -> bool:
    now = time.time()
    if now - _last_attempt.get(deal_id, 0.0) < _ATTEMPT_COOLDOWN_SEC:
        return False
    _last_attempt[deal_id] = now
    if len(_last_attempt) > 5000:  # prune
        cutoff = now - _ATTEMPT_COOLDOWN_SEC
        for k in [k for k, v in _last_attempt.items() if v < cutoff]:
            _last_attempt.pop(k, None)
    return True


async def enrich_missing_ppomppu_malls(
    conn,
    client,
    *,
    limit: int | None = None,
    deal_ids: list[int] | None = None,
    backfill_days: int | None = None,
) -> dict:
    """Fill mall_url for recent deals (all sources) that still lack a buy link.

    backfill_days: sweep every deal seen within that window instead of only
    the newest 8 per source, so an old backlog can be drained."""
    batch = limit if limit is not None else PPOMPPU_ENRICH_BATCH
    batch = max(1, min(50, batch))
    extra_sql = ""
    params: list = []
    if deal_ids:
        wanted = [int(x) for x in deal_ids if x]
        if not wanted:
            return {
                "skipped": False,
                "proxy": bool(PPOMPPU_PROXY_URL),
                "attempted": 0,
                "filled": 0,
                "count_bumped": 0,
                "blocked": 0,
                "no_link": 0,
                "errors": 0,
                "by_source": {},
                "cards": [],
                "at": utcnow_iso(),
            }
        # Explicit ids: re-fetch even when mall_url is already set (title/body repair).
        extra_sql = f" AND d.id IN ({','.join('?' * len(wanted))})"
        params.extend(wanted)
        mall_filter = "1=1"
    else:
        mall_filter = f"""(
                d.mall_url IS NULL
                OR TRIM(d.mall_url) = ''
                OR (
                  lower(d.mall_url) LIKE '%www.coupang.com/%'
                  AND lower(d.mall_url) NOT LIKE '%lptag=%'
                  AND lower(d.mall_url) NOT LIKE '%/vp/products/%'
                )
                OR lower(d.mall_url) LIKE '%link.coupang.com/%'
                OR lower(d.mall_url) LIKE '%coupa.ng/%'
                OR lower(d.mall_url) LIKE '%ads-partners.coupang.com/widgets%'
                OR lower(d.mall_url) LIKE '%saedu.naver.com%'
                OR lower(d.mall_url) LIKE '%searchad.naver.com%'
                OR lower(d.mall_url) LIKE '%nid.naver.com%'
                OR lower(d.mall_url) LIKE '%api.fixer.io%'
                OR lower(d.mall_url) LIKE '%dajooda.com%'
                OR lower(d.mall_url) LIKE '%nhnace.com%'
                OR lower(d.mall_url) LIKE '%acecounter.com%'
                OR lower(d.mall_url) LIKE '%/today_deals%'
                OR lower(d.mall_url) LIKE '%oy.run/%'
                OR lower(d.mall_url) LIKE '%dbada.kr/%'
                OR lower(d.mall_url) LIKE '%makeshortlink%'
                OR lower(d.mall_url) LIKE '%/func.php%'
                OR lower(d.mall_url) LIKE '%.js?%'
                OR lower(d.mall_url) LIKE '%.js'
                OR lower(d.mall_url) LIKE '%/_next/static/%'
                OR lower(d.mall_url) LIKE 'http%://cf-static.%'
                OR lower(d.mall_url) LIKE 'http%://static.%'
                OR (
                  p.source = 'quasarzone'
                  AND d.thumbnail_url LIKE '{_STALE_QZ_THUMB}'
                )
                OR p.body_html IS NULL
                OR TRIM(p.body_html) = ''
                OR (
                  -- Link-only / chrome body left by a wrong .xe_content hit.
                  lower(p.body_html) LIKE '%<a %'
                  AND lower(p.body_html) NOT LIKE '%<img %'
                  AND length(p.body_html) < 400
                )
              )"""
        if backfill_days:
            extra_sql = " AND d.last_seen_at >= datetime('now', ?)"
            params.append(f"-{int(backfill_days)} days")
    # Backfill: over-fetch candidates so the in-memory cooldown filter below
    # skips past already-tried deals instead of re-selecting the same batch.
    params.append(min(1000, batch * 20) if backfill_days and not deal_ids else batch)
    cur = await conn.execute(
        f"""
        SELECT deal_id, post_id, post_url, source, mall_url, thumbnail_url, body_html, comments FROM (
          SELECT d.id AS deal_id,
                 p.id AS post_id,
                 p.url AS post_url,
                 p.source AS source,
                 d.mall_url AS mall_url,
                 d.thumbnail_url AS thumbnail_url,
                 p.body_html AS body_html,
                 IFNULL(p.comments, 0) AS comments,
                 ROW_NUMBER() OVER (
                   PARTITION BY p.source
                   ORDER BY d.last_seen_at DESC
                 ) AS rn
          FROM deals d
          JOIN deal_posts dp ON dp.deal_id = d.id
          JOIN posts p ON p.id = dp.post_id
          WHERE {mall_filter}
            AND p.url IS NOT NULL
            AND p.id = (
              SELECT p2.id
              FROM deal_posts dp2
              JOIN posts p2 ON p2.id = dp2.post_id
              WHERE dp2.deal_id = d.id
                AND p2.url IS NOT NULL
              ORDER BY CASE WHEN p2.source = 'ppomppu' THEN 1 ELSE 0 END, p2.id
              LIMIT 1
            )
            {extra_sql}
        )
        {"WHERE 1=1" if (deal_ids or backfill_days) else "WHERE rn <= 8"}
        ORDER BY {"deal_id DESC" if backfill_days and not deal_ids else "source, deal_id DESC"}
        LIMIT ?
        """,
        params,
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not deal_ids:  # background sweep: honour the per-deal cooldown
        picked: list[dict] = []
        for r in rows:  # _cooldown_ok stamps the attempt, so stop at batch
            if len(picked) >= batch:
                break
            if _cooldown_ok(int(r["deal_id"])):
                picked.append(r)
        rows = picked
    if not deal_ids and not backfill_days:
        # Spare-capacity pass: re-touch a few recent deals purely to refresh
        # their source comment count (it otherwise freezes once the post drops
        # off the list page and enrich stops re-fetching it).
        have = {int(r["deal_id"]) for r in rows}
        for extra in await _recent_count_refresh_rows(conn, have, _COUNT_REFRESH_SLICE):
            if _cooldown_ok(int(extra["deal_id"])):
                rows.append(extra)
    filled = 0
    blocked = 0
    no_link = 0
    errors = 0
    attempted = 0
    count_bumped = 0
    by_source: dict[str, dict] = defaultdict(
        lambda: {"filled": 0, "blocked": 0, "no_link": 0}
    )
    # Why each source was refused, so a blocked count in the summary can be
    # acted on without server logs.
    block_reasons: dict[str, Counter] = defaultdict(Counter)

    def _note_block(source: str, detail) -> None:
        reason = (getattr(detail, "block_reason", None) or "unknown")[:60]
        block_reasons[source][reason] += 1
    filled_ids: list[int] = []
    write_lock = asyncio.Lock()

    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[(row.get("source") or "").strip() or "ppomppu"].append(row)

    async def _run_source(source: str, items: list[dict]) -> None:
        nonlocal filled, blocked, no_link, errors, attempted, count_bumped
        consec_blocked = 0
        filled_here = 0
        for idx, row in enumerate(items):
            if consec_blocked >= 3 and filled_here == 0:
                break
            if source == "ppomppu" and idx > 0:
                await asyncio.sleep(3.0)
            attempted += 1
            try:
                detail = await asyncio.wait_for(
                    enrich_post(client, source, row["post_url"]),
                    timeout=_ENRICH_TIMEOUT_SEC,
                )
            except TimeoutError:
                log.warning("mall enrich timeout source=%s deal=%s url=%s", source, row["deal_id"], row.get("post_url", "")[:80])
                errors += 1
                continue
            except Exception:  # noqa: BLE001
                log.exception("mall enrich failed source=%s deal=%s", source, row["deal_id"])
                errors += 1
                continue

            mall_url = getattr(detail, "mall_url", None)
            title_txt = (getattr(detail, "title", None) or "").strip()
            # Never persist partial fields from a refused/security response,
            # even if a future fetch adapter accidentally supplies them.
            if getattr(detail, "blocked", False) or (title_txt and soft_block_reason(title_txt)):
                blocked += 1
                by_source[source]["blocked"] += 1
                _note_block(source, detail)
                consec_blocked += 1
                continue
            body_html = (getattr(detail, "body_html", None) or "").strip() or None
            mall_better = prefers_mall(mall_url, row.get("mall_url"))
            title_update = len(title_txt) >= 4
            body_update = prefers_body_html(body_html, row.get("body_html"))

            # Verify the thumbnail actually loads; fall back through body images.
            cand = list(getattr(detail, "thumbnail_candidates", None) or [])
            raw_thumb = getattr(detail, "thumbnail_url", None)
            if raw_thumb and raw_thumb not in cand:
                cand.insert(0, raw_thumb)
            stored_thumb = (row.get("thumbnail_url") or "").strip()
            # No images in the community post → try mall product page og:image.
            if not cand and not stored_thumb:
                mall_for_thumb = mall_url or row.get("mall_url")
                if mall_for_thumb:
                    try:
                        mall_og = await asyncio.wait_for(
                            _og_image_from_mall(client, mall_for_thumb), timeout=8.0
                        )
                        if mall_og:
                            cand = [mall_og]
                    except Exception:  # noqa: BLE001
                        pass
            thumb = None
            if cand and cand[:1] != [stored_thumb]:
                try:
                    thumb = await asyncio.wait_for(
                        _first_live_thumb(client, cand), timeout=14.0
                    )
                except Exception:  # noqa: BLE001 — thumb check must never fail enrich
                    thumb = None
            thumb_update = bool(thumb) and thumb != stored_thumb
            cc = getattr(detail, "comment_count", None)
            count_update = bool(cc and cc > int(row.get("comments") or 0))

            if not mall_url:
                if getattr(detail, "blocked", False):
                    blocked += 1
                    by_source[source]["blocked"] += 1
                    _note_block(source, detail)
                    consec_blocked += 1
                else:
                    no_link += 1
                    by_source[source]["no_link"] += 1
                    consec_blocked = 0
                if not (title_update or thumb_update or body_update or count_update):
                    continue
            elif not (
                mall_better or title_update or thumb_update or body_update or count_update
            ):
                continue
            else:
                consec_blocked = 0

            async with write_lock:
                if count_update:
                    await conn.execute(
                        "UPDATE posts SET comments = ? WHERE id = ? AND ? > IFNULL(comments, 0)",
                        (cc, row["post_id"], cc),
                    )
                    count_bumped += 1
                if mall_better and mall_url:
                    await conn.execute(
                        """
                        UPDATE deals
                        SET mall_url = ?,
                            thumbnail_url = COALESCE(?, thumbnail_url)
                        WHERE id = ?
                        """,
                        (mall_url, thumb, row["deal_id"]),
                    )
                elif thumb_update:
                    await conn.execute(
                        """
                        UPDATE deals
                        SET thumbnail_url = COALESCE(?, thumbnail_url)
                        WHERE id = ?
                        """,
                        (thumb, row["deal_id"]),
                    )
                if thumb_update:
                    await conn.execute(
                        """
                        UPDATE posts
                        SET thumbnail_url = COALESCE(?, thumbnail_url)
                        WHERE id = ?
                        """,
                        (thumb, row["post_id"]),
                    )
                if body_update:
                    await conn.execute(
                        "UPDATE posts SET body_html = ? WHERE id = ?",
                        (body_html, row["post_id"]),
                    )
                # Detail title wins when the list row was mismatched / truncated.
                if title_update:
                    await conn.execute(
                        "UPDATE posts SET title=? WHERE id=?",
                        (title_txt, row["post_id"]),
                    )
                    offer = parse_title(title_txt)
                    name = offer.product_name or title_txt
                    cat = classify(
                        name,
                        offer.seller,
                        mall_url=(mall_url or row.get("mall_url")),
                    )
                    if offer.product_key:
                        await conn.execute(
                            """
                            UPDATE deals
                            SET product_name=?,
                                product_key=?,
                                seller=COALESCE(?, seller),
                                price=COALESCE(?, price),
                                category=COALESCE(?, category)
                            WHERE id=?
                            """,
                            (
                                name,
                                offer.product_key,
                                offer.seller,
                                offer.price,
                                cat,
                                row["deal_id"],
                            ),
                        )
                    else:
                        await conn.execute(
                            """
                            UPDATE deals
                            SET product_name=?,
                                seller=COALESCE(?, seller),
                                category=COALESCE(?, category)
                            WHERE id=?
                            """,
                            (name, offer.seller, cat, row["deal_id"]),
                        )
                # Commit per deal: this connection is in deferred-transaction
                # mode, so an uncommitted write holds SQLite's write lock across
                # every later network fetch in the batch, and other writers
                # (login, collection) hit "database is locked".
                await conn.commit()
            if mall_better or title_update or thumb_update or body_update:
                filled += 1
                filled_here += 1
                by_source[source]["filled"] += 1
            if int(row["deal_id"]) not in filled_ids:
                filled_ids.append(int(row["deal_id"]))

    if grouped:
        await asyncio.gather(*(_run_source(src, items) for src, items in grouped.items()))

    await conn.commit()
    cards = []
    try:
        for deal_id in filled_ids:
            card = await fetch_deal_card(conn, deal_id)
            if card:
                cards.append(card)
    except Exception:
        log.debug("enrich card fetch skipped", exc_info=True)
    summary = {
        "skipped": False,
        "proxy": bool(PPOMPPU_PROXY_URL),
        "attempted": attempted,
        "filled": filled,
        "count_bumped": count_bumped,
        "blocked": blocked,
        "block_reasons": {k: dict(v) for k, v in block_reasons.items()},
        "no_link": no_link,
        "errors": errors,
        "by_source": dict(by_source),
        "cards": cards,
        "at": utcnow_iso(),
    }
    meta = {k: v for k, v in summary.items() if k != "cards"}
    await set_meta(conn, "last_ppomppu_mall_enrich", json.dumps(meta, ensure_ascii=False))
    await conn.commit()
    log.info(
        "mall enrich attempted=%s filled=%s count_bumped=%s blocked=%s no_link=%s errors=%s sources=%s",
        attempted,
        filled,
        count_bumped,
        blocked,
        no_link,
        errors,
        dict(by_source),
    )
    return summary
