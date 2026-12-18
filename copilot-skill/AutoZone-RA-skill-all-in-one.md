# AutoZone RA Upload skill - all in one file

This single file bundles the complete skill for assistants that cannot open a zip.
It contains four files. **Do not retype them; unpack them** so the program is copied exactly.

## How to unpack (for the assistant)

1. Save the snippet below as `unpack.py` in the working folder.
2. Run `python unpack.py AutoZone-RA-skill-all-in-one.md` (use the path where this file is saved).
3. It creates `README.md` and `.github/skills/autozone-ra-upload/` (SKILL.md, scripts/ra_pipeline.py, scripts/corrections.json).
4. Create empty folders `inbox/` and `runs/`, then run `python .github/skills/autozone-ra-upload/scripts/ra_pipeline.py selftest` (needs `pip install openpyxl`).

If you cannot run commands, read README.md and SKILL.md below and follow them as far as you can; tell the user that the checks need Python to run reliably.

```python
import re, sys
from pathlib import Path
src = Path(sys.argv[1]).read_text(encoding="utf-8")
pat = re.compile(r"^<!-- FILE: ([\w./-]+) -->\n`````[a-z]*\n(.*?)\n`````$", re.S | re.M)
n = 0
for path, body in pat.findall(src):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(body + "\n")
    print("wrote", p)
    n += 1
print(n, "files")
```

## File: `README.md`

<!-- FILE: README.md -->
`````markdown
# AutoZone RA Upload: assistant skill

This package teaches your AI assistant (GitHub Copilot in agent mode, or any assistant that can read files and run commands) the weekly **AutoZone MX -> RA upload** job: checking the Logistics Plus (LP) report, producing the four RA batch-upload files, handling RA rejections, and writing the e-mails to LP.

It contains everything learned from August to December 2026: every kind of mistake LP's report has had, and how each one was resolved.

---

## What it does for you

| You give it | It gives you |
|---|---|
| LP's weekly Excel report | a check of the file in plain words, with concrete cells (e.g. "F7, EGSU0044746, ETD shows 4/6/2026, should be 6/4/2026") |
| | the four upload files `X2` (Port ETA), `VA` (Port ATA), `RD` (Empty Return), `LF` (Last Free Day), already corrected and validated |
| | what changed since last week, and whether LP is keeping ATA, discharge and LFD up to date |
| "Write the e-mail to LP" | a short English e-mail with concrete examples, ready to paste |
| RA's error lines after an upload ("Container No ... is not exists") | the cause, the question to look up in RA if needed, and all four files fixed |
| An RA export file | dates filled into the right column, nothing else touched |

What it checks every week:
- **Day/month swapped dates.** LP's Excel regularly turns 7/8 (July 8) into August 7. It finds and fixes them **cell by cell**, and proves the result against values RA has already accepted.
- An old sheet left in the file, stale data, duplicates, wrong years, empty returns before discharge.
- Container numbers (check digit), junk characters, and MBL prefixes RA expects or rejects.
- Fixes RA has already taught it: applied automatically, so the same rejection never comes back.

---

## Setup (once, about 5 minutes)

1. **Python 3.8 or newer** with openpyxl:
   ```
   pip install openpyxl
   ```
2. **Unzip the package** into a working folder, for example `AutoZone-RA/`. It already has this layout:
   ```
   AutoZone-RA/
   ├─ .github/skills/autozone-ra-upload/   <- the skill (SKILL.md + scripts/)
   ├─ inbox/                              <- put LP's weekly files here
   └─ runs/
      └─ 17DEC/                           <- last verified week; the starting point for next week
   ```
   `.github` is a hidden folder on Mac. Show it with Cmd+Shift+. in Finder.

   **Can't use the zip?** Use `AutoZone-RA-skill-all-in-one.md` instead: attach that single file to Copilot and ask it to unpack it (the steps are at the top of that file). It recreates the same files. Last week's verified results (`runs/17DEC/`) are not inside it; without them the first check still works, it just has nothing to compare against yet.
3. **Open the `AutoZone-RA` folder in VS Code** and open Copilot Chat in **Agent** mode.
4. **Check that it works.** Ask Copilot:
   > Run the self-test of the autozone-ra-upload skill.

   It should run `python .github/skills/autozone-ra-upload/scripts/ra_pipeline.py selftest` and print `SELFTEST PASSED`.

**About loading the skill:** recent Copilot versions pick up skills in `.github/skills/` on their own. In VS Code this may need Agent Skills enabled in the Copilot settings. If your Copilot does not use it automatically, add the file to the chat (drag `SKILL.md` in, or type `#file:SKILL.md`) and say "follow this skill".

