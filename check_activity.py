from playwright.sync_api import sync_playwright, TimeoutError
from pathlib import Path
import os
import time
import random
import json
import re
import pandas as pd
from datetime import datetime, timezone

# Use your actual Brave path by default (can override: BRAVE_PATH=... python check_activity.py)
BRAVE_PATH = os.environ.get("BRAVE_PATH", "/opt/brave.com/brave/brave")
USER_DATA_DIR = str((Path(__file__).parent / "brave_profile_ig").resolve())

OUTPUT_DIR = Path(__file__).parent / "output"
INPUT_CSV = OUTPUT_DIR / "following_usernames.csv"

OUT_CSV = OUTPUT_DIR / "inactive_report.csv"
OUT_XLSX = OUTPUT_DIR / "inactive_report.xlsx"
PROGRESS_CSV = OUTPUT_DIR / "inactive_report_progress.csv"

# Safety pacing (conservative)
SLOW_MO_MS = 350
BASE_DELAY = 4.0
JITTER = 1.5
LONG_PAUSE_EVERY = 15
LONG_PAUSE_SECONDS = 24

INACTIVE_DAYS = 90

# If Instagram stalls / rate-limits, cool down
STALL_BACKOFF_MIN_SECONDS = 8 * 60    # 8 minutes
STALL_BACKOFF_MAX_SECONDS = 18 * 60   # 18 minutes

def jitter_sleep(base: float, spread: float = 0.6):
    time.sleep(max(0.0, base + random.uniform(-spread, spread)))

def now_utc_date():
    return datetime.now(timezone.utc).date()

def parse_iso_datetime(value: str):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None

def load_input():
    if not INPUT_CSV.exists():
        raise FileNotFoundError(f"Missing input CSV: {INPUT_CSV}")
    df = pd.read_csv(INPUT_CSV)
    if "username" not in df.columns or "profile_url" not in df.columns:
        raise ValueError("Input CSV must have columns: username, profile_url")
    df["username"] = df["username"].astype(str)
    df["profile_url"] = df["profile_url"].astype(str)
    return df

def load_progress():
    if PROGRESS_CSV.exists():
        try:
            df = pd.read_csv(PROGRESS_CSV)
            if "username" in df.columns:
                df["username"] = df["username"].astype(str)
                return df
        except Exception:
            pass
    return pd.DataFrame(columns=[
        "username",
        "profile_url",
        "latest_post_date",
        "days_since_post",
        "inactive_90d",
        "is_private",
        "followers_count",
        "following_count",
        "follower_following_ratio",
        "followers_gt_following",
        "notes_errors",
    ])

def save_progress(df: pd.DataFrame):
    df.to_csv(PROGRESS_CSV, index=False)

def close_popups(page):
    try:
        page.keyboard.press("Escape")
        jitter_sleep(0.2, 0.1)
    except Exception:
        pass

def body_text_lower(page, timeout_ms=2500):
    try:
        return (page.locator("body").inner_text(timeout=timeout_ms) or "").lower()
    except Exception:
        return ""

def looks_rate_limited_or_stalled(page):
    """
    Conservative detector:
    - triggers cooldown only on explicit restriction/challenge text
    - or being redirected to login
    - does NOT cooldown just because the page is "sparse"
    """
    url = (page.url or "").lower()

    # If bounced to login, treat as a hard signal (session problem)
    if "instagram.com/accounts/login" in url:
        return True, "redirected to login (session/cookies issue)"

    t = body_text_lower(page, 2500)

    # Only explicit signals trigger cooldown
    signals = [
        "try again later",
        "we restrict certain activity",
        "please wait a few minutes",
        "challenge required",
        "confirm it's you",
        "suspicious activity",
        "something went wrong",
    ]
    if any(s in t for s in signals):
        return True, "explicit IG restriction/challenge message"

    # If the profile header exists and has any text, page is likely fine
    try:
        header = page.locator("header").first
        if header.count() > 0:
            htxt = (header.inner_text(timeout=1500) or "").strip()
            if len(htxt) > 0:
                return False, None
    except Exception:
        pass

    # Give the page a moment to settle and re-check header once
    time.sleep(3)
    try:
        header = page.locator("header").first
        if header.count() > 0:
            htxt = (header.inner_text(timeout=1500) or "").strip()
            if len(htxt) > 0:
                return False, None
    except Exception:
        pass

    # No explicit restriction text => do NOT cooldown
    return False, None

