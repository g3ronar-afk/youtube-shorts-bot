"""
Auto YouTube Shorts pipeline - v4.

v4 (from the channel's own Studio data: the 55-87 s numbered-list Shorts - "4 Stages of Narcissistic
Abuse", "7 Ways Narcissists Punish You" - brought the most subscribers and watch time):
  * New "numbered_list" format: a 55-80 s countdown ("Number one ... Number five"), now the most
    likely format. On screen: item counter badge (1/5, 2/5 ...), a progress bar, a forced cut at
    every item, and the call-to-action at the very end.
  * The old 10-20 s formats stay (they still earn views); the bot keeps measuring which wins.
  * REMOVED: links in Shorts descriptions and the "LINK IN DESCRIPTION" overlay. YouTube makes URLs
    in Shorts descriptions/comments NON-clickable. The only working Shorts -> long-form bridge is the
    "Related video" setting in Studio (manual); the Actions run summary lists the Shorts to do it on.

Earlier versions (still included below):
  * v3: topic priors from the channel's own top Shorts, "say_this" format.
  * v2: swipe-away work.

Swipe-away is decided in the first ~2 seconds, so v2 puts its effort there:

  SCRIPT   3-step "hook tournament": Gemini writes 8 openers, a second call scores them
           like a retention analyst, and the winner is locked in as the first spoken line.
           Rotating formats, endings (mic-drop / loop / comment-bait) and lengths.
  FIRST 2s Hook banner + caption + voice + impact sound on frame 0, a snap-zoom on the
           first frames, and the opening shot is the MOST DYNAMIC moment of the best clip
           (motion is measured, static footage is avoided).
  PACING   Faster cuts early (every ~1.6-2.2 s), slower later; pop-in captions; cuts land
           on word boundaries; whoosh on every cut.
  PICTURE  Sharper source files (1080p instead of 720p), optional portrait footage from
           Pexels, true 1080x1920 output, text kept inside YouTube's UI safe zone.
  SOUND    Music ducks under the voice (sidechain), loudness normalised to -14 LUFS.
  SUBS     CTA promises the NEXT video ("Follow for the next rule: ...") and the next
           run really makes that video.
  LEARNING If the YouTube token has read access, every run pulls views/likes of past
           videos and feeds the winners/losers back into the next script.
  ENGINE   No moviepy: frames go straight into ffmpeg, so the whole render is testable
           and faster.

Environment variables
  GEMINI_API_KEY, PIXABAY_API_KEY, YOUTUBE_CREDENTIALS   (same as before)
  PEXELS_API_KEY   optional - portrait stock footage (free key at pexels.com/api)
  GEMINI_MODEL     optional - defaults to the model your old script used
  GEMINI_FALLBACK_MODELS  optional - comma list tried when GEMINI_MODEL is out of free daily quota or
                   overloaded (default: gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite).
                   Free-tier quota is per model, so each fallback adds its own daily allowance.
  GEMINI_MIN_INTERVAL  optional - seconds between Gemini calls (default 6; protects the free RPM limit)
  DRY_RUN          "true" = render the video but do NOT upload
  FORCE_FORMAT     optional - force one format (e.g. numbered_list) when testing by hand
  MUSIC_DIR        optional - folder of royalty-free tracks (default "music"). If it has audio files,
                   a real track plays under the voice instead of the synthesised drone.
  MUSIC_RMS        optional - loudness of that track before ducking (default 0.05; try 0.03-0.09)
  CLIP_RERANK      optional - "true" = pick stock footage by how well its preview image matches the
                   scene text (OpenAI CLIP via transformers, CPU). Off by default.
"""
import os
import re
import sys
import json
import time
import wave
import bisect
import math
import random
import shutil
import asyncio
import datetime
import statistics
import subprocess
import csv
import io
from pathlib import Path

import numpy as np
import requests
import edge_tts
from PIL import Image, ImageDraw, ImageFont, ImageChops

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from google.auth.transport.requests import Request
import google.oauth2.credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

# ============================================================
# CONFIG
# ============================================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
PIXABAY_API_KEY = os.environ.get("PIXABAY_API_KEY")
PEXELS_API_KEY = os.environ.get("PEXELS_API_KEY")
YOUTUBE_CREDENTIALS_JSON = os.environ.get("YOUTUBE_CREDENTIALS")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL] + [
    x.strip() for x in os.environ.get(
        "GEMINI_FALLBACK_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite"
    ).split(",") if x.strip()]))
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
FORCE_FORMAT = os.environ.get("FORCE_FORMAT", "").strip()     # test a specific format, e.g. numbered_list

W, H, FPS = 1080, 1920, 30
HISTORY_FILE = Path("history.json")
WORK_DIR = Path("work")
FONT_DIR = Path("assets/fonts")

CHANNEL_CTA = "Follow for daily Stoic survival rules"
SCRIPT_MIN_WORDS, SCRIPT_MAX_WORDS = 28, 70
HOOK_SECONDS = 3.0
VOICE_RATE = "+6%"
VOICE_PITCH = "-2Hz"
VOICES = [
    "en-US-AndrewNeural",
    "en-US-BrianNeural",
    "en-US-GuyNeural",
    "en-US-ChristopherNeural",
]
DEFAULT_VOICE = "en-US-AndrewNeural"
PROFILE_FPS = 6          # motion analysis sampling rate
MONETIZATION_FILE = Path("monetization.json")
LONGFORM_FILE = Path("longform.json")
SERIES_FILE = Path("series.json")
SERIES_ENABLED = os.environ.get("SERIES", "1").strip().lower() not in ("0", "false", "no", "off")
SERIES_MAX_AGE_DAYS = 10            # a series with parts still unpublished after this long is closed

# This channel's own best Shorts (Studio, last 28 days). Used as style references until the
# bot has enough of its own view data to learn from.
WINNING_SHORTS = [
    "4 Stages of Narcissistic Abuse",
    "7 Ways Narcissists Punish You",
    "6 Phrases Narcissists Use to Control You",
    "3 Hidden Signs Someone Is Mind Gaming You",
    "5 Signs of a Narcissist",
    "6 Phrases Narcissists Use When You Set Boundaries",
    "How manipulators turn your boundaries against you",
    "Say these four words to end their game",
    "Say this phrase when they force you to defend yourself",
    "5 Punishments When A Narcissist Says I Love You",
]
# Studio, 28 days: ~60% of viewers swipe away in the first seconds. The Short that kept the most viewers
# (58% stayed to watch, most new subscribers) made a direct claim about boundaries; the one that kept the
# fewest (29%) is titled like a label.
RETENTION_LESSON = (
    "RETENTION LESSON from this channel's Studio data: about 60% of viewers swipe away in the first "
    "seconds. The best Short kept 58% of them (a direct claim about boundaries); a Short titled like a "
    "label ('Recognize This Subtle Guilt Trip Tactic') kept only 29%. Open inside a tense moment or "
    "with a bold claim, never with a label or a title read aloud. The Shorts that kept people named ONE "
    "specific situation ('When they force you to defend yourself', 'When a narcissist says I love you'), "
    "and a 56-second list held viewers for 49 seconds.\n"
)
# Until real data exists, lean toward formats that match those winners (1.0 = neutral).
FORMAT_PRIOR = {"numbered_list": 14.0, "say_this": 2.5, "exact_words": 2.0, "red_flags": 1.0,
                "decode_tactic": 1.5, "reframe": 1.2}

# Numbered-list Shorts (about 45-55 s of narration). Studio: a 56 s list held viewers for 49 s, far more
# watch time per viewer than a 15 s clip, so the lists stay long but no longer run past a minute.
LONG_WORDS = (125, 150)             # words the script should aim for (at about 2.75 words/s = 45-55 s)
LONG_HARD_WORDS = (100, 180)        # absolute limits (outside = rejected)
LONG_ENDING_WEIGHTS = {"comment": 5, "mic_drop": 4}

# ---- length test: "deep" Shorts (about 36-45 s) for the formats that are not a list ----------------------------
# Studio (Dec 2026): the Short that held viewers longest was a 56 s list; the very short ones lose people. One video
# is no proof, so this is a TEST the bot judges with its own numbers: a share of the non-list Shorts is written
# deeper (a concrete example plus a second step, 100-125 words) and the rest stay short (34-56 words). The share
# follows the data (see deep_share). DEEP_SHARE=0 switches it off, a number between 0 and 1 sets the starting share.
DEEP_WORDS = (100, 125)             # words to aim for (at about 2.75 words/s = 36-45 s)
DEEP_HARD_WORDS = (80, 150)         # absolute limits (outside = rejected)
DEEP_FORMATS = {"red_flags", "reframe", "stoic_rule", "scenario", "uncomfortable_truth", "decode_tactic",
                "after_mistake"}    # say_this / exact_words are ONE phrase by design, the list is already long
DEEP_BASE = 0.4


def _share_env(name, default):
    """Variable value -> share 0..1. Off words (0/false/no/off) = 0, a number 0<x<1 = that share, anything else
    (empty, 1, true, on) = the default."""
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return 0.0
    try:
        v = float(raw)
        if 0.0 < v < 1.0:
            return v
    except ValueError:
        pass
    return default


DEEP_START = _share_env("DEEP_SHARE", DEEP_BASE)

# ---- spoken end CTA test (Studio fix 4) ------------------------------------------------------------------------
# A short natural line at the very end ("Follow if you have lived this."). It is added ONLY to Shorts that end on a
# mic-drop (never to a loop ending, a comment question or a part that already promises the next part aloud), to a
# share of them, so the report can compare subscribers per 1,000 views with and without it. SPOKEN_CTA=0 = off.
SPOKEN_CTA_SHARE = _share_env("SPOKEN_CTA", 0.35)
SPOKEN_CTAS = (
    "Follow if you have lived this.",
    "Follow if this sounds familiar.",
    "Follow if you have dealt with this.",
    "Follow if you needed to hear this.",
    "Follow for the next one.",
)
ORDINALS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}

# ---- variety -----------------------------------------------------------------------------
# YouTube reviews monetization per CHANNEL and rejects videos that look mass-produced from a template
# ("minimal variation", "interchangeable"). Every video therefore gets its own concept: a setting,
# an angle, a narrator voice, a title shape and a look. A line in my_ideas.txt (the creator's own
# experience) replaces the setting and becomes the heart of the video.
IDEAS_FILE = Path(os.environ.get("IDEAS_FILE", "my_ideas.txt"))
STUDIO_CSV = Path(os.environ.get("STUDIO_CSV", "studio_export.csv"))
STUDIO_EXTRA = []                    # Studio rows for older videos that are not in history.json

SETTINGS = [
    ("work", "a workplace (a boss, manager or coworker)"),
    ("family", "a family dinner or holiday with parents or siblings"),
    ("partner", "a romantic relationship, in the middle of it"),
    ("aftermath", "the weeks after a breakup or a discard"),
    ("friends", "a close friend or a friend group"),
    ("inlaws", "in-laws or a partner's family"),
    ("coparent", "co-parenting or sharing children"),
    ("texts", "text messages and social media"),
    ("housing", "a roommate, landlord or neighbour"),
    ("team", "a group chat or a team project"),
    ("online", "a long-distance or online relationship"),
    ("apology", "an apology that was not really an apology"),
]
LENSES = [
    ("translate", "translate what they SAY into what they MEAN"),
    ("reply", "the exact calm reply that ends it, word for word"),
    ("body", "the early signal in YOUR body before your mind catches on"),
    ("mistake", "the mistake smart, kind people make here"),
    ("scene", "a short second-person scene that ends at a decision point"),
    ("stoic", "one Stoic idea applied to this exact moment (paraphrased, never quoted)"),
    ("myth", "a common belief about this that is wrong, and why"),
    ("selftest", "three honest questions the viewer can ask themselves"),
    ("next10", "what to do in the next ten minutes"),
    ("motive", "what the behaviour is FOR, the payoff they get (describe the behaviour, never diagnose a person)"),
]
STANCES = [
    ("coach", "a calm, steady coach"),
    ("friend", "a blunt, caring friend who has seen this before"),
    ("storyteller", "a quiet storyteller who paints one scene"),
    ("mentor", "a Stoic mentor, measured and short"),
    ("witness", "someone who names exactly what the viewer has been feeling"),
]
TITLE_SHAPES_LONG = [
    ("number_first", "starts with the number, like '5 Signs You Are Being Gaslit at Work'"),
    ("the_number", "starts with 'The' and the number, like 'The 4 Lines They Use Right Before They Vanish'"),
    ("second_person", "speaks to 'you' with the number inside, like 'You Hear These 4 Lines Before a Discard'"),
    ("colon", "a short claim, a colon, then the number, like 'They Test You Early: 6 Boundary Traps'"),
    ("question", "a question with the number inside, like 'Which of These 5 Habits Hands Them Control?'"),
]
TITLE_SHAPES_SHORT = [
    ("challenge", "a direct challenge, like 'Stop Explaining Yourself to People Who Twist It'"),
    ("how", "a how-statement, like 'How Manipulators Turn Your Boundaries Against You'"),
    ("say", "the exact phrase to say, like 'Say This When They Force You to Defend Yourself'"),
    ("truth", "an uncomfortable truth, like 'Why You Miss the Person Who Hurt You'"),
    ("question", "a curiosity question, like 'What Does Silence Do to a Manipulator?'"),
]

# Real viewer demand: what people actually type into YouTube (autocomplete). No manual input needed.
DEMAND_SEEDS = [
    "narcissist", "narcissist says", "when a narcissist", "how to respond to a narcissist",
    "gaslighting", "gaslighting at work", "silent treatment", "love bombing", "hoovering",
    "trauma bonding", "gray rock method", "boundaries with", "toxic family", "narcissist mother",
    "narcissist boss", "narcissist ex", "manipulation tactics", "stoic advice for toxic people",
    "stop people pleasing", "why do narcissists", "signs of manipulation", "dealing with a manipulator",
    "narcissistic abuse", "no contact with", "narcissist body language", "narcissist silence",
]
DEMAND_SKIP = re.compile(r"\b(movie|film|song|lyrics|trailer|netflix|episode|cast|season|meme|"
                         r"quiz|test|dsm|medication|diagnos\w*|symptoms of|treatment for)\b", re.I)

# Look of the video (cosmetic variety). "cool" / "mid" / 1.20 / 1.0 is the original look.
GRADES = {"cool": (0.94, 0.98, 1.0), "warm": (1.0, 0.95, 0.86), "neutral": (1.0, 1.0, 1.0),
          "teal": (0.88, 0.99, 1.0), "dusk": (0.97, 0.92, 1.0)}
CAP_POS = {"mid": 0.52, "high": 0.46, "low": 0.54}
ZOOMS = (1.12, 1.20, 1.30)
PACES = (0.85, 1.0, 1.2)
HOOK_POS = (0.11, 0.15)
BADGE_SIDES = ("left", "right")
DEFAULT_STYLE = {"grade": "cool", "cap": "mid", "zoom": 1.20, "pace": 1.0, "hook": 0.12, "badge": "left", "bar": False}

_rng = random.Random()
_ffmpeg = None


def log(msg):
    print(msg, flush=True)


# ============================================================
# 0. FFMPEG HELPERS
# ============================================================
def ffmpeg_bin():
    global _ffmpeg
    if _ffmpeg:
        return _ffmpeg
    p = shutil.which("ffmpeg")
    if not p:
        try:
            import imageio_ffmpeg
            p = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            p = None
    if not p:
        raise RuntimeError("ffmpeg not found: install ffmpeg or `pip install imageio-ffmpeg`")
    _ffmpeg = p
    return p


def run_ffmpeg(args, timeout=600):
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error"] + [str(a) for a in args]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + r.stderr.decode("utf-8", "ignore")[-700:])
    return r


def probe(path):
    """(width, height, duration_seconds) parsed from `ffmpeg -i` (no ffprobe needed)."""
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)], capture_output=True)
    text = r.stderr.decode("utf-8", "ignore")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    dur = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 0.0
    m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", text)
    w, h = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    return w, h, dur


COVER_CROP = "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)'"   # centre-crop any source to 9:16