---

## Weekly use

1. Save LP's file into `inbox/`.
2. Ask Copilot, for example:
   > Check inbox/AUTOZONE_MX_SHIPMENTS_24TH_DECEMBER.xlsx and export the four files. Tag 24DEC.
3. It runs one command, reads the result, and replies with:
   - the conclusion (OK, or what is wrong) with concrete cells
   - what it corrected and anything it left out for you to confirm
   - the comparison with last week
   - where the four files are: `runs/24DEC/AUTOZONE_MX_24DEC_X2.xlsx`, `_VA`, `_RD`, `_LF`
4. Upload the four files in RA: **Client Container Status -> Upload Excel -> format `MBL#` -> choose file -> Upload -> check for errors -> Save.**
5. If needed:
   > Write the e-mail to LP. Keep it short.

**Keep the `runs/` folder.** Each week's folder holds the verified dates that next week's check compares against. Without it the check still works, but less certainly.

---

## When RA rejects lines

Copy the error lines into the chat, for example:

```
467 Container No 'CAJU6569664' is not exists
699 Container No ', MRSU8352431' is not exists
```

It fixes what it can tell from the file. For the rest it asks you to search RA (top search box "Enter HBL#,CONTAINER#,PO#") and tell it what RA shows. For example:
> RA shows MBL CMDUCHN3843551 for CAJU6569664.

or
> CN9103029 is not our shipment, remove it.

It records the answer in `scripts/corrections.json`, rebuilds all four files, and applies the same fix every week from then on.

---

## Good to know

- **It cannot log in to RA.** Looking something up in RA is your step, unless your assistant has a browser that is already logged in.
- **Look at anything it marks UNCERTAIN or "left out"**: those are cases where the data contradicts itself and a person should decide.
- **It never sends data anywhere.** Everything runs on your computer; the files hold customer shipment data.
- LP's contacts: Beryl Bi (main contact), Luisa Vazquez, Michell Zavala and Silvia Leal (they prepare and save the report).
- E-mails are written short, with concrete cell examples and no technical explanations. If you prefer a different tone, say so and it will adjust.

## Example requests

- "Check this file and export the four files."
- "Is this the same file as last time?"
- "Give me the exact cells that are wrong so I can check them myself."
- "Write the e-mail to LP: dates swapped again, ATA not updated. Say we fixed it this time."
- "LP sent a corrected file. Check whether it is really fixed."
- "Fill the LF dates into column O of this RA export file."
- "How many records did we upload last week across the four milestones?"

## What is in the package

| File | Purpose |
|---|---|
| `.github/skills/autozone-ra-upload/SKILL.md` | the instructions and the full history of issues; the assistant reads this |
| `.github/skills/autozone-ra-upload/scripts/ra_pipeline.py` | the program that does the checks and builds the files |
| `.github/skills/autozone-ra-upload/scripts/corrections.json` | fixes learned from RA and from decisions made |
| `runs/17DEC/` | the last verified week (17 Dec 2026): upload files, report and the baseline for next week |
| `README.md` | this page |
`````

## File: `.github/skills/autozone-ra-upload/SKILL.md`

<!-- FILE: .github/skills/autozone-ra-upload/SKILL.md -->
`````markdown
---
name: autozone-ra-upload
description: Process the weekly AUTOZONE MX SHIPMENTS Excel report from Logistics Plus (LP) - check it for date errors (day/month swapped, stale data, duplicates, wrong years, bad container numbers or MBLs), produce the four RA (KSMART) batch-upload files X2 / VA / RD / LF, fix RA upload errors, and write short English e-mails to LP. Use when the user says "check this file and export the four files", mentions AutoZone, the LP report, RA or KSMART upload, X2, VA, RD, LF, LFD, Last Free Day, or pastes an RA error such as "Container No ... is not exists".
---

# AutoZone MX -> RA batch upload

This file is both the procedure and the memory of this job. Everything that went wrong in LP's weekly reports from 2026-08-13 to 2026-12-17 is recorded here, together with how it was resolved. **Follow it; do not work from intuition.**

