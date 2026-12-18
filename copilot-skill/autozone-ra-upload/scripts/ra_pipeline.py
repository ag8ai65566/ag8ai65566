#!/usr/bin/env python3
"""AutoZone MX weekly report (Logistics Plus) -> RA / KSMART batch-upload files.

One command does the whole weekly job:
  * picks the right sheet (LP sometimes leaves a stale sheet first)
  * finds every date that LP's Excel turned around (day <-> month), cell by cell
  * writes the four upload files X2 / VA / RD / LF in RA's six-column format
  * applies every correction learned from RA so far (corrections.json)
  * validates the output and compares it with last week's batch
  * writes a report with concrete cell examples for the e-mail to LP

Usage
  python ra_pipeline.py run <LP_REPORT.xlsx> --tag 24DEC --runs <RUNS_DIR>
      Output goes to <RUNS_DIR>/24DEC/. Last week's run in <RUNS_DIR> is used
      automatically as the baseline (verified dates) and for the comparison.

  Options: --baseline FILE   previous *_corrected_source.xlsx (overrides --runs)
           --prev-out DIR    folder with last week's 4 upload files (overrides --runs)
           --out DIR         output folder (default <RUNS_DIR>/<TAG> or ./out_<TAG>)
           --sheet NAME      force a sheet (default: the one with the most rows)
           --today YYYY-MM-DD  date the report is checked against (default: today)
           --corrections FILE  default: corrections.json next to this script

Needs Python 3.8+ and openpyxl (pip install openpyxl). Nothing else.
"""
import argparse
import csv
import datetime as dt
import json
import math
import re
import sys
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path

try:
    import openpyxl
    from openpyxl.styles import PatternFill
    from openpyxl.utils import get_column_letter
except ImportError:  # pragma: no cover
    sys.exit("This script needs openpyxl:  pip install openpyxl")

try:  # Windows consoles: never crash on a character the code page lacks
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------
MILESTONES = [("X2", "eta", "Port ETA"), ("VA", "ata", "Port ATA"),
              ("RD", "empty", "Empty Return"), ("LF", "lfd", "Last Free Day")]
DATE_FIELDS = ["etd", "eta", "ata", "discharge", "empty", "lfd"]
FIELDS = OrderedDict([
    ("carrier", ["CARRIER"]),
    ("etd", ["ETD POL", "ETD"]),
    ("mbl", ["MBL", "MBL#", "MBL NO", "MBL NUMBER"]),
    ("container", ["CONTAINER", "CONTAINER NO", "CONTAINER #", "CNTR", "CNTR #"]),
    ("vessel", ["VESSEL"]),
    ("eta", ["ETA POD", "ETA"]),
    ("ata", ["ATA POD", "ATA"]),
    ("discharge", ["DISCHARGE DATE POD", "DISCHARGE DATE", "DISCHARGE"]),
    ("empty", ["EMPTY RETURN DATE", "EMPTY RETURN"]),
    ("emptyTime", ["EMPTY RETURN TIME"]),
    ("freeDays", ["FREE DEMURRAGE DAYS", "FREE DAYS"]),
    ("lfd", ["LAST FREE DAY OF DETENTION", "LAST FREE DAY", "LFD", "LAST FREE DATE"]),
])
LABEL = {"etd": "ETD POL", "eta": "ETA POD", "ata": "ATA POD", "discharge": "DISCHARGE DATE POD",
         "empty": "EMPTY RETURN DATE", "lfd": "LAST FREE DAY"}
EMPTY_WORDS = {"", "N/A", "NA", "-", "--", "TBA", "TBD", "PENDING", "NONE", "NULL"}
EXCEL_EPOCH = dt.date(1899, 12, 30)
BIG = 10 ** 4
YELLOW = PatternFill("solid", fgColor="FFF2CC")
ORANGE = PatternFill("solid", fgColor="F8CBAD")


def norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", str("" if s is None else s).upper())).strip()


def mk(y, m, d):
    try:
        return dt.date(y, m, d)
    except (ValueError, TypeError):
        return None


def swap(d):
    return mk(d.year, d.day, d.month) if d and d.day <= 12 else None


def us(d):      # how the date is written in the upload file (no zero padding)
    return "%d/%d/%d" % (d.month, d.day, d.year)


def mmdd(d):    # how the date is written in the corrected source (LP's text style)
    return "%02d/%02d/%04d" % (d.month, d.day, d.year)


# --------------------------------------------------------------------------
# containers / MBL
# --------------------------------------------------------------------------
ISO_VALUES = "0123456789A?BCDEFGHIJK?LMNOPQRSTU?VWXYZ"


def iso6346_ok(c):
    if not re.fullmatch(r"[A-Z]{4}\d{7}", c or ""):
        return False
    total = sum(ISO_VALUES.index(ch) * (2 ** i) for i, ch in enumerate(c[:10]))
    return (total % 11) % 10 == int(c[10])


def needs_prefix(carrier, mbl, scacs, no_prefix):
    """RA stores some MBLs with the carrier SCAC in front (NGB600492000 ->
    PABVNGB600492000). Only an MBL that starts with no SCAC seen in the
    CARRIER column gets one, and never a family RA has rejected (no_prefix)."""
    if not carrier or not mbl or not re.fullmatch(r"[A-Z]{4}", carrier):
        return False
    if mbl.startswith(carrier):
        return False
    for rule in no_prefix:
        if rule["carrier"] == carrier and mbl.startswith(rule["mbl_prefix"]):
            return False
    return not any(mbl.startswith(s) for s in scacs)


# --------------------------------------------------------------------------
# cell reading
# --------------------------------------------------------------------------
TEXT_DATE = re.compile(r"^\s*'?\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")
ISO_DATE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T].*)?$")
TEXT_TIME = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AP]M)?\s*$", re.I)