def cooldown_backoff(reason: str):
    wait_s = random.randint(STALL_BACKOFF_MIN_SECONDS, STALL_BACKOFF_MAX_SECONDS)
    mins = wait_s // 60
    print(f"\n⚠️  Detected stall/rate-limit ({reason}). Cooling down for ~{mins} minutes...\n")

    # Countdown
    remaining = wait_s
    while remaining > 0:
        m = remaining // 60
        s = remaining % 60
        print(f"\rCooldown remaining: {m:02d}:{s:02d}", end="", flush=True)
        time.sleep(1)
        remaining -= 1

    print("\nCooldown finished. Resuming...\n")


def detect_private_or_unavailable(page):
    t = body_text_lower(page, 2500)
    if "this account is private" in t:
        return True, "private account wall"
    if "sorry, this page isn't available" in t or "page isn't available" in t:
        return None, "page not available"
    if "content isn't available" in t:
        return None, "content not available"
    return False, None

# ---------- Followers / Following parsing ----------

def parse_count(text: str):
    """
    Parses counts like:
      "1,346", "12.3K", "4.1M", "987"
    Returns int or None.
    """
    if not text:
        return None
    s = text.strip().lower()
    s = s.replace(",", "").replace(" ", "")
    m = re.match(r"^([0-9]*\.?[0-9]+)([kmb])?$", s)
    if not m:
        # Sometimes strings look like "1,346followers" -> strip non-numerics
        s2 = re.sub(r"[^0-9kmb\.]", "", s)
        m = re.match(r"^([0-9]*\.?[0-9]+)([kmb])?$", s2)
        if not m:
            return None
    num = float(m.group(1))
    suffix = m.group(2)
    mult = 1
    if suffix == "k":
        mult = 1_000
    elif suffix == "m":
        mult = 1_000_000
    elif suffix == "b":
        mult = 1_000_000_000
    return int(num * mult)

def get_follow_counts(page):
    """
    Best-effort extraction from profile header:
    returns (followers:int|None, following:int|None, note:str|None)
    """
    try:
        # Most common: header ul li contains e.g. "1,346 followers"
        lis = page.locator("header section ul li")
        n = lis.count()
        if n >= 3:
            followers_text = lis.nth(1).inner_text(timeout=2000)
            following_text = lis.nth(2).inner_text(timeout=2000)

            # Extract first token numeric-ish
            followers_num = parse_count(re.findall(r"[0-9][0-9\.,]*\s*[kmbKMB]?", followers_text)[0].replace(" ", "")) \
                if re.findall(r"[0-9][0-9\.,]*\s*[kmbKMB]?", followers_text) else None
            following_num = parse_count(re.findall(r"[0-9][0-9\.,]*\s*[kmbKMB]?", following_text)[0].replace(" ", "")) \
                if re.findall(r"[0-9][0-9\.,]*\s*[kmbKMB]?", following_text) else None

            return followers_num, following_num, None
    except Exception:
        pass

    # Fallback: search visible text for "followers" and "following"
    try:
        t = page.locator("header").inner_text(timeout=2500).lower()
        # crude but works often
        m1 = re.search(r"([0-9][0-9\.,]*\s*[kmb]?)\s+followers", t)
        m2 = re.search(r"([0-9][0-9\.,]*\s*[kmb]?)\s+following", t)
        followers = parse_count(m1.group(1).replace(" ", "")) if m1 else None
        following = parse_count(m2.group(1).replace(" ", "")) if m2 else None
        return followers, following, None
    except Exception:
        return None, None, "could not parse followers/following"

# ---------- Post date extraction (improved) ----------

