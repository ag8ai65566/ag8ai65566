#!/usr/bin/env python3
"""Bundle the skill into one Markdown file for assistants that accept only
single-file attachments (no zip). Run from this folder:

    python make_all_in_one.py

Writes AutoZone-RA-skill-all-in-one.md. The bundle carries an unpack snippet
so the receiving assistant recreates every file byte for byte instead of
retyping a 1,000-line program."""
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = [
    ("README.md", HERE / "README.md", "markdown"),
    (".github/skills/autozone-ra-upload/SKILL.md", HERE / "autozone-ra-upload" / "SKILL.md", "markdown"),
    (".github/skills/autozone-ra-upload/scripts/ra_pipeline.py", HERE / "autozone-ra-upload" / "scripts" / "ra_pipeline.py", "python"),
    (".github/skills/autozone-ra-upload/scripts/corrections.json", HERE / "autozone-ra-upload" / "scripts" / "corrections.json", "json"),
]
FENCE = "`````"     # five backticks: never used inside the bundled files

UNPACK = r'''import re, sys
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
print(n, "files")'''


def main():
    parts = [
        "# AutoZone RA Upload skill - all in one file",
        "",
        "This single file bundles the complete skill for assistants that cannot open a zip.",
        "It contains four files. **Do not retype them; unpack them** so the program is copied exactly.",
        "",
        "## How to unpack (for the assistant)",
        "",
        "1. Save the snippet below as `unpack.py` in the working folder.",
        "2. Run `python unpack.py AutoZone-RA-skill-all-in-one.md` (use the path where this file is saved).",
        "3. It creates `README.md` and `.github/skills/autozone-ra-upload/` (SKILL.md, scripts/ra_pipeline.py, scripts/corrections.json).",
        "4. Create empty folders `inbox/` and `runs/`, then run "
        "`python .github/skills/autozone-ra-upload/scripts/ra_pipeline.py selftest` (needs `pip install openpyxl`).",
        "",
        "If you cannot run commands, read README.md and SKILL.md below and follow them as far as you can; "
        "tell the user that the checks need Python to run reliably.",
        "",
        "```python",
        UNPACK,
        "```",
        "",
    ]
    for rel, path, lang in FILES:
        text = path.read_text(encoding="utf-8")
        assert FENCE not in text, rel
        assert text.endswith("\n") and not text.endswith("\n\n"), rel
        parts += ["## File: `%s`" % rel, "", "<!-- FILE: %s -->" % rel, FENCE + lang, text.rstrip("\n"), FENCE, ""]
    out = HERE / "AutoZone-RA-skill-all-in-one.md"
    out.write_text("\n".join(parts), encoding="utf-8", newline="\n")
    print("wrote", out, out.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