def read_date(v):
    """-> dict(kind=..., a=reading1, b=reading2)
       kind D : stored as a real Excel date. a = as stored, b = day/month swapped
       kind T : text a/b/yyyy.  a = month/day reading, b = day/month reading
       kind E : empty;  kind X : something that is not a date"""
    if v is None:
        return {"kind": "E"}
    if isinstance(v, dt.datetime):
        d = v.date()
        return {"kind": "D", "a": d, "b": swap(d)}
    if isinstance(v, dt.date):
        return {"kind": "D", "a": v, "b": swap(v)}
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 20000 < v < 80000:
            d = EXCEL_EPOCH + dt.timedelta(days=int(v))
            return {"kind": "D", "a": d, "b": swap(d)}
        return {"kind": "X", "raw": v}
    s = str(v).strip()
    if s.upper() in EMPTY_WORDS:
        return {"kind": "E"}
    m = TEXT_DATE.match(s)
    if m:
        p1, p2, y = map(int, m.groups())
        a, b = mk(y, p1, p2), mk(y, p2, p1)
        if a is None and b is None:
            return {"kind": "X", "raw": s}
        return {"kind": "T", "a": a, "b": b, "raw": s}
    m = ISO_DATE.match(s)
    if m:
        d = mk(*map(int, m.groups()))
        if d:
            return {"kind": "T", "a": d, "b": None, "raw": s}
    return {"kind": "X", "raw": s}


def read_seconds(v):
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        return v.hour * 3600 + v.minute * 60 + v.second
    if isinstance(v, dt.time):
        return v.hour * 3600 + v.minute * 60 + v.second
    if isinstance(v, dt.timedelta):
        return int(v.total_seconds()) % 86400
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 0 <= v < 1:                      # Excel time = fraction of a day
            return min(int(round(v * 86400)), 86399)
        return hhmm_number(v)               # LP sometimes types 16.26 for 16:26
    s = str(v).strip()
    if re.fullmatch(r"\d{1,2}\.\d{1,2}", s):
        return hhmm_number(float(s))
    m = TEXT_TIME.match(s)
    if m:
        h, mi, se, ap = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), (m.group(4) or "").upper()
        if ap == "PM" and h < 12:
            h += 12
        if ap == "AM" and h == 12:
            h = 0
        if h <= 23 and mi <= 59 and se <= 59:
            return h * 3600 + mi * 60 + se
    return None


def hhmm_number(v):
    h = int(math.floor(v))
    mi = int(round((v - h) * 100))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h * 3600 + mi * 60
    return None


def fmt_time(sec):
    if sec is None:
        return "0:00:00"
    return "%d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)


def read_int(v):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# sheet loading
# --------------------------------------------------------------------------
def detect_columns(header):
    heads = [norm(h) for h in header]
    found = {}
    for field, cands in FIELDS.items():
        cands = [norm(c) for c in cands]
        idx = next((i for i, h in enumerate(heads) if h in cands), None)
        if idx is None:
            for i, h in enumerate(heads):
                if not h:
                    continue
                if any((c.startswith(h) and len(h) >= 6) or (h.startswith(c) and len(c) >= 6) for c in cands):
                    idx = i
                    break
        if idx is not None:
            found[field] = idx
    return found


def load_sheet(ws):
    """Find the header row and return (header_row_number, columns, rows)."""
    hdr_row, cols = None, None
    for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=25, values_only=True), start=1):
        c = detect_columns(list(row))
        if "container" in c and "mbl" in c:
            hdr_row, cols = r_idx, c
            break
    if hdr_row is None:
        return None
    rows = []
    for cells in ws.iter_rows(min_row=hdr_row + 1):
        vals = [c.value for c in cells]
        cont = vals[cols["container"]] if cols["container"] < len(vals) else None
        mbl = vals[cols["mbl"]] if cols["mbl"] < len(vals) else None
        if (cont is None or str(cont).strip() == "") and (mbl is None or str(mbl).strip() == ""):
            continue
        g = lambda f: vals[cols[f]] if f in cols and cols[f] < len(vals) else None
        rows.append({
            "row": cells[0].row,
            "container_raw": "" if cont is None else str(cont).strip(),
            "mbl_raw": "" if mbl is None else str(mbl).strip().upper(),
            "carrier": "" if g("carrier") is None else str(g("carrier")).strip().upper(),
            "vessel": "" if g("vessel") is None else str(g("vessel")).strip(),
            "free": read_int(g("freeDays")),
            "time": read_seconds(g("emptyTime")),
            "time_raw": g("emptyTime"),
            "cells": {f: read_date(g(f)) for f in DATE_FIELDS if f in cols},
        })
    return hdr_row, cols, rows


def sheet_summary(rows):
    latest = {}
    for f in ("ata", "discharge", "empty", "lfd"):
        ds = []
        for r in rows:
            c = r["cells"].get(f, {})
            if c.get("kind") == "T" and c.get("a"):
                ds.append(c["a"])
            elif c.get("kind") == "D":
                ds.append(c["a"])
        latest[f] = max(ds) if ds else None
    return latest


# --------------------------------------------------------------------------
# date resolution
# --------------------------------------------------------------------------
def transit_score(dep, arr):
    t = (arr - dep).days
    return BIG if t < 0 else abs(t - 35)        # most lanes take 20-50 days


