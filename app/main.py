from __future__ import annotations

import asyncio
import html
import httpx
import json
import logging
import math
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.coupang.pipeline import collect_coupang
from app.coupang.query import list_coupang_deals
from app.admin_settings import load_runtime_settings
from app.collection_guard import fetch_sources
from app.admin_settings import SETTING_KEYS, encrypt
from app.config import (
    BROWSER_IDLE_CHECK_SECONDS,
    BROWSER_IDLE_CLOSE_SECONDS,
    CHROME_IMPERSONATE_ENABLED,
    COLLECT_FAST_SECONDS,
    COLLECT_PROXY_SECONDS,
    COLLECT_SLOW_MINUTES,
    MALL_BACKFILL_DAYS,
    MALL_ENRICH_INTERVAL_SECONDS,
    ENABLE_COLLECT,
    ADMIN_USERNAME,
    ADSENSE_ENABLED,
    ADSENSE_SIDEBAR_ENABLED,
    ADSENSE_MOBILE_SLOT_ID,
    ADSENSE_MAX_PER_PAGE,
    ADSENSE_START_AT,
    ADSENSE_END_AT,
    ADSENSE_ESTIMATED_CPC,
    COUPANG_ESTIMATED_EPC,
    ADSENSE_MOBILE_ENABLED,
    ADSENSE_PUBLISHER_ID,
    ADSENSE_SIDEBAR_SLOT_ID,
    COUPANG_ENABLED,
    EMAIL_DIGEST_ENABLED,
    EMAIL_DIGEST_HOUR,
    FAMILY_SALE_INTERVAL_MINUTES,
    GA_MEASUREMENT_ID,
    LLM_CLASSIFY_ENABLED,
    LLM_CLASSIFY_INTERVAL_SECONDS,
    VAPID_PUBLIC_KEY,
    WEBPUSH_ENABLED,
    PPOMPPU_INTERVAL_SECONDS,
    QUASARZONE_INTERVAL_MINUTES,
    PPOMPPU_PROXY_URL,
    SITE_URL,
    WATCHDOG_CHECK_SECONDS,
    WATCHDOG_ENABLED,
    WATCHDOG_STALE_MINUTES,
    INGEST_SECRET,
)
from app.db import connect, get_meta, upsert_family_sale, utcnow_iso
from app.engine import auth as user_auth
from app.engine import comments as deal_comments
from app.engine.alerts import add_sub, channels_ready, default_target, delete_sub, dispatch_family_d1_alerts, dispatch_family_d0_alerts, list_subs
from app.engine.category import CATEGORIES as DEAL_CATEGORIES
from app.engine.dedupe import collapse_duplicate_deals
from app.engine import points
from app.engine.ppomppu_enrich import enrich_missing_ppomppu_malls
from app.family.parse import parse_discount
from app.family.pipeline import collect_family_sales
from app.family.query import CATEGORIES, DISC_OPTIONS, SORT_OPTIONS, get_sale, list_sales, month_grid, parse_cats, parse_year_month
from app.events import EventHub
from app.http_client import PoliteClient
from app.pipeline import collect_and_process
from app.parse.mall import mall_key_from_url, mall_key_from_label, mall_label_from_url
from app.parse.sanitize_html import is_thin_body_html
from app.parse.title import clean_deal_title
from app.sources.registry import (
    COLLECT_FAST_SOURCES,
    COLLECT_PROXY_SOURCES,
    COLLECT_QUASARZONE_SOURCES,
    COLLECT_SLOW_SOURCES,
    SOURCE_LABELS,
    get_sources,
)
from app.util.timeparse import format_clock, format_kst, format_relative

log = logging.getLogger("hotdeal")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["kst"] = format_kst
TEMPLATES.env.filters["reltime"] = format_relative
TEMPLATES.env.filters["clock"] = format_clock
TEMPLATES.env.filters["mall_label"] = mall_label_from_url
TEMPLATES.env.filters["mall_key"] = mall_key_from_url
TEMPLATES.env.filters["mall_key_from_label"] = mall_key_from_label
TEMPLATES.env.filters["clean_title"] = clean_deal_title


_PROXIED_HOSTS = frozenset({"cdn2.ppomppu.co.kr"})


def _proxied_thumb(url: str | None) -> str | None:
    if not url:
        return None
    try:
        host = httpx.URL(url).host
    except Exception:
        return url
    if host in _PROXIED_HOSTS:
        import urllib.parse
        return "/img-proxy?url=" + urllib.parse.quote(url, safe="")
    return url


TEMPLATES.env.filters["proxied_thumb"] = _proxied_thumb
TEMPLATES.env.globals["site_url"] = SITE_URL
TEMPLATES.env.globals["ga_measurement_id"] = GA_MEASUREMENT_ID
TEMPLATES.env.globals["adsense_publisher_id"] = ADSENSE_PUBLISHER_ID
TEMPLATES.env.globals["adsense_sidebar_slot_id"] = ADSENSE_SIDEBAR_SLOT_ID
TEMPLATES.env.globals["adsense_mobile_slot_id"] = ADSENSE_MOBILE_SLOT_ID
TEMPLATES.env.globals["adsense_enabled"] = ADSENSE_ENABLED
TEMPLATES.env.globals["adsense_mobile_enabled"] = ADSENSE_MOBILE_ENABLED
TEMPLATES.env.globals["adsense_max_per_page"] = ADSENSE_MAX_PER_PAGE
TEMPLATES.env.globals["adsense_sidebar_enabled"] = ADSENSE_SIDEBAR_ENABLED
TEMPLATES.env.globals["adsense_mobile_enabled"] = ADSENSE_MOBILE_ENABLED
TEMPLATES.env.globals["adsense_max_per_page"] = ADSENSE_MAX_PER_PAGE
TEMPLATES.env.globals["coupang_enabled"] = COUPANG_ENABLED
TEMPLATES.env.globals["webpush_enabled"] = WEBPUSH_ENABLED
TEMPLATES.env.globals["webpush_public_key"] = VAPID_PUBLIC_KEY
TEMPLATES.env.globals["email_digest_enabled"] = EMAIL_DIGEST_ENABLED
# Cache-busting query param for /static/*.css|js. base.html actually reads
# `asset_v` (`{% set v = asset_v | default('', true) %}`) — the global must
# be named to match, or the template's local `v` always falls back to ''.
def adsense_active_now():
    now = datetime.now().astimezone()
    try:
        start = datetime.fromisoformat(getattr(__import__("app.config", fromlist=["ADSENSE_START_AT"]), "ADSENSE_START_AT", "")) if getattr(__import__("app.config", fromlist=["ADSENSE_START_AT"]), "ADSENSE_START_AT", "") else None
        end = datetime.fromisoformat(getattr(__import__("app.config", fromlist=["ADSENSE_END_AT"]), "ADSENSE_END_AT", "")) if getattr(__import__("app.config", fromlist=["ADSENSE_END_AT"]), "ADSENSE_END_AT", "") else None
        return (not start or now >= start) and (not end or now <= end)
    except ValueError:
        return False

TEMPLATES.env.globals["asset_v"] = str(int(time.time()))  # noqa
TEMPLATES.env.globals["adsense_active_now"] = adsense_active_now
TEMPLATES.env.globals["website_jsonld"] = {
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "Organization", "name": "핫딜모음", "url": SITE_URL},
        {
            "@type": "WebSite",
            "name": "핫딜모음",
            "url": SITE_URL,
            "potentialAction": {
                "@type": "SearchAction",
                "target": SITE_URL + "/search?q={search_term_string}",
                "query-input": "required name=search_term_string",
            },
        },
    ],
}
_orig_template_response = TEMPLATES.TemplateResponse


def _template_response(name, context, *args, **kwargs):
    ctx = dict(context)
    req = ctx.get("request")
    if req is not None:
        user = getattr(req.state, "user", None)
        ctx.setdefault("user", user)
        ctx.setdefault("is_admin", user_auth.is_admin_user(user))
        ctx.setdefault("oauth_ready", user_auth.providers_ready())
    return _orig_template_response(name, ctx, *args, **kwargs)


TEMPLATES.TemplateResponse = _template_response
STATIC_DIR = Path(__file__).parent / "static"
PAGE_SIZE = 40

state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Request handlers read (and do small writes) through this one long-lived
    # connection. It must be autocommit: a handler write that raised between
    # execute() and commit() would otherwise leave it pinned to a stale WAL
    # snapshot, so freshly collected deals stop showing up until a restart.
    state["db"] = await connect(autocommit=True)
    try:
        loaded_settings = await load_runtime_settings(state["db"])
        import app.config as runtime_config
        TEMPLATES.env.globals["adsense_publisher_id"] = getattr(runtime_config, "ADSENSE_PUBLISHER_ID", "")
        TEMPLATES.env.globals["adsense_sidebar_slot_id"] = getattr(runtime_config, "ADSENSE_SIDEBAR_SLOT_ID", "")
        TEMPLATES.env.globals["adsense_mobile_slot_id"] = getattr(runtime_config, "ADSENSE_MOBILE_SLOT_ID", "")
        TEMPLATES.env.globals["adsense_enabled"] = getattr(runtime_config, "ADSENSE_ENABLED", True)
        TEMPLATES.env.globals["adsense_sidebar_enabled"] = getattr(runtime_config, "ADSENSE_SIDEBAR_ENABLED", True)
        TEMPLATES.env.globals["adsense_mobile_enabled"] = getattr(runtime_config, "ADSENSE_MOBILE_ENABLED", True)
        TEMPLATES.env.globals["adsense_max_per_page"] = getattr(runtime_config, "ADSENSE_MAX_PER_PAGE", 3)
        TEMPLATES.env.globals["adsense_mobile_enabled"] = getattr(runtime_config, "ADSENSE_MOBILE_ENABLED", True)
        TEMPLATES.env.globals["adsense_max_per_page"] = getattr(runtime_config, "ADSENSE_MAX_PER_PAGE", 3)
        TEMPLATES.env.globals["coupang_enabled"] = bool(getattr(runtime_config, "COUPANG_PARTNERS_ACCESS_KEY", "") and getattr(runtime_config, "COUPANG_PARTNERS_SECRET_KEY", ""))
        log.info("loaded %d encrypted admin settings", loaded_settings)
    except Exception:
        log.warning("encrypted admin settings unavailable", exc_info=True)
    state["http"] = PoliteClient()
    state["hub"] = EventHub()
    state["collect_lock"] = asyncio.Lock()
    state["ppomppu_enrich_lock"] = asyncio.Lock()
    state["last_collect_ts"] = time.monotonic()
    scheduler = None
    if ENABLE_COLLECT:
        scheduler = AsyncIOScheduler()
        if WATCHDOG_ENABLED:
            scheduler.add_job(
                _scheduled_watchdog,
                "interval",
                seconds=max(30, WATCHDOG_CHECK_SECONDS),
                id="watchdog",
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now() + timedelta(minutes=WATCHDOG_STALE_MINUTES),
            )
        scheduler.add_job(
            _scheduled_collect,
            "interval",
            seconds=PPOMPPU_INTERVAL_SECONDS,
            id="collect_ppomppu",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=20),
        )
        scheduler.add_job(
            _scheduled_collect_fast,
            "interval",
            seconds=COLLECT_FAST_SECONDS,
            id="collect_fast",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=25),
        )
        scheduler.add_job(
            _scheduled_collect_proxy,
            "interval",
            seconds=COLLECT_PROXY_SECONDS,
            id="collect_proxy",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=35),
        )
        scheduler.add_job(
            _scheduled_collect_quasarzone,
            "interval",
            minutes=max(1, QUASARZONE_INTERVAL_MINUTES),
            id="collect_quasarzone",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=45),
        )
        scheduler.add_job(
            _scheduled_collect_slow,
            "interval",
            minutes=COLLECT_SLOW_MINUTES,
            id="collect_slow",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=55),
        )
        scheduler.add_job(
            _scheduled_family,
            "interval",
            minutes=FAMILY_SALE_INTERVAL_MINUTES,
            id="collect_family",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=25),
        )
        scheduler.add_job(
            _scheduled_family_d1_notif,
            "interval",
            hours=1,
            id="family_d1_notif",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=60),
        )
        scheduler.add_job(
            _scheduled_family_d0_notif,
            "cron",
            hour=0,  # UTC 00:00 = KST 09:00
            minute=0,
            id="family_d0_notif",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _scheduled_ppomppu_mall_enrich,
            "interval",
            seconds=MALL_ENRICH_INTERVAL_SECONDS,
            id="enrich_ppomppu_malls",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=20),
        )
        scheduler.add_job(
            _scheduled_reap_browsers,
            "interval",
            seconds=BROWSER_IDLE_CHECK_SECONDS,
            id="reap_idle_browsers",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=BROWSER_IDLE_CHECK_SECONDS),
        )
        if EMAIL_DIGEST_ENABLED:
            scheduler.add_job(
                _scheduled_email_digest,
                "interval",
                minutes=30,
                id="email_digest",
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now() + timedelta(minutes=2),
            )
        if LLM_CLASSIFY_ENABLED:
            scheduler.add_job(
                _scheduled_llm_classify,
                "interval",
                seconds=LLM_CLASSIFY_INTERVAL_SECONDS,
                id="llm_classify",
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now() + timedelta(seconds=40),
            )
            log.info("llm classify worker enabled (model reclassifies weak categories)")
        log.info(
            "mall enrich worker enabled (proxy=%s)",
            "on" if PPOMPPU_PROXY_URL else "off",
        )
        scheduler.start()
        log.info("scheduled collect enabled")
    else:
        log.info("scheduled collect disabled (set ENABLE_COLLECT=1 to crawl from this machine)")
    state["scheduler"] = scheduler
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        await state["http"].aclose()
        try:
            from app.sources import fm_browser

            await fm_browser.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            from app.sources import qz_browser

            await qz_browser.shutdown()
        except Exception:  # noqa: BLE001
            pass
        await state["db"].close()


