#!/usr/bin/env python
"""Drive the running app in a real browser and capture the four screens.

    .venv/bin/python scripts/shots.py

Writes PNGs to screenshots/. Uses the same Chromium the Playwright MCP uses, so
what lands here is what the MCP would have produced.

This doubles as the manual half of the M2 gate: `run-03-trace-mid-stream` is
taken, the page is then reloaded, and `run-04-trace-after-refresh` is taken from
the reloaded page. If the second shot has the full history, DB replay works.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8848"
OUT = Path(__file__).resolve().parents[1] / "screenshots"
VIEWPORT = {"width": 1440, "height": 900}


def start_fake_run() -> str:
    req = urllib.request.Request(BASE + "/api/dev/fake-run", method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())["run_id"]


def main() -> int:
    OUT.mkdir(exist_ok=True)
    shots: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport=VIEWPORT, device_scale_factor=2)

        def shot(name: str, full: bool = False) -> None:
            path = OUT / f"{name}.png"
            page.screenshot(path=str(path), full_page=full)
            shots.append(f"{name}.png")
            print(f"  captured {name}.png")

        # --- 1. Intake, empty ------------------------------------------------
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_timeout(1200)          # let the readiness LEDs resolve
        shot("01-intake")

        # --- 2. Intake, filled ------------------------------------------------
        page.click("#btn-sample")
        page.wait_for_timeout(400)
        shot("02-intake-filled")

        # --- 3. A live run: trace, assay, verdict ----------------------------
        run_id = start_fake_run()
        page.goto(f"{BASE}/?run={run_id}", wait_until="networkidle")
        page.wait_for_timeout(4500)          # mid-stream, phases still running
        shot("03-run-mid-stream")

        # The M2 manual gate: reload mid-stream, history must replay from SQLite.
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(2500)
        shot("04-run-after-refresh")

        # Let it finish so the assay and verdict panels are populated.
        page.wait_for_timeout(9000)
        shot("05-run-complete", full=True)

        # The signature element on its own.
        assay = page.query_selector(".assay")
        if assay:
            card = page.query_selector(".panels .bx-card")
            (card or assay).screenshot(path=str(OUT / "06-divergence-assay.png"))
            shots.append("06-divergence-assay.png")
            print("  captured 06-divergence-assay.png")
        else:
            print("  !! no .assay on the page — divergence panel did not render")

        # --- 4. Queue ---------------------------------------------------------
        page.click('[data-nav="queue"]')
        page.wait_for_timeout(900)
        shot("07-queue")

        # --- 5. Report --------------------------------------------------------
        page.goto(f"{BASE}/?run={run_id}", wait_until="networkidle")
        page.wait_for_timeout(1500)
        page.click("#btn-report")
        page.wait_for_timeout(1200)
        shot("08-report", full=True)

        # --- 6. Narrow viewport ------------------------------------------------
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(f"{BASE}/?run={run_id}", wait_until="networkidle")
        page.wait_for_timeout(1500)
        shot("09-run-1280")

        # --- measure: is the type scale actually closed? ----------------------
        audit = page.evaluate("""() => {
          const probe = document.createElement('span');
          probe.style.cssText = 'position:absolute;visibility:hidden';
          document.body.appendChild(probe);
          const toks = ['--bx-display','--bx-h1','--bx-h2','--bx-h3','--bx-lead','--bx-body',
                        '--bx-sm','--bx-xs','--bx-meta','--bx-meta-sm','--bx-fig','--bx-fig-lg'];
          const scale = new Set(toks.map(t => {
            probe.style.fontSize = `var(${t})`;
            return +parseFloat(getComputedStyle(probe).fontSize).toFixed(2);
          }));
          probe.remove();
          const off = new Set();
          document.querySelectorAll('body *').forEach(el => {
            if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) return;
            const fs = +parseFloat(getComputedStyle(el).fontSize).toFixed(2);
            if (!scale.has(fs)) off.add(fs + 'px ' + (el.className || el.tagName));
          });
          return { scale: [...scale].sort((a,b)=>a-b), offScale: [...off] };
        }""")
        print(f"\n  type scale in use: {audit['scale']}")
        print(f"  off-scale nodes:   {audit['offScale'] or 'none'}")

        errors = page.evaluate("() => window.__errs || []")
        browser.close()

    print(f"\nOK   {len(shots)} screenshot(s) in {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