# ============================================================
# 1. HISTORY + PERFORMANCE MEMORY
# ============================================================
def load_history():
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(history, entry=None):
    if entry:
        history.append(entry)
    HISTORY_FILE.write_text(
        json.dumps(history[-300:], indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _parse_date(s):
    try:
        d = datetime.datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def aged_entries(history, min_hours=36):
    """Videos old enough for their view count to mean something, with stats attached."""
    now = datetime.datetime.now(datetime.timezone.utc)
    out = []
    for h in history:
        if h.get("views") is None:
            continue
        d = _parse_date(h.get("date"))
        if d and (now - d).total_seconds() >= min_hours * 3600:
            out.append(h)
    return out


def format_performance(history):
    """{format: median views}, only for formats with >=2 aged videos (and >=8 videos overall)."""
    aged = aged_entries(history)
    if len(aged) < 8:
        return {}
    by = {}
    for h in aged:
        by.setdefault(h.get("format"), []).append(h["views"])
    return {k: statistics.median(v) for k, v in by.items() if k and len(v) >= 2}


def stay_score(h):
    """0-100: how well one video held the viewer. Averages the share of views that got PAST the opening
    seconds (engagedViews / views: the closest thing the API has to 'viewed vs swiped away') and the average
    percent watched. Uses only the average percent watched when engaged views are missing. None without data."""
    avp = h.get("avp")
    if not isinstance(avp, (int, float)):
        return None
    avp = min(100.0, float(avp))
    er = h.get("eng_ratio")
    if isinstance(er, (int, float)):
        return (avp + 100.0 * max(0.0, min(1.0, float(er)))) / 2.0
    return avp


def _stay_rows(history, key, min_views=100):
    return [(h[key], stay_score(h)) for h in aged_entries(history)
            if h.get(key) and stay_score(h) is not None and (h.get("a_views") or h.get("views") or 0) >= min_views]


def format_stay(history, min_total=8, min_videos=2):
    """{format: average stay score}: which kinds of Shorts keep people watching. {} until enough data."""
    rows = _stay_rows(history, "format")
    if len(rows) < min_total:
        return {}
    by = {}
    for f, v in rows:
        by.setdefault(f, []).append(v)
    return {f: statistics.mean(v) for f, v in by.items() if len(v) >= min_videos}


def feature_bonus(history, key, min_total=8, min_videos=2, cap=0.5):
    """{value of one concept feature (setting, angle, voice, title shape): -cap..+cap} from the real stay
    score of the bot's own videos. Used to WEIGH the pick, never to remove variety. {} until enough data."""
    rows = _stay_rows(history, key)
    if len(rows) < min_total:
        return {}
    vals = [v for _, v in rows]
    mu, sd = statistics.mean(vals), (statistics.pstdev(vals) or 1.0)
    by = {}
    for k, v in rows:
        by.setdefault(k, []).append(v)
    return {k: max(-cap, min(cap, cap * 2 * (statistics.mean(v) - mu) / sd * min(1.0, len(v) / 4.0)))
            for k, v in by.items() if len(v) >= min_videos}


def swipe_summary(history, last=14):
    """{'n', 'stayed', 'avp'}: median share of views that got past the opening, and median average percent
    watched, over the newest `last` aged videos with Analytics data. None when there is no data."""
    rows = [h for h in aged_entries(history) if isinstance(h.get("eng_ratio"), (int, float))
            and (h.get("a_views") or 0) >= 50][-last:]
    if len(rows) < 3:
        return None
    return {"n": len(rows),
            "stayed": statistics.median(h["eng_ratio"] for h in rows),
            "avp": statistics.median(h["avp"] for h in rows if isinstance(h.get("avp"), (int, float))) if any(
                isinstance(h.get("avp"), (int, float)) for h in rows) else None}


def swipe_notes(history):
    sm = swipe_summary(history)
    if not sm:
        return ""
    txt = (f"SWIPE-AWAY DATA: in the newest {sm['n']} videos a median of {sm['stayed'] * 100:.0f}% of the views got "
           f"past the opening seconds, so about {100 - sm['stayed'] * 100:.0f}% swiped away at once. The first 2 "
           "seconds decide everything: the first words must already carry the tension, and the on-screen "
           "text must name a concrete situation.\n")
    best = [h for h in aged_entries(history) if isinstance(h.get("eng_ratio"), (int, float))
            and (h.get("a_views") or 0) >= 100 and h.get("hook")]
    if len(best) >= 6:
        best.sort(key=lambda h: h["eng_ratio"], reverse=True)
        txt += ("Openings that kept viewers past the first seconds (learn the pattern, never copy):\n"
                + "\n".join(f"- {h['hook']} ({h['eng_ratio'] * 100:.0f}% stayed)" for h in best[:4]) + "\n"
                "Openings people swiped away from (avoid this style):\n"
                + "\n".join(f"- {h['hook']} ({h['eng_ratio'] * 100:.0f}% stayed)" for h in best[-3:]) + "\n")
    return txt + "\n"


# ---- topic learning: WHAT the video is about decides the views more than anything else ----------------
# The stay score above says which openings hold people; this says which SUBJECTS get watched at all. Each video is
# sorted into a topic (keywords in its title, series name, hook, search and script), the views are corrected for
# age, and the bot leans toward the subjects that pull and away from the ones that do not. It only LEANS: a weak
# topic keeps a small chance, so the data can change its mind. TOPIC_LEARN=0 switches it off.
TOPIC_LEARN = os.environ.get("TOPIC_LEARN", "1").strip().lower() not in ("0", "false", "no", "off")
TOPIC_EXPLORE = 0.15            # chance that a weak-topic series is accepted anyway (keeps testing it)
TOPIC_LABELS = {
    "love": "relationships and love bombing", "work": "the workplace (boss, coworkers)",
    "family": "family and in-laws", "friends": "friends and groups",
    "coparent": "co-parenting and children", "mind": "Stoic mindset and self-respect",
}
TOPIC_WORDS = {   # priority order = tie-break order
    "love": r"love[ -]?bomb|i love you|\bdating\b|boyfriend|girlfriend|\bpartner\b|husband|\bwife\b|relationship|"
            r"\bex\b|break ?up|discard|soul ?mate|romantic|romance|honeymoon|marriage|\bspouse\b|hoover|ghosting",
    "family": r"mother|\bmom\b|father|\bdad\b|\bparents?\b|family|sibling|brother|sister|in-?laws?|holiday|"
              r"grandparent|\bson\b|daughter",
    "coparent": r"co-?parent|custody|children|\bkids?\b|\bchild\b",
    "work": r"\bboss\b|workplace|co-?workers?|colleague|manager|\boffice\b|\bwork\b|\bjob\b|career|\bhr\b|"
            r"promotion|employee|performance review|\bteam\b|meeting",
    "friends": r"\bfriends?\b|group chat|social circle",
    "mind": r"stoic|marcus aurelius|epictetus|seneca|inner peace|self[- ]respect|self[- ]worth|mindset|healing",
}
_TOPIC_RE = {k: re.compile(v) for k, v in TOPIC_WORDS.items()}
SETTING_TOPIC = {"work": "work", "team": "work", "family": "family", "inlaws": "family", "partner": "love",
                 "aftermath": "love", "online": "love", "friends": "friends", "coparent": "coparent"}


def topic_of_text(text):
    """The topic cluster whose keywords appear most in `text` ('' when none does)."""
    t = (text or "").lower()
    best, best_n = "", 0
    for name, rx in _TOPIC_RE.items():                    # dict order = priority on a tie
        n = len(rx.findall(t))
        if n > best_n:
            best, best_n = name, n
    return best


def topic_of(h):
    """Topic cluster of one history entry. The title and the series name count double: they say what it is about."""
    head = f"{h.get('title') or ''} {h.get('series_name') or ''}"
    return topic_of_text(f"{head} {head} {h.get('target_search') or ''} {h.get('hook') or ''} "
                         f"{h.get('idea') or ''} {str(h.get('script') or '')[:240]}")


def view_maturity(age_h):
    """Share of its eventual views a typical Short has by this age (about 68% at 36 h, 100% from day three)."""
    return max(0.45, min(1.0, 0.35 + age_h / 110.0))


def topic_stats(history):
    """{topic: {'n', 'views' (median, age-corrected), 'score' (mean log10 views), 'stay' (mean stay score)}}"""
    now = datetime.datetime.now(datetime.timezone.utc)
    by = {}
    for h in aged_entries(history):
        d = _parse_date(h.get("date"))
        t = topic_of(h)
        if not d or not t:
            continue
        adj = h["views"] / view_maturity((now - d).total_seconds() / 3600.0)
        by.setdefault(t, []).append((adj, stay_score(h)))
    out = {}
    for t, rows in by.items():
        stays = [x for _, x in rows if x is not None]
        out[t] = {"n": len(rows), "views": statistics.median(a for a, _ in rows),
                  "score": statistics.mean(math.log10(a + 10) for a, _ in rows),
                  "stay": statistics.mean(stays) if stays else None}
    return out


def topic_bonus(history, cap=0.5, min_total=8, min_n=3):
    """{topic: -cap..+cap}: positive = the channel's views for this subject are above its own average. {} until
    there are `min_total` classified videos; topics with fewer than `min_n` videos are left out."""
    if not TOPIC_LEARN:
        return {}
    st = topic_stats(history)
    if sum(v["n"] for v in st.values()) < min_total:
        return {}
    now = datetime.datetime.now(datetime.timezone.utc)
    scores = []
    for h in aged_entries(history):
        d = _parse_date(h.get("date"))
        if d and topic_of(h):
            scores.append(math.log10(h["views"] / view_maturity((now - d).total_seconds() / 3600.0) + 10))
    mu = statistics.mean(scores)
    sd = max(0.25, statistics.pstdev(scores))
    return {t: max(-cap, min(cap, cap * 2 * (v["score"] - mu) / sd * min(1.0, v["n"] / 5.0)))
            for t, v in st.items() if v["n"] >= min_n}


def topic_notes(history):
    tb = topic_bonus(history)
    if not tb:
        return ""
    st = topic_stats(history)
    strong = [t for t in sorted(tb, key=tb.get, reverse=True) if tb[t] > 0.1][:2]
    weak = [t for t in sorted(tb, key=tb.get) if tb[t] < -0.1][:2]
    if not strong and not weak:
        return ""
    lines = ["TOPIC DATA (real views of this channel, corrected for how old each video is):"]
    for t in strong:
        lines.append(f"- STRONG: {TOPIC_LABELS.get(t, t)} (typically {st[t]['views']:.0f} views, {st[t]['n']} videos)")
    for t in weak:
        lines.append(f"- WEAK: {TOPIC_LABELS.get(t, t)} (typically {st[t]['views']:.0f} views, {st[t]['n']} videos)")
    lines.append("Pick STRONG subjects most of the time. Do not choose a WEAK subject unless the creator's idea or "
                 "the series asks for it. Never mention this data in the script.\n")
    return "\n".join(lines) + "\n"


def series_topic_hint(history, avoid=""):
    tb = topic_bonus(history)
    if not tb:
        return ""
    strong = [TOPIC_LABELS.get(t, t) for t in sorted(tb, key=tb.get, reverse=True) if tb[t] > 0.1][:2]
    weak = [TOPIC_LABELS.get(t, t) for t in sorted(tb, key=tb.get) if tb[t] < -0.1][:2]
    txt = "CHANNEL DATA (real views): "
    if strong:
        txt += "viewers watch most: " + "; ".join(strong) + ". "
    if weak:
        txt += "viewers mostly skip: " + "; ".join(weak) + ". "
    txt += "Plan the series around a strong subject when it fits the niche. "
    if avoid:
        txt += (f"Your previous plan was about {TOPIC_LABELS.get(avoid, avoid)}, which this channel's viewers skip: "
                "choose a different subject. ")
    return txt + "\n\n"


def series_text(series):
    return " ".join([series.get("name", "")] * 2 + [p.get("topic", "") + " " + p.get("promise", "") + " "
                                                     + (p.get("search") or "") for p in series.get("parts", [])])


def winners_notes():
    return (
        "PROVEN WINNERS on this channel (its most-viewed Shorts so far). The numbered lists "
        "(stages, ways, phrases, signs) won the most subscribers; the 'say this exact phrase' "
        "ones won views. Match their directness and angles, but write something NEW, never a "
        "copy:\n"
        + "\n".join(f"- {t}" for t in WINNING_SHORTS) + "\n"
        + RETENTION_LESSON + "\n"
    )


def performance_notes(history):
    aged = aged_entries(history)
    tn = topic_notes(history)
    if len(aged) < 10:
        return winners_notes() + studio_notes(history) + tn
    held = [h for h in aged if stay_score(h) is not None and (h.get("a_views") or h["views"]) >= 100]
    if len(held) >= 8:      # real retention (YouTube Analytics) beats raw views as the thing to imitate
        ranked = sorted(held, key=stay_score, reverse=True)
        label = ("share of viewers who stayed past the opening, averaged with the percent of the video watched"
                 if any(isinstance(h.get("eng_ratio"), (int, float)) for h in held)
                 else "average percent of the video watched")
    else:
        ranked, label = sorted(aged, key=lambda h: h["views"], reverse=True), "views"
    best = [h.get("hook", "") for h in ranked[:5] if h.get("hook")]
    worst = [h.get("hook", "") for h in ranked[-3:] if h.get("hook")]
    if not best:
        return winners_notes() + studio_notes(history) + tn
    return winners_notes() + studio_notes(history) + tn + swipe_notes(history) + (
        f"REAL PERFORMANCE DATA from the bot's own recent videos ({label}). Learn the pattern, "
        "do not copy:\n"
        "BEST hooks:\n" + "\n".join(f"- {b}" for b in best) + "\n"
        "WORST hooks (avoid this style):\n" + "\n".join(f"- {b}" for b in worst) + "\n\n"
    )


def pending_teaser(history):
    """The previous video promised a topic - the next video should deliver it."""
    if not history:
        return ""
    last = history[-1]
    d = _parse_date(last.get("date"))
    teaser = (last.get("next_teaser") or "").strip()
    if teaser and d:
        age = (datetime.datetime.now(datetime.timezone.utc) - d).total_seconds()
        if age < 72 * 3600:
            return teaser
    return ""


# ---- creator's own ideas (my_ideas.txt) ---------------------------------------------------
def load_ideas(path=None):
    """One idea per line. '#' lines are comments. 'format | idea' pins the format of that video."""
    try:
        text = Path(path or IDEAS_FILE).read_text(encoding="utf-8-sig")
    except OSError:
        return []
    names = {f["name"] for f in FORMATS}
    ideas = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fmt = None
        if "|" in line:
            head, rest = line.split("|", 1)
            if head.strip() in names:
                fmt, line = head.strip(), rest.strip()
        line = clean_text(line)
        if len(line) >= 12:
            ideas.append({"text": line[:600], "format": fmt})
    return ideas


def unused_ideas(history, path=None):
    used = {h.get("idea") for h in history if h.get("idea")}
    return [i for i in load_ideas(path) if i["text"] not in used]


# ---- concept of this video (setting / angle / voice / title shape) -------------------------
def _least_recent(keys, recent, rng, bonus=None):
    """Random pick among the half of `keys` that was used least recently (never used = oldest).
    With `bonus` ({key: -0.5..+0.5}, from feature_bonus) the pick inside that half is weighted toward the
    choices whose videos kept viewers watching; variety is untouched (recent choices are still excluded)."""
    seen = {k: -1 for k in keys}
    for i, k in enumerate(recent):
        if k in seen:
            seen[k] = i
    ranked = sorted(keys, key=lambda k: seen[k])
    half = ranked[: max(1, (len(ranked) + 1) // 2)]
    if bonus and any(k in bonus for k in half):
        return rng.choices(half, weights=[max(0.3, 1.0 + bonus.get(k, 0.0)) for k in half])[0]
    return rng.choice(half)


def youtube_suggest(seed):
    """What people actually type into YouTube search (unofficial autocomplete endpoint)."""
    try:
        r = requests.get("https://suggestqueries.google.com/complete/search",
                         params={"client": "firefox", "ds": "yt", "q": seed, "hl": "en", "gl": "us"},
                         timeout=8)
        return [x for x in r.json()[1] if isinstance(x, str)][:10]
    except Exception as e:
        log(f"[Demand] suggestions for '{seed}' unavailable ({str(e)[:60]})")
        return []


def demand_hints(history, teaser="", k=6):
    """Up to k real YouTube searches near this video's topic (the promised teaser, else the niche).
    Searches offered to a recent video are not offered again. [] when the endpoint is unreachable."""
    if os.environ.get("DEMAND_SEARCH", "1").strip().lower() in ("0", "false", "no", "off"):
        return []
    seen = {x for h in history[-30:] for x in (h.get("searches") or [])}
    seen |= {h.get("target_search") for h in history[-60:] if h.get("target_search")}
    seeds = ([teaser] if teaser else []) + _rng.sample(DEMAND_SEEDS, k=2)
    pool = []
    for sd in seeds:
        for q in youtube_suggest(sd):
            q = clean_text(q).lower().strip()
            if q and q not in seen and q not in pool and 3 <= len(q.split()) <= 12 and not DEMAND_SKIP.search(q):
                pool.append(q)
    _rng.shuffle(pool)
    out = pool[:k]
    if out:
        log(f"[Demand] {len(out)} real searches as anchors, e.g. '{out[0]}'")
    return out


def pick_concept(history, idea=None, is_long=False, next_idea=None, searches=None):
    recent = history[-14:]
    c = {"idea": idea["text"] if idea else None, "next_idea": next_idea["text"] if next_idea else None,
         "setting": None, "setting_text": None, "searches": list(searches or [])}
    learn = not is_long                       # the stay scores come from Shorts
    if not idea:
        sb = dict(feature_bonus(history, "setting")) if learn else {}
        if learn:
            tb = topic_bonus(history)
            for k, _ in SETTINGS:
                sb[k] = sb.get(k, 0.0) + tb.get(SETTING_TOPIC.get(k, ""), 0.0)
        c["setting"] = _least_recent([k for k, _ in SETTINGS], [h.get("setting") for h in recent], _rng, sb or None)
        c["setting_text"] = dict(SETTINGS)[c["setting"]]
    for name, table in (("lens", LENSES), ("stance", STANCES)):
        k = _least_recent([k for k, _ in table], [h.get(name) for h in recent], _rng,
                          feature_bonus(history, name) if learn else None)
        c[name], c[name + "_text"] = k, dict(table)[k]
    shapes = TITLE_SHAPES_LONG if is_long else TITLE_SHAPES_SHORT
    k = _least_recent([k for k, _ in shapes], [h.get("title_shape") for h in recent], _rng,
                      feature_bonus(history, "title_shape") if learn else None)
    c["title_shape"], c["title_text"] = k, dict(shapes)[k]
    return c


def concept_block(c):
    if not c:
        return ""
    out = ["\nTHIS VIDEO MUST NOT FEEL INTERCHANGEABLE WITH THE CHANNEL'S OTHER VIDEOS. Its concept:"]
    if c.get("idea"):
        out.append(f"- CREATOR'S OWN IDEA (written by the human who runs this channel, from real experience "
                   f"or from questions viewers asked): \"{c['idea']}\". Keep its specific details and its "
                   "point of view. It is the heart of the video; never water it down into generic advice.")
    elif c.get("setting_text"):
        out.append(f"- Setting: {c['setting_text']}. The main example must happen there, with a specific "
                   "person and a concrete detail (who says what, and where).")
    if c.get("searches") and not c.get("idea"):
        out.append("- REAL VIEWER SEARCHES (what people type into YouTube right now): "
                   + "; ".join(f'"{q}"' for q in c["searches"])
                   + ". Pick the ONE closest to this video's topic and answer it directly, in the viewer's "
                   "own words, within the first sentences. Never say the word 'search'.")
    sr = c.get("series")
    if sr:
        out.append(f"- SERIES: this is PART {sr['n']} OF {sr['of']} of the connected series \"{sr['name']}\". "
                   f"This part's topic: {sr['topic']}")
        out.append("  It must be complete on its own for a viewer who has seen no other part (full hook, full "
                   "payoff) and must not repeat what the earlier parts covered"
                   + (": " + "; ".join(f'"{t}"' for t in sr["earlier"]) if sr["earlier"] else "") + ".")
        if sr["next_topic"]:
            out.append(f"  The next part (Part {sr['n'] + 1}) covers: {sr['next_topic']}. Do not give that away.")
    out.append(f"- Angle: {c['lens_text']}" + (" (only where it fits the idea)." if c.get("idea") else "."))
    out.append(f"- Narrator voice: {c['stance_text']}.")
    out.append("- Teach something a generic list would not: WHY it works in plain-language psychology (no "
               "invented studies or statistics) and ONE concrete thing the viewer can do today.")
    out.append("- Be useful, not alarmist: describe behaviours, never diagnose real people, no fear-bait.")
    out.append("- Never invent personal anecdotes in the first person ('when I was...') and never claim to "
               "be a therapist or doctor. Speak to 'you'.")
    return "\n".join(out) + "\n"


def pick_style(history):
    """Cosmetic variety: a look that differs from each of the last three videos in 3+ settings."""
    recent = [h["style"] for h in history[-3:] if isinstance(h.get("style"), dict)]
    st = dict(DEFAULT_STYLE)
    for _ in range(40):
        st = {"grade": _rng.choice(list(GRADES)), "cap": _rng.choice(list(CAP_POS)),
              "zoom": _rng.choice(ZOOMS), "pace": _rng.choice(PACES),
              "hook": _rng.choice(HOOK_POS), "badge": _rng.choice(BADGE_SIDES), "bar": _rng.random() < 0.5}
        if all(sum(st[k] != r.get(k) for k in st) >= 3 for r in recent):
            break
    return st


# ---- near-duplicate guard -----------------------------------------------------------------
def _shingles(text, n=4):
    words = [w for w in re.findall(r"[a-z']+", text.lower()) if w not in ORDINALS and w != "number"]
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


def script_similarity(a, b):
    """Jaccard overlap of 4-word phrases (0 = nothing in common, 1 = identical)."""
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def max_similarity(script, history, n=80):
    best, title = 0.0, ""
    for h in history[-n:]:
        old = h.get("script")
        if old:
            sim = script_similarity(script, str(old))
            if sim > best:
                best, title = sim, h.get("title", "")
    return best, title


SIM_SOFT, SIM_HARD = 0.13, 0.22      # measured: light paraphrase 0.25-0.39, same topic with a new body ~0.10


# ---- Studio export (optional): subscribers per video, which the API token cannot read -----------
def _num(v):
    try:
        return int(float(str(v).replace(",", "").replace("%", "").strip()))
    except (TypeError, ValueError):
        return None


def load_studio_csv(path=None):
    """Rows {title, views, subs} from a YouTube Studio 'Content' table export. [] if absent/unreadable."""
    try:
        raw = Path(path or STUDIO_CSV).read_text(encoding="utf-8-sig")
    except OSError:
        return []
    rows = list(csv.reader(io.StringIO(raw)))
    if len(rows) < 2:
        return []
    cols = [c.strip().lower() for c in rows[0]]

    def col(*names):
        for n in names:                                    # exact header first, then prefix
            if n in cols:
                return cols.index(n)
        for n in names:
            for i, c in enumerate(cols):
                if c.startswith(n):
                    return i
        return None
    ti, vi, si = col("video title", "title"), col("views"), col("subscribers")
    if None in (ti, vi, si):
        log("[Studio] export ignored: needs 'Video title', 'Views' and 'Subscribers' columns")
        return []
    out = []
    for r in rows[1:]:
        if len(r) <= max(ti, vi, si) or not r[ti].strip():
            continue                                       # blank line or the 'Total' row
        views, subs = _num(r[vi]), _num(r[si])
        if views is not None:
            out.append({"title": r[ti].strip(), "views": views, "subs": subs or 0})
    return out


def apply_studio(history, rows=None):
    """Merge Studio numbers into history (in memory). Returns the rows of videos not in history."""
    rows = load_studio_csv() if rows is None else rows
    norm = lambda t: re.sub(r"[^a-z0-9]", "", str(t).lower())
    by_title = {norm(h.get("title")): h for h in history if h.get("title")}
    extra = []
    for r in rows:
        h = by_title.get(norm(r["title"]))
        if h is None:
            extra.append(r)
        else:
            h["views"] = max(h.get("views") or 0, r["views"])
            h["subs"] = r["subs"]
    if rows:
        log(f"[Studio] {len(rows)} rows merged ({len(extra)} not in history)")
    return extra


def format_subs_rate(history, min_videos=2, min_views=1500):
    """{format: subscribers gained per 1,000 views}, from Studio numbers merged into history."""
    tot = {}
    for h in aged_entries(history):
        if h.get("subs") is None or not h.get("format"):
            continue
        v, sb, n = tot.get(h["format"], (0, 0, 0))
        tot[h["format"]] = (v + h["views"], sb + h["subs"], n + 1)
    return {f: 1000.0 * sb / v for f, (v, sb, n) in tot.items() if n >= min_videos and v >= min_views}


def studio_notes(history):
    rows = [(h.get("title", ""), h["views"], h["subs"]) for h in history
            if h.get("subs") is not None and h.get("views") is not None]
    rows += [(r["title"], r["views"], r["subs"]) for r in STUDIO_EXTRA]
    rows = [r for r in rows if r[1] >= 300 and r[0]]
    if len(rows) < 6:
        return ""
    best = sorted(rows, key=lambda r: (r[2] / r[1], r[2]), reverse=True)[:5]
    if best[0][2] <= 0:
        return ""
    dead = [r for r in sorted(rows, key=lambda r: -r[1]) if r[2] == 0][:3]
    txt = ("REAL SUBSCRIBER DATA (YouTube Studio). Videos that turned viewers into subscribers - learn "
           "WHY (specific promise, useful content), never copy:\n"
           + "\n".join(f"- {t} ({sb} subs from {v} views)" for t, v, sb in best) + "\n")
    if dead:
        txt += ("Videos with many views but ZERO subscribers (entertaining, not useful enough to follow):\n"
                + "\n".join(f"- {t}" for t, _, _ in dead) + "\n")
    return txt + "\n"


# ============================================================
# 2. SCRIPT GENERATION (hook tournament)
# ============================================================
FORMATS = [
    {"name": "numbered_list", "long": True,
     "brief": "A NUMBERED COUNTDOWN of 4 to 6 items about ONE of: the stages of narcissistic abuse, "
              "ways narcissists punish or control you, phrases narcissists use, signs someone is "
              "manipulating you, or phrases to say back. This is the channel's best-converting "
              "kind of video. Every item gets a 2-4 word label, one real-life example (what they "
              "say or do) and one short insight. Save the most painful or most useful item for "
              "last."},
    {"name": "red_flags",
     "brief": "Reveal 3 specific, uncomfortable signs of narcissistic manipulation. Number them "
              "out loud (one, two, three). Save the sharpest sign for last."},
    {"name": "reframe",
     "brief": "Take a belief the viewer holds ('being the bigger person keeps the peace') and "
              "flip it with one concrete reason why it backfires."},
    {"name": "stoic_rule",
     "brief": "Teach ONE Stoic principle (Marcus Aurelius, Epictetus or Seneca) as a modern rule "
              "for dealing with a toxic person. Paraphrase the idea, never invent quotes."},
    {"name": "exact_words",
     "brief": "Give the exact sentence to say (or the exact thing NOT to say) to a manipulator, "
              "and why it works (gray rock, refusing to justify or explain)."},
    {"name": "say_this",
     "brief": "Name ONE specific moment (they force you to defend yourself, guilt-trip you, "
              "twist your words, give the silent treatment) and give ONE exact phrase of 3-8 "
              "words to say. Say the phrase out loud early, then explain in two short sentences "
              "why it works and what happens if you don't say it."},
    {"name": "scenario",
     "brief": "A mini-scene in second person ('You tell them you're hurt. They say...'), then "
              "reveal what they were really doing."},
    {"name": "uncomfortable_truth",
     "brief": "One uncomfortable truth about why people stay in toxic dynamics, delivered with "
              "compassion and power. Make the viewer feel seen."},
    {"name": "decode_tactic",
     "brief": "Name ONE manipulation tactic (gaslighting, silent treatment, love bombing, "
              "hoovering, triangulation, DARVO), show how it sounds in real life in one short "
              "example, then give the counter-move."},
    {"name": "after_mistake",
     "brief": "The #1 mistake people make right after being discarded, guilt-tripped or "
              "ghosted by a narcissist, and what to do instead."},
]

ENDINGS = {
    "mic_drop": "FINAL sentence: a mic-drop of 8 words or fewer that reframes everything "
                "(the line people would screenshot).",
    "loop": "FINAL sentence: a lead-in fragment of 8 words or fewer that flows grammatically "
            "into the FIRST sentence, so when the video replays it sounds like one continuous "
            "thought. Example: first sentence 'They want you doubting your own memory.' final "
            "sentence 'And the reason they do it is simple.'",
    "comment": "FINAL sentence: ask ONE easy question the viewer answers in the comments, "
               "12 words or fewer, e.g. 'Which one hit home? Comment one, two or three.'",
}
ENDING_WEIGHTS = {"mic_drop": 4, "loop": 3, "comment": 3}

BAD_STARTS = (
    "stop forgiving", "you need to", "it is important", "it's important", "we should",
    "most people", "have you ever", "did you know", "imagine", "in a world", "in today",
    "are you", "do you ever", "let me tell", "today i", "hey guys", "welcome", "so,",
    "let's talk", "here's the thing", "what if i told",
    "recognize", "recognise", "signs of", "the truth about", "how to spot", "tips", "learn ", "here are",
    "here is", "in this video", "today we", "okay", "ok ",
)
# Studio: the Shorts that opened with a broad question ('Why does love bombing feel like safety?') kept 27-31% of the
# viewers, the ones that opened inside a moment or with a numbered list kept 52-55%. A broad question is therefore
# avoided as an opening (soft rule: it is dropped while enough other openings remain, and a script that starts with
# one is rewritten). A question is fine when it names a person and a moment ('Why does he say sorry at 2 AM?').
BROAD_Q_STARTS = (
    "why do ", "why does ", "why is ", "why are ", "why can't ", "why cant ", "why would ",
    "what is ", "what are ", "what does ", "what makes ", "what happens ", "what if ",
    "how do ", "how does ", "how can ", "how come ", "how to ",
    "can you ", "do you ", "does your ", "is your ", "is it ", "are your ", "ever wonder", "ever wondered",
    "who is ", "who are ",
)
_SPECIFIC_Q = re.compile(r"\b(he|she|his|her|him|my|ex|boss|mom|mother|dad|father|husband|wife|partner|boyfriend|"
                         r"girlfriend|\d+)\b")


def broad_question(text):
    """True for an opening that is a broad question ('Why does love bombing feel like safety?'). A question that
    names a specific person or a time ('Why does he say sorry at 2 AM?') is fine."""
    low = (text or "").strip().lower()
    return (any(low.startswith(b) for b in BROAD_Q_STARTS)
            and not _SPECIFIC_Q.search(" ".join(low.split()[:14])))


AI_ISMS = ("journey", "tapestry", "unlock", "delve", "in today's world", "let's dive",
           "game-changer", "navigate the", "testament")

FALLBACK_QUERIES = [
    "dark storm clouds", "city night rain", "silhouette walking fog", "candle flame dark",
    "person alone window night", "chess pieces", "mirror reflection", "clock ticking",
    "lightning sky", "empty street night", "hands clenched", "woman looking out window",
]


def clean_text(s):
    s = s or ""
    s = (s.replace("’", "'").replace("‘", "'")
          .replace("“", '"').replace("”", '"')
          .replace("—", ", ").replace("–", "-").replace("…", "..."))
    s = re.sub(r"[*_#`~<>]", "", s)
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", s)     # stage directions like (pause)
    s = re.sub(r"[^\x20-\x7E]", "", s)             # emoji / non-ascii the font can't draw
    return re.sub(r"\s+", " ", s).strip()


def _strip_hashtags(s):
    # must run BEFORE clean_text(), which deletes the '#' and would leave a stray word behind
    return re.sub(r"#\w+", "", s or "")


def first_sentence(text):
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return parts[0] if parts else (text or "")


def split_sentences(text):
    return [p for p in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if p]


_client = None


def get_client():
    global _client
    if _client is None:
        _client = genai.Client(api_key=GEMINI_API_KEY)
    return _client


class QuotaExhausted(RuntimeError):
    """Every Gemini model we may use is out of free daily quota; waiting a few minutes will not help."""


GEMINI_GAP = float(os.environ.get("GEMINI_MIN_INTERVAL", "6") or 6)
_GEMINI_SKIP = {}                  # model -> time.time() until which it is skipped (inf = rest of the run)
_GEMINI_LAST = [0.0]
_GEMINI_NOTED = set()


def gemini_retry_delay(msg):
    """Seconds Gemini asks us to wait ('Please retry in 41.5s' / retryDelay '41s'), else None."""
    for pat in (r"retry in (\d+(?:\.\d+)?)\s*s", r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s"):
        mt = re.search(pat, msg, re.I)
        if mt:
            return float(mt.group(1))
    return None


def gemini_error_kind(e):
    """daily (quota for the day is gone) | rate (per-minute limit) | overload (503 etc) |
    missing (model not available to this key) | other."""
    msg, code = str(e), getattr(e, "code", None)
    if code == 429 or "RESOURCE_EXHAUSTED" in msg:
        return "daily" if re.search(r"per ?day|PerDay|limit:\s*0\b", msg, re.I) else "rate"
    if code in (500, 502, 503, 504) or "UNAVAILABLE" in msg:
        return "overload"
    if code == 404 or "NOT_FOUND" in msg:
        return "missing"
    return "other"


def call_gemini(prompt, temperature=1.0):
    """One Gemini call that survives the free tier: when a model has used its DAILY quota it is
    dropped for the rest of the run and the next model in GEMINI_MODELS answers instead (quota is per
    model); 503 'high demand' gets two short retries, then the next model; per-minute 429s wait for
    the delay Gemini asks for. Raises QuotaExhausted only when no model is left."""
    last = None
    for rnd in range(2):
        for model in GEMINI_MODELS:
            if _GEMINI_SKIP.get(model, 0) > time.time():
                continue
            overloaded = limited = 0
            while True:
                gap = GEMINI_GAP - (time.time() - _GEMINI_LAST[0])
                if gap > 0:
                    time.sleep(gap)
                try:
                    resp = get_client().models.generate_content(
                        model=model,
                        contents=prompt,
                        config=genai_types.GenerateContentConfig(
                            temperature=temperature, response_mime_type="application/json"),
                    )
                    _GEMINI_LAST[0] = time.time()
                    if model != GEMINI_MODELS[0] and model not in _GEMINI_NOTED:
                        _GEMINI_NOTED.add(model)
                        log(f"[Gemini] answering with fallback model {model}")
                    return (resp.text or "").strip()
                except genai_errors.APIError as e:
                    _GEMINI_LAST[0] = time.time()
                    last, kind = e, gemini_error_kind(e)
                    if kind in ("daily", "missing"):
                        _GEMINI_SKIP[model] = float("inf")
                        why = "daily free quota used up" if kind == "daily" else "not available for this key"
                        log(f"[Gemini] {model}: {why} - trying the next model")
                        break
                    if kind == "rate" and limited < 3:
                        limited += 1
                        wait = min(60.0, gemini_retry_delay(str(e)) or 20.0) + 1.0
                        log(f"[Gemini] {model}: rate limit - waiting {wait:.0f}s ({limited}/3)")
                        time.sleep(wait)
                        continue
                    if kind == "overload" and overloaded < 2:
                        overloaded += 1
                        delay = 3 * 2 ** overloaded + random.uniform(0, 1)
                        log(f"[Gemini] {model}: {getattr(e, 'code', '')} busy - retrying in {delay:.0f}s")
                        time.sleep(delay)
                        continue
                    if kind in ("overload", "rate"):
                        _GEMINI_SKIP[model] = time.time() + 300
                        log(f"[Gemini] {model} keeps failing ({getattr(e, 'code', '')}) - trying the next model")
                        break
                    raise
        alive = [x for x in GEMINI_MODELS if _GEMINI_SKIP.get(x, 0) != float("inf")]
        if not alive:
            raise QuotaExhausted(
                "Gemini's free DAILY quota is used up on every model I may use ("
                + ", ".join(GEMINI_MODELS) + "). Nothing was uploaded. The quota resets at midnight "
                "Pacific time (16:00 in the Philippines during winter). Run again after that, add "
                "more models with GEMINI_FALLBACK_MODELS, or enable billing in Google AI Studio.")
        if rnd == 0:
            log("[Gemini] every model is busy - waiting 45s and trying once more")
            time.sleep(45)
            for x in alive:
                _GEMINI_SKIP.pop(x, None)
    raise last or RuntimeError("Gemini is unavailable")


def extract_json(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"[\{\[].*[\}\]]", text, re.S)
    data = json.loads(m.group(0) if m else text)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    return data


# ---- stage A: ideate hooks ---------------------------------------------------
# ---- hook types: what the first two seconds are made of --------------------------------------------
HOOK_TYPES = [
    ("scene", "mid-scene: drop the viewer into the moment, e.g. 'They said you're too sensitive. Listen closely.'"),
    ("phrase", "the exact words to say or to listen for, e.g. 'Say this when they force you to defend yourself.'"),
    ("callout", "e.g. 'If they say this, you're already being played.'"),
    ("contradiction", "e.g. 'Being the bigger person is exactly how they win.'"),
    ("forbidden", "e.g. 'Narcissists hope you never learn this.'"),
    ("prediction", "e.g. 'You'll hear this phrase right before they vanish.'"),
    ("truth", "an uncomfortable truth, e.g. 'You miss them because they trained you to.'"),
    ("stoic", "a Stoic flip, e.g. 'Marcus Aurelius would never have replied to that text.'"),
    ("number", "a number plus a payoff, e.g. 'Three phrases narcissists use right before they discard you.'"),
]
HOOK_TYPE_NAMES = {k for k, _ in HOOK_TYPES}
_HOOK_TYPE_OF = {}          # spoken opening -> its type (filled while the openings are generated)
# a usable opening has a person, a "you" or a number in it (not an abstract label)
HOOK_PULL = re.compile(r"\b(you|your|yourself|they|them|their|he|she|his|her|narcissists?|manipulators?|"
                       r"gaslighters?|silence|one|two|three|four|five|six|seven|\d+)\b")


def prompt_hooks(fmt, history, teaser, notes, concept=None):
    recent = [(h.get("hook") or "").strip() for h in history[-25:]]
    recent_block = "\n".join(f"- {r}" for r in recent if r) or "- (none yet)"
    return (
        "You write the OPENING LINE of YouTube Shorts for a US audience in the niche of "
        "narcissistic manipulation and Stoic resilience.\n"
        "The opening line is spoken in the first 2 seconds. Its only job: make a stranger who "
        "is scrolling stop and stay.\n\n"
        f"VIDEO FORMAT: {fmt['name']} - {fmt['brief']}\n"
        + (f"TOPIC LOCK: this video must deliver on this promise made in the last video: "
           f"'{teaser}'.\n" if teaser else "")
        + concept_block(concept)
        + "\nWrite 8 DIFFERENT opening lines, 4 to 9 words each, plain spoken English, no "
        "emojis. The opening is heard in the FIRST 2 SECONDS (about five words), so the tension must "
        "already be in the first five words: a person in a tense moment, what they say, or a bold claim. "
        "Studio data from this channel: about 60% of viewers swipe away within the first seconds; the best "
        "Short kept 58% of them and a label-style one ('Recognize This Subtle Guilt Trip Tactic') kept only "
        "29%.\nEach line gets a DIFFERENT type, chosen from:\n"
        + "".join(f"- {k}: {d}\n" for k, d in HOOK_TYPES)
        + "Each line must make a specific claim or name a specific situation. No generic advice, no "
        "preaching, never a label or a title read aloud.\n"
        "Never start with: 'Stop forgiving', 'You need to', 'Most people', 'Have you ever', "
        "'Did you know', 'Imagine', 'Are you', 'Here\'s the thing', 'Recognize', 'Signs of'.\n"
        "Never open with a BROAD QUESTION ('Why do narcissists...', 'What is gaslighting', 'How do you "
        "know if...', 'Do you ever...'): on this channel those kept only 27-31% of viewers past the first "
        "seconds, openings inside a tense moment or with a number kept 52-55%. Make a statement, a quote "
        "or a number; a question is allowed only if it names a specific person and moment.\n"
        + ("EVERY line must name the NUMBER of items as a word and the topic, e.g. 'Five stages "
           "every narcissistic relationship goes through.' or 'Seven ways narcissists punish "
           "you for leaving.'\n" if fmt.get("long") else "")
        + "\n"
        + notes
        + "RECENT VIDEOS - do not repeat or paraphrase these:\n" + recent_block + "\n\n"
        'Return ONLY valid JSON: {"hooks": [{"type": "<one of the types above>", "line": "..."}, ... 8 items]}'
    )


def hook_ok(h):
    """An opening that starts inside a moment or a claim: not a label read aloud, and with a person,
    a 'you' or a number in it."""
    low = h.lower()
    return (not any(low.startswith(b) for b in BAD_STARTS) and not broad_question(low)
            and bool(HOOK_PULL.search(low)))


def ideate_hooks(fmt, history, teaser, notes, concept=None):
    data = extract_json(call_gemini(prompt_hooks(fmt, history, teaser, notes, concept), 1.0))
    raw = data.get("hooks") if isinstance(data, dict) else data
    hooks, types = [], {}
    for item in raw or []:
        htype = None
        if isinstance(item, dict):                         # {"type": "scene", "line": "..."}
            htype = str(item.get("type") or "").strip().lower()
            item = item.get("line") or item.get("hook") or item.get("text") or ""
        h = clean_text(_strip_hashtags(str(item))).strip('" ')
        words = h.split()
        if not (4 <= len(words) <= 12):
            continue
        if any(h.lower().startswith(b) for b in BAD_STARTS):
            continue
        if h not in hooks:
            hooks.append(h)
            if htype in HOOK_TYPE_NAMES:
                types[h] = htype
    if len(hooks) < 3:
        raise ValueError(f"only {len(hooks)} usable hooks")
    strong = [h for h in hooks if hook_ok(h)]
    if len(strong) >= 3:                                    # drop abstract openings unless that leaves too few
        hooks = strong
    hooks = hooks[:8]
    _HOOK_TYPE_OF.update({h: types[h] for h in hooks if h in types})
    return hooks


HOOK_REFINE = os.environ.get("HOOK_REFINE", "1").strip().lower() not in ("0", "false", "no", "off")
_HOOK_SCORES = {}           # opening -> adjusted critic score from the last pick_best_hook call


def prompt_refine(shortlist, fmt=None):
    numbered = "\n".join(f"{i}. {h}" for i, h in enumerate(shortlist))
    is_long = bool(fmt and fmt.get("long"))
    return (
        "You sharpen the OPENING LINE of YouTube Shorts for a US audience in the niche of narcissistic "
        "manipulation and Stoic resilience. About 60% of viewers swipe away in the first 2 seconds, so the "
        "first five words decide everything.\n\n"
        "For EACH line below write 2 sharper rewrites of 4 to 9 words. Keep its idea and its kind of opening, "
        "but put the tension in the FIRST FIVE WORDS: a person in one specific moment, the exact words they "
        "say, or a bold claim. A specific situation beats a general statement ('When they force you to "
        "defend yourself' beats 'Manipulators twist your words'). Plain spoken English, no emojis, never a "
        "label or a title read aloud, never a broad question ('Why do...', 'What is...', 'How do...').\n"
        + ("Every rewrite must keep the NUMBER of items as a word and the topic.\n" if is_long else "")
        + f"\nLINES:\n{numbered}\n\n"
        'Return ONLY valid JSON: {"rewrites": [{"from": <index of the line>, "line": "..."}, ... 6 items]}'
    )


def refine_hooks(shortlist, fmt=None):
    """Sharper rewrites of the critic's top openings (same filters as the first round)."""
    data = extract_json(call_gemini(prompt_refine(shortlist, fmt), 0.9))
    raw = data.get("rewrites") if isinstance(data, dict) else data
    out = []
    for item in raw or []:
        src = None
        if isinstance(item, dict):
            try:
                src = int(item.get("from"))
            except (TypeError, ValueError):
                src = None
            item = item.get("line") or item.get("hook") or item.get("text") or ""
        h = clean_text(_strip_hashtags(str(item))).strip('" ')
        if not (4 <= len(h.split()) <= 12) or h in shortlist or h in out:
            continue
        if any(h.lower().startswith(b) for b in BAD_STARTS) or not hook_ok(h):
            continue
        out.append(h)
        if src is not None and 0 <= src < len(shortlist) and shortlist[src] in _HOOK_TYPE_OF:
            _HOOK_TYPE_OF[h] = _HOOK_TYPE_OF[shortlist[src]]
    return out[:6]


def pick_hook(hooks, history=None, fmt=None):
    """Round 1: the critic scores every opening. Round 2 (extra time on the first two seconds): the top 3
    are rewritten sharper and everything is scored again. Any failure in round 2 keeps the round-1 winner."""
    best = pick_best_hook(hooks, history)
    if not HOOK_REFINE or len(_HOOK_SCORES) < 3 or best not in _HOOK_SCORES:
        return best
    top = sorted(_HOOK_SCORES, key=_HOOK_SCORES.get, reverse=True)[:3]
    try:
        extra = refine_hooks(top, fmt)
        if not extra:
            return best
        winner = pick_best_hook(top + extra, history)
        log(f"[Hooks] second round: {len(extra)} sharper rewrites scored with the top 3 -> "
            + ("a rewrite won" if winner in extra else "the original held"))
        return winner
    except Exception as e:
        log(f"[Hooks] second round skipped ({str(e)[:100]}); keeping the first winner")
        return best


def hook_type_bonus(history, min_videos=3, min_total=8):
    """{hook type: -1.5..+1.5} from the REAL retention of the bot's own videos (stay score: share of views past
    the opening seconds + average % watched). {} until there is enough data (it needs the YouTube Analytics
    token, see get_token.py)."""
    rows = _stay_rows(history, "hook_type")
    if len(rows) < min_total:
        return {}
    vals = [v for _, v in rows]
    mu, sd = statistics.mean(vals), (statistics.pstdev(vals) or 1.0)
    by = {}
    for t, v in rows:
        by.setdefault(t, []).append(v)
    return {t: max(-1.5, min(1.5, 1.5 * (statistics.mean(v) - mu) / sd * min(1.0, len(v) / 5.0)))
            for t, v in by.items() if len(v) >= min_videos}


def hook_adjust(hook, history=None):
    """Points added to the critic's score: short beats long, a type used in the last videos is
    penalised (the openings keep changing), a type that really holds viewers gets a bonus."""
    adj = -min(1.5, 0.4 * max(0, len(hook.split()) - 9))
    t = _HOOK_TYPE_OF.get(hook)
    if t and history is not None:
        recent = [h.get("hook_type") for h in history[-3:]][::-1]          # newest first
        for pen, rt in zip((1.2, 0.6, 0.3), recent):
            if rt == t:
                adj -= pen
        adj += hook_type_bonus(history).get(t, 0.0)
    return adj


# ---- stage B: critic picks the winner ---------------------------------------
def prompt_pick(hooks):
    numbered = "\n".join(f"{i}. {h}" for i, h in enumerate(hooks))
    return (
        "You are a ruthless YouTube Shorts retention analyst. Score each opening line from 1 "
        "to 10 on:\n"
        "- STOP-POWER: would a bored stranger stop scrolling within 2 seconds?\n"
        "- FIRST FIVE WORDS (about 2 seconds): is the tension already there, a person in a moment or a "
        "bold claim? A label or a title read aloud scores 3 or lower.\n"
        "- SPECIFICITY: concrete situation or claim, not generic advice\n"
        "- CURIOSITY GAP: do they NEED the next sentence?\n"
        "- RELATABILITY: does someone dealing with a narcissist instantly recognise their life?\n"
        "- NOVELTY: not a cliche they have seen a thousand times\n"
        "Penalise anything vague, preachy, long-winded or that sounds written by an AI. Be "
        "harsh: most lines deserve 4-6.\n\n"
        f"OPENING LINES:\n{numbered}\n\n"
        'Return ONLY valid JSON: {"scores": [one number per line, same order], "best": <index>}'
    )


def pick_best_hook(hooks, history=None):
    _HOOK_SCORES.clear()
    data = extract_json(call_gemini(prompt_pick(hooks), 0.2))
    scores = data.get("scores") if isinstance(data, dict) else None
    best = None
    if isinstance(scores, list) and len(scores) == len(hooks):
        try:
            scores = [float(s) for s in scores]
            adj = [scores[i] + hook_adjust(hooks[i], history) for i in range(len(hooks))]
            best = max(range(len(hooks)), key=lambda i: adj[i])
            _HOOK_SCORES.update(zip(hooks, adj))
            log("[Hooks] scores: " + ", ".join(f"{s:.0f}" for s in scores)
                + (" | adjusted: " + ", ".join(f"{a:.1f}" for a in adj) if adj != scores else ""))
        except (TypeError, ValueError):
            best = None
    if best is None and isinstance(data, dict):
        try:
            best = int(data.get("best"))
        except (TypeError, ValueError):
            best = None
    if best is None or not (0 <= best < len(hooks)):
        best = 0
    return hooks[best]


# ---- stage C: write the full package ----------------------------------------
def word_limits(fmt):
    if fmt.get("long"):
        return LONG_HARD_WORDS
    return DEEP_HARD_WORDS if fmt.get("deep") else (SCRIPT_MIN_WORDS, SCRIPT_MAX_WORDS)


def prompt_script(fmt, ending, target, hook, history, teaser, notes, concept=None):
    recent = [(h.get("title") or "").strip() for h in history[-25:]]
    recent_block = "\n".join(f"- {r}" for r in recent if r) or "- (none yet)"
    is_long = bool(fmt.get("long"))
    abs_lo, abs_hi = word_limits(fmt)
    is_deep = bool(fmt.get("deep")) and not is_long
    spread = 18 if is_long else (12 if is_deep else 8)
    lo, hi = max(abs_lo, target - spread), min(abs_hi, target + spread)
    if hook:
        hook_rule = f'The FIRST sentence must be EXACTLY: "{hook}"'
    elif is_long:
        hook_rule = ("The FIRST sentence is the hook (12 words max): promise the NUMBER of items "
                     "and the topic, e.g. 'Five stages every narcissistic relationship goes "
                     "through.' It must make them NEED the next sentence.")
    else:
        hook_rule = ("The FIRST sentence is the hook (9 words max): name a painfully specific "
                     "situation, promise a number plus a payoff, or contradict a belief the "
                     "viewer holds. It must make them NEED the next sentence.")
    if is_long:
        sentence_rule = "Short sentences, average 8 words, none over 16. Speak directly to 'you'."
        structure_rule = (
            "Structure: the hook; then ONE sentence that teases the LAST item ('The last one is "
            "the one nobody warns you about.'); then the items in order. EVERY item starts with "
            "the exact words 'Number one.' 'Number two.' and so on (spelled as words, never "
            "digits). Never use the word 'number' anywhere else. Each item = a 2-4 word label, one real-life example (what they say or do) "
            "and one short insight, about 18-22 words in total. Choose the number of items (4 to "
            "6) so the whole script fits the word count (the whole video runs about 50 seconds). Then the ending.")
        loop_rule = ("Keep the open loop alive: the LAST item is the most painful or most useful "
                     "one and it pays off the tease. No filler intro, no recap.")
    elif is_deep:
        sentence_rule = "Short sentences, average 7 words, none over 14. Speak directly to 'you'."
        structure_rule = ("Structure (a deeper Short of about 40 seconds): the hook; then ONE concrete moment "
                          "with the exact words they say; then what you say or do back, word for word; then "
                          "what happens next or why it works (a second step, never a repeat of the first); "
                          "then the insight that reframes it; then the ending. Every sentence adds a NEW "
                          "fact, example or step. No filler, no recap, no repeating the hook.")
        loop_rule = ("Keep an open loop: hold the sharpest payoff for the second half. No filler "
                     "intro, no 'let me explain', no recap.")
    else:
        sentence_rule = "Short sentences, average 7 words, none over 14. Speak directly to 'you'."
        structure_rule = ("Structure: hook, then ONE concrete moment (a short scene, exact phrase "
                          "or specific example, never abstract advice), then the insight that "
                          "reframes it, then the ending.")
        loop_rule = ("Keep an open loop: hold the sharpest payoff for the second half. No filler "
                     "intro, no 'let me explain', no recap.")
    if is_long:
        title_rule = ("max 60 characters, MUST name the number of items within its first five words "
                      "and the topic. Title shape for THIS video: "
                      + ((concept or {}).get("title_text") or "starts with the number, like '4 Stages of "
                         "Narcissistic Abuse'")
                      + ". Do not copy the example. If it reads naturally, use the main words of "
                      "target_search. No hashtags, no quotation marks, different opening words from "
                      "the recent titles below.")
        banner_rule = ("the number plus the SPECIFIC situation or tactic in 3 to 8 words, e.g. '5 PUNISHMENTS "
                       "WHEN A NARCISSIST SAYS I LOVE YOU' or '4 STAGES OF NARCISSISTIC ABUSE'. Readable in "
                       "one second with the SOUND OFF.")
    else:
        title_rule = ("max 60 characters. Title shape for THIS video: "
                      + ((concept or {}).get("title_text") or "curiosity or a direct challenge")
                      + ". Do not copy the example. If it reads naturally, use the main words of "
                      "target_search. No hashtags, no quotation marks, different opening words from "
                      "the recent titles below.")
        banner_rule = ("3 to 7 words shown on screen from frame 1 (first 3 seconds). Call out ONE SPECIFIC "
                       "SITUATION the viewer lives through, never a broad topic. Shapes that work (vary "
                       "them): 'WHEN THEY FORCE YOU TO DEFEND YOURSELF', 'IF THEY SAY I LOVE YOU AGAIN', "
                       "'THEY SAY YOU ARE TOO SENSITIVE'. Bad: 'GASLIGHTING', 'NARCISSIST TACTICS'. Must "
                       "make sense with the SOUND OFF and be readable in one second. Complement the "
                       "spoken hook, do not copy it.")
    n_queries = 10 if is_long else 6
    return (
        "You write viral YouTube Shorts for a US audience in the niche of narcissistic "
        "manipulation and Stoic resilience.\n"
        "GOAL: the viewer must not swipe in the first 2 seconds, must watch to the end, and "
        "should want to replay" + (" and to subscribe for the next list" if is_long else "") + ".\n\n"
        f"FORMAT: {fmt['name']} - {fmt['brief']}\n"
        + (f"TOPIC LOCK: deliver on this promise made in the last video: '{teaser}'.\n"
           if teaser else "")
        + concept_block(concept)
        + "\nRULES FOR THE SPOKEN SCRIPT (field \"script\"):\n"
        f"1. About {target} words (between {lo} and {hi}). English only, plain spoken words, no "
        "emojis, hashtags or stage directions.\n"
        f"2. {hook_rule}\n"
        f"3. {sentence_rule}\n"
        f"4. {structure_rule}\n"
        f"5. {loop_rule}\n"
        f"6. {ending_rule(ending, concept)}\n"
        "7. No fake quotes. If you mention a Stoic, paraphrase the idea; never invent words and "
        "attribute them to a real person. No invented statistics or studies.\n"
        "8. Never diagnose real people. Never encourage revenge, harassment or self-harm.\n"
        "9. Avoid AI filler: journey, tapestry, unlock, delve, in today's world.\n"
        "10. SAY the key words of \"target_search\" (see OTHER FIELDS) aloud within the first two "
        "sentences, naturally: the spoken transcript is what YouTube indexes.\n"
        + ("11. RE-HOOK: right before the LAST item add one short pivot sentence (4 to 8 words) that "
           "resets curiosity, in different words every video, e.g. 'And the last one is the dangerous "
           "one.' The last item must pay it off.\n"
           if is_long else
           "11. RE-HOOK: about halfway through, ONE short pivot sentence (4 to 8 words) that resets "
           "curiosity, in different words every video, e.g. 'But that is not the dangerous part.' or "
           "'Now watch what happens next.' Hold the real payoff until after it, in the last third.\n")
        + "\nOTHER FIELDS:\n"
        f"- \"on_screen_hook\": {banner_rule}\n"
        f"- \"title\": {title_rule}\n"
        "- \"target_search\": the exact search phrase (3 to 8 words, lowercase) a viewer would type into "
        "YouTube to find this video. If REAL VIEWER SEARCHES were given above, copy the closest one "
        "verbatim.\n"
        "- \"description\": 1-2 sentences. The FIRST sentence contains target_search naturally (never "
        "stuffed or repeated), the second says what the viewer learns. No hashtags, no links.\n"
        "- \"hashtags\": array of 4 single-word lowercase hashtags WITHOUT the # symbol: the first is the "
        "topic itself (for example gaslighting or lovebombing), then broader niche words. Only tags that "
        "closely match this video.\n"
        f"- \"visual_queries\": array of {n_queries} stock-footage search terms (2-4 plain words) "
        "in the order of the story, one per beat of the script, each showing what is literally "
        "happening at that moment. The FIRST query must be a sharp, well-lit shot of what the "
        "OPENING LINE literally describes, because the viewer sees it during the first two "
        "seconds and it must match the words they hear (opening line 'They lied in the team "
        "chat' -> 'typing laptop office'; 'Say this when they interrupt you' -> 'man "
        "interrupting meeting'). Always a PERSON, hands or a phone, never an empty scene; when "
        "the line is abstract, use a close-up of ONE PERSON showing a clear emotion (worried "
        "face, tense hands, person alone at a window in daylight). Prefer people, emotion and "
        "symbolic objects: person ignored in a meeting, "
        "hands gripping a table, silhouette walking in fog, shattered mirror, chess pieces, "
        "locked door. NEVER romance (no couples, hugging, kissing, wedding, love), NEVER food or "
        "drinks, babies, pets, sports, parties, and NO landscapes, sky, stars or mountains unless "
        "clearly a metaphor. Concrete things that exist as stock video, no abstract words. All "
        "different.\n"
        "- \"next_teaser\": 3 to 7 words promising the NEXT video's topic, e.g. 'The three-word "
        "phrase that ends gaslighting'. It must be a different topic from this video."
        + (f" The next video is already planned: it will be about \"{concept['next_idea']}\", so "
           "promise exactly that." if (concept or {}).get("next_idea") else "")
        + "\n\n"
        + notes
        + "RECENT TITLES - do not repeat:\n" + recent_block + "\n\n"
        "Return ONLY valid JSON with exactly these keys: script, on_screen_hook, title, "
        "target_search, description, hashtags, visual_queries, next_teaser."
    )


def _same_sentence(a, b):
    norm = lambda s: re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()
    return norm(a) == norm(b)


def normalize_post(data, fmt_name, ending="mic_drop", hook=None):
    script = clean_text(_strip_hashtags(str(data.get("script", ""))))
    script = re.sub(r"(?i)^script:\s*", "", script)

    if hook:
        hook = hook.strip()
        if hook[-1] not in ".!?":
            hook += "."
        if not _same_sentence(first_sentence(script), hook):
            rest = script[len(first_sentence(script)):].strip()
            script = f"{hook} {rest}".strip()
    spoken_hook = first_sentence(script)

    on_screen = clean_text(str(data.get("on_screen_hook", "")))
    if not on_screen:
        on_screen = " ".join(spoken_hook.split()[:7])
    on_screen = " ".join(on_screen.split()[:8]).rstrip(".,;:")

    title = clean_text(_strip_hashtags(str(data.get("title", "")))).replace('"', "")
    title = title.strip(" -|:")
    if not title:
        title = spoken_hook
    if len(title) > 60:
        title = title[:60].rsplit(" ", 1)[0].rstrip(",;:-")

    tags = []
    for t in data.get("hashtags", []) or []:
        t = re.sub(r"[^a-z0-9]", "", str(t).lower())
        if t and t not in tags:
            tags.append(t)
    for base in ("narcissist", "stoicism", "mindset"):
        if len(tags) >= 5:
            break
        if base not in tags:
            tags.append(base)

    queries = []
    for q in data.get("visual_queries", []) or []:
        q = clean_text(str(q)).lower()[:40]
        if q and q not in queries:
            queries.append(q)

    target = clean_text(_strip_hashtags(str(data.get("target_search", "")))).lower().strip(' ."\'')
    target = " ".join(target.split()[:10])
    if len(target.split()) < 2:
        target = ""

    teaser = clean_text(_strip_hashtags(str(data.get("next_teaser", "")))).strip(' ."\'')
    teaser = " ".join(teaser.split()[:7])
    if len(teaser.split()) < 2:
        teaser = ""

    if teaser:
        cta_lines = ["FOLLOW FOR THE NEXT RULE:", teaser.upper()]
    else:
        cta_lines = [CHANNEL_CTA.upper()]

    return {
        "format": fmt_name,
        "ending": ending,
        "script": script,
        "hook": spoken_hook,
        "on_screen_hook": on_screen,
        "title": title,
        "description": clean_text(_strip_hashtags(str(data.get("description", "")))),
        "hashtags": tags[:5],
        "visual_queries": queries[:10],
        "target_search": target,
        "next_teaser": teaser,
        "cta_lines": cta_lines,
    }


def validate_post(post, history, lo=SCRIPT_MIN_WORDS, hi=SCRIPT_MAX_WORDS):
    hard, soft = [], []
    n = len(post["script"].split())
    if n < lo:
        hard.append(f"script too short ({n} words)")
    if n > hi:
        hard.append(f"script too long ({n} words)")
    low = post["script"].lower()
    if any(low.startswith(b) for b in BAD_STARTS):
        soft.append("weak hook opening")
    elif broad_question(low):
        soft.append("opens with a broad question (state a moment, a quote or a number instead)")
    if len(post["hook"].split()) > 12:
        soft.append("hook too long")
    ob = str(post.get("on_screen_hook") or "").lower()
    if ob and not re.search(r"\b(they|them|their|you|your|he|she|says?|said|when|if|why|how|one|two|three|"
                            r"four|five|six|seven)\b|\d|[\"']", ob):
        soft.append("on-screen text is a broad topic, not a specific situation")
    if any(a in low for a in AI_ISMS):
        soft.append("AI-sounding filler")
    sents = split_sentences(post["script"])
    if sents and max(len(s.split()) for s in sents) > 18:
        soft.append("a sentence is too long")
    if post.get("ending") == "comment" and "comment" not in " ".join(sents[-2:]).lower():
        soft.append("comment ending missing")
    if post.get("ending") == "next_part" and not re.search(r"(?i)\bpart\b", " ".join(sents[-2:])):
        soft.append("next-part tease missing")
    if any(f["name"] == post.get("format") and f.get("long") for f in FORMATS):
        expect = 1
        for m_ in re.findall(r"(?i)\bnumber (one|two|three|four|five|six|seven)\b", post["script"]):
            if ORDINALS[m_.lower()] == expect:
                expect += 1
        if expect - 1 < 4:
            soft.append("items must start 'Number one.' 'Number two.' ... in order")
        first5 = " ".join(post["title"].split()[:5]).lower()
        if not (re.search(r"\d", first5) or re.search(r"\b(one|two|three|four|five|six|seven)\b", first5)):
            soft.append("title must name the number of items within its first five words")
    key = " ".join(low.split()[:5])
    for h in history[-40:]:
        if " ".join(str(h.get("script", "")).lower().split()[:5]) == key:
            soft.append("hook repeats a recent video")
            break
    opener = " ".join(low.split()[:2])
    if sum(" ".join(str(h.get("script", "")).lower().split()[:2]) == opener for h in history[-10:]) >= 3:
        soft.append("opening words are overused lately")
    sim, other = max_similarity(post["script"], history)
    if sim >= SIM_HARD:
        hard.append(f"near-duplicate of '{other}' ({sim:.0%} shared phrases)")
    elif sim >= SIM_SOFT:
        soft.append(f"too similar to '{other}' ({sim:.0%} shared phrases)")
    return hard, soft


def pick_format(history):
    forced = [f for f in FORMATS if f["name"] == FORCE_FORMAT]
    if forced:
        log(f"[Script] format forced: {FORCE_FORMAT}")
        return forced[0]
    recent = [h.get("format") for h in history[-2:]]
    last = recent[-1] if recent else None
    # variety: no format twice in a row; short formats also skip the one before that
    # (the long list may come back every other video - it is the channel's best converter)
    pool = [f for f in FORMATS if f["name"] != last and (f.get("long") or f["name"] not in recent)] or FORMATS
    stay = format_stay(history)                            # which formats keep viewers past the opening
    subs_rate = format_subs_rate(history)                  # subscribers per 1,000 views beats raw views
    perf = stay or subs_rate or format_performance(history)
    in_pool = [(perf[f["name"]], f) for f in pool if f["name"] in perf]
    if len(in_pool) >= 3 and _rng.random() < 0.6:
        top = [f for _, f in sorted(in_pool, key=lambda x: x[0], reverse=True)[:2]]
        log(("[Learn] exploiting formats that keep viewers watching (not swiping away): " if stay
             else "[Learn] exploiting formats that win subscribers: " if subs_rate
             else "[Learn] exploiting best-performing formats: ") + ", ".join(f["name"] for f in top))
        return _rng.choice(top)
    weights = [FORMAT_PRIOR.get(f["name"], 1.0) for f in pool]
    return _rng.choices(pool, weights=weights)[0]


# ============================================================
# 2b. CONNECTED SERIES (Part 1, 2, 3 ... so a viewer has a reason to come back)
# ============================================================
# Studio: only ~2% of viewers come back, and a Short has nothing to click into. A series gives every
# Short a next step: each part stands on its own (hook + payoff) AND ends by promising the next part,
# the parts share a numbered title, a YouTube playlist, and later a long-form "complete guide".
def load_series(path=None):
    empty = {"active": None, "finished": [], "playlists": {}}
    try:
        data = json.loads(Path(path or SERIES_FILE).read_text(encoding="utf-8"))
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty
    for k, v in empty.items():
        data.setdefault(k, v)
    return data


def save_series(state, path=None):
    state["finished"] = list(state.get("finished") or [])[-30:]
    Path(path or SERIES_FILE).write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def find_series(state, sid):
    s = state.get("active")
    if s and s.get("id") == sid:
        return s
    return next((x for x in state.get("finished", []) if x.get("id") == sid), None)


def next_part(state, now=None):
    """(series, part): the next unpublished part of the active series, else (None, None).
    A series that has been open for SERIES_MAX_AGE_DAYS is closed, so one failed run can never block it."""
    s = state.get("active")
    if not s:
        return None, None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    pending = [p for p in s.get("parts", []) if not p.get("video_id")]
    started = _parse_date(s.get("started"))
    if not pending or (started and (now - started).days >= SERIES_MAX_AGE_DAYS):
        if pending:
            s["abandoned"] = True
        state["finished"].append(s)
        state["active"] = None
        return None, None
    return s, pending[0]


def record_part(state, sid, n, video_id, title):
    """Mark a part as published; a series whose last part is out moves to 'finished'."""
    s = find_series(state, sid)
    if not s:
        return None
    for p in s["parts"]:
        if p["n"] == n:
            p["video_id"], p["title"] = video_id, title
    if state.get("active") is s and all(p.get("video_id") for p in s["parts"]):
        state["finished"].append(s)
        state["active"] = None
    return s


def prompt_series(n, searches, recent_names, recent_titles, teaser="", topic_hint=""):
    fmts = "\n".join(f"- {f['name']}: {f['brief'][:100]}" for f in FORMATS)
    real = "\n".join(f"- {q}" for q in searches) or "- (none available)"
    rec = "\n".join(f"- {r}" for r in (recent_names + recent_titles) if r) or "- (none yet)"
    return (
        f"You plan a SERIES of {n} connected YouTube Shorts for a US audience in the niche of narcissistic "
        "manipulation and Stoic resilience.\n"
        "Why: a viewer who finishes one Short must have a reason to watch the next one and to follow the "
        "channel.\n\n"
        "RULES:\n"
        f"- ONE narrow topic seen from {n} different angles, in an order that builds (for example: what it "
        "really is, why it works on you, the exact reply that ends it, what to do on day three).\n"
        "- Each part is complete on its own for someone who has seen none of the others (its own hook, its own "
        "payoff) and still makes them want the next part.\n"
        "- No part repeats another part's idea. Concrete situations. Never diagnose real people. No invented "
        "statistics or studies.\n"
        "- \"name\": 2 to 6 plain, searchable words (for example 'The Silent Treatment Playbook'). No colons, "
        "never the word 'part'.\n"
        "- For each part: \"topic\" (one sentence: what this part teaches), \"promise\" (3 to 7 words telling a "
        "viewer what this part delivers; the PREVIOUS part shows it at its end), \"search\" (what a viewer would "
        "type into YouTube to find this part: use the closest of the REAL SEARCHES below if one fits, otherwise "
        "a 3 to 7 word phrase) and \"format\" (exactly one of the formats below).\n"
        "- Use \"numbered_list\" at most once, and only for a part that really is a list (stages, signs, phrases, "
        "ways).\n\n"
        + (f"PART 1 MUST DELIVER this promise made by the previous video: '{teaser}'.\n\n" if teaser else "")
        + topic_hint
        + f"REAL YOUTUBE SEARCHES right now:\n{real}\n\n"
        f"FORMATS:\n{fmts}\n\n"
        f"RECENT SERIES AND TITLES (do not repeat or paraphrase):\n{rec}\n\n"
        'Return ONLY valid JSON: {"name": "...", "parts": [{"topic": "...", "promise": "...", '
        f'"search": "...", "format": "..."}}, ... {n} items]}}'
    )


def normalize_series(data):
    """A validated series dict (id, name, parts) or None."""
    if not isinstance(data, dict):
        return None
    name = clean_text(str(data.get("name", ""))).strip(' ."\'')
    name = re.sub(r"(?i)\bpart\b.*$", "", name).strip(" -:|")
    name = " ".join(name.split()[:7])
    raw = data.get("parts")
    if len(name.split()) < 2 or not isinstance(raw, list) or len(raw) < 3:
        return None
    fmt_names = {f["name"] for f in FORMATS}
    parts, lists = [], 0
    for i, p in enumerate(raw[:5], 1):
        if not isinstance(p, dict):
            return None
        topic = clean_text(str(p.get("topic", ""))).strip()
        promise = " ".join(clean_text(_strip_hashtags(str(p.get("promise", "")))).strip(' ."\'').split()[:8])
        if len(topic.split()) < 4 or len(promise.split()) < 2:
            return None
        search = clean_text(str(p.get("search", ""))).lower().strip(' ."\'')
        search = " ".join(search.split()[:9]) if len(search.split()) >= 2 else ""
        fmt = str(p.get("format", "")).strip()
        fmt = fmt if fmt in fmt_names else None
        if fmt == "numbered_list":
            lists += 1
            fmt = fmt if lists == 1 else None
        parts.append({"n": i, "topic": topic[:300], "promise": promise, "search": search, "format": fmt,
                      "video_id": None, "title": None})
    now = datetime.datetime.now(datetime.timezone.utc)
    return {"id": f"s{now:%Y%m%d%H%M%S}{_rng.randint(0, 999):03d}", "name": name, "started": now.isoformat(timespec="seconds"),
            "target_search": parts[0]["search"], "playlist_id": None, "parts": parts}


def plan_series(history, searches, state=None, teaser=""):
    """One Gemini call that plans a 3-4 part series. None when it fails (the video is then standalone)."""
    n = _rng.choice([3, 4, 4])
    names = [s.get("name") for s in (state or {}).get("finished", [])[-8:]]
    names += [h.get("series_name") for h in history[-15:] if h.get("series_name")]
    titles = [h.get("title") for h in history[-12:]]
    recent = list(dict.fromkeys(x for x in names if x))
    tb = topic_bonus(history)
    series, avoid = None, ""
    for attempt in (1, 2):
        try:
            series = normalize_series(extract_json(call_gemini(
                prompt_series(n, searches, recent, titles, teaser, series_topic_hint(history, avoid)), 1.0)))
        except QuotaExhausted:
            raise
        except Exception as e:
            log(f"[Series] planning failed ({str(e)[:80]}); this video is standalone")
            return None
        if not series:
            log("[Series] the plan was unusable; this video is standalone")
            return None
        topic = topic_of_text(series_text(series))
        if not tb or tb.get(topic, 0.0) > -0.25:
            break                                                   # not a weak topic (or no data): keep it
        if _rng.random() < TOPIC_EXPLORE:
            log(f"[Topics] '{series['name']}' is about a weak topic ({TOPIC_LABELS.get(topic, topic)}); "
                "kept on purpose to keep testing it")
            break
        if attempt == 1:
            log(f"[Topics] the planned series is about a weak topic ({TOPIC_LABELS.get(topic, topic)}): asking for a stronger one")
            avoid = topic
            continue
        log("[Topics] the second plan is weak too: this video is standalone")
        return None
    log(f"[Series] new series '{series['name']}' with {len(series['parts'])} parts: "
        + " | ".join(p["promise"] for p in series["parts"]))
    return series


def series_context(series, part):
    parts = series["parts"]
    nxt = next((p for p in parts if p["n"] == part["n"] + 1), None)
    return {"id": series["id"], "name": series["name"], "n": part["n"], "of": len(parts),
            "topic": part["topic"], "next_promise": nxt["promise"] if nxt else "",
            "next_topic": nxt["topic"] if nxt else "",
            "earlier": [p["title"] for p in parts if p["n"] < part["n"] and p.get("title")]}


def title_with_part(title, n, of=None):
    """'Why Silence Works On You' -> 'Why Silence Works On You (Part 2)'; keeps the whole title under 66 characters."""
    suffix = f" (Part {n})"
    base = re.sub(r"(?i)\s*[\(\[\-:|]?\s*part\s*\d+(\s*(of|/)\s*\d+)?\s*[\)\]]?\s*$", "", title or "").strip()
    if len(base) + len(suffix) > 66:
        base = base[: 66 - len(suffix)].rsplit(" ", 1)[0].rstrip(",;:-")
    return base + suffix


def ending_rule(ending, concept=None):
    s = (concept or {}).get("series")
    if ending == "next_part" and s and s.get("next_promise"):
        return (f"FINAL sentence: a spoken tease of the NEXT part, 14 words or fewer, that starts with "
                f"'Part {s['n'] + 1}' and says what it delivers: {s['next_promise']}. For example 'Part three "
                "shows the one reply that ends it.' Use your own words.")
    return ENDINGS.get(ending, ENDINGS["mic_drop"])


def len_mode_stats(history, min_views=100):
    """{'deep': [stay scores], 'std': [stay scores]} for videos with a recorded len_mode and real data."""
    out = {"deep": [], "std": []}
    for h in aged_entries(history):
        m = h.get("len_mode")
        sc = stay_score(h)
        if m in out and sc is not None and (h.get("a_views") or h.get("views") or 0) >= min_views:
            out[m].append(sc)
    return out


def deep_share(history, min_each=4, margin=4.0):
    """Chance that a non-list Short is written 'deep'. DEEP_SHARE sets the start (0 = never). Once there are
    `min_each` videos of each kind with data: deep clearly better (stay score +margin) -> 0.65, clearly worse -> 0.2,
    otherwise the start. Always bounded so both kinds keep being tested."""
    base = DEEP_START
    if base <= 0:
        return 0.0
    st = len_mode_stats(history)
    if len(st["deep"]) >= min_each and len(st["std"]) >= min_each:
        diff = statistics.mean(st["deep"]) - statistics.mean(st["std"])
        if diff >= margin:
            return max(base, 0.65)
        if diff <= -margin:
            return min(base, 0.2)
    return base


def pick_len_mode(fmt, history, rng=None):
    """fmt (maybe a copy flagged deep=True) for this video. Lists and one-phrase formats are never changed."""
    if fmt.get("long") or fmt.get("name") not in DEEP_FORMATS or FORCE_FORMAT:
        return fmt
    share = deep_share(history)
    if share > 0 and (rng or _rng).random() < share:
        return dict(fmt, deep=True)
    return fmt


def len_mode_of(fmt):
    return "list" if fmt.get("long") else ("deep" if fmt.get("deep") else "std")


def add_spoken_cta(post, ending, history, rng=None):
    """Append one short follow line to a mic-drop Short (a share of them, see SPOKEN_CTA_SHARE). Returns the line
    or ''. Never touches loop/comment endings or parts that already promise the next part."""
    if SPOKEN_CTA_SHARE <= 0 or ending != "mic_drop":
        return ""
    r = rng or _rng
    if r.random() >= SPOKEN_CTA_SHARE:
        return ""
    used = {(h.get("spoken_cta") or "") for h in history[-3:]}
    pool = [c for c in SPOKEN_CTAS if c not in used] or list(SPOKEN_CTAS)
    line = r.choice(pool)
    script = post["script"].rstrip()
    if script and script[-1] not in ".!?":
        script += "."
    post["script"] = script + " " + line
    post["spoken_cta"] = line
    return line


def generate_post(history, series_state=None):
    left = unused_ideas(history)
    use_series = series_state is not None and SERIES_ENABLED and not FORCE_FORMAT
    s_active, part = next_part(series_state) if use_series else (None, None)
    idea = None if part else (left[0] if left else None)     # the next promised part comes before the creator's ideas
    planned = None
    if use_series and part is None and idea is None and not (history and history[-1].get("series_id")):
        # a standalone slot (the video after a finished series is always standalone): plan the next series
        teaser0 = pending_teaser(history)
        planned = demand_hints(history, teaser0)
        plan = plan_series(history, planned, series_state, teaser0)
        if plan:
            series_state["active"] = plan
            s_active, part = plan, plan["parts"][0]
    fmt = pick_format(history)
    if part and part.get("format") and not FORCE_FORMAT:
        fmt = next((f for f in FORMATS if f["name"] == part["format"]), fmt)
    if idea and idea.get("format") and not FORCE_FORMAT:
        fmt = next((f for f in FORMATS if f["name"] == idea["format"]), fmt)
    fmt = pick_len_mode(fmt, history)                          # a share of the non-list Shorts are written deeper
    is_long = bool(fmt.get("long"))
    ew = LONG_ENDING_WEIGHTS if is_long else ENDING_WEIGHTS
    if part and part["n"] < len(s_active["parts"]):
        ending = "next_part"                                 # every part but the last promises the next one aloud
    else:
        ending = _rng.choices(list(ew), weights=list(ew.values()))[0]
    target = (_rng.randint(*LONG_WORDS) if is_long else
              _rng.randint(*DEEP_WORDS) if fmt.get("deep") else _rng.randint(34, 56))
    if part:
        teaser = part["promise"] if part["n"] > 1 else ""   # the previous part promised exactly this
        searches = [part["search"]] if part.get("search") else []
    else:
        # the creator's own idea beats the 'next rule' promise of the previous video (see next_idea below)
        teaser = "" if idea else pending_teaser(history)
        searches = [] if idea else (planned if planned is not None else demand_hints(history, teaser))
    concept = pick_concept(history, idea, is_long, left[1] if len(left) > 1 else None, searches)
    if part:
        concept["series"] = series_context(s_active, part)
    notes = performance_notes(history)
    tb_now = topic_bonus(history)
    if tb_now:
        log("[Topics] by real views: " + ", ".join(f"{t} {v:+.2f}" for t, v in sorted(tb_now.items(), key=lambda x: -x[1])))
    log(f"[Script] format={fmt['name']} length={len_mode_of(fmt)} ending={ending} target={target} words"
        + (f" | series '{s_active['name']}' part {part['n']}/{len(s_active['parts'])}" if part else "")
        + (f" | delivering teaser: {teaser}" if teaser else "")
        + (f" | creator idea: {idea['text'][:70]}" if idea else
           f" | setting={concept['setting']}")
        + f" angle={concept['lens']} voice={concept['stance']}")

    def finish(post):
        post.update({"idea": concept["idea"], "setting": concept["setting"], "lens": concept["lens"],
                     "stance": concept["stance"], "title_shape": concept["title_shape"],
                     "searches": concept["searches"], "style": pick_style(history),
                     "hook_type": _HOOK_TYPE_OF.get(hook) if hook else None,
                     "len_mode": len_mode_of(fmt)})
        sc = concept.get("series")
        if sc:
            post["title"] = title_with_part(post["title"], sc["n"])
            post["series"] = {"id": sc["id"], "name": sc["name"], "n": sc["n"], "of": sc["of"]}
            if sc["next_promise"]:
                post["next_teaser"] = sc["next_promise"]
                post["cta_lines"] = [f"PART {sc['n'] + 1} NEXT:", sc["next_promise"].upper()]
            else:                                            # last part: nothing left to promise
                post["next_teaser"] = ""
                post["cta_lines"] = [CHANNEL_CTA.upper()]
        cta = add_spoken_cta(post, ending, history)
        if cta:
            log(f"[CTA] spoken end line added: {cta}")
        return post

    hook = None
    try:
        hooks = ideate_hooks(fmt, history, teaser, notes, concept)
        hook = pick_hook(hooks, history, fmt)
        log(f"[Hooks] winner ({_HOOK_TYPE_OF.get(hook, 'type unknown')}): {hook}")
    except QuotaExhausted:
        raise
    except Exception as e:
        log(f"[Hooks] tournament skipped ({e}); writing without a locked hook")

    best, best_key = None, None
    for attempt in range(1, 4):
        try:
            data = extract_json(call_gemini(
                prompt_script(fmt, ending, target, hook, history, teaser, notes, concept), 0.9))
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except QuotaExhausted:
            raise
        except Exception as e:
            log(f"[Script] attempt {attempt}: unusable response ({e})")
            continue
        post = normalize_post(data, fmt["name"], ending, hook)
        hard, soft = validate_post(post, history, *word_limits(fmt))   # only the absolute word range is hard
        if hard:
            log(f"[Script] attempt {attempt}: rejected - {', '.join(hard)}")
            continue
        key = (len(soft), max_similarity(post["script"], history)[0])
        if best is None or key < best_key:
            best, best_key = post, key
        if not soft:
            return finish(post)
        log(f"[Script] attempt {attempt}: {', '.join(soft)} - regenerating")
    if best:
        return finish(best)
    raise RuntimeError("Gemini did not return a usable script after 3 attempts")


# ============================================================
# 3. STOCK FOOTAGE (Pexels portrait + Pixabay, motion-aware)
# ============================================================
# Footage that does not fit this channel (romance, food, sport, pets, postcards of scenery).
# Pexels gives a title slug and Pixabay a tag list; both are checked as whole words.
OFF_TONE = re.compile(
    r"\b(couples?|hug|hugs|hugging|hugged|kiss|kisses|kissing|kissed|romantic|romance|wedding|"
    r"bride|groom|valentines?|honeymoon|cuddl\w*|embrac\w*|lovers?|love|loving|dating|"
    r"baby|babies|newborn|toddlers?|kids?|children|"
    r"food|cooking|chef|recipe|burgers?|pizza|coffee|latte|cocktails?|wine|beer|dessert|cake|"
    r"yoga|workout|fitness|bikini|swimsuit|lingerie|"
    r"milky|galaxy|nebula|aurora|starry|fuji|beach|vacation|holiday|christmas|party|dancing|"
    r"dance|baseball|pitcher|football|soccer|basketball|golf|tennis|surfing|"
    r"puppy|puppies|kitten|cat|cats|dog|dogs)\b", re.I)


def _slug_tags(url):
    """'https://www.pexels.com/video/a-couple-hugging-3195394/' -> 'a couple hugging'."""
    slug = (url or "").rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"-\d+$", "", slug).replace("-", " ")


def filter_off_tone(cands, query="", keep_if_empty=False):
    """Drop clips whose tags say romance/food/sport/pets/scenery. A word the search itself asked
    for is allowed. With keep_if_empty a pool that would end up empty is returned unchanged."""
    if not cands:
        return cands
    stems = {w[:4] for w in re.findall(r"[a-z]+", (query or "").lower())}
    ok = []
    for c in cands:
        hits = [h.lower() for h in OFF_TONE.findall(c.get("tags") or "")]
        if hits and any(h[:4] not in stems for h in hits):
            continue
        ok.append(c)
    if len(ok) < len(cands):
        log(f"[Stock] '{query}': skipped {len(cands) - len(ok)} off-tone clip(s)")
    return ok if (ok or not keep_if_empty) else cands


def search_pexels(query):
    if not PEXELS_API_KEY:
        return []
    try:
        r = requests.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": PEXELS_API_KEY},
            params={"query": query, "orientation": "portrait", "size": "medium", "per_page": 20},
            timeout=30,
        )
        if r.status_code != 200:
            log(f"[Pexels] '{query}' -> HTTP {r.status_code}")
            return []
        out = []
        for v in r.json().get("videos", []):
            files = [f for f in v.get("video_files", [])
                     if f.get("file_type") == "video/mp4" and f.get("link")
                     and int(f.get("height") or 0) >= 1280]
            if not files or float(v.get("duration", 0) or 0) < 4:
                continue
            f = min(files, key=lambda x: abs(int(x["height"]) - 1920))
            out.append({"id": f"px{v['id']}", "url": f["link"], "w": int(f["width"]),
                        "h": int(f["height"]), "dur": float(v["duration"]),
                        "portrait": True, "src": "pexels", "preview": v.get("image"),
                        "tags": _slug_tags(v.get("url"))})
        return out
    except Exception as e:
        log(f"[Pexels] '{query}' failed: {e}")
        return []


def search_pixabay(query):
    if not PIXABAY_API_KEY:
        return []
    try:
        r = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": query, "per_page": 30, "safesearch": "true",
                    "video_type": "film", "min_height": 720},
            timeout=30,
        )
        if r.status_code != 200:
            log(f"[Pixabay] '{query}' -> HTTP {r.status_code}")
            return []
        out = []
        for hit in r.json().get("hits", []):
            if float(hit.get("duration", 0) or 0) < 4:
                continue
            vids = hit.get("videos", {}) or {}
            for key in ("large", "medium", "small"):          # sharpest first
                v = vids.get(key)
                size = int((v or {}).get("size", 0) or 0)
                if v and v.get("url") and 0 < size < 80_000_000:
                    w, h = int(v.get("width", 0) or 0), int(v.get("height", 0) or 0)
                    out.append({"id": f"pb{hit['id']}", "url": v["url"], "w": w, "h": h,
                                "dur": float(hit["duration"]), "portrait": h > w,
                                "src": "pixabay", "preview": v.get("thumbnail"),
                                "tags": str(hit.get("tags") or "")})
                    break
        return out
    except Exception as e:
        log(f"[Pixabay] '{query}' failed: {e}")
        return []


def rank_candidates(cands, query=None, strict=True):
    if strict:
        cands = filter_off_tone(cands, query or "")
    portrait = [c for c in cands if c["portrait"]]
    landscape = [c for c in cands if not c["portrait"]]
    _rng.shuffle(portrait)
    _rng.shuffle(landscape)
    # optional: the clips whose preview image best matches the search text come first
    return relevance_order(portrait, query) + relevance_order(landscape, query)


def download_file(url, dest):
    with requests.get(url, timeout=90, stream=True) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    if Path(dest).stat().st_size < 100_000:
        raise RuntimeError("download too small")


def motion_profile(path):
    """Mean frame-to-frame change per sample (6/s) over the visible 9:16 area."""
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-t", "40", "-i", str(path),
           "-vf", f"fps={PROFILE_FPS},{COVER_CROP},scale=72:128,format=gray",
           "-f", "rawvideo", "-"]
    out = subprocess.run(cmd, capture_output=True).stdout
    fsz = 72 * 128
    n = len(out) // fsz
    if n < 4:
        return None
    frames = np.frombuffer(out[: n * fsz], np.uint8).reshape(n, 128, 72).astype(np.int16)
    prof = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2)).astype(np.float64)
    return np.minimum(prof, np.percentile(prof, 90))    # ignore one-off scene-cut spikes


