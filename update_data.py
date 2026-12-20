#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
update_data.py — i20.co.uk content pipeline (v3).

Runs every weekday morning via GitHub Actions:

  1. FETCH    Latest Office for National Statistics (ONS) time series for each
              tracked topic. Every topic has its own statistic that actually
              measures it.
  2. DETECT   A topic gets a new article only when ONS has published a newer
              period than the last one i20 wrote about. On most days nothing is
              new and the script exits without touching the site.
  3. WRITE    gpt-4o-mini drafts the article from a fact sheet computed here.
              Every number in the draft is checked against that fact sheet, and
              a draft that cites anything else is rejected and rewritten.
  4. PUBLISH  Each article gets its own permanent page that is never
              overwritten. Topic pages, the homepage, sitemap and RSS feed are
              rebuilt from the archive in _pipeline/articles.json (the leading
              underscore keeps that folder off the public site).

Usage:
  python update_data.py             normal run (fetch, publish anything new)
  python update_data.py --rebuild   regenerate every page from the archive,
                                    without fetching or writing anything new
                                    (use after changing a template)

Set I20_FAKE_WRITER=1 to test without an OpenAI key (writes placeholder text).
"""

from __future__ import annotations

import csv
import email.utils
import html
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import requests

# --------------------------------------------------------------------------
# Paths and settings
# --------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.abspath(__file__))
ARCHIVE_FILE = os.path.join(ROOT, "_pipeline", "articles.json")
INSIGHTS_DIR = os.path.join(ROOT, "insights")
CHARTS_DIR = os.path.join(ROOT, "charts")
SITE = "https://i20.co.uk"

# The stronger model is tried first; if the account cannot use it, the run
# switches to the fallback automatically and logs a warning.
OPENAI_MODEL = os.environ.get("I20_MODEL", "gpt-4.1")
FALLBACK_MODEL = "gpt-4o-mini"
OPENAI_TIMEOUT_SECONDS = 90
HTTP_TIMEOUT_SECONDS = 25
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 4
GA_ID = "G-KFDVTZ9X7M"

ONS_CSV = "https://www.ons.gov.uk/generator?format=csv&uri={uri}"

SECTORS = {
    "technology": "Technology",
    "jobs": "Jobs",
    "economy": "Economy",
    "healthcare": "Healthcare",
    "housing": "Housing",
}
SECTOR_COLORS = {
    "technology": "#0d9488",
    "jobs": "#d97706",
    "economy": "#1e3a5f",
    "healthcare": "#e8634a",
    "housing": "#2d8a56",
}

# --------------------------------------------------------------------------
# Topics. Each one is tied to a single ONS series that measures it directly.
#
#   kind    rate     a percentage; changes are in percentage points
#           count_k  a count published in thousands
#           per1000  a rate per 1,000 employees
#           growth   month-on-month growth in %, compared as values not changes
#   span    3        rolling three-month period (Labour Force Survey, vacancies,
#                    earnings); compared with the previous non-overlapping three
#                    months, as ONS does
#           1        single month
#   hub     the topic page slug. Three reuse URLs that already have Google
#           impressions, so that search history is kept.
#   context other topics whose latest figure is added to the fact sheet
#
# The intro text is written by hand, contains no figures, and never changes.
# --------------------------------------------------------------------------

TOPICS = [
    {
        "id": "youth-unemployment", "hub": "ai-and-the-entry-level-job", "sector": "technology",
        "name": "AI and the entry-level job",
        "measure": "Youth unemployment rate (ages 16 to 24)",
        "uri": "/employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgwy/lms",
        "kind": "rate", "span": 3, "slug": "uk-youth-unemployment-rate",
        "context": ["unemployment"],
        "angle": ("what the youth unemployment rate says about the entry-level jobs market at a "
                  "time when employers are adopting AI tools. The data cannot show whether AI is a "
                  "cause. Treat it as one possible explanation alongside others, such as the wider "
                  "economy or the cost of hiring, and do not assert any of them as fact."),
        "intro": ("Entry-level roles are where employers' use of AI could show up first, and young "
                  "people depend on those roles more than anyone. The clearest official signal is the "
                  "unemployment rate for 16 to 24-year-olds from the ONS Labour Force Survey. It counts "
                  "everyone in that age group who is looking for work and able to start, including "
                  "students. On its own it cannot show why the rate moves, so each update here sets out "
                  "what the figure does and does not tell us."),
    },
    {
        "id": "tech-vacancies", "hub": "tech-job-vacancies", "sector": "technology",
        "name": "Tech hiring",
        "measure": "Job vacancies in information and communication",
        "uri": "/employmentandlabourmarket/peopleinwork/employmentandemployeetypes/timeseries/jp9p/lms",
        "kind": "count_k", "span": 3, "slug": "uk-tech-job-vacancies",
        "context": ["vacancies"],
        "angle": ("what demand for workers in information and communication suggests about tech "
                  "hiring. Any link to AI is a possibility to discuss, not a finding."),
        "intro": ("The information and communication sector covers publishing, broadcasting, telecoms, "
                  "and computer programming and IT services. The ONS Vacancy Survey counts how many jobs "
                  "in the sector employers are actively trying to fill, averaged over three months. It is "
                  "a useful read on demand for tech workers, although it cannot separate roles affected "
                  "by AI from the rest."),
    },
    {
        "id": "unemployment", "hub": "uk-unemployment-rate", "sector": "jobs",
        "name": "Unemployment",
        "measure": "Unemployment rate (ages 16 and over)",
        "uri": "/employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgsx/lms",
        "kind": "rate", "span": 3, "slug": "uk-unemployment-rate",
        "context": ["vacancies"],
        "angle": ("what the change means for people looking for work, and whether it fits a cooling "
                  "or strengthening jobs market. Note that the Labour Force Survey has had low response "
                  "rates in recent years, so small moves deserve caution."),
        "intro": ("The headline unemployment rate is the share of economically active people aged 16 "
                  "and over who are out of work, looking for a job and able to start. It comes from the "
                  "ONS Labour Force Survey and covers rolling three-month periods. ONS has warned that "
                  "low survey response rates make the figures less reliable than they used to be, so "
                  "small changes should be read with care."),
    },
    {
        "id": "vacancies", "hub": "uk-job-vacancies", "sector": "jobs",
        "name": "Job vacancies",
        "measure": "Total UK job vacancies",
        "uri": "/employmentandlabourmarket/peopleinwork/employmentandemployeetypes/timeseries/ap2y/lms",
        "kind": "count_k", "span": 3, "slug": "uk-job-vacancies",
        "context": ["unemployment"],
        "angle": "what the number of vacancies says about how hard it is to find a job and how keen employers are to hire.",
        "intro": ("Vacancies measure how many jobs employers are actively recruiting for, from the ONS "
                  "Vacancy Survey of businesses, averaged over three months. Falling vacancies are often "
                  "an early sign that the jobs market is cooling, before unemployment starts to rise."),
    },
    {
        "id": "redundancies", "hub": "uk-redundancies", "sector": "jobs",
        "name": "Redundancies",
        "measure": "Redundancy rate (per 1,000 employees)",
        "uri": "/employmentandlabourmarket/peoplenotinwork/redundancies/timeseries/beir/lms",
        "kind": "per1000", "span": 3, "slug": "uk-redundancy-rate",
        "context": ["unemployment"],
        "angle": "whether employers are cutting jobs, and what the rate means for workers' job security.",
        "intro": ("The redundancy rate counts how many people per 1,000 employees were made redundant "
                  "in the three months before they were surveyed, from the ONS Labour Force Survey. It "
                  "rises sharply in downturns, which makes it one of the more direct signals of whether "
                  "employers are cutting jobs."),
    },
    {
        "id": "pay", "hub": "uk-wage-growth", "sector": "economy",
        "name": "Pay growth",
        "measure": "Annual growth in average total pay",
        "uri": "/employmentandlabourmarket/peopleinwork/earningsandworkinghours/timeseries/kac3/lms",
        "kind": "rate", "span": 3, "slug": "uk-wage-growth",
        "context": ["inflation"],
        "angle": ("whether pay is keeping up with prices. Compare with inflation only using the "
                  "inflation figure in the fact sheet, and say which periods each figure covers."),
        "intro": ("Average weekly earnings track what employees are paid, including bonuses, compared "
                  "with a year earlier and averaged over three months. Setting pay growth against "
                  "inflation shows whether wages are rising faster than prices."),
    },
    {
        "id": "inflation", "hub": "uk-inflation-rate", "sector": "economy",
        "name": "Inflation",
        "measure": "CPI annual inflation rate",
        "uri": "/economy/inflationandpriceindices/timeseries/d7g7/mm23",
        "kind": "rate", "span": 1, "slug": "uk-inflation-rate",
        "context": ["pay"],
        "angle": ("what the rate means for household budgets and for the Bank of England, whose "
                  "inflation target is 2%."),
        "intro": ("The Consumer Prices Index measures how much the prices of a typical basket of goods "
                  "and services have changed over the past year. It is the measure the Bank of England "
                  "targets, and the one most people mean by 'the inflation rate'."),
    },
    {
        "id": "gdp", "hub": "uk-gdp-monthly", "sector": "economy",
        "name": "The economy",
        "measure": "Monthly GDP growth (month on month)",
        "uri": "/economy/grossdomesticproductgdp/timeseries/ecyx/mgdp",
        "kind": "growth", "span": 1, "slug": "uk-gdp-growth",
        "context": [],
        "angle": ("what the month's figure says about the economy. Single months are volatile and "
                  "often revised, so avoid reading too much into one month."),
        "intro": ("Monthly GDP estimates how much the UK economy grew or shrank compared with the "
                  "previous month. Single months are volatile and often revised, so ONS puts more weight "
                  "on three-month comparisons, but the monthly figure is the first look at how the "
                  "economy is doing."),
    },
    {
        "id": "long-term-sick", "hub": "too-ill-to-work", "sector": "healthcare",
        "name": "Too ill to work",
        "measure": "People aged 16 to 64 inactive because of long-term sickness",
        "uri": "/employmentandlabourmarket/peoplenotinwork/economicinactivity/timeseries/lf69/lms",
        "kind": "count_k", "span": 3, "slug": "uk-long-term-sickness-inactivity",
        "context": [],
        "angle": ("what the figure means for the workforce, the benefits system and the NHS. Do not "
                  "cite any policy costs, targets or figures that are not in the fact sheet."),
        "intro": ("Economic inactivity means being neither in work nor looking for it. The number of 16 "
                  "to 64-year-olds who give long-term sickness as the main reason has become one of the "
                  "most closely watched figures in UK labour market policy. The estimate comes from the "
                  "ONS Labour Force Survey and covers rolling three-month periods."),
    },
    {
        "id": "health-care-vacancies", "hub": "social-care-workforce-gap", "sector": "healthcare",
        "name": "Health and care staffing",
        "measure": "Job vacancies in human health and social work",
        "uri": "/employmentandlabourmarket/peopleinwork/employmentandemployeetypes/timeseries/jp9w/lms",
        "kind": "count_k", "span": 3, "slug": "uk-health-and-social-care-vacancies",
        "context": ["vacancies"],
        "angle": ("what the figure says about recruitment pressure in the NHS and social care. The "
                  "series combines both and cannot separate them."),
        "intro": ("This series counts open vacancies across the NHS, private healthcare and social care "
                  "combined, from the ONS Vacancy Survey averaged over three months. It does not split "
                  "hospitals from care homes, but it is the most frequent official read on how hard the "
                  "sector is finding it to recruit."),
    },
    {
        "id": "rents", "hub": "uk-rent-inflation", "sector": "housing",
        "name": "Rents",
        "measure": "Annual change in rents (CPIH actual rents for housing)",
        "uri": "/economy/inflationandpriceindices/timeseries/l56s/mm23",
        "kind": "rate", "span": 1, "slug": "uk-rent-inflation",
        "context": ["inflation"],
        "angle": ("what the figure means for renters. It covers social as well as private rents, so "
                  "say so rather than describing it as private rents alone."),
        "intro": ("This is the annual rate of change in the rents people actually pay for their homes, "
                  "as measured within the CPIH inflation index. It covers both private and social "
                  "renters, so it moves more slowly than figures for private rents alone, but it is "
                  "published every month alongside inflation."),
    },
]
TOPIC_BY_ID = {t["id"]: t for t in TOPICS}
TOPIC_ORDER = {t["id"]: i for i, t in enumerate(TOPICS)}

# Pages from the old 20-briefing format. Each becomes a redirect to the
# closest current page, marked noindex, so old links keep working.
RETIRED = {
    "high-street-bank-deserts": "/",
    "the-turnout-crisis": "/",
    "regional-productivity-divide": "/insights/uk-gdp-monthly.html",
    "gig-economy-pension-void": "/insights/uk-wage-growth.html",
    "rural-broadband-last-mile": "/",
    "digital-only-by-default": "/",
    "britains-data-centre-boom": "/insights/tech-job-vacancies.html",
    "nhs-dentistry-deserts": "/",
    "the-eight-am-gp-scramble": "/",
    "ai-state-school-divide": "/insights/ai-and-the-entry-level-job.html",
    "persistent-absence-generation": "/",
    "teacher-retention-cliff": "/",
    "send-funding-squeeze": "/",
    "generation-rent-at-fifty": "/insights/uk-rent-inflation.html",
    "trust-in-westminster": "/",
    "childhoods-in-temporary-accommodation": "/",
    "empty-homes-paradox": "/",
}

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
MON3 = [m[:3].upper() for m in MONTHS]

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s %(message)s", stream=sys.stdout)
log = logging.getLogger("i20")


# --------------------------------------------------------------------------
# Periods
# --------------------------------------------------------------------------

def pkey(year, month):
    return year * 12 + (month - 1)


def from_key(key):
    return key // 12, key % 12 + 1


def period_label(key, span):
    """'July to September 2026', 'November 2025 to January 2026' or 'November 2026'."""
    y, m = from_key(key)
    if span == 1:
        return f"{MONTHS[m - 1]} {y}"
    sy, sm = from_key(key - (span - 1))
    if sy == y:
        return f"{MONTHS[sm - 1]} to {MONTHS[m - 1]} {y}"
    return f"{MONTHS[sm - 1]} {sy} to {MONTHS[m - 1]} {y}"


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def human_date(iso):
    d = datetime.strptime(iso[:10], "%Y-%m-%d")
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


# --------------------------------------------------------------------------
# Number formatting. All numbers shown to readers or the writer go through
# these, so the fact sheet, the page and the checks agree exactly.
# --------------------------------------------------------------------------

def fmt_value(kind, v):
    if kind in ("rate", "growth"):
        return f"{v:.1f}%"
    if kind == "count_k":
        return f"{round(v * 1000):,}"
    if kind == "per1000":
        return f"{v:.1f} per 1,000 employees"
    raise ValueError(kind)


def fmt_short(kind, v):
    """Compact form for cards and figure boxes."""
    if kind == "per1000":
        return f"{v:.1f}"
    return fmt_value(kind, v)


def threshold(kind):
    return 0.5 if kind == "count_k" else 0.05


def describe_change(kind, cur, old):
    """Return (direction, short_text, long_text) for cur compared with old."""
    d = cur - old
    if abs(d) < threshold(kind):
        return "unchanged", "No change", "unchanged"
    direction = "up" if d > 0 else "down"
    arrow = "▲" if d > 0 else "▼"
    if kind == "rate":
        size = f"{abs(d):.1f} percentage points"
        short = f"{arrow} {abs(d):.1f} pts"
    elif kind == "per1000":
        size = f"{abs(d):.1f} per 1,000 employees"
        short = f"{arrow} {abs(d):.1f}"
    elif kind == "count_k":
        pct = abs(d) / old * 100 if old else 0
        size = f"{round(abs(d) * 1000):,} ({pct:.1f}%)"
        short = f"{arrow} {round(abs(d) * 1000):,}"
    else:  # growth: compare the growth rates themselves
        size = f"{abs(d):.1f} percentage points"
        short = f"{arrow} {abs(d):.1f} pts"
    return direction, short, f"{direction} {size}"


# --------------------------------------------------------------------------
# Step 1 — Fetch ONS data
# --------------------------------------------------------------------------

def parse_ons_csv(text):
    """Return (meta, monthly_rows). monthly_rows = [(key, value)], oldest first."""
    meta, rows = {}, []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            continue
        a, b = row[0].strip(), row[1].strip()
        m = re.match(r"^(\d{4}) ([A-Z]{3})$", a)
        if m and m.group(2) in MON3:
            try:
                rows.append((pkey(int(m.group(1)), MON3.index(m.group(2)) + 1), float(b)))
            except ValueError:
                pass
        elif not re.match(r"^\d{4}", a):
            meta[a] = b
    rows.sort()
    return meta, rows


def fetch_topic(topic):
    url = ONS_CSV.format(uri=topic["uri"])
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, timeout=HTTP_TIMEOUT_SECONDS,
                                headers={"User-Agent": "i20.co.uk data pipeline (info@i20.co.uk)"})
            resp.raise_for_status()
            meta, rows = parse_ons_csv(resp.text)
            if len(rows) < 13:
                log.warning("%s: only %d monthly rows", topic["id"], len(rows))
                return None
            return build_stats(topic, meta, rows)
        except (requests.RequestException, ValueError) as exc:
            log.warning("%s attempt %d/%d: %s", topic["id"], attempt, MAX_RETRIES, exc)
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    return None


def build_stats(topic, meta, rows):
    kind, span = topic["kind"], topic["span"]
    values = dict(rows)
    key, cur = rows[-1]
    prev_key, year_key = key - span, key - 12
    if prev_key not in values or year_key not in values:
        raise ValueError("missing comparison periods")
    prev, year_ago = values[prev_key], values[year_key]

    window = [(k, v) for k, v in rows if k > key - 60]
    hi_k, hi_v = max(window, key=lambda kv: (kv[1], kv[0]))
    lo_k, lo_v = min(window, key=lambda kv: (kv[1], -kv[0]))

    release = meta.get("Release date", "")
    try:
        release = human_date(datetime.strptime(release, "%d-%m-%Y").strftime("%Y-%m-%d"))
    except ValueError:
        pass

    recent = [(key - n * span, values[key - n * span]) for n in range(4, -1, -1) if key - n * span in values]
    d_prev = describe_change(kind, cur, prev)
    d_year = describe_change(kind, cur, year_ago)
    return {
        "period": key,
        "period_label": period_label(key, span),
        "value": cur, "value_text": fmt_value(kind, cur),
        "prev": prev, "prev_label": period_label(prev_key, span), "prev_text": fmt_value(kind, prev),
        "prev_dir": d_prev[0], "prev_short": d_prev[1], "prev_long": d_prev[2],
        "year": year_ago, "year_label": period_label(year_key, span), "year_text": fmt_value(kind, year_ago),
        "year_dir": d_year[0], "year_short": d_year[1], "year_long": d_year[2],
        "high_text": fmt_value(kind, hi_v), "high_label": period_label(hi_k, span),
        "low_text": fmt_value(kind, lo_v), "low_label": period_label(lo_k, span),
        "recent": [[period_label(k, span), fmt_value(kind, v)] for k, v in recent],
        "series_title": meta.get("Title", ""), "cdid": meta.get("CDID", ""),
        "dataset": meta.get("Source dataset ID", ""),
        "release_date": release, "next_release": meta.get("Next release", ""),
        "ons_url": "https://www.ons.gov.uk" + topic["uri"],
        "history": [[k, v] for k, v in rows[-60:]],
    }


# --------------------------------------------------------------------------
# Step 2 — Charts
# --------------------------------------------------------------------------

def draw_chart(topic, stats, out_path):
    hist = stats["history"]
    keys = [k for k, _ in hist]
    vals = [v for _, v in hist]
    color = SECTOR_COLORS[topic["sector"]]
    xs = list(range(len(keys)))

    fig, ax = plt.subplots(figsize=(7, 2.8), dpi=130)
    fig.patch.set_facecolor("#f0f1f3")
    ax.set_facecolor("#f0f1f3")
    if topic["kind"] == "growth":
        ax.bar(xs, vals, color=[color if v >= 0 else "#b4413a" for v in vals], width=0.75)
        ax.axhline(0, color="#8a8a9e", linewidth=0.8)
    else:
        ax.fill_between(xs, vals, min(vals) - (max(vals) - min(vals)) * 0.1, alpha=0.18, color=color)
        ax.plot(xs, vals, color=color, linewidth=2.2)
    ticks = [i for i, k in enumerate(keys) if from_key(k)[1] == 1]
    ax.set_xticks(ticks)
    ax.set_xticklabels([str(from_key(keys[i])[0]) for i in ticks], fontsize=8, color="#52526a")
    ax.tick_params(axis="y", labelsize=8, colors="#52526a")
    if topic["kind"] == "count_k":
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:,.0f}k"))
    else:
        ax.yaxis.set_major_formatter(mticker.FormatStrFormatter("%.1f"))
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#d0d1d8")
    ax.grid(axis="y", color="#e2e3e8", linewidth=0.5)
    ax.set_title(topic["measure"], fontsize=10, color="#1a1a2e", loc="left", pad=10)
    plt.tight_layout()
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fig.savefig(out_path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)


# --------------------------------------------------------------------------
# Step 3 — Writing, with a fact check on every number
# --------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You write for i20, an independent UK publication that explains official statistics on the day "
    "they are published. Readers are informed UK adults. Use British English spelling.\n\n"
    "You will be given a fact sheet for one new release from the Office for National Statistics. "
    "Write a short news analysis of it, in the style of a good newspaper data reporter: plain, "
    "concrete sentences, each one adding something new.\n\n"
    "Hard rules:\n"
    "1. The fact sheet is your only source of numbers. Do not state any figure, percentage, amount "
    "or date that is not in it. Do not invent quotes, surveys, forecasts, policy announcements or "
    "anyone's views.\n"
    "2. Describe each change exactly as the fact sheet does (up, down or unchanged, and by how much). "
    "Do not use dramatic words such as plummet, soar, surge, skyrocket, staggering or alarming.\n"
    "3. Only call something a trend, or say it is consistent or steady, if the recent comparable "
    "periods in the fact sheet actually show that. If the figure rose and then fell, say so.\n"
    "4. Do not claim causes or consequences the data cannot show (for example, that people's health "
    "is improving because fewer are inactive through sickness). You may discuss possible "
    "explanations, clearly framed as possibilities.\n"
    "5. Name periods exactly as the fact sheet does, for example 'July to September 2026'.\n"
    "6. Do not repeat a figure you have already given. Avoid filler such as 'it is important to "
    "note', 'overall', 'in conclusion', 'landscape', 'navigate', 'remains to be seen' and "
    "'notable'. No headings, bullet points or markdown.\n\n"
    "Return a JSON object with exactly these keys:\n"
    '  "headline": 7 to 13 words. Start with the plain words people search for (for example '
    "'UK unemployment rate' or 'UK inflation'), then give the latest figure and whether it rose, "
    "fell or held steady. No vague endings such as 'amid shifts' or 'reflecting changes'.\n"
    '  "description": one sentence of 120 to 160 characters for search results. State the latest '
    "figure and the most important comparison as a plain fact. Do not start with Explore, "
    "Discover, Learn, Find out, This article or This analysis.\n"
    '  "paragraphs": an array of 4 or 5 paragraphs, about 380 words in total (320 to 450). Open with what '
    "happened. Then compare with the previous period and a year earlier, using the recent periods "
    "to describe the path honestly. Then give context from the five-year range. Finish with what it "
    "means, using the angle given."
)

TREND_WORDS = re.compile(r"\b(consistent(ly)?|continu(ing|ous|ed) (trend|decline|rise|fall|increase|decrease)|"
                         r"steady (decline|rise|fall|increase|decrease)|(downward|upward) (trend|trajectory)|"
                         r"sustained (decline|rise|fall|increase|decrease))\b", re.I)
STEADY_WORDS = re.compile(r"\b(steady|unchanged|holds?|holding|stable|flat at)\b", re.I)
BANNED_DESC_START = re.compile(r"^(explore|discover|learn|find out|this article|this analysis)\b", re.I)
BANNED_HEADLINE_WORDS = re.compile(r"\b(plummet\w*|soar\w*|surg\w*|skyrocket\w*|staggering|alarming|shock\w*|crash\w*)\b", re.I)
NUMBER_RE = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")


def describe_path(kind, recent):
    """Plain-English path through the recent comparable periods, e.g. 'rose from 15.9%
    (July to September 2025) to 16.4% (April to June 2026), then fell to 14.9% (July to
    September 2026)'. Computed here so the writer cannot misread the direction.
    Returns (text, moved_in_one_direction)."""
    if len(recent) < 3:
        return "", True
    vals = []
    for label, text in recent:
        nums = numbers_in(text)
        vals.append((label, text, nums[0] if nums else 0.0))
    tol = 500 if kind == "count_k" else 0.05  # count_k texts are full numbers, e.g. 704,000
    steps = []
    for (_, _, v0), (_, _, v1) in zip(vals, vals[1:]):
        d = v1 - v0
        steps.append("unchanged" if abs(d) < tol else ("rose" if d > 0 else "fell"))
    parts, i = [], 0
    while i < len(steps):
        j = i
        while j + 1 < len(steps) and steps[j + 1] == steps[i]:
            j += 1
        a, b = vals[i], vals[j + 1]
        if steps[i] == "unchanged" and not parts:
            parts.append(f"was {a[1]} in {a[0]} and unchanged at {b[1]} in {b[0]}")
        elif steps[i] == "unchanged":
            parts.append(f"was unchanged at {b[1]} ({b[0]})")
        elif not parts:
            parts.append(f"{steps[i]} from {a[1]} ({a[0]}) to {b[1]} ({b[0]})")
        else:
            parts.append(f"{steps[i]} to {b[1]} ({b[0]})")
        i = j + 1
    one_direction = len({x for x in steps if x != "unchanged"}) <= 1
    return ", then ".join(parts), one_direction


def fact_sheet(topic, stats, latest):
    lines = [
        f"Topic: {topic['name']}",
        f"Measure: {topic['measure']}. ONS series {stats['cdid']} ({stats['series_title']}).",
        f"Latest period: {stats['period_label']}",
        f"Latest value: {stats['value_text']}",
    ]
    if topic["kind"] == "growth":
        def plain(v, label):
            if abs(v) < 0.05:
                return f"did not grow in {label} (0.0%)"
            return f"{'grew' if v > 0 else 'shrank'} by {abs(v):.1f}% in {label}"
        lines += [
            f"In plain terms: the economy {plain(stats['value'], stats['period_label'])}, after it "
            f"{plain(stats['prev'], stats['prev_label'])}. The growth rate is "
            + ("the same as" if stats["prev_dir"] == "unchanged" else
               ("higher than" if stats["prev_dir"] == "up" else "lower than"))
            + " the previous month's.",
            f"Previous month ({stats['prev_label']}): {stats['prev_text']}",
            f"Same month a year earlier ({stats['year_label']}): {stats['year_text']}",
            "A positive figure means the economy grew that month; negative means it shrank.",
        ]
    else:
        lines += [
            f"Previous comparable period ({stats['prev_label']}): {stats['prev_text']}. "
            f"Change: {stats['prev_long']}.",
            f"A year earlier ({stats['year_label']}): {stats['year_text']}. "
            f"Change over the year: {stats['year_long']}.",
        ]
    if stats.get("recent"):
        lines.append("Recent comparable periods, oldest first: "
                     + "; ".join(f"{lbl}: {val}" for lbl, val in stats["recent"]) + ".")
        path, one_way = describe_path(topic["kind"], stats["recent"])
        if path:
            lines.append(f"Path over those periods (use this, do not contradict it): the figure {path}."
                         + ("" if one_way else " It did not move in one direction throughout, so do not "
                            "describe it as a consistent or continuing trend."))
    lines += [
        f"Five-year high: {stats['high_text']} ({stats['high_label']}). "
        f"Five-year low: {stats['low_text']} ({stats['low_label']}).",
        f"Released by ONS on {stats['release_date']}. Next release: {stats['next_release']}.",
    ]
    for cid in topic["context"]:
        c = latest.get(cid)
        if c:
            ct = TOPIC_BY_ID[cid]
            lines.append(f"For context, {ct['measure']}: {c['value_text']} in {c['period_label']}.")
    lines.append(f"Angle: {topic['angle']}")
    return "\n".join(lines)


def numbers_in(text):
    out = []
    for tok in NUMBER_RE.findall(text):
        try:
            out.append(float(tok.replace(",", "")))
        except ValueError:
            pass
    return out


def allowed_numbers(sheet):
    allowed = set()
    for n in numbers_in(sheet):
        for v in (n, abs(n)):
            allowed.update({round(v, 2), round(v, 1), float(round(v))})
            if v >= 1000:
                allowed.update({round(v / 1000, 1), float(round(v / 1000))})
            if v >= 100000:
                allowed.update({round(v / 1e6, 1), round(v / 1e6, 2)})
    allowed.update(float(i) for i in range(0, 13))
    allowed.update(float(y) for y in range(1990, 2036))
    allowed.update({16.0, 24.0, 64.0, 100.0, 1000.0})
    return allowed


def check_draft(topic, stats, draft, allowed):
    """Return a list of problems; empty means the draft can be published."""
    problems = []
    headline = (draft.get("headline") or "").strip()
    desc = (draft.get("description") or "").strip()
    paras = [p.strip() for p in (draft.get("paragraphs") or []) if isinstance(p, str) and p.strip()]
    words = sum(len(p.split()) for p in paras)

    if not headline or not desc or not paras:
        return ["missing headline, description or paragraphs"]
    if not 3 <= len(paras) <= 6:
        problems.append(f"needs 4 or 5 paragraphs, got {len(paras)}")
    if not 220 <= words <= 520:
        problems.append(f"needs about 380 words (320 to 450), got {words}")
    if not 90 <= len(desc) <= 180:
        problems.append(f"description should be 120 to 160 characters, got {len(desc)}")
    if BANNED_DESC_START.search(desc):
        problems.append("description must state the figure as a fact, not start with Explore/Discover/Learn")
    if BANNED_HEADLINE_WORDS.search(headline + " " + desc):
        problems.append("headline or description uses a dramatic word that rule 2 forbids")
    if re.search(r"\b(HEADLINE|DESCRIPTION|ARTICLE)\s*:", " ".join([headline, desc] + paras)):
        problems.append("contains a leftover label such as DESCRIPTION:")

    if stats.get("recent"):
        _, one_way = describe_path(topic["kind"], stats["recent"])
        m = TREND_WORDS.search(" ".join([headline, desc] + paras))
        if not one_way and m:
            problems.append(f"says '{m.group(0)}', but the recent periods went up and down; "
                            "describe the path as given in the fact sheet")
    if stats["prev_dir"] != "unchanged":
        # For GDP, "flat" describes the economy (no growth), not the growth rate, so allow it
        m = STEADY_WORDS.search(re.sub(r"\bflat at\b", "", headline + " " + desc, flags=re.I)
                                if topic["kind"] == "growth" else headline + " " + desc)
        if m:
            problems.append(f"headline or description says '{m.group(0)}', but the figure changed "
                            f"({stats['prev_long']} on the previous period)")

    bad = sorted({n for n in numbers_in(" ".join([headline, desc] + paras))
                  if round(n, 2) not in allowed and round(abs(n), 2) not in allowed})
    if bad:
        problems.append("uses numbers that are not in the fact sheet: " + ", ".join(f"{b:g}" for b in bad))

    if not (topic["kind"] == "growth" and abs(stats["value"]) < 0.05):
        targets = {round(stats["value"], 1)}
        if topic["kind"] == "count_k":
            targets |= {round(stats["value"] * 1000), round(stats["value"], 0),
                        round(stats["value"] / 1000, 1), round(stats["value"] / 1000, 2)}
        def has_target(text):
            return any(round(n, 2) in targets or round(n, 1) in targets or round(n) in targets
                       for n in numbers_in(text))
        if not has_target(headline):
            problems.append(f"headline must state the latest figure ({stats['value_text']})")
        if not has_target(desc):
            problems.append(f"description must state the latest figure ({stats['value_text']})")
    return problems


MODEL_IN_USE = [OPENAI_MODEL]


def write_article(client, topic, stats, latest):
    """Return {'headline','description','paragraphs'} or None."""
    sheet = fact_sheet(topic, stats, latest)
    allowed = allowed_numbers(sheet + "\n" + topic["measure"])
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Fact sheet:\n" + sheet + "\n\nReturn the JSON object now."}]

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            if client == "fake":
                draft = fake_draft(topic, stats)
            else:
                resp = client.chat.completions.create(
                    model=MODEL_IN_USE[0], temperature=0.4, max_tokens=1400,
                    response_format={"type": "json_object"}, messages=messages)
                draft = json.loads(resp.choices[0].message.content or "{}")
        except Exception as exc:
            if client != "fake" and MODEL_IN_USE[0] != FALLBACK_MODEL and "model" in str(exc).lower():
                log.warning("Model %s unavailable (%s) — switching to %s", MODEL_IN_USE[0], exc, FALLBACK_MODEL)
                MODEL_IN_USE[0] = FALLBACK_MODEL
                continue
            log.warning("%s: writer failed on attempt %d: %s", topic["id"], attempt, exc)
            time.sleep(RETRY_BACKOFF_SECONDS * attempt)
            continue

        problems = check_draft(topic, stats, draft, allowed)
        if not problems:
            return {"headline": draft["headline"].strip(),
                    "description": draft["description"].strip(),
                    "paragraphs": [p.strip() for p in draft["paragraphs"] if p.strip()]}
        log.warning("%s: draft %d rejected: %s", topic["id"], attempt, "; ".join(problems))
        messages += [{"role": "assistant", "content": json.dumps(draft)},
                     {"role": "user", "content": "That draft breaks the rules: " + "; ".join(problems)
                      + ". Rewrite it, using only numbers from the fact sheet. Return the JSON object."}]
    return None


def fake_draft(topic, s):
    """Deterministic placeholder used for testing without an API key."""
    filler = ("This is placeholder text written by the test mode of the i20 pipeline, so the page "
              "layout can be checked without calling the writing service. ")
    return {
        "headline": f"{topic['measure']} {s['prev_dir']} at {s['value_text']} in {s['period_label']}",
        "description": (f"Test article: {topic['measure'].lower()} was {s['value_text']} in "
                        f"{s['period_label']}. What changed and what it means.")[:158],
        "paragraphs": [
            f"{topic['measure']} was {s['value_text']} in {s['period_label']}. " + filler * 3,
            f"That is {s['prev_long']} on {s['prev_label']}, when it was {s['prev_text']}. " + filler * 3,
            f"A year earlier, in {s['year_label']}, it was {s['year_text']}. " + filler * 3,
            f"Over five years it has ranged from {s['low_text']} to {s['high_text']}. " + filler * 3,
        ],
    }


# --------------------------------------------------------------------------
# Step 4 — Pages
# --------------------------------------------------------------------------

def esc(text):
    return html.escape(str(text), quote=True)


def head(title, description, path, image, og_type="article", ld=None, robots=None):
    ld_html = ""
    for block in ld or []:
        ld_html += ('  <script type="application/ld+json">'
                    + json.dumps(block, ensure_ascii=False).replace("</", "<\\/") + "</script>\n")
    return f"""<!DOCTYPE html>
