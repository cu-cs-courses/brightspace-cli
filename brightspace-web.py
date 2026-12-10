#!/usr/bin/env python3
"""A web page for brightspace.py, for whoever would rather not type its commands.
Four tabs, under a header that says whose session it acts as:

    Checklists    a checklist, the same in several courses at once: its name,
                  and items in Markdown with their due dates, filled in from
                  the newest checklist in those courses to start from
    Quizzes       making a quiz, in its course or in a shell to copy into
                  several sections, copying it, and each course's quiz defaults
    Journal       each course's Journal folder by day: every student's entries
                  for a day on one page
    Announcements a course's announcements, five at a time, each deleted by a
                  button; a new one from Markdown, now or at a time

Each button runs the command the page shows, and prints what it printed.
Making a quiz and comparing it with Brightspace run as jobs, each on a page of
its own that shows what it has printed so far until it ends: from its file a
quiz goes in whole, bs-drive driving a headless Chromium on its pages for what
the API cannot do, which takes minutes.

    ./brightspace-web.py                          on your own machine, as you
    ./brightspace-web.py --access web.ini         behind Cloudflare Access, as whoever signed in

The page is a way to fill in a command and not a second copy of one, so it
checks and refuses exactly what the command does.

**On your own machine** it acts as you: the session `brightspace.py session`
took, your courses file and your quiz defaults. It opens itself in your
browser.

**Behind Cloudflare Access** it acts as one of the sessions in the keepalive
file, each with its own courses file and quiz defaults, and each person Access
lets in picks among those web.ini gives them:

    [access]
    team = yourteam.cloudflareaccess.com   # the team domain, from Zero Trust
    aud = 4714c1a2...                      # the application's Audience (AUD) tag
    host = brightspace.example.edu         # the hostname Access protects

    [session ada]                          # a [name] in the keepalive file
    courses = ~/.config/brightspace/courses.ini
    defaults = ~/.config/brightspace/quiz-defaults.yml   # quiz-defaults-ada.yml beside this file if left out
    owner = Ada Lovelace                   # the header's name for its owner, if not Brightspace's

    [user ada@example.edu]
    sessions = ada, bob                    # the ones they may act as, the first where they start

Access puts a signed token on every request it lets through, and this checks
that token itself -- signature, audience, issuer, expiry -- before it acts as
anyone. A header alone proves nothing, since anything on the same machine can
send one. Until web.ini says which Access application to trust, it refuses
everything.

Either way it listens on 127.0.0.1 only, answers only a request addressed to
the name it serves, and every form carries a token made when it starts, so a
page you visit elsewhere cannot press its buttons for you. Ctrl-C stops it.
"""

import argparse
import base64
import concurrent.futures
import hashlib
import hmac
import datetime as dt
import html
import html.parser
import http.server
import itertools
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import brightspace as B  # noqa: E402

TOKEN = secrets.token_urlsafe(24)
# SHA-256's DigestInfo prefix, which an RS256 signature carries before the digest.
SHA256_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class Refused(Exception):
    pass


# --- who is asking ---------------------------------------------------------------

def b64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verified_claims(token, keys, aud, issuer, now=None):
    """A Cloudflare Access token's claims, once its RS256 signature checks out
    against keys {kid: (n, e)}, it is for aud, from issuer, and current."""
    try:
        head64, body64, sig64 = token.split(".")
        head, claims = json.loads(b64url(head64)), json.loads(b64url(body64))
        sig = b64url(sig64)
    except (ValueError, TypeError):
        raise Refused("not a token")
    if head.get("alg") != "RS256" or head.get("kid") not in keys:
        raise Refused("not signed by a key Access publishes")
    n, e = keys[head["kid"]]
    size = (n.bit_length() + 7) // 8
    if len(sig) != size:
        raise Refused("not signed by a key Access publishes")
    digest = hashlib.sha256(f"{head64}.{body64}".encode()).digest()
    want = b"\x00\x01" + b"\xff" * (size - 3 - len(SHA256_INFO) - len(digest)) + b"\x00" + SHA256_INFO + digest
    if not hmac.compare_digest(pow(int.from_bytes(sig, "big"), e, n).to_bytes(size, "big"), want):
        raise Refused("its signature does not check out")
    now = time.time() if now is None else now
    if not (isinstance(claims.get("exp"), (int, float)) and claims["exp"] > now):
        raise Refused("it has expired; reload the page")
    if claims.get("nbf", 0) > now + 60:
        raise Refused("it is not valid yet")
    auds = claims.get("aud")
    if aud not in ([auds] if isinstance(auds, str) else auds or []):
        raise Refused("it is for another application")
    if claims.get("iss") != issuer:
        raise Refused("it is from another issuer")
    return claims


class Access:
    """web.ini: which Access application to trust, the sessions the page can act
    as, and who may use the page as which of them."""

    def __init__(self, path):
        self.path = pathlib.Path(path).expanduser()
        self.keys, self.fetched, self.lock = {}, 0.0, threading.Lock()
        self.users, self.sessions, self.problem = {}, {}, None
        conf = dict(B.read_ini(self.path))
        top = conf.get("access", {})
        self.team, self.aud, self.host = top.get("team", ""), top.get("aud", ""), top.get("host", "")
        self.certs = top.get("certs") or f"https://{self.team}/cdn-cgi/access/certs"
        for section, keys in conf.items():
            if section.startswith("session "):
                name = section[8:].strip()
                if not keys.get("courses"):
                    raise B.Failed(f"{self.path}, [{section}]: a session needs courses, the file its labels are in")
                self.sessions[name] = self.profile(name, keys["courses"], keys.get("defaults"), keys.get("owner"))
        for section, keys in conf.items():
            if not section.startswith("user "):
                continue
            email = section[5:].strip().lower()
            if keys.get("sessions"):
                names = [x for x in re.split(r"[\s,]+", keys["sessions"]) if x]
            elif keys.get("session") and keys.get("courses"):
                # web.ini's first form: one session each, its courses beside it.
                names = [keys["session"]]
                self.sessions.setdefault(keys["session"], self.profile(keys["session"], keys["courses"], None))
            else:
                raise B.Failed(f"{self.path}, [{section}]: a user needs sessions, the [session NAME]s they may "
                               "act as, theirs first")
            unknown = [n for n in names if n not in self.sessions]
            if unknown:
                raise B.Failed(f"{self.path}, [{section}]: there is no [session {unknown[0]}] for it to act as")
            self.users[email] = names
        if not (self.team and self.aud and self.host):
            self.problem = (f"{self.path} does not yet say which Access application to trust: "
                            "its [access] needs team, aud and host")

    def profile(self, name, courses, defaults, owner=None):
        """A session the page can act as: its name in the keepalive file, its
        courses file, its quiz defaults, by default a file of its own, and what
        the header calls its owner, by default the name Brightspace has."""
        return {"name": name, "session": name, "owner": owner, "courses": B.file_path(self.path, courses),
                "defaults": (B.file_path(self.path, defaults) if defaults
                             else self.path.resolve().parent / f"quiz-defaults-{name}.yml")}

    def key_set(self, refresh=False):
        """{kid: (n, e)} from Access's published keys, fetched again at most every
        ten minutes, or sooner once, when a token names a key not yet seen."""
        with self.lock:
            if refresh or not self.keys or time.time() - self.fetched > 3600:
                if not self.keys or time.time() - self.fetched > 600:
                    with urllib.request.urlopen(self.certs, timeout=10) as r:
                        published = json.load(r)
                    self.keys = {k["kid"]: (int.from_bytes(b64url(k["n"]), "big"), int.from_bytes(b64url(k["e"]), "big"))
                                 for k in published.get("keys", []) if k.get("kty") == "RSA"}
                    self.fetched = time.time()
            return self.keys

    def who(self, headers):
        """(email, the sessions they may act as) for a request, or Refused."""
        if self.problem:
            raise Refused(self.problem)
        token = headers.get("Cf-Access-Jwt-Assertion")
        if not token:
            raise Refused("this page is only reached through Cloudflare Access")
        issuer = f"https://{self.team}"
        try:
            claims = verified_claims(token, self.key_set(), self.aud, issuer)
        except Refused as e:
            if "key" not in str(e):
                raise
            claims = verified_claims(token, self.key_set(refresh=True), self.aud, issuer)
        email = str(claims.get("email", "")).lower()
        if email not in self.users:
            raise Refused(f"you signed in as {email or 'nobody'}, who is not listed in {self.path}")
        return email, [self.sessions[n] for n in self.users[email]]


# On one's own machine: the session `brightspace.py session` took, and the
# courses file and quiz defaults the command finds by itself.
YOU = {"name": "you", "session": None, "owner": None, "courses": None, "defaults": None}


# --- what the page shows ----------------------------------------------------------

STYLE = """<style>
:root { --bg: #fbfbf9; --fg: #1f1f1f; --muted: #666; --line: #d8d8d2; --box: #fff;
        --ok: #1d6b36; --bad: #a12a1f; --accent: #2d4f8a; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #17181a; --fg: #e8e8e6; --muted: #a2a2a0; --line: #36383b; --box: #1f2023;
          --ok: #6fcf8b; --bad: #f08a7e; --accent: #8fb0ea; } }
body { background: var(--bg); color: var(--fg); margin: 0;
       font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 48rem; margin: 0 auto; padding: 1.5rem 1rem 3rem; }
h1 { font-size: 1.4rem; margin: 0 0 .5rem; }
.as { display: flex; gap: .5rem; align-items: center; flex-wrap: wrap; margin: 0 0 .25rem; }
.as select { width: auto; }
.row { display: flex; gap: .5rem; align-items: center; flex-wrap: wrap; margin: .3rem 0 .6rem; }
.who { color: var(--muted); margin: 0 0 1.5rem; }
fieldset { border: 1px solid var(--line); border-radius: 8px; background: var(--box);
           margin: 0 0 1rem; padding: .75rem 1rem 1rem; min-width: 0; }
legend { font-weight: 600; padding: 0 .3rem; }
.hint { color: var(--muted); font-size: .9rem; margin: .1rem 0 .6rem; }
label { display: block; margin: .3rem 0; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(10.5rem, 1fr)); gap: .25rem 1rem; }
.grid label { font-size: .9rem; color: var(--muted); }
.grid input, .grid select { margin-top: .15rem; color: var(--fg); font-size: 1rem; }
.name { color: var(--muted); font-size: .9rem; }
select, input[type=text], input[type=date], textarea { font: inherit; padding: .35rem .5rem;
  border: 1px solid var(--line); border-radius: 6px; background: var(--bg); color: var(--fg); width: 100%;
  box-sizing: border-box; }
textarea { font: .85rem/1.4 ui-monospace, "SF Mono", Menlo, Consolas, monospace; margin-top: .3rem; resize: vertical; }
::placeholder { color: var(--muted); opacity: .75; }
input[type=radio], input[type=checkbox] { margin-right: .35rem; }
h2.part { font-size: 1.15rem; margin: 2.5rem 0 .5rem; padding-top: 1.25rem; border-top: 1px solid var(--line); }
details { margin: 1rem 0 0; }
summary { cursor: pointer; color: var(--accent); }
.buttons { display: flex; gap: .75rem; flex-wrap: wrap; margin-top: 1rem; }
button { font: inherit; padding: .5rem 1.1rem; border-radius: 6px; border: 1px solid var(--accent);
         cursor: pointer; background: var(--box); color: var(--accent); }
button.go { background: var(--accent); color: var(--bg); }
.result { margin-top: 1.5rem; }
.result h2 { font-size: 1.1rem; margin: 0 0 .5rem; }
.ok { color: var(--ok); } .bad { color: var(--bad); }
pre { background: var(--box); border: 1px solid var(--line); border-radius: 8px; padding: .75rem 1rem;
      overflow-x: auto; font-size: .85rem; line-height: 1.4; white-space: pre-wrap; }
code { font-size: .9em; }
table { border-collapse: collapse; width: 100%; font-size: .9rem; margin: .5rem 0 1rem; }
td { border-top: 1px solid var(--line); padding: .4rem .5rem .4rem 0; vertical-align: top; }
td:first-child { font-weight: 600; white-space: nowrap; }
td:last-child { text-align: right; white-space: nowrap; }
a { color: var(--accent); }
:root { color-scheme: light dark; }
header.top { background: var(--box); border-bottom: 1px solid var(--line); }
header.top .in { max-width: 48rem; margin: 0 auto; padding: 1rem 1rem 0; }
.bar { display: flex; gap: .5rem 1.5rem; align-items: center; justify-content: space-between; flex-wrap: wrap; }
.bar h1, .bar .as { margin: 0; }
header .who { margin: .3rem 0 .6rem; font-size: .9rem; }
.tabs { display: flex; gap: .25rem; overflow-x: auto; }
.tabs a { padding: .45rem .9rem; color: var(--muted); text-decoration: none; white-space: nowrap;
          border-bottom: 3px solid transparent; }
.tabs a:hover { color: var(--fg); }
.tabs a[aria-current=page] { color: var(--fg); border-bottom-color: var(--accent); font-weight: 600; }
main > h2.part:first-child { margin-top: 0; padding-top: 0; border-top: 0; }
ol.items { list-style: none; margin: .5rem 0; padding: 0; counter-reset: item; }
ol.items > li { counter-increment: item; display: grid; grid-template-columns: 1.6rem 1fr; gap: 0 .4rem;
                padding: .6rem 0; border-top: 1px solid var(--line); }
ol.items > li::before { content: counter(item) "."; color: var(--muted); text-align: right; padding-top: .4rem; }
ol.items textarea { font: inherit; margin: 0; }
ol.items .when { grid-column: 2; display: flex; gap: .5rem 1rem; align-items: center; flex-wrap: wrap;
                 margin-top: .4rem; }
ol.items .when label { display: flex; gap: .4rem; align-items: center; margin: 0; color: var(--muted);
                       font-size: .9rem; }
input[type=datetime-local] { font: inherit; padding: .3rem .45rem; border: 1px solid var(--line);
                             border-radius: 6px; background: var(--bg); color: var(--fg); }
button.small { padding: .25rem .75rem; font-size: .9rem; }
button.remove { border-color: var(--line); color: var(--muted); }
</style>"""

