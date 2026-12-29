#!/usr/bin/env python3
"""Tests for `claude-attn-board`.

Run: python3 tests/test-claude-attn-board.py -v

The board is split into a pure CORE (parsing, grouping, folding, the row
model, cursor/scroll math, click mapping -- tested here directly, no
terminal needed) and a thin curses/IO SHELL (not unit-tested; exercised
only by the ATTN_ONCE end-to-end test, which runs the real script as a
subprocess with HOME pointed at a temp dir and ATTN_SOCKETS="" so it
never opens a real tmux server, per the house rule for this suite).

Session/project names used in fixtures are neutral placeholders
(`alpha_c`, `beta_code`, `/home/u/proj`, ...) -- never real hostnames or
project names, per the house rule for this public repo.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "bin", "claude-attn-board")

_loader = SourceFileLoader("claude_attn_board", SCRIPT)
_spec = importlib.util.spec_from_loader("claude_attn_board", _loader)
board = importlib.util.module_from_spec(_spec)
_loader.exec_module(board)


def make_line(ts, status="waiting", sess_win="alpha_c:0", wname="shell",
              sockname="inner", cpath="/home/u/proj", label="",
              outer=""):
    fields = [str(ts), status, sess_win, wname, sockname, cpath, label,
              outer]
    return "\t".join(fields) + "\n"


# ---------------------------------------------------------------------
# 1. parse_state_entry
# ---------------------------------------------------------------------
class ParseStateEntryTests(unittest.TestCase):
    def test_8_fields_parses_all(self):
        line = make_line(1000, status="done", sess_win="alpha_c:3",
                          wname="win", sockname="inner-2", cpath="/a/b",
                          label="my label", outer="main:1")
        e = board.parse_state_entry("k1", line)
        self.assertEqual(e.ts, 1000)
        self.assertEqual(e.status, "done")
        self.assertEqual(e.sess_win, "alpha_c:3")
        self.assertEqual(e.wname, "win")
        self.assertEqual(e.sockname, "inner-2")
        self.assertEqual(e.cpath, "/a/b")
        self.assertEqual(e.label, "my label")
        self.assertEqual(e.outer, "main:1")

    def test_7_fields_outer_defaults_empty(self):
        old = "1000\twaiting\talpha_c:0\tshell\tinner\t/a/b\tlbl\n"
        e = board.parse_state_entry("k1", old)
        self.assertIsNotNone(e)
        self.assertEqual(e.outer, "")

    def test_empty_ts_skipped(self):
        line = "\twaiting\talpha_c:0\tshell\tinner\t/a/b\tlbl\t\n"
        self.assertIsNone(board.parse_state_entry("k1", line))

    def test_garbage_ts_skipped(self):
        line = "not-a-ts\twaiting\talpha_c:0\tshell\tinner\t/a/b\tlbl\t\n"
        self.assertIsNone(board.parse_state_entry("k1", line))

    def test_label_empty_falls_back_to_wname_at_render(self):
        line = make_line(1000, wname="win-name", label="")
        e = board.parse_state_entry("k1", line)
        self.assertEqual(e.label, "")
        self.assertEqual(e.wname, "win-name")
        # the fallback itself happens at render time:
        cls = {"kind": "read", "age": 5}
        segs = board.render_entry_segs(e, cls, False, 20, 20)
        self.assertIn("win-name", board.plain_text(segs))


# ---------------------------------------------------------------------
# 2. session/window split + socket resolution
# ---------------------------------------------------------------------
class SplitSessionWindowTests(unittest.TestCase):
    def test_splits_on_last_colon(self):
        self.assertEqual(board.split_session_window("a.b:c:3"),
                          ("a.b:c", "3"))

    def test_no_colon_is_none(self):
        self.assertIsNone(board.split_session_window("nocolon"))


class ResolveSocketTests(unittest.TestCase):
    def test_matches_by_basename(self):
        sockets = ["/tmp/tmux-1000-inner", "/tmp/tmux-1000-inner-2"]
        self.assertEqual(board.resolve_socket("tmux-1000-inner-2", sockets),
                          "/tmp/tmux-1000-inner-2")

    def test_no_match_is_none(self):
        sockets = ["/tmp/tmux-1000-inner"]
        self.assertIsNone(board.resolve_socket("nope", sockets))


# ---------------------------------------------------------------------
# 3. fmt_age boundaries
# ---------------------------------------------------------------------
class FmtAgeTests(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(board.fmt_age(59), "59s")
        self.assertEqual(board.fmt_age(60), "1m")
        self.assertEqual(board.fmt_age(3599), "59m")
        self.assertEqual(board.fmt_age(3600), "1h")
        self.assertEqual(board.fmt_age(86399), "23h")
        self.assertEqual(board.fmt_age(86400), "1d")


# ---------------------------------------------------------------------
# 4. clip() by display width
# ---------------------------------------------------------------------
class ClipTests(unittest.TestCase):
    def test_cjk_counts_as_2_cols(self):
        self.assertEqual(board.disp_width("中文"), 4)

    def test_clip_adds_ellipsis(self):
        self.assertEqual(board.clip("abcdef", 4), "abc…")

    def test_clip_cjk_never_splits_wide_char(self):
        # "中文標題" is 4 chars * 2 cols = 8 cols; clipping to 5 cols must
        # not emit a half character.
        out = board.clip("中文標題", 5)
        self.assertLessEqual(board.disp_width(out), 5)
        for ch in out:
            self.assertIn(ch, "中文標題…")

    def test_n_lt_1_is_empty(self):
        self.assertEqual(board.clip("abc", 0), "")
        self.assertEqual(board.clip("abc", -1), "")


# ---------------------------------------------------------------------
# 5. classify
# ---------------------------------------------------------------------
class ClassifyTests(unittest.TestCase):
    def mk(self, status="waiting", ts=1000):
        return board.Entry("k1", ts, status, "alpha_c:0", "w", "inner",
                            "/a/b", "", "")

    def test_running(self):
        cls = board.classify_entry(self.mk("running"), 1010, 0, 300)
        self.assertEqual(cls["kind"], "running")

    def test_unread_when_viewed_before_event(self):
        cls = board.classify_entry(self.mk(), 1010, 500, 300)
        self.assertEqual(cls["kind"], "unread")

    def test_read_when_viewed_after_event(self):
        cls = board.classify_entry(self.mk(), 1010, 2000, 300)
        self.assertEqual(cls["kind"], "read")

    def test_alert_dot_past_age_alert(self):
        cls = board.classify_entry(self.mk(ts=1000), 1000 + 301, 0, 300)
        self.assertTrue(cls["alert"])
        cls2 = board.classify_entry(self.mk(ts=1000), 1000 + 299, 0, 300)
        self.assertFalse(cls2["alert"])


# ---------------------------------------------------------------------
# 6. grouping
# ---------------------------------------------------------------------
class BuildGroupsTests(unittest.TestCase):
    def test_groups_ordered_by_newest_entries_ts_desc(self):
        entries = [
            board.Entry("k1", 100, "waiting", "a:0", "w", "inner",
                        "/proj/a", "", ""),
            board.Entry("k2", 300, "waiting", "a:1", "w", "inner",
                        "/proj/b", "", ""),
            board.Entry("k3", 200, "waiting", "a:2", "w", "inner",
                        "/proj/a", "", ""),
        ]
        groups = board.build_groups(entries, 1000, {}, 300)
        self.assertEqual([g["cpath"] for g in groups], ["/proj/b", "/proj/a"])
        a_group = groups[1]
        self.assertEqual([e.key for e, _ in a_group["entries"]], ["k3", "k1"])


# ---------------------------------------------------------------------
# 7. fold: auto, show-all override, manual override expiry
# ---------------------------------------------------------------------
class FoldTests(unittest.TestCase):
    def mk_group(self, unread=0, run=0, read=0, newest=1000,
                 cpath="/proj/a"):
        return {"cpath": cpath, "newest": newest, "entries": [],
                "unread": unread, "read": read, "run": run}

    def test_auto_fold_no_unread_no_running(self):
        g = self.mk_group(unread=0, run=0, read=3)
        self.assertTrue(board.auto_fold(g))

    def test_auto_unfold_when_unread_or_running(self):
        self.assertFalse(board.auto_fold(self.mk_group(unread=1)))
        self.assertFalse(board.auto_fold(self.mk_group(run=1)))

    def test_show_all_overrides_auto_fold(self):
        g = self.mk_group(unread=0, run=0)
        self.assertTrue(board.resolve_fold(g, False, {}))
        self.assertFalse(board.resolve_fold(g, True, {}))

    def test_manual_override_sticks_until_newer_event(self):
        g = self.mk_group(unread=0, run=0, newest=1000)
        fold_ovr = {}
        folded = board.resolve_fold(g, False, fold_ovr)
        self.assertTrue(folded)  # auto-folded
        board.toggle_group_fold(g, folded, fold_ovr)
        # same newest ts -> override sticks (now open)
        self.assertFalse(board.resolve_fold(g, False, fold_ovr))
        self.assertIn(g["cpath"], fold_ovr)

    def test_manual_override_expires_on_newer_event(self):
        g = self.mk_group(unread=0, run=0, newest=1000)
        fold_ovr = {}
        folded = board.resolve_fold(g, False, fold_ovr)
        board.toggle_group_fold(g, folded, fold_ovr)
        self.assertFalse(board.resolve_fold(g, False, fold_ovr))
        # a newer event lands in the group
        g["newest"] = 1001
        self.assertTrue(board.resolve_fold(g, False, fold_ovr))
        self.assertNotIn(g["cpath"], fold_ovr)


# ---------------------------------------------------------------------
# 8. visible-row model: folded group shows only its header
# ---------------------------------------------------------------------
class BuildRowsTests(unittest.TestCase):
    def test_folded_group_hides_entries(self):
        e = board.Entry("k1", 100, "waiting", "a:0", "w", "inner",
                         "/proj/a", "", "")
        groups = [{"cpath": "/proj/a", "newest": 100,
                   "entries": [(e, {"kind": "read", "age": 5})],
                   "unread": 0, "read": 1, "run": 0}]
        rows = board.build_rows(groups, False, {})
        self.assertEqual([r["kind"] for r in rows], ["header"])

    def test_unfolded_group_shows_entries(self):
        e = board.Entry("k1", 100, "waiting", "a:0", "w", "inner",
                         "/proj/a", "", "")
        groups = [{"cpath": "/proj/a", "newest": 100,
                   "entries": [(e, {"kind": "unread", "age": 5,
                                    "alert": False})],
                   "unread": 1, "read": 0, "run": 0}]
        rows = board.build_rows(groups, False, {})
        self.assertEqual([r["kind"] for r in rows], ["header", "entry"])


# ---------------------------------------------------------------------
# 9. cursor movement + survival across refresh
# ---------------------------------------------------------------------
def mk_rows(n_groups=2, entries_per_group=2):
    groups = []
    rows = []
    for gi in range(n_groups):
        cpath = "/proj/%d" % gi
        rows.append({"kind": "header", "cpath": cpath, "key": None})
        for ei in range(entries_per_group):
            rows.append({"kind": "entry", "cpath": cpath,
                         "key": "k-%d-%d" % (gi, ei)})
    return rows


class CursorTests(unittest.TestCase):
    def test_jk_gG_clamp(self):
        rows = mk_rows()
        n = len(rows)
        idx, _ = board.handle_key("j", rows, n - 1)
        self.assertEqual(idx, n - 1)  # clamp at bottom
        idx, _ = board.handle_key("k", rows, 0)
        self.assertEqual(idx, 0)  # clamp at top
        idx, _ = board.handle_key("G", rows, 0)
        self.assertEqual(idx, n - 1)
        idx, _ = board.handle_key("g", rows, n - 1)
        self.assertEqual(idx, 0)

    def test_cursor_survives_refresh_on_same_entry(self):
        rows = mk_rows()
        last = ("entry", "k-0-1")
        idx = board.locate_cursor(rows, last)
        self.assertEqual(rows[idx]["key"], "k-0-1")

    def test_cursor_falls_back_to_header_when_entry_vanishes(self):
        rows = mk_rows()
        last = ("entry", "gone-key", "/proj/1")
        idx = board.locate_cursor(rows, last)
        self.assertEqual(rows[idx]["kind"], "header")
        self.assertEqual(rows[idx]["cpath"], "/proj/1")


# ---------------------------------------------------------------------
# 10. Enter / space-o actions
# ---------------------------------------------------------------------
class KeyActionTests(unittest.TestCase):
    def test_enter_on_header_toggles(self):
        rows = mk_rows()
        idx, action = board.handle_key("ENTER", rows, 0)
        self.assertEqual(action, {"type": "toggle", "cpath": "/proj/0"})

    def test_enter_on_entry_jumps(self):
        rows = mk_rows()
        idx, action = board.handle_key("ENTER", rows, 1)
        self.assertEqual(action["type"], "jump")
        self.assertEqual(action["key"], "k-0-0")

    def test_space_and_o_toggle_cursor_row_group(self):
        rows = mk_rows()
        _, a1 = board.handle_key(" ", rows, 2)  # an entry row
        _, a2 = board.handle_key("o", rows, 2)
        self.assertEqual(a1, {"type": "toggle", "cpath": "/proj/0"})
        self.assertEqual(a2, {"type": "toggle", "cpath": "/proj/0"})


# ---------------------------------------------------------------------
# 11. click mapping
# ---------------------------------------------------------------------
class ClickTests(unittest.TestCase):
    def test_click_entry_jumps(self):
        row_actions = [("header", "/a", None), ("entry", "/a", "k1"), None]
        self.assertEqual(board.handle_click(1, row_actions),
                          {"type": "jump", "cpath": "/a", "key": "k1"})

    def test_click_header_toggles(self):
        row_actions = [("header", "/a", None), ("entry", "/a", "k1")]
        self.assertEqual(board.handle_click(0, row_actions),
                          {"type": "toggle", "cpath": "/a"})

    def test_click_outside_does_nothing(self):
        row_actions = [("header", "/a", None)]
        self.assertIsNone(board.handle_click(5, row_actions))
        self.assertIsNone(board.handle_click(-1, row_actions))


# ---------------------------------------------------------------------
# 12. jump failure never raises
# ---------------------------------------------------------------------
class RunJumpTests(unittest.TestCase):
    def test_nonzero_exit_reported_not_raised(self):
        class FakeResult:
            returncode = 3
        calls = []

        def fake_run(argv):
            calls.append(argv)
            return FakeResult()

        rc = board.run_jump("/bin/fake-jump", "/tmp/sock", "sess", "2",
                             run_fn=fake_run)
        self.assertEqual(rc, 3)
        self.assertEqual(calls, [["/bin/fake-jump", "/tmp/sock", "sess", "2"]])

    def test_exec_error_does_not_raise(self):
        def boom(argv):
            raise OSError("no such file")
        rc = board.run_jump("/bin/missing", "/tmp/sock", "sess", "2",
                             run_fn=boom)
        self.assertEqual(rc, 1)

    def test_jump_target_uses_rsplit_and_basename(self):
        sockets = ["/tmp/tmux-1000-inner", "/tmp/tmux-1000-inner-2"]
        e = board.Entry("k1", 1, "waiting", "a.b:c:3", "w",
                         "tmux-1000-inner-2", "/a", "", "")
        target = board.jump_target_for_entry(e, sockets)
        self.assertEqual(target, ("/tmp/tmux-1000-inner-2", "a.b:c", "3"))


# ---------------------------------------------------------------------
# 13. cleanup_stale
# ---------------------------------------------------------------------
class CleanupStaleTests(unittest.TestCase):
    ANSWERED = {"inner"}  # make_line()'s default sockname

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="attn-board-test-")
        self.state_dir = os.path.join(self.tmp, "tmux-status")
        self.viewed_dir = os.path.join(self.state_dir, ".viewed")
        os.makedirs(self.viewed_dir)
        os.makedirs(os.path.join(self.state_dir, "ctx"))  # subdir to skip

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, ts, text_extra="", sockname="inner"):
        with open(os.path.join(self.state_dir, name), "w") as f:
            f.write(text_extra or make_line(ts, sockname=sockname))

    def test_skips_subdirectories(self):
        board.cleanup_stale(self.state_dir, self.viewed_dir, set(),
                             self.ANSWERED, 1000, 0, 40)
        self.assertTrue(os.path.isdir(os.path.join(self.state_dir, "ctx")))

    def test_removes_entry_for_gone_window(self):
        self.write("k-alive", 100)
        self.write("k-dead", 100)
        board.cleanup_stale(self.state_dir, self.viewed_dir, {"k-alive"},
                             self.ANSWERED, 1000, 0, 40)
        self.assertTrue(os.path.exists(os.path.join(self.state_dir,
                                                       "k-alive")))
        self.assertFalse(os.path.exists(os.path.join(self.state_dir,
                                                        "k-dead")))

    def test_max_age_expiry(self):
        self.write("k-old", 100)
        self.write("k-new", 990)
        board.cleanup_stale(self.state_dir, self.viewed_dir,
                             {"k-old", "k-new"}, self.ANSWERED, 1000, 500, 40)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir,
                                                        "k-old")))
        self.assertTrue(os.path.exists(os.path.join(self.state_dir,
                                                       "k-new")))

    def test_cap_evicts_oldest(self):
        keys = set()
        for i in range(5):
            name = "k-%d" % i
            self.write(name, 100 + i)
            keys.add(name)
        board.cleanup_stale(self.state_dir, self.viewed_dir, keys,
                             self.ANSWERED, 1000, 0, 3)
        remaining = sorted(os.listdir(self.state_dir))
        remaining = [r for r in remaining if not r.startswith(".") and
                     r != "ctx"]
        self.assertEqual(sorted(remaining), ["k-2", "k-3", "k-4"])

    def test_prunes_orphan_viewed_stamps(self):
        self.write("k-alive", 100)
        open(os.path.join(self.viewed_dir, "k-alive"), "w").close()
        open(os.path.join(self.viewed_dir, "k-orphan"), "w").close()
        board.cleanup_stale(self.state_dir, self.viewed_dir, {"k-alive"},
                             self.ANSWERED, 1000, 0, 40)
        self.assertTrue(os.path.exists(os.path.join(self.viewed_dir,
                                                       "k-alive")))
        self.assertFalse(os.path.exists(os.path.join(self.viewed_dir,
                                                        "k-orphan")))

    # ---- item 4: a failed/unreachable socket must never look like "all
    # its windows are gone" -- only a socket that actually answered can
    # cause cleanup_stale to evict a window as gone. ----------------------

    def test_failed_query_socket_keeps_its_entries(self):
        self.write("k-unreachable", 100, sockname="flaky")
        # "flaky" is NOT in answered_sockets (its query failed) and is
        # also not in window_exists_keys (nothing could be listed) --
        # the entry must survive anyway.
        board.cleanup_stale(self.state_dir, self.viewed_dir, set(),
                             {"inner"}, 1000, 0, 40)
        self.assertTrue(os.path.exists(
            os.path.join(self.state_dir, "k-unreachable")))

    def test_successful_query_without_window_removes_entry(self):
        self.write("k-gone", 100, sockname="inner")
        board.cleanup_stale(self.state_dir, self.viewed_dir, set(),
                             {"inner"}, 1000, 0, 40)
        self.assertFalse(os.path.exists(
            os.path.join(self.state_dir, "k-gone")))

    def test_dotfiles_and_viewed_survive(self):
        """Regression: .ratelimit's first tab-field happens to look like
        a valid unix timestamp, and before list_state_files() explicitly
        skipped dotfiles, cleanup_stale would treat it as an ordinary
        inbox entry for a window that (obviously) never exists, and
        delete it on every cleanup cycle."""
        ratelimit_path = os.path.join(self.state_dir, ".ratelimit")
        with open(ratelimit_path, "w") as f:
            f.write("1000\t50\t\t20\t\n")
        attn_log_path = os.path.join(self.state_dir, ".attn.log")
        with open(attn_log_path, "w") as f:
            f.write("2026-01-01 00:00:00\tdone\ta:0\t[inner]\tlbl\n")
        focus_dir = os.path.join(self.state_dir, ".focus")
        os.makedirs(focus_dir)
        with open(os.path.join(focus_dir, "client1"), "w") as f:
            f.write("/dev/pts/9")
        self.write("k-alive", 100)
        board.cleanup_stale(self.state_dir, self.viewed_dir, {"k-alive"},
                             self.ANSWERED, 1000, 0, 40)
        self.assertTrue(os.path.exists(ratelimit_path))
        self.assertTrue(os.path.exists(attn_log_path))
        self.assertTrue(os.path.exists(os.path.join(focus_dir, "client1")))
        self.assertTrue(os.path.isdir(self.viewed_dir))


class CleanupStaleBootTests(unittest.TestCase):
    """An entry written before the current boot describes a session that
    cannot still be running, whatever tmux says about its window today: the
    same session/window names are usually recreated after a reboot."""

    BOOT = 500
    ANSWERED = CleanupStaleTests.ANSWERED
    setUp = CleanupStaleTests.setUp
    tearDown = CleanupStaleTests.tearDown
    write = CleanupStaleTests.write

    def exists(self, name):
        return os.path.exists(os.path.join(self.state_dir, name))

    def test_pre_boot_entry_removed_though_window_exists_again(self):
        self.write("k-before", 499)
        self.write("k-after", 500)
        board.cleanup_stale(self.state_dir, self.viewed_dir,
                             {"k-before", "k-after"}, self.ANSWERED,
                             1000, 0, 40, boot_ts=self.BOOT)
        self.assertFalse(self.exists("k-before"))
        self.assertTrue(self.exists("k-after"))

    def test_pre_boot_entry_removed_though_socket_is_gone(self):
        self.write("k-before", 499, sockname="never-recreated")
        board.cleanup_stale(self.state_dir, self.viewed_dir, set(),
                             self.ANSWERED, 1000, 0, 40, boot_ts=self.BOOT)
        self.assertFalse(self.exists("k-before"))

    def test_gather_refresh_evicts_entries_from_before_this_boot(self):
        self.write("k-ancient", 1)
        self.write("k-fresh", int(time.time()))
        saved = os.environ.get("ATTN_SOCKETS")
        os.environ["ATTN_SOCKETS"] = ""  # never touch a real tmux server
        try:
            board.gather_refresh(
                self.state_dir, os.path.join(self.state_dir, ".focus"),
                self.viewed_dir, 300, int(time.time()),
                lambda argv: None, evict=True)
        finally:
            if saved is None:
                del os.environ["ATTN_SOCKETS"]
            else:
                os.environ["ATTN_SOCKETS"] = saved
        self.assertFalse(self.exists("k-ancient"))
        self.assertTrue(self.exists("k-fresh"))


class BootTimeTests(unittest.TestCase):
    def read(self, text):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(text)
        self.addCleanup(os.remove, f.name)
        return board.boot_time(f.name)

    def test_reads_btime_line(self):
        self.assertEqual(self.read("cpu  1 2 3\nbtime 1700000000\nx 1\n"),
                         1700000000)

    def test_unreadable_means_no_boot_eviction(self):
        self.assertEqual(board.boot_time("/nonexistent/stat"), 0)

    def test_missing_line_means_no_boot_eviction(self):
        self.assertEqual(self.read("cpu  1 2 3\n"), 0)


class ListWindowKeysAnsweredTests(unittest.TestCase):
    def test_reports_which_sockets_answered(self):
        def fake_run_query(argv):
            class R:
                pass
            r = R()
            if "/tmp/bad" in argv:
                r.returncode = 1
                r.stdout = ""
            else:
                r.returncode = 0
                r.stdout = "alpha_c\t0\n"
            return r

        keys, answered = board.list_window_keys(
            ["/tmp/good", "/tmp/bad"], fake_run_query)
        self.assertEqual(answered, {"good"})
        self.assertIn(board.make_key("good", "alpha_c", "0"), keys)


# ---------------------------------------------------------------------
# refresh_viewed() -- the ported bash refresh_viewed(): for each
# .focus/ file (written by claude-attn-focus), find which window the
# focused client's tty is CURRENTLY displaying, and touch .viewed/<key>
# for it; prune .focus/ files whose tty or socket is gone.
# ---------------------------------------------------------------------
class RefreshViewedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="attn-board-rv-test-")
        self.focus_dir = os.path.join(self.tmp, ".focus")
        self.viewed_dir = os.path.join(self.tmp, ".viewed")
        os.makedirs(self.focus_dir)
        os.makedirs(self.viewed_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_focus(self, name, tty):
        with open(os.path.join(self.focus_dir, name), "w") as f:
            f.write(tty)

    class R:
        def __init__(self, returncode=0, stdout=""):
            self.returncode = returncode
            self.stdout = stdout

    def test_touches_viewed_stamp_for_focused_window(self):
        self.write_focus("client1", "/dev/pts/9")

        def fake_run_query(argv):
            if "list-clients" in argv:
                return self.R(0, "/dev/pts/9\n")
            if "display-message" in argv:
                return self.R(0, "inner__alpha_c__0\n")
            raise AssertionError("unexpected query: %r" % (argv,))

        touched = board.refresh_viewed(self.focus_dir, self.viewed_dir,
                                        ["/tmp/tmux-1000-inner"],
                                        fake_run_query)
        self.assertEqual(touched, {"inner__alpha_c__0"})
        self.assertTrue(os.path.exists(
            os.path.join(self.viewed_dir, "inner__alpha_c__0")))

    def test_dead_client_focus_file_is_removed(self):
        self.write_focus("client-dead", "/dev/pts/99")  # no such client

        def fake_run_query(argv):
            if "list-clients" in argv:
                return self.R(0, "/dev/pts/1\n")  # /dev/pts/99 absent
            raise AssertionError("should not query display-message")

        board.refresh_viewed(self.focus_dir, self.viewed_dir,
                              ["/tmp/tmux-1000-inner"], fake_run_query)
        self.assertFalse(os.path.exists(
            os.path.join(self.focus_dir, "client-dead")))

    def test_entry_viewed_after_its_ts_classifies_as_read(self):
        # End-to-end-ish: refresh_viewed() stamps .viewed/<key>, then
        # classify_entry() must see that window as "read".
        self.write_focus("client1", "/dev/pts/9")

        def fake_run_query(argv):
            if "list-clients" in argv:
                return self.R(0, "/dev/pts/9\n")
            if "display-message" in argv:
                return self.R(0, "inner__alpha_c__0\n")
            raise AssertionError("unexpected query: %r" % (argv,))

        board.refresh_viewed(self.focus_dir, self.viewed_dir,
                              ["/tmp/tmux-1000-inner"], fake_run_query)
        viewed_ts = board.read_viewed_ts(self.viewed_dir, "inner__alpha_c__0")
        e = board.Entry("inner__alpha_c__0", viewed_ts - 10, "waiting",
                         "alpha_c:0", "w", "inner", "/a", "", "")
        cls = board.classify_entry(e, viewed_ts + 5, viewed_ts, 300)
        self.assertEqual(cls["kind"], "read")


# ---------------------------------------------------------------------
# 14. bells dedupe
# ---------------------------------------------------------------------
class DedupeBellsTests(unittest.TestCase):
    def test_dedupes_against_existing_claude_entries(self):
        existing = {board.make_key("inner", "alpha_c", "0")}
        bells = [("inner", "alpha_c", "0", "shell"),
                 ("inner", "beta_code", "1", "vim")]
        out = board.dedupe_bells(bells, existing)
        self.assertEqual(out, [("inner", "beta_code", "1", "vim")])


# ---------------------------------------------------------------------
# 15. usage gauge
# ---------------------------------------------------------------------
class UsageGaugeTests(unittest.TestCase):
    def test_absent_cache_is_none(self):
        self.assertIsNone(board.render_usage_segments(None, 80, 1000))

    def test_narrow_width_falls_back_to_compact(self):
        cache = {"upd": 1000, "fp": 63, "fr": "", "wp": 28, "wr": ""}
        plain, _ = board.render_usage_segments(cache, 15, 1000)
        self.assertIn("5h", plain)
        self.assertIn("63%", plain)
        self.assertLessEqual(board.disp_width(plain), 15)

    def test_account_label_prefixes_line(self):
        cache = {"upd": 1000, "fp": 63, "fr": "", "wp": 28, "wr": ""}
        plain, _ = board.render_usage_segments(cache, 80, 1000, "alice")
        self.assertTrue(plain.startswith("alice"), plain)


class RatelimitCachesTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def _write(self, name, line="1000\t63\t\t28\t\n"):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(line)

    def test_one_entry_per_account_sorted(self):
        self._write(".ratelimit-bob")
        self._write(".ratelimit-alice")
        out = board.read_ratelimit_caches(self.d)
        self.assertEqual([a for a, _ in out], ["alice", "bob"])

    def test_legacy_file_and_pid_tempfiles_ignored_when_accounts_exist(self):
        self._write(".ratelimit-alice")
        self._write(".ratelimit")
        self._write(".ratelimit.12345")
        self._write(".ratelimit-alice.678")
        out = board.read_ratelimit_caches(self.d)
        self.assertEqual([a for a, _ in out], ["alice"])

    def test_legacy_fallback_has_no_label(self):
        self._write(".ratelimit")
        out = board.read_ratelimit_caches(self.d)
        self.assertEqual([a for a, _ in out], [None])

    def test_empty_dir_gives_empty_list(self):
        self.assertEqual(board.read_ratelimit_caches(self.d), [])


# ---------------------------------------------------------------------
# 16. scroll keeps cursor visible with markers
# ---------------------------------------------------------------------
class ScrollTests(unittest.TestCase):
    def test_follow_cursor_shows_up_marker(self):
        rows = mk_rows(n_groups=10, entries_per_group=0)  # 10 header rows
        total = len(rows)
        avail = 4
        scroll = board.follow_cursor(9, 0, avail, total)
        view, scroll = board.windowed_rows(rows, scroll, avail)
        self.assertEqual(view[0]["kind"], "marker")
        self.assertIn("more", view[0]["text"])

    def test_follow_cursor_shows_down_marker_at_top(self):
        rows = mk_rows(n_groups=10, entries_per_group=0)
        total = len(rows)
        avail = 4
        scroll = board.follow_cursor(0, 0, avail, total)
        view, scroll = board.windowed_rows(rows, scroll, avail)
        self.assertEqual(view[-1]["kind"], "marker")


def mk_folded_groups(n):
    """n groups, each fully folded (no unread/running), zero entries --
    build_rows() then emits exactly n rows (one header each), which is
    all these layout-budget tests need."""
    return [{"cpath": "/proj/%d" % i, "newest": 1000 - i, "entries": [],
             "unread": 0, "read": 0, "run": 0} for i in range(n)]


# ---------------------------------------------------------------------
# build_frame layout budget: claude_avail must be the Claude section's
# OWN height (never inflated by the Bell section's lines -- item 2), and
# a tight terminal must truncate the Bell section with a "+N more"
# marker rather than overflow the screen (item 3).
# ---------------------------------------------------------------------
class BuildFrameLayoutTests(unittest.TestCase):
    def test_claude_avail_excludes_bell_section(self):
        groups = mk_folded_groups(20)
        bell_rows = [("inner", "a", str(i), "w") for i in range(5)]
        frame = board.build_frame(groups, 1000, False, {}, None, 0, 0,
                                   100, 30, 3, None, bell_rows, None)
        # Claude section got windowed to claude_avail rows; the frame's
        # lines also include the Bell section after it, so claude_avail
        # must be smaller than "everything after claude_start".
        self.assertIn("claude_avail", frame)
        lines_after_claude_start = len(frame["lines"]) - frame["claude_start"]
        self.assertLess(frame["claude_avail"], lines_after_claude_start)
        # and it must exactly equal the number of Claude-section lines
        # actually rendered (lines_after_claude_start minus the Bell
        # section's own lines: heading + 5 rows).
        self.assertEqual(frame["claude_avail"],
                          lines_after_claude_start - (len(bell_rows) + 1))

    def test_tight_height_truncates_bell_section_with_marker(self):
        # head_h=3 (title/rule/heading, no usage/status), bell_total=7
        # (heading + 6 rows), 20 Claude rows: H=14 forces
        # avail = H-1-head_h-bell_total = 14-1-3-7 = 3 < 4, which must
        # trigger the same bell-truncation the bash original did,
        # keeping the WHOLE frame within the terminal height.
        groups = mk_folded_groups(20)
        bell_rows = [("inner", "a", str(i), "w") for i in range(6)]
        height = 14
        frame = board.build_frame(groups, 1000, False, {}, None, 0, 0,
                                   100, height, 3, None, bell_rows, None)
        self.assertLessEqual(len(frame["lines"]), height)
        joined = [board.plain_text(segs) for segs in frame["lines"]]
        self.assertTrue(any("more" in t for t in joined),
                         "expected a '+N more' truncation marker in the "
                         "Bell section: %r" % joined)


# ---------------------------------------------------------------------
# apply_wheel(): the pure core of a mouse-wheel event. Must use the
# Claude section's OWN avail (claude_avail), not a figure that also
# counts the Bell section -- otherwise the wheel is silently capped
# short of the real last row (item 2).
# ---------------------------------------------------------------------
class ApplyWheelTests(unittest.TestCase):
    def test_wheel_reaches_the_true_last_row_with_bells_present(self):
        groups = mk_folded_groups(20)
        bell_rows = [("inner", "a", str(i), "w") for i in range(5)]
        # height chosen so the Claude section does NOT already fit
        # everything (otherwise there is nothing to scroll to).
        frame = board.build_frame(groups, 1000, False, {}, None, 0, 0,
                                   100, 20, 3, None, bell_rows, None)
        self.assertLess(frame["claude_avail"], len(frame["rows"]))
        total = len(frame["rows"])
        avail = frame["claude_avail"]
        scroll = frame["scroll"]
        # scroll all the way down with repeated wheel notches
        for _ in range(20):
            scroll, cursor, idx = board.apply_wheel(
                dict(frame, scroll=scroll), 3)
        self.assertEqual(scroll, max(0, total - avail))

    def test_one_wheel_up_notch_moves_scroll_by_exactly_3(self):
        groups = mk_folded_groups(20)
        # height=15 (not 30): with 20 rows this must actually need
        # scrolling (avail < total), otherwise there is nothing to test.
        frame = board.build_frame(groups, 1000, False, {}, None, 0, 0,
                                   100, 15, 3, None, [], None)
        self.assertLess(frame["claude_avail"], len(frame["rows"]))
        # start scrolled down a bit
        scrolled = dict(frame, scroll=6)
        new_scroll, _cursor, _idx = board.apply_wheel(scrolled, -3)
        self.assertEqual(new_scroll, 3)


# ---------------------------------------------------------------------
# interval formatting + a minimum clamp so `claude-attn-board 0` cannot
# busy-loop (item 9).
# ---------------------------------------------------------------------
class IntervalTests(unittest.TestCase):
    def test_whole_number_formats_without_decimal(self):
        self.assertEqual(board.fmt_interval(3.0), "3")
        self.assertEqual(board.fmt_interval(3), "3")

    def test_fractional_keeps_one_decimal(self):
        self.assertEqual(board.fmt_interval(1.5), "1.5")

    def test_clamp_enforces_minimum(self):
        self.assertEqual(board.clamp_interval(0), 0.5)
        self.assertEqual(board.clamp_interval("0"), 0.5)
        self.assertEqual(board.clamp_interval(5), 5)

    def test_clamp_falls_back_on_garbage(self):
        self.assertEqual(board.clamp_interval("nonsense"), 3.0)


# ---------------------------------------------------------------------
# 17. ATTN_ONCE end-to-end
# ---------------------------------------------------------------------
class AttnOnceEndToEndTests(unittest.TestCase):
    def test_end_to_end(self):
        tmp = tempfile.mkdtemp(prefix="attn-board-e2e-")
        try:
            state_dir = os.path.join(tmp, ".claude", "tmux-status")
            os.makedirs(state_dir)
            os.makedirs(os.path.join(state_dir, "ctx"))  # must be skipped
            now = int(time.time())
            with open(os.path.join(state_dir, "inner__alpha_c__0"), "w") as f:
                f.write(make_line(now, status="waiting", sess_win="alpha_c:0",
                                   wname="shellw", sockname="inner",
                                   cpath="/home/u/proj-a", label="label-one",
                                   outer=""))
            with open(os.path.join(state_dir, "inner__alpha_c__1"), "w") as f:
                f.write(make_line(now - 10, status="done",
                                   sess_win="alpha_c:1", wname="shellw2",
                                   sockname="inner", cpath="/home/u/proj-b",
                                   label="label-two", outer="main:3"))

            env = dict(os.environ)
            env["HOME"] = tmp
            env["ATTN_ONCE"] = "1"
            env["ATTN_SOCKETS"] = ""  # never touch a real tmux server
            env["COLUMNS"] = "100"
            env["LINES"] = "30"
            result = subprocess.run([sys.executable, SCRIPT], env=env,
                                     capture_output=True, text=True,
                                     timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = result.stdout
            self.assertIn("label-one", out)
            self.assertIn("label-two", out)
            self.assertIn("⇐", out)  # outer marker for the 2nd entry
            self.assertIn("main:3", out)
            # no eviction happened
            self.assertTrue(os.path.exists(
                os.path.join(state_dir, "inner__alpha_c__0")))
            self.assertTrue(os.path.exists(
                os.path.join(state_dir, "inner__alpha_c__1")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------
# 18. meta shows outer only when non-empty
# ---------------------------------------------------------------------
class MetaTests(unittest.TestCase):
    def test_meta_with_outer(self):
        e = board.Entry("k1", 1, "waiting", "alpha_c:0", "w", "inner", "/a",
                         "", "main:2")
        self.assertEqual(board.entry_meta_text(e), "[alpha_c:0 ⇐ main:2]")

    def test_meta_without_outer(self):
        e = board.Entry("k1", 1, "waiting", "alpha_c:0", "w", "inner", "/a",
                         "", "")
        self.assertEqual(board.entry_meta_text(e), "[alpha_c:0]")


# ---------------------------------------------------------------------
# 19. CJK/mixed labels align: the age column starts at the same display
#     column across rows with ASCII, pure-CJK and mixed labels, including
#     a name long enough to need clipping.
# ---------------------------------------------------------------------
class AlignmentTests(unittest.TestCase):
    def render(self, label, namecap=20, metacap=20):
        e = board.Entry("k1", 1, "waiting", "alpha_c:0", "w", "inner", "/a",
                         label, "")
        cls = {"kind": "unread", "age": 5, "alert": False}
        return board.render_entry_segs(e, cls, False, namecap, metacap)

    def prefix_width(self, label, namecap=20, metacap=20):
        """Display width of everything up to and including the (padded)
        name field: indent + dot + icon + sep + name. Fixed across rows
        iff the name field is always padded to exactly `namecap` columns
        regardless of content -- the real behavior under test."""
        segs = self.render(label, namecap, metacap)
        # segs layout: [indent, dot, icon, sep, name, age, meta]
        prefix_segs = segs[:5]
        return board.disp_width("".join(t for t, _ in prefix_segs))

    def test_names_align_across_ascii_cjk_and_mixed(self):
        names = ["abc", "中文標題", "AI 中文 mixed",
                 "中文標題很長很長很長"]
        widths = [self.prefix_width(n) for n in names]
        self.assertEqual(len(set(widths)), 1, "the age column must start "
                          "at the same display column for every row, "
                          "regardless of CJK/mixed name content")

    def test_clipped_cjk_name_never_exceeds_namecap_or_splits_wide_char(self):
        namecap = 6
        long_cjk = "中文標題很長很長"
        clipped = board.clip_pad(long_cjk, namecap)
        self.assertEqual(board.disp_width(clipped), namecap)
        for ch in clipped:
            if ch != " ":
                self.assertIn(ch, long_cjk + "…")

    def test_rendered_row_age_field_at_identical_offset(self):
        # Build full rows (ascii vs CJK name) and check the literal
        # rendered PLAIN text lines up at the same column for the start
        # of the age field (a space-padded 5-char slot, so the first
        # column of that slot need not itself be a digit -- what must
        # be identical is where that slot BEGINS).
        namecap, metacap = 20, 20
        text_ascii = board.plain_text(self.render("abc", namecap, metacap))
        text_cjk = board.plain_text(
            self.render("中文標題", namecap, metacap))
        prefix = self.prefix_width("abc", namecap, metacap)
        self.assertEqual(prefix, self.prefix_width(
            "中文標題", namecap, metacap))

        def col_at(text, col):
            total = 0
            for ch in text:
                if total == col:
                    return ch
                total += board.char_width(ch)
            return None
        # the age slot is " %5s  " -- its very first column is always a
        # single separating space, identical on both rows.
        self.assertEqual(col_at(text_ascii, prefix), " ")
        self.assertEqual(col_at(text_cjk, prefix), " ")
        # and the digit itself (right-justified in the 5-wide slot) lands
        # at the same column on both rows too.
        digit_col = prefix + 1 + 3  # sep(1) + 3 leading spaces before "5s"
        self.assertEqual(col_at(text_ascii, digit_col), "5")
        self.assertEqual(col_at(text_cjk, digit_col), "5")


# ---------------------------------------------------------------------
# 20. mouse-wheel scrolling
# ---------------------------------------------------------------------
class WheelScrollTests(unittest.TestCase):
    def test_wheel_clamps_at_top_and_bottom(self):
        total, avail = 20, 5
        self.assertEqual(board.scroll_wheel(0, -3, total, avail), 0)
        self.assertEqual(board.scroll_wheel(14, 3, total, avail), 15)
        self.assertEqual(board.scroll_wheel(1, -3, total, avail), 0)

    def test_cursor_follows_minimally_into_view(self):
        total, avail = 20, 5
        # cursor at 0, scroll wheel-down to 10 -> cursor must move to the
        # first visible row, not jump to the middle
        new_idx = board.clamp_cursor_to_view(0, 10, avail, total)
        self.assertGreaterEqual(new_idx, 10)
        self.assertLessEqual(new_idx, 14)
        # cursor already inside the view -> untouched
        self.assertEqual(board.clamp_cursor_to_view(11, 10, avail, total), 11)

    def test_click_mapping_after_wheel_scroll_hits_right_row(self):
        rows = mk_rows(n_groups=10, entries_per_group=0)
        total = len(rows)
        avail = 4
        scroll = board.scroll_wheel(0, 3, total, avail)
        view, scroll = board.windowed_rows(rows, scroll, avail)
        row_actions = []
        for r in view:
            if r["kind"] == "marker":
                row_actions.append(None)
            else:
                row_actions.append((r["kind"], r["cpath"], r["key"]))
        # the row right after the top "more" marker is rows[scroll+1]
        target_row = rows[scroll + 1]
        action = board.handle_click(1, row_actions)
        self.assertEqual(action, {"type": "toggle",
                                   "cpath": target_row["cpath"]})


# ---------------------------------------------------------------------
# 21. vim-style `/` search -- matching fundamentals
# ---------------------------------------------------------------------
def mk_match_entry(sess_win="alpha_c:0", wname="shell", cpath="/home/u/proj",
                    label="", status="waiting", ts=1000, key="k1",
                    sockname="inner"):
    return board.Entry(key, ts, status, sess_win, wname, sockname, cpath,
                        label, "")


class SmartcaseContainsTests(unittest.TestCase):
    def test_lowercase_query_matches_case_insensitively(self):
        self.assertTrue(board.smartcase_contains("AlphaProj", "alpha"))
        self.assertTrue(board.smartcase_contains("ALPHAPROJ", "alpha"))

    def test_uppercase_query_matches_case_sensitively_only(self):
        self.assertTrue(board.smartcase_contains("AlphaProj", "Alpha"))
        self.assertFalse(board.smartcase_contains("alphaproj", "Alpha"))

    def test_empty_query_never_matches(self):
        self.assertFalse(board.smartcase_contains("anything", ""))


class EntrySearchFieldsTests(unittest.TestCase):
    def test_session_name_before_last_colon_with_dots(self):
        e = mk_match_entry(sess_win="beta.code:main:7")
        fields = board.entry_search_fields(e)
        self.assertIn("beta.code:main", fields)

    def test_fields_include_cpath_tilde_and_label_fallback_to_wname(self):
        e = mk_match_entry(cpath=os.path.expanduser("~/proj-x"),
                            label="", wname="win-name")
        fields = board.entry_search_fields(e)
        self.assertIn(os.path.expanduser("~/proj-x"), fields)
        self.assertIn("~/proj-x", fields)
        self.assertIn("win-name", fields)

    def test_label_takes_priority_over_wname(self):
        e = mk_match_entry(label="my title", wname="win-name")
        fields = board.entry_search_fields(e)
        self.assertIn("my title", fields)
        self.assertNotIn("win-name", fields)


class FindMatchesTests(unittest.TestCase):
    def setUp(self):
        self.e_a = mk_match_entry(key="ka", cpath="/home/u/proj-a",
                                   sess_win="alpha_c:0", label="",
                                   wname="shell")
        self.e_b = mk_match_entry(key="kb", cpath="/home/u/proj-b",
                                   sess_win="beta.code:main:7",
                                   label="needle-label", wname="win")
        groups = [
            {"cpath": "/home/u/proj-a", "newest": 100, "unread": 0,
             "read": 1, "run": 0,
             "entries": [(self.e_a, {"kind": "read", "age": 1})]},
            {"cpath": "/home/u/proj-b", "newest": 200, "unread": 1,
             "read": 0, "run": 0,
             "entries": [(self.e_b, {"kind": "unread", "age": 1,
                                      "alert": False})]},
        ]
        self.rows = board.build_rows(groups, True, {})

    def test_matches_by_cpath(self):
        idxs = board.find_matches(self.rows, "proj-a")
        self.assertEqual([self.rows[i]["key"] for i in idxs], ["ka"])

    def test_matches_by_tilde_form(self):
        home = os.path.expanduser("~")
        e = mk_match_entry(key="kh", cpath=home + "/proj-home")
        rows = board.build_rows(
            [{"cpath": home + "/proj-home", "newest": 1, "unread": 0,
              "read": 1, "run": 0,
              "entries": [(e, {"kind": "read", "age": 1})]}],
            True, {})
        idxs = board.find_matches(rows, "~/proj-home")
        self.assertEqual([rows[i]["key"] for i in idxs], ["kh"])

    def test_matches_by_session_name(self):
        idxs = board.find_matches(self.rows, "beta.code:main")
        self.assertEqual([self.rows[i]["key"] for i in idxs], ["kb"])

    def test_matches_by_label(self):
        idxs = board.find_matches(self.rows, "needle")
        self.assertEqual([self.rows[i]["key"] for i in idxs], ["kb"])

    def test_header_rows_never_match(self):
        # The header's own displayed text is the (tilde-shortened) cpath,
        # which textually matches -- but header rows must never be
        # returned, only entries.
        idxs = board.find_matches(self.rows, "proj-a")
        for i in idxs:
            self.assertEqual(self.rows[i]["kind"], "entry")

    def test_empty_query_matches_nothing(self):
        self.assertEqual(board.find_matches(self.rows, ""), [])


# ---------------------------------------------------------------------
# 22. vim-style `/` search -- incremental scan (anchor-relative, wraps)
# ---------------------------------------------------------------------
def mk_full_search_rows():
    """A flat row list spanning 3 groups (header+entry each), for
    exercising find_matches/search_scan/search_scan_next directly.
    Entries k1 and k2 match "needle"; k0 does not. Also returns the
    backing `groups` (all auto-folded: unread=0, run=0) for the
    fold-aware tests."""
    groups = [
        {"cpath": "/p0", "newest": 300, "unread": 0, "read": 1, "run": 0,
         "entries": [(mk_match_entry(key="k0", cpath="/p0", label="alpha",
                                      sess_win="a:0"),
                      {"kind": "read", "age": 1})]},
        {"cpath": "/p1", "newest": 200, "unread": 0, "read": 1, "run": 0,
         "entries": [(mk_match_entry(key="k1", cpath="/p1", label="needle",
                                      sess_win="a:1"),
                      {"kind": "read", "age": 1})]},
        {"cpath": "/p2", "newest": 100, "unread": 0, "read": 1, "run": 0,
         "entries": [(mk_match_entry(key="k2", cpath="/p2", label="needle",
                                      sess_win="a:2"),
                      {"kind": "read", "age": 1})]},
    ]
    return board.build_rows(groups, True, {}), groups


class SearchScanTests(unittest.TestCase):
    def test_scan_finds_first_match_at_or_after_anchor(self):
        rows, _ = mk_full_search_rows()
        # indices: 0 hdr /p0, 1 k0(alpha), 2 hdr /p1, 3 k1(needle),
        #          4 hdr /p2, 5 k2(needle)
        self.assertEqual(board.search_scan(rows, "needle", 0), 3)
        self.assertEqual(board.search_scan(rows, "needle", 4), 5)

    def test_scan_wraps_to_top_when_no_match_after_anchor(self):
        rows, _ = mk_full_search_rows()
        self.assertEqual(board.search_scan(rows, "needle", 6), 3)

    def test_scan_returns_none_when_no_matches(self):
        rows, _ = mk_full_search_rows()
        self.assertIsNone(board.search_scan(rows, "xyz", 0))


class SearchScanNextTests(unittest.TestCase):
    def test_forward_finds_strictly_after_anchor(self):
        rows, _ = mk_full_search_rows()
        idx, wrap = board.search_scan_next(rows, "needle", 3, True)
        self.assertEqual(idx, 5)
        self.assertIsNone(wrap)

    def test_forward_wraps_to_top_reports_wrap(self):
        rows, _ = mk_full_search_rows()
        idx, wrap = board.search_scan_next(rows, "needle", 5, True)
        self.assertEqual(idx, 3)
        self.assertEqual(wrap, "TOP")

    def test_backward_finds_strictly_before_anchor(self):
        rows, _ = mk_full_search_rows()
        idx, wrap = board.search_scan_next(rows, "needle", 5, False)
        self.assertEqual(idx, 3)
        self.assertIsNone(wrap)

    def test_backward_wraps_to_bottom_reports_wrap(self):
        rows, _ = mk_full_search_rows()
        idx, wrap = board.search_scan_next(rows, "needle", 3, False)
        self.assertEqual(idx, 5)
        self.assertEqual(wrap, "BOTTOM")

    def test_no_matches_returns_none_wrap_none(self):
        rows, _ = mk_full_search_rows()
        self.assertEqual(board.search_scan_next(rows, "xyz", 0, True),
                          (None, None))


class SearchStatusTextTests(unittest.TestCase):
    def test_wrap_status_text_top_and_bottom(self):
        self.assertEqual(board.search_wrap_status("TOP", "x"),
                          "search hit BOTTOM, continuing at TOP")
        self.assertEqual(board.search_wrap_status("BOTTOM", "x"),
                          "search hit TOP, continuing at BOTTOM")
        self.assertIsNone(board.search_wrap_status(None, "x"))

    def test_not_found_status_text(self):
        self.assertEqual(board.search_not_found_status("xyz"),
                          "Pattern not found: xyz")


# ---------------------------------------------------------------------
# 23. vim-style `/` search -- folding integration (unfold-on-match,
#     the Esc-restore pattern)
# ---------------------------------------------------------------------
class EnsureGroupUnfoldedTests(unittest.TestCase):
    def test_unfolds_a_folded_group_via_override_mechanism(self):
        groups = [{"cpath": "/p1", "newest": 1000, "unread": 0, "read": 1,
                   "run": 0, "entries": []}]
        fold_ovr = {}
        self.assertTrue(board.resolve_fold(groups[0], False, fold_ovr))
        changed = board.ensure_group_unfolded(groups, False, fold_ovr, "/p1")
        self.assertTrue(changed)
        self.assertEqual(fold_ovr["/p1"], (1000, False))
        self.assertFalse(board.resolve_fold(groups[0], False, fold_ovr))

    def test_noop_when_already_unfolded(self):
        groups = [{"cpath": "/p1", "newest": 1000, "unread": 1, "read": 0,
                   "run": 0, "entries": []}]  # unread -> auto-unfolded
        fold_ovr = {}
        changed = board.ensure_group_unfolded(groups, False, fold_ovr, "/p1")
        self.assertFalse(changed)
        self.assertEqual(fold_ovr, {})


class SearchIncrementalTests(unittest.TestCase):
    def test_match_inside_folded_group_unfolds_it(self):
        rows, groups = mk_full_search_rows()
        fold_ovr = {}
        anchor = board.cursor_id_for_row(rows[0])  # header /p0
        new_cursor = board.search_incremental(groups, False, fold_ovr,
                                               "needle", anchor)
        self.assertEqual(new_cursor, ("entry", "k1", "/p1"))
        self.assertIn("/p1", fold_ovr)
        self.assertEqual(fold_ovr["/p1"], (200, False))

    def test_empty_query_returns_none_and_touches_nothing(self):
        rows, groups = mk_full_search_rows()
        fold_ovr = {}
        anchor = board.cursor_id_for_row(rows[0])
        self.assertIsNone(
            board.search_incremental(groups, False, fold_ovr, "", anchor))
        self.assertEqual(fold_ovr, {})

    def test_no_match_returns_none(self):
        rows, groups = mk_full_search_rows()
        fold_ovr = {}
        anchor = board.cursor_id_for_row(rows[0])
        self.assertIsNone(
            board.search_incremental(groups, False, fold_ovr, "xyz", anchor))


class SearchJumpTests(unittest.TestCase):
    def test_next_match_wraps_with_status_and_unfolds(self):
        rows, groups = mk_full_search_rows()
        fold_ovr = {}
        anchor = board.cursor_id_for_row(rows[5])  # k2, the last match
        new_cursor, msg = board.search_jump(groups, False, fold_ovr,
                                             "needle", anchor, True)
        self.assertEqual(new_cursor, ("entry", "k1", "/p1"))
        self.assertEqual(msg, "search hit BOTTOM, continuing at TOP")
        self.assertIn("/p1", fold_ovr)

    def test_prev_match_wraps_with_status(self):
        rows, groups = mk_full_search_rows()
        fold_ovr = {}
        anchor = board.cursor_id_for_row(rows[3])  # k1, the first match
        new_cursor, msg = board.search_jump(groups, False, fold_ovr,
                                             "needle", anchor, False)
        self.assertEqual(new_cursor, ("entry", "k2", "/p2"))
        self.assertEqual(msg, "search hit TOP, continuing at BOTTOM")

    def test_not_found_status_when_nothing_matches(self):
        rows, groups = mk_full_search_rows()
        anchor = board.cursor_id_for_row(rows[0])
        new_cursor, msg = board.search_jump(groups, False, {}, "xyz",
                                             anchor, True)
        self.assertIsNone(new_cursor)
        self.assertEqual(msg, "Pattern not found: xyz")


class SearchEscRestoreTests(unittest.TestCase):
    def test_fold_ovr_snapshot_restores_after_unfold(self):
        _, groups = mk_full_search_rows()
        fold_ovr = {}
        saved = dict(fold_ovr)  # the SHELL snapshots fold_ovr before `/`
        cursor = board.search_incremental(groups, False, fold_ovr, "needle",
                                           None)
        self.assertIsNotNone(cursor)
        self.assertIn("/p1", fold_ovr)  # search unfolded it
        # Esc: the SHELL restores fold_ovr from its pre-search snapshot
        fold_ovr.clear()
        fold_ovr.update(saved)
        self.assertNotIn("/p1", fold_ovr)
        self.assertTrue(board.resolve_fold(groups[1], False, fold_ovr))


# ---------------------------------------------------------------------
# 24. vim-style `/` search -- text-entry key handling
# ---------------------------------------------------------------------
class HandleSearchKeyTests(unittest.TestCase):
    def test_printable_appends(self):
        res = board.handle_search_key("x", "fo")
        self.assertEqual(res, {"query": "fox", "exit": False,
                                "confirm": False})

    def test_backspace_deletes_last_char(self):
        res = board.handle_search_key("BACKSPACE", "foo")
        self.assertEqual(res, {"query": "fo", "exit": False,
                                "confirm": False})

    def test_backspace_on_empty_exits_without_confirm(self):
        res = board.handle_search_key("BACKSPACE", "")
        self.assertEqual(res, {"query": "", "exit": True, "confirm": False})

    def test_enter_exits_and_confirms(self):
        res = board.handle_search_key("ENTER", "foo")
        self.assertEqual(res, {"query": "foo", "exit": True,
                                "confirm": True})

    def test_esc_exits_without_confirm(self):
        res = board.handle_search_key("ESC", "foo")
        self.assertEqual(res, {"query": "foo", "exit": True,
                                "confirm": False})

    def test_none_key_ignored(self):
        res = board.handle_search_key(None, "foo")
        self.assertEqual(res, {"query": "foo", "exit": False,
                                "confirm": False})


# ---------------------------------------------------------------------
# 25. vim-style `/` search -- normal-mode key handling for / n N, and
#     the drain-burst invariant (a `/`/n/N always returns a non-None
#     action, which is the PRE-EXISTING, generic condition the burst
#     loop in main() already breaks on -- see the report for how this
#     was verified beyond this pure-function check).
# ---------------------------------------------------------------------
class HandleKeyNormalModeSearchTests(unittest.TestCase):
    def test_slash_returns_search_start_action(self):
        rows = mk_rows()
        idx, action = board.handle_key("/", rows, 1)
        self.assertEqual(idx, 1)
        self.assertEqual(action, {"type": "search_start"})

    def test_n_returns_search_next_forward(self):
        rows = mk_rows()
        _, action = board.handle_key("n", rows, 0)
        self.assertEqual(action, {"type": "search_next", "forward": True})

    def test_capital_n_returns_search_next_backward(self):
        rows = mk_rows()
        _, action = board.handle_key("N", rows, 0)
        self.assertEqual(action, {"type": "search_next", "forward": False})

    def test_slash_and_n_actions_are_non_none_ending_the_burst(self):
        rows = mk_rows()
        for key in ("/", "n", "N"):
            _, action = board.handle_key(key, rows, 0)
            self.assertIsNotNone(action)
        # also true with an empty row list (the n == 0 branch)
        for key in ("/", "n", "N"):
            _, action = board.handle_key(key, [], 0)
            self.assertIsNotNone(action)

    def test_esc_in_normal_mode_clears_search(self):
        # Esc while NOT in the `/` text-entry prompt has nothing to
        # cancel -- its job is to clear an existing last-search
        # highlight (same spec bullet as `/` + empty Enter).
        rows = mk_rows()
        idx, action = board.handle_key("ESC", rows, 1)
        self.assertEqual(idx, 1)
        self.assertEqual(action, {"type": "clear_search"})


# ---------------------------------------------------------------------
# 26. vim-style `/` search -- match highlighting
# ---------------------------------------------------------------------
class RenderHighlightTests(unittest.TestCase):
    def test_highlighted_entry_uses_search_hit_style(self):
        e = mk_match_entry(label="needle")
        cls = {"kind": "read", "age": 5}
        segs = board.render_entry_segs(e, cls, False, 20, 20,
                                        highlighted=True)
        styles = [s for _, s in segs]
        self.assertIn("search_hit", styles)

    def test_non_highlighted_entry_unaffected(self):
        e = mk_match_entry(label="needle")
        cls = {"kind": "read", "age": 5}
        segs = board.render_entry_segs(e, cls, False, 20, 20)
        styles = [s for _, s in segs]
        self.assertNotIn("search_hit", styles)


# ---------------------------------------------------------------------
# 27. vim-style `/` search -- title hint
# ---------------------------------------------------------------------
class BuildFrameSearchHintTests(unittest.TestCase):
    def test_hint_mentions_slash_search(self):
        frame = board.build_frame([], 1000, False, {}, None, 0, 0,
                                   100, 20, 3, None, [], None)
        title_line = board.plain_text(frame["lines"][0])
        self.assertIn("/ search", title_line)


# ---------------------------------------------------------------------
# 28. manual fold mode (`m`): while it is on, the user owns fold state
# ---------------------------------------------------------------------
class ManualModeKeyTests(unittest.TestCase):
    def test_m_returns_manual_mode_action_in_normal_mode(self):
        rows = mk_rows()
        idx, action = board.handle_key("m", rows, 1)
        self.assertEqual(idx, 1)
        self.assertEqual(action, {"type": "manual_mode"})

    def test_m_returns_manual_mode_action_on_empty_inbox(self):
        _, action = board.handle_key("m", [], 0)
        self.assertEqual(action, {"type": "manual_mode"})

    def test_m_is_literal_text_in_search_mode(self):
        res = board.handle_search_key("m", "fo")
        self.assertEqual(res, {"query": "fom", "exit": False,
                                "confirm": False})


def mk_manual_group(cpath, unread=0, read=1, run=0, newest=1000):
    return {"cpath": cpath, "newest": newest, "unread": unread,
            "read": read, "run": run, "entries": []}


class ManualModeEnterTests(unittest.TestCase):
    def test_entering_freezes_current_states(self):
        groups = [mk_manual_group("/p/folded", unread=0, read=2),
                  mk_manual_group("/p/open", unread=1, read=0)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        self.assertTrue(board.resolve_fold(groups[0], False, {}, manual))
        self.assertFalse(board.resolve_fold(groups[1], False, {}, manual))

    def test_entering_snapshots_effective_state_not_auto_state(self):
        # The user opened an auto-folded group earlier; entering manual
        # mode must keep it open, because that is what is on screen.
        groups = [mk_manual_group("/p/folded", unread=0, read=2,
                                  newest=1000)]
        fold_ovr = {"/p/folded": (1000, False)}
        manual = board.toggle_manual_mode(None, groups, False, fold_ovr)
        self.assertFalse(board.resolve_fold(groups[0], False, {}, manual))

    def test_build_rows_hides_entries_of_frozen_folded_group(self):
        e = board.Entry("k1", 100, "waiting", "a:0", "w", "inner",
                         "/p/folded", "", "")
        groups = [mk_manual_group("/p/folded", unread=0, read=1, newest=100)]
        groups[0]["entries"] = [(e, {"kind": "read", "age": 5})]
        manual = board.toggle_manual_mode(None, groups, False, {})
        rows = board.build_rows(groups, False, {}, manual)
        self.assertEqual([r["kind"] for r in rows], ["header"])


class ManualModeToggleTests(unittest.TestCase):
    def test_o_toggles_both_ways_and_persists_across_new_events(self):
        groups = [mk_manual_group("/p/a", unread=0, read=2, newest=100)]
        g = groups[0]
        fold_ovr = {}  # shared across calls: an expiring override would
        #                land here, and the assertions must see it
        manual = board.toggle_manual_mode(None, groups, False, fold_ovr)
        self.assertTrue(board.resolve_fold(g, False, fold_ovr, manual))
        board.toggle_group_fold(g, True, fold_ovr, manual)  # o: open
        self.assertFalse(board.resolve_fold(g, False, fold_ovr, manual))
        g["newest"] = 500  # a new event lands in the group
        self.assertFalse(board.resolve_fold(g, False, fold_ovr, manual))
        board.toggle_group_fold(g, False, fold_ovr, manual)  # o: folded
        self.assertTrue(board.resolve_fold(g, False, fold_ovr, manual))
        g["newest"] = 600
        self.assertTrue(board.resolve_fold(g, False, fold_ovr, manual))


class ManualModeNoAutoRuleTests(unittest.TestCase):
    def test_new_event_in_folded_group_does_not_open_it(self):
        groups = [mk_manual_group("/p/a", unread=0, read=2, newest=100)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        g = groups[0]
        g["newest"], g["unread"], g["read"] = 300, 1, 1  # new unread event
        self.assertTrue(board.resolve_fold(g, False, {}, manual))

    def test_open_group_whose_entries_all_read_does_not_fold(self):
        groups = [mk_manual_group("/p/b", unread=1, read=0, newest=200)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        g = groups[0]
        g["unread"], g["read"] = 0, 1  # every entry has now been read
        self.assertFalse(board.resolve_fold(g, False, {}, manual))


class ManualModeNewGroupTests(unittest.TestCase):
    def test_group_first_seen_while_manual_starts_open(self):
        manual = board.toggle_manual_mode(None, [], False, {})
        # Auto would fold this group (nothing unread, nothing running).
        newg = mk_manual_group("/p/new", unread=0, read=3, run=0)
        self.assertFalse(board.resolve_fold(newg, False, {}, manual))


class ManualModeLeaveTests(unittest.TestCase):
    def test_leaving_manual_mode_discards_manual_state(self):
        groups = [mk_manual_group("/p/a", unread=0, read=2, newest=100)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        board.toggle_group_fold(groups[0], True, {}, manual)  # user opens it
        self.assertIsNone(board.toggle_manual_mode(manual, groups, False, {}))

    def test_reentering_after_leaving_snapshots_auto_state_not_old_choice(self):
        groups = [mk_manual_group("/p/a", unread=0, read=2, newest=100)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        board.toggle_group_fold(groups[0], True, {}, manual)  # open, manually
        manual = board.toggle_manual_mode(manual, groups, False, {})  # leave
        self.assertTrue(board.resolve_fold(groups[0], False, {}))  # auto folds
        again = board.toggle_manual_mode(None, groups, False, {})  # re-enter
        self.assertTrue(board.resolve_fold(groups[0], False, {}, again))


class ManualModeShowAllTests(unittest.TestCase):
    def test_show_all_opens_everything_while_manual(self):
        groups = [mk_manual_group("/p/folded", unread=0, read=2),
                  mk_manual_group("/p/open", unread=1, read=0)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        self.assertFalse(board.resolve_fold(groups[0], True, {}, manual))
        self.assertFalse(board.resolve_fold(groups[1], True, {}, manual))

    def test_turning_show_all_off_returns_to_manual_states(self):
        groups = [mk_manual_group("/p/folded", unread=0, read=2),
                  mk_manual_group("/p/open", unread=1, read=0)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        self.assertFalse(board.resolve_fold(groups[0], True, {}, manual))
        self.assertTrue(board.resolve_fold(groups[0], False, {}, manual))
        self.assertFalse(board.resolve_fold(groups[1], False, {}, manual))


class ManualModeHintTests(unittest.TestCase):
    def title_line(self, manual, width=100):
        frame = board.build_frame([], 1000, False, {}, None, 0, 0, width,
                                   20, 3, None, [], None, manual=manual)
        return board.plain_text(frame["lines"][0])

    def test_manual_mode_title_shows_marker_at_width_100(self):
        line = self.title_line({})  # {} is still manual mode
        self.assertIn("(every 3s · [MANUAL])", line)
        self.assertLessEqual(board.disp_width(line), 100)

    def test_auto_mode_title_keeps_full_hint_at_width_100(self):
        line = self.title_line(None)
        self.assertIn("a all · q quit)", line)
        self.assertNotIn("[MANUAL]", line)


class ManualModeSearchUnfoldTests(unittest.TestCase):
    def test_ensure_group_unfolded_opens_folded_group_while_manual(self):
        groups = [mk_manual_group("/p1", unread=0, read=1, newest=1000)]
        manual = board.toggle_manual_mode(None, groups, False, {})
        fold_ovr = {}
        changed = board.ensure_group_unfolded(groups, False, fold_ovr, "/p1",
                                               manual)
        self.assertTrue(changed)
        self.assertFalse(board.resolve_fold(groups[0], False, fold_ovr,
                                             manual))
        groups[0]["newest"] = 1001  # a newer event: the unfold must stay
        self.assertFalse(board.resolve_fold(groups[0], False, fold_ovr,
                                             manual))

    def test_search_incremental_in_manual_mode_unfolds_match_group(self):
        _, groups = mk_full_search_rows()
        manual = board.toggle_manual_mode(None, groups, False, {})
        fold_ovr = {}
        cursor = board.search_incremental(groups, False, fold_ovr, "needle",
                                           None, manual)
        self.assertEqual(cursor, ("entry", "k1", "/p1"))
        self.assertFalse(board.resolve_fold(groups[1], False, fold_ovr,
                                             manual))

    def test_search_jump_in_manual_mode_unfolds_match_group(self):
        _, groups = mk_full_search_rows()
        manual = board.toggle_manual_mode(None, groups, False, {})
        fold_ovr = {}
        anchor = board.cursor_id_for_row(
            board.build_rows(groups, True, {})[0])  # header /p0
        new_cursor, _ = board.search_jump(groups, False, fold_ovr, "needle",
                                           anchor, True, manual)
        self.assertEqual(new_cursor, ("entry", "k1", "/p1"))
        self.assertFalse(board.resolve_fold(groups[1], False, fold_ovr,
                                             manual))


if __name__ == "__main__":
    unittest.main()