<html lang="en-GB">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}">
{f'  <meta name="robots" content="{robots}">' + chr(10) if robots else ''}  <link rel="canonical" href="{SITE}{path}">
  <link rel="alternate" hreflang="en-GB" href="{SITE}{path}">
  <link rel="alternate" type="application/rss+xml" title="i20" href="{SITE}/feed.xml">
  <meta property="og:type" content="{og_type}">
  <meta property="og:url" content="{SITE}{path}">
  <meta property="og:title" content="{esc(title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:image" content="{SITE}{image}">
  <meta property="og:locale" content="en_GB">
  <meta name="twitter:card" content="summary_large_image">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,500;9..144,700&family=Newsreader:opsz,wght@6..72,400;6..72,500&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/assets/site.css">
  <script async src="https://www.googletagmanager.com/gtag/js?id={GA_ID}"></script>
  <script>window.dataLayer=window.dataLayer||[];function gtag(){{dataLayer.push(arguments);}}gtag('js',new Date());gtag('config','{GA_ID}');</script>
{ld_html}</head>
"""


FOOTER = """  <footer class="site-footer">
    <div class="footer-inner">
      <span>&copy; {year} i20.co.uk</span><span>&middot;</span>
      <a href="mailto:info@i20.co.uk">info@i20.co.uk</a><span>&middot;</span>
      <span>Data from the <a href="https://www.ons.gov.uk" rel="noopener">Office for National Statistics</a></span><span>&middot;</span>
      <a href="/terms.html">Terms</a><span>&middot;</span>
      <a href="/privacy.html">Privacy</a><span>&middot;</span>
      <a href="/cookies.html">Cookies</a><span>&middot;</span>
      <a href="/sitemap.xml">Sitemap</a><span>&middot;</span>
      <a href="/feed.xml">RSS</a>
    </div>
  </footer>
