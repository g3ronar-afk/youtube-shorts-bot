"""
Comment replies for the channel's videos (Shorts and long-form). Run from the repo root:
    python comments.py

WHY: a reply notifies the viewer, brings them back to the channel and shows YouTube that people are
talking under your videos. Returning viewers are what the channel lacks most (about 1.6%).

WHAT IT DOES (every few hours, see auto_comments.yml)
  1. lists the newest comments on ALL your videos (commentThreads.list, 1 quota unit);
  2. skips your own comments, comments you (or the bot) already answered, links, and old ones;
  3. ONE Gemini call per run reads up to 12 comments together with the video's title and idea and
     decides: reply / skip (spam, trolls, hate, gibberish) / flag (a person in real trouble: the
     bot never answers those, it lists them in the run summary for YOU to answer);
  4. every reply is checked again in code (no links, no 'subscribe', no invented personal
     stories, not a copy of an earlier reply) and posted with comments.insert (50 quota units);
  5. at most COMMENT_MAX_PER_RUN replies per run and COMMENT_MAX_PER_DAY per day, with a pause of
     20-75 seconds between replies, so it never looks like a spam burst.

NEEDS the token scope youtube.force-ssl (get_token.py now asks for it): re-run get_token.py once and
replace the YOUTUBE_CREDENTIALS secret. Without it the run stops with a clear message.

Environment (all optional)
  DRY_RUN=true               show the replies in the log / run summary, post nothing
  COMMENT_MAX_PER_RUN        default 6
  COMMENT_MAX_PER_DAY        default 30
  COMMENT_MAX_AGE_DAYS       default 7 (older comments are left alone)
  COMMENT_DELAY              'min-max' seconds between replies, default 20-75
"""
import os
import re
import sys
import json
import time
import random
import datetime
from pathlib import Path

import main as core

log = core.log

STATE_FILE = Path(os.environ.get("COMMENTS_STATE", "comments_state.json"))
MAX_PER_RUN = int(os.environ.get("COMMENT_MAX_PER_RUN", "6") or 6)
MAX_PER_DAY = int(os.environ.get("COMMENT_MAX_PER_DAY", "30") or 30)
MAX_AGE_DAYS = float(os.environ.get("COMMENT_MAX_AGE_DAYS", "7") or 7)
BATCH = 12
_d = (os.environ.get("COMMENT_DELAY", "20-75") or "20-75").split("-")
REPLY_DELAY = (float(_d[0]), float(_d[-1]))
FORBIDDEN_IN_REPLY = re.compile(
    r"(https?:|www\.|\.com\b|\bsubscrib|\bfollow (me|us|the channel)\b|\bmy channel\b|\blink in\b|"
    r"\bcheck out\b|\bas an ai\b|\blanguage model\b|#\w|"
    r"\bi (went|have been|'ve been|was) (through|there|in the same)\b|\bi've been there\b|"
    r"\bsame thing happened to me\b|\bmy (ex|mother|father|boss|husband|wife)\b)", re.I)
LINK_IN_COMMENT = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|net|org|io|co|ly)\b)", re.I)
_rng = random.Random()


# ---------------------------------------------------------------- state
def load_state():
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(st, dict):
            st.setdefault("replied", {}); st.setdefault("skipped", {}); st.setdefault("recent", [])
            st.setdefault("day", ""); st.setdefault("day_count", 0)
            return st
    except Exception:
        pass
    return {"replied": {}, "skipped": {}, "recent": [], "day": "", "day_count": 0}


def save_state(st):
    for key in ("replied", "skipped"):
        items = sorted(st[key].items(), key=lambda kv: kv[1])[-800:]
        st[key] = dict(items)
    st["recent"] = st["recent"][-60:]
    STATE_FILE.write_text(json.dumps(st, indent=1, ensure_ascii=False), encoding="utf-8")


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def video_context():
    """video_id -> {title, idea}: what each video was about, so replies fit the video."""
    ctx = {}
    for path in (core.HISTORY_FILE, core.LONGFORM_FILE):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            continue
        for h in data if isinstance(data, list) else []:
            vid = h.get("video_id")
            if vid:
                words = str(h.get("script") or h.get("description") or "").split()
                ctx[vid] = {"title": h.get("title", ""), "idea": " ".join(words[:45])}
    return ctx