app = FastAPI(title="자동 핫딜 탐지기", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# _PROXIED_HOSTS is defined near TEMPLATES above; reuse it here.


@app.get("/img-proxy")
async def img_proxy(url: str = Query(...)):
    parsed = httpx.URL(url)
    if parsed.host not in _PROXIED_HOSTS:
        raise HTTPException(400, "not a proxied host")
    try:
        async with httpx.AsyncClient(verify=False, timeout=10, follow_redirects=True) as c:
            r = await c.get(url, headers={"Referer": f"https://{parsed.host}/"})
        content_type = r.headers.get("content-type", "image/jpeg")
        return Response(content=r.content, media_type=content_type,
                        headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        raise HTTPException(502, "upstream fetch failed")


@app.middleware("http")
async def attach_user(request: Request, call_next):
    request.state.user = None
    if not request.url.path.startswith("/static") and state.get("db") is not None:
        try:
            request.state.user = await user_auth.user_from_request(request, state["db"])
        except Exception:
            log.exception("auth load failed")
    return await call_next(request)


async def _scheduled_email_digest() -> None:
    from datetime import datetime as _dt

    from app.engine.email_digest import run_digest
    from app.util.timeparse import KST

    if _dt.now(KST).hour != EMAIL_DIGEST_HOUR:
        return
    try:
        async with _own_db() as conn:
            summary = await run_digest(conn)
            await conn.commit()  # run_digest writes last_email_digest_* via set_meta
        log.info("email digest %s", summary)
    except Exception:
        log.exception("email digest failed")


async def _scheduled_watchdog() -> None:
    """Report stale collection without taking a healthy web server offline.

    Source/collector deadlines release stalled tasks. A stale completion time
    alone does not distinguish an upstream outage from a broken web server.
    """
    last = state.get("last_collect_ts")
    if last is None:
        return
    stale_for = time.monotonic() - last
    limit = WATCHDOG_STALE_MINUTES * 60
    if stale_for > limit:
        log.warning(
            "watchdog: no collect tick in %.0fs (limit %ds) — collection degraded; web server remains running",
            stale_for,
            limit,
        )


async def _scheduled_collect() -> None:
    await _run_collect_serialized(["ppomppu"])


async def _scheduled_collect_fast() -> None:
    await _run_collect_serialized(COLLECT_FAST_SOURCES)


async def _scheduled_collect_proxy() -> None:
    await _run_collect_serialized(COLLECT_PROXY_SOURCES)


async def _scheduled_collect_quasarzone() -> None:
    await _run_collect_serialized(COLLECT_QUASARZONE_SOURCES)


async def _scheduled_collect_slow() -> None:
    await _run_collect_serialized(COLLECT_SLOW_SOURCES)


async def _scheduled_family() -> None:
    try:
        async with _own_db() as conn:
            summary = await collect_family_sales(conn, state["http"])
            log.info("family collect done new=%d updated=%d sources=%s",
                     summary.get("new", 0), summary.get("updated", 0),
                     {k: v.get("count") for k, v in summary.get("sources", {}).items()})
    except Exception:
        log.exception("family collect failed")


async def _scheduled_family_d1_notif() -> None:
    try:
        async with _own_db() as conn:
            sent = await dispatch_family_d1_alerts(conn, state["http"])
            if sent:
                log.info("family d1 alerts sent=%d", sent)
    except Exception:
        log.exception("family d1 notif failed")


async def _scheduled_family_d0_notif() -> None:
    try:
        async with _own_db() as conn:
            sent = await dispatch_family_d0_alerts(conn, state["http"])
            if sent:
                log.info("family d0 alerts sent=%d", sent)
    except Exception:
        log.exception("family d0 notif failed")



async def _scheduled_reap_browsers() -> None:
    """Close headless Chromium instances that have gone idle.

    Each browser module keeps its Chromium alive between fetches so only the
    first request after a launch pays the Cloudflare gate cost. Nothing closed
    them, so they stayed resident for the whole deployment and their memory
    alone was a third of the Railway bill. The next fetch relaunches.
    """
    from app.sources import arca_browser, fm_browser, qz_browser

    for name, mod in (("fmkorea", fm_browser), ("quasarzone", qz_browser), ("arca", arca_browser)):
        try:
            if await mod.close_if_idle(BROWSER_IDLE_CLOSE_SECONDS):
                log.info("closed idle %s browser", name)
        except Exception:  # noqa: BLE001
            log.exception("reaping the %s browser failed", name)

async def _scheduled_ppomppu_mall_enrich() -> None:
    # Enrich writes SQLite in WAL mode. We prefer not to run simultaneously
    # with active collection, but if the slot is busy we skip this tick and
    # the scheduler retries in MALL_ENRICH_INTERVAL_SECONDS.
    lock = state.get("collect_lock")
    if lock is None:
        return
    if lock.locked():
        log.debug("enrich: collection slot busy, deferring to next tick")
        return
    # Acquire quickly — just verified it is free; 5 s covers the edge case
    # where another coroutine sneaks in between the check and acquire.
    try:
        async with asyncio.timeout(5.0):
            await lock.acquire()
    except TimeoutError:
        log.debug("enrich: slot taken right after check, deferring")
        return
    # Enrich work runs without an outer timeout — enrich_post already has its
    # own per-deal asyncio.wait_for(18 s), so the total is bounded by batch size.
    try:
        priority = list(_priority_enrich_ids)
        _priority_enrich_ids.clear()
        if priority:
            await _run_mall_enrich(deal_ids=priority, limit=max(6, len(priority)))
        await _run_mall_enrich(backfill_days=MALL_BACKFILL_DAYS or None)
    finally:
        lock.release()


async def _scheduled_llm_classify() -> None:
    from app.engine.llm_classify import reclassify_pending

    try:
        async with _own_db() as conn:
            await reclassify_pending(conn)
    except Exception:
        log.exception("llm classify tick failed")


_priority_enrich_ids: set[int] = set()


async def _kick_mall_enrich(deal_ids: list[int]) -> None:
    if not deal_ids:
        return
    lock = state.get("ppomppu_enrich_lock")
    if lock is None:
        return
    if lock.locked():
        # Enrich is already running — park these IDs so the next scheduler
        # tick picks them up first (before the regular sweep).
        _priority_enrich_ids.update(deal_ids)
        return
    try:
        await _run_mall_enrich(deal_ids=deal_ids, limit=max(6, len(deal_ids)))
    except Exception:
        log.exception("immediate mall enrich failed")


async def _log_click_and_check_affiliate(
    deal_id: int, mall_url: str, platform: str, needs_affiliate_check: bool
) -> None:
    """Background counterpart to /out/{deal_id}: everything that writes to
    the DB, done after the user is already on their way to the mall so a
    busy collection-job write transaction never makes a click feel slow."""
    db = _db()
    try:
        if needs_affiliate_check:
            from app.parse.links import is_coupang_partner_gate
            from app.coupang.api import create_deeplinks, is_coupang_product_url

            affiliate_url = None
            if COUPANG_ENABLED and is_coupang_product_url(mall_url) and not is_coupang_partner_gate(mall_url):
                try:
                    converted = await create_deeplinks([mall_url])
                    affiliate_url = converted.get(mall_url)
                except Exception:
                    log.exception("coupang deeplink conversion failed for deal %s", deal_id)
            await db.execute(
                "UPDATE deals SET affiliate_url=?, affiliate_checked_at=? WHERE id=?",
                (affiliate_url, utcnow_iso(), deal_id),
            )
        await db.execute(
            "INSERT INTO affiliate_clicks(platform, product_id, created_at) VALUES (?, ?, ?)",
            (platform, str(deal_id), utcnow_iso()),
        )
        await db.commit()
    except Exception:
        log.exception("background click logging failed for deal %s", deal_id)


async def _run_mall_enrich(
    *,
    deal_ids: list[int] | None = None,
    limit: int | None = None,
    backfill_days: int | None = None,
) -> dict:
    lock = state.get("ppomppu_enrich_lock")
    if lock is None:
        return {}
    async with lock:
        conn = await connect()
        try:
            out = await enrich_missing_ppomppu_malls(
                conn, state["http"], deal_ids=deal_ids, limit=limit, backfill_days=backfill_days
            )
        except (Exception, asyncio.CancelledError):
            log.exception("ppomppu mall enrich failed")
            return {}
        finally:
            await conn.close()
        cards = []
        for raw in out.get("cards") or []:
            try:
                card = _clean_deal(dict(raw))
            except Exception:
                card = dict(raw)
            card["list_ready"] = True
            cards.append(card)
        out["cards"] = cards
        if cards:
            try:
                stats = await _stats()
            except Exception:
                stats = None
            state["hub"].publish(
                {
                    "type": "tick",
                    "stats": stats,
                    "sources": {},
                    "new_posts": 0,
                    "items": cards,
                }
            )
        return out


async def _run_collect(names: list[str] | None, *, sources=None) -> dict:
    # Own SQLite connection so fast/proxy/slow ticks can overlap under WAL
    # without sharing state["db"] with request handlers.
    from app.pipeline import fetch_deal_card

    conn = await connect()
    try:
        try:
            summary = await collect_and_process(
                conn, get_sources(names) if sources is None else sources, state["http"]
            )
        except Exception:
            log.exception("scheduled collect failed")
            return {"errors": ["collect failed"], "new_deals": [], "sources": {}}
        state["last_collect_ts"] = time.monotonic()

        new_deals = summary.get("new_deals") or []
        missing = [
            int(d["id"])
            for d in new_deals
            if d.get("id") and not (d.get("mall_url") or "").strip()
        ]
        # Fill shop links before the live list updates, so cards and 구매하기
        # appear together instead of a delayed buy button.
        if missing:
            lock = state.get("ppomppu_enrich_lock")
            if lock is not None:
                async with lock:
                    try:
                        await enrich_missing_ppomppu_malls(
                            conn,
                            state["http"],
                            deal_ids=missing,
                            limit=len(missing),
                        )
                    except Exception:
                        log.exception("pre-publish mall enrich failed")

        ready: list[dict] = []
        for d in new_deals:
            did = d.get("id")
            if not did:
                continue
            try:
                card = await fetch_deal_card(conn, int(did))
            except Exception:
                card = None
            item = _clean_deal(dict(card)) if card else dict(d)
            item["list_ready"] = True
            ready.append(item)
        summary["new_deals"] = ready

        stats = await _stats()
        state["hub"].publish(
            {
                "type": "tick",
                "stats": stats,
                "sources": summary.get("sources") or {},
                "new_posts": summary.get("new_posts") or 0,
                "items": ready,
            }
        )
        return summary
    finally:
        await conn.close()


async def _run_collect_serialized(names: list[str] | None) -> dict:
    """Fetch remotely without blocking other tiers; serialize DB processing."""
    sources = await fetch_sources(
        get_sources(names), state["http"], state.setdefault("source_failures", {})
    )
    try:
        async with _collection_slot():
            return await _run_collect(names, sources=sources)
    except TimeoutError:
        log.error("collection deadline exceeded sources=%s", names)
        return {"errors": ["collection deadline exceeded"], "new_deals": [], "sources": {}}


COLLECTION_SLOT_TIMEOUT_SECONDS = 180.0


@asynccontextmanager
async def _collection_slot():
    """Bound both writer-lock waiting and work, including network enrichment.

    The deadline wraps the lock so cancellation unwinds DB context managers
    and releases the lock before another writer enters.
    """
    async with asyncio.timeout(COLLECTION_SLOT_TIMEOUT_SECONDS):
        async with state["collect_lock"]:
            yield


def _db():
    return state["db"]


@asynccontextmanager
async def _own_db():
    """A private transactional connection for background collectors/digests.

    Kept off the shared autocommit request connection so a long collector tick
    cannot serialize behind (or stall) web reads, and so multi-statement
    upserts keep their atomicity.
    """
    conn = await connect()
    try:
        yield conn
    finally:
        await conn.close()


async def _home_ctx(
    request: Request,
    grade: str | None = None,
    seller: str | None = None,
    source: str | None = None,
    cat: str | None = None,
) -> dict:
    stats = await _stats()
    category = cat if cat in DEAL_CATEGORIES else ""
    try:
        deals = await _list_deals(
            grade=grade, seller=seller, source=None, category=category or None, limit=PAGE_SIZE
        )
    except Exception:
        log.exception("index list failed")
        deals = []
    try:
        sellers = await _distinct("seller")
        sources = await _distinct_sources()
        category_counts, deals_total = await _category_counts()
    except Exception:
        log.exception("index filters failed")
        sellers, sources = [], []
        category_counts, deals_total = {}, 0
    ordered_sources = [s.name for s in get_sources() if s.name in set(sources)]
    for name in sources:
        if name not in ordered_sources:
            ordered_sources.append(name)
    try:
        from app.engine.ranking import rank_deals

        popular_deals = await rank_deals(_db(), limit=21)
    except Exception:
        log.exception("index popular rail failed")
        popular_deals = []
    return {
        "request": request,
        "stats": stats,
        "deals": deals,
        "popular_deals": popular_deals,
        "grade": grade or "",
        "seller": seller or "",
        "source": source or "",
        "category": category,
        "categories": DEAL_CATEGORIES,
        "category_counts": category_counts,
        "deals_total": deals_total,
        "sellers": sellers,
        "sources": ordered_sources,
        "source_labels": SOURCE_LABELS,
        "page_size": PAGE_SIZE,
        "has_more": len(deals) >= PAGE_SIZE,
        "nav": "hotdeal",
    }


@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    grade: str | None = None,
    seller: str | None = None,
    source: str | None = None,
    cat: str | None = None,
):
    ctx = await _home_ctx(request, grade=grade, seller=seller, source=source, cat=cat)
    try:
        return TEMPLATES.TemplateResponse("index.html", ctx)
    except Exception:
        log.exception("index template failed")
        items = []
        for d in ctx["deals"]:
            name = html.escape(str(d.get("product_name") or "(제목 없음)"))
            items.append(f"<li>{name}</li>")
        nav_links = "<a href='/family'>패밀리세일</a>"
        return HTMLResponse(
            "<!doctype html><html lang='ko'><meta charset='utf-8'><title>핫딜모음</title>"
            f"<body><p>{nav_links}</p><h1>핫딜</h1><ul>"
            + "".join(items)
            + "</ul></body></html>"
        )


@app.get("/family", response_class=HTMLResponse)
async def family_index(
    request: Request,
    cat: list[str] | None = Query(None),
    code: str | None = None,
    sort: str | None = None,
    disc: int | None = None,
    view: str | None = None,
    year: int | None = None,
    month: int | None = None,
    wish: str | None = None,
    status: str | None = None,
):
    cats = parse_cats(cat or [])
    entry_only = code == "1"
    sort = sort if sort in SORT_OPTIONS else "dday"
    min_disc = disc if disc in DISC_OPTIONS else None
    cal_view = view == "calendar"
    wish_only = wish == "1"
    status_filter = status if status in ("closing_soon", "upcoming", "ended") else None

    # 찜 필터용 wish_ids 로드 (로그인 사용자만)
    wish_ids: set[int] = set()
    current_user = getattr(request.state, "user", None)
    if current_user:
        wish_ids = set(await user_auth.list_family_wish_ids(_db(), user_id=current_user["id"]))

    include_ended = status_filter == "ended"
    sales = await list_sales(
        _db(),
        categories=cats,
        entry_only=entry_only,
        include_ended=include_ended,
        sort=sort,
        min_disc=min_disc,
    )

    status_order = {"진행중": 0, "예정": 1, "확인필요": 2}
    stale_before = (datetime.utcnow() - timedelta(days=21)).strftime("%Y-%m-%d")

    def _visible(s: dict) -> bool:
        st = s["status"]
        if include_ended:
            return True
        if st in ("진행중", "예정"):
            return True
        if st == "확인필요":
            return (s.get("collected_at") or "")[:10] >= stale_before
        return False

    live = [s for s in sales if _visible(s)]

    if status_filter == "closing_soon":
        live = [s for s in live if s["status"] == "진행중" and s.get("dday") is not None and s["dday"] <= 1]
    elif status_filter == "upcoming":
        live = [s for s in live if s["status"] == "예정"]
    elif status_filter == "ended":
        live = [s for s in live if s["status"] not in ("진행중", "예정", "확인필요")]

    if wish_only and wish_ids:
        live = [s for s in live if s["id"] in wish_ids]

    # 정렬
    if sort == "dday":
        live.sort(key=lambda s: (
            status_order.get(s["status"], 9),
            s["dday"] if s.get("dday") is not None else 9999,
        ))
    elif sort == "discount":
        live.sort(key=lambda s: (
            status_order.get(s["status"], 9),
            -(s.get("discount_max") or 0),
        ))
    else:  # new
        live.sort(key=lambda s: (
            status_order.get(s["status"], 9),
            -(s.get("id") or 0),
        ))

    urgent = [s for s in live if s["status"] == "진행중" and s.get("dday") is not None and s["dday"] <= 7]
    urgent.sort(key=lambda s: s["dday"])

    last = await get_meta(_db(), "last_family_collect_at")
    all_sales = await list_sales(_db(), include_ended=False)
    stats = {
        "live": sum(1 for s in all_sales if s["status"] == "진행중"),
        "upcoming": sum(1 for s in all_sales if s["status"] == "예정"),
        "closing_soon": sum(1 for s in all_sales if s["status"] == "진행중" and s.get("dday") is not None and s["dday"] <= 1),
        "codes": sum(1 for s in all_sales if s.get("has_entry_code")),
        "last": last,
    }

    cal_year, cal_month = parse_year_month(year, month)
    cal = month_grid(cal_year, cal_month, live) if cal_view else None

    # prev/next month for calendar nav
    import calendar as _cal
    prev_month = (cal_month - 2) % 12 + 1
    prev_year = cal_year - 1 if cal_month == 1 else cal_year
    next_month = cal_month % 12 + 1
    next_year = cal_year + 1 if cal_month == 12 else cal_year

    return TEMPLATES.TemplateResponse(
        "family.html",
        {
            "request": request,
            "nav": "family",
            "sales": live,
            "urgent": urgent,
            "cats": cats,
            "all_cats": CATEGORIES,
            "entry_only": entry_only,
            "sort": sort,
            "disc": min_disc,
            "disc_options": DISC_OPTIONS,
            "cal_view": cal_view,
            "cal": cal,
            "cal_year": cal_year,
            "cal_month": cal_month,
            "prev_year": prev_year,
            "prev_month": prev_month,
            "next_year": next_year,
            "next_month": next_month,
            "stats": stats,
            "wish_only": wish_only,
            "wish_ids": list(wish_ids),
            "status_filter": status_filter,
        },
    )


@app.get("/family/admin", response_class=HTMLResponse)
async def family_admin(request: Request):
    return TEMPLATES.TemplateResponse(
        "family_admin.html",
        {
            "request": request,
            "nav": "admin",
            "authed": _is_admin(request),
            "all_cats": CATEGORIES,
            "error": None,
        },
    )


@app.post("/family/admin")
async def family_admin_post(
    request: Request,
    action: str = Form(...),
    brand_names: str | None = Form(None),
    title: str | None = Form(None),
    sale_type: str | None = Form(None),
    start_date: str | None = Form(None),
    end_date: str | None = Form(None),
    location: str | None = Form(None),
    entry_code: str | None = Form(None),
    category: str | None = Form(None),
    discount_label: str | None = Form(None),
    source_url: str | None = Form(None),
):
    if not _is_admin(request):
        return RedirectResponse("/login", status_code=303)
    brands = [b.strip() for b in (brand_names or "").split(",") if b.strip()]
    label, mx = parse_discount(title or "", discount_label)
    sale = {
        "source_name": "manual",
        "source_post_id": f"m-{utcnow_iso().replace(' ', '').replace(':', '')}",
        "title": title or " ".join(brands),
        "brand_names": brands,
        "sale_type": sale_type or "온라인",
        "sale_kind": None,
        "start_date": start_date,
        "end_date": end_date,
        "location": location or None,
        "has_entry_code": bool(entry_code),
        "entry_code": entry_code or None,
        "categories": [category] if category else ["기타"],
        "discount_label": discount_label or label,
        "discount_max": mx,
        "source_url": source_url,
    }
    await upsert_family_sale(_db(), sale)
    await _db().commit()
    from app.family.pipeline import merge_family_groups

    await merge_family_groups(_db())
    await _db().commit()
    return RedirectResponse("/family", status_code=303)


@app.get("/alerts", response_class=HTMLResponse)
async def alerts_page(request: Request):
    subs = await list_subs(_db()) if _is_admin(request) else []
    user = getattr(request.state, "user", None)
    user_keywords = await user_auth.list_keywords(_db(), user["id"]) if user else []
    # 알림 통계: 최근 30일 발송 카운트
    notif_stats: dict = {}
    if user:
        cur = await _db().execute(
            """SELECT COUNT(*) AS cnt, MAX(s.sent_at) AS last_at
               FROM alert_sent s JOIN alert_subs sub ON sub.id=s.sub_id
               WHERE sub.user_id=?""",
            (int(user["id"]),),
        )
        row = await cur.fetchone()
        notif_stats = {"total": row["cnt"] or 0, "last_at": row["last_at"]}
    from app.engine.category import CATEGORIES as DEAL_CATEGORIES
    # 사용자 키워드 중 카테고리와 일치하는 것 추출
    user_kw_names = {k["keyword"] for k in user_keywords}
    return TEMPLATES.TemplateResponse(
        "alerts.html",
        {
            "request": request,
            "nav": "alerts",
            "authed": _is_admin(request),
            "subs": [_public_sub(s) for s in subs],
            "ready": channels_ready(),
            "user_keywords": user_keywords,
            "notif_stats": notif_stats,
            "deal_categories": DEAL_CATEGORIES,
            "user_kw_names": user_kw_names,
            "error": request.query_params.get("error"),
        },
    )


def _public_sub(sub: dict) -> dict:
    target = sub.get("target") or ""
    if sub.get("channel") == "discord":
        masked = "웹훅 등록됨"
    elif len(target) > 8:
        masked = target[:2] + "…" + target[-4:]
    else:
        masked = "등록됨"
    return {**sub, "target_label": masked}


@app.post("/alerts")
async def alerts_post(
    request: Request,
    action: str = Form(...),
    keyword: str | None = Form(None),
    min_grade: str | None = Form(None),
    exclude_keywords: str | None = Form(None),
    enabled: str | None = Form(None),
    channel: str | None = Form(None),
    target: str | None = Form(None),
    sub_id: int | None = Form(None),
    keyword_id: int | None = Form(None),
    digest: str | None = Form(None),
):
    user = getattr(request.state, "user", None)
    if action == "user_digest" and user:
        await user_auth.set_digest(_db(), user["id"], digest == "on")
        return RedirectResponse("/alerts", status_code=303)
    if action == "user_notify" and user:
        try:
            await user_auth.set_notify(_db(), user["id"], channel or "", target or "")
            user = await user_auth.get_user(_db(), user["id"])
            await user_auth.sync_user_alert_subs(_db(), user or {})
            await _db().commit()
        except Exception:
            log.exception("user notify failed")
            return RedirectResponse("/alerts?error=notify", status_code=303)
    if action == "user_keyword" and user:
        try:
            await user_auth.add_keyword(_db(), user["id"], keyword or "", min_grade or "핫딜", exclude_keywords or "", enabled == "on")
            user = await user_auth.get_user(_db(), user["id"])
            await user_auth.sync_user_alert_subs(_db(), user or {})
            await _db().commit()
        except Exception:
            log.exception("user keyword failed")
            return RedirectResponse("/alerts?error=keyword", status_code=303)
        return RedirectResponse("/alerts", status_code=303)
    if action == "user_keyword_toggle" and user and keyword_id:
        cur = await _db().execute("SELECT enabled FROM user_keywords WHERE id=? AND user_id=?", (keyword_id, user["id"]))
        row = await cur.fetchone()
        if row:
            await user_auth.set_keyword_enabled(_db(), user["id"], keyword_id, not bool(row["enabled"]))
            user = await user_auth.get_user(_db(), user["id"])
            await user_auth.sync_user_alert_subs(_db(), user or {})
            await _db().commit()
        return RedirectResponse("/alerts", status_code=303)
    if action == "user_keyword_delete_by_name" and user and keyword_id:
        await user_auth.delete_keyword(_db(), user["id"], keyword_id)
        user = await user_auth.get_user(_db(), user["id"])
        await user_auth.sync_user_alert_subs(_db(), user or {})
        await _db().commit()
        return RedirectResponse("/alerts", status_code=303)
    if action == "user_keyword_delete" and user and keyword_id:
        await user_auth.delete_keyword(_db(), user["id"], keyword_id)
        user = await user_auth.get_user(_db(), user["id"])
        await user_auth.sync_user_alert_subs(_db(), user or {})
        await _db().commit()
        return RedirectResponse("/alerts", status_code=303)
    if action == "user_quiet" and user:
        body = await request.form()
        q_start = body.get("quiet_start", "")
        q_end = body.get("quiet_end", "")
        try:
            qs = int(q_start) if q_start != "" else None
            qe = int(q_end) if q_end != "" else None
            if qs is not None and qe is not None:
                await _db().execute(
                    "UPDATE users SET quiet_start=?, quiet_end=? WHERE id=?",
                    (qs, qe, int(user["id"])),
                )
            else:
                await _db().execute(
                    "UPDATE users SET quiet_start=NULL, quiet_end=NULL WHERE id=?",
                    (int(user["id"]),),
                )
            await _db().commit()
        except Exception:
            log.exception("user_quiet failed")
        return RedirectResponse("/alerts", status_code=303)
    if not _is_admin(request):
        return RedirectResponse("/alerts", status_code=303)
    if action == "delete" and sub_id:
        await delete_sub(_db(), sub_id)
        await _db().commit()
        return RedirectResponse("/alerts", status_code=303)
    if action == "create":
        ch = (channel or "").strip().lower()
        dest = (target or "").strip() or default_target(ch)
        try:
            await add_sub(_db(), keyword=keyword or "", min_grade=min_grade or "핫딜", channel=ch, target=dest)
            await _db().commit()
        except Exception:
            subs = await list_subs(_db())
            return TEMPLATES.TemplateResponse(
                "alerts.html",
                {
                    "request": request,
                    "nav": "alerts",
                    "authed": True,
                    "subs": [_public_sub(s) for s in subs],
                    "ready": channels_ready(),
                    "error": "키워드와 채널을 확인하고, Railway에 토큰/웹훅이 있는지 보세요.",
                },
                status_code=400,
            )
    return RedirectResponse("/alerts", status_code=303)


@app.get("/family/{sale_id}", response_class=HTMLResponse)
async def family_detail(request: Request, sale_id: int):
    sale = await get_sale(_db(), sale_id)
    if not sale:
        raise HTTPException(404, "sale not found")
    return TEMPLATES.TemplateResponse(
        "family_detail.html",
        {"request": request, "nav": "family", "sale": sale},
    )


def _require_collect() -> None:
    if not ENABLE_COLLECT:
        raise HTTPException(403, "collect disabled on this instance")


def _require_admin(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user_auth.is_admin_user(user):
        raise HTTPException(403, "admin only")
    return user


async def _ranking_deals(hours: int = 12, limit: int = 50) -> list[dict]:
    from app.engine.ranking import rank_deals

    db = _db()
    rows = await rank_deals(db, hours=hours, limit=limit)
    deals = [_clean_deal(r) for r in rows]
    await _attach_sources(db, deals)
    await _attach_user_comments(deals)
    return deals


@app.get("/ranking", response_class=HTMLResponse)
async def ranking_index(request: Request):
    deals = await _ranking_deals()
    return TEMPLATES.TemplateResponse(
        "ranking.html",
        {"request": request, "nav": "ranking", "deals": deals, "source_labels": SOURCE_LABELS},
    )


@app.get("/coupang", response_class=HTMLResponse)
async def coupang_index(request: Request, category: str | None = None):
    if not COUPANG_ENABLED:
        raise HTTPException(404, "쿠팡특가 메뉴가 비활성화되어 있습니다")
    deals = await list_coupang_deals(_db(), category_id=category)
    last = await get_meta(_db(), "last_coupang_collect_at")
    return TEMPLATES.TemplateResponse(
        "coupang.html",
        {
            "request": request,
            "nav": "coupang",
            "deals": deals,
            "last": last,
            "category": category,
        },
    )


async def _log_coupang_click(product_id: str) -> None:
    try:
        await _db().execute(
            "INSERT INTO affiliate_clicks(platform, product_id, created_at) VALUES (?, ?, ?)",
            ("coupang", product_id, utcnow_iso()),
        )
        await _db().commit()
    except Exception:
        log.exception("background click logging failed for coupang product %s", product_id)


@app.get("/out/coupang/{product_id}")
async def coupang_out(product_id: str):
    cur = await _db().execute("SELECT buy_url FROM coupang_deals WHERE product_id=? AND active=1", (product_id,))
    row = await cur.fetchone()
    if not row or not row["buy_url"]: raise HTTPException(404, "상품을 찾을 수 없습니다")
    asyncio.create_task(_log_coupang_click(product_id))
    return RedirectResponse(row["buy_url"], status_code=302)


@app.get("/out/{deal_id}")
async def deal_out(deal_id: int):
    """Single outbound layer for every community-sourced deal's '구매하기'
    button. Redirects to the mall URL immediately; a raw coupang.com link is
    converted to a Coupang Partners deep link in the background on first
    click (cached on deals.affiliate_url, used from the next click on),
    then logs the click the same way /out/coupang does."""
    db = _db()
    cur = await db.execute(
        "SELECT mall_url, affiliate_url, affiliate_checked_at, deal_url FROM deals WHERE id=?", (deal_id,)
    )
    row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "구매 링크를 찾을 수 없습니다")
    if not row["mall_url"]:
        fallback = row["deal_url"] if row["deal_url"] else None
        if not fallback:
            raise HTTPException(404, "구매 링크를 찾을 수 없습니다")
        return RedirectResponse(fallback, status_code=302)
    mall_url = row["mall_url"]
    target = row["affiliate_url"] or mall_url
    needs_affiliate_check = not row["affiliate_checked_at"]
    platform = mall_key_from_url(mall_url) or "unknown"
    # Every write here (click log, affiliate-checked flag) can sit behind
    # whatever write transaction the collection scheduler currently holds on
    # the shared SQLite file, which is what made clicks occasionally stall
    # for several seconds regardless of which mall they pointed to. None of
    # it needs to happen before the user leaves, so do it all in the
    # background and redirect immediately.
    asyncio.create_task(_log_click_and_check_affiliate(deal_id, mall_url, platform, needs_affiliate_check))
    return RedirectResponse(target, status_code=302)


@app.get("/coupang/{product_id}", response_class=HTMLResponse)
async def coupang_detail(request: Request, product_id: str):
    if not COUPANG_ENABLED:
        raise HTTPException(404, "쿠팡특가 메뉴가 비활성화되어 있습니다")
    cur = await _db().execute("SELECT * FROM coupang_deals WHERE product_id=? AND active=1", (product_id,))
    deal = await cur.fetchone()
    if not deal:
        raise HTTPException(404, "상품을 찾을 수 없습니다")
    return TEMPLATES.TemplateResponse("coupang_detail.html", {"request": request, "nav": "coupang", "deal": dict(deal)})


@app.post("/api/coupang/collect")
async def api_coupang_collect(request: Request):
    _require_admin(request)
    if not COUPANG_ENABLED:
        raise HTTPException(404, "쿠팡 파트너스 키가 설정되지 않았습니다")
    async with _collection_slot():
        async with _own_db() as conn:
            summary = await collect_coupang(conn)
    return JSONResponse(summary)


@app.post("/api/admin/llm-classify")
async def api_admin_llm_classify(
    request: Request, limit: int = 100, reset: str | None = None, scope: str = "weak"
):
    _require_admin(request)
    if not LLM_CLASSIFY_ENABLED:
        raise HTTPException(400, "LLM_CLASSIFY_ENABLED가 꺼져 있습니다 (ANTHROPIC_API_KEY 필요)")
    from app.engine.llm_classify import reclassify_pending

    reset = reset if reset in ("기타", "all") else None
    scope = "all" if scope == "all" else "weak"
    async with _own_db() as conn:
        return JSONResponse(
            await reclassify_pending(conn, limit=max(1, min(1000, limit)), reset=reset, scope=scope)
        )


@app.post("/api/admin/reclassify")
async def api_admin_reclassify(request: Request):
    """Re-run the keyword classifier over every deal (also runs on each boot)."""
    _require_admin(request)
    from app.db import _backfill_categories

    q = "SELECT COUNT(*) FROM deals WHERE IFNULL(category, '') IN ('', '기타')"
    async with _own_db() as conn:
        before = int((await (await conn.execute(q)).fetchone())[0])
        await _backfill_categories(conn)
        await conn.commit()
        after = int((await (await conn.execute(q)).fetchone())[0])
    return JSONResponse({"etc_before": before, "etc_after": after, "moved": before - after})


@app.post("/api/admin/digest/send")
async def api_admin_digest_send(request: Request):
    _require_admin(request)
    if not EMAIL_DIGEST_ENABLED:
        raise HTTPException(404, "SMTP가 설정되지 않았습니다")
    from app.engine.email_digest import run_digest

    async with _own_db() as conn:
        result = await run_digest(conn, force=True)
        await conn.commit()  # persist last_email_digest_* markers
        return JSONResponse(result)


@app.post("/api/family/collect")
async def api_family_collect(request: Request):
    _require_collect()
    _require_admin(request)
    async with _collection_slot():
        async with _own_db() as conn:
            summary = await collect_family_sales(conn, state["http"])
    return JSONResponse(summary)


def _is_admin(request: Request) -> bool:
    return user_auth.is_admin_user(getattr(request.state, "user", None))


def _require_role(request: Request, allowed: set[str]) -> dict:
    user = getattr(request.state, "user", None)
    if not user_auth.is_admin_user(user):
        raise HTTPException(403, "admin role required")
    role = (user or {}).get("admin_role") or "admin"
    if role != "admin" and role not in allowed:
        raise HTTPException(403, "insufficient admin role")
    return user


def _require_user(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "login required")
    return user


def _login_redirect(user_id: int, dest: str = "/") -> RedirectResponse:
    resp = RedirectResponse(dest, status_code=303)
    resp.set_cookie(
        user_auth.SESSION_COOKIE,
        user_auth.sign_user_id(user_id),
        httponly=True,
        samesite="lax",
        secure=user_auth.cookie_secure(),
        max_age=user_auth.SESSION_MAX_AGE,
        path="/",
    )
    resp.delete_cookie(user_auth.OAUTH_COOKIE, path="/")
    return resp


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str | None = None):
    if getattr(request.state, "user", None):
        return RedirectResponse("/", status_code=303)
    messages = {
        "provider": "이 로그인 방법은 아직 설정되지 않았습니다.",
        "oauth": "로그인에 실패했습니다. 잠시 후 다시 시도하세요.",
        "state": "로그인 요청이 만료되었습니다. 다시 눌러 주세요.",
        "denied": "로그인이 취소되었습니다.",
        "credentials": "아이디 또는 비밀번호가 올바르지 않습니다.",
    }
    return TEMPLATES.TemplateResponse(
        "login.html",
        {"request": request, "nav": "hotdeal", "error": messages.get(error or "", "")},
    )