"""

PUBLISHER = {"@type": "Organization", "name": "i20", "url": SITE,
             "logo": {"@type": "ImageObject", "url": f"{SITE}/google-news-logo.png", "width": 1000, "height": 1000}}


def footer():
    return FOOTER.format(year=datetime.now(timezone.utc).year)


def figures_block(topic, s):
    if topic["kind"] == "growth":
        boxes = [
            (f"Latest · {s['period_label']}", s["value_text"], ""),
            (f"Previous month · {s['prev_label']}", s["prev_text"], ""),
            (f"A year earlier · {s['year_label']}", s["year_text"], ""),
        ]
    else:
        unit = " per 1,000 employees" if topic["kind"] == "per1000" else ""
        boxes = [
            (f"Latest · {s['period_label']}", fmt_short(topic["kind"], s["value"]), unit.strip()),
            (f"vs {s['prev_label']}", s["prev_short"], f"from {s['prev_text']}"),
            (f"vs {s['year_label']}", s["year_short"], f"from {s['year_text']}"),
        ]
    cells = "".join(
        f'<div class="figure"><div class="figure-label">{esc(a)}</div>'
        f'<div class="figure-value">{esc(b)}</div><div class="figure-note">{esc(c)}</div></div>'
        for a, b, c in boxes)
    return f'<div class="figures">{cells}</div>'


def source_box(s, ai_note=True):
    note = (" This analysis was drafted with AI from these figures, and every number in it is checked "
            "automatically against the ONS data before publication.") if ai_note else ""
    return (f'<div class="source-box"><strong>About this data.</strong> {esc(s["series_title"])} '
            f'(series {esc(s["cdid"])}), Office for National Statistics, released {esc(s["release_date"])}. '
            f'Next release: {esc(s["next_release"])}. '
            f'<a href="{esc(s["ons_url"])}" rel="noopener">View the series on the ONS website</a>.{note}</div>')


def related_list(heading, items):
    if not items:
        return ""
    lis = "".join(f'<li><a href="/insights/{esc(a["slug"])}.html">{esc(a["headline"])}'
                  f'<span class="when">{esc(human_date(a["published"]))} · data for {esc(a["period_label"])}</span></a></li>'
                  for a in items)
    return f'<section class="related"><h2>{esc(heading)}</h2><ul>{lis}</ul></section>'


def render_article(a, archive):
    topic = TOPIC_BY_ID[a["topic"]]
    s = a["stats"]
    path = f"/insights/{a['slug']}.html"
    image = f"/charts/{a['slug']}.png"
    title = f"{a['headline']} | i20"
    others = [x for x in archive["articles"] if x["topic"] == a["topic"] and x["slug"] != a["slug"]]
    others.sort(key=lambda x: x["published"], reverse=True)
    ld = [{
        "@context": "https://schema.org", "@type": "NewsArticle",
        "headline": a["headline"][:110], "description": a["description"],
        "datePublished": a["published"], "dateModified": a["published"],
        "author": {"@type": "Organization", "name": "i20", "url": SITE},
        "publisher": PUBLISHER, "mainEntityOfPage": SITE + path,
        "image": SITE + image, "inLanguage": "en-GB", "isAccessibleForFree": True,
        "isBasedOn": s["ons_url"],
    }, {
        "@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "i20", "item": SITE + "/"},
            {"@type": "ListItem", "position": 2, "name": topic["name"], "item": f"{SITE}/insights/{topic['hub']}.html"},
            {"@type": "ListItem", "position": 3, "name": a["headline"]}]},
    ]
    body = "".join(f"<p>{esc(p)}</p>" for p in a["paragraphs"])
    share_url = urllib.parse.quote(SITE + path, safe="")
    share_text = urllib.parse.quote(a["headline"], safe="")
    return head(title, a["description"], path, image, ld=ld) + f"""<body>
  <div class="page-wrap" data-sector="{topic['sector']}">
    <nav class="crumbs"><a href="/">i20</a> &rsaquo; <a href="/insights/{topic['hub']}.html">{esc(topic['name'])}</a></nav>
    <article class="article-card">
      <div class="article-stripe"></div>
      <header class="article-header">
        <div class="article-sector">{SECTORS[topic['sector']]} · {esc(topic['name'])}</div>
        <h1 class="article-title">{esc(a['headline'])}</h1>
        <p class="article-date">Published <time datetime="{a['published']}">{human_date(a['published'])}</time> · ONS data for {esc(a['period_label'])}</p>
      </header>
      {figures_block(topic, s)}
      <div class="article-chart"><img src="{image}" alt="Chart of {esc(topic['measure'].lower())} over the past five years" width="910" height="364" loading="lazy"></div>
      <div class="article-body has-drop">{body}</div>
      {source_box(s)}
      <div class="share-bar"><span class="share-label">Share</span>
        <a class="share-btn share-btn--x" href="https://twitter.com/intent/tweet?text={share_text}&amp;url={share_url}" rel="noopener" target="_blank">&#x1D54F;</a>
        <a class="share-btn share-btn--li" href="https://www.linkedin.com/sharing/share-offsite/?url={share_url}" rel="noopener" target="_blank">LinkedIn</a>
      </div>
    </article>
    {related_list("Earlier analysis on this topic", others[:5])}
    <p class="crumbs" style="margin-top:1.5rem"><a href="/insights/{topic['hub']}.html">All analysis on {esc(topic['name'])} &rarr;</a></p>
  </div>
{footer()}</body>
</html>
"""


def render_hub(topic, s, archive):
    path = f"/insights/{topic['hub']}.html"
    image = f"/charts/topic-{topic['id']}.png"
    items = sorted([a for a in archive["articles"] if a["topic"] == topic["id"]],
                   key=lambda x: x["published"], reverse=True)
    desc = (f"{topic['measure']} in the UK: the latest ONS figure, how it has changed, a five-year "
            f"chart and every i20 analysis of it.")
    ld = [{"@context": "https://schema.org", "@type": "CollectionPage", "name": topic["name"],
           "description": desc, "url": SITE + path, "publisher": PUBLISHER, "inLanguage": "en-GB"}]
    latest_line = ""
    if items:
        latest_line = (f'<p class="latest-link"><a href="/insights/{items[0]["slug"]}.html">'
                       f'Read the latest analysis: {esc(items[0]["headline"])} &rarr;</a></p>')
    return head(f"{topic['name']}: {topic['measure']} | i20", desc, path, image, og_type="website", ld=ld) + f"""<body>
  <div class="page-wrap" data-sector="{topic['sector']}">
    <nav class="crumbs"><a href="/">i20</a> &rsaquo; {SECTORS[topic['sector']]}</nav>
    <article class="article-card">
      <div class="article-stripe"></div>
      <header class="article-header">
        <div class="article-sector">{SECTORS[topic['sector']]} · {esc(topic['measure'])}</div>
        <h1 class="article-title">{esc(topic['name'])}</h1>
        <p class="article-date">Latest ONS data: {esc(s['period_label'])} · released {esc(s['release_date'])} · next release {esc(s['next_release'])}</p>
      </header>
      {figures_block(topic, s)}
      <div class="article-chart"><img src="{image}" alt="Chart of {esc(topic['measure'].lower())} over the past five years" width="910" height="364" loading="lazy"></div>
      <div class="article-body"><p>{esc(topic['intro'])}</p>{latest_line}</div>
      {source_box(s, ai_note=False)}
    </article>
    {related_list("All analysis on this topic", items)}
  </div>
{footer()}</body>
</html>
"""


def render_home(archive):
    latest = archive["latest"]
    # Newest day first; within a day, in topic order (AI and jobs lead)
    arts = sorted(archive["articles"], key=lambda x: (x["published"][:10], -TOPIC_ORDER[x["topic"]]), reverse=True)
    updated = human_date(max(a["published"] for a in arts)) if arts else ""

    upcoming = []
    for s in latest.values():
        try:
            d = datetime.strptime(s.get("next_release", ""), "%d %B %Y")
            if d.date() >= datetime.now(timezone.utc).date():
                upcoming.append(d)
        except ValueError:
            pass
    next_line = f"<span>Next ONS release <strong>{human_date(min(upcoming).strftime('%Y-%m-%d'))}</strong></span>" if upcoming else ""

    rows = "".join(
        f'<a class="latest-item" data-sector="{TOPIC_BY_ID[a["topic"]]["sector"]}" href="/insights/{esc(a["slug"])}.html">'
        f'<span class="bar"></span><span class="txt"><span class="meta">{esc(TOPIC_BY_ID[a["topic"]]["name"])}</span>'
        f'<span class="ttl" style="display:block">{esc(a["headline"])}</span></span>'
        f'<span class="date">{esc(human_date(a["published"]))}</span></a>'
        for a in arts[:8])

    cards = ""
    for t in TOPICS:
        s = latest.get(t["id"])
        if not s:
            continue
        if t["kind"] == "growth":
            change = f"Previous month: {s['prev_text']}"
        else:
            change = f"{s['prev_short']} on {s['prev_label']}"
        cards += (
            f'<a class="card" data-sector="{t["sector"]}" href="/insights/{t["hub"]}.html">'
            f'<div class="card-stripe"></div><div class="card-inner">'
            f'<div class="card-sector">{SECTORS[t["sector"]]}</div>'
            f'<h3 class="card-title">{esc(t["name"])}</h3>'
            f'<div class="card-figure">{esc(fmt_short(t["kind"], s["value"]))}</div>'
            f'<div class="card-measure">{esc(t["measure"])} · {esc(s["period_label"])}</div>'
            f'<div class="card-change">{esc(change)}</div>'
            f'<span class="card-cta">See the data and analysis &rarr;</span></div></a>')

    legend = "".join(f'<span class="sector-pill" data-sector="{k}"><span class="dot"></span>{v}</span>'
                     for k, v in SECTORS.items())
    desc = ("Plain-English analysis of UK jobs, pay, prices and health from official ONS statistics, "
            "published the morning each new figure is released.")
    ld = [{"@context": "https://schema.org", "@type": "WebSite", "name": "i20", "url": SITE,
           "description": desc, "publisher": PUBLISHER, "inLanguage": "en-GB"}]
    return head("i20 — UK jobs, pay and prices, explained from official data", desc, "/",
                "/og-image.png", og_type="website", ld=ld) + f"""<body>
  <header class="masthead">
    <div class="masthead-top">
      <h1 class="brand"><img src="/assets/i20-wordmark.png" alt="i20" width="658" height="345"></h1>
      <div class="strapline-wrap"><p class="strapline">Britain&rsquo;s jobs, pay and prices, explained the morning the figures land.</p></div>
    </div>
    <div class="masthead-meta">
      <span>Updated <strong>{updated}</strong></span>
      {next_line}
    </div>
    <div class="sector-legend">{legend}</div>
  </header>
  <main>
    <section class="section" aria-labelledby="latest-h">
      <h2 class="section-label" id="latest-h">Latest analysis</h2>
      <div class="latest">{rows}</div>
    </section>
    <section aria-labelledby="topics-h">
      <h2 class="section-label section" id="topics-h" style="padding-bottom:1rem">What we track</h2>
      <div class="dashboard">{cards}</div>
    </section>
  </main>
  <section class="about-section" id="about">
    <div class="about-inner">
      <h2 class="about-heading">About i20</h2>
      <p class="about-text">i20 turns official statistics from the Office for National Statistics into plain-English analysis. We track {len(TOPICS)} measures of how the UK is doing, from youth unemployment and tech hiring to pay, prices, rents and health.</p>
      <p class="about-text">When ONS publishes a new figure, i20 publishes a new article the same morning, with the numbers, a five-year chart and what they mean. Articles are drafted with AI from the official figures, and every number quoted is checked automatically against the ONS data before anything is published.</p>
    </div>
  </section>
{footer()}</body>
</html>
"""


def render_retired(target):
    url = SITE + target
    return f"""<!DOCTYPE html>
