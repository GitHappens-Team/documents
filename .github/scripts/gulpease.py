#!/usr/bin/env python3
"""Gulpease readability index of the documents (metric MPC-IG, Piano di Qualifica).

Usage: gulpease.py [--rev COMMIT] [--chapters] [--dump] [doc-dir ...]

    G = 89 + (300 * sentences - 10 * letters) / words

Only the narrative text counts, from the first \\section on: header, change log,
headings, captions, tables, figures, math, URLs and \\texttt are left out, the
other commands are dropped and their text is kept.
- word: a run of non-blank characters with at least one letter or digit
- letters: alphabetic characters only (accented ones included), no digits
- sentence: ends with . ! ? and, when that is missing, at the end of a list
  item or paragraph (tables, figures and display math also end a paragraph);
  the dots of abbreviations, initials and numbers don't end a sentence

The aggregate (the value in the cruscotto) sums sentences, words and letters of
the documents in RTB/, glossary excluded. Prints a markdown table (also to the
job summary in CI) and warns on the aggregate documents below 40. Never fails.
"""
import argparse
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from glossary import input_order, read_arg, skip_args  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
AGGREGATE_DIR = "RTB/"
EXCLUDED = {"RTB/documenti_interni/glossario"}
ACCEPTABLE, OPTIMAL = 40, 60

SECTIONS = {"section", "subsection", "subsubsection", "paragraph", "subparagraph"}
# commands whose arguments are not narrative text
DROP_ARGS = SECTIONS | {
    "caption", "label", "ref", "pageref", "eqref", "cite", "url", "texttt",
    "input", "include", "includegraphics", "graphicspath", "hypersetup",
    "documentclass", "usepackage", "newcommand", "renewcommand", "setlength",
    "addtolength", "setcounter", "definecolor", "vspace", "hspace", "needspace",
    "Needspace", "pgfplotsset", "glossentry",
    "tipodoc", "datadoc", "versione", "modalita", "orario", "redattori",
    "verificatori", "amministratore", "responsabile", "destinatari", "partecipanti",
}
# the first argument is a link or a color, the next one is text
DROP_FIRST_ARG = {"href", "hyperlink", "glossarylink", "textcolor", "colorbox"}
# end of a unit (list item, paragraph)
BREAKS = {"item", "par", "newpage", "clearpage"}
SKIP_ENVS = {
    "table", "tabular", "tabular*", "tabularx", "xltabular", "longtable", "figure",
    "tikzpicture", "axis", "verbatim", "lstlisting", "minted", "comment",
    "equation", "equation*", "align", "align*", "displaymath",
}
WORDS = {"LaTeX": "LaTeX", "TeX": "TeX"}

CMD_RE = re.compile(r"\\(?:([A-Za-z@]+)\*?|(.))", re.S)
ENV_RE = re.compile(r"\s*\{([^}]*)\}")
# dots that don't end a sentence: abbreviations, initials (T. Vardanega), numbers
ABBREV_RE = re.compile(r"(?<![\w.])(?:e\.g|i\.e|ecc|etc|es|cfr|sez|pag|pagg|pp|fig|tab|nr|n|art"
                       r"|vs|prof|dott|ing|sig|s\.r\.l|s\.p\.a)\.", re.I)
INITIAL_RE = re.compile(r"(?<![\w.])([A-Z])\.(?=\s+[A-Z])")
NUMBER_RE = re.compile(r"(?<=\d)[.,](?=\d)")
END_RE = re.compile(r"[.!?]+(?=[)\]'\"’”»]*(?:\s|$))")


def skip_opt(text, i):
    """Skips a * and an [optional] argument right after a command."""
    if i < len(text) and text[i] == "*":
        i += 1
    if i < len(text) and text[i] == "[":
        i = read_arg(text, i, "[", "]")
    return i


