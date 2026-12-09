#!/usr/bin/env python3
"""Check a rewrite for repeated phrases and stock article scaffolding.

These are tells that no voice file lists, so check-do-not.py cannot see
them. Each one is flagged only when the rewrite has it more often than the
input does: a phrase or a closing line the author wrote is the author's own.

Prints one line per problem on stdout:
  REPEATED "made by people" x3          a phrase of 3 to 6 words, 3+ uses
  REPEATED-OPENER "That being said," x2 a sentence opener of 2 to 4 words
                                        before a comma, 2+ uses
  TEMPLATE-INTRO "In this post I'll cover"      a roadmap of the piece
  TEMPLATE-CLOSER "If you run it ... I'd like to hear"  an invitation to
                                        reply, as at the end of a blog post

A phrase made only of small words ("one of the", "it is a") or with a
digit in it (a name, version or date such as "qwen4 35b") is never
REPEATED. Frontmatter, code fences, URLs, link targets, wiki links and
inline code are skipped. Matching is case-insensitive, with curly
apostrophes read as straight ones.

Exit status: 0 nothing found, 1 one or more problems, 2 bad arguments or an
unreadable file. Standard library only; no network.
"""
from __future__ import annotations
import argparse
import re
import sys
from collections import Counter
from pathlib import Path

# Small words: a phrase made only of these is not a tell.
STOPWORDS = frozenset("""
a an the and or but nor so yet if then than that this these those there here
of in on at to for from by with without into onto over under about as up down
out off is are was were be been being am do does did done have has had having
it its it's i i'm i'd i'll i've me my we our us you your he she they them their
his her what which who whom when where why how not no all any some each one
can could will would should may might must just also only very more most
""".split())

WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
# Clause breaks: an n-gram never runs across one.
CLAUSE_BREAK = re.compile(r"[.!?;:()\[\]\"\n]+")
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")
OPENER = re.compile(r"^[\s>*_#-]*((?:[A-Za-z']+ ){1,3}[A-Za-z']+),")
FENCE = re.compile(r"^\s*(```|~~~)")
FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
# Not prose: URLs, link targets, wiki links and inline code.
NOT_PROSE = re.compile(r"https?://\S+|\]\([^)]*\)|\[\[[^\]]*\]\]|`[^`\n]*`")

TEMPLATES = (
    ("TEMPLATE-INTRO", re.compile(
        r"\bin this (?:post|article|piece|guide|write-?up|tutorial)\b"
        r"[^.!?\n]{0,40}?\b(?:i'll|i will|i'm going to|we'll|we will|you'll|you will)"
        r"\s+(?:\w+\s+){0,2}?(?:cover|walk|explain|show|go over|look at|learn|see|share)\b",
        re.IGNORECASE)),
    ("TEMPLATE-INTRO", re.compile(
        r"\bthis (?:post|article|piece|guide|write-?up|tutorial) "
        r"(?:covers|walks through|explains|shows|looks at|goes over)\b", re.IGNORECASE)),
    ("TEMPLATE-INTRO", re.compile(
        r"\bhere's what (?:i'll|we'll|you'll) (?:cover|learn|see)\b", re.IGNORECASE)),
    ("TEMPLATE-CLOSER", re.compile(
        r"\bif you\b[^.!?\n]{0,120}?\b(?:i'd|i would) (?:love|like) to hear\b",
        re.IGNORECASE)),
    ("TEMPLATE-CLOSER", re.compile(
        r"\b(?:let me know|tell me) in the comments\b|\b(?:leave|drop) a comment\b"
        r"|\bshare your (?:thoughts|experiences?) in the comments\b", re.IGNORECASE)),
)


def normalize(text: str) -> str:
    """Curly apostrophes read as straight ones; frontmatter, code fences,
    URLs, link targets, wiki links and inline code dropped."""
    text = text.replace("\u2019", "'").replace("\r\n", "\n")
    text = FRONTMATTER.sub("", text)
    kept, fence = [], None
    for line in text.splitlines():
        m = FENCE.match(line)
        if fence is None and m:
            fence = m.group(1)
        elif fence is not None and line.strip().startswith(fence):
            fence = None
        elif fence is None:
            kept.append(NOT_PROSE.sub(" ", line))
    return "\n".join(kept)


