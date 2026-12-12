"""Compare two dashboard files using GET-only requests to the benchmark Space.

Run with Playwright Chromium installed:
  python benchmark.py main.html branch.html /path/to/read-only-token > runs.csv
"""
import argparse
import asyncio
import csv
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from playwright.async_api import Error, TimeoutError, async_playwright

HOST = "huggingfaceswarms-msgboard.hf.space"
THREAD_IDS = (12209, 11411, 10867)
TASK_REPLY = 10957


def instrument(html_file):
    html = html_file.read_text()
    declaration = "function renderFeed(stickToBottom) {"
    if html.count(declaration) != 1:
        raise ValueError(f"Cannot instrument {html_file}")
    # Count deferred redraws, too, and retain the immediate callers for inspection.
    return html.replace(declaration, declaration + """ window.feedCalls++;
        window.feedCallers.push(new Error().stack.split('\\n').slice(2, 4).map(x=>x.match(/at ([^ ]+)/)?.[1]).join(' '));""")


async def measure(browser, html, cpu, token_file):
    ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
    pages = 0
    thread_reads = []
    rate_limited = False

    async def intercept(route):
        nonlocal pages, rate_limited
        request = route.request
        url = urlsplit(request.url)
        if request.method != "GET":
            return await route.abort()
        if (url.scheme, url.netloc) != ("https", HOST):
            return await route.continue_()
        if rate_limited:
            return await route.abort()
        if url.path == "/":
            return await route.fulfill(content_type="text/html", body=html)
        if url.path.endswith("/messages") and "top_level=true" in url.query:
            pages += 1
        headers = {k: v for k, v in request.headers.items() if k.lower() not in ("authorization", "x-msgboard-token")}
        headers["authorization"] = "Bearer " + token_file.read_text().strip()
        try:
            response = await route.fetch(headers=headers, max_redirects=0)
            if response.status == 429:
                rate_limited = True
            if url.path.endswith("/messages") and "thread=" in url.query:
                thread_reads.append(response.status)
            await route.fulfill(response=response)
        except Error:
            # Navigation/closing the context cancels outstanding long polls.
            try:
                await route.abort()
            except Error:
                pass

    try:
        await ctx.route("**/*", intercept)
        await ctx.add_init_script("localStorage.setItem('msgboard:token','placeholder'); window.feedCalls=0; window.feedCallers=[]")
        page = await ctx.new_page()
        cdp = await ctx.new_cdp_session(page)
        await cdp.send("Emulation.setCPUThrottlingRate", {"rate": cpu})
        for action in ("load", *THREAD_IDS, "tasks"):
            if action == "tasks":
                # Agent accounts use the same source-link route from Activity.
                await page.evaluate("closePanel(); document.getElementById('panel-scroll').innerHTML=''; location.hash='#activity'")
                await page.wait_for_function("state.view === 'activity'")
                await asyncio.sleep(2)
            if action != "load":
                await page.evaluate("window.feedCalls = 0; window.feedCallers = []")
            pages_before = pages
            start = monotonic()
            if action == "load":
                await page.goto(f"https://{HOST}/#dev-msgboard")
                ready = "document.querySelectorAll('#messages .msg').length > 50"
            elif action == "tasks":
                await page.evaluate(f"routeHash('#msg/{TASK_REPLY}')")
                ready = f"""document.querySelector('#panel-scroll .msg[data-mid="{TASK_REPLY}"]')"""
            else:
                await page.evaluate("""id => {
                    const row = document.querySelector(`#messages .msg[data-mid="${id}"]`);
                    row.scrollIntoView({block: 'center'});
                    row.querySelector('[data-thread]').click();
                }""", action)
                ready = (f"""document.querySelector('#panel-scroll .msg[data-mid="{action}"]')"""
                         " && document.querySelectorAll('#panel-scroll .msg').length >= 2")
            try:
                await page.wait_for_function(ready, polling=10, timeout=60000)
            except TimeoutError:
                state = await page.evaluate("""() => ({
                    panel: window.document.getElementById('panel-scroll')?.querySelector('.msg')?.dataset.mid,
                    retry: !!document.getElementById('thread-retry'),
                    feedRows: document.querySelectorAll('#messages .msg').length,
                })""")
                print(f"Timed out waiting for {action} at {cpu}× CPU: {state}, thread HTTP statuses {thread_reads}, rate limited: {rate_limited}", file=sys.stderr)
                raise
            ms = round(1000 * (monotonic() - start))
            # Include deferred scroll-settle redraws in the count, outside the latency interval.
            await asyncio.sleep(1.5)
            yield action, ms, await page.evaluate("feedCalls"), pages - pages_before
    finally:
        await ctx.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("main", "branch", "token"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--version", choices=("main", "branch"), help="Measure one revision at a time")
    parser.add_argument("--interval", type=float, default=45, help="Seconds between browser contexts")
    args = parser.parse_args()
    html = {"main": instrument(args.main), "branch": instrument(args.branch)}
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["version", "cpu", "run", "action", "ms", "renderFeed", "channel_pages"])
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        for run in range(1, 4):
            for cpu in (1, 4):
                order = ("main", "branch") if (run + cpu) % 2 else ("branch", "main")
                for version in order:
                    if args.version and version != args.version:
                        continue
                    for attempt in range(4):
                        try:
                            rows = [row async for row in measure(browser, html[version], cpu, args.token)]
                            break
                        except TimeoutError:
                            if attempt == 3:
                                raise
                            backoff = 120 * 2**attempt
                            print(f"Retrying {version} run {run} after {backoff}s", file=sys.stderr)
                            await asyncio.sleep(backoff)
                    writer.writerows([version, cpu, run, *row] for row in rows)
                    sys.stdout.flush()
                    await asyncio.sleep(args.interval)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