class Scanner:
    """LaTeX to narrative text, units (paragraphs, list items) split by blank lines.
    One per document: the text counts from the document's first \\section on."""

    def __init__(self):
        self.started = False

    def run(self, text):
        out = []
        i = 0
        while i < len(text):
            c = text[i]
            if c == "%":
                end = text.find("\n", i)
                i = len(text) if end < 0 else end
            elif c == "$":
                close = "$$" if text.startswith("$$", i) else "$"
                end = text.find(close, i + len(close))
                i = len(text) if end < 0 else end + len(close)
                out.append("\n\n" if close == "$$" else " ")
            elif c == "\\":
                i = self.command(text, i, out)
            elif c in "{}":
                i += 1
            else:
                out.append(" " if c == "~" else c)
                i += 1
        return "".join(out) if self.started else ""

    def command(self, text, i, out):
        m = CMD_RE.match(text, i)
        name, sym, end = m.group(1), m.group(2), m.end()
        if name is None:
            if sym in "[(":  # \[ display \] and \( inline \) math
                close = text.find("\\]" if sym == "[" else "\\)", end)
                out.append("\n\n" if sym == "[" else " ")
                return len(text) if close < 0 else close + 2
            if sym == "\\":  # line break, maybe \\[1em]
                out.append(" ")
                return skip_opt(text, end)
            out.append(sym if sym in "%&_#$" else " " if sym in " ,;:" else "")
            return end
        if name in ("begin", "end"):
            out.append("\n\n")
            env = ENV_RE.match(text, end)
            if not env:
                return end
            if name == "begin" and env.group(1) in SKIP_ENVS:
                close = text.find(f"\\end{{{env.group(1)}}}", env.end())
                return len(text) if close < 0 else close + len(env.group(1)) + 6
            return skip_opt(text, env.end())
        if name in SECTIONS and not self.started:
            self.started = True
            out.clear()  # header and change log
        if name in DROP_ARGS:
            out.append("\n\n" if name in SECTIONS else " ")
            return skip_args(text, end)
        if name in DROP_FIRST_ARG:
            j = skip_opt(text, end)
            while j < len(text) and text[j] in " \t":
                j += 1
            return read_arg(text, j) if j < len(text) and text[j] == "{" else j
        out.append("\n\n" if name in BREAKS else WORDS.get(name, ""))
        return skip_opt(text, end)


def units(text):
    """(unit, sentences, words, letters) for each unit of the extracted text."""
    text = ABBREV_RE.sub(lambda m: m.group(0).replace(".", ""), text)
    text = NUMBER_RE.sub("", INITIAL_RE.sub(r"\1", text))
    for unit in re.split(r"\n\s*\n", text):
        words = [t for t in unit.split() if any(c.isalnum() for c in t)]
        if not words:
            continue
        ends = list(END_RE.finditer(unit))
        tail = unit[ends[-1].end():] if ends else unit
        sentences = len(ends) + any(c.isalnum() for c in tail)
        yield " ".join(unit.split()), sentences, len(words), sum(c.isalpha() for t in words for c in t)


def count(text):
    s = w = l = 0
    for _, us, uw, ul in units(text):
        s, w, l = s + us, w + uw, l + ul
    return s, w, l


def gulpease(s, w, l):
    return None if w == 0 else 89 + (300 * s - 10 * l) / w


def fmt(g):
    return "N/D" if g is None else f"{g:.1f}".replace(".", ",")


def verdict(g):
    if g is None:
        return "N/D"
    return "Ottimale" if g >= OPTIMAL else "Accettabile" if g >= ACCEPTABLE else "Non accettabile"


def row(name, s, w, l):
    g = gulpease(s, w, l)
    return f"| {name} | {s} | {w} | {l} | {fmt(g)} | {verdict(g)} |"


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True,
                          text=True).stdout.strip()