LUMA_MIN = 35.0      # clips darker than this are skipped when a brighter alternative exists
LUMA_GOAL = 100.0    # darker clips are lifted (gamma) towards this average brightness
GAMMA_MAX = 1.8


def clip_luma(path):
    """Average brightness (0-255) of the visible 9:16 area, one sample per second. None on failure."""
    try:
        cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-t", "20", "-i", str(path),
               "-vf", f"fps=1,{COVER_CROP},scale=36:64,format=gray", "-f", "rawvideo", "-"]
        out = subprocess.run(cmd, capture_output=True, timeout=60).stdout
        if len(out) < 36 * 64:
            return None
        return float(np.frombuffer(out, np.uint8).mean())
    except Exception:
        return None


def lift_gamma(luma, goal=LUMA_GOAL):
    """ffmpeg `eq` gamma that raises a dark clip's average brightness towards `goal`.
    None when the clip is bright enough (or unmeasurable)."""
    if luma is None or luma >= goal or luma < 1.0:
        return None
    g = float(np.log(luma / 255.0) / np.log(goal / 255.0))
    return round(min(max(g, 1.0), GAMMA_MAX), 2)


def fetch_clips(queries, want):
    clips, used, cache, spares = [], set(), {}, []
    candidates = list(queries) + _rng.sample(FALLBACK_QUERIES, k=len(FALLBACK_QUERIES))

    def pick(q, pool, tag):
        """Download up to 3 candidates; the first bright enough wins, otherwise the brightest."""
        tried = []
        for c in pool[:6]:
            if c["id"] in used:
                continue
            tmp = WORK_DIR / f"cand_{tag}_{len(tried)}.mp4"
            try:
                download_file(c["url"], tmp)
                w, h, dur = probe(tmp)
                if w <= 0 or dur < 3:
                    raise RuntimeError(f"unusable file ({w}x{h}, {dur:.1f}s)")
            except Exception as e:
                log(f"[Stock] download failed ({e})")
                continue
            luma = clip_luma(tmp)
            tried.append({"c": c, "tmp": tmp, "w": w, "h": h, "dur": dur, "luma": luma, "q": q})
            if luma is None or luma >= LUMA_MIN:
                break
            log(f"[Stock] '{q}': clip too dark ({luma:.0f}/255), trying another")
            if len(tried) >= 3:
                break
        if not tried:
            return None
        last = tried[-1]
        best = last if (last["luma"] is None or last["luma"] >= LUMA_MIN) \
            else max(tried, key=lambda t: t["luma"])
        for t in tried:
            if t is not best:
                t["tmp"].unlink(missing_ok=True)
        used.add(best["c"]["id"])
        return best

    def adopt(b):
        dest = WORK_DIR / f"clip_{len(clips)}.mp4"
        shutil.move(str(b["tmp"]), str(dest))
        clips.append({"path": str(dest), "w": b["w"], "h": b["h"], "dur": b["dur"], "id": b["c"]["id"],
                      "src": b["c"]["src"], "profile": motion_profile(dest), "luma": b["luma"],
                      "gamma": lift_gamma(b["luma"]), "q": b["q"]})
        c = clips[-1]
        lum = "?" if c["luma"] is None else f"{c['luma']:.0f}"
        log(f"[Stock] clip {len(clips)}/{want}: '{b['q']}' via {c['src']} "
            f"({c['w']}x{c['h']}, {c['dur']:.0f}s, brightness {lum}"
            + (f", lifted x{c['gamma']}" if c["gamma"] else "") + ")")

    for strict in (True, False):
        if not strict and len(clips) >= min(want, 4):
            break
        if not strict:
            log("[Stock] too few on-tone clips, relaxing the filter")
        for qi, q in enumerate(candidates):
            if len(clips) >= want:
                break
            if q not in cache:
                cache[q] = search_pexels(q) + search_pixabay(q)
            b = pick(q, rank_candidates(cache[q], q, strict=strict), f"{int(strict)}_{qi}")
            if b is None:
                continue
            if b["luma"] is not None and b["luma"] < LUMA_MIN:
                spares.append(b)                  # only dark footage for this query: keep as a last resort
            else:
                adopt(b)
    for b in sorted(spares, key=lambda t: -t["luma"]):
        if len(clips) < max(want, 3):             # dark clips only to avoid too few / repeated clips
            adopt(b)
        else:
            b["tmp"].unlink(missing_ok=True)
    if not clips:
        raise RuntimeError("Could not download any usable stock clip")
    if len(clips) < 3:
        log(f"[Stock] WARNING: only {len(clips)} clip(s); cuts will reuse them")
    return clips


