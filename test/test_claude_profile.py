#!/usr/bin/env python3
"""Unit tests for claude-profile.

Pure stdlib `unittest`. No network and no real Keychain — both are stubbed, so
this runs identically on macOS and Linux and in CI. The Linux (file) credential
backend is exercised directly by forcing IS_MACOS=False.

Run:  python3 test/test_claude_profile.py         (or: python3 -m unittest -v)
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@contextlib.contextmanager
def muted():
    """Swallow a command's normal stdout/stderr chatter during a test."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        yield buf


def load_module():
    spec = importlib.util.spec_from_file_location(
        "claude_profile", os.path.join(ROOT, "claude-profile.py")
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cp = load_module()


def ns(**kw):
    return types.SimpleNamespace(**kw)


def setUpModule():
    """No test may reach the network. Any code path that tries to exchange a
    refresh token without stubbing the grant first fails loudly here instead of
    quietly firing an HTTP request at Anthropic with a junk token — which is
    exactly what a `refresh_*_access` call on an unstubbed fixture would do,
    since the fixtures carry deliberately-valid refresh tokens."""
    def _no_network(_rt):
        raise AssertionError(
            "oauth_refresh_grant() called without a stub — a test reached the "
            "network. Stub it (or the refresh_*_access helper) in setUp."
        )
    cp.oauth_refresh_grant = _no_network


def oauth_blob(days_left=30, refresh="r", access="a"):
    """A credential blob with a refresh token expiring `days_left` from now."""
    exp = int((cp.time.time() + days_left * 86400) * 1000)
    o = {"accessToken": access, "refreshToken": refresh, "refreshTokenExpiresAt": exp}
    return json.dumps({"claudeAiOauth": o})


def expired_blob(refresh="r"):
    """A blob whose ACCESS token has already expired (refresh token still good) —
    the parked-account state account_usage_raw refreshes past."""
    now = int(cp.time.time() * 1000)
    o = {"accessToken": "old", "expiresAt": now - 1000,
         "refreshToken": refresh, "refreshTokenExpiresAt": now + 30 * 86400 * 1000}
    return json.dumps({"claudeAiOauth": o})


# ── Linux (file) credential backend ─────────────────────────────────────────
class LinuxCredentialStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._mac, self._pd = cp.IS_MACOS, cp.PARKED_DIR
        cp.IS_MACOS = False
        cp.PARKED_DIR = os.path.join(self.tmp, "parked")

    def tearDown(self):
        cp.IS_MACOS, cp.PARKED_DIR = self._mac, self._pd
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parked_roundtrip_preserves_quotes_and_backslashes(self):
        blob = json.dumps({"claudeAiOauth": {"accessToken": 'a"b\\c/d', "refreshToken": "r"}})
        cp.write_parked_cred("acc", blob)
        self.assertEqual(cp.read_parked_cred("acc"), blob)

    def test_parked_file_is_0600(self):
        cp.write_parked_cred("acc", "{}")
        mode = stat.S_IMODE(os.stat(cp.parked_cred_path("acc")).st_mode)
        self.assertEqual(mode, 0o600)

    def test_parked_names_and_delete(self):
        cp.write_parked_cred("a", "{}")
        cp.write_parked_cred("b", "{}")
        self.assertEqual(cp.parked_names(), {"a", "b"})
        cp.delete_parked_cred("a")
        self.assertEqual(cp.parked_names(), {"b"})
        self.assertIsNone(cp.read_parked_cred("a"))

    def test_live_cred_custom_dir_roundtrip_and_perms(self):
        d = os.path.join(self.tmp, "cfg")
        os.makedirs(d)
        cp.write_live_cred(d, "blob")
        p = os.path.join(d, ".credentials.json")
        self.assertTrue(os.path.exists(p))
        self.assertEqual(cp.read_live_cred(d), "blob")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_missing_returns_none(self):
        self.assertIsNone(cp.read_parked_cred("nope"))
        self.assertIsNone(cp.read_live_cred(os.path.join(self.tmp, "nope")))

    def test_delete_missing_is_noop(self):
        cp.delete_parked_cred("nope")  # must not raise


# ── path resolution ─────────────────────────────────────────────────────────
class ClaudeJsonPath(unittest.TestCase):
    def test_default_dir_uses_home(self):
        self.assertEqual(cp.claude_json_path("~/.claude"), os.path.join(cp.HOME, ".claude.json"))

    def test_custom_dir_is_inside(self):
        self.assertEqual(cp.claude_json_path("/tmp/foo"), "/tmp/foo/.claude.json")

    def test_live_cred_path_default(self):
        self.assertTrue(cp.live_cred_path("~/.claude").endswith("/.claude/.credentials.json"))


# ── extra-usage credits + exhaustion ────────────────────────────────────────
class CreditsAvailable(unittest.TestCase):
    def eu(self, **kw):
        return {"extra_usage": {"is_enabled": True, "spend_limit_reached": False, **kw}}

    def test_absent_extra_usage(self):
        self.assertFalse(cp.credits_available({}))

    def test_disabled(self):
        self.assertFalse(cp.credits_available({"extra_usage": {"is_enabled": False}}))

    def test_has_room(self):
        self.assertTrue(cp.credits_available(self.eu(utilization=40)))

    def test_below_near_cap(self):
        self.assertTrue(cp.credits_available(self.eu(utilization=98)))

    def test_at_near_cap_threshold(self):
        self.assertFalse(cp.credits_available(self.eu(utilization=99)))

    def test_over_cap(self):
        self.assertFalse(cp.credits_available(self.eu(utilization=100)))

    def test_spend_limit_reached(self):
        self.assertFalse(cp.credits_available(self.eu(spend_limit_reached=True, utilization=1)))

    def test_threshold_is_99(self):
        self.assertEqual(cp.CREDITS_EXHAUSTED_PCT, 99)


class ExhaustionAndUsage(unittest.TestCase):
    def test_is_exhausted(self):
        self.assertTrue(cp.is_exhausted([{"utilization": 100}]))
        self.assertTrue(cp.is_exhausted([{"utilization": 50}, {"utilization": 101}]))
        self.assertFalse(cp.is_exhausted([{"utilization": 99}]))

    def test_summarize_modern_limits(self):
        out = cp.summarize_usage({"limits": [{"kind": "session", "utilization": 50, "resets_at": "x"}]})
        self.assertEqual(out[0]["utilization"], 50.0)
        self.assertEqual(out[0]["kind"], "session")

    def test_summarize_legacy_fields(self):
        out = cp.summarize_usage({"five_hour": {"utilization": 30, "resets_at": "x"}})
        self.assertEqual(out[0]["kind"], "five_hour")

    def test_summarize_empty(self):
        self.assertEqual(cp.summarize_usage({}), [])


# ── config-driven per-profile / per-account flags ───────────────────────────
class ProfileFlags(unittest.TestCase):
    def test_exhaust_credits_default_false(self):
        cfg = {"profiles": {"p": {}, "q": {"exhaust_credits": True}}}
        self.assertFalse(cp.profile_exhaust_credits(cfg, "p"))
        self.assertTrue(cp.profile_exhaust_credits(cfg, "q"))


# ── display labels + `resolve --json` (the single-call contract) ────────────
# claude-usage (and through it the statusline) asks exactly one question —
# "which seat is this?" — and renders `label` verbatim. These tests pin the
# shape it depends on.
def snapshot_of(org_type, tier=None):
    """A saved-account snapshot carrying just the plan fields the API reports."""
    return {"accountUuid": "u", "oauthAccount": {
        "organizationType": org_type, "organizationRateLimitTier": tier}}


class DisplayLabels(unittest.TestCase):
    CFG = {
        "profiles": {
            "personal": {"dir": "~/.claude-personal", "accounts": ["max20x", "max5x"],
                         "display_name": "Personal"},
            "work": {"dir": "~/.claude"},
            "pm-me": {"dir": "~/.claude-pm", "accounts": ["solo"]},
        },
        "plan_display_names": {"max5x": "Max", "max20x": "Ultra"},
    }

    def setUp(self):
        # No snapshots: names here come from config alone, and the host's real
        # state dir is never read.
        p = mock.patch.object(cp, "load_snapshot", lambda account: None)
        p.start()
        self.addCleanup(p.stop)

    def test_display_falls_back_to_raw_name(self):
        # No title-case heuristic: an unconfigured name renders as written.
        self.assertEqual(cp.profile_display(self.CFG, "pm-me"), "pm-me")
        self.assertEqual(cp.account_display(self.CFG, "solo"), "solo")
        self.assertEqual(cp.profile_display(self.CFG, "personal"), "Personal")
        self.assertEqual(cp.account_display(self.CFG, "max5x"), "Max")

    def test_legacy_display_key_still_read(self):
        cfg = {"profiles": {"old": {"dir": "~/.claude", "display": "Old"}}}
        self.assertEqual(cp.profile_display(cfg, "old"), "Old")

    def test_legacy_account_display_still_read(self):
        cfg = {"profiles": {}, "account_display": {"a": "Old A", "b": "Old B"},
               "plan_display_names": {"b": "New B"}}
        self.assertEqual(cp.account_display(cfg, "a"), "Old A")
        self.assertEqual(cp.account_display(cfg, "b"), "New B")  # new key wins

    def test_account_named_only_when_serial(self):
        self.assertEqual(cp.compose_label(self.CFG, "personal", "max5x"), "Personal (Max)")
        # One account (or none): the profile name already identifies the seat.
        self.assertEqual(cp.compose_label(self.CFG, "pm-me", "solo"), "pm-me")
        self.assertEqual(cp.compose_label(self.CFG, "work", None), "work")

    def test_profile_dropped_when_it_is_the_only_one(self):
        # A single-profile host: the profile name is a constant, so the label
        # is the account alone — "personal (max20x)" spends most of its width
        # saying nothing.
        solo = {
            "profiles": {"personal": {"dir": "~/.claude",
                                      "accounts": ["max20x", "max5x"],
                                      "display_name": "Personal"}},
            "plan_display_names": {"max20x": "Ultra"},
        }
        self.assertEqual(cp.compose_label(solo, "personal", "max20x"), "Ultra")

    def test_single_profile_single_account_has_no_label(self):
        # Nothing varies, so there is nothing to say — an empty label is a
        # valid answer, not a failure.
        solo = {"profiles": {"personal": {"dir": "~/.claude", "accounts": ["only"],
                                          "display_name": "Personal"}}}
        self.assertEqual(cp.compose_label(solo, "personal", "only"), "")
        self.assertEqual(cp.compose_label(solo, "personal", None), "")

    def test_always_label_names_a_lone_account(self):
        solo = {"profiles": {"personal": {"dir": "~/.claude", "accounts": ["max20x"]}},
                "plan_display_names": {"max20x": "Ultra"}, "always_label": True}
        self.assertEqual(cp.compose_label(solo, "personal", "max20x"), "Ultra")
        # still nothing to say when the live account is unknown
        self.assertEqual(cp.compose_label(solo, "personal", None), "")
        # the profile half keeps its own rule: named only when >1 profile
        duo = dict(solo, profiles={**solo["profiles"],
                   "work": {"dir": "~/.claude-work", "accounts": ["w"]}})
        self.assertEqual(cp.compose_label(duo, "personal", "max20x"), "personal (Ultra)")


# The API still reports the pre-rename Max ids, so plan names are derived:
# organizationType picks the family, the rate-limit tier splits claude_max.
class PlanNames(unittest.TestCase):
    SNAPS = {
        "f": snapshot_of("claude_free"),
        "p": snapshot_of("claude_pro"),
        "m": snapshot_of("claude_max", "default_claude_max_5x"),
        "u": snapshot_of("claude_max", "default_claude_max_20x"),
        "t": snapshot_of("claude_team", "default_claude_max_5x"),  # premium seat
        "e": snapshot_of("claude_enterprise", "default_raven_enterprise"),
        "odd": snapshot_of("claude_max", "default_claude_max_99x"),
        "alien": snapshot_of("claude_galaxy"),
    }
    CFG = {"profiles": {}}

    def setUp(self):
        p = mock.patch.object(cp, "load_snapshot", lambda account: self.SNAPS.get(account))
        p.start()
        self.addCleanup(p.stop)

    def test_built_in_names_need_no_config(self):
        got = {a: cp.account_display(self.CFG, a) for a in "fpmute"}
        self.assertEqual(got, {"f": "Free", "p": "Pro", "m": "Max", "u": "Ultra",
                               "t": "Team", "e": "Enterprise"})

    def test_team_seat_on_max_tier_is_not_max(self):
        # the tier alone would call this premium Team seat "Max"
        self.assertEqual(cp.account_plan("t"), "team")

    def test_unrecognised_plan_or_no_snapshot_falls_back_to_account_name(self):
        for a in ("odd", "alien", "never-saved"):
            self.assertIsNone(cp.account_plan(a))
            self.assertEqual(cp.account_display(self.CFG, a), a)

    def test_config_renames_a_plan(self):
        cfg = {"profiles": {}, "plan_display_names": {"ultra": "Max 20x"}}
        self.assertEqual(cp.account_display(cfg, "u"), "Max 20x")
        self.assertEqual(cp.account_display(cfg, "m"), "Max")  # others keep built-ins

    def test_account_name_beats_plan(self):
        # two accounts on one plan stay distinguishable
        cfg = {"profiles": {}, "plan_display_names": {"u": "Ultra (home)", "ultra": "U"}}
        self.assertEqual(cp.account_display(cfg, "u"), "Ultra (home)")


class ResolveJson(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pdir = os.path.join(self.tmp, "personal")
        os.makedirs(self.pdir)
        self.cfg = {
            "profiles": {
                "personal": {"dir": self.pdir, "accounts": ["max20x", "max5x"],
                             "display_name": "Personal"},
                "work": {"dir": os.path.join(self.tmp, "work")},
            },
            # no plan_display_names: the names below come from the snapshots
        }
        snaps = {"max5x": snapshot_of("claude_max", "default_claude_max_5x"),
                 "max20x": snapshot_of("claude_max", "default_claude_max_20x")}
        self._load, self._state, self._cur = cp.load_config, cp.load_state, cp.current_account_of
        self._snap = cp.load_snapshot
        cp.load_config = lambda required=True: self.cfg
        cp.load_state = lambda: {}
        cp.current_account_of = lambda cfg, p: "max5x" if p == "personal" else None
        cp.load_snapshot = lambda account: snaps.get(account)

    def tearDown(self):
        cp.load_config, cp.load_state, cp.current_account_of = self._load, self._state, self._cur
        cp.load_snapshot = self._snap
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_resolve(self, **kw):
        args = ns(**{"pwd": None, "dir": None, "json": True, "accounts": False, **kw})
        with muted() as buf:
            cp.cmd_resolve(args)
        return json.loads(buf.getvalue())

    def test_by_dir_reverse_lookup(self):
        # The statusline knows the config dir, not a meaningful cwd.
        out = self.run_resolve(dir=self.pdir)
        self.assertTrue(out["active"])
        self.assertEqual(out["profile"], "personal")
        self.assertEqual(out["source"], "dir")
        self.assertEqual(out["label"], "Personal (Max)")
        self.assertEqual(out["schema"], cp.RESOLVE_SCHEMA)

    def test_unclaimed_dir_is_inactive_not_an_error(self):
        out = self.run_resolve(dir=os.path.join(self.tmp, "nope"))
        self.assertEqual(out, {"schema": cp.RESOLVE_SCHEMA, "active": False})

    def test_no_config_is_inactive(self):
        cp.load_config = lambda required=True: None
        self.assertEqual(self.run_resolve(),
                         {"schema": cp.RESOLVE_SCHEMA, "active": False})

    def test_accounts_map_in_one_call(self):
        out = self.run_resolve(dir=self.pdir, accounts=True)
        by_name = {a["name"]: a for a in out["accounts"]}
        self.assertEqual(by_name["max20x"]["profile"], "personal")
        self.assertEqual(by_name["max20x"]["label"], "Personal (Ultra)")
        self.assertFalse(by_name["max20x"]["live"])
        self.assertTrue(by_name["max5x"]["live"])

    def test_plain_output_unchanged(self):
        args = ns(pwd=self.tmp, dir=None, json=False, accounts=False)
        with muted() as buf:
            cp.cmd_resolve(args)
        # `<profile>\t<dir>\t<auto>` — the wrapper porcelain, untouched.
        self.assertEqual(len(buf.getvalue().strip().split("\t")), 3)


# ── colour (status only, never the porcelain) ───────────────────────────────
class Colour(unittest.TestCase):
    """Colour is a display concern for `status`. The invariant that matters is
    that no porcelain can ever grow an escape sequence — the zsh layer,
    claude-usage and these tests all parse those streams by field."""

    def setUp(self):
        self._env = dict(os.environ)
        for k in ("CLAUDE_PROFILE_COLOR", "NO_COLOR"):
            os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def test_off_when_not_a_tty(self):
        # stdout here is a StringIO, i.e. exactly the piped case.
        with muted():
            self.assertFalse(cp.color_enabled())

    def test_always_and_never_force_it(self):
        os.environ["CLAUDE_PROFILE_COLOR"] = "always"
        self.assertTrue(cp.color_enabled())
        os.environ["CLAUDE_PROFILE_COLOR"] = "never"
        self.assertFalse(cp.color_enabled())

    def test_no_color_beats_auto(self):
        os.environ["NO_COLOR"] = "1"
        self.assertFalse(cp.color_enabled())

    def test_no_color_is_honoured_when_empty(self):
        # The NO_COLOR convention is presence-based, not value-based.
        os.environ["NO_COLOR"] = ""
        self.assertFalse(cp.color_enabled())

    def test_explicit_always_outranks_no_color(self):
        # Same precedence as `ls --color=always`: an explicit request wins.
        os.environ["NO_COLOR"] = "1"
        os.environ["CLAUDE_PROFILE_COLOR"] = "always"
        self.assertTrue(cp.color_enabled())

    def test_c_is_a_noop_when_disabled(self):
        os.environ["CLAUDE_PROFILE_COLOR"] = "never"
        self.assertEqual(cp.c("hi", "bold", "green"), "hi")

    def test_c_wraps_and_resets_when_enabled(self):
        os.environ["CLAUDE_PROFILE_COLOR"] = "always"
        self.assertEqual(cp.c("hi", "bold", "green"), "\033[1;32mhi\033[0m")

    def test_c_leaves_empty_text_alone(self):
        # Padding/alignment relies on c("") staying empty rather than becoming
        # a bare reset sequence.
        os.environ["CLAUDE_PROFILE_COLOR"] = "always"
        self.assertEqual(cp.c("", "bold"), "")


# ── OAuth constant resolution (env → config → None) ─────────────────────────
class OAuthSetting(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in
                     ("CLAUDE_PROFILE_CLIENT_ID", "CLAUDE_PROFILE_USAGE_URL")}
        for k in self._env:
            os.environ.pop(k, None)
        self._load = cp.load_config

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cp.load_config = self._load

    def test_env_wins(self):
        os.environ["CLAUDE_PROFILE_CLIENT_ID"] = "envid"
        cp.load_config = lambda **k: {"oauth": {"client_id": "cfgid"}, "profiles": {}}
        self.assertEqual(cp.oauth_setting("client_id"), "envid")

    def test_config_fallback(self):
        cp.load_config = lambda **k: {"oauth": {"client_id": "cfgid"}, "profiles": {}}
        self.assertEqual(cp.oauth_setting("client_id"), "cfgid")

    def test_none_when_unset(self):
        cp.load_config = lambda **k: {"profiles": {}}
        self.assertIsNone(cp.oauth_setting("usage_url"))


# ── refresh gate (the keep-alive "is a grant due?" decision) ────────────────


# ── refresh-deadline ledger (can keep-alive actually gain time?) ────────────








# ── live-session swap guard (+ --force kills) ───────────────────────────────
class EnsureSwappable(unittest.TestCase):
    def setUp(self):
        self._ls, self._ks = cp.live_sessions, cp.kill_sessions

    def tearDown(self):
        cp.live_sessions, cp.kill_sessions = self._ls, self._ks

    def test_no_sessions_ok(self):
        cp.live_sessions = lambda d: []
        cp.ensure_swappable("/x", False)  # must not raise

    def test_refuses_without_force(self):
        cp.live_sessions = lambda d: [{"pid": 5}]
        with self.assertRaises(SystemExit):
            cp.ensure_swappable("/x", False)

    def test_force_kills_then_ok(self):
        seq = [[{"pid": 999}], []]  # sessions present, then gone after kill
        cp.live_sessions = lambda d: (seq.pop(0) if seq else [])
        killed = {}
        cp.kill_sessions = lambda s, **k: killed.setdefault("pids", [x["pid"] for x in s])
        cp.ensure_swappable("/x", True)
        self.assertEqual(killed["pids"], [999])

    def test_force_aborts_if_survivors(self):
        cp.live_sessions = lambda d: [{"pid": 7}]  # never clears
        cp.kill_sessions = lambda s, **k: None
        with self.assertRaises(SystemExit):
            cp.ensure_swappable("/x", True)

    def test_refusal_reports_the_blocked_swap(self):
        """The refusal must say which account you're on and where you'd go —
        the session list alone doesn't answer 'is this worth quitting for?'."""
        cp.live_sessions = lambda d: [{"pid": 5, "cwd": "/w"}]
        with muted() as buf, self.assertRaises(SystemExit):
            cp.ensure_swappable("/x", False, "nothing changed — profile p ...")
        self.assertIn("nothing changed — profile p ...", buf.getvalue())


class SwapContext(unittest.TestCase):
    def setUp(self):
        self._ls = cp.load_snapshot
        cp.load_snapshot = lambda n: {"oauthAccount": {"emailAddress": n + "@x"}}

    def tearDown(self):
        cp.load_snapshot = self._ls

    def test_names_both_ends_with_emails(self):
        s = cp.swap_context("personal", "max20x", "max5x")
        self.assertIn('stays on "max20x" (max20x@x)', s)
        self.assertIn('would go to "max5x" (max5x@x)', s)
        self.assertIn("personal", s)

    def test_unrecognized_current(self):
        s = cp.swap_context("personal", None, "max5x")
        self.assertIn("no recognized live account", s)
        self.assertIn('"max5x"', s)

    def test_label_without_snapshot(self):
        cp.load_snapshot = lambda n: None
        self.assertEqual(cp.account_label("max5x"), '"max5x"')


# ── toggle target selection (cyclic next account) ───────────────────────────
class Toggle(unittest.TestCase):
    def setUp(self):
        self._st = cp.STATE_DIR
        cp.STATE_DIR = tempfile.mkdtemp()
        self.saved = {}
        self._orig = {n: getattr(cp, n) for n in
                      ("load_config", "pick_profile", "profile_dir", "load_state",
                       "save_state", "current_account_of", "ensure_swappable",
                       "load_snapshot", "activate_account", "read_parked_cred")}
        cp.load_config = lambda **k: {"profiles": {"p": {"dir": "~/.claude", "accounts": ["max20x", "max5x"]}}}
        cp.pick_profile = lambda cfg, a: "p"
        cp.profile_dir = lambda cfg, prof: "/x"
        cp.load_state = lambda: {}
        cp.save_state = lambda s: None
        cp.ensure_swappable = lambda d, f, ctx=None: None
        cp.load_snapshot = lambda n: {"oauthAccount": {"emailAddress": n + "@x"}}
        cp.read_parked_cred = lambda n: oauth_blob()
        cp.activate_account = lambda cfg, s, prof, target: self.saved.__setitem__("target", target)

    def tearDown(self):
        shutil.rmtree(cp.STATE_DIR, ignore_errors=True)
        cp.STATE_DIR = self._st
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def _toggle_from(self, current):
        cp.current_account_of = lambda cfg, prof: current
        self.saved.clear()
        with muted():
            cp.cmd_toggle(ns(profile=None, force=False))
        return self.saved.get("target")

    def test_flips_20_to_5(self):
        self.assertEqual(self._toggle_from("max20x"), "max5x")

    def test_flips_5_to_20(self):
        self.assertEqual(self._toggle_from("max5x"), "max20x")

    def test_unknown_current_starts_at_first(self):
        self.assertEqual(self._toggle_from(None), "max20x")


# ── swap preflight: unparked target offers the auth flow ────────────────────
class SwapPreflight(unittest.TestCase):
    """`toggle`/`account` onto an account that was never authenticated."""

    CFG = {"profiles": {"p": {"dir": "~/.claude", "accounts": ["max20x", "max5x"]}}}

    def setUp(self):
        self._st = cp.STATE_DIR
        cp.STATE_DIR = tempfile.mkdtemp()
        # Canary: the redirect must actually cover snapshot paths. A frozen
        # ACCOUNTS_DIR once let this class unlink the operator's real snapshot.
        assert cp.snapshot_path("probe").startswith(cp.STATE_DIR), \
            "STATE_DIR redirect does not cover snapshot_path — refusing to run"
        self.calls = {}
        self._orig = {n: getattr(cp, n) for n in
                      ("load_config", "pick_profile", "profile_dir", "load_state",
                       "save_state", "current_account_of", "ensure_swappable",
                       "load_snapshot", "read_parked_cred", "delete_parked_cred",
                       "activate_account", "auth_account", "interactive")}
        cp.load_config = lambda **k: self.CFG
        cp.pick_profile = lambda cfg, a: "p"
        cp.profile_dir = lambda cfg, prof: "/x"
        cp.load_state = lambda: {}
        cp.save_state = lambda s: None
        cp.current_account_of = lambda cfg, prof: "max20x"
        # the session guard fires only if the preflight wrongly runs first
        cp.ensure_swappable = lambda d, f, ctx=None: self.calls.__setitem__("guard", True)
        cp.delete_parked_cred = lambda n: self.calls.__setitem__("deleted", n)
        cp.activate_account = lambda cfg, s, prof, t: self.calls.__setitem__("target", t)
        # max20x is live and parked; max5x has never been captured
        self.snaps = {"max20x": {"accountUuid": "uuid-20x",
                                 "oauthAccount": {"emailAddress": "a@x"}}}
        cp.load_snapshot = lambda n: self.snaps.get(n)
        cp.read_parked_cred = lambda n: oauth_blob() if n in self.snaps else None
        cp.auth_account = self._fake_auth
        self.auth_captures = "uuid-5x"

    def _fake_auth(self, name, **kw):
        """Stand-in for the login flow: parks whatever uuid the test dictates."""
        self.calls["authed"] = name
        self.snaps[name] = {"accountUuid": self.auth_captures,
                            "oauthAccount": {"emailAddress": name + "@x"}}
        return name + "@x"

    def tearDown(self):
        shutil.rmtree(cp.STATE_DIR, ignore_errors=True)
        cp.STATE_DIR = self._st
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def _toggle(self, answer=None):
        """Run `toggle`; `answer` None = non-interactive, else the typed reply."""
        cp.interactive = lambda: answer is not None
        with mock.patch("builtins.input", lambda *a: answer or ""):
            with muted() as buf:
                try:
                    cp.cmd_toggle(ns(profile=None, force=False))
                    return None, buf.getvalue()
                except SystemExit as e:
                    return e.code, buf.getvalue()

    def test_non_interactive_dies_with_auth_hint(self):
        code, out = self._toggle()
        self.assertEqual(code, 1)
        self.assertIn("claude-profile auth max5x", out)
        self.assertNotIn("target", self.calls)

    def test_preflight_runs_before_the_session_guard(self):
        # the readiness problem must surface without first demanding the
        # operator close every session for a swap that cannot happen
        self._toggle()
        self.assertNotIn("guard", self.calls)

    def test_declining_the_prompt_changes_nothing(self):
        code, out = self._toggle(answer="n")
        self.assertEqual(code, 1)
        self.assertNotIn("authed", self.calls)
        self.assertNotIn("target", self.calls)

    def test_accepting_auths_then_swaps(self):
        code, _ = self._toggle(answer="")  # bare Enter = default yes
        self.assertIsNone(code)
        self.assertEqual(self.calls.get("authed"), "max5x")
        self.assertEqual(self.calls.get("target"), "max5x")
        self.assertTrue(self.calls.get("guard"))  # guard still ran, after

    def test_auth_then_swap_handoff_is_announced(self):
        _, out = self._toggle(answer="")
        self.assertIn("continuing with the swap", out)

    def test_wrong_account_capture_is_rejected_and_discarded(self):
        self.auth_captures = "uuid-20x"  # signed into the live account again
        code, out = self._toggle(answer="y")
        self.assertEqual(code, 1)
        self.assertIn("same account", out)
        self.assertEqual(self.calls.get("deleted"), "max5x")
        self.assertNotIn("target", self.calls)

    def test_ready_account_skips_the_preflight_entirely(self):
        self.snaps["max5x"] = {"accountUuid": "uuid-5x",
                               "oauthAccount": {"emailAddress": "b@x"}}
        code, _ = self._toggle()
        self.assertIsNone(code)
        self.assertNotIn("authed", self.calls)
        self.assertEqual(self.calls.get("target"), "max5x")


# ── auto-rotation with exhaust_credits ──────────────────────────────────────
class RotateExhaustCredits(unittest.TestCase):
    EXH = [{"kind": "5h", "utilization": 100.0, "resets_at": None}]

    def setUp(self):
        self._st = cp.STATE_DIR
        cp.STATE_DIR = tempfile.mkdtemp()
        self.rotated = {}
        self._orig = {n: getattr(cp, n) for n in
                      ("load_config", "pick_profile", "profile_dir", "load_state",
                       "save_state", "current_account_of", "read_parked_cred",
                       "refresh_health", "account_usage", "account_credits",
                       "activate_account")}
        cp.pick_profile = lambda cfg, a: "p"
        cp.profile_dir = lambda cfg, prof: "/x"
        cp.load_state = lambda: {}
        cp.save_state = lambda s: None
        cp.current_account_of = lambda cfg, prof: "a"
        cp.read_parked_cred = lambda n: "{}"  # candidate is parked
        cp.refresh_health = lambda b: ""
        cp.account_usage = lambda cfg, st, pr, ac, ttl=0: (self.EXH if ac == "a" else [], 0)
        cp.activate_account = lambda *a, **k: self.rotated.__setitem__("did", True)

    def tearDown(self):
        shutil.rmtree(cp.STATE_DIR, ignore_errors=True)
        cp.STATE_DIR = self._st
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def _run(self, exhaust, credits):
        cp.load_config = lambda **k: {"profiles": {"p": {"dir": "~/.claude", "accounts": ["a", "b"], "exhaust_credits": exhaust}}}
        cp.account_credits = lambda st, ac: credits
        self.rotated.clear()
        with muted():
            cp.cmd_rotate(ns(profile="p", quiet=True, if_exhausted=True, dry_run=False))
        return self.rotated.get("did", False)

    def test_flag_off_rotates_at_limit(self):
        self.assertTrue(self._run(exhaust=False, credits=True))

    def test_flag_on_with_credits_stays_put(self):
        self.assertFalse(self._run(exhaust=True, credits=True))

    def test_flag_on_without_credits_rotates(self):
        self.assertTrue(self._run(exhaust=True, credits=False))


# ── platform safety: missing `security` binary must degrade, not crash ──────
class SecurityDegrade(unittest.TestCase):
    def setUp(self):
        self._run = cp.subprocess.run

    def tearDown(self):
        cp.subprocess.run = self._run

    def test_missing_security_read_degrades(self):
        def boom(*a, **k):
            raise FileNotFoundError(2, "No such file", "security")
        cp.subprocess.run = boom
        res = cp._security(["find-generic-password"])  # check=False
        self.assertNotEqual(res.returncode, 0)  # clean miss, no raise

    def test_missing_security_write_raises(self):
        def boom(*a, **k):
            raise FileNotFoundError(2, "No such file", "security")
        cp.subprocess.run = boom
        with self.assertRaises(RuntimeError):
            cp._security(["add-generic-password"], check=True)


# ── refresh-token health string ─────────────────────────────────────────────
class RefreshHealth(unittest.TestCase):
    def test_healthy_is_blank(self):
        self.assertEqual(cp.refresh_health(oauth_blob(days_left=25)), "")

    def test_near_expiry_warns(self):
        self.assertIn("expires in", cp.refresh_health(oauth_blob(days_left=5)))

    def test_expired(self):
        self.assertIn("EXPIRED", cp.refresh_health(oauth_blob(days_left=-1)))


# ── account_usage_raw (raw usage JSON, parked-token refresh) ────────────────
class RefreshParkedAccess(unittest.TestCase):
    """The on-demand parked grant. Not a keep-alive — it exists so `usage-json`
    and `anchor-window` can use a parked account whose 8-hour access token has
    lapsed. It must never spend a request on a doomed grant, and must never
    declare success for a pair that did not survive the write."""

    def setUp(self):
        self.store = {}
        self._orig = {n: getattr(cp, n) for n in
                      ("read_parked_cred", "write_parked_cred", "oauth_refresh_grant")}
        cp.read_parked_cred = lambda n: self.store.get(n)
        cp.write_parked_cred = lambda n, blob: self.store.__setitem__(n, blob)
        self.grants = []
        cp.oauth_refresh_grant = self._grant

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def _grant(self, rt):
        self.grants.append(rt)
        return {"access_token": "FRESH", "expires_in": 28800,
                "refresh_token": "r2", "refresh_token_expires_in": 30 * 86400}

    def test_success_reparks_a_usable_pair(self):
        self.store["b"] = expired_blob()
        self.assertTrue(cp.refresh_parked_access("b"))
        self.assertEqual(cp.token_from_blob(self.store["b"]), "FRESH")

    def test_no_parked_credential_declines_without_a_grant(self):
        self.assertFalse(cp.refresh_parked_access("b"))
        self.assertEqual(self.grants, [])

    def test_dead_refresh_token_declines_without_a_grant(self):
        """The deadline is fixed at login and no grant moves it, so once it has
        passed there is nothing to spend a request on."""
        self.store["b"] = oauth_blob(days_left=-1)
        self.assertFalse(cp.refresh_parked_access("b"))
        self.assertEqual(self.grants, [])

    def test_blob_without_a_refresh_token_declines(self):
        self.store["b"] = json.dumps({"claudeAiOauth": {"accessToken": "a"}})
        self.assertFalse(cp.refresh_parked_access("b"))
        self.assertEqual(self.grants, [])

    def test_grant_failure_leaves_the_parked_pair_untouched(self):
        before = expired_blob()
        self.store["b"] = before
        def boom(rt):
            raise RuntimeError("HTTP 400")
        cp.oauth_refresh_grant = boom
        self.assertFalse(cp.refresh_parked_access("b"))
        self.assertEqual(self.store["b"], before)

    def test_readback_mismatch_is_not_success(self):
        """A new refresh token that did not survive the write would be lost
        forever, so a failed read-back must not report success."""
        self.store["b"] = expired_blob()
        cp.write_parked_cred = lambda n, blob: None        # silently drops the write
        self.assertFalse(cp.refresh_parked_access("b"))


class RefreshLiveAccess(unittest.TestCase):
    """Refreshing the *live* credential. Safe only because it refuses while a
    session is running: a live Claude Code process holds the pair in memory and
    rewrites the file on its own refresh, so a concurrent grant can orphan a
    rotated refresh token."""

    def setUp(self):
        self.cfg = {"profiles": {"p": {"dir": "~/.claude"}}}
        self.live = {}
        self.parked = {}
        self.sessions = []
        self._orig = {n: getattr(cp, n) for n in
                      ("read_live_cred", "write_live_cred", "read_parked_cred",
                       "write_parked_cred", "live_sessions", "profile_dir",
                       "oauth_refresh_grant")}
        cp.profile_dir = lambda cfg, prof: "/x"
        cp.read_live_cred = lambda d: self.live.get(d)
        cp.write_live_cred = lambda d, blob: self.live.__setitem__(d, blob)
        cp.read_parked_cred = lambda n: self.parked.get(n)
        cp.write_parked_cred = lambda n, blob: self.parked.__setitem__(n, blob)
        cp.live_sessions = lambda d: self.sessions
        self.grants = []
        cp.oauth_refresh_grant = self._grant

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def _grant(self, rt):
        self.grants.append(rt)
        return {"access_token": "FRESH", "expires_in": 28800,
                "refresh_token": "r2", "refresh_token_expires_in": 30 * 86400}

    def test_refreshes_when_no_session_is_running(self):
        self.live["/x"] = expired_blob()
        self.assertTrue(cp.refresh_live_access(self.cfg, "p"))
        self.assertEqual(cp.token_from_blob(self.live["/x"]), "FRESH")

    def test_refuses_while_a_session_is_running(self):
        """The invariant that makes this safe at all."""
        before = expired_blob()
        self.live["/x"] = before
        self.sessions = [{"pid": 123}]
        self.assertFalse(cp.refresh_live_access(self.cfg, "p"))
        self.assertEqual(self.live["/x"], before)          # untouched
        self.assertEqual(self.grants, [])                  # no request spent

    def test_never_writes_the_parked_store(self):
        self.live["/x"] = expired_blob()
        self.parked["acct"] = "PARKED-UNTOUCHED"
        cp.refresh_live_access(self.cfg, "p")
        self.assertEqual(self.parked, {"acct": "PARKED-UNTOUCHED"})

    def test_no_live_credential_declines(self):
        self.assertFalse(cp.refresh_live_access(self.cfg, "p"))
        self.assertEqual(self.grants, [])

    def test_dead_refresh_token_declines_without_a_grant(self):
        self.live["/x"] = oauth_blob(days_left=-1)
        self.assertFalse(cp.refresh_live_access(self.cfg, "p"))
        self.assertEqual(self.grants, [])

    def test_grant_failure_leaves_the_credential_untouched(self):
        before = expired_blob()
        self.live["/x"] = before
        def boom(rt):
            raise RuntimeError("HTTP 400")
        cp.oauth_refresh_grant = boom
        self.assertFalse(cp.refresh_live_access(self.cfg, "p"))
        self.assertEqual(self.live["/x"], before)

    def test_readback_mismatch_is_not_success(self):
        self.live["/x"] = expired_blob()
        cp.write_live_cred = lambda d, blob: None          # silently drops the write
        self.assertFalse(cp.refresh_live_access(self.cfg, "p"))


class AccountUsageRaw(unittest.TestCase):
    def setUp(self):
        self.cfg = {"profiles": {"p": {"dir": "~/.claude", "accounts": ["live", "parked"]}}}
        self._st = cp.STATE_DIR
        cp.STATE_DIR = tempfile.mkdtemp()                  # isolate the raw-usage cache
        self._orig = {n: getattr(cp, n) for n in
                      ("current_account_of", "read_live_cred", "read_parked_cred",
                       "fetch_usage", "refresh_parked_access", "refresh_live_access",
                       "mutation_lock", "profile_dir")}
        cp.current_account_of = lambda cfg, prof: "live"   # "live" is live, "parked" isn't
        cp.profile_dir = lambda cfg, prof: "/x"
        cp.fetch_usage = lambda tok: {"ok": tok}           # echo the token actually used
        cp.mutation_lock = lambda: contextlib.nullcontext()

    def tearDown(self):
        shutil.rmtree(cp.STATE_DIR, ignore_errors=True)
        cp.STATE_DIR = self._st
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def test_live_valid_token_fetches_without_refresh(self):
        cp.read_live_cred = lambda d: oauth_blob(access="A")
        cp.read_parked_cred = lambda n: None
        seen = {"refresh": 0}
        cp.refresh_parked_access = lambda *a, **k: seen.__setitem__("refresh", seen["refresh"] + 1)
        self.assertEqual(cp.account_usage_raw(self.cfg, "live"), {"ok": "A"})
        self.assertEqual(seen["refresh"], 0)               # a live account is never refreshed

    def test_parked_expired_refreshes_then_fetches(self):
        st = {"blob": expired_blob()}
        cp.read_live_cred = lambda d: None
        cp.read_parked_cred = lambda n: st["blob"]
        def fake_refresh(name):
            st["blob"] = oauth_blob(access="FRESH")        # simulate a successful grant
        cp.refresh_parked_access = fake_refresh
        self.assertEqual(cp.account_usage_raw(self.cfg, "parked"), {"ok": "FRESH"})

    def test_parked_refresh_fails_returns_none(self):
        cp.read_live_cred = lambda d: None
        cp.read_parked_cred = lambda n: expired_blob()     # stays expired even after refresh
        cp.refresh_parked_access = lambda *a, **k: None
        self.assertIsNone(cp.account_usage_raw(self.cfg, "parked"))

    def test_live_expired_refreshes_via_the_live_path(self):
        """A live account with a lapsed access token is refreshed from the
        profile's own store — not the parked one, which may be an older
        snapshot of a chain that has since rotated."""
        st = {"blob": expired_blob()}
        cp.read_live_cred = lambda d: st["blob"]
        cp.read_parked_cred = lambda n: None
        seen = {"parked": 0}
        cp.refresh_parked_access = lambda *a, **k: seen.__setitem__("parked", seen["parked"] + 1)
        cp.refresh_live_access = lambda cfg, prof: st.__setitem__("blob", oauth_blob(access="FRESH"))
        self.assertEqual(cp.account_usage_raw(self.cfg, "live"), {"ok": "FRESH"})
        self.assertEqual(seen["parked"], 0)                # never the parked store

    def test_live_refresh_declining_returns_none(self):
        cp.read_live_cred = lambda d: expired_blob()       # stays expired (e.g. session running)
        cp.read_parked_cred = lambda n: None
        cp.refresh_live_access = lambda cfg, prof: False
        self.assertIsNone(cp.account_usage_raw(self.cfg, "live"))

    def test_stale_cache_served_on_fetch_failure(self):
        # 1st call succeeds and populates the cache.
        cp.read_live_cred = lambda d: oauth_blob(access="A")
        cp.read_parked_cred = lambda n: None
        self.assertEqual(cp.account_usage_raw(self.cfg, "live", ttl=0), {"ok": "A"})
        # Now the fetch breaks (rate limit / token lapse); ttl=0 forces a re-fetch
        # attempt, which fails → the last-known-good must be served, not None.
        cp.fetch_usage = lambda tok: None
        self.assertEqual(cp.account_usage_raw(self.cfg, "live", ttl=0), {"ok": "A"})

    def test_fresh_cache_short_circuits_fetch(self):
        cp.read_live_cred = lambda d: oauth_blob(access="A")
        cp.read_parked_cred = lambda n: None
        self.assertEqual(cp.account_usage_raw(self.cfg, "live"), {"ok": "A"})
        # Within ttl, a second call serves cache without touching the token path.
        cp.read_live_cred = lambda d: (_ for _ in ()).throw(AssertionError("refetched"))
        self.assertEqual(cp.account_usage_raw(self.cfg, "live"), {"ok": "A"})


# ── usage-json porcelain (consumed by `claude-usage --all`) ─────────────────
class CmdUsageJson(unittest.TestCase):
    def setUp(self):
        self._orig = {n: getattr(cp, n) for n in ("load_config", "account_usage_raw", "pick_profile")}
        cp.load_config = lambda **k: {"profiles": {
            "p1": {"dir": "~/.claude", "accounts": ["a", "b"]},
            "p2": {"dir": "~/x", "accounts": ["c"]}}}

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(cp, n, v)

    def _run(self, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            cp.cmd_usage_json(ns(**{"account": None, "all": False, "profile": None, "fresh": False, **kw}))
        return buf.getvalue().rstrip("\n").split("\n")

    def test_all_sorted_with_gap(self):
        cp.account_usage_raw = lambda cfg, name, ttl=None: ({"who": name} if name != "b" else None)
        lines = self._run(all=True)
        self.assertEqual(lines[0], 'a\t{"who":"a"}')       # compact JSON, no spaces
        self.assertEqual(lines[1], 'b\t')                   # unavailable → empty field
        self.assertEqual(lines[2], 'c\t{"who":"c"}')       # every profile's accounts, sorted

    def test_single_account(self):
        cp.account_usage_raw = lambda cfg, name, ttl=None: {"who": name}
        self.assertEqual(self._run(account="c"), ['c\t{"who":"c"}'])

    def test_default_profile_scope(self):
        cp.pick_profile = lambda cfg, args: "p1"
        cp.account_usage_raw = lambda cfg, name, ttl=None: {"n": name}
        names = [l.split("\t")[0] for l in self._run()]
        self.assertEqual(names, ["a", "b"])                 # just the resolved profile


if __name__ == "__main__":
    unittest.main(verbosity=2)