# ---------------------------------------------------------------- YouTube reads
def channel_id_of(youtube):
    resp = youtube.channels().list(part="id", mine=True).execute()
    return resp["items"][0]["id"]


def _author_id(snippet):
    return ((snippet.get("authorChannelId") or {}).get("value")) or ""


def fetch_threads(youtube, channel_id, pages=2):
    """Newest top-level comments on every video of the channel, normalised."""
    out, token = [], None
    for _ in range(pages):
        req = youtube.commentThreads().list(
            part="snippet,replies", allThreadsRelatedToChannelId=channel_id, order="time",
            maxResults=50, textFormat="plainText", **({"pageToken": token} if token else {}))
        resp = req.execute()
        for it in resp.get("items", []):
            top = it["snippet"]["topLevelComment"]
            sn = top["snippet"]
            total = int(it["snippet"].get("totalReplyCount", 0) or 0)
            replies = (it.get("replies") or {}).get("comments", [])
            owner = any(_author_id(r["snippet"]) == channel_id for r in replies)
            out.append({"id": top["id"], "video_id": sn.get("videoId", it["snippet"].get("videoId", "")),
                        "author_id": _author_id(sn), "author": sn.get("authorDisplayName", ""),
                        "text": str(sn.get("textOriginal") or sn.get("textDisplay") or "").strip(),
                        "published": sn.get("publishedAt", ""), "total_replies": total,
                        "owner_replied": owner, "loaded_replies": len(replies)})
        token = resp.get("nextPageToken")
        if not token:
            break
    return out


def owner_already_replied(youtube, channel_id, thread):
    """Replies are only partly included in a thread; fetch them when there may be more."""
    if thread["owner_replied"]:
        return True
    if thread["total_replies"] == 0 or thread["loaded_replies"] >= thread["total_replies"]:
        return False
    resp = youtube.comments().list(part="snippet", parentId=thread["id"], maxResults=100).execute()
    return any(_author_id(c["snippet"]) == channel_id for c in resp.get("items", []))


def _age_days(published):
    d = core._parse_date(published)
    return (now_utc() - d).total_seconds() / 86400 if d else 999.0


def pick_candidates(youtube, channel_id, threads, state):
    """Comments that still need an answer, newest first (max BATCH)."""
    out = []
    for t in sorted(threads, key=lambda x: x["published"], reverse=True):
        if t["id"] in state["replied"] or t["id"] in state["skipped"]:
            continue
        if not t["author_id"] or t["author_id"] == channel_id or not t["text"]:
            continue
        if _age_days(t["published"]) > MAX_AGE_DAYS:
            continue
        if LINK_IN_COMMENT.search(t["text"]):
            state["skipped"][t["id"]] = now_utc().isoformat(timespec="seconds")   # links = spam/promo, no LLM call
            continue
        if owner_already_replied(youtube, channel_id, t):
            state["replied"][t["id"]] = now_utc().isoformat(timespec="seconds")
            continue
        out.append(t)
        if len(out) >= BATCH:
            break
    return out