# ============================================================
# 4. VOICEOVER + WORD TIMINGS
# ============================================================
async def _tts_once(text, voice, out_path):
    kwargs = {"rate": VOICE_RATE, "pitch": VOICE_PITCH}
    try:
        # edge-tts >= 7 only sends word timings if you ask for them
        comm = edge_tts.Communicate(text, voice, boundary="WordBoundary", **kwargs)
    except TypeError:
        comm = edge_tts.Communicate(text, voice, **kwargs)
    words, sentences = [], []
    with open(out_path, "wb") as f:
        async for chunk in comm.stream():
            kind = chunk.get("type")
            if kind == "audio":
                f.write(chunk["data"])
            elif kind in ("WordBoundary", "SentenceBoundary"):
                start = chunk["offset"] / 1e7
                item = {"text": chunk["text"], "start": start,
                        "end": start + chunk["duration"] / 1e7}
                (words if kind == "WordBoundary" else sentences).append(item)
    return words, sentences


async def generate_voiceover(text, voice, out_path):
    last_err = None
    for attempt in range(3):
        try:
            v = voice if attempt == 0 else DEFAULT_VOICE
            words, sents = await _tts_once(text, v, out_path)
            if os.path.getsize(out_path) < 2000:
                raise RuntimeError("TTS returned empty audio")
            log(f"[TTS] {v}: {len(words)} word events, {len(sents)} sentence events")
            return words, sents
        except Exception as e:
            last_err = e
            log(f"[TTS] attempt {attempt + 1}/3 failed: {e}")
            await asyncio.sleep(4)
    raise last_err


