"""Both-ways tests for check/check-tells.py.

Each tell must be listed when the rewrite adds it and must pass when the
input already has it: a phrase the author wrote is the author's own.
"""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _load import SKILL, load, run_main

SCRIPT = SKILL / "check" / "check-tells.py"
mod = load(SCRIPT, "check_tells")

LINE = re.compile(r'^(?:REPEATED "[^"]+" x\d+|REPEATED-OPENER "[^"]+," x\d+'
                  r'|TEMPLATE-(?:INTRO|CLOSER) "[^"]+")$')

DRAFT = ("The tool writes subtitles for films. It compares them with subtitles "
         "from a person. The scores were close.")


class CheckTells(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_check(self, original, rewrite):
        (self.tmp / "original.txt").write_text(original, encoding="utf-8")
        (self.tmp / "rewrite.txt").write_text(rewrite, encoding="utf-8")
        result, out = run_main(mod, "--original", str(self.tmp / "original.txt"),
                               "--rewrite", str(self.tmp / "rewrite.txt"))
        lines = out.splitlines()
        for line in lines:
            self.assertRegex(line, LINE)
        return result, lines

    # Repeated phrases.

    def test_phrase_added_three_times_is_listed_once_as_the_longest(self):
        rewrite = ("It writes subtitles made by people. It checks subtitles made "
                   "by people. It scores subtitles made by people.")
        result, lines = self.run_check(DRAFT, rewrite)
        self.assertEqual(result, 1)
        self.assertEqual(lines, ['REPEATED "subtitles made by people" x3'])

    def test_phrase_the_input_already_repeats_passes(self):
        text = "Run it on its own. Test it on its own. Ship it on its own."
        self.assertEqual(self.run_check(text, text), (0, []))

    def test_two_uses_pass(self):
        rewrite = "It runs on its own. It stops on its own."
        self.assertEqual(self.run_check(DRAFT, rewrite), (0, []))

    def test_small_words_only_never_count(self):
        rewrite = "It is one of the best. It is one of the worst. It is one of the rest."
        self.assertEqual(self.run_check(DRAFT, rewrite), (0, []))

    def test_names_versions_and_dates_never_count(self):
        rewrite = ("I used qwen4 35b a3b first. Then qwen4 35b a3b again. "
                   "Last, qwen4 35b a3b on 2026 12 08.")
        self.assertEqual(self.run_check(DRAFT, rewrite), (0, []))

    def test_links_code_and_frontmatter_are_skipped(self):
        rewrite = ("---\nstatus: the draft notes\ntitle: the draft notes\n---\n"
                   "See [the docs](https://x.test/the/draft/notes).\n"
                   "Run `the draft notes` then [[the draft notes]].\n"
                   "```\nthe draft notes\nthe draft notes\n```\n"
                   "Visit https://x.test/the-draft-notes now.")
        self.assertEqual(self.run_check(DRAFT, rewrite), (0, []))

    def test_overlaps_join_only_when_the_joined_phrase_has_the_count(self):
        rewrite = ("We need subtitles made by people. These subtitles made by "
                   "people help. More subtitles made by people now.")
        self.assertEqual(self.run_check(DRAFT, rewrite)[1],
                         ['REPEATED "subtitles made by people" x3'])
        # Three of each half, but the whole phrase only twice: both halves stay.
        rewrite = ("Use subtitles made by people. Use subtitles made by people. "
                   "Use subtitles made by robots. Clips made by people.")
        self.assertEqual(sorted(self.run_check(DRAFT, rewrite)[1]),
                         ['REPEATED "made by people" x3',
                          'REPEATED "use subtitles made by" x3'])

    # Repeated sentence openers.

    def test_opener_added_twice_is_listed(self):
        rewrite = ("The scores were close. That being said, one clip failed. "
                   "It was short. That being said, it matters.")
        self.assertEqual(self.run_check(DRAFT, rewrite),
                         (1, ['REPEATED-OPENER "That being said," x2']))

    def test_opener_used_once_or_already_in_the_input_passes(self):
        once = "That being said, one clip failed. It was short."
        self.assertEqual(self.run_check(DRAFT, once), (0, []))
        twice = once + " That being said, it matters."
        self.assertEqual(self.run_check(twice, twice), (0, []))

    def test_curly_apostrophes_read_as_straight(self):
        rewrite = "That’s right, it works. That’s right, it stops."
        self.assertEqual(self.run_check(DRAFT, rewrite)[1],
                         ["REPEATED-OPENER \"That's right,\" x2"])

    # Scaffolding.

    def test_roadmap_intro_added_is_listed(self):
        rewrite = "In this post I'll cover how it works and how I tested it. " + DRAFT
        self.assertEqual(self.run_check(DRAFT, rewrite),
                         (1, ['TEMPLATE-INTRO "In this post I\'ll cover"']))

    def test_reworded_intro_from_the_input_passes(self):
        original = "This post covers how it works. " + DRAFT
        rewrite = "In this post I'll cover how it works. " + DRAFT
        self.assertEqual(self.run_check(original, rewrite), (0, []))

    def test_reply_closer_added_is_listed(self):
        rewrite = DRAFT + " If you try it on another film, I'd love to hear how it went."
        result, lines = self.run_check(DRAFT, rewrite)
        self.assertEqual(result, 1)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('TEMPLATE-CLOSER "If you try it'))

    def test_comment_closer_added_is_listed(self):
        rewrite = DRAFT + " Let me know in the comments."
        self.assertEqual(self.run_check(DRAFT, rewrite),
                         (1, ['TEMPLATE-CLOSER "Let me know in the comments"']))

    def test_plain_email_ask_passes(self):
        rewrite = "I'd like to hear your thoughts on the timeline. Thoughts?"
        self.assertEqual(self.run_check(DRAFT, rewrite), (0, []))

    def test_identical_text_passes(self):
        self.assertEqual(self.run_check(DRAFT, DRAFT), (0, []))

    # Arguments.

    def test_unreadable_file_exits_2(self):
        missing = str(self.tmp / "missing.txt")
        proc = subprocess.run([sys.executable, str(SCRIPT), "--original", missing,
                               "--rewrite", missing], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("ERROR", proc.stderr)

    def test_missing_argument_exits_2(self):
        proc = subprocess.run([sys.executable, str(SCRIPT), "--rewrite", "x"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_help_exits_0(self):
        proc = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--original", proc.stdout)


if __name__ == "__main__":
    unittest.main()