# Fills each field's greyed default from the chosen course's, says them in a
# line under the course, and keeps a course taught as sections to the shell;
# loads a course's saved defaults into their form when it is chosen there; and
# reads a chosen file into the box.
QUIZ_SCRIPT = """<script>
var DEFAULTS = JSON.parse(document.getElementById("defaults").textContent);
var GISTS = JSON.parse(document.getElementById("gists").textContent);
function course_changed(first) {
  var form = document.getElementById("make"), d = DEFAULTS[form.course.value] || {};
  document.getElementById("gist").textContent = GISTS[form.course.value] || "";
  form.querySelectorAll("[data-default]").forEach(function (el) {
    var key = el.dataset.default, said = d[key];
    el.placeholder = said !== undefined ? said : (el.dataset.none || "");
  });
  var item = form.querySelector("option[value='']");
  if (item) item.textContent = "as the course's defaults say: " + ("grade_item" in d ? "none" : "one of the quiz's name");
  var sections = !!d.sections, here = form.querySelector("input[name=route][value=course]");
  here.disabled = sections;
  // On load the form keeps the route and shell the server drew; a course chosen
  // afterwards takes its own route, and its defaults' shell if they name one, so
  // that a form left on 115 and its shell does not send 100's quiz there
  // unasked (2026-12-06). Any course or dev shell can still be picked by hand.
  if (first) return;
  if (sections || d.shell) form.querySelector("input[name=route][value=shell]").checked = true;
  else here.checked = true;
  if (d.shell) form.shell.value = d.shell;
}
document.getElementById("make").course.addEventListener("change", function () { course_changed(false); });
document.getElementById("make").shell.addEventListener("change", function () { this.form.dataset.touched = "1"; });
course_changed(true);
// The defaults form holds one course's saved defaults at a time, and says
// which in d_loaded, so that Save changes them rather than clearing them.
document.getElementById("dcourse").addEventListener("change", function () {
  var form = this.form, d = DEFAULTS[this.value.trim()] || {};
  form.querySelectorAll("input[type=text][name^=d_], textarea[name^=d_]").forEach(function (el) {
    el.value = d[el.name.slice(2)] || "";
  });
  form.d_grade_item.value = "grade_item" in d ? "none" : "";
  form.d_shell.value = d.shell || "";
  var sections = (d.sections || "").split(/[\\s,]+/);
  form.querySelectorAll("input[name=d_sections]").forEach(function (box) {
    box.checked = sections.indexOf(box.value) >= 0;
  });
  form.d_loaded.value = this.value.trim();
});
document.getElementById("pick").addEventListener("change", function () {
  var file = this.files[0], form = this.form;
  if (file) file.text().then(function (text) { form.yaml.value = text; form.filename.value = file.name; });
});
</script>"""

# Adds an item from the template and takes one away, never the last; moves
# every due date a week on, for a checklist filled in from last week's; and
# fits each box to its text, a long link wrapped on a phone included.
CHECKLIST_SCRIPT = """<script>
(function () {
  var list = document.getElementById("items"), row = document.getElementById("item-row");
  function fit(box) { box.style.height = "auto"; box.style.height = (box.scrollHeight + 2) + "px"; }
  function add() {
    var li = row.content.firstElementChild.cloneNode(true);
    list.appendChild(li);
    fit(li.querySelector("textarea"));
    li.querySelector("textarea").focus();
  }
  list.querySelectorAll("textarea").forEach(fit);
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  document.getElementById("add").addEventListener("click", add);
  list.addEventListener("click", function (e) {
    if (!e.target.classList.contains("remove")) return;
    e.target.closest("li").remove();
    if (!list.children.length) add();
  });
  list.addEventListener("input", function (e) { if (e.target.tagName === "TEXTAREA") fit(e.target); });
  document.getElementById("later").addEventListener("click", function () {
    list.querySelectorAll("input[type=datetime-local]").forEach(function (el) {
      if (!el.value) return;
      var d = new Date(el.value);       // local time, as the field holds it
      d.setDate(d.getDate() + 7);       // the same time of day across a change of clocks
      el.value = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
                 "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
    });
  });
})();
</script>"""

REFUSED = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Brightspace: not here</title></head>
<body style="font: 16px/1.5 system-ui, sans-serif; max-width: 40rem; margin: 2rem auto; padding: 0 1rem">
<h1 style="font-size: 1.3rem">Not here</h1><p>{why}</p></body></html>
"""

# The make form's fields past the course and the route, each a flag of
# setup-quiz's and, but for the first two, a default: (key, label, what an
# empty one means when the course's defaults say nothing).
MAKE = [("name", "Name", ""), ("date", "Date", ""), ("start", "Opens", "a time, as 14:00"),
        ("end", "Closes", "a time, as 15:29"), ("due", "Due, later is late", "when it closes"),
        ("minutes", "Minutes", "the copied quiz's"), ("attempts", "Attempts", "1"),
        ("points", "Grade item out of", "the copied item's"), ("like", "Settings copied from", "previous"),
        ("like_course", "…a quiz in the course", "the one it is made in"),
        ("ip", "IP range", "anywhere"), ("password", "Password", "none")]
# The defaults form's: a quiz's, and the three that only a course has.
DEFAULT_FIELDS = MAKE[2:] + [("item_like", "Grade item each copy is shaped like", "previous")]


def known(profile):
    """(a line saying who the page acts as, [(label, org unit id, its name)])."""
    names, who = {}, ""
    try:
        s = B.open_session(argparse.Namespace(base_url=None, json=False), session=profile["session"])
        me = B.whoami(s)
        # The username is Brightspace's whatever the owner goes by: it is what
        # says whose session this really is.
        owner = profile["owner"] or f"{me.get('FirstName')} {me.get('LastName')}"
        who = f"Acting as {owner} ({me.get('UniqueName')}) in Brightspace."
        _, lp = s.versions()
        for item in s.paged(f"/d2l/api/lp/{lp}/enrollments/myenrollments/", {"orgUnitTypeId": "3"}):
            ou = item.get("OrgUnit") or {}
            names[ou.get("Id")] = " ".join((ou.get("Name") or "").split())
    except (B.Failed, B.NotLoggedIn) as e:
        who = f"Not logged in to Brightspace: {e}"
    try:
        labels = list(B.course_entries(profile["courses"]))
    except B.Failed as e:
        return f"{who} The courses file is broken: {e}", []
    rows = []
    for label in labels:
        try:
            ou = B.course_site(label, profile["courses"]).ou
        except (OSError, B.Failed):
            ou = None
        rows.append((label, ou, names.get(ou, "")))
    if not rows:
        who += f" No courses are listed in {profile['courses'] or B.COURSES_FILE}."
    return who, rows


def defaults_of(profile):
    """({course: its defaults}, a problem reading them or None)."""
    try:
        return B.quiz_defaults(profile["defaults"]), None
    except B.Failed as e:
        return {}, str(e)


def labels_of(profile):
    try:
        return list(B.course_entries(profile["courses"]))
    except B.Failed:
        return []


def options(pairs, chosen):
    esc = html.escape
    return "".join(f'<option value="{esc(v)}"{" selected" if v == chosen else ""}>{esc(text)}</option>'
                   for v, text in pairs)


def gist(keys):
    """A course's defaults in one line, for the table of them."""
    bits = []
    if keys.get("start") or keys.get("end"):
        bits.append(f"opens {keys.get('start', '—')}, closes {keys.get('end', '—')}")
    for key, word in (("minutes", "minutes"), ("attempts", "attempts")):
        if keys.get(key):
            bits.append(f"{keys[key]} {word}")
    if "grade_item" in keys:
        bits.append("no grade item")
    elif keys.get("points"):
        bits.append(f"out of {keys['points']}")
    for key, word in (("like", "settings from"), ("ip", "IP"), ("sections", "sections"), ("shell", "shell"),
                      ("item_like", "copies' items like")):
        if keys.get(key):
            bits.append(f"{word} {keys[key]}")
    if keys.get("password"):
        bits.append("a password")
    if keys.get("description"):
        bits.append("a description")
    return "; ".join(bits) or "nothing yet"


# The tabs, each a page of its own: (its name, its path, its label).
TABS = [("checklists", "/", "Checklists"), ("quizzes", "/quizzes", "Quizzes"), ("journal", "/journal", "Journal"),
        ("announcements", "/announcements", "Announcements")]


def top(profiles, profile, tab, who):
    """The header over every tab: whose session the page acts as, and the tabs."""
    esc = html.escape
    path = {t: p for t, p, _ in TABS}[tab]
    out = ['<header class="top"><div class="in"><div class="bar"><h1>Brightspace</h1>']
    # Whose session: each person picks among those web.ini gives them.
    if len(profiles) > 1:
        out.append(f'<form method="get" action="{path}" class="as"><label for="as">Session</label>'
                   f'<select id="as" name="as" onchange="{SWITCH}">'
                   + options([(p["name"], p["name"]) for p in profiles], profile["name"])
                   + "</select><noscript><button>Switch</button></noscript></form>")
    out.append(f'</div><p class="who">{esc(who)}</p><nav class="tabs">')
    for t, p, label in TABS:
        out.append(f'<a href="{p}?as={urllib.parse.quote(profile["name"])}"'
                   + (' aria-current="page"' if t == tab else "") + f">{label}</a>")
    return "".join(out) + "</nav></div></header>"


def page(profiles, profile, tab="checklists", form=None, slots=None, edit=None, copy=None, fresh=False):
    form, slots = form or {}, slots or {}
    who, rows = known(profile)
    if tab == "quizzes":
        body, script = quiz_part(profile, rows, form, slots, edit, copy or {}, fresh)
    elif tab == "journal":
        body, script = journal_part(profile, rows, form)
    elif tab == "announcements":
        body, script = news_part(profile, rows, form, slots)
    else:
        body, script = checklist_part(profile, rows, form, slots)
    return "\n".join(["<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">",
                      '<meta name="viewport" content="width=device-width, initial-scale=1">',
                      f"<title>Brightspace {tab}</title>", STYLE, "</head><body>",
                      top(profiles, profile, tab, who), "<main>", *body, "</main>", script, "</body></html>"])