def decode_pcm(path, sr=16000):
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path),
                        "-f", "f32le", "-ac", "1", "-ar", str(sr), "-"], capture_output=True)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("could not decode voiceover")
    return np.frombuffer(r.stdout, np.float32), sr


def speech_bounds(pcm, sr, thr=0.015, max_trim=0.6):
    """(start, end) in seconds of the actual speech, so word 1 lands on frame 0."""
    block = max(1, sr // 100)
    n = len(pcm) // block
    if n == 0:
        return 0.0, len(pcm) / sr
    bm = np.abs(pcm[: n * block]).reshape(n, block).max(axis=1)
    idx = np.where(bm > thr)[0]
    if len(idx) == 0:
        return 0.0, len(pcm) / sr
    start = min(max(idx[0] * block / sr - 0.04, 0.0), max_trim)
    end = (idx[-1] + 1) * block / sr
    return float(start), float(end)


def _syllables(w):
    w = re.sub(r"[^a-z]", "", w.lower())
    if not w:
        return 1
    n = len(re.findall(r"[aeiouy]+", w))
    if w.endswith("e") and not w.endswith(("le", "ee")) and n > 1:
        n -= 1
    return max(1, n)


def _word_weight(w):
    wt = 1.0 + 2.0 * _syllables(w)
    if w and w[-1] in ",;:":
        wt += 2.5
    if w and w[-1] in ".!?":
        wt += 4.5
    return wt


def spread_words(words, start, end):
    weights = [_word_weight(w) for w in words]
    total_w = float(sum(weights)) or 1.0
    out, t = [], start
    for w, wt in zip(words, weights):
        dur = (end - start) * wt / total_w
        out.append({"word": w, "start": t, "end": t + dur})
        t += dur
    return out


def build_word_timings(script, word_events, sentence_events, speech_start, speech_end):
    """Best available: real word events > sentence events > syllable-weighted estimate."""
    if word_events:
        return [{"word": e["text"], "start": e["start"], "end": e["end"]} for e in word_events]
    if sentence_events:
        out = []
        for s in sentence_events:
            toks = s["text"].split()
            if toks:
                out += spread_words(toks, s["start"], s["end"])
        if out:
            return out
    return spread_words(script.split(), speech_start, speech_end)


def finalize_timings(raw, lead, total):
    """Shift by the trimmed silence and make captions continuous (no gaps = no flicker)."""
    out = []
    for w in raw:
        s = max(0.0, w["start"] - lead)
        if s >= total:
            continue
        out.append({"word": w["word"], "start": s, "raw_end": max(s, w["end"] - lead)})
    out.sort(key=lambda x: x["start"])
    if not out:
        return []
    out[0]["start"] = 0.0
    for i, w in enumerate(out):
        w["end"] = out[i + 1]["start"] if i + 1 < len(out) else total
    return [w for w in out if w["end"] - w["start"] > 0.02]


# ============================================================
# 5. SYNTHESISED SOUNDTRACK (impact on frame 0, whoosh on cuts)
# ============================================================
def synth_soundtrack(total, cut_times, out_path, seed=None, fx_only=False):
    """fx_only=True: just the opening impact and the whooshes (to layer over a real music track)."""
    rng = np.random.default_rng(seed)
    sr = 44100
    length = total + 0.6
    n = int(length * sr)
    t = np.arange(n) / sr

    root = float(rng.choice([55.0, 58.27, 61.74, 65.41, 73.42]))     # dark minor drone
    ratios = [1.0, 1.189, 1.498, 2.0, 2.378]
    pad = np.zeros(n)
    for i, r in enumerate(ratios):
        lfo = 0.65 + 0.35 * np.sin(2 * np.pi * (0.06 + 0.025 * i) * t + rng.uniform(0, 2 * np.pi))
        for det in (-0.35, 0.35):
            pad += np.sin(2 * np.pi * (root * r + det) * t + rng.uniform(0, 2 * np.pi)) * lfo / (1 + 0.6 * i)
    pad /= (np.max(np.abs(pad)) + 1e-9)
    pad *= np.minimum(1.0, t / 0.05)
    pad *= np.clip((length - t) / 0.6, 0, 1)
    out = pad * (0.0 if fx_only else 0.25)

    def place(sig, at):
        i0 = int(at * sr)
        if i0 < 0:
            sig, i0 = sig[-i0:], 0
        if i0 >= n:
            return
        seg = sig[: n - i0]
        out[i0:i0 + len(seg)] += seg

    bt = np.arange(int(1.0 * sr)) / sr                                # impact on frame 0
    phase = 2 * np.pi * (38 * bt + 60 * (1 - np.exp(-14 * bt)) / 14)
    place(np.sin(phase) * np.exp(-4.0 * bt) + rng.standard_normal(len(bt)) * np.exp(-bt * 60) * 0.4, 0.0)

    period = 60.0 / rng.uniform(58, 72)                               # slow heartbeat
    ht = np.arange(int(0.25 * sr)) / sr
    thump = np.sin(2 * np.pi * 52 * ht) * np.exp(-ht * 22)
    beat = 1.0
    while beat < length and not fx_only:
        place(thump * 0.30, beat)
        place(thump * 0.18, beat + 0.17)
        beat += period

    for c in cut_times:                                               # whoosh into every cut
        m = int(0.32 * sr)
        low = np.convolve(rng.standard_normal(m), np.ones(40) / 40, mode="same")
        place(low * np.sin(np.linspace(0, np.pi, m)) ** 2 * 2.0, c - 0.20)

    out = out / (np.max(np.abs(out)) + 1e-9) * (0.30 if fx_only else 0.40)
    stereo = np.stack([out, np.roll(out, 31)], axis=1)
    pcm = (np.clip(stereo, -1, 1) * 32767).astype("<i2")
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return str(out_path)


def mix_audio(voice_path, lead, music_path, total, out_path):
    """Voice on top, music ducked under it, -14 LUFS. Falls back to simpler graphs if needed."""
    st = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    voice = (f"[0:a]atrim=start={lead:.3f},asetpts=PTS-STARTPTS,{st},highpass=f=70,"
             "acompressor=threshold=0.1:ratio=3:attack=5:release=80:makeup=2")
    tail = f"atrim=end={total:.3f},asetpts=PTS-STARTPTS"
    variants = [
        ("ducked + loudness-normalised",
         f"{voice},asplit=2[v][vs];[1:a]{st}[m];"
         "[m][vs]sidechaincompress=threshold=0.03:ratio=8:attack=10:release=300[md];"
         "[v][md]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[mx];"
         f"[mx]loudnorm=I=-14:TP=-1.5:LRA=9,aresample=44100,{tail}[out]"),
        ("plain mix",
         f"{voice}[v];[1:a]{st},volume=0.22[m];"
         f"[v][m]amix=inputs=2:duration=longest:dropout_transition=0,volume=2,{tail}[out]"),
        ("voice only",
         f"[0:a]atrim=start={lead:.3f},asetpts=PTS-STARTPTS,{st},{tail}[out]"),
    ]
    for name, graph in variants:
        try:
            run_ffmpeg(["-i", voice_path, "-i", music_path, "-filter_complex", graph,
                        "-map", "[out]", "-ar", "44100", "-ac", "2", out_path])
            if Path(out_path).exists() and Path(out_path).stat().st_size > 1000:
                log(f"[Audio] mix: {name}")
                return name
        except Exception as e:
            log(f"[Audio] '{name}' failed: {str(e)[-200:]}")
    raise RuntimeError("audio mixing failed")


# ============================================================
# 5b. REAL MUSIC + FOOTAGE RELEVANCE (both optional, both fail soft)
# ============================================================
MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "music"))
MUSIC_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"}