# ---------------------------------------------------------------- the writing agent
def prompt_replies(items, ctx):
    blocks = []
    for t in items:
        c = ctx.get(t["video_id"], {})
        blocks.append({"id": t["id"], "video_title": c.get("title", ""), "video_idea": c.get("idea", ""),
                       "comment": t["text"][:400]})
    return (
        "You answer comments on the YouTube channel 'Unbreakable Armored Mind' (psychology of narcissistic "
        "manipulation and Stoic resilience). Voice: calm, warm, direct, short. The channel is run by an "
        "automated team, so you never pretend to have lived the same thing.\n\n"
        "For EACH comment choose one action:\n"
        "- \"reply\": a genuine comment, question, story or praise.\n"
        "- \"skip\": spam, ads, links, trolling, insults, gibberish, a bare emoji, or something with "
        "nothing to answer.\n"
        "- \"flag\": the person describes real danger, abuse happening now, self-harm, a crisis, or asks "
        "for personal medical/legal/therapy advice. NEVER answer these yourself; a human will.\n\n"
        "RULES FOR EVERY REPLY:\n"
        "1. 1 or 2 short sentences, 40 words at most. Answer the SPECIFIC thing they said. A question gets a "
        "practical one-sentence answer based on the video idea. A story gets a concrete acknowledgement of "
        "that detail. Praise gets a short thanks plus one useful thought, never only 'thanks for watching'.\n"
        "2. Reply in the commenter's language.\n"
        "3. No links, no hashtags, no 'subscribe/like/follow', no 'as an AI'.\n"
        "4. Never claim personal experience ('I went through this', 'my ex'). No diagnosis of anyone, no "
        "medical/legal/therapy claims, never tell someone to confront a dangerous person.\n"
        "5. At most one emoji, never first. Do not begin two replies with the same word. Avoid clich\u00e9s "
        "('Great point', 'Exactly', 'Thanks for sharing', 'Stay strong').\n"
        "6. Make each reply different in shape and wording from the others.\n\n"
        "COMMENTS (JSON):\n" + json.dumps(blocks, ensure_ascii=False) + "\n\n"
        "Return ONLY valid JSON: {\"replies\": [{\"id\": \"<comment id>\", \"action\": "
        "\"reply|skip|flag\", \"reply\": \"<text, empty unless action is reply>\"}]}"
    )


def _words(s):
    return set(re.findall(r"[a-z\u00c0-\uffff']+", s.lower()))


def clean_reply(text, recent):
    """The reply text if it passes every check, else None."""
    raw = str(text or "")
    if FORBIDDEN_IN_REPLY.search(raw):                    # checked before clean_text strips '#' and links
        return None
    t = core.clean_text(raw).strip().strip('"').strip()
    n = len(t.split())
    if n < 3 or n > 60 or len(t) > 340:
        return None
    if FORBIDDEN_IN_REPLY.search(t):
        return None
    wa = _words(t)
    first3 = " ".join(t.lower().split()[:3])
    for old in recent[-40:]:
        wb = _words(old)
        if wa and wb and len(wa & wb) / len(wa | wb) >= 0.5:
            return None
    for old in recent[-8:]:
        if " ".join(old.lower().split()[:3]) == first3:
            return None
    return t


def write_replies(items, ctx):
    """{comment_id: (action, text)} from one Gemini call. Never raises except QuotaExhausted."""
    try:
        data = core.extract_json(core.call_gemini(prompt_replies(items, ctx), 0.8))
    except core.QuotaExhausted:
        raise
    except Exception as e:
        log(f"[Comments] writer unavailable ({str(e)[:100]}); nothing posted this run")
        return {}
    rows = data.get("replies") if isinstance(data, dict) else data
    out = {}
    for r in rows or []:
        if isinstance(r, dict) and r.get("id") and r.get("action") in ("reply", "skip", "flag"):
            out[str(r["id"])] = (r["action"], str(r.get("reply") or ""))
    return out


# ---------------------------------------------------------------- posting
def post_reply(youtube, parent_id, text):
    youtube.comments().insert(
        part="snippet", body={"snippet": {"parentId": parent_id, "textOriginal": text}}).execute()


def _http_info(e):
    status = getattr(getattr(e, "resp", None), "status", None)
    body = ""
    try:
        body = (e.content.decode("utf-8", "ignore") if isinstance(e.content, bytes) else str(e.content))
    except Exception:
        body = str(e)
    return status, body


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or not lines:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("### Comment replies\n" + "\n".join(lines) + "\n")
    except OSError:
        pass