Reply to the user in the language they write in. E-mails to LP are always in English.

---

## 1. The job

- **Input**: every week LP (Logistics Plus, the destination agent in Mexico) sends an Excel file named like `AUTOZONE_MX_SHIPMENTS_17TH_DECEMBER.xlsx`. One row per container.
- **Output**: four batch-upload files for RA (KSMART), page "Client Container Status -> Upload Excel".
- **User**: a Topocean colleague who uploads the files into RA and corresponds with LP.

### The four milestones

| File | Event code | Source column | Time column |
|---|---|---|---|
| `..._X2.xlsx` | `X2` Port ETA | ETA POD | always `0:00:00` |
| `..._VA.xlsx` | `VA` Port ATA | ATA POD | always `0:00:00` |
| `..._RD.xlsx` | `RD` Empty Return | EMPTY RETURN DATE | the real time from EMPTY RETURN TIME |
| `..._LF.xlsx` | `LF` Last Free Day | LAST FREE DAY OF DETENTION | always `0:00:00` |

ETD POL and DISCHARGE DATE POD are **not uploaded**. They are still essential, because they are the evidence for whether the other dates are right.

### Upload format (RA's rules; any deviation gets rejected)

- Six columns in this order, **no header row, no blank rows**: `Container # | MBL | Event | Date | Time | Update By`.
- Example: `TGHU5237965 | HDMUCANM25646300 | X2 | 7/5/2026 | 0:00:00 | C`.
- Date is `M/D/YYYY` with no zero padding. Time is `H:MM:SS`. Update By is always `C` (update by container).
- Every cell is stored as **text**, so no Excel can reinterpret a date again.
- Sheet name `Sheet1`.
- A container appears at most once per file. RA keeps one value per container.

### RA upload steps (done by the user)

Client Container Status -> Upload Excel -> Excel format `MBL#` -> choose file -> Upload -> check there are no error messages -> Save.

---

## 2. Tools

| Tool | Where | What for |
|---|---|---|
| **`scripts/ra_pipeline.py`** | in this skill folder | **The main tool.** One command does the whole weekly job. Needs only Python 3.8+ and openpyxl. |
| `scripts/corrections.json` | same folder | **Memory of fixes**: what RA rejected and what the user decided. Applied automatically on every run. |

On first use, run the self-test to check the environment:

```bash
python scripts/ra_pipeline.py selftest
```

If openpyxl is missing: `pip install openpyxl`.

---

## 3. Weekly procedure

When the user gives you a new LP file and asks to check it and export the four files:

### Step 1: run the pipeline

```bash
python <skill>/scripts/ra_pipeline.py run "<path to LP file>" --tag 24DEC --runs runs
```

- `--tag`: a short date label used in file names, e.g. `24DEC`. For a second version in the same week use `24DEC_v2`.
- `--runs runs`: each week's output goes to `runs/<TAG>/`. The script **automatically uses the previous run as the baseline** (verified correct dates) and compares the new files with the previous batch.
- Never point `--baseline` at an LP file. The baseline must be our own `*_corrected_source.xlsx`, because LP's files can be wrong even when they say "corrected" (see section 10, 12-08 and 12-10).

### Step 2: read the report

The output folder contains:

| File | Content |
|---|---|
| `AUTOZONE_MX_<TAG>_X2/VA/RD/LF.xlsx` | the four files to upload to RA |
| `report_<TAG>.md` | the full check report (also printed to the terminal) |
| `AUTOZONE_MX_<TAG>_corrected_source.xlsx` | LP's sheet with every date rewritten as mm/dd/yyyy text, corrected cells highlighted yellow. Next week's baseline. |
| `changes_<TAG>.csv` | every corrected cell: position, original, new value, reason |
| `judged_<TAG>.csv` | cells with no verified value, decided from the other dates in the same row |

### Step 3: check these items; **if any one fails, stop and tell the user first**

1. **The 5 LFD values RA has already accepted must match 5/5** (`LFD values RA already accepted`). A mismatch means the date logic went wrong. Do not hand over files.
2. `Arrival before departure` must be 0.
3. `LFD = discharge + free days` should be around 97-99%.
4. In the `Upload files` table, format problems and duplicate containers must both be 0.
5. Look at every `UNCERTAIN` cell; the reason is in `judged_<TAG>.csv`. Ask the user if needed.
6. Bold **EXCLUDED** or **left out** lines under `Cleanup` must be listed for the user to confirm.
7. `Sheets`: if the file has several sheets, confirm that the one used is the current one with the most rows (usually `OK`).
8. In the comparison with the previous batch, investigate any large number of `no longer in file`, or date moves of more than 30 days.