@app.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    if getattr(request.state, "user", None):
        return RedirectResponse("/", status_code=303)
    user = await user_auth.authenticate_local(_db(), username, password)
    if not user:
        return RedirectResponse("/login?error=credentials", status_code=303)
    dest = "/" if user_auth.is_admin_user(user) else "/alerts"
    return _login_redirect(int(user["id"]), dest)


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page(request: Request):
    return TEMPLATES.TemplateResponse("privacy.html", {"request": request, "nav": "hotdeal"})


@app.get("/terms", response_class=HTMLResponse)
async def terms_page(request: Request):
    return TEMPLATES.TemplateResponse("terms.html", {"request": request, "nav": "hotdeal"})


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(user_auth.SESSION_COOKIE, path="/")
    return resp


@app.get("/auth/{provider}")
async def auth_start(provider: str):
    if provider not in user_auth.PROVIDERS or not user_auth.providers_ready().get(provider):
        return RedirectResponse("/login?error=provider", status_code=303)
    cookie, nonce = user_auth.new_oauth_state(provider)
    resp = RedirectResponse(user_auth.authorize_url(provider, nonce), status_code=302)
    resp.set_cookie(
        user_auth.OAUTH_COOKIE,
        cookie,
        httponly=True,
        samesite="lax",
        secure=user_auth.cookie_secure(),
        max_age=600,
        path="/",
    )
    return resp


