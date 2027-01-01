import importlib.util
import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest import mock

from PIL import Image


MODULE_PATH = os.path.join(os.path.dirname(__file__), "server.py")
SPEC = importlib.util.spec_from_file_location("launcher_server", MODULE_PATH)
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)
# テスト中のセッション一覧取得が利用者の実データを更新しないよう隔離する。
TEST_RUNTIME_DIR = tempfile.TemporaryDirectory()
server.DATA_DIR = TEST_RUNTIME_DIR.name
server.SESSION_REGISTRY_PATH = os.path.join(TEST_RUNTIME_DIR.name, "sessions.json")
server.WORKTREE_REGISTRY_PATH = os.path.join(TEST_RUNTIME_DIR.name, "worktrees.json")
# セッション一覧キャッシュを期限切れにしない。放置すると裏の更新スレッドが
# 実 tmux を叩き、その subprocess 呼び出しが別テストのモックに紛れ込む。
server.SESSION_CACHE.update(
    {"expires": float("inf"), "items": [], "loading": False, "loaded": True}
)

USAGE_PATH = os.path.join(os.path.dirname(__file__), "tools", "ai-usage.py")
USAGE_SPEC = importlib.util.spec_from_file_location("ai_usage", USAGE_PATH)
ai_usage = importlib.util.module_from_spec(USAGE_SPEC)
USAGE_SPEC.loader.exec_module(ai_usage)


class BundledUsageCommandTest(unittest.TestCase):
    """同梱の参考実装が、server.py が読める形のJSONを出すことを確かめる。"""

    CLAUDE_USAGE = {
        "limits": [
            {"kind": "session", "percent": 42.0, "resets_at": "2026-09-05T06:00:00Z"},
            {
                "kind": "weekly_all",
                "percent": 95.5,
                "resets_at": "2026-09-09T06:00:00Z",
            },
            {
                "kind": "weekly_scoped",
                "percent": 12.0,
                "scope": {"model": {"display_name": "Fable"}},
            },
        ],
        "extra_usage": {
            "is_enabled": True,
            "decimal_places": 2,
            "used_credits": 150,
            "monthly_limit": 5000,
            "utilization": 3.0,
        },
    }

    def test_claude_rows_carry_the_fields_the_sidebar_reads(self):
        parsed = ai_usage.claude_parse(self.CLAUDE_USAGE)

        labels = [row["label"] for row in parsed["rows"]]
        self.assertEqual(["5時間枠", "週間枠", "週間枠 (Fable)"], labels)
        for row in parsed["rows"]:
            self.assertEqual({"label", "percent", "reset_label", "level"}, set(row))
        # 90%以上は critical、70%未満は normal
        self.assertEqual("normal", parsed["rows"][0]["level"])
        self.assertEqual("critical", parsed["rows"][1]["level"])
        self.assertEqual("追加クレジット", parsed["extra"]["label"])
        self.assertEqual("$1.50 / $50.00", parsed["extra"]["reset_label"])

    def test_claude_falls_back_to_the_older_window_shape(self):
        parsed = ai_usage.claude_parse(
            {"five_hour": {"utilization": 8.0}, "seven_day": {"utilization": 71.0}}
        )

        self.assertEqual(["5時間枠", "週間枠"], [r["label"] for r in parsed["rows"]])
        self.assertEqual("warning", parsed["rows"][1]["level"])

    def test_codex_hides_unused_additional_windows(self):
        parsed = ai_usage.codex_parse(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 30.0,
                        "limit_window_seconds": 5 * 3600,
                    },
                    "secondary_window": {
                        "used_percent": 60.0,
                        "limit_window_seconds": 7 * 24 * 3600,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "Spark",
                        "rate_limit": {"primary_window": {"used_percent": 0.0}},
                    },
                    {
                        "limit_name": "Pro",
                        "rate_limit": {"primary_window": {"used_percent": 5.0}},
                    },
                ],
            }
        )

        self.assertEqual(
            ["5時間枠", "週間枠", "Pro"], [r["label"] for r in parsed["rows"]]
        )

    def test_localize_usage_label_translates_the_dynamic_labels(self):
        self.assertEqual(
            "Weekly (Opus)", server.localize_usage_label("週間枠 (Opus)", "en")
        )
        self.assertEqual(
            "Weekly (Claude Sonnet 4.5)",
            server.localize_usage_label("週間枠 (Claude Sonnet 4.5)", "en"),
        )
        self.assertEqual("3-hour", server.localize_usage_label("3時間枠", "en"))
        self.assertEqual("30-day", server.localize_usage_label("30日枠", "en"))
        # 雛形に当てはまらないラベルと日本語表示はそのまま返す
        self.assertEqual("Pro", server.localize_usage_label("Pro", "en"))
        self.assertEqual(
            "週間枠 (Opus)", server.localize_usage_label("週間枠 (Opus)", "ja")
        )

    def test_localize_usage_data_translates_the_bundled_labels(self):
        data = {
            "providers": [
                {
                    "name": "Claude Code",
                    "ok": True,
                    "rows": ai_usage.claude_parse(self.CLAUDE_USAGE)["rows"],
                    "extra": ai_usage.claude_parse(self.CLAUDE_USAGE)["extra"],
                }
            ]
        }

        localized = server.localize_usage_data(data, "en")

        rows = localized["providers"][0]["rows"]
        self.assertEqual("5-hour", rows[0]["label"])
        self.assertEqual("Weekly", rows[1]["label"])
        self.assertTrue(rows[0]["reset_label"].startswith("Resets "))
        self.assertEqual("Extra credits", localized["providers"][0]["extra"]["label"])

    def test_usage_data_reads_the_bundled_script_output(self):
        payload = json.dumps({"providers": [{"name": "Claude Code", "ok": True}]})
        with mock.patch.object(server, "USAGE_COMMAND", "echo ignored"):
            with mock.patch.object(
                server.subprocess,
                "run",
                return_value=SimpleNamespace(stdout=payload),
            ):
                server.USAGE_CACHE.update(data=None, at=0.0)
                data = server.usage_data()

        self.assertEqual("Claude Code", data["providers"][0]["name"])
        server.USAGE_CACHE.update(data=None, at=0.0)


