"""
Channel optimizer: a small agent that looks at the channel's real numbers every few hours and acts on them.

Run from the repo root (next to main.py):  python optimizer.py      (the workflow auto_optimize.yml does it)

WHAT IT DOES, EVERY RUN (each part is best-effort: one failing never stops the others, nothing here can
break an upload, and it only EDITS metadata - it never deletes anything)
  1. READS   views + likes (Data API) and engaged views / average % watched / subscribers (Analytics API) of the
             bot's newest Shorts.  "Engaged views / views" = the share of views that got past the opening
             seconds, i.e. the closest the API gets to Studio's "viewed vs swiped away".
  2. PUBLISH Long-form videos the bot uploaded that are still private/unlisted are made PUBLIC (once per video,
             only while the repo Variable LONGFORM_PRIVACY is public). If YouTube refuses because the API project
             is not audited, the report says so (no API call can lift that lock).
  3. RESCUE  A Short that is 1-5 days old and far below what the channel's older Shorts reached gets a fresh
             title and fresh niche hashtags (Gemini + the hashtag scan of main.py). Once per video, at most one
             per run and three per day, the old title is kept in optimizer.json so it can be restored.
             A bet, not a guarantee: the video file itself cannot be changed after upload, so a weak opening
             can only be fixed in the NEXT videos (main.py learns from the same numbers before each Short).
  4. REPORTS A table in the GitHub run summary (views, stayed past the opening, average watched, subscribers),
             which TOPICS pull views (the bot steers the next videos with it), a long-form table (views, average
             watched, subscribers and - when the YouTube Reporting API is switched on - impressions and CTR),
             the trend against a week ago and every action taken.

Environment: YOUTUBE_CREDENTIALS, GEMINI_API_KEY (same secrets as the other workflows), DRY_RUN=true (report only),
OPTIMIZE=0 (switch the whole agent off), OPTIMIZE_RESCUE=0 (no title/hashtag edits), LONGFORM_PRIVACY.
State file: optimizer.json (committed by the workflow).
"""
import os
import re
import sys
import json
import time
import datetime
import statistics
from pathlib import Path

import main as core

log = core.log

STATE_FILE = Path("optimizer.json")
LONGFORM_FILE = Path("longform.json")


def _on(name, default="1"):
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off")


DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes", "on")
OPTIMIZE_ON = _on("OPTIMIZE")
RESCUE_ON = _on("OPTIMIZE_RESCUE")
LONG_PRIVACY = os.environ.get("LONGFORM_PRIVACY", "public").strip().lower() or "public"

RESCUE_PER_RUN = 1                 # titles/hashtags changed per run
RESCUE_PER_DAY = 3                 # ... and per rolling 24 hours
MIN_AGE_H, MAX_AGE_H = 24, 120     # a Short is judged from 1 day old and rescued until it is 5 days old
BASELINE_AGE_H, BASELINE_MIN_N = 120, 5   # the yardstick = Shorts older than 5 days (at least 5 of them)
UNDER = 0.5                        # "far below": under half of what the yardstick says it should have by now
PUBLISH_RETRY_DAYS = 7             # a video YouTube would not publish is retried after this many days


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


# ============================================================
# state
# ============================================================
def load_state(path=None):
    empty = {"rescued": {}, "public": {}, "snapshots": [], "actions": []}
    try:
        data = json.loads(Path(path or STATE_FILE).read_text(encoding="utf-8"))
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty
    for k, v in empty.items():
        if not isinstance(data.get(k), type(v)):
            data[k] = v
    return data