def extract_date_from_jsonld(page):
    """
    Try to read uploadDate/datePublished from JSON-LD.
    Returns YYYY-MM-DD or None.
    """
    scripts = page.locator("script[type='application/ld+json']")
    count = scripts.count()
    for i in range(min(count, 8)):
        try:
            raw = scripts.nth(i).inner_text(timeout=2000)
            if not raw:
                continue
            data = json.loads(raw)

            # Sometimes it's a list
            candidates = data if isinstance(data, list) else [data]
            for obj in candidates:
                if not isinstance(obj, dict):
                    continue
                # Common keys:
                for key in ("uploadDate", "datePublished"):
                    if key in obj and isinstance(obj[key], str):
                        dt = parse_iso_datetime(obj[key]) or parse_iso_datetime(obj[key] + "Z")
                        if dt:
                            return dt.date().isoformat()
                        # Sometimes it's just YYYY-MM-DD
                        if re.match(r"^\d{4}-\d{2}-\d{2}$", obj[key]):
                            return obj[key]
        except Exception:
            continue
    return None

def extract_date_from_time_tag(page):
    time_el = page.locator("time[datetime]").first
    try:
        time_el.wait_for(timeout=8000)
        dt_attr = time_el.get_attribute("datetime")
        if not dt_attr:
            return None
        dt = parse_iso_datetime(dt_attr)
        if not dt:
            return None
        return dt.date().isoformat()
    except Exception:
        return None

def extract_date_from_meta(page):
    # Fallback: some pages expose meta with timestamps; not always present
    for sel in [
        "meta[property='og:updated_time']",
        "meta[property='article:published_time']",
    ]:
        try:
            m = page.locator(sel).first
            if m.count() == 0:
                continue
            content = m.get_attribute("content")
            if not content:
                continue
            # Could be unix seconds or ISO
            if content.isdigit():
                dt = datetime.fromtimestamp(int(content), tz=timezone.utc)
                return dt.date().isoformat()
            dt = parse_iso_datetime(content)
            if dt:
                return dt.date().isoformat()
        except Exception:
            pass
    return None

def get_latest_post_date_via_first_post(page, profile_url):
    """
    Improved:
    - find first /p/ link on profile
    - open it directly with page.goto(post_url) (more reliable than overlay)
    - extract date via JSON-LD, then <time>, then meta
    - return (date_str, days_since, note)
    """
    t = body_text_lower(page, 2500)
    if "no posts yet" in t:
        return None, None, "no posts yet"

    post_link = page.locator("a[href*='/p/']").first
    try:
        post_link.wait_for(timeout=7000)
    except TimeoutError:
        return None, None, "no /p/ posts found (maybe reels-only or empty)"

    href = None
    try:
        href = post_link.get_attribute("href")
    except Exception:
        href = None
    if not href:
        return None, None, "could not read first post href"

    post_url = href if href.startswith("http") else f"https://www.instagram.com{href}"

    # Go to post page directly
    try:
        page.goto(post_url, wait_until="domcontentloaded", timeout=35000)
        jitter_sleep(1.2, 0.6)
        close_popups(page)
    except TimeoutError:
        return None, None, "timeout loading post page"

    # Try JSON-LD first (most reliable)
    date_str = extract_date_from_jsonld(page)
    if not date_str:
        date_str = extract_date_from_time_tag(page)
    if not date_str:
        date_str = extract_date_from_meta(page)

    # Return to profile page so the next iteration starts clean
    try:
        page.goto(profile_url, wait_until="domcontentloaded", timeout=35000)
        jitter_sleep(1.0, 0.5)
    except Exception:
        pass

    if not date_str:
        return None, None, "could not extract post date (jsonld/time/meta all missing)"

    # Compute days
    try:
        post_date = datetime.fromisoformat(date_str).date()
        days_since = (now_utc_date() - post_date).days
        return date_str, days_since, None
    except Exception:
        return None, None, f"bad date format extracted: {date_str}"