<html lang="en-GB">
<head>
  <meta charset="UTF-8">
  <title>This briefing has moved | i20</title>
  <meta name="robots" content="noindex, follow">
  <link rel="canonical" href="{url}">
  <meta http-equiv="refresh" content="0; url={target}">
</head>
<body>
  <p>This briefing is no longer published. <a href="{target}">Continue to i20</a>.</p>
</body>
</html>
"""


def write_text(path, content):
    """Atomic write; skips the write when nothing changed (keeps git diffs clean)."""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return True


def render_sitemap(archive):
    def url(loc, lastmod=None):
        lm = f"<lastmod>{lastmod[:10]}</lastmod>" if lastmod else ""
        return f"  <url><loc>{SITE}{loc}</loc>{lm}</url>"
    arts = archive["articles"]
    newest = max((a["published"] for a in arts), default=None)
    out = [url("/", newest)]
    for t in TOPICS:
        if t["id"] in archive["latest"]:
            mine = [a["published"] for a in arts if a["topic"] == t["id"]]
            out.append(url(f"/insights/{t['hub']}.html", max(mine) if mine else None))
    for a in sorted(arts, key=lambda x: x["published"], reverse=True):
        out.append(url(f"/insights/{a['slug']}.html", a["published"]))
    for page in ("terms", "privacy", "cookies"):
        out.append(url(f"/{page}.html"))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<?xml-stylesheet type="text/xsl" href="/sitemap.xsl"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(out) + "\n</urlset>\n")


def render_feed(archive):
    arts = sorted(archive["articles"], key=lambda x: x["published"], reverse=True)[:30]

    def rfc822(iso):
        return email.utils.format_datetime(datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc))

    items = "".join(
        "    <item>\n"
        f"      <title>{esc(a['headline'])}</title>\n"
        f"      <link>{SITE}/insights/{a['slug']}.html</link>\n"
        f'      <guid isPermaLink="true">{SITE}/insights/{a["slug"]}.html</guid>\n'
        f"      <description>{esc(a['description'])}</description>\n"
        f"      <pubDate>{rfc822(a['published'])}</pubDate>\n"
        f"      <category>{esc(TOPIC_BY_ID[a['topic']]['name'])}</category>\n"
        "    </item>\n" for a in arts)
    built = rfc822(arts[0]["published"]) if arts else email.utils.format_datetime(datetime.now(timezone.utc))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n  <channel>\n'
            "    <title>i20 — UK jobs, pay and prices, explained from official data</title>\n"
            f"    <link>{SITE}/</link>\n"
            "    <description>Plain-English analysis of new Office for National Statistics releases, published the morning each figure lands.</description>\n"
            "    <language>en-gb</language>\n"
            f"    <lastBuildDate>{built}</lastBuildDate>\n"
            f'    <atom:link href="{SITE}/feed.xml" rel="self" type="application/rss+xml"/>\n'
            f"    <image><url>{SITE}/google-news-logo.png</url><title>i20</title><link>{SITE}/</link></image>\n"
            + items + "  </channel>\n</rss>\n")


def rebuild_site(archive):
    """Regenerate every derived page from the archive. Returns number of files changed."""
    changed = 0
    for a in archive["articles"]:
        changed += write_text(os.path.join(INSIGHTS_DIR, f"{a['slug']}.html"), render_article(a, archive))
    for t in TOPICS:
        s = archive["latest"].get(t["id"])
        if s:
            changed += write_text(os.path.join(INSIGHTS_DIR, f"{t['hub']}.html"), render_hub(t, s, archive))
    hubs = {t["hub"] for t in TOPICS}
    for slug, target in RETIRED.items():
        if slug not in hubs:
            changed += write_text(os.path.join(INSIGHTS_DIR, f"{slug}.html"), render_retired(target))
    changed += write_text(os.path.join(ROOT, "index.html"), render_home(archive))
    changed += write_text(os.path.join(ROOT, "sitemap.xml"), render_sitemap(archive))
    changed += write_text(os.path.join(ROOT, "feed.xml"), render_feed(archive))
    return changed


# --------------------------------------------------------------------------
# Archive
# --------------------------------------------------------------------------

def load_archive():
    if os.path.exists(ARCHIVE_FILE):
        with open(ARCHIVE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"version": 3, "articles": [], "latest": {}}


def save_archive(archive):
    write_text(ARCHIVE_FILE, json.dumps(archive, ensure_ascii=False, indent=1) + "\n")


def last_published_period(archive, topic_id):
    periods = [a["period"] for a in archive["articles"] if a["topic"] == topic_id]
    return max(periods) if periods else None


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def build_client():
    if os.environ.get("I20_FAKE_WRITER") == "1":
        log.warning("I20_FAKE_WRITER=1 — writing placeholder text, not real articles")
        return "fake"
    from openai import OpenAI
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        log.critical("OPENAI_API_KEY not set.")
        sys.exit(1)
    return OpenAI(api_key=key, timeout=OPENAI_TIMEOUT_SECONDS)


def main(argv):
    archive = load_archive()

    if "--rebuild" in argv:
        n = rebuild_site(archive)
        log.info("Rebuild complete: %d files changed", n)
        return 0

    fetched = {}
    for i, t in enumerate(TOPICS):
        if i:
            time.sleep(1.5)  # ONS rate-limits bursts of requests
        s = fetch_topic(t)
        if s:
            fetched[t["id"]] = s
            log.info("%-22s %s = %s", t["id"], s["period_label"], s["value_text"])
        else:
            log.error("%s: could not fetch, skipping", t["id"])
    if not fetched:
        log.critical("No data fetched — leaving the site untouched.")
        return 1

    new_topics = [t for t in TOPICS if t["id"] in fetched
                  and (last_published_period(archive, t["id"]) or -1) < fetched[t["id"]]["period"]]
    if not new_topics:
        log.info("No new ONS releases since the last article for any topic. Nothing to publish.")
        return 0

    archive["latest"].update(fetched)
    client = build_client()
    published = 0
    for t in new_topics:
        s = fetched[t["id"]]
        slug = f"{t['slug']}-{slugify(s['period_label'])}"
        if any(a["slug"] == slug for a in archive["articles"]):
            continue
        draft = write_article(client, t, s, archive["latest"])
        if not draft:
            log.error("%s: no draft passed the checks — will try again on the next run", t["id"])
            continue
        stats = {k: v for k, v in s.items() if k != "history"}
        archive["articles"].append({
            "slug": slug, "topic": t["id"], "period": s["period"], "period_label": s["period_label"],
            "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stats": stats, **draft,
        })
        draw_chart(t, s, os.path.join(CHARTS_DIR, f"{slug}.png"))
        published += 1
        log.info("Published %s — %s", slug, draft["headline"])

    for t in TOPICS:
        if t["id"] in fetched:
            draw_chart(t, fetched[t["id"]], os.path.join(CHARTS_DIR, f"topic-{t['id']}.png"))

    save_archive(archive)
    n = rebuild_site(archive)
    log.info("=== Done: %d new article(s), %d files changed ===", published, n)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