### Step 4: report to the user (format in section 6) and give them the four files

### Step 5: offer to write the e-mail to LP (rules in section 7)

The user often says "write the e-mail to LP". Paste the e-mail straight into the chat; do not attach it as a file.

---

## 4. The date problem: how it happens and how to decide each cell

### 4.1 How LP's day/month swap happens

LP's staff open the report in **Excel set to Spanish/Mexican regional settings** (day/month/year), while the report is month/day/year:

- The text `7/8/2026` (July 8) is read as "7th of August" and stored as a **real date, August 7**. Day and month are swapped, and the cell looks perfectly normal.
- The text `6/15/2026` cannot be converted (there is no month 15), so it **stays as text**, which is correct.

So one file contains two kinds of dates: the text ones are right, and the date-typed ones are swapped.

**Signature**: almost no date-typed cell falls after the 12th of the month (real dates do about 60% of the time), while every text cell does. The pipeline's `Dates as received` table shows exactly this.

### 4.2 Variants seen so far (all must be handled)

| Type | When | What it looks like |
|---|---|---|
| A. Whole file swapped | 08-13 to 10-27, 11-19 (files made by Luisa) | all date-typed cells in all six date columns are swapped |
| B. Some columns swapped | 12-03, 12-08, 12-10, 12-17 | some columns fully swapped; in ETD and LFD only the December dates are swapped |
| C. Text written day/month | 12-11 | all dates are text, but some are written `16/07/2026`, or `11/12/2026` meaning 11 December, which cannot be told from one cell alone |
| D. "Corrected" file that is worse | 12-10 "FECHAS CORREGIDAS" | LP swapped **every** date-typed cell, including correct ones, and used the Dec 3 data |
| E. A few exceptions | 12-08 | a column that is swapped as a whole still has 1-2 cells that are not (FFAU7832509 empty return 11/05) |

**Conclusion: never swap a whole column. Decide cell by cell.** The pipeline does this.

### 4.3 How the pipeline decides a cell, in this order

