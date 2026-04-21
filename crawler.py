"""Зеркало сайта на Playwright.

Сохраняет оригинальные тела HTTP-ответов (а не пост-рендер DOM) и кладёт их
по тем же путям, что и на сайте: site/<host>/<path>. Благодаря этому SPA
корректно бутстрапится при локальной отдаче (см. serve.py).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
from collections import deque
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse

from playwright.async_api import BrowserContext, Page, Response, async_playwright


CLICK_SELECTORS = [
    "button:not([disabled])",
    "[role=button]",
    "[aria-expanded=false]",
    "details:not([open]) > summary",
    "[data-toggle]",
    ".accordion__trigger",
    ".accordion-button.collapsed",
    ".load-more, .show-more, .more-btn",
    "a[href='#']",
]

# текст кнопок, на которые точно не стоит кликать: авторизация, оплата, деструктив
SKIP_CLICK_TEXT = re.compile(
    r"(войти|login|sign\s*in|sign\s*up|регистр|logout|выйти|подписаться|subscribe|"
    r"купить|buy|checkout|оформить|donate|пожертвовать|удалить|delete)",
    re.I,
)


def normalize_url(url: str) -> str:
    url, _ = urldefrag(url)
    p = urlparse(url)
    return urlunparse(p._replace(fragment=""))


def host_dir(url: str) -> str:
    return urlparse(url).netloc.replace(":", "_")


def resource_path(url: str, out_root: Path) -> Path:
    """Локальный путь под URL с сохранением исходной структуры.

    site/<host>/<path>. Для каталогов — index.html. Query-строка кодируется
    в суффикс имени, но до расширения, чтобы сервер отдавал правильный MIME.
    """
    p = urlparse(url)
    host = p.netloc.replace(":", "_")
    path = p.path or "/"
    if path.endswith("/"):
        path += "index.html"
    if p.query:
        qh = hashlib.md5(p.query.encode()).hexdigest()[:8]
        base, ext = os.path.splitext(path)
        path = f"{base}__{qh}{ext}"
    # чистим потенциально опасные символы в именах файлов на Windows
    safe = re.sub(r"[^A-Za-z0-9_./-]", "_", path).lstrip("/")
    return out_root / host / safe


class Mirror:
    def __init__(self, start_url: str, out_dir: Path, max_pages: int, same_host_only: bool):
        self.start_url = normalize_url(start_url)
        self.start_host = urlparse(self.start_url).netloc
        self.out_dir = out_dir
        self.max_pages = max_pages
        self.same_host_only = same_host_only
        self.queue: deque[str] = deque([self.start_url])
        self.seen_pages: set[str] = {self.start_url}
        self.saved: set[str] = set()

    def is_internal(self, url: str) -> bool:
        host = urlparse(url).netloc
        if not host:
            return True
        if self.same_host_only:
            return host == self.start_host
        return host.endswith(self.start_host.split(":")[0])

    async def save_response(self, resp: Response) -> None:
        try:
            if resp.status >= 400 or resp.request.method != "GET":
                return
            url = normalize_url(resp.url)
            if url in self.saved:
                return
            # кросс-доменные запросы тоже сохраняем — иначе шрифты/CDN-скрипты отвалятся
            body = await resp.body()
            local = resource_path(url, self.out_dir)
            # для документа без расширения (роут вида /about) добавим .html, чтобы сервер
            # не отдавал его как application/octet-stream
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if not local.suffix and ctype == "text/html":
                local = local.with_suffix(".html")
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(body)
            self.saved.add(url)
        except Exception as e:
            # тихо пропускаем: body() может упасть для уже закрытых ответов
            _ = e

    async def click_expanders(self, page: Page, rounds: int = 3) -> None:
        for _ in range(rounds):
            clicked = 0
            for sel in CLICK_SELECTORS:
                try:
                    elements = await page.query_selector_all(sel)
                except Exception:
                    continue
                for el in elements[:50]:
                    try:
                        if not await el.is_visible():
                            continue
                        txt = await el.inner_text()
                        if txt and SKIP_CLICK_TEXT.search(txt[:120]):
                            continue
                        await el.scroll_into_view_if_needed(timeout=1000)
                        await el.click(timeout=1500, delay=20)
                        clicked += 1
                        await page.wait_for_timeout(150)
                    except Exception:
                        continue
            # докручиваем до низа — без этого lazy-load часто не триггерится
            try:
                await page.evaluate(
                    "async () => { for (let y=0; y<document.body.scrollHeight; y+=400)"
                    "{ window.scrollTo(0,y); await new Promise(r=>setTimeout(r,80)); } }"
                )
            except Exception:
                pass
            if clicked == 0:
                break

    async def extract_links(self, page: Page, base_url: str) -> list[str]:
        try:
            hrefs = await page.eval_on_selector_all(
                "a[href]", "els => els.map(e => e.getAttribute('href'))"
            )
        except Exception:
            hrefs = []
        out = []
        for h in hrefs:
            if not h or h.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            absu = normalize_url(urljoin(base_url, h))
            if urlparse(absu).scheme not in ("http", "https"):
                continue
            if not self.is_internal(absu):
                continue
            out.append(absu)
        return out

    async def crawl_one(self, context: BrowserContext, url: str) -> None:
        page = await context.new_page()
        page.on("response", lambda r: asyncio.create_task(self.save_response(r)))
        try:
            print(f"[+] GET {url}")
            await page.goto(url, wait_until="networkidle", timeout=45000)
        except Exception as e:
            print(f"    ! goto failed: {e}")
            await page.close()
            return
        await self.click_expanders(page)
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        links = await self.extract_links(page, normalize_url(page.url))
        # дадим ещё чуть-чуть времени, чтобы дослать отложенные XHR
        await page.wait_for_timeout(400)
        await page.close()

        for lk in links:
            if lk in self.seen_pages or len(self.seen_pages) >= self.max_pages:
                continue
            self.seen_pages.add(lk)
            self.queue.append(lk)

    async def run(self, headless: bool) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36"
                ),
                viewport={"width": 1440, "height": 900},
                ignore_https_errors=True,
            )
            while self.queue and len(self.seen_pages) <= self.max_pages:
                url = self.queue.popleft()
                try:
                    await self.crawl_one(context, url)
                except Exception as e:
                    print(f"    ! error on {url}: {e}")
            await context.close()
            await browser.close()

        root = self.out_dir / host_dir(self.start_url)
        print(f"\n[done] pages visited: {len(self.seen_pages)}, files saved: {len(self.saved)}")
        print(f"[done] root:  {root.resolve()}")
        print(f"[done] serve: python serve.py \"{root}\"")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", help="Стартовый URL")
    ap.add_argument("--out", default="./site", help="Куда сохранять (папка)")
    ap.add_argument("--max-pages", type=int, default=30, help="Лимит страниц")
    ap.add_argument("--any-subdomain", action="store_true", help="Разрешить поддомены")
    ap.add_argument("--headless", action="store_true", help="Без окна браузера")
    args = ap.parse_args()
    mirror = Mirror(
        start_url=args.url,
        out_dir=Path(args.out),
        max_pages=args.max_pages,
        same_host_only=not args.any_subdomain,
    )
    asyncio.run(mirror.run(headless=args.headless))


if __name__ == "__main__":
    main()