class CodexModelsTest(unittest.TestCase):
    def test_reads_visible_models_in_priority_order(self):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as cache:
            json.dump(
                {
                    "models": [
                        {
                            "slug": "gpt-5.6-sol",
                            "display_name": "GPT-5.6-Sol",
                            "visibility": "list",
                            "priority": 6,
                        },
                        {
                            "slug": "gpt-hidden",
                            "display_name": "Hidden",
                            "visibility": "hide",
                            "priority": 2,
                        },
                        {
                            "slug": "gpt-6-astra",
                            "display_name": "GPT-6-Astra",
                            "visibility": "list",
                            "priority": 1,
                        },
                    ]
                },
                cache,
            )
            cache.flush()

            models = server.codex_models_from_cache(cache.name)

        self.assertEqual(
            [
                ("gpt-6-astra", "6 Astra"),
                ("gpt-5.6-sol", "5.6 Sol"),
            ],
            models,
        )

    def test_falls_back_when_cache_is_unreadable(self):
        self.assertEqual([], server.codex_models_from_cache("/missing/models.json"))

    def test_available_models_use_cli_catalog_and_cache_the_result(self):
        payload = {
            "models": [
                {
                    "slug": "gpt-6-astra",
                    "display_name": "GPT-6-Astra",
                    "visibility": "list",
                    "priority": 1,
                }
            ]
        }
        result = SimpleNamespace(returncode=0, stdout=json.dumps(payload))
        with (
            mock.patch.object(server, "CODEX_MODELS_CACHE", {"at": 0.0, "models": []}),
            mock.patch.object(server.time, "time", return_value=1000.0),
            mock.patch.object(server.subprocess, "run", return_value=result) as run,
        ):
            first = server.available_codex_models()
            second = server.available_codex_models()

        self.assertEqual([("gpt-6-astra", "6 Astra")], first)
        self.assertEqual(first, second)
        run.assert_called_once_with(
            [server.CODEX_BIN, "debug", "models"],
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_available_models_fall_back_to_file_cache(self):
        failed = SimpleNamespace(returncode=1, stdout="")
        fallback = [("gpt-5.6-sol", "5.6 Sol")]
        with (
            mock.patch.object(server, "CODEX_MODELS_CACHE", {"at": 0.0, "models": []}),
            mock.patch.object(server.time, "time", return_value=1000.0),
            mock.patch.object(server.subprocess, "run", return_value=failed),
            mock.patch.object(server, "codex_models_from_cache", return_value=fallback),
        ):
            models = server.available_codex_models()

        self.assertEqual(fallback, models)

    def test_configured_models_override_discovery(self):
        configured = {"codex": [["default", "既定"], ["custom", "Custom"]]}
        with (
            mock.patch.object(server, "CONFIG", {"models": configured}),
            mock.patch.object(server, "available_codex_models") as discovery,
        ):
            models = server.models_for_tool("codex")

        self.assertEqual([("default", "既定"), ("custom", "Custom")], models)
        discovery.assert_not_called()

    def test_unconfigured_models_follow_codex_catalog(self):
        with (
            mock.patch.object(server, "CONFIG", {"models": {"claude": []}}),
            mock.patch.object(
                server,
                "available_codex_models",
                return_value=[("gpt-6-astra", "6 Astra")],
            ),
        ):
            models = server.models_for_tool("codex")

        self.assertEqual(
            [("default", "デフォルト"), ("gpt-6-astra", "6 Astra")],
            models,
        )

    def test_codex_models_are_switchable_after_launch(self):
        with (
            mock.patch.object(server, "CONFIG", {"models": {}}),
            mock.patch.object(
                server,
                "available_codex_models",
                return_value=[("gpt-6-astra", "6 Astra")],
            ),
        ):
            choices = server.switchable_models("codex")

        self.assertEqual(["gpt-6-astra"], choices)
        self.assertEqual([], server.switchable_models("shell"))


class SessionCacheTest(unittest.TestCase):
    """起動/終了直後に古いセッション一覧を確定させない。"""

    def setUp(self):
        self.saved = dict(server.SESSION_CACHE)

    def tearDown(self):
        server.SESSION_CACHE.clear()
        server.SESSION_CACHE.update(self.saved)

    def test_reload_when_invalidated_during_fill(self):
        stale = [{"name": "agent-old"}]
        fresh = [*stale, {"name": "agent-new"}]
        loads = []

        def load_managed_sessions(persist=True):
            loads.append(len(loads))
            if len(loads) == 1:
                # 一覧を読んでいる最中に新しいセッションが起動・登録された
                server.invalidate_session_cache()
                return stale
            return fresh

        server.SESSION_CACHE.update(
            {"expires": 0, "items": [], "loading": True, "loaded": False}
        )
        with mock.patch.object(
            server, "load_managed_sessions", side_effect=load_managed_sessions
        ):
            server.fill_session_cache()

        self.assertEqual([0, 1], loads)
        self.assertEqual(fresh, server.SESSION_CACHE["items"])
        self.assertTrue(server.SESSION_CACHE["loaded"])
        self.assertFalse(server.SESSION_CACHE["loading"])
        self.assertTrue(server.valid_session("agent-new"))

    def test_fill_releases_loading_flag_on_failure(self):
        server.SESSION_CACHE.update({"loading": True, "loaded": False})
        with mock.patch.object(
            server, "load_managed_sessions", side_effect=RuntimeError("tmux")
        ):
            with self.assertRaises(RuntimeError):
                server.fill_session_cache()
        self.assertFalse(server.SESSION_CACHE["loading"])

    def test_failed_load_keeps_previous_list_and_reports_error(self):
        previous = [{"name": "agent-old"}]
        server.SESSION_CACHE.update(
            {"expires": 0, "items": previous, "loading": False, "loaded": False}
        )
        with (
            mock.patch.object(
                server,
                "tmux_run",
                side_effect=subprocess.TimeoutExpired("tmux", 10),
            ),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            items, error = server.session_list()
        self.assertEqual(previous, items)
        self.assertEqual("tmux の応答がありません", error)
        self.assertIn("[sessions]", stderr.getvalue())

        server.invalidate_session_cache()
        with mock.patch.object(server, "load_managed_sessions", return_value=[]):
            self.assertEqual(([], ""), server.session_list())

    def test_tmux_error_is_distinguished_from_no_server(self):
        for stderr in (
            "no server running on /tmp/tmux-501/default",
            "error connecting to /tmp/tmux-501/default (No such file or directory)",
            "error connecting to /tmp/tmux-501/default (Connection refused)",
        ):
            result = SimpleNamespace(returncode=1, stdout="", stderr=stderr)
            with (
                self.subTest(stderr=stderr),
                mock.patch.object(server, "tmux_run", return_value=result),
            ):
                self.assertEqual([], server.load_managed_sessions())
        for stderr in ("error connecting to /tmp/x (Permission denied)", ""):
            result = SimpleNamespace(returncode=1, stdout="", stderr=stderr)
            with (
                self.subTest(stderr=stderr),
                mock.patch.object(server, "tmux_run", return_value=result),
                self.assertRaises(server.SessionListError),
            ):
                server.load_managed_sessions()

    def test_startup_continues_when_list_is_unavailable(self):
        with (
            mock.patch.object(
                server, "tmux_run", side_effect=subprocess.TimeoutExpired("tmux", 10)
            ),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            self.assertEqual(0, server.register_live_sessions_for_restore())

    def test_unfinished_first_load_is_not_an_empty_list(self):
        server.SESSION_CACHE.update(
            {
                "expires": 0,
                "items": [],
                "loading": True,
                "loaded": False,
                "error": "",
            }
        )
        with mock.patch.object(server.time, "time", side_effect=[1, 1, 100]):
            items, error = server.session_list()
        self.assertEqual([], items)
        self.assertTrue(error)

    def test_sidebar_api_returns_list_error_only_on_failure(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler.path = "/api/sidebar"
        for error in ("", "tmux の応答がありません"):
            with (
                self.subTest(error=error),
                mock.patch.object(server, "session_list", return_value=([], error)),
                mock.patch.object(handler, "_json") as response,
            ):
                handler.do_GET()
            body = response.call_args.args[0]
            self.assertEqual([], body["items"])
            self.assertEqual(error, body.get("list_error", ""))

    def test_failed_list_uses_last_states_without_asking_tmux(self):
        items = [{"name": "agent-a"}, {"name": "agent-new"}]
        with (
            mock.patch.dict(server.LAST_SIDEBAR_STATES, clear=True),
            mock.patch.object(
                server, "sidebar_status", return_value=("選択待ち", "ask")
            ) as status,
            mock.patch.object(
                server, "decision_summary", return_value="どちらにする？"
            ) as decision,
        ):
            server.sidebar_states(items[:1])
            states, error = server.sidebar_states(items, "tmux の応答がありません")
        status.assert_called_once()
        decision.assert_called_once()
        self.assertEqual(("選択待ち", "ask", "どちらにする？"), states["agent-a"])
        self.assertEqual("状態不明", states["agent-new"][0])
        self.assertEqual("tmux の応答がありません", error)

    def test_failure_during_status_check_stops_and_keeps_last_states(self):
        items = [{"name": "agent-a"}, {"name": "agent-b"}]
        last = {"agent-a": ("選択待ち", "ask", "どちらにする？")}

        def check(item):
            server.SESSION_CACHE["error"] = "tmux の応答がありません"
            return "返事待ち", "wait"

        with (
            mock.patch.dict(server.LAST_SIDEBAR_STATES, last, clear=True),
            mock.patch.object(server, "sidebar_status", side_effect=check) as status,
        ):
            states, error = server.sidebar_states(items)
            self.assertEqual(last, server.LAST_SIDEBAR_STATES)
        status.assert_called_once()
        self.assertEqual(last["agent-a"], states["agent-a"])
        self.assertEqual("tmux の応答がありません", error)

    def test_swallowed_tmux_timeout_stops_remaining_checks(self):
        items = [
            {"name": f"agent-{n}", "tool": "claude", "log_path": ""} for n in range(7)
        ]
        last = {"agent-0": ("選択待ち", "ask", "どちらにする？")}
        with (
            mock.patch.dict(server.LAST_SIDEBAR_STATES, last, clear=True),
            mock.patch.dict(server.SESSION_CACHE, {"error": ""}),
            mock.patch.object(
                server.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("tmux", 10),
            ) as run,
        ):
            states, error = server.sidebar_states(items)
        self.assertEqual(1, run.call_count)
        self.assertEqual(last["agent-0"], states["agent-0"])
        self.assertTrue(error)

    def test_last_states_do_not_grow_without_limit(self):
        with (
            mock.patch.dict(server.LAST_SIDEBAR_STATES, clear=True),
            mock.patch.object(server, "LAST_SIDEBAR_STATES_MAX", 2),
            mock.patch.object(server, "sidebar_status", return_value=("完了", "done")),
        ):
            for name in ("agent-a", "agent-b", "agent-c"):
                server.sidebar_states([{"name": name}])
            self.assertEqual(["agent-b", "agent-c"], list(server.LAST_SIDEBAR_STATES))

    def test_initial_sidebar_shows_notice_only_on_failure(self):
        for error, expected in (("", True), ("tmux の応答がありません", False)):
            with (
                self.subTest(error=error),
                mock.patch.object(server, "session_list", return_value=([], error)),
            ):
                sidebar = server.build_sidebar(None)
            hidden = '<p id="list-notice" role="status" hidden>' in sidebar
            self.assertEqual(expected, hidden)
            self.assertIn('id="list-notice"', sidebar)

    def test_running_conversation_is_not_offered_for_resume_on_failure(self):
        session_id = "01234567-89ab-cdef-0123-456789abcdef"
        active = {"name": "agent-a", "tool": "claude", "session_id": session_id}
        with (
            tempfile.TemporaryDirectory() as home,
            mock.patch.object(server, "HOME", home),
            mock.patch.object(server, "RECENT_DIRS", []),
            mock.patch.object(server, "session_list", return_value=([active], "失敗")),
        ):
            project = os.path.join(home, ".claude", "projects", "demo")
            os.makedirs(project)
            log = os.path.join(project, session_id + ".jsonl")
            with open(log, "w", encoding="utf-8") as output:
                output.write(
                    json.dumps(
                        {"type": "user", "cwd": home, "message": {"content": "依頼"}}
                    )
                )
            self.assertEqual([], server.recent_conversations())
            with mock.patch.object(server, "session_list", return_value=([], "")):
                self.assertEqual(1, len(server.recent_conversations()))

    def test_previous_list_is_only_for_display(self):
        previous = [{"name": "agent-old"}]
        # 失敗が確定しているときと、読み直しがまだ終わっていないとき
        for error in (
            "tmux の応答がありません",
            "セッション一覧の取得が終わっていません",
        ):
            with (
                self.subTest(error=error),
                mock.patch.object(
                    server, "session_list", return_value=(previous, error)
                ),
            ):
                self.assertEqual([], server.managed_sessions())
                self.assertFalse(server.valid_session("agent-old"))

    def test_session_actions_are_refused_while_list_is_unavailable(self):
        for action in ("restart", "kill", "handoff", "model", "input", "viewed"):
            handler = object.__new__(server.Handler)
            handler.client_address = ("127.0.0.1", 12345)
            handler.headers = {
                "Content-Length": "0",
                "X-Agent-Deck-Request": "viewed",
            }
            handler.rfile = io.BytesIO()
            handler.path = f"/api/sessions/agent-old/{action}"
            server.SESSION_CACHE.update(
                {
                    "expires": float("inf"),
                    "items": [{"name": "agent-old"}],
                    "loaded": True,
                    "error": "tmux の応答がありません",
                }
            )
            with (
                self.subTest(action=action),
                mock.patch.object(server, "tmux_run") as tmux,
                mock.patch.object(handler, "_json") as response,
            ):
                handler.do_POST()
                tmux.assert_not_called()
                self.assertEqual(503, response.call_args.args[1])


class ReverseLogReadTest(unittest.TestCase):
    """会話ログは末尾から、必要な分だけ読む。"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "log.jsonl")

    def write(self, data):
        with open(self.path, "wb") as output:
            output.write(data)

    def read(self, **options):
        return list(server.read_json_lines_reverse(self.path, **options))

    def test_lines_across_chunks_keep_order_and_content(self):
        # 65536 バイトの区切りをまたぐ行、1行で何区切りにもなる行、日本語を混ぜる
        sizes = [1, 65530, 10, 200000, 65536, 3, 131072, 7]
        items = [{"n": n, "text": "あ" + "x" * size} for n, size in enumerate(sizes)]
        lines = [json.dumps(item, ensure_ascii=False).encode() for item in items]
        for ending in (b"", b"\n"):
            with self.subTest(ending=ending):
                self.write(b"\n".join(lines) + ending)
                self.assertEqual(items[::-1], self.read())

    def test_newline_on_chunk_boundary(self):
        first = json.dumps({"n": 1}).encode()
        for shift in (-1, 0, 1):
            padding = 65536 - len(b'{"t": ""}') + shift
            second = json.dumps({"t": "x" * padding}).encode()
            with self.subTest(shift=shift):
                self.write(first + b"\n" + second)
                self.assertEqual([json.loads(second), {"n": 1}], self.read())

    def test_broken_and_blank_lines_are_skipped(self):
        self.write(b'{"n": 1}\n\nbroken\n\xff\n{"n": 2}\n{"n":')
        self.assertEqual([{"n": 2}, {"n": 1}], self.read())
        self.write(b"")
        self.assertEqual([], self.read())
        self.assertEqual([], list(server.read_json_lines_reverse(self.path + "-none")))

    def test_limits(self):
        self.write(b"".join(b'{"n": %d}\n' % n for n in range(20000)))
        self.assertEqual([19999, 19998], [i["n"] for i in self.read(max_lines=2)])
        # 上限で切れた行の断片は返さない
        limited = self.read(max_lines=100000, max_bytes=65536)
        self.assertEqual(
            list(range(19999, 19999 - len(limited), -1)), [i["n"] for i in limited]
        )
        self.assertLess(len(limited), 20000)

    def test_byte_limit_at_line_start_keeps_the_whole_line(self):
        line = json.dumps({"t": "x" * (65535 - len(b'{"t": ""}'))}).encode() + b"\n"
        self.assertEqual(65536, len(line))
        self.write(b'{"n": 1}\n' + line)
        self.assertEqual([json.loads(line)], self.read(max_bytes=65536))

    def test_session_messages_stops_reading_when_limit_is_reached(self):
        line = json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "x" * 1000}]},
            }
        ).encode()
        self.write((line + b"\n") * 5000)
        sizes = []

        class CountingReader(io.BufferedReader):
            def read(self, size=-1):
                data = super().read(size)
                sizes.append(len(data))
                return data

        with mock.patch.object(
            server,
            "open",
            create=True,
            side_effect=lambda path, mode: CountingReader(io.FileIO(path)),
        ):
            messages = server.session_messages(self.path, "claude", limit=300)
        self.assertEqual(300, len(messages))
        # 300件ぶん（約33万バイト）と1区切りの余りまで。全体は500万バイトを超える
        self.assertLessEqual(sum(sizes), 300 * (len(line) + 1) + 2 * 65536)

    def test_transcript_reads_conversation_once(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler.path = "/api/sessions/agent-test/transcript"
        item = {"name": "agent-test", "tool": "claude", "log_path": self.path}
        messages = [
            {"role": "user", "text": "質問"},
            {"role": "assistant", "text": "回答"},
        ]
        with (
            mock.patch.object(server, "managed_sessions", return_value=[item]),
            mock.patch.object(
                server, "session_messages", return_value=messages
            ) as read,
            mock.patch.object(server, "session_update_status", return_value=None),
            mock.patch.object(server, "pending_question", return_value=None),
            mock.patch.object(server, "pending_shell_auth", return_value=""),
            mock.patch.object(server, "session_activity", return_value=""),
            mock.patch.object(handler, "_json") as response,
        ):
            handler.do_GET()
        read.assert_called_once()
        body = response.call_args.args[0]
        self.assertEqual(messages, body["messages"])
        self.assertEqual("── あなた ──\n質問\n\n── claude ──\n回答", body["output"])


class SlowRequestLogTest(unittest.TestCase):
    def request(self, path, elapsed):
        handler = object.__new__(server.Handler)
        handler.path = path
        with (
            mock.patch.object(handler, "_handle_get"),
            mock.patch.object(server.time, "monotonic", side_effect=[0, elapsed]),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            handler.do_GET()
        return stderr.getvalue()

    def test_only_slow_api_requests_are_logged_without_query(self):
        path = "/api/sessions/agent-test/transcript?search=private"
        logged = self.request(path, 12.3)
        self.assertIn("/api/sessions/agent-test/transcript took 12.3s", logged)
        self.assertNotIn("private", logged)
        self.assertEqual("", self.request(path, 9))
        self.assertEqual("", self.request("/uploads/agent-test/movie.mp4", 60))


class HandoffTranscriptTest(unittest.TestCase):
    def test_handoff_contains_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            log = os.path.join(directory, "log.jsonl")
            with open(log, "w", encoding="utf-8") as output:
                output.write(
                    json.dumps({"type": "user", "message": {"content": "続きを頼む"}})
                )
            item = {
                "name": "agent-test",
                "tool": "claude",
                "cwd": directory,
                "log_path": log,
            }
            with (
                mock.patch.object(server, "UPLOAD_DIR", directory),
                mock.patch.object(server, "cleanup_uploads"),
            ):
                path = server.save_handoff(item)
            with open(path, encoding="utf-8") as source:
                self.assertIn("── あなた ──\n続きを頼む", source.read())


class SessionContextTest(unittest.TestCase):
    def test_fable_minor_version_uses_one_million_token_window(self):
        self.assertEqual(1_000_000, server.claude_context_window("claude-fable-5-1"))

    def test_fable_context_percentage_uses_one_million_token_window(self):
        record = {
            "type": "assistant",
            "message": {
                "model": "claude-fable-5-1",
                "usage": {
                    "input_tokens": 86,
                    "cache_creation_input_tokens": 603,
                    "cache_read_input_tokens": 192_543,
                    "output_tokens": 775,
                },
            },
        }
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")
            log.flush()

            self.assertEqual(19, server.session_context(log.name, "claude"))


class FrontendTemplateTest(unittest.TestCase):
    def test_language_is_selected_by_query_cookie_then_browser(self):
        self.assertEqual("en", server.preferred_language("en", "", "ja-JP"))
        self.assertEqual(
            "ja",
            server.preferred_language("", "agent_deck_language=ja", "en-US,en;q=0.9"),
        )
        self.assertEqual("en", server.preferred_language("", "", "fr,en;q=0.8"))
        self.assertEqual("ja", server.preferred_language("", "", "en;q=0"))
        self.assertEqual("ja", server.preferred_language("", "", "fr-FR"))

    def test_every_page_applies_saved_font_scale_before_render(self):
        tag = '<script src="/static/font-scale.js?v={favicon_version}"></script>'
        sources = [server.LIST_PAGE, server.TERMINAL_PAGE]
        for name in ("new.html", "settings.html"):
            path = os.path.join(os.path.dirname(__file__), "templates", name)
            with open(path, encoding="utf-8") as source:
                sources.append(source.read())
        for source in sources:
            head = source.split("</head>", 1)[0]
            self.assertIn(tag, head)
            # 本文の基準サイズを px で固定すると、ルートの倍率が効かなくなる。
            self.assertNotRegex(head, r"body \{\{?[^}]*font-size: \d+px")

    def test_english_launcher_has_localized_assets_without_switch(self):
        with mock.patch.object(server, "recent_conversations", return_value=[]):
            page = server.render(language="en")
        script_path = os.path.join(os.path.dirname(__file__), "static", "new.js")
        with open(script_path, encoding="utf-8") as source:
            script = server.localize_source(source.read(), "en")

        self.assertIn('<html lang="en">', page)
        self.assertIn("Launch from a project", page)
        self.assertIn("Launch from an issue or PR", page)
        self.assertIn("Enter a number or URL to preview its details", page)
        self.assertIn("Open this tab to load", page)
        self.assertIn("lang=en", page)
        self.assertNotIn("プロジェクトから起動", page)
        self.assertNotIn("Issue / PRから起動", page)
        self.assertIn("🚀 Launch from this issue", script)
        self.assertIn("Loading from GitHub...", script)
        self.assertNotIn("GitHubから読み込み中...", script)
        # 言語切り替えは設定ページへ集約したので、起動画面には出さない。
        self.assertNotIn("language-switch", page)

    def test_language_switch_is_only_on_settings_page(self):
        with mock.patch.object(server, "session_list", return_value=([], "")):
            settings = server.render_settings(language="en")
            terminal_actions = server.build_sidebar(None, "en")

        self.assertIn('<option value="en" selected>', settings)
        self.assertNotIn("language-switch", terminal_actions)
        self.assertNotIn("{language_switch}", server.TERMINAL_PAGE)

    def test_bug_report_link_points_at_the_update_repo(self):
        link = server.bug_report_link_html("en")

        self.assertIn(f"https://github.com/{server.UPDATE_REPO}/issues/new?", link)
        self.assertIn("labels=bug", link)
        self.assertIn("What+happened", link)
        self.assertIn("🐛 Report a bug", link)
        self.assertIn(f"Agent+Deck%3A+v{server.VERSION}", link)
        self.assertIn('target="_blank"', link)
        self.assertIn('rel="noopener noreferrer"', link)

    def test_sidebar_footer_has_bug_report_button(self):
        with mock.patch.object(server, "session_list", return_value=([], "")):
            sidebar = server.build_sidebar(None, "ja")

        self.assertIn('id="bug-report"', sidebar)
        self.assertIn("🐛 バグを報告", sidebar)

    def test_sidebar_has_cross_session_conversation_search(self):
        with mock.patch.object(server, "session_list", return_value=([], "")):
            sidebar = server.build_sidebar(None, "ja")

        self.assertIn('id="global-search-input"', sidebar)
        self.assertIn("すべての会話を検索", sidebar)
        self.assertIn("/api/conversation-search?q=", server.SIDEBAR_JS)
        self.assertIn('hiddenInput("resume", item.id)', server.SIDEBAR_JS)
        self.assertIn('hiddenInput("search", query)', server.SIDEBAR_JS)
        self.assertIn(
            "if (!globalSearchInput.value.trim()) closeGlobalSearch()",
            server.SIDEBAR_JS,
        )
        self.assertIn("globalSearchController?.abort()", server.SIDEBAR_JS)

    def test_language_switch_preserves_other_query_parameters(self):
        switch = server.language_switch_html("en")

        self.assertIn("new URLSearchParams(location.search)", switch)
        self.assertIn("q.set('lang',this.value)", switch)
        self.assertNotIn("new URL(location.href)", switch)

    def test_locale_file_has_no_duplicate_keys(self):
        seen, duplicates = set(), []

        def collect(pairs):
            for key, _ in pairs:
                if key in seen:
                    duplicates.append(key)
                seen.add(key)
            return dict(pairs)

        with open(
            os.path.join(server.LOCALE_DIR, "en.json"), encoding="utf-8"
        ) as source:
            json.load(source, object_pairs_hook=collect)

        self.assertEqual([], duplicates)

    def test_delete_label_differs_between_diff_status_and_remove_button(self):
        terminal = server.localize_source(server.TERMINAL_PAGE, "en")
        with open(
            os.path.join(server.STATIC_DIR, "settings.js"), encoding="utf-8"
        ) as source:
            settings_js = server.localize_source(source.read(), "en")
        row = server.localize_source(server.SETTINGS_PROJECT_ROW, "en")

        self.assertIn('D: ["−", "Deleted", "st-D"]', terminal)
        self.assertIn('aria-label="Remove" title="Remove"', settings_js)
        self.assertIn('aria-label="Remove" title="Remove"', row)

    def test_english_settings_rows_keep_user_values_untranslated(self):
        config = {"pinned": [{"label": "表示名", "path": "~/削除"}]}

        row = server._settings_project_rows(config, "pinned", "pinned", "en")

        self.assertIn('placeholder="Display name"', row)
        self.assertIn('value="表示名"', row)
        self.assertIn('value="~/削除"', row)

    def test_english_terminal_keeps_internal_attachment_markers(self):
        page = server.localize_source(server.TERMINAL_PAGE, "en")

        self.assertIn("Loading conversation...", page)
        self.assertIn("✓ Copied: ", page)
        self.assertIn("Tap to copy", page)
        self.assertIn(r"添付画像[:：]", page)
        self.assertIn('"添付画像: " + data.path', page)

    def test_english_dynamic_messages_are_complete_sentences(self):
        sidebar = server.localize_source(server.SIDEBAR_JS, "en")
        terminal = server.localize_source(server.TERMINAL_PAGE, "en")

        self.assertIn('showNavLoading("Reloading...")', sidebar)
        self.assertIn(
            'updateButton.textContent = "Update to v" + data.latest;', sidebar
        )
        self.assertNotIn("再Loading", sidebar)
        self.assertIn(
            'add.title = add.ariaLabel = "New session in this project"', sidebar
        )
        self.assertNotIn("diff diff", terminal)
        self.assertIn('error.message + ")"', terminal)

    def test_english_sidebar_translates_status_without_changing_user_text(self):
        item = {
            "name": "agent-test",
            "tool": "codex",
            "cwd": "/tmp/project",
            "running": False,
            "background": "",
            "summary": "完了という名前の作業",
            "last_message": "",
            "note": "",
            "artifacts": [],
            "context": None,
            "position": "normal",
            "pinned": False,
        }
        with (
            mock.patch.object(server, "session_list", return_value=([item], "")),
            mock.patch.object(server, "sidebar_status", return_value=("完了", "done")),
        ):
            sidebar = server.build_sidebar(None, "en")

        self.assertIn("Done", sidebar)
        self.assertIn("完了という名前の作業", sidebar)
        self.assertNotIn("Language", sidebar)

    def test_sidebar_links_to_github_item_with_number_and_title(self):
        item = {
            "name": "agent-test",
            "tool": "codex",
            "cwd": "/tmp/project",
            "running": False,
            "background": "",
            "summary": "Issueから始めた作業",
            "last_message": "",
            "note": "",
            "artifacts": [],
            "context": None,
            "position": "normal",
            "pinned": False,
            "github_item": {
                "kind": "issue",
                "number": 42,
                "title": "一覧にも対象を表示する",
                "url": "https://github.com/example/repo/issues/42",
            },
        }
        with (
            mock.patch.object(server, "session_list", return_value=([item], "")),
            mock.patch.object(server, "sidebar_status", return_value=("完了", "done")),
        ):
            sidebar = server.build_sidebar(None)

        # タイトル全文をGitHubへのリンクとして、本体リンクより先に出す。
        self.assertLess(
            sidebar.index(
                'title="Issue #42 一覧にも対象を表示する">一覧にも対象を表示する'
            ),
            sidebar.index('<a class="has-issue" href="/terminal?session=agent-test">'),
        )
        self.assertIn('href="https://github.com/example/repo/issues/42"', sidebar)
        self.assertIn('class="github-item" target="_blank"', sidebar)

    def test_english_api_errors_are_localized_with_dynamic_details(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/session/diff?lang=en"
        handler.headers = {}
        handler.wfile = io.BytesIO()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()

        handler._json(
            {
                "error": "比較対象ブランチ feature/変更 がローカルに見つかりません",
                "summary": "完了という名前の作業",
            },
            400,
        )

        payload = json.loads(handler.wfile.getvalue())
        self.assertEqual(
            "Comparison branch feature/変更 was not found locally",
            payload["error"],
        )
        self.assertEqual("完了という名前の作業", payload["summary"])

    def test_error_translation_preserves_paths_and_external_output(self):
        errors = {
            "ディレクトリが存在しません: /Users/demo/完了": "Directory does not exist: /Users/demo/完了",
            "会話の作業ディレクトリを使用できません: "
            "ディレクトリが存在しません: /Users/demo/完了": (
                "The conversation's working directory cannot be used because "
                "the directory does not exist: /Users/demo/完了"
            ),
            "fatal: pathspec '削除' did not match any files": "fatal: pathspec '削除' did not match any files",
            "失敗: fatal: branch '変更' was not found": "Failed: fatal: branch '変更' was not found",
            "削除 の起動に失敗しました": "削除 failed to start",
        }

        for source, expected in errors.items():
            with self.subTest(source=source):
                self.assertEqual(expected, server.translate_error(source, "en"))

    def test_major_server_errors_have_english_translations(self):
        errors = {
            "PR番号またはGitHubのPR URLを入力してください": "Enter a PR number or GitHub PR URL",
            "作業ディレクトリはGitリポジトリではありません": "The working directory is not a Git repository",
            "差分が5MBを超えています。Gitで確認してください": "The diff exceeds 5 MB. Review it with Git instead.",
            "PNG・JPEG・GIF・WebP画像のみ添付できます": "Only PNG, JPEG, GIF, and WebP images can be attached",
            "更新先のバージョンが不正です": "Invalid target version",
        }

        for japanese, english in errors.items():
            with self.subTest(japanese=japanese):
                self.assertEqual(english, server.translate_error(japanese, "en"))

    def test_new_page_uses_external_frontend_assets(self):
        page = server.render()

        self.assertIn("/static/new.css?v=", page)
        self.assertIn("/static/new.js?v=", page)
        self.assertIn("/apple-touch-icon.png?v=", page)
        self.assertIn("/site.webmanifest?v=", page)
        self.assertIn('data-panel="reviews-panel"', page)
        self.assertIn('data-panel="github-panel"', page)
        self.assertIn('id="github-selector"', page)
        self.assertNotIn('name="github-kind"', page)
        self.assertNotIn("github-kinds", page)
        self.assertIn('<details id="prompt-details" open>', page)
        self.assertNotIn("{static_version}", page)

    def test_new_page_does_not_wait_for_conversation_or_session_scans(self):
        with (
            mock.patch.object(server, "CONFIG", {}),
            mock.patch.object(server, "recent_conversations") as conversations,
            mock.patch.object(server, "managed_sessions") as sessions,
            mock.patch.object(server, "resume_group_dir") as group_dir,
            mock.patch.object(server, "available_codex_models") as models,
        ):
            page = server.render()

        conversations.assert_not_called()
        sessions.assert_not_called()
        group_dir.assert_not_called()
        models.assert_not_called()
        self.assertIn('id="resume-groups"', page)
        self.assertIn("タブを開くと読み込みます", page)

    def test_recent_conversations_api_localizes_and_escapes_fragment(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/recent-conversations?lang=en"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler.wfile = io.BytesIO()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        conversation = {
            "cwd": "/Users/demo/project",
            "tool": "claude",
            "id": "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
            "summary": '<script>alert("x")</script>',
            "label": "09/08 12:34",
            "restorable": True,
        }
        with (
            mock.patch.object(
                server, "recent_conversations", return_value=[conversation] * 2
            ),
            mock.patch.object(
                server, "resume_group_dir", return_value=conversation["cwd"]
            ) as group_dir,
        ):
            handler.do_GET()

        handler.send_response.assert_called_with(200)
        group_dir.assert_called_once_with(conversation["cwd"])
        fragment = json.loads(handler.wfile.getvalue())["html"]
        self.assertIn("&lt;script&gt;", fragment)
        self.assertNotIn("<script>", fragment)
        self.assertNotIn("worktreeを作り直して再開します", fragment)
        self.assertIn('data-resume="1"', fragment)

    def test_recent_conversations_api_returns_retryable_error(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/recent-conversations?lang=en"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler._json = mock.Mock()
        with mock.patch.object(server, "recent_conversations", side_effect=OSError):
            handler.do_GET()
        handler._json.assert_called_once_with(
            {"error": "会話の取得に失敗しました"}, 500
        )

    def test_recent_conversations_api_searches_when_query_is_given(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/recent-conversations?lang=en&q=%20%E6%A4%9C%E7%B4%A2%20"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler._json = mock.Mock()
        with mock.patch.object(
            server, "render_resume_items", return_value=("<p>hit</p>", 3)
        ) as render_items:
            handler.do_GET()
        render_items.assert_called_once_with("en", "検索")
        handler._json.assert_called_once_with(
            {"html": "<p>hit</p>", "count": 3, "query": "検索"}
        )

    def test_recent_conversations_api_rejects_short_query(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/recent-conversations?q=a"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler._json = mock.Mock()
        with mock.patch.object(server, "render_resume_items") as render_items:
            handler.do_GET()
        render_items.assert_not_called()
        handler._json.assert_called_once_with(
            {"error": "検索文字列は2文字以上入力してください"}, 400
        )

    def test_recent_conversations_api_reports_missing_rg(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/recent-conversations?q=%E6%A4%9C%E7%B4%A2"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler._json = mock.Mock()
        with mock.patch.object(
            server, "search_conversations", side_effect=FileNotFoundError
        ):
            handler.do_GET()
        handler._json.assert_called_once_with(
            {"error": "rgコマンドが見つかりません"}, 503
        )

    def test_github_preview_cancels_stale_requests_and_clears_old_card(self):
        with open(os.path.join(server.STATIC_DIR, "new.js"), encoding="utf-8") as f:
            script = f.read()

        self.assertIn("githubPreviewController.abort()", script)
        self.assertIn("new AbortController()", script)
        self.assertIn("controller !== githubPreviewController", script)
        self.assertIn("clearGithubTargetPreview();", script)

    def test_session_list_embeds_launcher_on_desktop(self):
        self.assertIn('class="launcher-frame"', server.LIST_PAGE)
        self.assertIn("新規セッション", server.LIST_PAGE)
        self.assertIn('src="/new?embedded=1&amp;lang={language}"', server.LIST_PAGE)
        self.assertIn(
            'class="new-link new-link-desktop" href="/"', server.build_sidebar(None)
        )
        self.assertIn(
            'class="new-link new-link-mobile" href="/new"', server.build_sidebar(None)
        )

        embedded = server.render(embedded=True)
        self.assertIn('<base target="_top">', embedded)
        self.assertIn('<body class="embedded">', embedded)

    def test_sidebar_keeps_usage_footer_visible_while_sessions_scroll(self):
        self.assertIn(
            "#side-sessions { min-height: 0; flex: 1 1 auto; overflow-y: auto;",
            server.SIDEBAR_CSS,
        )
        self.assertIn("#sidebar-footer { flex: 0 0 auto;", server.SIDEBAR_CSS)
        self.assertIn(
            'aiUsage.textContent = "使用量を取得できませんでした"', server.SIDEBAR_JS
        )

    def test_usage_error_cache_retries_earlier_than_success(self):
        error = {"providers": [], "error": "一時エラー"}
        success = {"providers": [{"name": "Codex", "rows": []}]}
        result = SimpleNamespace(stdout=json.dumps(success))

        with (
            mock.patch.object(server, "USAGE_COMMAND", "usage --json"),
            mock.patch.object(server, "USAGE_CACHE", {"data": error, "at": 100.0}),
            mock.patch.object(server.time, "time", return_value=131.0),
            mock.patch.object(server.subprocess, "run", return_value=result) as run,
        ):
            self.assertEqual(success, server.usage_data())

        run.assert_called_once()

    def test_usage_labels_are_localized_without_changing_provider_name(self):
        data = {
            "providers": [
                {
                    "name": "社内Codex",
                    "rows": [
                        {
                            "label": "週間枠",
                            "percent": 76,
                            "reset_label": "リセット 9/7 14:49",
                        }
                    ],
                    "extra": None,
                }
            ],
        }

        localized = server.localize_usage_data(data, "en")

        self.assertEqual("社内Codex", localized["providers"][0]["name"])
        self.assertEqual("Weekly", localized["providers"][0]["rows"][0]["label"])
        self.assertEqual(
            "Resets 9/7 14:49",
            localized["providers"][0]["rows"][0]["reset_label"],
        )
        self.assertEqual("週間枠", data["providers"][0]["rows"][0]["label"])

    def test_all_pages_use_the_app_icon_assets(self):
        for page in (server.LIST_PAGE, server.TERMINAL_PAGE):
            self.assertIn("/favicon.svg?v={favicon_version}", page)
            self.assertIn("/favicon.ico?v={favicon_version}", page)
            self.assertIn("/apple-touch-icon.png?v={favicon_version}", page)
            self.assertIn("/site.webmanifest?v={favicon_version}", page)
            self.assertIn('name="theme-color" content="#171523"', page)

        self.assertIn('class="app-logo"', server.render())
        self.assertIn('class="app-logo"', server.sidebar_heading_html())

    def test_settings_page_uses_shared_sidebar_and_read_only_sensitive_fields(self):
        config = {
            "project_bases": ["~/projects"],
            "pinned": [{"label": "my-app", "path": "~/projects/my-app"}],
            "usage_command": "usage --json",
        }
        with (
            mock.patch.object(server, "load_config", return_value=config),
            mock.patch.object(server, "managed_sessions", return_value=[]),
        ):
            page = server.render_settings("en")

        self.assertIn("Settings - Agent Deck", page)
        self.assertIn("/static/settings.css?v=", page)
        self.assertIn('class="settings-link active"', page)
        self.assertIn(">⚙ Settings</a>", page)
        self.assertIn(
            'value="usage --json" placeholder="Not configured" readonly', page
        )
        self.assertNotIn('name="usage_command"', page)
        with open(
            os.path.join(os.path.dirname(__file__), "static", "settings.js"),
            encoding="utf-8",
        ) as source:
            self.assertIn('"X-Agent-Deck-Request": "settings"', source.read())

    def test_safe_settings_are_updated_and_unknown_keys_are_preserved(self):
        current = {
            "usage_command": "usage --json",
            "allowed_networks": ["127.0.0.1/32"],
            "custom": {"keep": True},
        }
        fields = {
            "restore_sessions": ["1"],
            "diff_open": ["auto"],
            "wait_classifier_model": ["sonnet"],
            "project_bases": ["~/projects\n~/work"],
            "pinned_label": ["app"],
            "pinned_path": ["~/projects/app"],
            "extra_label": ["tools"],
            "extra_path": ["~/tools"],
            "recent_dirs": ["~/projects"],
            # 実行コマンドやネットワークはフォームから変更させない。
            "usage_command": ["malicious"],
            "allowed_networks": ["0.0.0.0/0"],
        }

        result = server.settings_config_from_form(fields, current)

        self.assertTrue(result["restore_sessions"])
        self.assertEqual("auto", result["diff_open"])
        self.assertEqual("sonnet", result["wait_classifier_model"])
        self.assertEqual(["~/projects", "~/work"], result["project_bases"])
        self.assertEqual([{"label": "app", "path": "~/projects/app"}], result["pinned"])
        self.assertEqual("usage --json", result["usage_command"])
        self.assertEqual(["127.0.0.1/32"], result["allowed_networks"])
        self.assertEqual({"keep": True}, result["custom"])

    def test_project_path_outside_home_is_rejected(self):
        fields = {
            "diff_open": ["never"],
            "wait_classifier_model": ["haiku"],
            "project_bases": ["/tmp"],
        }

        with self.assertRaisesRegex(ValueError, "ホームディレクトリ配下"):
            server.settings_config_from_form(fields, {})

    def test_save_config_replaces_file_with_valid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            server.save_config({"restore_sessions": False}, path)

            with open(path, encoding="utf-8") as source:
                self.assertEqual({"restore_sessions": False}, json.load(source))

    def test_settings_api_requires_ui_request_header(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/settings"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {"Content-Length": "0"}
        handler.rfile = io.BytesIO()
        handler.wfile = io.BytesIO()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()

        handler.do_POST()

        handler.send_response.assert_called_with(403)
        self.assertEqual(
            "設定画面から操作してください",
            json.loads(handler.wfile.getvalue())["error"],
        )

    def test_static_file_supports_app_icon_formats(self):
        handler = object.__new__(server.Handler)
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.wfile = io.BytesIO()

        for filename, content_type in (
            ("favicon.svg", "image/svg+xml"),
            ("favicon.ico", "image/x-icon"),
            ("apple-touch-icon.png", "image/png"),
            ("site.webmanifest", "application/manifest+json; charset=utf-8"),
        ):
            handler.wfile.seek(0)
            handler.wfile.truncate()
            handler.send_header.reset_mock()
            handler._static_file(filename)
            handler.send_header.assert_any_call("Content-Type", content_type)
            self.assertGreater(len(handler.wfile.getvalue()), 0)

    def test_raster_app_icons_can_be_decoded(self):
        static_dir = os.path.join(os.path.dirname(__file__), "static")
        expected = {
            "favicon.ico": (48, 48),
            "apple-touch-icon.png": (180, 180),
            "icon-192.png": (192, 192),
            "icon-512.png": (512, 512),
        }

        for filename, size in expected.items():
            with Image.open(os.path.join(static_dir, filename)) as image:
                image.load()
                self.assertEqual(size, image.size)

    def test_new_page_offers_image_picker_for_touch_devices(self):
        page = server.render()

        self.assertIn('id="prompt-image-picker"', page)
        self.assertIn('id="prompt-attach"', page)

    def test_terminal_page_offers_file_picker_for_touch_devices(self):
        # スマホには D&D もペーストもないので 📎 から選べる必要がある
        self.assertIn('id="file-picker" multiple hidden', server.TERMINAL_PAGE)
        self.assertIn('id="attach"', server.TERMINAL_PAGE)
        self.assertIn("filePicker.click()", server.TERMINAL_PAGE)

    def test_terminal_page_offers_custom_question_input(self):
        self.assertIn("if (question.custom)", server.TERMINAL_PAGE)
        self.assertIn("question.custom_prompt", server.TERMINAL_PAGE)
        self.assertIn('custom.placeholder = "自由入力"', server.TERMINAL_PAGE)
        self.assertIn('submit.textContent = "入力して送信"', server.TERMINAL_PAGE)

    def test_resume_conversation_can_be_filtered_by_id(self):
        conversation = {
            "cwd": "/Users/demo/project",
            "tool": "codex",
            "id": "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
            "summary": "絞り込み対象の会話",
            "label": "08/19 12:34",
        }
        with (
            mock.patch.object(
                server, "recent_conversations", return_value=[conversation]
            ),
            mock.patch.object(
                server, "resume_group_dir", return_value=conversation["cwd"]
            ),
        ):
            page, count = server.render_resume_items()

        self.assertEqual(1, count)
        self.assertIn('id="resume-id-filter"', server.render())
        self.assertIn(f'data-resume-id="{conversation["id"]}"', page)
        self.assertIn(f"ID: {conversation['id']}", page)
        self.assertIn('class="resume-group"', page)
        self.assertNotIn('name="search"', page)

    def test_resume_conversation_can_be_searched_by_text(self):
        ended = {
            "cwd": "/Users/demo/project",
            "tool": "claude",
            "id": "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
            "dir": "project",
            "summary": "検索対象の会話",
            "label": "2026/09/09 12:34",
            "active_session": "",
            "restorable": False,
            "hits": [{"role": "user", "snippet": "…前の <b>本文</b> に検索語がある…"}],
        }
        active = {
            "cwd": "/Users/demo/other",
            "tool": "codex",
            "id": "119fd08a-e352-7a22-9aa5-0b5d0de94eba",
            "dir": "other",
            "summary": "実行中の会話",
            "label": "2026/09/10 08:00",
            "active_session": "agent-other-1",
            "restorable": False,
            "hits": [{"role": "assistant", "snippet": "検索語を含む返答"}],
        }
        with (
            mock.patch.object(
                server, "search_conversations", return_value=[ended, active]
            ) as search,
            mock.patch.object(server, "recent_conversations") as recent,
            mock.patch.object(server, "resume_group_dir", side_effect=lambda cwd: cwd),
        ):
            page, count = server.render_resume_items("en", "検索語")

        search.assert_called_once_with("検索語")
        recent.assert_not_called()
        self.assertEqual(2, count)
        # 終了済みの会話は検索語付きで resume し、開いた直後に一致箇所へ移動できる
        self.assertIn(f'name="resume" value="{ended["id"]}"', page)
        self.assertIn('name="search" value="検索語"', page)
        self.assertIn(
            "…前の &lt;b&gt;本文&lt;/b&gt; に<mark>検索語</mark>がある…", page
        )
        self.assertIn('title="You"', page)
        # 実行中の会話は二重起動せず、そのセッションを検索語付きで開く
        self.assertNotIn(f'name="resume" value="{active["id"]}"', page)
        self.assertIn(
            'href="/terminal?session=agent-other-1&amp;search=%E6%A4%9C%E7%B4%A2%E8%AA%9E"',
            page,
        )
        self.assertIn("Active", page)
        self.assertIn('title="codex"', page)
        # 検索中は全グループを開いた状態にする
        self.assertEqual(2, page.count('<details class="resume-group" open>'))

    def test_resume_search_reports_no_matches(self):
        with (
            mock.patch.object(server, "search_conversations", return_value=[]),
            mock.patch.object(server, "recent_conversations") as recent,
        ):
            page, count = server.render_resume_items("ja", "見つからない語")

        recent.assert_not_called()
        self.assertEqual(0, count)
        self.assertIn("一致する会話はありません", page)

    def test_resume_panel_searches_conversation_text_after_a_pause(self):
        with open(os.path.join(server.STATIC_DIR, "new.js"), encoding="utf-8") as f:
            script = f.read()

        self.assertIn(
            '"/api/recent-conversations?q=" + encodeURIComponent(query)', script
        )
        self.assertIn("setTimeout(function () { searchResume(query); }, 350)", script)
        self.assertIn("resumeSearchController.abort()", script)
        self.assertIn("restoreRecentResume()", script)
        self.assertIn("entry.textContent.toLowerCase().includes(query)", script)

    def test_removed_worktree_conversation_announces_its_recreation(self):
        conversation = {
            "cwd": "/Users/demo/worktrees/project-issue-42",
            "tool": "claude",
            "id": "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
            "summary": "worktreeを消した後の会話",
            "label": "09/07 12:34",
            "restorable": True,
        }
        with (
            mock.patch.object(
                server, "recent_conversations", return_value=[conversation]
            ),
            mock.patch.object(
                server, "resume_group_dir", return_value="/Users/demo/project"
            ),
        ):
            page, _ = server.render_resume_items()

        self.assertIn("worktreeを作り直して再開します", page)
        self.assertIn(f'value="{conversation["cwd"]}"', page)

    def test_worktree_conversations_are_grouped_by_common_git_directory(self):
        result = SimpleNamespace(
            returncode=0,
            stdout="/Users/demo/project/.git\n",
            stderr="",
        )
        with mock.patch.object(server.subprocess, "run", return_value=result):
            group = server.resume_group_dir("/Users/demo/project-wt-feature")

        self.assertEqual("/Users/demo/project", group)

    def test_dir_label_uses_repository_name_for_worktrees(self):
        result = SimpleNamespace(
            returncode=0,
            stdout="/Users/demo/project/.git\n",
            stderr="",
        )
        with (
            mock.patch.object(server, "REPO_LABEL_CACHE", {}),
            mock.patch.object(server.subprocess, "run", return_value=result),
        ):
            label = server.dir_label("/Users/demo/worktrees/project-pr-12")

        self.assertEqual("project", label)

    def test_dir_label_falls_back_to_directory_name_outside_git(self):
        result = SimpleNamespace(returncode=128, stdout="", stderr="not a repository")
        with (
            mock.patch.object(server, "REPO_LABEL_CACHE", {}),
            mock.patch.object(server.subprocess, "run", return_value=result),
        ):
            label = server.dir_label("/Users/demo/notes/")

        self.assertEqual("notes", label)

    def test_inbox_is_a_prompt_helper(self):
        with (
            mock.patch.object(server, "CW_ENABLED", True),
            mock.patch.object(server, "PINNED", [("demo", "/Users/demo/project")]),
        ):
            page = server.render()

        self.assertEqual(1, page.count('id="inbox-open"'))
        self.assertIn('class="prompt-actions"', page)
        self.assertIn("📥 受信箱から選ぶ", page)
        self.assertNotIn('id="inbox-project-select"', page)
        self.assertNotIn('data-panel="inbox-panel"', page)

    def test_launcher_highlights_project_chosen_from_sidebar_tree(self):
        with (
            mock.patch.object(server, "PINNED", [("demo", "/Users/demo/project")]),
            mock.patch.object(server, "list_other_projects", return_value=[]),
        ):
            page = server.render(focus_dir="/Users/demo/other")

        self.assertIn('class="launch project-focus"', page)
        self.assertIn('name="dir" value="/Users/demo/other"', page)
        self.assertIn("🚀 other</button>", page)
        self.assertIn('<option value="/Users/demo/other" selected>other</option>', page)

    def test_github_review_does_not_use_initial_prompt(self):
        script_path = os.path.join(os.path.dirname(__file__), "static", "new.js")
        with open(script_path, encoding="utf-8") as source:
            script = source.read()

        self.assertIn('if (!f.elements.namedItem("pull_request"))', script)

    def test_github_review_ignores_prompt_on_server(self):
        handler = object.__new__(server.Handler)
        result = SimpleNamespace(
            returncode=0, stdout="Started session agent-review\n", stderr=""
        )
        with (
            mock.patch.object(
                server, "validate_dir", return_value=("/tmp/project", "")
            ),
            mock.patch.object(server.subprocess, "run", return_value=result) as run,
            mock.patch.object(
                server, "wait_for_new_session_id", return_value="session-id"
            ),
            mock.patch.object(server, "set_session_metadata"),
            mock.patch.object(server, "invalidate_session_cache"),
            mock.patch.object(
                server,
                "pull_request_target",
                return_value={"cwd": "/tmp/project", "number": 42},
            ),
            mock.patch.object(
                server,
                "pull_request_worktree",
                return_value="/tmp/worktrees/project-pr-42",
            ) as worktree,
            mock.patch.object(handler, "_redirect"),
        ):
            handler._launch(
                "/tmp/project",
                prompt="通常起動用の指示",
                pull_request="https://github.com/example/repo/pull/42",
            )

        self.assertNotIn("通常起動用の指示", run.call_args.args[0])
        # PRレビューはPR headを取得したworktreeで起動する
        worktree.assert_called_once()
        self.assertIn("/tmp/worktrees/project-pr-42", run.call_args.args[0])

    def test_github_issue_launches_in_worktree_with_target_prompt(self):
        handler = object.__new__(server.Handler)
        result = SimpleNamespace(
            returncode=0, stdout="Started session agent-issue\n", stderr=""
        )
        target = {
            "cwd": "/tmp/project",
            "kind": "issue",
            "number": 42,
            "title": "一覧へ対象を表示する",
            "url": "https://github.com/example/repo/issues/42",
        }
        with (
            mock.patch.object(
                server, "validate_dir", return_value=("/tmp/project", "")
            ),
            mock.patch.object(server.subprocess, "run", return_value=result) as run,
            mock.patch.object(
                server, "wait_for_new_session_id", return_value="session-id"
            ),
            mock.patch.object(server, "set_session_metadata") as metadata,
            mock.patch.object(server, "upsert_registered_session") as register,
            mock.patch.object(server, "invalidate_session_cache"),
            mock.patch.object(
                server, "github_work_item_target", return_value=target
            ) as resolve,
            mock.patch.object(
                server,
                "github_work_item_worktree",
                return_value="/tmp/worktrees/project-issue-42",
            ) as worktree,
            mock.patch.object(handler, "_redirect"),
        ):
            handler._launch(
                "/tmp/project",
                prompt="追加条件も確認してください",
                github_kind="issue",
                github_target="42",
            )

        resolve.assert_called_once_with("/tmp/project", "issue", "42")
        worktree.assert_called_once_with(target)
        command = run.call_args.args[0]
        self.assertIn("/tmp/worktrees/project-issue-42", command)
        self.assertIn(target["url"], command[-1])
        self.assertIn("追加条件も確認してください", command[-1])
        expected_item = {
            "kind": "issue",
            "number": 42,
            "title": "一覧へ対象を表示する",
            "url": target["url"],
        }
        self.assertEqual(expected_item, metadata.call_args.kwargs["github_item"])
        self.assertEqual(expected_item, register.call_args.args[0]["github_item"])

    def test_resume_restores_github_item_from_worktree(self):
        handler = object.__new__(server.Handler)
        session_id = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        target = {
            "cwd": "/tmp/project",
            "kind": "issue",
            "number": 42,
            "title": "再開後も表示する",
            "url": "https://github.com/example/repo/issues/42",
        }
        record = {
            "repo": "/tmp/project",
            "kind": "issue",
            "number": 42,
            "repository": "example/repo",
        }
        result = SimpleNamespace(
            returncode=0, stdout="Started session agent-resumed\n", stderr=""
        )
        with (
            mock.patch.object(
                server, "validate_dir", return_value=("/tmp/worktree", "")
            ),
            mock.patch.object(
                server, "conversation_log_path", return_value="/tmp/conversation.jsonl"
            ),
            mock.patch.object(server, "load_session_registry", return_value=[]),
            mock.patch.object(server, "worktree_record", return_value=record),
            mock.patch.object(
                server, "github_work_item_target", return_value=target
            ) as resolve,
            mock.patch.object(
                server, "log_meta", return_value={"summary": "Issue #42"}
            ),
            mock.patch.object(server.subprocess, "run", return_value=result),
            mock.patch.object(server, "set_session_metadata") as metadata,
            mock.patch.object(server, "upsert_registered_session") as register,
            mock.patch.object(server, "invalidate_session_cache"),
            mock.patch.object(handler, "_redirect"),
        ):
            handler._launch("/tmp/worktree", tool="codex", resume=session_id)

        resolve.assert_called_once_with(
            "/tmp/project", "issue", "https://github.com/example/repo/issues/42"
        )
        expected = server.github_item_metadata(target)
        self.assertEqual(expected, metadata.call_args.kwargs["github_item"])
        self.assertEqual(expected, register.call_args.args[0]["github_item"])

    def test_resume_prefers_saved_github_item(self):
        item = {
            "session_id": "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
            "github_item": {
                "kind": "issue",
                "number": 42,
                "title": "保存済みタイトル",
                "url": "https://github.com/example/repo/issues/42",
            },
        }
        with (
            mock.patch.object(server, "load_session_registry", return_value=[item]),
            mock.patch.object(server, "worktree_record") as record,
        ):
            actual = server.resume_github_item("/tmp/worktree", item["session_id"])

        self.assertEqual(item["github_item"], actual)
        record.assert_not_called()

    def test_resume_continues_when_github_cli_is_unavailable(self):
        record = {
            "repo": "/tmp/project",
            "kind": "issue",
            "number": 42,
            "repository": "example/repo",
        }
        with (
            mock.patch.object(server, "load_session_registry", return_value=[]),
            mock.patch.object(server, "worktree_record", return_value=record),
            mock.patch.object(server, "github_work_item_target", side_effect=TypeError),
        ):
            self.assertEqual(
                {}, server.resume_github_item("/tmp/worktree", "session-id")
            )

    def test_claude_resume_finds_moved_log_and_uses_its_latest_cwd(self):
        handler = object.__new__(server.Handler)
        session_id = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        result = SimpleNamespace(
            returncode=0, stdout="Started session agent-resumed\n", stderr=""
        )

        def validate(path):
            return path, ""

        with (
            mock.patch.object(
                server, "validate_dir", side_effect=validate
            ) as validate_mock,
            mock.patch.object(server, "conversation_log_path", return_value=""),
            mock.patch.object(
                server, "find_log_by_id", return_value="/tmp/moved.jsonl"
            ),
            mock.patch.object(
                server, "claude_session_cwd", return_value="/tmp/project-worktree"
            ),
            mock.patch.object(
                server, "log_meta", return_value={"summary": "再開テスト"}
            ),
            mock.patch.object(server.subprocess, "run", return_value=result) as run,
            mock.patch.object(server, "set_session_metadata"),
            mock.patch.object(server, "upsert_registered_session"),
            mock.patch.object(server, "invalidate_session_cache"),
            mock.patch.object(handler, "_redirect"),
        ):
            handler._launch("/tmp/project", tool="claude", resume=session_id)

        self.assertEqual(
            [mock.call("/tmp/project"), mock.call("/tmp/project-worktree")],
            validate_mock.call_args_list,
        )
        self.assertIn("/tmp/project-worktree", run.call_args.args[0])
        self.assertIn(session_id, run.call_args.args[0])

    def test_resume_opens_running_session_instead_of_launching_twice(self):
        # 連打で同じ会話の resume が重なっても、既存セッションへ移動するだけにする
        handler = object.__new__(server.Handler)
        session_id = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        live = [
            {
                "name": "agent-other",
                "tool": "claude",
                "session_id": session_id,
                "cwd": "/tmp/worktree",
            },
            {
                "name": "agent-running",
                "tool": "codex",
                "session_id": session_id,
                "cwd": "/tmp/worktree",
            },
        ]
        with (
            mock.patch.object(
                server, "validate_dir", return_value=("/tmp/worktree", "")
            ),
            mock.patch.object(
                server, "conversation_log_path", return_value="/tmp/conversation.jsonl"
            ),
            mock.patch.object(server, "resume_github_item", return_value={}),
            mock.patch.object(server, "live_registered_sessions", return_value=live),
            mock.patch.object(server.subprocess, "run") as run,
            mock.patch.object(handler, "_redirect") as redirect,
        ):
            handler._launch("/tmp/worktree", tool="codex", resume=session_id)

        launched = [call for call in run.call_args_list if "resume" in call.args[0]]
        self.assertEqual([], launched)
        redirect.assert_called_once_with("/terminal?session=agent-running")

    def test_launch_form_ignores_repeated_submit(self):
        with open(
            os.path.join(os.path.dirname(__file__), "static", "new.js"),
            encoding="utf-8",
        ) as source:
            script = source.read()
        self.assertIn("if (f.dataset.submitting) {", script)
        self.assertIn("delete f.dataset.submitting;", script)

    def test_review_context_is_seeded_into_input_without_sending(self):
        # レビュー対象PRは入力欄への書き出しプリセットでAIへ伝える（自動送信はしない）
        self.assertIn("seedReviewContext()", server.TERMINAL_PAGE)
        self.assertIn("をレビューしています。", server.TERMINAL_PAGE)
        self.assertIn(
            "localStorage.getItem(reviewSeedKey) === linkedPullRequest",
            server.TERMINAL_PAGE,
        )

    def test_diff_selection_quote_does_not_name_the_pull_request(self):
        self.assertIn(
            'const parts = ["以下の選択行について確認してください。"]',
            server.TERMINAL_PAGE,
        )

    def test_diff_fetches_directory_comparison_without_pr_picker(self):
        self.assertIn('encodeURIComponent(session) + "/diff"', server.TERMINAL_PAGE)
        self.assertNotIn('id="review-picker"', server.TERMINAL_PAGE)
        self.assertIn("デフォルトブランチとの差分", server.TERMINAL_PAGE)
        self.assertIn('linkedPullRequest ? "PRベースブランチ"', server.TERMINAL_PAGE)

    def test_review_autoload_starts_after_draft_storage_is_initialized(self):
        page = server.TERMINAL_PAGE

        self.assertLess(
            page.index('const draftKey = "draft:" + session;'),
            page.index('if (reviewOpenMode !== "never") loadDirectoryDiff();'),
        )

    def test_template_path_cannot_escape_template_directory(self):
        with self.assertRaisesRegex(ValueError, "テンプレート名"):
            server.load_template("../server.py")

    def test_empty_session_list_stays_on_list_page(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.path = "/"
        handler.headers = {}
        with (
            mock.patch.object(server, "managed_sessions", return_value=[]),
            mock.patch.object(handler, "_page") as page,
            mock.patch.object(handler, "_redirect") as redirect,
        ):
            handler.do_GET()

        redirect.assert_not_called()
        self.assertIn("セッション一覧 - Agent Deck", page.call_args.args[0])

    def test_decisions_page_shows_only_decision_queue(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.path = "/decisions"
        handler.headers = {}
        with (
            mock.patch.object(server, "managed_sessions", return_value=[]),
            mock.patch.object(handler, "_page") as page,
        ):
            handler.do_GET()

        body = page.call_args.args[0]
        self.assertIn("判断待ち - Agent Deck", body)
        self.assertIn('<body class="decisions-view">', body)
        self.assertIn('id="decision-queue"', body)
        self.assertIn('class="decisions-back" href="/"', body)
        # 一覧ではPC・SPとも見出しだけ出し、行は /decisions で見る
        self.assertIn('headingLink.href = "/decisions"', server.SIDEBAR_JS)
        rule = "body:not(.decisions-view) #decision-queue .dq-row { display: none; }"
        self.assertIn(rule, server.SIDEBAR_CSS)
        # 画面幅の条件の内側に入れると、PCで行が出てセッション一覧が押し出される
        before = server.SIDEBAR_CSS[: server.SIDEBAR_CSS.index(rule)]
        self.assertEqual(before.count("{"), before.count("}"))

    def test_startup_question_is_not_hidden_by_empty_conversation(self):
        self.assertIn(
            "if (!messages.length && !activity && !question && !auth)",
            server.TERMINAL_PAGE,
        )

    def test_assistant_message_can_be_quoted_into_input(self):
        self.assertIn('id="selection-quote" hidden', server.TERMINAL_PAGE)
        self.assertIn(
            'chat.querySelectorAll(".message.assistant .bubble")',
            server.TERMINAL_PAGE,
        )
        self.assertIn("appendQuoteToInput(text)", server.TERMINAL_PAGE)
        self.assertIn(
            'document.addEventListener("selectionchange"', server.TERMINAL_PAGE
        )
        self.assertNotIn("selectedQuoteText || item.text", server.TERMINAL_PAGE)
        self.assertIn('line ? "> " + line : ">"', server.TERMINAL_PAGE)

    def test_terminal_can_search_conversation_text_and_move_between_matches(self):
        page = server.TERMINAL_PAGE

        self.assertIn('id="search-toggle"', page)
        self.assertIn('id="conversation-search-input"', page)
        self.assertIn("mark.search-hit", page)
        self.assertIn("updateConversationSearch(true)", page)
        self.assertIn("event.shiftKey ? -1 : 1", page)
        self.assertIn('event.key.toLowerCase() === "f"', page)
        self.assertIn("initialConversationSearch", page)

    def test_review_mode_initial_open_does_not_touch_search_state_before_declaration(
        self,
    ):
        # review=1 で開くと body に review-open が付いた状態で openReview() が
        # 初期化の途中で呼ばれる。let 宣言前の検索用変数に触れると例外で
        # 初期化が止まり、差分が「読み込み中」のまま固まる。
        page = server.TERMINAL_PAGE

        initial_open = page.index(
            'if (document.body.classList.contains("review-open")) openReview();'
        )
        search_state = page.index("let conversationSearchMatches = [];")
        self.assertLess(initial_open, search_state)
        self.assertIn(
            "if (!conversationSearch.hidden) closeConversationSearch();", page
        )
        open_review = page.index("function openReview() {")
        self.assertNotIn(
            "\n    closeConversationSearch();",
            page[open_review : page.index("function loadDirectoryDiff", open_review)],
        )

    def test_local_markdown_images_have_caption_and_paging(self):
        page = server.TERMINAL_PAGE

        self.assertIn('id="lightbox-prev"', page)
        self.assertIn('id="lightbox-next"', page)
        self.assertIn('id="lightbox-path"', page)
        self.assertIn('id="lightbox-description"', page)
        self.assertIn('id="lightbox-context"', page)
        self.assertIn(
            '"/api/local-image?path=" + encodeURIComponent(markdownImagePath)', page
        )
        self.assertIn("fullPath.textContent = path", page)
        self.assertIn("img.dataset.description = alt", page)
        self.assertIn("img.dataset.context = context", page)
        self.assertIn("normalized.length > 160", page)
        self.assertIn('contextLine.textContent = "文章: " + context', page)
        self.assertIn('description.textContent = "説明: " + alt', page)
        self.assertIn('event.key === "ArrowRight"', page)
        self.assertIn('root.querySelectorAll("img.thumb")', page)
        self.assertIn('!event.target.closest("img, figcaption, button")', page)

    def test_resolve_local_image_accepts_real_png(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as image:
            image.write(b"\x89PNG\r\n\x1a\nimage-data")
            image.flush()

            path, content_type = server.resolve_local_image(image.name)

        self.assertEqual(os.path.realpath(image.name), path)
        self.assertEqual("image/png", content_type)

    def test_resolve_local_image_rejects_non_image_content(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as image:
            image.write(b"not-an-image")
            image.flush()

            with self.assertRaisesRegex(ValueError, "画像データ"):
                server.resolve_local_image(image.name)

    def test_resolve_local_image_uses_signature_when_extension_differs(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as image:
            image.write(b"\xff\xd8\xffjpeg-data")
            image.flush()

            _, content_type = server.resolve_local_image(image.name)

        self.assertEqual("image/jpeg", content_type)

    def test_resolve_local_image_expands_only_own_home(self):
        with tempfile.TemporaryDirectory() as home:
            image = os.path.join(home, "shot.png")
            with open(image, "wb") as output:
                output.write(b"\x89PNG\r\n\x1a\nimage-data")
            with mock.patch.dict(os.environ, {"HOME": home}):
                path, _ = server.resolve_local_image("~/shot.png")
                with self.assertRaisesRegex(ValueError, "画像パス"):
                    server.resolve_local_image("~root/shot.png")

        self.assertEqual(os.path.realpath(image), path)

    def test_previewable_images_drops_missing_and_non_images(self):
        with tempfile.TemporaryDirectory() as root:
            image, fake = os.path.join(root, "a.png"), os.path.join(root, "b.png")
            with open(image, "wb") as output:
                output.write(b"\x89PNG\r\n\x1a\nimage-data")
            with open(fake, "wb") as output:
                output.write(b"not-an-image")
            with mock.patch.object(server, "UPLOAD_DIR", os.path.join(root, "up")):
                available = server.previewable_images(
                    [image, image, fake, root + "/none.png", "a.png", "/\0.png"]
                )

        self.assertEqual({"images": [image], "large": []}, available)

    def serve_local_image(self, path):
        handler = server.Handler.__new__(server.Handler)
        handler.headers, handler.wfile = {}, io.BytesIO()
        statuses = []
        handler.send_response = statuses.append
        handler.send_header = lambda *_: None
        handler.end_headers = lambda: None
        handler._local_image(path)
        return statuses[0], handler.wfile.getvalue()

    def test_temp_image_stays_visible_after_source_is_deleted(self):
        with tempfile.TemporaryDirectory() as root:
            image, uploads = os.path.join(root, "a.png"), os.path.join(root, "up")
            kept_dir = os.path.join(uploads, "inline-images")
            with mock.patch.object(server, "UPLOAD_DIR", uploads):
                # 大きさと更新日時が同じまま差し替えられても、最後に見た画像を残す
                for body in (b"old-image", b"new-image"):
                    data = b"\x89PNG\r\n\x1a\n" + body + b"IEND"
                    with open(image, "wb") as output:
                        output.write(data)
                    os.utime(image, (1, 1))
                    self.assertEqual((200, data), self.serve_local_image(image))
                os.unlink(image)
                self.assertEqual([image], server.previewable_images([image])["images"])
                self.assertEqual((200, data), self.serve_local_image(image))
                self.assertEqual(1, len(os.listdir(kept_dir)))

    def test_old_copy_is_dropped_when_source_becomes_too_large(self):
        with tempfile.TemporaryDirectory() as root:
            image = os.path.join(root, "a.png")
            with (
                mock.patch.object(server, "UPLOAD_DIR", os.path.join(root, "up")),
                mock.patch.object(server, "MAX_KEPT_IMAGE_BYTES", 20),
            ):
                for body in (b"small", b"larger-than-limit"):
                    with open(image, "wb") as output:
                        output.write(b"\x89PNG\r\n\x1a\n" + body + b"IEND")
                    server.previewable_images([image])
                    if body == b"small":
                        self.assertEqual(200, self.serve_local_image(image)[0])
                os.unlink(image)
                self.assertEqual(404, self.serve_local_image(image)[0])

    def test_checking_images_does_not_copy_them(self):
        with tempfile.TemporaryDirectory() as root:
            image, uploads = os.path.join(root, "a.png"), os.path.join(root, "up")
            with open(image, "wb") as output:
                output.write(b"\x89PNG\r\n\x1a\nimage-data-IEND")
            with mock.patch.object(server, "UPLOAD_DIR", uploads):
                self.assertEqual([image], server.previewable_images([image])["images"])

            self.assertFalse(os.path.exists(uploads))

    def test_only_temp_images_are_kept(self):
        with tempfile.TemporaryDirectory() as root:
            image, uploads = os.path.join(root, "a.png"), os.path.join(root, "up")
            with open(image, "wb") as output:
                output.write(b"\x89PNG\r\n\x1a\nimage-data-IEND")
            with (
                mock.patch.object(server, "UPLOAD_DIR", uploads),
                mock.patch.object(server, "TEMP_IMAGE_ROOTS", ("/nowhere",)),
            ):
                self.assertEqual(200, self.serve_local_image(image)[0])
                os.unlink(image)
                self.assertEqual(404, self.serve_local_image(image)[0])

            self.assertFalse(os.path.exists(uploads))

    def test_half_written_image_does_not_replace_the_copy(self):
        with tempfile.TemporaryDirectory() as root:
            image = os.path.join(root, "a.png")
            whole = b"\x89PNG\r\n\x1a\nimage-data-IEND"
            with mock.patch.object(server, "UPLOAD_DIR", os.path.join(root, "up")):
                for data in (whole, whole[:12]):
                    with open(image, "wb") as output:
                        output.write(data)
                    self.serve_local_image(image)
                os.unlink(image)
                self.assertEqual((200, whole), self.serve_local_image(image))

    def test_large_images_are_not_shown_automatically(self):
        with tempfile.TemporaryDirectory() as root:
            image = os.path.join(root, "a.png")
            with open(image, "wb") as output:
                output.write(b"\x89PNG\r\n\x1a\nimage-data")
            with mock.patch.object(server, "MAX_KEPT_IMAGE_BYTES", 10):
                self.assertEqual(
                    {"images": [], "large": [image]}, server.previewable_images([image])
                )

    def test_complete_image_accepts_every_supported_type(self):
        for kind in ("PNG", "JPEG", "GIF", "WEBP"):
            output = io.BytesIO()
            Image.new("RGB", (8, 8), "red").save(output, kind)
            data = output.getvalue()
            self.assertTrue(server.complete_image(data), kind)
            self.assertFalse(server.complete_image(data[: len(data) // 2]), kind)

    @unittest.skipUnless(shutil.which("node"), "node が必要")
    def test_image_paths_are_collected_from_prose(self):
        page = server.TERMINAL_PAGE
        start = page.index("  function collectImagePaths(text)")
        end = page.index("  // 文中のパスから作ったカードは", start)
        source = page[start:end].replace("{{", "{").replace("}}", "}")
        cases = {
            "`/demo/a.png`": ["/demo/a.png"],
            "スマホ幅：`/demo/a.png`": ["/demo/a.png"],
            "画像：/demo/a.JPG です": ["/demo/a.JPG"],
            "画像は/demo/図.webpを見て": ["/demo/図.webp"],
            "(~/demo/a.gif)、/demo/b.jpeg。": ["~/demo/a.gif", "/demo/b.jpeg"],
            "**/demo/a.png**": ["/demo/a.png"],
            "`/demo/画面 (1).png`": ["/demo/画面 (1).png"],
            "`open /demo/a.png`": ["/demo/a.png"],
            "`/demo/a.png /demo/b.png`": ["/demo/a.png", "/demo/b.png"],
            "https://example.com/demo/a.png": [],
            "https://example.com/b.png→/demo/a.png": ["/demo/a.png"],
            "https://example.com/dir名/demo/a.png": [],
            "https://example.com/あ/demo/a.png": [],
            "[図](https://example.com/demo/a.png)": [],
            "[図](https://example.com/b.png)と/demo/a.pngを比較": ["/demo/a.png"],
            "file:///demo/a.png //example.com/a.png": [],
            "file:/demo/a.png //example.com/あ/demo/a.png": [],
            "/demo//a.png": ["/demo//a.png"],
            "./demo/a.png ../a.png src/a.png $HOME/a.png": [],
            "/demo/a.png.bak /demo/a.pngx /demo/a.txt": [],
        }
        script = (
            source
            + "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            + "console.log(JSON.stringify(cases.map(collectImagePaths)));"
        )
        result = subprocess.run(
            ["node", "-e", script],
            input=json.dumps(list(cases)),
            capture_output=True,
            text=True,
            check=True,
        )

        self.assertEqual(
            cases, dict(zip(cases, json.loads(result.stdout), strict=True))
        )

    def test_inline_images_skip_tool_auth_and_code_blocks(self):
        page = server.TERMINAL_PAGE

        # 画像を拾うのは発言の本文だけ。認証案内などは images を渡さず描画する
        self.assertEqual(3, page.count("renderMessageBody("))
        self.assertIn("renderMarkdown(bubble, auth)", page)
        code_block = page[page.index("const appendCodeBlock = ") :]
        self.assertNotIn(
            "noteImages", code_block[: code_block.index("const tableCells")]
        )

    def test_uploaded_image_uses_signature_when_content_type_is_missing(self):
        image = b"\xff\xd8\xffjpeg-data"
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            path = server.save_uploaded_image(
                image, "application/octet-stream", "agent-test"
            )

            with open(path, "rb") as saved:
                self.assertEqual(image, saved.read())

        self.assertTrue(path.endswith(".jpg"))

    def test_uploaded_file_streams_large_body_to_disk(self):
        body = b"\x00\x00\x00\x18ftypmp42" + b"v" * (3 * server.UPLOAD_CHUNK_BYTES)
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            path = server.save_uploaded_file(
                io.BytesIO(body), "IMG 0001.MOV", "launch", len(body)
            )

            with open(path, "rb") as saved:
                self.assertEqual(body, saved.read())
            self.assertTrue(path.endswith("-IMG_0001.MOV"))
            self.assertEqual(0o600, os.stat(path).st_mode & 0o777)

    def test_uploaded_file_removes_partial_data_when_body_is_short(self):
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            with self.assertRaises(ValueError):
                server.save_uploaded_file(io.BytesIO(b"abc"), "clip.mp4", "launch", 10)

            self.assertEqual([], os.listdir(os.path.join(upload_dir, "launch")))

    def test_file_upload_accepts_body_over_form_limit(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        length = 200 * 1024 * 1024
        handler.headers = {"Content-Length": str(length), "X-Filename": "clip.mp4"}
        handler.rfile = io.BytesIO()
        handler.path = "/api/launch/file"

        with (
            mock.patch.object(
                server, "save_uploaded_file", return_value="/tmp/clip.mp4"
            ) as save,
            mock.patch.object(handler, "_json") as response,
        ):
            handler.do_POST()

        save.assert_called_once_with(handler.rfile, "clip.mp4", "launch", length)
        response.assert_called_once_with({"ok": True, "path": "/tmp/clip.mp4"})

    def test_file_upload_rejects_body_over_file_limit_without_reading(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {
            "Content-Length": str(server.MAX_FILE_UPLOAD_BYTES + 1),
            "X-Filename": "clip.mp4",
        }
        handler.rfile = mock.Mock()
        handler.path = "/api/sessions/agent-test/file"

        with (
            mock.patch.object(server, "valid_session", return_value=True),
            mock.patch.object(handler, "_json") as response,
        ):
            handler.do_POST()

        handler.rfile.read.assert_not_called()
        response.assert_called_once_with({"error": "ファイルは1GBまでです"}, 413)

    def test_uploaded_video_supports_range_requests(self):
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            upload_dir = os.path.realpath(upload_dir)
            server.UPLOAD_DIR = upload_dir
            os.makedirs(os.path.join(upload_dir, "agent-test"))
            with open(os.path.join(upload_dir, "agent-test", "clip.mov"), "wb") as out:
                out.write(b"0123456789")
            handler = object.__new__(server.Handler)
            handler.headers = {"Range": "bytes=2-5"}
            handler.wfile = io.BytesIO()
            handler.send_response = mock.Mock()
            handler.send_header = mock.Mock()
            handler.end_headers = mock.Mock()

            handler._upload_file("/uploads/agent-test/clip.mov")

        handler.send_response.assert_called_once_with(206)
        headers = dict(call.args for call in handler.send_header.call_args_list)
        self.assertEqual("video/quicktime", headers["Content-Type"])
        self.assertEqual("bytes 2-5/10", headers["Content-Range"])
        self.assertEqual("4", headers["Content-Length"])
        self.assertEqual(b"2345", handler.wfile.getvalue())

    def test_terminal_shows_uploaded_video_inline(self):
        page = server.TERMINAL_PAGE

        self.assertIn('card.className = "video-card"', page)
        self.assertIn("video.playsInline = true", page)
        self.assertIn("xhr.upload.onprogress", page)

    def test_terminal_drop_upload_keeps_visible_feedback(self):
        page = server.TERMINAL_PAGE

        self.assertIn("function draggedFiles(dataTransfer)", page)
        self.assertIn('type.toLowerCase() === "files"', page)
        self.assertIn('/\\.(?:png|jpe?g|gif|webp)$/i.test(file.name || "")', page)
        self.assertIn("input.scrollTop = input.scrollHeight", page)
        self.assertIn("statusMessageUntil = Number.POSITIVE_INFINITY", page)
        self.assertIn("statusMessageUntil = Date.now() + 5000", page)

    def test_terminal_shows_uploaded_images_before_send(self):
        page = server.TERMINAL_PAGE

        self.assertIn('id="attachment-preview"', page)
        self.assertIn("function renderInputAttachments()", page)
        self.assertIn('remove.className = "remove-attachment"', page)
        self.assertIn("autoGrow(); renderInputAttachments();", page)

    def test_quote_places_cursor_below_quoted_text(self):
        # removeAllRanges を引用より後に呼ぶと入力欄のカーソルが先頭へ戻る（Chrome）
        handler = server.TERMINAL_PAGE[
            server.TERMINAL_PAGE.index('selectionQuote.addEventListener("click"') :
        ]
        self.assertLess(
            handler.index("window.getSelection()?.removeAllRanges()"),
            handler.index("appendQuoteToInput(text)"),
        )
        # 引用が入力欄の表示域より長くてもカーソル位置まで送る
        self.assertIn("input.scrollTop = input.scrollHeight", server.TERMINAL_PAGE)

    def test_expanded_bubble_stays_open_when_new_messages_arrive(self):
        # 履歴APIは末尾300件しか返さないので、展開キーに位置(index)を使うと
        # 新着のたびにずれて「全文を表示」した吹き出しが畳み直されてしまう
        self.assertNotIn('"|" + index + "|"', server.TERMINAL_PAGE)
        self.assertIn(
            "item.text.slice(0, 80) + item.text.slice(-80)", server.TERMINAL_PAGE
        )
        # 最新の回答は全文のまま出る。新着で「最新」でなくなった瞬間に畳まれると
        # 読んでいる本文が閉じてしまうので、展開済みとして記録しておく
        self.assertIn("expandedBubbles.add(key)", server.TERMINAL_PAGE)

    def test_page_navigation_shows_loading_overlay(self):
        self.assertIn("#nav-loading", server.SIDEBAR_CSS)
        self.assertIn("function showNavLoading", server.SIDEBAR_JS)
        self.assertIn("function navigateTo", server.SIDEBAR_JS)
        # リンククリック（セッション切替・/newへの移動）で表示する
        self.assertIn("showNavLoading(navLoadingLabel(link.href))", server.SIDEBAR_JS)
        # bfcacheで戻ってきたときは消す
        self.assertIn('window.addEventListener("pageshow"', server.SIDEBAR_JS)
        # JSからの遷移（再起動・モデル変更・引き継ぎ等）もオーバーレイ付きで行う
        self.assertNotIn("location.href =", server.TERMINAL_PAGE)

    def test_new_messages_keep_scroll_position_while_reading_history(self):
        self.assertIn(
            "if (current < lastChatScrollTop - 2) followChat = false",
            server.TERMINAL_PAGE,
        )
        self.assertIn("const savedScrollTop = chat.scrollTop", server.TERMINAL_PAGE)
        self.assertIn(
            "chat.scrollTop = shouldFollow ? chat.scrollHeight : savedScrollTop",
            server.TERMINAL_PAGE,
        )


class SessionInputTest(unittest.TestCase):
    def test_extracts_only_uploaded_image_lines(self):
        prefix = server.UPLOAD_PATH_PREFIXES[0]
        image_path = f"{prefix}/uploads/agent-example/photo.jpg"
        value = "\n".join(
            [
                "確認してください",
                f"添付画像: {image_path}",
                "添付ファイル: /tmp/report.pdf",
                "添付画像: /tmp/unmanaged.jpg",
            ]
        )

        self.assertEqual([image_path], server.pasted_upload_image_paths(value))

    def test_waits_until_claude_converts_image_path(self):
        path = f"{server.UPLOAD_PATH_PREFIXES[0]}/uploads/agent-example/photo.jpg"
        screens = [f"入力中 {path}", "入力中 [Image #8]"]
        with (
            mock.patch.object(
                server, "capture_session", side_effect=screens
            ) as capture,
            mock.patch.object(server.time, "monotonic", side_effect=[0.0, 0.1, 0.2]),
            mock.patch.object(server.time, "sleep") as sleep,
        ):
            server.wait_for_claude_image_paste("agent-example", [path], "[Image #7]")

        self.assertEqual(2, capture.call_count)
        sleep.assert_called_once_with(0.1)

    def test_image_send_uses_conversion_wait_before_enter(self):
        path = f"{server.UPLOAD_PATH_PREFIXES[0]}/uploads/agent-example/photo.jpg"

        def tmux_result(*args, **_kwargs):
            if args[:2] == ("show-option", "-qv"):
                return SimpleNamespace(returncode=0, stdout="claude\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(server, "tmux_run", side_effect=tmux_result) as tmux,
            mock.patch.object(server, "capture_session", return_value="[Image #4]"),
            mock.patch.object(server, "wait_for_claude_image_paste") as wait,
            mock.patch.object(server.time, "sleep"),
        ):
            server.send_session_text("agent-example", f"添付画像: {path}\n")

        wait.assert_called_once_with("agent-example", [path], "[Image #4]")
        self.assertEqual(
            ("send-keys", "-t", "agent-example", "Enter"),
            tmux.call_args_list[-2].args,
        )
        self.assertEqual(("delete-buffer",), tmux.call_args_list[-1].args[:1])


class WorktreeCleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        server.SESSION_REGISTRY_FORGOTTEN.clear()
        self.repo = os.path.join(self.temp_dir.name, "repo")
        os.makedirs(self.repo)
        self.git("init", self.repo)
        readme = os.path.join(self.repo, "README.md")
        with open(readme, "w", encoding="utf-8") as output:
            output.write("test\n")
        self.git("-C", self.repo, "add", "README.md")
        self.git(
            "-C",
            self.repo,
            "-c",
            "user.name=Agent Deck",
            "-c",
            "user.email=agent-deck@example.com",
            "commit",
            "-m",
            "初期化",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def git(*args):
        return server.subprocess.run(
            [server.find_bin("git"), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def add_worktree(self, name="feature"):
        path = os.path.join(self.temp_dir.name, name)
        self.git("-C", self.repo, "worktree", "add", "-b", name, path)
        return path

    def test_main_worktree_is_not_cleanup_target(self):
        self.assertIsNone(server.linked_worktree_info(self.repo))
        self.assertFalse(server.remove_session_worktree(self.repo))
        self.assertTrue(os.path.isdir(self.repo))

    def test_clean_linked_worktree_is_removed(self):
        worktree = self.add_worktree()
        child = os.path.join(worktree, "src")
        os.makedirs(child)

        info = server.linked_worktree_info(child)
        removed = server.remove_session_worktree(child)

        self.assertEqual(os.path.realpath(worktree), info["path"])
        self.assertTrue(removed)
        self.assertFalse(os.path.exists(worktree))

    def test_worktree_in_use_by_another_session_is_kept(self):
        worktree = self.add_worktree()

        removed = server.remove_session_worktree(
            worktree, [os.path.join(worktree, "nested")]
        )

        self.assertFalse(removed)
        self.assertTrue(os.path.isdir(worktree))

    def test_dirty_worktree_is_kept(self):
        worktree = self.add_worktree()
        dirty_file = os.path.join(worktree, "untracked.txt")
        with open(dirty_file, "w", encoding="utf-8") as output:
            output.write("keep me\n")

        with self.assertRaisesRegex(RuntimeError, "modified or untracked"):
            server.remove_session_worktree(worktree)

        self.assertTrue(os.path.isfile(dirty_file))

    def test_dirty_worktree_is_removed_when_forced(self):
        worktree = self.add_worktree()
        with open(os.path.join(worktree, "untracked.txt"), "w", encoding="utf-8") as f:
            f.write("discard me\n")

        self.assertTrue(server.remove_session_worktree(worktree, force=True))
        self.assertFalse(os.path.exists(worktree))

    def test_worktree_changes_lists_porcelain_lines(self):
        worktree = self.add_worktree()
        self.assertEqual([], server.worktree_changes(worktree))
        with open(os.path.join(worktree, "new.txt"), "w", encoding="utf-8") as f:
            f.write("x\n")
        self.assertEqual(["?? new.txt"], server.worktree_changes(worktree))

    def _terminate(self, cwd, mode):
        panes = SimpleNamespace(returncode=0, stdout="", stderr="")
        killed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            mock.patch.object(server, "tmux_run", side_effect=[panes, killed]) as tmux,
            mock.patch.object(server, "invalidate_session_cache"),
            mock.patch.object(server, "forget_registered_session"),
        ):
            result = server.terminate_session("agent-test", cwd, mode)
        return result, tmux

    def test_dirty_worktree_blocks_auto_termination(self):
        worktree = self.add_worktree()
        with open(os.path.join(worktree, "wip.txt"), "w", encoding="utf-8") as f:
            f.write("wip\n")
        panes = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(server, "tmux_run", return_value=panes) as tmux:
            with self.assertRaises(server.DirtyWorktreeError) as caught:
                server.terminate_session("agent-test", worktree)

        self.assertEqual(["?? wip.txt"], caught.exception.changes)
        # 変更が残っているときはセッションも終了しない
        tmux.assert_called_once()
        self.assertTrue(os.path.isdir(worktree))

    def test_dirty_worktree_is_kept_when_requested(self):
        worktree = self.add_worktree()
        with open(os.path.join(worktree, "wip.txt"), "w", encoding="utf-8") as f:
            f.write("wip\n")

        removed, tmux = self._terminate(worktree, "keep")

        self.assertFalse(removed)
        self.assertEqual(
            ("kill-session", "-t", "agent-test"), tmux.call_args_list[1].args
        )
        self.assertTrue(os.path.isfile(os.path.join(worktree, "wip.txt")))

    def test_dirty_worktree_is_discarded_when_forced(self):
        worktree = self.add_worktree()
        with open(os.path.join(worktree, "wip.txt"), "w", encoding="utf-8") as f:
            f.write("wip\n")

        removed, _ = self._terminate(worktree, "force")

        self.assertTrue(removed)
        self.assertFalse(os.path.exists(worktree))

    def test_clean_worktree_is_removed_on_auto_termination(self):
        worktree = self.add_worktree()

        removed, _ = self._terminate(worktree, "auto")

        self.assertTrue(removed)
        self.assertFalse(os.path.exists(worktree))

    def test_session_is_terminated_before_cleanup_error_is_reported(self):
        panes = SimpleNamespace(
            returncode=0, stdout="agent-test\t/tmp/worktree\n", stderr=""
        )
        killed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            mock.patch.object(server, "tmux_run", side_effect=[panes, killed]) as tmux,
            mock.patch.object(server, "invalidate_session_cache") as invalidate,
            mock.patch.object(server, "forget_registered_session") as forget,
            mock.patch.object(
                server,
                "remove_session_worktree",
                side_effect=RuntimeError("変更があります"),
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "セッションは終了しましたが.*変更があります"
            ):
                server.terminate_session("agent-test", "/tmp/worktree")

        self.assertEqual(
            ("kill-session", "-t", "agent-test"), tmux.call_args_list[1].args
        )
        invalidate.assert_called_once_with()
        forget.assert_called_once_with("agent-test")

    def test_session_is_not_terminated_when_other_panes_cannot_be_checked(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="tmux failed")
        with mock.patch.object(server, "tmux_run", return_value=failed) as tmux:
            with self.assertRaisesRegex(RuntimeError, "tmux failed"):
                server.terminate_session("agent-test", "/tmp/worktree")

        tmux.assert_called_once()


class WorktreeRestoreTest(unittest.TestCase):
    """終了時に消したIssue / PR用worktreeを、会話再開のため作り直せることを確かめる。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        # macOS の /var は /private/var へのリンクなので、記録と同じ実体パスで比べる
        self.home = os.path.realpath(self.temp_dir.name)
        self.data_dir = os.path.join(self.home, "data")
        os.makedirs(self.data_dir)
        for name, value in (
            ("DATA_DIR", self.data_dir),
            ("WORKTREES_DIR", os.path.join(self.data_dir, "worktrees")),
            (
                "WORKTREE_REGISTRY_PATH",
                os.path.join(self.data_dir, "worktrees.json"),
            ),
            ("HOME", self.home),
        ):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.repo = os.path.join(self.home, "repo")
        os.makedirs(self.repo)
        self.git("init", self.repo)
        self.git("-C", self.repo, "branch", "-M", "main")
        self.commit("README.md", "test\n", "初期化")

    @staticmethod
    def git(*args):
        return server.subprocess.run(
            [
                server.find_bin("git"),
                "-c",
                "user.name=Agent Deck",
                "-c",
                "user.email=agent-deck@example.com",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    def commit(self, name, body, message, cwd=None):
        cwd = cwd or self.repo
        with open(os.path.join(cwd, name), "w", encoding="utf-8") as output:
            output.write(body)
        self.git("-C", cwd, "add", name)
        self.git("-C", cwd, "commit", "-m", message)

    def issue_target(self, number=42):
        return {
            "cwd": self.repo,
            "kind": "issue",
            "number": number,
            "repositoryName": "example/repo",
        }

    def test_issue_worktree_is_recreated_at_the_same_path_with_its_work(self):
        path = server.github_work_item_worktree(self.issue_target())
        self.commit("work.txt", "作業中\n", "作業を保存", cwd=path)
        self.assertTrue(server.remove_session_worktree(path))
        self.assertFalse(os.path.exists(path))

        restored = server.restore_worktree(path)

        # 会話ログは cwd から引かれるので、同じパスに戻ることが再開の条件
        self.assertEqual(os.path.realpath(path), os.path.realpath(restored))
        self.assertTrue(os.path.isfile(os.path.join(path, "work.txt")))
        branch = self.git("-C", path, "branch", "--show-current")
        self.assertEqual("agent-deck/issue-42", branch.stdout.strip())

    def test_restorable_worktree_only_matches_removed_recorded_worktrees(self):
        path = server.github_work_item_worktree(self.issue_target())

        # 生きているworktreeは作り直しの対象ではない
        self.assertIsNone(server.restorable_worktree(path))
        server.remove_session_worktree(path)
        self.assertEqual(self.repo, server.restorable_worktree(path)["repo"])
        # 記録のない場所は、消えていても勝手に作らない
        self.assertIsNone(
            server.restorable_worktree(os.path.join(self.home, "unknown"))
        )

    def test_conversation_inside_the_worktree_is_restored_with_it(self):
        path = server.github_work_item_worktree(self.issue_target())
        # 会話の途中で worktree 内へ移ると、cwd は配下のディレクトリになる
        nested = os.path.join(path, "packages", "front")
        os.makedirs(nested)
        self.commit("packages/front/app.txt", "画面\n", "画面を追加", cwd=path)
        server.remove_session_worktree(path)

        self.assertEqual(self.repo, server.restorable_worktree(nested)["repo"])
        restored = server.restore_worktree(nested)

        self.assertEqual(os.path.realpath(path), os.path.realpath(restored))
        self.assertTrue(os.path.isdir(nested))

    def test_removed_worktree_conversations_are_grouped_under_their_repository(self):
        path = server.github_work_item_worktree(self.issue_target())
        server.remove_session_worktree(path)

        self.assertEqual(self.repo, server.resume_group_dir(path))

    def test_restore_and_validate_dir_reports_the_original_error_without_record(self):
        missing = os.path.join(self.home, "missing")

        path, err = server.restore_and_validate_dir(missing)

        self.assertIsNone(path)
        self.assertEqual(f"ディレクトリが存在しません: {missing}", err)

    def test_restore_fails_when_the_source_repository_is_gone(self):
        path = server.github_work_item_worktree(self.issue_target())
        server.remove_session_worktree(path)
        shutil.rmtree(self.repo)

        with self.assertRaisesRegex(LookupError, "作成元リポジトリが見つかりません"):
            server.restore_worktree(path)

    def test_review_worktree_is_recorded_and_restored_as_a_pull_request(self):
        review_path = os.path.join(self.data_dir, "worktrees", "repo-pr-7")
        server.remember_worktree(review_path, self.repo, "review", 7, "example/repo")

        with mock.patch.object(
            server, "pull_request_worktree", return_value=review_path
        ) as worktree:
            server.restore_worktree(review_path)

        # レビュー用はブランチを持たないので、PR head を取り直す経路で作り直す
        worktree.assert_called_once()
        self.assertEqual(7, worktree.call_args.args[0]["number"])
        self.assertEqual(self.repo, worktree.call_args.args[0]["cwd"])

    def test_registry_keeps_the_most_recent_records_within_the_limit(self):
        with mock.patch.object(server, "WORKTREE_REGISTRY_LIMIT", 2):
            for number in (1, 2, 3):
                server.remember_worktree(
                    os.path.join(self.data_dir, "worktrees", f"repo-issue-{number}"),
                    self.repo,
                    "issue",
                    number,
                )

        kept = [
            item["number"]
            for item in server._read_worktree_registry_unlocked()  # noqa: SLF001
        ]
        self.assertEqual([3, 2], kept)


class ConversationSearchTest(unittest.TestCase):
    SESSION_ID = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"

    def test_extracts_only_user_and_assistant_messages(self):
        entries = [
            {"type": "user", "message": {"content": "横断検索を追加して"}},
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "横断検索を追加しました"}]
                },
            },
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": "echo 横断検索"},
                        }
                    ]
                },
            },
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl") as log:
            for entry in entries:
                log.write(json.dumps(entry, ensure_ascii=False) + "\n")
            log.flush()
            hits = server.conversation_search_hits(log.name, "claude", "横断検索")

        self.assertEqual(["user", "assistant"], [hit["role"] for hit in hits])
        self.assertTrue(all("横断検索" in hit["snippet"] for hit in hits))

    def test_loads_messages_around_an_old_match(self):
        entries = [
            {"type": "user", "message": {"content": "前の文脈"}},
            {"type": "assistant", "message": {"content": "前の回答"}},
            {"type": "user", "message": {"content": "古い一致文字列です"}},
            {"type": "assistant", "message": {"content": "一致後の回答"}},
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl") as log:
            for entry in entries:
                log.write(json.dumps(entry, ensure_ascii=False) + "\n")
            log.flush()
            messages = server.session_messages_around_matches(
                log.name, "claude", "一致文字列"
            )

        self.assertEqual(
            ["前の文脈", "前の回答", "古い一致文字列です", "一致後の回答"],
            [message["text"] for message in messages],
        )

    def test_returns_active_session_with_matching_snippet(self):
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "project")
            os.makedirs(project)
            log_dir = os.path.join(home, ".claude", "projects", "-project")
            os.makedirs(log_dir)
            log_path = os.path.join(log_dir, self.SESSION_ID + ".jsonl")
            with open(log_path, "w", encoding="utf-8") as log:
                log.write(
                    json.dumps(
                        {"type": "user", "message": {"content": "検索対象の発言"}},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            active = {
                "name": "agent-search",
                "tool": "claude",
                "session_id": self.SESSION_ID,
                "log_path": log_path,
                "history_paths": [],
                "cwd": project,
                "summary": "検索機能",
            }
            with (
                mock.patch.object(server, "HOME", home),
                mock.patch.object(server, "session_list", return_value=([active], "")),
                mock.patch.object(
                    server, "conversation_search_paths", return_value=[log_path]
                ),
                mock.patch.object(server, "restorable_worktree", return_value=None),
                mock.patch.object(server, "log_meta", return_value={}),
                mock.patch.object(server, "RECENT_DIRS", []),
            ):
                results = server.search_conversations("検索対象")

        self.assertEqual(1, len(results))
        self.assertEqual("agent-search", results[0]["active_session"])
        self.assertIn("検索対象", results[0]["hits"][0]["snippet"])


class ResumeWorktreeLaunchTest(unittest.TestCase):
    """削除済みworktreeの会話を、起動時に作り直してから再開することを確かめる。"""

    SESSION_ID = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"

    def test_launch_recreates_the_worktree_before_resuming(self):
        handler = object.__new__(server.Handler)
        worktree = os.path.realpath("/tmp/worktrees/project-issue-42")
        result = SimpleNamespace(
            returncode=0, stdout="Started session agent-resumed\n", stderr=""
        )
        validations = [
            (None, f"ディレクトリが存在しません: {worktree}"),
            (worktree, ""),
        ]

        with (
            mock.patch.object(
                server, "validate_dir", side_effect=validations
            ) as validate,
            mock.patch.object(server, "restore_worktree") as restore,
            mock.patch.object(
                server, "conversation_log_path", return_value="/tmp/log.jsonl"
            ),
            mock.patch.object(server, "claude_session_cwd", return_value=worktree),
            mock.patch.object(server, "log_meta", return_value={"summary": "再開"}),
            mock.patch.object(server.subprocess, "run", return_value=result) as run,
            mock.patch.object(server, "set_session_metadata"),
            mock.patch.object(server, "upsert_registered_session"),
            mock.patch.object(server, "invalidate_session_cache"),
            mock.patch.object(handler, "_redirect") as redirect,
        ):
            handler._launch(
                worktree,
                tool="claude",
                resume=self.SESSION_ID,
                search="探していた文字列",
            )

        restore.assert_called_once_with(os.path.realpath(worktree))
        self.assertEqual(2, validate.call_count)
        self.assertIn(worktree, run.call_args.args[0])
        self.assertIn(self.SESSION_ID, run.call_args.args[0])
        self.assertIn(
            "&search=" + urllib.parse.quote("探していた文字列"),
            redirect.call_args.args[0],
        )

    def test_new_session_does_not_recreate_worktrees(self):
        handler = object.__new__(server.Handler)
        with (
            mock.patch.object(
                server,
                "validate_dir",
                return_value=(None, "ディレクトリが存在しません: /tmp/gone"),
            ),
            mock.patch.object(server, "restore_worktree") as restore,
            mock.patch.object(handler, "_page", return_value=""),
            mock.patch.object(handler, "_language", return_value="ja"),
        ):
            handler._launch("/tmp/gone")

        # 再開でない起動は、消えたディレクトリを勝手に作り直さない
        restore.assert_not_called()


class SessionRestoreTest(unittest.TestCase):
    SESSION_ID = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir_patch = mock.patch.object(server, "DATA_DIR", self.temp_dir.name)
        self.registry_patch = mock.patch.object(
            server,
            "SESSION_REGISTRY_PATH",
            os.path.join(self.temp_dir.name, "sessions.json"),
        )
        self.data_dir_patch.start()
        self.registry_patch.start()

    def tearDown(self):
        server.SESSION_REGISTRY_FORGOTTEN.clear()
        self.registry_patch.stop()
        self.data_dir_patch.stop()
        self.temp_dir.cleanup()

    def session(self, **overrides):
        item = {
            "name": "agent-20260828-120000-123",
            "tool": "codex",
            "cwd": self.temp_dir.name,
            "session_id": self.SESSION_ID,
            "summary": "再起動後も続ける作業",
            "note": "確認待ち",
            "position": "top",
            "pull_request": "https://github.com/example/repo/pull/42",
            "github_item": {
                "kind": "issue",
                "number": 31,
                "title": "復元後も表示する",
                "url": "https://github.com/example/repo/issues/31",
            },
            "bypass": True,
            "restore_model": "gpt-5.6",
        }
        item.update(overrides)
        return item

    def test_registry_keeps_only_resumable_non_ephemeral_sessions(self):
        server.save_session_registry(
            [
                self.session(),
                self.session(name="agent-ephemeral", ephemeral=True),
                self.session(name="agent-shell", tool="shell", session_id=""),
            ]
        )

        items = server.load_session_registry()

        self.assertEqual(1, len(items))
        self.assertEqual(self.SESSION_ID, items[0]["session_id"])
        self.assertEqual("gpt-5.6", items[0]["model"])
        self.assertEqual("復元後も表示する", items[0]["github_item"]["title"])
        self.assertEqual(0o600, os.stat(server.SESSION_REGISTRY_PATH).st_mode & 0o777)

    def test_restores_missing_session_with_its_metadata_and_options(self):
        server.save_session_registry([self.session()])
        launched = SimpleNamespace(
            returncode=0,
            stdout="OK: restored (session agent-20260828-130000-456)\n",
            stderr="",
        )
        with (
            mock.patch.object(server, "live_registered_sessions", return_value=[]),
            mock.patch.object(
                server, "conversation_log_path", return_value="/tmp/log.jsonl"
            ),
            mock.patch.object(server.subprocess, "run", return_value=launched) as run,
            mock.patch.object(server, "set_session_metadata") as metadata,
            mock.patch.object(server, "invalidate_session_cache"),
        ):
            report = server.restore_registered_sessions()

        command = run.call_args.args[0]
        self.assertIn("resume", command)
        self.assertIn(self.SESSION_ID, command)
        self.assertIn("--model", command)
        self.assertIn("gpt-5.6", command)
        self.assertIn("workspace-write", command)
        self.assertEqual(["agent-20260828-130000-456"], report["restored"])
        self.assertEqual([], report["failed"])
        metadata.assert_called_once()
        self.assertEqual(
            "agent-20260828-130000-456",
            server.load_session_registry()[0]["name"],
        )

    def test_existing_tmux_session_is_not_started_twice(self):
        item = self.session()
        server.save_session_registry([item])
        current = {**item, "name": "agent-20260828-140000-789"}
        with (
            mock.patch.object(
                server, "live_registered_sessions", return_value=[current]
            ),
            mock.patch.object(server.subprocess, "run") as run,
            mock.patch.object(server, "invalidate_session_cache"),
        ):
            report = server.restore_registered_sessions()

        run.assert_not_called()
        self.assertEqual({"restored": [], "failed": []}, report)
        self.assertEqual(current["name"], server.load_session_registry()[0]["name"])

    def test_failed_restore_is_kept_for_the_next_startup(self):
        item = self.session()
        server.save_session_registry([item])
        failed = SimpleNamespace(returncode=1, stdout="", stderr="一時的な起動失敗")
        with (
            mock.patch.object(server, "live_registered_sessions", return_value=[]),
            mock.patch.object(
                server, "conversation_log_path", return_value="/tmp/log.jsonl"
            ),
            mock.patch.object(server.subprocess, "run", return_value=failed),
            mock.patch.object(server, "invalidate_session_cache"),
        ):
            report = server.restore_registered_sessions()

        self.assertEqual([], report["restored"])
        self.assertIn("一時的な起動失敗", report["failed"][0]["error"])
        self.assertEqual(item["name"], server.load_session_registry()[0]["name"])

    def test_stale_snapshot_cannot_restore_an_explicitly_ended_session(self):
        item = self.session()
        server.save_session_registry([item])

        server.forget_registered_session(item["name"])
        server.save_session_registry([item])

        self.assertEqual([], server.load_session_registry())

    def test_server_startup_registers_live_sessions_before_restore(self):
        restorable = self.session()
        ephemeral = self.session(name="agent-ephemeral", ephemeral=True)
        with (
            mock.patch.object(
                server,
                "load_managed_sessions",
                return_value=[restorable, ephemeral],
            ) as load,
            mock.patch.object(server, "upsert_registered_session") as upsert,
        ):
            registered = server.register_live_sessions_for_restore()

        load.assert_called_once_with(persist=False)
        upsert.assert_called_once_with(restorable)
        self.assertEqual(1, registered)


class CodexSessionTest(unittest.TestCase):
    def setUp(self):
        server.CODEX_HEAD_CACHE.clear()

    def test_incomplete_session_head_is_not_cached(self):
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".jsonl") as source:
            self.assertEqual("", server.codex_session_head(source.name)["id"])
            source.write(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
                            "cwd": "/tmp/project",
                            "source": "cli",
                            "thread_source": "user",
                        },
                    }
                )
                + "\n"
            )
            source.flush()
            self.assertEqual(
                "019fd08a-e352-7a22-9aa5-0b5d0de94eba",
                server.codex_session_head(source.name)["id"],
            )

    def test_pane_agent_skips_guardian_log(self):
        guardian = "019fd08a-e3ee-7462-ad86-e427701a464d"
        main = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        ps_result = SimpleNamespace(
            stdout="123 1 /Users/demo/.local/bin/codex prompt\n"
        )
        lsof_result = SimpleNamespace(
            stdout=(
                f"codex 123 1u REG /tmp/rollout-now-{guardian}.jsonl\n"
                f"codex 123 2u REG /tmp/rollout-now-{main}.jsonl\n"
            )
        )
        heads = {
            guardian: {"thread_source": "subagent", "subagent": True},
            main: {"thread_source": "user", "subagent": False},
        }
        with (
            mock.patch.object(
                server.subprocess, "run", side_effect=[ps_result, lsof_result]
            ),
            mock.patch.object(
                server, "find_log_by_id", side_effect=lambda _tool, sid: sid
            ),
            mock.patch.object(
                server, "codex_session_head", side_effect=lambda path: heads[path]
            ),
        ):
            agent = server.pane_agent({"tty_name": "ttys001"})
        self.assertEqual(main, agent["explicit_id"])

    def test_live_session_id_prefers_newest_user_thread(self):
        # codex 0.151以降はターンごとに別rolloutへ書くことがあるため、
        # 開いているユーザー起点スレッドのうち最終更新が最新のものを選ぶ。
        with tempfile.TemporaryDirectory() as base:
            older = os.path.join(base, "older.jsonl")
            newer = os.path.join(base, "newer.jsonl")
            guardian = os.path.join(base, "guardian.jsonl")
            pending = os.path.join(base, "pending.jsonl")
            for path in (older, newer, guardian, pending):
                open(path, "w").close()
            os.utime(older, (1000, 1000))
            os.utime(newer, (2000, 2000))
            os.utime(guardian, (3000, 3000))
            os.utime(pending, (4000, 4000))
            paths = {
                "older-id": older,
                "newer-id": newer,
                "guardian-id": guardian,
                "pending-id": pending,
            }
            heads = {
                older: {"id": "older-id", "thread_source": "user", "subagent": False},
                newer: {"id": "newer-id", "thread_source": "user", "subagent": False},
                # 新形式のguardianはthread_sourceがguardian_reviewでsubagent扱い
                guardian: {
                    "id": "guardian-id",
                    "thread_source": "guardian_review",
                    "subagent": True,
                },
                # session_metaがまだ書かれていないスレッドは候補にしない
                pending: {"id": "", "thread_source": "", "subagent": False},
            }
            with (
                mock.patch.object(
                    server,
                    "find_log_by_id",
                    side_effect=lambda _tool, sid: paths.get(sid, ""),
                ),
                mock.patch.object(
                    server, "codex_session_head", side_effect=lambda path: heads[path]
                ),
            ):
                chosen = server.codex_live_session_id(
                    ["guardian-id", "older-id", "newer-id", "pending-id", "missing-id"]
                )
        self.assertEqual("newer-id", chosen)

    def test_session_messages_merges_previous_thread_logs(self):
        def message(role, text):
            return (
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": role,
                            "content": [
                                {
                                    "type": "input_text"
                                    if role == "user"
                                    else "output_text",
                                    "text": text,
                                }
                            ],
                        },
                    }
                )
                + "\n"
            )

        with tempfile.TemporaryDirectory() as base:
            first = os.path.join(base, "first.jsonl")
            second = os.path.join(base, "second.jsonl")
            with open(first, "w") as out:
                out.write(message("user", "最初の質問"))
                out.write(message("assistant", "最初の回答"))
            with open(second, "w") as out:
                out.write(message("user", "続きの依頼"))
                out.write(message("assistant", "続きの回答"))

            merged = server.session_messages(second, "codex", history=[first])

        self.assertEqual(
            ["最初の質問", "最初の回答", "続きの依頼", "続きの回答"],
            [item["text"] for item in merged],
        )

    def test_codex_internal_context_is_not_shown_as_user_message(self):
        internal = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            '<codex_internal_context source="goal">\n'
                            "Continue working toward the active thread goal.\n"
                            "</codex_internal_context>"
                        ),
                    }
                ],
            },
        }
        user = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "監視を続けて"}],
            },
        }

        self.assertIsNone(server.user_message_entry(internal, "codex"))
        self.assertEqual(
            {"role": "user", "text": "監視を続けて"},
            server.user_message_entry(user, "codex"),
        )

    def test_codex_tool_result_image_is_saved_for_chat_rendering(self):
        image = b"\x89PNG\r\n\x1a\n" + b"test-image"
        item = {
            "type": "event_msg",
            "payload": {
                "type": "mcp_tool_call_end",
                "result": {
                    "Ok": {
                        "content": [
                            {
                                "type": "image",
                                "data": base64.b64encode(image).decode(),
                                "detail": "original",
                            }
                        ]
                    }
                },
            },
        }
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            first = server.assistant_parts(item, "codex")
            second = server.assistant_parts(item, "codex")
            files = os.listdir(os.path.join(upload_dir, "codex-images"))

        self.assertEqual(first, second)
        self.assertEqual(1, len(files))
        self.assertEqual("assistant", first[0]["role"])
        self.assertRegex(
            first[0]["text"],
            r"^添付画像: .*/codex-images/codex-[0-9a-f]{16}\.png$",
        )

    def test_codex_tool_result_rejects_invalid_image_data(self):
        item = {
            "type": "event_msg",
            "payload": {
                "type": "mcp_tool_call_end",
                "result": {
                    "Ok": {
                        "content": [
                            {
                                "type": "image",
                                "data": base64.b64encode(b"not-image").decode(),
                            },
                            {"type": "image", "data": "invalid-base64"},
                        ]
                    }
                },
            },
        }
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            self.assertEqual([], server.assistant_parts(item, "codex"))
        self.assertFalse(os.path.exists(os.path.join(upload_dir, "codex-images")))

    def test_codex_custom_tool_output_image_is_saved_for_chat_rendering(self):
        image = b"\x89PNG\r\n\x1a\n" + b"custom-tool-image"
        item = {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "output": [
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64,"
                        + base64.b64encode(image).decode(),
                    }
                ],
            },
        }
        with (
            tempfile.TemporaryDirectory() as upload_dir,
            mock.patch.object(server, "UPLOAD_DIR", upload_dir),
        ):
            parts = server.assistant_parts(item, "codex")
            files = os.listdir(os.path.join(upload_dir, "codex-images"))

        self.assertEqual(1, len(files))
        self.assertEqual("assistant", parts[0]["role"])
        self.assertRegex(
            parts[0]["text"],
            r"^添付画像: .*/codex-images/codex-[0-9a-f]{16}\.png$",
        )

    def test_codex_file_citation_is_saved_for_chat_rendering(self):
        with (
            tempfile.TemporaryDirectory() as source_dir,
            tempfile.TemporaryDirectory() as upload_dir,
        ):
            source = os.path.join(source_dir, "確認用 PDF.pdf")
            with open(source, "wb") as output:
                output.write(b"%PDF-1.4\ntest")
            item = {
                "type": "response_item",
                "payload": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "確認用PDF："
                                f':codex-file-citation{{path="{source}" purpose="output"}}'
                            ),
                        }
                    ],
                },
            }
            with mock.patch.object(server, "UPLOAD_DIR", upload_dir):
                parts = server.assistant_parts(item, "codex")

            self.assertRegex(
                parts[0]["text"],
                r"^確認用PDF：\n\n添付ファイル: .*/codex-files/codex-[0-9a-f]{16}-確認用_PDF\.pdf$",
            )
            saved = parts[0]["text"].split("添付ファイル: ", 1)[1]
            with open(saved, "rb") as copied:
                self.assertEqual(b"%PDF-1.4\ntest", copied.read())

    def test_missing_codex_file_citation_remains_visible(self):
        citation = ':codex-file-citation{path="/missing/sample.pdf" purpose="output"}'
        self.assertEqual(citation, server.materialize_codex_file_citations(citation))