def extract(rev, dest):
    """Writes the files of commit rev into dest."""
    tar = subprocess.run(["git", "archive", rev], cwd=ROOT, check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        t.extractall(dest, filter="data")


def rel(path, base):
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return str(path)


def report(root, args, source):
    if args.docs:
        docs = [((root / d) if args.rev else Path(d)).resolve() for d in args.docs]
        for d in docs:
            if not (d / "main.tex").exists():
                sys.exit(f"{rel(d, root)}: main.tex not found")
    else:
        docs = sorted(p.parent for p in root.glob("**/main.tex")
                      if ".latex" not in p.relative_to(root).parts)

    inside, outside, warnings = [], [], []
    total = (0, 0, 0)
    for doc in docs:
        name = rel(doc, root)
        scanner = Scanner()
        files = [(f, scanner.run(f.read_text())) for f in input_order(doc)]
        counts = [count(t) for _, t in files]
        s, w, l = (sum(c[k] for c in counts) for k in range(3))
        in_aggregate = name.startswith(AGGREGATE_DIR) and name not in EXCLUDED
        rows = inside if in_aggregate else outside
        rows.append(row(name, s, w, l))
        if args.chapters:
            rows += [row(f"↳ {rel(f, doc)}", *c) for (f, _), c in zip(files, counts) if c[1]]
        if in_aggregate:
            total = (total[0] + s, total[1] + w, total[2] + l)
            g = gulpease(s, w, l)
            if g is not None and g < ACCEPTABLE:
                warnings.append(f"::warning::{name}: indice di Gulpease {fmt(g)}, "
                                f"sotto la soglia accettabile ({ACCEPTABLE})")
        if args.dump:
            print(f"## {name}\n")
            for _, t in files:
                for unit, us, _, _ in units(t):
                    print(f"[{us}] {unit}")
            print()

    head = ["| Documento | Frasi | Parole | Lettere | G | Esito |", "|---|--:|--:|--:|--:|---|"]
    out = ["# Indice di Gulpease", "",
           f"Sorgenti: {source}. Soglie MPC-IG: accettabile ≥ {ACCEPTABLE}, ottimale ≥ {OPTIMAL}."]
    if inside:
        out += ["", f"## Documenti dell'aggregato ({AGGREGATE_DIR}, Glossario escluso)", "", *head, *inside]
    # the aggregate only makes sense over every document
    if inside and not args.docs:
        g = gulpease(*total)
        if g is not None and g < ACCEPTABLE:
            warnings.append(f"::warning::aggregato {AGGREGATE_DIR}: indice di Gulpease {fmt(g)}, "
                            f"sotto la soglia accettabile ({ACCEPTABLE})")
        out.append(row(f"**Aggregato {AGGREGATE_DIR.rstrip('/')}**", *total))
    if outside:
        out += ["", "## Altri documenti (fuori dall'aggregato)", "", *head, *outside]
    out += ["", "<sub>Regole di conteggio: README, sezione \"Indice di Gulpease\". "
            "Testo contato: `python3 .github/scripts/gulpease.py --dump <cartella>`.</sub>"]

    text = "\n".join(out) + "\n"
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(text)
    print(text)
    for w in warnings:
        print(w)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rev", help="measure the sources of this commit instead of the working tree")
    ap.add_argument("--chapters", action="store_true", help="also show one row per file")
    ap.add_argument("--dump", action="store_true",
                    help="print the counted text, one unit per line with its sentences")
    ap.add_argument("docs", nargs="*", help="document folders (default: every main.tex)")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        if args.rev:
            root = Path(tmp).resolve()
            try:
                extract(args.rev, root)
            except subprocess.CalledProcessError:
                sys.exit(f"{args.rev}: commit not found")
            source = f"commit `{git('rev-parse', '--short', args.rev)}`"
        else:
            root = ROOT
            source = f"working tree (HEAD `{git('rev-parse', '--short', 'HEAD')}`)"
        report(root, args, source)


if __name__ == "__main__":
    main()
