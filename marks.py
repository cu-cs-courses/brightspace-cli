"""The marks file: feedback for a whole class, written as one Markdown file.

`brightspace.py feedback` posts it, and any script of yours can read it too, by
importing this. The file is your own notes, then a `## Feedback` heading, then
a `### Name — NN` section per student, NN being the mark out of 100:

    Notes to myself. Never sent.

    ## Common notes

    ### {{off-by-one}}

    Your loop stops one short: `i < n` visits `0` through `n-1`.

    ## Feedback

    ### Rita Solberg — 92

    Clear and well tested.

    ### Tomas Weber — 70

    {{off-by-one}}

    Otherwise fine.

A common note is written once and reaches every student whose section names it.
Two optional headings: `## Marks`, a table whose last cell in each row is the
mark in bold, checked against the headings; and `## Header`, the line every
student's text opens with, in place of the default one.

**A batch with nothing to grade writes `### Name` and no number.** A practice
exam, a dry run, a round of comments on work in progress: the feedback is worth
delivering and there is no mark, and inventing one so the file parses would be
read by a student as a grade. The file is then all-unmarked, and the tools that
exist to move numbers refuse it rather than making one up.

Nothing here sends anything, and nothing here holds student data: the file
lives where you grade, outside any repository, and arrives as a path. Standard
library only.
"""

import re
import sys
from string import Formatter

SECTION = re.compile(r"^## Feedback\s*$(.*?)(?=^## |\Z)", re.M | re.S)
ENTRY = re.compile(r"^### (.+?)(?: — (\d+))?\s*$(.*?)(?=^### |\Z)", re.M | re.S)
TABLE = re.compile(r"^## Marks\s*$(.*?)(?=^## |\Z)", re.M | re.S)
ROW = re.compile(r"^\|\s*([^|]+?)\s*\|(?:.*\|)?\s*\*\*(\d+)\*\*\s*\|\s*$", re.M)

COMMON = re.compile(r"^## Common notes\s*$(.*?)(?=^## |\Z)", re.M | re.S)
NOTE = re.compile(r"^### \{\{([a-z0-9-]+)\}\}\s*$(.*?)(?=^### |\Z)", re.M | re.S)
MARKER = re.compile(r"^\{\{([a-z0-9-]+)\}\}[ \t]*$", re.M)


def common_notes(text):
    """The reusable blocks under `## Common notes`, keyed by their slug."""
    section = COMMON.search(text)
    if not section:
        return {}
    return {key: body.strip("\n") for key, body in NOTE.findall(section.group(1))}


def sections(path, expand=True):
    """Every student-facing section, as (name, mark, body).

    The mark is `None` for a heading written as `### Name` with no number, which
    is how an ungraded batch is delivered. A file is all-marked or all-unmarked:
    one bare heading among marked ones is a forgotten `— 85` far more often than
    it is a deliberate exemption, and the cost of guessing wrong is a student
    told they have no grade when they have one.

    Only what is under `## Feedback` and above the next `## `. Rubrics, a tally,
    notes on what the class got wrong: keep them in the same file and they stay
    yours.

    One exception, and it still reaches students only through a section that
    names it: a `## Common notes` block defined as `### {{slug}}` is substituted
    into any student whose section holds a line reading just `{{slug}}`. It is
    for the explanation half the class needs word for word, so that improving
    the wording improves every copy.

    Pass `expand=False` to get the bodies with their `{{slug}}` lines still in
    them, which is the only way to see which student needed which block — by
    the time they are spliced in, that is no longer written down anywhere.
    """
    text = path.read_text(encoding="utf-8")
    section = SECTION.search(text)
    if not section:
        sys.exit(f"{path.name} has no '## Feedback' heading.")
    notes = common_notes(text)

    def splice(who, body):
        # A slug nothing defines stops the run. Left alone it would reach a
        # student as literal braces, which is the one failure worth being loud
        # about: the text is already correct everywhere else.
        def one(marker):
            if marker.group(1) not in notes:
                sys.exit(f"{path.name}: {who}'s feedback names {marker.group(0)}, "
                         "which nothing under '## Common notes' defines.")
            return notes[marker.group(1)]
        return MARKER.sub(one, body)

    out = [(name, int(mark) if mark else None,
            splice(name, body) if expand else body)
           for name, mark, body in ENTRY.findall(section.group(1))]
    if not out:
        sys.exit(f"no '### Name' sections under '## Feedback' in {path.name}.\n"
                 "A heading is '### Name — 85', or '### Name' alone for a batch "
                 "with no marks.")

    bare = [name for name, mark, _ in out if mark is None]
    if bare and len(bare) != len(out):
        sys.exit(f"{path.name}: {len(bare)} of {len(out)} headings under "
                 f"'## Feedback' carry no mark: {', '.join(sorted(bare))}.\n"
                 "A forgotten '— 85' looks exactly like this, and sending one "
                 "student 'not marked' inside a graded batch is worse than "
                 "stopping. Give them a mark, or take the marks off all of them "
                 "if nothing here is graded.")
    return out