class CodeCopyTest(unittest.TestCase):
    def test_terminal_has_no_command_run_button(self):
        for text in ("▶", "runCommand", "Webシェル", '"/shell"'):
            self.assertNotIn(text, server.TERMINAL_PAGE)
        self.assertFalse(hasattr(server, "launch_shell_command"))

    def test_every_code_block_gets_copy_button(self):
        page = server.TERMINAL_PAGE
        # 閉じフェンスがないまま終わるコードも同じ経路で描画する。
        self.assertIn("if (inCode) appendCodeBlock();", page)
        self.assertIn("codeTarget.append(decorateCode(pre, codeLines))", page)

    def test_inline_code_copies_without_refilling_input(self):
        page = server.TERMINAL_PAGE
        self.assertIn("makeCodeCopyable(code, value)", page)
        self.assertIn('closest("a, button, img, code.copyable")', page)

    def test_unknown_tool_has_no_model_choices(self):
        self.assertEqual([], server.models_for_tool("shell"))


class SessionArtifactTest(unittest.TestCase):
    def test_codex_exec_handles_multiline_template_and_argument_comments(self):
        source = """await tools.exec_command({
          // cmd: "gh pr create --body-file /tmp/unexecuted",
          /* cmd: "gh issue create --body-file /tmp/unexecuted" */
          cmd: `cd /tmp/repo
gh pr create --body-file /tmp/body`,
        });"""
        commands = list(server._codex_exec_commands(source))
        self.assertEqual(["cd /tmp/repo\ngh pr create --body-file /tmp/body"], commands)
        self.assertEqual(["pr"], server.GH_CREATE_RE.findall(commands[0]))
        continued = (
            "await tools.exec_command({cmd:`gh pr create "
            + "\\"
            + "\n  --body-file /tmp/body`});"
        )
        self.assertEqual(
            ["gh pr create   --body-file /tmp/body"],
            list(server._codex_exec_commands(continued)),
        )
        self.assertEqual(
            ["gh pr create --title '日本語'"],
            list(
                server._codex_exec_commands(
                    "tools.exec_command({cmd:`gh pr create --title '日本語'`})"
                )
            ),
        )

    def test_codex_exec_ignores_examples_in_strings_and_comments(self):
        source = """
          const example = 'tools.exec_command({cmd:"gh pr create"})';
          // tools.exec_command({cmd:"gh pr create"});
          /* tools.exec_command({cmd:"gh pr create"}); */
          await tools.exec_command({cmd:"gh pr list"});
        """
        self.assertEqual(["gh pr list"], list(server._codex_exec_commands(source)))

    def test_codex_exec_handles_argument_order_and_json_output(self):
        url = "https://github.com/example/repo/pull/42"
        for source in (
            'text(await tools.exec_command({workdir:"/tmp/repo", cmd:"gh pr create --body-file /tmp/body"}));',
            "text(await tools.exec_command({env:{note:'{example}'}, workdir:'/tmp/repo', cmd:'gh pr create --body-file /tmp/body'}));",
        ):
            with self.subTest(source=source):
                state = {"kinds": [], "items": {}}
                server._artifact_scan_codex(
                    state,
                    json.dumps(
                        {
                            "payload": {
                                "type": "custom_tool_call",
                                "name": "exec",
                                "input": source,
                            }
                        }
                    ).encode(),
                )
                output = "Script completed\nOutput:\n" + json.dumps(
                    {"output": url + "\n", "exit_code": 0}
                )
                server._artifact_scan_codex(
                    state,
                    json.dumps(
                        {
                            "payload": {
                                "type": "custom_tool_call_output",
                                "output": [{"type": "text", "text": output}],
                            }
                        }
                    ).encode(),
                )
                self.assertEqual("pr", state["items"][url]["kind"])
                self.assertEqual([], state["kinds"])

    def test_codex_exec_creates_pr_from_custom_tool_result(self):
        state = {"kinds": [], "items": {}}
        source = 'const result = await tools.exec_command({cmd:"gh pr create --body-file /tmp/pr-body.txt"}); text(result.output);'
        server._artifact_scan_codex(
            state,
            json.dumps(
                {
                    "payload": {
                        "type": "custom_tool_call",
                        "name": "exec",
                        "input": source,
                    }
                }
            ).encode(),
        )
        url = "https://github.com/example/repo/pull/42"
        server._artifact_scan_codex(
            state,
            json.dumps(
                {
                    "payload": {
                        "type": "custom_tool_call_output",
                        "output": [
                            {
                                "type": "text",
                                "text": "Script completed\nOutput:\n" + url + "\n",
                            }
                        ],
                    }
                }
            ).encode(),
        )
        self.assertEqual("pr", state["items"][url]["kind"])
        self.assertEqual([], state["kinds"])

    def test_create_command_with_environment_variable_is_detected(self):
        command = "cd /tmp/repo && SKIP_REVIEW_GATE=1 gh pr create --base develop"

        self.assertEqual(["pr"], server.GH_CREATE_RE.findall(command))

    def test_create_command_mentioned_in_argument_is_not_detected(self):
        command = "rg 'SKIP_REVIEW_GATE=1 gh pr create' README.md"

        self.assertEqual([], server.GH_CREATE_RE.findall(command))