def run():
    dry = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    if not core.YOUTUBE_CREDENTIALS_JSON:
        raise RuntimeError("YOUTUBE_CREDENTIALS secret is missing")
    youtube = core.get_youtube()
    channel_id = channel_id_of(youtube)
    state = load_state()
    today = now_utc().strftime("%Y-%m-%d")
    if state["day"] != today:
        state["day"], state["day_count"] = today, 0
    budget = min(MAX_PER_RUN, MAX_PER_DAY - state["day_count"])
    lines = []
    if budget <= 0:
        log(f"[Comments] daily limit reached ({MAX_PER_DAY}); nothing to do")
        return
    threads = fetch_threads(youtube, channel_id)
    items = pick_candidates(youtube, channel_id, threads, state)
    log(f"[Comments] {len(threads)} recent comments, {len(items)} waiting for an answer")
    if not items:
        if not dry:
            save_state(state)
        return
    decisions = write_replies(items, video_context())
    posted = 0
    for t in items:
        action, text = decisions.get(t["id"], (None, ""))
        stamp = now_utc().isoformat(timespec="seconds")
        if action is None:
            continue                                             # not decided: look again next run
        if action == "skip":
            state["skipped"][t["id"]] = stamp
            continue
        if action == "flag":
            state["skipped"][t["id"]] = stamp
            lines.append(f"- **Needs YOU** (not answered by the bot): https://www.youtube.com/watch?v={t['video_id']}&lc={t['id']}"
                         f" - \"{t['text'][:140]}\"")
            log(f"[Comments] flagged for a human: {t['text'][:70]!r}")
            continue
        reply = clean_reply(text, state["recent"])
        if not reply:
            log(f"[Comments] reply for {t['id']} rejected by the checks; will retry next run")
            continue
        if posted >= budget:
            break
        if dry:
            log(f"[Comments] DRY RUN reply to {t['text'][:60]!r}: {reply}")
            lines.append(f"- (dry run) {t['text'][:80]!r} -> {reply}")
            state["recent"].append(reply)
            posted += 1
            continue
        try:
            post_reply(youtube, t["id"], reply)
        except core.HttpError as e:
            status, body = _http_info(e)
            if status == 403 and ("insufficient" in body.lower() or "forbidden" in body.lower() and "scope" in body.lower()):
                raise NeedsNewToken("The YouTube token cannot post comments yet. Run get_token.py again "
                                   "(it now asks for youtube.force-ssl) and replace the YOUTUBE_CREDENTIALS secret.")
            if status in (403, 429) and ("quota" in body.lower() or "ratelimit" in body.lower()):
                log("[Comments] YouTube quota reached; stopping for today")
                lines.append("- Stopped: YouTube API quota reached.")
                break
            log(f"[Comments] could not reply to {t['id']} ({status}); skipping it")
            state["skipped"][t["id"]] = stamp
            continue
        state["replied"][t["id"]] = stamp
        state["recent"].append(reply)
        state["day_count"] += 1
        posted += 1
        lines.append(f"- replied to {t['text'][:80]!r}: {reply}")
        log(f"[Comments] replied to {t['text'][:60]!r}: {reply}")
        if posted < budget:
            time.sleep(_rng.uniform(*REPLY_DELAY))
    log(f"[Comments] {'would post' if dry else 'posted'} {posted} replies")
    summary(lines or ["- nothing to answer"])
    if not dry:
        save_state(state)


class NeedsNewToken(RuntimeError):
    """The saved token predates the comment scope. Not a crash: one clear warning instead of a red run every 4 hours."""


if __name__ == "__main__":
    try:
        run()
    except NeedsNewToken as exc:
        log(f"::warning title=Comment replies are waiting for a new token::{exc}")
        summary([f"- **Waiting for you (one time):** {exc}"])
        sys.exit(0)
    except core.QuotaExhausted as exc:
        log(f"STOPPED: {exc}")
        summary([f"- Stopped: {exc}"])
        sys.exit(1)
    except Exception as exc:
        log(f"FATAL: {exc}")
        summary([f"- FATAL: {exc}"])
        raise