def note_usage(path):
    """Each common note, and how many students' sections name it.

    The count is free: a note is named in a student's section exactly when their
    work had that problem, so grading has already recorded it and this only adds
    it up. Returns the blocks, the counts keyed the same way, and how many
    students were graded.
    """
    notes = common_notes(path.read_text(encoding="utf-8"))
    counts = dict.fromkeys(notes, 0)
    rows = sections(path, expand=False)
    for name, _mark, body in rows:
        named = set(MARKER.findall(body))
        for slug in named:
            if slug not in notes:
                sys.exit(f"{path.name}: {name}'s feedback names {{{{{slug}}}}}, "
                         "which nothing under '## Common notes' defines.")
            counts[slug] += 1
    return notes, counts, len(rows)


def read_marks(path):
    """Name to mark out of 100, cross-checked against the `## Marks` table.

    The table is the tally you keep while grading and the headings are what the
    student is told, so the two disagreeing means one of them is a typo — and
    which one it is cannot be guessed from here.
    """
    rows = sections(path)
    if all(mark is None for _, mark, _ in rows):
        sys.exit(f"{path.name} has no marks in it — every heading under "
                 "'## Feedback' is a bare '### Name'.\n"
                 "That is an ungraded batch: its feedback can be sent, and there "
                 "are no marks to read. If it should have marks, they go in "
                 "the headings.")
    marks = {name: mark for name, mark, _ in rows}

    table = TABLE.search(path.read_text(encoding="utf-8"))
    if table:
        listed = {name: int(total) for name, total in ROW.findall(table.group(1))}
        disagree = [(n, listed[n], marks[n]) for n in listed.keys() & marks.keys()
                    if listed[n] != marks[n]]
        if disagree:
            sys.exit(f"{path.name}: the Marks table and the Feedback headings "
                     "disagree, so one of them is a typo:\n" +
                     "\n".join(f"  {n}: table says {t}, heading says {h}"
                               for n, t, h in sorted(disagree)))
        for name in sorted(listed.keys() - marks.keys()):
            print(f"  note: {name} is in the Marks table but has no Feedback section")

    return marks


# ----------------------------------------------------------- shaping a message

HEADING = re.compile(r"^## Header\s*$(.*?)(?=^## |\Z)", re.M | re.S)

DEFAULT_HEADER = ("**{name}: {label} — {mark}/100**"
                  "  (recorded in Brightspace as {scaled}/{scale})")
DEFAULT_UNMARKED_HEADER = "**{name} — {label}**"

FIELDS = {"name", "label", "mark", "scale", "scaled"}
UNMARKED_FIELDS = {"name", "label"}


def header_template(path, graded):
    """The opening line, from the file's own `## Header` where it has one.

    A batch that is not an assignment wants to say something else at the top,
    and what it says is editorial — so it belongs in the file being sent and not
    in this module, where changing it is a code edit and every course gets it at
    once. The defaults cover the case the tool was built for.
    """
    found = HEADING.search(path.read_text(encoding="utf-8"))
    if not (found and found.group(1).strip()):
        return DEFAULT_HEADER if graded else DEFAULT_UNMARKED_HEADER

    template = found.group(1).strip()
    allowed = FIELDS if graded else UNMARKED_FIELDS
    named = {f for _, f, _, _ in Formatter().parse(template) if f}
    if named - allowed:
        sys.exit(f"{path.name}: the '## Header' line names "
                 f"{', '.join('{%s}' % f for f in sorted(named - allowed))}, "
                 f"which this batch has no value for. It can name "
                 f"{', '.join('{%s}' % f for f in sorted(allowed))}." +
                 ("" if graded else "\nThe headings under '## Feedback' carry "
                  "no marks, so there is no number to put in it."))
    return template


def header(template, name, label, mark, scale):
    """The line every message opens with.

    Addressing someone by name in feedback only they can see is slightly
    redundant, and that is the point: a message that lands on the wrong person
    announces itself. Nothing else catches a wrong id.
    """
    fields = {"name": name, "label": label}
    if mark is not None:
        fields |= {"mark": mark, "scale": scale, "scaled": mark / (100 / scale)}
    return template.format(**fields)


def blocks(body):
    """The message as a list of paragraphs, with fenced code kept whole.

    Splitting on the fence first is what stops a blank line *inside* a code
    block being read as a paragraph break. Purely structural — it rewrites no
    text, so it is safe to split an already-formatted message with it.
    """
    out = []
    for i, part in enumerate(re.split(r"(^```.*?^```)", body, flags=re.M | re.S)):
        if i % 2:
            out.append(part.strip())
        else:
            out += [p.strip("\n") for p in part.split("\n\n") if p.strip()]
    return out


ITEM = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+")


def unwrap(paragraph):
    """One paragraph with its line breaks removed — except a list's.

    A hard-wrapped paragraph has to become one line, or a page that keeps line
    breaks wraps it twice, once to the fill column it was written at and once to
    the window. But a
    bullet list is not hard-wrapped prose: joined, it arrives as
    "Where the points went: - shout — 20 of 40" on a single line. So a line
    that opens a list item starts a new output line, and anything after it is
    that item's continuation and still gets unwrapped.
    """
    items = []
    for line in paragraph.split("\n"):
        if ITEM.match(line) or not items:
            items.append(line)
        else:
            items[-1] += f" {line}"
    return "\n".join(" ".join(item.split()) for item in items)


def tidy(body):
    """Unwrap hard-wrapped prose, for a page that wraps to the reader's window."""
    return "\n\n".join(p if p.startswith("```") else unwrap(p)
                       for p in blocks(body))
