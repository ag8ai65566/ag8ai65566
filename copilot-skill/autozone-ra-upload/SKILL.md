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