@app.get("/auth/{provider}/callback")
async def auth_callback(
    provider: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    if error:
        return RedirectResponse("/login?error=denied", status_code=303)
    if provider not in user_auth.PROVIDERS or not code:
        return RedirectResponse("/login?error=oauth", status_code=303)
    if not user_auth.oauth_cookie_ok(request.cookies.get(user_auth.OAUTH_COOKIE), provider, state):
        return RedirectResponse("/login?error=state", status_code=303)
    try:
        profile = await user_auth.exchange_code(provider, code)
        user = await user_auth.upsert_oauth_user(_db(), provider=provider, profile=profile)
    except Exception:
        log.exception("oauth callback failed provider=%s", provider)
        return RedirectResponse("/login?error=oauth", status_code=303)
    dest = "/onboarding/nickname" if not user.get("nickname") else "/alerts"
    return _login_redirect(int(user["id"]), dest)


@app.get("/onboarding/nickname", response_class=HTMLResponse)
async def onboarding_nickname(request: Request, error: str | None = None):
    user = getattr(request.state, "user", None)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if user.get("nickname"):
        return RedirectResponse("/alerts", status_code=303)
    return TEMPLATES.TemplateResponse(
        "onboarding_nickname.html",
        {"request": request, "nav": "hotdeal", "error": user_auth.NICKNAME_ERRORS.get(error or "", "")},
    )


@app.post("/onboarding/nickname")
async def onboarding_nickname_post(request: Request, nickname: str = Form("")):
    user = _require_user(request)
    err = await user_auth.set_nickname(_db(), int(user["id"]), nickname, enforce_cooldown=False)
    if err:
        return RedirectResponse(f"/onboarding/nickname?error={err}", status_code=303)
    return RedirectResponse("/alerts", status_code=303)


class BookmarkIn(BaseModel):
    ids: list[int] = Field(default_factory=list)


class CommentIn(BaseModel):
    nickname: str = ""
    pin: str = ""
    body: str = ""
    parent_id: int | None = None


class CommentDeleteIn(BaseModel):
    pin: str = ""


class ReactionIn(BaseModel):
    kind: str = ""


class ReportIn(BaseModel):
    reason: str = ""
    detail: str = ""


CLIENT_COOKIE = "hd_cid"
CLIENT_COOKIE_AGE = 60 * 60 * 24 * 365


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "")


def _client_key(request: Request) -> str:
    existing = (request.cookies.get(CLIENT_COOKIE) or "").strip()
    if existing and len(existing) >= 8:
        return existing
    return secrets.token_urlsafe(16)


def _set_client_cookie(resp, key: str) -> None:
    resp.set_cookie(
        CLIENT_COOKIE,
        key,
        max_age=CLIENT_COOKIE_AGE,
        httponly=False,
        samesite="lax",
        secure=user_auth.cookie_secure(),
        path="/",
    )


@app.get("/api/me")
async def api_me(request: Request):
    return {"user": user_auth.public_user(getattr(request.state, "user", None))}


@app.get("/api/me/bookmarks")
async def api_me_bookmarks(request: Request):
    user = _require_user(request)
    ids = await user_auth.list_bookmark_ids(_db(), user["id"])
    return {"ids": ids}


@app.put("/api/me/bookmarks")
async def api_me_bookmarks_put(request: Request, payload: BookmarkIn):
    user = _require_user(request)
    ids = await user_auth.replace_bookmarks(_db(), user["id"], payload.ids)
    return {"ids": ids}


# ── 패밀리세일 찜 API ──────────────────────────────────────────────────────────

@app.get("/api/me/family-wishes")
async def api_family_wishes_list(request: Request):
    user = _require_user(request)
    ids = await user_auth.list_family_wish_ids(_db(), user_id=user["id"])
    return {"ids": ids}


@app.post("/api/me/family-wishes/{sale_id}")
async def api_family_wish_add(request: Request, sale_id: int):
    user = _require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    await user_auth.add_family_wish(
        _db(),
        sale_id,
        user_id=user["id"],
        notif_d1=bool(body.get("notif_d1", True)),
        notif_d0=bool(body.get("notif_d0", False)),
    )
    return {"ok": True}


@app.delete("/api/me/family-wishes/{sale_id}")
async def api_family_wish_remove(request: Request, sale_id: int):
    user = _require_user(request)
    await user_auth.remove_family_wish(_db(), sale_id, user_id=user["id"])
    return {"ok": True}


@app.patch("/api/me/family-wishes/{sale_id}")
async def api_family_wish_patch(request: Request, sale_id: int):
    """찜 유지한 채로 알림 설정(notif_d1/notif_d0)만 변경."""
    user = _require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    await user_auth.add_family_wish(
        _db(),
        sale_id,
        user_id=user["id"],
        notif_d1=bool(body.get("notif_d1", True)),
        notif_d0=bool(body.get("notif_d0", False)),
    )
    return {"ok": True}


@app.post("/api/me/keywords/quick")
async def api_quick_keyword(request: Request):
    """딜 카드 🔔 1-탭 키워드 등록."""
    user = _require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    keyword = " ".join((body.get("keyword") or "").split())
    if not keyword:
        raise HTTPException(400, "keyword required")
    try:
        await user_auth.add_keyword(_db(), user["id"], keyword, "핫딜")
        user_obj = await user_auth.get_user(_db(), user["id"])
        await user_auth.sync_user_alert_subs(_db(), user_obj or {})
        await _db().commit()
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "keyword": keyword}


@app.post("/api/me/family-wishes/merge")
async def api_family_wishes_merge(request: Request):
    """로그인 직후 localStorage 찜 목록을 DB로 병합."""
    user = _require_user(request)
    try:
        body = await request.json()
        sale_ids = [int(x) for x in (body.get("ids") or [])]
    except Exception:
        sale_ids = []
    await user_auth.merge_family_wishes(_db(), user["id"], sale_ids)
    ids = await user_auth.list_family_wish_ids(_db(), user_id=user["id"])
    return {"ids": ids}


@app.get("/mypage", response_class=HTMLResponse)
async def mypage(request: Request, nickname_error: str | None = None):
    user = getattr(request.state, "user", None)
    if not user:
        return RedirectResponse("/alerts", status_code=303)
    db = _db()
    bookmark_ids = await user_auth.list_bookmark_ids(db, user["id"])
    cards = await _list_deals(ids=bookmark_ids, limit=user_auth.MAX_BOOKMARKS)
    order = {deal_id: i for i, deal_id in enumerate(bookmark_ids)}
    cards.sort(key=lambda d: order.get(d["id"], 1_000_000))
    await _attach_user_comments(cards)
    providers = await user_auth.list_user_providers(db, int(user["id"]))
    family_wishes = await user_auth.list_family_wishes_detail(db, user["id"])
    return TEMPLATES.TemplateResponse(
        "mypage.html",
        {
            "request": request,
            "nav": "mypage",
            "bookmarks": cards,
            "family_wishes": family_wishes,
            "user_keywords": await user_auth.list_keywords(db, user["id"]),
            "comments": await deal_comments.list_user_comments(db, user["id"]),
            "providers": providers,
            "source_labels": SOURCE_LABELS,
            "nickname_error": user_auth.NICKNAME_ERRORS.get(nickname_error or "", ""),
            "point_balance": await points.balance(db, int(user["id"])),
        },
    )


@app.post("/mypage")
async def mypage_post(request: Request, action: str = Form(...), nickname: str = Form("")):
    user = _require_user(request)
    if action == "delete_account":
        await user_auth.delete_account(_db(), int(user["id"]))
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(user_auth.SESSION_COOKIE, path="/")
        return resp
    if action == "set_nickname":
        err = await user_auth.set_nickname(_db(), int(user["id"]), nickname)
        if err:
            return RedirectResponse(f"/mypage?nickname_error={err}", status_code=303)
        return RedirectResponse("/mypage", status_code=303)
    return RedirectResponse("/mypage", status_code=303)


@app.get("/points", response_class=HTMLResponse)
async def points_page(request: Request):
    user = _require_user(request)
    db = _db()
    return TEMPLATES.TemplateResponse(
        "points.html",
        {
            "request": request,
            "nav": "points",
            "balance": await points.balance(db, int(user["id"])),
            "history": await points.history(db, int(user["id"])),
        },
    )


@app.post("/api/points/checkin")
async def api_points_checkin(request: Request):
    user = _require_user(request)
    result = await points.checkin(_db(), int(user["id"]))
    return JSONResponse(result)


