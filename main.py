from playwright.sync_api import sync_playwright, TimeoutError
import os
from pathlib import Path
import time
import random
import pandas as pd

BRAVE_PATH = os.environ.get("BRAVE_PATH", "/usr/bin/brave-browser")
USER_DATA_DIR = str((Path(__file__).parent / "brave_profile_ig").resolve())

OUTPUT_DIR = Path(__file__).parent / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

SLOW_MO_MS = 250

def jitter_sleep(base: float, spread: float = 0.4):
    """Sleep base +/- spread seconds."""
    time.sleep(max(0.0, base + random.uniform(-spread, spread)))

def open_profile_and_following(page):
    page.goto("https://www.instagram.com/", wait_until="domcontentloaded")
    jitter_sleep(2)

    # Close any popups
    try:
        page.keyboard.press("Escape")
        jitter_sleep(0.2, 0.1)
    except Exception:
        pass

    # Try open profile
    clicked = False
    for selector in [
        "a:has-text('Profile')",
        "a[role='link']:has-text('Profile')",
    ]:
        try:
            page.locator(selector).first.click(timeout=3000)
            clicked = True
            break
        except Exception:
            pass

    if not clicked:
        print("MANUAL: Click your Profile in Instagram (left sidebar), then come back here.")
        input("Press Enter once you're on your profile page...")

    jitter_sleep(2)

    # Open following modal
    opened = False
    for selector in [
        "a[href$='/following/']",
        "a[href*='/following/']",
        "a:has-text('following')",
        "button:has-text('following')",
    ]:
        try:
            page.locator(selector).first.click(timeout=3000)
            opened = True
            break
        except Exception:
            pass

    if not opened:
        print("MANUAL: Click the 'following' number on your profile header to open the list.")
        input("Press Enter once the Following list is open...")

    jitter_sleep(2)

def find_following_scroll_container(page):
    """
    The following list is a modal with an internal scrollable container.
    We locate a scrollable div inside the dialog.
    """
    dialog = page.locator("div[role='dialog']").first
    dialog.wait_for(timeout=10000)

    # Heuristic: find a descendant div with overflow scroll and a sizeable height.
    # In practice, the scrollable container is often the first div inside the dialog that can be scrolled.
    candidates = dialog.locator("div")
    count = candidates.count()
    for i in range(min(count, 50)):
        el = candidates.nth(i)
        try:
            box = el.bounding_box()
            if not box or box["height"] < 200:
                continue
            # Check if scrollHeight > clientHeight via JS
            scrollable = el.evaluate("(node) => node.scrollHeight > node.clientHeight + 50")
            if scrollable:
                return el
        except Exception:
            continue

    # Fallback: scroll the dialog itself
    return dialog

def collect_visible_user_rows(page):
    """
    Collect visible usernames in the following modal.
    We look for links like /username/ inside the dialog.
    """
    dialog = page.locator("div[role='dialog']").first
    links = dialog.locator("a[href^='\\/'][href$='\\/']")  # /username/
    items = []
    n = links.count()
    for i in range(n):
        href = links.nth(i).get_attribute("href")
        if not href:
            continue
        # Filter out non-user paths
        if href.startswith(("/explore/", "/p/", "/reels/", "/accounts/", "/direct/", "/stories/")):
            continue
        # href looks like "/username/"
        username = href.strip("/").split("/")[0]
        if username:
            items.append((username, f"https://www.instagram.com/{username}/"))
    return items

def dedupe_preserve_order(pairs):
    seen = set()
    out = []
    for u, url in pairs:
        if u in seen:
            continue
        seen.add(u)
        out.append((u, url))
    return out

def main():
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            executable_path=BRAVE_PATH,
            headless=False,
            slow_mo=SLOW_MO_MS,
            args=["--no-first-run", "--no-default-browser-check"],
        )
        page = context.new_page()

        open_profile_and_following(page)
        scroll_container = find_following_scroll_container(page)

        target_count = 700  # your estimate; used only as a progress expectation
        results = []

        print("\nCollecting usernames from Following list (slow + safe)...")
        last_count = 0
        stagnant_rounds = 0

        # We'll scroll until we stop getting new usernames for several rounds.
        for step in range(1, 300):  # hard cap to avoid infinite loops
            visible = collect_visible_user_rows(page)
            results.extend(visible)
            results = dedupe_preserve_order(results)

            if len(results) == last_count:
                stagnant_rounds += 1
            else:
                stagnant_rounds = 0
                last_count = len(results)

            print(f"Step {step:03d}: collected {len(results)} usernames")

            # Stop if we've clearly plateaued
            if stagnant_rounds >= 8:
                print("No new usernames after several scrolls — assuming end of list.")
                break

            # If we hit your expected ballpark, we can also stop (optional)
            if len(results) >= target_count:
                print("Reached expected count — stopping.")
                break

            # Scroll the container down
            try:
                scroll_container.evaluate("(node) => { node.scrollTop = node.scrollTop + node.clientHeight * 0.9; }")
            except Exception:
                # fallback: page scroll
                page.mouse.wheel(0, 800)

            jitter_sleep(1.0, 0.5)

        # Write outputs (only the first two columns for now)
        df = pd.DataFrame(results, columns=["username", "profile_url"])
        csv_path = OUTPUT_DIR / "following_usernames.csv"
        xlsx_path = OUTPUT_DIR / "following_usernames.xlsx"
        df.to_csv(csv_path, index=False)
        df.to_excel(xlsx_path, index=False)

        print("\nSaved:")
        print(f"  CSV : {csv_path}")
        print(f"  XLSX: {xlsx_path}")

        input("\nPress Enter to close the browser...")
        context.close()

if __name__ == "__main__":
    main()