def ngram_counts(text: str, n: int) -> Counter:
    counts: Counter = Counter()
    for clause in CLAUSE_BREAK.split(text.lower()):
        words = WORD.findall(clause)
        for i in range(len(words) - n + 1):
            gram = tuple(words[i:i + n])
            # A gram with a digit is a name, version or date ("qwen4 35b").
            if (not all(w in STOPWORDS for w in gram)
                    and not any(c.isdigit() for w in gram for c in w)):
                counts[gram] += 1
    return counts


def repeated(original: str, rewrite: str) -> list[tuple[str, int]]:
    """Phrases of 3 to 6 words used 3+ times, more often than in the input.

    The longest phrase wins: a shorter one inside a reported phrase is not
    reported again, and two phrases that overlap are joined into one when
    the joined phrase is used just as often.
    """
    found: list[tuple[tuple[str, ...], int]] = []
    for n in range(6, 2, -1):
        before = ngram_counts(original, n)
        for gram, count in ngram_counts(rewrite, n).items():
            if count < 3 or count <= before[gram]:
                continue
            if any(_inside(gram, longer) for longer, _ in found):
                continue
            found.append((gram, count))
    return [(" ".join(g), c) for g, c in _join_overlaps(found, rewrite)]


def _join_overlaps(found: list[tuple[tuple[str, ...], int]],
                   rewrite: str) -> list[tuple[tuple[str, ...], int]]:
    """Join a phrase with one that starts on its last words ("subtitles made
    by" + "made by people") when the joined phrase has the same count."""
    found = list(found)
    joined = True
    while joined:
        joined = False
        for i, (a, ca) in enumerate(found):
            for j, (b, cb) in enumerate(found):
                k = len(b) - 1
                if i == j or ca != cb or a[-k:] != b[:k]:
                    continue
                whole = a + b[k:]
                if ngram_counts(rewrite, len(whole))[whole] == ca:
                    found[i] = (whole, ca)
                    del found[j]
                    joined = True
                    break
            if joined:
                break
    return found


def _inside(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
    k = len(short)
    return any(long[i:i + k] == short for i in range(len(long) - k + 1))


def opener_counts(text: str) -> tuple[Counter, dict[str, str]]:
    counts: Counter = Counter()
    display: dict[str, str] = {}
    for sentence in SENTENCE_BREAK.split(text):
        m = OPENER.match(sentence)
        if m:
            key = m.group(1).lower()
            counts[key] += 1
            display.setdefault(key, m.group(1) + ",")
    return counts, display


def repeated_openers(original: str, rewrite: str) -> list[tuple[str, int]]:
    before, _ = opener_counts(original)
    after, display = opener_counts(rewrite)
    return [(display[k], c) for k, c in after.items() if c >= 2 and c > before[k]]


def templates(original: str, rewrite: str) -> list[tuple[str, str]]:
    """Scaffolding lines, when the rewrite has more of one kind (intro or
    closer) than the input: "This post covers" reworded as "In this post
    I'll cover" is the author's own roadmap, not a new one."""
    found = []
    for label in dict.fromkeys(lbl for lbl, _ in TEMPLATES):
        patterns = [p for lbl, p in TEMPLATES if lbl == label]
        hits = [m for p in patterns for m in p.finditer(rewrite)]
        if len(hits) > sum(len(p.findall(original)) for p in patterns):
            found.extend((label, _short(m.group(0))) for m in hits)
    return found


def _short(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= 60:
        return text
    return text[:25].rstrip() + " ... " + text[-25:].lstrip()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check a rewrite for phrases it repeats more than the "
                    "input does and for stock blog intro and closing lines. "
                    "Exit 0 clean, 1 problems listed on stdout, 2 bad "
                    "arguments or unreadable file.")
    parser.add_argument("--original", required=True, metavar="FILE",
                        help="the input text, before the rewrite")
    parser.add_argument("--rewrite", required=True, metavar="FILE",
                        help="the rewrite to check")
    args = parser.parse_args()
    try:
        original = normalize(Path(args.original).read_text(encoding="utf-8"))
        rewrite = normalize(Path(args.rewrite).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    lines = [f'REPEATED "{p}" x{n}' for p, n in repeated(original, rewrite)]
    lines += [f'REPEATED-OPENER "{p}" x{n}' for p, n in repeated_openers(original, rewrite)]
    lines += [f'{label} "{text}"' for label, text in templates(original, rewrite)]
    for line in lines:
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