@app.get("/sw.js")
async def service_worker():
    return FileResponse(
        str(Path(__file__).parent / "static" / "sw.js"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.post("/api/push/subscribe")
async def api_push_subscribe(request: Request):
    user = _require_user(request)
    if not WEBPUSH_ENABLED:
        raise HTTPException(404, "web push not configured")
    body = await request.json()
    endpoint = (body or {}).get("endpoint")
    keys = (body or {}).get("keys") or {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not (endpoint and p256dh and auth):
        raise HTTPException(400, "bad subscription")
    await _db().execute(
        """
        INSERT INTO push_subscriptions(user_id, endpoint, p256dh, auth, created_at)
        VALUES(?,?,?,?,?)
        ON CONFLICT(endpoint) DO UPDATE SET
            user_id=excluded.user_id, p256dh=excluded.p256dh, auth=excluded.auth
        """,
        (int(user["id"]), endpoint, p256dh, auth, utcnow_iso()),
    )
    await _db().commit()
    return {"ok": True}


@app.post("/api/push/unsubscribe")
async def api_push_unsubscribe(request: Request):
    user = _require_user(request)
    body = await request.json()
    endpoint = (body or {}).get("endpoint")
    if endpoint:
        await _db().execute(
            "DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?",
            (endpoint, int(user["id"])),
        )
        await _db().commit()
    return {"ok": True}


@app.get("/api/me/notifications")
async def api_me_notifications(request: Request):
    user = _require_user(request)
    db = _db()
    cur = await db.execute(
        """
        SELECT s.deal_id, s.sent_at, s.read_at, sub.keyword,
               d.product_name, d.price
        FROM alert_sent s
        JOIN alert_subs sub ON sub.id = s.sub_id
        JOIN deals d ON d.id = s.deal_id
        WHERE sub.user_id = ?
        ORDER BY s.sent_at DESC
        LIMIT 30
        """,
        (int(user["id"]),),
    )
    items = [dict(r) for r in await cur.fetchall()]
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM alert_sent s
        JOIN alert_subs sub ON sub.id = s.sub_id
        WHERE sub.user_id = ? AND s.read_at IS NULL
        """,
        (int(user["id"]),),
    )
    unread = int((await cur.fetchone())["c"])
    return {"items": items, "unread": unread}


@app.post("/api/me/notifications/read")
async def api_me_notifications_read(request: Request):
    user = _require_user(request)
    await _db().execute(
        """
        UPDATE alert_sent SET read_at = ?
        WHERE read_at IS NULL AND sub_id IN (
            SELECT id FROM alert_subs WHERE user_id = ?
        )
        """,
        (utcnow_iso(), int(user["id"])),
    )
    await _db().commit()
    return {"ok": True}


@app.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        return RedirectResponse("/alerts", status_code=303)
    return await _do_notifications_page(request, user)


async def _do_notifications_page(request: Request, user: dict):
    db = _db()
    uid = int(user["id"])

    # 딜 알림 (실제 발송 기록)
    cur = await db.execute(
        """
        SELECT s.deal_id, s.sent_at, s.read_at, sub.keyword,
               d.product_name, d.price, d.grade, d.discount_rate
        FROM alert_sent s
        JOIN alert_subs sub ON sub.id = s.sub_id
        JOIN deals d ON d.id = s.deal_id
        WHERE sub.user_id = ?
        ORDER BY s.sent_at DESC
        LIMIT 50
        """,
        (uid,),
    )
    deal_rows = [dict(r) for r in await cur.fetchall()]

    # 패밀리세일 실제 발송 기록 (d1_u{uid} / d0_u{uid} 키)
    d1_key = f"d1_u{uid}"
    d0_key = f"d0_u{uid}"
    cur = await db.execute(
        """
        SELECT ns.sale_id, ns.notif_type, ns.sent_at,
               fs.title, fs.start_date, fs.end_date, fs.brand_names,
               fs.deal_url, fs.source_url, fs.discount_max, fs.discount_label
        FROM family_notif_sent ns
        JOIN family_sales fs ON fs.id = ns.sale_id
        WHERE ns.notif_type IN (?, ?)
        ORDER BY ns.sent_at DESC
        LIMIT 30
        """,
        (d1_key, d0_key),
    )
    family_rows = [dict(r) for r in await cur.fetchall()]

    # 패밀리세일 구독 목록 (알림 설정 중인 것 — 필터 사이드바용)
    cur = await db.execute(
        """
        SELECT fs.id, fs.title, fs.start_date, fs.end_date,
               fw.notif_d1, fw.notif_d0
        FROM family_sale_wishes fw
        JOIN family_sales fs ON fs.id = fw.sale_id
        WHERE fw.user_id = ? AND (fw.notif_d1 = 1 OR fw.notif_d0 = 1)
        ORDER BY fs.start_date ASC
        """,
        (uid,),
    )
    family_subs = [dict(r) for r in await cur.fetchall()]

    # 통합 알림 목록 구성
    import json as _json
    notifications = []
    for n in deal_rows:
        notifications.append({
            "type": "deal",
            "sent_at": n["sent_at"],
            "read_at": n["read_at"],
            "title": n["product_name"],
            "subtitle": f"키워드 \"{n['keyword']}\" 매칭 · {'{:,}'.format(int(n['price'] or 0))}원" if n.get("price") else f"키워드 \"{n['keyword']}\" 매칭",
            "action_url": f"/deal/{n['deal_id']}",
            "action_label": "딜 보러 가기",
            "meta": "",
        })
    for f in family_rows:
        ntype = "d1" if f["notif_type"] == d1_key else "d0"
        label = "D-1 알림" if ntype == "d1" else "D-0 알림"
        try:
            brands = _json.loads(f["brand_names"]) if f.get("brand_names","").startswith("[") else []
            brand_str = " · ".join(brands[:2]) if brands else f.get("brand_names","")
        except Exception:
            brand_str = f.get("brand_names","")
        disc = f.get("discount_label") or (f"{f['discount_max']}%+" if f.get("discount_max") else "")
        subtitle = f"{label} · {brand_str}"
        if disc:
            subtitle += f" · {disc}"
        link = f.get("deal_url") or f.get("source_url") or "/family"
        notifications.append({
            "type": "family",
            "sent_at": f["sent_at"],
            "read_at": None,  # 패밀리 발송은 read_at 없음
            "title": f["title"],
            "subtitle": subtitle,
            "action_url": link,
            "action_label": "세일 보러 가기",
            "meta": f"{(f.get('start_date') or '')[:10]} ~ {(f.get('end_date') or '')[:10]}",
        })
    notifications.sort(key=lambda x: x["sent_at"] or "", reverse=True)

    # 딜 알림 미읽음 → 읽음 처리
    await db.execute(
        """
        UPDATE alert_sent SET read_at = ?
        WHERE read_at IS NULL AND sub_id IN (
            SELECT id FROM alert_subs WHERE user_id = ?
        )
        """,
        (utcnow_iso(), uid),
    )
    await db.commit()

    unread_count = sum(1 for n in notifications if not n.get("read_at"))
    family_count = sum(1 for n in notifications if n["type"] == "family")
    deal_count = sum(1 for n in notifications if n["type"] == "deal")

    return TEMPLATES.TemplateResponse(
        "notifications.html",
        {
            "request": request,
            "nav": "notifications",
            "notifications": notifications,
            "family_subs": family_subs,
            "unread_count": unread_count,
            "family_count": family_count,
            "deal_count": deal_count,
        },
    )


@app.get("/deal/{deal_id}", response_class=HTMLResponse)
async def deal_detail(request: Request, deal_id: int):
    """목록 페이지를 그대로 렌더링하고 해당 딜의 미리보기 팝업을 열어 둔 채로 보여준다
    (새로고침해도 팝업이 별도 페이지로 바뀌지 않고 그대로 유지되도록)."""
    deal = await _get_deal(deal_id)
    if not deal:
        raise HTTPException(404, "deal not found")
    posts = await _deal_posts(deal_id)
    body_html, _ = _pick_body_html(posts)
    if ENABLE_COLLECT and (
        not (deal.get("mall_url") or "").strip()
        or not body_html
        or is_thin_body_html(body_html)
    ):
        asyncio.create_task(_kick_mall_enrich([deal_id]))
    ctx = await _home_ctx(request)
    ctx.update(
        {
            "initial_deal_id": deal_id,
            "og_deal": deal,
            "jsonld": _deal_jsonld(deal),
        }
    )
    return TEMPLATES.TemplateResponse("index.html", ctx)


@app.get("/api/deals")
async def api_deals(
    grade: str | None = None,
    seller: str | None = None,
    source: str | None = None,
    cat: str | None = None,
    ids: str | None = None,
    limit: int = Query(PAGE_SIZE, le=500),
    before_id: int | None = None,
):
    category = cat if cat in DEAL_CATEGORIES else None
    id_list = _parse_ids(ids)
    try:
        items = await _list_deals(
            grade=grade,
            seller=seller,
            source=source,
            category=category,
            ids=id_list,
            limit=limit,
            before_id=None if id_list else before_id,
        )
        return Response(
            json.dumps(items, ensure_ascii=False, default=str, allow_nan=False),
            media_type="application/json",
        )
    except Exception as exc:
        log.exception("api deals failed")
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, q: str = ""):
    q = (q or "").strip()
    deals = await _search_deals(q, limit=50) if q else []
    return TEMPLATES.TemplateResponse(
        "search.html",
        {
            "request": request,
            "nav": "search",
            "q": q,
            "deals": deals,
            "source_labels": SOURCE_LABELS,
        },
    )


@app.get("/robots.txt")
async def robots():
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /family/admin\n"
        "Disallow: /alerts\n"
        "Disallow: /login\n"
        "Disallow: /auth/\n"
        "Disallow: /admin/\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n"
    )
    return PlainTextResponse(body)


@app.get("/ads.txt")
async def ads_txt():
    if not ADSENSE_PUBLISHER_ID:
        raise HTTPException(404, "not configured")
    pub = ADSENSE_PUBLISHER_ID.replace("ca-", "", 1)
    return PlainTextResponse(f"google.com, {pub}, DIRECT, f08c47fec0942fa0\n")


@app.get("/sitemap.xml")
async def sitemap():
    cur = await _db().execute(
        "SELECT id FROM deals ORDER BY last_seen_at DESC, id DESC LIMIT 400"
    )
    rows = await cur.fetchall()
    chunks = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        f"<url><loc>{SITE_URL}/</loc><changefreq>hourly</changefreq></url>",
        f"<url><loc>{SITE_URL}/ranking</loc><changefreq>hourly</changefreq></url>",
        f"<url><loc>{SITE_URL}/family</loc><changefreq>daily</changefreq></url>",
        f"<url><loc>{SITE_URL}/search</loc><changefreq>weekly</changefreq></url>",
    ]
    for row in rows:
        chunks.append(f"<url><loc>{SITE_URL}/deal/{row['id']}</loc></url>")
    chunks.append("</urlset>")
    return Response("".join(chunks), media_type="application/xml")


async def _similar_deals_safe(deal: dict, limit: int = 6) -> list[dict]:
    try:
        return await asyncio.wait_for(_similar_deals(deal, limit), timeout=2.0)
    except Exception:
        return []


@app.get("/api/deals/{deal_id}")
async def api_deal(deal_id: int):
    try:
        deal = await _get_deal(deal_id, attach=False)
        if not deal:
            raise HTTPException(404, "deal not found")
        posts, history_rows, similar, counts, _ = await asyncio.gather(
            _deal_posts(deal_id),
            _price_history(deal["product_key"]),
            _similar_deals_safe(deal),
            deal_comments.comment_counts(_db(), [deal_id]),
            _attach_sources(_db(), [deal]),
        )
        body_html, body_source = await asyncio.to_thread(_pick_body_html, posts)
        deal["body_html"] = body_html
        deal["body_source"] = body_source
        deal["posts"] = [
            {k: _json_safe(v) for k, v in row.items() if k != "raw_json"}
            for row in posts
        ]
        deal["history"] = [
            {k: _json_safe(v) for k, v in row.items()}
            for row in history_rows
        ]
        deal["similar"] = similar
        deal["user_comments"] = counts.get(deal_id, 0)
        deal["comment_count"] = deal["user_comments"]
    except HTTPException:
        raise
    except Exception:
        log.exception("api deal failed id=%s", deal_id)
        raise HTTPException(503, "deal temporarily unavailable")
    if ENABLE_COLLECT and (
        not (deal.get("mall_url") or "").strip()
        or not deal.get("body_html")
        or is_thin_body_html(deal.get("body_html"))
    ):
        asyncio.create_task(_kick_mall_enrich([deal_id]))
    return JSONResponse(deal)


@app.get("/api/deals/{deal_id}/market")
async def api_deal_market(deal_id: int, refresh: int = 0):
    """커뮤니티 price_points 기반 판매처별 최저가 비교 (네이버 API 미사용)."""
    deal = await _get_deal(deal_id)
    if not deal:
        raise HTTPException(404, "deal not found")
    return await _community_market_compare(
        product_key=deal.get("product_key") or "",
        deal_price=deal.get("price"),
        deal_seller=deal.get("seller"),
        deal_url=deal.get("mall_url") or deal.get("deal_url"),
    )


@app.get("/api/deals/{deal_id}/comments")
async def api_deal_comments(request: Request, deal_id: int, after: int = 0):
    if not await _get_deal(deal_id):
        raise HTTPException(404, "deal not found")
    key = _client_key(request)
    admin = user_auth.is_admin_user(getattr(request.state, "user", None))
    rows = await deal_comments.list_comments(_db(), deal_id, after_id=after)
    items = [
        deal_comments.public_comment(row, mine=row.get("client_key") == key, admin=admin)
        for row in rows
    ]
    counts = await deal_comments.comment_counts(_db(), [deal_id])
    reactions = await deal_comments.reaction_snapshot(_db(), deal_id, key)
    resp = JSONResponse(
        {
            "items": items,
            "count": counts.get(deal_id, 0),
            "me": key,
            "is_admin": admin,
            "reactions": reactions,
        }
    )
    _set_client_cookie(resp, key)
    return resp


@app.post("/api/deals/{deal_id}/comments")
async def api_deal_comments_post(request: Request, deal_id: int, payload: CommentIn):
    if not await _get_deal(deal_id):
        raise HTTPException(404, "deal not found")
    key = _client_key(request)
    try:
        item = await deal_comments.add_comment(
            _db(),
            deal_id=deal_id,
            nickname=payload.nickname,
            pin=payload.pin,
            body=payload.body,
            parent_id=payload.parent_id,
            client_key=key,
            user=getattr(request.state, "user", None),
            ip=_client_ip(request),
        )
    except deal_comments.CommentError as exc:
        raise HTTPException(400, str(exc)) from exc
    resp = JSONResponse(item)
    _set_client_cookie(resp, key)
    return resp


@app.delete("/api/comments/{comment_id}")
async def api_comment_delete(request: Request, comment_id: int, payload: CommentDeleteIn):
    key = _client_key(request)
    try:
        await deal_comments.delete_comment(
            _db(),
            comment_id,
            pin=payload.pin,
            client_key=key,
            is_admin=user_auth.is_admin_user(getattr(request.state, "user", None)),
        )
    except deal_comments.CommentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/api/deals/{deal_id}/reactions")
async def api_deal_reactions(request: Request, deal_id: int, payload: ReactionIn):
    if not await _get_deal(deal_id):
        raise HTTPException(404, "deal not found")
    key = _client_key(request)
    try:
        snap = await deal_comments.toggle_reaction(
            _db(), deal_id=deal_id, client_key=key, kind=payload.kind
        )
    except deal_comments.CommentError as exc:
        raise HTTPException(400, str(exc)) from exc
    resp = JSONResponse(snap)
    _set_client_cookie(resp, key)
    return resp


@app.post("/api/deals/{deal_id}/report")
async def api_deal_report(request: Request, deal_id: int, payload: ReportIn):
    if not await _get_deal(deal_id):
        raise HTTPException(404, "deal not found")
    key = _client_key(request)
    try:
        await deal_comments.add_report(
            _db(),
            deal_id=deal_id,
            reason=payload.reason,
            detail=payload.detail,
            client_key=key,
        )
    except deal_comments.CommentError as exc:
        raise HTTPException(400, str(exc)) from exc
    resp = JSONResponse({"ok": True})
    _set_client_cookie(resp, key)
    return resp


@app.get("/admin/settings", response_class=HTMLResponse)
async def admin_settings_page(request: Request):
    _require_role(request, {"operator"})
    conn = _db()
    cur = await conn.execute("SELECT key, updated_at FROM app_settings ORDER BY key")
    saved = {row["key"]: row["updated_at"] for row in await cur.fetchall()}
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse("admin_settings.html", {"request": request, "nav": "admin", "admin_section": "settings", "setting_keys": SETTING_KEYS, "saved": saved, "oauth_ready": user_auth.providers_ready(), **nav})

@app.post("/api/admin/settings")
async def admin_settings_save(request: Request):
    me = _require_role(request, {"operator"})
    payload = await request.json()
    conn = _db()
    now = utcnow_iso()
    saved = 0
    for key in SETTING_KEYS:
        value = str(payload.get(key) or "").strip()
        if not value:
            continue
        await conn.execute("INSERT INTO app_settings(key, encrypted_value, updated_at, updated_by) VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET encrypted_value=excluded.encrypted_value, updated_at=excluded.updated_at, updated_by=excluded.updated_by", (key, encrypt(value), now, me.get("username")))
        saved += 1
    await conn.commit()
    import app.engine.auth as auth_runtime
    import app.config as config_runtime
    for key in ("NAVER_OAUTH_CLIENT_ID", "NAVER_OAUTH_CLIENT_SECRET", "KAKAO_CLIENT_ID", "KAKAO_CLIENT_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
        if payload.get(key):
            setattr(auth_runtime, key, str(payload[key]).strip())
            setattr(config_runtime, key, str(payload[key]).strip())
    TEMPLATES.env.globals["adsense_publisher_id"] = getattr(config_runtime, "ADSENSE_PUBLISHER_ID", "")
    TEMPLATES.env.globals["adsense_sidebar_slot_id"] = getattr(config_runtime, "ADSENSE_SIDEBAR_SLOT_ID", "")
    TEMPLATES.env.globals["adsense_enabled"] = str(getattr(config_runtime, "ADSENSE_ENABLED", "1")).lower() not in ("0", "false", "off", "no")
    TEMPLATES.env.globals["adsense_sidebar_enabled"] = str(getattr(config_runtime, "ADSENSE_SIDEBAR_ENABLED", "1")).lower() not in ("0", "false", "off", "no")
    TEMPLATES.env.globals["coupang_enabled"] = bool(getattr(config_runtime, "COUPANG_PARTNERS_ACCESS_KEY", "") and getattr(config_runtime, "COUPANG_PARTNERS_SECRET_KEY", ""))
    return {"ok": True, "saved": saved}
@app.get("/admin/ad-preview", response_class=HTMLResponse)
async def admin_ad_preview(request: Request):
    _require_role(request, {"operator", "ads"})
    return TEMPLATES.TemplateResponse("admin_ad_preview.html", {"request": request, "nav": "admin", "admin_section": "settings"})

@app.post("/api/ads/event")
async def api_ad_event(request: Request):
    payload = await request.json()
    event_type = str(payload.get("event_type") or "").strip()
    placement = str(payload.get("placement") or "unknown").strip()[:40]
    if event_type not in ("impression", "click"):
        raise HTTPException(400, "invalid ad event")
    device = str(payload.get("device") or "").strip()[:20]
    await _db().execute("INSERT INTO ad_events(event_type, placement, device, created_at) VALUES (?, ?, ?, ?)", (event_type, placement, device, utcnow_iso()))
    await _db().commit()
    return {"ok": True}

@app.get("/admin/revenue", response_class=HTMLResponse)
async def admin_revenue(request: Request, days: int = 30, device: str | None = None):
    _require_role(request, {"operator", "ads", "viewer"})
    days = max(1, min(365, days))
    device = device if device in ("pc", "mobile") else None
    cutoff = f"-{days} days"
    where = "created_at >= datetime('now', ?)"
    params: list = [cutoff]
    if device:
        where += " AND device=?"
        params.append(device)
    cur = await _db().execute(f"SELECT event_type, COUNT(*) AS count FROM ad_events WHERE {where} GROUP BY event_type", params)
    ad = {row["event_type"]: row["count"] for row in await cur.fetchall()}
    cur = await _db().execute(f"SELECT COUNT(*) AS count FROM affiliate_clicks WHERE {where}", params)
    clicks = (await cur.fetchone())["count"]
    cur = await _db().execute(
        f"SELECT date(created_at,'localtime') AS date, COUNT(*) AS clicks FROM affiliate_clicks WHERE {where} GROUP BY date(created_at,'localtime') ORDER BY date",
        params,
    )
    daily_clicks = [{"date": row["date"], "clicks": row["clicks"]} for row in await cur.fetchall()]
    import app.config as revenue_config
    estimated = ad.get("click", 0) * float(getattr(revenue_config, "ADSENSE_ESTIMATED_CPC", 0)) + clicks * float(getattr(revenue_config, "COUPANG_ESTIMATED_EPC", 0))
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse("admin_revenue.html", {"request": request, "nav": "admin", "admin_section": "revenue", "ad": ad, "affiliate_clicks": clicks, "days": days, "device": device, "estimated_revenue": estimated, "daily_clicks": daily_clicks, **nav})

@app.get("/admin/ad-stats", response_class=HTMLResponse)
async def admin_ad_stats(request: Request, days: int = 1, device: str | None = None):
    _require_role(request, {"operator", "ads", "viewer"})
    days = max(1, min(30, days))
    device = device if device in ("pc", "mobile") else None
    where = "created_at >= datetime(\'now\', ?)"
    params = [f"-{days} days"]
    if device: where += " AND device=?"; params.append(device)
    cur = await _db().execute(f"SELECT event_type, COUNT(*) AS count FROM ad_events WHERE {where} GROUP BY event_type", params)
    totals = {row["event_type"]: row["count"] for row in await cur.fetchall()}
    cur = await _db().execute(f"SELECT placement, event_type, COUNT(*) AS count FROM ad_events WHERE {where} GROUP BY placement, event_type ORDER BY placement", params)
    by_placement = [dict(row) for row in await cur.fetchall()]
    return TEMPLATES.TemplateResponse("admin_ad_stats.html", {"request": request, "nav": "admin", "admin_section": "settings", "totals": totals, "by_placement": by_placement, "days": days, "device": device})

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    _require_admin(request)
    stats = await _stats()
    conn = _db()
    cur = await conn.execute(
        "SELECT r.id, r.deal_id, r.reason, r.status, d.product_name "
        "FROM deal_reports r LEFT JOIN deals d ON d.id=r.deal_id "
        "WHERE r.status IN ('received','reviewing') ORDER BY r.id DESC LIMIT 5"
    )
    recent_reports = [dict(row) for row in await cur.fetchall()]
    cur = await conn.execute(
        "SELECT id, product_name, price FROM deals "
        "WHERE status IN ('price_review','quality_review') OR price IS NULL OR price <= 0 "
        "ORDER BY id DESC LIMIT 5"
    )
    recent_quality = [dict(row) for row in await cur.fetchall()]
    return TEMPLATES.TemplateResponse(
        "admin_dashboard.html",
        {
            "request": request,
            "nav": "admin",
            "admin_section": "stats",
            "stats": stats,
            "recent_reports": recent_reports,
            "recent_quality": recent_quality,
        },
    )


@app.post("/admin/quality/update")
async def admin_quality_update(request: Request):
    _require_role(request, {"operator", "reviewer"})
    form = await request.form()
    deal_id = int(form.get("deal_id") or 0)
    price_raw = str(form.get("price") or "").strip()
    price = int(price_raw) if price_raw.isdigit() else None
    status = str(form.get("status") or "").strip() or None
    mall_url = str(form.get("mall_url") or "").strip() or None
    cur = await _db().execute("SELECT price, status, mall_url FROM deals WHERE id=?", (deal_id,))
    before = await cur.fetchone()
    await _db().execute("UPDATE deals SET price=?, status=?, mall_url=? WHERE id=?", (price, status, mall_url, deal_id))
    if before:
        for field, old, newv in (("price", before["price"], price), ("status", before["status"], status), ("mall_url", before["mall_url"], mall_url)):
            if str(old or "") != str(newv or ""):
                await _db().execute("INSERT INTO admin_change_log(entity, entity_id, field, old_value, new_value, changed_by, changed_at) VALUES(?,?,?,?,?,?,?)", ("deal", str(deal_id), field, str(old or ""), str(newv or ""), str(getattr(request.state, "user", None) or "admin"), utcnow_iso()))
    await _db().commit()
    return RedirectResponse("/admin/quality", status_code=303)


@app.post("/admin/quality/restore")
async def admin_quality_restore(request: Request):
    _require_admin(request)
    form = await request.form()
    log_id = int(form.get("log_id") or 0)
    cur = await _db().execute("SELECT * FROM admin_change_log WHERE id=?", (log_id,))
    row = await cur.fetchone()
    if row and row["entity"] == "deal" and row["field"] in ("price", "status", "mall_url"):
        cur = await _db().execute(f"SELECT {row['field']} FROM deals WHERE id=?", (row["entity_id"],))
        before = await cur.fetchone()
        await _db().execute(f"UPDATE deals SET {row['field']}=? WHERE id=?", (row["old_value"] or None, row["entity_id"]))
        await _db().execute("INSERT INTO admin_change_log(entity, entity_id, field, old_value, new_value, changed_by, changed_at) VALUES(?,?,?,?,?,?,?)", ("deal", row["entity_id"], row["field"], str(before[0] or "") if before else "", row["old_value"] or "", "restore", utcnow_iso()))
        await _db().commit()
    return RedirectResponse("/admin/quality", status_code=303)


@app.post("/admin/quality/cleanup-security")
async def admin_quality_cleanup_security(request: Request):
    _require_role(request, {"operator", "reviewer"})
    markers = ["captcha", "security check", "보안검사를 완료", "보안 검사", "접속하려면", "로봇이 아님"]
    parts = []
    params = []
    for m in markers:
        parts.append("(lower(product_name) LIKE ? OR lower(COALESCE(seller, '')) LIKE ? OR lower(COALESCE(mall_url, '')) LIKE ? OR lower(COALESCE(deal_url, '')) LIKE ? OR lower(COALESCE(thumbnail_url, '')) LIKE ?)")
        params.extend([f"%{m.casefold()}%", f"%{m.casefold()}%", f"%{m.casefold()}%", f"%{m.casefold()}%", f"%{m.casefold()}%"])
    cur = await _db().execute("UPDATE deals SET status='blocked', blocked_reason=CASE WHEN lower(product_name) LIKE '%captcha%' OR lower(product_name) LIKE '%security check%' THEN 'title' WHEN lower(COALESCE(seller,'')) LIKE '%보안%' THEN 'seller' WHEN lower(COALESCE(mall_url,'')) LIKE '%captcha%' OR lower(COALESCE(deal_url,'')) LIKE '%captcha%' THEN 'url' WHEN lower(COALESCE(thumbnail_url,'')) LIKE '%captcha%' THEN 'image' ELSE 'security challenge pattern' END WHERE " + " OR ".join(parts), params)
    await _db().commit()
    return RedirectResponse("/admin/quality", status_code=303)


@app.post("/admin/quality/unblock")
async def admin_quality_unblock(request: Request):
    _require_role(request, {"operator", "reviewer"})
    form = await request.form()
    deal_id = int(form.get("deal_id") or 0)
    await _db().execute("UPDATE deals SET status=NULL WHERE id=? AND status='blocked'", (deal_id,))
    await _db().execute("INSERT INTO admin_change_log(entity, entity_id, field, old_value, new_value, changed_by, changed_at) VALUES(?,?,?,?,?,?,?)", ("deal", str(deal_id), "status", "blocked", "", "unblock", utcnow_iso()))
    await _db().commit()
    return RedirectResponse("/admin/quality?kind=blocked", status_code=303)


@app.get("/admin/quality", response_class=HTMLResponse)
async def admin_quality(request: Request, kind: str = "all"):
    _require_role(request, {"operator", "reviewer", "viewer"})
    where = "price IS NULL OR price < 1000 OR status=?"
    params = ["needs_review"]
    if kind == "blocked":
        where = "status=?" ; params = ["blocked"]
    elif kind == "price":
        where = "price IS NULL OR price < 1000"; params = []
    elif kind == "status":
        where = "status=?"; params = ["needs_review"]
    cur = await _db().execute(f"SELECT id, product_name, seller, price, status, blocked_reason, mall_url, last_seen_at FROM deals WHERE {where} ORDER BY last_seen_at DESC LIMIT 300", params)
    rows = [dict(r) for r in await cur.fetchall()]
    cur = await _db().execute("SELECT * FROM admin_change_log WHERE entity='deal' ORDER BY id DESC LIMIT 50")
    changes = [dict(r) for r in await cur.fetchall()]
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse("admin_quality.html", {"request": request, "nav": "admin", "admin_section": "quality", "rows": rows, "kind": kind, "changes": changes, **nav})


@app.post("/admin/toss-links/status")
async def admin_toss_status(request: Request):
    _require_role(request, {"operator", "reviewer"})
    form = await request.form()
    deal_id = int(form.get("deal_id") or 0)
    status = str(form.get("status") or "pending")
    if status not in ("pending", "approved", "rejected"):
        status = "pending"
    reason = str(form.get("reason") or "").strip() or None
    cur = await _db().execute("SELECT toss_review_status FROM deals WHERE id=?", (deal_id,))
    before = await cur.fetchone()
    await _db().execute("UPDATE deals SET toss_review_status=?, toss_review_reason=? WHERE id=?", (status, reason, deal_id))
    if before and (before["toss_review_status"] or "pending") != status:
        await _db().execute("INSERT INTO admin_change_log(entity, entity_id, field, old_value, new_value, changed_by, changed_at) VALUES(?,?,?,?,?,?,?)", ("deal", str(deal_id), "toss_review_status", before["toss_review_status"] or "pending", status, "toss-review", utcnow_iso()))
    await _db().commit()
    return RedirectResponse("/admin/toss-links", status_code=303)


@app.get("/admin/toss-links", response_class=HTMLResponse)
async def admin_toss_links(request: Request, status: str | None = None):
    _require_role(request, {"operator", "reviewer", "ads", "viewer"})
    where = "lower(COALESCE(mall_url, '')) LIKE '%toss.im%'"; params = []
    if status in ("pending", "approved", "rejected"):
        where += " AND toss_review_status=?"; params.append(status)
    cur = await _db().execute("SELECT id, product_name, seller, mall_url, deal_url, toss_review_status, toss_review_reason, last_seen_at FROM deals WHERE " + where + " ORDER BY last_seen_at DESC LIMIT 300", params)
    rows = [dict(r) for r in await cur.fetchall()]
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse("admin_toss_links.html", {"request": request, "nav": "admin", "admin_section": "toss_links", "rows": rows, "status": status, **nav})


@app.get("/admin/coupang-links", response_class=HTMLResponse)
async def admin_coupang_links(request: Request, status: str | None = None):
    _require_role(request, {"operator", "reviewer", "ads", "viewer"})
    where = "1=1"
    params = []
    if status in ("converted", "failed", "pending"):
        where += " AND link_status=?"
        params.append(status)
    cur = await _db().execute(f"SELECT * FROM coupang_deals WHERE {where} ORDER BY last_seen_at DESC LIMIT 300", params)
    rows = [dict(row) for row in await cur.fetchall()]
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse("admin_coupang_links.html", {"request": request, "nav": "admin", "admin_section": "coupang_links", "rows": rows, "status": status, **nav})

@app.post("/api/admin/coupang-links/validate-all")
async def admin_coupang_links_validate_all(request: Request, status: str = "failed"):
    _require_role(request, {"operator", "reviewer"})
    status = status if status in ("failed", "pending") else "failed"
    conn = _db()
    cur = await conn.execute("SELECT product_id, affiliate_url FROM coupang_deals WHERE link_status=? AND affiliate_url IS NOT NULL LIMIT 50", (status,))
    rows = await cur.fetchall()
    success = 0
    failed = 0
    results = []
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": "HotdealLinkChecker/1.0"}) as client:
        for row in rows:
            checked_at = utcnow_iso()
            try:
                response = await client.get(row["affiliate_url"])
                ok = 200 <= response.status_code < 400
                new_status = "converted" if ok else "failed"
                reason = None if ok else f"HTTP {response.status_code}"
                await conn.execute("UPDATE coupang_deals SET link_status=?, link_failure_reason=?, link_verified_at=? WHERE product_id=?", (new_status, reason, checked_at, row["product_id"]))
                success += int(ok)
                failed += int(not ok)
                results.append({"product_id": row["product_id"], "ok": ok, "status_code": response.status_code})
            except Exception as exc:
                await conn.execute("UPDATE coupang_deals SET link_status='failed', link_failure_reason=?, link_verified_at=? WHERE product_id=?", (str(exc)[:300], checked_at, row["product_id"]))
                failed += 1
                results.append({"product_id": row["product_id"], "ok": False, "error": str(exc)[:300]})
    await conn.commit()
    return {"requested": len(rows), "success": success, "failed": failed, "results": results}
@app.post("/api/admin/coupang-links/{product_id}")
async def admin_coupang_link_update(product_id: str, request: Request):
    me = _require_admin(request)
    payload = await request.json()
    affiliate_url = str(payload.get("affiliate_url") or "").strip()
    if not affiliate_url:
        raise HTTPException(400, "제휴 URL이 필요합니다")
    conn = _db()
    cur = await conn.execute("SELECT original_url, affiliate_url FROM coupang_deals WHERE product_id=?", (product_id,))
    current = await cur.fetchone()
    if not current:
        raise HTTPException(404, "상품을 찾을 수 없습니다")
    await conn.execute("INSERT INTO coupang_link_history(product_id, original_url, affiliate_url, changed_at, changed_by) VALUES (?, ?, ?, ?, ?)", (product_id, current["original_url"], current["affiliate_url"], utcnow_iso(), me.get("username")))
    await conn.execute("UPDATE coupang_deals SET affiliate_url=?, buy_url=?, link_status='converted', link_failure_reason=NULL, link_verified_at=? WHERE product_id=?", (affiliate_url, affiliate_url, utcnow_iso(), product_id))
    await conn.commit()
    return {"ok": True, "product_id": product_id}

@app.post("/api/admin/coupang-links/{product_id}/restore")
async def admin_coupang_link_restore(product_id: str, request: Request):
    _require_role(request, {"operator", "reviewer"})
    conn = _db()
    cur = await conn.execute("SELECT affiliate_url FROM coupang_link_history WHERE product_id=? ORDER BY id DESC LIMIT 1", (product_id,))
    previous = await cur.fetchone()
    if not previous or not previous["affiliate_url"]:
        raise HTTPException(404, "복구할 이력이 없습니다")
    await conn.execute("UPDATE coupang_deals SET affiliate_url=?, buy_url=?, link_status='converted', link_failure_reason=NULL, link_verified_at=? WHERE product_id=?", (previous["affiliate_url"], previous["affiliate_url"], utcnow_iso(), product_id))
    await conn.commit()
    return {"ok": True, "product_id": product_id}

@app.post("/api/admin/coupang-links/{product_id}/validate")
async def admin_coupang_link_validate(product_id: str, request: Request):
    _require_role(request, {"operator", "reviewer"})
    conn = _db()
    cur = await conn.execute("SELECT affiliate_url FROM coupang_deals WHERE product_id=?", (product_id,))
    row = await cur.fetchone()
    if not row or not row["affiliate_url"]:
        raise HTTPException(404, "검증할 제휴 URL이 없습니다")
    checked_at = utcnow_iso()
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": "HotdealLinkChecker/1.0"}) as client:
            response = await client.get(row["affiliate_url"])
        ok = 200 <= response.status_code < 400
        status = "converted" if ok else "failed"
        reason = None if ok else f"HTTP {response.status_code}"
        await conn.execute("UPDATE coupang_deals SET link_status=?, link_failure_reason=?, link_verified_at=? WHERE product_id=?", (status, reason, checked_at, product_id))
        await conn.commit()
        return {"ok": ok, "status_code": response.status_code, "final_url": str(response.url), "link_status": status}
    except Exception as exc:
        await conn.execute("UPDATE coupang_deals SET link_status='failed', link_failure_reason=?, link_verified_at=? WHERE product_id=?", (str(exc)[:300], checked_at, product_id))
        await conn.commit()
        return JSONResponse({"ok": False, "link_status": "failed", "error": str(exc)[:300]}, status_code=200)
@app.post("/admin/reports/status")
async def admin_report_status(request: Request):
    _require_role(request, {"operator", "reviewer"})
    form = await request.form()
    report_id = int(form.get("report_id") or 0)
    status = str(form.get("status") or "received")
    if status not in ("received", "reviewing", "resolved", "dismissed"):
        status = "received"
    cur = await _db().execute("SELECT status FROM deal_reports WHERE id=?", (report_id,))
    old = await cur.fetchone()
    await _db().execute("UPDATE deal_reports SET status=? WHERE id=?", (status, report_id))
    await _db().execute("INSERT INTO deal_report_history(report_id, old_status, new_status, changed_by, changed_at) VALUES(?,?,?,?,?)", (report_id, old["status"] if old else None, status, str((getattr(request.state, "user", None) or {}).get("username") or "admin"), utcnow_iso()))
    await _db().commit()
    return RedirectResponse("/admin/reports", status_code=303)


@app.get("/admin/reports/history", response_class=HTMLResponse)
async def admin_report_history(request: Request):
    _require_role(request, {"operator", "reviewer", "viewer"})
    cur = await _db().execute("SELECT h.*, r.deal_id, d.product_name FROM deal_report_history h LEFT JOIN deal_reports r ON r.id=h.report_id LEFT JOIN deals d ON d.id=r.deal_id ORDER BY h.id DESC LIMIT 300")
    rows = [dict(r) for r in await cur.fetchall()]
    return TEMPLATES.TemplateResponse("admin_report_history.html", {"request": request, "nav": "admin", "admin_section": "reports", "rows": rows})


@app.get("/admin/reports", response_class=HTMLResponse)
async def admin_reports(request: Request):
    _require_role(request, {"operator", "reviewer", "viewer"})
    rows = await deal_comments.list_reports(_db())
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse(
        "admin_reports.html",
        {"request": request, "nav": "admin", "admin_section": "reports", "reports": rows, **nav},
    )


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users(request: Request):
    me = _require_admin(request)
    users = await user_auth.list_users(_db())
    nav = await _nav_counts()
    return TEMPLATES.TemplateResponse(
        "admin_users.html",
        {
            "request": request,
            "nav": "admin",
            "admin_section": "users",
            "users": users,
            "me_id": int(me["id"]),
            "bootstrap_username": ADMIN_USERNAME,
            **nav,
        },
    )


@app.post("/admin/users")
async def admin_users_post(
    request: Request,
    action: str = Form(...),
    user_id: int = Form(...),
    role: str | None = Form(None),
):
    me = _require_admin(request)
    if action == "set_role" and user_id != int(me["id"]) and role in ("admin", "operator", "reviewer", "ads", "viewer"):
        target = await user_auth.get_user(_db(), user_id)
        if target and (target.get("username") or "") != ADMIN_USERNAME:
            await _db().execute("UPDATE users SET admin_role=?, is_admin=? WHERE id=?", (role, 1 if role == "admin" else 0, user_id))
            await _db().commit()
        return RedirectResponse("/admin/users", status_code=303)
    if action == "toggle_admin" and user_id != int(me["id"]):
        target = await user_auth.get_user(_db(), user_id)
        if target and (target.get("username") or "") != ADMIN_USERNAME:
            await user_auth.set_user_admin(
                _db(), user_id, not user_auth.is_admin_user(target)
            )
    return RedirectResponse("/admin/users", status_code=303)


@app.get("/api/stats")
async def api_stats():
    return await _stats()


@app.get("/api/stream")
async def api_stream(request: Request):
    hub: EventHub = state["hub"]
    queue = hub.subscribe()

    async def generate():
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                payload = json.dumps(event, ensure_ascii=False, default=str)
                yield f"data: {payload}\n\n"
        finally:
            hub.unsubscribe(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/collect")
async def api_collect(request: Request, source: str | None = None):
    _require_collect()
    _require_admin(request)
    names = [source] if source else None
    summary = await _run_collect_serialized(names)
    return JSONResponse(summary)


@app.post("/api/ingest/fmkorea")
async def api_ingest_fmkorea(request: Request):
    """External collector (GitHub Actions) pushes pre-fetched fmkorea HTML here."""
    if not INGEST_SECRET:
        raise HTTPException(503, "ingest not configured")
    auth = request.headers.get("X-Ingest-Secret", "")
    if not auth or auth != INGEST_SECRET:
        raise HTTPException(403, "forbidden")
    body = await request.json()
    html = body.get("html", "")
    if not html:
        raise HTTPException(400, "html required")
    from app.sources.fmkorea import parse_list
    from app.pipeline import ingest_posts
    posts = parse_list(html)
    if not posts:
        return JSONResponse({"ok": True, "saved": 0, "parsed": 0})
    async with connect() as conn:
        ids = await ingest_posts(conn, posts)
    return JSONResponse({"ok": True, "parsed": len(posts), "saved": len(ids)})


@app.post("/api/ppomppu/enrich-malls")
async def api_ppomppu_enrich_malls(request: Request, limit: int = 12, backfill_days: int = 0):
    """Manually run buy-link enrich for deals missing mall_url.

    backfill_days > 0 sweeps older deals in that window (backlog drain)."""
    _require_collect()
    _require_admin(request)
    lock = state.get("ppomppu_enrich_lock")
    if lock is None:
        raise HTTPException(503, "enrich lock unavailable")
    out = await _run_mall_enrich(
        limit=max(1, min(50, limit)),
        backfill_days=max(0, min(90, backfill_days)) or None,
    )
    safe = {k: v for k, v in (out or {}).items() if k != "cards"}
    return JSONResponse(safe)


@app.get("/api/debug/feed")
async def api_debug_feed(limit: int = 40):
    try:
        rows = await _list_deals(limit=limit)
        sample = rows[0] if rows else {}
        dumped = json.dumps(rows[:3], ensure_ascii=False, default=str, allow_nan=False)
        return {
            "ok": True,
            "n": len(rows),
            "keys": sorted(sample.keys()),
            "ids": [r.get("id") for r in rows[:10]],
            "dump_len": len(dumped),
        }
    except Exception as exc:
        log.exception("debug feed")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@app.get("/api/debug/category-candidates")
async def api_debug_category_candidates(request: Request, min_count: int = 3):
    """Keyword-candidate mining review tool (admin only).

    Uses each source's own category badge (quasarzone v2-badge, eomisae
    span.cate) as ground truth — not our own classify() output, which would
    be circular — to surface product-name words our keyword lists don't
    cover yet. Read-only: nothing here is auto-applied to category.py.
    """
    _require_admin(request)
    from app.engine.category import _map_source_category, mine_keyword_candidates

    db = _db()
    cur = await db.execute(
        """
        SELECT d.product_name AS product_name, p.raw_json AS raw_json
        FROM deal_posts dp
        JOIN posts p ON p.id = dp.post_id
        JOIN deals d ON d.id = dp.deal_id
        WHERE p.source IN ('quasarzone', 'eomisae')
          AND p.raw_json IS NOT NULL AND p.raw_json != ''
        """
    )
    rows = await cur.fetchall()
    labeled: list[tuple[str, str]] = []
    for row in rows:
        try:
            extra = json.loads(row["raw_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(extra, dict):
            continue
        cat = _map_source_category(extra.get("source_category"))
        if cat and row["product_name"]:
            labeled.append((row["product_name"], cat))
    candidates = mine_keyword_candidates(labeled, min_count=max(1, min_count))
    return {
        "labeled_titles_scanned": len(labeled),
        "candidates": candidates,
    }


@app.get("/api/debug/probe/{source}")
async def api_debug_probe(source: str):
    """Temporary HTML-structure probe; only when collect is enabled (Render)."""
    _require_collect()
    from app.sources.probe import probe_source

    return await probe_source(state["http"], source.lower())


@app.get("/api/debug/enrich/{deal_id}")
async def api_debug_enrich(deal_id: int, apply: int = 0, source: str | None = None):
    """Fetch community detail for a deal on the server and show parse result.

    Pass apply=1 to persist mall_url/thumbnail_url onto the deal/post.
    """
    _require_collect()
    import re

    from app.parse.links import extract_mall_url, is_mall_url
    from app.sources.detail import enrich_post

    posts = await _deal_posts(deal_id)
    if not posts:
        raise HTTPException(404, "deal posts not found")
    if source:
        requested_source = source.strip().lower()
        post = next(
            (row for row in posts if (row.get("source") or "").strip().lower() == requested_source),
            None,
        )
        if post is None:
            raise HTTPException(404, f"post for source not found: {requested_source}")
    else:
        post = posts[0]
    source = post.get("source") or ""
    url = post.get("url") or ""
    detail = await enrich_post(state["http"], source, url)

    # Extra diagnostics: raw outbound http(s) candidates from the detail HTML.
    candidates: list[str] = []
    hrefs: list[str] = []
    encoding = "euc-kr" if "ppomppu.co.kr" in url else None
    try:
        fetched = await state["http"].get(url, encoding=encoding)
        html_text = fetched.text or ""
        for m in re.finditer(r"""href\s*=\s*["']([^"']+)["']""", html_text, re.I):
            href = m.group(1).replace("&amp;", "&").strip()
            low = href.lower()
            if any(
                k in low
                for k in (
                    "gmarket",
                    "coupang",
                    "smartstore",
                    "11st",
                    "ssg",
                    "auction",
                    "ohou",
                    "link.php",
                    "out.php",
                    "goto",
                    "goodscode",
                    "url=",
                )
            ):
                hrefs.append(href[:300])
            if len(hrefs) >= 30:
                break
        for m in re.finditer(r"https?://[^\s<>\"']+", html_text):
            u = m.group(0).rstrip(").,;]'\"}")
            if any(k in u.lower() for k in ("gmarket", "coupang", "smartstore", "11st", "ssg", "auction", "ohou", "naver")):
                candidates.append(u)
            if len(candidates) >= 20:
                break
        # Product id crumbs even when URL is truncated in display text.
        codes = re.findall(r"goodscode[=:](\d{5,})", html_text, re.I)
    except Exception as exc:  # noqa: BLE001
        html_text = ""
        candidates = [f"fetch_error:{exc}"]
        hrefs = []
        codes = []

    applied = False
    if apply and (detail.mall_url or detail.thumbnail_url or detail.body_html):
        db = _db()
        if detail.thumbnail_url:
            await db.execute(
                "UPDATE posts SET thumbnail_url=COALESCE(?, thumbnail_url) WHERE id=?",
                (detail.thumbnail_url, post["id"]),
            )
        if detail.body_html:
            await db.execute(
                "UPDATE posts SET body_html=? WHERE id=?",
                (detail.body_html, post["id"]),
            )
        await db.execute(
            """
            UPDATE deals
            SET mall_url=CASE WHEN ? IS NOT NULL THEN ? ELSE mall_url END,
                thumbnail_url=COALESCE(?, thumbnail_url)
            WHERE id=?
            """,
            (detail.mall_url, detail.mall_url, detail.thumbnail_url, deal_id),
        )
        await db.commit()
        applied = True
    return {
        "deal_id": deal_id,
        "source": source,
        "url": url,
        "list_title": post.get("title"),
        "enriched_title": detail.title,
        "mall_url": detail.mall_url,
        "thumbnail_url": detail.thumbnail_url,
        "body_html_len": len(detail.body_html or ""),
        "applied": applied,
        "mall_candidates": candidates,
        "href_candidates": hrefs,
        "goodscodes": codes[:10] if html_text else [],
        "candidate_accepted": [u for u in candidates if is_mall_url(u)][:10],
        "extract_from_html": extract_mall_url(html_text[:80000]) if html_text else None,
        "outbound_resolve": await _debug_resolve_outbound(state["http"], url, hrefs),
    }


async def _debug_resolve_outbound(client, page_url: str, hrefs: list[str]) -> list[dict]:
    from urllib.parse import urljoin

    from app.parse.links import extract_mall_url, is_mall_url

    out: list[dict] = []
    for href in hrefs:
        if "link.php" not in href and "out.php" not in href:
            continue
        abs_url = urljoin(page_url, href)
        row = {"href": abs_url}
        try:
            result = await client.get(abs_url, timeout=20.0)
            row["final_url"] = result.url
            row["status"] = result.status
            row["is_mall"] = is_mall_url(result.url)
            row["nested_mall"] = extract_mall_url(result.text or "")
            row["body_head"] = (result.text or "")[:240]
        except Exception as exc:  # noqa: BLE001
            row["error"] = f"{type(exc).__name__}: {exc}"
        out.append(row)
        if len(out) >= 3:
            break
    return out


async def _nav_counts() -> dict:
    db = _db()
    cur = await db.execute("SELECT COUNT(*) AS c FROM deal_reports")
    reports = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM deals WHERE status='needs_review' OR price IS NULL OR price < 1000")
    quality = (await cur.fetchone())["c"]
    return {"nav_reports_pending": reports, "nav_quality_pending": quality}


async def _stats() -> dict:
    db = _db()
    cur = await db.execute("SELECT COUNT(*) AS c FROM posts")
    posts = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM deals")
    deals = (await cur.fetchone())["c"]
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM deals
        WHERE date(last_seen_at, '+9 hours')=date('now', '+9 hours')
          AND (grade LIKE '%핫딜%' OR grade LIKE '%특가%')
        """
    )
    today_hot = (await cur.fetchone())["c"]
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM deals
        WHERE date(last_seen_at, '+9 hours')=date('now', '+9 hours') AND grade LIKE '%초특가%'
        """
    )
    strong = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM coupang_deals WHERE link_status='failed'")
    link_failures = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM deals WHERE price IS NULL OR price < 1000")
    price_review = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM deals WHERE status='needs_review'")
    quality_review = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM deals WHERE mall_url IS NULL OR trim(mall_url)=''")
    missing_links = (await cur.fetchone())["c"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM deal_reports")
    reports_pending = (await cur.fetchone())["c"]
    last = await get_meta(db, "last_collect_at")
    summary_raw = await get_meta(db, "last_collect_summary")
    by_source_raw = await get_meta(db, "last_collect_by_source")
    pp_enrich_raw = await get_meta(db, "last_ppomppu_mall_enrich")
    llm_classify_raw = await get_meta(db, "last_llm_classify")
    last_collect = None
    by_source = None
    pp_enrich = None
    llm_classify = None
    if summary_raw:
        try:
            last_collect = json.loads(summary_raw)
        except json.JSONDecodeError:
            last_collect = {"raw": summary_raw}
    if by_source_raw:
        try:
            by_source = json.loads(by_source_raw)
        except json.JSONDecodeError:
            by_source = {"raw": by_source_raw}
    if pp_enrich_raw:
        try:
            pp_enrich = json.loads(pp_enrich_raw)
        except json.JSONDecodeError:
            pp_enrich = {"raw": pp_enrich_raw}
    if llm_classify_raw:
        try:
            llm_classify = json.loads(llm_classify_raw)
        except json.JSONDecodeError:
            llm_classify = {"raw": llm_classify_raw}
    return {
        "posts": posts,
        "deals": deals,
        "today_hot": today_hot,
        "strong": strong,
        "link_failures": link_failures,
        "missing_links": missing_links,
        "price_review": price_review,
        "quality_review": quality_review,
        "reports_pending": reports_pending,
        "last_collect_at": last,
        "last_collect": last_collect,
        "collect_by_source": by_source,
        "ppomppu_proxy_configured": bool(PPOMPPU_PROXY_URL),
        # Chrome TLS impersonation is what gets arca/quasarzone past Cloudflare:
        # with it off, httpx takes a 403 on every detail fetch and the exit IP
        # earns a Turnstile. Surfaced here because a stale Railway variable
        # turning it off is invisible from outside.
        "chrome_impersonate_enabled": CHROME_IMPERSONATE_ENABLED,
        "last_ppomppu_mall_enrich": pp_enrich,
        "llm_classify_configured": LLM_CLASSIFY_ENABLED,
        "last_llm_classify": llm_classify,
    }


async def _list_deals(
    grade=None,
    seller=None,
    source=None,
    category=None,
    ids=None,
    limit=100,
    before_id=None,
) -> list[dict]:
    db = _db()
    sql = "SELECT * FROM deals WHERE COALESCE(status, '') != 'blocked' AND 1=1"
    params: list = []
    if grade:
        sql += " AND grade LIKE ?"
        params.append(f"%{grade}%")
    if seller:
        sql += " AND seller = ?"
        params.append(seller)
    if category:
        sql += " AND category = ?"
        params.append(category)
    if source:
        sql += (
            " AND id IN (SELECT dp.deal_id FROM deal_posts dp"
            " JOIN posts p ON p.id=dp.post_id WHERE p.source=?)"
        )
        params.append(source)
    if ids:
        placeholders = ",".join("?" for _ in ids)
        sql += f" AND id IN ({placeholders})"
        params.extend(ids)
    else:
        # Hide brand-new cards until a shop link is ready (or a short grace
        # window passes for the rare post with no mall link).
        sql += (
            " AND ("
            " (mall_url IS NOT NULL AND TRIM(mall_url) != '')"
            " OR first_seen_at <= datetime('now', '-3 minutes')"
            " )"
        )
    if before_id:
        cur = await db.execute("SELECT id, last_seen_at FROM deals WHERE id=?", (before_id,))
        cursor = await cur.fetchone()
        if cursor:
            sql += " AND (last_seen_at < ? OR (last_seen_at = ? AND id < ?))"
            params.extend([cursor["last_seen_at"], cursor["last_seen_at"], cursor["id"]])
    sql += " ORDER BY last_seen_at DESC, id DESC LIMIT ?"
    params.append(limit)
    id_sql = "SELECT id FROM deals" + sql[len("SELECT * FROM deals") :]
    cur = await db.execute(id_sql, params)
    deal_ids = [int(r["id"]) for r in await cur.fetchall()]
    deals: list[dict] = []
    for deal_id in deal_ids:
        try:
            row_cur = await db.execute("SELECT * FROM deals WHERE id=?", (deal_id,))
            row = await row_cur.fetchone()
            if row:
                deals.append(_clean_deal(dict(row)))
        except Exception:
            log.exception("skip deal %s", deal_id)
    try:
        deals = await _attach_sources(db, deals)
    except Exception:
        log.exception("attach sources failed")
        for deal in deals:
            deal.setdefault("sources", "")
    return collapse_duplicate_deals(deals)


def _json_safe(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").replace("\x00", "")
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, memoryview):
        return _json_safe(value.tobytes())
    return str(value)


def _as_int(value) -> int | None:
    value = _json_safe(value)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[^\d-]", "", value)
        if digits in ("", "-"):
            return None
        try:
            return int(digits)
        except ValueError:
            return None
    return None


def _as_float(value) -> float | None:
    value = _json_safe(value)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace("%", "").strip())
        except ValueError:
            return None
    return None


def _clean_deal(deal: dict) -> dict:
    out = {key: _json_safe(value) for key, value in deal.items()}
    out["price"] = _as_int(out.get("price"))
    out["baseline_price"] = _as_int(out.get("baseline_price"))
    out["unit_price"] = _as_int(out.get("unit_price"))
    out["comments"] = _as_int(out.get("comments")) or 0
    out["user_comments"] = _as_int(out.get("user_comments")) or 0
    out["discount_rate"] = _as_float(out.get("discount_rate"))
    if out.get("grade") is not None:
        out["grade"] = str(out["grade"])
    if out.get("product_name") is not None:
        out["product_name"] = str(out["product_name"])
    if out.get("seller") is not None:
        out["seller"] = str(out["seller"])
    if out.get("sources") is not None:
        out["sources"] = str(out["sources"])
    for ts_key in ("last_seen_at", "first_seen_at", "last_scored_at", "created_at", "updated_at"):
        if out.get(ts_key) is not None:
            out[ts_key] = str(out[ts_key])
    return out


async def _attach_sources(db, deals: list[dict]) -> list[dict]:
    if not deals:
        return deals
    ids = [d["id"] for d in deals]
    placeholders = ",".join("?" for _ in ids)
    cur = await db.execute(
        f"""
        SELECT dp.deal_id, p.source, IFNULL(p.comments, 0) AS comments
        FROM deal_posts dp
        JOIN posts p ON p.id=dp.post_id
        WHERE dp.deal_id IN ({placeholders})
        ORDER BY p.collected_at ASC, p.id ASC
        """,
        ids,
    )
    buckets: dict[int, list[str]] = {}
    comments: dict[int, int] = {}
    for row in await cur.fetchall():
        deal_id = row["deal_id"]
        src = row["source"]
        if src:
            bucket = buckets.setdefault(deal_id, [])
            if src not in bucket:
                bucket.append(src)  # ordered oldest-collected first
        try:
            c = int(row["comments"] or 0)
        except (TypeError, ValueError):
            c = 0
        if c > comments.get(deal_id, 0):
            comments[deal_id] = c
    user_counts = await deal_comments.comment_counts(db, ids)
    for deal in deals:
        bucket = buckets.get(deal["id"], [])
        deal["sources"] = ",".join(bucket)
        # List cards show only the source that first picked the deal up; the
        # detail page still shows every source via `sources`.
        deal["first_source"] = bucket[0] if bucket else ""
        deal["comments"] = comments.get(deal["id"], 0)
        deal["user_comments"] = user_counts.get(deal["id"], 0)
    return deals


def _parse_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
        if len(out) >= 80:
            break
    return out


def _fts_query(q: str) -> str:
    tokens = re.findall(r"[0-9A-Za-z가-힣]+", q)
    return " AND ".join(f'"{t}"' for t in tokens[:8] if t)


async def _search_deals(q: str, limit: int = 50) -> list[dict]:
    db = _db()
    fts = _fts_query(q)
    if fts:
        try:
            cur = await db.execute(
                """
                SELECT d.*, GROUP_CONCAT(DISTINCT p.source) AS sources,
                       MAX(IFNULL(p.comments, 0)) AS comments
                FROM deals_fts f
                JOIN deals d ON d.id = f.rowid
                LEFT JOIN deal_posts dp ON dp.deal_id=d.id
                LEFT JOIN posts p ON p.id=dp.post_id
                WHERE f MATCH ?
                GROUP BY d.id
                ORDER BY rank
                LIMIT ?
                """,
                (fts, limit),
            )
            rows = [_clean_deal(dict(r)) for r in await cur.fetchall()]
            if rows:
                return await _attach_user_comments(rows)
        except Exception:
            log.exception("fts search failed")
    like = f"%{q}%"
    cur = await db.execute(
        """
        SELECT d.*, GROUP_CONCAT(DISTINCT p.source) AS sources,
               MAX(IFNULL(p.comments, 0)) AS comments
        FROM deals d
        LEFT JOIN deal_posts dp ON dp.deal_id=d.id
        LEFT JOIN posts p ON p.id=dp.post_id
        WHERE d.product_name LIKE ? OR IFNULL(d.seller, '') LIKE ?
        GROUP BY d.id
        ORDER BY d.last_seen_at DESC, d.id DESC
        LIMIT ?
        """,
        (like, like, limit),
    )
    return await _attach_user_comments([_clean_deal(dict(r)) for r in await cur.fetchall()])


async def _attach_user_comments(deals: list[dict]) -> list[dict]:
    if not deals:
        return deals
    counts = await deal_comments.comment_counts(_db(), [d["id"] for d in deals])
    for deal in deals:
        deal["user_comments"] = counts.get(deal["id"], 0)
    return deals


def _deal_jsonld(deal: dict) -> dict:
    offer: dict = {
        "@type": "Offer",
        "url": f"{SITE_URL}/deal/{deal['id']}",
        "availability": "https://schema.org/InStock",
        "priceCurrency": "KRW",
    }
    if deal.get("price"):
        offer["price"] = str(deal["price"])
    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": deal.get("product_name") or "핫딜",
        "url": f"{SITE_URL}/deal/{deal['id']}",
        "offers": offer,
    }
    if deal.get("seller"):
        data["brand"] = {"@type": "Brand", "name": deal["seller"]}
    if deal.get("thumbnail_url"):
        data["image"] = deal["thumbnail_url"]
    crumbs = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "핫딜", "item": SITE_URL + "/"},
            {
                "@type": "ListItem",
                "position": 2,
                "name": deal.get("product_name") or "상세",
                "item": f"{SITE_URL}/deal/{deal['id']}",
            },
        ],
    }
    return {"@context": "https://schema.org", "@graph": [data, crumbs]}


async def _get_deal(deal_id: int, attach: bool = True) -> dict | None:
    cur = await _db().execute("SELECT * FROM deals WHERE id=?", (deal_id,))
    row = await cur.fetchone()
    if not row:
        return None
    deal = _clean_deal(dict(row))
    if attach:
        try:
            await _attach_sources(_db(), [deal])
        except Exception:
            deal.setdefault("sources", "")
            deal.setdefault("comments", 0)
            deal.setdefault("user_comments", 0)
    return deal


async def _similar_deals(deal: dict, limit: int = 6) -> list[dict]:
    category = (deal.get("category") or "").strip()
    if not category:
        return []
    cur = await _db().execute(
        """
        SELECT * FROM deals
        WHERE category=? AND id!=? AND IFNULL(status,'') != 'expired'
        ORDER BY IFNULL(score, 0) DESC, last_seen_at DESC, id DESC
        LIMIT ?
        """,
        (category, deal["id"], limit),
    )
    rows = [_clean_deal(dict(r)) for r in await cur.fetchall()]
    try:
        return await _attach_sources(_db(), rows)
    except Exception:
        return rows


async def _deal_posts(deal_id: int) -> list[dict]:
    cur = await _db().execute(
        """
        SELECT p.* FROM posts p
        JOIN deal_posts dp ON dp.post_id=p.id
        WHERE dp.deal_id=?
        ORDER BY COALESCE(p.posted_at, p.collected_at) DESC
        """,
        (deal_id,),
    )
    return [dict(r) for r in await cur.fetchall()]


def _pick_body_html(posts: list[dict]) -> tuple[str | None, str | None]:
    """Prefer the richest sanitized community body among linked posts."""
    from app.parse.sanitize_html import is_thin_body_html, strip_board_chrome

    best_html: str | None = None
    best_source: str | None = None
    best_key = (-1, -1)  # (not_thin, length)
    for row in posts or []:
        html = (strip_board_chrome(row.get("body_html")) or "").strip()
        if not html:
            continue
        key = (0 if is_thin_body_html(html) else 1, len(html))
        if key > best_key:
            best_html = html
            best_source = (row.get("source") or "").strip() or None
            best_key = key
    return best_html, best_source


async def _price_history(product_key: str) -> list[dict]:
    """딜 게시 가격 이력. 네이버 시드 행은 제외하고 커뮤니티 관측만 반환."""
    cur = await _db().execute(
        """
        SELECT observed_at, price, seller, source
        FROM price_points
        WHERE product_key=?
          AND IFNULL(source, '') != 'naver'
        ORDER BY observed_at
        """,
        (product_key,),
    )
    return [dict(r) for r in await cur.fetchall()]


def _norm_mall(name: str | None) -> str:
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


async def _community_market_compare(
    *,
    product_key: str,
    deal_price: int | None,
    deal_seller: str | None,
    deal_url: str | None,
) -> dict:
    """동일 product_key의 커뮤니티 관측을 판매처별 최저가로 묶는다."""
    if not product_key:
        return {
            "enabled": True,
            "mode": "community",
            "items": [],
            "note": "비교할 가격 이력이 아직 없습니다.",
            "fetched_at": None,
        }
    cur = await _db().execute(
        """
        SELECT
          COALESCE(NULLIF(TRIM(seller), ''), '기타') AS mall,
          MIN(price) AS price,
          COUNT(*) AS cnt,
          MAX(observed_at) AS last_seen
        FROM price_points
        WHERE product_key=?
          AND IFNULL(source, '') != 'naver'
        GROUP BY mall
        ORDER BY price ASC
        LIMIT 12
        """,
        (product_key,),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    items: list[dict] = []
    deal_norm = _norm_mall(deal_seller)
    if deal_price:
        label = f"이 딜 · {deal_seller}" if deal_seller else "이 딜 · 현재"
        items.append(
            {
                "mall": label,
                "title": label,
                "price": int(deal_price),
                "url": deal_url,
                "is_deal": True,
                "count": 1,
                "similarity": 1.0,
            }
        )
    for row in rows:
        mall = row.get("mall") or "기타"
        if deal_norm and _norm_mall(mall) == deal_norm:
            continue
        items.append(
            {
                "mall": mall,
                "title": mall,
                "price": int(row["price"]),
                "url": None,
                "is_deal": False,
                "count": int(row.get("cnt") or 0),
                "similarity": 1.0,
                "last_seen": row.get("last_seen"),
            }
        )
    items.sort(key=lambda x: (0 if x.get("is_deal") else 1, x.get("price") or 10**12))
    if not items:
        note = "비교할 가격 이력이 아직 없습니다."
    elif len(items) == 1:
        note = "다른 판매처 이력이 아직 적어, 현재 딜 가격만 표시합니다."
    else:
        note = "커뮤니티에 올라온 동일 상품의 판매처별 최저가입니다."
    return {
        "enabled": True,
        "mode": "community",
        "items": items,
        "note": note,
        "fetched_at": None,
    }


async def _distinct(column: str) -> list[str]:
    cur = await _db().execute(
        f"SELECT DISTINCT {column} AS v FROM deals WHERE {column} IS NOT NULL AND {column}!='' ORDER BY v"
    )
    return [r["v"] for r in await cur.fetchall()]


async def _category_counts() -> tuple[dict[str, int], int]:
    cur = await _db().execute("SELECT COUNT(*) AS c FROM deals")
    total = int((await cur.fetchone())["c"] or 0)
    cur = await _db().execute(
        """
        SELECT COALESCE(NULLIF(TRIM(category), ''), '기타') AS cat, COUNT(*) AS c
        FROM deals
        GROUP BY cat
        """
    )
    counts = {str(r["cat"]): int(r["c"] or 0) for r in await cur.fetchall()}
    return counts, total


async def _distinct_sources() -> list[str]:
    cur = await _db().execute("SELECT DISTINCT source AS v FROM posts ORDER BY v")
    return [r["v"] for r in await cur.fetchall()]
