1. **Text written day/month with the first part above 12** (e.g. `16/07/2026`): certainly day/month, so fix it.
2. **Only one reading is valid** (e.g. a date-typed cell with day > 12), or both readings are the same (e.g. 11/11): leave it.
3. **The baseline has this cell** (last week's verified value): if it equals one of the two readings, use that reading.
4. **No baseline** (new container, or the date changed): decide from the other dates in the same row:
   - ETA should be close to ATA and to the discharge date.
   - ETD should be 20-50 days before ETA.
   - Empty return should be after discharge.
   - LFD = discharge + free days - 1.
   - Actual events (ATA, discharge, empty return) cannot be later than today.

   For a date-typed cell, the more plausible reading wins. A **text cell** is only changed when every reference date agrees it is day/month. If the references disagree, it is kept as written and flagged `UNCERTAIN` for a person to check.
5. Only when none of this decides does the column's overall pattern decide.

### 4.4 Facts already established (safe to rely on)

- **LFD values RA has accepted**: MRKU3519668 = 7/10/2026, TGBU7874765 = 7/5/2026, TGHU5201860 = 8/4/2026, MRSU6004695 = 7/8/2026, CAAU9026685 = 7/10/2026.
- **LFD = discharge date + free days - 1** (the discharge day counts as day 1). Free days are mostly 21, sometimes 14. About 6 rows never matched (e.g. FFAU6670086, EGSU2740234); RA accepted them, so leave them.
- A vessel arriving **1-8 days early** is normal, not an error.
- New bookings sailing in December with ETAs in January-February 2027 are real. The India lane (Tuticorin -> Lazaro Cardenas, e.g. MEDU9369142) really takes 100+ days.

---

## 5. Other data problems and their standard handling (built into the pipeline or corrections.json)

| Problem | Handling | Source |
|---|---|---|
| Two sheets, the first one stale (`Hoja1`) | use the one with the most rows and the newest data (`OK`); the report names the skipped sheet | 12-11, 12-17 |
| Same container on two voyages (different MBLs) | keep the newer voyage. ONEU6452555: drop the July MBL ONEYSH6AF2291900 | 11-30, user's decision |
| Exact duplicate rows | merge into one | 12-03 had 14 |
| Same container and MBL, different dates | keep the row with a plausible transit | 11-30 had 8 shipments |
| Empty return before discharge because of a year typo | fix the year (KOCU4168880 11/5/2025 -> 2026; MRKU0788030 2036 -> 2026) | the user approved both |
| Empty return before discharge, not a year typo | **leave it out of RD and list it for the user** (MSKU0804318 and MRKU3608169 showed 9/7; LP later corrected them to 10/7) | 10-30 |
| ETA more than 30 days after ATA | leave it out of X2 and list it (11-30: 10 containers that arrived in June showed ETAs in 2027) | 11-30 |
| Discharge before ATA | flag only; the ATA is still uploaded (discharge is not uploaded) | 11-11 |
| Junk in front of the container number (`, MRSU8352431`) | cleaned automatically to MRSU8352431 | 12-11 RA rejection |
| Invalid container number (`CN9103029`) | excluded; ask the user to look it up in RA. If it is not ours, add it to `drop_containers` | 12-11 |
| Carrier code inside the MBL mistyped (`CDMUCHN...` instead of `CMDUCHN...`) | replaced with the carrier code automatically | 12-11, confirmed in RA |
| MBL without the carrier prefix | carrier added (e.g. NGB... -> PABVNGB...). **Except PABV + SHCS...: no prefix** (RA rejected 9) | 08-25 |
| Empty-return time typed as text `00:39` or as a decimal `16.26` (= 16:26) | read as 0:39:00 and 16:26:00 | 12-11, 12-17 |
| Container `TBA`, no MBL, or no date | skipped | 08-13 |

---

## 6. How to report to the user

The user has asked for this repeatedly:

- **Lead with the conclusion**: can the file be used, and what is wrong with it.
- **Give concrete positions**: cell reference, container, "file shows -> correct". **Do not explain with "format", "regional settings" or how the swap works.** The user's own words: "don't explain it with the day/month format; explain with actual fields, like row 386."
- Be concise, but don't leave out anything that matters.
- Numbers must be right. If you stated a number wrongly before, correct it yourself.

Template:

```
In the "OK" sheet the dates are swapped again (ETD, ETA, ATA, discharge and empty
return entirely; LFD only the December ones). I corrected them cell by cell, and the
four upload files are attached.

| Cell | Container | Column | File shows | Correct |
|---|---|---|---|---|
| F7 | EGSU0044746 | ETD | 4/6/2026 | 6/4/2026 (ETA is 6/20) |
| P881 | MRKU3821385 | LFD | 4/12/2026 | 12/4/2026 (discharged 11/14 + 21 days) |

- Checks: the 5 LFDs RA already accepted all match, nothing arrives before it departs,
  LFD matches discharge + free days for 99%.
- Also handled: (one line per Cleanup item)
- Versus last batch: X2 +29 new, 45 ETAs changed; RD +45; VA +1; LF unchanged.
- LP's updates: latest discharge still 12/5; 71 containers are past ETA without an ATA.

Do you want me to write the e-mail to LP?
```

> Note: when LP's original file is opened in Excel, a date-typed cell may show as `04-12-26` or `04/12/2026`. The report writes M/D/YYYY. When pointing the user to a position, give the cell reference.

---

## 7. E-mails to LP (English)

### Rules (accumulated from the user's feedback)

- **Short.** The user has said "too long", "more concise", "simpler and tidier", and also "concise but complete".
- **Paste it in the chat**; no attachment.
- Every issue gets **concrete examples**: row or cell, container, column, "shows X, should be Y", plus one piece of evidence such as "(ETA 06/20)" or "(discharged 11/14 + 21 days)". Usually 2-4 examples.
- **No technical causes**: no "locale", "serial", "number format" or "your Excel settings". Only what is wrong and what it should be.
- Sometimes the user asks to remove the statistics; then give no counts.
- If you don't know the recipient, write `Hi,` and let the user add the name. Sign with the user's name.

### Building blocks

**Dates swapped again:**
```
Subject: AUTOZONE MX Shipments – <date> file

Hi,

In the "<sheet>" sheet, many dates have the day and month swapped again. For example:
- F7, EGSU0044746, ETD: shows 4/6/2026, should be 6/4/2026
- H2, TGBU7874765, ETA: shows 10/6/2026, should be 6/10/2026 (ATA 6/15)
- P881, MRKU3821385, Last Free Day: shows 4/12/2026, should be 12/4/2026

I've corrected these on our side this time. Going forward, please make sure all dates
are entered as month/day/year before sending the report.

Thank you,
<name>
```

**Actuals not updated:**
`71 containers have passed their ETA but have no ATA, and the latest discharge date is still 12/5. No new Last Free Days have been added since last week. Please update these.`

**Container / MBL errors:**
`CN9103029 (MBL MAEU277343293) is not in our shipments – please remove it.` / `CAJU6569664: the MBL should be CMDUCHN3843551.` / `", MRSU8352431": the container number should be MRSU8352431.`

**A "corrected" file built on old data:**
`This file has the same rows as the Dec 3 report, so the Dec 8 and Dec 10 updates are missing. Please send the Dec 10 report again in the same format as the Dec 8 updated file.`

**Remove the old sheet:**
`The old "Hoja1" sheet is still in the file; please remove it.`

---

## 8. RA upload errors (semi-automatic debugging)

After an upload RA may show errors like:

```
467 Container No 'CAJU6569664' is not exists
696 Container No 'CN9103029' is not exists
699 Container No ', MRSU8352431' is not exists
```

The number at the start is the line in the uploaded file. Then:

1. Find those lines in that upload file and see what's wrong: junk in the container number, wrong MBL prefix, or an invalid container number.
2. Fix what is obvious (e.g. a leading `, `).
3. For the rest, the user looks it up in RA: https://ra.topocean.com/main_new_version.php?action=main -> search box "Enter HBL#,CONTAINER#,PO#" -> enter the **container or MBL** -> click the magnifier on the right. RA shows the shipment's HBL and MBL. If you have a browser tool that is logged in to RA, look it up yourself. Otherwise ask the user to paste the result or the correct value.
4. Record the answer in `scripts/corrections.json`, with the date and the reason:
   - correct MBL -> `mbl_override`
   - correct container number -> `container_rename`
   - "this shipment is not ours" -> `drop_containers`
   - an MBL family that must not get a prefix -> `no_prefix`
5. **Re-run the pipeline with the same tag.** All four files are fixed together, because a container is usually in X2, VA, RD and LF. Check those containers in all four files, then give the user all four.
6. From then on the fix is applied every week automatically.

---

## 9. Related tasks done before

- **Filling dates into an RA export file** (the user gives an RA export such as `AUTOZONE_MX_<timestamp>.xlsx`):
  - Layout: header on **row 7**; `CNTR #` in column B; ETA POD in L, ATA in M, LAST FREE DAY in **O**, EMPTY RETURN in P.
  - Fill only on an **exact** container match. When a container appears twice (two HBLs), fill both rows. Ignore rows whose `CNTR #` is 1, 2, 3.
  - Change only the requested column; keep every other cell and all styling. Editing the XML inside the xlsx is the safest way. Write dates the way the neighbouring columns do (it was ` MM/DD/YYYY `, zero-padded with a space on each side).
  - **If RA's value differs from the weekly report, don't overwrite it**; list it for the user. On 08-31 four ETAs differed because of a vessel change, and RA's were newer.
  - LibreOffice cannot open this file. That is normal (the generator is incompatible with LibreOffice); verify with openpyxl.
- Counting the uploaded records per milestone.
- Translating and analysing internal e-mails (.msg), then drafting the English reply the user describes.

---

## 10. Memory: what has happened so far (chronological)

| Date | LP file (made / saved by) | What happened | How it was handled |
|---|---|---|---|
| 08-13 | 13AUG (Luisa Vazquez) | all 670 date-typed cells on day 12 or earlier, every text cell after the 12th: type A | e-mail to Beryl Bi with concrete containers; the tool corrects it |
| 08-18 | 13AUG re-sent | **byte-identical** to the original (same SHA-256, same save time) | replied that nothing had changed. Since then: always check whether a "new" file is the same file |
| 08-20 | 20AUG_new (Luisa) | same defect. CAIU9187640's ETD was fine and its ETA broken one week, and the other way round the next week: it happens on every export. Column Q had 276 `X` marks of unknown meaning, never maintained afterwards | e-mail |
| 08-25 | 25AUG (Luisa) | same defect; ATA, discharge and LFD not updated (an old snapshot) | told the user only X2 had new content |
| 08-25 | 25AUG UPDATED (Michell Zavala) | **correct** (different person; 22 columns; a `PTE CW` column added) | our correction and LP's fixed file matched row for row |
| 08-25 | RA rejections | PABV + SHCS prefix rejected for 9 records | added to `no_prefix`. PABV + NGB with prefix is correct |
| 08-26 / 08-31 | RA export file | LF dates filled into column O; dates updated from the four files | see section 9. The 4 vessel-change rows were not overwritten |
| 08-27 | 27AUG (Luisa) | all six date columns affected | the user asked for actual row numbers (e.g. row 365, CMAU8788167). Since then every report uses concrete positions |
| 08-28 | TOPOCEAN (Michell) | clean; identical to our corrected output | — |
| 09-01 | 01SEPT (Luisa), "Copia" | "Copia" was Luisa's file re-saved by Michell with a US **display format**: the values were unchanged | pointed out that the display format was never the problem; the values are |
| 10-15 / 10-27 | Luisa | same defect. ATA and discharge frozen since 08-18 for two months (447 containers past ETA without ATA) | e-mail about the actuals not updating |
| 10-28 | Luisa's reply | said the report was confirmed with AZ (Daniel) and suggested the format `[$-en-US]mm/dd/aaaa` | that format was already on the ETA column and the dates were still wrong. The real fix: export dates as **plain text** |
| 10-30 | TOPOCEAN (Michell) | **all text and correct**. Backlog of actuals filled (VA +450). LF not updated. MRKU0788030 empty return in 2036. Two empty returns before discharge | 2036 -> 2026 (user approved). The two left out pending confirmation; LP later changed them to 10/7 |
| 11-04 / 11-11 | Michell | clean; LF filled (+344). 3 discharges before ATA (MRSU2893090 etc.). ATA stuck at 10/27 | flagged only |
| 11-19 | 19-NOV (Luisa) | type A, but 15 newly added cells fell after the 12th, which **nearly fooled the tool** (it required zero exceptions) | detection changed to a proportion: under 15% = swapped |
| 11-25 | Michell | clean, but ATA stuck for four weeks | e-mail; fixed in the next version |
| 11-30 | Michell | clean. Duplicate rows, June arrivals with 2027 ETAs, ONEU6452555 on two voyages, KOCU4168880 empty return in 2025. LFD starting to lag | see section 5 |
| 12-03 | DEC_3ST (made by Michell, saved by **Silvia Leal**) | **type B**: only ETA, ATA, discharge and empty return swapped; ETD and LFD correct (except December ETDs). Swapping the whole file would have broken LFD | corrected per column |
| 12-08 | DEC_8TH | type B. My per-column correction wrongly changed FFAU7832509's empty return (correctly 11/05) to 05/11 | **lesson: decide per cell, never per column**. LP's "updated data" version fixed 1,631 of 1,636 cells but left 4 ATAs (ONEU0712995, FFAU6722298, TRHU5321300, SEGU5194850) at 10/11; they should be 11/10 |
| 12-08 | internal e-mail (Candace Walsh) | asked whether LP could enter the milestones in our system themselves | reply: Winnie is away; the earlier decision was that LP gets no write access to KSMART; LP's date errors and LFD lag mean it still needs evaluation |
| 12-10 | DEC_10TH | type B (ETA, ATA, discharge, empty return entirely; ETD and LFD only December) | corrected cell by cell against the baseline |
| 12-10 | FECHAS CORREGIDAS | **type D**: Dec 3 data with every date-typed cell swapped -> about 520 ETDs and 256 LFDs broken, the 5 RA-accepted LFDs wrong, 15 duplicate containers | not used; replied explaining why |
| 12-11 | 11TH DECEMBER | two sheets (Hoja1 old, OK current). **Type C**: 130 LFDs, 6 ETDs and 2 discharges written day/month; the 4 ATAs still 10/11; empty-return times as text `00:39` and decimals `16.26` | all corrected; tool fixed. RA rejected 3: CAJU6569664 (MBL), `, MRSU8352431`, CN9103029 (not ours, removed) |
| 12-17 | 17TH DECEMBER (saved by Silvia) | OK sheet fully swapped (ETD included), LFD only December; Hoja1 still there; LP had not fixed last week's 3 RA errors; discharge stuck at 12/5, 71 containers without ATA | corrected cell by cell; corrections applied automatically. Files: X2 1,322 / VA 1,088 / RD 998 / LF 843 |

**Pattern**: Luisa's files were almost always broken. Michell has exported plain text since 10-30 and those were usually fine. Files saved by Silvia had partial swaps. **Check every file anyway; never skip because of who made it.**

### LP contacts

- **Beryl Bi**: main contact; the early e-mails went to her.
- **Luisa Vazquez**: report author (Spanish-language Excel).
- **Michell Zavala**: report author.
- **Silvia Leal**: saved the December files.
- E-mails were often addressed "Hi Beryl, Luisa".

---

## 11. Pitfalls (all of these happened)

1. **Never swap a whole column or file.** Decide per cell and verify with the 5 RA-accepted LFDs.
2. **The baseline is only ever our own `*_corrected_source.xlsx`.** LP's "corrected" files can be wrong.
3. **Check every "corrected" file from LP:** is it old data (row count, latest ATA and discharge dates)? Is it over-corrected? Is it byte-identical to the previous file?
4. **With several sheets, don't just take the first one.**
5. **Text dates can be wrong too** (type C).
6. Every cell in the upload files must be written as text.
7. Numbers you tell the user must match the report. Correct yourself when you got one wrong (it happened: 50 said as 39; about 2,300 said as about 2,600).
8. When editing an RA export file, change only the requested column and cells; keep styling and every other cell.
9. Without RA access, never guess an MBL or container number; ask the user to look it up.
10. The files hold customer shipment data. Do not send them to any outside service unless the user asks.

---

## 12. Keeping this skill current

- RA rejects something new, or the user decides how a case should be handled -> add it to `scripts/corrections.json` with the date and reason, and if useful add a line to sections 5 and 10.
- LP produces a new kind of error -> record it in sections 4.2 and 10. If the pipeline decided wrongly, fix the script, then run `selftest` and re-run old files to make sure earlier results don't change.
`````

## File: `.github/skills/autozone-ra-upload/scripts/ra_pipeline.py`

<!-- FILE: .github/skills/autozone-ra-upload/scripts/ra_pipeline.py -->
`````python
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
`````

## File: `.github/skills/autozone-ra-upload/scripts/corrections.json`

<!-- FILE: .github/skills/autozone-ra-upload/scripts/corrections.json -->
`````json
{
  "_readme": "Fixes learned from RA upload errors and from the user's decisions. ra_pipeline.py applies them every run. Add a line whenever RA rejects something or the user decides how a case should be handled; keep the 'why' with the date.",

  "container_rename": {
    ", MRSU8352431": "MRSU8352431"
  },

  "mbl_override": {
    "CAJU6569664": "CMDUCHN3843551"
  },

  "drop_containers": {
    "CN9103029": "2026-12-11 RA: 'Container No not exists'. User: not a Topocean shipment, remove it from every file (MBL MAEU277343293)."
  },

  "drop_rows": [
    {"container": "ONEU6452555", "mbl": "ONEYSH6AF2291900", "why": "2026-11-30 same container on two voyages; RA keeps one value per container, user keeps the November voyage ONEYNB6JJF725800"}
  ],

  "date_fix": [
    {"container": "KOCU4168880", "field": "EMPTY RETURN DATE", "from": "11/05/2025", "to": "11/05/2026", "why": "2026-11-30 year typo: discharge 10/21/2026, LFD 11/10/2026"}
  ],

  "no_prefix": [
    {"carrier": "PABV", "mbl_prefix": "SHCS", "why": "2026-08-25 RA rejected PABVSHCS... ('Container No ... is not exists'); RA stores these MBLs without the prefix"}
  ],

  "prefix_confirmed": [
    {"carrier": "PABV", "mbl_prefix": "NGB", "why": "2026-08-25 PABVNGB... accepted by RA"},
    {"carrier": "CMDU", "mbl_prefix": "CHN", "why": "2026-12-11 RA shows CMDUCHN3843551 for CAJU6569664"}
  ],

  "ra_confirmed_lfd": {
    "MRKU3519668": "7/10/2026",
    "TGBU7874765": "7/5/2026",
    "TGHU5201860": "8/4/2026",
    "MRSU6004695": "7/8/2026",
    "CAAU9026685": "7/10/2026"
  }
}
`````