def plaus(field, x, vals, free, today):
    """One score per available reference date (lower = more plausible).
    Every reference is judged separately so that one wrong neighbour cannot
    drag a correct cell along with it."""
    if x is None:
        return [BIG]
    s = []
    if field in ("ata", "discharge", "empty"):
        s.append(BIG if x > today + dt.timedelta(days=1) else 0)   # actuals cannot be in the future
    v = vals.get
    if field == "etd":
        for ref in (v("eta"), v("ata")):
            if ref:
                s.append(transit_score(x, ref))
    elif field == "eta":
        for ref in (v("ata"), v("discharge")):
            if ref:
                s.append(abs((x - ref).days))
        if v("etd"):
            s.append(transit_score(v("etd"), x))
    elif field == "ata":
        for ref in (v("eta"), v("discharge")):
            if ref:
                s.append(abs((x - ref).days))
    elif field == "discharge":
        for ref in (v("ata"), v("eta")):
            if ref:
                s.append(abs((x - ref).days))
    elif field == "empty":
        ref = v("discharge") or v("ata")
        if ref:
            t = (x - ref).days
            s.append(BIG if t < 0 else abs(t - 15))
    elif field == "lfd":
        ref = v("discharge") or v("ata")
        if ref:
            s.append(abs((x - (ref + dt.timedelta(days=(free - 1) if free else 20))).days))
    return s


def decide(kind, a, b, la, lb, default):
    """Pick a or b from the per-reference scores. Returns (choice, how)."""
    if not la or len(la) != len(lb):
        return default, "default"
    if kind == "D":                      # stored as a date: the defect makes either reading possible
        sa, sb = sum(la), sum(lb)
        if abs(sa - sb) >= 5:
            return (a if sa < sb else b), "neighbours"
        return default, "default"
    # text cell: right unless every reference agrees it is day/month
    favours_a = any(x + 2 < y for x, y in zip(la, lb))
    strongly_b = any(y + 10 <= x for x, y in zip(la, lb))
    if not favours_a and sum(la) - sum(lb) >= 10:
        return b, "neighbours"
    if favours_a and strongly_b:
        return a, "conflict"            # neighbours disagree: keep as written, ask a person
    return a, "default"


def load_baseline(path):
    """Previous week's *_corrected_source.xlsx -> {(container, mbl): {field: date}}"""
    wb = openpyxl.load_workbook(path, data_only=True)
    best = None
    for ws in wb.worksheets:
        got = load_sheet(ws)
        if got and (best is None or len(got[2]) > len(best[2])):
            best = got
    by_key, by_cont = {}, defaultdict(list)
    if not best:
        return by_key, by_cont
    for r in best[2]:
        vals = {}
        for f, c in r["cells"].items():
            if c["kind"] == "T":
                vals[f] = c["a"] or c["b"]
            elif c["kind"] == "D":
                vals[f] = c["a"]
        by_key[(r["container_raw"], r["mbl_raw"])] = vals
        by_cont[r["container_raw"]].append(vals)
    return by_key, by_cont


def resolve_dates(rows, base_key, base_cont, today):
    """Decide every date cell. Returns per-column stats and a log of decisions."""
    stats = defaultdict(Counter)
    decided_swaps = defaultdict(Counter)
    pending = []
    for r in rows:
        r["val"], r["why"] = {}, {}
        bv = base_key.get((r["container_raw"], r["mbl_raw"]))
        if bv is None and len(base_cont.get(r["container_raw"], [])) == 1:
            bv = base_cont[r["container_raw"]][0]
        r["base"] = bv or {}
        for f, c in r["cells"].items():
            k = c["kind"]
            if k == "E":
                continue
            if k == "X":
                stats[f]["not a date"] += 1
                r["why"][f] = "not-a-date"
                continue
            a, b = c["a"], c["b"]
            if k == "D":
                stats[f]["date cells"] += 1
                if a.day > 12:
                    stats[f]["date cells, day>12"] += 1
            else:
                stats[f]["text cells"] += 1
                if a is None:
                    stats[f]["text written dd/mm"] += 1
            if a is None:                       # text with first part > 12: plainly dd/mm
                r["val"][f], r["why"][f] = b, "text-ddmm"
                continue
            if b is None or a == b:
                r["val"][f], r["why"][f] = a, "same"
                continue
            base = r["base"].get(f)
            if base == a:
                r["val"][f], r["why"][f] = a, "baseline"
                if k == "D":
                    decided_swaps[f]["keep"] += 1
            elif base == b:
                r["val"][f], r["why"][f] = b, ("baseline-swap" if k == "D" else "baseline-text-ddmm")
                if k == "D":
                    decided_swaps[f]["swap"] += 1
            else:
                pending.append((r, f, k))

    # column default for date-typed cells that have no verified value
    mode = {}
    for f in DATE_FIELDS:
        n = decided_swaps[f]["swap"] + decided_swaps[f]["keep"]
        if n >= 10:
            share = decided_swaps[f]["swap"] / n
            mode[f] = "swap" if share >= 0.9 else ("keep" if share <= 0.1 else "mixed")
            mode[f + "_src"] = "baseline %d/%d swapped" % (decided_swaps[f]["swap"], n)
        else:
            dc, gt = stats[f]["date cells"], stats[f]["date cells, day>12"]
            if dc == 0:
                mode[f], mode[f + "_src"] = "text", "all dates are text"
                continue
            if dc >= 20:
                sh = gt / dc
                mode[f] = "swap" if sh < 0.15 else ("keep" if sh >= 0.40 else "mixed")
            else:
                mode[f] = "mixed"
            mode[f + "_src"] = "signature: %d date cells, %d with day>12" % (dc, gt)

    # pass 1: defaults; pass 2-3: let the neighbouring dates overrule
    for r, f, k in pending:
        c = r["cells"][f]
        r["val"][f] = c["b"] if (k == "D" and mode[f] == "swap") else c["a"]
    log = []
    for _ in range(3):
        for r, f, k in pending:
            c = r["cells"][f]
            a, b = c["a"], c["b"]
            others = {g: v for g, v in r["val"].items() if g != f}
            la, lb = plaus(f, a, others, r["free"], today), plaus(f, b, others, r["free"], today)
            default = b if (k == "D" and mode[f] == "swap") else a
            choice, how = decide(k, a, b, la, lb, default)
            r["val"][f] = choice
            r["why"][f] = ("judged-swap" if choice == b else "judged-keep") + ("" if k == "D" else "-text")
            r.setdefault("judge", {})[f] = (how, sum(la), sum(lb))
    # a column whose signature said "swap" but where many cells only fit unswapped
    # is really mixed (e.g. LFD: only the December dates were swapped)
    against, tot = Counter(), Counter()
    for r, f, k in pending:
        if k != "D" or mode[f] not in ("swap", "keep"):
            continue
        tot[f] += 1
        exp = r["cells"][f]["b"] if mode[f] == "swap" else r["cells"][f]["a"]
        if r["val"][f] != exp:
            against[f] += 1
    for f in against:
        if against[f] > max(5, 0.05 * tot[f]):
            mode[f + "_src"] += "; but %d of %d unverified cells only fit the other reading -> treated as mixed" % (against[f], tot[f])
            mode[f] = "mixed"
    for r, f, k in pending:
        c = r["cells"][f]
        how, sa, sb = r["judge"][f]
        flag = ""
        if how == "conflict":
            flag = "UNCERTAIN - neighbouring dates disagree"
        elif how == "default" and mode[f] == "mixed":
            flag = "UNCERTAIN"
        elif how == "neighbours" and k == "D" and mode[f] in ("swap", "keep"):
            exp = c["b"] if mode[f] == "swap" else c["a"]
            if r["val"][f] != exp:
                flag = "against column pattern"
        if k == "T" and r["val"][f] == c["a"] and not flag:
            continue            # a text date that simply stays as written: nothing to report
        log.append({"row": r["row"], "container": r["container_raw"], "field": f, "kind": k,
                    "stored": c.get("raw") or us(c["a"]), "a": c["a"], "b": c["b"],
                    "chosen": r["val"][f], "how": how, "score_a": sa, "score_b": sb,
                    "baseline": r["base"].get(f), "flag": flag})
    return stats, mode, log