def _music_rms():
    try:
        return min(max(float(os.environ.get("MUSIC_RMS", "").strip() or 0.05), 0.01), 0.2)
    except ValueError:
        return 0.05


def list_music_tracks():
    try:
        return sorted(p for p in MUSIC_DIR.iterdir()
                      if p.is_file() and p.suffix.lower() in MUSIC_EXTS and p.stat().st_size < 40_000_000)
    except OSError:
        return []


def _decode_stereo(path, sr=44100):
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path),
                        "-f", "f32le", "-ac", "2", "-ar", str(sr), "-"], capture_output=True)
    if r.returncode != 0 or len(r.stdout) < 8:
        raise RuntimeError("could not decode the music file")
    return np.frombuffer(r.stdout, np.float32).reshape(-1, 2).copy()


def music_bed(length, tracks, rng, sr=44100):
    """One real track as an (n, 2) float array exactly `length` s long: looped with equal-power
    crossfades if it is shorter, faded in and out, scaled to MUSIC_RMS. Returns (array, file name)."""
    track = rng.choice(tracks)
    arr = _decode_stereo(track, sr)
    xf = int(1.5 * sr)
    if len(arr) < 8 * sr:
        raise RuntimeError(f"{track.name} is shorter than 8 s")
    n = int(length * sr)
    spare = len(arr) / sr - length - 2.0
    off = int(rng.uniform(0, min(30.0, spare)) * sr) if spare > 1.0 else 0
    out = arr[off:]
    t = np.linspace(0, np.pi / 2, xf)[:, None]
    while len(out) < n:                                   # loop with a crossfade, no click at the seam
        head = arr[:xf]
        out = np.concatenate([out[:-xf], out[-xf:] * np.cos(t) + head * np.sin(t), arr[xf:]])
    seg = out[:n].astype(np.float32)
    fin, fout = min(int(0.8 * sr), n // 4), min(int(1.5 * sr), n // 4)
    seg[:fin] *= np.linspace(0, 1, fin)[:, None]
    seg[-fout:] *= np.linspace(1, 0, fout)[:, None]
    rms = float(np.sqrt(np.mean(seg ** 2)))
    if rms < 1e-4:
        raise RuntimeError(f"{track.name} is silent")
    seg *= min(_music_rms() / rms, 8.0)
    peak = float(np.max(np.abs(seg)))
    if peak > 0.9:
        seg *= 0.9 / peak
    return seg, track.name


def _write_wav_stereo(path, arr, sr=44100):
    pcm = (np.clip(arr, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def build_soundtrack(total, cut_times, out_path, seed=None, rng=None, fallback=None):
    """A real track from music/ under the usual opening impact and cut whooshes. With no tracks (or
    on any problem) it returns the synthesised soundtrack, so a run never fails because of music."""
    rng = rng or _rng
    tracks = list_music_tracks()
    if tracks:
        try:
            sr = 44100
            bed, name, order = None, "", list(tracks)
            rng.shuffle(order)
            for t in order[:4]:                       # a bad file just means: try the next track
                try:
                    bed, name = music_bed(total + 0.6, [t], rng, sr)
                    break
                except Exception as e:
                    log(f"[Music] {t.name} skipped ({str(e)[:70]})")
            if bed is None:
                raise RuntimeError("no usable track")
            fx_path = synth_soundtrack(total, cut_times, Path(str(out_path) + ".fx.wav"), seed=seed,
                                       fx_only=True)
            with wave.open(str(fx_path), "rb") as wf:
                fx = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").reshape(-1, 2) / 32768.0
            k = min(len(bed), len(fx))
            mix = bed.copy()
            mix[:k] += fx[:k].astype(np.float32)
            _write_wav_stereo(out_path, mix, sr)
            log(f"[Music] real track: {name} ({len(tracks)} in {MUSIC_DIR}/)")
            return str(out_path)
        except Exception as e:
            log(f"[Music] real track skipped ({str(e)[:100]}); using the synthesised soundtrack")
    if fallback:
        return fallback()
    return synth_soundtrack(total, cut_times, out_path, seed=seed)


CLIP_RERANK = os.environ.get("CLIP_RERANK", "").strip().lower() in ("1", "true", "yes", "on")
CLIP_MODEL = os.environ.get("CLIP_MODEL", "openai/clip-vit-base-patch32")
_CLIP = {"tried": False, "model": None, "proc": None}


def _clip_load():
    if not _CLIP["tried"]:
        _CLIP["tried"] = True
        try:
            from transformers import CLIPModel, CLIPProcessor
            _CLIP["model"] = CLIPModel.from_pretrained(CLIP_MODEL).eval()
            _CLIP["proc"] = CLIPProcessor.from_pretrained(CLIP_MODEL)
            log("[CLIP] footage relevance scoring is on")
        except Exception as e:
            log(f"[CLIP] unavailable ({str(e)[:90]}); keeping the normal footage order")
    return _CLIP["model"] is not None


def clip_scores(text, urls):
    """Cosine similarity x100 between `text` and each preview image (None where one failed)."""
    import io
    import torch
    images, where = [], []
    for i, u in enumerate(urls):
        try:
            r = requests.get(u, timeout=10)
            r.raise_for_status()
            im = Image.open(io.BytesIO(r.content)).convert("RGB")
            im.thumbnail((320, 320))
            images.append(im)
            where.append(i)
        except Exception:
            continue
    scores = [None] * len(urls)
    if not images:
        return scores
    with torch.no_grad():
        inp = _CLIP["proc"](text=[text], images=images, return_tensors="pt", padding=True,
                            truncation=True)
        out = _CLIP["model"](**inp)
        img = out.image_embeds / out.image_embeds.norm(dim=-1, keepdim=True)
        txt = out.text_embeds / out.text_embeds.norm(dim=-1, keepdim=True)
        sims = (img @ txt.T).squeeze(-1) * 100.0
    for i, s in zip(where, sims.tolist()):
        scores[i] = float(s)
    return scores


def relevance_order(cands, query, top=8):
    """With CLIP_RERANK on: the candidates whose preview image best matches `query` come first.
    The first `top` previews are scored; the rest keep their place after them. Never raises."""
    if not (CLIP_RERANK and query and cands):
        return cands
    try:
        if not _clip_load():
            return cands
        head = [c for c in cands if c.get("preview")][:top]
        if len(head) < 2:
            return cands
        sc = clip_scores(f"a cinematic photo of {query}", [c["preview"] for c in head])
        scored = sorted([(s, c) for s, c in zip(sc, head) if s is not None], key=lambda x: -x[0])
        if len(scored) < 2:
            return cands
        first = [c for _, c in scored]
        taken = {id(c) for c in first}
        log(f"[CLIP] '{query}': best {scored[0][0]:.1f}, worst of {len(scored)} {scored[-1][0]:.1f}")
        return first + [c for c in cands if id(c) not in taken]
    except Exception as e:
        log(f"[CLIP] skipped for '{query}' ({str(e)[:80]})")
        return cands


# ============================================================
# 6. TEXT OVERLAYS
# ============================================================
THEMES = [
    {"name": "gold",  "active_text": (255, 214, 0),   "box": None,
     "hook_bg": (255, 214, 0),  "hook_fg": (10, 10, 10)},
    {"name": "green", "active_text": (255, 255, 255), "box": (0, 191, 73),
     "hook_bg": (0, 191, 73),   "hook_fg": (255, 255, 255)},
    {"name": "red",   "active_text": (255, 255, 255), "box": (220, 38, 38),
     "hook_bg": (220, 38, 38),  "hook_fg": (255, 255, 255)},
    {"name": "cyan",  "active_text": (0, 229, 255),   "box": None,
     "hook_bg": (0, 229, 255),  "hook_fg": (5, 10, 15)},
]

FONT_URLS = [
    "https://raw.githubusercontent.com/google/fonts/main/ofl/anton/Anton-Regular.ttf",
    "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/anton/Anton-Regular.ttf",
    "https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf",
]
SYSTEM_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def get_font_path():
    """Anton (bold, condensed, the classic Shorts caption look). Falls back to system fonts."""
    FONT_DIR.mkdir(parents=True, exist_ok=True)
    p = FONT_DIR / "Anton-Regular.ttf"
    if p.exists() and p.stat().st_size > 10_000:
        return str(p)
    for url in FONT_URLS:
        try:
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            if len(r.content) > 10_000 and r.content[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
                p.write_bytes(r.content)
                return str(p)
        except Exception as e:
            log(f"[Font] Anton download failed ({str(e)[:80]})")
    log("[Font] using a system font instead")
    for f in SYSTEM_FONTS:
        if os.path.exists(f):
            return f
    return None


def load_font(path, size):
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def group_words(timings, max_words=3, max_chars=17, pause=0.40):
    groups, cur, chars = [], [], 0
    for i, w in enumerate(timings):
        L = len(w["word"])
        gap = 0.0
        if i:
            prev = timings[i - 1]
            gap = w["start"] - prev.get("raw_end", prev["end"])
        if cur and (len(cur) >= max_words or chars + 1 + L > max_chars or gap > pause):
            groups.append(cur)
            cur, chars = [], 0
        cur.append(w)
        chars += L + (1 if len(cur) > 1 else 0)
    if cur:
        groups.append(cur)
    return groups


def render_caption(group, active_idx, font_path, theme):
    words = [w["word"].upper() for w in group]
    size = 120
    while True:
        font = load_font(font_path, size)
        space = font.getlength(" ")
        widths = [font.getlength(x) for x in words]
        total_w = sum(widths) + space * (len(words) - 1)
        if total_w <= W * 0.88 or size <= 52:
            break
        size -= 6
    stroke = max(5, size // 14)
    asc, desc = font.getmetrics()
    pad_y = 22
    img = Image.new("RGBA", (W, asc + desc + 2 * pad_y + 2 * stroke), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x = (W - total_w) / 2
    baseline = pad_y + stroke + asc
    for i, (word, wd) in enumerate(zip(words, widths)):
        active = i == active_idx
        if active and theme["box"]:
            l, t, r, b = d.textbbox((x, baseline), word, font=font, anchor="ls")
            d.rounded_rectangle([l - 16, t - 12, r + 16, b + 12], radius=16, fill=theme["box"])
        fill = theme["active_text"] if active else (255, 255, 255)
        d.text((x, baseline), word, font=font, fill=fill, anchor="ls",
               stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        x += wd + space
    return img


def _wrap(text, font, max_w):
    lines, cur = [], ""
    for word in text.split():
        trial = (cur + " " + word).strip()
        if cur and font.getlength(trial) > max_w:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def render_hook(text, font_path, theme):
    text = text.upper()
    size = 100
    while True:
        font = load_font(font_path, size)
        lines = _wrap(text, font, W * 0.84)
        if len(lines) <= 2 or size <= 60:
            break
        size -= 6
    asc, desc = font.getmetrics()
    pad_x, pad_y, gap = 28, 14, 12
    box_h = asc + desc + 2 * pad_y
    img = Image.new("RGBA", (W, len(lines) * box_h + (len(lines) - 1) * gap), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = 0
    for ln in lines:
        lw = font.getlength(ln)
        x = (W - lw) / 2
        d.rounded_rectangle([x - pad_x, y, x + lw + pad_x, y + box_h], radius=20, fill=theme["hook_bg"])
        d.text((x, y + pad_y), ln, font=font, fill=theme["hook_fg"])
        y += box_h + gap
    return img


def render_cta(lines, font_path, theme, size0=66):
    """Follow prompt: large (readable on a phone), long lines wrap instead of shrinking."""
    lines = [l.upper() for l in lines if l]
    pad_x, pad_y, gap = 40, 18, 6
    max_w = W * 0.90 - 2 * pad_x
    size = size0
    while True:
        font = load_font(font_path, size)
        rows = []                                          # (text, belongs to the last input line)
        for li, l in enumerate(lines):
            rows += [(t, li == len(lines) - 1) for t in _wrap(l, font, max_w)]
        widths = [font.getlength(t) for t, _ in rows]
        if (len(rows) <= 4 and max(widths) <= max_w) or size <= 36:
            break
        size -= 4
    asc, desc = font.getmetrics()
    line_h = asc + desc
    box_w = int(max(widths) + 2 * pad_x)
    box_h = line_h * len(rows) + gap * (len(rows) - 1) + 2 * pad_y
    img = Image.new("RGBA", (W, box_h + 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x0 = (W - box_w) // 2
    d.rounded_rectangle([x0, 0, x0 + box_w, box_h], radius=min(44, box_h // 2),
                        fill=(0, 0, 0, 200), outline=theme["hook_bg"], width=5)
    r, g, b = theme["hook_bg"]
    bright = 0.299 * r + 0.587 * g + 0.114 * b > 110        # dark accents (red) are hard to read on black
    y = pad_y
    for (ln, is_last), lw in zip(rows, widths):
        accent = bright and len(lines) > 1 and is_last
        d.text(((W - lw) / 2, y), ln, font=font,
               fill=theme["hook_bg"] if accent else (255, 255, 255))
        y += line_h + gap
    return img


def cta_window(total):
    """(t0, t1): the follow prompt is on screen at the END, when people decide whether to follow."""
    dur = 5.0 if total > 40 else 3.4
    t1 = total - 0.10
    t0 = max(HOOK_SECONDS + 1.0, t1 - dur)
    return t0, max(t1, t0 + 0.5)


# Studio: ask for the follow right AFTER a line lands, not only at the very end after people swiped away.
MID_CTA_ON = os.environ.get("MID_CTA", "1").strip().lower() not in ("0", "false", "no", "off")
MID_CTA_TEXTS = ["FOLLOW FOR THE NEXT ONE", "FOLLOW SO YOU DON'T MISS IT", "FOLLOW FOR MORE LIKE THIS"]


def mid_cta_text(post, rng):
    sr = post.get("series")
    if sr and sr.get("n") and sr["n"] < sr.get("of", 0):
        return f"FOLLOW FOR PART {sr['n'] + 1}"
    return rng.choice(MID_CTA_TEXTS)


def mid_cta_window(timings, total, cta_t0, avoid=(), dur=1.9):
    """(t0, t1) of a small follow cue that starts when a sentence has just finished, between 58% and 80% of
    the video, nearest to 66%, never on top of a pattern interrupt and with room before the end card.
    None for short videos or when no such moment exists."""
    if total < 14 or not timings:
        return None
    lo = max(HOOK_SECONDS + 3.0, 0.58 * total)
    hi = min(0.80 * total, cta_t0 - dur - 0.8)
    best = None
    for w in timings:
        if not re.search(r"[.!?][\"')]*$", str(w.get("word", "")).strip()):
            continue
        t = w["end"] + 0.15
        if not (lo <= t <= hi) or any(-0.5 <= t - a <= 0.8 for a in avoid):
            continue
        if best is None or abs(t - 0.66 * total) < abs(best - 0.66 * total):
            best = t
    return (best, best + dur) if best is not None else None


def render_badge(n, count, font_path, theme):
    """Small pill with the item counter ('3/6'), shown while item n is being spoken."""
    text = f"{n}/{count}"
    font = load_font(font_path, 78)
    pad_x, pad_y = 30, 10
    asc, desc = font.getmetrics()
    w, h = int(font.getlength(text) + 2 * pad_x), asc + desc + 2 * pad_y
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=h // 2, fill=theme["hook_bg"])
    d.text((pad_x, pad_y), text, font=font, fill=theme["hook_fg"])
    return img


def build_shade(grade="cool"):
    """Darkening + vignette + colour grade as one multiply layer."""
    tint = GRADES.get(grade, GRADES["cool"])
    y = np.linspace(-1, 1, H)[:, None]
    x = np.linspace(-1, 1, W)[None, :]
    r = np.sqrt(x ** 2 + (y ** 2) * 0.6)
    vign = 1.0 - 0.30 * np.clip(r - 0.35, 0, 1) ** 1.4
    base = np.clip(0.84 * vign, 0.30, 1.0)
    rgb = np.dstack([base * tint[0], base * tint[1], base * tint[2]])
    return Image.fromarray((np.clip(rgb, 0, 1) * 255).astype(np.uint8))


# ============================================================
# 7. EDIT PLAN (cuts + which part of which clip)
# ============================================================
def plan_spans(total, timings, rng, force=(), pace=1.0):
    """First cut at ~1.5 s (the viewer decides in the first 2 s), then 1.6-2.2 s, later 2.3-3.1 s, snapped to word starts.
    `force` = times that must be a cut (the start of each numbered item)."""
    word_starts = [w["start"] for w in timings]
    starts, t, i = [0.0], 0.0, 0
    while True:
        seg = (rng.uniform(1.25, 1.75) if i == 0 else rng.uniform(1.6, 2.2) if i == 1 else rng.uniform(2.3, 3.1)) * pace
        nxt = t + seg
        if total - nxt < 1.4:
            break
        snapped = min(word_starts, key=lambda s: abs(s - nxt)) if word_starts else nxt
        if abs(snapped - nxt) > 0.45 or snapped - t < 1.3:
            snapped = nxt
        starts.append(snapped)
        t, i = snapped, i + 1
    forced = sorted({f for f in force if 0.8 < f < total - 1.2})
    if forced:
        starts = [x for x in starts if x == 0.0 or all(abs(x - f) >= 1.3 for f in forced)] + forced
        starts = sorted(set(starts))
        cleaned = [starts[0]]
        for x in starts[1:]:
            if x - cleaned[-1] >= 1.1:
                cleaned.append(x)
        starts = cleaned
    ends = starts[1:] + [total]
    return list(zip(starts, ends))


def interrupt_times(timings, total, markers=()):
    """Moments for a hard pattern interrupt (zoom punch + bright flash), at the start of a sentence
    near 38% and 70% of the video, never next to an item start. The viewer's brain re-orients each
    time, which is what keeps people past the swipe point. None for very short videos."""
    if total < 12 or not timings:
        return []
    starts = [timings[i]["start"] for i in range(1, len(timings))
              if re.search(r"[.!?][\"')]*$", timings[i - 1]["word"].strip())]
    avoid = [t for t, _ in markers]
    out = []
    for frac in (0.38, 0.70):
        goal = total * frac
        pool = [t for t in starts if abs(t - goal) <= 3.0 and HOOK_SECONDS + 2.0 <= t <= total - 3.0
                and all(abs(t - a) >= 2.0 for a in avoid) and all(abs(t - o) >= 4.0 for o in out)]
        if pool:
            out.append(min(pool, key=lambda t: abs(t - goal)))
    return out


def item_markers(timings):
    """[(start_seconds, n)] for each spoken 'Number one' ... 'Number seven'. Empty unless the
    numbers count up cleanly from one (so a stray 'number' in a sentence never makes a badge)."""
    out = []
    for i in range(len(timings) - 1):
        a = re.sub(r"[^a-z]", "", timings[i]["word"].lower())
        b = re.sub(r"[^a-z]", "", timings[i + 1]["word"].lower())
        if a == "number" and b in ORDINALS:
            out.append((timings[i]["start"], ORDINALS[b]))
    seq, expect = [], 1                       # keep only the clean 1, 2, 3 ... run (ignores strays)
    for t, n in out:
        if n == expect:
            seq.append((t, n))
            expect += 1
    return seq if len(seq) >= 3 else []


def _overlaps(a0, a1, taken):
    return any(not (a1 <= b0 or a0 >= b1) for b0, b1 in taken)


def best_window(clip, seg_len, taken):
    """(offset, score): the most dynamic free stretch of `clip` that is `seg_len` long."""
    max_start = clip["dur"] - seg_len - 0.15
    if max_start <= 0:
        return 0.0, 0.0                                   # clip shorter than the cut: loop it
    prof = clip.get("profile")
    if prof is None or len(prof) < 3:
        for _ in range(12):
            s = _rng.uniform(0, max_start)
            if not _overlaps(s, s + seg_len, taken):
                return s, 0.0
        return _rng.uniform(0, max_start), 0.0
    w = max(1, int(round(seg_len * PROFILE_FPS)))
    cum = np.concatenate([[0.0], np.cumsum(prof)])
    best_score, best_s = -1.0, 0.0
    for i in range(len(prof)):
        s = i / PROFILE_FPS
        if s > max_start:
            break
        if _overlaps(s, s + seg_len, taken):
            continue
        j = min(i + w, len(prof))
        score = float(cum[j] - cum[i]) / max(1, j - i)
        if score > best_score:
            best_score, best_s = score, s
    if best_score < 0:
        return _rng.uniform(0, max_start), 0.0
    return best_s, best_score


def assign_segments(spans, clips, rng, zoom=1.20, punch_times=(), opener=None):
    """Every clip is used before any clip is used twice. The opening shot is the clip that matches the
    first line (`opener`, an index) when it is bright enough; otherwise the most dynamic (and not-dark)
    moment among all clips."""
    n = len(clips)
    taken = {i: [] for i in range(n)}
    order = list(range(n))
    rng.shuffle(order)
    uses = [0] * n
    prev, segs = None, []
    for i, (s, e) in enumerate(spans):
        seg_len = e - s
        if i == 0:
            cands = []
            for k, c in enumerate(clips):
                off_k, score_k = best_window(c, seg_len, taken[k])
                luma = c.get("luma")
                bright = 1.0 if luma is None else 0.55 + 0.45 * min(luma / 100.0, 1.2)
                cands.append((score_k * bright, k, off_k))
            if opener is not None and 0 <= opener < n and (clips[opener].get("luma") is None
                                                           or clips[opener]["luma"] >= LUMA_MIN):
                score, ci, off = next(x for x in cands if x[1] == opener)
            else:
                score, ci, off = max(cands)
        else:
            pool = [k for k in order if k != prev] or order
            least = min(uses[k] for k in pool)
            ci = next(k for k in pool if uses[k] == least)
            order.remove(ci)
            order.append(ci)
            off, score = best_window(clips[ci], seg_len, taken[ci])
        uses[ci] += 1
        taken[ci].append((off, off + seg_len))
        prev = ci
        zoom_in = i % 2 == 0
        punch = any(abs(s - t) <= 0.35 for t in punch_times)
        segs.append({
            "start": s, "end": e, "clip": ci, "offset": off, "score": score,
            "loop": off + seg_len + 0.15 > clips[ci]["dur"],
            "z0": 1.0 if zoom_in else zoom, "z1": zoom if zoom_in else 1.03,
            "pan": rng.uniform(-0.04, 0.04), "punch": punch,
        })
        if punch:                                         # pattern interrupt: slam in, settle out
            segs[-1].update({"z0": max(zoom, 1.20) + 0.18, "z1": 1.0})
    return segs


# ============================================================
# 8. RENDER (frames -> ffmpeg)
# ============================================================
def zoom_box(z, cx_frac):
    cw, ch = W / z, H / z
    x0 = min(max(cx_frac * W - cw / 2, 0), W - cw)
    y0 = min(max(0.5 * H - ch / 2, 0), H - ch)
    return (x0, y0, x0 + cw, y0 + ch)


def segment_frames(clip, seg, n_frames):
    """Yield n_frames HxWx3 uint8 frames (already centre-cropped to 9:16 and scaled)."""
    fsz = W * H * 3
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error"]
    if seg["loop"]:
        cmd += ["-stream_loop", "-1"]
    cmd += ["-ss", f"{0.0 if seg['loop'] and seg['offset'] <= 0 else seg['offset']:.3f}",
            "-i", clip["path"],
            "-vf", f"{COVER_CROP},scale={W}:{H}:flags=lanczos"
                   + (f",eq=gamma={clip['gamma']}" if clip.get("gamma") else "")
                   + f",fps={FPS},format=rgb24",
            "-frames:v", str(n_frames), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=fsz * 2)
    last = None
    try:
        for _ in range(n_frames):
            buf = proc.stdout.read(fsz)
            if len(buf) == fsz:
                last = np.frombuffer(buf, np.uint8).reshape(H, W, 3)
            elif last is None:
                raise RuntimeError("could not decode frames from stock clip")
            yield last                                    # short clip: hold the last frame
    finally:
        try:
            proc.stdout.close()
        finally:
            proc.kill()
            proc.wait()


def build_composer(timings, post, theme, font_path, total, markers=(), avoid=()):
    style = {**DEFAULT_STYLE, **(post.get("style") or {})}
    shade = build_shade(style["grade"])
    hook_img = render_hook(post["on_screen_hook"], font_path, theme)
    hook_y = int(H * style["hook"])
    cap_track = []
    for group in group_words(timings):
        for ai, w in enumerate(group):
            cap_track.append((w["start"], render_caption(group, ai, font_path, theme)))
    cap_starts = [c[0] for c in cap_track]
    cap_cy = int(H * CAP_POS.get(style["cap"], 0.52))
    cta_img = render_cta(post["cta_lines"], font_path, theme)
    cta_y = min(max(int(H * 0.60), cap_cy + 130), int(H * 0.775) - cta_img.height - 24)   # below the captions, above YouTube's bottom UI
    cta_t0, cta_t1 = cta_window(total)
    mid = mid_cta_window(timings, total, cta_t0, avoid) if MID_CTA_ON else None
    mid_text = mid_cta_text(post, _rng) if mid else ""
    mid_img = render_cta([mid_text], font_path, theme, size0=54) if mid else None
    if mid:
        log(f"[Video] follow cue '{mid_text}' at {mid[0]:.1f}s")
    mid_y = (min(max(int(H * 0.60), cap_cy + 130), int(H * 0.775) - mid_img.height - 24) if mid else 0)
    count = max((n for _, n in markers), default=0)
    badges = {n: render_badge(n, count, font_path, theme) for n in {n for _, n in markers}}
    marker_t = [t for t, _ in markers]
    badge_y = int(H * 0.205)
    bar_x0, bar_x1, bar_y = 96, W - 96, int(H * 0.775)    # progress bar, above YouTube's bottom UI
    show_bar = total > 35 or bool(style.get("bar"))      # a bar that fills = 'almost done', keeps people
    white = Image.new("RGB", (W, H), (255, 255, 255))
    pop_cache = {}

    def popped(img, key, scale):
        k = (key, scale)
        if k not in pop_cache:
            pop_cache[k] = img.resize((max(1, int(img.width * scale)),
                                       max(1, int(img.height * scale))), Image.BILINEAR)
        return pop_cache[k]

    def compose(base, t, seg, seg_idx):
        seg_len = max(seg["end"] - seg["start"], 0.1)
        lt = t - seg["start"]
        p = min(max(lt / seg_len, 0.0), 1.0)
        z = seg["z0"] + (seg["z1"] - seg["z0"]) * p
        if seg_idx == 0 and t < 0.30:                     # snap-zoom: motion on frame 0
            z *= 1 + 0.26 * (1 - t / 0.30) ** 2
        img = Image.fromarray(base)
        if z > 1.001:
            img = img.resize((W, H), Image.Resampling.BILINEAR,
                             box=zoom_box(z, 0.5 + seg["pan"] * (p - 0.5) * 2))
        img = ImageChops.multiply(img, shade)
        if seg.get("punch") and lt < 0.22:                # pattern interrupt: hard flash
            img = Image.blend(img, white, 0.42 * (1 - lt / 0.22))
        elif seg_idx > 0 and lt < 0.13:                   # quick flash on every cut
            img = Image.blend(img, white, 0.20 * (1 - lt / 0.13))

        if t < HOOK_SECONDS:                              # on screen from frame 0
            hk = hook_img if t >= 0.07 else popped(hook_img, "hook", 0.93)
            img.paste(hk, ((W - hk.width) // 2, hook_y + (hook_img.height - hk.height) // 2), hk)

        ci = max(bisect.bisect_right(cap_starts, t) - 1, 0)
        cap = cap_track[ci][1]
        age = t - cap_starts[ci]
        if age < 0.07:                                    # pop-in for each new word
            cap = popped(cap, ci, 0.86 if age < 0.034 else 0.94)
        img.paste(cap, ((W - cap.width) // 2, cap_cy - cap.height // 2), cap)

        if markers and t >= HOOK_SECONDS:
            mi = bisect.bisect_right(marker_t, t) - 1
            if mi >= 0:
                n = markers[mi][1]
                b = badges[n]
                if t - marker_t[mi] < 0.12:
                    b = popped(b, ("badge", n), 0.85)
                img.paste(b, (56 if style["badge"] != "right" else W - 56 - b.width, badge_y), b)
        if show_bar:
            d = ImageDraw.Draw(img)
            d.rounded_rectangle([bar_x0, bar_y, bar_x1, bar_y + 10], radius=5, fill=(60, 60, 60))
            fill_to = bar_x0 + max(10, int((bar_x1 - bar_x0) * min(t / total, 1.0)))
            d.rounded_rectangle([bar_x0, bar_y, fill_to, bar_y + 10], radius=5, fill=theme["hook_bg"])

        if mid and mid[0] <= t < mid[1]:                  # follow cue right after a line landed
            mi = mid_img if t - mid[0] >= 0.15 else popped(mid_img, "mid", 0.92)
            img.paste(mi, ((W - mi.width) // 2, mid_y + (mid_img.height - mi.height) // 2), mi)
        if cta_t0 <= t < cta_t1:
            img.paste(cta_img, (0, cta_y), cta_img)
        return img

    return compose


def pick_encoder_vf():
    """bt709 colour tagging so colours match what players expect; plain fallback if unsupported."""
    candidates = ["scale=out_color_matrix=bt709:out_range=tv,format=yuv420p", "format=yuv420p"]
    for vf in candidates:
        try:
            run_ffmpeg(["-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.1", "-vf", vf,
                        "-c:v", "libx264", "-f", "null", "-"])
            return vf
        except Exception:
            continue
    return "format=yuv420p"


def render_video(segments, clips, compose, total, mix_path, output_path):
    total_frames = int(round(total * FPS))
    vf = pick_encoder_vf()
    colour_tags = (["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
                   if "bt709" in vf else [])
    log_path = WORK_DIR / "encoder.log"
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
           "-i", str(mix_path), "-map", "0:v", "-map", "1:a",
           "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-profile:v", "high", *colour_tags, "-movflags", "+faststart",
           "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
           "-t", f"{total:.3f}", str(output_path)]
    with open(log_path, "wb") as logf:
        enc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=logf)
        try:
            for si, seg in enumerate(segments):
                f0 = int(round(seg["start"] * FPS))
                f1 = total_frames if si == len(segments) - 1 else int(round(seg["end"] * FPS))
                n = max(1, f1 - f0)
                for j, base in enumerate(segment_frames(clips[seg["clip"]], seg, n)):
                    t = (f0 + j) / FPS
                    enc.stdin.write(compose(base, t, seg, si).tobytes())
            enc.stdin.close()
            rc = enc.wait()
        except BrokenPipeError:
            rc = enc.wait()
        except Exception:
            enc.kill()
            enc.wait()
            raise
    if rc != 0 or not Path(output_path).exists():
        tail = Path(log_path).read_text(errors="ignore")[-600:]
        raise RuntimeError(f"encoder failed (code {rc}): {tail}")


def create_video(post, output_path="final_output.mp4"):
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir(exist_ok=True)
    theme = _rng.choice(THEMES)
    voice_name = _rng.choice(VOICES)
    font_path = get_font_path()
    script = post["script"]
    log(f"[Video] voice={voice_name} theme={theme['name']}")

    voice_path = str(WORK_DIR / "voiceover.mp3")
    word_events, sent_events = asyncio.run(generate_voiceover(script, voice_name, voice_path))
    pcm, sr = decode_pcm(voice_path)
    lead, speech_end = speech_bounds(pcm, sr)
    total = max(4.0, speech_end - lead + 0.25)             # tight tail = clean loop
    raw = build_word_timings(script, word_events, sent_events, lead, speech_end)
    timings = finalize_timings(raw, lead, total)
    log(f"[Video] duration={total:.1f}s, trimmed {lead:.2f}s lead-in, {len(timings)} caption words")

    markers = item_markers(timings)
    style = {**DEFAULT_STYLE, **(post.get("style") or {})}
    punches = interrupt_times(timings, total, markers)
    spans = plan_spans(total, timings, _rng, force=[t for t, _ in markers] + punches, pace=style["pace"])
    clips = fetch_clips(post["visual_queries"], want=min(12 if total > 40 else 10, len(spans)))
    first_q = (post.get("visual_queries") or [None])[0]
    opener = next((k for k, c in enumerate(clips) if first_q and c.get("q") == first_q), None)
    if markers:
        log(f"[Video] numbered list: {len(markers)} items at "
            + ", ".join(f"{t:.0f}s" for t, _ in markers))
    segments = assign_segments(spans, clips, _rng, zoom=style["zoom"], punch_times=punches, opener=opener)
    log(f"[Video] pattern interrupts at " + (", ".join(f"{t:.1f}s" for t in punches) or "none"))
    log(f"[Video] opening shot: " + (f"'{clips[segments[0]['clip']].get('q')}' "
        + ("(matches the first line)" if segments[0]["clip"] == opener else "(most dynamic clip)")))
    log(f"[Video] {len(segments)} cuts over {len(clips)} clips "
        f"({len(segments) - len({g['clip'] for g in segments})} repeated); opening shot motion score "
        f"{segments[0]['score']:.1f}")

    music_path = build_soundtrack(total, [s[0] for s in spans[1:]], WORK_DIR / "soundtrack.wav")
    mix_path = WORK_DIR / "mix.wav"
    mix_audio(voice_path, lead, music_path, total, mix_path)

    compose = build_composer(timings, post, theme, font_path, total, markers, avoid=punches)
    log("[Video] Rendering 1080x1920 ...")
    t0 = time.time()
    render_video(segments, clips, compose, total, mix_path, output_path)
    log(f"[Video] rendered in {time.time() - t0:.0f}s")
    return output_path, {"voice": voice_name, "theme": theme["name"], "duration": round(total, 1),
                         "clips": [c["id"] for c in clips], "style": style}


# ============================================================
# 9. YOUTUBE (auth, stats, upload)
# ============================================================
BASE_TAGS = [
    "stoicism", "narcissist", "narcissism", "mindset", "shorts", "dark psychology",
    "emotional control", "toxic relationship", "stoic wisdom", "self improvement",
]


def load_monetization():
    try:
        data = json.loads(MONETIZATION_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clean_url(u):
    u = (u or "").strip() if isinstance(u, str) else ""
    return u if u.startswith(("http://", "https://")) else ""


def monetization_block(cfg):
    """Free guide + affiliate links (with disclosure) for LONG-FORM descriptions, where links are
    clickable. Shorts descriptions do not use it. Empty URLs are skipped."""
    lines = []
    g = cfg.get("free_guide") or {}
    if clean_url(g.get("url")):
        lines.append(f"FREE GUIDE - {g.get('title') or 'Free guide'}: {g['url'].strip()}")
    aff = [a for a in (cfg.get("affiliate_links") or [])
           if isinstance(a, dict) and a.get("label") and clean_url(a.get("url"))]
    if aff:
        lines.append(cfg.get("affiliate_disclosure") or
                     "Some links below are affiliate links. If you buy through them I may earn "
                     "a commission at no extra cost to you.")
        lines += [f"- {a['label']}: {a['url'].strip()}" for a in aff[:4]]
    return "\n".join(lines)





# Hashtags YouTube shows above the title are chosen by YouTube (it says "up to three ... most engaging");
# what we control is relevance: the video's own topic first, the niche core second, never more than 5.
TOPIC_TAGS = [
    ("love bomb", "lovebombing"), ("silent treatment", "silenttreatment"), ("gaslight", "gaslighting"),
    ("gray rock", "grayrock"), ("grey rock", "grayrock"), ("trauma bond", "traumabond"),
    ("hoover", "hoovering"), ("triangulat", "triangulation"), ("darvo", "darvo"),
    ("people pleas", "peoplepleasing"), ("boundar", "boundaries"), ("narcissistic abuse", "narcissisticabuse"),
    ("manipulat", "manipulation"), ("red flag", "redflags"), ("toxic", "toxicrelationship"),
    ("stoic", "stoicism"), ("self respect", "selfrespect"), ("discard", "discarded"),
]
_TAG_SKIP = {"how", "the", "and", "when", "why", "what", "does", "your", "they", "them", "their", "that",
             "this", "from", "with", "stop", "signs", "sign", "ways", "things", "someone", "people",
             "about", "after", "before", "into", "will", "calmly", "family", "narcissist", "narcissists",
             "narcissistic", "dont", "make", "said", "says", "say"}


def topic_hashtag(post):
    src = f"{post.get('target_search') or ''} {post.get('title') or ''}".lower()
    for needle, tag in TOPIC_TAGS:
        if needle in src:
            return tag
    # No known topic: return nothing rather than a random word (#twists) in the slot above the title;
    # the model's own hashtags take that place.
    return ""


def seo_hashtags(post):
    tags = []
    for t in [topic_hashtag(post)] + list(post.get("hashtags") or []) + ["narcissist"]:
        t = re.sub(r"[^a-z0-9]", "", str(t).lower())
        if t and t not in tags and t != "shorts":
            tags.append(t)
    return tags[:4]


def build_description(post):
    """No URLs: they are not clickable in Shorts descriptions (the 'Related video' setting is)."""
    ordered = seo_hashtags(post)
    if "shorts" not in ordered:
        ordered.append("shorts")
    hashtags = " ".join("#" + h for h in ordered)
    sr = post.get("series")
    nxt = ""
    if post.get("next_teaser"):
        nxt = (f"Part {sr['n'] + 1}: {post['next_teaser']}" if sr and sr["n"] < sr["of"]
               else f"Next: {post['next_teaser']}")
    parts = [post["description"],
             f"Series: {sr['name']} (Part {sr['n']} of {sr['of']})" if sr else "",
             nxt,
             f"{CHANNEL_CTA}.", hashtags]
    return "\n\n".join(p for p in parts if p).replace("<", "").replace(">", "")[:4800]


def build_tags(post):
    """Hidden tags matter little (YouTube says so); still: the exact search phrase first, then real
    searches that share its words, then the topic hashtags and the niche base tags."""
    tags, size = [], 0
    core_words = {w for w in re.findall(r"[a-z]+", f"{post.get('target_search') or ''} {post.get('title') or ''}".lower())
                  if len(w) > 3 and w not in _TAG_SKIP}
    related = [q for q in (post.get("searches") or []) if len(core_words & set(re.findall(r"[a-z]+", q))) >= 1][:3]
    lead = ([post["target_search"]] if post.get("target_search") else []) + related
    for t in lead + seo_hashtags(post) + BASE_TAGS:
        if t not in tags and size + len(t) + 1 <= 450:
            tags.append(t)
            size += len(t) + 1
    return tags


# ---- hashtag scan: what the channel's niche really uses right now ------------------------------------
# YouTube shows the first 3 hashtags of a description above the title. Instead of trusting only the model's
# guess, the bot reads the recent, most-viewed videos of the niche (Data API: search.list 100 units per query,
# videos.list 1 unit per 50 videos), counts the hashtags they use, and lets Gemini keep only the ones that
# fit THIS video. Everything is best-effort: no token / no quota / no answer = the usual hashtags.
TRENDS_ON = os.environ.get("TRENDS", "1").strip().lower() not in ("0", "false", "no", "off")
TREND_DAYS = 30                       # how recent the scanned videos are
TREND_QUERIES = 2                     # search.list calls per scan (100 quota units each)
_TREND_MEMO = {}                      # (query, kind) -> {tag: [videos using it, weight]} within one run
HASHTAG_SKIP = {
    "shorts", "short", "youtubeshorts", "ytshorts", "shortsvideo", "shortsfeed", "fyp", "foryou", "foryoupage",
    "viral", "viralvideo", "viralshorts", "trending", "trend", "subscribe", "like", "follow", "explore", "youtube",
    "reels", "tiktok", "video", "videos", "new", "fypシ", "love", "life", "motivation", "memes", "funny", "music",
    "dance", "challenge", "comedy", "news", "live", "sub", "ytviral", "shortvideo", "reel", "foryourpage",
}
NICHE_STEMS = ("narciss", "manipul", "gaslight", "toxic", "stoic", "boundar", "abus", "relationship", "trauma",
               "heal", "psycholog", "emotion", "mindset", "selfrespect", "selflove", "empath", "codepend", "ghost",
               "lovebomb", "hoover", "grayrock", "greyrock", "silenttreat", "darvo", "triangul", "redflag", "breakup",
               "divorce", "coparent", "mentalhealth", "selfgrowth", "selfimprovement", "marcusaurelius", "epictetus",
               "seneca", "discipline", "resilien", "innerpeace", "peoplepleas", "attachment", "therapy", "recovery")


def _hashtags_in(text):
    out = []
    for t in re.findall(r"#([A-Za-z][A-Za-z0-9_]{2,29})", text or ""):
        t = t.lower().replace("_", "")
        if t not in out:
            out.append(t)
    return out


def _valid_trend_tag(t):
    return bool(re.fullmatch(r"[a-z][a-z0-9]{2,24}", t or "")) and t not in HASHTAG_SKIP and "shorts" not in t


def scan_niche_hashtags(youtube, query, long_form=False):
    """{hashtag: [videos using it, weight]} from the most-viewed videos of the last TREND_DAYS days for one
    search. The weight is the sum of log10(views). {} on any problem (never raises)."""
    key = (query, bool(long_form))
    if key in _TREND_MEMO:
        return _TREND_MEMO[key]
    out = {}
    try:
        after = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(days=TREND_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        found = youtube.search().list(
            part="id", q=query, type="video", order="viewCount", publishedAfter=after, maxResults=25,
            relevanceLanguage="en", videoDuration="medium" if long_form else "short").execute()
        ids = [it["id"]["videoId"] for it in found.get("items", []) if (it.get("id") or {}).get("videoId")]
        if ids:
            info = youtube.videos().list(part="snippet,statistics", id=",".join(ids[:50])).execute()
            for it in info.get("items", []):
                sn, st = it.get("snippet", {}), it.get("statistics", {})
                w = math.log10(10 + int(st.get("viewCount", 0) or 0))
                for t in _hashtags_in(sn.get("title", "") + " " + sn.get("description", "")):
                    if _valid_trend_tag(t):
                        n, tot = out.get(t, [0, 0.0])
                        out[t] = [n + 1, tot + w]
            log(f"[Trends] '{query}': {len(ids)} recent top videos, {len(out)} hashtags seen")
    except HttpError as e:
        why = "daily quota used up" if "quota" in str(getattr(e, "content", b"")).lower() else f"HTTP {e.resp.status}"
        log(f"[Trends] scan of '{query}' skipped ({why})")
    except Exception as e:
        log(f"[Trends] scan of '{query}' skipped ({str(e)[:100]})")
    _TREND_MEMO[key] = out
    return out


def trend_queries(post, long_form=False):
    """The specific search of this video + one broader niche search (2 scans = 200 quota units)."""
    specific = clean_text(str(post.get("target_search") or post.get("title") or "")).lower().strip(' ."\'')
    specific = " ".join(specific.split()[:7])
    topic = topic_hashtag(post)
    broad = {"stoicism": "stoic mindset", "selfrespect": "self respect narcissist"}.get(
        topic, (topic + " narcissist") if topic and topic != "narcissist" else "narcissistic abuse")
    out = []
    for q in (specific, broad):
        if q and q not in out:
            out.append(q)
    return out[:TREND_QUERIES]


def merge_scans(scans):
    merged = {}
    for sc in scans:
        for t, (n, w) in sc.items():
            m_ = merged.setdefault(t, [0, 0.0])
            m_[0] += n
            m_[1] += w
    return merged


def trend_relevance(tag, post):
    """0..3: does the hashtag fit this video? (its words appear in the title/script/target search = 3,
    it is a niche word = 1)."""
    text = f"{post.get('title') or ''} {post.get('target_search') or ''} {post.get('script') or post.get('description') or ''}".lower()
    flat = re.sub(r"[^a-z0-9]", "", text)
    score = 0
    if tag in flat or any(len(w) >= 5 and (w in tag) for w in re.findall(r"[a-z]+", text)):
        score += 2
    if any(st in tag for st in NICHE_STEMS):
        score += 1
    return score


def prompt_pick_hashtags(post, cands, k):
    listing = ", ".join(f"#{t} (used by {n} of the top videos)" for t, n, _ in cands)
    return (
        "You choose the hashtags for one YouTube video of a channel about narcissistic manipulation and Stoic "
        "resilience. Below are hashtags that the MOST-VIEWED recent videos of this niche really use.\n\n"
        f"VIDEO TITLE: {post.get('title')}\nOPENING LINE: {post.get('hook') or ''}\n"
        f"WHAT IT SAYS: {str(post.get('script') or post.get('description') or '')[:420]}\n\n"
        f"CANDIDATES: {listing}\n\n"
        f"Pick up to {k} that a viewer of THIS video would really follow: they must describe what this video is about "
        "(its tactic, its situation, its audience). Skip anything generic, off-topic, spammy or only loosely related. "
        "Use ONLY hashtags from the candidate list, written exactly as listed, without the # symbol. "
        'Return ONLY valid JSON: {"hashtags": ["tag1", "tag2"]}')


def pick_trend_hashtags(post, merged, k=3):
    """Up to k hashtags from the scan that fit this video: Gemini chooses among the best candidates; if that
    fails, the ones that match the video's own words. [] when nothing fits."""
    pool = [(t, n, w) for t, (n, w) in merged.items() if trend_relevance(t, post) >= 1]
    pool.sort(key=lambda x: (trend_relevance(x[0], post), x[2]), reverse=True)
    pool = pool[:25]
    if not pool:
        return []
    allowed = {t for t, _, _ in pool}
    picks = []
    try:
        data = extract_json(call_gemini(prompt_pick_hashtags(post, pool, k), temperature=0.3))
        raw = data.get("hashtags", []) if isinstance(data, dict) else []
        for t in raw:
            t = re.sub(r"[^a-z0-9]", "", str(t).lower())
            if t in allowed and t not in picks:
                picks.append(t)
    except Exception as e:                                   # includes QuotaExhausted: a hashtag must never stop an upload
        log(f"[Trends] Gemini pick skipped ({str(e)[:90]}); using the best word matches")
    if not picks:
        picks = [t for t, _, _ in pool if trend_relevance(t, post) >= 3][:k]
    return picks[:k]


def apply_trends(youtube, post, long_form=False):
    """Scan the niche, then put the compatible trending hashtags FIRST in post['hashtags'] (Shorts show topic +
    these; long-form shows 3). Records them as post['trend_tags']. Never raises, never blocks an upload."""
    if not TRENDS_ON or youtube is None:
        return post
    try:
        qs = trend_queries(post, long_form)
        merged = merge_scans([scan_niche_hashtags(youtube, q, long_form) for q in qs])
        if not merged:
            return post
        picks = pick_trend_hashtags(post, merged, k=2 if long_form else 3)
        top = ", ".join(f"#{t}({n})" for t, (n, _) in sorted(merged.items(), key=lambda x: -x[1][1])[:8])
        log(f"[Trends] most used in the niche now: {top}")
        if picks:
            own = [t for t in (post.get("hashtags") or []) if t not in picks]
            if long_form:
                post["hashtags"] = own[:1] + picks + own[1:]
            else:
                post["hashtags"] = picks + own
            post["trend_tags"] = picks
            log("[Trends] hashtags that fit this video: " + " ".join("#" + t for t in picks))
        else:
            log("[Trends] nothing in the scan fits this video: keeping its own hashtags")
    except Exception as e:
        log(f"[Trends] skipped ({str(e)[:100]})")
    return post


def refresh_stats(youtube, history):
    """Attach views/likes/comments to past videos. Needs a token with read access; skips if not."""
    ids = [h["video_id"] for h in history if h.get("video_id")][-50:]
    if not ids:
        return 0
    try:
        resp = youtube.videos().list(part="statistics", id=",".join(ids)).execute()
    except HttpError as e:
        log(f"[Stats] skipped ({e.resp.status}): this token cannot read video stats. To enable "
            "the learning loop, re-authorise with get_token.py (adds youtube.readonly).")
        return 0
    except Exception as e:
        log(f"[Stats] skipped: {str(e)[:120]}")
        return 0
    by_id = {it["id"]: it.get("statistics", {}) for it in resp.get("items", [])}
    n = 0
    for h in history:
        st = by_id.get(h.get("video_id"))
        if st is not None:
            h["views"] = int(st.get("viewCount", 0))
            h["likes"] = int(st.get("likeCount", 0))
            h["comments"] = int(st.get("commentCount", 0))
            n += 1
    log(f"[Stats] updated {n} videos")
    perf = format_performance(history)
    if perf:
        log("[Stats] median views by format: " + ", ".join(
            f"{k}={v:.0f}" for k, v in sorted(perf.items(), key=lambda x: -x[1])))
    return n


def _credentials():
    if not YOUTUBE_CREDENTIALS_JSON:
        raise RuntimeError("YOUTUBE_CREDENTIALS secret is missing")
    creds_dict = json.loads(YOUTUBE_CREDENTIALS_JSON)
    creds = google.oauth2.credentials.Credentials(
        token=None,
        refresh_token=creds_dict["refresh_token"],
        client_id=creds_dict["client_id"],
        client_secret=creds_dict["client_secret"],
        token_uri=creds_dict.get("token_uri", "https://oauth2.googleapis.com/token"),
    )
    creds.refresh(Request())
    return creds


def get_youtube():
    return build("youtube", "v3", credentials=_credentials(), cache_discovery=False)


def get_analytics():
    return build("youtubeAnalytics", "v2", credentials=_credentials(), cache_discovery=False)


def _err_text(e):
    status = getattr(getattr(e, "resp", None), "status", "")
    return f"{status} {str(e)[:140]}".strip()


# ---- playlists: a series (and the long-form that expands it) are watched in order ----------------
def create_playlist(youtube, title, description):
    """A public playlist; returns its id, or None. A playlist problem must never stop an upload."""
    try:
        resp = youtube.playlists().insert(part="snippet,status", body={
            "snippet": {"title": title[:150], "description": description[:4900], "defaultLanguage": "en"},
            "status": {"privacyStatus": "public"}}).execute()
        pid = resp.get("id")
        log(f"[Playlist] created '{title}' ({pid})")
        return pid
    except Exception as e:
        log(f"[Playlist] could not create '{title}': {_err_text(e)}")
        return None


def add_to_playlist(youtube, playlist_id, video_id):
    for attempt in (1, 2):
        try:
            youtube.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()
            log(f"[Playlist] added {video_id} to {playlist_id}")
            return True
        except Exception as e:
            if attempt == 1:
                time.sleep(4)                                # a video that was just uploaded may need a moment
                continue
            log(f"[Playlist] could not add {video_id}: {_err_text(e)}")
    return False


def series_playlist(youtube, series):
    """The playlist of a series (created on its first upload). None when YouTube refuses."""
    if series.get("playlist_id"):
        return series["playlist_id"]
    desc = (f"{series['name']}: a connected series of short videos. Watch the parts in order.\n\n"
            + (series.get("target_search") or ""))
    series["playlist_id"] = create_playlist(youtube, series["name"], desc)
    return series["playlist_id"]


# ---- retention: what YouTube Analytics says about each video ------------------------------------
ANALYTICS_METRICS = ("views,engagedViews,averageViewDuration,averageViewPercentage,subscribersGained,"
                     "estimatedMinutesWatched")


def _rows_by_video(resp):
    heads = [c.get("name") for c in (resp or {}).get("columnHeaders", [])]
    out = {}
    for row in (resp or {}).get("rows") or []:
        d = dict(zip(heads, row))
        if d.get("video"):
            out[d["video"]] = d
    return out


def refresh_retention(history, analytics=None, quiet=False):
    """Attach average % watched, average view duration and subscribers gained to the bot's videos
    (YouTube Analytics API). The hook / format learning uses them. Skips quietly when the token or the
    Google Cloud project cannot read Analytics - uploads never depend on it."""
    if os.environ.get("RETENTION", "1").strip().lower() in ("0", "false", "no", "off"):
        return 0
    dated = [(h, _parse_date(h.get("date"))) for h in history if h.get("video_id")][-60:]
    if not dated:
        return 0
    today = datetime.datetime.now(datetime.timezone.utc).date()
    firsts = [d.date() for _, d in dated if d]
    start = max(min(firsts) if firsts else today - datetime.timedelta(days=90),
                today - datetime.timedelta(days=700))
    try:
        analytics = analytics or get_analytics()
    except Exception as e:
        log(f"[Retention] skipped: {str(e)[:100]}")
        return 0
    base = dict(ids="channel==MINE", startDate=start.isoformat(), endDate=today.isoformat(),
                metrics=ANALYTICS_METRICS, dimensions="video", sort="-views", maxResults=200)
    ids = [h["video_id"] for h, _ in dated]
    try:
        try:
            resp = analytics.reports().query(filters="video==" + ",".join(ids), **base).execute()
        except HttpError as e:
            if e.resp.status in (401, 403):
                raise
            resp = analytics.reports().query(**base).execute()         # same report without the video filter
    except HttpError as e:
        if e.resp.status in (401, 403):
            log("[Retention] skipped: this token cannot read YouTube Analytics. To switch the retention "
                "learning on: enable 'YouTube Analytics API' in Google Cloud (APIs & Services > Library), "
                "run get_token.py again (it now adds yt-analytics.readonly) and replace the secret.")
        else:
            log(f"[Retention] skipped: {_err_text(e)}")
        return 0
    except Exception as e:
        log(f"[Retention] skipped: {str(e)[:100]}")
        return 0
    by = _rows_by_video(resp)
    n = 0
    for h, _ in dated:
        d = by.get(h.get("video_id"))
        if not d:
            continue
        h["a_views"] = int(d.get("views") or 0)
        if d.get("engagedViews") is not None and h["a_views"] >= 30:     # past the opening seconds / all views
            h["eng"] = int(d.get("engagedViews") or 0)
            h["eng_ratio"] = round(max(0.0, min(1.0, h["eng"] / h["a_views"])), 3)
        h["avp"] = round(float(d.get("averageViewPercentage") or 0), 1)
        h["avd"] = round(float(d.get("averageViewDuration") or 0), 1)
        h["subs"] = int(d.get("subscribersGained") or 0)
        n += 1
    log(f"[Retention] updated {n} videos from YouTube Analytics")
    if quiet:                                    # e.g. long-form videos: the Short-learning logs do not apply
        return n
    sm = swipe_summary(history)
    if sm:
        log(f"[Retention] newest {sm['n']} videos: median {sm['stayed'] * 100:.0f}% of views got past the opening "
            f"({100 - sm['stayed'] * 100:.0f}% swiped away)" + (f", average watched {sm['avp']:.0f}%" if sm["avp"] is not None else ""))
    bonus = hook_type_bonus(history)
    if bonus:
        log("[Retention] hook types by real retention: " + ", ".join(
            f"{k}={v:+.1f}" for k, v in sorted(bonus.items(), key=lambda x: -x[1])))
    return n


# ---- is the video really public? ----------------------------------------------------------------------
# YouTube locks videos uploaded through an API project that has not passed its compliance audit to PRIVATE,
# whatever privacyStatus the upload asked for. A private video has no views and no watch hours, so every
# upload is checked afterwards, fixed when it can be, and the reason is said plainly when it cannot.
STATUS_WRITABLE = ("privacyStatus", "embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids",
                   "containsSyntheticMedia")
LOCK_HELP = ("YouTube kept it {state}. API uploads from a Google Cloud project that has not passed YouTube's API "
             "compliance audit are locked to private, and no API call can lift that (it shows in Studio as a "
             "restricted/locked video). Fix: apply for the audit at https://support.google.com/youtube/contact/yt_api_form "
             "(until then, set each long video to Public by hand in Studio).")


def read_video_status(youtube, video_id):
    for attempt in (1, 2):
        items = youtube.videos().list(part="status", id=video_id).execute().get("items", [])
        if items:
            return items[0].get("status", {})
        if attempt == 1:
            time.sleep(3)                                    # a video that was just uploaded may need a moment
    return None


def verify_published(youtube, video_id, want="public", fix=True):
    """Check (1 quota unit) that the video has the visibility the bot asked for; if it is private/unlisted but
    should be public, flip it (50 units). Returns (state, text): state is ok | fixed | locked | failed | unknown.
    Never raises."""
    try:
        st = read_video_status(youtube, video_id)
        if st is None:
            return "unknown", "the video is not visible to the API yet"
        if st.get("uploadStatus") in ("rejected", "failed"):
            why = st.get("rejectionReason") or st.get("failureReason") or st["uploadStatus"]
            return "failed", f"YouTube did not accept the upload ({why})"
        cur = st.get("privacyStatus")
        if cur == want or want != "public":
            return "ok", cur or "unknown"
        if not fix:
            return "locked", f"it is {cur}, not public"
        body = {k: st[k] for k in STATUS_WRITABLE if k in st}
        body["privacyStatus"] = "public"
        youtube.videos().update(part="status", body={"id": video_id, "status": body}).execute()
        st2 = read_video_status(youtube, video_id) or {}
        if st2.get("privacyStatus") == "public":
            return "fixed", f"it was {cur}; now public"
        return "locked", LOCK_HELP.format(state=st2.get("privacyStatus") or cur)
    except HttpError as e:
        return "unknown", f"could not check ({_err_text(e)})"
    except Exception as e:
        return "unknown", f"could not check ({str(e)[:100]})"


def upload_to_youtube(youtube, video_file_path, title, description, tags):
    body = {
        "snippet": {
            "title": title.replace("<", "").replace(">", "")[:100],
            "description": description,
            "tags": tags,
            "categoryId": "27",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video_file_path, chunksize=-1, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log(f"[YouTube] Uploaded {int(status.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                time.sleep(2 ** retries + random.random())
                continue
            raise
        except (ConnectionError, TimeoutError) as e:
            if retries >= 5:
                raise
            retries += 1
            log(f"[YouTube] network error ({e}); retry {retries}/5")
            time.sleep(2 ** retries)
    log(f"[YouTube] Success! Video ID: {response['id']}")
    return response["id"]


# ============================================================
# MAIN
# ============================================================
LINK_COMMENTS = os.environ.get("LINK_COMMENTS", "1").strip().lower() not in ("0", "false", "no", "off")


def post_comment(youtube, video_id, text):
    """A top-level comment from the channel on one of its own videos (50 quota units). The API cannot PIN
    a comment (pinning stays a Studio click) but a plain comment with a link works and links are clickable
    there. Never raises: the upload is already done and a comment is a bonus."""
    try:
        youtube.commentThreads().insert(part="snippet", body={"snippet": {
            "videoId": video_id,
            "topLevelComment": {"snippet": {"textOriginal": str(text)[:9000]}}}}).execute()
        log(f"[Comment] posted on {video_id}")
        return True
    except HttpError as e:
        status = getattr(getattr(e, "resp", None), "status", "")
        hint = (" - the token cannot write comments; run get_token.py again (it asks for youtube.force-ssl)"
                if status in (401, 403) else "")
        log(f"[Comment] not posted on {video_id} ({status}): {_err_text(e)}{hint}")
    except Exception as e:
        log(f"[Comment] not posted on {video_id}: {str(e)[:120]}")
    return False


def series_link_comments(youtube, series, part_n, video_id, playlist_id):
    """Binge path between the parts (Studio: only ~3% of viewers come back): the NEW part gets a comment with
    the whole series in order, and the PREVIOUS part gets a comment with a link to this new part."""
    posted = 0
    if playlist_id and post_comment(
            youtube, video_id, f"Watch the whole series in order: https://www.youtube.com/playlist?list={playlist_id}"):
        posted += 1
    prev = next((p for p in (series.get("parts") or []) if p.get("n") == part_n - 1 and p.get("video_id")), None)
    if prev and post_comment(youtube, prev["video_id"],
                             f"Part {part_n} is out. Watch it next: https://youtu.be/{video_id}"):
        posted += 1
    return posted


def pinned_comment(post):
    q = "Which part hit home for you? Tell me below."
    sr = post.get("series")
    if sr and post.get("next_teaser") and sr["n"] < sr["of"]:
        return f"Part {sr['n'] + 1} is next: {post['next_teaser']}. Follow so you do not miss it. {q}"
    if post.get("next_teaser"):
        return f"Next: {post['next_teaser']}. Follow so you do not miss it. {q}"
    return q


def summary_note(post, video_id, ideas_left=None, posted=0, publish=None):
    """GitHub 'run summary': what to do by hand in Studio (Related video, pinned comment)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"### Uploaded: {post['title']}\n"
                    f"- Format: `{post['format']}`\n"
                    f"- Edit in Studio: https://studio.youtube.com/video/{video_id}/edit\n")
            if publish and publish[0] == "fixed":
                f.write(f"- Visibility: the upload came out non-public; the bot checked and made it public ({publish[1]}).\n")
            elif publish and publish[0] in ("locked", "failed"):
                f.write(f"- **WARNING - this Short is NOT public:** {publish[1]}\n")
            if post.get("format") == "numbered_list":
                f.write("- Optional: set **Related video** to your long-form video here "
                        "(Studio > Content > this Short > Related video).\n")
            if posted:
                f.write(f"- The bot posted {posted} link comment(s) (next part / whole series). Optional: pin the "
                        "playlist one in Studio (the API cannot pin).\n")
            f.write(f"- Pinned comment to paste: {pinned_comment(post)}\n")
            if post.get("series"):
                sr = post["series"]
                f.write(f"- Series: **{sr['name']}**, part {sr['n']} of {sr['of']} (the bot adds each part to the "
                        "series playlist)\n")
            if post.get("hook_type"):
                f.write(f"- Opening type: `{post['hook_type']}` (the retention learning compares these)\n")
            if post.get("len_mode"):
                f.write(f"- Length test: `{post['len_mode']}`"
                        + (f" | spoken end line: \"{post['spoken_cta']}\"" if post.get("spoken_cta") else "")
                        + " (the Channel Optimizer report compares these)\n")
            if post.get("target_search"):
                f.write(f"- Target search: `{post['target_search']}` | hashtags: "
                        + " ".join("#" + t for t in seo_hashtags(post)) + "\n")
            if post.get("lens"):
                where = ("your own idea from my_ideas.txt" if post.get("idea")
                         else f"setting `{post.get('setting')}`")
                f.write(f"- Concept: {where} | angle `{post['lens']}` | voice `{post.get('stance')}`\n")
            if ideas_left:
                f.write(f"- Ideas left in my_ideas.txt (optional): {ideas_left}\n")
    except OSError:
        pass


def main():
    ffmpeg_bin()                                           # fail fast if ffmpeg is missing
    history = load_history()

    youtube = None
    if YOUTUBE_CREDENTIALS_JSON:
        try:
            youtube = get_youtube()
        except Exception as e:
            if not DRY_RUN:
                raise
            log(f"[YouTube] auth failed (dry run continues): {e}")
    elif not DRY_RUN:
        raise RuntimeError("YOUTUBE_CREDENTIALS secret is missing")
    if youtube:
        refresh_stats(youtube, history)
        refresh_retention(history)                         # optional: needs the Analytics scope, skips quietly
    STUDIO_EXTRA[:] = apply_studio(history)                # optional studio_export.csv (subscribers per video)

    series_state = load_series() if SERIES_ENABLED else None
    log("=== 1) Generating script ===")
    post = generate_post(history, series_state)
    apply_trends(youtube, post)                            # hashtags the niche really uses, filtered to fit this video
    log(f"Format : {post['format']} / ending: {post['ending']}")
    log(f"Title  : {post['title']}")
    log(f"Banner : {post['on_screen_hook']}")
    log(f"SEO    : target search '{post.get('target_search') or '(none)'}' | hashtags "
        + " ".join("#" + t for t in seo_hashtags(post)))
    log(f"Script : {post['script']}")
    log(f"Next   : {post['next_teaser'] or '(none)'}")
    if post.get("series"):
        log(f"Series : {post['series']['name']} - part {post['series']['n']} of {post['series']['of']}")

    log("=== 2) Creating video ===")
    video_path, meta = create_video(post)

    if DRY_RUN:
        log(f"=== DRY RUN: video saved to {video_path}, skipping upload and history ===")
        return

    log("=== 3) Uploading to YouTube ===")
    video_id = upload_to_youtube(
        youtube, video_path, post["title"], build_description(post), build_tags(post))
    pub_state, pub_text = verify_published(youtube, video_id, "public")
    if pub_state != "ok":
        log(f"[Publish] {pub_state.upper()}: {pub_text}")
    save_history(history, {
        "date": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "video_id": video_id,
        "format": post["format"],
        "ending": post["ending"],
        "title": post["title"],
        "hook": post["hook"],
        "script": post["script"],
        "next_teaser": post["next_teaser"],
        **{k: post[k] for k in ("idea", "setting", "lens", "stance", "title_shape", "searches", "target_search",
                                "hook_type", "trend_tags", "len_mode", "spoken_cta") if post.get(k)},
        **({"banner": post["on_screen_hook"]} if post.get("on_screen_hook") else {}),
        **({"series_id": post["series"]["id"], "series_name": post["series"]["name"],
            "series_part": post["series"]["n"], "series_of": post["series"]["of"]} if post.get("series") else {}),
        **meta,
    })
    posted = 0
    if post.get("series") and series_state is not None:
        sr = post["series"]
        s_done = record_part(series_state, sr["id"], sr["n"], video_id, post["title"])
        if s_done and youtube:
            pid = series_playlist(youtube, s_done)
            if pid:
                add_to_playlist(youtube, pid, video_id)
            if LINK_COMMENTS:
                try:
                    posted = series_link_comments(youtube, s_done, sr["n"], video_id, pid)
                except Exception as e:                       # a comment must never undo an upload
                    log(f"[Comment] skipped: {str(e)[:120]}")
        save_series(series_state)
    summary_note(post, video_id, ideas_left=len(unused_ideas(history)), posted=posted,
                 publish=(pub_state, pub_text))
    log("=== DONE ===")


if __name__ == "__main__":
    try:
        main()
    except QuotaExhausted as exc:
        log(f"STOPPED: {exc}")
        try:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write(f"### No video this run\n{exc}\n")
        except Exception:
            pass
        sys.exit(1)
    except Exception as exc:
        log(f"FATAL: {exc}")
        raise
