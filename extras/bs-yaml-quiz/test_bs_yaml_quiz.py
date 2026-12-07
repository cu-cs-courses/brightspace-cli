"""bs-yaml-quiz.py on invented quizzes: YAML to CSV, a CSV back to YAML, and
what it refuses.

    python3 test_bs_yaml_quiz.py

Every quiz here is invented. A real one carries its answer key, and this
repository is public.
"""
import csv, importlib.util, io, pathlib, subprocess, sys, tempfile

HERE = pathlib.Path(__file__).resolve().parent
TOOL = HERE / "bs-yaml-quiz.py"
spec = importlib.util.spec_from_file_location("bq", TOOL)
bq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bq)
tmp = pathlib.Path(tempfile.mkdtemp())
PRE = '<pre style="font-family:monospace;">'
fails = 0


def check(label, good, detail=""):
    global fails
    print(("ok  " if good else "FAIL"), label)
    if not good:
        fails += 1
        if detail:
            print(detail)


def run(*args, ok=True, has=(), lacks=()):
    r = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, cwd=tmp)
    text = r.stdout + r.stderr
    good = (r.returncode == 0) == ok and all(h in text for h in has) and not any(x in text for x in lacks)
    check(" ".join(args) + f" (exit {r.returncode})", good, text)
    return text


def rows(name):
    return list(csv.reader(io.StringIO((tmp / name).read_bytes().decode("utf-8"), newline="")))


def write_csv(name, table, end="\r\n"):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator=end)
    for r in table:
        w.writerow(r + [""] * (5 - len(r)))
    (tmp / name).write_bytes(buf.getvalue().encode("utf-8"))


def yml(name, text):
    (tmp / name).write_text(text)