# --------------------------------------------------------------------------
# main job
# --------------------------------------------------------------------------
def pick_sheet(wb, forced):
    found = []
    for ws in wb.worksheets:
        got = load_sheet(ws)
        if got:
            found.append((ws, got))
    if not found:
        sys.exit("No sheet has CONTAINER and MBL columns.")
    if forced:
        for ws, got in found:
            if ws.title == forced:
                return ws, got, found
        sys.exit("Sheet %r not found or has no CONTAINER/MBL header." % forced)
    ws, got = max(found, key=lambda x: (len(x[1][2]), x[0].title.upper() == "OK"))
    return ws, got, found


def latest_run(runs_dir, exclude):
    best = None
    for p in Path(runs_dir).glob("*/*_corrected_source.xlsx"):
        if exclude and p.parent.resolve() == Path(exclude).resolve():
            continue
        if best is None or p.stat().st_mtime > best.stat().st_mtime:
            best = p
    return best


def read_upload(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.worksheets[0]
    return [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]


def write_upload(path, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for r in rows:
        ws.append([str(v) for v in r])
    for col, w in zip("ABCDEF", (15, 20, 8, 12, 10, 11)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows():
        for c in row:
            c.number_format = "@"
    wb.save(path)


def run(args):
    src = Path(args.file)
    tag = args.tag
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    corr_path = Path(args.corrections) if args.corrections else Path(__file__).with_name("corrections.json")
    corr = json.loads(corr_path.read_text(encoding="utf-8")) if corr_path.exists() else {}
    out = Path(args.out) if args.out else (Path(args.runs) / tag if args.runs else Path("out_" + tag))
    out.mkdir(parents=True, exist_ok=True)

    baseline = Path(args.baseline) if args.baseline else (latest_run(args.runs, out) if args.runs else None)
    prev_out = Path(args.prev_out) if args.prev_out else (baseline.parent if (baseline and args.runs and not args.baseline) else None)

    R = []          # report lines (markdown)
    def say(s=""):
        R.append(s)

    wb_vals = openpyxl.load_workbook(src, data_only=True)
    props = wb_vals.properties
    ws, (hdr_row, cols, rows), all_sheets = pick_sheet(wb_vals, args.sheet)

    say("# %s check report" % tag)
    say()
    say("- File: `%s`" % src.name)
    say("- Created by: %s | last saved by: %s | saved: %s" % (props.creator, props.lastModifiedBy, props.modified))
    say("- Checked against date: %s" % today)
    say("- Baseline (verified dates from last run): %s" % (baseline or "none - first run, decisions rely on the column signature and neighbouring dates"))
    say()
    say("## Sheets")
    for s_ws, (h, c, rr) in all_sheets:
        lt = sheet_summary(rr)
        say("- `%s`: %d data rows; latest ATA %s, discharge %s, empty return %s, LFD %s%s" % (
            s_ws.title, len(rr), lt["ata"], lt["discharge"], lt["empty"], lt["lfd"],
            "  **<- used**" if s_ws.title == ws.title else "  (ignored)"))
    missing = [LABEL[f] for f in DATE_FIELDS if f not in cols]
    if missing:
        say("- Columns not found: %s" % ", ".join(missing))
    say()

    base_key, base_cont = load_baseline(baseline) if baseline else ({}, defaultdict(list))
    stats, mode, judged = resolve_dates(rows, base_key, base_cont, today)

    # ---------------- date diagnosis ----------------
    say("## Dates as received")
    say()
    say("| column | date-typed cells | of which day>12 | text cells | text written dd/mm | column pattern | fixed here |")
    say("|---|---|---|---|---|---|---|")
    changed_cells = []
    for f in DATE_FIELDS:
        if f not in cols:
            continue
        st = stats[f]
        fixed = sum(1 for r in rows if f in r["val"] and r["cells"][f]["kind"] in ("D", "T")
                    and r["val"][f] != r["cells"][f]["a"])
        say("| %s | %d | %d | %d | %d | %s (%s) | %d |" % (
            LABEL[f], st["date cells"], st["date cells, day>12"], st["text cells"], st["text written dd/mm"],
            mode[f], mode[f + "_src"], fixed))
    for r in rows:
        for f, c in r["cells"].items():
            if c["kind"] in ("D", "T") and f in r["val"] and r["val"][f] != c["a"]:
                changed_cells.append((r, f))
    dc = sum(stats[f]["date cells"] for f in DATE_FIELDS)
    gt = sum(stats[f]["date cells, day>12"] for f in DATE_FIELDS)
    say()
    if dc >= 20 and gt / dc < 0.15:
        say("**Day/month defect present**: %d cells are stored as Excel dates and only %d of them fall after the 12th "
            "(real dates: ~60%%). Those cells were read by a dd/mm Excel." % (dc, gt))
    elif changed_cells:
        say("Dates are mostly clean, but some cells were written day/month and were corrected.")
    else:
        say("**Dates look clean** (no cell needed correcting).")
    say()
    say("**Cells corrected: %d**" % len(changed_cells))
    say()

    # examples for the e-mail: prefer cells verified by the baseline / plain dd/mm text
    say("## Concrete examples (for the e-mail to LP)")
    say()
    say("| cell | container | column | file shows | correct | evidence |")
    say("|---|---|---|---|---|---|")
    per_col = defaultdict(list)
    for r, f in changed_cells:
        per_col[f].append((r, f))
    for f in DATE_FIELDS:
        picks = sorted(per_col.get(f, []), key=lambda rf: (rf[0]["why"].get(rf[1], "").startswith("judged"), rf[0]["row"]))[:3]
        for r, f2 in picks:
            c = r["cells"][f2]
            shown = c.get("raw") or us(c["a"])
            ev = []
            for g in ("etd", "eta", "ata", "discharge"):
                if g != f2 and r["val"].get(g):
                    ev.append("%s %s" % (LABEL[g].split()[0], us(r["val"][g])))
            if f2 == "lfd" and r["free"]:
                ev.append("free days %s" % r["free"])
            say("| %s%d | %s | %s | %s | %s | %s |" % (get_column_letter(cols[f2] + 1), r["row"], r["container_raw"],
                                                      LABEL[f2], shown, us(r["val"][f2]), ", ".join(ev[:3])))
    say()

    if judged:
        with open(out / ("judged_%s.csv" % tag), "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["row", "container", "column", "as stored", "chosen", "how", "last week", "flag"])
            for j in judged:
                w.writerow([j["row"], j["container"], LABEL[j["field"]], j["stored"], us(j["chosen"]), j["how"],
                            us(j["baseline"]) if j["baseline"] else "", j["flag"]])
        show = [j for j in judged if j["how"] == "neighbours" or j["flag"]]
        by_pattern = Counter(LABEL[j["field"]] for j in judged if j not in show)
        say("## Cells decided without a verified value (%d)" % len(judged))
        say()
        if by_pattern:
            say("- Decided by the column pattern: %s" % ", ".join("%s %d" % kv for kv in by_pattern.items()))
        say("- Decided by the neighbouring dates of the same row (or flagged): %d%s" % (
            len(show), " - first 150 below" if len(show) > 150 else ""))
        say("- Full list: judged_%s.csv. `UNCERTAIN` = a person should look at it." % tag)
        say()
        if show:
            say("| row | container | column | as stored | chosen | how | last week | flag |")
            say("|---|---|---|---|---|---|---|---|")
            for j in show[:150]:
                say("| %d | %s | %s | %s | %s | %s | %s | %s |" % (j["row"], j["container"], LABEL[j["field"]], j["stored"],
                                                           us(j["chosen"]), j["how"], us(j["baseline"]) if j["baseline"] else "-", j["flag"]))
            say()

    # ---------------- corrections from memory ----------------
    say("## Cleanup")
    say()
    notes = []
    for fx in corr.get("date_fix", []):
        f = {v: k for k, v in LABEL.items()}.get(fx["field"], fx["field"])
        hit = False
        for r in rows:
            if r["container_raw"] == fx["container"] and r["val"].get(f) == dt.datetime.strptime(fx["from"], "%m/%d/%Y").date():
                r["val"][f] = dt.datetime.strptime(fx["to"], "%m/%d/%Y").date()
                notes.append("date fix (corrections.json): %s %s %s -> %s (%s)" % (fx["container"], fx["field"], fx["from"], fx["to"], fx.get("why", "")))
                hit = True
        if not hit:
            notes.append("date fix no longer needed (LP corrected it?): %s %s %s" % (fx["container"], fx["field"], fx["from"]))
    # empty return before discharge: a one-year typo is fixed when the result is sensible
    for r in rows:
        dis, em = r["val"].get("discharge"), r["val"].get("empty")
        if dis and em and em < dis:
            for y in (dis.year, dis.year + 1):
                cand = mk(y, em.month, em.day)
                if cand and dis <= cand <= dis + dt.timedelta(days=90) and cand <= today:
                    notes.append("year typo fixed: %s empty return %s -> %s (discharge %s)" % (r["container_raw"], us(em), us(cand), us(dis)))
                    r["val"]["empty"] = cand
                    break

    # containers
    rename = corr.get("container_rename", {})
    drop_c = corr.get("drop_containers", {})
    drop_rows = {(d["container"], d["mbl"]): d.get("why", "") for d in corr.get("drop_rows", [])}
    mbl_override = corr.get("mbl_override", {})
    no_prefix = corr.get("no_prefix", [{"carrier": "PABV", "mbl_prefix": "SHCS"}])
    scacs = {r["carrier"] for r in rows if re.fullmatch(r"[A-Z]{4}", r["carrier"] or "")}
    active, flags = [], []
    for r in rows:
        raw = r["container_raw"]
        cont = rename.get(raw, raw).strip().upper()
        if raw in rename:
            notes.append("container renamed (corrections.json): %r -> %s" % (raw, cont))
        if not iso6346_ok(cont):
            m = re.findall(r"[A-Z]{4}\d{7}", raw.upper())
            if len(m) == 1 and iso6346_ok(m[0]) and raw not in rename:
                notes.append("container cleaned: %r -> %s (row %d)" % (raw, m[0], r["row"]))
                cont = m[0]
        r["container"] = cont
        if cont.upper() in ("", "TBA", "TBD"):
            continue
        if cont in drop_c or raw in drop_c:
            notes.append("dropped (corrections.json): %s - %s" % (cont, drop_c.get(cont) or drop_c.get(raw)))
            continue
        if (cont, r["mbl_raw"]) in drop_rows or (raw, r["mbl_raw"]) in drop_rows:
            notes.append("dropped row (corrections.json): %s / %s - %s" % (cont, r["mbl_raw"], drop_rows.get((cont, r["mbl_raw"])) or drop_rows.get((raw, r["mbl_raw"]))))
            continue
        if not re.fullmatch(r"[A-Z]{4}\d{7}", cont):
            flags.append("EXCLUDED invalid container %r (row %d, MBL %s) - look it up in RA; if not ours add it to drop_containers" % (raw, r["row"], r["mbl_raw"]))
            continue
        if not iso6346_ok(cont):
            flags.append("container %s (row %d) fails the check digit - probably a typo; RA will reject it if it is" % (cont, r["row"]))
        # MBL
        mbl, carrier = r["mbl_raw"], r["carrier"]
        if re.fullmatch(r"[A-Z]{4}", carrier or "") and len(mbl) > 4 and mbl[:4] != carrier \
                and sorted(mbl[:4]) == sorted(carrier) and mbl[:4] not in scacs:
            fixed = carrier + mbl[4:]
            notes.append("MBL carrier code typo: %s %s -> %s (carrier %s)" % (cont, mbl, fixed, carrier))
            mbl = fixed
        elif needs_prefix(carrier, mbl, scacs, no_prefix):
            mbl = carrier + mbl
        if cont in mbl_override:
            if mbl != mbl_override[cont]:
                notes.append("MBL override (corrections.json): %s %s -> %s" % (cont, mbl, mbl_override[cont]))
            mbl = mbl_override[cont]
        if not mbl:
            continue
        r["mbl"] = mbl
        active.append(r)

    # one row per container: RA keeps one value per container
    groups = OrderedDict()
    for r in active:
        groups.setdefault(r["container"], []).append(r)
    chosen = []
    for cont, grp in groups.items():
        if len(grp) == 1:
            chosen.append(grp[0])
            continue
        mbls = {g["mbl"] for g in grp}
        sig = lambda g: tuple(g["val"].get(f) for f in DATE_FIELDS)
        if len({sig(g) for g in grp}) == 1 and len(mbls) == 1:
            notes.append("exact duplicate rows merged: %s (rows %s)" % (cont, ", ".join(str(g["row"]) for g in grp)))
            chosen.append(grp[0])
            continue
        if len(mbls) > 1:
            keep = max(grp, key=lambda g: (g["val"].get("eta") or g["val"].get("etd") or dt.date.min, g["row"]))
            notes.append("same container on %d voyages, kept the latest: %s MBL %s (dropped %s)" % (
                len(grp), cont, keep["mbl"], ", ".join("%s row %d" % (g["mbl"], g["row"]) for g in grp if g is not keep)))
        else:
            def bad(g):
                v = g["val"]
                n = 0
                if v.get("etd") and v.get("eta") and not (5 <= (v["eta"] - v["etd"]).days <= 120):
                    n += 1
                if v.get("ata") and v.get("eta") and abs((v["eta"] - v["ata"]).days) > 30:
                    n += 1
                return n
            keep = min(grp, key=lambda g: (bad(g), -g["row"]))
            notes.append("container listed %d times with different dates, kept the consistent row %d: %s (dropped rows %s)" % (
                len(grp), keep["row"], cont, ", ".join(str(g["row"]) for g in grp if g is not keep)))
        chosen.append(keep)
    chosen.sort(key=lambda r: r["row"])

    # ---------------- build the upload rows ----------------
    uploads, excluded = {}, []
    lfd_ok = lfd_n = 0
    for code, f, label in MILESTONES:
        out_rows = []
        for r in chosen:
            d = r["val"].get(f)
            if not d:
                continue
            v = r["val"]
            why = None
            if not (today.year - 1 <= d.year <= today.year + 1):
                why = "year %d is implausible" % d.year
            elif code in ("VA", "RD") and d > today:
                why = "actual date is in the future"
            elif code == "X2" and v.get("ata") and (d - v["ata"]).days > 30:
                why = "ETA %s is >30 days after ATA %s" % (us(d), us(v["ata"]))
            elif code == "RD" and v.get("discharge") and d < v["discharge"]:
                why = "empty return %s is before discharge %s" % (us(d), us(v["discharge"]))
            if why:
                excluded.append("%s %s (row %d): %s - left out, confirm with LP" % (code, r["container"], r["row"], why))
                continue
            if code == "LF" and v.get("discharge"):
                lfd_n += 1
                exp = (d - v["discharge"]).days
                if r["free"] is None or abs(exp - r["free"]) <= 3 or abs(exp - (r["free"] - 1)) <= 3:
                    lfd_ok += 1
            t = fmt_time(r["time"]) if code == "RD" else "0:00:00"
            out_rows.append([r["container"], r["mbl"], code, us(d), t, "C"])
        uploads[code] = out_rows

    for n in notes:
        say("- " + n)
    for e in excluded:
        say("- **" + e + "**")
    for fl in flags:
        say("- **" + fl + "**")
    if not (notes or excluded or flags):
        say("- nothing to clean")
    say()

    # ---------------- logic checks after correction ----------------
    arr_before_dep = sum(1 for r in chosen if r["val"].get("etd") and (r["val"].get("ata") or r["val"].get("eta"))
                         and (r["val"].get("ata") or r["val"].get("eta")) < r["val"]["etd"])
    dis_before_ata = [(r["row"], r["container"]) for r in chosen if r["val"].get("ata") and r["val"].get("discharge")
                      and r["val"]["discharge"] < r["val"]["ata"]]
    early = Counter((r["val"]["eta"] - r["val"]["ata"]).days for r in chosen if r["val"].get("ata") and r["val"].get("eta")
                    and r["val"]["ata"] < r["val"]["eta"])
    say("## Logic checks (after correction)")
    say()
    say("- Arrival before departure: %d (should be 0)" % arr_before_dep)
    say("- Discharge before ATA: %d %s" % (len(dis_before_ata), dis_before_ata[:5] if dis_before_ata else ""))
    say("- LFD = discharge + free days (+-3): %d / %d (%.0f%%)" % (lfd_ok, lfd_n, 100.0 * lfd_ok / lfd_n if lfd_n else 0))
    say("- Vessel arrived earlier than its ETA (normal if a few days): %s" % dict(sorted(early.items())))
    lf_map = {u[0]: u[3] for u in uploads["LF"]}
    anchors = corr.get("ra_confirmed_lfd", {})
    if anchors:
        okn = sum(1 for k, v in anchors.items() if lf_map.get(k) == v)
        present = sum(1 for k in anchors if k in lf_map)
        say("- LFD values RA already accepted: %d / %d match%s" % (okn, present, "" if okn == present else "  **<- MISMATCH, stop and check**"))
    say()

    # ---------------- validate & write ----------------
    say("## Upload files")
    say()
    say("| file | rows | format problems | duplicate containers |")
    say("|---|---|---|---|")
    for code, _, _ in MILESTONES:
        rows_ = uploads[code]
        bad = [x for x in rows_ if len(x) != 6 or not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", x[3])
               or not re.fullmatch(r"\d{1,2}:\d{2}:\d{2}", x[4]) or x[2] != code or x[5] != "C" or any(v == "" for v in x)]
        dup = len(rows_) - len({x[0] for x in rows_})
        name = "AUTOZONE_MX_%s_%s.xlsx" % (tag, code)
        write_upload(out / name, rows_)
        say("| %s | %d | %d | %d |" % (name, len(rows_), len(bad), dup))
    say()

    # ---------------- compare with last batch ----------------
    if prev_out and Path(prev_out).exists():
        say("## Compared with the previous batch (`%s`)" % Path(prev_out).name)
        say()
        for code, _, _ in MILESTONES:
            cands = sorted(Path(prev_out).glob("*_%s.xlsx" % code), key=lambda p: p.stat().st_mtime)
            if not cands:
                continue
            old = {x[0]: x for x in read_upload(cands[-1]) if x and x[0]}
            new = {x[0]: x for x in uploads[code]}
            added = [k for k in new if k not in old]
            changed = [k for k in new if k in old and (old[k][1], old[k][3], old[k][4]) != (new[k][1], new[k][3], new[k][4])]
            gone = [k for k in old if k not in new]
            say("- %s: %d rows | new %d | changed %d | no longer in file %d" % (code, len(new), len(added), len(changed), len(gone)))
            if changed:
                say("  - changed: " + ", ".join("%s %s->%s" % (k, old[k][3], new[k][3]) if old[k][3] != new[k][3]
                                                 else "%s (MBL/time)" % k for k in changed[:12]) + (" ..." if len(changed) > 12 else ""))
            if gone:
                say("  - missing now: " + ", ".join(gone[:12]) + (" ..." if len(gone) > 12 else ""))
        say()

    # ---------------- freshness ----------------
    say("## Is LP keeping the actuals up to date?")
    say()
    latest = {}
    for f in ("ata", "discharge", "empty", "lfd"):
        ds = [r["val"][f] for r in chosen if r["val"].get(f) and (f == "lfd" or r["val"][f] <= today)]
        latest[f] = max(ds) if ds else None
    say("- Latest ATA %s | discharge %s | empty return %s | LFD %s" % (latest["ata"], latest["discharge"], latest["empty"], latest["lfd"]))
    passed = [(today - r["val"]["eta"]).days for r in chosen if r["val"].get("eta") and not r["val"].get("ata") and r["val"]["eta"] < today]
    b = Counter("1-7 d" if x <= 7 else "8-14 d" if x <= 14 else "15-30 d" if x <= 30 else ">30 d" for x in passed)
    say("- ETA passed but no ATA: %d %s" % (len(passed), dict(b)))
    nolfd = [r for r in chosen if r["val"].get("discharge") and not r["val"].get("lfd")]
    bym = Counter(r["val"]["discharge"].strftime("%Y-%m") for r in nolfd)
    say("- Discharged but no LFD: %d %s" % (len(nolfd), dict(sorted(bym.items()))))
    say()

    # ---------------- corrected source (next week's baseline) ----------------
    wb_full = openpyxl.load_workbook(src)
    for other in list(wb_full.worksheets):
        if other.title != ws.title:
            wb_full.remove(other)
    wsc = wb_full[ws.title]
    by_row = {r["row"]: r for r in rows}
    for rnum, r in by_row.items():
        for f in DATE_FIELDS:
            if f not in cols or f not in r["val"]:
                continue
            cell = wsc.cell(rnum, cols[f] + 1)
            new = mmdd(r["val"][f])
            fixed = r["val"][f] != r["cells"][f].get("a")
            cell.value = new
            cell.number_format = "@"
            if fixed:
                cell.fill = YELLOW
    src_name = out / ("AUTOZONE_MX_%s_corrected_source.xlsx" % tag)
    wb_full.save(src_name)

    with open(out / ("changes_%s.csv" % tag), "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["cell", "row", "container", "column", "file shows", "corrected", "reason"])
        for r, f in changed_cells:
            c = r["cells"][f]
            w.writerow(["%s%d" % (get_column_letter(cols[f] + 1), r["row"]), r["row"], r["container_raw"], LABEL[f],
                        c.get("raw") or us(c["a"]), us(r["val"][f]), r["why"].get(f, "")])

    say("## Files written to `%s`" % out)
    say()
    for code, _, _ in MILESTONES:
        say("- AUTOZONE_MX_%s_%s.xlsx  (upload to RA)" % (tag, code))
    say("- %s  (LP sheet with every date as mm/dd/yyyy text, corrected cells yellow; next week's baseline)" % src_name.name)
    say("- changes_%s.csv  (every corrected cell)" % tag)
    (out / ("report_%s.md" % tag)).write_text("\n".join(R) + "\n", encoding="utf-8")
    print("\n".join(R))


def selftest(_args):
    """Builds a small report with the day/month defect, runs the pipeline on it
    and checks that every uploaded date is the true one."""
    import random
    import tempfile
    random.seed(7)

    def cont(i):
        base = "TSTU%06d" % (100000 + i)
        total = sum(ISO_VALUES.index(ch) * (2 ** k) for k, ch in enumerate(base))
        return base + str((total % 11) % 10)

    truth, failures = {}, []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for scenario in ("defect", "clean"):
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "OK"
            ws.append(["CARRIER", "MBL", "CONTAINER", "ETD POL", "ETA POD", "ATA POD", "DISCHARGE DATE POD",
                       "EMPTY RETURN DATE", "EMPTY RETURN TIME", "FREE DEMURRAGE DAYS", "LAST FREE DAY OF DETENTION"])
            for i in range(80):
                etd = dt.date(2026, 6, 1) + dt.timedelta(days=random.randint(0, 150))
                eta = etd + dt.timedelta(days=random.randint(22, 45))
                ata = eta + dt.timedelta(days=random.randint(0, 2))
                dis = ata + dt.timedelta(days=random.randint(0, 2))
                emp = dis + dt.timedelta(days=random.randint(5, 18))
                lfd = dis + dt.timedelta(days=20)
                c = cont(i)
                truth[c] = {"X2": eta, "VA": ata, "RD": emp, "LF": lfd}

                def cell(d):
                    if scenario == "defect" and d.day <= 12:
                        return dt.datetime(d.year, d.day, d.month)     # what LP's dd/mm Excel stores
                    return mmdd(d)
                ws.append(["MAEU", "MAEU%09d" % i, c, cell(etd), cell(eta), cell(ata), cell(dis), cell(emp),
                           "16.26" if i == 0 else dt.time(7, 54), 21, cell(lfd)])
            src = tmp / ("lp_%s.xlsx" % scenario)
            wb.save(src)
            ns = argparse.Namespace(file=str(src), tag="TEST", runs=None, baseline=None, prev_out=None,
                                    out=str(tmp / scenario), sheet=None, today="2026-12-31",
                                    corrections=str(tmp / "none.json"))
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()):
                run(ns)
            for code in ("X2", "VA", "RD", "LF"):
                for row in read_upload(tmp / scenario / ("AUTOZONE_MX_TEST_%s.xlsx" % code)):
                    want = us(truth[row[0]][code])
                    if row[3] != want:
                        failures.append("%s %s %s: got %s want %s" % (scenario, code, row[0], row[3], want))
                    if code == "RD" and row[0] == cont(0) and row[4] != "16:26:00":
                        failures.append("%s RD time: got %s want 16:26:00" % (scenario, row[4]))
                    if row[5] != "C" or row[2] != code:
                        failures.append("%s %s bad row %s" % (scenario, code, row))
    if failures:
        print("SELFTEST FAILED (%d):" % len(failures))
        for f in failures[:20]:
            print("  " + f)
        sys.exit(1)
    print("SELFTEST PASSED - openpyxl %s, Python %s" % (openpyxl.__version__, sys.version.split()[0]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="check the LP report and write the four upload files")
    p.add_argument("file")
    p.add_argument("--tag", required=True, help="e.g. 24DEC - used in file names")
    p.add_argument("--runs", help="folder holding one sub-folder per weekly run")
    p.add_argument("--baseline")
    p.add_argument("--prev-out")
    p.add_argument("--out")
    p.add_argument("--sheet")
    p.add_argument("--today")
    p.add_argument("--corrections")
    sub.add_parser("selftest", help="check that Python + openpyxl work and the date logic is intact")
    args = ap.parse_args()
    if args.cmd == "run":
        run(args)
    elif args.cmd == "selftest":
        selftest(args)


if __name__ == "__main__":
    main()