def quiz_part(profile, rows, form, slots, edit, copy, fresh):
    """The quiz tab: (its HTML, its script)."""
    esc = html.escape
    defaults, problem = defaults_of(profile)
    labels = [label for label, _, _ in rows]
    named = {label: f"{label} — {name}" if name else label for label, _, name in rows}
    groups = [c for c, keys in defaults.items() if keys.get("sections") and c not in named]
    courses = [(label, named[label]) for label in labels] + [
        (g, f"{g} — sections {', '.join(B.section_labels(defaults[g]['sections']))}") for g in groups]
    course = form.get("course") if form.get("course") in dict(courses) else (courses[0][0] if courses else "")
    mine = defaults.get(course, {})
    route = form.get("route") or ("shell" if mine.get("sections") or mine.get("shell") else "course")
    gists = {c: (f"{c}'s defaults: {gist(defaults[c])}. A field left empty below takes its default, "
                 "shown greyed in it." if defaults.get(c) else
                 f"{c} has no defaults yet, so a field left empty below sets nothing; step 3 gives it some.")
             for c, _ in courses}
    shell = form.get("shell") or mine.get("shell", "")
    hidden = (f'<input type="hidden" name="token" value="{TOKEN}">'
              f'<input type="hidden" name="as" value="{esc(profile["name"])}">')

    def field(key, label, none, values, placeholders, kind="text"):
        said = placeholders.get(key)
        hold = said if said is not None else none
        return (f'<label>{esc(label)}<input type="{kind}" name="{key}" value="{esc(values.get(key, ""))}"'
                f' placeholder="{esc(hold)}" data-default="{key}" data-none="{esc(none)}"'
                + (" required" if key == "name" else "") + "></label>")

    out = []
    # 1. Make a quiz: in the course, or in a shell to copy from.
    out.append('<h2 class="part" id="make-it">1. Make a quiz</h2>')
    out.append(f'<form method="post" action="/make#make-it" id="make" data-touched="{"1" if form.get("shell") else ""}">'
               + hidden + '<fieldset><legend>Where</legend>'
               f'<label>Course<select name="course">{options(courses, course)}</select></label>'
               f'<p class="hint" id="gist">{esc(gists.get(course, ""))}</p>'
               f'<label><input type="radio" name="route" value="course"{" checked" if route == "course" else ""}>'
               "In the course itself</label>"
               f'<label><input type="radio" name="route" value="shell"{" checked" if route == "shell" else ""}>'
               "In another course or dev shell, holding no other quiz, to copy from in step 2:"
               f'<select name="shell">{options([(x, named[x]) for x in labels], shell)}</select></label>'
               '<p class="hint">The course gives the defaults and the quiz whose settings are copied; the quiz '
               "itself can be made anywhere of yours, a dev shell or another course, and copied on from there. "
               "A copy takes every quiz where it is made, so that place holds no other. A name for several "
               "sections is always made this way, so that each section gets the same quiz.</p>"
               "</fieldset><fieldset><legend>The quiz</legend>"
               "<p class=\"hint\">What is left empty comes from the course's defaults, shown greyed; "
               'step 3 below changes them. Start and end are times on the date.</p><div class="grid">')
    for key, label, none in MAKE:
        out.append(field(key, label, none, form, mine, "date" if key == "date" else "text"))
    item_default = "none" if "grade_item" in mine else "one of the quiz's name"
    out.append('<label>Grade item<select name="grade_item">'
               + options([("", f"as the course's defaults say: {item_default}"), ("yes", "one of the quiz's name"),
                          ("no", "none")], form.get("grade_item", "")) + "</select></label></div>")
    out.append('<label>Description, in Markdown<textarea name="description" rows="5" data-default="description"'
               f' data-none="none" placeholder="{esc(mine.get("description", "none"))}">'
               f'{esc(form.get("description", ""))}</textarea></label></fieldset>'
               '<div class="buttons"><button name="action" value="plan">Check, and send nothing</button>'
               '<button name="action" value="go" class="go">Make it</button>'
               '<button name="action" value="check">Compare with Brightspace</button></div></form>')
    out.append(slots.get("made", ""))
    out.append(f'<details{" open" if form.get("yaml") or slots.get("made_file") else ""}>'
               "<summary>Or make it from a quiz file</summary>"
               '<form method="post" action="/setup-quiz#make-it">' + hidden
               + f'<input type="hidden" name="filename" value="{esc(form.get("filename", ""))}">'
               "<fieldset><legend>The quiz file</legend>"
               "<p class=\"hint\">A quiz written for bs-yaml-quiz, whose <code>brightspace:</code> block says "
               "which course it goes in and when it runs, in the keys above. Choose its file, or paste it. "
               "<b>Make it</b> does the whole quiz, as <code>setup-quiz --go</code> does: the quiz and its grade "
               "item, then in a browser on the quiz's pages the questions, the blanks of each MSA question, the "
               "shuffled options, LockDown Browser and its sites, and, with <code>visible: true</code>, the "
               "switch. That takes a few minutes, so it runs on a page of its own, which shows each step as it "
               "goes; <b>Compare</b> runs there too, since it reads LockDown back the same way.</p>"
               '<input type="file" accept=".yml,.yaml" id="pick">'
               f'<textarea name="yaml" rows="12" spellcheck="false">{esc(form.get("yaml", ""))}</textarea>'
               "</fieldset>"
               # Its own where: the form above is another form, and its choice never
               # reached a file's quiz, which went where the file and its course's
               # defaults said (Julia's 100 dev shell, 2026-12-06).
               "<fieldset><legend>Where</legend>"
               f'<label><input type="radio" name="froute" value="file"'
               f'{"" if form.get("froute") == "shell" else " checked"}>'
               "Where the file and its course's defaults say</label>"
               f'<label><input type="radio" name="froute" value="shell"'
               f'{" checked" if form.get("froute") == "shell" else ""}>'
               "In another course or dev shell, holding no other quiz, to copy from in step 2:"
               f'<select name="fshell">{options([(x, named[x]) for x in labels], form.get("fshell", ""))}'
               "</select></label>"
               '<p class="hint">The file\'s course still gives the defaults and the quiz whose settings '
               "are copied.</p></fieldset>"
               '<div class="buttons"><button name="action" value="plan">Check, and send nothing</button>'
               '<button name="action" value="go" class="go">Make it</button>'
               '<button name="action" value="check">Compare with Brightspace</button></div></form>'
               + slots.get("made_file", "") + "</details>")

    # 2. Copy it into the sections: copy-quiz.
    ticked = set(copy.get("to") or form.get("to") or [])
    out.append('<h2 class="part" id="copy-it">2. Copy a quiz</h2>'
               '<p class="hint">From any course or dev shell of yours into any others, once its questions are '
               "in.</p>"
               '<form method="post" action="/copy-quiz#copy-it">' + hidden
               + '<fieldset><legend>From</legend><p class="hint">A course or dev shell holding exactly the quiz '
               "to copy: Brightspace copies every quiz in it.</p>"
               f'<select name="shell">{options([(x, named[x]) for x in labels], copy.get("shell") or form.get("from", ""))}'
               "</select></fieldset>"
               "<fieldset><legend>Into</legend><p class=\"hint\">Every course or dev shell that should receive "
               "it.</p>"
               + "".join(f'<label><input type="checkbox" name="to" value="{esc(x)}"{" checked" if x in ticked else ""}>'
                         f'{esc(named[x])}</label>' for x in labels)
               + "</fieldset><fieldset><legend>Grade item</legend>"
               "<p class=\"hint\">A copy loses its grade item, so each is attached to the item of the quiz's own "
               "name where it lands. Where there is none, a new one is made shaped like this one; "
               "<code>previous</code> is the item of the quiz numbered before it. Empty makes none.</p>"
               f'<input type="text" name="item_like" value="{esc(copy.get("item_like", form.get("item_like", "")))}"'
               ' placeholder="previous">'
               f'<label><input type="checkbox" name="clear"{" checked" if copy.get("clear", form.get("clear")) else ""}>'
               "Afterwards, delete the quiz where it was copied from, unless it has attempts</label></fieldset>"
               '<div class="buttons"><button name="action" value="check">Check, and send nothing</button>'
               '<button name="action" value="copy" class="go">Copy</button></div></form>')
    out.append(slots.get("copied", ""))

    # 3. Course defaults: quiz-defaults.
    out.append('<h2 class="part" id="defaults-of">3. Course defaults</h2>'
               "<p class=\"hint\">One block per course: what a quiz leaves empty. Submission views stay a step "
               "by hand, and the questions too for a quiz made without its file; making a quiz says so.</p>")
    if problem:
        out.append(f'<p class="bad">{esc(problem)}</p>')
    if defaults:
        out.append("<table>" + "".join(
            f'<tr><td>{esc(c)}</td><td>{esc(gist(keys))}</td><td><a href="/quizzes?as={urllib.parse.quote(profile["name"])}'
            f'&amp;edit={urllib.parse.quote(c)}#defaults-of">edit</a></td></tr>' for c, keys in defaults.items())
            + "</table>")
    # The defaults form holds one course's saved defaults, or what was just
    # typed into it; d_loaded says which course's saved ones it started from.
    edit = edit if edit is not None else (form.get("dcourse") or "")
    now = dict(defaults.get(edit, {}))
    typed = not fresh and any(k.startswith("d_") and k != "d_loaded" for k in form)
    values = {k[2:]: v for k, v in form.items() if k.startswith("d_")} if typed else now
    if typed:
        values["sections"] = " ".join(form.get("d_sections", []))
        if form.get("d_grade_item") != "none":
            values.pop("grade_item", None)
    loaded = form.get("d_loaded", "") if typed else edit
    out.append('<form method="post" action="/defaults#defaults-of">' + hidden
               + "<fieldset><legend>A course's defaults</legend>"
               '<p class="hint">A course of yours, or a new name such as <code>115</code> for a course taught '
               "as several sections, which then names them below.</p>"
               f'<input type="hidden" name="d_loaded" value="{esc(loaded)}">'
               '<div class="row"><label for="dcourse">Course</label>'
               f'<input type="text" name="dcourse" id="dcourse" list="courses" value="{esc(edit)}" required'
               ' style="width: auto; flex: 1">'
               '<button name="action" value="load">Load its saved defaults</button></div>'
               '<datalist id="courses">' + "".join(f'<option value="{esc(c)}">' for c in dict.fromkeys(
                   labels + list(defaults))) + '</datalist><div class="grid">')
    for key, label, none in DEFAULT_FIELDS:
        out.append(f'<label>{esc(label)}<input type="text" name="d_{key}" value="{esc(values.get(key, ""))}"'
                   f' placeholder="{esc(none)}"></label>')
    out.append('<label>Grade item<select name="d_grade_item">'
               + options([("", "one of the quiz's name"), ("none", "none")],
                         "none" if "grade_item" in values else "") + "</select></label>"
               '<label>Made in, by default<select name="d_shell">'
               + options([("", "none")] + [(x, named[x]) for x in labels], values.get("shell", ""))
               + "</select></label></div>"
               '<label>Description, in Markdown<textarea name="d_description" rows="4">'
               f'{esc(values.get("description", ""))}</textarea></label>'
               "<p class=\"hint\">Sections, for a course taught as several: each gets a copy of the quiz made "
               "where <i>Made in</i> says, any course or dev shell of yours.</p>"
               + "".join(f'<label><input type="checkbox" name="d_sections" value="{esc(x)}"'
                         f'{" checked" if x in B.section_labels(values.get("sections", "")) else ""}>{esc(named[x])}</label>'
                         for x in labels)
               + '</fieldset><div class="buttons"><button name="action" value="save" class="go">Save</button>'
               "</div></form>")
    out.append(slots.get("saved", ""))
    return out, ('<script type="application/json" id="defaults">' + json.dumps(defaults).replace("</", "<\\/")
                 + '</script><script type="application/json" id="gists">' + json.dumps(gists).replace("</", "<\\/")
                 + "</script>" + QUIZ_SCRIPT)


def newest_checklist(profile, places):
    """The newest checklist in any of these courses, for the form to start from:
    (its name, [(item text, due)], the courses with one of its name) or None;
    the courses whose checklists could not be read; and why none could, or
    None. Newest is the highest id: Brightspace gives them out in order."""
    if not places:
        return None, [], None

    def listed(place):
        try:
            return B.checklists_of(s, place[1])
        except (B.Failed, B.NotLoggedIn):
            return None
    try:
        s = B.open_session(argparse.Namespace(base_url=None, json=False), session=profile["session"])
        s.keepalive = True
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            found = dict(zip([label for label, _, _ in places], pool.map(listed, places)))
        unread = [label for label, have in found.items() if have is None]
        if len(unread) == len(places):
            return None, [], "no course answered"
        every = [(c["ChecklistId"], label, c) for label, have in found.items() for c in have or []]
        if not every:
            return None, unread, None
        _, label, newest = max(every, key=lambda x: x[0])
        ou = {lb: o for lb, o, _ in places}[label]
        items = [(B.item_text(i), B.local_dt(i["DueDate"]).strftime("%Y-%m-%dT%H:%M") if i.get("DueDate") else "")
                 for i in B.checklist_items(s, ou, newest["ChecklistId"])]
        have = [lb for lb, cs in found.items() if any(B.same_name(c["Name"], newest["Name"]) for c in cs or [])]
        return (newest["Name"], items, have), unread, None
    except (B.Failed, B.NotLoggedIn) as e:
        return None, [], str(e)


def and_list(words):
    """'a', 'a and b', 'a, b and c'."""
    return " and ".join(filter(None, [", ".join(words[:-1]), words[-1]])) if words else ""


def item_row(text, due):
    """One item of the checklist form: its Markdown, its due date, and a way to take it out."""
    esc = html.escape
    return (f'<li><textarea name="item_text" rows="{min(12, max(2, text.count(chr(10)) + 1))}"'
            ' aria-label="The item, in Markdown" placeholder="Read chapter 3">' + esc(text) + "</textarea>"
            f'<div class="when"><label>Due<input type="datetime-local" name="item_due" value="{esc(due)}"></label>'
            '<button type="button" class="remove small">Remove</button></div></li>')