class GitHubReviewSyncTest(unittest.TestCase):
    PR_URL = "https://github.com/example/repo/pull/42"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = self.temp.name
        self.git("init", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        for path in ("a.txt", "b.txt", "gone.txt"):
            self.write(path, "before\n")
        self.git("add", ".")
        self.git("commit", "-m", "比較元を作成")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "feature/review")
        self.write("a.txt", "after\n")
        self.write("b.txt", "after\n")
        self.git("mv", "gone.txt", "renamed.txt")
        self.git("add", ".")
        self.git("commit", "-m", "変更を作成")
        self.head = self.git("rev-parse", "HEAD")
        self.pr = {
            "id": "PR_42",
            "url": self.PR_URL,
            "number": 42,
            "title": "PRタイトル",
            "state": "OPEN",
            "baseRefName": "main",
            "baseRefOid": self.base,
            "headRefOid": self.head,
            "files": [
                {"path": path, "viewerViewedState": "UNVIEWED"}
                for path in ("a.txt", "b.txt", "renamed.txt")
            ],
        }
        self.item = {"cwd": self.cwd, "pull_request": self.PR_URL}

    def git(self, *args):
        result = server.subprocess.run(
            ["git", *args], cwd=self.cwd, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    def write(self, path, content):
        with open(os.path.join(self.cwd, path), "w") as fh:
            fh.write(content)

    def test_matching_files_and_rename_can_sync_but_dirty_file_cannot(self):
        self.write("a.txt", "local change\n")
        diff = server.directory_diff(self.cwd, "main")
        server.pr_viewed_files(self.cwd, diff, self.pr)
        files = {file["path"]: file for file in diff["files"]}
        self.assertFalse(files["a.txt"]["viewedSyncEnabled"])
        self.assertIn("ローカルの変更", files["a.txt"]["viewedReason"])
        self.assertTrue(files["b.txt"]["viewedSyncEnabled"])
        self.assertTrue(files["renamed.txt"]["viewedSyncEnabled"])

    def test_different_head_or_comparison_base_disables_sync(self):
        for field in ("headRefOid", "baseRefOid"):
            with self.subTest(field=field):
                pr = dict(
                    self.pr,
                    **{field: self.base if field == "headRefOid" else self.head},
                )
                diff = server.directory_diff(self.cwd, "main")
                server.pr_viewed_files(self.cwd, diff, pr)
                self.assertTrue(
                    all(not file["viewedSyncEnabled"] for file in diff["files"])
                )

    def test_mark_and_unmark_use_authenticated_mutation(self):
        with (
            mock.patch.object(server, "github_pr_connection", return_value=self.pr),
            mock.patch.object(
                server,
                "github_graphql",
                side_effect=lambda query, variables, cwd: {
                    "unmarkFileAsViewed"
                    if "unmarkFileAsViewed(" in query
                    else "markFileAsViewed": {
                        "pullRequest": {"id": "PR_42", "headRefOid": self.head}
                    }
                },
            ) as graphql,
        ):
            for viewed, mutation in (
                (True, "markFileAsViewed"),
                (False, "unmarkFileAsViewed"),
            ):
                result = server.set_pr_file_viewed(
                    self.item, "a.txt", viewed, self.head, self.base, self.PR_URL
                )
                self.assertIn(mutation + "(input:", graphql.call_args.args[0])
                self.assertEqual(
                    {"input": {"pullRequestId": "PR_42", "path": "a.txt"}},
                    graphql.call_args.args[1],
                )
                self.assertEqual(
                    "VIEWED" if viewed else "UNVIEWED", result["viewerViewedState"]
                )

    def test_push_during_viewed_mutation_unmarks_the_new_revision(self):
        with (
            mock.patch.object(server, "github_pr_connection", return_value=self.pr),
            mock.patch.object(
                server,
                "github_graphql",
                side_effect=[
                    {
                        "markFileAsViewed": {
                            "pullRequest": {"id": "PR_42", "headRefOid": "new-head"}
                        }
                    },
                    {"unmarkFileAsViewed": {"pullRequest": {"id": "PR_42"}}},
                ],
            ) as graphql,
        ):
            with self.assertRaisesRegex(ValueError, "操作中にPRが更新"):
                server.set_pr_file_viewed(
                    self.item, "a.txt", True, self.head, self.base, self.PR_URL
                )
            self.assertEqual(2, graphql.call_count)
            self.assertIn("unmarkFileAsViewed(input:", graphql.call_args.args[0])

    def test_stale_review_dirty_file_and_unknown_path_never_mutate(self):
        with (
            mock.patch.object(server, "github_pr_connection", return_value=self.pr),
            mock.patch.object(server, "github_graphql") as graphql,
        ):
            for path, head, base, url in (
                ("a.txt", self.base, self.base, self.PR_URL),
                ("a.txt", self.head, self.head, self.PR_URL),
                ("a.txt", self.head, self.base, self.PR_URL.replace("42", "43")),
                ("../outside.txt", self.head, self.base, self.PR_URL),
            ):
                with (
                    self.subTest(path=path, head=head, base=base, url=url),
                    self.assertRaises(ValueError),
                ):
                    server.set_pr_file_viewed(self.item, path, True, head, base, url)
            self.write("a.txt", "ローカル変更\n")
            with self.assertRaisesRegex(ValueError, "ローカルの変更"):
                server.set_pr_file_viewed(
                    self.item, "a.txt", True, self.head, self.base, self.PR_URL
                )
            graphql.assert_not_called()

    def test_connection_paginates_and_keeps_viewed_and_outdated_states(self):
        pages = []
        for index, state in enumerate(("VIEWED", "UNVIEWED", "DISMISSED")):
            pages.append(
                {
                    "repository": {
                        "pullRequest": dict(
                            self.pr,
                            files={
                                "nodes": [
                                    {"path": str(index), "viewerViewedState": state}
                                ],
                                "pageInfo": {
                                    "hasNextPage": index < 2,
                                    "endCursor": str(index),
                                },
                            },
                        )
                    }
                }
            )
        with mock.patch.object(server, "github_graphql", side_effect=pages) as graphql:
            pr = server.github_pr_connection(self.PR_URL, self.cwd, "files")
            self.assertEqual(3, len(pr["files"]))
            self.assertEqual("VIEWED", pr["files"][0]["viewerViewedState"])
            self.assertEqual("1", graphql.call_args.args[1]["after"])

    def test_header_excludes_standalone_issue_and_includes_linked_issues(self):
        issue = {
            "number": 9,
            "url": "https://github.com/other/project/issues/9",
            "title": "関連Issue",
            "state": "OPEN",
            "repository": {"nameWithOwner": "other/project"},
        }
        item = dict(
            self.item,
            artifacts=[
                {"kind": "pr", "repo": "repo", "number": 42, "url": self.PR_URL},
                {
                    "kind": "issue",
                    "repo": "repo",
                    "number": 99,
                    "url": "https://github.com/example/repo/issues/99",
                },
            ],
        )
        with (
            mock.patch.object(server, "PR_LINK_CACHE", {}),
            mock.patch.object(
                server,
                "github_pr_connection",
                return_value=dict(self.pr, closingIssuesReferences=[issue]),
            ) as fetch,
        ):
            links = server.session_pr_links(item)
            self.assertEqual(["pr", "issue"], [link["kind"] for link in links])
            self.assertEqual([42, 9], [link["number"] for link in links])
            html = server.artifact_links(links)
            self.assertIn("PR repo#42", html)
            self.assertIn("Issue other/project#9", html)
            self.assertNotIn("#99", html)
            self.assertEqual(links, server.session_pr_links(item))
            fetch.assert_called_once()
            self.assertEqual("closingIssuesReferences", fetch.call_args.args[2])

    def test_github_failure_still_returns_local_diff(self):
        with mock.patch.object(
            server, "github_pr_connection", side_effect=RuntimeError("接続失敗")
        ):
            diff = server.session_directory_diff(self.item)
        self.assertEqual(3, len(diff["files"]))
        self.assertIn("接続失敗", diff["viewedError"])
        self.assertNotIn("pullRequest", diff)


class DirectoryDiffTest(unittest.TestCase):
    def test_normalizes_number_and_github_url(self):
        self.assertEqual("123", server.normalize_pr_selector("123"))
        self.assertEqual(
            "https://github.com/example/repo/pull/456",
            server.normalize_pr_selector("https://github.com/example/repo/pull/456"),
        )

    def test_rejects_non_github_selector(self):
        with self.assertRaisesRegex(ValueError, "PR番号"):
            server.normalize_pr_selector("https://example.com/repo/pull/1")

    def test_fetches_diff_from_default_branch_to_worktree(self):
        results = [
            SimpleNamespace(returncode=0, stdout="feature/review\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="base123\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="10\t2\tserver.py\0", stderr=""),
            SimpleNamespace(returncode=0, stdout="M\0server.py\0", stderr=""),
            SimpleNamespace(
                returncode=0, stdout="diff --git a/server.py b/server.py\n", stderr=""
            ),
        ]
        with (
            tempfile.TemporaryDirectory() as cwd,
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(
                server, "git_default_branch", return_value=("main", "origin/main")
            ),
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
        ):
            result = server.directory_diff(cwd)

        self.assertEqual("main", result["baseRefName"])
        self.assertEqual("feature/review", result["headRefName"])
        self.assertEqual(
            [{"path": "server.py", "additions": 10, "deletions": 2, "status": "M"}],
            result["files"],
        )
        self.assertIn("diff --git", result["patch"])
        self.assertEqual(
            ["/usr/bin/git", "branch", "--show-current"],
            run.call_args_list[0].args[0],
        )
        self.assertEqual(
            [
                "/usr/bin/git",
                "diff",
                "--name-status",
                "-z",
                "--no-ext-diff",
                "--find-renames",
                "base123",
                "--",
            ],
            run.call_args_list[3].args[0],
        )
        self.assertEqual(
            [
                "/usr/bin/git",
                "diff",
                "--patch",
                "--no-ext-diff",
                "--find-renames",
                "base123",
                "--",
            ],
            run.call_args_list[4].args[0],
        )

    def test_fetches_diff_from_requested_base_branch(self):
        results = [
            SimpleNamespace(returncode=0, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="base123\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
        ]
        with (
            tempfile.TemporaryDirectory() as cwd,
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(
                server,
                "git_branch_ref",
                return_value="origin/feature/stack-base",
            ) as branch_ref,
            mock.patch.object(server, "git_default_branch") as default_branch,
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
        ):
            result = server.directory_diff(cwd, "feature/stack-base")

        branch_ref.assert_called_once_with(cwd, "feature/stack-base")
        default_branch.assert_not_called()
        self.assertEqual("feature/stack-base", result["baseRefName"])
        self.assertEqual(
            ["/usr/bin/git", "merge-base", "origin/feature/stack-base", "HEAD"],
            run.call_args_list[1].args[0],
        )

    def test_pr_review_diff_uses_pull_request_base_branch(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.path = "/api/sessions/agent-review/diff"
        handler.headers = {}
        item = {
            "name": "agent-review",
            "cwd": "/tmp/worktrees/project-pr-42",
            "pull_request": "https://github.com/example/repo/pull/42",
        }
        diff = {
            "baseRefName": "feature/stack-base",
            "headRefName": "HEAD (detached)",
            "files": [],
            "patch": "",
        }
        with (
            mock.patch.object(server, "managed_sessions", return_value=[item]),
            mock.patch.object(
                server,
                "github_pr_connection",
                return_value={
                    "baseRefName": "feature/stack-base",
                    "url": item["pull_request"],
                    "headRefOid": "head",
                },
            ) as target,
            mock.patch.object(server, "directory_diff", return_value=diff) as directory,
            mock.patch.object(
                server, "pr_viewed_files", side_effect=lambda cwd, data, pr: data
            ),
            mock.patch.object(handler, "_json") as response,
        ):
            handler.do_GET()

        target.assert_called_once_with(
            "https://github.com/example/repo/pull/42", item["cwd"], "files"
        )
        directory.assert_called_once_with(
            "/tmp/worktrees/project-pr-42", "feature/stack-base"
        )
        response.assert_called_once_with(diff)

    def test_uses_remote_symbolic_default_branch(self):
        results = [
            SimpleNamespace(returncode=0, stdout="true\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="upstream\norigin\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="origin/develop\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="abc123\n", stderr=""),
        ]
        with (
            tempfile.TemporaryDirectory() as cwd,
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
        ):
            result = server.git_default_branch(cwd)

        self.assertEqual(("develop", "origin/develop"), result)
        self.assertEqual(
            [
                "/usr/bin/git",
                "symbolic-ref",
                "--quiet",
                "--short",
                "refs/remotes/origin/HEAD",
            ],
            run.call_args_list[2].args[0],
        )

    def test_finds_remote_default_when_origin_head_is_not_configured(self):
        results = [
            SimpleNamespace(returncode=0, stdout="true\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="origin\n", stderr=""),
            SimpleNamespace(returncode=1, stdout="", stderr=""),
            SimpleNamespace(
                returncode=0,
                stdout="ref: refs/heads/trunk\tHEAD\nabc123\tHEAD\n",
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout="abc123\n", stderr=""),
        ]
        with (
            tempfile.TemporaryDirectory() as cwd,
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(server.subprocess, "run", side_effect=results),
        ):
            result = server.git_default_branch(cwd)

        self.assertEqual(("trunk", "origin/trunk"), result)

    def test_numstat_uses_new_path_for_renamed_file(self):
        result = server._parse_git_numstat("3\t1\t\0old.py\0new.py\0")

        self.assertEqual([{"path": "new.py", "additions": 3, "deletions": 1}], result)

    def test_name_status_maps_paths_and_uses_new_path_for_renames(self):
        result = server._parse_git_name_status(
            "A\0created.txt\0D\0del.txt\0M\0mod.txt\0R100\0old.txt\0new.txt\0"
        )

        self.assertEqual(
            {"created.txt": "A", "del.txt": "D", "mod.txt": "M", "new.txt": "R"},
            result,
        )

    def test_pull_request_worktree_creates_worktree_and_checks_out_pr(self):
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            tempfile.TemporaryDirectory() as data_dir,
            tempfile.TemporaryDirectory() as repo,
            mock.patch.object(
                server, "WORKTREES_DIR", os.path.join(data_dir, "worktrees")
            ),
            mock.patch.object(
                server, "find_bin", side_effect=lambda name, *a: f"/usr/bin/{name}"
            ),
            mock.patch.object(server.subprocess, "run", return_value=ok) as run,
        ):
            path = server.pull_request_worktree({"cwd": repo, "number": 7})

            expected = os.path.join(
                server.WORKTREES_DIR, os.path.basename(repo) + "-pr-7"
            )
        self.assertEqual(expected, path)
        self.assertEqual(
            ["/usr/bin/git", "worktree", "add", "--detach", expected],
            run.call_args_list[0].args[0],
        )
        self.assertEqual(repo, run.call_args_list[0].kwargs["cwd"])
        self.assertEqual(
            ["/usr/bin/gh", "pr", "checkout", "7", "--detach"],
            run.call_args_list[1].args[0],
        )
        self.assertEqual(expected, run.call_args_list[1].kwargs["cwd"])

    def test_pull_request_worktree_keeps_existing_worktree_on_update_failure(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="dirty")
        with (
            tempfile.TemporaryDirectory() as data_dir,
            mock.patch.object(server, "WORKTREES_DIR", data_dir),
            mock.patch.object(server, "find_bin", return_value="/usr/bin/gh"),
            mock.patch.object(server.subprocess, "run", return_value=failed) as run,
        ):
            existing = os.path.join(data_dir, "repo-pr-7")
            os.makedirs(existing)
            path = server.pull_request_worktree({"cwd": "/home/user/repo", "number": 7})
        self.assertEqual(existing, path)
        # 既存worktreeなら worktree add は走らず、checkout失敗でもそのまま使う
        self.assertEqual(1, run.call_count)

    def test_github_issue_number_is_resolved_in_selected_project(self):
        payload = {
            "number": 31,
            "title": "起動対象",
            "url": "https://github.com/example/repo/issues/31",
            "state": "OPEN",
            "body": "本文",
            "author": {"login": "octocat"},
            "labels": [],
            "updatedAt": "2026-09-04T00:00:00Z",
        }
        results = [
            SimpleNamespace(
                returncode=0,
                stdout="git@github.com:Example/Repo.git\n",
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
        ]
        with (
            mock.patch.object(
                server, "find_bin", side_effect=lambda name, *a: f"/usr/bin/{name}"
            ),
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
        ):
            item = server.github_work_item_target("/tmp/repo", "issue", "31")

        self.assertEqual("issue", item["kind"])
        self.assertEqual("example/repo", item["repositoryName"])
        self.assertEqual(
            [
                "/usr/bin/gh",
                "issue",
                "view",
                "31",
                "--json",
                "number,title,url,state,body,author,labels,updatedAt",
            ],
            run.call_args_list[1].args[0],
        )

    def test_github_url_selects_matching_local_project(self):
        payload = {
            "number": 9,
            "title": "PR対象",
            "url": "https://github.com/example/repo/pull/9",
            "state": "OPEN",
        }
        results = [
            SimpleNamespace(
                returncode=0,
                stdout="git@github.com:example/other.git\n",
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
        ]
        with (
            mock.patch.object(server, "find_bin", side_effect=lambda name: name),
            mock.patch.object(server.os.path, "isdir", return_value=True),
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
            mock.patch.object(
                server,
                "local_github_repositories",
                return_value={"example/repo": "/tmp/matched"},
            ),
        ):
            item = server.github_work_item_target(
                "/tmp/other", "", "https://github.com/example/repo/pull/9"
            )

        self.assertEqual("pull", item["kind"])
        self.assertEqual("/tmp/matched", item["cwd"])
        self.assertEqual("/tmp/matched", run.call_args_list[1].kwargs["cwd"])

    def test_github_number_detects_pull_request_without_kind_selection(self):
        payload = {
            "number": 9,
            "title": "PR対象",
            "url": "https://github.com/example/repo/pull/9",
            "state": "OPEN",
        }
        results = [
            SimpleNamespace(
                returncode=0,
                stdout="git@github.com:example/repo.git\n",
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
        ]
        with (
            mock.patch.object(server, "find_bin", side_effect=lambda name: name),
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
        ):
            item = server.github_work_item_target("/tmp/repo", "", "9")

        self.assertEqual("pull", item["kind"])
        self.assertEqual("pr", run.call_args_list[1].args[0][1])
        self.assertEqual(2, run.call_count)

    def test_github_number_falls_back_to_issue(self):
        payload = {
            "number": 31,
            "title": "Issue対象",
            "url": "https://github.com/example/repo/issues/31",
            "state": "OPEN",
        }
        results = [
            SimpleNamespace(
                returncode=0,
                stdout="git@github.com:example/repo.git\n",
                stderr="",
            ),
            SimpleNamespace(returncode=1, stdout="", stderr="not a pull request"),
            SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
        ]
        with (
            mock.patch.object(server, "find_bin", side_effect=lambda name: name),
            mock.patch.object(server.subprocess, "run", side_effect=results) as run,
        ):
            item = server.github_work_item_target("/tmp/repo", "", "31")

        self.assertEqual("issue", item["kind"])
        self.assertEqual("pr", run.call_args_list[1].args[0][1])
        self.assertEqual("issue", run.call_args_list[2].args[0][1])

    def test_github_worktree_paths_do_not_collide_between_repositories_or_clones(self):
        with mock.patch.object(server, "WORKTREES_DIR", "/tmp/worktrees"):
            first = server.github_work_item_worktree_path(
                {
                    "cwd": "/tmp/first/app",
                    "repositoryName": "alice/app",
                    "kind": "issue",
                    "number": 42,
                },
                "/tmp/first/app/.git",
            )
            other_repository = server.github_work_item_worktree_path(
                {
                    "cwd": "/tmp/second/app",
                    "repositoryName": "bob/app",
                    "kind": "issue",
                    "number": 42,
                },
                "/tmp/second/app/.git",
            )
            other_clone = server.github_work_item_worktree_path(
                {
                    "cwd": "/tmp/clone/app",
                    "repositoryName": "alice/app",
                    "kind": "issue",
                    "number": 42,
                },
                "/tmp/clone/app/.git",
            )

        self.assertNotEqual(first, other_repository)
        self.assertNotEqual(first, other_clone)

    def test_github_issue_worktree_starts_from_default_branch(self):
        missing_branch = SimpleNamespace(returncode=1, stdout="", stderr="")
        created = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            tempfile.TemporaryDirectory() as data_dir,
            tempfile.TemporaryDirectory() as repo,
            mock.patch.object(
                server, "WORKTREES_DIR", os.path.join(data_dir, "worktrees")
            ),
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(
                server, "git_common_directory", return_value="/tmp/repo.git"
            ),
            mock.patch.object(
                server, "git_default_branch", return_value=("main", "origin/main")
            ),
            mock.patch.object(
                server.subprocess, "run", side_effect=[missing_branch, created]
            ) as run,
        ):
            path = server.github_work_item_worktree(
                {"cwd": repo, "kind": "issue", "number": 31}
            )

        self.assertEqual(
            [
                "/usr/bin/git",
                "worktree",
                "add",
                "-b",
                "agent-deck/issue-31",
                path,
                "origin/main",
            ],
            run.call_args_list[1].args[0],
        )

    def test_github_pull_worktree_checks_out_writable_branch(self):
        missing_branch = SimpleNamespace(returncode=1, stdout="", stderr="")
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            tempfile.TemporaryDirectory() as data_dir,
            tempfile.TemporaryDirectory() as repo,
            mock.patch.object(
                server, "WORKTREES_DIR", os.path.join(data_dir, "worktrees")
            ),
            mock.patch.object(
                server, "find_bin", side_effect=lambda name: f"/usr/bin/{name}"
            ),
            mock.patch.object(
                server, "git_common_directory", return_value="/tmp/repo.git"
            ),
            mock.patch.object(
                server.subprocess, "run", side_effect=[missing_branch, ok, ok]
            ) as run,
        ):
            path = server.github_work_item_worktree(
                {"cwd": repo, "kind": "pull", "number": 9}
            )

        self.assertEqual(
            ["/usr/bin/git", "worktree", "add", "--detach", path],
            run.call_args_list[1].args[0],
        )
        self.assertEqual(
            [
                "/usr/bin/gh",
                "pr",
                "checkout",
                "9",
                "--branch",
                "agent-deck/pull-9",
            ],
            run.call_args_list[2].args[0],
        )

    def test_existing_github_worktree_must_match_source_repository(self):
        current_branch = SimpleNamespace(
            returncode=0, stdout="agent-deck/issue-31\n", stderr=""
        )
        target = {
            "cwd": "/tmp/source/repo",
            "repositoryName": "example/repo",
            "kind": "issue",
            "number": 31,
        }
        with (
            tempfile.TemporaryDirectory() as data_dir,
            mock.patch.object(server, "WORKTREES_DIR", data_dir),
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(
                server,
                "git_common_directory",
                side_effect=["/tmp/source/repo/.git", "/tmp/other/repo/.git"],
            ),
            mock.patch.object(server.subprocess, "run", return_value=current_branch),
        ):
            path = server.github_work_item_worktree_path(
                target, "/tmp/source/repo/.git"
            )
            os.makedirs(path)
            with self.assertRaisesRegex(RuntimeError, "対象リポジトリ"):
                server.github_work_item_worktree(target)

    def test_non_git_directory_has_friendly_error(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="not a git repository")
        with (
            tempfile.TemporaryDirectory() as cwd,
            mock.patch.object(server, "find_bin", return_value="/usr/bin/git"),
            mock.patch.object(server.subprocess, "run", return_value=failed),
        ):
            with self.assertRaisesRegex(LookupError, "Gitリポジトリ"):
                server.git_default_branch(cwd)

    def test_normalizes_github_remote_urls(self):
        self.assertEqual(
            "example/repo", server.github_repo_name("git@github.com:Example/Repo.git")
        )
        self.assertEqual(
            "example/repo",
            server.github_repo_name("https://github.com/Example/Repo.git"),
        )
        self.assertEqual(
            "", server.github_repo_name("https://gitlab.com/example/repo.git")
        )

    def test_review_requests_include_matching_local_project(self):
        payload = [
            {
                "number": 7,
                "title": "レビュー対象",
                "url": "https://github.com/example/repo/pull/7",
                "repository": {"nameWithOwner": "Example/Repo"},
                "author": {"login": "octocat"},
                "updatedAt": "2026-08-17T00:00:00Z",
                "isDraft": False,
            }
        ]
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        with (
            mock.patch.object(server, "find_bin", return_value="/usr/bin/gh"),
            mock.patch.object(server.subprocess, "run", return_value=completed) as run,
            mock.patch.object(
                server,
                "local_github_repositories",
                return_value={"example/repo": "/tmp/repo"},
            ),
        ):
            items = server.github_review_requests()

        self.assertEqual("/tmp/repo", items[0]["cwd"])
        self.assertEqual("Example/Repo", items[0]["repositoryName"])
        self.assertEqual("--review-requested=@me", run.call_args.args[0][3])

    def test_pull_request_target_requires_configured_local_repository(self):
        with mock.patch.object(server, "local_github_repositories", return_value={}):
            with self.assertRaisesRegex(LookupError, "Agent Deck"):
                server.pull_request_target("https://github.com/example/repo/pull/12")


class SessionPositionTest(unittest.TestCase):
    def test_pinned_session_is_rendered_before_active_unpinned_session(self):
        sessions = [
            self._session("agent-pinned", pinned=True),
            self._session("agent-active", pinned=False),
            self._session("agent-other", pinned=False),
        ]
        with mock.patch.object(server, "session_list", return_value=(sessions, "")):
            sidebar = server.build_sidebar("agent-active")

        self.assertLess(
            sidebar.index("session=agent-pinned"),
            sidebar.index("session=agent-active"),
        )

    def test_active_session_keeps_its_original_position(self):
        sessions = [
            self._session("agent-newer"),
            self._session("agent-active"),
            self._session("agent-older"),
        ]
        with mock.patch.object(server, "session_list", return_value=(sessions, "")):
            sidebar = server.build_sidebar("agent-active")

        self.assertLess(
            sidebar.index("session=agent-newer"),
            sidebar.index("session=agent-active"),
        )

    def test_deferred_session_is_rendered_after_normal_session(self):
        sessions = [
            self._session("agent-later", position="later"),
            self._session("agent-normal", position="normal"),
        ]
        with mock.patch.object(server, "session_list", return_value=(sessions, "")):
            sidebar = server.build_sidebar(None)

        self.assertLess(
            sidebar.index("session=agent-normal"),
            sidebar.index("後回し"),
        )
        self.assertLess(
            sidebar.index("後回し"),
            sidebar.index("session=agent-later"),
        )
        self.assertIn('data-project="__later__"', sidebar)
        # 後回しはプロジェクトの外へ出すので、どのプロジェクトかをカードに添える。
        self.assertIn('<span class="dir" title="/tmp/project">project</span>', sidebar)

    def test_sessions_are_grouped_into_project_tree(self):
        sessions = [
            self._session("agent-a1", cwd="/tmp/alpha"),
            self._session("agent-b1", cwd="/tmp/beta"),
            self._session("agent-a2", cwd="/tmp/alpha-wt/issue-12"),
        ]
        roots = {
            "/tmp/alpha": "/tmp/alpha",
            "/tmp/beta": "/tmp/beta",
            "/tmp/alpha-wt/issue-12": "/tmp/alpha",
        }
        with (
            mock.patch.object(server, "session_list", return_value=(sessions, "")),
            mock.patch.object(server, "REPO_LABEL_CACHE", dict(roots)),
        ):
            sidebar = server.build_sidebar("agent-a2")

        alpha = sidebar.index('data-project="/tmp/alpha"')
        beta = sidebar.index('data-project="/tmp/beta"')
        # プロジェクトは最初に現れた順。worktreeのセッションも作成元へまとめる。
        self.assertLess(alpha, sidebar.index("session=agent-a1"))
        self.assertLess(sidebar.index("session=agent-a2"), beta)
        self.assertLess(beta, sidebar.index("session=agent-b1"))
        self.assertIn('<small class="project-count">2</small>', sidebar)
        self.assertEqual(2, sidebar.count('class="project-drag" draggable="true"'))
        self.assertIn('href="/new?dir=%2Ftmp%2Falpha"', sidebar)
        self.assertIn(">issue-12</span>", sidebar)
        self.assertIn('<span class="pd st-wait" title="返事待ち">2</span>', sidebar)

    def test_later_group_has_no_drag_handle(self):
        sessions = [
            self._session("agent-alpha", cwd="/tmp/alpha"),
            self._session("agent-later", position="later", cwd="/tmp/beta"),
        ]
        with mock.patch.object(server, "session_list", return_value=(sessions, "")):
            sidebar = server.build_sidebar(None)

        self.assertEqual(1, sidebar.count('class="project-drag" draggable="true"'))
        later = sidebar.split('data-project="__later__"', 1)[1]
        self.assertNotIn('class="project-drag"', later)

    def test_project_position_does_not_follow_session_priority(self):
        alpha = self._session("agent-alpha", cwd="/tmp/alpha")
        beta = self._session("agent-beta", pinned=True, cwd="/tmp/beta")
        for sessions in ([beta, alpha], [alpha, beta]):
            with self.subTest(sessions=[item["name"] for item in sessions]):
                with mock.patch.object(
                    server, "session_list", return_value=(sessions, "")
                ):
                    sidebar = server.build_sidebar(None)
                self.assertLess(
                    sidebar.index('data-project="/tmp/alpha"'),
                    sidebar.index('data-project="/tmp/beta"'),
                )

    def test_worktree_label_is_relative_inside_project(self):
        with mock.patch.object(
            server,
            "REPO_LABEL_CACHE",
            {"/tmp/alpha": "/tmp/alpha", "/tmp/alpha/packages/web": "/tmp/alpha"},
        ):
            self.assertEqual("", server.worktree_label("/tmp/alpha/"))
            self.assertEqual(
                "packages/web", server.worktree_label("/tmp/alpha/packages/web")
            )

    def test_worktree_label_uses_issue_number_for_registered_worktree(self):
        record = {
            "path": os.path.realpath("/tmp/alpha-wt-issue-7"),
            "kind": "issue",
            "number": 7,
        }
        with (
            mock.patch.object(
                server, "REPO_LABEL_CACHE", {"/tmp/alpha-wt-issue-7": "/tmp/alpha"}
            ),
            mock.patch.object(server, "worktree_record", return_value=record),
        ):
            self.assertEqual("Issue #7", server.worktree_label("/tmp/alpha-wt-issue-7"))

    def test_position_is_exclusive_even_when_legacy_pinned_is_true(self):
        session = self._session("agent-later", pinned=True, position="later")

        self.assertEqual("later", server.session_position(session))

    def test_pinned_metadata_is_restored_on_restarted_session(self):
        calls = []
        with mock.patch.object(
            server,
            "tmux_run",
            side_effect=lambda *args: calls.append(args) or SimpleNamespace(),
        ):
            server.set_session_metadata(
                "agent-new", "summary", "session-id", False, "note", True
            )

        self.assertIn(("set-option", "-t", "agent-new", "@launcher_pinned", "1"), calls)

    def test_deferred_metadata_is_restored_on_restarted_session(self):
        calls = []
        with mock.patch.object(
            server,
            "tmux_run",
            side_effect=lambda *args: calls.append(args) or SimpleNamespace(),
        ):
            server.set_session_metadata("agent-new", position="later")

        self.assertIn(
            ("set-option", "-t", "agent-new", "@launcher_position", "later"),
            calls,
        )
        self.assertNotIn(
            ("set-option", "-t", "agent-new", "@launcher_pinned", "1"), calls
        )

    def test_pull_request_metadata_is_saved(self):
        calls = []
        with mock.patch.object(
            server,
            "tmux_run",
            side_effect=lambda *args: calls.append(args) or SimpleNamespace(),
        ):
            server.set_session_metadata(
                "agent-new", pull_request="https://github.com/example/repo/pull/42"
            )

        self.assertIn(
            (
                "set-option",
                "-t",
                "agent-new",
                "@launcher_pull_request",
                "https://github.com/example/repo/pull/42",
            ),
            calls,
        )

    def test_github_item_metadata_is_saved(self):
        calls = []
        item = {
            "kind": "issue",
            "number": 42,
            "title": "対象タイトル",
            "url": "https://github.com/example/repo/issues/42",
        }
        with mock.patch.object(
            server,
            "tmux_run",
            side_effect=lambda *args: calls.append(args) or SimpleNamespace(),
        ):
            server.set_session_metadata("agent-new", github_item=item)

        option = next(call for call in calls if "@launcher_github_item" in call)
        self.assertEqual(item, json.loads(option[-1]))

    @staticmethod
    def _session(name, pinned=False, position=None, cwd="/tmp/project"):
        return {
            "name": name,
            "tool": "codex",
            "cwd": cwd,
            "summary": "summary",
            "last_message": "summary",
            "note": "",
            "running": False,
            "background": "",
            "context": None,
            "artifacts": [],
            "pinned": pinned,
            "position": position,
        }


class VersionUpdateTest(unittest.TestCase):
    def test_semver_is_compared_numerically(self):
        self.assertEqual((1, 10, 2), server.version_tuple("v1.10.2"))
        self.assertGreater(
            server.version_tuple("0.10.0"), server.version_tuple("0.9.9")
        )
        self.assertIsNone(server.version_tuple("latest"))

    def test_update_is_rejected_when_worktree_has_local_changes(self):
        dirty = SimpleNamespace(returncode=0, stdout=" M server.py\n", stderr="")
        with mock.patch.object(server.subprocess, "run", return_value=dirty) as run:
            with self.assertRaisesRegex(RuntimeError, "ローカル変更"):
                server.install_release("0.2.0")

        run.assert_called_once()

    def test_invalid_release_tag_is_rejected_before_git_is_called(self):
        with mock.patch.object(server.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "バージョンが不正"):
                server.install_release("main")

        run.assert_not_called()


class ClaudeProjectDirTest(unittest.TestCase):
    def setUp(self):
        server.CLAUDE_CWD_CACHE.clear()
        server.CLAUDE_START_CACHE.clear()

    def test_claude_session_cwd_uses_latest_recorded_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = os.path.join(directory, "conversation.jsonl")
            with open(log_path, "w", encoding="utf-8") as output:
                output.write(json.dumps({"cwd": "/Users/xxx/project"}) + "\n")
                output.write(json.dumps({"cwd": "/Users/xxx/project-worktree"}) + "\n")

            self.assertEqual(
                "/Users/xxx/project-worktree", server.claude_session_cwd(log_path)
            )

            with open(log_path, "a", encoding="utf-8") as output:
                output.write(json.dumps({"cwd": "/Users/xxx/next-worktree"}) + "\n")

            self.assertEqual(
                "/Users/xxx/next-worktree", server.claude_session_cwd(log_path)
            )

    def test_non_ascii_and_punctuation_are_replaced(self):
        self.assertEqual(
            "-Users-xxx-Dropbox-----",
            server.claude_project_dir("/Users/xxx/Dropbox (個人)"),
        )

    def test_conversation_log_path_uses_encoded_project_dir(self):
        session_id = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        cwd = "/Users/xxx/Dropbox (個人)"
        with (
            tempfile.TemporaryDirectory() as home,
            mock.patch.object(server, "HOME", home),
        ):
            project = os.path.join(
                home, ".claude", "projects", server.claude_project_dir(cwd)
            )
            os.makedirs(project)
            log_path = os.path.join(project, f"{session_id}.jsonl")
            with open(log_path, "w"):
                pass

            self.assertEqual(
                log_path,
                server.conversation_log_path("claude", cwd, session_id),
            )

    def test_resume_candidates_uses_encoded_project_dir(self):
        session_id = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        cwd = "/Users/xxx/Dropbox (個人)"
        with (
            tempfile.TemporaryDirectory() as home,
            mock.patch.object(server, "HOME", home),
            mock.patch.object(server, "log_meta", return_value={}),
        ):
            project = os.path.join(
                home, ".claude", "projects", server.claude_project_dir(cwd)
            )
            os.makedirs(project)
            log_path = os.path.join(project, f"{session_id}.jsonl")
            with open(log_path, "w"):
                pass

            candidates = server.resume_candidates("claude", cwd)

        self.assertEqual([session_id], [item["id"] for item in candidates])
        self.assertEqual(log_path, candidates[0]["path"])

    def test_resume_candidates_uses_session_start_from_log(self):
        session_id = "019fd08a-e352-7a22-9aa5-0b5d0de94eba"
        cwd = "/Users/xxx/project"
        started_at = "2026-08-20T08:03:21.000Z"
        expected = server.parse_timestamp(started_at)
        with (
            tempfile.TemporaryDirectory() as home,
            mock.patch.object(server, "HOME", home),
            mock.patch.object(server, "log_meta", return_value={}),
        ):
            project = os.path.join(
                home, ".claude", "projects", server.claude_project_dir(cwd)
            )
            os.makedirs(project)
            log_path = os.path.join(project, f"{session_id}.jsonl")
            with open(log_path, "w", encoding="utf-8") as output:
                output.write(
                    json.dumps(
                        {
                            "type": "attachment",
                            "timestamp": started_at,
                            "sessionId": session_id,
                        }
                    )
                    + "\n"
                )
            delayed_file_time = expected + 180
            os.utime(log_path, (delayed_file_time, delayed_file_time))

            candidates = server.resume_candidates("claude", cwd)

        self.assertEqual(expected, candidates[0]["created"])


class ClaudeShellCommandTest(unittest.TestCase):
    def test_pasted_content_tags_are_removed_from_user_message(self):
        text = (
            '\n\n<pasted_content id="21ed">\n'
            "PR がちょうどあるんだけど\n"
            "<\\pasted_content> は本文\n"
            '</pasted_content id="21ed">\n'
        )
        item = {"type": "user", "message": {"content": text}}

        self.assertEqual(
            {
                "role": "user",
                "text": "PR がちょうどあるんだけど\n<pasted_content> は本文",
            },
            server.user_message_entry(item, "claude"),
        )
        self.assertEqual(
            "PR がちょうどあるんだけど <pasted_content> は本文",
            server.user_summary_text(item, "claude"),
        )

    def test_image_scale_metadata_is_not_shown_as_user_message(self):
        text = (
            "[Image: original 4032x3024, displayed at 2000x1500. "
            "Multiply coordinates by 2.02 to map to original image.]"
        )
        item = {
            "type": "user",
            "isMeta": True,
            "turnCompanion": True,
            "message": {"content": text},
        }

        self.assertIsNone(server.user_message_entry(item, "claude"))
        self.assertEqual(
            {"role": "user", "text": text},
            server.user_message_entry(
                {"type": "user", "message": {"content": text}}, "claude"
            ),
        )

    def test_skill_body_is_not_shown_as_user_message(self):
        item = {
            "type": "user",
            "isMeta": True,
            "turnCompanion": True,
            "sourceToolUseID": "toolu_x",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": "Base directory for this skill: /tmp/s\n\n# 手順",
                    }
                ]
            },
        }

        self.assertIsNone(server.user_message_entry(item, "claude"))
        self.assertEqual("", server.user_summary_text(item, "claude"))

    def test_scheduled_prompt_is_labeled_not_as_mine(self):
        item = {
            "type": "user",
            "isMeta": True,
            "turnOrigin": "scheduled",
            "message": {"content": "PR #1 の定期確認"},
        }

        self.assertEqual(
            {"role": "user", "text": "PR #1 の定期確認", "origin": "⏰ 定期実行"},
            server.user_message_entry(item, "claude"),
        )
        self.assertEqual(
            "⏰ 定期実行: PR #1 の定期確認", server.user_summary_text(item, "claude")
        )

    def test_peer_message_is_labeled_but_channel_message_is_mine(self):
        peer = {
            "type": "user",
            "isMeta": True,
            "turnOrigin": "peer",
            "origin": {"kind": "peer", "from": "a1"},
            "message": {"content": "Another Claude session sent a message: 完了"},
        }
        channel = {
            "type": "user",
            "isMeta": True,
            "turnOrigin": "peer",
            "origin": {"kind": "channel", "server": "plugin:discord:discord"},
            "message": {"content": "予定教えて"},
        }

        self.assertEqual(
            "🤝 他のセッションから", server.user_message_entry(peer, "claude")["origin"]
        )
        self.assertEqual(
            {"role": "user", "text": "予定教えて"},
            server.user_message_entry(channel, "claude"),
        )

    def test_user_shell_command_is_rendered_as_markdown(self):
        item = {
            "type": "user",
            "message": {
                "content": (
                    "<user_shell_command>\n"
                    "<command>gh auth login --web</command>\n"
                    "<result>Exit code: 0\nOutput:\nAuthentication complete.</result>\n"
                    "</user_shell_command>"
                )
            },
        }

        self.assertEqual(
            {
                "role": "user",
                "text": (
                    "```sh\n$ gh auth login --web\n```\n\n"
                    "```\nExit code: 0\nOutput:\nAuthentication complete.\n```"
                ),
            },
            server.user_message_entry(item, "claude"),
        )
        self.assertEqual(
            "$ gh auth login --web",
            server.user_summary_text(item, "claude"),
        )

    def test_running_github_device_auth_is_rendered(self):
        screen = """
! First copy your one-time code: ABCD-1234
Open this URL to continue in your web browser: https://github.com/login/device
(11s)
"""
        self.assertEqual(
            "**GitHub認証待ちです**\n\n"
            "ワンタイムコード: `ABCD-1234`\n\n"
            "[GitHubの認証ページを開く](https://github.com/login/device)",
            server.parse_shell_auth_screen(screen),
        )

    def test_running_codex_github_auth_is_read_from_tmux_screen(self):
        screen = SimpleNamespace(
            returncode=0,
            stdout=(
                "! First copy your one-time code: ABCD-1234\n"
                "Open this URL to continue in your web browser:\n"
                "https://github.com/login/device\n"
            ),
        )
        with mock.patch.object(server, "tmux_run", return_value=screen):
            auth = server.pending_shell_auth("agent-test", "codex")

        self.assertIn("ABCD-1234", auth)
        self.assertIn("https://github.com/login/device", auth)

    def test_completed_github_device_auth_is_not_rendered_as_pending(self):
        screen = """
! First copy your one-time code: ABCD-1234
Open this URL to continue in your web browser: https://github.com/login/device
Authentication complete.
"""
        self.assertEqual("", server.parse_shell_auth_screen(screen))


class CodexQuestionTest(unittest.TestCase):
    def test_parses_codex_choices_and_wrapped_description(self):
        screen = """
• Calling Browser tool

  Field 1/1
  Allow Browser use to use full CDP access on http://localhost:3005

  › 1. Allow         Run the tool and continue.
    2. Always allow  Run the tool and remember this choice for future tool
                     calls.
    3. Cancel        Cancel this tool call
  enter to submit | esc to cancel
"""
        self.assertEqual(
            {
                "question": "Allow Browser use to use full CDP access on http://localhost:3005",
                "choices": [
                    {
                        "number": 1,
                        "label": "Allow",
                        "description": "Run the tool and continue.",
                    },
                    {
                        "number": 2,
                        "label": "Always allow",
                        "description": "Run the tool and remember this choice for future tool calls.",
                    },
                    {
                        "number": 3,
                        "label": "Cancel",
                        "description": "Cancel this tool call",
                    },
                ],
                "multi": False,
            },
            server.parse_codex_question_screen(screen),
        )

    def test_parses_codex_app_sign_in_choices(self):
        screen = """
• Calling codex_apps.gmail.get_profile({})


  Gmail

  Sign in to Gmail on ChatGPT to use it in Codex.

  URL
  https://chatgpt.com/apps/gmail/connector_example

  Sign in to this app in your browser, then return here.


  › 1. Open sign-in URL
    2. Back
  Use tab / ↑ ↓ to move, enter to select, esc to close
"""
        self.assertEqual(
            {
                "question": (
                    "Gmail Sign in to Gmail on ChatGPT to use it in Codex. URL "
                    "https://chatgpt.com/apps/gmail/connector_example "
                    "Sign in to this app in your browser, then return here."
                ),
                "choices": [
                    {"number": 1, "label": "Open sign-in URL", "description": ""},
                    {"number": 2, "label": "Back", "description": ""},
                ],
                "multi": False,
            },
            server.parse_codex_question_screen(screen),
        )

    def test_quoted_codex_app_dialog_is_not_a_question(self):
        screen = """
  › 1. Open sign-in URL
    2. Back
  Use tab / ↑ ↓ to move, enter to select, esc to close

• 認証画面は上記の内容でした。
"""
        self.assertIsNone(server.parse_codex_question_screen(screen))


class ClaudeQuestionTest(unittest.TestCase):
    MCP_DIALOG = """\
[Screen Reader Mode: on via flag]
New MCP server found in this project: mfc_ca
MCP servers may execute code or access system resources. All tool calls require
approval. Learn more in the MCP documentation.
1. Use this MCP server
2. Use this and all future MCP servers in this project
3. Continue without using this MCP server
Enter selection [1-3], or Escape to cancel:
Enter to confirm · Esc to cancel
"""

    def test_parses_startup_mcp_dialog(self):
        result = server.parse_question_screen(self.MCP_DIALOG)
        self.assertEqual(
            "New MCP server found in this project: mfc_ca MCP servers may "
            "execute code or access system resources. All tool calls require "
            "approval. Learn more in the MCP documentation.",
            result["question"],
        )
        self.assertEqual(
            [
                "Use this MCP server",
                "Use this and all future MCP servers in this project",
                "Continue without using this MCP server",
            ],
            [choice["label"] for choice in result["choices"]],
        )

    MULTI_DIALOG = """\
claude: どこが引っかかるかで直し方が変わるので、確認させてください。
←   ☐ 改善ポイント   ✔ Submit   →
どこが回答しにくいですか?（複数選択OK）
1. 絵文字が多すぎる — 10個から探すのが面倒
2. 2段階タップが面倒 — 数字と種類を別々に押すのが手間
3. Other
Enter selections (comma- or space-separated) [1-3] then Enter to Submit, or
Escape to cancel:
"""

    def test_parses_multi_select_dialog(self):
        result = server.parse_question_screen(self.MULTI_DIALOG)
        self.assertTrue(result["multi"])
        self.assertEqual("どこが回答しにくいですか?（複数選択OK）", result["question"])
        self.assertEqual(
            ["絵文字が多すぎる", "2段階タップが面倒", "Other"],
            [choice["label"] for choice in result["choices"]],
        )
        self.assertEqual(
            ["10個から探すのが面倒", "数字と種類を別々に押すのが手間", ""],
            [choice["description"] for choice in result["choices"]],
        )

    def test_single_select_dialog_is_not_multi(self):
        self.assertFalse(server.parse_question_screen(self.MCP_DIALOG)["multi"])

    # Claude Code 2.1.257 でプロンプトの文言が変わった。旧文言も resume した
    # 古いバージョンで出るので、両方を拾えることを確かめる。
    NEW_DIALOG = """\
claude: 実装に入る前に確認させてください。
←   ☐ 確定ポリシー   ✔ Submit   →
2日の自動確定で、どこまでを確定対象にしますか？
1. オムニ全部＋クレーは不足時のみ — 運用ルール通り
2. 当選は全部確定 — 取りこぼしゼロだが余剰枠は手動キャンセル
3. Other
4. Chat about this
Select with numbers [1-4]. Then Enter to submit or Escape to cancel:
"""

    NEW_MULTI_DIALOG = """\
←   ☐ 改善ポイント   ✔ Submit   →
どこが回答しにくいですか?（複数選択OK）
1. 絵文字が多すぎる — 10個から探すのが面倒
2. 2段階タップが面倒 — 数字と種類を別々に押すのが手間
3. Other
Select with numbers [1-3] (comma- or space-separated for several). Then Space
to toggle, Enter to submit or Escape to cancel:
"""

    def test_parses_new_single_select_prompt(self):
        result = server.parse_question_screen(self.NEW_DIALOG)
        self.assertFalse(result["multi"])
        self.assertEqual(
            "2日の自動確定で、どこまでを確定対象にしますか？",
            result["question"],
        )
        self.assertEqual(
            [
                "オムニ全部＋クレーは不足時のみ",
                "当選は全部確定",
                "Other",
                "Chat about this",
            ],
            [choice["label"] for choice in result["choices"]],
        )
        self.assertEqual("運用ルール通り", result["choices"][0]["description"])

    def test_parses_new_multi_select_prompt(self):
        result = server.parse_question_screen(self.NEW_MULTI_DIALOG)
        self.assertTrue(result["multi"])
        self.assertEqual("どこが回答しにくいですか?（複数選択OK）", result["question"])
        self.assertEqual(
            ["絵文字が多すぎる", "2段階タップが面倒", "Other"],
            [choice["label"] for choice in result["choices"]],
        )

    QUOTED_QUESTION = """\
tool: Bash (確認コマンド)
Allowed by auto mode classifier
 ☐ 再ビルド
> backend 側の再ビルド入力をどうしますか？
> 設定を外すとイメージに残るファイルは
> 1つだけですが、コードはこのファイルを
> 参照していません。環境変数から参照している
> 可能性は未確認です。残す場合は
> PR 本文に理由を記録します。
1. 残す (Recommended) — 要件どおり
入力を残す。
2. 外す — 入力を削除する。
3. Other
4. Chat about this
Select with numbers [1-4]. Then Enter to submit or Escape to cancel:
"""
    FULL_QUESTION = (
        "backend 側の再ビルド入力をどうしますか？ "
        "設定を外すとイメージに残るファイルは "
        "1つだけですが、コードはこのファイルを "
        "参照していません。環境変数から参照している "
        "可能性は未確認です。残す場合は PR 本文に理由を記録します。"
    )

    def test_preserves_entire_quoted_question_without_terminal_markers(self):
        result = server.parse_question_screen(self.QUOTED_QUESTION)
        self.assertEqual(self.FULL_QUESTION, result["question"])
        self.assertEqual(
            ["残す (Recommended)", "外す", "Other", "Chat about this"],
            [choice["label"] for choice in result["choices"]],
        )
        self.assertEqual("要件どおり 入力を残す。", result["choices"][0]["description"])

    def test_preserves_quoted_question_in_other_input(self):
        screen = self.QUOTED_QUESTION.replace(
            "Select with numbers [1-4]. Then Enter to submit or Escape to cancel:",
            "Enter text for option 3 (Other), or Escape for the list:",
        )
        result = server.parse_question_screen(screen)
        self.assertTrue(result["custom"])
        self.assertEqual(self.FULL_QUESTION, result["question"])

    def test_preserves_long_unquoted_question_below_header(self):
        screen = self.QUOTED_QUESTION.replace(
            "☐ 再ビルド", "←   ☐ 再ビルド   ✔ Submit   →"
        ).replace("> ", "")
        self.assertEqual(
            self.FULL_QUESTION, server.parse_question_screen(screen)["question"]
        )

    def test_only_removes_quote_prefix_and_preserves_comparison_operator(self):
        screen = self.QUOTED_QUESTION.replace(
            "> PR 本文に理由を記録します。",
            ">\n> 件数 > 0 のときも残しますか？",
        )
        self.assertEqual(
            self.FULL_QUESTION.replace(
                "PR 本文に理由を記録します。", "件数 > 0 のときも残しますか？"
            ),
            server.parse_question_screen(screen)["question"],
        )

    def test_parses_other_custom_answer_prompt(self):
        screen = """\
←   ☐ 自動化範囲   ☐ 起票先   ✔ Submit   →
月次のタスクを、どの粒度で自動化しますか？
1. issue自動起票のみ — 毎月1日に起票
2. 費用サマリー付きで起票 — 前月比も記載
3. Other
4. Chat about this
Enter text for option 3 (Other), or Escape for the list:
"""

        self.assertEqual(
            {
                "question": "月次のタスクを、どの粒度で自動化しますか？",
                "choices": [],
                "multi": False,
                "custom": True,
                "custom_prompt": "Other の内容を入力してください",
            },
            server.parse_question_screen(screen),
        )

    def test_quoted_other_custom_answer_prompt_is_not_a_question(self):
        screen = """\
Enter text for option 3 (Other), or Escape for the list:
この表示が出ていました。
"""

        self.assertIsNone(server.parse_question_screen(screen))

    def test_posts_other_custom_answer_as_question_text(self):
        body = "text=cron%E3%81%A7%E5%AE%9F%E8%A1%8C".encode()
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.path = "/api/sessions/agent-test/answer"
        screen = "Enter text for option 3 (Other), or Escape for the list:\n"

        with (
            mock.patch.object(server, "valid_session", return_value=True),
            mock.patch.object(server, "capture_session", return_value=screen),
            mock.patch.object(server, "send_custom_answer_text") as send,
            mock.patch.object(handler, "_json") as response,
        ):
            handler.do_POST()

        send.assert_called_once_with("agent-test", "cronで実行")
        response.assert_called_once_with({"ok": True})

    def test_sends_other_custom_answer_as_literal_keys(self):
        succeeded = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            mock.patch.object(server, "tmux_run", return_value=succeeded) as tmux,
            mock.patch.object(server.time, "sleep") as sleep,
        ):
            server.send_custom_answer_text("agent-test", "1行目\n2行目\t補足")

        answer = "1行目 2行目 補足"
        self.assertEqual(
            [
                mock.call("send-keys", "-l", "-t", "agent-test", character)
                for character in answer
            ]
            + [mock.call("send-keys", "-t", "agent-test", "Enter")],
            tmux.call_args_list,
        )
        self.assertEqual(
            [mock.call(0.035)] * len(answer) + [mock.call(0.2)],
            sleep.call_args_list,
        )

    def test_new_prompt_with_arrow_key_hint_is_parsed(self):
        screen = self.NEW_DIALOG.replace(
            "Select with numbers [1-4].",
            "Select with numbers [1-4] or up / down arrow keys.",
        )
        self.assertEqual(4, len(server.parse_question_screen(screen)["choices"]))

    def test_quoted_new_prompt_is_not_a_question(self):
        screen = self.NEW_DIALOG + "以上が前回の質問でした。\n"
        self.assertIsNone(server.parse_question_screen(screen))

    def test_quoted_multi_select_text_is_not_a_question(self):
        screen = self.MULTI_DIALOG + "以上が前回の質問でした。\n"
        self.assertIsNone(server.parse_question_screen(screen))

    def test_quoted_dialog_text_is_not_a_question(self):
        # 会話に引用されたダイアログ風テキストは、下に本文やフッターが
        # 続くので選択待ちとして拾わない
        screen = self.MCP_DIALOG.replace(
            "Enter to confirm · Esc to cancel",
            "以上です。これは選択プロンプトの引用ですね。\n"
            "auto mode on (shift+tab to cycle)\n/rc\n$",
        )
        self.assertIsNone(server.parse_question_screen(screen))

    def test_real_dialog_wins_over_quoted_text_above(self):
        screen = (
            "claude: 復唱します:\n"
            "1. Use this MCP server\n"
            "2. Use this and all future MCP servers in this project\n"
            "3. Continue without using this MCP server\n"
            "Enter selection [1-3], or Escape to cancel:\n"
            "以上です。\n"
            "☐ りんごとみかんどちらが好き？\n"
            "1. りんご — 甘酸っぱい\n"
            "2. みかん — ジューシー\n"
            "Enter selection [1-2], or Escape to cancel:\n"
        )
        result = server.parse_question_screen(screen)
        self.assertEqual("りんごとみかんどちらが好き？", result["question"])
        self.assertEqual(
            ["りんご", "みかん"],
            [choice["label"] for choice in result["choices"]],
        )

    def test_pending_question_prioritizes_dialog_over_waiting_spinner(self):
        screen = SimpleNamespace(
            returncode=0,
            stdout="""\
tool: Bash (gcloud logging read ...)
Waiting…
Permission Required: Bash command
Auto mode classifier requires confirmation for this command.

Latest blocked action: Blocked by classifier
Do you want to proceed?
1. Yes
2. Yes, and don’t ask again for
3. No
Enter selection [1-3], or Escape to cancel:
Esc to cancel · Tab to amend · ctrl+e to explain
""",
        )
        self.assertTrue(server.screen_is_running(screen.stdout, "claude"))

        with mock.patch.object(server, "tmux_run", return_value=screen):
            result = server.pending_question("agent-test", "claude")

        self.assertEqual(
            "Permission Required: Bash command "
            "Auto mode classifier requires confirmation for this command. "
            "Latest blocked action: Blocked by classifier Do you want to proceed?",
            result["question"],
        )
        self.assertEqual(
            ["Yes", "Yes, and don’t ask again for", "No"],
            [choice["label"] for choice in result["choices"]],
        )

    # 許可確認のキー案内が小文字の「esc to cancel」になった版の画面。
    PERMISSION_DIALOG = """\
tool: Bash (make build)
Waiting…
Permission Required: Tool use
Creates an isolated worktree (via git or configured hooks) and switches
the session into it
> Entering
> worktree(/tmp/example/sample-app-worktree)
> permission-root relocation to
> "/tmp/example/sample-app-worktree
> " — a model-supplied worktree outside .claude/worktrees/
Do you want to proceed?
1. Yes
2. No
Select with numbers [1-2]. Then Enter to submit or Escape to cancel:
tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""
    PERMISSION_QUESTION = (
        "Permission Required: Tool use "
        "Creates an isolated worktree (via git or configured hooks) and switches "
        "the session into it > Entering > worktree(/tmp/example/sample-app-worktree) "
        '> permission-root relocation to > "/tmp/example/sample-app-worktree '
        '> " — a model-supplied worktree outside .claude/worktrees/ '
        "Do you want to proceed?"
    )

    def assert_permission_dialog(self, screen):
        self.assertEqual(
            {
                "question": self.PERMISSION_QUESTION,
                "choices": [
                    {"number": 1, "label": "Yes", "description": ""},
                    {"number": 2, "label": "No", "description": ""},
                ],
                "multi": False,
            },
            server.parse_question_screen(screen),
        )

    def test_parses_permission_dialog_with_lowercase_footer(self):
        self.assert_permission_dialog(self.PERMISSION_DIALOG)

    def test_parses_permission_dialog_with_wrapped_footer(self):
        original = self.PERMISSION_DIALOG.splitlines()[-1]
        reordered = "esc to cancel · tab to amend · ctrl+x r to report unwanted prompt"
        for footer in (original, reordered):
            for width in range(20, 80):
                with self.subTest(footer=footer, width=width):
                    self.assert_permission_dialog(
                        self.PERMISSION_DIALOG.replace(
                            original, "\n".join(textwrap.wrap(footer, width))
                        )
                    )

    def test_parses_permission_dialog_on_narrow_screen(self):
        for width in range(30, 80):
            with self.subTest(width=width):
                screen = "\n".join(
                    row
                    for line in self.PERMISSION_DIALOG.splitlines()
                    for row in textwrap.wrap(line, width)
                )
                result = server.parse_question_screen(screen)
                self.assertIsNotNone(result)
                self.assertEqual(
                    ["Yes", "No"], [choice["label"] for choice in result["choices"]]
                )

    def test_previous_permission_dialog_is_not_part_of_question(self):
        prompt = "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:"
        notice = "Nothing was chosen. Enter a number between 1 and 2."
        for previous in (
            self.PERMISSION_DIALOG,
            self.PERMISSION_DIALOG.replace("2. No\n", f"2. No\n{notice}\n"),
            self.PERMISSION_DIALOG.replace("or Escape", "or\nEscape"),
        ):
            with self.subTest(previous=previous):
                screen = previous + (
                    "続けて確認します。\n"
                    "対象は検証環境です。\n"
                    "所要時間は数分です。\n"
                    "始めてよいですか？\n"
                    f"1. はい\n2. いいえ\n{prompt}\n"
                )
                self.assertEqual(
                    "続けて確認します。 対象は検証環境です。 所要時間は数分です。 "
                    "始めてよいですか？",
                    server.parse_question_screen(screen)["question"],
                )

    def test_parses_multi_select_on_narrow_screen(self):
        for width in range(30, 80):
            with self.subTest(width=width):
                screen = "\n".join(
                    row
                    for line in (
                        self.NEW_MULTI_DIALOG.replace("Space\nto", "Space to")
                        + "enter to confirm · esc to cancel"
                    ).splitlines()
                    for row in textwrap.wrap(line, width)
                )
                result = server.parse_question_screen(screen)
                self.assertTrue(result["multi"])
                self.assertEqual(3, len(result["choices"]))

    def test_blank_line_in_permission_does_not_hide_target(self):
        self.assert_permission_dialog(
            self.PERMISSION_DIALOG.replace("Do you want", "\nDo you want")
        )

    def test_older_permission_heading_is_not_part_of_question(self):
        self.assert_permission_dialog(
            "Permission Required: Bash command\n以前の説明\n" + self.PERMISSION_DIALOG
        )
        self.assert_permission_dialog(self.PERMISSION_DIALOG * 2)

    def test_answered_permission_is_not_part_of_ordinary_question(self):
        prompt = "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:"
        for question in (
            "> Do you want to save the file?",
            "☐ 保存\nDo you want to save the file?",
        ):
            with self.subTest(question=question):
                screen = f"{self.PERMISSION_DIALOG}{question}\n1. はい\n2. いいえ\n{prompt}\n"
                shown = server.parse_question_screen(screen)["question"]
                self.assertIn("Do you want to save the file?", shown)
                self.assertNotIn("Permission Required:", shown)

    def test_multi_select_notice_is_not_part_of_last_choice(self):
        notice = (
            "Nothing was chosen. Enter numbers between 1 and 3, comma- or "
            "space-separated."
        )
        screen = self.NEW_MULTI_DIALOG.replace("3. Other\n", f"3. Other\n{notice}\n")
        self.assertEqual(
            "Other", server.parse_question_screen(screen)["choices"][-1]["label"]
        )

    def test_answered_custom_input_does_not_hide_next_dialog(self):
        screen = (
            "Enter text for option 2 (Other), or Escape for the list: 入力済み\n"
            "続けますか？\n"
            "1. はい\n"
            "2. いいえ\n"
            "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:\n"
        )
        result = server.parse_question_screen(screen)
        self.assertEqual(
            ["はい", "いいえ"], [choice["label"] for choice in result["choices"]]
        )

    def test_command_mentioning_prompt_text_is_kept_in_question(self):
        for command in (
            "> rg -F 'Select with numbers [1-2]' sample.txt",
            "cat > sample.txt <<'EOF'\nSelect with numbers [1-2]\nEOF",
            "cat > sample.txt <<'EOF'\nPermission Required: Tool use\nEOF",
            "cat > sample.txt <<'EOF'\n☐ Buy milk\nEOF",
            "cat > sample.txt <<'EOF'\n1. Yes\n2. No\nSelect with numbers [1-2]\nEOF",
        ):
            with self.subTest(command=command):
                screen = self.PERMISSION_DIALOG.replace("> Entering", command)
                for shown in (screen, screen.replace("Waiting…\n", "")):
                    self.assertIn(
                        command.replace("\n", " "),
                        server.parse_question_screen(shown)["question"],
                    )

    def test_permission_dialog_keeps_redirect_at_line_start(self):
        screen = (
            "Permission Required: Bash command\n"
            "echo hi\n"
            "> file.txt\n"
            "Do you want to proceed?\n"
            "1. Yes\n"
            "2. No\n"
            "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:\n"
            "tab to amend · esc to cancel\n"
        )
        self.assertEqual(
            "Permission Required: Bash command echo hi > file.txt "
            "Do you want to proceed?",
            server.parse_question_screen(screen)["question"],
        )

    def test_notice_like_choice_label_is_preserved(self):
        screen = self.PERMISSION_DIALOG.replace(
            "2. No\n", "2. Nothing was chosen. — Keep the default error text\n"
        )
        choice = server.parse_question_screen(screen)["choices"][1]
        self.assertEqual("Nothing was chosen.", choice["label"])
        self.assertEqual("Keep the default error text", choice["description"])

    def test_selection_notice_is_not_part_of_last_choice(self):
        for notice in (
            "Nothing was chosen. Enter a number between 1 and 2.",
            "Nothing was chosen. Enter a number\nbetween 1 and 2.",
            '"9" isn\'t an option. Enter a number between 1 and 2.',
        ):
            with self.subTest(notice=notice):
                self.assert_permission_dialog(
                    self.PERMISSION_DIALOG.replace("2. No\n", f"2. No\n{notice}\n")
                )

    def test_quoted_permission_dialog_is_not_a_question(self):
        for text in (
            "以上が前回の確認でした。",
            "前回は tab to amend · esc to cancel と表示されました。",
            "This was an example",
        ):
            with self.subTest(text=text):
                for dialog in (self.PERMISSION_DIALOG, self.MCP_DIALOG):
                    screen = dialog.rstrip("\n") + "\n" + text + "\n"
                    self.assertIsNone(server.parse_question_screen(screen))


class WaitClassifierTest(unittest.TestCase):
    def setUp(self):
        server.WAIT_CLASS_CACHE.clear()
        server.WAIT_CLASS_PENDING.clear()

    @mock.patch.object(server, "wait_classifier_context", return_value="直近の会話")
    @mock.patch.object(server.subprocess, "run")
    def test_uses_configured_model(self, run, _context):
        run.return_value = SimpleNamespace(returncode=0, stdout="完了\n")

        with mock.patch.object(server, "WAIT_CLASS_MODEL", "sonnet"):
            server.run_wait_classifier("/tmp/session.jsonl", "claude", (1, 2, "claude"))

        args, kwargs = run.call_args
        self.assertEqual("sonnet", args[0][3])
        self.assertEqual("/tmp", kwargs["cwd"])
        self.assertEqual("完了", server.WAIT_CLASS_CACHE["/tmp/session.jsonl"]["label"])


class DecisionQueueTest(unittest.TestCase):
    def setUp(self):
        server.WAIT_CLASS_CACHE.clear()
        server.WAIT_CLASS_PENDING.clear()

    def test_parses_json_status_and_ask(self):
        answer = '```json\n{"status": "要対応", "ask": "PR #812 をマージするか"}\n```'
        self.assertEqual(
            ("要対応", "PR #812 をマージするか"), server.parse_wait_classifier(answer)
        )

    def test_ask_is_dropped_unless_action_needed(self):
        answer = '{"status": "他者待ち", "ask": "レビューを待つ"}'
        self.assertEqual(("他者待ち", ""), server.parse_wait_classifier(answer))

    def test_parses_broken_json_fields(self):
        answer = '{"status": "要対応", "ask": "人身傷害を車外まで広げるか決める", "}'
        self.assertEqual(
            ("要対応", "人身傷害を車外まで広げるか決める"),
            server.parse_wait_classifier(answer),
        )

    def test_falls_back_to_label_word(self):
        self.assertEqual(("作業中", ""), server.parse_wait_classifier("作業中です"))

    def test_detects_background_subagents_and_shells(self):
        screen = (
            "⏺ 総合レビューを起動しました。\n"
            "auto mode on (shift+tab to cycle)  ·  2 shells  ·  ↓ to manage\n"
            "⏺ main\n"
            "◯  pr-reviewer 総合レビュー running\n"
        )
        self.assertEqual(
            "シェル2件・サブエージェント1件", server.screen_background_work(screen)
        )

    def test_no_background_work(self):
        screen = "⏺ 完了しました。\nauto mode on (shift+tab to cycle)\n"
        self.assertEqual("", server.screen_background_work(screen))

    def test_running_subagent_is_working_without_classifier(self):
        item = {
            "name": "agent-x",
            "tool": "claude",
            "running": False,
            "log_path": "/tmp/none.jsonl",
            "background_work": "サブエージェント1件",
        }
        with (
            mock.patch.object(server, "pending_question", return_value=None),
            mock.patch.object(server, "classify_wait") as classify,
        ):
            self.assertEqual(("作業中", "watch"), server.sidebar_status(item))
        classify.assert_not_called()

    def test_task_notification_is_not_treated_as_requester(self):
        messages = [
            {"role": "user", "text": "PR作ってレビューまで回して"},
            {
                "role": "user",
                "text": "<task-notification><summary>Agent finished</summary>"
                "</task-notification>",
            },
            {"role": "assistant", "text": "総合レビューを起動しました。"},
        ]
        with mock.patch.object(server, "session_messages", return_value=messages):
            text = server.wait_classifier_context("/tmp/x.jsonl", "claude", "")
        self.assertIn("システム通知（依頼主ではない）", text)
        self.assertEqual(1, text.count("── 依頼主 ──"))
        self.assertIn("裏で実行中の処理はない", text)

    def test_dismissed_decision_returns_until_log_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "session.jsonl")
            with open(log, "w") as target:
                target.write("{}\n")
            with mock.patch.object(
                server, "DECISION_DISMISS_PATH", os.path.join(tmp, "dismissed.json")
            ):
                self.assertFalse(server.decision_dismissed(log))
                server.dismiss_decision(log)
                self.assertTrue(server.decision_dismissed(log))
                with open(log, "a") as target:
                    target.write('{"next": 1}\n')
                self.assertFalse(server.decision_dismissed(log))


class SessionActivityTest(unittest.TestCase):
    def activity(self, entries, tool="codex"):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl") as source:
            for entry in entries:
                source.write(json.dumps(entry) + "\n")
            source.flush()
            return server.log_activity(source.name, tool)

    def test_codex_shows_pending_command_and_clears_it_after_result(self):
        call = {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "cmd-1",
                "name": "functions.exec_command",
                "arguments": json.dumps({"cmd": "python3 -m unittest\n"}),
            },
        }
        result = {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "cmd-1",
                "output": "OK",
            },
        }
        self.assertEqual("python3 -m unittest", self.activity([call]))
        self.assertEqual("考え中", self.activity([call, result]))

    def test_codex_custom_tools_and_malformed_arguments(self):
        for name, kind, arguments, expected in (
            ("exec", "custom_tool_call", None, "ツールを実行中"),
            ("apply_patch", "custom_tool_call", None, "ファイルを編集中"),
            ("exec_command", "function_call", "{", "コマンドを実行中"),
            ("exec_command", "function_call", "[]", "コマンドを実行中"),
        ):
            with self.subTest(name=name, arguments=arguments):
                call = {
                    "type": "response_item",
                    "payload": {
                        "type": kind,
                        "name": name,
                        "call_id": "tool-1",
                        "arguments": arguments,
                    },
                }
                self.assertEqual(expected, self.activity([call]))
                result = {
                    "type": "response_item",
                    "payload": {"type": kind + "_output", "call_id": "tool-1"},
                }
                self.assertEqual("考え中", self.activity([call, result]))

    def test_new_codex_turn_does_not_reuse_previous_tool(self):
        call = {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "call_id": "old",
            },
        }
        for kind in ("task_started", "task_complete", "turn_aborted"):
            with self.subTest(kind=kind):
                self.assertEqual(
                    "考え中",
                    self.activity(
                        [call, {"type": "event_msg", "payload": {"type": kind}}]
                    ),
                )

    def test_claude_keeps_only_unfinished_parallel_tool(self):
        call = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "read-1",
                        "name": "Read",
                        "input": {"file_path": "/tmp/first.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "read-2",
                        "name": "Read",
                        "input": {"file_path": "/tmp/second.py"},
                    },
                ]
            },
        }
        result = {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "read-2", "content": "file"}
                ]
            },
        }
        self.assertEqual("Read: second.py", self.activity([call], "claude"))
        self.assertEqual("Read: first.py", self.activity([call, result], "claude"))
        result["message"]["content"].append(
            {"type": "tool_result", "tool_use_id": "read-1", "content": "file"}
        )
        self.assertEqual("考え中", self.activity([call, result], "claude"))

    def test_running_without_log_still_has_activity(self):
        screen = SimpleNamespace(
            returncode=0, stdout="• Working (3s • esc to interrupt)"
        )
        with mock.patch.object(server, "tmux_run", return_value=screen):
            self.assertEqual(
                "考え中", server.session_activity("agent-test", "", "codex")
            )

    def test_finished_codex_spinner_does_not_leave_activity_visible(self):
        screen = SimpleNamespace(
            returncode=0,
            stdout=(
                "• Working (3s • esc to interrupt)\n完了\n────────────────────\n› 次の入力"
            ),
        )
        with mock.patch.object(server, "tmux_run", return_value=screen):
            self.assertEqual("", server.session_activity("agent-test", "", "codex"))


class CodexUpdateTest(unittest.TestCase):
    UPDATE = "Updating Codex via `sh -c 'installer'`...\n"
    COMPLETE = "🎉 Update ran successfully! Please restart Codex.\n"
    PROMPT = """│ >_ OpenAI Codex (v0.156.1) │
  Resuming session…
  Update available · 0.156.1 → 0.159.3
  Release notes: https://github.com/openai/codex/releases/latest
› 1. Update now (runs `installer`)
  2. Skip
  3. Skip until next version
  enter continue · esc skip
"""

    def test_reports_latest_installer_progress(self):
        status = server.codex_update_status(
            self.PROMPT
            + self.UPDATE
            + "==> Resolved version: 0.159.3\n==> Downloading Codex CLI\n",
            "codex",
        )
        self.assertEqual("updating", status["state"])
        self.assertEqual("Downloading Codex CLI", status["detail"])

    def test_complete_remains_visible_after_exit_and_shell_input(self):
        status = server.codex_update_status(
            self.UPDATE
            + self.COMPLETE
            + "[セッションが終了しました]\nikuma@mac project % 1\nzsh: command not found: 1\n",
            "codex",
        )
        self.assertEqual("restart", status["state"])
        self.assertEqual(
            ("更新完了・再起動待ち", "need"),
            server.sidebar_status({"cli_update": status}),
        )

    def test_ended_without_success_does_not_claim_still_updating(self):
        status = server.codex_update_status(
            self.UPDATE + "curl: download failed\n[セッションが終了しました]\n", "codex"
        )
        self.assertEqual("stopped", status["state"])

    def test_old_update_is_ignored_after_codex_restarts(self):
        self.assertIsNone(
            server.codex_update_status(
                self.UPDATE
                + self.COMPLETE
                + "│ >_ OpenAI Codex (v0.159.3) │\n› hello\n",
                "codex",
            )
        )

    def test_update_offer_and_other_agents_are_not_updating(self):
        self.assertIsNone(server.codex_update_status(self.PROMPT, "codex"))
        self.assertIsNone(server.codex_update_status(self.UPDATE, "claude"))
        self.assertIsNone(
            server.codex_update_status("• Updating Codex via `installer`", "codex")
        )

    def test_latest_update_attempt_wins(self):
        status = server.codex_update_status(
            self.UPDATE + self.COMPLETE + self.UPDATE, "codex"
        )
        self.assertEqual("updating", status["state"])

    def test_offer_is_shown_as_question_only_while_waiting(self):
        question = server.parse_codex_question_screen(self.PROMPT)
        self.assertTrue(question["question"].startswith("Update available"))
        self.assertEqual(3, len(question["choices"]))
        self.assertIsNone(server.parse_codex_question_screen(self.PROMPT + self.UPDATE))

    def test_transcript_exposes_update_with_and_without_conversation_log(self):
        for path in ("", "/tmp/codex-update-test.jsonl"):
            with self.subTest(path=path):
                handler = object.__new__(server.Handler)
                handler.client_address = ("127.0.0.1", 12345)
                handler.headers = {}
                handler.path = "/api/sessions/agent-test/transcript?lang=en"
                item = {"name": "agent-test", "tool": "codex", "log_path": path}
                with (
                    mock.patch.object(server, "managed_sessions", return_value=[item]),
                    mock.patch.object(
                        server,
                        "capture_session",
                        return_value=self.UPDATE + self.COMPLETE,
                    ),
                    mock.patch.object(server, "pending_question", return_value=None),
                    mock.patch.object(server, "pending_shell_auth", return_value=""),
                    mock.patch.object(server, "session_activity", return_value=""),
                    mock.patch.object(handler, "_json") as response,
                ):
                    handler.do_GET()
                update = response.call_args.args[0]["cli_update"]
                self.assertEqual("restart", update["state"])
                self.assertEqual("Updated · restart required", update["label"])


class ScreenRunningTest(unittest.TestCase):
    def test_codex_ignores_spinner_before_completed_short_response(self):
        screen = "\n".join(
            [
                "• Working (24s • esc to interrupt)",
                "• 完了しました。",
                "────────────────────────────────────────",
                "› Write tests for @filename",
            ]
        )

        self.assertFalse(server.screen_is_running(screen, "codex"))

    def test_codex_detects_spinner_after_last_completed_response(self):
        screen = "\n".join(
            [
                "• 前の回答です。",
                "────────────────────────────────────────",
                "› 新しい依頼",
                "• 調べています。",
                "• Working (3s • esc to interrupt)",
                "› Improve documentation in @filename",
            ]
        )

        self.assertTrue(server.screen_is_running(screen, "codex"))

    def test_codex_does_not_treat_quoted_interrupt_text_as_spinner(self):
        screen = "\n".join(
            [
                "────────────────────────────────────────",
                "• `esc to interrupt`という文字列について説明しました。",
                "────────────────────────────────────────",
                "› Write tests for @filename",
            ]
        )

        self.assertFalse(server.screen_is_running(screen, "codex"))

    def test_claude_keeps_existing_full_screen_detection(self):
        screen = "Running…\n" + "\n".join(f"idle line {index}" for index in range(24))

        self.assertTrue(server.screen_is_running(screen, "claude"))


class ScreenBackgroundTest(unittest.TestCase):
    def test_monitor_keeps_watch_status(self):
        screen = "auto mode on · 1 monitor"

        self.assertEqual("監視中", server.screen_background_label(screen))

    def test_background_terminal_does_not_override_wait_status(self):
        screen = "1 background terminal running · /ps to view · /stop to close"

        self.assertEqual("", server.screen_background_label(screen))

    def test_local_agent_does_not_override_wait_status(self):
        screen = "1 local agent running"

        self.assertEqual("", server.screen_background_label(screen))


class NewSessionIdTests(unittest.TestCase):
    def test_skips_conversation_held_by_another_session(self):
        # 同じ場所で続けて起動したとき、直前のセッションの会話を拾わない
        now = 1000.0
        candidates = [
            {"id": "previous", "created": now - 1},
            {"id": "mine", "created": now + 2},
        ]
        live = [{"name": "agent-a", "tool": "claude", "session_id": "previous"}]
        with (
            mock.patch.object(server, "resume_candidates", return_value=candidates),
            mock.patch.object(server, "live_registered_sessions", return_value=live),
        ):
            self.assertEqual(
                server.wait_for_new_session_id("claude", "/tmp/project", now), "mine"
            )

    def test_waits_when_only_held_conversation_exists(self):
        now = 1000.0
        candidates = [{"id": "previous", "created": now - 1}]
        live = [{"name": "agent-a", "tool": "claude", "session_id": "previous"}]
        with (
            mock.patch.object(server, "resume_candidates", return_value=candidates),
            mock.patch.object(server, "live_registered_sessions", return_value=live),
        ):
            self.assertEqual(
                server.wait_for_new_session_id(
                    "claude", "/tmp/project", now, timeout=0.3
                ),
                "",
            )


if __name__ == "__main__":
    unittest.main()
