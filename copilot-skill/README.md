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