# --- YAML to CSV: the example ---------------------------------------------------
(tmp / "example.yml").write_text((HERE / "example.yml").read_text())
run("example.yml", has=["wrote example.csv: 5 questions"])
raw = (tmp / "example.csv").read_bytes()
r = rows("example.csv")
check("UTF-8 with no BOM, CRLF and no other line ending",
      not raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\n") == raw.count(b"\r\n") and b"\r\r" not in raw)
check("five cells to every row", all(len(x) == 5 for x in r))
check("a blank row after every question, the last one included",
      sum(1 for x in r if not any(x)) == 5 and not any(r[-1]))
texts = [x for x in r if x[0] == "QuestionText"]
check("every QuestionText carries the HTML marker", all(x[2] == "HTML" for x in texts))
check("a program: &nbsp; for indentation, <br /> between lines, < > & and quotes escaped",
      PRE + "int total = 0;<br />for (int i = 1; i &lt;= 3; i++) {<br />"
      "&nbsp;&nbsp;&nbsp;&nbsp;total += i;<br />}<br />System.out.println(total);</pre>" in texts[0][1],
      texts[0][1])
check("paragraphs around it, with inline Markdown",
      texts[0][1].startswith("<p>You run this:</p>" + PRE)
      and texts[0][1].endswith("</pre><p>What does it print? <em>Write the number.</em></p>"), texts[0][1])
check("a one-line text is one paragraph; code spans escape < > & and leave quotes",
      texts[1][1] == '<p>Why does <code>Object o = "hi";</code> compile?</p>', texts[1][1])
check("a paragraph written over two lines is one line, joined with a space",
      texts[2][1] == "<p>Write a method <code>twice(int n)</code> that gives back <strong>two times</strong> "
                     "<code>n</code>, and show it called once, with what it gives back.</p>", texts[2][1])
check("the short answer: its box, then a row per spelling",
      r[4:7] == [["InputBox", "1", "12", "", ""], ["Answer", "100", "6", "", ""], ["Answer", "100", "six", "", ""]], r[4:7])
check("options in order, weight in the second cell, feedback in the fifth",
      ["Option", "100", "Because every class, String included, is a subclass of Object.", "",
       "A String is an Object, so the assignment needs no conversion."] in r
      and ["Option", "0", "Because Object is an interface that String implements.", "", ""] in r)
check("points default to 1, and a written response's are its own",
      [x[1] for x in r if x[0] == "Points"] == ["1", "1", "10", "1", "1"])
check("a written response's starting text", ["InitialText", "public static int twice(int n) {", "", "", ""] in r)
check("true or false: TRUE earns 100 and FALSE nothing",
      ["TRUE", "100", "", "", ""] in r and ["FALSE", "0", "", "", ""] in r)
check("multi-select: its scoring rule, and options weighted 1 and 0",
      ["Scoring", "RightAnswers", "", "", ""] in r and ["Option", "0", 'int y = "3";', "", ""] in r)

# The brightspace: block is setup-quiz's: the CSV is what the questions make, with or without it.
yml("bare.yml", "questions:\n" + (HERE / "example.yml").read_text().split("\nquestions:\n", 1)[1])
run("bare.yml", has=["wrote bare.csv: 5 questions"])
check("the block changes nothing in the CSV", (tmp / "bare.csv").read_bytes() == raw)

# --- --check ----------------------------------------------------------------------
run("example.yml", "--check", lacks=["missing", "not what"])
(tmp / "example.csv").write_bytes(raw.replace(b"six", b"seven"))
run("example.yml", "--check", ok=False, has=["example.csv: not what example.yml makes"])
(tmp / "example.csv").unlink()
run("example.yml", "--check", ok=False, has=["example.csv: missing"])
run("example.yml")

# --- CSV back to YAML ---------------------------------------------------------------
run("example.csv", ok=False, has=["example.yml exists", "--force"])
run("example.csv", "-o", "back.yml", has=["wrote back.yml: 5 questions", "byte for byte"])
run("back.yml", "-o", "back.csv")
check("the example's CSV, to YAML and back, is the same bytes", (tmp / "back.csv").read_bytes() == raw)
back = (tmp / "back.yml").read_text()
check("a program comes back as a fenced block of real lines",
      "    ```\n    int total = 0;\n    for (int i = 1; i <= 3; i++) {\n        total += i;\n" in back, back)

# Every kind of row D2L's format has, invented, with its quirks: a // comment, a
# regular expression, partial credit, an ID, text without the HTML marker.
everything = [
    ["// questions for a test of every row"],
    ["NewQuestion", "WR"], ["ID", "T-1"], ["Title", "Written"], ["QuestionText", "<p>Explain.</p>", "HTML"],
    ["Points", "5"], ["Difficulty", "3"], ["Image", "images/a.png"], ["InitialText", "Start here"],
    ["AnswerKey", "The key"], ["Hint", "A hint"], ["Feedback", "Afterwards"], [],
    ["NewQuestion", "SA"], ["Title", "Short"], ["QuestionText", "Plain text, no HTML marker"], ["Points", "2"],
    ["InputBox", "3", "60"], ["Answer", "100", "^[0-9]+$", "regexp"], ["Answer", "50", "almost"], [],
    ["NewQuestion", "M"], ["Title", "Matching"], ["QuestionText", "<p>Match them.</p>", "HTML"], ["Points", "2"],
    ["Scoring", "EquallyWeighted"], ["Choice", "1", "one"], ["Choice", "2", "two"],
    ["Match", "2", "deux"], ["Match", "1", "un"], [],
    ["NewQuestion", "O"], ["Title", "Ordering"], ["QuestionText", "<p>In order.</p>", "HTML"], ["Points", "1"],
    ["Scoring", "RightMinusWrong"], ["Item", "first", "NOT HTML", "it comes first"], ["Item", "second"], [],
    ["NewQuestion", "TF"], ["Title", "Weighted"], ["QuestionText", "<p>Is it?</p>", "HTML"], ["Points", "1"],
    ["TRUE", "25", "a quarter"], ["FALSE", "75"], [],
    ["NewQuestion", "MC"], ["Title", "No title box"], ["QuestionText", "<p>Pick.</p>", "HTML"], ["Points", "1"],
    ["Option", "100", "this"], ["Option", "0", "that", "", "not that"], [],
]
write_csv("every.csv", everything)
run("every.csv", has=["wrote every.yml: 6 questions", "row for row", "// comment rows, which are YAML comments now"])
run("every.yml", "-o", "every-back.csv")
check("every kind of row, to YAML and back, is the same rows",
      bq.data_rows((tmp / "every-back.csv").read_text()) == bq.data_rows((tmp / "every.csv").read_text()))
check("the comment row is a YAML comment", "# questions for a test of every row" in (tmp / "every.yml").read_text())
write_csv("every-nc.csv", everything[1:])
run("every-nc.csv", has=["byte for byte"])
write_csv("doubled.csv", everything[1:], end="\r\r\n")
run("doubled.csv", has=["row for row", "lines that end \\r\\r\\n"])

# A program that would not come back the same, a &nbsp; inside a line, stays HTML.
odd = PRE + "a&nbsp;b<br />c</pre>"
write_csv("odd.csv", [["NewQuestion", "SA"], ["QuestionText", "<p>What?</p>" + odd, "HTML"], ["Points", "1"],
                      ["InputBox", "1", "40"], ["Answer", "100", "x"], []])
run("odd.csv", has=["byte for byte"])
check("a program that cannot be a fenced block exactly is a raw HTML block",
      "```{=html}\n    " + odd + "\n    ```" in (tmp / "odd.yml").read_text(), (tmp / "odd.yml").read_text())

# --- every value is the text written --------------------------------------------------
yml("text.yml", "questions:\n- type: SA\n  text: Spell it.\n  points: 25\n  answers:\n"
    "  - 010\n  - 0.10\n  - yes\n  - true\n  - null\n  - ~\n")
run("text.yml")
check("010, 0.10, yes, true, null and ~ stay as written, and points as 25",
      [x[2] for x in rows("text.csv") if x[0] == "Answer"] == ["010", "0.10", "yes", "true", "null", "~"]
      and ["Points", "25", "", "", ""] in rows("text.csv"), rows("text.csv"))

# --- anchors: a list written once ------------------------------------------------------
yml("anchors.yml", "questions:\n"
    "- type: SA\n  text: First.\n  answers: &ce\n  - COMPILE ERROR\n  - COMPILE-ERROR\n"
    "- type: SA\n  text: Second.\n  answers: *ce\n"
    "- type: SA\n  text: Third.\n  answers:\n  - *ce\n  - it does not compile\n"
    "- type: MC\n  text: Fourth.\n  options:\n  - 100: right\n  - &wrong\n    - 0: wrong one\n    - 0: wrong two\n"
    "- type: MC\n  text: Fifth.\n  options:\n  - *wrong\n  - 100: right again\n")
run("anchors.yml")
got = [(x[0], x[1], x[2]) for x in rows("anchors.csv") if x and x[0] in ("Answer", "Option")]
check("an anchored list, whole or as one item among others, is spliced in where it stands",
      got == [("Answer", "100", "COMPILE ERROR"), ("Answer", "100", "COMPILE-ERROR"),
              ("Answer", "100", "COMPILE ERROR"), ("Answer", "100", "COMPILE-ERROR"),
              ("Answer", "100", "COMPILE ERROR"), ("Answer", "100", "COMPILE-ERROR"),
              ("Answer", "100", "it does not compile"),
              ("Option", "100", "right"), ("Option", "0", "wrong one"), ("Option", "0", "wrong two"),
              ("Option", "0", "wrong one"), ("Option", "0", "wrong two"), ("Option", "100", "right again")], got)

# --- MSA: several blanks, written as a short answer with --msa-as-sa ---------------------
MSA = """questions:
- title: Q1 Two names
  type: MSA
  points: 2
  text: |
    You run this:

    ```java
    int x = 1, y = 2;
    x += y;
    ```

    What do the names hold now?
  blanks:
  - prompt: "`x` holds"
    answers:
    - 3
    - three
  - prompt: "`y` holds"
    answers:
    - 100: '^ *2(\\.0+)? *$'
      regexp: true
- type: SA
  text: Plain one.
  answers: [x]
"""
yml("msa.yml", MSA)
run("msa.yml", ok=False, has=["question 1 (Q1 Two names)", "which blank an answer is for", "--msa-as-sa"])
check("without --msa-as-sa no CSV is written", not (tmp / "msa.csv").exists())
run("msa.yml", "--check", ok=False, has=["--msa-as-sa"], lacks=["missing"])
out = run("msa.yml", "--msa-as-sa", has=[
    "wrote msa.csv: 2 questions",
    "question 1 (Q1 Two names): blank 1 of 2 imported",
    "  blank 2, for: `y` holds\n    ^ *2(\\.0+)? *$  [regexp]\n"])
check("the blanks after the first are all that is printed: blank 1's answers are in the CSV",
      "    3\n" not in out and "three" not in out and "blank 1," not in out, out)
r = rows("msa.csv")
check("an MSA question goes in as a short answer", [x[1] for x in r if x[0] == "NewQuestion"] == ["SA", "SA"], r)
qt = [x for x in r if x[0] == "QuestionText"][0]
check("its text keeps every blank's prompt, as a list after the text, in Markdown's HTML",
      qt[2] == "HTML" and qt[1].endswith("<p>What do the names hold now?</p>"
                                         "<ol><li><code>x</code> holds</li><li><code>y</code> holds</li></ol>"), qt)
check("its one box takes the first blank's answers alone, the others printed for by hand",
      r[3:8] == [["Points", "2", "", "", ""], ["InputBox", "1", "40", "", ""],
                 ["Answer", "100", "3", "", ""], ["Answer", "100", "three", "", ""], ["", "", "", "", ""]], r[3:8])
run("msa.yml", "--check", "--msa-as-sa", lacks=["not what", "missing", "Then by hand"])
# What a blank cannot hold, measured 2026-11-24: part credit for one answer, which
# Brightspace turns into the blank's share, and a blank of both answer types.
yml("msa-part.yml", MSA.replace("    - 100: '^ *2(\\.0+)? *$'\n      regexp: true\n", '    - 2\n    - 50: "2.0"\n'))
run("msa-part.yml", "--msa-as-sa", ok=False, has=["blank 2's '2.0' gives part credit", "would count in full"])
yml("msa-mixed.yml", MSA.replace("    - 100: '^ *2(\\.0+)? *$'\n", "    - 2\n    - 100: '^ *2(\\.0+)? *$'\n"))
run("msa-mixed.yml", "--msa-as-sa", ok=False, has=["blank 2 has regular expressions and plain answers both"])
yml("msa-first.yml", MSA.replace('    - three\n', '    - 50: three\n'))
run("msa-first.yml", "--msa-as-sa", ok=False, has=["blank 1's 'three' gives part credit"])
run("example.yml", "--msa-as-sa", lacks=["blank 1 of"])
check("--msa-as-sa changes nothing in a quiz without an MSA question", (tmp / "example.csv").read_bytes() == raw)
run("msa.csv", "-o", "msa-back.yml", has=["byte for byte"])
run("msa-back.yml", "-o", "msa-back.csv")
check("its CSV comes back as a short answer, the prompts a raw HTML block, and the same bytes",
      (tmp / "msa-back.csv").read_bytes() == (tmp / "msa.csv").read_bytes()
      and "type: SA" in (tmp / "msa-back.yml").read_text() and "{=html}" in (tmp / "msa-back.yml").read_text())
yml("msa-html.yml", "questions:\n- type: MSA\n  html: <p>Fill them.</p>\n  blanks:\n"
    "  - prompt: first\n    answers: [a]\n  - prompt: second\n    answers: [b]\n")
run("msa-html.yml", "--msa-as-sa")
check("an MSA question's html: text gets the prompts too",
      ["QuestionText", "<p>Fill them.</p><ol><li>first</li><li>second</li></ol>", "HTML", "", ""]
      in rows("msa-html.csv"), rows("msa-html.csv"))
yml("msa-anchor.yml", "questions:\n- type: SA\n  text: One.\n  answers: &one\n  - 1\n  - one\n"
    "- type: MSA\n  text: Two.\n  blanks:\n  - prompt: a\n    answers: *one\n"
    "  - prompt: b\n    answers:\n    - *one\n    - uno\n")
run("msa-anchor.yml", "--msa-as-sa", has=["  blank 2, for: b\n    1\n    one\n    uno\n"])
check("an anchored list is a blank's answers, whole or spliced in",
      [x[2] for x in rows("msa-anchor.csv") if x[0] == "Answer"] == ["1", "one", "1", "one"],
      rows("msa-anchor.csv"))
write_csv("msa-in.csv", [["NewQuestion", "MSA"], ["QuestionText", "<p>Hi.</p>", "HTML"], []])
run("msa-in.csv", ok=False, has=["question type 'MSA' is not one this tool knows"])

def msa_refuses(name, blanks, says, extra=""):
    yml(name, "questions:\n- type: MSA\n  text: Hi.\n" + extra + blanks)
    run(name, "--msa-as-sa", ok=False, has=[says])

msa_refuses("msa-one.yml", "  blanks:\n  - prompt: p\n    answers: [x]\n", "one blank is a short answer, type: SA")
msa_refuses("msa-none.yml", "", "needs blanks:, two or more")
msa_refuses("msa-bare.yml", "  blanks:\n  - [3, three]\n  - [5, five]\n", "blank 1 is a prompt: and its answers:")
msa_refuses("msa-noans.yml", "  blanks:\n  - prompt: p\n    answers: []\n  - prompt: q\n    answers: [y]\n",
            "blank 1 needs answers")
msa_refuses("msa-empty.yml", "  blanks:\n  - prompt: ''\n    answers: [x]\n  - prompt: q\n    answers: [y]\n",
            "blank 1's prompt is empty")
msa_refuses("msa-answers.yml", "  answers: [x]\n", "where a short answer has answers:")
yml("msa-plain.yml", "questions:\n- type: MSA\n  plain_text: Hi.\n  blanks:\n"
    "  - prompt: p\n    answers: [x]\n  - prompt: q\n    answers: [y]\n")
run("msa-plain.yml", "--msa-as-sa", ok=False, has=["not plain_text:"])

# --- the Markdown it reads -------------------------------------------------------------
md = lambda s: bq.md_html(s, "test")
check("a backslash makes punctuation literal", md(r"\*not emphasis\* and \`no code\`") ==
      "<p>*not emphasis* and `no code`</p>")
check("a longer run of backticks holds a backtick", md("``a`b``") == "<p><code>a`b</code></p>")
check("emphasis inside strong", md("**bold *and em* inside**") == "<p><strong>bold <em>and em</em> inside</strong></p>")
check("a lone asterisk between spaces is an asterisk", md("2 * 3 * 4") == "<p>2 * 3 * 4</p>")
check("an underscore is an underscore", md("snake_case_name") == "<p>snake_case_name</p>")
check("a link", md("[the site](https://example.edu/x)") == '<p><a href="https://example.edu/x">the site</a></p>')
check("HTML and entities pass through", md("a &rarr; <sup>2</sup>") == "<p>a &rarr; <sup>2</sup></p>")
check("a language after the fence makes Brightspace's code block, a bare fence the program to read",
      md("```c\nint x;\n```") == '<pre class="line-numbers d2l-code"><code class="language-c">int x;</code></pre>'
      and md("```\nint x;\n```") == PRE + "int x;</pre>")
check("a fence of four holds a line of three", md("````\n```\n````") == PRE + "```</pre>")
check("a raw block goes in as it stands", md("```{=html}\n<ul><li>one</li></ul>\n```") == "<ul><li>one</li></ul>")
for h in ["<p>Use <code>a &lt; b</code>, <em>not</em> <strong>this</strong>.</p>",
          "<p><a href=\"https://example.edu\">here</a> &mdash; and *stars* and [brackets]</p>",
          PRE + "if (x) {<br />&nbsp;&nbsp;y();<br />}</pre><p>Then?</p>"]:
    back_md = bq.html_md(h)
    check(f"HTML to Markdown and back is the same: {h[:40]}...", back_md is not None and md(back_md) == h, back_md)

# --- Markdown in options, choices and matches ---------------------------------------------
yml("md-options.yml",
    "questions:\n"
    "- type: MS\n  text: Which hold?\n  scoring: RightAnswers\n  options:\n"
    "  - 1: 'uses `a < b` and *not* **this**'\n"
    "  - 0: 2.5 * 2\n"
    "  - 0: 'a literal \\* star'\n"
    "  - 0: a List<Shape> as written\n"
    "- type: M\n  text: Match.\n  choices:\n  - '`List<Shape>`'\n  - plain\n"
    "  matches:\n  - 1: '*a list*'\n  - 2: plain too\n")
run("md-options.yml", has=["wrote md-options.csv: 2 questions"])
r = rows("md-options.csv")
check("an option with Markdown goes in as HTML, the HTML marker in its fourth cell",
      ["Option", "1", "uses <code>a &lt; b</code> and <em>not</em> <strong>this</strong>", "HTML", ""] in r, r)
check("an option without Markdown goes in as it always has, the fourth cell empty",
      ["Option", "0", "2.5 * 2", "", ""] in r, r)
check("a backslash writes a literal star, and the option stays plain",
      ["Option", "0", "a literal * star", "", ""] in r, r)
check("angle brackets outside Markdown stay plain text, as they always were",
      ["Option", "0", "a List<Shape> as written", "", ""] in r, r)
check("a choice and a match take Markdown the same way",
      ["Choice", "1", "<code>List&lt;Shape&gt;</code>", "HTML", ""] in r and ["Choice", "2", "plain", "", ""] in r
      and ["Match", "1", "<em>a list</em>", "HTML", ""] in r and ["Match", "2", "plain too", "", ""] in r, r)
run("md-options.csv", "-o", "md-options-back.yml")
back = (tmp / "md-options-back.yml").read_text()
check("from the CSV, an HTML cell comes back as Markdown",
      "uses `a < b` and *not* **this**" in back and "`List<Shape>`" in back and "*a list*" in back, back)
run("md-options-back.yml", "-o", "md-options-back.csv")
check("and that YAML makes the same rows",
      bq.data_rows((tmp / "md-options-back.csv").read_text()) == bq.data_rows((tmp / "md-options.csv").read_text()))
write_csv("star.csv", [["NewQuestion", "MC"], ["QuestionText", "<p>Pick.</p>", "HTML"], ["Points", "1"],
                       ["Option", "100", "*stars*"], ["Option", "0", "List<Shape>"], []])
run("star.csv", has=["wrote star.yml: 1 questions"])
star = (tmp / "star.yml").read_text()
check("a plain cell that would read as Markdown is escaped on the way back", "\\*stars\\*" in star, star)
check("a plain cell with angle brackets comes back as written", "List<Shape>" in star, star)
write_csv("raw.csv", [["NewQuestion", "MC"], ["QuestionText", "<p>Pick.</p>", "HTML"], ["Points", "1"],
                      ["Option", "100", "<b>raw</b>", "HTML"], []])
run("raw.csv", ok=False, has=["cannot be written as Markdown"])
write_csv("marker.csv", [["NewQuestion", "MC"], ["QuestionText", "<p>Pick.</p>", "HTML"], ["Points", "1"],
                         ["Option", "100", "x", "NOT HTML"], []])
run("marker.csv", ok=False, has=["fourth cell is HTML or nothing"])

# --- shuffled options: the editor's, never the CSV's -------------------------------------
SHUF = ("questions:\n- title: One\n  type: MC\n  text: Pick.\n  options:\n  - 100: a\n  - 0: b\n"
        "- title: Two\n  type: MS\n  text: Pick.\n  options:\n  - 1: a\n  - 0: b\n"
        "- title: Three\n  type: MC\n  shuffle: false\n  text: Pick.\n  options:\n  - 0: '1'\n  - 100: '2'\n"
        "- title: Four\n  type: SA\n  text: Say.\n  answers: [x]\n")
yml("shuf.yml", SHUF)
run("shuf.yml", has=["Randomize answer order on each of\n  One\n  Two\n"], lacks=["  Three"])
yml("plain.yml", SHUF.replace("  shuffle: false\n", ""))
run("plain.yml")
check("shuffle never reaches the CSV", (tmp / "shuf.csv").read_bytes() == (tmp / "plain.csv").read_bytes())
check("shuffled: every MC and MS question, on unless it says shuffle: false",
      bq.shuffled(bq.load(SHUF), "x") == [(1, "One", True), (2, "Two", True), (3, "Three", False)],
      bq.shuffled(bq.load(SHUF), "x"))
# --- attachments on a written response: the editor's, never the CSV's ---------------------
ATT = ("questions:\n- title: Essay\n  type: WR\n  attachments: true\n  text: Write.\n"
       "- title: Note\n  type: WR\n  text: Write.\n"
       "- title: Pick\n  type: MC\n  text: Pick.\n  options:\n  - 100: a\n  - 0: b\n")
yml("att.yml", ATT)
run("att.yml", has=["Allow learners to insert images and add attachments on each of\n  Essay\n"], lacks=["  Note\n"])
yml("noatt.yml", ATT.replace("  attachments: true\n", ""))
run("noatt.yml", lacks=["attachments on each of"])
check("attachments never reach the CSV", (tmp / "att.csv").read_bytes() == (tmp / "noatt.csv").read_bytes())
check("attached: every WR question, off unless it says attachments: true",
      bq.attached(bq.load(ATT), "x") == [(1, "Essay", True), (2, "Note", False)], bq.attached(bq.load(ATT), "x"))
yml("badatt.yml", ATT.replace("attachments: true", "attachments: maybe"))
run("badatt.yml", ok=False, has=["attachments is true or false"])
yml("mcatt.yml", ATT.replace("  type: MC\n", "  type: MC\n  attachments: true\n"))
run("mcatt.yml", ok=False)
check("an untitled question is named by its number",
      bq.shuffle_steps(bq.load(SHUF.replace("- title: One\n  type", "- type")), "x")[1] == "  question 1")
# --- bonus questions: the quiz's, never the CSV's ------------------------------------------
BON = ("questions:\n- title: Main\n  type: SA\n  points: 2\n  text: Say.\n  answers: [x]\n"
       "- title: Extra\n  type: MC\n  bonus: true\n  text: Pick.\n  options:\n  - 100: a\n  - 0: b\n")
yml("bon.yml", BON)
run("bon.yml")
yml("nobon.yml", BON.replace("  bonus: true\n", ""))
run("nobon.yml")
check("bonus never reaches the CSV", (tmp / "bon.csv").read_bytes() == (tmp / "nobon.csv").read_bytes())
check("bonuses: every question, off unless it says bonus: true",
      bq.bonuses(bq.load(BON), "x") == [(1, "Main", False), (2, "Extra", True)], bq.bonuses(bq.load(BON), "x"))
yml("badbon.yml", BON.replace("bonus: true", "bonus: maybe"))
run("badbon.yml", ok=False, has=["bonus is true or false"])
yml("all-off.yml", SHUF.replace("  type: MC\n  text", "  type: MC\n  shuffle: false\n  text")
                       .replace("  type: MS\n", "  type: MS\n  shuffle: no\n"))
run("all-off.yml", lacks=["Randomize"])

# --- a written response's box size: the editor's, never the CSV's ---------------------------
SIZE = ("questions:\n- title: Essay\n  type: WR\n  size: essay\n  text: Write.\n"
        "- title: Note\n  type: WR\n  size: Sentence\n  text: Write.\n"
        "- title: Plain\n  type: WR\n  text: Write.\n")
yml("size.yml", SIZE)
run("size.yml", has=["Custom Response Box Size on each of\n  Essay: essay\n  Note: sentence\n"], lacks=["  Plain"])
yml("nosize.yml", SIZE.replace("  size: essay\n", "").replace("  size: Sentence\n", ""))
run("nosize.yml", lacks=["Custom Response Box Size"])
check("size never reaches the CSV", (tmp / "size.csv").read_bytes() == (tmp / "nosize.csv").read_bytes())
check("sized: the WR questions that say size, as rows",
      bq.sized(bq.load(SIZE), "x") == [(1, "Essay", "30"), (2, "Note", "5")], bq.sized(bq.load(SIZE), "x"))
yml("badsize.yml", SIZE.replace("size: essay", "size: huge"))
run("badsize.yml", ok=False, has=["size is sentence, paragraph or essay"])
yml("sasize.yml", "questions:\n- type: SA\n  size: essay\n  text: x\n  answers: [x]\n")
run("sasize.yml", ok=False)

# --- a fence naming its language: Brightspace's own code block, copyable -------------------
CODE = ("questions:\n- title: Copy\n  type: WR\n  text: |\n    Copy:\n\n    ```python\n"
        "    def f(x):\n        if x < 3:\n            return \"a & b\"\n    ```\n")
html_ = bq.md_html(bq.load(CODE)["questions"][0]["text"], "x")
check("a fence naming its language is Brightspace's code block, real spaces, one line",
      html_ == ('<p>Copy:</p><pre class="line-numbers d2l-code"><code class="language-python">def f(x):&#10;'
                '    if x &lt; 3:&#10;        return "a &amp; b"</code></pre>'), html_)
check("py is python", 'class="language-python"' in bq.md_html("```py\nx = 1\n```", "x"))
check("a bare fence is the program to read, as before",
      bq.md_html("```\n  x\n```", "x") == bq.PRE + "&nbsp;&nbsp;x</pre>")
yml("code.yml", CODE)
run("code.yml")
(tmp / "code-back.csv").write_bytes((tmp / "code.csv").read_bytes())
run("code-back.csv", has=["byte for byte"])
check("back from the CSV, the fence names its language again",
      "```python\n" in (tmp / "code-back.yml").read_text())

# --- what it refuses ----------------------------------------------------------------------
def refuses(name, text, says):
    yml(name, text)
    run(name, ok=False, has=[says])

refuses("tab.yml", "questions:\n- type: SA\n  text: |\n    ```\n    \tx\n    ```\n  answers: [x]\n", "holds a tab")
refuses("key.yml", "questions:\n- type: SA\n  text: Hi.\n  answer: x\n", "a SA question has no answer")
refuses("shuffle.yml", "questions:\n- type: MC\n  shuffle: maybe\n  text: Hi.\n  options:\n  - 100: a\n",
        "shuffle is true or false, not 'maybe'")
refuses("shuffle-sa.yml", "questions:\n- type: SA\n  shuffle: true\n  text: Hi.\n  answers: [x]\n",
        "a SA question has no shuffle")
refuses("type.yml", "questions:\n- text: Hi.\n  answers: [x]\n", "type is one of")
refuses("none.yml", "questions:\n- type: SA\n  text: Hi.\n", "needs answers")
refuses("weight.yml", "questions:\n- type: MC\n  text: Hi.\n  options:\n  - just text\n", "is `- <weight>: <text>`")
refuses("both.yml", "questions:\n- type: SA\n  text: Hi.\n  html: <p>Hi.</p>\n  answers: [x]\n",
        "one of text, html and plain_text")
refuses("fence.yml", "questions:\n- type: SA\n  text: |\n    ```\n    never closed\n  answers: [x]\n", "never closed")
refuses("lines.yml", "questions:\n- type: SA\n  text: Hi.\n  answers:\n  - |\n    two\n    lines\n", "is one line")
refuses("top.yml", "- type: SA\n", "a quiz file is `questions:`")
refuses("other.yml", "quiz:\n  name: Quiz 4\nquestions:\n- type: SA\n  text: Hi.\n  answers: [x]\n",
        "a quiz file is `questions:`")
refuses("list.yml", "brightspace:\n- Quiz 4\nquestions:\n- type: SA\n  text: Hi.\n  answers: [x]\n",
        "`brightspace:` is a block of `key: value` lines")
refuses("nested.yml", "brightspace:\n  name:\n    first: Quiz\nquestions:\n- type: SA\n  text: Hi.\n  answers: [x]\n",
        "each value text")
refuses("listed.yml", "brightspace:\n  name: [Quiz, 4]\nquestions:\n- type: SA\n  text: Hi.\n  answers: [x]\n",
        "but lockdown_domains, monitor_steps and face_detection, which may be lists")
yml("steps.yml", "brightspace:\n  name: Quiz 4\n  monitor_steps:\n  - instructions\n  - environment\n"
                "  face_detection: [notify]\nquestions:\n- type: SA\n  text: Hi.\n  answers: [x]\n")
run("steps.yml", has=["wrote"])
yml("sites.yml", "brightspace:\n  name: Quiz 4\n  lockdown_domains:\n  - a.org\n  - b.edu\n"
                "questions:\n- type: SA\n  text: Hi.\n  answers: [x]\n")
run("sites.yml", has=["wrote"])
write_csv("unknown.csv", [["NewQuestion", "SA"], ["QuestionText", "<p>Hi.</p>", "HTML"], ["Bogus", "1"], []])
run("unknown.csv", ok=False, has=["a 'Bogus' row is not one this tool knows"])

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