def save_state(state, path=None):
    state["snapshots"] = state["snapshots"][-60:]
    state["actions"] = state["actions"][-80:]
    Path(path or STATE_FILE).write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def load_long(path=None):
    try:
        data = json.loads(Path(path or LONGFORM_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def age_hours(entry, now=None):
    d = core._parse_date(entry.get("date"))
    return ((now or now_utc()) - d).total_seconds() / 3600.0 if d else None


# ============================================================
# 1. which Shorts are lagging
# ============================================================
def shorts_baseline(history, now=None):
    """Median views of the bot's Shorts that are old enough to be finished (None if there are too few)."""
    old = [h["views"] for h in history
           if isinstance(h.get("views"), int) and (age_hours(h, now) or 0) >= BASELINE_AGE_H]
    return statistics.median(old) if len(old) >= BASELINE_MIN_N else None


def expected_views(baseline, age_h):
    """What a typical Short has by this age: about 55% after one day, 80% after two, 100% from day three."""
    return baseline * min(1.0, 0.35 + age_h / 110.0)


def rescue_candidates(history, state, now=None):
    """Lagging Shorts, worst first: [(entry, views / expected)]. [] without a yardstick."""
    now = now or now_utc()
    base = shorts_baseline(history, now)
    if not base:
        return []
    out = []
    for h in history:
        vid = h.get("video_id")
        a = age_hours(h, now)
        if not vid or a is None or not (MIN_AGE_H <= a <= MAX_AGE_H) or vid in state["rescued"]:
            continue
        if not isinstance(h.get("views"), int):
            continue
        ratio = h["views"] / max(1.0, expected_views(base, a))
        if ratio < UNDER:
            out.append((h, ratio))
    out.sort(key=lambda x: x[1])
    return out


def rescues_last_day(state, now=None):
    now = now or now_utc()
    n = 0
    for r in state["rescued"].values():
        d = core._parse_date(r.get("at"))
        if d and (now - d).total_seconds() < 86400:
            n += 1
    return n


# ============================================================
# 2. rescue: new title + niche hashtags for a lagging Short
# ============================================================
def prompt_new_title(entry, ratio):
    sr = entry.get("series_part")
    return (
        "You rewrite the TITLE of one YouTube Short that is getting far fewer views than the channel's other Shorts "
        "(about narcissistic manipulation and Stoic resilience).\n\n"
        f"CURRENT TITLE: {entry.get('title')}\nOPENING LINE: {entry.get('hook') or ''}\n"
        f"WHAT IT SAYS: {str(entry.get('script') or '')[:500]}\n"
        f"TARGET SEARCH (what viewers type): {entry.get('target_search') or '(unknown)'}\n"
        f"It has {entry.get('views')} views, about {ratio * 100:.0f}% of what it should have by now.\n\n"
        "Write ONE new title:\n"
        "- 35 to 60 characters, plain English, sentence case, no emojis, no hashtags, no quotation marks\n"
        "- names ONE concrete situation the viewer lives through, or the specific payoff, in the viewer's own words\n"
        "- uses the target search words naturally if they fit\n"
        "- starts with DIFFERENT words than the current title and does not just reorder it\n"
        "- is TRUE to what the video says: no invented claims, no 'guaranteed', no fake urgency\n"
        + (f"- do NOT write 'Part {sr}' (it is added for you)\n" if sr else "")
        + 'Return ONLY valid JSON: {"title": "..."}')


def new_title_for(entry, ratio):
    """A replacement title from Gemini, or None (any problem, or nothing better)."""
    try:
        data = core.extract_json(core.call_gemini(prompt_new_title(entry, ratio), temperature=0.9))
        t = core.clean_text(core._strip_hashtags(str((data or {}).get("title", "")))).strip(' ."\'')
    except Exception as e:                                    # includes QuotaExhausted
        log(f"[Rescue] no new title ({str(e)[:100]})")
        return None
    t = re.sub(r"(?i)\s*\(?\bpart\s*\d+\b\)?\s*$", "", t).strip(" -:,")
    old = str(entry.get("title") or "")
    sr = entry.get("series_part")
    if sr:
        old = re.sub(r"(?i)\s*\(?\bpart\s*\d+\b\)?\s*$", "", old).strip()
    if not (25 <= len(t) <= 70) or t.lower() == old.lower() or "#" in t:
        return None
    if sr:
        t += f" (Part {sr})"
    return t[:100]


def split_hashtag_line(desc):
    """(text before the hashtag line, hashtags on it, text after). The hashtag line is the last line made only of
    #tags; no such line -> (desc, [], "")."""
    lines = (desc or "").split("\n")
    for i in range(len(lines) - 1, -1, -1):
        toks = lines[i].split()
        if toks and all(t.startswith("#") and len(t) > 1 for t in toks):
            return "\n".join(lines[:i]).rstrip(), [t[1:].lower() for t in toks], "\n".join(lines[i + 1:])
        if toks:
            break
    return desc or "", [], ""


def retag_description(desc, picks, topic=""):
    """Put the fresh hashtags first (then the old ones), keep the video's topic tag, 4 + #shorts at most."""
    before, old, after = split_hashtag_line(desc)
    tags = []
    for t in ([topic] if topic else []) + list(picks) + old:
        t = re.sub(r"[^a-z0-9]", "", str(t).lower())
        if t and t != "shorts" and t not in tags:
            tags.append(t)
    line = " ".join("#" + t for t in tags[:4] + ["shorts"])
    return ((before.rstrip() + "\n\n") if before.strip() else "") + line + (("\n" + after) if after.strip() else "")


def rescue_video(youtube, entry, ratio, state, now=None, dry=False):
    """Fresh title + fresh hashtags for one lagging Short. Returns a one-line description of what changed
    (or None when nothing was changed). Never raises."""
    now = now or now_utc()
    vid = entry["video_id"]
    try:
        sn = (youtube.videos().list(part="snippet", id=vid).execute().get("items") or [{}])[0].get("snippet")
        if not sn or not sn.get("title"):
            log(f"[Rescue] {vid}: snippet not readable, skipped")
            return None
        post = {"title": entry.get("title"), "target_search": entry.get("target_search"),
                "script": entry.get("script"), "hook": entry.get("hook")}
        merged = core.merge_scans([core.scan_niche_hashtags(youtube, q, False) for q in core.trend_queries(post)]) \
            if core.TRENDS_ON else {}
        picks = core.pick_trend_hashtags(post, merged, k=3) if merged else []
        title = new_title_for(entry, ratio)
        new_desc = retag_description(sn.get("description", ""), picks, core.topic_hashtag(post)) if picks else None
        if not title and not new_desc:
            log(f"[Rescue] {vid}: nothing better found, left as it is")
            state["rescued"][vid] = {"at": now.isoformat(timespec="seconds"), "views_at": entry.get("views"),
                                     "changed": False}
            return None
        changes = []
        if title:
            changes.append(f"title '{sn['title']}' -> '{title}'")
        if new_desc and new_desc != sn.get("description"):
            changes.append("hashtags " + " ".join("#" + t for t in picks))
        if not changes:
            return None
        text = f"{vid}: " + "; ".join(changes)
        if dry:
            log(f"[Rescue] DRY RUN, would change {text}")
            return text
        body = {"id": vid, "snippet": {
            "title": (title or sn["title"])[:100], "description": new_desc or sn.get("description", ""),
            "categoryId": sn.get("categoryId", "27"), "tags": sn.get("tags", [])}}
        for k in ("defaultLanguage", "defaultAudioLanguage"):
            if sn.get(k):
                body["snippet"][k] = sn[k]
        youtube.videos().update(part="snippet", body=body).execute()
        state["rescued"][vid] = {"at": now.isoformat(timespec="seconds"), "views_at": entry.get("views"),
                                 "old_title": sn["title"], "new_title": title or sn["title"], "tags": picks,
                                 "ratio": round(ratio, 2), "changed": True}
        log(f"[Rescue] changed {text}")
        return text
    except core.HttpError as e:
        log(f"[Rescue] {vid}: YouTube refused ({core._err_text(e)})")
    except Exception as e:
        log(f"[Rescue] {vid}: skipped ({str(e)[:120]})")
    return None


def run_rescues(youtube, history, state, now=None, dry=False):
    if not RESCUE_ON:
        return []
    now = now or now_utc()
    room = min(RESCUE_PER_RUN, RESCUE_PER_DAY - rescues_last_day(state, now))
    if room <= 0:
        return []
    done = []
    for entry, ratio in rescue_candidates(history, state, now):
        if len(done) >= room:
            break
        res = rescue_video(youtube, entry, ratio, state, now, dry)
        if res:
            done.append(res)
    return done


# ============================================================
# 3. long-form videos must be public
# ============================================================
def run_publish_check(youtube, long_history, state, now=None, dry=False):
    """Make the bot's own long-form uploads public (only while LONGFORM_PRIVACY is public). Each video is
    settled once ('ok'/'fixed'); a locked one is retried after PUBLISH_RETRY_DAYS. Returns report lines."""
    if LONG_PRIVACY != "public":
        return []
    now = now or now_utc()
    notes = []
    for e in long_history[-15:]:
        vid = e.get("video_id")
        if not vid:
            continue
        prev = state["public"].get(vid)
        if prev and prev.get("state") in ("ok", "fixed"):
            continue
        d = core._parse_date((prev or {}).get("at"))
        if prev and prev.get("state") in ("locked", "failed") and d and (now - d).days < PUBLISH_RETRY_DAYS:
            continue
        state_name, text = core.verify_published(youtube, vid, "public", fix=not dry)
        if dry and state_name == "locked":
            text = "it is not public (a real run would make it public)"
        if state_name == "unknown":
            log(f"[Publish] {vid}: {text}")
            continue
        if not dry:
            state["public"][vid] = {"state": state_name, "at": now.isoformat(timespec="seconds")}
        if state_name != "ok":
            notes.append(f"{e.get('title') or vid}: {state_name} - {text}")
            log(f"[Publish] {vid}: {state_name.upper()}: {text}")
    return notes


# ============================================================
# 4b. long-form numbers: views / watched (Analytics API) and impressions / CTR (Reporting API)
# ============================================================
REACH_REPORT = "channel_reach_basic_a1"      # YouTube Reporting API: video_thumbnail_impressions + ..._ctr
REACH_REPORTS_MAX = 35                       # daily files read per run


def long_rows(youtube, long_history, last=5):
    """Fresh stats for the newest long-form videos (copies: longform.json is never written here)."""
    rows = [dict(e) for e in long_history if e.get("video_id")][-last:]
    if rows:
        core.refresh_stats(youtube, rows)
        core.refresh_retention(rows, quiet=True)
    return rows


def get_reporting():
    """(YouTube Reporting API service, authorised HTTP session) - same token as everything else."""
    from google.auth.transport.requests import AuthorizedSession
    creds = core._credentials()
    return (core.build("youtubereporting", "v1", credentials=creds, cache_discovery=False),
            AuthorizedSession(creds))


def parse_reach_csv(text, wanted):
    """{video_id: [impressions, impressions x ctr]} summed from one daily reach report (CSV text). The CTR column
    is read as a fraction unless a value above 1 shows that it is a percentage."""
    import csv
    import io
    rows = list(csv.DictReader(io.StringIO(text or "")))
    if not rows or "video_id" not in rows[0] or "video_thumbnail_impressions" not in rows[0]:
        return {}, False
    has_ctr = "video_thumbnail_impressions_ctr" in rows[0]
    out, pct = {}, False
    for r in rows:
        vid = r.get("video_id")
        if vid not in wanted:
            continue
        try:
            impr = float(r.get("video_thumbnail_impressions") or 0)
            ctr = float(r.get("video_thumbnail_impressions_ctr") or 0) if has_ctr else 0.0
        except ValueError:
            continue
        pct = pct or ctr > 1.0
        o = out.setdefault(vid, [0.0, 0.0])
        o[0] += impr
        o[1] += impr * ctr
    return out, pct


def fetch_reach(video_ids, dry=False, service=None, session=None):
    """({video_id: {'impressions', 'ctr' (fraction)}}, status). status: ok | api_off | created | pending | dry | error:<text>.
    The first run creates the reporting job (YouTube then prepares the files; the first ones take about a day).
    Never raises."""
    wanted = set(video_ids)
    if not wanted:
        return {}, "ok"
    try:
        if service is None:
            service, session = get_reporting()
        jobs = service.jobs().list().execute().get("jobs", [])
        job = next((j for j in jobs if j.get("reportTypeId") == REACH_REPORT), None)
        if not job:
            if dry:
                return {}, "dry"
            service.jobs().create(body={"reportTypeId": REACH_REPORT, "name": "reach and CTR (channel bot)"}).execute()
            return {}, "created"
        reports = service.jobs().reports().list(jobId=job["id"]).execute().get("reports", [])
        reports.sort(key=lambda r: r.get("startTime", ""), reverse=True)
        total, any_pct = {}, False
        for r in reports[:REACH_REPORTS_MAX]:
            if not r.get("downloadUrl"):
                continue
            resp = session.get(r["downloadUrl"], timeout=60)
            if getattr(resp, "status_code", 200) != 200:
                continue
            part, pct = parse_reach_csv(resp.text, wanted)
            any_pct = any_pct or pct
            for vid, (impr, weighted) in part.items():
                t = total.setdefault(vid, [0.0, 0.0])
                t[0] += impr
                t[1] += weighted
        if not total:
            return {}, "pending"
        out = {}
        for vid, (impr, weighted) in total.items():
            ctr = (weighted / impr) if impr else None
            if ctr is not None and any_pct:
                ctr /= 100.0
            out[vid] = {"impressions": int(impr), "ctr": ctr}
        return out, "ok"
    except core.HttpError as e:
        body = str(getattr(e, "content", b"")).lower()
        if e.resp.status in (401, 403) and ("not been used" in body or "accessnotconfigured" in body or "disabled" in body):
            return {}, "api_off"
        if e.resp.status in (401, 403):
            return {}, "error:the token cannot read the Reporting API (run get_token.py again)"
        return {}, f"error:{core._err_text(e)}"
    except Exception as e:
        return {}, f"error:{str(e)[:100]}"


REACH_NOTES = {
    "api_off": "CTR/impressions are off: enable **YouTube Reporting API** in Google Cloud (APIs & Services > Library), "
               "the same way you enabled the Analytics API. The bot then creates the report job by itself.",
    "created": "CTR/impressions: the bot just created the report job. YouTube needs about a day to prepare the first files; "
               "the numbers appear in a later report.",
    "pending": "CTR/impressions: the report job exists but YouTube has not delivered files with these videos yet (normal in the first 1-2 days).",
    "dry": "CTR/impressions: the report job does not exist yet (a real run creates it; a dry run changes nothing).",
}


def long_report_lines(rows, reach, reach_status, state, now):
    if not rows:
        return []
    L = ["", "**Long-form**", "",
         "| Video | age | views | impressions | CTR | avg watched | avg duration | subs | public? |", "|---|---|---|---|---|---|---|---|---|"]
    for e in rows[::-1]:
        a = age_hours(e, now)
        r = reach.get(e["video_id"]) or {}
        ctr = r.get("ctr")
        ctr_txt = "-" if ctr is None else f"{ctr * 100:.1f}%" + (" (low)" if ctr < 0.02 and (r.get("impressions") or 0) >= 300 else "")
        avd = e.get("avd")
        L.append(f"| [{(e.get('title') or e['video_id']).replace('|', '/')[:46]}](https://youtu.be/{e['video_id']}) | "
                 f"{'-' if a is None else (str(round(a / 24, 1)) + ' d')} | {e.get('views', '-')} | "
                 f"{r.get('impressions', '-')} | {ctr_txt} | "
                 f"{('-' if e.get('avp') is None else str(round(e['avp'])) + '%')} | "
                 f"{('-' if not avd else f'{int(avd // 60)}:{int(avd % 60):02d}')} | {e.get('subs', '-')} | "
                 f"{state['public'].get(e['video_id'], {}).get('state', 'not checked yet')} |")
    note = REACH_NOTES.get(reach_status)
    if note:
        L += ["", f"_{note}_"]
    elif reach_status.startswith("error:"):
        L += ["", f"_CTR/impressions could not be read ({reach_status[6:]})._"]
    elif reach_status == "ok":
        L += ["", "_A CTR under about 2% with 300+ impressions (my rule of thumb, not a YouTube rule) points at the title or "
                  "thumbnail rather than at the video itself._"]
    return L


# ============================================================
# 4. the report
# ============================================================
def take_snapshot(history, state, now=None):
    """One line per day: how the newest Shorts did (the trend the report compares)."""
    now = now or now_utc()
    today = now.date().isoformat()
    sm = core.swipe_summary(history)
    aged = core.aged_entries(history)[-14:]
    if not aged:
        return None
    snap = {"date": today, "views": statistics.median(h["views"] for h in aged), "n": len(aged),
            "stayed": round(sm["stayed"], 3) if sm else None,
            "avp": round(sm["avp"], 1) if sm and sm["avp"] is not None else None}
    state["snapshots"] = [s for s in state["snapshots"] if s.get("date") != today] + [snap]
    return snap


def snapshot_a_week_ago(state, now=None):
    now = now or now_utc()
    target = (now - datetime.timedelta(days=7)).date()
    best = None
    for s in state["snapshots"]:
        try:
            d = datetime.date.fromisoformat(s["date"])
        except Exception:
            continue
        if d <= target and (best is None or d > best[0]):
            best = (d, s)
    return best[1] if best else None


def _pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def topic_report_lines(history):
    st = core.topic_stats(history)
    if not st:
        return []
    tb = core.topic_bonus(history)
    L = ["", "**Topics** (views corrected for age; the bot steers the next videos with this)", "",
         "| Topic | videos | typical views | stay score (0-100: share past the opening averaged with % watched) | steering |", "|---|---|---|---|---|"]
    for t, v in sorted(st.items(), key=lambda x: -x[1]["views"]):
        b = tb.get(t)
        steer = "not enough data" if b is None else ("more of it" if b > 0.1 else "less of it" if b < -0.1 else "neutral")
        stay = "-" if v["stay"] is None else f"{v['stay']:.0f}"
        L.append(f"| {core.TOPIC_LABELS.get(t, t)} | {v['n']} | {v['views']:.0f} | {stay} | {steer} |")
    if not core.TOPIC_LEARN:
        L.append("\n_TOPIC_LEARN=0: the steering is switched off._")
    return L


def _group_stats(rows):
    """rows = history entries -> dict(n, views, stay, subs_per_k, subs, tot_views) or None when empty."""
    if not rows:
        return None
    views = [(h.get("a_views") or h.get("views") or 0) for h in rows]
    stays = [core.stay_score(h) for h in rows if core.stay_score(h) is not None]
    tot_v = sum(views)
    subs = sum(h.get("subs") or 0 for h in rows)
    return {"n": len(rows), "views": statistics.median(views), "stay": statistics.mean(stays) if stays else None,
            "subs": subs, "tot_views": tot_v, "subs_per_k": (1000.0 * subs / tot_v) if tot_v else None}


def _fmt_group(name, g):
    if not g:
        return "| " + name + " | 0 | - | - | - |"
    stay = "-" if g["stay"] is None else "%.0f" % g["stay"]
    spk = "-" if g["subs_per_k"] is None else "%.1f" % g["subs_per_k"]
    return "| %s | %d | %.0f | %s | %s (%d subs) |" % (name, g["n"], g["views"], stay, spk, g["subs"])


def experiment_report_lines(history, min_each=4):
    """The two tests Studio's review started: Short length (deep vs std) and the spoken end CTA."""
    aged = [h for h in core.aged_entries(history) if h.get("len_mode")]
    L = []
    if not aged:
        if core.DEEP_START > 0 or core.SPOKEN_CTA_SHARE > 0:
            L += ["", "**Tests running** (length and spoken end line): no tested Short has Analytics data yet - "
                      "the first numbers appear about 2 days after the first tested Short is posted."]
        return L
    # ---- length test
    by = {m: [h for h in aged if h.get("len_mode") == m] for m in ("deep", "std", "list")}
    L += ["", "**Length test** (deep = 100-125 words, about 40 s; std = 34-56 words; list = numbered list)", "",
          "| Kind | videos | typical views | stay score (0-100) | subs per 1,000 views |", "|---|---|---|---|---|"]
    for m, label in (("deep", "deep (about 40 s)"), ("std", "short (about 15-20 s)"), ("list", "numbered list (about 50 s)")):
        L.append(_fmt_group(label, _group_stats(by[m])))
    gd, gs = _group_stats(by["deep"]), _group_stats(by["std"])
    share = core.deep_share(history)
    if core.DEEP_START <= 0:
        L.append("\n_DEEP_SHARE=0: the length test is off, every non-list Short is short._")
    elif gd and gs and gd["n"] >= min_each and gs["n"] >= min_each and gd["stay"] is not None and gs["stay"] is not None:
        d = gd["stay"] - gs["stay"]
        verdict = ("deep Shorts hold viewers better" if d >= 4 else
                   "deep Shorts hold viewers worse" if d <= -4 else "no clear difference yet")
        L.append(f"\nResult so far: {verdict} (stay score {d:+.0f} points). The bot now writes **{share * 100:.0f}%** of "
                 "its non-list Shorts deep.")
    else:
        L.append(f"\nCollecting data: it needs {min_each} Shorts of each kind with stats before it changes the share "
                 f"(now {share * 100:.0f}% deep).")
    # ---- spoken CTA test: only Shorts that END on a mic-drop are comparable
    mic = [h for h in aged if h.get("ending") == "mic_drop"]
    with_c = [h for h in mic if h.get("spoken_cta")]
    without = [h for h in mic if not h.get("spoken_cta")]
    if core.SPOKEN_CTA_SHARE > 0 or with_c:
        L += ["", "**Spoken end line test** (Shorts that end on a mic-drop, with vs without 'Follow if ...')", "",
              "| Kind | videos | typical views | stay score (0-100) | subs per 1,000 views |", "|---|---|---|---|---|",
              _fmt_group("with spoken follow line", _group_stats(with_c)),
              _fmt_group("without", _group_stats(without))]
        gw, gn = _group_stats(with_c), _group_stats(without)
        if gw and gn and gw["n"] >= 6 and gn["n"] >= 6 and gw["subs_per_k"] is not None and gn["subs_per_k"] is not None:
            L.append(f"\nResult so far: {gw['subs_per_k'] - gn['subs_per_k']:+.1f} subs per 1,000 views with the line. "
                     "(Subscriber counts are small, so treat a gap under 1-2 as noise.)")
        else:
            L.append("\nCollecting data: it needs 6 Shorts with and 6 without the line before the comparison means anything.")
        if core.SPOKEN_CTA_SHARE <= 0:
            L.append("\n_SPOKEN_CTA=0: no new Shorts get the spoken line._")
    return L


def build_report(history, long_history, state, actions, publish_notes, now=None, dry=False,
                 long_stats=None, reach=None, reach_status=""):
    now = now or now_utc()
    L = [f"### Channel agent report ({now.strftime('%Y-%m-%d %H:%M')} UTC){' - DRY RUN, nothing was changed' if dry else ''}"]
    snap = take_snapshot(history, state, now)
    sm = core.swipe_summary(history)
    if snap:
        line = (f"- Newest {snap['n']} Shorts: median **{snap['views']:.0f} views**"
                + (f" | **{_pct(snap['stayed'])} got past the opening** ({_pct(1 - snap['stayed'])} swiped away)"
                   if snap["stayed"] is not None else " | swipe data not available yet (needs the Analytics token)")
                + (f" | average watched {snap['avp']:.0f}%" if snap["avp"] is not None else ""))
        L.append(line)
        old = snapshot_a_week_ago(state, now)
        if old and old.get("stayed") is not None and snap["stayed"] is not None:
            dv = snap["views"] - old["views"]
            ds = (snap["stayed"] - old["stayed"]) * 100
            L.append(f"- Versus a week ago ({old['date']}): median views {dv:+.0f}, stayed past the opening {ds:+.1f} points")
    else:
        L.append("- Not enough Shorts with stats yet.")
    rows = [h for h in history if h.get("video_id")][-12:][::-1]
    if rows:
        L += ["", "| Short | age | views | stayed past opening | avg watched | subs | note |", "|---|---|---|---|---|---|---|"]
        for h in rows:
            a = age_hours(h, now)
            r = state["rescued"].get(h["video_id"], {})
            note = ""
            if r.get("changed"):
                gained = (h.get("views") or 0) - (r.get("views_at") or 0)
                note = f"retitled, {gained:+d} views since"
            title = (h.get("title") or h["video_id"]).replace("|", "/")[:48]
            L.append(f"| [{title}](https://youtu.be/{h['video_id']}) | {'-' if a is None else f'{a:.0f} h'} | "
                     f"{h.get('views', '-')} | {_pct(h.get('eng_ratio'))} | "
                     f"{('-' if h.get('avp') is None else str(round(h['avp'])) + '%')} | {h.get('subs', '-')} | {note} |")
    bf = core.format_stay(history)
    hb = core.hook_type_bonus(history)
    learn = []
    if bf:
        learn.append("formats that keep viewers watching: "
                     + ", ".join(f"{k} ({v:.0f})" for k, v in sorted(bf.items(), key=lambda x: -x[1])[:3]))
    if hb:
        learn.append("hook types: " + ", ".join(f"{k} {v:+.1f}" for k, v in sorted(hb.items(), key=lambda x: -x[1])))
    if learn:
        L += ["", "**What the bot has learned so far** (it picks the next videos with this): " + " | ".join(learn)]
    elif sm is None:
        L += ["", "**Learning:** not enough Analytics data yet. The bot needs about 8 Shorts with at least 100 views each."]
    L += topic_report_lines(history)
    L += experiment_report_lines(history)
    if actions or publish_notes:
        L += ["", "**Actions this run**"]
        L += [f"- {a}" for a in actions] + [f"- Long-form: {n}" for n in publish_notes]
    else:
        L += ["", "**Actions this run:** none needed."]
    longs = [e for e in long_history if e.get("video_id")][-3:]
    if long_stats:
        L += long_report_lines(long_stats, reach or {}, reach_status, state, now)
    elif longs:
        L += ["", "Long-form: " + "; ".join(
            f"[{(e.get('title') or e['video_id'])[:40]}](https://youtu.be/{e['video_id']}) "
            f"({state['public'].get(e['video_id'], {}).get('state', 'not checked yet')})" for e in longs)]
    L += ["", "_Limits: YouTube's API has no 'swiped away' number; the percentage above is engaged views divided by views. "
              "A title/hashtag edit cannot change the video itself, so weak openings are fixed in the next videos._"]
    return "\n".join(L) + "\n"


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


# ============================================================
# main
# ============================================================
def main():
    if not OPTIMIZE_ON:
        log("[Optimizer] switched off (OPTIMIZE=0)")
        return 0
    if not core.YOUTUBE_CREDENTIALS_JSON:
        log("[Optimizer] YOUTUBE_CREDENTIALS secret is missing - nothing to do")
        return 0
    try:
        youtube = core.get_youtube()
    except Exception as e:
        log(f"[Optimizer] YouTube sign-in failed: {str(e)[:140]}")
        return 1
    state = load_state()
    history = core.load_history()
    long_history = load_long()
    log(f"[Optimizer] {len(history)} Shorts and {len(long_history)} long-form videos in the history"
        + (" (DRY RUN)" if DRY_RUN else ""))

    core.refresh_stats(youtube, history)                   # in memory only: history.json belongs to the Short run
    core.refresh_retention(history)

    actions, publish_notes = [], []
    try:
        publish_notes = run_publish_check(youtube, long_history, state, dry=DRY_RUN)
    except Exception as e:
        log(f"[Optimizer] publish check failed: {str(e)[:120]}")
    try:
        actions = run_rescues(youtube, history, state, dry=DRY_RUN)
    except Exception as e:
        log(f"[Optimizer] rescue failed: {str(e)[:120]}")
    stamp = now_utc().isoformat(timespec="minutes")
    if not DRY_RUN:
        state["actions"] += [{"at": stamp, "what": a} for a in actions]
        state["actions"] += [{"at": stamp, "what": "long-form: " + n} for n in publish_notes]

    lrows, reach, reach_status = [], {}, ""
    try:
        lrows = long_rows(youtube, long_history)
        reach, reach_status = fetch_reach([e["video_id"] for e in lrows], dry=DRY_RUN)
        if reach_status not in ("ok", "created", "pending", "dry"):
            log(f"[Reach] {reach_status}")
    except Exception as e:
        log(f"[Optimizer] long-form numbers failed: {str(e)[:120]}")

    write_summary(build_report(history, long_history, state, actions, publish_notes, dry=DRY_RUN,
                               long_stats=lrows, reach=reach, reach_status=reach_status))
    if not DRY_RUN:
        save_state(state)
    log("[Optimizer] done")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                                   # the optimizer is a bonus: report, do not crash loudly
        log(f"FATAL: {exc}")
        raise