def checklist_part(profile, rows, form, slots):
    """The checklist tab: (its HTML, its script). It starts from the newest
    checklist in the session's courses, ticking the courses that have one of
    its name, and once sent it keeps what was sent."""
    esc = html.escape
    places = [(label, ou, name) for label, ou, name in rows if ou]
    if "name" in form:
        name, ticked, start = form.get("name", ""), set(form.get("to") or []), ""
        items = [(t.replace("\r\n", "\n"), d) for t, d in
                 itertools.zip_longest(form.get("item_text") or [], form.get("item_due") or [], fillvalue="")]
    else:
        newest, unread, error = newest_checklist(profile, places)
        if newest:
            name, items, have = newest
            ticked = set(have)
            start = (f"Filled in from \u2018{name}\u2019, the newest checklist here, in {and_list(have)}. "
                     "Give it a new name: a course refuses a second checklist of the same one.")
        else:
            name, items, ticked = "", [], set()
            start = (f"The checklists could not be read, so this one starts empty: {error}" if error else
                     "None of these courses has a checklist yet, so this one starts empty.")
        if unread:
            start += f" The checklists of {and_list(unread)} could not be read."
    items = [(t, d) for t, d in items if t.strip() or d.strip()] or [("", "")]
    hidden = (f'<input type="hidden" name="token" value="{TOKEN}">'
              f'<input type="hidden" name="as" value="{esc(profile["name"])}">')
    boxes = "".join(f'<label><input type="checkbox" name="to" value="{esc(label)}"'
                    f'{" checked" if label in ticked else ""}>{esc(f"{label} — {title}" if title else label)}</label>'
                    for label, _, title in places)
    out = ['<form method="post" action="/checklist#posted" id="checklist">' + hidden,
           '<fieldset><legend>The checklist</legend>'
           + (f'<p class="hint">{esc(start)}</p>' if start else "")
           + f'<label>Name<input type="text" name="name" value="{esc(name)}" maxlength="512" required></label>'
           '<p class="hint">An item\'s first line is what students tick off; the lines under it are shown '
           "beneath it. Both are Markdown: *emphasis*, **bold**, `code`, [a link](https://…). A due date is "
           "optional.</p>"
           '<ol class="items" id="items">' + "".join(item_row(t, d) for t, d in items) + "</ol>"
           '<div class="buttons"><button type="button" id="add" class="small">Add an item</button>'
           '<button type="button" id="later" class="small">Every due date a week later</button></div></fieldset>',
           '<fieldset><legend>Into</legend><p class="hint">Every course it goes into, the same in each.</p>'
           + (boxes or '<p class="bad">There are no courses to post it into: the courses file lists none '
                       "that names an org unit.</p>") + "</fieldset>",
           '<div class="buttons"><button name="action" value="plan">Check, and send nothing</button>'
           '<button name="action" value="go" class="go">Post it</button></div></form>',
           f'<template id="item-row">{item_row("", "")}</template>',
           '<div id="posted">' + slots.get("posted", "") + "</div>"]
    return out, CHECKLIST_SCRIPT


def run_checklist(form, profile):
    """new-checklist for the checklist form: each item that has text, with its
    due date after it when it has one."""
    labels = labels_of(profile)
    to = form.get("to") or []
    for label in to:
        if label not in labels:
            raise ValueError(f"{label!r} is not one of your courses")
    if not to:
        raise ValueError("tick at least one course to post it into")
    if not form.get("name", "").strip():
        raise ValueError("the checklist needs a name")
    argv = ["new-checklist", *to, "--name=" + form["name"].strip()]
    for text, due in itertools.zip_longest(form.get("item_text") or [], form.get("item_due") or [], fillvalue=""):
        text = text.replace("\r\n", "\n").strip("\n")
        if not text.strip():
            if due.strip():
                raise ValueError("an item has a due date and no text")
            continue
        argv.append("--item=" + text)
        if due.strip():
            argv.append("--due=" + due.strip().replace("T", " "))
    if not any(arg.startswith("--item=") for arg in argv):
        raise ValueError("the checklist needs an item at least")
    if form.get("action") == "go":
        argv.append("--go")
    return command(argv, profile)


def session_env(profile):
    """The environment brightspace.py runs in, as the session."""
    env = dict(os.environ)
    for var, key in (("BRIGHTSPACE_SESSION", "session"), ("BRIGHTSPACE_COURSES", "courses"),
                     ("BRIGHTSPACE_QUIZ_DEFAULTS", "defaults")):
        if profile[key]:
            env[var] = str(profile[key])
    return env


def command(argv, profile, cwd=None):
    """brightspace.py with these arguments, as the session: (the command line, exit status, output).
    For what takes seconds; making a quiz and comparing it run as a Job."""
    r = subprocess.run([sys.executable, str(HERE / "brightspace.py"), *argv],
                       capture_output=True, text=True, timeout=1800, env=session_env(profile), cwd=cwd)
    return "brightspace.py " + " ".join(map(shell_word, argv)), r.returncode, (r.stdout + r.stderr).strip()


# Making a quiz from its file and comparing it with Brightspace run bs-drive, a
# headless Chromium on the quiz's pages, for what the API cannot do: the questions,
# the blanks, the shuffled options, Add Existing, LockDown, the visibility. That
# takes minutes, longer than a request should wait, so it runs as a job: the button
# starts it and sends the browser to the job's own page, which shows what it has
# printed so far and refreshes itself until it ends. Until 2026-11-24 the page set
# BRIGHTSPACE_BY_HAND and left those steps printed for a person to do.
JOBS, JOBS_LOCK = {}, threading.Lock()
JOB_LIMIT, JOB_KEPT = 1800, 6 * 3600     # how long one may run; how long a finished one stays readable