def process_one(page, username, profile_url):
    out = {
        "username": username,
        "profile_url": profile_url,
        "latest_post_date": None,
        "days_since_post": None,
        "inactive_90d": "unknown",
        "is_private": "unknown",
        "followers_count": None,
        "following_count": None,
        "follower_following_ratio": None,
        "followers_gt_following": "unknown",
        "notes_errors": "",
    }

    for attempt in range(1, 3):
        try:
            page.goto(profile_url, wait_until="domcontentloaded", timeout=35000)
            jitter_sleep(1.6, 0.7)
            close_popups(page)

            stalled, why = looks_rate_limited_or_stalled(page)
            if stalled:
                out["notes_errors"] = f"stall/rate-limit: {why}"
                cooldown_backoff(why)
                continue

            is_private, note = detect_private_or_unavailable(page)
            if is_private is True:
                out["is_private"] = True
                out["inactive_90d"] = "unknown"
                out["notes_errors"] = note or "private"
                # still try counts (sometimes visible even when private wall shows)
                followers, following, note_counts = get_follow_counts(page)
                out["followers_count"] = followers
                out["following_count"] = following
                if followers is not None and following is not None and following != 0:
                    out["follower_following_ratio"] = round(followers / following, 3)
                    out["followers_gt_following"] = bool(followers > following)
                return out
            elif is_private is False:
                out["is_private"] = False
            else:
                out["is_private"] = "unknown"
                if note:
                    out["notes_errors"] = note

            # follower/following counts
            followers, following, note_counts = get_follow_counts(page)
            out["followers_count"] = followers
            out["following_count"] = following
            if followers is not None and following is not None and following != 0:
                out["follower_following_ratio"] = round(followers / following, 3)
                out["followers_gt_following"] = bool(followers > following)
            else:
                out["followers_gt_following"] = "unknown"
                if note_counts:
                    out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + note_counts

            # No posts => inactive true (your rule)
            t = body_text_lower(page, 2500)
            if "no posts yet" in t:
                out["inactive_90d"] = True
                out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + "no posts yet"
                return out

            # Improved latest date extraction
            latest_date, days_since, note2 = get_latest_post_date_via_first_post(page, profile_url)

            if latest_date and days_since is not None:
                out["latest_post_date"] = latest_date
                out["days_since_post"] = int(days_since)
                out["inactive_90d"] = bool(days_since >= INACTIVE_DAYS)

                # add note if followers > following
                if out["followers_gt_following"] is True:
                    out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + "followers>following"
                return out

            out["inactive_90d"] = "unknown"
            if note2:
                out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + note2

            # add note if followers > following
            if out["followers_gt_following"] is True:
                out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + "followers>following"

            return out

        except TimeoutError:
            out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + "timeout loading profile"
            cooldown_backoff("timeout")
            continue
        except Exception as e:
            out["notes_errors"] = (out["notes_errors"] + "; " if out["notes_errors"] else "") + f"error: {type(e).__name__}"
            return out

    return out

def main():
    input_df = load_input()
    progress_df = load_progress()
    done_set = set(progress_df["username"].astype(str).tolist()) if len(progress_df) else set()

    to_do = input_df[~input_df["username"].isin(done_set)].copy()
    total = len(input_df)
    remaining = len(to_do)

    print(f"\nTotal in list: {total}")
    print(f"Already processed: {len(done_set)}")
    print(f"Remaining: {remaining}\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            executable_path=BRAVE_PATH,
            headless=False,
            slow_mo=SLOW_MO_MS,
            args=[
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-features=Translate",
                "--disable-background-networking",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
            ],
        )

        page = context.new_page()

        processed_this_run = 0
        for _, row in to_do.iterrows():
            username = str(row["username"])
            profile_url = str(row["profile_url"])

            processed_this_run += 1
            print(f"[{len(done_set)+processed_this_run}/{total}] Checking {username} ...")

            result = process_one(page, username, profile_url)

            progress_df = pd.concat([progress_df, pd.DataFrame([result])], ignore_index=True)
            save_progress(progress_df)

            if processed_this_run % LONG_PAUSE_EVERY == 0:
                print(f"Long pause {LONG_PAUSE_SECONDS}s ...")
                time.sleep(LONG_PAUSE_SECONDS)
            else:
                jitter_sleep(BASE_DELAY, JITTER)

        progress_df.to_csv(OUT_CSV, index=False)
        progress_df.to_excel(OUT_XLSX, index=False)

        print("\nDone.")
        print(f"Progress CSV: {PROGRESS_CSV}")
        print(f"Final CSV   : {OUT_CSV}")
        print(f"Final XLSX  : {OUT_XLSX}")

        input("\nPress Enter to close the browser...")
        context.close()

if __name__ == "__main__":
    main()