class Job:
    """One brightspace.py run in the background, its output gathered as it comes."""

    def __init__(self, owner, profile, argv, cwd=None, tmp=None, csv=None, form=None, shell=None, drive=False,
                 back=None):
        self.id = secrets.token_urlsafe(18)
        self.owner, self.profile = owner, profile["name"]
        script = DRIVE_SCRIPT if drive else HERE / "brightspace.py"
        self.line = script.name + " " + " ".join(map(shell_word, argv))
        self.back = back
        self.action = (form or {}).get("action")
        self.csv, self.tmp, self.shell = csv, tmp, shell     # shell: (the course, the shell) made in
        self.out, self.code, self.started, self.ended = [], None, time.time(), None
        self.proc = subprocess.Popen([sys.executable, "-u", str(script), *argv], cwd=cwd,
                                     env=dict(session_env(profile), PYTHONUNBUFFERED="1"), text=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
        self.timer = threading.Timer(JOB_LIMIT, self.proc.kill)
        self.timer.start()
        threading.Thread(target=self.gather, daemon=True).start()

    def gather(self):
        for line in self.proc.stdout:
            with JOBS_LOCK:
                self.out.append(line)
        code = self.proc.wait()
        self.timer.cancel()
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
        with JOBS_LOCK:
            self.code, self.ended = code, time.time()

    def output(self):
        with JOBS_LOCK:
            return "".join(self.out).strip()

    @staticmethod
    def start(owner, profile, argv, **kw):
        """A new job, or ValueError when the session already has one running: two
        at once would drive the same quiz pages, as the same person, in two browsers."""
        with JOBS_LOCK:
            now = time.time()
            for k in [k for k, j in JOBS.items() if j.ended and now - j.ended > JOB_KEPT]:
                del JOBS[k]
            busy = next((j for j in JOBS.values() if j.profile == profile["name"] and j.code is None), None)
        if busy:
            raise ValueError(f"{busy.line} is still running as this session, started "
                             f"{time.strftime('%H:%M', time.localtime(busy.started))}: its page is /job?id={busy.id}")
        job = Job(owner, profile, argv, **kw)
        with JOBS_LOCK:
            JOBS[job.id] = job
        return job


def step_two(profile, course, shell):
    """Step 2's form, ready once a quiz is made in a shell: the shell, the course's
    sections, the grade item each copy is shaped like, the shell emptied after."""
    keys = defaults_of(profile)[0].get(course, {})
    return {"shell": shell, "to": B.section_labels(keys.get("sections")) or [course],
            "item_like": keys.get("item_like", "previous"), "clear": True}


def job_page(job):
    """The job's own page: what it has printed, refreshing itself until it ends."""
    esc = html.escape
    out = job.output()
    took = int((job.ended or time.time()) - job.started)
    clock = f"{took // 60}:{took % 60:02d}"
    copying = job.line.startswith("brightspace.py copy-quiz")
    back = job.back or f'/quizzes?as={urllib.parse.quote(job.profile)}#{"copy-it" if copying else "make-it"}'
    if job.code is None:
        head = '<meta http-equiv="refresh" content="3">'
        body = (f'<section class="result"><h2>Running, {clock} so far</h2><p><code>{esc(job.line)}</code></p>'
                "<p class=\"hint\">This page shows what it has printed and refreshes itself every few seconds "
                "until it ends. The steps in a browser take a few minutes; closing this page does not stop "
                "them.</p>" f"<pre>{esc(out)}</pre></section>")
    else:
        code = job.code
        if code < 0:
            verdict, good = f"Stopped after {clock}: it ran longer than {JOB_LIMIT // 60} minutes", False
        elif code:
            verdict, good = ("Not what the plan says, or not compared: below is why"
                             if job.action == "check" and not copying else "Stopped"), False
        elif copying:
            verdict, good = ("Copied" if job.action == "copy" else "Checked: nothing sent"), True
        else:
            verdict, good = {"go": "Made", "check": "Brightspace has what the plan says"}.get(
                job.action, "Checked: nothing sent"), True
        extra = ""
        if job.shell and not code and job.action == "go":
            # Step 1 done: step 2 is ready, once the questions are in the shell.
            q = urllib.parse.urlencode({"as": job.profile, "copy": job.shell[0], "shell": job.shell[1]})
            extra += (f'<p>Next, its questions, in {esc(job.shell[1])}; then <a href="/quizzes?{esc(q)}#copy-it">'
                      "step 2</a> copies it on, ready as it is.</p>")
        if job.csv and not code:
            data = base64.b64encode(job.csv[1].encode("utf-8")).decode()
            extra = (f'<p><a download="{esc(job.csv[0])}" href="data:text/csv;charset=utf-8;base64,{data}">'
                     f"Download {esc(job.csv[0])}</a>, the questions as they went into the Question Library, "
                     "made from the file.</p>")
        head = ""
        body = result(f"{verdict} ({clock})", good, job.line, out, extra)
    return "\n".join(["<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">",
                      '<meta name="viewport" content="width=device-width, initial-scale=1">', head,
                      f"<title>Brightspace: {esc(job.line[15:60])}</title>", STYLE, "</head><body><main>",
                      f'<p><a href="{back}">Back to Quizzes</a>, acting as {esc(job.profile)}</p>', body,
                      "</main></body></html>"])


def run_make(form, profile, owner=None):
    """setup-quiz for the make form: the course and the route, and every field
    filled in as a flag; an empty one is the course's default."""
    labels = labels_of(profile)
    defaults = defaults_of(profile)[0]
    groups = [c for c, keys in defaults.items() if keys.get("sections")]
    course = form.get("course", "")
    if course not in labels + groups:
        raise ValueError(f"{course!r} is not one of your courses")
    argv = ["setup-quiz", "--course", course]
    if form.get("route") == "shell":
        shell = form.get("shell")
        if shell not in labels:
            raise ValueError(f"{shell!r} is not one of your courses")
        if shell == course:
            raise ValueError(f"{shell} is the course itself: choose In the course itself")
        argv += ["--shell", shell]
    if not form.get("name", "").strip():
        raise ValueError("the quiz needs a name")
    for key, _, _ in MAKE + [("description", "", "")]:
        value = form.get(key, "").replace("\r\n", "\n")
        if value.strip():
            argv.append(f"--{key.replace('_', '-')}={value if key == 'description' else value.strip()}")
    argv += {"yes": ["--grade-item"], "no": ["--no-grade-item"]}.get(form.get("grade_item"), [])
    argv += {"go": ["--go"], "check": ["--check"]}.get(form.get("action"), [])
    if form.get("action") in ("go", "check"):
        return Job.start(owner, profile, argv, form=form,
                         shell=(course, form["shell"]) if form.get("route") == "shell" else None)
    return command(argv, profile)


def run_copy(form, profile, owner=None):
    """copy-quiz for the copy form, as a job: since 2026-11-26 it carries the
    shell quiz's LockDown settings onto each copy in a browser, a minute or two
    a section, and a request that waits for it outlasts Cloudflare's hundred
    seconds. Julia's first copy of a quiz in LockDown, into 115-01, finished
    behind a Cloudflare timeout page, its output lost with the reply."""
    labels = labels_of(profile)
    def course(value):
        if value in labels or re.fullmatch(r"\d+", value or ""):
            return value
        raise ValueError(f"{value!r} is not one of your courses")
    shell = course(form.get("shell", ""))
    to = [course(v) for v in form.get("to", [])]
    if not to:
        raise ValueError("tick at least one course or dev shell to copy into")
    argv = ["copy-quiz", shell, "--to", *to]
    if form.get("item_like", "").strip():
        argv.append("--item-like=" + form["item_like"].strip())
    if form.get("action") == "copy":
        argv.append("--go")
        if form.get("clear"):
            argv.append("--clear")
    return Job.start(owner, profile, argv, form=form)


class NotLoaded(ValueError):
    """A defaults form sent for a course whose saved defaults it never held."""


def run_defaults(form, profile):
    """quiz-defaults for the defaults form: a --set for each field changed, an
    --unset for each emptied."""
    course = form.get("dcourse", "").strip()
    if not re.fullmatch(r"[\w.-]+", course):
        raise ValueError("a course is one of your labels, or a name like 115 for one taught as several sections")
    now = defaults_of(profile)[0].get(course, {})
    if now and form.get("d_loaded", "") != course:
        raise NotLoaded(f"The form did not hold {course}'s saved defaults, so saving it would have cleared "
                        "them. They are in it now: change what you want and Save again.")
    asked = {k: form.get(f"d_{k}", "").replace("\r\n", "\n") for k, _, _ in DEFAULT_FIELDS}
    asked |= {"description": form.get("d_description", "").replace("\r\n", "\n"),
              "shell": form.get("d_shell", ""), "sections": " ".join(form.get("d_sections", [])),
              "grade_item": "none" if form.get("d_grade_item") == "none" else ""}
    argv = ["quiz-defaults", course]
    for key, value in asked.items():
        value = value.strip("\n") if key == "description" else value.strip()
        if value and value != (now.get(key) or "").strip("\n").strip():
            argv.append(f"--set={key}={value}")
        elif not value and key in now:
            argv.append(f"--unset={key}")
    if len(argv) == 2:
        raise ValueError(f"nothing to change in {course}'s defaults")
    return command(argv, profile)


def run_setup(form, profile, owner=None):
    """setup-quiz for a quiz file sent from the page, run as the session, in a
    directory of its own that holds the file and the CSV made from it, as
    bs-yaml-quiz.py would leave them: (the command line, exit status, output,
    (the CSV's name, its text) or None); or, to make the quiz or compare it,
    the Job doing so, which removes the directory when it ends."""
    text = form.get("yaml", "").replace("\r\n", "\n")
    if not text.strip():
        raise ValueError("choose the quiz's file, or paste it into the box")
    name = pathlib.PurePath(form.get("filename") or "").name
    if not re.fullmatch(r"\w[\w.-]*\.ya?ml", name):     # never an option, never a path
        name = "quiz.yml"
    argv = ["setup-quiz", name, *{"go": ["--go"], "check": ["--check"]}.get(form.get("action"), [])]
    shell = None
    if form.get("froute") == "shell":
        shell = form.get("fshell", "")
        if shell not in labels_of(profile):
            raise ValueError(f"{shell!r} is not one of your courses")
        argv += ["--shell", shell]
    csv = None
    tmp = tempfile.mkdtemp(prefix="setup-quiz-")
    src = pathlib.Path(tmp) / name
    src.write_text(text, encoding="utf-8")
    try:
        fmt = B.quiz_format()
        # As bs-yaml-quiz.py --msa-as-sa would leave it, the blanks of an MSA question
        # after its first being bs-drive's to add.
        csv = (src.with_suffix(".csv").name, fmt.to_csv(fmt.load(text), name, msa_as_sa=True))
        src.with_suffix(".csv").write_bytes(csv[1].encode("utf-8"))
    except Exception:
        csv = None      # whatever stops the CSV, setup-quiz reports it in its own words
    if form.get("action") in ("go", "check"):
        try:
            course = None
            if shell:
                try:    # the file's course, for the link to step 2 once it is made
                    course = str((B.quiz_format().load(text).get("brightspace") or {}).get("course") or "") or None
                except Exception:
                    pass
            return Job.start(owner, profile, argv, cwd=tmp, tmp=tmp, csv=csv, form=form,
                             shell=(course, shell) if shell and course else None)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    try:
        line, code, output = command(argv, profile, cwd=tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return line, code, output, csv


def shell_word(arg):
    """An argument as a shell would need it typed, a --key=value's quotes on the value."""
    if re.fullmatch(r"[\w.=:/-]+", arg):
        return arg
    quote = lambda s: "'" + s.replace("'", "'\\''") + "'"
    m = re.fullmatch(r"(--[\w-]+=)(.*)", arg, re.S)
    return m.group(1) + quote(m.group(2)) if m else quote(arg)


def result(verdict, good, line, output, extra=""):
    esc = html.escape
    return (f'<section class="result"><h2 class="{"ok" if good else "bad"}">{esc(verdict)}</h2>'
            f"<p><code>{esc(line)}</code></p>{extra}<pre>{esc(output)}</pre></section>")


# --- the Journal ---------------------------------------------------------------
# Each course's Journal, an ungraded text folder students write in at the start
# and end of a class, read a day at a time: Brightspace shows it a student at a
# time, so a day's answers there are a click per student (Julia, 2026-12-06).
#
#     /journal?as=S                       the session's courses
#     /journal?as=S&course=C              every day with at least one entry
#     /journal?as=S&course=C&day=D        that day's entries, everyone's on one page
#
# The folder is the course's one whose name holds "journal": Artem's courses
# call it My journal and Julia's Class journal. With none or several, the page
# lists the course's folders to pick from, and the pick rides in the link as
# &folder=NAME. A name with sections in the quiz defaults, Julia's 115, reads
# each section and shows them apart.
#
# What a student wrote is HTML from Brightspace's editor, on a page whose other
# tabs carry the token that presses this page's buttons, so it is rebuilt from
# an allowlist (journal_clean) and the tab forbids every script but the one
# handler the header's session picker uses (JOURNAL_POLICY).

# How long each read answers for, in seconds. A reload in class is to show
# what was just handed in (Artem, 2026-12-06), so the entries are read again
# after ten seconds; an announcement after a minute, since a prompt may go out
# mid-class; the folders, the classlist and the sections hold still all period.
JOURNAL_ENTRIES, JOURNAL_NEWS, JOURNAL_STILL = 10, 60, 600
JOURNAL_CACHE, JOURNAL_LOCKS, JOURNAL_LOCK = {}, {}, threading.Lock()


def journal_kept(key, seconds, fetch):
    """What fetch() gave for key, read again once it is seconds old."""
    held = JOURNAL_CACHE.get(key)
    if not held or time.time() - held[0] > seconds:
        held = (time.time(), fetch())
        JOURNAL_CACHE[key] = held
    return held[1]

# Brightspace's editor makes these, counted over 120's 550 entries on
# 2026-12-06, and none of them can run anything.
JOURNAL_TAGS = {"p", "br", "div", "span", "strong", "b", "em", "i", "u", "s", "sub", "sup", "code", "pre",
                "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table", "thead",
                "tbody", "tr", "td", "th", "hr", "a"}
JOURNAL_VOID = {"br", "hr"}
JOURNAL_DROPPED = {"script", "style", "iframe", "object", "embed", "template", "noscript", "svg", "math",
                   "textarea", "select", "title", "head"}        # a tag whose text goes with it
JOURNAL_ATTRS = {"a": {"href"}, "ol": {"start"}, "td": {"colspan", "rowspan"}, "th": {"colspan", "rowspan"}}
SWITCH = "this.form.submit()"     # the session picker's onchange, in top()
JOURNAL_POLICY = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; base-uri 'none'; "
                  "form-action 'self'; frame-ancestors 'none'; script-src 'unsafe-hashes' 'sha256-"
                  + base64.b64encode(hashlib.sha256(SWITCH.encode()).digest()).decode() + "'")

JOURNAL_STYLE = """<style>
.entry { border-left: 3px solid var(--line); padding: .1rem 0 .1rem 1rem; margin: .3rem 0 1.4rem; }
.entry h1, .entry h2, .entry h3, .entry h4, .entry h5, .entry h6 { font-size: 1rem; margin: .6rem 0 .3rem; }
.entry p { margin: .4rem 0; }
.entry td, .entry th { border: 1px solid var(--line); padding: .2rem .4rem; font-weight: normal;
                       text-align: left; white-space: normal; }
.entry table { width: auto; }
h3.student { font-size: 1.05rem; margin: 1.2rem 0 .2rem; }
.stamp { color: var(--muted); font-size: .85rem; font-weight: normal; }
.nav { display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap; margin: .5rem 0 1rem; }
.days td { text-align: right; } .days td:first-child { text-align: left; }
.days th { text-align: right; font-size: .85rem; color: var(--muted); font-weight: normal; }
.days th:first-child { text-align: left; }
.missing { color: var(--muted); font-size: .9rem; }
.views { margin: .2rem 0 1rem; }
h3.write { font-size: 1.05rem; margin: .7rem 0 .5rem; }
section.write { border: 2px solid var(--line); border-left: 6px solid var(--accent); border-radius: 10px;
                background: var(--box); padding: .2rem 1.2rem .8rem; margin: 0 0 1.8rem; scroll-margin-top: 1rem; }
section.write.quiet { border-left-color: var(--line); }
h4.student, section.write .entry { scroll-margin-top: 1rem; }
main:has(.jday) { max-width: 72rem; }
.jday { display: grid; grid-template-columns: 14rem minmax(0, 1fr); gap: 1.5rem; align-items: start; }
.outline { position: sticky; top: 1rem; max-height: calc(100vh - 2rem); overflow-y: auto; font-size: .9rem;
           border: 1px solid var(--line); border-radius: 8px; background: var(--box); padding: .5rem .9rem; }
.outline > p.stamp { margin: .2rem 0 .4rem; }
.outline ul { list-style: none; margin: 0; padding: 0; }
.outline ul ul { padding-left: .7rem; margin: .2rem 0 .5rem; }
.outline li { margin: .35rem 0; line-height: 1.3; }
.outline li.sec { font-weight: 600; } .outline li.sec li { font-weight: normal; }
.outline li.quiet a { color: var(--muted); }
@media (max-width: 60rem) { .jday { display: block; }
  .outline { position: static; max-height: none; margin: 0 0 1.2rem; } }
h4.student { font-size: 1rem; margin: 1rem 0 .2rem; }
.prompt { background: var(--box); border: 1px solid var(--line); border-radius: 8px; padding: .3rem 1rem;
          margin: .3rem 0 1rem; }
.prompt h1, .prompt h2, .prompt h3 { font-size: 1rem; margin: .5rem 0 .3rem; }
.days td.writes { text-align: left; white-space: normal; font-size: .85rem; color: var(--muted); }
.wide { overflow-x: auto; }
table.grid { width: auto; font-size: .85rem; }
table.grid th, table.grid td { text-align: center; padding: .2rem .35rem; border-top: 1px solid var(--line); }
table.grid th:first-child, table.grid td:first-child { text-align: left; position: sticky; left: 0;
                                                      background: var(--bg); }
table.grid th { font-weight: normal; color: var(--muted); white-space: nowrap; }
table.grid td a { text-decoration: none; }
table.people th { text-align: left; font-size: .85rem; color: var(--muted); font-weight: normal; }
table.people td:last-child { text-align: left; }
</style>"""


class JournalClean(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in JOURNAL_DROPPED:
            self.skip += 1
            return
        if self.skip or tag not in JOURNAL_TAGS:
            return
        kept = []
        for name, value in attrs:
            if name not in JOURNAL_ATTRS.get(tag, ()) or value is None:
                continue
            value = value.strip()
            if name == "href" and not re.match(r"(https?:|mailto:)", value, re.I):
                continue
            if name != "href" and not value.isdigit():
                continue
            kept.append(f' {name}="{html.escape(value, quote=True)}"')
        if tag == "a" and kept:
            kept.append(' rel="noopener noreferrer nofollow" target="_blank"')
        self.out.append(f"<{tag}{''.join(kept)}>")
        if tag not in JOURNAL_VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag in JOURNAL_DROPPED:
            return
        self.handle_starttag(tag, attrs)
        if tag in JOURNAL_TAGS and tag not in JOURNAL_VOID and not self.skip and self.open[-1:] == [tag]:
            self.out.append(f"</{self.open.pop()}>")

    def handle_endtag(self, tag):
        if tag in JOURNAL_DROPPED:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag in JOURNAL_VOID or tag not in self.open:
            return
        while self.open:             # what the student left open inside it closes too
            last = self.open.pop()
            self.out.append(f"</{last}>")
            if last == tag:
                break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def journal_clean(text):
    """A student's HTML rebuilt from JOURNAL_TAGS and JOURNAL_ATTRS alone: any
    other tag's text kept as text, a script's or a style's dropped with it, and
    every tag left open closed."""
    p = JournalClean()
    p.feed(text or "")
    p.close()
    return "".join(p.out) + "".join(f"</{t}>" for t in reversed(p.open))


def journal_courses(profile):
    """[(name, [section labels])]: each course in the courses file, then each
    name the quiz defaults give sections to, all of whose sections are there."""
    labels = labels_of(profile)
    groups = [(g, B.section_labels(keys["sections"])) for g, keys in defaults_of(profile)[0].items()
              if keys.get("sections") and g not in labels]
    return [(label, [label]) for label in labels] + [
        (g, parts) for g, parts in groups if parts and all(p in labels for p in parts)]


def journal_read(profile, labels, want=None):
    """(entries, sections, problems) for the course made of these labels. An
    entry is a dict of when, day, section, uid, name, key and html; a section of
    its label, its folder's name and its students as [(key, name, uid)], one for
    each Brightspace section when a course has several; a problem a line
    saying why a section was not read. want names the folder; without it, the
    one whose name holds "journal". Raises JournalPick with the folders to pick
    among when that finds none or several."""
    with JOURNAL_LOCK:
        lock = JOURNAL_LOCKS.setdefault(profile["session"] or "", threading.Lock())
    entries, sections, problems = [], [], []
    with lock:
        try:
            s = B.open_session(argparse.Namespace(base_url=None, json=False), session=profile["session"])
            le, lp = s.versions()
        except (B.Failed, B.NotLoggedIn) as e:
            return [], [], [f"Not logged in to Brightspace: {e}"]
        for label in labels:
            try:
                ou = B.course_site(label, profile["courses"]).ou
                me = profile["session"]
                fs = journal_kept(("folders", me, ou), JOURNAL_STILL, lambda: B.folders(s, ou))
                if want:
                    hits = [f for f in fs if f["Name"].strip().lower() == want.strip().lower()]
                else:
                    hits = [f for f in fs if "journal" in f["Name"].lower()]
                if len(hits) != 1:
                    raise JournalPick(label, fs, want, len(hits))
                folder = hits[0]
                def maybe(path):
                    try:
                        return s.api(path) or []
                    except B.Failed:
                        return []
                got = journal_kept(("entries", me, ou, folder["Id"]), JOURNAL_ENTRIES,
                                   lambda: B.entries(s, ou, folder["Id"]))
                roster = journal_kept(("classlist", me, ou), JOURNAL_STILL,
                                      lambda: s.api(f"/d2l/api/le/{le}/{ou}/classlist/"))
                # One Brightspace course may hold several sections, 100's 01 and
                # 99 (2026-12-06); each lists its students.
                parts = journal_kept(("sections", me, ou), JOURNAL_STILL,
                                     lambda: maybe(f"/d2l/api/lp/{lp}/{ou}/sections/"))
                news = journal_kept(("news", me, ou), JOURNAL_NEWS, lambda: maybe(f"/d2l/api/le/{le}/{ou}/news/"))
            except JournalPick:
                raise
            except (B.Failed, B.NotLoggedIn, OSError, ValueError) as e:
                problems.append(f"{label}: {e}")
                continue
            # The prompts that went out as announcements: published, and named
            # for the Journal, Class 27, Closing Journal (Artem's, 2026-12-06).
            notes = sorted(({"when": B.local_dt(n.get("StartDate")),
                             "title": re.sub(r"^\s*Class\s+\d+\s*,\s*", "", n.get("Title") or "").strip(),
                             "html": journal_clean((n.get("Body") or {}).get("Html") or "")}
                            for n in news if n.get("IsPublished") and n.get("StartDate")
                            and "journal" in (n.get("Title") or "").lower()), key=lambda n: n["when"])
            people = {str(p.get("Identifier")): p for p in roster}
            # Who is in which section, when the course has more than one: a
            # section is named by its number, CMSC-100-99-Fall 2026 is 99.
            where = {}
            if len(parts) > 1:
                for part in sorted(parts, key=lambda x: x.get("Name") or ""):
                    # CMSC-100-99-Fall 2026: the number after the course's own
                    number = re.match(r"\s*[A-Za-z]+-\w+-(\d{2,3})\b", part.get("Name") or "")
                    name = f"Section {number.group(1)}" if number else (part.get("Name") or "").strip()
                    name = f"{label}, {name}" if len(labels) > 1 else name
                    for uid in part.get("Enrollments") or []:
                        where.setdefault(str(uid), name)
            order = list(dict.fromkeys(where.values()))
            unplaced = f"{label}, no section" if len(labels) > 1 else "No section"

            def key_of(p):
                return ((p.get("LastName") or "").lower(), (p.get("FirstName") or "").lower())

            def name_of(p):
                return " ".join(filter(None, (p.get("FirstName"), p.get("LastName")))) or p.get("DisplayName") or "?"
            for when, display, uid, sub in got:
                p = people.get(str(uid)) or {"DisplayName": display, "LastName": display}
                comment = sub.get("Comment") or {}
                body = comment.get("Html") or ""
                entries.append({"when": when, "day": when.date(), "uid": str(uid),
                                "section": where.get(str(uid), unplaced) if where else label,
                                "name": name_of(p), "key": key_of(p),
                                "html": journal_clean(body) if body.strip() else
                                f"<p>{html.escape(comment.get('Text') or '(no text)')}</p>"})
            learners = [p for p in roster
                        if re.search(r"student|learner", p.get("ClasslistRoleDisplayName") or "", re.I)]
            if not where:
                sections.append({"label": label, "folder": folder["Name"], "notes": notes,
                                 "students": sorted((key_of(p), name_of(p), str(p.get("Identifier")))
                                                    for p in learners)})
                continue
            stray = any(where.get(str(p.get("Identifier"))) is None for p in learners) or any(
                str(uid) not in where for _, _, uid, _ in got)
            for name in order + ([unplaced] if stray else []):
                sections.append({"label": name, "folder": folder["Name"], "notes": notes,
                                 "students": sorted((key_of(p), name_of(p), str(p.get("Identifier")))
                                                    for p in learners
                                                    if where.get(str(p.get("Identifier")), unplaced) == name)})
    return entries, sections, problems


class JournalPick(Exception):
    """No one folder to read: the course's folders, to pick from."""

    def __init__(self, label, folders, want, found):
        super().__init__(label)
        self.label, self.folders, self.want, self.found = label, folders, want, found


def short_day(day):
    return f"{day:%a} {day.day} {day:%b}"


JOURNAL_GAP = dt.timedelta(minutes=10)     # a pause this long starts a new write
JOURNAL_LEAD = dt.timedelta(minutes=20)    # how long before a write its prompt may have gone out


def journal_writes(mine, notes):
    """One section's entries on one day, as the writes they came in: runs of
    entries with no pause of JOURNAL_GAP between them, oldest first. Each is a
    dict of start, end, entries and its prompt, the announcement that went out
    in the JOURNAL_LEAD before it or during it, or None: a prediction never
    announced. Each announcement is one write's at most; those of the day that
    no write took come back too, as (writes, unanswered)."""
    writes = []
    for e in sorted(mine, key=lambda e: e["when"]):
        if writes and e["when"] - writes[-1]["end"] < JOURNAL_GAP:
            writes[-1]["entries"].append(e)
            writes[-1]["end"] = e["when"]
        else:
            writes.append({"start": e["when"], "end": e["when"], "entries": [e], "prompt": None})
    day = writes[0]["start"].date() if writes else None
    left = [n for n in notes if day and n["when"].date() == day]
    for w in writes:
        near = [n for n in left if w["start"] - JOURNAL_LEAD <= n["when"] <= w["end"]]
        if near:
            # the last that went out before it began, or else the first during it
            before = [n for n in near if n["when"] <= w["start"]]
            w["prompt"] = before[-1] if before else near[0]
            left.remove(w["prompt"])
    return writes, left


def write_title(w):
    span = f'{w["start"]:%H:%M}' + (f'–{w["end"]:%H:%M}' if w["end"] - w["start"] >= dt.timedelta(minutes=1) else "")
    return (f'{w["prompt"]["title"]}, written {span}' if w["prompt"] else f"Written {span}, no announcement")


def journal_roll(entries, sections):
    """Each section's people, in order of last name: its students, and anyone
    else who wrote, someone since dropped; each a dict of uid, name and key."""
    out = []
    for s in sections:
        seen = {uid: {"uid": uid, "name": name, "key": key} for key, name, uid in s["students"]}
        for e in entries:
            if e["section"] == s["label"] and e["uid"] not in seen:
                seen[e["uid"]] = {"uid": e["uid"], "name": e["name"], "key": e["key"]}
        out.append((s, sorted(seen.values(), key=lambda p: (p["key"], p["name"]))))
    return out


def journal_people(entries, sections, by_day, base, several, grid):
    """By student: each one's count of days, entries and the last day they
    wrote; or, as a grid, which days each wrote on, each cell that day's page
    at their entry."""
    esc = html.escape
    days = sorted(by_day)
    wrote = {}
    for e in entries:
        wrote.setdefault((e["section"], e["uid"]), []).append(e)
    out = []
    for s, people in journal_roll(entries, sections):
        if several:
            out.append(f'<h2 class="part">{esc(s["label"])}</h2>')
        held = [d for d in days if any(e["section"] == s["label"] for e in by_day[d])]
        rows = ""
        for person in people:
            theirs = wrote.get((s["label"], person["uid"]), [])
            on = {}
            for e in theirs:
                on[e["day"]] = on.get(e["day"], 0) + 1
            name = f'<a href="{base}&amp;student={esc(person["uid"])}">{esc(person["name"])}</a>'
            if grid:
                cells = "".join(
                    f'<td><a href="{base}&amp;day={d.isoformat()}#s{esc(person["uid"])}" '
                    f'title="{esc(short_day(d))}">{on[d] if on[d] > 1 else "&check;"}</a></td>'
                    if d in on else "<td></td>" for d in held)
                rows += f"<tr><td>{name}</td>{cells}<td>{len(on)}</td></tr>"
            else:
                last = max(on) if on else None
                rows += (f"<tr><td>{name}</td><td>{len(on)} of {len(held)}</td><td>{len(theirs)}</td>"
                         f"<td>{esc(short_day(last)) if last else '—'}</td></tr>")
        if grid:
            head = ("<tr><th>Student</th>" + "".join(f'<th title="{esc(short_day(d))}">{d.month}/{d.day}</th>'
                                                    for d in held) + "<th>Days</th></tr>")
            out.append(f'<div class="wide"><table class="grid">{head}{rows}</table></div>')
        else:
            out.append(f'<table class="people"><tr><th>Student</th><th>Days written</th><th>Entries</th>'
                       f"<th>Last</th></tr>{rows}</table>")
    return out


def journal_student(entries, sections, uid, base, several):
    """Everything one student wrote, newest first, a day at a time, with the
    students before and after them a click away."""
    esc = html.escape
    roll = [(s, p) for s, people in journal_roll(entries, sections) for p in people]
    at = next((i for i, (_, p) in enumerate(roll) if p["uid"] == uid), None)
    if at is None:
        return ["<p class=\"bad\">No such student in this course.</p>"]
    s, person = roll[at]
    theirs = sorted((e for e in entries if e["uid"] == uid), key=lambda e: e["when"], reverse=True)
    held = {e["day"] for e in entries if e["section"] == s["label"]}
    days = sorted({e["day"] for e in theirs}, reverse=True)
    step = lambda i, text: f'<a href="{base}&amp;student={esc(roll[i][1]["uid"])}">{text}</a>'
    nav = ('<p class="nav"><span>' + (step(at - 1, f"&larr; {esc(roll[at - 1][1]['name'])}") if at else "")
           + f'</span><a href="{base}&amp;view=students">Every student</a><span>'
           + (step(at + 1, f"{esc(roll[at + 1][1]['name'])} &rarr;") if at + 1 < len(roll) else "")
           + "</span></p>")
    out = [f"<h3>{esc(person['name'])}" + (f' <span class="stamp">{esc(s["label"])}</span>' if several else "")
           + "</h3>", nav,
           f"<p>{len(theirs)} entries on {len(days)} of the {len(held)} days the Journal has entries"
           + (f", the last {esc(short_day(days[0]))}" if days else "") + ".</p>"]
    for d in days:
        out.append(f'<h3 class="student"><a href="{base}&amp;day={d.isoformat()}#s{esc(uid)}">'
                   f"{d:%A}, {d.day} {d:%B %Y}</a></h3>")
        writes, _ = journal_writes([e for e in entries if e["section"] == s["label"] and e["day"] == d],
                                   s.get("notes") or [])
        for w in writes:
            for e in w["entries"]:
                if e["uid"] == uid:
                    out.append(f'<div class="entry"><p class="stamp">{esc(write_title(w))}'
                               + (f' &middot; {e["when"]:%H:%M}' if len(w["entries"]) > 1 else "")
                               + f'</p>{e["html"]}</div>')
    if days:
        out.append(nav)
    return out


def journal_part(profile, rows, q):
    """The Journal tab: (its body, no script)."""
    esc = html.escape
    me = urllib.parse.quote(profile["name"])
    named = {label: name for label, _, name in rows}
    courses = journal_courses(profile)
    chosen = dict(courses).get(q.get("course", ""))
    if not chosen:
        if not courses:
            return [f"<p>No courses are listed in {esc(str(profile['courses'] or B.COURSES_FILE))}.</p>"], ""
        items = "".join(
            f'<li><a href="/journal?as={me}&amp;course={urllib.parse.quote(c)}">{esc(c)}</a>'
            + (f' <span class="name">{esc(named.get(c, ""))}</span>' if named.get(c) else
               f' <span class="name">sections {esc(", ".join(parts))}</span>' if len(parts) > 1 else "")
            + "</li>" for c, parts in courses)
        return [JOURNAL_STYLE, '<h2 class="part">The Journal, by day</h2>'
                "<p class=\"hint\">Each course's Journal folder, every student's entries for a day on one page.</p>"
                f"<ul>{items}</ul>"], ""
    course, want = q["course"], q.get("folder") or None
    base = f"/journal?as={me}&amp;course={urllib.parse.quote(course)}" + (
        f"&amp;folder={urllib.parse.quote(want)}" if want else "")
    out = [JOURNAL_STYLE, f'<p><a href="/journal?as={me}">All courses</a></p>']
    try:
        entries, sections, problems = journal_read(profile, chosen, want)
    except JournalPick as e:
        said = (f"No folder in {e.label} is called {want!r}." if want else
                f"{e.label} has {'no folder whose name holds' if not e.found else 'several folders named with'} "
                "“journal”.")
        picks = "".join(f'<li><a href="/journal?as={me}&amp;course={urllib.parse.quote(course)}&amp;folder='
                        f'{urllib.parse.quote(f["Name"])}">{esc(f["Name"])}</a></li>' for f in e.folders)
        return out + [f'<h2 class="part">{esc(course)}</h2><p>{esc(said)} Which folder is its Journal?</p>'
                      f"<ul>{picks}</ul>"], ""
    folders = sorted({s["folder"] for s in sections})
    out.append(f'<h2 class="part">The Journal in {esc(course)}</h2>'
               + (f'<p class="hint">The folder <em>{esc(", ".join(folders))}</em>, read at '
                  f"{time.strftime('%H:%M:%S')}; a reload reads it again after ten seconds.</p>" if folders else "")
               + "".join(f'<p class="bad">{esc(p)}</p>' for p in problems))
    by_day = {}
    for e in entries:
        by_day.setdefault(e["day"], []).append(e)
    several = len(sections) > 1
    view = q.get("view") or ""
    if not q.get("day") and not q.get("student"):
        tabs = [("", "By day"), ("students", "By student"), ("grid", "Who wrote when")]
        out.append('<p class="views">' + " · ".join(
            f"<strong>{label}</strong>" if v == view else
            f'<a href="{base}{f"&amp;view={v}" if v else ""}">{label}</a>' for v, label in tabs) + "</p>")
    if q.get("student"):
        return out + journal_student(entries, sections, q["student"], base, several), ""
    if view in ("students", "grid") and by_day:
        return out + journal_people(entries, sections, by_day, base, several, view == "grid"), ""
    if not q.get("day"):
        if not by_day:
            return out + (["<p>No entries yet.</p>"] if not problems else []), ""
        head = ("<tr><th>Day</th><th>Students</th>"
                + "".join(f"<th>{esc(s['label'])}</th>" for s in sections if several)
                + "<th>Entries</th><th>Writes</th></tr>")
        body = ""
        for day in sorted(by_day, reverse=True):
            here = by_day[day]
            per = "".join(f"<td>{len({e['key'] for e in here if e['section'] == s['label']}) or ''}</td>"
                          for s in sections if several)
            said = []
            for s in sections:
                writes, _ = journal_writes([e for e in here if e["section"] == s["label"]], s.get("notes") or [])
                said += [w["prompt"]["title"] if w["prompt"] else f'{w["start"]:%H:%M}' for w in writes]
            body += (f'<tr><td><a href="{base}&amp;day={day.isoformat()}">{esc(short_day(day))} {day.year}</a></td>'
                     f"<td>{len({(e['section'], e['key']) for e in here})}</td>{per}<td>{len(here)}</td>"
                     f'<td class="writes">{esc(", ".join(dict.fromkeys(said)))}</td></tr>')
        return out + [f'<table class="days">{head}{body}</table>'], ""
    try:
        on = dt.date.fromisoformat(q["day"])
    except ValueError:
        return out + ["<p class=\"bad\">That is not a day.</p>"], ""
    written = sorted(by_day)
    before, after = [d for d in written if d < on], [d for d in written if d > on]
    nav = ('<p class="nav"><span>'
           + (f'<a href="{base}&amp;day={before[-1].isoformat()}">&larr; {esc(short_day(before[-1]))}</a>'
              if before else "") + f'</span><a href="{base}">Every day</a><span>'
           + (f'<a href="{base}&amp;day={after[0].isoformat()}">{esc(short_day(after[0]))} &rarr;</a>'
              if after else "") + "</span></p>")
    today = by_day.get(on, [])
    out.append(f"<h3>{on:%A}, {on.day} {on:%B %Y}</h3>" + nav
               + (f"<p>{len({(e['section'], e['key']) for e in today})} students, {len(today)} entries.</p>"
                  if today else ""))
    # Each write a framed section of its own, and an outline of them beside the
    # page, kept in view as it scrolls, to move between them (Artem, 2026-12-08).
    anchored, body, outline, k = set(), [], [], 0
    for s in sections:
        mine = [e for e in today if e["section"] == s["label"]]
        if several:
            body.append(f'<h2 class="part">{esc(s["label"])}</h2>')
        items = []
        writes, unanswered = journal_writes(mine, s.get("notes") or [])
        if not writes:
            body.append("<p>No entries this day.</p>")
        for w in writes:
            k += 1
            people = {}
            for e in sorted(w["entries"], key=lambda e: (e["key"], e["when"])):
                people.setdefault((e["key"], e["name"]), []).append(e)
            n = len(people)
            items.append(f'<li><a href="#w{k}">{esc(w["prompt"]["title"] if w["prompt"] else "No announcement")}</a>'
                         f' <span class="stamp">{w["start"]:%H:%M} &middot; {n} student{"s" * (n != 1)}</span></li>')
            part = [f'<section class="write" id="w{k}">'
                    f'<h3 class="write">{esc(write_title(w))} <span class="stamp">{n} student{"s" * (n != 1)}'
                    + (f', {len(w["entries"])} entries' if len(w["entries"]) > n else "") + "</span></h3>"]
            if w["prompt"]:
                part.append(f'<div class="prompt"><p class="stamp">Posted {w["prompt"]["when"]:%H:%M}</p>'
                            f'{w["prompt"]["html"]}</div>')
            for (_, name), theirs in people.items():
                uid = theirs[0]["uid"]
                mark = "" if uid in anchored else f' id="s{esc(uid)}"'
                anchored.add(uid)
                part.append(f'<h4 class="student"{mark}><a href="{base}&amp;student={esc(uid)}">'
                            f'{esc(name)}</a> <span class="stamp">'
                            f'{", ".join(f"{e["when"]:%H:%M}" for e in theirs)}</span></h4>')
                for e in theirs:
                    part.append(f'<div class="entry">{e["html"]}</div>')
            missing = [name for key, name, _ in s["students"] if key not in {k for k, _ in people}]
            if missing:
                part.append(f'<p class="missing">Not in this write: {esc(", ".join(missing))}.</p>')
            body.append("".join(part) + "</section>")
        for note in unanswered:
            k += 1
            items.append(f'<li class="quiet"><a href="#w{k}">{esc(note["title"])}</a>'
                         f' <span class="stamp">{note["when"]:%H:%M} &middot; no entries</span></li>')
            body.append(f'<section class="write quiet" id="w{k}"><h3 class="write">{esc(note["title"])}, posted '
                        f'{note["when"]:%H:%M} <span class="stamp">no entries near it</span></h3>'
                        f'<div class="prompt">{note["html"]}</div></section>')
        if items:
            outline.append((f'<li class="sec">{esc(s["label"])}<ul>{"".join(items)}</ul></li>' if several
                            else "".join(items)))
    if today:
        out.append('<div class="jday"><nav class="outline" aria-label="This day\'s writes">'
                   f'<p class="stamp">This day\'s writes</p><ul>{"".join(outline)}</ul></nav>'
                   f'<div class="writes">{"".join(body)}</div></div>')
    else:
        out += body
    if today:
        out.append(nav)
    return out, ""


# --- Announcements -----------------------------------------------------------
# A course's announcements, newest first, five at a time with more a click away;
# each one deleted by a button, through the API, which deletes them; and a new one
# posted from Markdown in a box always at the top, now or at a time, through the
# Announcements tool's own form, since the API refuses to create one: bs-drive's
# announce, as a job (Artem, 2026-12-09). The bodies are HTML, so the tab runs
# under the Journal's policy and shows them cleaned.

DRIVE_SCRIPT = HERE / "extras" / "bs-drive" / "bs-drive.py"
NEWS_STEP = 5
NEWS_STYLE = """<style>
.news { border: 1px solid var(--line); border-radius: 8px; background: var(--box); padding: .4rem 1rem .6rem;
        margin: 0 0 1rem; }
.news h3 { font-size: 1.05rem; margin: .5rem 0 .2rem; }
.news .body { border-top: 1px solid var(--line); margin-top: .4rem; padding-top: .2rem; }
.news .body h1, .news .body h2, .news .body h3 { font-size: 1rem; margin: .6rem 0 .3rem; }
.news form { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; margin: .5rem 0 0; }
.news form label { display: flex; gap: .3rem; align-items: center; margin: 0; font-size: .9rem; color: var(--muted); }
.status { font-size: .8rem; padding: .05rem .45rem; border-radius: 4px; border: 1px solid var(--line); color: var(--muted); }
.status.published { color: var(--ok); border-color: var(--ok); }
.when-row { display: flex; gap: .5rem 1rem; align-items: center; flex-wrap: wrap; }
.when-row label { display: flex; gap: .35rem; align-items: center; margin: 0; }
.when-row input[type=datetime-local] { width: auto; }
</style>"""


def news_items(profile, label):
    """(the course's announcements newest first, its org unit id), as the session reads them."""
    s = B.open_session(argparse.Namespace(base_url=None, json=False), session=profile["session"])
    le, _ = s.versions()
    ou = B.course_site(label, profile["courses"]).ou
    items = s.api(f"/d2l/api/le/{le}/{ou}/news/") or []
    return sorted(items, key=lambda n: n.get("StartDate") or "", reverse=True), ou


def news_status(n):
    """published, a draft, or a draft or scheduled: the API reads a draft and one
    published to appear later alike, not published, with no field between them,
    so one dated ahead could be either; one dated past can only be a draft
    (read off 120's, 2026-12-09: Artem's Scratch draft, dated the 31st)."""
    if n.get("IsPublished"):
        return "published"
    start = n.get("StartDate") or ""
    return ("draft or scheduled" if start > dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            else "draft")


def news_part(profile, rows, form, slots):
    """The Announcements tab: (its body, no script)."""
    esc = html.escape
    labels = labels_of(profile)
    if not labels:
        return [f"<p>No courses are listed in {esc(str(profile['courses'] or B.COURSES_FILE))}.</p>"], ""
    named = {label: name for label, _, name in rows}
    course = form.get("course") if form.get("course") in labels else labels[0]
    try:
        count = max(NEWS_STEP, int(form.get("n") or NEWS_STEP))
    except ValueError:
        count = NEWS_STEP
    me = urllib.parse.quote(profile["name"])
    hidden = (f'<input type="hidden" name="token" value="{TOKEN}"><input type="hidden" name="as" value="{esc(profile["name"])}">'
              f'<input type="hidden" name="course" value="{esc(course)}">')
    out = [NEWS_STYLE,
           '<form method="get" action="/announcements" class="row"><input type="hidden" name="as" '
           f'value="{esc(profile["name"])}"><label for="ncourse">Course</label>'
           f'<select id="ncourse" name="course" onchange="{SWITCH}" style="width:auto">'
           + options([(x, f"{x} — {named[x]}" if named.get(x) else x) for x in labels], course)
           + "</select><noscript><button>Show</button></noscript></form>"]
    when = form.get("when") or "now"
    out.append('<h2 class="part" id="post-it">A new announcement</h2>'
               '<form method="post" action="/announce#post-it">' + hidden
               + '<fieldset><legend>The announcement</legend>'
               f'<label>Title<input type="text" name="title" required value="{esc(form.get("title", ""))}"></label>'
               '<label>The text, in Markdown: paragraphs, <code>## headings</code>, <code>- lists</code>, '
               '<code>**bold**</code>, <code>`code`</code>, links, and fenced programs'
               f'<textarea name="body" rows="8" required>{esc(form.get("body", ""))}</textarea></label>'
               '<div class="when-row">'
               f'<label><input type="radio" name="when" value="now"{" checked" if when != "later" else ""}>Now</label>'
               f'<label><input type="radio" name="when" value="later"{" checked" if when == "later" else ""}>At</label>'
               f'<input type="datetime-local" name="start" value="{esc(form.get("start", ""))}"></div>'
               '<p class="hint">It goes out through the Announcements form in a browser, which takes a minute, on a '
               "page of its own that shows each step. A student's name is refused, as everywhere here.</p>"
               '</fieldset><div class="buttons"><button name="action" value="plan">Check, and post nothing</button>'
               '<button name="action" value="go" class="go">Post</button></div></form>' + slots.get("posted", ""))
    try:
        items, _ = news_items(profile, course)
    except (B.Failed, B.NotLoggedIn, OSError) as e:
        return out + [f'<p class="bad">{esc(str(e))}</p>'], ""
    out.append(f'<h2 class="part" id="list-it">Announcements in {esc(course)}</h2>' + slots.get("deleted", ""))
    if not items:
        out.append("<p>None yet.</p>")
    for n in items[:count]:
        status = news_status(n)
        body = (n.get("Body") or {}).get("Html") or html.escape((n.get("Body") or {}).get("Text") or "")
        out.append(f'<div class="news"><h3>{esc(n.get("Title") or "(no title)")}</h3>'
                   f'<div class="when-row"><span class="status {status.split()[0]}">{status}</span>'
                   f'<span class="stamp">appears {esc(B.local(n.get("StartDate")) or "now")}'
                   + (f', gone {esc(B.local(n.get("EndDate")))}' if n.get("EndDate") else "") + "</span></div>"
                   f'<div class="body">{journal_clean(body)}</div>'
                   '<form method="post" action="/unannounce#list-it">' + hidden
                   + f'<input type="hidden" name="id" value="{esc(str(n.get("Id")))}"><input type="hidden" name="n" value="{count}">'
                   '<label><input type="checkbox" name="sure" required>Yes, delete it</label>'
                   '<button class="small remove">Delete</button></form></div>')
    if len(items) > count:
        out.append(f'<p><a href="/announcements?as={me}&amp;course={urllib.parse.quote(course)}&amp;n={count + NEWS_STEP}'
                   f'#list-it">Show {min(NEWS_STEP, len(items) - count)} more</a> '
                   f'<span class="stamp">of {len(items) - count} older</span></p>')
    return out, ""


def run_announce(form, profile, owner=None):
    """bs-drive's announce for the post form: checked here and run there, a plan
    at once, a post as a job; (the command line, exit status, output) or the Job."""
    labels = labels_of(profile)
    course = form.get("course", "")
    if course not in labels:
        raise ValueError(f"{course!r} is not one of your courses")
    title, body = form.get("title", "").strip(), form.get("body", "").replace("\r\n", "\n")
    if not title or not body.strip():
        raise ValueError("an announcement needs a title and its text")
    ou = B.course_site(course, profile["courses"]).ou
    argv = ["announce", str(ou), "--title", title]
    if form.get("when") == "later":
        try:
            start = dt.datetime.fromisoformat(form.get("start", "").strip())
        except ValueError:
            raise ValueError("At wants a date and a time, or choose Now")
        if start <= dt.datetime.now():
            raise ValueError(f"{start:%Y-%m-%d %H:%M} is past; choose Now, or a later time")
        argv += ["--start", f"{start:%Y-%m-%d %H:%M}"]
    tmp = tempfile.mkdtemp(prefix="announce-")
    (pathlib.Path(tmp) / "body.md").write_text(body, encoding="utf-8")
    argv += ["--body", str(pathlib.Path(tmp) / "body.md")]
    back = f"/announcements?as={urllib.parse.quote(profile['name'])}&course={urllib.parse.quote(course)}#list-it"
    if form.get("action") == "go":
        try:
            return Job.start(owner, profile, argv + ["--go"], tmp=tmp, form=form, drive=True, back=back)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    try:
        env = dict(session_env(profile), BS_HOST=urllib.parse.urlsplit(B.DEFAULT_HOST).hostname or "")
        if not env["BS_HOST"]:
            env.pop("BS_HOST")
        r = subprocess.run([sys.executable, str(DRIVE_SCRIPT), *argv], capture_output=True, text=True,
                           timeout=300, env=env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    shown = [x if not x.endswith("body.md") else "body.md" for x in argv]
    return "bs-drive.py " + " ".join(map(shell_word, shown)), r.returncode, (r.stdout + r.stderr).strip()


def run_unannounce(form, profile):
    """delete-announcement for one of the list's buttons."""
    course = form.get("course", "")
    if course not in labels_of(profile):
        raise ValueError(f"{course!r} is not one of your courses")
    if not form.get("sure"):
        raise ValueError("tick Yes, delete it beside the button")
    if not re.fullmatch(r"\d+", form.get("id", "")):
        raise ValueError("no such announcement")
    return command(["delete-announcement", course, form["id"], "--go"], profile)


class Handler(http.server.BaseHTTPRequestHandler):
    access = None      # an Access, behind Cloudflare Access; None on one's own machine

    def log_message(self, *a):
        pass

    def reply(self, code, body, policy=None):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if policy:
            self.send_header("Content-Security-Policy", policy)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def people(self):
        """The sessions the request may act as, or Refused: addressed to the name
        served, from a form of this page if a browser says where it came from,
        and, behind Access, carrying a token Access signed for someone web.ini
        lists."""
        port = self.server.server_address[1]
        if self.access and self.access.problem:
            raise Refused(self.access.problem)
        if self.access:
            hosts, origins = {self.access.host}, {f"https://{self.access.host}"}
        else:
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            origins = {f"http://{h}" for h in hosts}
        if self.headers.get("Host") not in hosts:
            raise Refused("this page is not served under that name")
        if self.headers.get("Origin") not in (None, *origins):
            raise Refused("that form came from another site")
        if not self.access:
            self.email = "you"
            return [YOU]
        self.email, sessions = self.access.who(self.headers)
        return sessions

    def do_GET(self):
        try:
            profiles = self.people()
        except (Refused, OSError, ValueError, B.Failed) as e:
            return self.reply(403, REFUSED.format(why=html.escape(str(e))))
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/job":
            # A job is its starter's: one of theirs, by an id nobody else was shown.
            job = JOBS.get(urllib.parse.parse_qs(u.query).get("id", [""])[0])
            if not job or job.owner != self.email or job.profile not in [p["name"] for p in profiles]:
                return self.reply(404, REFUSED.format(why="No job of yours is at that address; it may have "
                                                          "ended more than six hours ago."))
            return self.reply(200, job_page(job))
        tab = next((t for t, path, _ in TABS if path == u.path), None)
        if not tab:
            return self.reply(404, REFUSED.format(why="Nothing is at that address."))
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        profile = next((p for p in profiles if p["name"] == q.get("as")), profiles[0])
        # A finished job's link to step 2: the shell it made the quiz in, and the course.
        copy = step_two(profile, q["copy"], q["shell"]) if q.get("copy") and q.get("shell") else None
        if tab in ("journal", "announcements"):
            # The Journal shows what students wrote, Announcements what was posted:
            # their own forms, and no script but the session picker's.
            return self.reply(200, page(profiles, profile, tab, q), policy=JOURNAL_POLICY)
        self.reply(200, page(profiles, profile, tab, {"course": q.get("course", "")}, edit=q.get("edit"), copy=copy))

    def do_POST(self):
        try:
            profiles = self.people()
        except (Refused, OSError, ValueError, B.Failed) as e:
            return self.reply(403, REFUSED.format(why=html.escape(str(e))))
        where = urllib.parse.urlsplit(self.path).path
        if where not in ("/make", "/setup-quiz", "/copy-quiz", "/defaults", "/checklist", "/announce", "/unannounce"):
            return self.reply(404, REFUSED.format(why="Nothing is at that address."))
        size = int(self.headers.get("Content-Length") or 0)
        if size > 2_000_000:
            return self.reply(413, REFUSED.format(why="That is more than a quiz file; nothing was run."))
        fields = urllib.parse.parse_qs(self.rfile.read(size).decode("utf-8"), keep_blank_values=True)
        form = {k: (v if k in ("to", "d_sections", "item_text", "item_due") else v[0]) for k, v in fields.items()}
        if not secrets.compare_digest(form.get("token", ""), TOKEN):
            return self.reply(403, REFUSED.format(why="That form is from an earlier run of this page, or from "
                                                      "somewhere else. Reload the page and try again."))
        profile = next((p for p in profiles if p["name"] == form.get("as", profiles[0]["name"])), None)
        if profile is None:
            return self.reply(403, REFUSED.format(why=f"You may not act as {html.escape(form.get('as', ''))}."))
        if where in ("/announce", "/unannounce"):
            return self.news_post(where, form, profiles, profile)
        slot = {"/make": "made", "/setup-quiz": "made_file", "/copy-quiz": "copied", "/defaults": "saved",
                "/checklist": "posted"}[where]
        tab = "checklists" if where == "/checklist" else "quizzes"
        action, csv, copy, edit = form.get("action"), None, None, None
        try:
            if where == "/checklist":
                line, code, output = run_checklist(form, profile)
            elif where in ("/make", "/setup-quiz"):
                ran = (run_make if where == "/make" else run_setup)(form, profile, owner=self.email)
                if isinstance(ran, Job):
                    self.send_response(303)
                    self.send_header("Location", f"/job?id={ran.id}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if where == "/make":
                    line, code, output = ran
                else:
                    line, code, output, csv = ran
            elif where == "/copy-quiz":
                job = run_copy(form, profile, owner=self.email)
                self.send_response(303)
                self.send_header("Location", f"/job?id={job.id}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif action == "load":
                return self.reply(200, page(profiles, profile, tab, form, edit=form.get("dcourse", "").strip(),
                                            fresh=True))
            else:
                line, code, output = run_defaults(form, profile)
                edit = form.get("dcourse", "").strip()
        except ValueError as e:
            note = f'<section class="result"><h2 class="bad">Not run</h2><p>{html.escape(str(e))}</p></section>'
            return self.reply(200, page(profiles, profile, tab, form, {slot: note},
                                        edit=form.get("dcourse", "").strip() if where == "/defaults" else None,
                                        fresh=isinstance(e, NotLoaded)))
        except subprocess.TimeoutExpired:
            note = ('<section class="result"><h2 class="bad">Still running after half an hour</h2>'
                    "<p>Look in Brightspace before trying again.</p></section>")
            return self.reply(200, page(profiles, profile, tab, form, {slot: note}))
        if where == "/checklist":
            verdict = "Stopped" if code else "Posted" if action == "go" else "Checked: nothing sent"
        elif where == "/copy-quiz":
            verdict = "Stopped" if code else "Copied" if action == "copy" else "Checked: nothing sent"
        elif where == "/defaults":
            verdict = "Not saved" if code else "Saved"
        elif code:
            verdict = "Not what the plan says, or not compared: below is why" if action == "check" else "Stopped"
        else:
            verdict = {"go": "Made", "check": "Brightspace has what the plan says"}.get(action, "Checked: nothing sent")
        extra = ""
        if csv and not code:
            data = base64.b64encode(csv[1].encode("utf-8")).decode()
            extra = (f'<p><a download="{html.escape(csv[0])}" href="data:text/csv;charset=utf-8;base64,{data}">'
                     f"Download {html.escape(csv[0])}</a>, the questions for the Question Library's "
                     "Import, made from the file.</p>")
        if where == "/make" and form.get("route") == "shell" and action == "go" and not code:
            # Step 1 done: step 2 is ready, once the questions are in the shell.
            copy = step_two(profile, form.get("course", ""), form.get("shell"))
            extra += (f"<p>Next, its questions, in {html.escape(form.get('shell', ''))}; then step 2 below "
                      "copies it on, ready as it is.</p>")
        self.reply(200, page(profiles, profile, tab, form, {slot: result(verdict, code == 0, line, output, extra)},
                             edit=edit, copy=copy, fresh=where == "/defaults" and not code))


def news_post(self, where, form, profiles, profile):
    """The Announcements tab's two forms: post one, or delete one."""
    slot = "posted" if where == "/announce" else "deleted"
    try:
        if where == "/announce":
            ran = run_announce(form, profile, owner=self.email)
            if isinstance(ran, Job):
                self.send_response(303)
                self.send_header("Location", f"/job?id={ran.id}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            line, code, output = ran
            verdict = "Not posted" if code else "Checked: nothing posted"
        else:
            line, code, output = run_unannounce(form, profile)
            verdict = "Not deleted" if code else "Deleted"
            form = {k: v for k, v in form.items() if k in ("course", "n")}
        note = result(verdict, code == 0, line, output)
    except ValueError as e:
        note = f'<section class="result"><h2 class="bad">Not run</h2><p>{html.escape(str(e))}</p></section>'
    except subprocess.TimeoutExpired:
        note = '<section class="result"><h2 class="bad">Still running after five minutes</h2></section>'
    self.reply(200, page(profiles, profile, "announcements", form, {slot: note}), policy=JOURNAL_POLICY)


Handler.news_post = news_post


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--access", metavar="WEB_INI", help="serve behind Cloudflare Access, as web.ini says")
    p.add_argument("--port", type=int, default=8140, help="default 8140")
    p.add_argument("--no-browser", action="store_true", help="do not open the page in a browser")
    args = p.parse_args(argv)
    try:
        Handler.access = Access(args.access) if args.access else None
    except (OSError, B.Failed) as e:
        sys.exit(f"brightspace-web.py: {e}")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    if Handler.access:
        print(f"serving {url} for https://{Handler.access.host or '(no host yet)'}/ behind Cloudflare Access"
              + (f"; {Handler.access.problem}, so everything is refused" if Handler.access.problem else ""),
              flush=True)
    else:
        print(f"serving {url} as you; Ctrl-C stops it", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
