#!/usr/bin/env python3
"""Agent Deck — AI コーディング CLI（Claude Code / Codex）の Web ランチャー & セッションマネージャ

信頼できるネットワーク（既定では Tailscale 網内と localhost）からのみアクセス可能。
プロジェクトのボタンをタップすると tmux セッションでエージェント CLI を
起動する（同梱の deck スクリプト経由）。

設定は ~/.config/agent-deck/config.json から読む（AGENT_DECK_CONFIG で変更可）。
設定ファイルが無くてもすべて既定値で動く。
"""

import ast
import base64
import binascii
import collections
import contextlib
import datetime
import hashlib
import html
import io
import glob
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.parse
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
TEMPLATE_DIR = os.path.join(SCRIPT_DIR, "templates")
STATIC_DIR = os.path.join(SCRIPT_DIR, "static")
LOCALE_DIR = os.path.join(SCRIPT_DIR, "locales")
CONFIG_PATH = (
    os.environ.get("AGENT_DECK_CONFIG") or f"{HOME}/.config/agent-deck/config.json"
)


def read_version():
    try:
        with open(os.path.join(SCRIPT_DIR, "VERSION"), encoding="utf-8") as source:
            return source.read().strip()
    except OSError:
        return "0.0.0"


def load_config(path=None):
    """設定ファイルを読む。無ければ空 dict（すべて既定値で動く）。"""
    try:
        with open(path or CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_config(config, path=None):
    """設定を一時ファイルへ書いてから置き換える。"""
    target = path or CONFIG_PATH
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = f"{target}.tmp-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        with open(temporary, "w", encoding="utf-8") as output:
            json.dump(config, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _form_value(fields, name, default=""):
    return fields.get(name, [default])[0].strip()


def _form_lines(fields, name):
    return [
        line.strip() for line in _form_value(fields, name).splitlines() if line.strip()
    ]


def _form_projects(fields, prefix):
    labels = fields.get(f"{prefix}_label", [])
    paths = fields.get(f"{prefix}_path", [])
    if len(labels) != len(paths):
        raise ValueError("プロジェクト設定を読み取れませんでした")
    projects = []
    for label, path in zip(labels, paths):
        label, path = label.strip(), path.strip()
        if not label and not path:
            continue
        if not label or not path:
            raise ValueError("プロジェクト名とパスを両方入力してください")
        _validate_settings_path(path)
        projects.append({"label": label, "path": path})
    return projects


def _validate_settings_path(path):
    expanded = os.path.realpath(_expand(path))
    home = os.path.realpath(HOME)
    if expanded != home and not expanded.startswith(home + os.sep):
        raise ValueError("プロジェクトのパスはホームディレクトリ配下を指定してください")


def settings_config_from_form(fields, current=None):
    """設定画面のフォームを検証し、既知でないキーを残した設定を返す。"""
    updated = dict(load_config() if current is None else current)
    updated["restore_sessions"] = _form_value(fields, "restore_sessions") == "1"

    diff_open = _form_value(fields, "diff_open", "never")
    if diff_open not in {"never", "auto", "always"}:
        raise ValueError("差分の初期表示が不正です")
    updated["diff_open"] = diff_open

    classifier = _form_value(fields, "wait_classifier_model", "sonnet")
    if classifier not in {"haiku", "sonnet"}:
        raise ValueError("分類モデルが不正です")
    updated["wait_classifier_model"] = classifier
    project_bases = _form_lines(fields, "project_bases")
    recent_dirs = _form_lines(fields, "recent_dirs")
    for path in project_bases + recent_dirs:
        _validate_settings_path(path)
    updated["project_bases"] = project_bases
    updated["pinned"] = _form_projects(fields, "pinned")
    updated["extra_projects"] = _form_projects(fields, "extra")
    updated["recent_dirs"] = recent_dirs
    return updated


def load_template(name):
    """リポジトリ内のHTMLテンプレートを読み込む。"""
    path = os.path.realpath(os.path.join(TEMPLATE_DIR, name))
    if not path.startswith(TEMPLATE_DIR + os.sep):
        raise ValueError("テンプレート名が不正です")
    with open(path, encoding="utf-8") as source:
        return source.read()


SUPPORTED_LANGUAGES = ("ja", "en")


def load_translations(language):
    """表示用の翻訳カタログを読む。日本語と未定義キーは原文へフォールバックする。"""
    if language == "ja":
        return {}
    path = os.path.join(LOCALE_DIR, f"{language}.json")
    try:
        with open(path, encoding="utf-8") as source:
            translations = json.load(source)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return translations if isinstance(translations, dict) else {}


TRANSLATIONS = {
    language: load_translations(language) for language in SUPPORTED_LANGUAGES
}


def normalize_language(value):
    """ja-JP / en-US のような言語タグを対応言語へ正規化する。"""
    language = (value or "").strip().lower().replace("_", "-").split("-", 1)[0]
    return language if language in SUPPORTED_LANGUAGES else ""


def preferred_language(query="", cookie="", accept_language=""):
    """明示指定、Cookie、ブラウザ設定の順で表示言語を決める。"""
    language = normalize_language(query)
    if language:
        return language
    for part in (cookie or "").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name == "agent_deck_language":
            language = normalize_language(urllib.parse.unquote(value))
            if language:
                return language
    candidates = []
    for index, part in enumerate((accept_language or "").split(",")):
        tag, *parameters = part.strip().split(";")
        quality = 1.0
        for parameter in parameters:
            name, separator, value = parameter.strip().partition("=")
            if separator and name.lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        language = normalize_language(tag)
        if language and quality > 0:
            candidates.append((quality, -index, language))
    return max(candidates, default=(0, 0, "ja"))[2]


def translate(text, language):
    """動的に生成する表示文言を完全一致で翻訳する。"""
    return TRANSLATIONS.get(language, {}).get(text, text)


ERROR_TRANSLATION_TEMPLATES = (
    (
        "会話の作業ディレクトリを使用できません: ディレクトリが存在しません: ",
        "",
    ),
    (
        "会話の作業ディレクトリを使用できません: worktreeを作り直せませんでした: ",
        "",
    ),
    ("比較対象ブランチ ", " がローカルに見つかりません"),
    ("ディレクトリが存在しません: ", ""),
    ("会話の作業ディレクトリを使用できません: ", ""),
    ("worktreeを作り直せませんでした: ", ""),
    ("worktreeの作成元リポジトリが見つかりません: ", ""),
    ("セッションは終了しましたが、ワークツリーを削除できませんでした: ", ""),
    ("ファイルを保存できませんでした: ", ""),
    ("画像を保存できませんでした: ", ""),
    ("Chatwork API エラー", ""),
    ("失敗: ", ""),
    ("", " の起動に失敗しました"),
)


def translate_error(text, language):
    """既知の固定部分だけを翻訳し、識別子や外部出力は保持する。"""
    translated = translate(text, language)
    if translated != text:
        return translated
    for prefix, suffix in ERROR_TRANSLATION_TEMPLATES:
        if not text.startswith(prefix) or not text.endswith(suffix):
            continue
        detail_end = len(text) - len(suffix) if suffix else len(text)
        detail = text[len(prefix) : detail_end]
        if not detail:
            continue
        return f"{translate(prefix, language)}{detail}{translate(suffix, language)}"
    return text


def localize_source(source, language):
    """ユーザーデータ差し込み前のHTML/JSソースに翻訳を適用する。"""
    translations = TRANSLATIONS.get(language, {})
    for original in sorted(translations, key=len, reverse=True):
        source = source.replace(original, translations[original])
    return source


def language_switch_html(language):
    label = translate("表示言語", language)
    options = "".join(
        f'<option value="{value}"{" selected" if value == language else ""}>{name}</option>'
        for value, name in (("ja", "日本語"), ("en", "English"))
    )
    return (
        f'<label class="language-switch"><span>{html.escape(label)}</span>'
        f'<select aria-label="{html.escape(label)}" '
        f'onchange="var q=new URLSearchParams(location.search);'
        f"q.set('lang',this.value);location.search=q.toString()\">{options}</select></label>"
    )


def bug_report_url(language):
    """GitHubのissue作成画面へ、テンプレートを埋めたURLを返す。"""
    body = "\n".join(
        (
            f"## {translate('症状', language)}",
            "",
            "",
            f"## {translate('再現手順', language)}",
            "1. ",
            "",
            f"## {translate('期待する動作', language)}",
            "",
            "",
            f"## {translate('環境', language)}",
            f"- Agent Deck: v{VERSION}",
            f"- {translate('ブラウザ', language)}: ",
            "",
        )
    )
    query = urllib.parse.urlencode({"labels": "bug", "body": body})
    return f"https://github.com/{UPDATE_REPO}/issues/new?{query}"


def bug_report_link_html(language):
    label = translate("バグを報告", language)
    return (
        f'<a id="bug-report" href="{html.escape(bug_report_url(language))}" '
        f'target="_blank" rel="noopener noreferrer" '
        f'title="{html.escape(label)}">🐛 {html.escape(label)}</a>'
    )


def item_count(value, language):
    if language == "ja":
        return f"{value}件"
    return f"{value} item{'s' if value != 1 else ''}"


CONFIG = load_config()
VERSION = read_version()
UPDATE_REPO = CONFIG.get("update_repo", "IkumaHayashi/agent-deck")
UPDATE_CACHE = {"at": 0.0, "data": None}
UPDATE_LOCK = threading.Lock()
UPDATE_TTL = 3600


def _expand(path):
    return os.path.expanduser(path)


def find_bin(name, configured=None):
    """CLI の実行パスを解決する。launchd の最小 PATH でも動くよう既定の場所も探す。"""
    if configured:
        return _expand(configured)
    found = shutil.which(name)
    if found:
        return found
    for prefix in (
        f"{HOME}/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
    ):
        candidate = os.path.join(prefix, name)
        if os.path.exists(candidate):
            return candidate
    return name


def version_tuple(value):
    """比較用の SemVer 3要素。v0.1.0 以外のタグは更新対象にしない。"""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value or "")
    return tuple(map(int, match.groups())) if match else None


def latest_release(force=False):
    """GitHub Releases の最新版を1時間キャッシュして返す。取得失敗は非表示扱い。"""
    with UPDATE_LOCK:
        if (
            not force
            and UPDATE_CACHE["data"] is not None
            and UPDATE_CACHE["at"] + UPDATE_TTL > time.time()
        ):
            return UPDATE_CACHE["data"]
    request = urllib.request.Request(
        f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "agent-deck"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.load(response)
        tag = payload.get("tag_name", "")
        latest = version_tuple(tag)
        current = version_tuple(VERSION)
        data = {
            "current": VERSION,
            "latest": tag.removeprefix("v"),
            "available": bool(latest and current and latest > current),
            "url": payload.get("html_url", ""),
        }
    except (OSError, ValueError, json.JSONDecodeError):
        data = {"current": VERSION, "latest": "", "available": False, "url": ""}
    with UPDATE_LOCK:
        UPDATE_CACHE.update(at=time.time(), data=data)
    return data


def install_release(tag):
    """指定Releaseへfast-forwardする。ローカル変更や履歴の巻き戻しは拒否する。"""
    if not version_tuple(tag):
        raise ValueError("更新先のバージョンが不正です")
    git = find_bin("git")
    status = subprocess.run(
        [git, "status", "--porcelain"],
        cwd=SCRIPT_DIR,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if status.returncode != 0:
        raise RuntimeError(status.stderr.strip() or "Gitの状態を確認できませんでした")
    if status.stdout.strip():
        raise RuntimeError(
            "ローカル変更があるため更新できません。変更をcommitまたは退避してください"
        )
    release_tag = f"v{tag.removeprefix('v')}"
    fetched = subprocess.run(
        [git, "fetch", "--tags", "origin", release_tag],
        cwd=SCRIPT_DIR,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if fetched.returncode != 0:
        raise RuntimeError(fetched.stderr.strip() or "Releaseを取得できませんでした")
    merged = subprocess.run(
        [git, "merge", "--ff-only", f"refs/tags/{release_tag}"],
        cwd=SCRIPT_DIR,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if merged.returncode != 0:
        raise RuntimeError(merged.stderr.strip() or "Releaseへ更新できませんでした")
    if read_version() != tag.removeprefix("v"):
        raise RuntimeError("更新後のバージョンを確認できませんでした")


def restart_server():
    os.execv(sys.executable, [sys.executable, *sys.argv])


# 優先順位: --port フラグ > AGENT_DECK_PORT > 設定ファイルの port > 8787
PORT = int(os.environ.get("AGENT_DECK_PORT") or CONFIG.get("port", 8787))
# サーバ再起動を検知して開きっぱなしのページを自動リロードさせるための ID
BOOT_ID = uuid.uuid4().hex
DATA_DIR = _expand(CONFIG.get("data_dir", "~/.local/share/agent-deck"))
TMUX = find_bin("tmux", CONFIG.get("tmux_bin"))
# OS再起動で tmux が消えても会話を再開できるよう、管理セッションを永続化する。
SESSION_REGISTRY_PATH = f"{DATA_DIR}/sessions.json"
RESTORE_SESSIONS = CONFIG.get("restore_sessions", True) is not False
SESSION_REGISTRY_LOCK = threading.Lock()
# 終了直前に始まった一覧更新が、古いスナップショットを後から書き戻すのを防ぐ。
SESSION_REGISTRY_FORGOTTEN = set()
# 同じ会話の resume が連打などで同時に届いても、tmux セッションを1つに保つ。
RESUME_LAUNCH_LOCK = threading.Lock()
# codexがターンごとにスレッドを切り替えた場合に、チャット表示でつなげる過去
# スレッドの最大数。
THREAD_HISTORY_LIMIT = 20
# Chatwork 受信箱（任意機能）: account_id を設定し token ファイルがあるときだけ有効
CW_CONF = CONFIG.get("chatwork") or {}
CW_API = "https://api.chatwork.com/v2"
CW_ACCOUNT_ID = CW_CONF.get("account_id")
CW_TOKEN_PATH = _expand(CW_CONF.get("token_path", "~/.chatwork-token"))
CW_ENABLED = bool(CW_ACCOUNT_ID) and os.path.exists(CW_TOKEN_PATH)
CW_CACHE_PATH = f"{DATA_DIR}/cw_cache.json"
# 過去の会話の画像も表示し続けられるよう、tmp ではなく永続領域に置く
UPLOAD_DIR = f"{DATA_DIR}/uploads"
# Issue / PRからの作業やPRレビューで切り出す git worktree の置き場所
WORKTREES_DIR = f"{DATA_DIR}/worktrees"
# セッション終了で worktree を消した後も会話を再開できるよう、作成元の
# Issue / PR を記録しておく。会話ログの保存先は cwd から決まるため、
# 再開には同じパスへ worktree を作り直す必要がある。
WORKTREE_REGISTRY_PATH = f"{DATA_DIR}/worktrees.json"
WORKTREE_REGISTRY_LOCK = threading.Lock()
# 古い記録が無制限に溜まらないよう、新しいものから残す上限
WORKTREE_REGISTRY_LIMIT = 200
# 過去ログに残る旧保存先の添付も表示できるよう、パス検出の対象に含める
UPLOAD_PATH_PREFIXES = [DATA_DIR] + [
    _expand(p) for p in CONFIG.get("legacy_upload_dirs", [])
]
# 会話ログ中の「添付画像: <パス>」等を検出する正規表現（Python 側）
UPLOAD_MENTION_RE = re.compile(
    r"(?:添付画像[:：]|\[Image:(?:\s*source:)?)\s*"
    r"(?:" + "|".join(re.escape(p) for p in UPLOAD_PATH_PREFIXES) + r")"
    r"/uploads/[^\s\]]+\]?"
)
# Claude Code 2.1.277 以降、貼り付けた本文は会話ログ上でこのタグに包まれる
# （TUI は表示時に外す）。Web からの送信は bracketed paste なのでほぼ全件が対象。
PASTED_CONTENT_TAG_RE = re.compile(r'</?pasted_content id="[0-9a-f]{4}">\n?')
CODEX_FILE_CITATION_RE = re.compile(
    r':codex-file-citation\{path="([^"\r\n]+)"\s+purpose="output"\}'
)


def _js_regex_escape(path):
    """JS の正規表現リテラルへ埋め込むためのエスケープ（/ も含む）。"""
    return re.sub(r"([.\\+*?\[\]^$(){}|/])", r"\\\1", path)


# 同じ検出を行うクライアント側正規表現に埋め込むプレフィックスの選択肢
UPLOAD_PREFIX_ALT_JS = "|".join(_js_regex_escape(p) for p in UPLOAD_PATH_PREFIXES)
CW_LOCK = threading.Lock()
SESSION_CACHE_LOCK = threading.Lock()
SESSION_CACHE = {
    "expires": 0,
    "items": [],
    "loading": False,
    "loaded": False,
    # 直近の取得に失敗したときの説明。items には前回の一覧が残っている
    "error": "",
    # invalidate のたびに進める。読み込み中に起動/終了が起きたことを検知する
    "generation": 0,
}
SESSION_CACHE_TTL = 5
# これより長くかかった API の取得は標準エラーへ記録する
SLOW_REQUEST_SECONDS = 10
# セッション一覧での手動配置。既存の @launcher_pinned は top として読み替える。
SESSION_POSITIONS = {"top", "normal", "later"}
SESSION_POSITION_ORDER = {"top": 0, "normal": 1, "later": 2}
# ログの要約/最終メッセージを (mtime, size) をキーにメモ化する。
# 会話ログは追記されない限り再パースしない。
LOG_META_LOCK = threading.Lock()
LOG_META_CACHE = {}
LOG_META_LIMIT = 400
# codexログの先頭 session_meta（id/cwd）は書き換わらないのでパス単位で保持する。
CODEX_HEAD_LOCK = threading.Lock()
CODEX_HEAD_CACHE = {}
# claudeログの cwd も書き換わらないのでパス単位で保持する。
CLAUDE_CWD_LOCK = threading.Lock()
CLAUDE_CWD_CACHE = {}
CLAUDE_START_LOCK = threading.Lock()
CLAUDE_START_CACHE = {}
# cwd → セッション一覧に出すリポジトリ名。git 呼び出しを一覧更新のたびに
# 繰り返さないよう、パス単位で保持する。
REPO_LABEL_LOCK = threading.Lock()
REPO_LABEL_CACHE = {}
# 返事待ちセッションの「誰のアクション待ちか」分類。LLM 呼び出しは数秒かかるので
# バックグラウンドで実行し、(mtime, size) キーで結果をメモ化する。
# 要対応のときは「依頼主が決めること」も1行で取り、判断待ち一覧に出す。
WAIT_CLASS_LOCK = threading.Lock()
WAIT_CLASS_CACHE = {}
WAIT_CLASS_PENDING = set()
WAIT_CLASS_RETRY = 120  # 分類失敗時に再試行するまでの秒数
WAIT_CLASS_MODEL = CONFIG.get("wait_classifier_model", "sonnet")
WAIT_CLASS_LABELS = ("要対応", "作業中", "他者待ち", "完了")
# 判断待ち一覧で「済」にした会話。ログが変わる（次の発言がある）まで要対応から外す。
DECISION_DISMISS_PATH = os.path.join(DATA_DIR, "decision-dismissed.json")
DECISION_DISMISS_LOCK = threading.Lock()
DIFF_OPEN = CONFIG.get("diff_open", CONFIG.get("pr_diff_open", "never"))
if DIFF_OPEN not in {"auto", "always", "never"}:
    DIFF_OPEN = "never"
CLAUDE_BIN = find_bin("claude", CONFIG.get("claude_bin"))
CODEX_BIN = find_bin("codex", CONFIG.get("codex_bin"))
CW_INITIAL_ROOM_LIMIT = 20
CW_MESSAGE_LIMIT = 20
DECK_CLI = os.path.join(SCRIPT_DIR, "deck")
# 起動ボタンに並べるプロジェクト。すべて設定ファイルで指定する。
# project_bases: 直下のディレクトリをドロップダウンに列挙する親ディレクトリ
# pinned: 固定ボタンにする [{"label": ..., "path": ...}]
# extra_projects: project_bases の外にある個別プロジェクト（ドロップダウンの末尾）
PROJECT_BASES = [_expand(p) for p in CONFIG.get("project_bases", [])]
# 「最近の会話を再開」に出す会話を cwd で限定するパス（未設定なら home 配下すべて）
RECENT_DIRS = [_expand(p) for p in CONFIG.get("recent_dirs", [])]
PINNED = [(item["label"], _expand(item["path"])) for item in CONFIG.get("pinned", [])]
EXTRA_PROJECTS = [
    (item["label"], _expand(item["path"])) for item in CONFIG.get("extra_projects", [])
]

# ツール名 → deck の起動コマンド。起動する CLI は TAB_BIN で差し替える。
TOOLS = {
    "claude": ["/usr/bin/env", f"TAB_BIN={CLAUDE_BIN}", DECK_CLI],
    "codex": ["/usr/bin/env", f"TAB_BIN={CODEX_BIN}", DECK_CLI],
}
# (value, 表示ラベル) — "default" は --model を付けずに起動
DEFAULT_MODELS = {
    "claude": [
        ("default", "デフォルト"),
        ("fable", "fable"),
        ("opus", "opus"),
        ("sonnet", "sonnet"),
        ("haiku", "haiku"),
    ],
    "codex": [
        ("default", "デフォルト"),
        ("gpt-6-astra", "6 Astra"),
        ("gpt-5.6-sol", "5.6 Sol"),
        ("gpt-5.6-terra", "5.6 Terra"),
        ("gpt-5.6-luna", "5.6 Luna"),
        ("gpt-5.5", "5.5"),
    ],
}
CODEX_MODELS_LOCK = threading.Lock()
CODEX_MODELS_CACHE = {"at": 0.0, "models": []}
CODEX_MODELS_TTL = 300


def codex_models_from_payload(payload):
    """Codex のモデルカタログから、選択画面に出すモデルを返す。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return []

    models = []
    seen = set()
    for item in payload.get("models", []):
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug or slug in seen:
            continue
        display_name = item.get("display_name")
        label = display_name if isinstance(display_name, str) and display_name else slug
        label = (
            label.removeprefix("GPT-").replace("-", " ")
            if label.startswith("GPT-")
            else label.replace("-", " ")
        )
        priority = item.get("priority")
        priority = priority if isinstance(priority, (int, float)) else float("inf")
        models.append((priority, slug, label))
        seen.add(slug)
    models.sort(key=lambda item: (item[0], item[1]))
    return [(slug, label) for _, slug, label in models]


def codex_models_from_cache(path=None):
    """Codex が保存したモデルカタログをフォールバックとして読む。"""
    cache_path = path or os.path.join(
        os.environ.get("CODEX_HOME", os.path.join(HOME, ".codex")),
        "models_cache.json",
    )
    try:
        with open(cache_path, encoding="utf-8") as source:
            return codex_models_from_payload(json.load(source))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return []


def available_codex_models():
    """Codex CLI の最新カタログを取得し、短時間キャッシュする。"""
    now = time.time()
    with CODEX_MODELS_LOCK:
        if now - CODEX_MODELS_CACHE["at"] < CODEX_MODELS_TTL:
            return CODEX_MODELS_CACHE["models"]

        discovered = []
        try:
            result = subprocess.run(
                [CODEX_BIN, "debug", "models"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                discovered = codex_models_from_payload(json.loads(result.stdout))
        except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError):
            pass
        if not discovered:
            discovered = codex_models_from_cache()
        if discovered:
            CODEX_MODELS_CACHE["models"] = discovered
        CODEX_MODELS_CACHE["at"] = now
        return CODEX_MODELS_CACHE["models"]


def models_for_tool(tool, *, cached=False):
    """モデル選択肢を返す。設定で未指定の Codex はCLIの一覧へ自動追従する。"""
    configured = CONFIG.get("models", {})
    if tool in configured:
        return [tuple(model) for model in configured[tool]]
    if tool == "codex":
        # 起動フォームの初期描画ではCLIを待たず、手元のカタログを使う。
        discovered = (
            CODEX_MODELS_CACHE["models"] or codex_models_from_cache()
            if cached
            else available_codex_models()
        )
        if discovered:
            return [("default", "デフォルト"), *discovered]
    # モデルを持たないツール（旧版が開いたシェルのセッションなど）は選択肢なし。
    return DEFAULT_MODELS.get(tool, [])


# 権限バイパス起動時に渡すフラグ。
# Codex は --dangerously-bypass-... だとサンドボックスまで外れるため、
# 確認なし + 書き込みはワークスペース内に限定する組み合わせを使う。
BYPASS_FLAGS = {
    "claude": ["--dangerously-skip-permissions"],
    "codex": ["-a", "never", "-s", "workspace-write"],
}

# ツール名の代わりに表示するアイコン。ロゴはライセンス上リポジトリに同梱せず、
# icons/fetch.sh で公式配布元から取得したときだけ起動時に読み込む（icons/README.md）。
# ファイルが無いツールはテキスト表示にフォールバックする。
ICON_DIR = os.path.join(SCRIPT_DIR, "icons")


def load_tool_icons():
    icons = {}
    for tool in ("claude", "codex"):
        try:
            with open(os.path.join(ICON_DIR, f"{tool}.png"), "rb") as fp:
                icons[tool] = fp.read()
        except OSError:
            pass
    return icons


TOOL_ICONS = load_tool_icons()

# アクセスを許可するネットワーク。既定は Tailscale 網内 + localhost のみ。
# 認証は無いので、信頼できる端末しかいない網以外へ広げないこと。
DEFAULT_ALLOWED_NETWORKS = [
    "100.64.0.0/10",  # Tailscale CGNAT
    "fd7a:115c:a1e0::/48",  # Tailscale IPv6
    "127.0.0.0/8",
    "::1/128",
]
ALLOWED_NETS = [
    ipaddress.ip_network(net)
    for net in CONFIG.get("allowed_networks", DEFAULT_ALLOWED_NETWORKS)
]


def client_allowed(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    return any(ip in net for net in ALLOWED_NETS)


def list_other_projects():
    pinned_paths = {p for _, p in PINNED}
    items = []
    for base in PROJECT_BASES:
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name)
            if (
                os.path.isdir(path)
                and not name.startswith(".")
                and path not in pinned_paths
            ):
                items.append((name, path))
    for name, path in EXTRA_PROJECTS:
        if os.path.isdir(path) and path not in pinned_paths:
            items.append((name, path))
    return items


def argv_model(argv):
    """起動コマンドの --model 指定を返す。ログにまだ応答が無い間の表示に使う。"""
    for index, arg in enumerate(argv):
        if arg == "--model" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--model="):
            return arg.split("=", 1)[1]
    return ""


# TUI として動かない codex のサブコマンド。初期プロンプトの位置引数
# （codex "..."）はサブコマンドではなく TUI 起動なので、既知の名前だけ除外する。
CODEX_NON_TUI_SUBCOMMANDS = {
    "exec",
    "e",
    "review",
    "apply",
    "a",
    "cloud",
    "login",
    "logout",
    "mcp",
    "mcp-server",
    "app-server",
    "completion",
    "debug",
    "sandbox",
    "proto",
    "features",
    "help",
}


def pane_agent(pane):
    """pane のTTYで直接動いているClaude/Codexを特定する。"""
    tty = os.path.basename(pane.get("tty_name", ""))
    if not re.fullmatch(r"ttys?\w+", tty):
        return None
    try:
        result = subprocess.run(
            ["/bin/ps", "-t", tty, "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        try:
            argv = shlex.split(parts[2])
        except ValueError:
            continue
        if not argv:
            continue
        executable = os.path.basename(argv[0])
        if executable not in {"claude", "codex"}:
            continue
        if (
            executable == "codex"
            and len(argv) > 1
            and argv[1] in CODEX_NON_TUI_SUBCOMMANDS
        ):
            continue
        explicit_id = next(
            (
                arg
                for arg in argv[1:]
                if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27,}", arg)
            ),
            "",
        )
        open_ids = None
        if executable == "codex":
            open_ids = codex_open_thread_ids(parts[0])
            if not explicit_id and open_ids:
                # Codex本体はメイン会話に加えて、権限審査用guardianのログも
                # 開いている。lsofの先頭を採ると審査結果JSONだけの会話へ
                # 誤って紐づくため、ユーザー起点のログだけを候補にする。
                explicit_id = codex_live_session_id(open_ids)
                if not explicit_id:
                    for session_id in open_ids:
                        path = find_log_by_id("codex", session_id)
                        head = codex_session_head(path) if path else {}
                        if head.get("thread_source") != "subagent" and not head.get(
                            "subagent"
                        ):
                            explicit_id = session_id
                            break
        return {
            "tool": executable,
            "pid": int(parts[0]),
            "command": parts[2],
            "explicit_id": explicit_id,
            "model": argv_model(argv),
            "open_ids": open_ids,
        }
    return None


def codex_open_thread_ids(pid):
    """codexプロセスが現在開いているrolloutログの会話ID一覧を返す。"""
    try:
        opened = subprocess.run(
            ["/usr/sbin/lsof", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return re.findall(r"rollout-[^\s/]+-([0-9a-f-]{36})\.jsonl", opened)


def codex_live_session_id(open_ids):
    """開いているrolloutのうち、ユーザー会話が現在書かれているものを選ぶ。

    codex 0.151以降のTUIはターンごとに別スレッド（別rolloutファイル）へ
    書くことがあり、最初に紐づけた会話IDのままでは以降のやりとりを
    追えなくなる。session_metaが書かれたユーザー起点のスレッドのうち、
    最終更新が最新のものを現在の会話とみなす。判定できなければ空を返す。
    """
    best = ""
    best_mtime = -1.0
    for session_id in dict.fromkeys(open_ids or ()):
        path = find_log_by_id("codex", session_id)
        if not path:
            continue
        head = codex_session_head(path)
        if (
            not head.get("id")
            or head.get("subagent")
            or head.get("thread_source") == "subagent"
        ):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = session_id, mtime
    return best


def read_json_lines(path, limit=80):
    try:
        with open(path, encoding="utf-8") as source:
            for index, line in enumerate(source):
                if index >= limit:
                    break
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def user_message_raw(item, tool):
    """ユーザー発言を、ログに書かれたまま取り出す。"""
    text = ""
    if item.get("type") == "queue-operation":
        return ""  # 待ち行列の状態遷移。発言そのものは attachment に残る
    if item.get("type") == "attachment":
        # 処理中に送った入力は user ではなく queued_command として記録される。
        attachment = item.get("attachment") or {}
        if attachment.get("type") != "queued_command":
            return ""
        prompt = attachment.get("prompt")
        if isinstance(prompt, str):
            return prompt.strip()
        if not isinstance(prompt, list):
            return ""
        # 画像を添えて送ると [画像, テキスト] の配列になる。文面だけ拾う。
        return "\n".join(
            part.get("text", "").strip()
            for part in prompt
            if isinstance(part, dict)
            and part.get("type") == "text"
            and part.get("text", "").strip()
        )
    if tool == "claude" and item.get("type") == "user":
        content = (item.get("message") or {}).get("content", "")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = next(
                (
                    part.get("text", "")
                    for part in content
                    if part.get("type") == "text"
                ),
                "",
            )
    elif tool == "codex" and item.get("type") == "response_item":
        payload = item.get("payload", {})
        if payload.get("role") == "user":
            text = next(
                (
                    part.get("text", "")
                    for part in payload.get("content", [])
                    if part.get("type") == "input_text"
                ),
                "",
            )
    if tool == "claude" and "pasted_content" in text:
        text = PASTED_CONTENT_TAG_RE.sub("", text)
        # 本文中の同名タグは Claude Code が「<\」付きにエスケープしている。
        text = text.replace("<\\pasted_content", "<pasted_content")
    text = text.strip()
    # Claude Code がターンに添えて差し込む内部 user 発言（スキル本文・画像の縮尺
    # 情報・system-reminder 等）は isMeta かつ turnCompanion で記録される。TUI でも
    # 出ない読み手向けでない文なので、チャットには出さない。予約実行のプロンプトや
    # 他セッションからのメッセージは isMeta でも turnCompanion が付かず、こちらは残す。
    if tool == "claude" and item.get("isMeta") and item.get("turnCompanion"):
        return ""
    if text and not text.startswith(
        (
            "# AGENTS.md instructions",
            "<environment_context>",
            "The following is the Codex agent history",
            "<task-notification>",
            "<codex_internal_context",
        )
    ):
        return text
    return ""


def bash_log_text(text, limit=4000):
    """TUI の bash モード（! 実行）のログを読みやすい Markdown にする。"""
    command = re.search(r"<bash-input>(.*?)</bash-input>", text, re.S)
    if command:
        return "```sh\n$ " + command.group(1).strip() + "\n```"
    blocks = [
        body.strip()
        for tag in ("stdout", "stderr")
        for body in re.findall(f"<bash-{tag}>(.*?)</bash-{tag}>", text, re.S)
        if body.strip()
    ]
    if not blocks:
        return ""
    output = "\n".join(blocks)
    if len(output) > limit:
        output = output[:limit] + "\n…（省略）"
    return "```\n" + output + "\n```"


def user_shell_log_text(text, limit=4000):
    """Claude Code の user_shell_command を読みやすい Markdown にする。"""
    command = re.search(r"<command>(.*?)</command>", text, re.S)
    result = re.search(r"<result>(.*?)</result>", text, re.S)
    parts = []
    if command and command.group(1).strip():
        parts.append("```sh\n$ " + command.group(1).strip() + "\n```")
    if result and result.group(1).strip():
        output = result.group(1).strip()
        if len(output) > limit:
            output = output[:limit] + "\n…（省略）"
        parts.append("```\n" + output + "\n```")
    return "\n\n".join(parts)


def slash_log_text(text, limit=2000):
    """スラッシュコマンドの実行ログ（/model など）を読める1行に畳む。"""
    name = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if name:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        command = name.group(1).strip()
        return f"{command} {args.group(1).strip()}".strip() if args else command
    output = re.search(
        r"<local-command-stdout>(.*?)</local-command-stdout>", text, re.S
    )
    if output:
        # TUI の出力には色付けのエスケープが混ざる。
        plain = re.sub(r"\x1b\[[0-9;]*m", "", output.group(1)).strip()
        return plain[:limit] + "…（省略）" if len(plain) > limit else plain
    return ""  # caveat 等、読み手には意味のない指示文は落とす


def auto_origin_label(item, tool):
    """人が打ったのではない user 発言なら、その出どころの見出しを返す。

    ScheduleWakeup・/loop・cron の予約実行や、他セッションからの中継は
    isMeta 付きの user 発言として記録され、turnOrigin に出どころが入る。
    Discord などのチャンネル経由は本人の発言なので対象にしない。
    """
    if tool != "claude" or not item.get("isMeta"):
        return ""
    origin = item.get("turnOrigin")
    if origin == "scheduled":
        return "⏰ 定期実行"
    if origin == "peer" and (item.get("origin") or {}).get("kind") == "peer":
        return "🤝 他のセッションから"
    if origin == "system":
        return "⚙️ システム"
    return ""


def user_message_entry(item, tool):
    """ユーザー発言を {role, text} で返す。

    ! 実行はコマンドを発言側、その出力を結果側として扱う。表示のとき
    Markdown の構造（見出し・コードブロック等）が要るので改行は潰さない。
    """
    text = user_message_raw(item, tool)
    if not text:
        return None
    if text.startswith(("<command-name>", "<local-command-")):
        body = slash_log_text(text)
        if not body:
            return None
        # コマンド自体は発言側、その出力は結果側に置く。
        return {
            "role": "user" if text.startswith("<command-name>") else "assistant",
            "text": body,
        }
    if text.startswith("<user_shell_command>"):
        body = user_shell_log_text(text)
        return {"role": "user", "text": body} if body else None
    if not text.startswith("<bash-"):
        label = auto_origin_label(item, tool)
        if label:
            return {"role": "user", "text": text, "origin": label}
        return {"role": "user", "text": text}
    body = bash_log_text(text)
    if not body:
        return None
    return {
        "role": "user" if text.startswith("<bash-input>") else "assistant",
        "text": body,
    }


def user_summary_text(item, tool):
    """一覧に出す用に、ユーザー発言を1行へ潰して返す。"""
    text = user_message_raw(item, tool)
    if not text:
        return ""
    if text.startswith("<bash-input>"):
        command = re.search(r"<bash-input>(.*?)</bash-input>", text, re.S)
        text = "$ " + command.group(1).strip() if command else ""
    elif text.startswith("<bash-"):
        return ""  # ! 実行の出力は発言ではない
    elif text.startswith("<command-name>"):
        text = slash_log_text(text)
    elif text.startswith("<local-command-"):
        return ""  # スラッシュコマンドの出力も発言ではない
    elif text.startswith("<user_shell_command>"):
        command = re.search(r"<command>(.*?)</command>", text, re.S)
        text = "$ " + command.group(1).strip() if command else ""
    # 添付画像のフルパスは一覧では邪魔なので目印に置き換える。
    text = UPLOAD_MENTION_RE.sub("📎画像", text)
    label = auto_origin_label(item, tool)
    if label and text:
        text = f"{label}: {text}"
    return " ".join(text.split())


def assistant_message_text(item, tool):
    content = []
    if tool == "claude" and item.get("type") == "assistant":
        content = (item.get("message") or {}).get("content", [])
        kinds = {"text"}
    elif tool == "codex" and item.get("type") == "response_item":
        payload = item.get("payload", {})
        if payload.get("role") != "assistant":
            return ""
        content = payload.get("content", [])
        kinds = {"output_text"}
    else:
        return ""
    if isinstance(content, str):
        text = content.strip()
    else:
        text = "\n".join(
            part.get("text", "").strip()
            for part in content
            if part.get("type") in kinds and part.get("text", "").strip()
        )
    return materialize_codex_file_citations(text) if tool == "codex" else text


def codex_tool_images_text(item):
    """Codex のツール結果画像を永続化し、チャット表示用の行を返す。

    Browser の screenshot などは response_item ではなく event_msg の
    mcp_tool_call_end に base64 で記録される。ログの再パースごとに同じ画像を
    増やさないよう、画像内容のハッシュを保存名に使う。
    """
    payload = item.get("payload") or {}
    if item.get("type") == "event_msg" and payload.get("type") == "mcp_tool_call_end":
        result = payload.get("result") or {}
        content = (result.get("Ok") or {}).get("content") or []
    elif (
        item.get("type") == "response_item"
        and payload.get("type") == "custom_tool_call_output"
    ):
        # functions.exec の image(...) / view_image はこの形式で保存される。
        content = payload.get("output") or []
    else:
        return ""
    lines = []
    image_types = (
        (b"\x89PNG\r\n\x1a\n", ".png"),
        (b"\xff\xd8\xff", ".jpg"),
        (b"GIF87a", ".gif"),
        (b"GIF89a", ".gif"),
        (b"RIFF", ".webp"),
    )
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "image":
            encoded = part.get("data")
        elif part.get("type") in {"input_image", "output_image"}:
            image_url = part.get("image_url") or ""
            match = re.fullmatch(
                r"data:image/[a-zA-Z0-9.+-]+;base64,(.+)", image_url, re.S
            )
            encoded = match.group(1) if match else ""
        else:
            continue
        if (
            not isinstance(encoded, str)
            or not encoded
            or len(encoded) > 20 * 1024 * 1024
        ):
            continue
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            continue
        extension = next(
            (suffix for signature, suffix in image_types if data.startswith(signature)),
            "",
        )
        if extension == ".webp" and data[8:12] != b"WEBP":
            extension = ""
        if not extension or len(data) > 15 * 1024 * 1024:
            continue
        digest = hashlib.sha256(data).hexdigest()[:16]
        session_dir = os.path.join(UPLOAD_DIR, "codex-images")
        path = os.path.join(session_dir, f"codex-{digest}{extension}")
        if not os.path.exists(path):
            try:
                os.makedirs(session_dir, mode=0o700, exist_ok=True)
                with open(path, "xb") as output:
                    output.write(data)
                os.chmod(path, 0o600)
            except FileExistsError:
                pass
            except OSError:
                continue
        lines.append(f"添付画像: {path}")
    return "\n".join(lines)


def tool_use_label(name, payload):
    """ツール実行を1行で表す。何をしているかが分かる引数を選ぶ。"""
    payload = payload if isinstance(payload, dict) else {}
    if name == "Bash":
        command = (payload.get("command") or "").strip().splitlines()
        return payload.get("description") or (command[0][:90] if command else "Bash")
    if name in {"Read", "Edit", "Write", "NotebookEdit"}:
        return f"{name}: {os.path.basename(payload.get('file_path') or '')}".strip(": ")
    if name in {"Grep", "Glob"}:
        return f"{name}: {payload.get('pattern') or ''}".strip(": ")
    if name in {"Task", "Agent"}:
        return f"Agent: {payload.get('description') or ''}".strip(": ")
    if name == "Skill":
        return f"Skill: {payload.get('skill') or ''}".strip(": ")
    if name in {"WebFetch", "WebSearch"}:
        return f"{name}: {payload.get('url') or payload.get('query') or ''}".strip(": ")
    if name.startswith("mcp__"):
        return name.split("__")[-1]
    return name


IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
LOCAL_IMAGE_TYPES = {
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    ".webp": ("image/webp", (b"RIFF",)),
}

# 再起動や定期的な掃除で中身が消える場所。ここの画像だけ uploads に控えを残す
TEMP_IMAGE_ROOTS = ("/tmp", "/var/folders", "/var/tmp", tempfile.gettempdir())
MAX_KEPT_IMAGE_BYTES = 15 * 1024 * 1024
MAX_PREVIEW_PATHS = 100


def resolve_local_image(path):
    """会話内で参照されたローカル画像の実体と Content-Type を返す。"""
    if isinstance(path, str) and path.startswith("~/"):
        path = os.path.expanduser(path)
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ValueError("画像パスが不正です")
    resolved = os.path.realpath(path)
    if os.path.splitext(resolved)[1].lower() not in LOCAL_IMAGE_TYPES:
        raise ValueError("対応していない画像形式です")
    if not os.path.isfile(resolved):
        raise FileNotFoundError("画像が見つかりません")
    with open(resolved, "rb") as source:
        header = source.read(12)
    content_type = next(
        (
            candidate_type
            for candidate_type, signatures in LOCAL_IMAGE_TYPES.values()
            if any(header.startswith(signature) for signature in signatures)
            and (candidate_type != "image/webp" or header[8:12] == b"WEBP")
        ),
        "",
    )
    if not content_type:
        raise ValueError("画像データが不正です")
    return resolved, content_type


def kept_image_path(resolved):
    """一時フォルダの画像の控えを置くパス。対象外の場所なら空文字を返す。"""
    if resolved.startswith(os.path.realpath(UPLOAD_DIR) + os.sep):
        return ""
    if not any(
        resolved.startswith(os.path.realpath(root) + os.sep)
        for root in TEMP_IMAGE_ROOTS
    ):
        return ""
    digest = hashlib.sha256(resolved.encode("utf-8", "surrogatepass")).hexdigest()
    extension = os.path.splitext(resolved)[1].lower()
    return os.path.join(UPLOAD_DIR, "inline-images", digest[:32] + extension)


def complete_image(data):
    """書き込みの途中で切れていない画像かを、終わりの目印で確かめる。"""
    if data.startswith(b"RIFF"):
        return len(data) >= int.from_bytes(data[4:8], "little") + 8
    if data.startswith(b"GIF8"):
        return data.endswith(b"\x00;")
    return (b"IEND" if data.startswith(b"\x89PNG") else b"\xff\xd9") in data[-64:]


def drop_kept_image(resolved):
    """写せない大きさに差し替わった画像の、前の控えを消す。"""
    dest = kept_image_path(resolved)
    if dest and os.path.exists(dest):
        os.unlink(dest)


def keep_temp_image(resolved, data):
    """表示した画像が、あとで消える一時フォルダのものなら uploads へ写す。

    同じパスは1つの控えを上書きし、90日たったものは cleanup_uploads が消す。
    """
    dest = kept_image_path(resolved)
    if not dest:
        return
    partial = f"{dest}.{uuid.uuid4().hex}.part"
    try:
        if len(data) > MAX_KEPT_IMAGE_BYTES:
            drop_kept_image(resolved)
            return
        if not complete_image(data):
            return
        if os.path.exists(dest):
            with open(dest, "rb") as kept:
                if kept.read() == data:
                    return
        os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
        with open(partial, "xb") as output:
            output.write(data)
        os.chmod(partial, 0o600)
        os.replace(partial, dest)
    except OSError:
        # 控えが作れなくても、元の画像は表示できる
        try:
            os.unlink(partial)
        except OSError:
            pass


def find_local_image(path):
    """元の画像を返す。一時フォルダから消えていれば、写しておいた控えを返す。"""
    try:
        return resolve_local_image(path)
    except FileNotFoundError:
        kept = kept_image_path(os.path.realpath(os.path.expanduser(path)))
        if not kept:
            raise
        return resolve_local_image(kept)


def previewable_images(paths):
    """会話に書かれたパスのうち、画像として表示できるものだけを返す。

    large は、スマホなどへ勝手に送らず、押されてから読み込む大きな画像。
    """
    found = {"images": [], "large": []}
    for path in dict.fromkeys(paths[:MAX_PREVIEW_PATHS]):
        try:
            resolved, _ = find_local_image(path)
            large = os.path.getsize(resolved) > MAX_KEPT_IMAGE_BYTES
            if large:
                drop_kept_image(resolved)
        except (OSError, ValueError):
            continue
        found["large" if large else "images"].append(path)
    return found


def sent_files_text(payload):
    """SendUserFile で送られたファイルを uploads へ退避し、チャット表示用の行を返す。

    送信元は一時ディレクトリのことが多く後で消えるため、初回パース時に
    uploads へコピーして Web UI から配信できるようにする。コピー先は
    送信元パスのハッシュで決まるので、ポーリングのたびの再パースでも冪等。
    """
    payload = payload if isinstance(payload, dict) else {}
    lines = []
    for source in payload.get("files") or []:
        if not isinstance(source, str):
            continue
        digest = hashlib.sha1(source.encode()).hexdigest()[:8]
        basename = re.sub(r"\s+", "_", os.path.basename(source))
        dest = os.path.join(UPLOAD_DIR, f"sent-{digest}-{basename}")
        if not os.path.exists(dest):
            try:
                shutil.copyfile(source, dest)
            except OSError:
                lines.append(f"📎 {basename}（元ファイルは削除済みで表示できません）")
                continue
        prefix = (
            "添付画像" if dest.lower().endswith(IMAGE_EXTENSIONS) else "添付ファイル"
        )
        lines.append(f"{prefix}: {dest}")
    caption = (payload.get("caption") or "").strip()
    if caption and lines:
        lines.append(caption)
    return "\n".join(lines)


def materialize_codex_file_citations(text):
    """Codex の出力ファイル参照を Web UI から配信できる添付へ変換する。"""

    def replace(match):
        source = os.path.realpath(os.path.expanduser(match.group(1)))
        if not os.path.isfile(source):
            return match.group(0)
        try:
            stat = os.stat(source)
            fingerprint = f"{source}\0{stat.st_mtime_ns}\0{stat.st_size}"
            digest = hashlib.sha256(fingerprint.encode()).hexdigest()[:16]
            basename = re.sub(r"\s+", "_", os.path.basename(source))
            session_dir = os.path.join(UPLOAD_DIR, "codex-files")
            dest = os.path.join(session_dir, f"codex-{digest}-{basename}")
            if not os.path.exists(dest):
                os.makedirs(session_dir, mode=0o700, exist_ok=True)
                shutil.copyfile(source, dest)
                os.chmod(dest, 0o600)
        except OSError:
            return match.group(0)
        # Markdown 文中に埋め込まれた citation でも専用行として描画できるよう改行する。
        return f"\n\n添付ファイル: {dest}"

    return CODEX_FILE_CITATION_RE.sub(replace, text)


def assistant_parts(item, tool):
    """アシスタントの発言とツール使用を、ログの並び順で返す。"""
    if tool == "codex":
        image_text = codex_tool_images_text(item)
        if image_text:
            return [{"role": "assistant", "text": image_text}]
    if tool != "claude" or item.get("type") != "assistant":
        text = assistant_message_text(item, tool)
        return [{"role": "assistant", "text": text}] if text else []
    content = (item.get("message") or {}).get("content", [])
    if isinstance(content, str):
        return (
            [{"role": "assistant", "text": content.strip()}] if content.strip() else []
        )
    parts = []
    for part in content or []:
        kind = part.get("type")
        if kind == "text" and part.get("text", "").strip():
            parts.append({"role": "assistant", "text": part["text"].strip()})
        elif kind == "tool_use":
            if part.get("name") == "SendUserFile":
                text = sent_files_text(part.get("input"))
                if text:
                    parts.append({"role": "assistant", "text": text})
                continue
            label = tool_use_label(part.get("name", ""), part.get("input"))
            if label:
                parts.append({"role": "tool", "text": label})
    return parts


def session_messages(path, tool, limit=300, history=()):
    """会話ログの末尾から limit 件を返す。

    ログは数百MBに達することがあるため全行は読まず、末尾から必要な分だけ
    さかのぼってパースする。history には同じ会話の過去スレッドのログパスを
    古い順で渡す（codexはターンごとに別rolloutへ書くことがある）。
    """
    messages = []
    for source_path in (path, *reversed(tuple(history))):
        for item in read_json_lines_reverse(
            source_path, max_lines=20000, max_bytes=64 * 1024 * 1024
        ):
            entry = user_message_entry(item, tool)
            if entry:
                messages.append(entry)
            else:
                # 逆順に読んでいるので、1エントリ内のパーツも逆順に積む。
                # ツール実行は履歴に残さず、実行中のものだけ session_activity で見せる。
                messages.extend(
                    part
                    for part in reversed(assistant_parts(item, tool))
                    if part["role"] != "tool"
                )
            if len(messages) >= limit:
                break
        if len(messages) >= limit:
            break
    messages.reverse()
    return messages


def queued_inputs(path, limit=400):
    """まだ Claude に読まれていない入力を、送った順に返す。

    処理中に送った入力は enqueue として積まれ、降りるときに remove（実行中の
    ターンへ割り込み）か dequeue（次のターンの入力になる）が記録される。降りた
    発言は attachment や user として別に残るので、ここでは待機分だけを見る。
    """
    events = [
        item
        for item in read_json_lines_reverse(path, max_lines=limit)
        if item.get("type") == "queue-operation"
    ]
    waiting = []
    for item in reversed(events):
        operation = item.get("operation")
        content = (item.get("content") or "").strip()
        if operation == "enqueue" and content:
            waiting.append(content)
        elif operation == "remove" and content in waiting:
            waiting.remove(content)
        elif operation == "dequeue" and waiting:
            waiting.pop(0)
    return waiting


def screen_is_running(screen, tool=None):
    """画面から、TUI がまだ処理中かを見る。

    処理中は Running… / Hatching… のようなスピナー行が出る（語は毎回変わる）。
    esc to interrupt を出す版もあるので、そちらも拾う。
    Codex は過去のスピナーをスクロール履歴に残すため、最後の回答完了を示す
    水平区切り線より後に現在のスピナーがある場合だけ実行中とする。
    """
    if tool == "codex":
        lines = screen.splitlines()
        boundary = max(
            (
                index
                for index, line in enumerate(lines)
                if re.fullmatch(r"\s*─{10,}\s*", line)
            ),
            default=-1,
        )
        return any(
            re.search(r"^\s*•\s+.*\besc to interrupt\b", line, re.I)
            for line in lines[boundary + 1 :]
        )
    if "esc to interrupt" in screen.lower():
        return True
    return any(
        re.fullmatch(r"\s*[A-Za-z]+ing…\s*", line) for line in screen.splitlines()
    )


def screen_background_label(screen):
    """アイドル中のMonitorを画面下部から検出する。

    Monitor 稼働中は入力欄の下のヒント行に「auto mode on · … · 1 monitor」の
    ような表示が常駐する。転写本文にも monitor という語は現れうるので、
    下数行だけを見る。background terminal やlocal agentは入力待ちと両立するため、
    ステータスを上書きしない。
    """
    lines = screen.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return (
        "監視中"
        if re.search(
            r"\b\d+\s+monitors?(?:\s+running)?\b",
            "\n".join(lines[-8:]),
        )
        else ""
    )


def screen_background_work(screen):
    """アイドル中も裏で動いているシェル・サブエージェント・Monitor を短く返す。

    Claude Code は入力欄の下に「· 1 monitor」「· 2 shells」のような常駐表示と、
    「◯ <エージェント名> … running」の行を出す。入力待ちと両立するので
    ステータスは上書きせず、分類の手がかりとしてだけ使う。
    """
    lines = screen.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    tail = lines[-14:]
    joined = "\n".join(tail)
    parts = []
    names = {
        "monitor": "Monitor",
        "shell": "シェル",
        "bash": "シェル",
        "background task": "バックグラウンドタスク",
        "local agent": "サブエージェント",
        "agent": "サブエージェント",
    }
    for count, kind in re.findall(
        r"\b(\d+)\s+(monitor|shell|bash|background task|local agent|agent)(?:e?s)?\b",
        joined,
    ):
        label = f"{names[kind]}{count}件"
        if label not in parts:
            parts.append(label)
    agents = sum(1 for line in tail if re.match(r"^\s*◯\s+\S.*\brunning\s*$", line))
    if agents and not any(part.startswith("サブエージェント") for part in parts):
        parts.append(f"サブエージェント{agents}件")
    return "・".join(parts)


def codex_update_status(screen, tool):
    """CLI自身の更新出力を拾う。再起動後の古い更新履歴は無視する。"""
    if tool != "codex":
        return None
    starts = list(re.finditer(r"^Updating Codex via `", screen, re.M))
    if not starts:
        return None
    output = screen[starts[-1].start() :]
    if re.search(r"^\s*│?\s*>_ OpenAI Codex\b", output, re.M):
        return None
    if "Update ran successfully! Please restart Codex." in output:
        return {
            "state": "restart",
            "label": "更新完了・再起動待ち",
            "message": "Codexの更新が完了しました。再起動すると同じ会話を再開できます。",
            "detail": "",
        }
    if "[セッションが終了しました]" in output:
        return {
            "state": "stopped",
            "label": "更新処理が終了",
            "message": "Codexの更新処理が終了しました。ターミナルで結果を確認してください。",
            "detail": "",
        }
    progress = [line.strip() for line in output.splitlines() if line.startswith("==>")]
    return {
        "state": "updating",
        "label": "Codexを更新中",
        "message": "Codex本体を更新しています。完了するまでメッセージには応答できません。",
        "detail": progress[-1].removeprefix("==> ") if progress else "",
    }


def session_update_status(name, tool):
    if tool != "codex":
        return None
    try:
        return codex_update_status(capture_session(name), tool)
    except RuntimeError:
        return None


def session_running(name, tool=None):
    """TUI がまだ処理中かを返す。"""
    try:
        screen = tmux_run("capture-pane", "-p", "-J", "-S", "-24", "-t", name)
    except Exception:
        return False
    return screen.returncode == 0 and screen_is_running(screen.stdout, tool)


# 選択プロンプト行。Claude Code 2.1.257 で文言が「Enter selection(s) …
# [1-N]」から「Select with numbers [1-N]」へ変わったため、新旧どちらにも
# 一致させる。複数選択は旧版が「selections」の s、新版が番号の後ろに続く
# 「(comma- or space-separated for several)」で見分ける。
SELECTION_PROMPT = (
    r"Enter selection(?P<old_multi>s)?\b[^\[]*\[1-(?P<old_count>\d+)\]"
    r"|Select with numbers \[1-(?P<count>\d+)\]"
    r"(?P<multi> \(comma-)?"
)


FULL_SELECTION_PROMPT = (
    r"Select with numbers \[1-\d+\]"
    r"(?:(?: or up / down arrow keys)?\. Then"
    r"| \(comma- or space- ?separated for several\)\. Then Space to toggle,)"
    r" Enter to submit or Escape to cancel:"
)


def match_selection_prompt(line):
    """選択プロンプト行なら (複数選択か, 選択肢数) を返す。違えば None。"""
    match = re.search(SELECTION_PROMPT, line)
    if match is None:
        return None
    if match.group("count") is not None:
        return bool(match.group("multi")), int(match.group("count"))
    return bool(match.group("old_multi")), int(match.group("old_count"))


# 番号を選ばずに Enter を押したときなどに、最後の選択肢とプロンプトの間へ
# 差し込まれる案内。選択肢の折り返しではないので、ラベルに含めない。
SELECTION_NOTICE = (
    r"""(?:(?:Nothing was chosen\.|"[^"]*" isn't an option\.)"""
    r""" Enter (?:a number|numbers) between 1 and \d+"""
    r"""(?:, comma- or space- ?separated)?\.\s*)+"""
)


def drop_selection_notice(wrapped):
    """最後の選択肢に続く行から、選び直しを促す案内の行を除く。"""
    for index in range(len(wrapped)):
        if re.fullmatch(SELECTION_NOTICE, " ".join(wrapped[index:])):
            return wrapped[:index]
    return wrapped


def is_tab_bar(line):
    """複数質問のタブバー行（← ☐ タブ名  ✔ Submit →）か。"""
    return "✔ Submit" in line or (line.startswith("←") and "→" in line)


def is_key_hint_text(text):
    """「tab to amend · … · esc to cancel」のようなキー案内だけの文字列か。

    大文字・小文字や並ぶ項目は版によって変わるため、項目ごとの形で見分ける。
    """
    hints = [hint.strip() for hint in text.lower().split("·")]
    return all(
        re.fullmatch(r"[!-~↑↓←→]+(?: [!-~])? to [a-z' -]{1,40}", hint) for hint in hints
    ) and any(
        hint in {"enter to confirm", "esc to cancel", "escape to cancel"}
        for hint in hints
    )


def is_key_hint_footer(rows):
    """残りの行が、折り返されたキー案内だけでできているか。

    案内として完成した後に「·」で始まらない行が続けば、別の文章とみなす。
    """
    # 案内は数行に収まる。長い会話の全履歴を渡されても無駄に調べない。
    if len(rows) > 8:
        return False
    for end in range(1, len(rows) + 1):
        text = " ".join(rows[:end]).lower()
        if is_key_hint_text(text):
            if end == len(rows):
                return True
            # 「to report unwanted prompt」は途中で切れても案内の形になる。
            report_continues = re.search(
                r"to report(?: unwanted)?$", text
            ) and re.match(r"(?:unwanted|prompt)\b", rows[end].lower())
            if not rows[end].startswith("·") and not report_continues:
                return False
    return False


def dialog_is_foreground(lines, prompt_index):
    """プロンプト行が画面最下部にあるか（＝実際に入力待ちのダイアログか）。

    会話に引用された「Select with numbers [1-N]」等のテキストは、下に本文や
    入力欄・フッターが続くので、これで本物と区別できる。本物のダイアログの
    下は空行かキー案内（「Enter to confirm · Esc to cancel」等。幅が狭いと
    途中で折り返される）、折り返されたプロンプト末尾（「Then Enter to submit
    or Escape to cancel:」等）だけ。
    """
    rows = [line.strip() for line in lines[prompt_index + 1 :] if line.strip()]
    # 幅が狭いと「… Escape to」「cancel:」のように分かれるので、先につなぐ。
    # 別のダイアログを巻き込まないよう、選択プロンプトの定型文になる場合に限る。
    prompt = lines[prompt_index].strip()
    for index, text in enumerate(rows[:6]):
        if prompt.endswith(":"):
            break
        prompt += " " + text
        if re.fullmatch(FULL_SELECTION_PROMPT, prompt):
            rows = rows[index + 1 :]
            break
    for index, text in enumerate(rows):
        if is_key_hint_footer(rows[index:]):
            return True
        if not any(
            marker in text
            for marker in (
                "Enter to confirm",
                "Esc to cancel",
                "Escape to cancel",
                "Enter to submit",
                "Space to toggle",
                "bare Enter for defaults",
                "up / down arrow keys",
            )
        ):
            return False
    return True


def parse_confirm_screen(lines):
    """複数質問の AskUserQuestion 最後にある y/n 確認画面を拾う。

    回答レビュー画面はこの形で、数字でなく y/n キーを待っている:

        Ready to submit your answers?
        y. Submit answers
        n. Cancel
        Enter y/n:
    """
    prompt_index = next(
        (
            i
            for i in range(len(lines) - 1, -1, -1)
            if lines[i].strip().startswith("Enter y/n")
        ),
        None,
    )
    if prompt_index is None or not dialog_is_foreground(lines, prompt_index):
        return None
    choices = []
    for row in range(max(0, prompt_index - 6), prompt_index):
        match = re.match(r"^([yn])\.\s+(.+)$", lines[row].strip())
        if match:
            choices.append(
                {
                    "number": match.group(1),
                    "label": match.group(2).strip(),
                    "description": "",
                }
            )
    if len(choices) != 2:
        return None
    question = next(
        (
            lines[row].strip()
            for row in range(prompt_index - 1, -1, -1)
            if lines[row].strip().endswith("?")
            and not re.match(r"^[yn]\.", lines[row].strip())
        ),
        "Ready to submit your answers?",
    )
    return {"question": question, "choices": choices, "multi": False}


def permission_text_above_choices(lines, row):
    """許可確認なら、見出しから選択肢の直上までの全文を返す。違えば空文字。

    何を許可するかを隠さないよう、本文中の空行も越えて見出しを探す。見出しは
    「Waiting…」の直後に出るので、コマンド本文にある同じ文字列とはそれで区別
    する。行頭の「>」は引用記号かリダイレクトか見分けられないので残す。
    """
    texts = [line.strip() for line in lines[: row + 1] if line.strip()]
    # 許可確認の問いは引用記号なしで出る。「> 」付きは AskUserQuestion の質問。
    if (
        not texts
        or texts[-1].startswith(">")
        or "Do you want to " not in " ".join(texts[-4:]) + " "
    ):
        return ""
    headers = [
        index
        for index, text in enumerate(texts)
        if text.startswith("Permission Required:")
    ]
    if not headers:
        return ""
    after_waiting = [i for i in headers if i and texts[i - 1] == "Waiting…"]
    # 目印がなければ、許可の対象が欠けないよう一番上の見出しから見せる。
    block = texts[after_waiting[-1] if after_waiting else headers[0] :]
    # 回答済みの許可確認の下に別の質問が出ている場合は、許可確認ではない。
    # コマンド本文にも「☐」はあり得るので、選択プロンプトより下だけを見る。
    answered = False
    for text in block:
        if answered and (is_tab_bar(text) or text.startswith("☐")):
            return ""
        answered = answered or re.match(SELECTION_PROMPT, text) is not None
    return " ".join(block)


def question_text_above_choices(lines, row):
    """選択肢の直上から質問文を取り出し、端末用の引用記号を除く。"""
    while row >= 0 and not lines[row].strip():
        row -= 1
    permission = permission_text_above_choices(lines, row)
    if permission:
        return permission
    question_lines = []
    # 新しい表示では質問の各行が「> 」で始まる。この連続ブロック自体が
    # 境界なので、長い質問も省略せず拾い、上のヘッダーや会話を含めない。
    if row >= 0 and re.match(r"^>(?:\s|$)", lines[row].strip()):
        while row >= 0:
            match = re.match(r"^>(?:\s(.*)|$)", lines[row].strip())
            if match is None:
                break
            question_lines.insert(0, (match.group(1) or "").strip())
            row -= 1
        return " ".join(line for line in question_lines if line)

    bounded = False
    while row >= 0 and lines[row].strip():
        line = lines[row].strip()
        if is_tab_bar(line):
            bounded = True
            break
        if "☐" in line:
            question_lines.insert(0, line.rsplit("☐", 1)[1].strip())
            bounded = True
            break
        if not line.startswith("[Screen Reader Mode"):
            question_lines.insert(0, line)
        row -= 1
    # マーカーのない旧表示では、直前の会話を際限なく巻き込まない。
    if not bounded:
        question_lines = question_lines[-4:]
    return " ".join(line for line in question_lines if line)


def parse_custom_answer_screen(lines):
    """Other 選択後の自由入力待ち画面を拾う。"""
    prompt_index = next(
        (
            i
            for i in range(len(lines) - 1, -1, -1)
            if re.search(
                r"Enter text for option \d+ \((.+)\), or Escape for the list:",
                lines[i],
            )
        ),
        None,
    )
    if prompt_index is None or not dialog_is_foreground(lines, prompt_index):
        return None
    match = re.search(
        r"Enter text for option \d+ \((.+)\), or Escape for the list:",
        lines[prompt_index],
    )
    label = match.group(1).strip()
    # 自由入力画面にも直前の選択肢は残る。1番の選択肢より上にある質問文を
    # 一緒に返し、「何についての Other か」がチャット画面でも分かるようにする。
    first_choice = next(
        (
            i
            for i in range(prompt_index - 1, -1, -1)
            if re.match(r"^1\.\s+", lines[i].strip())
        ),
        None,
    )
    question = (
        question_text_above_choices(lines, first_choice - 1)
        if first_choice is not None
        else ""
    )
    custom_prompt = f"{label} の内容を入力してください"
    return {
        "question": question or custom_prompt,
        "choices": [],
        "multi": False,
        "custom": True,
        "custom_prompt": custom_prompt,
    }


def parse_question_screen(screen):
    """選択プロンプト画面から {question, choices} を組み立てる。失敗時は None。

    AskUserQuestion の tool_use は回答されるまでログに書かれないため、
    選択肢は画面から拾うしかない。画面はこの形をしている:

        <質問文（折り返しあり）>
        1. ラベル — 説明（折り返しあり）
        ...
        N. Chat about this
        Select with numbers [1-N]. Then Enter to submit or Escape to cancel:

    複数選択（multiSelect）の質問はプロンプトだけが違い、カンマ/スペース
    区切りで複数の番号を送って Enter で確定する:

        Select with numbers [1-N] (comma- or space-separated for several).
        Then Space to toggle, Enter to submit or Escape to cancel:

    2.1.257 より前は「Enter selection(s) … [1-N]」だった。resume した古い
    バージョンが残っている環境のため、旧文言も引き続き受け付ける。
    """
    lines = screen.splitlines()
    custom = parse_custom_answer_screen(lines)
    if custom is not None:
        return custom
    # 引用されたダイアログ風テキストが画面上部に残ることがあるため、
    # 下から探して最下部にあるものだけを本物として扱う。
    prompt_index = next(
        (i for i in range(len(lines) - 1, -1, -1) if match_selection_prompt(lines[i])),
        None,
    )
    if prompt_index is None:
        return parse_confirm_screen(lines)
    if not dialog_is_foreground(lines, prompt_index):
        return parse_confirm_screen(lines)
    # 幅が狭いと複数選択の目印が次の行へ折り返されるので、つないで判定する。
    multi, count = match_selection_prompt(
        " ".join(line.strip() for line in lines[prompt_index : prompt_index + 4])
    )
    # 下から上へ、N. → 1. の順に選択肢を拾う。番号行に挟まれた行は折り返し。
    choices, wrapped = [], []
    expected = count
    row = prompt_index - 1
    while row >= 0 and expected >= 1:
        line = lines[row].strip()
        numbered = re.match(rf"^{expected}\.\s+(.*)$", line)
        if numbered:
            if expected == count:
                wrapped = drop_selection_notice(wrapped)
            text = " ".join([numbered.group(1).strip()] + wrapped).strip()
            label, _, description = text.partition(" — ")
            choices.append(
                {
                    "number": expected,
                    "label": label.strip(),
                    "description": description.strip(),
                }
            )
            wrapped = []
            expected -= 1
        elif line:
            wrapped.insert(0, line)
        else:
            wrapped = []
        row -= 1
    if expected != 0:
        return None
    choices.reverse()
    question = question_text_above_choices(lines, row)
    return {"question": question, "choices": choices, "multi": multi}


def parse_codex_question_screen(screen):
    """Codex TUIの選択画面を {question, choices} に変換する。

    Browser権限確認などは次の形式で表示される。説明は次行へ折り返すことがある。

        Field 1/1
        Allow Browser use to use full CDP access on http://localhost:3005

        › 1. Allow         Run the tool and continue.
          2. Always allow  Run the tool and remember this choice for future tool
                           calls.
          3. Cancel        Cancel this tool call
        enter to submit | esc to cancel
    """
    lines = screen.splitlines()
    prompt_index = next(
        (
            i
            for i in range(len(lines) - 1, -1, -1)
            if "enter to submit" in lines[i].lower()
            or re.search(r"\benter to select\b", lines[i], re.I)
            or re.search(r"\benter continue\b.*\besc skip\b", lines[i], re.I)
        ),
        None,
    )
    if prompt_index is None:
        return None
    # 会話中に表示された過去の選択画面ではなく、現在フォアグラウンドで
    # 入力を待っているダイアログだけを扱う。
    if any(line.strip() for line in lines[prompt_index + 1 :]):
        return None

    field_index = next(
        (
            i
            for i in range(prompt_index - 1, -1, -1)
            if re.fullmatch(r"Field\s+\d+/\d+", lines[i].strip(), re.I)
        ),
        None,
    )
    scan_start = (
        field_index + 1 if field_index is not None else max(0, prompt_index - 30)
    )
    if field_index is None:
        # App connector のサインイン画面には Field 行がない。直前の Calling
        # 表示を質問へ混ぜないよう、最後のイベント行より後をダイアログとする。
        event_index = next(
            (
                i
                for i in range(prompt_index - 1, scan_start - 1, -1)
                if re.match(r"^\s*•\s+(?:Calling|Called|Opened)\b", lines[i], re.I)
            ),
            None,
        )
        if event_index is not None:
            scan_start = event_index + 1
        update_index = next(
            (
                i
                for i in range(prompt_index - 1, scan_start - 1, -1)
                if lines[i].strip().startswith("Update available")
            ),
            None,
        )
        if update_index is not None:
            scan_start = update_index
    choices = []
    current = None
    first_choice = None
    for row in range(scan_start, prompt_index):
        line = lines[row].strip()
        match = re.match(r"^[›>▸]?\s*(\d+)\.\s+(.+)$", line)
        if match:
            remainder = match.group(2).strip()
            fields = re.split(r"\s{2,}", remainder, maxsplit=1)
            current = {
                "number": int(match.group(1)),
                "label": fields[0].strip(),
                "description": fields[1].strip() if len(fields) > 1 else "",
            }
            choices.append(current)
            if first_choice is None:
                first_choice = row
        elif current and line:
            current["description"] = " ".join(
                part for part in (current["description"], line) if part
            )
    if not choices or first_choice is None:
        return None

    question_lines = [
        line.strip() for line in lines[scan_start:first_choice] if line.strip()
    ]
    if not question_lines:
        return None
    return {
        "question": " ".join(question_lines),
        "choices": choices,
        "multi": False,
    }


def pending_question(name, tool):
    """選択待ちなら {question, choices} を返す。それ以外は None。

    AskUserQuestion で止まった TUI は数字入力を待っており、通常のテキスト
    送信には反応しない。ログには回答後まで痕跡が残らないため、画面で判定する。
    """
    if tool not in {"claude", "codex"}:
        return None
    try:
        screen = tmux_run("capture-pane", "-p", "-J", "-S", "-40", "-t", name)
    except Exception:
        return None
    if screen.returncode != 0:
        return None
    # Claude Code の権限確認では、直前の「Waiting…」が画面に残ったまま
    # 選択ダイアログへ遷移することがある。最下部に本物のダイアログがあれば
    # スピナー判定より優先する。引用されたダイアログは各 parser の
    # foreground 判定で除外される。
    question = (
        parse_codex_question_screen(screen.stdout)
        if tool == "codex"
        else parse_question_screen(screen.stdout)
    )
    if question is not None:
        return question
    if screen_is_running(screen.stdout, tool):
        return None
    return None


def parse_shell_auth_screen(screen):
    """実行中の GitHub CLI デバイス認証案内を Markdown へ変換する。"""
    matches = list(
        re.finditer(
            r"First copy your one-time code:\s*([A-Z0-9-]+).*?"
            r"Open this URL to continue in your web browser:\s*"
            r"(https://github\.com/login/device)",
            screen,
            re.S,
        )
    )
    if not matches:
        return ""
    match = matches[-1]
    if "Authentication complete" in screen[match.end() :]:
        return ""
    code, url = match.groups()
    return (
        "**GitHub認証待ちです**\n\n"
        f"ワンタイムコード: `{code}`\n\n"
        f"[GitHubの認証ページを開く]({url})"
    )


def pending_shell_auth(name, tool):
    """tmux画面にだけ出ている実行中の認証案内を返す。"""
    if tool not in {"claude", "codex"}:
        return ""
    try:
        screen = tmux_run("capture-pane", "-p", "-J", "-S", "-40", "-t", name)
    except Exception:
        return ""
    return parse_shell_auth_screen(screen.stdout) if screen.returncode == 0 else ""


def log_activity(path, tool):
    """会話ログから、いま動いているツールなどの短いラベルを返す。"""
    completed = set()
    for item in read_json_lines_reverse(path, max_lines=40):
        if tool == "codex":
            payload = item.get("payload") or {}
            kind = payload.get("type")
            if item.get("type") == "event_msg" and kind in {
                "task_started",
                "task_complete",
                "turn_aborted",
            }:
                break
            if item.get("type") == "response_item":
                if kind in {"function_call_output", "custom_tool_call_output"}:
                    completed.add(payload.get("call_id"))
                    continue
                if kind in {"function_call", "custom_tool_call"}:
                    if payload.get("call_id") in completed:
                        continue
                    name = (payload.get("name") or "").split(".")[-1]
                    if name in {"exec_command", "shell_command", "shell"}:
                        command = _codex_command(payload.get("arguments") or "{}")
                        return " ".join(command.split())[:90] or "コマンドを実行中"
                    if name == "apply_patch":
                        return "ファイルを編集中"
                    if name in {"exec", "parallel", ""}:
                        return "ツールを実行中"
                    return tool_use_label(name, {})
                if kind == "reasoning":
                    break
        elif tool == "claude":
            content = (item.get("message") or {}).get("content", [])
            if isinstance(content, list):
                for part in reversed(content):
                    if part.get("type") == "tool_result":
                        completed.add(part.get("tool_use_id"))
                    elif part.get("type") == "tool_use":
                        if part.get("id") not in completed:
                            return tool_use_label(
                                part.get("name", ""), part.get("input")
                            )
                    elif part.get("type") in {"text", "thinking"}:
                        return "考え中"
        if user_message_entry(item, tool):
            return "考え中"
        if assistant_message_text(item, tool):
            return "考え中"
    return "考え中"


def session_activity(name, path, tool):
    """実行中なら、いま動いているツールなどを短く返す。空文字ならアイドル。"""
    if not session_running(name, tool):
        return ""
    return log_activity(path, tool)


def wait_classifier_context(path, tool, background_work=""):
    """分類用に、直近の会話（依頼主の指示を含む数往復）を返す。

    最後の発言だけだと「待機していて」等の依頼主の指示が落ちて、
    スケジュール待ちのセッションを要対応と誤判定する。
    最後の発言がユーザー側なら分類対象がないので空を返す。
    """
    messages = session_messages(path, tool, limit=8)
    if not messages or messages[-1]["role"] != "assistant":
        return ""
    labels = {"user": "依頼主", "assistant": "アシスタント"}
    lines = []
    for index, item in enumerate(messages):
        # サブエージェントの完了通知や他セッションからの報告は user 扱いで記録されるが、
        # 依頼主の発言ではない。混ぜると依頼主とのやり取りに見えて要対応に倒れる。
        if item.get("origin"):
            lines.append(
                f"── {item['origin']}（依頼主ではない） ──\n{item['text'][-500:]}"
            )
            continue
        if item["role"] == "user" and re.match(
            r"\s*<(?:task-notification|agent-message)\b", item["text"]
        ):
            text = re.sub(r"<[^>]+>", " ", item["text"])
            lines.append(
                f"── システム通知（依頼主ではない） ──\n{' '.join(text.split())[-400:]}"
            )
            continue
        # 判定の主対象である最後の発言は厚めに、それ以前は文脈用に短く残す
        budget = 3000 if index == len(messages) - 1 else 500
        lines.append(f"── {labels[item['role']]} ──\n{item['text'][-budget:]}")
    lines.append(
        "── 画面の状態 ──\n"
        + (
            f"裏で実行中: {background_work}"
            if background_work
            else "裏で実行中の処理はない"
        )
    )
    return "\n".join(lines)


WAIT_CLASS_PROMPT = """以下はAIコーディングセッションの直近のやり取りで、最後はアシスタント発言。
セッションは入力欄で止まっている。いま誰が次に動く番かを判定せよ。

status は次の4つのどれか:
- 要対応: 依頼主が何かを決める・答える・実行する必要がある。質問・確認・選択肢の提示、
  「〜してよいか」「〜をお願いします」「! で〜を実行して」等の依頼、承認やログイン操作の依頼。
  提案や調査結果で止まっていて、依頼主が進め方を決めないと先へ進めない場合も含む。
- 作業中: アシスタント自身がまだ作業を続けている。裏でシェル・サブエージェント・集計が
  実行中で、終わったら報告すると言っている等。
- 他者待ち: 第三者のレビュー・返信・CI・デプロイ・指定時刻やスケジュール起動など、
  依頼主以外の外部イベントを待っている（監視・定期確認中を含む）。
- 完了: 作業完了・結果の報告だけで、依頼主に何も求めていない。

判定の注意:
- 依頼主の直前の指示（「監視しといて」「待機して」「〜時にやる」等）を踏まえる。
- 外部イベント待ちや完了報告に添えた「必要なら教えて」程度の補足は要対応にしない。
- 「画面の状態」に裏で実行中の処理があり、最後の発言がその結果待ちなら作業中。

ask は status が要対応のときだけ、依頼主が決めること・やることを40字以内の1文で書く。
PR・issue番号や対象名を具体的に入れ、「〜するか」「〜を実行」の形にする。それ以外は空文字。

出力はJSON1行のみ: {"status": "...", "ask": "..."}
---
"""


def parse_wait_classifier(answer):
    """分類モデルの出力から (status, ask) を取り出す。

    JSON の末尾が壊れて返ることがある（`"ask": "…", "}` など）ので、
    パースに失敗したら項目ごとに正規表現で拾い、それも無ければ語で拾う。
    """
    status = ask = ""
    match = re.search(r"\{.*\}", answer, re.S)
    data = None
    if match:
        try:
            data = json.loads(match.group(0))
        except ValueError:
            data = None
    if isinstance(data, dict):
        status = str(data.get("status") or "")
        ask = str(data.get("ask") or "")
    else:
        found = re.search(r'"status"\s*:\s*"([^"]*)"', answer)
        status = found.group(1) if found else ""
        found = re.search(r'"ask"\s*:\s*"((?:[^"\\]|\\.)*)"', answer)
        if found:
            try:
                ask = json.loads('"' + found.group(1) + '"')
            except ValueError:
                ask = found.group(1)
    if status not in WAIT_CLASS_LABELS:
        status = next((name for name in WAIT_CLASS_LABELS if name in answer), "")
        ask = ""
    ask = ask.strip() if status == "要対応" else ""
    return status, ask[:120]


def run_wait_classifier(path, tool, key, background_work=""):
    """最終発言を分類してキャッシュに入れる（バックグラウンド実行）。"""
    label = ask = ""
    try:
        text = wait_classifier_context(path, tool, background_work)
        if text:
            # cwd をホーム外にして、-p のログが「最近の会話を再開」に混ざらないようにする
            result = subprocess.run(
                [
                    CLAUDE_BIN,
                    "-p",
                    "--model",
                    WAIT_CLASS_MODEL,
                    WAIT_CLASS_PROMPT + text,
                ],
                capture_output=True,
                text=True,
                timeout=120,
                cwd="/tmp",
            )
            answer = result.stdout.strip() if result.returncode == 0 else ""
            label, ask = parse_wait_classifier(answer)
    except (OSError, subprocess.SubprocessError):
        pass
    with WAIT_CLASS_LOCK:
        WAIT_CLASS_CACHE[path] = {
            "key": key,
            "label": label,
            "ask": ask,
            "retry": 0 if label else time.time() + WAIT_CLASS_RETRY,
        }
        for old in list(WAIT_CLASS_CACHE)[: len(WAIT_CLASS_CACHE) - LOG_META_LIMIT]:
            WAIT_CLASS_CACHE.pop(old, None)
        WAIT_CLASS_PENDING.discard(path)


def wait_class_key(path, tool, background_work=""):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime, stat.st_size, tool, background_work)


def classify_wait(path, tool, background_work=""):
    """返事待ちセッションのラベルを返す。未分類の間は空文字。

    分類には数秒かかるため、この関数は待たずに裏へ投げて即返す。
    結果は次回以降のポーリングで反映される。
    """
    if not path:
        return ""
    key = wait_class_key(path, tool, background_work)
    if key is None:
        return ""
    with WAIT_CLASS_LOCK:
        cached = WAIT_CLASS_CACHE.get(path)
        if cached and cached["key"] == key:
            if cached["label"] or not cached["retry"] or time.time() < cached["retry"]:
                return cached["label"]
        if path in WAIT_CLASS_PENDING:
            return cached["label"] if cached else ""
        WAIT_CLASS_PENDING.add(path)
    threading.Thread(
        target=run_wait_classifier,
        args=(path, tool, key, background_work),
        daemon=True,
    ).start()
    return cached["label"] if cached else ""


def wait_class_ask(path):
    """要対応の会話について、依頼主が決めること（分類時に取ったもの）を返す。"""
    with WAIT_CLASS_LOCK:
        cached = WAIT_CLASS_CACHE.get(path) or {}
    return cached.get("ask", "")


def _log_stamp(path):
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    return f"{stat.st_mtime}:{stat.st_size}"


def load_decision_dismissed():
    try:
        with open(DECISION_DISMISS_PATH, encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def decision_dismissed(path):
    """判断待ち一覧で「済」にしたあと、会話が進んでいなければ真。"""
    if not path:
        return False
    with DECISION_DISMISS_LOCK:
        stamp = load_decision_dismissed().get(path)
    return bool(stamp) and stamp == _log_stamp(path)


def dismiss_decision(path):
    """いまの会話の状態を「済」として記録する。古い記録は消えた会話から掃除する。"""
    stamp = _log_stamp(path)
    if not stamp:
        raise ValueError("会話ログが見つかりません")
    with DECISION_DISMISS_LOCK:
        data = {
            key: value
            for key, value in load_decision_dismissed().items()
            if os.path.exists(key)
        }
        data[path] = stamp
        os.makedirs(os.path.dirname(DECISION_DISMISS_PATH), exist_ok=True)
        tmp = DECISION_DISMISS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as target:
            json.dump(data, target, ensure_ascii=False)
        os.replace(tmp, DECISION_DISMISS_PATH)


def decision_summary(item, status_class):
    """判断待ち一覧に出す1行。選択待ちは質問文、要対応は分類時に取った内容。"""
    if status_class == "ask":
        question = pending_question(item["name"], item["tool"]) or {}
        return " ".join(str(question.get("question") or "").split())[:160]
    if status_class == "need":
        return wait_class_ask(item.get("log_path"))
    return ""


def sidebar_status(item):
    """サイドバーに出す状態ラベルと css クラスを返す。"""
    update = item.get("cli_update")
    if update:
        return update["label"], "run" if update["state"] == "updating" else "need"
    if item.get("running"):
        text = "考え中"
        if item.get("log_path"):
            text = (
                session_activity(item["name"], item["log_path"], item["tool"]) or text
            )
        if len(text) > 24:
            text = text[:24] + "…"
        return text, "run"
    if pending_question(item["name"], item["tool"]):
        return "選択待ち", "ask"
    if item.get("background"):
        return item["background"], "watch"
    background_work = item.get("background_work", "")
    # サブエージェントが裏で動いている間は、終わると本体が自動で再開する。
    # 依頼主の番ではないので、LLM に聞かずに作業中とする。
    if "サブエージェント" in background_work:
        return "作業中", "watch"
    label = classify_wait(item.get("log_path"), item["tool"], background_work)
    if label == "要対応":
        if decision_dismissed(item.get("log_path")):
            return "対応済み", "done"
        return "要対応", "need"
    if label == "作業中":
        return "作業中", "watch"
    if label == "他者待ち":
        return "他者待ち", "blocked"
    if label == "完了":
        return "完了", "done"
    return "返事待ち", "wait"


# 直近に判定できた状態と「決めること」。一覧を取得できない間はこれを使う
LAST_SIDEBAR_STATES = {}
LAST_SIDEBAR_STATES_MAX = 500


def sidebar_states(items, list_error=""):
    """({セッション名: (状態ラベル, cssクラス, 決めること)}, 取得失敗の説明) を返す。

    一覧を取得できないときは tmux に聞き直さない。応答しない tmux を
    セッションの数だけ待つと、前回の一覧も失敗の知らせも届かなくなる。
    """
    states = {}
    timeouts = tmux_timeouts()
    for item in items:
        if list_error:
            break
        text, status_class = sidebar_status(item)
        decision = decision_summary(item, status_class)
        states[item["name"]] = (text, status_class, decision)
        # 判定中に tmux が応答しなくなったら、残りを待たずに打ち切る。
        list_error = SESSION_CACHE["error"]
        if tmux_timeouts() != timeouts:
            list_error = "tmux の応答がありません"
    if list_error:
        # 途中までの判定は失敗中の値かもしれないので使わない。
        unknown = ("状態不明", "blocked", "")
        return {
            item["name"]: LAST_SIDEBAR_STATES.get(item["name"], unknown)
            for item in items
        }, list_error
    # 並行する取得が判定した分を消さないよう、置き換えずに足す。
    # 終了したセッションの分が溜まり続けないよう、古いものから捨てる。
    LAST_SIDEBAR_STATES.update(states)
    for name in list(LAST_SIDEBAR_STATES)[:-LAST_SIDEBAR_STATES_MAX]:
        LAST_SIDEBAR_STATES.pop(name, None)
    return states, ""


def session_transcript(messages, tool):
    labels = {"user": "あなた", "assistant": tool, "tool": "ツール"}
    return "\n\n".join(
        f"── {item.get('origin') or labels[item['role']]} ──\n{item['text']}"
        for item in messages
    )


def session_summary(path, tool):
    for item in read_json_lines(path, 120):
        text = user_summary_text(item, tool)
        if text:
            return text[:70]
    return ""


def read_json_lines_reverse(path, max_lines=500, max_bytes=8 * 1024 * 1024):
    """JSONL を末尾から1行ずつ返す。

    呼び出し側が読むのをやめれば、それより前は読まない。会話ログは数百MBに
    達するので、上限いっぱいまで先に読み込むとメモリと時間を使い切る。
    """
    for line in _lines_reverse(path, max_lines, max_bytes):
        try:
            yield json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue


def _lines_reverse(path, max_lines, max_bytes):
    try:
        with open(path, "rb") as source:
            position = source.seek(0, os.SEEK_END)
            # 先頭がまだ見つかっていない行の断片（後ろのものから順に積む）。
            # 長い行でも、つなぐのは先頭が見つかったときの1回だけにする。
            pending = []
            lines = 0
            total = 0
            while position > 0 and total < max_bytes:
                size = min(65536, position)
                position -= size
                source.seek(position)
                head, *complete = source.read(size).split(b"\n")
                total += size
                if complete:
                    pending.append(complete.pop())
                    complete.append(b"".join(reversed(pending)))
                    pending = []
                    for line in reversed(complete):
                        if not line.strip():
                            continue
                        yield line
                        lines += 1
                        if lines >= max_lines:
                            return
                pending.append(head)
            if position > 0:
                # 上限で止めた。残りが行の途中なら返さない。
                source.seek(position - 1)
                if source.read(1) != b"\n":
                    return
            if pending:
                yield b"".join(reversed(pending))
    except OSError:
        return


def session_last_message(path, tool):
    # 直近のユーザー発言はたいてい末尾数十行に見つかる。まず浅く読み、
    # 見つからないときだけ深追いする。
    for max_lines in (60, 500):
        for item in read_json_lines_reverse(path, max_lines=max_lines):
            text = user_summary_text(item, tool)
            if text:
                return text[:140]
    return ""


def parse_timestamp(value):
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0.0


def session_model(path, tool):
    """ログ末尾から実際に動いているモデルを (名前, 記録時刻) で返す。"""
    for max_lines in (80, 600):
        for item in read_json_lines_reverse(path, max_lines=max_lines):
            if tool == "codex":
                if item.get("type") == "turn_context":
                    model = item.get("payload", {}).get("model", "")
                    if model:
                        return model, parse_timestamp(item.get("timestamp", ""))
                continue
            if item.get("type") != "assistant" or item.get("isSidechain"):
                continue
            # エラー時の合成レスポンスは model が "<synthetic>" になる。
            model = (item.get("message") or {}).get("model", "")
            if model and not model.startswith("<"):
                return model, parse_timestamp(item.get("timestamp", ""))
    return "", 0.0


def session_context(path, tool):
    """ログ末尾から現在のコンテキスト使用率(%)を返す。不明なら None。

    claude は直近 assistant レコードの usage 合計（入力 + キャッシュ + 出力）が
    そのターン終了時点のコンテキスト量。codex は token_count イベントに
    直近リクエストの合計とウィンドウサイズがそのまま入っている。
    """
    for max_lines in (80, 600):
        for item in read_json_lines_reverse(path, max_lines=max_lines):
            if tool == "codex":
                if item.get("type") != "event_msg":
                    continue
                payload = item.get("payload") or {}
                if payload.get("type") != "token_count":
                    continue
                info = payload.get("info") or {}
                window = info.get("model_context_window") or 0
                used = (info.get("last_token_usage") or {}).get("total_tokens", 0)
                if window and used:
                    return min(100, round(used * 100 / window))
                continue
            if item.get("type") != "assistant" or item.get("isSidechain"):
                continue
            message = item.get("message") or {}
            usage = message.get("usage") or {}
            used = sum(
                usage.get(key) or 0
                for key in (
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                    "output_tokens",
                )
            )
            # エラー時の合成レスポンス（model が "<synthetic>"）は usage が空
            if not used or message.get("model", "").startswith("<"):
                continue
            window = claude_context_window(message.get("model", ""))
            return min(100, round(used * 100 / window))
    return None


def claude_context_window(model):
    """モデル名からコンテキストウィンドウを推定する。

    Claude 5 ファミリー（fable/mythos/opus-5/sonnet-5）と Opus/Sonnet 4.6 以降は
    1M トークン。Haiku と旧世代（4.5 以前）は 200k。
    """
    if "[1m]" in model:
        return 1_000_000
    if re.search(r"claude-(fable|mythos|opus|sonnet)-\d+(?:-\d+)*$", model):
        return 1_000_000
    match = re.search(r"claude-(?:opus|sonnet)-(\d+)-(\d+)", model)
    if match and (int(match.group(1)), int(match.group(2))) >= (4, 6):
        return 1_000_000
    return 200_000


def short_path(path):
    """ヘッダー表示用に ~/…/親/カレント へ縮める。末尾が切れると何のプロジェクトか分からなくなる。"""
    display = f"~{path[len(HOME) :]}" if path.startswith(HOME) else path
    parts = display.split("/")
    if len(parts) > 3:
        display = "/".join([parts[0], "…", *parts[-2:]])
    return display


def switchable_models(tool):
    """起動後に切り替えられるモデル。どちらも --model 付きの resume 再起動で切り替える。"""
    if tool not in ("claude", "codex"):
        return []
    return [value for value, _ in models_for_tool(tool) if value != "default"]


def model_label(model, tool):
    """表示用にモデル名を短くする（claude-opus-5 → opus-5）。"""
    if tool == "claude":
        model = model.removeprefix("claude-")
        model = re.sub(r"-\d{8}(?=\[|$)", "", model)
    return model


def context_class(pct):
    """使用率に応じた警告色のクラス。70%からオレンジ、90%から赤。"""
    if pct >= 90:
        return " ctx-high"
    if pct >= 70:
        return " ctx-warn"
    return ""


def context_chip(pct):
    """サイドバー用のコンテキスト使用率チップ。不明なら出さない。"""
    if pct is None:
        return ""
    return f'<span class="ctx{context_class(pct)}">{pct}%</span>'


def context_badge_html(pct):
    """ヘッダー用のバッジ。不明でも要素は出しておき、ポーリングJSの更新先にする。"""
    if pct is None:
        return '<span class="ctx" id="ctx" hidden></span>'
    return (
        f'<span class="ctx{context_class(pct)}" id="ctx" '
        f'title="コンテキスト使用率">{pct}%</span>'
    )


def log_meta(path, tool):
    """ログの要約と最終メッセージを (mtime, size) キーでメモ化して返す。"""
    try:
        stat = os.stat(path)
    except OSError:
        return {
            "summary": "",
            "last_message": "",
            "model": "",
            "model_at": 0.0,
            "context": None,
        }
    key = (stat.st_mtime, stat.st_size, tool)
    with LOG_META_LOCK:
        cached = LOG_META_CACHE.get(path)
        if cached and cached["key"] == key:
            return cached
    model, model_at = session_model(path, tool)
    meta = {
        "key": key,
        "summary": session_summary(path, tool),
        "last_message": session_last_message(path, tool),
        "model": model,
        "model_at": model_at,
        "context": session_context(path, tool),
    }
    with LOG_META_LOCK:
        LOG_META_CACHE[path] = meta
        for old in list(LOG_META_CACHE)[: len(LOG_META_CACHE) - LOG_META_LIMIT]:
            LOG_META_CACHE.pop(old, None)
    return meta


ARTIFACT_CACHE_LOCK = threading.Lock()
ARTIFACT_CACHE = {}  # log_path -> 増分パース状態（読み取り済みオフセットと抽出結果）
GH_CREATE_MARKERS = (b"gh pr create", b"gh issue create")
# コマンド位置の gh pr/issue create のみ対象にする。grep の検索文字列や
# ドキュメント内の言及（引用符の中など）を「実行した」と誤認しないため。
# `SKIP_REVIEW_GATE=1 gh pr create` のようなコマンド単位の環境変数指定も許可する。
GH_CREATE_RE = re.compile(
    r"(?m)(?:^|[;&|(]|\$\()\s*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"gh\s+(pr|issue)\s+create\b"
)
GH_URL_RE = re.compile(r"https://github\.com/[\w.-]+/([\w.-]+)/(pull|issues)/(\d+)")

# PR・issueの状態（open/merged/closed）。チップの色分けに使う。
# gh の呼び出しは数百msかかるため裏スレッドで取得し、結果をURL単位でキャッシュする
GH_BIN = find_bin("gh", CONFIG.get("gh_bin"))
ARTIFACT_STATE_LOCK = threading.Lock()
ARTIFACT_STATE_CACHE = {}  # url -> {"state": "open|merged|closed|''", "checked": ts}
ARTIFACT_STATE_PENDING = set()
ARTIFACT_STATE_TTL = 300  # merged以外は状態が変わりうるので定期的に取り直す


def _fetch_artifact_state(url, number):
    """gh api で PR/issue の状態を取ってキャッシュへ書く（裏スレッド用）。"""
    label = ""
    owner_repo = "/".join(urllib.parse.urlparse(url).path.split("/")[1:3])
    try:
        # PRも issues エンドポイントで引ける。PRのマージ判定は
        # pull_request.merged_at（issueには無いキーなので空になる）
        result = subprocess.run(
            [
                GH_BIN,
                "api",
                f"repos/{owner_repo}/issues/{number}",
                "--jq",
                '.state + " " + (.pull_request.merged_at // "")',
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            state_word, _, merged_at = result.stdout.strip().partition(" ")
            if merged_at:
                label = "merged"
            elif state_word in ("open", "closed"):
                label = state_word
    except (OSError, subprocess.SubprocessError):
        pass
    with ARTIFACT_STATE_LOCK:
        ARTIFACT_STATE_CACHE[url] = {"state": label, "checked": time.time()}
        ARTIFACT_STATE_PENDING.discard(url)


def artifact_state(url, number):
    """PR/issueの現在の状態を返す。取得できるまでは空文字（チップは種別色のまま）。

    mergedは終端状態なので再取得しない。open/closedと取得失敗はTTL経過後に取り直す。
    """
    with ARTIFACT_STATE_LOCK:
        cached = ARTIFACT_STATE_CACHE.get(url)
        if cached and (
            cached["state"] == "merged"
            or time.time() - cached["checked"] < ARTIFACT_STATE_TTL
        ):
            return cached["state"]
        if url in ARTIFACT_STATE_PENDING:
            return cached["state"] if cached else ""
        ARTIFACT_STATE_PENDING.add(url)
    threading.Thread(
        target=_fetch_artifact_state, args=(url, number), daemon=True
    ).start()
    return cached["state"] if cached else ""


def _artifact_add(state, match, kinds):
    kind = "pr" if match.group(2) == "pull" else "issue"
    if kind not in kinds:
        return False
    url = match.group(0)
    state["items"][url] = {
        "kind": kind,
        "repo": match.group(1),
        "number": int(match.group(3)),
        "url": url,
    }
    return True


def _tool_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def _standalone_urls(text):
    """単独行になっているGitHub URLだけ返す。

    gh pr/issue create は作成したURLを単独行で出力する。行の一部に現れるURLは
    PR本文の関連リンクやスクリプト出力の混入なので採用しない。
    """
    for line in text.splitlines():
        match = GH_URL_RE.fullmatch(line.strip())
        if match:
            yield match


def _artifact_scan_claude(state, line):
    """claudeログ1行を見て gh pr/issue create とその結果URLをペアで拾う。"""
    interesting = any(marker in line for marker in GH_CREATE_MARKERS)
    if not interesting and not any(tid.encode() in line for tid in state["pending"]):
        return
    try:
        record = json.loads(line)
    except ValueError:
        return
    content = (record.get("message") or {}).get("content")
    if not isinstance(content, list):
        return
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "tool_use" and part.get("name") == "Bash":
            command = (part.get("input") or {}).get("command") or ""
            kinds = GH_CREATE_RE.findall(command)
            if kinds and part.get("id"):
                state["pending"][part["id"]] = kinds
        elif part.get("type") == "tool_result":
            kinds = state["pending"].pop(part.get("tool_use_id"), None)
            if not kinds:
                continue
            for match in _standalone_urls(_tool_result_text(part.get("content"))):
                _artifact_add(state, match, kinds)


def _codex_command(arguments):
    """function_call の arguments(JSON文字列) から実行コマンド文字列を取り出す。"""
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    command = parsed.get("cmd") or parsed.get("command") or ""
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    return command if isinstance(command, str) else ""


def _codex_output_texts(value, skip_keys=("command", "arguments", "cmd", "input")):
    """payload内の出力系文字列を集める。コマンドのエコーはURL誤検出源なので除く。"""
    if isinstance(value, str):
        yield value
        # functions.execのtext(result)は実行結果をJSON文字列として包む。
        # 前後に実行時間の案内が付くこともあるので、行単位で展開する。
        for line in value.splitlines():
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, (dict, list)):
                yield from _codex_output_texts(parsed, skip_keys)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in skip_keys:
                yield from _codex_output_texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _codex_output_texts(item)


def _codex_exec_commands(source):
    """functions.execの引数オブジェクトから文字列リテラルのcmdを拾う。"""
    string = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"""
    quoted = re.compile(string, re.DOTALL)
    comment = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/")
    command = re.compile(r"""(?:cmd|"cmd"|'cmd')\s*:\s*(""" + string + ")", re.DOTALL)
    tokens = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|" + string + r"|\btools\.exec_command\s*\(\s*\{",
        re.DOTALL,
    )
    for call in tokens.finditer(source):
        if not call[0].startswith("tools.exec_command"):
            continue
        pos, depth = call.end(), 1
        while pos < len(source) and depth:
            skipped = comment.match(source, pos)
            if skipped:
                pos = skipped.end()
                continue
            match = command.match(source, pos) if depth == 1 else None
            if match and (
                pos == call.end()
                or not (source[pos - 1].isalnum() or source[pos - 1] in "_$")
            ):
                literal = match[1]
                try:
                    if literal.startswith("`"):
                        if "${" not in literal:
                            body = (
                                literal[1:-1]
                                .replace("\\`", "`")
                                .replace("'''", "\\'\\'\\'")
                            )
                            yield ast.literal_eval("'''" + body + "\n'''")[:-1]
                    else:
                        yield ast.literal_eval(literal)
                except (ValueError, SyntaxError):
                    pass
                pos = match.end()
                continue
            match = quoted.match(source, pos)
            if match:
                pos = match.end()
                continue
            if source[pos] in "{[":
                depth += 1
            elif source[pos] in "}]":
                depth -= 1
            pos += 1


def _artifact_scan_codex(state, line):
    """codexログ1行を見て gh pr/issue create の実行と後続出力のURLを拾う。

    codexの exec_command は非同期でコマンドの結果が同じレコードに載らないため、
    call_id でのペアリングは使わず「create 実行後、最初に出力へ現れた同種URL」を採用する。
    """
    has_marker = any(marker in line for marker in GH_CREATE_MARKERS)
    has_url = state["kinds"] and (b"/pull/" in line or b"/issues/" in line)
    if not has_marker and not has_url:
        return
    try:
        record = json.loads(line)
    except ValueError:
        return
    payload = record.get("payload") or {}
    kind_type = payload.get("type")
    if kind_type == "function_call":
        command = _codex_command(payload.get("arguments") or "")
        state["kinds"] += GH_CREATE_RE.findall(command)
    elif kind_type == "custom_tool_call" and payload.get("name") == "exec":
        for command in _codex_exec_commands(payload.get("input") or ""):
            state["kinds"] += GH_CREATE_RE.findall(command)
    elif (
        kind_type
        in ("function_call_output", "custom_tool_call_output", "exec_command_end")
        and state["kinds"]
    ):
        for text in _codex_output_texts(payload):
            for match in _standalone_urls(text):
                if _artifact_add(state, match, state["kinds"]):
                    state["kinds"].remove("pr" if match.group(2) == "pull" else "issue")


def session_artifacts(path, tool):
    """セッション中に gh pr/issue create で作成した PR・issue の一覧を返す。

    JSONLは追記専用なので、読み取り済みオフセットを覚えて追記分だけパースする。
    初回のみ全量スキャンになる（大きなログで数秒かかることがある）。
    """
    if not path:
        return []
    with ARTIFACT_CACHE_LOCK:
        state = ARTIFACT_CACHE.get(path)
        if state is None:
            state = {
                "lock": threading.Lock(),
                "pos": 0,
                "pending": {},
                "kinds": [],
                "items": {},
            }
            ARTIFACT_CACHE[path] = state
    scan = _artifact_scan_codex if tool == "codex" else _artifact_scan_claude
    with state["lock"]:
        try:
            size = os.path.getsize(path)
            if size < state["pos"]:
                # truncate等でログが縮んだら最初から読み直す
                state.update({"pos": 0, "pending": {}, "kinds": [], "items": {}})
                size = os.path.getsize(path)
            if size > state["pos"]:
                with open(path, "rb") as fh:
                    fh.seek(state["pos"])
                    for line in fh:
                        if not line.endswith(b"\n"):
                            break  # 書き込み途中の行は次回読む
                        state["pos"] += len(line)
                        scan(state, line)
        except OSError:
            pass
        return [
            dict(item, state=artifact_state(item["url"], item["number"]))
            for item in state["items"].values()
        ]


def artifact_chips(items):
    """サイドバー用のPR/issueチップ（<a>内に入るのでリンクにしない）。

    長寿命セッションでカードが溢れないよう最新5件に絞り、残りは +N で示す。
    """
    if not items:
        return ""
    shown = items[-5:]
    extra = len(items) - len(shown)
    chips = f'<span class="art art-more">+{extra}</span>' if extra else ""
    chips += "".join(
        f'<span class="{_art_class(item)}">{html.escape(item["repo"])}#{item["number"]}</span>'
        for item in shown
    )
    return f'<span class="arts">{chips}</span>'


def _art_class(item):
    """チップのcssクラス。状態が取れていれば状態色が種別色を上書きする。"""
    state = item.get("state") or ""
    return f"art art-{item['kind']}" + (f" art-{state}" if state else "")


def artifact_links(items):
    """ターミナルヘッダー下に出す種別付きリンク。Issueは関連PR経由だけ渡す。"""
    return "".join(
        f'<a class="{_art_class(item)}" target="_blank" rel="noopener" '
        f'href="{html.escape(item["url"])}">'
        f"{'PR' if item['kind'] == 'pr' else 'Issue'} "
        f"{html.escape(item['repo'])}#{item['number']}</a>"
        for item in items
    )


PR_SELECTOR_RE = re.compile(r"(?:https://github\.com/[\w.-]+/[\w.-]+/pull/)?(\d+)/?")
GITHUB_PR_URL_RE = re.compile(
    r"https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)/?"
)
GITHUB_ITEM_URL_RE = re.compile(
    r"https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/"
    r"(?P<kind>issues|pull)/(?P<number>\d+)/?"
)


def github_item_metadata(raw):
    """セッションへ保存してよいIssue / PR情報だけを正規化する。"""
    if not isinstance(raw, dict):
        return {}
    url = str(raw.get("url") or "").strip().rstrip("/")
    match = GITHUB_ITEM_URL_RE.fullmatch(url)
    if not match:
        return {}
    kind = "issue" if match.group("kind") == "issues" else "pull"
    try:
        number = int(raw.get("number"))
    except (TypeError, ValueError):
        return {}
    if number <= 0 or number != int(match.group("number")):
        return {}
    title = " ".join(str(raw.get("title") or "").split())[:300]
    return {"kind": kind, "number": number, "title": title, "url": url}


def parse_github_item_metadata(value):
    """tmux optionまたはregistryの値からIssue / PR情報を読み取る。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
    return github_item_metadata(value)


def resume_github_item(cwd, session_id):
    """会話再開時に保存済み情報、または作成元worktreeからIssue / PRを復元する。"""
    for item in load_session_registry():
        if item["session_id"] == session_id:
            metadata = github_item_metadata(item.get("github_item"))
            if metadata:
                return metadata
    record = worktree_record(cwd)
    if not record or record["kind"] not in {"issue", "pull"}:
        return {}
    suffix = "issues" if record["kind"] == "issue" else "pull"
    selector = (
        f"https://github.com/{record['repository']}/{suffix}/{record['number']}"
        if record["repository"]
        else str(record["number"])
    )
    try:
        target = github_work_item_target(record["repo"], record["kind"], selector)
    except (
        OSError,
        subprocess.SubprocessError,
        LookupError,
        RuntimeError,
        ValueError,
        TypeError,
    ):
        # GitHubを取得できなくても会話の再開自体は続ける。
        return {}
    return github_item_metadata(target)


def normalize_pr_selector(value):
    """gh に安全に渡せる PR 番号またはURLを返す。"""
    value = (value or "").strip()
    if not value:
        return ""
    match = PR_SELECTOR_RE.fullmatch(value)
    if not match:
        raise ValueError("PR番号またはGitHubのPR URLを入力してください")
    return value.rstrip("/") if value.startswith("https://") else match.group(1)


def github_graphql(query, variables, cwd):
    """認証済みghのユーザーとしてGraphQLを実行する。変数は標準入力で渡す。"""
    result = subprocess.run(
        [GH_BIN, "api", "graphql", "--input", "-"],
        input=json.dumps({"query": query, "variables": variables}),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "GitHubから取得できませんでした")
    payload = json.loads(result.stdout)
    if payload.get("errors"):
        raise RuntimeError("GitHub: " + payload["errors"][0]["message"])
    return payload["data"]


def github_pr_connection(selector, cwd, connection):
    """PRの変更ファイルまたはDevelopmentの関連Issueを全ページ取得する。"""
    fields = {
        "files": "path viewerViewedState",
        "closingIssuesReferences": "number url title state repository { nameWithOwner }",
    }
    node_fields = fields[connection]
    selector = normalize_pr_selector(selector)
    match = GITHUB_PR_URL_RE.fullmatch(selector)
    if not match:
        result = subprocess.run(
            [GH_BIN, "pr", "view", selector, "--json", "url"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            raise LookupError(result.stderr.strip() or "PRが見つかりません")
        match = GITHUB_PR_URL_RE.fullmatch(json.loads(result.stdout)["url"])
    if not match:
        raise ValueError("GitHubのPR URLを入力してください")
    owner, name = match.group("repo").split("/")
    query = """
        query($owner: String!, $name: String!, $number: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              id url number title state baseRefName baseRefOid headRefOid
              CONNECTION(first: 100, after: $after) {
                nodes { FIELDS }
                pageInfo { hasNextPage endCursor }
              }
            }
          }
        }
    """.replace("CONNECTION", connection).replace("FIELDS", node_fields)
    variables = {"owner": owner, "name": name, "number": int(match.group("number"))}
    nodes = []
    revision = None
    while True:
        data = github_graphql(query, variables, cwd)
        pr = (data.get("repository") or {}).get("pullRequest")
        if not pr:
            raise LookupError("PRが見つかりません")
        current_revision = (pr["baseRefOid"], pr["headRefOid"])
        if revision and revision != current_revision:
            raise RuntimeError("取得中にPRが更新されました。再読み込みしてください")
        revision = current_revision
        page = pr[connection]
        nodes.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            pr[connection] = nodes
            return pr
        cursor = page["pageInfo"]["endCursor"]
        if not cursor or cursor == variables.get("after"):
            raise RuntimeError("GitHubの続きを取得できませんでした")
        variables["after"] = cursor


def session_pr_selector(item):
    """レビュー対象、起動対象、作成した最新PRの順で差分に対応するPRを選ぶ。"""
    if item.get("pull_request"):
        return item["pull_request"]
    target = item.get("github_item") or {}
    if target.get("kind") == "pull":
        return target["url"]
    return next(
        (
            art["url"]
            for art in reversed(item.get("artifacts", []))
            if art["kind"] == "pr"
        ),
        "",
    )


def session_pr_artifacts(item):
    """上部に表示するPRをURLで重複排除する。単独Issueは含めない。"""
    items = {
        art["url"]: art for art in item.get("artifacts", []) if art["kind"] == "pr"
    }
    target = item.get("github_item") or {}
    selectors = [item.get("pull_request", "")]
    if target.get("kind") == "pull":
        selectors.append(target["url"])
    for selector in selectors:
        match = GITHUB_PR_URL_RE.fullmatch(selector)
        if match:
            url = selector.rstrip("/")
            items.setdefault(
                url,
                {
                    "kind": "pr",
                    "repo": match.group("repo").split("/")[-1],
                    "number": int(match.group("number")),
                    "url": url,
                },
            )
    return list(items.values())


PR_LINK_CACHE = {}
PR_LINK_LOCK = threading.Lock()
PR_LINK_TTL = 60


def session_pr_links(item):
    """PRと、Developmentで手動/自動リンクされたIssueだけを返す。"""
    prs = session_pr_artifacts(item)
    selector = item.get("pull_request", "")
    if selector and not GITHUB_PR_URL_RE.fullmatch(selector):
        pr = github_pr_connection(selector, item["cwd"], "closingIssuesReferences")
        prs.append(
            {
                "kind": "pr",
                "repo": pr["url"].split("/")[4],
                "number": pr["number"],
                "url": pr["url"],
            }
        )
    links = {}
    for art in prs:
        url = art["url"]
        with PR_LINK_LOCK:
            cached = PR_LINK_CACHE.get(url)
        try:
            if not cached or time.monotonic() - cached["checked"] >= PR_LINK_TTL:
                pr = github_pr_connection(url, item["cwd"], "closingIssuesReferences")
                fetched = [dict(art, state=pr["state"].lower(), title=pr["title"])]
                fetched.extend(
                    {
                        "kind": "issue",
                        "repo": issue["repository"]["nameWithOwner"],
                        "number": issue["number"],
                        "url": issue["url"],
                        "title": issue["title"],
                        "state": issue["state"].lower(),
                    }
                    for issue in pr["closingIssuesReferences"]
                )
                cached = {"checked": time.monotonic(), "items": fetched}
                with PR_LINK_LOCK:
                    PR_LINK_CACHE[url] = cached
            for link in cached["items"]:
                links.setdefault(link["url"], link)
        except (
            OSError,
            ValueError,
            RuntimeError,
            LookupError,
            subprocess.SubprocessError,
        ):
            # GitHubへの接続失敗時も既知のリンクは残す。次回のポーリングで再試行。
            for link in cached["items"] if cached else [art]:
                links.setdefault(link["url"], link)
    return list(links.values())


def pr_viewed_files(cwd, diff, pr):
    """PRと比較元・HEAD・ファイル内容が一致する場合だけViewed操作を許可する。"""
    git = find_bin("git")
    head = subprocess.run(
        [git, "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5
    )
    base = subprocess.run(
        [git, "merge-base", pr["baseRefOid"], pr["headRefOid"]],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    reason = ""
    if head.returncode != 0 or head.stdout.strip() != pr["headRefOid"]:
        reason = "ローカルのHEADがPRの最新コミットと異なります"
    elif base.returncode != 0 or base.stdout.strip() != diff["mergeBaseOid"]:
        reason = "比較元がGitHubのPRと異なります。ブランチを更新してください"
    dirty = subprocess.run(
        [
            git,
            "diff",
            "--no-ext-diff",
            "--no-renames",
            "--name-only",
            "-z",
            pr["headRefOid"],
            "--",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if dirty.returncode != 0:
        reason = reason or "ローカルの変更を確認できませんでした"
    dirty_paths = set(dirty.stdout.split("\0"))
    states = {file["path"]: file["viewerViewedState"] for file in pr["files"]}
    for file in diff["files"]:
        path = file["path"]
        file_reason = reason
        if path not in states:
            file_reason = "GitHubのPRに含まれていないファイルです"
        elif path in dirty_paths:
            file_reason = file_reason or "このファイルにはローカルの変更があります"
        file.update(
            viewerViewedState=states.get(path),
            viewedSyncEnabled=not file_reason,
            viewedReason=file_reason,
        )
    return diff


def session_directory_diff(item):
    selector = session_pr_selector(item)
    if not selector:
        return directory_diff(item["cwd"])
    try:
        pr = github_pr_connection(selector, item["cwd"], "files")
    except (
        OSError,
        ValueError,
        RuntimeError,
        LookupError,
        subprocess.SubprocessError,
    ) as exc:
        # Viewedの取得失敗でローカル差分の閲覧まで止めない。比較元を明示する。
        diff = directory_diff(item["cwd"])
        diff["viewedError"] = (
            f"GitHubのPR情報を取得できませんでした。デフォルトブランチとの比較を表示しています: {exc}"
        )
        return diff
    diff = directory_diff(item["cwd"], pr["baseRefName"])
    diff["pullRequest"] = {"url": pr["url"], "headRefOid": pr["headRefOid"]}
    try:
        return pr_viewed_files(item["cwd"], diff, pr)
    except (OSError, subprocess.SubprocessError) as exc:
        diff["viewedError"] = f"Viewedの同期状態を確認できませんでした: {exc}"
        return diff


def set_pr_file_viewed(item, path, viewed, expected_head, expected_base, expected_url):
    selector = session_pr_selector(item)
    if not selector:
        raise ValueError("セッションにPRが紐づいていません")
    pr = github_pr_connection(selector, item["cwd"], "files")
    if pr["url"] != expected_url or pr["headRefOid"] != expected_head:
        raise ValueError("PRが更新されました。差分を再読み込みしてください")
    diff = directory_diff(item["cwd"], pr["baseRefName"])
    if diff["mergeBaseOid"] != expected_base:
        raise ValueError("比較元が更新されました。差分を再読み込みしてください")
    pr_viewed_files(item["cwd"], diff, pr)
    file = next((file for file in diff["files"] if file["path"] == path), None)
    if not file or not file["viewedSyncEnabled"]:
        raise ValueError(
            file["viewedReason"] if file else "PRの変更ファイルではありません"
        )
    mutation = "markFileAsViewed" if viewed else "unmarkFileAsViewed"
    input_type = "MarkFileAsViewedInput" if viewed else "UnmarkFileAsViewedInput"
    query = f"mutation($input: {input_type}!) {{ {mutation}(input: $input) {{ pullRequest {{ id headRefOid }} }} }}"
    result = github_graphql(
        query, {"input": {"pullRequestId": pr["id"], "path": path}}, item["cwd"]
    )
    if result[mutation]["pullRequest"]["headRefOid"] != expected_head:
        # GitHubのViewed mutationにはHEADを指定する条件がないため、
        # 検査中のpushを応答でも検出し、新しい内容を確認済みにしないよう解除する。
        if viewed:
            github_graphql(
                "mutation($input: UnmarkFileAsViewedInput!) { unmarkFileAsViewed(input: $input) { pullRequest { id } } }",
                {"input": {"pullRequestId": pr["id"], "path": path}},
                item["cwd"],
            )
        raise ValueError("操作中にPRが更新されました。差分を再読み込みしてください")
    return {
        "ok": True,
        "path": path,
        "viewerViewedState": "VIEWED" if viewed else "UNVIEWED",
    }


def _verified_git_ref(git, cwd, ref):
    """ローカルに存在する Git ref だけを返す。"""
    result = subprocess.run(
        [git, "rev-parse", "--verify", "--quiet", ref],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return ref if result.returncode == 0 else ""


def git_default_branch(cwd):
    """cwd のリポジトリについて、デフォルトブランチ名と比較用refを返す。"""
    if not cwd or not os.path.isdir(cwd):
        raise ValueError("セッションの作業ディレクトリが見つかりません")
    git = find_bin("git")
    inside = subprocess.run(
        [git, "rev-parse", "--is-inside-work-tree"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise LookupError("作業ディレクトリはGitリポジトリではありません")

    remotes_result = subprocess.run(
        [git, "remote"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    remotes = remotes_result.stdout.split() if remotes_result.returncode == 0 else []
    remotes.sort(key=lambda remote: remote != "origin")
    for remote in remotes:
        symbolic = subprocess.run(
            [git, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        ref = symbolic.stdout.strip() if symbolic.returncode == 0 else ""
        if ref.startswith(f"{remote}/") and _verified_git_ref(git, cwd, ref):
            return ref.removeprefix(f"{remote}/"), ref

    # origin/HEAD が未設定のcloneでも、remoteのHEADから正確な名前を取得する。
    # ネットワークが使えない場合は後段のローカルrefによる推定へフォールバックする。
    for remote in remotes:
        try:
            remote_head = subprocess.run(
                [git, "ls-remote", "--symref", remote, "HEAD"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            continue
        match = re.search(
            r"^ref: refs/heads/(.+)\tHEAD$", remote_head.stdout, re.MULTILINE
        )
        if not match:
            continue
        branch = match.group(1)
        ref = _verified_git_ref(git, cwd, f"{remote}/{branch}")
        ref = ref or _verified_git_ref(git, cwd, f"refs/heads/{branch}")
        if ref:
            return branch, ref

    for branch in ("main", "master"):
        for ref in [
            *(f"{remote}/{branch}" for remote in remotes),
            f"refs/heads/{branch}",
        ]:
            if _verified_git_ref(git, cwd, ref):
                return branch, ref
    raise LookupError("デフォルトブランチを特定できません")


def git_branch_ref(cwd, branch):
    """指定ブランチについて、比較に使えるremoteまたはlocal refを返す。"""
    if not branch:
        raise ValueError("比較対象のブランチが指定されていません")
    git = find_bin("git")
    remotes_result = subprocess.run(
        [git, "remote"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    remotes = remotes_result.stdout.split() if remotes_result.returncode == 0 else []
    remotes.sort(key=lambda remote: remote != "origin")
    for ref in [
        *(f"{remote}/{branch}" for remote in remotes),
        f"refs/heads/{branch}",
    ]:
        if _verified_git_ref(git, cwd, ref):
            return ref
    raise LookupError(f"比較対象ブランチ {branch} がローカルに見つかりません")


def _parse_git_numstat(output):
    """git diff --numstat -z を画面用のファイル一覧へ変換する。"""
    entries = output.split("\0")
    files = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        parts = entry.split("\t", 2)
        if len(parts) != 3:
            continue
        additions, deletions, path = parts
        if not path and index + 1 < len(entries):
            # rename/copy は空のpathに old, new の2要素が続く。
            index += 1
            path = entries[index]
            index += 1
        files.append(
            {
                "path": path,
                "additions": int(additions) if additions.isdigit() else 0,
                "deletions": int(deletions) if deletions.isdigit() else 0,
            }
        )
    return files


def _parse_git_name_status(output):
    """git diff --name-status -z の出力を path→ステータス文字（A/M/D/R/C）に変換する。"""
    entries = output.split("\0")
    statuses = {}
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry or index >= len(entries):
            continue
        status = entry[0]
        path = entries[index]
        index += 1
        if status in "RC" and index < len(entries):
            # rename/copy は old, new の2要素が続くので new をキーにする。
            path = entries[index]
            index += 1
        statuses[path] = status
    return statuses


def directory_diff(cwd, base_branch=""):
    """cwd の作業ツリーと、指定またはデフォルトブランチとの差分を返す。"""
    if base_branch:
        branch = base_branch
        base_ref = git_branch_ref(cwd, branch)
    else:
        branch, base_ref = git_default_branch(cwd)
    git = find_bin("git")
    current = subprocess.run(
        [git, "branch", "--show-current"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if current.returncode != 0:
        raise RuntimeError(
            current.stderr.strip() or "現在のブランチを取得できませんでした"
        )
    head = current.stdout.strip() or "HEAD (detached)"
    merge_base = subprocess.run(
        [git, "merge-base", base_ref, "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if merge_base.returncode != 0 or not merge_base.stdout.strip():
        raise RuntimeError(
            merge_base.stderr.strip()
            or "比較対象ブランチとの分岐点を取得できませんでした"
        )
    # 比較対象ブランチ側だけで進んだ変更は除外し、分岐後の作業ツリー全体
    # （コミット済み・staged・unstaged）をレビュー対象にする。
    common_args = ["--no-ext-diff", "--find-renames", merge_base.stdout.strip(), "--"]
    stats = subprocess.run(
        [git, "diff", "--numstat", "-z", *common_args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if stats.returncode != 0:
        raise RuntimeError(stats.stderr.strip() or "変更ファイルを取得できませんでした")
    names = subprocess.run(
        [git, "diff", "--name-status", "-z", *common_args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
    )
    statuses = _parse_git_name_status(names.stdout) if names.returncode == 0 else {}
    diff = subprocess.run(
        [git, "diff", "--patch", *common_args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if diff.returncode != 0:
        raise RuntimeError(diff.stderr.strip() or "差分を取得できませんでした")
    if len(diff.stdout.encode("utf-8")) > 5 * 1024 * 1024:
        raise ValueError("差分が5MBを超えています。Gitで確認してください")
    files = _parse_git_numstat(stats.stdout)
    for file in files:
        file["status"] = statuses.get(file["path"], "M")
    return {
        "baseRefName": branch,
        "headRefName": head,
        "mergeBaseOid": merge_base.stdout.strip(),
        "files": files,
        "patch": diff.stdout,
    }


def local_projects():
    """起動対象として設定されているローカルプロジェクトを重複なしで返す。"""
    paths = [path for _, path in PINNED]
    paths.extend(path for _, path in list_other_projects())
    return list(dict.fromkeys(path for path in paths if os.path.isdir(path)))


def github_repo_name(remote):
    """GitHub の remote URL を owner/repo 形式へ正規化する。"""
    match = re.fullmatch(
        r"(?:https?://github\.com/|ssh://git@github\.com/|git@github\.com:)"
        r"([\w.-]+/[\w.-]+?)(?:\.git)?/?",
        (remote or "").strip(),
    )
    return match.group(1).lower() if match else ""


def local_github_repositories():
    """設定済みプロジェクトの GitHub repository 名から cwd への対応を返す。"""
    git = find_bin("git")
    repositories = {}
    for path in local_projects():
        try:
            result = subprocess.run(
                [git, "remote", "get-url", "origin"],
                cwd=path,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        name = github_repo_name(result.stdout) if result.returncode == 0 else ""
        if name:
            repositories.setdefault(name, path)
    return repositories


def github_review_requests():
    """自分にレビュー依頼されている open PR と対応するローカル cwd を返す。"""
    gh = find_bin("gh")
    fields = "number,title,url,repository,author,updatedAt,isDraft"
    result = subprocess.run(
        [
            gh,
            "search",
            "prs",
            "--review-requested=@me",
            "--state=open",
            "--limit=50",
            "--json",
            fields,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "NO_COLOR": "1"},
    )
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or "レビュー依頼を取得できませんでした"
        )
    try:
        items = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "GitHubから返されたレビュー依頼を読み取れませんでした"
        ) from exc
    repositories = local_github_repositories()
    for item in items:
        repository = item.get("repository") or {}
        name = (
            repository.get("nameWithOwner", "") if isinstance(repository, dict) else ""
        )
        item["repositoryName"] = name
        item["cwd"] = repositories.get(name.lower(), "")
    return items


def pull_request_target(selector):
    """GitHub PR URLを検証し、ローカル cwd とレビュー開始情報を返す。"""
    selector = normalize_pr_selector(selector)
    match = GITHUB_PR_URL_RE.fullmatch(selector)
    if not match:
        raise ValueError("GitHubのPR URLを入力してください")
    cwd = local_github_repositories().get(match.group("repo").lower(), "")
    if not cwd:
        raise LookupError("対象リポジトリがAgent Deckのプロジェクトに見つかりません")
    gh = find_bin("gh")
    fields = "number,title,url,state,baseRefName,headRefName"
    result = subprocess.run(
        [gh, "pr", "view", selector, "--json", fields],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
        env={**os.environ, "NO_COLOR": "1"},
    )
    if result.returncode != 0:
        raise LookupError(result.stderr.strip() or "PRが見つかりません")
    try:
        item = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("GitHubから返されたPR情報を読み取れませんでした") from exc
    item["cwd"] = cwd
    item["repositoryName"] = match.group("repo")
    return item


def github_work_item_target(cwd, kind, selector):
    """Issue / PR指定から種別を判定し、プレビューとworktree用情報を返す。"""
    if kind and kind not in {"issue", "pull"}:
        raise ValueError("Issue / PRの種別指定が不正です")
    selector = (selector or "").strip()
    url_match = GITHUB_ITEM_URL_RE.fullmatch(selector)
    if not url_match and not re.fullmatch(r"\d+", selector):
        raise ValueError("Issue / PR番号またはGitHub URLを入力してください")
    if url_match:
        kind = "issue" if url_match.group("kind") == "issues" else "pull"
        repository = url_match.group("repo").lower()
        number = url_match.group("number")
        selected_repository = ""
        if cwd and os.path.isdir(cwd):
            remote = subprocess.run(
                [find_bin("git"), "remote", "get-url", "origin"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if remote.returncode == 0:
                selected_repository = github_repo_name(remote.stdout)
        if selected_repository != repository:
            cwd = local_github_repositories().get(repository, "")
        if not cwd:
            raise LookupError(
                "対象リポジトリがAgent Deckのプロジェクトに見つかりません"
            )
    else:
        number = selector
        remote = subprocess.run(
            [find_bin("git"), "remote", "get-url", "origin"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        repository = github_repo_name(remote.stdout) if remote.returncode == 0 else ""
        if not repository:
            raise LookupError("選択したプロジェクトのGitHub originを確認できません")
    fields = "number,title,url,state,body,author,labels,updatedAt"
    result = None
    # URLならパスから即決できる。番号だけならPRを先に問い合わせる。
    # `gh issue view` はPR番号にも成功するため、Issueを先にすると誤判定する。
    for candidate in [kind] if kind else ["pull", "issue"]:
        command = "issue" if candidate == "issue" else "pr"
        result = subprocess.run(
            [find_bin("gh"), command, "view", number, "--json", fields],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
            env={**os.environ, "NO_COLOR": "1"},
        )
        if result.returncode == 0:
            kind = candidate
            break
    assert result is not None
    if result.returncode != 0:
        raise LookupError(result.stderr.strip() or "Issue / PRが見つかりません")
    try:
        item = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "GitHubから返されたIssue / PR情報を読み取れませんでした"
        ) from exc
    item["cwd"] = cwd
    item["kind"] = kind
    item["repositoryName"] = repository
    return item


def _worktree_record(raw):
    """作り直しに必要な項目が揃った worktree 記録だけを正規化して返す。"""
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("path") or "")
    repo = str(raw.get("repo") or "")
    kind = str(raw.get("kind") or "")
    if not path.startswith("/") or not repo.startswith("/"):
        return None
    if kind not in {"issue", "pull", "review"}:
        return None
    try:
        number = int(raw.get("number"))
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return {
        "path": path,
        "repo": repo,
        "kind": kind,
        "number": number,
        "repository": str(raw.get("repository") or ""),
    }


def _read_worktree_registry_unlocked():
    try:
        with open(WORKTREE_REGISTRY_PATH, encoding="utf-8") as source:
            payload = json.load(source)
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return []
    items = []
    for raw in payload.get("worktrees", []):
        item = _worktree_record(raw)
        if item:
            items.append(item)
    return items


def _write_worktree_registry_unlocked(items):
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    normalized = []
    seen = set()
    for raw in items:
        item = _worktree_record(raw)
        if not item or item["path"] in seen:
            continue
        seen.add(item["path"])
        normalized.append(item)
        if len(normalized) >= WORKTREE_REGISTRY_LIMIT:
            break
    payload = {"version": 1, "worktrees": normalized}
    temporary = f"{WORKTREE_REGISTRY_PATH}.tmp-{uuid.uuid4().hex}"
    try:
        with open(temporary, "x", encoding="utf-8") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, WORKTREE_REGISTRY_PATH)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def remember_worktree(path, repo, kind, number, repository=""):
    """作り直しに使う Issue / PR 情報を worktree のパスに紐付けて残す。"""
    record = _worktree_record(
        {
            "path": os.path.realpath(path),
            "repo": os.path.realpath(repo),
            "kind": kind,
            "number": number,
            "repository": repository,
        }
    )
    if not record:
        return
    with WORKTREE_REGISTRY_LOCK:
        items = _read_worktree_registry_unlocked()
        remaining = [item for item in items if item["path"] != record["path"]]
        # 最近使ったものを先頭に置き、上限で切られても残るようにする
        _write_worktree_registry_unlocked([record, *remaining])


def worktree_record(path):
    """worktree のパス、またはその配下から、作成元の Issue / PR 記録を引く。

    会話の途中で worktree 内のサブディレクトリへ移ると cwd はそちらになる。
    worktree ごと作り直せば中身も戻るので、祖先の記録も対象にする。
    """
    if not path:
        return None
    target = os.path.realpath(path)
    with WORKTREE_REGISTRY_LOCK:
        items = _read_worktree_registry_unlocked()
    for item in items:
        if item["path"] == target or path_is_within(target, item["path"]):
            return item
    return None


def restorable_worktree(cwd):
    """消えていても作り直せる Issue / PR 用 worktree なら、その記録を返す。

    一覧描画から呼ぶため、gitやghは実行せず記録とリポジトリの有無だけ見る。
    """
    if not cwd or os.path.isdir(cwd):
        return None
    record = worktree_record(cwd)
    if record and os.path.isdir(record["repo"]):
        return record
    return None


def restore_worktree(path):
    """記録に基づき、消えた Issue / PR 用 worktree を同じ場所へ作り直す。

    会話ログの保存先は cwd から決まるので、別のパスに作っても `--resume` は
    元の会話を見つけられない。パスが変わってしまう復元は失敗として扱う。
    """
    record = worktree_record(path)
    if not record:
        raise LookupError("作り直せるworktreeの記録がありません")
    if not os.path.isdir(record["repo"]):
        raise LookupError(
            f"worktreeの作成元リポジトリが見つかりません: {record['repo']}"
        )
    target = {
        "cwd": record["repo"],
        # レビュー用worktreeはPR headをdetachで置くだけで、種別は持たない
        "kind": "pull" if record["kind"] == "review" else record["kind"],
        "number": record["number"],
        "repositoryName": record["repository"],
    }
    created = (
        pull_request_worktree(target)
        if record["kind"] == "review"
        else github_work_item_worktree(target)
    )
    # 求められたのが配下のディレクトリでも、worktree 本体が元の場所に戻れば足りる
    if os.path.realpath(created) != record["path"]:
        raise RuntimeError("worktreeを元と同じ場所に作り直せませんでした")
    return created


def git_common_directory(cwd, git=None):
    """リポジトリとリンクworktreeで共通するgit dirの実体パスを返す。"""
    result = subprocess.run(
        [git or find_bin("git"), "-C", cwd, "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    common_dir = result.stdout.strip() if result.returncode == 0 else ""
    if not common_dir:
        raise RuntimeError(result.stderr.strip() or "Gitリポジトリを確認できません")
    if not os.path.isabs(common_dir):
        common_dir = os.path.join(cwd, common_dir)
    return os.path.realpath(common_dir)


def github_work_item_worktree_path(target, common_dir):
    """リポジトリやcloneが異なる対象同士で衝突しないworktreeパスを返す。"""
    repo = target["cwd"]
    kind = target["kind"]
    number = int(target["number"])
    label = "issue" if kind == "issue" else "pull"
    repository = target.get("repositoryName") or os.path.basename(repo.rstrip("/"))
    repository_slug = re.sub(r"[^a-z0-9_.-]+", "-", repository.lower()).strip("-")
    repository_key = hashlib.sha256(common_dir.encode()).hexdigest()[:10]
    return os.path.join(
        WORKTREES_DIR,
        f"{repository_slug or 'repository'}-{repository_key}-{label}-{number}",
    )


def github_work_item_worktree(target):
    """Issue / PRで作業するためのブランチ付き専用worktreeを返す。

    セッション終了で消した後も会話を再開できるよう、作成元を記録しておく。
    """
    path = _github_work_item_worktree(target)
    remember_worktree(
        path,
        target["cwd"],
        target["kind"],
        target["number"],
        target.get("repositoryName", ""),
    )
    return path


def _github_work_item_worktree(target):
    repo = target["cwd"]
    kind = target["kind"]
    number = int(target["number"])
    label = "issue" if kind == "issue" else "pull"
    git = find_bin("git")
    common_dir = git_common_directory(repo, git)
    path = github_work_item_worktree_path(target, common_dir)
    branch = f"agent-deck/{label}-{number}"
    if os.path.isdir(path):
        existing_common_dir = git_common_directory(path, git)
        current_branch = subprocess.run(
            [git, "-C", path, "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if (
            existing_common_dir != common_dir
            or current_branch.returncode != 0
            or current_branch.stdout.strip() != branch
        ):
            raise RuntimeError(
                "既存のworktreeが対象リポジトリまたはブランチと一致しません"
            )
        return path
    os.makedirs(WORKTREES_DIR, exist_ok=True)
    exists = (
        subprocess.run(
            [git, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=5,
        ).returncode
        == 0
    )
    if kind == "issue":
        _, base_ref = git_default_branch(repo)
        args = [git, "worktree", "add", path, branch]
        if not exists:
            args = [git, "worktree", "add", "-b", branch, path, base_ref]
        add = subprocess.run(args, cwd=repo, capture_output=True, text=True, timeout=30)
        if add.returncode != 0:
            raise RuntimeError(add.stderr.strip() or "worktreeを作成できませんでした")
        return path
    if exists:
        add = subprocess.run(
            [git, "worktree", "add", path, branch],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
    else:
        add = subprocess.run(
            [git, "worktree", "add", "--detach", path],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
    if add.returncode != 0:
        raise RuntimeError(add.stderr.strip() or "worktreeを作成できませんでした")
    if exists:
        return path
    checkout = subprocess.run(
        [find_bin("gh"), "pr", "checkout", str(number), "--branch", branch],
        cwd=path,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "NO_COLOR": "1"},
    )
    if checkout.returncode != 0:
        subprocess.run(
            [git, "worktree", "remove", path],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
        raise RuntimeError(
            checkout.stderr.strip() or "Pull Requestブランチを取得できませんでした"
        )
    return path


def pull_request_worktree(target):
    """PRのheadを検出した専用worktreeを用意し、そのパスを返す。

    レビュー画面の差分はセッションの作業ツリーとデフォルトブランチの比較なので、
    本体リポジトリのままレビューを起動するとPRと無関係な差分が表示される。
    PRごとのworktreeでPR headをチェックアウトして、そこでセッションを起動する。
    """
    repo = target["cwd"]
    dirname = f"{os.path.basename(repo.rstrip('/'))}-pr-{target['number']}"
    path = os.path.join(WORKTREES_DIR, dirname)
    fresh = not os.path.isdir(path)
    if fresh:
        os.makedirs(WORKTREES_DIR, exist_ok=True)
        git = find_bin("git")
        add = subprocess.run(
            [git, "worktree", "add", "--detach", path],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if add.returncode != 0:
            raise RuntimeError(add.stderr.strip() or "worktreeを作成できませんでした")
    # --detach ならPRブランチが本体でチェックアウト済みでも衝突しない。
    checkout = subprocess.run(
        [find_bin("gh"), "pr", "checkout", str(target["number"]), "--detach"],
        cwd=path,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "NO_COLOR": "1"},
    )
    if checkout.returncode != 0 and fresh:
        raise RuntimeError(
            checkout.stderr.strip() or "PRブランチを取得できませんでした"
        )
    # 既存worktreeの更新失敗（レビュー中の修正で作業ツリーが汚れている等）は
    # 手元の状態を壊さないことを優先し、そのまま続行する。
    remember_worktree(
        path, repo, "review", target["number"], target.get("repositoryName", "")
    )
    return path


def codex_session_head(path):
    """codexログ先頭の session_meta から会話識別情報を返す。"""
    with CODEX_HEAD_LOCK:
        cached = CODEX_HEAD_CACHE.get(path)
    if cached is not None:
        return cached
    first = next(read_json_lines(path, 1), {})
    payload = first.get("payload", {}) if first.get("type") == "session_meta" else {}
    source = payload.get("source")
    head = {
        "id": payload.get("id", ""),
        "cwd": payload.get("cwd", ""),
        "thread_source": payload.get("thread_source", ""),
        # 新旧ログ形式の両方で、承認判定・サブエージェント会話を除外できるようにする。
        "subagent": isinstance(source, dict) and bool(source.get("subagent")),
    }
    # 起動直後はファイルだけ存在し、先頭行がまだ書かれていないことがある。
    # 空の結果を永続キャッシュすると、その後もguardian判定や会話IDを復元
    # できなくなるため、完全なsession_metaだけをキャッシュする。
    if not head["id"]:
        return head
    with CODEX_HEAD_LOCK:
        CODEX_HEAD_CACHE[path] = head
        for old in list(CODEX_HEAD_CACHE)[: len(CODEX_HEAD_CACHE) - LOG_META_LIMIT]:
            CODEX_HEAD_CACHE.pop(old, None)
    return head


def claude_session_cwd(path):
    """claudeログの最新 cwd を返す（パスとファイル状態でキャッシュ）。"""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    key = (stat.st_mtime, stat.st_size)
    with CLAUDE_CWD_LOCK:
        cached = CLAUDE_CWD_CACHE.get(path)
    if cached and cached["key"] == key:
        return cached["cwd"]
    # Claude Codeは会話途中で cwd を移動しても、同じJSONLへ
    # 追記する。再開先には冒頭ではなく最後に記録された cwd を使う。
    cwd = next(
        (item["cwd"] for item in read_json_lines_reverse(path) if item.get("cwd")), ""
    )
    # 起動直後など末尾の読み取りが不完全な場合だけ冒頭を見る。
    if not cwd:
        cwd = next(
            (item["cwd"] for item in read_json_lines(path, 40) if item.get("cwd")), ""
        )
    with CLAUDE_CWD_LOCK:
        CLAUDE_CWD_CACHE[path] = {"key": key, "cwd": cwd}
        for old in list(CLAUDE_CWD_CACHE)[: len(CLAUDE_CWD_CACHE) - LOG_META_LIMIT]:
            CLAUDE_CWD_CACHE.pop(old, None)
    return cwd


def claude_session_started(path):
    """Claudeログ内の最初のタイムスタンプをepoch秒で返す。"""
    with CLAUDE_START_LOCK:
        cached = CLAUDE_START_CACHE.get(path)
    if cached is not None:
        return cached
    started = next(
        (
            timestamp
            for item in read_json_lines(path, 40)
            if (timestamp := parse_timestamp(item.get("timestamp", "")))
        ),
        0.0,
    )
    # 起動直後の空ファイルを永続キャッシュすると、後から書かれたSessionStartを
    # 読めなくなるため、有効な時刻が取れた場合だけ保存する。
    if started:
        with CLAUDE_START_LOCK:
            CLAUDE_START_CACHE[path] = started
            for old in list(CLAUDE_START_CACHE)[
                : len(CLAUDE_START_CACHE) - LOG_META_LIMIT
            ]:
                CLAUDE_START_CACHE.pop(old, None)
    return started


def stat_entry(path, session_id):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return {
        "id": session_id,
        "mtime": stat.st_mtime,
        "created": getattr(stat, "st_birthtime", stat.st_ctime),
        "path": path,
    }


def find_log_by_id(tool, session_id):
    """cwd に依存せず会話IDだけでログを探す。

    `codex resume <id>` は元のプロジェクトと別のディレクトリからでも実行できるため、
    pane の cwd とログの session_meta.cwd が食い違うことがある。
    """
    if not session_id:
        return ""
    if tool == "claude":
        paths = glob.glob(f"{HOME}/.claude/projects/*/{session_id}.jsonl")
    else:
        paths = glob.glob(
            f"{HOME}/.codex/sessions/**/*-{session_id}.jsonl", recursive=True
        )
    return paths[0] if paths else ""


def claude_project_dir(cwd):
    """cwd を Claude Code の会話ログ用プロジェクト名へ変換する。"""
    return "-" + re.sub(r"[^A-Za-z0-9]", "-", cwd.strip("/"))


def resume_candidates(tool, cwd, explicit_id=""):
    """cwdに属する保存済みセッションを新しい順で返す。

    ログ本文のパースは実際に返す10件だけに絞る。プロジェクトによっては
    数百MBのログが100本以上あり、全件読むと1秒以上かかるため。
    """
    entries = []
    if tool == "claude":
        project_dir = claude_project_dir(cwd)
        for path in glob.glob(f"{HOME}/.claude/projects/{project_dir}/*.jsonl"):
            session_id = os.path.basename(path).removesuffix(".jsonl")
            if not re.fullmatch(r"[0-9a-f-]{36}", session_id):
                continue
            entry = stat_entry(path, session_id)
            if entry:
                entries.append(entry)
    elif tool == "codex":
        for path in glob.glob(f"{HOME}/.codex/sessions/**/*.jsonl", recursive=True):
            head = codex_session_head(path)
            if head["thread_source"] == "subagent" or head["subagent"]:
                continue
            if head["cwd"] != cwd or not re.fullmatch(r"[0-9a-f-]{36}", head["id"]):
                continue
            entry = stat_entry(path, head["id"])
            if entry:
                entries.append(entry)
    entries.sort(key=lambda item: item["mtime"], reverse=True)
    if explicit_id and not any(item["id"] == explicit_id for item in entries):
        # cwd フィルターに合致しなくても、IDが分かっていればログ本体を直接探す
        path = find_log_by_id(tool, explicit_id)
        entry = stat_entry(path, explicit_id) if path else None
        entries.append(
            entry
            or {
                "id": explicit_id,
                "mtime": time.time(),
                "created": time.time(),
                "path": "",
            }
        )
    if explicit_id:
        entries.sort(key=lambda item: item["id"] != explicit_id)
    candidates = entries[:10]
    for item in candidates:
        if tool == "claude":
            # プロンプトなしで起動すると、JSONLファイル自体は最初の入力まで
            # 作られないことがある。ファイル作成時刻ではなくログ内の
            # SessionStart時刻を使い、tmuxセッションとの対応を復元する。
            started = claude_session_started(item["path"])
            if started:
                item["created"] = started
        meta = log_meta(item["path"], tool) if item["path"] else {}
        item["summary"] = meta.get("summary", "")
        item["last_message"] = meta.get("last_message", "")
        item["model"] = meta.get("model", "")
        item["model_at"] = meta.get("model_at", 0.0)
        item["context"] = meta.get("context")
        item["label"] = time.strftime("%m/%d %H:%M", time.localtime(item["mtime"]))
        item["exact"] = item["id"] == explicit_id
    return candidates


def recent_conversations(limit=24):
    """全プロジェクト横断で最近の会話を新しい順に返す（起動ページのresume用）。

    stat だけで新しい順に並べ、ログ本文を読むのは表示する件数分に留める。
    実行中の tmux セッションに紐付いた会話は、二重起動を防ぐため除外する。
    """
    # 取得に失敗していても前回の一覧で判定する。空とみなすと、起動中の会話を
    # 終了済みとして再開させてしまう。
    sessions, _ = session_list()
    active_ids = {item["session_id"] for item in sessions if item["session_id"]}
    active_paths = {item["log_path"] for item in sessions if item.get("log_path")}
    entries = []
    for path in glob.glob(f"{HOME}/.claude/projects/*/*.jsonl"):
        session_id = os.path.basename(path).removesuffix(".jsonl")
        if not re.fullmatch(r"[0-9a-f-]{36}", session_id):
            continue
        entry = stat_entry(path, session_id)
        if entry:
            entry["tool"] = "claude"
            entries.append(entry)
    for path in glob.glob(f"{HOME}/.codex/sessions/**/*.jsonl", recursive=True):
        head = codex_session_head(path)
        if head["thread_source"] == "subagent" or head["subagent"]:
            continue
        entry = stat_entry(path, "")
        if entry:
            entry["tool"] = "codex"
            entries.append(entry)
    entries.sort(key=lambda item: item["mtime"], reverse=True)
    items = []
    for entry in entries:
        if len(items) >= limit:
            break
        if entry["tool"] == "codex":
            head = codex_session_head(entry["path"])
            entry["id"], cwd = head["id"], head["cwd"]
            if not re.fullmatch(r"[0-9a-f-]{36}", entry["id"] or ""):
                continue
        else:
            cwd = claude_session_cwd(entry["path"])
        if entry["id"] in active_ids or entry["path"] in active_paths:
            continue
        # 起動時の validate_dir と同じ条件。ホーム外（scratchpad等）は起動できない
        if not (cwd == HOME or cwd.startswith(HOME + "/")):
            continue
        # 終了時に消したIssue / PR用worktreeは、起動時に作り直せるので残す
        restorable = bool(restorable_worktree(cwd))
        if not restorable and not os.path.isdir(cwd):
            continue
        # recent_dirs 設定時は、その配下の会話だけを出す
        if RECENT_DIRS and not any(
            cwd == base or cwd.startswith(base + "/") for base in RECENT_DIRS
        ):
            continue
        meta = log_meta(entry["path"], entry["tool"])
        summary = meta.get("summary") or meta.get("last_message")
        if not summary:
            # 起動して即終了した空セッションは再開する意味がないので出さない
            continue
        items.append(
            {
                "tool": entry["tool"],
                "id": entry["id"],
                "cwd": cwd,
                "summary": summary,
                "restorable": restorable,
                "label": time.strftime("%m/%d %H:%M", time.localtime(entry["mtime"])),
            }
        )
    return items


def conversation_search_paths(query):
    """文字列を含む会話ログを ripgrep で絞り込む。

    会話ログ全体は数GBになるため、Pythonで全ファイルをJSONパースしない。まず
    ripgrepの固定文字列検索で該当ファイルだけを集め、表示用の抽出は後段で行う。
    """
    candidates = [
        shutil.which("rg"),
        "/opt/homebrew/bin/rg",
        "/usr/local/bin/rg",
        *sorted(
            glob.glob(f"{HOME}/.codex/packages/standalone/releases/*/codex-path/rg"),
            reverse=True,
        ),
    ]
    executable = next(
        (path for path in candidates if path and os.access(path, os.X_OK)), None
    )
    if not executable:
        raise FileNotFoundError("rgコマンドが見つかりません")
    roots = [
        path
        for path in (f"{HOME}/.claude/projects", f"{HOME}/.codex/sessions")
        if os.path.isdir(path)
    ]
    if not roots:
        return []
    result = subprocess.run(
        [
            executable,
            "--files-with-matches",
            "--fixed-strings",
            "--ignore-case",
            "--glob",
            "*.jsonl",
            "--",
            query,
            *roots,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    # ripgrepは一致なしを1で返す。
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip() or "会話ログを検索できませんでした")
    return [path for path in result.stdout.splitlines() if os.path.isfile(path)]


def searchable_message_parts(item, tool):
    """検索対象にするユーザー・アシスタント発言を返す（ツール入出力は除外）。"""
    entry = user_message_entry(item, tool)
    if entry:
        return [entry]
    if tool == "claude" and item.get("type") == "assistant":
        content = (item.get("message") or {}).get("content", [])
        if isinstance(content, str):
            return (
                [{"role": "assistant", "text": content.strip()}]
                if content.strip()
                else []
            )
        return [
            {"role": "assistant", "text": part["text"].strip()}
            for part in content or []
            if part.get("type") == "text" and part.get("text", "").strip()
        ]
    if tool == "codex" and item.get("type") == "response_item":
        payload = item.get("payload") or {}
        if payload.get("role") != "assistant":
            return []
        return [
            {"role": "assistant", "text": part["text"].strip()}
            for part in payload.get("content") or []
            if part.get("type") == "output_text" and part.get("text", "").strip()
        ]
    return []


def conversation_search_hits(path, tool, query, limit=3):
    """1ログから一致する発言を抽出し、短い抜粋を返す。"""
    folded = query.casefold()
    hits = []
    try:
        with open(path, encoding="utf-8", errors="replace") as source:
            for line in source:
                # JSONパースより先に安い固定文字列判定を行う。
                if folded not in line.casefold():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                for part in searchable_message_parts(item, tool):
                    text = part["text"]
                    index = text.casefold().find(folded)
                    if index < 0:
                        continue
                    start = max(0, index - 90)
                    end = min(len(text), index + len(query) + 140)
                    snippet = " ".join(text[start:end].split())
                    if start:
                        snippet = "…" + snippet
                    if end < len(text):
                        snippet += "…"
                    hits.append({"role": part["role"], "snippet": snippet})
                    if len(hits) >= limit:
                        return hits
    except OSError:
        return []
    return hits


def session_messages_around_matches(path, tool, query, history=(), limit=120):
    """検索一致の前後を含むメッセージを、古いログも含めて返す。"""
    folded = query.casefold()
    before = collections.deque(maxlen=3)
    selected = []
    after = 0
    for source_path in (*history, path):
        try:
            source = open(source_path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with source:
            for line in source:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                parts = searchable_message_parts(item, tool)
                for part in parts:
                    matched = folded in part["text"].casefold()
                    if matched:
                        selected.extend(before)
                        before.clear()
                        selected.append(part)
                        after = 3
                    elif after:
                        selected.append(part)
                        after -= 1
                    else:
                        before.append(part)
                    if len(selected) >= limit:
                        return selected[:limit]
    return selected


def search_conversations(query, limit=30):
    """実行中・終了済みを含む会話履歴を新しい順に検索する。"""
    # 取得に失敗していても前回の一覧で判定する。空とみなすと、起動中の会話を
    # 終了済みとして再開させてしまう。
    active_items, _ = session_list()
    active_by_id = {
        (item["tool"], item.get("session_id")): item
        for item in active_items
        if item.get("session_id")
    }
    active_by_path = {}
    for item in active_items:
        for path in (item.get("log_path"), *(item.get("history_paths") or ())):
            if path:
                active_by_path[os.path.realpath(path)] = item

    entries = []
    for path in conversation_search_paths(query):
        resolved = os.path.realpath(path)
        if resolved.startswith(os.path.realpath(f"{HOME}/.claude/projects") + os.sep):
            tool = "claude"
            session_id = os.path.basename(path).removesuffix(".jsonl")
            if not re.fullmatch(r"[0-9a-f-]{36}", session_id):
                continue
            cwd = claude_session_cwd(path)
        elif resolved.startswith(os.path.realpath(f"{HOME}/.codex/sessions") + os.sep):
            tool = "codex"
            head = codex_session_head(path)
            if head["thread_source"] == "subagent" or head["subagent"]:
                continue
            session_id, cwd = head["id"], head["cwd"]
            if not re.fullmatch(r"[0-9a-f-]{36}", session_id or ""):
                continue
        else:
            continue
        active = active_by_path.get(resolved) or active_by_id.get((tool, session_id))
        if active:
            cwd = active["cwd"]
        elif not (cwd == HOME or cwd.startswith(HOME + os.sep)):
            continue
        elif RECENT_DIRS and not any(
            cwd == base or cwd.startswith(base + os.sep) for base in RECENT_DIRS
        ):
            continue
        restorable = bool(restorable_worktree(cwd))
        if not active and not restorable and not os.path.isdir(cwd):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        entries.append((mtime, path, tool, session_id, cwd, active, restorable))

    entries.sort(key=lambda entry: entry[0], reverse=True)
    results = []
    seen = set()
    for mtime, path, tool, session_id, cwd, active, restorable in entries:
        key = ("active", active["name"]) if active else (tool, session_id)
        if key in seen:
            continue
        hits = conversation_search_hits(path, tool, query)
        if not hits:
            continue
        seen.add(key)
        meta = log_meta(path, tool)
        results.append(
            {
                "tool": tool,
                "id": session_id,
                "cwd": cwd,
                "dir": short_path(cwd),
                "summary": (
                    active.get("summary", "") if active else meta.get("summary", "")
                )
                or meta.get("last_message", ""),
                "label": time.strftime("%Y/%m/%d %H:%M", time.localtime(mtime)),
                "active_session": active["name"] if active else "",
                "restorable": restorable,
                "hits": hits,
            }
        )
        if len(results) >= limit:
            break
    return results


def resume_group_dir(cwd):
    """会話再開一覧でまとめる基準ディレクトリを返す。

    Git worktree は common git dir の親（通常は元リポジトリ）へまとめる。
    Git管理外や取得に失敗したディレクトリは cwd 自体を使う。
    """
    # 削除済みworktreeは git に問い合わせられないので、記録した作成元を使う
    record = restorable_worktree(cwd)
    if record:
        return record["repo"]
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                cwd,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return cwd
    common_dir = result.stdout.strip() if result.returncode == 0 else ""
    if not common_dir:
        return cwd
    common_dir = os.path.realpath(common_dir)
    return (
        os.path.dirname(common_dir) if os.path.basename(common_dir) == ".git" else cwd
    )


def linked_worktree_info(cwd):
    """cwd がリンク worktree 内なら、worktree ルートと common git dir を返す。"""
    try:
        result = subprocess.run(
            [
                find_bin("git"),
                "-C",
                cwd,
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--absolute-git-dir",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    paths = result.stdout.splitlines() if result.returncode == 0 else []
    if len(paths) != 3:
        return None
    root, git_dir, common_dir = (os.path.realpath(path) for path in paths)
    # 通常の作業ツリーでは git dir と common dir が同じ。リンク worktree だけが
    # .git/worktrees/<name> と共通の .git に分かれる。
    if git_dir == common_dir:
        return None
    return {"path": root, "git_common_dir": common_dir}


def path_is_within(path, directory):
    """path が directory 自身または配下かを、実体パスで判定する。"""
    try:
        return os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(directory)]
        ) == os.path.realpath(directory)
    except (OSError, ValueError):
        return False


def removable_worktree_info(cwd, other_cwds=()):
    """終了時に削除対象となるリンク worktree の情報を返す。対象外なら None。

    メイン作業ツリーと Git 管理外は対象外。同じ worktree を別セッションが
    使っている場合は、最後のセッション終了時まで削除を保留する。
    """
    info = linked_worktree_info(cwd)
    if not info:
        return None
    if any(path_is_within(other_cwd, info["path"]) for other_cwd in other_cwds):
        return None
    return info


def worktree_changes(path):
    """worktree に残っている未コミットの変更（git status --porcelain の行）を返す。"""
    result = subprocess.run(
        [find_bin("git"), "-C", path, "status", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line.strip()]


def remove_session_worktree(cwd, other_cwds=(), force=False):
    """セッション専用のリンク worktree を安全に削除する。

    force が偽なら、未コミットの変更が残っている worktree は git が削除を拒否する。
    """
    info = removable_worktree_info(cwd, other_cwds)
    if not info:
        return False
    result = subprocess.run(
        [
            find_bin("git"),
            "--git-dir",
            info["git_common_dir"],
            "worktree",
            "remove",
            *(["--force"] if force else []),
            info["path"],
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(detail or "ワークツリーを削除できませんでした")
    return True


def conversation_log_path(tool, cwd, session_id):
    """cwd の会話ログから session_id のファイルを探す。見つからなければ空文字。"""
    if tool == "claude":
        project_dir = claude_project_dir(cwd)
        path = f"{HOME}/.claude/projects/{project_dir}/{session_id}.jsonl"
        return path if os.path.isfile(path) else ""
    for path in glob.glob(f"{HOME}/.codex/sessions/**/*.jsonl", recursive=True):
        head = codex_session_head(path)
        if head["id"] == session_id and head["cwd"] == cwd:
            return path
    return ""


# このスレッドで tmux が時間切れになった回数。呼び出し側の多くは例外を握りつぶして
# 既定値を返すので、応答しない tmux を何度も待たないための判定に使う
TMUX_CALLS = threading.local()


def tmux_timeouts():
    return getattr(TMUX_CALLS, "timeouts", 0)


def tmux_run(*args, input_text=None, timeout=10):
    try:
        return subprocess.run(
            [TMUX, *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        TMUX_CALLS.timeouts = tmux_timeouts() + 1
        raise


def _restorable_session(item):
    """永続化できる通常のAIセッションだけを正規化して返す。"""
    if item.get("ephemeral"):
        return None
    name = str(item.get("name", ""))
    tool = str(item.get("tool", ""))
    session_id = str(item.get("session_id", ""))
    cwd = str(item.get("cwd", ""))
    if (
        not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", name)
        or tool not in TOOLS
        or not re.fullmatch(r"[0-9a-f-]{36}", session_id)
        or not os.path.isabs(cwd)
    ):
        return None
    position = session_position(item)
    raw_history = item.get("thread_history")
    thread_history = [
        thread_id
        for thread_id in (raw_history if isinstance(raw_history, list) else [])
        if isinstance(thread_id, str) and re.fullmatch(r"[0-9a-f-]{36}", thread_id)
    ][-THREAD_HISTORY_LIMIT:]
    return {
        "name": name,
        "tool": tool,
        "cwd": cwd,
        "session_id": session_id,
        "thread_history": thread_history,
        "summary": str(item.get("summary", ""))[:200],
        "note": str(item.get("note", ""))[:1000],
        "position": position,
        "pull_request": str(item.get("pull_request", "")),
        "github_item": parse_github_item_metadata(item.get("github_item")),
        "bypass": bool(item.get("bypass")),
        "model": str(item.get("restore_model") or item.get("model") or ""),
    }


def _read_session_registry_unlocked():
    try:
        with open(SESSION_REGISTRY_PATH, encoding="utf-8") as source:
            payload = json.load(source)
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return []
    items = []
    for raw in payload.get("sessions", []):
        if isinstance(raw, dict):
            item = _restorable_session(raw)
            if item:
                items.append(item)
    return items


def load_session_registry():
    with SESSION_REGISTRY_LOCK:
        return _read_session_registry_unlocked()


def _write_session_registry_unlocked(items):
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    normalized = []
    seen = set()
    for raw in items:
        item = _restorable_session(raw)
        if not item or item["name"] in SESSION_REGISTRY_FORGOTTEN:
            continue
        identity = (item["tool"], item["session_id"])
        if identity in seen:
            continue
        seen.add(identity)
        normalized.append(item)
    payload = {"version": 1, "sessions": normalized}
    temporary = f"{SESSION_REGISTRY_PATH}.tmp-{uuid.uuid4().hex}"
    try:
        with open(temporary, "x", encoding="utf-8") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, SESSION_REGISTRY_PATH)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def save_session_registry(items):
    with SESSION_REGISTRY_LOCK:
        _write_session_registry_unlocked(items)


def upsert_registered_session(item):
    normalized = _restorable_session(item)
    if not normalized:
        return
    with SESSION_REGISTRY_LOCK:
        SESSION_REGISTRY_FORGOTTEN.discard(normalized["name"])
        items = _read_session_registry_unlocked()
        identity = (normalized["tool"], normalized["session_id"])
        items = [
            old
            for old in items
            if old["name"] != normalized["name"]
            and (old["tool"], old["session_id"]) != identity
        ]
        items.append(normalized)
        _write_session_registry_unlocked(items)


def update_registered_session(name, **changes):
    with SESSION_REGISTRY_LOCK:
        items = _read_session_registry_unlocked()
        changed = False
        for item in items:
            if item["name"] == name:
                item.update(changes)
                changed = True
        if changed:
            _write_session_registry_unlocked(items)


def forget_registered_session(name):
    with SESSION_REGISTRY_LOCK:
        SESSION_REGISTRY_FORGOTTEN.add(name)
        items = _read_session_registry_unlocked()
        remaining = [item for item in items if item["name"] != name]
        if len(remaining) != len(items):
            _write_session_registry_unlocked(remaining)


def live_registered_sessions():
    """重複復元を避けるため、現在の tmux セッションの名前と会話IDを返す。"""
    result = tmux_run("list-panes", "-a", "-F", "#{session_name}\t#{pane_current_path}")
    if result.returncode != 0:
        return []
    items = []
    seen = set()
    for line in result.stdout.splitlines():
        name, separator, cwd = line.partition("\t")
        if not separator or not name.startswith("agent-") or name in seen:
            continue
        seen.add(name)
        tool = tmux_run(
            "show-option", "-qv", "-t", name, "@launcher_tool"
        ).stdout.strip()
        session_id = tmux_run(
            "show-option", "-qv", "-t", name, "@launcher_session_id"
        ).stdout.strip()
        items.append({"name": name, "tool": tool, "session_id": session_id, "cwd": cwd})
    return items


def live_conversation_session(tool, session_id):
    """指定した会話を開いている tmux セッション名を返す。なければ空文字。"""
    for item in live_registered_sessions():
        if item["tool"] == tool and item["session_id"] == session_id:
            return item["name"]
    return ""


def restore_registered_sessions():
    """保存済み会話のうち tmux に存在しないものを resume で復元する。"""
    if not RESTORE_SESSIONS:
        return {"restored": [], "failed": []}
    stored = load_session_registry()
    if not stored:
        return {"restored": [], "failed": []}
    live = live_registered_sessions()
    live_names = {item["name"] for item in live}
    live_ids = {
        (item["tool"], item["session_id"])
        for item in live
        if item["tool"] in TOOLS and item["session_id"]
    }
    live_by_id = {
        (item["tool"], item["session_id"]): item
        for item in live
        if item["tool"] in TOOLS and item["session_id"]
    }
    resulting = []
    restored = []
    failed = []
    for item in stored:
        identity = (item["tool"], item["session_id"])
        if item["name"] in live_names or identity in live_ids:
            # 前回の復元直後にサーバだけ再起動した場合も、現在の tmux 名へ追随する。
            current = live_by_id.get(identity)
            resulting.append({**item, "name": current["name"]} if current else item)
            continue
        if not os.path.isdir(item["cwd"]):
            resulting.append(item)
            failed.append(
                {"name": item["name"], "error": "作業ディレクトリがありません"}
            )
            continue
        if not conversation_log_path(item["tool"], item["cwd"], item["session_id"]):
            resulting.append(item)
            failed.append({"name": item["name"], "error": "会話ログがありません"})
            continue
        cmd = [*TOOLS[item["tool"]], item["cwd"]]
        cmd += (
            ["--resume", item["session_id"]]
            if item["tool"] == "claude"
            else ["resume", item["session_id"]]
        )
        if item.get("model") and item["model"] != "default":
            cmd += ["--model", item["model"]]
        if item.get("bypass"):
            cmd += BYPASS_FLAGS[item["tool"]]
        try:
            launched = subprocess.run(
                cmd, capture_output=True, text=True, timeout=20, env={**os.environ}
            )
            if launched.returncode != 0:
                detail = (launched.stderr or launched.stdout or "").strip()
                raise RuntimeError(detail or "resumeに失敗しました")
            new_name = launcher_session_name(launched.stdout)
            if not new_name:
                raise RuntimeError("復元したセッション名を取得できませんでした")
            set_session_metadata(
                new_name,
                item["summary"],
                item["session_id"],
                item["bypass"],
                item["note"],
                item["position"] == "top",
                item["pull_request"],
                item["position"],
                item.get("model", ""),
                thread_history=item.get("thread_history") or (),
                github_item=item.get("github_item"),
            )
            restored_item = {**item, "name": new_name}
            resulting.append(restored_item)
            restored.append(new_name)
            live_ids.add(identity)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            resulting.append(item)
            failed.append({"name": item["name"], "error": str(exc)})
    save_session_registry(resulting)
    invalidate_session_cache()
    return {"restored": restored, "failed": failed}


def first_prompt_from_screen(output):
    for line in output.splitlines():
        text = line.strip()
        match = re.match(r"^[❯›]\s+(.+)$", text)
        if not match:
            continue
        prompt = " ".join(match.group(1).strip().split())
        if (
            prompt
            and prompt
            not in {
                "Explain this codebase",
                "Improve documentation in @filename",
            }
            and not prompt.startswith("/")
        ):
            return prompt[:100]
    return ""


def last_prompt_from_screen(output):
    for line in reversed(output.splitlines()):
        text = line.strip()
        match = re.match(r"^[❯›]\s+(.+)$", text)
        if not match:
            continue
        prompt = " ".join(match.group(1).strip().split())
        if (
            prompt
            and prompt
            not in {
                "Explain this codebase",
                "Improve documentation in @filename",
            }
            and not prompt.startswith("/")
        ):
            return prompt[:140]
    return ""


def requested_model(name):
    """Web から /model で切り替えた直後の暫定値を (名前, 送信時刻) で返す。"""
    raw = tmux_run("show-option", "-qv", "-t", name, "@launcher_model").stdout.strip()
    model, _, sent_at = raw.partition(" ")
    try:
        return model, float(sent_at)
    except ValueError:
        return model, 0.0


def current_model(name, exact, agent):
    """ログ・Webからの切替指示・起動オプションのうち、いちばん新しい情報を採る。"""
    logged, logged_at = (
        (exact.get("model", ""), exact.get("model_at", 0.0)) if exact else ("", 0.0)
    )
    # TUI 側で /model された場合はログの方が新しくなり、暫定値は自然に捨てられる。
    requested, requested_at = requested_model(name)
    if requested and requested_at > logged_at:
        return requested
    return logged or (agent["model"] if agent else "")


class SessionListError(RuntimeError):
    """tmux からセッション一覧を取得できなかった。0件とは区別する。"""


def _tmux_server_absent(stderr):
    """tmux サーバーが動いていない（＝セッションが0件）ときのエラーか。"""
    return "no server running" in stderr or (
        "error connecting to" in stderr
        and ("No such file" in stderr or "Connection refused" in stderr)
    )


def load_managed_sessions(persist=True):
    """ランチャーが作成した tmux セッションの一覧を返す。

    取得に失敗したときは空の一覧にせず SessionListError を送出する。
    """
    try:
        result = tmux_run(
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{pane_id}\t#{pane_current_path}\t#{pane_current_command}\t#{pane_tty}",
        )
        if result.returncode != 0:
            if _tmux_server_absent(result.stderr):
                return []
            raise SessionListError(result.stderr.strip() or "tmux がエラーを返しました")
        sessions = []
        seen = set()
        for line in result.stdout.splitlines():
            parts = line.split("\t", 4)
            if len(parts) != 5 or not parts[0].startswith("agent-") or parts[0] in seen:
                continue
            seen.add(parts[0])
            tool = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_tool"
            ).stdout.strip()
            bypass = (
                tmux_run(
                    "show-option", "-qv", "-t", parts[0], "@launcher_bypass"
                ).stdout.strip()
                == "1"
            )
            ephemeral = (
                tmux_run(
                    "show-option", "-qv", "-t", parts[0], "@launcher_ephemeral"
                ).stdout.strip()
                == "1"
            )
            summary = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_summary"
            ).stdout.strip()
            note = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_note"
            ).stdout.strip()
            pinned = (
                tmux_run(
                    "show-option", "-qv", "-t", parts[0], "@launcher_pinned"
                ).stdout.strip()
                == "1"
            )
            position = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_position"
            ).stdout.strip()
            if position not in SESSION_POSITIONS:
                position = "top" if pinned else "normal"
            pinned = position == "top"
            pull_request = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_pull_request"
            ).stdout.strip()
            github_item = parse_github_item_metadata(
                tmux_run(
                    "show-option", "-qv", "-t", parts[0], "@launcher_github_item"
                ).stdout.strip()
            )
            restore_model = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_restore_model"
            ).stdout.strip()
            agent = pane_agent({"tty_name": parts[4]})
            exact = None
            session_id = tmux_run(
                "show-option", "-qv", "-t", parts[0], "@launcher_session_id"
            ).stdout.strip()
            if not session_id and agent:
                session_id = agent["explicit_id"]
            thread_history = [
                thread_id
                for thread_id in tmux_run(
                    "show-option", "-qv", "-t", parts[0], "@launcher_thread_history"
                )
                .stdout.strip()
                .split(",")
                if thread_id
            ]
            if (
                agent
                and agent["tool"] == "codex"
                and session_id
                and agent.get("open_ids")
            ):
                # codex 0.151以降はターンごとに別スレッドへ書くことがある。
                # 現在書かれているスレッドが変わったら追従し、以前のスレッドは
                # 履歴として残してチャット表示でつなげる。
                live_id = codex_live_session_id(agent["open_ids"])
                if live_id and live_id != session_id:
                    thread_history = [
                        thread_id
                        for thread_id in thread_history
                        if thread_id not in (session_id, live_id)
                    ] + [session_id]
                    thread_history = thread_history[-THREAD_HISTORY_LIMIT:]
                    tmux_run(
                        "set-option",
                        "-t",
                        parts[0],
                        "@launcher_thread_history",
                        ",".join(thread_history),
                    )
                    session_id = live_id
                    tmux_run(
                        "set-option", "-t", parts[0], "@launcher_session_id", session_id
                    )
            # プロセスを特定できなくても、起動時に保存した tool と session_id が
            # あればログは解決できる（プロンプト付き起動の codex 等で agent が
            # 取れないことがある）。
            if agent or (tool and session_id):
                candidates = resume_candidates(
                    agent["tool"] if agent else tool, parts[2], session_id
                )
                if not session_id:
                    try:
                        started = time.mktime(
                            time.strptime(
                                parts[0].split("-", 3)[1]
                                + "-"
                                + parts[0].split("-", 3)[2],
                                "%Y%m%d-%H%M%S",
                            )
                        )
                        nearest = min(
                            candidates, key=lambda item: abs(item["created"] - started)
                        )
                        if abs(nearest["created"] - started) <= 120:
                            session_id = nearest["id"]
                            tmux_run(
                                "set-option",
                                "-t",
                                parts[0],
                                "@launcher_session_id",
                                session_id,
                            )
                    except (ValueError, IndexError):
                        pass
                exact = next(
                    (item for item in candidates if item["id"] == session_id), None
                )
            if exact:
                if not summary:
                    summary = exact["summary"]
            try:
                screen = capture_session(parts[0])
            except RuntimeError:
                screen = ""
            if not summary and screen:
                summary = first_prompt_from_screen(screen)
            last_message = exact["last_message"] if exact else ""
            if not last_message and screen:
                last_message = last_prompt_from_screen(screen)
            if not last_message:
                last_message = summary
            log_path = exact.get("path", "") if exact else ""
            history_paths = [
                found
                for found in (
                    find_log_by_id(tool or parts[3], thread_id)
                    for thread_id in thread_history
                    if thread_id != session_id
                )
                if found and found != log_path
            ]
            running = screen_is_running(screen, tool or parts[3])
            sessions.append(
                {
                    "name": parts[0],
                    "pane_id": parts[1],
                    "cwd": parts[2],
                    "command": parts[3],
                    "tool": tool or parts[3],
                    "summary": summary,
                    "last_message": last_message,
                    "log_path": log_path,
                    "thread_history": thread_history,
                    "history_paths": history_paths,
                    "note": note,
                    "pinned": pinned,
                    "position": position,
                    "pull_request": pull_request,
                    "github_item": github_item,
                    "session_id": session_id,
                    "bypass": bypass,
                    "ephemeral": ephemeral,
                    "running": running,
                    "cli_update": codex_update_status(screen, tool or parts[3]),
                    "background": "" if running else screen_background_label(screen),
                    "background_work": ""
                    if running
                    else screen_background_work(screen),
                    "model": current_model(parts[0], exact, agent),
                    "restore_model": restore_model,
                    "context": exact.get("context") if exact else None,
                    "artifacts": session_artifacts(log_path, tool or parts[3]),
                }
            )
        # 動いていないセッションは返事を待っている。新しい順のまま上へ寄せる。
        # バックグラウンド監視中は返事を求めていないので実行中と同じ扱い。
        sessions.sort(key=lambda item: item["name"], reverse=True)
        sessions.sort(key=lambda item: bool(item["running"] or item["background"]))
        sessions.sort(key=lambda item: SESSION_POSITION_ORDER[session_position(item)])
        if persist:
            try:
                save_session_registry(sessions)
            except OSError as exc:
                # 永続化に失敗しても、動いているセッション一覧は表示し続ける。
                print(
                    f"[registry] セッションを保存できませんでした: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
        return sessions
    except subprocess.TimeoutExpired as exc:
        raise SessionListError("tmux の応答がありません") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise SessionListError(str(exc)) from exc


def fill_session_cache():
    while True:
        with SESSION_CACHE_LOCK:
            generation = SESSION_CACHE["generation"]
        error = ""
        try:
            items = load_managed_sessions()
        except SessionListError as exc:
            items = None
            error = str(exc)
            print(
                f"[sessions] 一覧を取得できませんでした: {error}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:
            # loading を握ったまま死ぬと以降の更新が止まるので必ず戻す。
            with SESSION_CACHE_LOCK:
                SESSION_CACHE["loading"] = False
            raise
        with SESSION_CACHE_LOCK:
            if SESSION_CACHE["generation"] != generation:
                # 読み込み中に起動/終了があった。tmux を見る前の古い一覧を
                # 確定させると起動直後の /terminal が 404 になるので読み直す。
                continue
            # 失敗したときは前回の一覧を残す。空にすると全セッションが消えて見える。
            if items is not None:
                SESSION_CACHE["items"] = items
            SESSION_CACHE["error"] = error
            SESSION_CACHE["loaded"] = True
            SESSION_CACHE["expires"] = time.time() + SESSION_CACHE_TTL
            SESSION_CACHE["loading"] = False
            return


def managed_sessions():
    """操作や検証に使うセッション一覧。取得に失敗している間は空を返す。

    前回の一覧の会話IDや作業場所は古いかもしれず、それで再起動や終了をすると
    別の会話や作業ツリーを操作しうる。前回の一覧が要る表示側は session_list を使う。
    """
    items, error = session_list()
    return [] if error else items


def session_list():
    """(セッション一覧, 取得に失敗したときの説明) を返す。

    期限切れでも古い値を即返し、更新は裏で回す。
    1秒間隔のポーリングと重い再構築がぶつかると画面が固まるため、
    リクエストは待たせない。
    """
    with SESSION_CACHE_LOCK:
        if SESSION_CACHE["expires"] > time.time():
            return SESSION_CACHE["items"], SESSION_CACHE["error"]
        loaded = SESSION_CACHE["loaded"]
        start = not SESSION_CACHE["loading"]
        if start:
            SESSION_CACHE["loading"] = True
    if loaded:
        # 返せる値があるので更新はバックグラウンドに逃がす。
        if start:
            threading.Thread(target=fill_session_cache, daemon=True).start()
        with SESSION_CACHE_LOCK:
            return SESSION_CACHE["items"], SESSION_CACHE["error"]
    if start:
        fill_session_cache()
    else:
        # 別スレッドが初回ロード中。完了を待つ以外に返せる値がない。
        deadline = time.time() + 15
        while time.time() < deadline:
            with SESSION_CACHE_LOCK:
                if SESSION_CACHE["loaded"]:
                    break
            time.sleep(0.05)
    with SESSION_CACHE_LOCK:
        error = SESSION_CACHE["error"]
        if not SESSION_CACHE["loaded"] and not error:
            error = "セッション一覧の取得が終わっていません"
        return SESSION_CACHE["items"], error


def invalidate_session_cache():
    # loaded を落として次の取得を同期ロードにする。
    # 起動/終了直後は古い一覧を返さず、確実に反映させたい。
    with SESSION_CACHE_LOCK:
        SESSION_CACHE["expires"] = 0
        SESSION_CACHE["loaded"] = False
        SESSION_CACHE["generation"] += 1


def register_live_sessions_for_restore():
    """サーバー起動時に、既存 tmux セッションを復元レジストリへ合流する。"""
    try:
        sessions = load_managed_sessions(persist=False)
    except SessionListError as exc:
        # 合流できなくても、保存済みセッションの復元は続ける。
        print(
            f"[registry] 起動中の一覧を取得できませんでした: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 0
    registered = 0
    for item in sessions:
        if _restorable_session(item):
            upsert_registered_session(item)
            registered += 1
    return registered


def session_missing():
    """対象のセッションが無いときの (説明, HTTPステータス)。"""
    with SESSION_CACHE_LOCK:
        unavailable = SESSION_CACHE["error"] or not SESSION_CACHE["loaded"]
    if unavailable:
        return (
            "セッション一覧を取得できません。少し待ってからやり直してください",
            503,
        )
    return "セッションが見つかりません", 404


def valid_session(name):
    if not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", name or ""):
        return False
    return any(item["name"] == name for item in managed_sessions())


def other_tmux_cwds(name):
    """終了対象以外の tmux pane が使っているディレクトリを返す。"""
    result = tmux_run("list-panes", "-a", "-F", "#{session_name}\t#{pane_current_path}")
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or "他のセッションの作業場所を確認できませんでした"
        )
    cwds = []
    for line in result.stdout.splitlines():
        session_name, separator, pane_cwd = line.partition("\t")
        if separator and session_name != name and pane_cwd:
            cwds.append(pane_cwd)
    return cwds


class DirtyWorktreeError(RuntimeError):
    """終了しようとしたセッションの worktree に未コミットの変更が残っている。"""

    def __init__(self, path, changes):
        super().__init__("ワークツリーに未コミットの変更が残っています")
        self.path = path
        self.changes = changes


def terminate_session(name, cwd, worktree="auto"):
    """tmux セッションを終了し、専用 worktree があれば続けて削除する。

    worktree の扱い:
    - "auto": 変更が残っていれば終了せずに DirtyWorktreeError を送出し、利用者に選ばせる
    - "force": 変更を破棄して削除する
    - "keep": worktree は残してセッションだけ終了する
    """
    # キャッシュされた管理セッション一覧ではなく tmux の現在値を見る。
    # 別 pane が同じ worktree を利用中なら、削除を保留するために必要になる。
    other_cwds = other_tmux_cwds(name)
    if worktree == "auto":
        info = removable_worktree_info(cwd, other_cwds)
        changes = worktree_changes(info["path"]) if info else []
        if changes:
            raise DirtyWorktreeError(info["path"], changes)
    result = tmux_run("kill-session", "-t", name)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "終了できませんでした")
    # 明示的に終了したセッションは、次回のPC起動で復元しない。
    forget_registered_session(name)
    invalidate_session_cache()
    if worktree == "keep":
        return False
    try:
        return remove_session_worktree(cwd, other_cwds, force=worktree == "force")
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        raise RuntimeError(
            f"セッションは終了しましたが、ワークツリーを削除できませんでした: {exc}"
        ) from exc


def project_dir(cwd):
    """セッションをまとめるプロジェクトのルートディレクトリを返す。

    worktree やリポジトリ配下のサブディレクトリは作成元リポジトリへまとめ、
    Git管理外のディレクトリはそのディレクトリ自体を使う。
    """
    path = (cwd or "").rstrip("/")
    if not path:
        return ""
    with REPO_LABEL_LOCK:
        cached = REPO_LABEL_CACHE.get(path)
    if cached is not None:
        return cached
    root = resume_group_dir(path).rstrip("/") or path
    with REPO_LABEL_LOCK:
        REPO_LABEL_CACHE[path] = root
    return root


def dir_label(cwd):
    """セッション一覧に出すリポジトリ名を返す。

    フルパスは長いので名前だけにする。worktree やリポジトリ配下の
    サブディレクトリも、作成元リポジトリの名前へまとめる。
    Git管理外のディレクトリはそのディレクトリ名を使う。
    """
    root = project_dir(cwd)
    return os.path.basename(root) or root


def worktree_label(cwd):
    """プロジェクトのルート以外で動くセッションの作業場所を短く返す。

    リポジトリ配下のサブディレクトリは相対パス、別の場所にある worktree は
    ディレクトリ名にする。ルートそのものなら空文字。
    """
    path = (cwd or "").rstrip("/")
    if not path:
        return ""
    real_path = os.path.realpath(path)
    real_root = os.path.realpath(project_dir(path))
    if real_path == real_root:
        return ""
    # Agent Deck が Issue / PR 用に作った worktree は名前が長いので番号で示す。
    record = worktree_record(real_path)
    if record and record["path"] == real_path:
        kind = "Issue" if record["kind"] == "issue" else "PR"
        return f"{kind} #{record['number']}"
    if path_is_within(real_path, real_root):
        return os.path.relpath(real_path, real_root)
    return os.path.basename(path)


def session_position(item):
    """一覧での手動配置を返す。旧 pinned データも先頭固定として扱う。"""
    position = item.get("position")
    if position in SESSION_POSITIONS:
        return position
    return "top" if item.get("pinned") else "normal"


def position_button_html(item, language="ja"):
    position = session_position(item)
    icon = {"top": "📌", "normal": "↕", "later": "↓"}[position]
    state_class = " placed" if position != "normal" else ""
    return (
        f'<button type="button" class="side-position{state_class}" '
        f'data-position="{position}" aria-label="{translate("並び位置を変更", language)}" '
        f'title="{translate("並び位置を変更", language)}">{icon}</button>'
    )


def tool_label(tool):
    """ツール名の表示HTML。公式アイコンがあれば画像、無ければテキスト。"""
    escaped = html.escape(tool)
    if tool in TOOL_ICONS:
        return (
            f'<img class="tool" src="/tool-icon/{escaped}.png" '
            f'alt="{escaped}" title="{escaped}">'
        )
    return f'<span class="tool">{escaped}</span>'


def github_item_label(item):
    kind = "Issue" if item["kind"] == "issue" else "PR"
    label = f"{kind} #{item['number']}"
    return f"{label} {item['title']}" if item["title"] else label


def github_item_link_html(item):
    """起動元のIssue / PRのタイトルを、GitHubを開くカード見出しとして返す。"""
    item = github_item_metadata(item)
    if not item:
        return ""
    label = github_item_label(item)
    return (
        '<a class="github-item" target="_blank" rel="noopener" '
        f'href="{html.escape(item["url"], quote=True)}" '
        f'title="{html.escape(label, quote=True)}">'
        f"{html.escape(item['title'] or label)}"
        '<span class="github-item-open" aria-hidden="true"> ↗</span></a>'
    )


LATER_GROUP_KEY = "__later__"
# プロジェクト見出しに件数を出す状態。自分の対応が要るものを先に並べる。
PROJECT_STATUS_DOTS = (
    ("need", "要対応"),
    ("ask", "選択待ち"),
    ("wait", "返事待ち"),
    ("run", "考え中"),
)


def sidebar_project_groups(sessions):
    """サイドバーのツリー用に、セッションをプロジェクトごとにまとめる。

    プロジェクトはパス順に固定し、各プロジェクト内では一覧本来の順序を保つ。
    後回しはプロジェクトを問わず末尾へ集める。
    """
    groups = {}
    later = []
    ordered = sorted(
        sessions, key=lambda item: SESSION_POSITION_ORDER[session_position(item)]
    )
    for item in ordered:
        if session_position(item) == "later":
            later.append(item)
            continue
        root = project_dir(item["cwd"]) or item["cwd"]
        groups.setdefault(root, []).append(item)
    return sorted(groups.items()), later


def session_card_html(item, active, label, status, language="ja"):
    """ツリー内のセッション1件分のHTML。label はツール名の横に出す作業場所。"""
    status_text, status_class = status
    keep = " f-keep" if status_class in ("need", "ask", "wait") else ""
    position = session_position(item)
    # 最初のプロンプトでセッションを識別し、最終メッセージは同じでなければ添える。
    first = item["summary"]
    last = item["last_message"]
    lines = f'<small class="first">{html.escape(first)}</small>' if first else ""
    if last and last != first:
        lines += f"<small>{html.escape(last)}</small>"
    if item.get("note"):
        lines += f'<small class="note">📝 {html.escape(item["note"])}</small>'
    lines += artifact_chips(item.get("artifacts", []))
    dir_html = (
        f'<span class="dir" title="{html.escape(item["cwd"], quote=True)}">'
        f"{html.escape(label)}</span>"
        if label
        else ""
    )
    issue_link = github_item_link_html(item.get("github_item"))
    link_class = " ".join(
        name
        for name, enabled in (
            ("active", item["name"] == active),
            ("has-issue", bool(issue_link)),
        )
        if enabled
    )
    return (
        f'<div class="session-card{keep}{" is-later" if position == "later" else ""}" '
        f'data-session="{html.escape(item["name"])}" '
        f'data-status="{status_class}">{issue_link}'
        f'<a class="{link_class}" '
        f'href="/terminal?session={urllib.parse.quote(item["name"])}">'
        f"<strong>{tool_label(item['tool'])}{dir_html}"
        f'<span class="st st-{status_class}">'
        f"{html.escape(translate(status_text, language))}</span>"
        f"{context_chip(item.get('context'))}</strong>"
        f"{lines}</a>{position_button_html(item, language)}</div>"
    )


def project_group_html(
    key, name_html, cards, statuses, language="ja", title="", extra="", css_class=""
):
    """プロジェクト1つ分の折りたたみ見出しとセッション一覧のHTML。

    statuses は所属セッションの状態クラスの一覧。
    """
    keep = " f-keep" if any(cls in ("need", "ask", "wait") for cls in statuses) else ""
    dots = "".join(
        f'<span class="pd st-{cls}" title="{translate(label, language)}">'
        f"{statuses.count(cls)}</span>"
        for cls, label in PROJECT_STATUS_DOTS
        if cls in statuses
    )
    title_attr = f' title="{html.escape(title, quote=True)}"' if title else ""
    classes = f"project-group{keep}" + (f" {css_class}" if css_class else "")
    drag_handle = (
        '<span class="project-drag" draggable="true" role="button" tabindex="0" '
        f'aria-label="{translate("ディレクトリを並び替え", language)}" '
        f'title="{translate("ドラッグまたは上下キーで並び替え", language)}">⠿</span>'
        if key != LATER_GROUP_KEY
        else ""
    )
    return (
        f'<section class="{classes}" data-project="{html.escape(key, quote=True)}">'
        '<div class="project-head">'
        f"{drag_handle}"
        f'<button type="button" class="project-toggle" aria-expanded="true"{title_attr}>'
        '<span class="chev" aria-hidden="true">▾</span>'
        f'{name_html}<small class="project-count">{len(statuses)}</small>'
        f'<span class="project-dots">{dots}</span></button>{extra}</div>'
        f'<div class="project-items">{cards}</div></section>'
    )


def build_sidebar(active, language="ja"):
    """2ペイン表示のサイドバーHTMLを組み立てる。activeは選択中のセッション名。"""
    new_label = translate("＋ 新規起動", language)
    sidebar = (
        f'<a class="new-link new-link-desktop" href="/">{new_label}</a>'
        f'<a class="new-link new-link-mobile" href="/new">{new_label}</a>'
    )
    sidebar += (
        '<form id="global-search" role="search">'
        f'<input type="search" id="global-search-input" minlength="2" maxlength="200" '
        f'placeholder="{translate("すべての会話を検索", language)}" '
        f'aria-label="{translate("すべての会話を検索", language)}">'
        f'<button type="submit" aria-label="{translate("検索", language)}" '
        f'title="{translate("検索", language)}">⌕</button>'
        f'<button type="button" id="global-search-clear" '
        f'aria-label="{translate("検索を閉じる", language)}" '
        f'title="{translate("検索を閉じる", language)}" hidden>×</button></form>'
        '<div id="global-search-status" aria-live="polite"></div>'
        '<div id="global-search-results" hidden></div>'
    )
    if not active:
        # 一覧ページだけ、判断待ちを1行ずつまとめて上に出す（中身はJSが描く）
        sidebar += (
            f'<a class="decisions-back" href="/">{translate("‹ セッション一覧", language)}</a>'
            '<section id="decision-queue" aria-live="polite" hidden></section>'
        )
    sidebar += (
        '<label class="filter-toggle"><input type="checkbox" id="filter-need">'
        f"{translate('要対応のみ表示', language)}</label>"
    )
    sessions, list_error = session_list()
    # 状態判定はログやtmuxを読むので、セッションごとに1回だけ行う。
    states, list_error = sidebar_states(sessions, list_error)
    status = {name: state[:2] for name, state in states.items()}
    notice = "セッション一覧を取得できません。前回の状態を表示しています"
    sidebar += (
        f'<p id="list-notice" role="status"{"" if list_error else " hidden"}>'
        f"{translate(notice, language)}</p>"
        '<div id="side-sessions">'
    )
    groups, later = sidebar_project_groups(sessions)
    for root, items in groups:
        name = os.path.basename(root) or root
        new_title = translate("このプロジェクトで新規起動", language)
        sidebar += project_group_html(
            root,
            f'<span class="project-name">{html.escape(name)}</span>',
            "".join(
                session_card_html(
                    item,
                    active,
                    worktree_label(item["cwd"]),
                    status[item["name"]],
                    language,
                )
                for item in items
            ),
            [status[item["name"]][1] for item in items],
            language,
            title=root,
            extra=(
                f'<a class="project-new" '
                f'href="/new?dir={html.escape(urllib.parse.quote(root, safe=""))}" '
                f'title="{new_title}" aria-label="{new_title}">＋</a>'
            ),
        )
    if later:
        sidebar += project_group_html(
            LATER_GROUP_KEY,
            f'<span class="project-name">{translate("後回し", language)}</span>',
            "".join(
                session_card_html(
                    item,
                    active,
                    " / ".join(
                        part
                        for part in (
                            dir_label(item["cwd"]),
                            worktree_label(item["cwd"]),
                        )
                        if part
                    ),
                    status[item["name"]],
                    language,
                )
                for item in later
            ),
            [status[item["name"]][1] for item in later],
            language,
            css_class="later-group",
        )
    sidebar += "</div>"
    # バージョンとAI使用量は一覧が短いときもサイドバー最下部へ置く。
    sidebar += (
        '<div id="sidebar-footer"><div id="app-meta">'
        f"<span>Agent Deck v{html.escape(VERSION)}</span>"
        f'<button type="button" id="app-update" hidden>'
        f"{translate('アップデート', language)}</button>"
        f"{bug_report_link_html(language)}"
        '<small id="update-status"></small></div>'
        '<div id="ai-usage" hidden></div></div>'
    )
    return sidebar


def sidebar_heading_html(language="ja", settings_active=False):
    active = " active" if settings_active else ""
    return (
        '<h2><a class="sidebar-brand" href="/">'
        f'<img class="app-logo" src="/favicon.svg?v={urllib.parse.quote(VERSION)}" '
        'alt="">Agent Deck</a>'
        f'<a class="settings-link{active}" href="/settings" '
        f'aria-label="{translate("設定", language)}" '
        f'title="{translate("設定", language)}">⚙ '
        f"{translate('設定', language)}</a></h2>"
    )


# AI使用量の表示（任意機能）。config の usage_command に、使用量JSONを標準出力へ
# 出すコマンドを設定すると有効になる。期待する形式は
# {"providers": [{"name", "ok", "rows": [{"label", "percent", "reset_label",
# "level"}], "extra", "stale", "message"}]}（tools/ai-usage の --json 互換）。
USAGE_COMMAND = CONFIG.get("usage_command", "")
USAGE_TTL_SEC = 300  # 使用量APIは非公開なので叩きすぎない
USAGE_ERROR_TTL_SEC = 30  # 一時エラーは長時間キャッシュせず早めに回復させる
USAGE_CACHE = {"data": None, "at": 0.0}
USAGE_LOCK = threading.Lock()


def usage_data():
    """usage_command の実行結果をTTL付きで返す。未設定・失敗時は None か古い値。"""
    if not USAGE_COMMAND:
        return None
    with USAGE_LOCK:
        cached = USAGE_CACHE["data"]
        ttl = (
            USAGE_TTL_SEC
            if isinstance(cached, dict) and cached.get("providers")
            else USAGE_ERROR_TTL_SEC
        )
        if cached is not None and time.time() - USAGE_CACHE["at"] < ttl:
            return cached
        try:
            result = subprocess.run(
                USAGE_COMMAND, shell=True, capture_output=True, text=True, timeout=25
            )
            data = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return cached
        if not isinstance(data, dict):
            return cached
        USAGE_CACHE.update(data=data, at=time.time())
        return data


def localize_usage_data(data, language):
    """使用量JSONの既知ラベルだけを翻訳し、provider固有の値は保持する。"""
    if language == "ja" or not isinstance(data, dict):
        return data
    localized = {**data, "providers": []}
    for provider in data.get("providers") or []:
        provider = dict(provider)
        for field in ("rows",):
            provider[field] = [
                localize_usage_item(item, language)
                for item in provider.get(field) or []
            ]
        if provider.get("extra"):
            provider["extra"] = localize_usage_item(provider["extra"], language)
        localized["providers"].append(provider)
    return localized


USAGE_LABEL_TEMPLATES = (
    (re.compile(r"週間枠 \((.+)\)"), "週間枠 ({})"),
    (re.compile(r"(\d+)時間枠"), "{}時間枠"),
    (re.compile(r"(\d+)日枠"), "{}日枠"),
)


def localize_usage_label(label, language):
    """静的ラベルは完全一致で、モデル名や時間数を含む動的ラベルは雛形で翻訳する。"""
    translated = translate(label, language)
    if translated != label:
        return translated
    for pattern, template in USAGE_LABEL_TEMPLATES:
        match = pattern.fullmatch(label)
        if match:
            return translate(template, language).replace("{}", match.group(1))
    return label


def localize_usage_item(item, language):
    localized = dict(item)
    localized["label"] = localize_usage_label(localized.get("label", ""), language)
    reset_label = localized.get("reset_label", "")
    reset_prefix = "リセット "
    if reset_label.startswith(reset_prefix):
        localized["reset_label"] = (
            translate(reset_prefix, language) + reset_label[len(reset_prefix) :]
        )
    return localized


def capture_session(name):
    result = tmux_run("capture-pane", "-p", "-J", "-S", "-", "-t", name)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "画面を取得できませんでした")
    return result.stdout


def fast_mode_enabled(name):
    tail = "\n".join(capture_session(name).splitlines()[-20:])
    return bool(re.search(r"\bfast\s+·", tail))


def pasted_upload_image_paths(value):
    """Web入力に含まれるアップロード済み画像の絶対パスを返す。"""
    paths = []
    for line in value.splitlines():
        match = re.fullmatch(r"\s*添付画像[:：]\s*(/\S+)\s*", line)
        if not match:
            continue
        path = match.group(1)
        if any(
            path.startswith(prefix + "/uploads/") for prefix in UPLOAD_PATH_PREFIXES
        ):
            paths.append(path)
    return paths


def wait_for_claude_image_paste(name, paths, before_screen):
    """Claude TUI が画像パスを添付トークンへ変換するまで待つ。"""
    before_numbers = [
        int(value) for value in re.findall(r"\[Image #(\d+)\]", before_screen)
    ]
    before_max = max(before_numbers, default=0)
    saw_raw_path = False
    deadline = time.monotonic() + min(15.0, 3.0 + 0.75 * len(paths))
    while time.monotonic() < deadline:
        try:
            screen = capture_session(name)
        except RuntimeError:
            break
        raw_path_visible = any(path in screen for path in paths)
        saw_raw_path = saw_raw_path or raw_path_visible
        image_numbers = [
            int(value) for value in re.findall(r"\[Image #(\d+)\]", screen)
        ]
        converted = max(image_numbers, default=0) > before_max
        # 変換前のパス表示を一度観測できた場合と、変換が速くて観測できなかった
        # 場合（新しい Image トークンが現れた）の両方を扱う。
        if not raw_path_visible and (saw_raw_path or converted):
            return
        time.sleep(0.1)


def send_session_text(name, value, enter=True):
    fast_command = re.fullmatch(r"/fast(?:\s+(on|off|status))?", value.strip())
    if fast_command:
        action = fast_command.group(1) or "toggle"
        enabled = fast_mode_enabled(name)
        if action == "status":
            return f"Fast mode: {'ON' if enabled else 'OFF'}"
        if action in {"on", "off"} and enabled == (action == "on"):
            return f"Fast modeは既に{'ON' if enabled else 'OFF'}です"
        value = "/fast"
    # Codex/Claudeのスラッシュコマンドはペーストだと通常プロンプト扱いに
    # なるため、1行のコマンドだけは実際のキー入力として送る。
    if value.startswith("/") and "\n" not in value:
        # TUIに残った入力を消し、各文字を個別のキーイベントとして送る。
        tmux_run("send-keys", "-t", name, "C-u")
        time.sleep(0.1)
        for character in value:
            typed = tmux_run("send-keys", "-l", "-t", name, character)
            if typed.returncode != 0:
                raise RuntimeError(typed.stderr.strip() or "入力を送信できませんでした")
            time.sleep(0.035)
        if enter:
            time.sleep(0.2)
            tmux_run("send-keys", "-t", name, "Enter")
            if fast_command:
                time.sleep(0.2)
                tmux_run("send-keys", "-t", name, "Enter")
        return "Fast modeを切り替えました" if fast_command else None
    bash_mode = value.startswith("!") and "\n" not in value
    if bash_mode:
        # ! はキー入力でないと TUI の bash モードに切り替わらない。モードだけ
        # キーで開き、コマンド本体は下のペースト経路に流す（1文字ずつより速い）。
        tmux_run("send-keys", "-t", name, "C-u")
        time.sleep(0.1)
        opened = tmux_run("send-keys", "-l", "-t", name, "!")
        if opened.returncode != 0:
            raise RuntimeError(opened.stderr.strip() or "入力を送信できませんでした")
        time.sleep(0.2)
        value = value[1:].lstrip()
        if not value:
            return None
    if enter and not bash_mode:
        # Esc割り込みでTUIの入力行に復元されたメッセージ等が残っていると、
        # 貼り付けた本文と連結されて送信されてしまう。送信時は先にクリアする。
        tmux_run("send-keys", "-t", name, "C-u")
        time.sleep(0.1)
    image_paths = pasted_upload_image_paths(value) if enter and not bash_mode else []
    claude_image_paste = False
    before_screen = ""
    if image_paths:
        tool = tmux_run("show-option", "-qv", "-t", name, "@launcher_tool")
        claude_image_paste = tool.returncode == 0 and tool.stdout.strip() == "claude"
        if claude_image_paste:
            try:
                before_screen = capture_session(name)
            except RuntimeError:
                claude_image_paste = False
    buffer_name = "web-" + uuid.uuid4().hex
    loaded = tmux_run("load-buffer", "-b", buffer_name, "-", input_text=value)
    if loaded.returncode != 0:
        raise RuntimeError(loaded.stderr.strip() or "入力を送信できませんでした")
    try:
        # -p: TUI が bracketed paste を要求していれば制御コード付きで貼る。
        # これが無いと複数行テキストの改行が TUI 側で落ちる。
        pasted = tmux_run("paste-buffer", "-d", "-p", "-b", buffer_name, "-t", name)
        if pasted.returncode != 0:
            raise RuntimeError(pasted.stderr.strip() or "入力を送信できませんでした")
        if enter:
            # Codex/Claude の TUI が貼り付けイベントを処理してから Enter を送る。
            # 直後に送ると Enter が先に処理され、文字だけ入力欄に残ることがある。
            # Claude の画像はパスから添付トークンへの変換が非同期なので、変換完了を
            # 画面で確認する。特に長い会話では固定の短い待ち時間だと画像だけ残る。
            if claude_image_paste:
                wait_for_claude_image_paste(name, image_paths, before_screen)
            else:
                # bash モードは切り替え直後で描画が重なるため、少し長めに待つ。
                time.sleep(0.3 if bash_mode else 0.15)
            tmux_run("send-keys", "-t", name, "Enter")
    finally:
        tmux_run("delete-buffer", "-b", buffer_name)
    return None


def send_custom_answer_text(name, value):
    """Claude の Other 自由入力欄へ回答をキー入力として送る。"""
    # AskUserQuestion の自由入力欄は bracketed paste を受け付けないため、
    # 通常メッセージ用の send_session_text は使えない。改行やタブは Enter/Tab の
    # 操作として解釈されるので、回答が途中で確定しないよう空白へ置き換える。
    value = re.sub(r"[\r\n\t]+", " ", value)
    # まとめて流すと Claude Code 2.1.260 の入力処理が文字を取りこぼすため、
    # 実際のキーボード入力に近い間隔で1文字ずつ送る。
    for character in value:
        typed = tmux_run("send-keys", "-l", "-t", name, character)
        if typed.returncode != 0:
            raise RuntimeError(typed.stderr.strip() or "入力を送信できませんでした")
        time.sleep(0.035)
    time.sleep(0.2)
    submitted = tmux_run("send-keys", "-t", name, "Enter")
    if submitted.returncode != 0:
        raise RuntimeError(submitted.stderr.strip() or "入力を送信できませんでした")


def cleanup_uploads(max_age=90 * 24 * 60 * 60):
    cutoff = time.time() - max_age
    try:
        for session_name in os.listdir(UPLOAD_DIR):
            session_dir = os.path.join(UPLOAD_DIR, session_name)
            if not os.path.isdir(session_dir):
                continue
            for filename in os.listdir(session_dir):
                path = os.path.join(session_dir, filename)
                try:
                    if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                        os.unlink(path)
                except OSError:
                    pass
            try:
                os.rmdir(session_dir)
            except OSError:
                pass
    except OSError:
        pass


def save_uploaded_image(data, content_type, session_name):
    image_types = {
        "image/png": (".png", (b"\x89PNG\r\n\x1a\n",)),
        "image/jpeg": (".jpg", (b"\xff\xd8\xff",)),
        "image/gif": (".gif", (b"GIF87a", b"GIF89a")),
        "image/webp": (".webp", (b"RIFF",)),
    }
    media_type = content_type.split(";", 1)[0].lower()
    if media_type not in image_types:
        # OSやブラウザによっては、写真のD&D時にContent-Typeが空または
        # application/octet-streamになる。対応画像なら実データから形式を補う。
        media_type = next(
            (
                candidate
                for candidate, (_, signatures) in image_types.items()
                if any(data.startswith(signature) for signature in signatures)
                and (candidate != "image/webp" or data[8:12] == b"WEBP")
            ),
            "",
        )
        if not media_type:
            raise ValueError("PNG・JPEG・GIF・WebP画像のみ添付できます")
    if not data or len(data) > 15 * 1024 * 1024:
        raise ValueError("画像は15MBまでです")
    extension, signatures = image_types[media_type]
    if not any(data.startswith(signature) for signature in signatures):
        raise ValueError("画像データを確認できませんでした")
    if media_type == "image/webp" and data[8:12] != b"WEBP":
        raise ValueError("画像データを確認できませんでした")
    cleanup_uploads()
    session_dir = os.path.join(UPLOAD_DIR, session_name)
    os.makedirs(session_dir, mode=0o700, exist_ok=True)
    filename = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}{extension}"
    path = os.path.join(session_dir, filename)
    with open(path, "xb") as output:
        output.write(data)
    os.chmod(path, 0o600)
    return path


# 画像は Claude の読み込み上限に合わせて 15MB のまま。それ以外（動画など）は
# リクエスト本文をメモリに載せずディスクへ流し込むので大きめまで受け付ける。
MAX_FILE_UPLOAD_BYTES = 1024 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 1024 * 1024


def save_uploaded_file(source, filename, session_name, length=None):
    """画像以外も含む任意ファイルを保存し、TUI に読ませるパスを返す。

    source は bytes か読み取り可能なストリーム。ストリームなら length バイトを
    チャンクごとに書き出す（動画のような大きいファイルでもメモリを圧迫しない）。
    """
    if isinstance(source, (bytes, bytearray)):
        length = len(source)
        source = io.BytesIO(source)
    if not length or length > MAX_FILE_UPLOAD_BYTES:
        raise ValueError("ファイルは1GBまでです")
    base = os.path.basename(filename or "").strip()
    # パス区切り・制御文字・空白を潰し、先頭ドットを除いて隠しファイル化を防ぐ
    base = re.sub(r"[\\/\x00-\x1f\x7f\s]+", "_", base).lstrip(".")[:80]
    if not base:
        raise ValueError("ファイル名を確認できませんでした")
    cleanup_uploads()
    session_dir = os.path.join(UPLOAD_DIR, session_name)
    os.makedirs(session_dir, mode=0o700, exist_ok=True)
    unique = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    path = os.path.join(session_dir, f"{unique}-{base}")
    remaining = length
    try:
        with open(path, "xb") as output:
            os.chmod(path, 0o600)
            while remaining > 0:
                chunk = source.read(min(UPLOAD_CHUNK_BYTES, remaining))
                if not chunk:
                    raise ValueError("アップロードが途中で切れました")
                output.write(chunk)
                remaining -= len(chunk)
    except BaseException:
        # 途中で切れた・書けなかったファイルは中途半端に残さない
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def save_handoff(item):
    """別ツールへ渡す会話記録をローカルの Markdown として保存する。"""
    cleanup_uploads()
    session_dir = os.path.join(UPLOAD_DIR, item["name"])
    os.makedirs(session_dir, mode=0o700, exist_ok=True)
    filename = f"{time.strftime('%Y%m%d-%H%M%S')}-handoff-{uuid.uuid4().hex[:8]}.md"
    path = os.path.join(session_dir, filename)
    messages = session_messages(
        item.get("log_path", ""),
        item["tool"],
        history=item.get("history_paths") or (),
    )
    transcript = session_transcript(messages, item["tool"])
    content = (
        "# AI セッション引き継ぎ\n\n"
        f"- 引き継ぎ元: {item['tool']}\n"
        f"- 作業ディレクトリ: {item['cwd']}\n"
        f"- 作成日時: {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}\n\n"
        "## 会話履歴\n\n"
        f"{transcript or '会話履歴を取得できませんでした。'}\n"
    )
    with open(path, "x", encoding="utf-8") as output:
        output.write(content)
    os.chmod(path, 0o600)
    return path


def launcher_session_name(output):
    match = re.search(r"\bsession (agent-[A-Za-z0-9_.-]+)\)?", output or "")
    return match.group(1) if match else ""


def set_session_metadata(
    name,
    summary="",
    session_id="",
    bypass=False,
    note="",
    pinned=False,
    pull_request="",
    position="",
    model="",
    thread_history=(),
    github_item=None,
):
    if not name:
        return
    if summary:
        tmux_run("set-option", "-t", name, "@launcher_summary", summary[:200])
    if session_id:
        tmux_run("set-option", "-t", name, "@launcher_session_id", session_id)
    if thread_history:
        tmux_run(
            "set-option",
            "-t",
            name,
            "@launcher_thread_history",
            ",".join(thread_history[-THREAD_HISTORY_LIMIT:]),
        )
    if bypass:
        # restart（resume）でも同じ権限モードを引き継げるよう記録する
        tmux_run("set-option", "-t", name, "@launcher_bypass", "1")
    if note:
        tmux_run("set-option", "-t", name, "@launcher_note", note[:1000])
    if position not in SESSION_POSITIONS:
        position = "top" if pinned else ""
    if position:
        tmux_run("set-option", "-t", name, "@launcher_position", position)
    if position == "top" or (not position and pinned):
        tmux_run("set-option", "-t", name, "@launcher_pinned", "1")
    if pull_request:
        tmux_run("set-option", "-t", name, "@launcher_pull_request", pull_request)
    github_item = github_item_metadata(github_item)
    if github_item:
        tmux_run(
            "set-option",
            "-t",
            name,
            "@launcher_github_item",
            json.dumps(github_item, ensure_ascii=False, separators=(",", ":")),
        )
    if model and model != "default":
        tmux_run("set-option", "-t", name, "@launcher_restore_model", model)


def wait_for_new_session_id(tool, cwd, started_at, timeout=4):
    deadline = time.time() + timeout
    while time.time() < deadline:
        # 同じ場所で続けて起動すると、直前に起動した別セッションの会話が
        # まだ「新しい会話」に見える。他のセッションが開いている会話は除く。
        taken = {
            item["session_id"]
            for item in live_registered_sessions()
            if item["tool"] == tool and item["session_id"]
        }
        candidates = resume_candidates(tool, cwd)
        recent = [
            item
            for item in candidates
            if item["created"] >= started_at - 2 and item["id"] not in taken
        ]
        if recent:
            return min(recent, key=lambda item: abs(item["created"] - started_at))["id"]
        time.sleep(0.2)
    return ""


def validate_dir(path: str):
    path = os.path.realpath(os.path.expanduser(path))
    if not path.startswith(HOME + "/") and path != HOME:
        return None, "ホームディレクトリ配下のみ指定できます"
    if not os.path.isdir(path):
        return None, f"ディレクトリが存在しません: {path}"
    return path, None


def restore_and_validate_dir(path: str):
    """消えた Issue / PR 用 worktree を作り直してから作業ディレクトリを検証する。

    記録がない普通のディレクトリでは、validate_dir と同じエラーをそのまま返す。
    """
    try:
        restore_worktree(os.path.realpath(os.path.expanduser(path)))
    except LookupError:
        return validate_dir(path)
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return None, f"worktreeを作り直せませんでした: {exc}"
    return validate_dir(path)


def load_cw_cache():
    try:
        with open(CW_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def save_cw_cache(data):
    tmp = CW_CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, CW_CACHE_PATH)


def cw_get(endpoint):
    with open(CW_TOKEN_PATH, encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        raise RuntimeError("Chatwork token が空です")
    req = urllib.request.Request(CW_API + endpoint, headers={"X-ChatWorkToken": token})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def room_updated_at(room):
    return int(room.get("last_update_time") or room.get("update_time") or 0)


def message_item(message, room):
    account = message.get("account") or {}
    room_id = room.get("room_id")
    message_id = str(message.get("message_id") or "")
    return {
        "room_id": room_id,
        "room_name": room.get("name", ""),
        "message_id": message_id,
        "sender": account.get("name", ""),
        "sender_account_id": account.get("account_id"),
        "send_time": message.get("send_time"),
        "body": message.get("body", "") or "",
        "url": f"https://www.chatwork.com/#!rid{room_id}-{message_id}",
    }


def refresh_chatwork(force=False):
    """ルーム一覧1回と、更新されたルームだけを取得してキャッシュする。"""
    with CW_LOCK:
        cache = load_cw_cache()
        now = int(time.time())
        if not force and cache.get("rooms") and now - cache.get("refreshed_at", 0) < 60:
            return cache
        rooms = cw_get("/rooms")
        rooms = sorted(rooms, key=room_updated_at, reverse=True)
        old_updates = cache.get("room_updates", {})
        cached_messages = cache.get("messages", {})
        if old_updates:
            targets = [
                room
                for room in rooms
                if room_updated_at(room)
                > int(old_updates.get(str(room["room_id"]), -1))
            ]
        else:
            targets = rooms[:CW_INITIAL_ROOM_LIMIT]
        errors = []
        new_updates = {str(r["room_id"]): room_updated_at(r) for r in rooms}
        for room in targets:
            room_id = str(room["room_id"])
            try:
                messages = cw_get(f"/rooms/{room_id}/messages?force=1")
                cached_messages[room_id] = [
                    message_item(message, room)
                    for message in messages[-CW_MESSAGE_LIMIT:]
                ]
            except Exception as exc:
                errors.append(f"room {room_id}: {type(exc).__name__}")
                if room_id in old_updates:
                    new_updates[room_id] = old_updates[room_id]
        cache = {
            "refreshed_at": now,
            "rooms": rooms[:20],
            "room_updates": new_updates,
            "messages": cached_messages,
            "errors": errors,
        }
        save_cw_cache(cache)
        return cache


def recent_mentions(cache):
    to_marker = f"[To:{CW_ACCOUNT_ID}]"
    reply_marker = f"[rp aid={CW_ACCOUNT_ID}"
    items = []
    for messages in cache.get("messages", {}).values():
        for item in messages:
            if item.get("sender_account_id") == CW_ACCOUNT_ID:
                continue
            body = item.get("body", "")
            if to_marker in body or reply_marker in body:
                items.append(item)
    return sorted(items, key=lambda x: int(x.get("send_time") or 0), reverse=True)[:10]


NEW_PAGE_TEMPLATE = "new.html"


# セッション一覧サイドバーのCSS。一覧ページ（LIST_PAGE）と2ペイン表示
# （TERMINAL_PAGE）で共有する。format() の値として挿入するので brace は素のまま。
SIDEBAR_CSS = r"""
  aside { width: 320px; flex: 0 0 320px; overflow: hidden; --aside-pad-b: 12px;
    padding: 12px 12px var(--aside-pad-b); display: flex; flex-direction: column;
    border-right: 1px solid #30363d; background: #161b22; }
  /* ヘッダーと使用量フッターを固定し、セッション一覧だけをスクロールする */
  aside > * { flex-shrink: 0; }
  #side-sessions { min-height: 0; flex: 1 1 auto; overflow-y: auto;
    margin-right: -5px; padding-right: 5px; }
  #sidebar-footer { flex: 0 0 auto; margin: 0 -12px calc(-1 * var(--aside-pad-b));
    padding: 8px 12px var(--aside-pad-b);
    background: #161b22; border-top: 1px solid #30363d; }
  #app-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
    color: #8b949e; font-size: .72rem; }
  #app-meta button { flex: 0 0 auto; width: auto; padding: 4px 8px; font-size: .72rem;
    color: #fff; background: #238636; border-color: #2ea043; }
  #app-meta small { flex-basis: 100%; margin: 0; color: #d29922; }
  aside #app-meta #bug-report { flex: 0 0 auto; width: auto; margin: 0 0 0 auto;
    padding: 4px 8px; border: 1px solid #30363d; border-radius: 7px;
    background: #21262d; color: #cdd9e5; font-size: .72rem; white-space: nowrap; }
  aside #app-meta #bug-report:hover { border-color: #8b949e; color: #fff; }
  #ai-usage { margin-top: 5px; font-size: .74rem; color: #8b949e; }
  #ai-usage .usage-row { display: flex; align-items: baseline; flex-wrap: wrap;
    gap: 2px 9px; margin: 3px 0; }
  #ai-usage .usage-name { font-weight: 600; color: #cdd9e5; }
  #ai-usage .usage-warning { color: #d9884f; }
  #ai-usage .usage-critical { color: #f85149; }
  #ai-usage .usage-err { color: #f85149; }
  aside h2 { display: flex; align-items: center; gap: 8px; margin: 4px 4px 12px;
    font-size: 1.05rem; }
  aside h2 .app-logo { width: 30px; height: 30px; border-radius: 7px; }
  aside h2 > a { margin: 0; padding: 0; border: 0; border-radius: 7px; }
  aside h2 .sidebar-brand { min-width: 0; display: flex; align-items: center; gap: 8px;
    color: inherit; }
  aside h2 .settings-link { flex: 0 0 auto; min-width: 68px; height: 34px;
    margin-left: auto; padding: 0 9px; display: flex; align-items: center;
    justify-content: center; border: 1px solid #30363d; background: #21262d;
    color: #cdd9e5; font-size: .8rem; text-decoration: none; }
  aside h2 .settings-link:hover, aside h2 .settings-link.active {
    color: #e6edf3; border-color: #6c5ce7; background: #6c5ce72e; }
  aside a { display: block; margin: 7px 0; padding: 10px; color: inherit; text-decoration: none;
    border: 1px solid #30363d; border-radius: 8px; overflow-wrap: anywhere; }
  aside a.active { border-color: #58a6ff; background: #1f6feb22; }
  aside strong, aside small { display: block; }
  aside small { margin-top: 5px; color: #8b949e; font-size: .78rem;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden; overflow-wrap: anywhere; }
  aside small.first { color: #adbac7; font-size: .72rem; }
  /* Issue / PRから起動したセッションはタイトルで識別できるので、指示文は1行に縮める */
  aside #side-sessions a.has-issue small.first { -webkit-line-clamp: 1; }
  aside small.note { color: #d29922; -webkit-line-clamp: 2; }
  aside #side-sessions a small:not(.first) { -webkit-line-clamp: 1; }
  aside .new-link { text-align: center; color: #8ab4f8; border-style: dashed; }
  aside .new-link-mobile { display: none; }
  #global-search { display: flex; gap: 6px; margin: 1px 0 8px; }
  #global-search input { min-width: 0; flex: 1; padding: 8px 9px;
    border: 1px solid #484f58; border-radius: 8px; background: #0d1117;
    color: #e6edf3; font: inherit; font-size: .82rem; }
  #global-search button { flex: 0 0 auto; width: 34px; padding: 0;
    border: 1px solid #484f58; border-radius: 8px; background: #21262d;
    color: #e6edf3; cursor: pointer; }
  #global-search button:disabled { opacity: .5; cursor: default; }
  #global-search-status { min-height: 0; margin: -2px 2px 7px; color: #8b949e;
    font-size: .74rem; }
  #global-search-status:empty { display: none; }
  #global-search-results { min-height: 0; flex: 1 1 auto; overflow-y: auto;
    margin-right: -5px; padding-right: 5px; }
  #global-search-results[hidden] { display: none; }
  body.global-searching aside .filter-toggle,
  body.global-searching aside #side-sessions { display: none; }
  #global-search-results .search-result { margin: 7px 0; padding: 10px;
    border: 1px solid #30363d; border-radius: 8px; background: #161b22; }
  #global-search-results .search-result:hover { border-color: #58a6ff; }
  #global-search-results .search-result > a, #global-search-results form,
  #global-search-results button { display: block; width: 100%; margin: 0;
    padding: 0; border: 0; background: transparent; color: inherit; font: inherit;
    text-align: left; cursor: pointer; }
  #global-search-results .search-title { display: block; color: #cdd9e5;
    font-size: .82rem; font-weight: 600; line-height: 1.35; }
  #global-search-results .search-meta { display: block; margin-top: 4px;
    color: #8b949e; font-size: .7rem; }
  #global-search-results .search-snippet { display: block; margin-top: 7px;
    color: #adbac7; font-size: .76rem; line-height: 1.4; overflow-wrap: anywhere; }
  #global-search-results mark { padding: 0 2px; border-radius: 3px;
    background: #bb8009; color: #fff; }
  #global-search-results .search-state { color: #58a6ff; }
  aside .wez { margin: 7px 0; padding: 10px; border: 1px dashed #30363d; border-radius: 8px;
    overflow-wrap: anywhere; opacity: .75; }
  .st { margin-left: 8px; padding: 1px 8px; font-size: .68rem; font-weight: 600;
    border-radius: 999px; border: 1px solid currentColor; }
  /* コンテキスト使用率。70%からオレンジ、90%から赤で圧迫を知らせる */
  .ctx { flex: 0 0 auto; margin-left: 6px; padding: 1px 7px; font-size: .68rem;
    font-weight: 600; border: 1px solid #30363d; border-radius: 999px; color: #8b949e; }
  .ctx-warn { color: #d9884f; border-color: #d9884f88; }
  .ctx-high { color: #f85149; border-color: #f8514988; }
  /* セッション中に作成したPR・issueのチップ。openは緑、mergedは紫、closedは
     グレー。GitHubの状態を取得できるまでは種別色（PR紫・issue緑）で出す */
  .arts { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }
  .art { padding: 1px 7px; font-size: .68rem; font-weight: 600; border-radius: 999px;
    border: 1px solid currentColor; text-decoration: none; white-space: nowrap; }
  .art-pr { color: #a371f7; }
  .art-issue { color: #3fb950; }
  .art-open { color: #3fb950; }
  .art-merged { color: #a371f7; }
  .art-closed { color: #8b949e; }
  .art-more { color: #8b949e; }
  a.art:hover { filter: brightness(1.25); }
  .st-run { color: #d9884f; animation: activity-pulse 1.3s ease-in-out infinite; }
  .st-ask { color: #d29922; }
  .st-wait { color: #3fb950; }
  .st-watch { color: #58a6ff; }
  .st-need { color: #f85149; }
  .st-blocked { color: #8b949e; }
  .st-done { color: #3fb950; }
  @keyframes activity-pulse { 0%, 100% { opacity: .3; } 50% { opacity: 1; } }
  /* 判断待ち一覧。各行は「何を決めるか」の1行と、要対応だけ「済」ボタン */
  #decision-queue { margin: 4px 0 12px; padding: 10px; border: 1px solid #f8514966;
    border-radius: 10px; background: #f851490d; }
  #decision-queue h2 { margin: 0 0 6px; font-size: .86rem; color: #f0a8a4; }
  #decision-queue .dq-row { display: flex; align-items: flex-start; gap: 6px;
    padding: 7px 0; border-top: 1px solid #30363d; }
  #decision-queue .dq-row:first-of-type { border-top: 0; }
  #decision-queue a.dq-link { min-width: 0; flex: 1; margin: 0; padding: 0; border: 0;
    background: none; color: inherit; text-decoration: none; }
  #decision-queue a.dq-link:hover .dq-ask { color: #b6d7ff; }
  #decision-queue .dq-meta { display: flex; align-items: center; gap: 6px;
    color: #8b949e; font-size: .72rem; }
  #decision-queue .dq-meta .st { margin-left: 0; }
  #decision-queue .dq-meta .dq-dir { min-width: 0; overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; }
  #decision-queue .dq-ask { display: block; margin-top: 3px; font-size: .84rem;
    line-height: 1.4; overflow-wrap: anywhere; }
  #decision-queue .dq-ask.pending { color: #8b949e; }
  #decision-queue .dq-done { flex: 0 0 auto; padding: 4px 9px; border: 1px solid #484f58;
    border-radius: 7px; background: transparent; color: #8b949e; font: inherit;
    font-size: .74rem; cursor: pointer; }
  #decision-queue .dq-done:hover { color: #e6edf3; border-color: #8b949e; }
  #decision-queue a.dq-open { margin: 0; padding: 0; border: 0; background: none;
    color: inherit; text-decoration: none; }
  #decision-queue .dq-empty { margin: 0; color: #8b949e; font-size: .84rem; }
  /* 判断待ちページ（/decisions）: 判断待ちだけを全幅で出す */
  body.decisions-view aside { width: 100%; flex: 1; border-right: none; }
  body.decisions-view .launcher-pane, body.decisions-view #global-search,
  body.decisions-view #global-search-status, body.decisions-view #global-search-results,
  body.decisions-view .filter-toggle, body.decisions-view #side-sessions,
  body.decisions-view .new-link { display: none !important; }
  body.decisions-view #decision-queue { max-width: 960px; }
  aside .decisions-back { display: none; }
  body.decisions-view aside .decisions-back { display: inline-block; margin: 0 0 8px;
    color: #58a6ff; font-size: .86rem; text-decoration: none; }
  /* 一覧ページでは件数が増えるとセッション一覧が押し出されて見えなくなるので、
     PC・SPとも見出しだけ出し、行は判断待ちページで見る */
  body:not(.decisions-view) #decision-queue { padding: 0; }
  body:not(.decisions-view) #decision-queue h2 { margin: 0; }
  body:not(.decisions-view) #decision-queue a.dq-open { display: flex;
    justify-content: space-between; align-items: center; padding: 10px 12px; }
  body:not(.decisions-view) #decision-queue a.dq-open::after { content: "›";
    font-size: 1.1rem; line-height: 1; }
  body:not(.decisions-view) #decision-queue .dq-row { display: none; }
  #list-notice { margin: 0 0 8px; color: #d29922; font-size: 12px; }
  aside .filter-toggle { display: flex; align-items: center; gap: 6px; margin: 2px 0 8px;
    color: #8b949e; font-size: .85rem; cursor: pointer; user-select: none; }
  aside .filter-toggle input { accent-color: #f85149; }
  /* 要対応のみ表示: 自分のアクションが要るもの（要対応・選択待ち・未分類の返事待ち）だけ残す */
  body.filter-need #side-sessions .session-card:not(.f-keep) { display: none; }
  body.filter-need #side-sessions .project-group:not(.f-keep) { display: none; }
  /* プロジェクトツリー: リポジトリごとに折りたたみ、配下にセッションを並べる */
  aside .project-group { margin: 0 0 6px; }
  aside .project-head { position: sticky; top: 0; z-index: 2; display: flex;
    align-items: center; gap: 2px; background: #161b22; }
  aside .project-drag { flex: 0 0 auto; width: 18px; padding: 6px 0;
    color: #8b949e; font-size: .9rem; text-align: center; cursor: grab;
    user-select: none; touch-action: none; }
  aside .project-drag:hover, aside .project-drag:focus-visible { color: #e6edf3; }
  aside .project-drag:active { cursor: grabbing; }
  aside .project-group.dragging { opacity: .45; }
  aside .project-group.drop-before { box-shadow: 0 -2px #58a6ff; }
  aside .project-group.drop-after { box-shadow: 0 2px #58a6ff; }
  aside .project-toggle { min-width: 0; flex: 1; display: flex; align-items: center;
    gap: 6px; margin: 0; padding: 6px 4px; border: 0; border-radius: 6px;
    background: transparent; color: #cdd9e5; font: inherit; font-size: .84rem;
    font-weight: 600; text-align: left; cursor: pointer; }
  aside .project-toggle:hover { background: #21262d; }
  aside .project-toggle .chev { flex: 0 0 auto; width: 12px; color: #8b949e;
    font-size: .7rem; transition: transform .12s; }
  aside .project-group.collapsed .chev { transform: rotate(-90deg); }
  aside .project-name { min-width: 0; overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; }
  aside .project-toggle .project-count { flex: 0 0 auto; display: inline; margin: 0;
    color: #8b949e; font-size: .7rem; font-weight: 400; }
  aside .project-dots { margin-left: auto; display: flex; gap: 4px; flex: 0 0 auto; }
  aside .pd { display: inline-flex; align-items: center; gap: 3px; font-size: .68rem;
    font-weight: 600; }
  aside .pd::before { content: ""; width: 7px; height: 7px; border-radius: 50%;
    background: currentColor; }
  aside .project-head a.project-new { flex: 0 0 auto; width: 26px; height: 26px;
    margin: 0; padding: 0; display: grid; place-items: center; border: 0;
    border-radius: 6px; color: #8b949e; font-size: .85rem; opacity: 0; }
  aside .project-head:hover a.project-new, aside a.project-new:focus-visible { opacity: 1; }
  aside a.project-new:hover { background: #30363d; color: #e6edf3; }
  @media (pointer: coarse) { aside .project-head a.project-new { opacity: 1; } }
  aside .project-items { margin-left: 9px; padding-left: 8px;
    border-left: 1px solid #30363d; }
  aside .project-group.collapsed .project-items { display: none; }
  aside .later-group .project-toggle { color: #8b949e; }
  /* ツリーのカードは枠を外側に持ち、Issue / PRの見出しリンクと本体リンクを並べる */
  aside .project-items .session-card { margin: 4px 0; border: 1px solid #30363d;
    border-radius: 8px; }
  aside .project-items .session-card:has(> a.active) { border-color: #58a6ff;
    background: #1f6feb22; }
  aside .project-items .session-card > a { margin: 0; padding: 8px 40px 8px 9px;
    border: 0; }
  aside .project-items .session-card > a.active { background: transparent; }
  aside .session-card { position: relative; }
  aside .session-card > a { padding-right: 40px; }
  /* 起動元のIssue / PRはタイトル全文をカードの見出しにし、そのままGitHubを開く */
  aside .project-items .session-card > a.github-item { padding: 8px 40px 0 9px;
    color: #e6edf3; font-size: .76rem; font-weight: 600; line-height: 1.35; }
  aside .session-card > a.github-item:hover { color: #b6d7ff; text-decoration: underline; }
  aside .github-item-open { color: #8ab4f8; font-weight: 400; }
  aside .project-items .session-card > a.github-item + a { padding-top: 5px; }
  aside .session-card.is-later > a { opacity: .68; }
  aside .session-card.is-later:hover > a, aside .session-card.is-later > a.active { opacity: 1; }
  aside .side-position { position: absolute; top: 12px; right: 7px; z-index: 1;
    width: 30px; height: 30px; padding: 0; display: grid; place-items: center;
    border: 0; border-radius: 7px; background: transparent; color: #8b949e;
    font-size: .82rem; opacity: 0; cursor: pointer; }
  aside .session-card:hover .side-position, aside .side-position:focus-visible,
  aside .side-position.placed { opacity: 1; }
  aside .side-position:hover { background: #30363d; color: #e6edf3; }
  @media (pointer: coarse) { aside .side-position { opacity: 1; } }
  .position-menu { position: fixed; z-index: 250; width: 190px; padding: 6px;
    border: 1px solid #30363d; border-radius: 10px; background: #21262d;
    box-shadow: 0 10px 30px #0008; }
  .position-menu[hidden] { display: none; }
  .position-menu button { width: 100%; padding: 9px 10px; display: flex; align-items: center;
    gap: 9px; border: 0; border-radius: 7px; background: transparent; color: #e6edf3;
    font: inherit; font-size: .82rem; text-align: left; cursor: pointer; }
  .position-menu button:hover, .position-menu button:focus-visible { background: #30363d; }
  .position-menu button[aria-checked="true"]::after { content: "✓"; margin-left: auto;
    color: #58a6ff; }
  aside #side-sessions strong { display: flex; align-items: center; min-width: 0; }
  /* ツール名は潰さず、長いステータスやディレクトリ名は…で切る（縦書き化防止） */
  aside strong .tool { flex: 0 0 auto; }
  /* ツールの公式アイコン。テキスト表記の代わりに出す */
  img.tool { width: 21px; height: 21px; border-radius: 5px; flex: 0 0 auto; }
  aside strong .dir { flex: 0 1 auto; min-width: 0; margin-left: 7px; color: #8b949e;
    font-weight: 400; font-size: .78rem; overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; }
  aside #side-sessions .st { flex: 0 0 auto; max-width: 60%; min-width: 0; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  .language-switch { display: flex; align-items: center; gap: 7px; color: #8b949e;
    font-size: .72rem; }
  .language-switch select { min-width: 96px; padding: 6px 24px 6px 8px;
    border: 1px solid #30363d; border-radius: 7px; background: #0d1117;
    color: #e6edf3; font: inherit; }
  @media (max-width: 799px) {
    aside .new-link-desktop { display: none; }
    aside .new-link-mobile { display: block; }
  }
  /* 新規作成への往復では元の画面とiframeを保持する。 */
  .launcher-pane.route-only { display: none; }
  .launcher-back { display: none; }
  /* チャットの定期更新が高さを測れるよう、元の画面のレイアウトは維持する。 */
  body.launcher-open .app > main:not(.launcher-pane) { visibility: hidden; }
  body.launcher-open .launcher-pane { position: fixed; inset: 0 0 0 320px;
    display: flex; flex-direction: column; background: #0d1117; z-index: 100; }
  body.launcher-open .pane-heading { flex: 0 0 auto; display: flex; align-items: center;
    gap: 18px; width: min(100% - 40px, 960px); margin: 0 auto; padding: 16px 0 4px;
    border: 0; background: transparent; }
  body.launcher-open .pane-heading h1 { margin: 0; font-size: 1.2rem; }
  body.launcher-open .launcher-back { display: block; width: auto; padding: 8px 12px;
    color: #8ab4f8; border: 1px solid #30363d; border-radius: 8px;
    background: #161b22; font: inherit; font-size: .85rem; cursor: pointer; }
  body.launcher-open .launcher-frame { min-height: 0; width: 100%; flex: 1;
    border: 0; background: #0d1117; }
  @media (max-width: 799px) {
    body.launcher-open .launcher-pane { left: 0; }
    body.launcher-open .app > aside { display: none; }
  }
  /* ページ遷移中のローディング。サーバー描画が重いページへの移動中に出す */
  #nav-loading { position: fixed; inset: 0; z-index: 300; display: grid;
    place-items: center; background: #0d1117cc; }
  #nav-loading[hidden] { display: none; }
  #nav-loading .box { display: flex; flex-direction: column; align-items: center;
    gap: 14px; color: #8b949e; font-size: .95rem; }
  #nav-loading .spinner { width: 34px; height: 34px; border: 3px solid #30363d;
    border-top-color: #58a6ff; border-radius: 50%;
    animation: nav-spin .8s linear infinite; }
  @keyframes nav-spin { to { transform: rotate(360deg); } }
"""

# サイドバーの定期更新と「要対応のみ表示」トグル。両ページ共通。
# 呼び出し側のページで const session（一覧ページは null）と const bootId を
# 先に宣言しておくこと。
SIDEBAR_JS = r"""
  const launcherScript = document.createElement("script");
  launcherScript.src = "/static/launcher.js?v=" + encodeURIComponent(bootId)
    + "&lang=" + encodeURIComponent(document.documentElement.lang);
  document.head.append(launcherScript);
  // ページ遷移はサーバーで丸ごと再描画するため時間がかかる。リンククリックや
  // JSからの遷移中はオーバーレイを出して待ちを可視化する
  const navLoading = document.createElement("div");
  navLoading.id = "nav-loading";
  navLoading.hidden = true;
  {
    const box = document.createElement("div"); box.className = "box";
    const spinner = document.createElement("div"); spinner.className = "spinner";
    box.append(spinner, document.createElement("span"));
    navLoading.appendChild(box);
  }
  document.body.appendChild(navLoading);
  function showNavLoading(message) {
    navLoading.querySelector("span").textContent = message || "読み込み中...";
    navLoading.hidden = false;
  }
  function hideNavLoading() { navLoading.hidden = true; }
  function navigateTo(url, message) {
    showNavLoading(message);
    location.href = url;
  }
  function navLoadingLabel(url) {
    try {
      const path = new URL(url, location.href).pathname;
      if (path === "/new") return "起動ページを読み込み中...";
      if (path === "/terminal") return "セッションを読み込み中...";
      if (path === "/") return "セッション一覧を読み込み中...";
    } catch (error) { /* 変則URLは既定文言にする */ }
    return "読み込み中...";
  }
  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest("a[href]");
    if (!link || link.target === "_blank" || link.hasAttribute("download")) return;
    const href = link.getAttribute("href");
    if (!href || href.startsWith("#") || href.startsWith("javascript:")) return;
    if (new URL(link.href, location.href).origin !== location.origin) return;
    showNavLoading(navLoadingLabel(link.href));
  });
  // bfcacheで戻ってきたときは前回のオーバーレイが残るので消す
  window.addEventListener("pageshow", event => { if (event.persisted) hideNavLoading(); });
  // 「要対応のみ表示」トグル。選択は端末ごとに覚える
  const filterNeed = document.getElementById("filter-need");
  if (filterNeed) {
    filterNeed.checked = localStorage.getItem("filterNeed") === "1";
    document.body.classList.toggle("filter-need", filterNeed.checked);
    filterNeed.addEventListener("change", () => {
      localStorage.setItem("filterNeed", filterNeed.checked ? "1" : "0");
      document.body.classList.toggle("filter-need", filterNeed.checked);
    });
  }
  // 実行中・終了済みを含む全会話の本文検索。終了済みの結果はその場でresumeする。
  const globalSearch = document.getElementById("global-search");
  const globalSearchInput = document.getElementById("global-search-input");
  const globalSearchClear = document.getElementById("global-search-clear");
  const globalSearchStatus = document.getElementById("global-search-status");
  const globalSearchResults = document.getElementById("global-search-results");
  let globalSearchController = null;
  function appendSearchHighlight(parent, text, query) {
    const foldedText = text.toLocaleLowerCase();
    const foldedQuery = query.toLocaleLowerCase();
    const index = foldedText.indexOf(foldedQuery);
    if (index < 0) { parent.textContent = text; return; }
    parent.append(document.createTextNode(text.slice(0, index)));
    const mark = document.createElement("mark");
    mark.textContent = text.slice(index, index + query.length);
    parent.append(mark, document.createTextNode(text.slice(index + query.length)));
  }
  function hiddenInput(name, value) {
    const input = document.createElement("input");
    input.type = "hidden"; input.name = name; input.value = value;
    return input;
  }
  function renderGlobalSearchResults(items, query) {
    const nodes = [];
    for (const item of items) {
      const card = document.createElement("div");
      card.className = "search-result";
      let target;
      if (item.active_session) {
        target = document.createElement("a");
        target.href = "/terminal?session=" + encodeURIComponent(item.active_session)
          + "&search=" + encodeURIComponent(query);
      } else {
        target = document.createElement("form");
        target.method = "post"; target.action = "/launch";
        target.append(
          hiddenInput("dir", item.cwd), hiddenInput("tool", item.tool),
          hiddenInput("resume", item.id), hiddenInput("search", query)
        );
        const button = document.createElement("button");
        button.type = "submit"; target.append(button); target = button;
        card.append(button.closest("form"));
      }
      const title = document.createElement("span");
      title.className = "search-title";
      title.textContent = item.summary || "（タイトルなし）";
      const meta = document.createElement("span");
      meta.className = "search-meta";
      const state = item.active_session ? "起動中" : "終了済み・開くと再開";
      meta.textContent = item.tool + " · " + item.dir + " · " + item.label + " · ";
      const stateNode = document.createElement("span");
      stateNode.className = "search-state"; stateNode.textContent = state;
      meta.append(stateNode);
      target.append(title, meta);
      for (const hit of item.hits) {
        const snippet = document.createElement("span");
        snippet.className = "search-snippet";
        snippet.title = hit.role === "user" ? "あなた" : item.tool;
        appendSearchHighlight(snippet, hit.snippet, query);
        target.append(snippet);
      }
      if (item.active_session) card.append(target);
      nodes.push(card);
    }
    globalSearchResults.replaceChildren(...nodes);
  }
  function closeGlobalSearch() {
    globalSearchController?.abort();
    globalSearchController = null;
    const submit = globalSearch?.querySelector('[type="submit"]');
    if (submit) submit.disabled = false;
    document.body.classList.remove("global-searching");
    globalSearchResults.hidden = true;
    globalSearchResults.replaceChildren();
    globalSearchStatus.textContent = "";
    globalSearchClear.hidden = true;
  }
  globalSearch?.addEventListener("submit", async event => {
    event.preventDefault();
    const query = globalSearchInput.value.trim();
    if (query.length < 2) {
      globalSearchStatus.textContent = "2文字以上入力してください";
      globalSearchInput.focus(); return;
    }
    const submit = globalSearch.querySelector('[type="submit"]');
    globalSearchController?.abort();
    const controller = new AbortController();
    globalSearchController = controller;
    submit.disabled = true;
    globalSearchClear.hidden = false;
    globalSearchStatus.textContent = "全会話を検索中…";
    document.body.classList.add("global-searching");
    globalSearchResults.hidden = false;
    globalSearchResults.replaceChildren();
    try {
      const response = await fetch(
        "/api/conversation-search?q=" + encodeURIComponent(query),
        {signal: controller.signal}
      );
      const data = await response.json();
      if (controller !== globalSearchController) return;
      if (!response.ok) throw new Error(data.error || "会話を検索できませんでした");
      renderGlobalSearchResults(data.items || [], query);
      globalSearchStatus.textContent = data.items.length
        ? data.items.length + "件のセッション" : "一致する会話はありません";
    } catch (error) {
      if (error.name === "AbortError") return;
      globalSearchStatus.textContent = error.message;
    } finally {
      if (controller === globalSearchController) {
        globalSearchController = null;
        submit.disabled = false;
      }
    }
  });
  globalSearchInput?.addEventListener("input", () => {
    if (!globalSearchInput.value.trim()) closeGlobalSearch();
  });
  globalSearchClear?.addEventListener("click", () => {
    globalSearchInput.value = ""; closeGlobalSearch(); globalSearchInput.focus();
  });
  document.addEventListener("keydown", event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f"
        && (event.shiftKey || session === null)) {
      event.preventDefault(); globalSearchInput?.focus(); globalSearchInput?.select();
    }
  });
  // サイドバーのセッション一覧を定期更新する（状態バッジと最終メッセージ）
  const sideSessions = document.getElementById("side-sessions");
  // 一覧を取得できず、前回の状態を出している間の知らせ
  const listNotice = document.getElementById("list-notice");
  const positionOrder = {top: 0, normal: 1, later: 2};
  const positionMeta = {
    top: {icon: "📌", label: "先頭に固定"},
    normal: {icon: "↕", label: "通常"},
    later: {icon: "↓", label: "後回し"},
  };
  const positionMenu = document.createElement("div");
  positionMenu.className = "position-menu";
  positionMenu.hidden = true;
  positionMenu.setAttribute("role", "menu");
  for (const [value, meta] of Object.entries(positionMeta)) {
    const choice = document.createElement("button");
    choice.type = "button";
    choice.dataset.position = value;
    choice.setAttribute("role", "menuitemradio");
    choice.textContent = meta.icon + "  " + meta.label;
    positionMenu.append(choice);
  }
  document.body.append(positionMenu);
  let positionTarget = null;
  function itemPosition(item) {
    return item.position in positionOrder ? item.position : (item.pinned ? "top" : "normal");
  }
  function closePositionMenu() {
    positionMenu.hidden = true;
    positionTarget = null;
  }
  function openPositionMenu(button) {
    positionTarget = {
      session: button.closest(".session-card").dataset.session,
      button,
    };
    const current = button.dataset.position || "normal";
    positionMenu.querySelectorAll("button").forEach(choice => {
      choice.setAttribute("aria-checked", choice.dataset.position === current ? "true" : "false");
    });
    positionMenu.hidden = false;
    const rect = button.getBoundingClientRect();
    const menuRect = positionMenu.getBoundingClientRect();
    const left = Math.max(8, Math.min(rect.right - menuRect.width, innerWidth - menuRect.width - 8));
    const below = rect.bottom + 5;
    const top = below + menuRect.height <= innerHeight - 8
      ? below : Math.max(8, rect.top - menuRect.height - 5);
    positionMenu.style.left = left + "px";
    positionMenu.style.top = top + "px";
    positionMenu.querySelector('[aria-checked="true"]')?.focus();
  }
  sideSessions?.addEventListener("click", event => {
    const button = event.target.closest(".side-position");
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    if (!positionMenu.hidden && positionTarget?.button === button) closePositionMenu();
    else openPositionMenu(button);
  });
  positionMenu.addEventListener("click", async event => {
    const choice = event.target.closest("button[data-position]");
    if (!choice || !positionTarget) return;
    const target = positionTarget;
    choice.disabled = true;
    try {
      const body = new URLSearchParams({position: choice.dataset.position});
      const response = await fetch(
        "/api/sessions/" + encodeURIComponent(target.session) + "/position",
        {method: "POST", headers: {"Content-Type": "application/x-www-form-urlencoded"}, body}
      );
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "並び位置を変更できませんでした");
      closePositionMenu();
      await refreshSidebar();
    } catch (error) {
      target.button.title = error.message;
    } finally {
      choice.disabled = false;
    }
  });
  document.addEventListener("click", event => {
    if (!positionMenu.hidden && !positionMenu.contains(event.target)) closePositionMenu();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") closePositionMenu();
  });
  window.addEventListener("resize", closePositionMenu);
  // プロジェクトの折りたたみ状態はブラウザごとに覚える。
  const laterGroupKey = "__later__";
  const collapsedStorageKey = "agent-deck:collapsed-projects";
  const projectOrderStorageKey = "agent-deck:project-order";
  const keepStatuses = ["need", "ask", "wait"];
  const projectStatusDots = [
    ["need", "要対応"], ["ask", "選択待ち"], ["wait", "返事待ち"], ["run", "考え中"],
  ];
  function collapsedProjects() {
    try {
      const value = JSON.parse(localStorage.getItem(collapsedStorageKey) || "[]");
      return new Set(Array.isArray(value) ? value : []);
    } catch (error) { return new Set(); }
  }
  function saveCollapsedProjects(keys) {
    try { localStorage.setItem(collapsedStorageKey, JSON.stringify([...keys])); }
    catch (error) { /* 保存できなくても折りたたみ自体は効かせる */ }
  }
  function projectOrder() {
    try {
      const value = JSON.parse(localStorage.getItem(projectOrderStorageKey) || "[]");
      return Array.isArray(value)
        ? [...new Set(value.filter(key => typeof key === "string" && key !== laterGroupKey))]
        : [];
    } catch (error) { return []; }
  }
  function orderedProjectKeys(keys) {
    const available = new Set(keys);
    const known = projectOrder().filter(key => available.delete(key));
    return [...known, ...[...available].sort()];
  }
  function visibleProjectGroups() {
    return [...(sideSessions?.querySelectorAll(".project-group:not(.later-group)") || [])];
  }
  function saveProjectOrder() {
    const visible = visibleProjectGroups().map(group => group.dataset.project);
    const visibleSet = new Set(visible);
    const remaining = [...visible];
    const order = projectOrder().map(key =>
      visibleSet.has(key) ? remaining.shift() : key);
    try { localStorage.setItem(projectOrderStorageKey, JSON.stringify([...order, ...remaining])); }
    catch (error) { /* 保存できなくても現在の並び替えは効かせる */ }
  }
  function applyProjectOrder() {
    if (!sideSessions) return;
    const groups = visibleProjectGroups();
    const byKey = new Map(groups.map(group => [group.dataset.project, group]));
    const later = sideSessions.querySelector(".later-group");
    for (const key of orderedProjectKeys(byKey.keys()))
      sideSessions.insertBefore(byKey.get(key), later);
  }
  applyProjectOrder();
  let draggedProject = null;
  let projectDragPending = false;
  let touchDrag = null;
  sideSessions?.addEventListener("pointerdown", event => {
    const handle = event.target.closest(".project-drag");
    if (!handle) return;
    projectDragPending = true;
    if (event.pointerType === "mouse") return;
    touchDrag = {
      pointerId: event.pointerId,
      group: handle.closest(".project-group"),
      startX: event.clientX, startY: event.clientY,
    };
    handle.setPointerCapture(event.pointerId);
  });
  document.addEventListener("pointerup", () => { projectDragPending = false; });
  document.addEventListener("pointercancel", event => {
    if (touchDrag && event.pointerId === touchDrag.pointerId) clearProjectDrag();
    else projectDragPending = false;
  });
  function clearProjectDrag() {
    sideSessions?.querySelectorAll(".dragging, .drop-before, .drop-after").forEach(group =>
      group.classList.remove("dragging", "drop-before", "drop-after"));
    draggedProject = null;
    projectDragPending = false;
    touchDrag = null;
  }
  function markProjectDrop(target, clientY) {
    sideSessions.querySelectorAll(".drop-before, .drop-after").forEach(group =>
      group.classList.remove("drop-before", "drop-after"));
    if (!target || target === draggedProject) return;
    const head = target.querySelector(".project-head");
    const before = clientY < head.getBoundingClientRect().top + head.offsetHeight / 2;
    target.classList.add(before ? "drop-before" : "drop-after");
  }
  function moveProjectToTarget(target) {
    if (!target || target === draggedProject) return;
    const before = target.classList.contains("drop-before");
    sideSessions.insertBefore(draggedProject, before ? target : target.nextSibling);
    saveProjectOrder();
  }
  sideSessions?.addEventListener("dragstart", event => {
    if (touchDrag) { event.preventDefault(); return; }
    const handle = event.target.closest(".project-drag");
    if (!handle) return;
    draggedProject = handle.closest(".project-group");
    draggedProject.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", draggedProject.dataset.project);
  });
  sideSessions?.addEventListener("dragover", event => {
    if (!draggedProject) return;
    const target = event.target.closest(".project-group:not(.later-group)");
    if (!target || target === draggedProject) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    markProjectDrop(target, event.clientY);
  });
  sideSessions?.addEventListener("drop", event => {
    if (!draggedProject) return;
    const target = event.target.closest(".project-group:not(.later-group)");
    if (!target || target === draggedProject) { clearProjectDrag(); return; }
    event.preventDefault();
    moveProjectToTarget(target);
    clearProjectDrag();
  });
  sideSessions?.addEventListener("dragend", clearProjectDrag);
  sideSessions?.addEventListener("pointermove", event => {
    if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
    if (!draggedProject) {
      const distance = Math.hypot(event.clientX - touchDrag.startX,
        event.clientY - touchDrag.startY);
      if (distance < 8) return;
      draggedProject = touchDrag.group;
      draggedProject.classList.add("dragging");
    }
    const target = document.elementFromPoint(event.clientX, event.clientY)
      ?.closest(".project-group:not(.later-group)");
    markProjectDrop(target, event.clientY);
  });
  sideSessions?.addEventListener("pointerup", event => {
    if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
    if (draggedProject) {
      const target = document.elementFromPoint(event.clientX, event.clientY)
        ?.closest(".project-group:not(.later-group)");
      markProjectDrop(target, event.clientY);
      moveProjectToTarget(target);
      event.preventDefault();
    }
    clearProjectDrag();
  });
  sideSessions?.addEventListener("keydown", event => {
    if (!event.target.matches(".project-drag") ||
        !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    const group = event.target.closest(".project-group");
    const groups = visibleProjectGroups();
    const index = groups.indexOf(group);
    const other = groups[index + (event.key === "ArrowUp" ? -1 : 1)];
    if (!other) return;
    event.preventDefault();
    sideSessions.insertBefore(group, event.key === "ArrowUp" ? other : other.nextSibling);
    saveProjectOrder();
    event.target.focus();
  });
  function setProjectCollapsed(group, collapsed) {
    group.classList.toggle("collapsed", collapsed);
    group.querySelector(".project-toggle")?.setAttribute("aria-expanded", collapsed ? "false" : "true");
  }
  function applyCollapsedProjects() {
    const collapsed = collapsedProjects();
    sideSessions?.querySelectorAll(".project-group").forEach(group => {
      setProjectCollapsed(group, collapsed.has(group.dataset.project));
    });
  }
  applyCollapsedProjects();
  sideSessions?.addEventListener("click", event => {
    const toggle = event.target.closest(".project-toggle");
    if (!toggle) return;
    const group = toggle.closest(".project-group");
    const collapsed = !group.classList.contains("collapsed");
    setProjectCollapsed(group, collapsed);
    const keys = collapsedProjects();
    if (collapsed) keys.add(group.dataset.project); else keys.delete(group.dataset.project);
    saveCollapsedProjects(keys);
  });
  function buildSessionCard(item, label) {
    const position = itemPosition(item);
    const card = document.createElement("div");
    card.className = "session-card";
    if (position === "later") card.classList.add("is-later");
    card.dataset.session = item.name;
    card.dataset.status = item.status_class;
    const link = document.createElement("a");
    link.href = "/terminal?session=" + encodeURIComponent(item.name);
    if (item.name === session) link.classList.add("active");
    const githubItem = item.github_item && item.github_item.url ? item.github_item : null;
    const githubLabel = githubItem
      ? (githubItem.kind === "issue" ? "Issue" : "PR") + " #" + githubItem.number
        + (githubItem.title ? " " + githubItem.title : "")
      : "";
    if (githubItem) link.classList.add("has-issue");
    if (keepStatuses.includes(item.status_class)) card.classList.add("f-keep");
    const title = document.createElement("strong");
    // 公式アイコンのあるツールは画像、それ以外はテキストで表示する
    let tool;
    if (item.tool_icon) {
      tool = document.createElement("img");
      tool.src = item.tool_icon;
      tool.alt = item.tool;
      tool.title = item.tool;
    } else {
      tool = document.createElement("span");
      tool.textContent = item.tool;
    }
    tool.className = "tool";
    title.append(tool);
    if (label) {
      const dir = document.createElement("span");
      dir.className = "dir";
      dir.textContent = label;
      title.append(dir);
    }
    const badge = document.createElement("span");
    badge.className = "st st-" + item.status_class;
    badge.textContent = item.status;
    title.append(badge);
    if (item.context !== null && item.context !== undefined) {
      const ctx = document.createElement("span");
      ctx.className = "ctx" +
        (item.context >= 90 ? " ctx-high" : item.context >= 70 ? " ctx-warn" : "");
      ctx.textContent = item.context + "%";
      title.append(ctx);
    }
    link.append(title);
    if (item.summary) {
      const first = document.createElement("small");
      first.className = "first";
      first.textContent = item.summary;
      link.append(first);
    }
    if (item.last_message && item.last_message !== item.summary) {
      const detail = document.createElement("small");
      detail.textContent = item.last_message;
      link.append(detail);
    }
    if (item.note) {
      const note = document.createElement("small");
      note.className = "note";
      note.textContent = "📝 " + item.note;
      link.append(note);
    }
    if (item.artifacts && item.artifacts.length) {
      const arts = document.createElement("span");
      arts.className = "arts";
      const shown = item.artifacts.slice(-5);
      if (item.artifacts.length > shown.length) {
        const more = document.createElement("span");
        more.className = "art art-more";
        more.textContent = "+" + (item.artifacts.length - shown.length);
        arts.append(more);
      }
      for (const art of shown) {
        const chip = document.createElement("span");
        chip.className = "art art-" + art.kind + (art.state ? " art-" + art.state : "");
        chip.textContent = art.repo + "#" + art.number;
        arts.append(chip);
      }
      link.append(arts);
    }
    let githubItemLink = null;
    if (githubItem) {
      githubItemLink = document.createElement("a");
      githubItemLink.className = "github-item";
      githubItemLink.href = githubItem.url;
      githubItemLink.target = "_blank";
      githubItemLink.rel = "noopener";
      githubItemLink.textContent = githubItem.title || githubLabel;
      githubItemLink.title = githubLabel;
      const open = document.createElement("span");
      open.className = "github-item-open";
      open.setAttribute("aria-hidden", "true");
      open.textContent = " ↗";
      githubItemLink.append(open);
    }
    const positionButton = document.createElement("button");
    positionButton.type = "button";
    positionButton.className = "side-position" + (position !== "normal" ? " placed" : "");
    positionButton.dataset.position = position;
    positionButton.textContent = positionMeta[position].icon;
    positionButton.title = positionButton.ariaLabel = "並び位置を変更";
    // Issue / PRのタイトルはカードの見出しとして本体リンクの上に置く。
    if (githubItemLink) card.append(githubItemLink);
    card.append(link);
    card.append(positionButton);
    return card;
  }
  function buildProjectGroup(key, name, groupItems, labelOf, options) {
    const group = document.createElement("section");
    group.className = "project-group" + (options.className ? " " + options.className : "");
    group.dataset.project = key;
    const statuses = groupItems.map(item => item.status_class);
    if (statuses.some(cls => keepStatuses.includes(cls))) group.classList.add("f-keep");
    const head = document.createElement("div");
    head.className = "project-head";
    if (key !== laterGroupKey) {
      const drag = document.createElement("span");
      drag.className = "project-drag";
      drag.draggable = true;
      drag.tabIndex = 0;
      drag.setAttribute("role", "button");
      drag.ariaLabel = "ディレクトリを並び替え";
      drag.title = "ドラッグまたは上下キーで並び替え";
      drag.textContent = "⠿";
      head.append(drag);
    }
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "project-toggle";
    toggle.setAttribute("aria-expanded", "true");
    if (options.title) toggle.title = options.title;
    const chev = document.createElement("span");
    chev.className = "chev";
    chev.setAttribute("aria-hidden", "true");
    chev.textContent = "▾";
    const label = document.createElement("span");
    label.className = "project-name";
    label.textContent = name;
    const count = document.createElement("small");
    count.className = "project-count";
    count.textContent = groupItems.length;
    const dots = document.createElement("span");
    dots.className = "project-dots";
    for (const [cls, dotLabel] of projectStatusDots) {
      const found = statuses.filter(value => value === cls).length;
      if (!found) continue;
      const dot = document.createElement("span");
      dot.className = "pd st-" + cls;
      dot.title = dotLabel;
      dot.textContent = found;
      dots.append(dot);
    }
    toggle.append(chev, label, count, dots);
    head.append(toggle);
    if (options.newDir) {
      const add = document.createElement("a");
      add.className = "project-new";
      add.href = "/new?dir=" + encodeURIComponent(options.newDir);
      add.title = add.ariaLabel = "このプロジェクトで新規起動";
      add.textContent = "＋";
      head.append(add);
    }
    const list = document.createElement("div");
    list.className = "project-items";
    for (const item of groupItems) list.append(buildSessionCard(item, labelOf(item)));
    group.append(head, list);
    return group;
  }
  // 判断待ち一覧（一覧ページのみ）。要対応と選択待ちを古い順に並べる。
  const decisionQueue = document.getElementById("decision-queue");
  // 前回の状態を見て押すと、その後に届いた質問まで対応済みにしてしまう
  function lockDecisions() {
    decisionQueue?.querySelectorAll(".dq-done").forEach(button => { button.disabled = true; });
  }
  function renderDecisionQueue(items, stale) {
    if (!decisionQueue) return;
    const pending = items.filter(item => item.status_class === "need" || item.status_class === "ask")
      .sort((a, b) => a.name.localeCompare(b.name));
    // 状態が分からないだけのときに「判断待ちはありません」と出さない
    if (stale && !pending.length) { lockDecisions(); return; }
    const decisionsView = document.body.classList.contains("decisions-view");
    decisionQueue.hidden = !pending.length && !decisionsView;
    if (!pending.length) {
      if (!decisionsView) { decisionQueue.replaceChildren(); return; }
      const empty = document.createElement("p");
      empty.className = "dq-empty";
      empty.textContent = "判断待ちはありません";
      decisionQueue.replaceChildren(empty);
      return;
    }
    // 見出しは別ページへのリンク。一覧ページでは見出しだけ出して行は別ページで見る。
    const heading = document.createElement("h2");
    const headingLink = document.createElement("a");
    headingLink.className = "dq-open";
    headingLink.href = "/decisions";
    headingLink.textContent = "判断待ち（{n}件）".replace("{n}", pending.length);
    heading.append(headingLink);
    const rows = pending.map(item => {
      const row = document.createElement("div");
      row.className = "dq-row";
      const link = document.createElement("a");
      link.className = "dq-link";
      link.href = "/terminal?session=" + encodeURIComponent(item.name);
      const meta = document.createElement("span");
      meta.className = "dq-meta";
      const badge = document.createElement("span");
      badge.className = "st st-" + item.status_class;
      badge.textContent = item.status;
      const dir = document.createElement("span");
      dir.className = "dq-dir";
      const githubItem = item.github_item && item.github_item.number
        ? (item.github_item.kind === "issue" ? " #" : " PR #") + item.github_item.number : "";
      dir.textContent = (item.dir || "") + githubItem;
      meta.append(badge, dir);
      const ask = document.createElement("span");
      ask.className = "dq-ask";
      if (item.decision) {
        ask.textContent = item.decision;
      } else {
        ask.classList.add("pending");
        ask.textContent = (item.note || item.summary || "").slice(0, 80) || "内容を要約中…";
      }
      link.append(meta, ask);
      row.append(link);
      if (item.status_class === "need") {
        const done = document.createElement("button");
        done.type = "button";
        done.className = "dq-done";
        done.textContent = "対応済み";
        done.disabled = stale;
        done.title = done.ariaLabel = "対応済みにする（次の発言まで一覧から外す）";
        done.addEventListener("click", async () => {
          done.disabled = true;
          try {
            const response = await fetch(
              "/api/sessions/" + encodeURIComponent(item.name) + "/decision", {method: "POST"});
            if (!response.ok) throw new Error();
            row.remove();
            await refreshSidebar();
          } catch (error) { done.disabled = false; }
        });
        row.append(done);
      }
      return row;
    });
    decisionQueue.replaceChildren(heading, ...rows);
  }
  // 取得を重ねない。取得中に呼ばれたら、終わった後にもう1回だけ取りに行く。
  // 定期更新は poll を使い、前の返事がまだなら何もしない。
  function singleFlight(load) {
    let running = null;
    let again = false;
    const run = () => {
      if (running) { again = true; return running; }
      running = load().finally(() => {
        running = null;
        if (again) { again = false; return run(); }
      });
      return running;
    };
    run.poll = () => { if (!running) run(); };
    return run;
  }
  // 返事が来ないままだと次の取得が始まらないので、本文を読み終えるまでの時間に上限を付ける
  async function pollJson(url, controller = new AbortController()) {
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, 60000);
    try {
      const response = await fetch(url, {signal: controller.signal});
      return {response, data: await response.json()};
    } catch (error) {
      throw timedOut ? new Error("サーバーの応答に時間がかかっています") : error;
    } finally { clearTimeout(timer); }
  }
  const refreshSidebar = singleFlight(async () => {
    try {
      const {response, data} = await pollJson("/api/sidebar");
      if (!response.ok) throw new Error(data.error);
      if (!sideSessions) return;
      // サーバー再起動後は描画済みHTMLが古いので読み込み直す
      if (data.boot && data.boot !== bootId) {
        showNavLoading("再読み込み中...");
        location.reload();
        return;
      }
      if (listNotice) listNotice.hidden = !data.list_error;
      renderDecisionQueue(data.items, Boolean(data.list_error));
      // メニュー操作中とドラッグ中はカードを差し替えない。
      if (!positionMenu.hidden || projectDragPending || draggedProject) return;
      // 手動配置だけを優先し、各グループ内ではAPIの順序を保つ。
      const items = data.items.slice().sort((a, b) =>
        positionOrder[itemPosition(a)] - positionOrder[itemPosition(b)]);
      // 保存したディレクトリ順を優先し、新しいディレクトリはパス順に追加する。
      const groups = new Map();
      const laterItems = [];
      for (const item of items) {
        if (itemPosition(item) === "later") { laterItems.push(item); continue; }
        const key = item.project || item.dir || "";
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(item);
      }
      const nodes = [];
      for (const key of orderedProjectKeys(groups.keys())) {
        const groupItems = groups.get(key);
        const name = key.replace(/\/+$/, "").split("/").pop() || key;
        nodes.push(buildProjectGroup(key, name, groupItems,
          item => item.worktree || "", {title: key, newDir: key}));
      }
      if (laterItems.length) {
        nodes.push(buildProjectGroup(laterGroupKey, "後回し", laterItems,
          item => [item.dir, item.worktree].filter(Boolean).join(" / "),
          {className: "later-group"}));
      }
      const focusedProject = document.activeElement?.classList.contains("project-drag")
        ? document.activeElement.closest(".project-group")?.dataset.project : "";
      sideSessions.replaceChildren(...nodes);
      applyCollapsedProjects();
      if (focusedProject) nodes.find(node => node.dataset.project === focusedProject)
        ?.querySelector(".project-drag")?.focus({preventScroll: true});
    } catch (error) {
      // サイドバーは更新失敗しても本体に影響させない
      if (listNotice) listNotice.hidden = false;
      lockDecisions();
    }
  });
  setInterval(refreshSidebar.poll, 5000);
  if (decisionQueue) refreshSidebar();
  // 最新Releaseがある場合だけ更新ボタンを表示する。
  const updateButton = document.getElementById("app-update");
  const updateStatus = document.getElementById("update-status");
  async function checkVersion() {
    if (!updateButton) return;
    try {
      const response = await fetch("/api/version");
      const data = await response.json();
      updateButton.hidden = !data.available;
      if (data.available) {
        updateButton.textContent = "v" + data.latest + "へ更新";
        updateButton.dataset.version = data.latest;
      }
    } catch (error) { /* 更新確認の失敗は通常利用に影響させない */ }
  }
  if (updateButton) updateButton.addEventListener("click", async () => {
    const version = updateButton.dataset.version;
    if (!version || !confirm("Agent Deckをv" + version + "へ更新しますか？")) return;
    updateButton.disabled = true;
    updateStatus.textContent = "更新中…";
    try {
      const body = new URLSearchParams({version});
      const response = await fetch("/api/update", {
        method: "POST", headers: {"Content-Type": "application/x-www-form-urlencoded"}, body
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "更新できませんでした");
      updateStatus.textContent = "更新しました。再起動中…";
      setTimeout(() => location.reload(), 1800);
    } catch (error) {
      updateStatus.textContent = error.message;
      updateButton.disabled = false;
    }
  });
  checkVersion();
  // AI使用量フッター。サーバー側で5分キャッシュされるので同じ周期で見に行く
  const aiUsage = document.getElementById("ai-usage");
  async function refreshUsage() {
    if (!aiUsage) return;
    try {
      const response = await fetch("/api/usage");
      if (!response.ok) return;
      const data = await response.json();
      if (!data.providers || !data.providers.length) {
        if (data.error) {
          aiUsage.className = "usage-err";
          aiUsage.textContent = "使用量を取得できませんでした";
          aiUsage.title = data.error;
          aiUsage.hidden = false;
        }
        return;
      }
      aiUsage.className = "";
      if (data.updated_at) aiUsage.title = "取得 " + data.updated_at;
      aiUsage.replaceChildren(...data.providers.map(provider => {
        const row = document.createElement("div");
        row.className = "usage-row";
        const name = document.createElement("span");
        name.className = "usage-name";
        name.textContent = provider.name;
        row.append(name);
        if (!provider.ok) {
          const err = document.createElement("span");
          err.className = "usage-err";
          err.textContent = "取得失敗";
          err.title = provider.message || "";
          row.append(err);
          return row;
        }
        const items = provider.rows.concat(provider.extra ? [provider.extra] : []);
        for (const item of items) {
          const span = document.createElement("span");
          span.className = "usage-item usage-" + item.level;
          span.textContent = item.label.replace("枠", "") + " " + Math.round(item.percent) + "%";
          if (item.reset_label) span.title = item.reset_label;
          row.append(span);
        }
        if (provider.stale) {
          const stale = document.createElement("span");
          stale.textContent = "⚠";
          stale.title = provider.stale;
          row.append(stale);
        }
        return row;
      }));
      aiUsage.hidden = false;
    } catch (error) { /* 使用量は取れなくても本体に影響させない */ }
  }
  refreshUsage();
  setInterval(refreshUsage, 300000);
"""


# デフォルト（/）のセッション一覧ページ。PCは左に一覧・右に新規起動画面、
# SPは一覧のみを全画面で表示する。
LIST_PAGE = r"""<!doctype html>
<html lang="{language}"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Agent Deck">
<meta name="theme-color" content="#171523">
<title>{page_title} - Agent Deck</title>
<script src="/static/font-scale.js?v={favicon_version}"></script>
<link rel="icon" type="image/svg+xml" href="/favicon.svg?v={favicon_version}">
<link rel="alternate icon" type="image/x-icon" href="/favicon.ico?v={favicon_version}">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v={favicon_version}">
<link rel="manifest" href="/site.webmanifest?v={favicon_version}">
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; height: 100dvh; overflow: hidden;
    background: #0d1117; color: #e6edf3; font-family: -apple-system, sans-serif; font-size: 1.125rem; }}
  .app {{ height: 100%; display: flex; }}
{sidebar_css}
  .launcher-pane {{ min-width: 0; flex: 1; display: flex; flex-direction: column; }}
  .pane-heading {{ width: min(100% - 40px, 960px); margin: 0 auto; padding-top: 26px; }}
  .pane-heading h1 {{ margin: 0; font-size: 1.35rem; }}
  .launcher-frame {{ min-width: 0; width: 100%; flex: 1; border: 0; background: #0d1117; }}
  @media (max-width: 799px) {{
    /* SPは一覧を全画面表示。新規作成はlauncher-openで切り替える。 */
    aside {{ width: 100%; flex: 1; border-right: none;
      --aside-pad-b: max(12px, env(safe-area-inset-bottom)); }}
    .launcher-pane {{ display: none; }}
  }}
</style></head><body class="{body_class}">
<div class="app"><aside>{sidebar_heading}{sessions_sidebar}</aside>
<main class="launcher-pane"><header class="pane-heading"><h1>新規セッション</h1></header>
<iframe class="launcher-frame" title="＋ 新規セッションを開始"
  src="/new?embedded=1&amp;lang={language}"></iframe></main></div>
<script>
  const session = null;
  const bootId = {boot_json};
{sidebar_js}
</script>
</body></html>"""


TERMINAL_PAGE = r"""<!doctype html>
<html lang="{language}"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Agent Deck">
<meta name="theme-color" content="#171523">
<title>{title}</title>
<script src="/static/font-scale.js?v={favicon_version}"></script>
<link rel="icon" type="image/svg+xml" href="/favicon.svg?v={favicon_version}">
<link rel="alternate icon" type="image/x-icon" href="/favicon.ico?v={favicon_version}">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v={favicon_version}">
<link rel="manifest" href="/site.webmanifest?v={favicon_version}">
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; height: 100dvh; overflow: hidden;
    background: #0d1117; color: #e6edf3; font-family: -apple-system, sans-serif; font-size: 1.125rem; }}
  .app {{ height: 100%; display: flex; }}
{sidebar_css}
  header .ctx {{ font-size: .72rem; padding: 2px 7px; }}
  #artifacts {{ display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 12px;
    max-height: 80px; overflow: auto; overscroll-behavior: contain;
    border-bottom: 1px solid #30363d; background: #161b22; flex-shrink: 0; }}
  #artifacts:empty {{ display: none; }}
  #artifacts .art {{ font-size: .78rem; }}
  #conversation-search {{ flex-shrink: 0; display: flex; align-items: center; gap: 7px;
    padding: 8px 12px; border-bottom: 1px solid #30363d; background: #161b22; }}
  #conversation-search[hidden], body.review-open #conversation-search {{ display: none; }}
  #conversation-search input {{ min-width: 0; flex: 1; padding: 8px 10px;
    border: 1px solid #484f58; border-radius: 8px; background: #0d1117;
    color: #e6edf3; font: inherit; font-size: .88rem; }}
  #conversation-search .search-count {{ flex: 0 0 auto; min-width: 54px;
    color: #8b949e; font-size: .76rem; text-align: center; }}
  #conversation-search button {{ flex: 0 0 auto; width: 36px; height: 34px; padding: 0;
    font-size: .9rem; cursor: pointer; }}
  #conversation-search button:disabled {{ opacity: .4; cursor: default; }}
  .message.user .bubble {{ cursor: pointer; }}
  .message.user .bubble:hover {{ border-color: #58a6ff; }}
  .bubble .image-card {{ width: fit-content; max-width: 100%; margin: 10px 0;
    border: 1px solid #30363d; border-radius: 10px; overflow: hidden; background: #161b22; }}
  .bubble img.thumb {{ display: block; max-width: min(360px, 100%); max-height: 280px;
    margin: 0; border: 0; cursor: zoom-in; }}
  .bubble .inline-images {{ display: flow-root; }}
  .bubble .inline-images:empty {{ display: block; height: 0; }}
  .bubble .inline-images-more {{ display: block; margin: 8px 0; padding: 6px 11px;
    border: 1px solid #30363d; border-radius: 9px; background: #21262d; color: #e6edf3;
    font: inherit; font-size: .82rem; cursor: pointer; }}
  .bubble .image-caption {{ max-width: min(520px, 100%); padding: 8px 10px;
    border-top: 1px solid #30363d; font-size: .76rem; line-height: 1.4; }}
  .bubble .image-context {{ display: block; margin-bottom: 5px; color: #c9d1d9;
    font-size: .9rem; }}
  .bubble .image-description {{ display: block; margin-bottom: 5px; color: #e6edf3;
    font-size: .9rem; }}
  .bubble .image-name {{ display: block; color: #e6edf3; font-weight: 600; }}
  .bubble .image-path {{ display: block; margin-top: 2px; overflow-wrap: anywhere;
    color: #8b949e; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .bubble a.file-chip {{ display: inline-block; max-width: 100%; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; margin: 6px 0; padding: 7px 12px;
    border: 1px solid #30363d; border-radius: 9px; background: #21262d;
    color: #e6edf3; text-decoration: none; font-size: .92em; }}
  .bubble a.file-chip:hover {{ border-color: #58a6ff; }}
  .bubble .pdf-card, .bubble .video-card {{ margin: 12px 0; }}
  .bubble .video-card .file-chip {{ margin-bottom: 8px; }}
  .bubble video.video-preview {{ display: block; max-width: 100%; max-height: min(68vh, 640px);
    border: 1px solid #3d444d; border-radius: 9px; background: #000; }}
  .bubble .pdf-card .file-chip {{ margin-bottom: 8px; }}
  .bubble iframe.pdf-preview {{ display: block; width: 100%; height: min(68vh, 680px);
    min-height: 420px; border: 1px solid #3d444d; border-radius: 9px; background: #fff; }}
  #lightbox {{ position: fixed; inset: 0; z-index: 200; display: grid; grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center; gap: 12px; padding: 52px 14px 18px; background: #000e; }}
  #lightbox[hidden] {{ display: none; }}
  #lightbox figure {{ min-width: 0; margin: 0; text-align: center; }}
  #lightbox img {{ display: block; max-width: 100%; max-height: calc(100vh - 150px);
    margin: 0 auto; border-radius: 8px; }}
  #lightbox figcaption {{ margin-top: 10px; line-height: 1.4; }}
  #lightbox-context {{ display: block; max-width: 900px; margin: 0 auto 6px;
    color: #c9d1d9; font-size: 1rem; }}
  #lightbox-description {{ display: block; margin-bottom: 6px; color: #e6edf3;
    font-size: 1rem; }}
  #lightbox figcaption strong, #lightbox figcaption code {{ display: block; }}
  #lightbox figcaption code {{ margin-top: 3px; color: #8b949e; overflow-wrap: anywhere; }}
  #lightbox-count {{ display: block; margin-top: 5px; color: #8b949e; font-size: .8rem; }}
  #lightbox button {{ position: static; flex: none; width: 44px; height: 44px; padding: 0;
    border-radius: 999px; background: #21262dcc; cursor: pointer; }}
  #lightbox button:disabled {{ visibility: hidden; }}
  #lightbox-close {{ position: absolute !important; top: 10px; right: 12px; }}
  @media (max-width: 599px) {{
    #lightbox {{ gap: 6px; padding-inline: 7px; }}
    #lightbox button {{ width: 38px; height: 38px; }}
  }}
  /* 一覧（/）へ戻るリンク。PCはサイドバー常設なので出さない */
  #back-link {{ display: none; flex: 0 0 auto; padding: 7px 10px;
    border: 1px solid #484f58; border-radius: 8px; }}
  .terminal {{ min-width: 0; flex: 1; display: flex; flex-direction: column; }}
  #review-pane {{ flex: 1; min-height: 0; display: none;
    flex-direction: column; background: #0d1117; }}
  body.review-open #review-pane {{ display: flex; }}
  body.review-open #chat, body.review-open #screen {{ display: none; }}
  .review-head {{ flex-shrink: 0; padding: 10px 12px; border-bottom: 1px solid #30363d;
    background: #161b22; }}
  .review-title-row {{ display: flex; align-items: center; gap: 8px; }}
  .review-title-row strong {{ min-width: 0; flex: 1; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }}
  .review-title-row button {{ flex: 0 0 auto; width: auto; padding: 5px 9px; font-size: .82rem; }}
  .review-meta {{ margin-top: 4px; color: #8b949e; font-size: .76rem; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }}
  #review-content {{ flex: 1; min-height: 0; display: flex; flex-direction: column; }}
  #review-message {{ padding: 20px; color: #8b949e; line-height: 1.5; }}
  #review-files {{ flex-shrink: 0; max-height: 30%; overflow-y: auto;
    border-bottom: 1px solid #30363d; }}
  .review-dir, .review-file {{ display: flex; align-items: center; width: 100%; gap: 6px;
    padding: 5px 11px; text-align: left; border: 0; border-radius: 0;
    background: #161b22; font: .78rem ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .review-dir:hover, .review-file:hover {{ background: #21262d; }}
  .review-file.active {{ background: #1f6feb22; color: #fff; }}
  .review-file-row {{ display: flex; align-items: center; }}
  .review-file-row .review-file {{ flex: 1; min-width: 0; }}
  .review-file.viewed .path {{ color: #8b949e; }}
  .review-viewed {{ flex: 0 0 auto; display: flex; align-items: center; gap: 4px;
    padding: 4px 10px 4px 4px; font-size: .75rem; cursor: pointer; color: #8b949e; }}
  .review-viewed input {{ width: auto; margin: 0; accent-color: #3fb950; }}
  #review-sync-message {{ color: #e3b341; font-size: .76rem; padding-top: 4px; }}
  #review-sync-message[hidden] {{ display: none; }}
  .review-dir .chevron {{ flex: 0 0 auto; width: 12px; color: #8b949e;
    transition: transform .1s; }}
  .review-dir.collapsed .chevron {{ transform: rotate(-90deg); }}
  .review-dir .folder {{ flex: 0 0 auto; color: #768ea7; }}
  .review-dir .path, .review-file .path {{ min-width: 0; flex: 1; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }}
  .review-file .adds {{ color: #3fb950; }} .review-file .dels {{ color: #f85149; }}
  /* GitHub風の変更種別アイコン（追加/変更/削除/リネーム） */
  .review-file .st {{ flex: 0 0 auto; box-sizing: border-box; width: 14px; height: 14px;
    border: 1px solid currentColor; border-radius: 3px; font-size: 10px;
    line-height: 11px; text-align: center; user-select: none; }}
  .st-A {{ color: #3fb950; }} .st-M {{ color: #d29922; }}
  .st-D {{ color: #f85149; }} .st-R {{ color: #8b949e; }}
  #review-diff {{ flex: 1; min-height: 0; overflow: auto; font: .75rem/1.5 ui-monospace,
    SFMono-Regular, Menlo, monospace; }}
  .diff-file-title {{ position: sticky; top: 0; z-index: 1; padding: 8px 10px;
    background: #161b22; border-bottom: 1px solid #30363d; font-weight: 700; }}
  .diff-row {{ display: flex; min-width: max-content; white-space: pre; }}
  .diff-row:hover {{ filter: brightness(1.2); }}
  .diff-row.selectable {{ cursor: pointer; }}
  .diff-row.selected {{ background: #1f6feb66; box-shadow: inset 3px 0 #58a6ff; }}
  .diff-no {{ position: sticky; left: 0; width: 48px; flex: 0 0 48px; padding: 0 6px;
    text-align: right; color: #6e7681; background: inherit; user-select: none; }}
  .diff-code {{ padding-right: 16px; }}
  .diff-add {{ background: #2ea04326; }} .diff-del {{ background: #f8514926; }}
  .diff-hunk {{ color: #8ab4f8; background: #1f6feb20; }}
  .diff-note {{ color: #8b949e; }}
  /* 差分のシンタックスハイライト（GitHubダークテーマ準拠の配色） */
  .tok-c {{ color: #8b949e; font-style: italic; }}
  .tok-s {{ color: #a5d6ff; }}
  .tok-k {{ color: #ff7b72; }}
  .tok-n {{ color: #79c0ff; }}
  .tok-t {{ color: #7ee787; }}
  .tok-f {{ color: #d2a8ff; }}
  #review-selection {{ flex-shrink: 0; display: flex; align-items: center; gap: 7px;
    padding: 7px 11px; border-bottom: 1px solid #30363d; background: #1f6feb1f;
    color: #8ab4f8; font-size: .8rem; }}
  #review-selection[hidden] {{ display: none; }}
  #review-selection span {{ min-width: 0; flex: 1; }}
  #review-selection button {{ flex: 0 0 auto; width: auto; padding: 5px 9px; font-size: .78rem; }}
  header {{ position: relative; padding: 10px 12px; display: flex; align-items: center; gap: 10px;
    border-bottom: 1px solid #30363d; background: #161b22; flex-shrink: 0; z-index: 2; }}
  header a {{ color: #8ab4f8; text-decoration: none; font-size: 1rem; }}
  header button {{ flex: 0 0 auto; padding: 7px 10px; }}
  /* セッション操作は画面幅にかかわらずハンバーガーメニューにまとめる。 */
  #menu-toggle {{ display: block; flex: 0 0 auto; }}
  header .actions {{ display: none; }}
  header .actions.open {{ display: flex; flex-direction: column; align-items: stretch; gap: 8px;
    position: absolute; top: calc(100% + 6px); right: 10px; z-index: 60;
    min-width: 210px; padding: 10px; background: #161b22;
    border: 1px solid #484f58; border-radius: 12px; box-shadow: 0 10px 28px #000c; }}
  header .actions.open .menu-label {{ display: inline; }}
  header .actions.open .label, header .actions.open .icon {{ display: none; }}
  header .actions.open button, header .actions.open a {{ text-align: left; padding: 11px 14px;
    font-size: .95rem; }}
  header button.warn {{ border-color: #d63545; color: #ff9c9c; }}
  header button.note-button {{ color: #d29922; }}
  header div {{ min-width: 0; flex: 1; }}
  /* 幅が足りないときはツール名から削り、モデル名は最後まで残す。 */
  header strong {{ display: flex; align-items: center; min-width: 0; white-space: nowrap; }}
  header strong .name {{ overflow: hidden; text-overflow: ellipsis; }}
  header .model {{ flex: 0 0 auto; margin-left: 7px; padding: 2px 8px;
    border: 1px solid #30363d; border-radius: 999px; font-family: inherit;
    background: #1f6feb1f; color: #8ab4f8; font-size: .72rem; font-weight: 600; }}
  header button.model {{ cursor: pointer; }}
  header button.model:hover {{ border-color: #58a6ff; }}
  .model-choices {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 20px; }}
  .model-choices button {{ flex: 1 0 auto; padding: 12px 16px; border: 1px solid #3d444d;
    border-radius: 9px; background: #21262d; color: #e6edf3; cursor: pointer; }}
  .model-choices button:hover {{ border-color: #58a6ff; background: #1f6feb22; }}
  .model-choices button[disabled] {{ opacity: .5; cursor: default; }}
  header .icon {{ display: none; }}
  /* SPのハンバーガーメニュー内だけで使う説明的ラベル */
  header .menu-label {{ display: none; }}
  header img.icon {{ width: 19px; height: 19px; border-radius: 4px; vertical-align: -4px; }}
  header small {{ display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    color: #8b949e; margin-top: 2px; }}
  #screen {{ flex: 1; min-height: 0; margin: 0; padding: 12px; overflow: auto; white-space: pre-wrap;
    overflow-wrap: anywhere; font: 1.125rem/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; }}
  #chat {{ flex: 1; min-height: 0; overflow-y: auto; padding: 22px max(16px, 6vw); }}
  #chat-navigation {{ position: relative; flex: 0 0 0; }}
  #chat[hidden] ~ #chat-navigation, body.review-open #chat-navigation {{ display: none; }}
  #jump-latest {{ position: absolute; right: 16px; bottom: 12px; min-height: 44px;
    padding: 10px 16px; border: 1px solid #484f58; border-radius: 999px;
    background: #21262d; color: #e6edf3; font: inherit; font-size: .85rem;
    box-shadow: 0 3px 12px #0006; cursor: pointer; }}
  #jump-latest:hover {{ border-color: #58a6ff; background: #30363d; }}
  #jump-latest:focus-visible {{ outline: 2px solid #58a6ff; outline-offset: 2px; }}
  .message {{ max-width: 860px; margin: 0 auto 22px; }}
  .message.user {{ display: flex; flex-direction: column; align-items: flex-end; }}
  .bubble {{ overflow-wrap: anywhere; line-height: 1.65; }}
  .message.user .bubble {{ max-width: min(82%, 720px); padding: 11px 15px;
    border: 1px solid #3d444d; border-radius: 18px 18px 5px 18px; background: #21262d; }}
  .message.assistant .bubble {{ padding: 4px 2px; }}
  .message.auto details {{ border-left: 2px solid #30363d; padding-left: 10px; color: #8b949e; }}
  .message.auto summary {{ cursor: pointer; display: flex; gap: 8px; min-width: 0;
    font-size: .8125rem; list-style: none; }}
  .message.auto summary::-webkit-details-marker {{ display: none; }}
  .message.auto .auto-label {{ flex: none; }}
  .message.auto .auto-first {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .message.auto details[open] .auto-first {{ display: none; }}
  .message.auto .bubble {{ padding: 6px 2px; font-size: .875rem; }}
  .message.pending .bubble {{ opacity: .55; }}
  .bubble mark.search-hit {{ padding: 1px 2px; border-radius: 3px;
    background: #bb8009; color: #fff; }}
  .bubble mark.search-hit.current {{ background: #f0883e; outline: 2px solid #f0c36b; }}
  .bubble.collapsed {{ max-height: 320px; overflow: hidden; position: relative; }}
  .bubble.collapsed::after {{ content: ""; position: absolute; inset: auto 0 0 0; height: 72px;
    background: linear-gradient(transparent, #0d1117); pointer-events: none; }}
  .message.user .bubble.collapsed::after {{ background: linear-gradient(transparent, #21262d); }}
  .expand-toggle {{ flex: none; width: auto; align-self: flex-end; margin-top: 7px;
    padding: 4px 13px; font-size: .8rem; color: #8b949e; background: #161b22;
    border: 1px solid #3d444d; border-radius: 999px; cursor: pointer; }}
  .message.assistant .expand-toggle {{ display: inline-block; margin-left: 2px; }}
  .expand-toggle:hover {{ color: #e6edf3; border-color: #58a6ff; }}
  #generation-status {{ flex-shrink: 0; display: flex; align-items: center; gap: 9px;
    padding: 10px max(16px, 6vw); border-top: 1px solid #30363d;
    background: #161b22; color: #d9884f; font-size: .92rem; }}
  #generation-status[hidden], body.review-open #generation-status,
  #screen:not([hidden]) ~ #generation-status {{ display: none; }}
  #generation-status::before {{ content: "✻"; flex-shrink: 0;
    animation: activity-pulse 1.3s ease-in-out infinite; }}
  #generation-status strong {{ flex-shrink: 0; font-size: inherit; }}
  #cli-update {{ flex-shrink: 0; margin: 10px max(16px, 6vw); padding: 12px 14px;
    border: 1px solid #d29922; border-radius: 10px; background: #d2992212;
    color: #e6edf3; font-size: .92rem; }}
  #cli-update[hidden] {{ display: none; }}
  #cli-update p {{ margin: 6px 0; }}
  #cli-update-detail {{ color: #8b949e; overflow-wrap: anywhere; }}
  #cli-update button {{ margin-top: 6px; }}
  #generation-detail {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    color: #8b949e; }}
  @media (prefers-reduced-motion: reduce) {{
    #generation-status::before {{ animation: none; }}
  }}
  .message.auth .bubble {{ padding: 14px 16px; border: 1px solid #d29922;
    border-radius: 10px; background: #d2992212; }}
  .message.question {{ padding: 14px; border: 1px solid #d29922; border-radius: 12px; }}
  .question-title {{ margin: 0 0 10px; font-weight: 700; }}
  .question .choice {{ display: block; width: 100%; margin: 6px 0; padding: 10px 13px;
    text-align: left; border: 1px solid #3d444d; border-radius: 9px; background: #21262d;
    color: #e6edf3; cursor: pointer; }}
  .question .choice:hover {{ border-color: #d29922; background: #2a2f37; }}
  .question .choice small {{ display: block; margin-top: 3px; color: #8b949e; }}
  .question .choice[aria-pressed="true"] {{ border-color: #d29922; background: #d2992222; }}
  .question .choice[aria-pressed="true"] strong::before {{ content: "✔ "; color: #d29922; }}
  .question-submit {{ display: block; width: 100%; margin: 12px 0 0; padding: 11px 13px;
    border: 0; border-radius: 9px; background: #d29922; color: #1c2128;
    font-weight: 700; cursor: pointer; }}
  .question-submit[disabled] {{ opacity: .45; cursor: default; }}
  .question-custom {{ width: 100%; min-height: 88px; margin-top: 4px; resize: vertical; }}
  .bubble p {{ margin: 0 0 12px; white-space: pre-wrap; }}
  .bubble p:last-child {{ margin-bottom: 0; }}
  .bubble h1, .bubble h2, .bubble h3 {{ margin: 20px 0 10px; line-height: 1.35; }}
  .bubble h1:first-child, .bubble h2:first-child, .bubble h3:first-child {{ margin-top: 0; }}
  .bubble h1 {{ font-size: 1.45rem; }} .bubble h2 {{ font-size: 1.25rem; }}
  .bubble h3 {{ font-size: 1.1rem; }}
  .bubble ul, .bubble ol {{ margin: 8px 0 14px; padding-left: 1.6em; }}
  .bubble li {{ margin: 4px 0; }}
  .bubble li > ul, .bubble li > ol {{ margin: 4px 0; padding-left: 1.5em; }}
  .bubble code {{ padding: 2px 5px; border-radius: 5px; background: #6e768133;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .9em; }}
  .bubble pre {{ margin: 12px 0; padding: 13px; overflow-x: auto; border: 1px solid #30363d;
    border-radius: 9px; background: #010409; white-space: pre; }}
  .bubble pre code {{ padding: 0; background: none; font-size: .88rem; }}
  .bubble code.copyable {{ cursor: pointer; -webkit-tap-highlight-color: #58a6ff55; }}
  .bubble code.copyable:active {{ background: #58a6ff55; }}
  @media (hover: hover) {{
    .bubble code.copyable:hover {{ background: #6e768166; }}
  }}
  .bubble .code-block {{ position: relative; isolation: isolate; margin: 12px 0; }}
  .bubble .code-block pre {{ margin: 0; padding-right: 100px; }}
  /* 長いコードの途中を読んでいても押せるよう、ボタンは見えている範囲の上端に留める */
  .bubble .code-actions {{ position: absolute; z-index: 1; top: 0; right: 0; bottom: 0;
    padding: 7px 8px 7px 0; box-sizing: border-box; pointer-events: none; }}
  .bubble .code-copy {{ position: sticky; top: 7px; display: block; width: auto; height: 32px; padding: 0 12px;
    font-size: .78rem; border-radius: 7px; border: 1px solid #3d444d; background: #21262d;
    color: #adbac7; cursor: pointer; pointer-events: auto;
    -webkit-user-select: none; user-select: none; }}
  .bubble .code-copy:hover {{ background: #30363d; border-color: #6e7681; color: #e6edf3; }}
  .bubble blockquote {{ margin: 10px 0; padding: 2px 0 2px 12px; color: #8b949e;
    border-left: 3px solid #484f58; }}
  .bubble .table-wrap {{ margin: 12px 0; overflow-x: auto; }}
  .bubble table {{ width: 100%; border-collapse: collapse; font-size: .94rem; }}
  .bubble th, .bubble td {{ padding: 8px 10px; border: 1px solid #30363d; text-align: left; }}
  .bubble th {{ background: #161b22; font-weight: 700; }}
  .bubble tr:nth-child(even) td {{ background: #161b2266; }}
  .bubble hr {{ margin: 18px 0; border: 0; border-top: 1px solid #30363d; }}
  .bubble strong {{ font-weight: 700; }}
  .bubble a {{ color: #58a6ff; text-decoration: underline; text-underline-offset: 3px; }}
  .chat-empty {{ color: #8b949e; text-align: center; margin-top: 20vh; }}
  .controls {{ flex-shrink: 0; padding: 8px max(8px, env(safe-area-inset-right))
    max(8px, env(safe-area-inset-bottom)) max(8px, env(safe-area-inset-left));
    border-top: 1px solid #30363d; background: #161b22; }}
  #attachment-preview {{ display: flex; gap: 8px; margin-bottom: 8px; padding-bottom: 2px;
    overflow-x: auto; overscroll-behavior-x: contain; }}
  #attachment-preview[hidden] {{ display: none; }}
  .input-attachment {{ position: relative; flex: 0 0 116px; margin: 0;
    overflow: hidden; border: 1px solid #3d444d; border-radius: 9px; background: #0d1117; }}
  .input-attachment img {{ display: block; width: 116px; height: 88px; object-fit: cover;
    cursor: zoom-in; }}
  .input-attachment figcaption {{ padding: 5px 7px; overflow: hidden;
    color: #8b949e; font-size: .68rem; text-overflow: ellipsis; white-space: nowrap; }}
  .input-attachment .remove-attachment {{ position: absolute; top: 4px; right: 4px;
    width: 28px; height: 28px; flex: none; padding: 0; border-color: #8b949e;
    border-radius: 50%; background: #0d1117dd; color: #fff; line-height: 26px;
    box-shadow: 0 1px 5px #000a; cursor: pointer; }}
  textarea {{ width: 100%; min-height: 80px; resize: vertical; padding: 12px; color: #e6edf3;
    background: #0d1117; border: 1px solid #484f58; border-radius: 8px;
    font-family: inherit; font-size: max(16px, 1.0625rem); line-height: 1.5; }}
  .buttons {{ display: flex; gap: 6px; margin-top: 7px; }}
  #attach {{ flex: 0 0 auto; padding: 10px 13px; font-size: 1.05rem; }}
  button {{ flex: 1; padding: 10px 6px; color: #e6edf3; background: #21262d;
    border: 1px solid #484f58; border-radius: 8px; font-size: 1rem; }}
  button.primary {{ background: #238636; border-color: #2ea043; font-weight: 600; }}
  button.danger {{ color: #ff7b72; }}
  #selection-quote {{ position: fixed; z-index: 90; flex: none; width: auto; padding: 7px 11px;
    border-color: #58a6ff; background: #1f6feb; color: #fff; border-radius: 8px;
    box-shadow: 0 6px 18px #000a; font-size: .82rem; white-space: nowrap; cursor: pointer; }}
  #selection-quote[hidden] {{ display: none; }}
  #copy-toast {{ position: fixed; z-index: 95; left: 50%; bottom: 25%; transform: translateX(-50%);
    box-sizing: border-box; width: max-content; max-width: calc(100vw - 32px); padding: 9px 14px;
    border: 1px solid #2ea043; border-radius: 9px; background: #12261e; color: #e6edf3;
    font-size: .875rem; overflow-wrap: anywhere; pointer-events: none; }}
  #copy-toast.failed {{ border-color: #f85149; background: #2d1517; }}
  #copy-toast[hidden] {{ display: none; }}
  #status {{ min-height: 20px; color: #8b949e; font-size: .9rem; margin-top: 6px; }}
  .modal {{ position: fixed; inset: 0; z-index: 100; display: grid; place-items: center; padding: 20px; background: #000b; }}
  .modal[hidden] {{ display: none; }}
  .modal-card {{ width: min(100%, 440px); padding: 22px; border: 1px solid #484f58; border-radius: 14px; background: #161b22; }}
  .modal-card p {{ margin: 0 0 20px; font-size: 1.1rem; line-height: 1.5; }}
  .modal-card textarea {{ min-height: 120px; margin-bottom: 12px; }}
  .modal-actions {{ display: flex; gap: 10px; }}
  .modal-actions button {{ padding: 13px; }}
  @media (max-width: 799px) {{
    /* SPはサイドバーを出さず、ヘッダーの ← で一覧（/）へ戻る。 */
    aside {{ display: none; }}
    #back-link {{ display: block; }}
    .terminal {{ width: 100%; }}
    #review-pane {{ width: 100%; min-width: 0; }}
    #review-files {{ max-height: 34%; }}
    /* 狭い画面ではボタンを記号だけにして、ツール名とモデルを読める幅を残す。 */
    header {{ gap: 7px; padding: 9px 10px; }}
    header a {{ font-size: .95rem; }}
    header button {{ padding: 7px 11px; font-size: 1.05rem; }}
    header .label {{ display: none; }}
    header .icon {{ display: inline; }}
    header strong {{ font-size: .98rem; }}
    header small {{ font-size: .8rem; }}
  }}
</style></head><body{body_class}>
<div class="app"><aside>{sidebar_heading}{sessions_sidebar}</aside><main class="terminal">
<header><a id="back-link" href="/">←<span class="label"> 一覧</span></a><div><strong>{tool_html}{model_badge}{context_badge}</strong>
<small title="{cwd_full}">{cwd}</small></div><div class="actions" id="header-actions">{restart_button}{note_button}</div>
<button type="button" id="history"><span class="label">ターミナル</span><span class="icon">▤</span></button>
<button type="button" id="search-toggle" title="会話を検索" aria-label="会話を検索"><span class="label">検索</span><span class="icon">⌕</span></button>
<button type="button" id="review-toggle" title="デフォルトブランチとの差分"><span class="label">差分</span><span class="icon">±</span></button>
<button type="button" id="menu-toggle" aria-label="メニュー">☰</button></header>
<div id="artifacts">{artifacts_html}</div>
<div id="conversation-search" role="search" hidden>
  <input type="search" id="conversation-search-input" placeholder="会話内を検索" aria-label="会話内を検索">
  <span class="search-count" id="conversation-search-count" aria-live="polite"></span>
  <button type="button" id="conversation-search-prev" title="前の一致" aria-label="前の一致">↑</button>
  <button type="button" id="conversation-search-next" title="次の一致" aria-label="次の一致">↓</button>
  <button type="button" id="conversation-search-close" title="検索を閉じる" aria-label="検索を閉じる">×</button>
</div>
<div id="chat"><div class="chat-empty">会話を読み込み中...</div></div>
<pre id="screen" hidden>接続中...</pre>
<div id="chat-navigation">
  <button type="button" id="jump-latest" aria-controls="chat" hidden>↓ 最新メッセージに移動</button>
</div>
<section id="review-pane" aria-label="デフォルトブランチとの差分">
  <div class="review-head">
    <div class="review-title-row"><strong id="review-title">変更差分</strong>
      <button type="button" id="review-refresh" title="再読み込み">↻</button>
      <button type="button" id="review-close" title="チャットに戻る">×</button>
    </div>
    <div class="review-meta" id="review-meta">デフォルトブランチと比較します</div>
    <div class="review-meta" id="review-progress" hidden></div>
    <div id="review-sync-message" role="status" hidden></div>
  </div>
  <div id="review-content">
    <div id="review-message">差分を読み込み中...</div>
    <div id="review-selection" hidden><span id="review-selection-count"></span>
      <button type="button" id="review-selection-clear">解除</button></div>
    <div id="review-files" hidden></div>
    <div id="review-diff" hidden></div>
  </div>
</section>
<button type="button" id="selection-quote" hidden>↩ 選択部分を引用</button>
<div id="copy-toast" role="status" hidden></div>
<div id="cli-update" role="status" aria-live="polite" hidden>
  <strong id="cli-update-label"></strong>
  <p id="cli-update-message"></p>
  <p id="cli-update-detail"></p>
  <button type="button" id="cli-update-restart" data-restart="keep" hidden>再起動して会話を再開</button>
</div>
<div id="generation-status" role="status" aria-live="polite" hidden>
  <strong>回答を生成中</strong><span id="generation-detail"></span>
</div>
<div class="controls">
  <div id="attachment-preview" hidden aria-label="添付画像のプレビュー"></div>
  <textarea id="input" placeholder="メッセージを入力（! でコマンド実行、📎 でファイル添付）"></textarea>
  <input type="file" id="file-picker" multiple hidden>
  <div class="buttons">
    <button type="button" id="attach" title="ファイルを添付" aria-label="ファイルを添付">📎</button>
    <button type="button" data-key="Escape">Esc</button>
    <button type="button" data-key="C-c">Ctrl+C</button>
    <button type="button" id="enter">Enter</button>
    <button type="button" class="primary" id="send">送信</button>
    <button type="button" class="danger" id="kill">終了</button>
  </div>
  <div id="status"></div>
</div>
</main></div>
<div id="lightbox" hidden role="dialog" aria-modal="true" aria-label="画像ビューア">
  <button type="button" id="lightbox-close" aria-label="閉じる">×</button>
  <button type="button" id="lightbox-prev" aria-label="前の画像">‹</button>
  <figure><img alt="添付画像"><figcaption><span id="lightbox-context"></span>
    <span id="lightbox-description"></span>
    <strong id="lightbox-name"></strong>
    <code id="lightbox-path"></code><span id="lightbox-count"></span></figcaption></figure>
  <button type="button" id="lightbox-next" aria-label="次の画像">›</button>
</div>
<div class="modal" id="confirm-modal" hidden><div class="modal-card" role="dialog" aria-modal="true">
  <p id="confirm-message" style="white-space: pre-wrap; overflow-wrap: anywhere; max-height: 50vh; overflow-y: auto;">このセッションを終了しますか？</p><div class="modal-actions"><button type="button" id="confirm-cancel">キャンセル</button><button type="button" class="danger" id="confirm-ok">実行する</button></div>
</div></div>
<div class="modal" id="model-modal" hidden><div class="modal-card" role="dialog" aria-modal="true">
  <p>モデルを変更する</p>
  <div class="model-choices">{model_choices}</div>
  <div class="modal-actions"><button type="button" id="model-cancel">キャンセル</button></div>
</div></div>
<div class="modal" id="note-modal" hidden><div class="modal-card" role="dialog" aria-modal="true">
  <p>セッションメモ</p>
  <textarea id="note-input" maxlength="1000" placeholder="このセッションに関する任意のメモ"></textarea>
  <div class="modal-actions"><button type="button" id="note-cancel">キャンセル</button><button type="button" class="primary" id="note-save">保存</button></div>
</div></div>
<script>
  const session = {session_json};
  const initialConversationSearch = {search_json};
  let globalSearchLanding = !!initialConversationSearch;
  const bootId = {boot_json};
  let sessionNote = {note_json};
  let sessionPinned = {pinned_json};
  // 添付画像の拡大表示とページ送り
  const lightbox = document.getElementById("lightbox");
  const lightboxImage = lightbox.querySelector("img");
  const lightboxPrev = document.getElementById("lightbox-prev");
  const lightboxNext = document.getElementById("lightbox-next");
  let lightboxItems = [], lightboxIndex = -1;
  function updateLightbox() {{
    const item = lightboxItems[lightboxIndex];
    if (!item) return;
    lightboxImage.src = item.src;
    lightboxImage.alt = item.description || item.name || "添付画像";
    const context = document.getElementById("lightbox-context");
    context.textContent = item.context ? "文章: " + item.context : "";
    context.hidden = !item.context;
    const description = document.getElementById("lightbox-description");
    description.textContent = item.description ? "説明: " + item.description : "";
    description.hidden = !item.description;
    document.getElementById("lightbox-name").textContent = item.name;
    document.getElementById("lightbox-path").textContent = item.path;
    document.getElementById("lightbox-count").textContent =
      (lightboxIndex + 1) + " / " + lightboxItems.length;
    lightboxPrev.disabled = lightboxIndex === 0;
    lightboxNext.disabled = lightboxIndex === lightboxItems.length - 1;
  }}
  function showLightbox(selected) {{
    const root = selected.closest("#attachment-preview") || chat;
    lightboxItems = Array.from(root.querySelectorAll("img.thumb")).map(img => ({{
      element: img, src: img.src, name: img.dataset.name || "添付画像",
      path: img.dataset.path || "", description: img.dataset.description || "",
      context: img.dataset.context || ""
    }}));
    lightboxIndex = Math.max(0, lightboxItems.findIndex(item => item.element === selected));
    updateLightbox();
    lightbox.hidden = false;
  }}
  function closeLightbox() {{ lightbox.hidden = true; lightboxImage.removeAttribute("src"); }}
  function moveLightbox(step) {{
    const next = lightboxIndex + step;
    if (next < 0 || next >= lightboxItems.length) return;
    lightboxIndex = next; updateLightbox();
  }}
  lightbox.addEventListener("click", event => {{
    if (!event.target.closest("img, figcaption, button")) closeLightbox();
  }});
  document.getElementById("lightbox-close").addEventListener("click", closeLightbox);
  lightboxPrev.addEventListener("click", () => moveLightbox(-1));
  lightboxNext.addEventListener("click", () => moveLightbox(1));
  document.addEventListener("keydown", event => {{
    if (lightbox.hidden) return;
    if (event.key === "Escape") closeLightbox();
    else if (event.key === "ArrowLeft") moveLightbox(-1);
    else if (event.key === "ArrowRight") moveLightbox(1);
  }});
{sidebar_js}
  const screen = document.getElementById("screen");
  const chat = document.getElementById("chat");
  const jumpLatest = document.getElementById("jump-latest");
  const conversationSearch = document.getElementById("conversation-search");
  const conversationSearchInput = document.getElementById("conversation-search-input");
  const conversationSearchCount = document.getElementById("conversation-search-count");
  const conversationSearchPrev = document.getElementById("conversation-search-prev");
  const conversationSearchNext = document.getElementById("conversation-search-next");
  const generationStatus = document.getElementById("generation-status");
  const generationDetail = document.getElementById("generation-detail");
  const cliUpdate = document.getElementById("cli-update");
  const cliUpdateLabel = document.getElementById("cli-update-label");
  const cliUpdateMessage = document.getElementById("cli-update-message");
  const cliUpdateDetail = document.getElementById("cli-update-detail");
  const cliUpdateRestart = document.getElementById("cli-update-restart");
  const input = document.getElementById("input");
  const attachmentPreview = document.getElementById("attachment-preview");
  const status = document.getElementById("status");
  const noteButton = document.getElementById("note");
  const noteModal = document.getElementById("note-modal");
  const noteInput = document.getElementById("note-input");
  const reviewPane = document.getElementById("review-pane");
  const reviewTitle = document.getElementById("review-title");
  const reviewMeta = document.getElementById("review-meta");
  const reviewMessage = document.getElementById("review-message");
  const reviewFiles = document.getElementById("review-files");
  const reviewDiff = document.getElementById("review-diff");
  const reviewToggle = document.getElementById("review-toggle");
  const reviewSelection = document.getElementById("review-selection");
  const reviewSelectionCount = document.getElementById("review-selection-count");
  const reviewOpenMode = {diff_open_json};
  const linkedPullRequest = {pr_selector_json};
  const reviewBaseLabel = linkedPullRequest ? "PRベースブランチ" : "デフォルトブランチ";
  const reviewDiffLabel = reviewBaseLabel + "との差分";
  reviewPane.setAttribute("aria-label", reviewDiffLabel);
  reviewMeta.textContent = reviewBaseLabel + "と比較します";
  reviewToggle.title = reviewDiffLabel;
  let reviewData = null;
  let reviewLoadGeneration = 0;
  let activeReviewPath = "";
  const reviewProgress = document.getElementById("review-progress");
  const reviewSyncMessage = document.getElementById("review-sync-message");
  function updateViewedProgress() {{
    const files = (reviewData?.files || []).filter(file => file.viewerViewedState);
    reviewProgress.hidden = !reviewData?.pullRequest;
    reviewProgress.textContent = "GitHub Viewed · "
      + files.filter(file => file.viewerViewedState === "VIEWED").length + " / " + files.length;
  }}
  function showViewedMessage(message) {{
    reviewSyncMessage.textContent = message || "";
    reviewSyncMessage.hidden = !message;
  }}
  function viewedSyncReason(data) {{
    const reasons = [...new Set((data.files || []).map(file => file.viewedReason).filter(Boolean))];
    return data.viewedError || reasons.join(" · ");
  }}
  async function changeViewed(file, checkbox, button) {{
    const data = reviewData;
    const viewed = checkbox.checked;
    checkbox.disabled = true;
    showViewedMessage(viewedSyncReason(data));
    try {{
      const response = await fetch("/api/sessions/" + encodeURIComponent(session) + "/viewed", {{
        method: "POST",
        headers: {{"Content-Type": "application/x-www-form-urlencoded", "X-Agent-Deck-Request": "viewed"}},
        signal: AbortSignal.timeout(55000),
        body: new URLSearchParams({{path: file.path, viewed: viewed ? "1" : "0",
          head: data.pullRequest.headRefOid, base: data.mergeBaseOid, pr: data.pullRequest.url}})
      }});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Viewedを更新できませんでした");
      if (reviewData !== data) return;
      file.viewerViewedState = result.viewerViewedState;
      button.classList.toggle("viewed", result.viewerViewedState === "VIEWED");
      updateViewedProgress();
    }} catch (error) {{
      if (reviewData !== data) return;
      checkbox.checked = file.viewerViewedState === "VIEWED";
      showViewedMessage(error.message + " · ↻で最新状態を取得できます");
    }} finally {{ checkbox.disabled = !file.viewedSyncEnabled; }}
  }}
  let reviewManuallyOpened = false;
  const selectedDiffLines = new Map();
  let lastSelectedLine = null;
  let insertedDiffSelection = "";
  function diffSelectionText() {{
    if (!selectedDiffLines.size) return "";
    const groups = new Map();
    for (const item of selectedDiffLines.values()) {{
      if (!groups.has(item.path)) groups.set(item.path, []);
      groups.get(item.path).push(item);
    }}
    const parts = ["以下の選択行について確認してください。"];
    for (const [path, items] of groups) {{
      items.sort((a, b) => a.index - b.index);
      const numbers = items.map(item => item.line).join(", ");
      parts.push("\n" + path + ":" + numbers, "```diff", ...items.map(item => item.text), "```");
    }}
    return parts.join("\n") + "\n";
  }}
  function syncDiffSelectionToInput() {{
    if (insertedDiffSelection) input.value = input.value.replace(insertedDiffSelection, "");
    insertedDiffSelection = diffSelectionText();
    if (insertedDiffSelection) {{
      const prefix = input.value && !input.value.endsWith("\n") ? "\n" : "";
      insertedDiffSelection = prefix + insertedDiffSelection;
      input.value += insertedDiffSelection;
    }}
    syncInput();
  }}
  function updateDiffSelection() {{
    reviewSelection.hidden = selectedDiffLines.size === 0;
    reviewSelectionCount.textContent = selectedDiffLines.size + "行を選択中 · 入力欄に反映済み";
    reviewDiff.querySelectorAll(".diff-row[data-line-key]").forEach(row => {{
      row.classList.toggle("selected", selectedDiffLines.has(row.dataset.lineKey));
    }});
    syncDiffSelectionToInput();
  }}
  function clearDiffSelection() {{
    selectedDiffLines.clear(); lastSelectedLine = null; updateDiffSelection();
  }}
  // 既存の選択に隣接しているか（同じファイルで隣の行まで）。離れた場所を
  // 選び直すことが多いため、隣接しない新規選択は前の選択を置き換える
  function isNearSelection(item) {{
    for (const selected of selectedDiffLines.values()) {{
      if (selected.path === item.path && Math.abs(selected.index - item.index) <= 1) return true;
    }}
    return false;
  }}
  function toggleDiffRow(row, withShift) {{
    const item = row._diffItem;
    if (!item) return;
    if (withShift && lastSelectedLine && lastSelectedLine.path === item.path) {{
      const start = Math.min(lastSelectedLine.index, item.index);
      const end = Math.max(lastSelectedLine.index, item.index);
      reviewDiff.querySelectorAll(".diff-row[data-line-key]").forEach(candidate => {{
        const candidateIndex = Number(candidate.dataset.lineIndex);
        if (candidateIndex < start || candidateIndex > end) return;
        if (candidate._diffItem) selectedDiffLines.set(candidate._diffItem.key, candidate._diffItem);
      }});
    }} else if (selectedDiffLines.has(item.key)) {{
      selectedDiffLines.delete(item.key);
    }} else {{
      if (!isNearSelection(item)) selectedDiffLines.clear();
      selectedDiffLines.set(item.key, item);
    }}
    lastSelectedLine = item; updateDiffSelection();
  }}
  // ドラッグで複数行をまとめて選択する。タッチはスクロールと衝突するので
  // 対象外（従来どおりタップで1行ずつ / Shiftクリックで範囲選択）
  let dragPointer = null, dragAnchorRow = null, dragMoved = false;
  let dragBaseSelection = null, dragClientX = 0, dragClientY = 0;
  let dragScrollRaf = 0, suppressRowClick = false;
  function dragRowAt(clientX, clientY) {{
    const target = document.elementFromPoint(clientX, clientY);
    return target ? target.closest(".diff-row[data-line-key]") : null;
  }}
  function applyDragRange(row) {{
    if (!row || !dragAnchorRow || !row._diffItem) return;
    const start = Math.min(Number(dragAnchorRow.dataset.lineIndex), Number(row.dataset.lineIndex));
    const end = Math.max(Number(dragAnchorRow.dataset.lineIndex), Number(row.dataset.lineIndex));
    // ドラッグ開始前の選択状態へ毎回リセットしてから範囲を足すことで、
    // ドラッグを縮めたときに行き過ぎた分の選択が残らないようにする
    selectedDiffLines.clear();
    dragBaseSelection.forEach((value, key) => selectedDiffLines.set(key, value));
    reviewDiff.querySelectorAll(".diff-row[data-line-key]").forEach(candidate => {{
      const candidateIndex = Number(candidate.dataset.lineIndex);
      if (candidateIndex < start || candidateIndex > end) return;
      if (candidate._diffItem) selectedDiffLines.set(candidate._diffItem.key, candidate._diffItem);
    }});
    lastSelectedLine = row._diffItem;
    updateDiffSelection();
  }}
  function dragAutoScroll() {{
    if (dragPointer === null) return;
    const bounds = reviewDiff.getBoundingClientRect();
    const margin = 28;
    let delta = 0;
    if (dragClientY < bounds.top + margin) delta = -Math.min(24, bounds.top + margin - dragClientY);
    else if (dragClientY > bounds.bottom - margin) delta = Math.min(24, dragClientY - (bounds.bottom - margin));
    if (delta && dragMoved) {{
      reviewDiff.scrollTop += delta;
      applyDragRange(dragRowAt(dragClientX, dragClientY));
    }}
    dragScrollRaf = requestAnimationFrame(dragAutoScroll);
  }}
  reviewDiff.addEventListener("pointerdown", event => {{
    if (event.button !== 0 || event.pointerType === "touch") return;
    if (event.altKey) return;  // Alt押下時は通常のテキスト選択を通す
    const row = event.target.closest ? event.target.closest(".diff-row[data-line-key]") : null;
    if (!row) return;
    event.preventDefault();  // ドラッグ中にテキスト選択が走らないようにする
    dragPointer = event.pointerId; dragAnchorRow = row; dragMoved = false;
    // 既存の選択から離れた場所のドラッグは選択の置き換えとして扱う
    dragBaseSelection = row._diffItem && isNearSelection(row._diffItem)
      ? new Map(selectedDiffLines) : new Map();
    dragClientX = event.clientX; dragClientY = event.clientY;
    try {{ reviewDiff.setPointerCapture(event.pointerId); }} catch {{ /* 未対応環境では追従のみ */ }}
    dragScrollRaf = requestAnimationFrame(dragAutoScroll);
  }});
  reviewDiff.addEventListener("pointermove", event => {{
    if (event.pointerId !== dragPointer) return;
    dragClientX = event.clientX; dragClientY = event.clientY;
    const row = dragRowAt(event.clientX, event.clientY);
    if (!row || (!dragMoved && row === dragAnchorRow)) return;
    dragMoved = true;
    applyDragRange(row);
  }});
  function endDiffDrag(event) {{
    if (event.pointerId !== dragPointer) return;
    cancelAnimationFrame(dragScrollRaf);
    // 動かさず離した場合はクリック相当のトグルとして扱う。pointer capture中は
    // click の届き先がブラウザにより異なるため、click側は一律無視させる
    if (!dragMoved && dragAnchorRow && event.type === "pointerup") {{
      toggleDiffRow(dragAnchorRow, event.shiftKey);
    }}
    dragPointer = null; dragAnchorRow = null; dragBaseSelection = null;
    suppressRowClick = true;
    setTimeout(() => {{ suppressRowClick = false; }}, 0);
  }}
  reviewDiff.addEventListener("pointerup", endDiffDrag);
  reviewDiff.addEventListener("pointercancel", endDiffDrag);
  const reviewSeedKey = "reviewSeed:" + session;
  // 端末内のAIはPRの紐づけを知らないため、レビュー対象を伝える書き出しを
  // 入力欄へ一度だけプリセットする。送信するかどうかはユーザーに任せる
  function seedReviewContext() {{
    if (!linkedPullRequest || document.body.classList.contains("readonly")) return;
    if (localStorage.getItem(reviewSeedKey) === linkedPullRequest) return;
    localStorage.setItem(reviewSeedKey, linkedPullRequest);
    if (input.value.includes(linkedPullRequest)) return;
    input.value = "PR " + linkedPullRequest + " をレビューしています。\n" + input.value;
    syncInput();
  }}
  // 拡張子から言語グループを引き、行単位の正規表現でトークン色分けする。
  // 複数行コメント等は行をまたぐと崩れるが、差分ビューアの用途では許容する
  const DIFF_HIGHLIGHT_SPECS = {{
    clike: {{comment: "//.*|/\\*.*?(?:\\*/|$)",
      keywords: "abstract as async await break case catch chan class const continue"
        + " debugger default defer delete do else enum export extends fallthrough final"
        + " finally fn for func function get go if impl implements import in instanceof"
        + " interface internal is let loop match mod module mut new nil null of override"
        + " package private protected pub public range readonly return select self set"
        + " static struct super switch this throw trait true try type typeof undefined"
        + " unsafe use var void when where while with yield"}},
    py: {{comment: "#.*",
      keywords: "False None True and as assert async await break class continue def del"
        + " elif else except finally for from global if import in is lambda nonlocal not"
        + " or pass raise return self try while with yield"}},
    rb: {{comment: "#.*",
      keywords: "alias and attr_accessor attr_reader attr_writer begin break case class"
        + " def do else elsif end ensure false for if in module next nil not or private"
        + " protected public raise redo require require_relative rescue retry return self"
        + " super then true undef unless until when while yield"}},
    sh: {{comment: "#.*",
      keywords: "case do done echo elif else esac exit export fi for function if in"
        + " local read return set shift then unset until while"}},
    sql: {{comment: "--.*", ignoreCase: true,
      keywords: "add all alter and as asc begin by case column commit create default"
        + " delete desc distinct drop else end exists foreign from group having in index"
        + " inner insert into is join key left like limit not null offset on or order"
        + " outer primary references right rollback select set table then to transaction"
        + " union unique update values when where"}},
    css: {{comment: "/\\*.*?(?:\\*/|$)", keywords: ""}},
    html: {{comment: "<!--.*", keywords: "", tag: "</?[a-zA-Z][-\\w]*|/?>"}},
    data: {{comment: "#.*", keywords: "true false null"}},
  }};
  const DIFF_EXT_LANG = {{
    js: "clike", mjs: "clike", cjs: "clike", ts: "clike", tsx: "clike", jsx: "clike",
    go: "clike", rs: "clike", java: "clike", kt: "clike", swift: "clike", dart: "clike",
    c: "clike", h: "clike", cpp: "clike", hpp: "clike", cs: "clike", php: "clike",
    scala: "clike", py: "py", rb: "rb", rake: "rb", gemspec: "rb",
    sh: "sh", bash: "sh", zsh: "sh", sql: "sql", css: "css", scss: "css", less: "css",
    html: "html", htm: "html", erb: "html", vue: "html", svelte: "html", xml: "html",
    json: "data", yml: "data", yaml: "data", toml: "data", tf: "data",
  }};
  const diffLangPatterns = new Map();
  function diffLangFor(path) {{
    const ext = path.slice(path.lastIndexOf(".") + 1).toLowerCase();
    const name = DIFF_EXT_LANG[ext];
    if (!name) return null;
    if (!diffLangPatterns.has(name)) {{
      const spec = DIFF_HIGHLIGHT_SPECS[name];
      const parts = [
        "(?<c>" + spec.comment + ")",
        "(?<s>\"(?:\\\\.|[^\"\\\\])*\"|'(?:\\\\.|[^'\\\\])*'|`(?:\\\\.|[^`\\\\])*`)",
      ];
      if (spec.keywords) {{
        parts.push("\\b(?<k>" + spec.keywords.trim().split(/\s+/).join("|") + ")\\b");
      }}
      if (spec.tag) parts.push("(?<t>" + spec.tag + ")");
      parts.push("\\b(?<n>\\d[\\w]*(?:\\.[\\w]+)*)\\b");
      parts.push("\\b(?<f>[A-Za-z_][\\w$]*)(?=\\s*\\()");
      diffLangPatterns.set(name, new RegExp(parts.join("|"), spec.ignoreCase ? "gi" : "g"));
    }}
    return diffLangPatterns.get(name);
  }}
  function appendHighlighted(parent, text, pattern) {{
    let last = 0;
    for (const match of text.matchAll(pattern)) {{
      if (match.index > last) parent.append(text.slice(last, match.index));
      const kind = Object.keys(match.groups).find(name => match.groups[name] !== undefined);
      const span = document.createElement("span");
      span.className = "tok-" + kind;
      span.textContent = match[0];
      parent.append(span);
      last = match.index + match[0].length;
    }}
    if (last < text.length) parent.append(text.slice(last));
  }}
  function splitPatch(patch) {{
    const sections = new Map();
    let current = null;
    const saveCurrent = () => {{
      if (!current || !current.path) return;
      const existing = sections.get(current.path) || [];
      sections.set(current.path, existing.concat(current.lines));
    }};
    for (const line of (patch || "").split("\n")) {{
      if (line.startsWith("diff --git ")) {{
        saveCurrent();
        current = {{path: "", lines: [line]}};
        continue;
      }}
      if (!current) continue;
      current.lines.push(line);
      if (line.startsWith("+++ b/")) current.path = line.slice(6);
      else if (!current.path && line.startsWith("--- a/")) current.path = line.slice(6);
    }}
    saveCurrent();
    return sections;
  }}
  function renderDiffFile(file, lines) {{
    reviewDiff.replaceChildren();
    const heading = document.createElement("div");
    heading.className = "diff-file-title"; heading.textContent = file.path;
    reviewDiff.append(heading);
    const langPattern = diffLangFor(file.path);
    let oldLine = null, newLine = null;
    for (const [index, line] of (lines || []).entries()) {{
      const row = document.createElement("div"); row.className = "diff-row";
      let shownLine = "", lineClass = "diff-note";
      const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (hunk) {{
        oldLine = Number(hunk[1]); newLine = Number(hunk[2]); lineClass = "diff-hunk";
      }} else if (oldLine !== null && line.startsWith("+") && !line.startsWith("+++")) {{
        shownLine = String(newLine++); lineClass = "diff-add";
      }} else if (oldLine !== null && line.startsWith("-") && !line.startsWith("---")) {{
        shownLine = String(oldLine++); lineClass = "diff-del";
      }} else if (oldLine !== null && line.startsWith(" ")) {{
        shownLine = String(newLine); oldLine++; newLine++;
      }}
      row.classList.add(lineClass);
      const no = document.createElement("span"); no.className = "diff-no"; no.textContent = shownLine;
      const code = document.createElement("span"); code.className = "diff-code";
      // 追加・削除・文脈行のみ色分けする。先頭の +/-/空白 は差分記号なので素通しする
      if (langPattern && shownLine && line) {{
        code.append(line.charAt(0));
        appendHighlighted(code, line.slice(1), langPattern);
      }} else {{
        code.textContent = line;
      }}
      row.append(no, code);
      if (shownLine && !document.body.classList.contains("readonly")) {{
        const key = file.path + "\u0000" + index;
        const item = {{key, path: file.path, line: shownLine, text: line, index}};
        row.classList.add("selectable"); row.dataset.lineKey = key;
        row.title = "クリックで選択・ドラッグやShiftクリックで範囲選択";
        // マウス/ペンは pointer イベント側で処理済みなので、ここはタッチ等の
        // click だけを拾う
        row.addEventListener("click", event => {{
          if (suppressRowClick) return;
          toggleDiffRow(row, event.shiftKey);
        }});
        row.dataset.lineIndex = String(index); row._diffItem = item;
      }}
      reviewDiff.append(row);
    }}
    updateDiffSelection();
    reviewDiff.hidden = false;
  }}
  const FILE_STATUS_BADGES = {{
    A: ["+", "追加", "st-A"], D: ["−", "削除", "st-D"],
    R: ["→", "リネーム", "st-R"], C: ["→", "コピー", "st-R"],
  }};
  function fileStatusBadge(status) {{
    const [mark, label, cls] = FILE_STATUS_BADGES[status] || ["•", "変更", "st-M"];
    const badge = document.createElement("span");
    badge.className = "st " + cls; badge.textContent = mark; badge.title = label;
    return badge;
  }}
  function folderIcon() {{
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "14"); svg.setAttribute("height", "14");
    svg.classList.add("folder");
    const shape = document.createElementNS("http://www.w3.org/2000/svg", "path");
    shape.setAttribute("fill", "currentColor");
    shape.setAttribute("d", "M1.75 2.5h3.4c.54 0 1.05.24 1.39.66l.46.58c.05.06"
      + ".12.1.2.1h7.05c.69 0 1.25.56 1.25 1.25v7.16c0 .69-.56 1.25-1.25 1.25"
      + "H1.75c-.69 0-1.25-.56-1.25-1.25V3.75c0-.69.56-1.25 1.25-1.25Z");
    svg.append(shape);
    return svg;
  }}
  function buildFileTree(files) {{
    const root = {{dirs: new Map(), files: []}};
    for (const file of files) {{
      const parts = file.path.split("/");
      let node = root;
      for (const part of parts.slice(0, -1)) {{
        if (!node.dirs.has(part)) node.dirs.set(part, {{dirs: new Map(), files: []}});
        node = node.dirs.get(part);
      }}
      node.files.push(file);
    }}
    return root;
  }}
  function renderFileTree(node, depth, container, buttons, selectFile) {{
    const indent = 11 + depth * 13;
    for (const name of [...node.dirs.keys()].sort()) {{
      // GitHubと同様、ファイルを含まない一本道のディレクトリは1行にまとめる
      let label = name, child = node.dirs.get(name);
      while (!child.files.length && child.dirs.size === 1) {{
        const only = child.dirs.keys().next().value;
        label += "/" + only; child = child.dirs.get(only);
      }}
      const button = document.createElement("button"); button.type = "button";
      button.className = "review-dir"; button.style.paddingLeft = indent + "px";
      const chevron = document.createElement("span");
      chevron.className = "chevron"; chevron.textContent = "▾";
      const path = document.createElement("span"); path.className = "path";
      path.textContent = label;
      button.append(chevron, folderIcon(), path);
      const children = document.createElement("div");
      button.addEventListener("click", () => {{
        children.hidden = button.classList.toggle("collapsed");
      }});
      container.append(button, children);
      renderFileTree(child, depth + 1, children, buttons, selectFile);
    }}
    for (const file of [...node.files].sort((a, b) => a.path.localeCompare(b.path))) {{
      const button = document.createElement("button"); button.type = "button";
      button.className = "review-file";
      button.style.paddingLeft = (indent + 18) + "px";
      const path = document.createElement("span"); path.className = "path";
      path.textContent = file.path.split("/").pop(); path.title = file.path;
      const adds = document.createElement("span"); adds.className = "adds"; adds.textContent = "+" + file.additions;
      const dels = document.createElement("span"); dels.className = "dels"; dels.textContent = "−" + file.deletions;
      button.append(fileStatusBadge(file.status), path, adds, dels);
      button.addEventListener("click", () => selectFile(file, button));
      buttons.set(file.path, button);
      const row = document.createElement("div"); row.className = "review-file-row";
      row.append(button);
      if (reviewData.pullRequest) {{
        const label = document.createElement("label"); label.className = "review-viewed";
        const checkbox = document.createElement("input"); checkbox.type = "checkbox";
        checkbox.checked = file.viewerViewedState === "VIEWED";
        checkbox.disabled = !file.viewedSyncEnabled;
        checkbox.setAttribute("aria-label", file.path + " Viewed");
        label.title = file.viewedReason || reviewData.viewedError || "GitHubのViewedと同期";
        label.append(checkbox, document.createTextNode("Viewed"));
        checkbox.addEventListener("change", () => changeViewed(file, checkbox, button));
        button.classList.toggle("viewed", checkbox.checked);
        row.append(label);
      }}
      container.append(row);
    }}
  }}
  function renderDirectoryDiff(data) {{
    reviewData = data;
    reviewTitle.textContent = "変更差分";
    reviewMeta.textContent = data.baseRefName + " ← " + data.headRefName + " · "
      + (data.files || []).length + " files";
    reviewMessage.hidden = true; reviewFiles.hidden = false; reviewDiff.hidden = false;
    updateViewedProgress();
    showViewedMessage(viewedSyncReason(data));
    const patches = splitPatch(data.patch);
    const files = data.files || [];
    const selectFile = (file, button) => {{
      reviewFiles.querySelectorAll(".review-file").forEach(item => item.classList.remove("active"));
      button.classList.add("active");
      activeReviewPath = file.path;
      renderDiffFile(file, patches.get(file.path) || []);
    }};
    const buttons = new Map();
    reviewFiles.replaceChildren();
    renderFileTree(buildFileTree(files), 0, reviewFiles, buttons, selectFile);
    if (files.length) {{
      const active = files.find(file => file.path === activeReviewPath) || files[0];
      selectFile(active, buttons.get(active.path));
    }} else {{ reviewDiff.textContent = "変更ファイルはありません"; }}
  }}
  function openReview() {{
    // review=1 で開いた直後は検索用の変数がまだ宣言前（let の TDZ）なので、
    // 検索を開いているときだけ閉じる。ここで例外になると以降の初期化が
    // 止まり、差分の自動読み込みも会話ポーリングも始まらない。
    if (!conversationSearch.hidden) closeConversationSearch();
    document.body.classList.add("review-open");
    document.body.classList.remove("review-closed");
    reviewToggle.querySelector(".label").textContent = "チャット";
    reviewToggle.querySelector(".icon").textContent = "💬";
    reviewToggle.title = "チャットに戻る";
  }}
  async function loadDirectoryDiff(userInitiated = false) {{
    const generation = ++reviewLoadGeneration;
    clearDiffSelection();
    reviewMessage.hidden = false; reviewMessage.textContent = "差分を読み込み中...";
    reviewFiles.hidden = true; reviewDiff.hidden = true;
    reviewTitle.textContent = "変更差分";
    reviewProgress.hidden = true; showViewedMessage("");
    try {{
      // サーバ側のGit呼び出しを超えて待ち続けないよう
      // クライアント側でも打ち切り、↻で再試行できるようにする
      const response = await fetch(
        "/api/sessions/" + encodeURIComponent(session) + "/diff",
        {{signal: AbortSignal.timeout(90000)}});
      const data = await response.json();
      if (generation !== reviewLoadGeneration) return;
      if (!response.ok) throw new Error(data.error || "差分を取得できませんでした");
      renderDirectoryDiff(data);
      seedReviewContext();
      if (userInitiated) openReview();
      else if (reviewOpenMode !== "never") openReview();
    }} catch (error) {{
      if (generation !== reviewLoadGeneration) return;
      reviewMeta.textContent = reviewBaseLabel + "と比較します";
      reviewMessage.textContent = error.name === "TimeoutError"
        ? "差分の取得がタイムアウトしました。↻で再試行してください"
        : error.message;
      if (!userInitiated && !reviewManuallyOpened && reviewOpenMode === "auto") closeReview();
    }}
  }}
  document.getElementById("review-selection-clear").addEventListener("click", clearDiffSelection);
  document.getElementById("review-refresh").addEventListener("click", () => loadDirectoryDiff(true));
  function closeReview() {{
    reviewManuallyOpened = false;
    document.body.classList.remove("review-open");
    document.body.classList.add("review-closed");
    showingHistory = true;
    screen.hidden = true; chat.hidden = false;
    reviewToggle.querySelector(".label").textContent = "差分";
    reviewToggle.querySelector(".icon").textContent = "±";
    reviewToggle.title = reviewDiffLabel;
    const historyButton = document.getElementById("history");
    historyButton.querySelector(".label").textContent = "ターミナル";
    historyButton.querySelector(".icon").textContent = "▤";
    loadChat();
  }}
  document.getElementById("review-close").addEventListener("click", closeReview);
  reviewToggle.addEventListener("click", () => {{
    const opening = !document.body.classList.contains("review-open");
    if (opening) {{
      reviewManuallyOpened = true;
      openReview();
      loadDirectoryDiff(true);
    }} else closeReview();
  }});
  if (document.body.classList.contains("review-open")) openReview();
  if (noteButton) noteButton.addEventListener("click", () => {{
    noteInput.value = sessionNote;
    noteModal.hidden = false;
    noteInput.focus();
  }});
  document.getElementById("note-cancel").addEventListener("click", () => {{ noteModal.hidden = true; }});
  document.getElementById("note-save").addEventListener("click", async () => {{
    const save = document.getElementById("note-save");
    save.disabled = true;
    try {{
      const data = await post("/api/sessions/" + encodeURIComponent(session) + "/note", {{note: noteInput.value}});
      sessionNote = data.note || "";
      noteButton.title = sessionNote || "メモを追加";
      noteModal.hidden = true;
      await refreshSidebar();
    }} catch (error) {{ status.textContent = error.message; }}
    finally {{ save.disabled = false; }}
  }});
  // 下書きはセッション単位で localStorage に保存し、BOOT_ID 食い違いの
  // 自動リロードやブラウザ再読み込みでも入力途中の文面が消えないようにする
  const draftKey = "draft:" + session;
  // PC は入力量に応じて最大5行まで入力欄を自動で伸ばす（超過分は内部スクロール）。
  // タッチ端末はソフトウェアキーボードで画面が狭くなるため固定高のまま
  const autoGrowEnabled = !matchMedia("(pointer: coarse)").matches;
  if (autoGrowEnabled) input.style.resize = "none";
  function autoGrow() {{
    if (!autoGrowEnabled) return;
    const style = getComputedStyle(input);
    const border = parseFloat(style.borderTopWidth) + parseFloat(style.borderBottomWidth);
    const maxHeight = parseFloat(style.lineHeight) * 5
      + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom) + border;
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight + border, maxHeight) + "px";
  }}
  function inputUploadImagePaths() {{
    return input.value.split(/\r?\n/).map(line => {{
      const match = line.match(
        /^\s*添付画像[:：]\s*((?:{upload_prefix_alt})\/uploads\/[^\s]+)\s*$/);
      return match ? match[1] : "";
    }}).filter(Boolean);
  }}
  function uploadedImageSrc(path) {{
    const rel = path.split("/uploads/")[1];
    return "/uploads/" + rel.split("/").map(encodeURIComponent).join("/");
  }}
  function removeInputAttachment(path) {{
    const lines = input.value.replace(/\r\n/g, "\n").split("\n");
    const index = lines.findIndex(line =>
      line.trim() === "添付画像: " + path || line.trim() === "添付画像：" + path);
    if (index < 0) return;
    lines.splice(index, 1);
    input.value = lines.join("\n").replace(/^\n+|\n+$/g, "");
    if (input.value) input.value += "\n";
    syncInput(); input.focus();
  }}
  function renderInputAttachments() {{
    const paths = inputUploadImagePaths();
    attachmentPreview.replaceChildren(...paths.map(path => {{
      const card = document.createElement("figure"); card.className = "input-attachment";
      const img = document.createElement("img"); img.className = "thumb";
      img.src = uploadedImageSrc(path); img.alt = imageName(path); img.loading = "lazy";
      img.dataset.name = imageName(path); img.dataset.path = path;
      img.addEventListener("click", () => showLightbox(img));
      const caption = document.createElement("figcaption");
      caption.textContent = imageName(path); caption.title = imageName(path);
      const remove = document.createElement("button");
      remove.type = "button"; remove.className = "remove-attachment";
      remove.textContent = "×"; remove.title = "添付から外す";
      remove.setAttribute("aria-label", imageName(path) + "を添付から外す");
      remove.addEventListener("click", () => removeInputAttachment(path));
      card.append(img, caption, remove); return card;
    }}));
    attachmentPreview.hidden = paths.length === 0;
  }}
  // input.value を触ったら必ず呼ぶ（下書き保存と高さ調整をまとめて行う）
  function syncInput() {{
    if (input.value) localStorage.setItem(draftKey, input.value);
    else localStorage.removeItem(draftKey);
    autoGrow(); renderInputAttachments();
  }}
  if (!document.body.classList.contains("readonly") && localStorage.getItem(draftKey)) {{
    input.value = localStorage.getItem(draftKey);
    syncInput();
  }}
  input.addEventListener("input", syncInput);
  // loadDirectoryDiff() は開始直後に clearDiffSelection() → syncInput() を呼ぶ。
  // 下書き用の draftKey と syncInput の初期化後に自動読み込みを始める。
  if (reviewOpenMode !== "never") loadDirectoryDiff();
  else reviewMessage.textContent = "差分ボタンから" + reviewDiffLabel + "を読み込めます";
  let lastOutput = "";
  let lastMessages = "";
  let followOutput = true;
  let followChat = true;
  let lastChatScrollTop = chat.scrollTop, lastChatScrollAt = 0;
  let showingHistory = true;
  let statusMessageUntil = 0;
  let serverMessages = [];
  let serverActivity = "";
  let serverQueued = [];
  let serverQuestion = null;
  let serverAuth = "";
  // 送信直後はまだログに書かれていないので、確定するまで自前で吹き出しを出す。
  let pendingMessages = [];
  // 長文をユーザーが展開したら、再描画後も開いたままにするためのキー集合
  const expandedBubbles = new Set();
  let pendingTimer = null;
  let conversationSearchMatches = [];
  let conversationSearchIndex = -1;
  function clearConversationSearchHighlights() {{
    for (const mark of chat.querySelectorAll("mark.search-hit")) {{
      const parent = mark.parentNode;
      mark.replaceWith(document.createTextNode(mark.textContent));
      parent?.normalize();
    }}
    conversationSearchMatches = [];
  }}
  function selectConversationSearchMatch(index, scroll = true) {{
    conversationSearchMatches.forEach(mark => mark.classList.remove("current"));
    if (!conversationSearchMatches.length) {{
      conversationSearchIndex = -1;
      conversationSearchCount.textContent = conversationSearchInput.value ? "0件" : "";
      conversationSearchPrev.disabled = conversationSearchNext.disabled = true;
      return;
    }}
    conversationSearchIndex = (index + conversationSearchMatches.length)
      % conversationSearchMatches.length;
    const mark = conversationSearchMatches[conversationSearchIndex];
    mark.classList.add("current");
    const bubble = mark.closest(".bubble");
    bubble?.classList.remove("collapsed");
    const toggle = mark.closest(".message")?.querySelector(".expand-toggle");
    if (toggle) toggle.textContent = "▴ 折りたたむ";
    conversationSearchCount.textContent = (conversationSearchIndex + 1)
      + " / " + conversationSearchMatches.length;
    conversationSearchPrev.disabled = conversationSearchNext.disabled = false;
    if (scroll) mark.scrollIntoView({{behavior: "smooth", block: "center"}});
  }}
  function updateConversationSearch(reset = true, scroll = true) {{
    const previous = conversationSearchIndex;
    clearConversationSearchHighlights();
    const query = conversationSearchInput.value;
    if (!query) return selectConversationSearchMatch(-1, false);
    const escaped = query.replace(/[.*+?^${{}}()|[\]\\]/g, "\\$&");
    const pattern = new RegExp(escaped, "giu");
    for (const bubble of chat.querySelectorAll(".message .bubble")) {{
      const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      for (const node of nodes) {{
        if (!node.data || node.parentElement?.closest("button")) continue;
        const matches = Array.from(node.data.matchAll(pattern));
        if (!matches.length) continue;
        const fragment = document.createDocumentFragment();
        let cursor = 0;
        for (const match of matches) {{
          fragment.append(document.createTextNode(node.data.slice(cursor, match.index)));
          const mark = document.createElement("mark");
          mark.className = "search-hit"; mark.textContent = match[0]; fragment.append(mark);
          cursor = match.index + match[0].length;
        }}
        fragment.append(document.createTextNode(node.data.slice(cursor)));
        node.replaceWith(fragment);
      }}
    }}
    conversationSearchMatches = Array.from(chat.querySelectorAll("mark.search-hit"));
    selectConversationSearchMatch(reset ? 0 : Math.max(0, previous), scroll);
  }}
  function openConversationSearch(query = "") {{
    if (document.body.classList.contains("review-open")) closeReview();
    showingHistory = true;
    const historyButton = document.getElementById("history");
    historyButton.querySelector(".label").textContent = "ターミナル";
    historyButton.querySelector(".icon").textContent = "▤";
    screen.hidden = true; chat.hidden = false;
    conversationSearch.hidden = false;
    if (query) conversationSearchInput.value = query;
    conversationSearchInput.focus(); conversationSearchInput.select();
  }}
  function closeConversationSearch() {{
    const reloadLatest = globalSearchLanding;
    globalSearchLanding = false;
    conversationSearch.hidden = true;
    conversationSearchInput.value = "";
    clearConversationSearchHighlights();
    conversationSearchCount.textContent = "";
    if (reloadLatest) {{
      // 検索結果の取得が途中なら打ち切り、続けて最新の会話を取りに行く
      lastMessages = ""; chatRequest?.abort(); loadChat();
    }}
  }}
  document.getElementById("search-toggle").addEventListener("click", openConversationSearch);
  document.getElementById("conversation-search-close").addEventListener("click", closeConversationSearch);
  conversationSearchInput.addEventListener("input", () => updateConversationSearch(true));
  conversationSearchInput.addEventListener("keydown", event => {{
    if (event.key === "Enter") {{
      event.preventDefault();
      selectConversationSearchMatch(conversationSearchIndex + (event.shiftKey ? -1 : 1));
    }} else if (event.key === "Escape") {{
      event.preventDefault(); closeConversationSearch();
    }}
  }});
  conversationSearchPrev.addEventListener("click", () =>
    selectConversationSearchMatch(conversationSearchIndex - 1));
  conversationSearchNext.addEventListener("click", () =>
    selectConversationSearchMatch(conversationSearchIndex + 1));
  document.addEventListener("keydown", event => {{
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f") {{
      event.preventDefault(); openConversationSearch();
    }}
  }});
  function scrollToLatest() {{
    requestAnimationFrame(() => requestAnimationFrame(() => {{
      screen.scrollTop = screen.scrollHeight;
      followOutput = true;
    }}));
  }}
  function updateJumpLatest() {{
    const distanceFromBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight;
    jumpLatest.hidden = !globalSearchLanding && distanceFromBottom < 30;
  }}
  jumpLatest.addEventListener("click", () => {{
    followChat = true;
    closeConversationSearch();
    chat.scrollTop = chat.scrollHeight;
    lastChatScrollTop = chat.scrollTop;
    updateJumpLatest();
  }});
  new ResizeObserver(updateJumpLatest).observe(chat);
  chat.addEventListener("load", updateJumpLatest, true);
  chat.addEventListener("click", () => requestAnimationFrame(updateJumpLatest));
  screen.addEventListener("scroll", () => {{
    const distanceFromBottom = screen.scrollHeight - screen.scrollTop - screen.clientHeight;
    followOutput = distanceFromBottom < 80;
  }});
  chat.addEventListener("scroll", () => {{
    lastChatScrollAt = Date.now();
    const current = chat.scrollTop;
    const distanceFromBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight;
    // 少しでも上へ戻ったら即座に新着への追従を止める。最下部へ戻したときだけ再開する。
    if (current < lastChatScrollTop - 2) followChat = false;
    else if (distanceFromBottom < 30) followChat = true;
    lastChatScrollTop = current;
    updateJumpLatest();
  }});
  function appendInlineMarkdown(target, text) {{
    // 素の URL は RFC 3986 の ASCII 文字だけで止める。直後に続く全角の
    // 「」や句読点、地の文をリンクへ巻き込まないため。全角を含む URL は
    // [表示名](URL) 形式なら丸ごとリンクにできる。
    // ``a`b`` のように中にバッククォートを含むコードは、囲みを2つ以上にして書かれる。
    const tokenPattern = /((`{{2,}})(?!`)[^\n]*?[^`\n]\2(?!`)|`[^`\n]+`|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?:\/\/[^)\s]+\)|https?:\/\/[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+)/g;
    let cursor = 0;
    for (const match of text.matchAll(tokenPattern)) {{
      if (match.index > cursor) target.append(document.createTextNode(text.slice(cursor, match.index)));
      const token = match[0];
      if (token.startsWith("`")) {{
        const ticks = token.match(/^`+/)[0].length;
        let value = token.slice(ticks, -ticks);
        if (ticks > 1 && /^ .*\S.* $/.test(value)) value = value.slice(1, -1);
        const code = document.createElement("code"); code.textContent = value;
        makeCodeCopyable(code, value); target.append(code);
      }} else if (token.startsWith("**")) {{
        // 太字の中の URL やインラインコードもリンク化・装飾したいので再帰する
        const strong = document.createElement("strong"); appendInlineMarkdown(strong, token.slice(2, -2)); target.append(strong);
      }} else if (token.startsWith("[")) {{
        const parts = token.match(/^\[([^\]]+)\]\((https?:\/\/[^)]+)\)$/);
        const link = document.createElement("a"); link.href = parts[2]; link.textContent = parts[1];
        link.target = "_blank"; link.rel = "noopener noreferrer"; target.append(link);
      }} else {{
        let url = token, suffix = "";
        while (/[\\),.;:!?、。】）]$/.test(url)) {{ suffix = url.slice(-1) + suffix; url = url.slice(0, -1); }}
        const link = document.createElement("a"); link.href = url; link.textContent = url;
        link.target = "_blank"; link.rel = "noopener noreferrer"; target.append(link);
        if (suffix) target.append(document.createTextNode(suffix));
      }}
      cursor = match.index + token.length;
    }}
    if (cursor < text.length) target.append(document.createTextNode(text.slice(cursor)));
  }}
  function imageName(path) {{
    const name = path.split("/").pop() || path;
    try {{ return decodeURIComponent(name); }} catch (error) {{ return name; }}
  }}
  function imageContext(text) {{
    const normalized = (text || "").replace(/\s+/g, " ").trim();
    return normalized.length > 160 ? normalized.slice(0, 159).trimEnd() + "…" : normalized;
  }}
  function appendImageCard(target, src, path, alt = "", context = "", loading = "lazy") {{
    const card = document.createElement("figure"); card.className = "image-card";
    const img = document.createElement("img");
    img.className = "thumb"; img.alt = alt || imageName(path); img.loading = loading;
    img.src = src; img.dataset.name = imageName(path); img.dataset.path = path;
    img.dataset.description = alt; img.dataset.context = context;
    img.addEventListener("click", event => {{ event.stopPropagation(); showLightbox(img); }});
    const caption = document.createElement("figcaption"); caption.className = "image-caption";
    if (context) {{
      const contextLine = document.createElement("span");
      contextLine.className = "image-context"; contextLine.textContent = "文章: " + context;
      caption.append(contextLine);
    }}
    if (alt) {{
      const description = document.createElement("span");
      description.className = "image-description"; description.textContent = "説明: " + alt;
      caption.append(description);
    }}
    const name = document.createElement("span"); name.className = "image-name";
    name.textContent = imageName(path);
    const fullPath = document.createElement("code"); fullPath.className = "image-path";
    fullPath.textContent = path; makeCodeCopyable(fullPath, path);
    caption.append(name, fullPath); card.append(img, caption); target.append(card);
    return img;
  }}
  function collectImagePaths(text) {{
    // 文中とインラインコードから、画像の絶対パス（~/ 始まりも可）を書かれた順に拾う。
    // Safari の古い版でも動くよう、後読み (?<!) は使わない。
    const found = [];
    if (!/\.(?:png|jpe?g|gif|webp)/i.test(text)) return found;
    const scan = part => {{
      const plain = part.replace(/\]\(https?:\/\/[^)\s]+\)/g, " ")
        // 空白か区切りの記号までは URL の続きとみなし、途中をローカルのパスと取り違えない
        .replace(/(?:file:|:\/\/|(?:^|[\s("'])\/\/)[^\s`<>"'「」『』（）【】、。，→]*/g, " ")
        .replace(/\*\*([^*\n]+)\*\*/g, " $1 ");
      const pattern = /(^|[^A-Za-z0-9_.\/~\-%@#$&=+\\…}}>)\]*])(~?\/(?!\/)[^\s`"'<>|*?:,，、。：；「」『』（）【】→]{{0,1000}}?\.(?:png|jpe?g|gif|webp))(?![A-Za-z0-9_\/\-]|\.[A-Za-z0-9_])/gi;
      for (const match of plain.matchAll(pattern)) found.push(match[2]);
    }};
    const codePattern = /(`+)(?!`)([^\n]*?[^`\n])\1(?!`)/g;
    let cursor = 0;
    for (const match of text.matchAll(codePattern)) {{
      scan(text.slice(cursor, match.index));
      const value = match[2].trim();
      // コード全体が1つのパスなら、空白や全角括弧を含む名前もそのまま扱う
      if (/^~?\/(?!\/).*\.(?:png|jpe?g|gif|webp)$/i.test(value) && !/\s~?\//.test(value)
          && !/\.(?:png|jpe?g|gif|webp)[\s,、:]/i.test(value)) found.push(value);
      else scan(value);
      cursor = match.index + match[0].length;
    }}
    scan(text.slice(cursor));
    return found;
  }}
  // 文中のパスから作ったカードは、会話を描き直しても同じ DOM を使い回す。
  // 画像を読み直さず、高さも変わらないのでスクロール位置がずれない。
  const INLINE_IMAGE_LIMIT = 4, INLINE_IMAGE_RETRY_MS = 30000, INLINE_IMAGE_CHECK_SIZE = 100;
  let inlineImageGroups = new Map(), nextInlineImageGroups = new Map();
  const inlineImageObserver = new IntersectionObserver(entries => {{
    for (const entry of entries) entry.target.inlineImageVisible = entry.isIntersecting;
    for (const group of new Set(entries.filter(entry => entry.isIntersecting)
      .map(entry => entry.target.inlineImageGroup))) checkInlineImages(group);
  }}, {{root: chat, rootMargin: "800px 0px"}});
  let inlineImageChanges = [], inlineImageTimer = null;
  function changeWhenStill(change) {{
    // スクロール中に位置を直すと動きが途中で止まるので、止まってからまとめて反映する。
    inlineImageChanges.push(change);
    if (!inlineImageTimer) inlineImageTimer = setTimeout(applyInlineImageChanges, 30);
  }}
  function applyInlineImageChanges() {{
    if (Date.now() - lastChatScrollAt < 150) {{
      inlineImageTimer = setTimeout(applyInlineImageChanges, 80); return;
    }}
    inlineImageTimer = null;
    const changes = inlineImageChanges; inlineImageChanges = [];
    keepReadingPosition(() => changes.forEach(change => change()));
  }}
  function keepReadingPosition(change) {{
    // 画像が入って伸びた分を、読んでいる行の上で起きたときだけ打ち消す。
    // ブラウザ任せの補正と二重に効かないよう、その間だけ切っておく。
    const top = chat.getBoundingClientRect().top;
    // 項目の中に画像や入れ子があるときは、その手前の本文だけを測る。
    const rectOf = item => {{
      const block = Array.from(item.children).find(
        child => child.matches(".inline-images, ul, ol, p, .code-block"));
      if (!block) return item.getBoundingClientRect();
      const range = document.createRange();
      range.setStart(item, 0); range.setEndBefore(block);
      return range.getBoundingClientRect();
    }};
    const anchor = followChat ? null : Array.from(
      chat.querySelectorAll(".bubble > *, .bubble li, .bubble blockquote > *, .bubble .image-card")
    ).find(item => {{
      if (item.matches("ul, ol, .inline-images")) return false;
      const rect = rectOf(item), folded = item.closest(".bubble.collapsed");
      // 折りたたみで隠れた部分は、読んでいる行ではない
      return rect.bottom > top + 1
        && (!folded || folded.getBoundingClientRect().bottom > Math.max(top + 1, rect.top));
    }});
    const height = chat.scrollHeight, before = anchor ? rectOf(anchor).top : 0;
    chat.style.overflowAnchor = "none";
    change();
    const moved = anchor ? rectOf(anchor).top - before : 0;
    if (followChat && chat.scrollHeight !== height) chat.scrollTop = chat.scrollHeight;
    else if (moved) chat.scrollTop += moved;
    lastChatScrollTop = chat.scrollTop;
    requestAnimationFrame(() => requestAnimationFrame(() => {{ chat.style.overflowAnchor = ""; }}));
  }}
  function showInlineImage(item) {{
    item.state = "loading";
    const holder = document.createElement("div");
    const img = appendImageCard(holder, "/api/local-image?path=" + encodeURIComponent(item.path),
      item.path, "", "", "eager");
    img.dataset.context = item.context;
    // 読み終えて大きさが決まってから入れる。読めない画像は枠ごと出さない。
    img.addEventListener("load", () => {{
      item.state = "shown";
      changeWhenStill(() => {{
        const card = holder.firstChild, later = item.group.items.slice(item.group.items.indexOf(item) + 1)
          .find(other => other.slot === item.slot && other.card);
        item.card = card;
        item.slot.insertBefore(card, later ? later.card : item.slot.querySelector(".inline-images-more"));
      }});
    }}, {{once: true}});
    // 書き込みの途中や通信の乱れかもしれないので、2回までは間を空けて読み直す
    img.addEventListener("error", () => {{
      item.failures = (item.failures || 0) + 1;
      item.state = item.failures < 3 ? "missing" : "broken";
      const next = item.state === "broken"
        && item.group.items.find(other => other.state === "held" && !other.large);
      if (next) {{
        // 出せなかった分の枠は、残りの画像にゆずる
        showInlineImage(next);
        changeWhenStill(() => updateInlineImageButton(next.slot, next.group));
      }}
      scheduleInlineImageCheck(item.group);
    }}, {{once: true}});
  }}
  function updateInlineImageButton(slot, group) {{
    const held = group.items.filter(item => item.slot === slot && item.state === "held");
    const current = slot.querySelector(".inline-images-more");
    if (!held.length) {{ if (current) current.remove(); return; }}
    const button = current || document.createElement("button");
    button.type = "button"; button.className = "inline-images-more";
    button.textContent = "🖼 残りの画像を表示 (" + held.length + ")";
    button.onclick = event => {{
      event.stopPropagation();
      button.remove(); held.forEach(showInlineImage);
    }};
    if (!current) slot.append(button);
  }}
  function scheduleInlineImageCheck(group) {{
    // これから作られる画像もあるので、見えている間は間を空けて確かめ直す
    clearTimeout(group.timer);
    if (group.items.some(item => item.state === "missing")) group.timer = setTimeout(() => {{
      if (group.slots.some(slot => slot.isConnected && slot.inlineImageVisible)) checkInlineImages(group);
    }}, INLINE_IMAGE_RETRY_MS + 100);
  }}
  async function checkInlineImages(group) {{
    const waiting = group.items.filter(item => item.state === "missing");
    if (!waiting.length || group.checking || Date.now() - group.checked < INLINE_IMAGE_RETRY_MS) return;
    group.checking = true; group.checked = Date.now();
    try {{
      const available = new Set(), large = new Set();
      for (let start = 0; start < waiting.length; start += INLINE_IMAGE_CHECK_SIZE) {{
        const part = waiting.slice(start, start + INLINE_IMAGE_CHECK_SIZE);
        const data = await post("/api/local-images", part.map(item => ["path", item.path]));
        data.images.forEach(path => available.add(path));
        data.large.forEach(path => large.add(path));
      }}
      let room = INLINE_IMAGE_LIMIT - group.items.filter(
        item => item.state === "shown" || item.state === "loading").length;
      for (const item of waiting) {{
        item.large = large.has(item.path);
        if (item.large) item.state = "held";
        if (!available.has(item.path)) continue;
        if (room-- > 0) showInlineImage(item); else item.state = "held";
      }}
      changeWhenStill(() => {{
        for (const slot of group.slots) updateInlineImageButton(slot, group);
      }});
    }} catch (error) {{ /* 確かめられないときは文字だけの表示のままにする */ }}
    group.checking = false; scheduleInlineImageCheck(group);
  }}
  function attachInlineImages(text, images) {{
    // 専用行のカードと同じパスや、2回目以降の同じパスは出さない。
    const seen = new Set(images.explicit), places = [];
    for (const place of images.places) {{
      const paths = place.paths.filter(path => !seen.has(path) && seen.add(path));
      if (paths.length) places.push({{...place, paths}});
    }}
    if (!places.length) return;
    let key = text;
    while (nextInlineImageGroups.has(key)) key += "\0";
    let group = inlineImageGroups.get(key);
    if (!group) {{
      group = {{items: [], slots: [], checked: 0, checking: false}};
      for (const place of places) {{
        const slot = document.createElement("div"); slot.className = "inline-images";
        slot.inlineImageGroup = group; group.slots.push(slot);
        const context = imageContext(place.text);
        for (const path of place.paths) group.items.push({{
          path, slot, group, context, state: "missing", card: null
        }});
      }}
    }}
    nextInlineImageGroups.set(key, group);
    places.forEach((place, index) => {{
      place.marker.replaceWith(group.slots[index]);
      // 付け直すと、見えている場所ならもう一度呼ばれる（無かった画像の確かめ直し）
      inlineImageObserver.unobserve(group.slots[index]);
      inlineImageObserver.observe(group.slots[index]);
    }});
  }}
  function finishInlineImages() {{
    // 表示から外れた発言のカードは手放す
    for (const [key, group] of inlineImageGroups) {{
      if (nextInlineImageGroups.get(key) !== group) group.slots.forEach(slot => inlineImageObserver.unobserve(slot));
    }}
    inlineImageGroups = nextInlineImageGroups; nextInlineImageGroups = new Map();
  }}
  async function copyText(text) {{
    // navigator.clipboard は https か localhost でしか使えない。http 配信のときと
    // 拒否されたときは textarea 経由で書く。
    if (navigator.clipboard && window.isSecureContext) {{
      try {{ await navigator.clipboard.writeText(text); return true; }}
      catch (error) {{ /* textarea 経由へ */ }}
    }}
    const focused = document.activeElement;
    const scratch = document.createElement("textarea");
    // readonly は iPhone でキーボードを開かせないため、16px は画面を拡大させないため。
    scratch.value = text; scratch.readOnly = true;
    scratch.style.cssText = "position:fixed;top:0;left:0;opacity:0;font-size:16px";
    document.body.append(scratch);
    scratch.focus({{preventScroll: true}}); scratch.setSelectionRange(0, text.length);
    let copied = false;
    try {{ copied = document.execCommand("copy"); }} catch (error) {{ copied = false; }}
    scratch.remove();
    if (focused && focused !== document.body) focused.focus({{preventScroll: true}});
    return copied;
  }}
  const copyToast = document.getElementById("copy-toast");
  let copyToastTimer = null;
  function showCopyResult(copied, text) {{
    // 新着で会話を描き直しても消えないよう、結果は会話の外にも出す。
    const preview = text.trim().split("\n")[0];
    copyToast.textContent = copied
      ? "✓ コピーしました: " + (preview.length > 60 ? preview.slice(0, 59) + "…" : preview)
      : "コピーできませんでした。長押しで選択してコピーしてください";
    copyToast.classList.toggle("failed", !copied);
    copyToast.hidden = false;
    clearTimeout(copyToastTimer);
    copyToastTimer = setTimeout(() => {{ copyToast.hidden = true; }}, copied ? 1600 : 4000);
  }}
  function makeCodeCopyable(code, text) {{
    // 文中のコードはボタンを増やさず、コードそのもののタップでコピーする。
    code.classList.add("copyable"); code.title = "タップでコピー";
    code.addEventListener("click", async () => {{
      // ドラッグで一部を選んだときは、選択のほうを優先する。
      const selection = window.getSelection();
      if (selection && !selection.isCollapsed) return;
      showCopyResult(await copyText(text), text);
    }});
  }}
  function decorateCode(pre, lines) {{
    const wrap = document.createElement("div"); wrap.className = "code-block";
    const text = lines.join("\n");
    if (text.trim()) {{
      const actions = document.createElement("div"); actions.className = "code-actions";
      const copy = document.createElement("button");
      copy.type = "button"; copy.className = "code-copy"; copy.textContent = "コピー";
      let resetTimer = null;
      copy.addEventListener("click", async () => {{
        const copied = await copyText(text);
        copy.textContent = copied ? "✓ コピー済" : "コピー失敗";
        showCopyResult(copied, text);
        clearTimeout(resetTimer);
        resetTimer = setTimeout(() => {{ copy.textContent = "コピー"; }}, 1600);
      }});
      actions.append(copy); wrap.append(actions);
    }}
    wrap.append(pre); return wrap;
  }}
  function renderMarkdown(target, text, images = null) {{
    // images を渡すと、文中に書かれた画像パスの位置を記録する。
    const noteImages = (parent, content) => {{
      const paths = images ? collectImagePaths(content) : [];
      if (!paths.length) return;
      const marker = document.createElement("span"); parent.append(marker);
      images.places.push({{marker, paths, text: content}});
    }};
    const lines = text.replace(/\r\n/g, "\n").split("\n");
    let paragraph = [], listStack = [], codeLines = [], inCode = false, codeLanguage = "", codeIndent = 0, codeFence = "```",
      codeTarget = target, lastProse = "";
    const flushParagraph = () => {{
      if (!paragraph.length) return;
      const content = paragraph.join("\n"); lastProse = content;
      const p = document.createElement("p"); appendInlineMarkdown(p, content);
      target.append(p); noteImages(target, content); paragraph = [];
    }};
    const currentImageContext = () => imageContext(
      paragraph.length ? paragraph.join("\n") : lastProse
    );
    // リストは作成時にDOMへ追加する。空行や別ブロックではスタックだけを閉じる。
    const flushList = () => {{ listStack = []; }};
    const appendListItem = (indent, tag, content, start = 1) => {{
      while (listStack.length && indent < listStack[listStack.length - 1].indent) listStack.pop();
      if (listStack.length && indent === listStack[listStack.length - 1].indent
          && tag !== listStack[listStack.length - 1].tag) listStack.pop();

      let level = listStack[listStack.length - 1];
      if (!level || indent > level.indent || tag !== level.tag) {{
        const list = document.createElement(tag.toLowerCase());
        // コードブロックや補足段落を挟んで ol が分割されても、Markdown に
        // 明記された `2.` などの番号を維持する。
        if (tag === "OL" && start !== 1) list.start = start;
        if (level && indent > level.indent && level.lastItem) level.lastItem.append(list);
        else target.append(list);
        level = {{indent, tag, list, lastItem: null}};
        listStack.push(level);
      }}
      const li = document.createElement("li");
      appendInlineMarkdown(li, content); level.list.append(li); level.lastItem = li;
      noteImages(li, content);
      return li;
    }};
    const appendCodeBlock = () => {{
      const pre = document.createElement("pre"), code = document.createElement("code");
      if (codeLanguage) code.dataset.language = codeLanguage;
      code.textContent = codeLines.join("\n"); pre.append(code);
      codeTarget.append(decorateCode(pre, codeLines));
      inCode = false; codeTarget = target;
    }};
    const tableCells = line => line.trim().replace(/^\|/, "").replace(/\|$/, "")
      .split("|").map(cell => cell.trim());
    for (let lineIndex = 0; lineIndex < lines.length; lineIndex++) {{
      const line = lines[lineIndex];
      // `2. ```sh` のように、リスト項目そのものから始まるコードフェンス。
      // 通常の numbered item として処理すると ``` が文字で表示され、閉じフェンスから
      // 後続の文章すべてがコードブロックになるため、code block を li の子にする。
      const listFence = !inCode && line.match(
        /^(\s*)(?:([-*])|(\d+)\.)\s+(`{{3,}}(?=[^`]*$)|~{{3,}})(.*)$/);
      if (listFence) {{
        flushParagraph();
        const indent = listFence[1].replace(/\t/g, "    ").length;
        const li = appendListItem(
          indent, listFence[2] ? "UL" : "OL", "", listFence[3] ? Number(listFence[3]) : 1
        );
        inCode = true; codeFence = listFence[4]; codeLanguage = listFence[5].trim();
        codeIndent = indent + (listFence[2] ? 2 : listFence[3].length + 2);
        codeLines = []; codeTarget = li;
        continue;
      }}
      // リスト内などでインデントされたフェンスもコードブロックとして扱う。
      // 閉じるのは同じ記号で同じ長さ以上の行だけ。````md の中の ``` は中身として残す。
      const fence = line.match(/^(\s*)(`{{3,}}(?=[^`]*$)|~{{3,}})(.*)$/);
      if (fence && !inCode) {{
        flushParagraph(); flushList(); inCode = true;
        codeFence = fence[2]; codeLanguage = fence[3].trim();
        codeIndent = fence[1].length; codeLines = []; codeTarget = target;
        continue;
      }}
      if (fence && fence[2].startsWith(codeFence) && !fence[3].trim()
          && fence[1].length <= codeIndent + 3) {{
        appendCodeBlock(); continue;
      }}
      if (inCode) {{
        codeLines.push(codeIndent ? line.replace(new RegExp("^\\s{{0," + codeIndent + "}}"), "") : line);
        continue;
      }}
      // 引用の中のコードブロックは、続く引用行をまとめて描画する。
      if (/^\s*>\s*(?:`{{3,}}[^`]*|~{{3,}}.*)$/.test(line)) {{
        flushParagraph(); flushList();
        const quoted = [];
        while (lineIndex < lines.length && /^\s*>/.test(lines[lineIndex])) {{
          quoted.push(lines[lineIndex].replace(/^\s*> ?/, "")); lineIndex++;
        }}
        lineIndex--;
        const quote = document.createElement("blockquote");
        renderMarkdown(quote, quoted.join("\n"), images); target.append(quote); continue;
      }}
      // Markdown のローカル画像参照を Agent Deck が直接配信して表示する。
      // パスに空白や括弧がある場合の `![説明](</path/to/image.png>)` にも対応。
      const markdownImage = line.match(
        /^!\[([^\]\n]*)\]\(\s*(?:<([^>\n]+)>|([^)\s]+))\s*\)$/);
      const markdownImagePath = markdownImage && (markdownImage[2] || markdownImage[3]);
      if (markdownImagePath && markdownImagePath.startsWith("/")) {{
        const context = currentImageContext();
        flushParagraph(); flushList();
        if (images) images.explicit.add(markdownImagePath);
        appendImageCard(
          target,
          "/api/local-image?path=" + encodeURIComponent(markdownImagePath),
          markdownImagePath,
          markdownImage[1],
          context
        );
        continue;
      }}
      // アップロード画像への言及行はサムネイル表示にする（クリックで拡大）。
      // 送信時は「添付画像: <パス>」、TUI が読み込んだ後のログでは
      // 「[Image: source: <パス>]」の形になる。保存先の新旧パス両方を拾う。
      const imageLine = line.match(
        /^(?:添付画像[:：]|\[Image:(?:\s*source:)?)\s*((?:{upload_prefix_alt})\/uploads\/[^\s\]]+?)\]?$/);
      if (imageLine) {{
        const context = currentImageContext();
        flushParagraph(); flushList();
        const imagePath = imageLine[1];
        if (images) images.explicit.add(imagePath);
        const rel = imagePath.split("/uploads/")[1];
        appendImageCard(
          target,
          "/uploads/" + rel.split("/").map(encodeURIComponent).join("/"),
          imagePath,
          "",
          context
        );
        continue;
      }}
      // アップロードファイルへの言及行はチップ表示にする（タップで内容表示/ダウンロード）
      const fileLine = line.match(
        /^添付ファイル[:：]\s*((?:{upload_prefix_alt})\/uploads\/[^\s\]]+)$/);
      if (fileLine) {{
        flushParagraph(); flushList();
        const rel = fileLine[1].split("/uploads/")[1];
        const chip = document.createElement("a");
        chip.className = "file-chip";
        chip.href = "/uploads/" + rel.split("/").map(encodeURIComponent).join("/");
        chip.target = "_blank"; chip.rel = "noopener";
        // 保存名の「日時-乱数-」プレフィックスを外して元のファイル名を出す
        chip.textContent = "📄 " + rel.split("/").pop().replace(/^(?:\d{{8}}-\d{{6}}-[0-9a-f]{{8}}|sent-[0-9a-f]{{8}})-/, "");
        chip.addEventListener("click", event => event.stopPropagation());
        if (/\.(?:mp4|m4v|mov|webm)$/i.test(rel)) {{
          const card = document.createElement("div"); card.className = "video-card";
          const video = document.createElement("video");
          video.className = "video-preview"; video.controls = true;
          video.preload = "metadata"; video.playsInline = true;
          chip.textContent = chip.textContent.replace(/^📄/, "🎬");
          video.src = chip.href; video.title = chip.textContent;
          video.addEventListener("click", event => event.stopPropagation());
          card.append(chip, video); target.append(card);
        }} else if (rel.toLowerCase().endsWith(".pdf")) {{
          const card = document.createElement("div"); card.className = "pdf-card";
          const preview = document.createElement("iframe");
          preview.className = "pdf-preview"; preview.title = chip.textContent;
          preview.src = chip.href; preview.loading = "lazy";
          card.append(chip, preview); target.append(card);
        }} else {{
          target.append(chip);
        }}
        continue;
      }}
      const nextLine = lines[lineIndex + 1] || "";
      if (line.includes("|") && /^\s*\|?\s*:?-{{3,}}/.test(nextLine)
          && nextLine.includes("|")) {{
        flushParagraph(); flushList();
        const tableWrap = document.createElement("div"); tableWrap.className = "table-wrap";
        const table = document.createElement("table"), thead = document.createElement("thead");
        const headerRow = document.createElement("tr");
        for (const cell of tableCells(line)) {{
          const th = document.createElement("th"); appendInlineMarkdown(th, cell); headerRow.append(th);
        }}
        thead.append(headerRow); table.append(thead);
        const tbody = document.createElement("tbody"), tableStart = lineIndex; lineIndex += 2;
        while (lineIndex < lines.length && lines[lineIndex].includes("|") && lines[lineIndex].trim()) {{
          const row = document.createElement("tr");
          for (const cell of tableCells(lines[lineIndex])) {{
            const td = document.createElement("td"); appendInlineMarkdown(td, cell); row.append(td);
          }}
          tbody.append(row); lineIndex++;
        }}
        lineIndex--; table.append(tbody); tableWrap.append(table); target.append(tableWrap);
        noteImages(target, lines.slice(tableStart, lineIndex + 1).map(
          row => tableCells(row).join(" ")).join("\n"));
        continue;
      }}
      const heading = line.match(/^(#{{1,3}})\s+(.+)$/);
      const bullet = line.match(/^(\s*)[-*]\s+(.+)$/);
      const numbered = line.match(/^(\s*)\d+\.\s+(.+)$/);
      if (heading) {{
        flushParagraph(); flushList(); const h = document.createElement("h" + heading[1].length);
        appendInlineMarkdown(h, heading[2]); target.append(h); noteImages(target, heading[2]);
      }} else if (bullet || numbered) {{
        flushParagraph(); const match = bullet || numbered;
        const indent = match[1].replace(/\t/g, "    ").length;
        appendListItem(indent, bullet ? "UL" : "OL", match[2], numbered ? Number(line.match(/^\s*(\d+)\./)[1]) : 1);
      }} else if (/^\s*>\s?/.test(line)) {{
        flushParagraph(); flushList(); const quote = document.createElement("blockquote");
        const quoted = line.replace(/^\s*>\s?/, "");
        appendInlineMarkdown(quote, quoted); noteImages(quote, quoted); target.append(quote);
      }} else if (/^\s*(---+|\*\*\*+)\s*$/.test(line)) {{
        flushParagraph(); flushList(); target.append(document.createElement("hr"));
      }} else if (!line.trim()) {{
        flushParagraph(); flushList();
      }} else {{
        flushList(); paragraph.push(line);
      }}
    }}
    if (inCode) appendCodeBlock();
    flushParagraph(); flushList();
  }}
  function renderMessageBody(target, text) {{
    const images = {{places: [], explicit: new Set()}};
    renderMarkdown(target, text, images); attachInlineImages(text, images);
  }}
  function userCount(messages) {{ return messages.filter(item => item.role === "user").length; }}
  function pendingText(text) {{
    // ! 実行はログに残る形（$ コマンド）へ寄せ、確定時に見た目が変わらないようにする。
    return text.startsWith("!") ? "```sh\n$ " + text.slice(1).trim() + "\n```" : text;
  }}
  function messageMatchesPending(entry, pending) {{
    if (entry.role !== "user") return false;
    if (entry.text === pending) return true;
    // user_shell_command は完了後に結果ブロックが加わるため、送信時の !command と
    // 完全一致しない。先頭のコマンドブロックが一致すれば確定済みとして扱う。
    return pending.startsWith("!") && entry.text.startsWith(pendingText(pending) + "\n");
  }}
  function withPending(messages, queued) {{
    // 送信してからログに載るまでの数百ミリ秒だけ、こちらで吹き出しを出す。
    // 待ち行列に入ったか会話に現れたら、以降はログ側の情報に任せる。
    // スラッシュコマンドは展開されて文面が変わるので、発言数でも打ち切る。
    const count = userCount(messages), now = Date.now();
    pendingMessages = pendingMessages.filter(item =>
      !queued.includes(item.text)
      && !messages.some(entry => messageMatchesPending(entry, item.text))
      && count < item.threshold && now - item.since <= 60000
    );
    if (!pendingMessages.length) stopPendingTimer();
    const waiting = queued.concat(pendingMessages.map(item => item.text));
    if (!waiting.length) return messages;
    return messages.concat(waiting.map(
      text => ({{role: "user", text: pendingText(text), pending: true}})
    ));
  }}
  function stopPendingTimer() {{
    if (pendingTimer) {{ clearInterval(pendingTimer); pendingTimer = null; }}
  }}
  function selectedTextWithin(element) {{
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !selection.anchorNode || !selection.focusNode) return "";
    if (!element.contains(selection.anchorNode) || !element.contains(selection.focusNode)) return "";
    return selection.toString().trim();
  }}
  function appendQuoteToInput(text) {{
    const source = text.replace(/\r\n/g, "\n").trim();
    if (!source) return;
    const quoted = source.split("\n").map(line => line ? "> " + line : ">").join("\n");
    let separator = "";
    if (input.value) separator = input.value.endsWith("\n\n") ? "" : (input.value.endsWith("\n") ? "\n" : "\n\n");
    input.value += separator + quoted + "\n\n";
    syncInput(); input.focus();
    // カーソルを引用の直下に置き、引用が入力欄より長くても見える位置まで送る
    input.setSelectionRange(input.value.length, input.value.length);
    input.scrollTop = input.scrollHeight;
    status.textContent = "選択部分を入力欄に引用しました";
    statusMessageUntil = Date.now() + 5000;
  }}
  const selectionQuote = document.getElementById("selection-quote");
  let selectionQuoteText = "";
  let selectionQuoteTimer = null;
  let selectionPointerDown = false;
  function hideSelectionQuote() {{
    selectionQuote.hidden = true;
    selectionQuoteText = "";
  }}
  function updateSelectionQuote() {{
    if (document.body.classList.contains("readonly")) return hideSelectionQuote();
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !selection.rangeCount) return hideSelectionQuote();
    const bubble = Array.from(chat.querySelectorAll(".message.assistant .bubble")).find(
      item => item.contains(selection.anchorNode) && item.contains(selection.focusNode)
    );
    if (!bubble) return hideSelectionQuote();
    const text = selectedTextWithin(bubble);
    const range = selection.getRangeAt(0);
    const rects = range.getClientRects();
    const rect = rects.length ? rects[rects.length - 1] : range.getBoundingClientRect();
    if (!text || (!rect.width && !rect.height)) return hideSelectionQuote();
    selectionQuoteText = text;
    selectionQuote.hidden = false;
    const gap = 8;
    const width = selectionQuote.offsetWidth;
    const height = selectionQuote.offsetHeight;
    const center = rect.left + rect.width / 2;
    selectionQuote.style.left = Math.max(gap, Math.min(center - width / 2, innerWidth - width - gap)) + "px";
    let top = rect.top - height - gap;
    if (top < gap) top = Math.min(rect.bottom + gap, innerHeight - height - gap);
    selectionQuote.style.top = top + "px";
  }}
  function scheduleSelectionQuote() {{
    clearTimeout(selectionQuoteTimer);
    selectionQuoteTimer = setTimeout(updateSelectionQuote, 80);
  }}
  document.addEventListener("selectionchange", () => {{
    if (!selectionPointerDown) scheduleSelectionQuote();
  }});
  document.addEventListener("pointerup", event => {{
    selectionPointerDown = false;
    if (!selectionQuote.contains(event.target)) scheduleSelectionQuote();
  }});
  document.addEventListener("pointerdown", event => {{
    if (!selectionQuote.contains(event.target)) {{
      selectionPointerDown = true;
      hideSelectionQuote();
    }}
  }});
  document.addEventListener("pointercancel", () => {{ selectionPointerDown = false; }});
  selectionQuote.addEventListener("pointerdown", event => event.preventDefault());
  selectionQuote.addEventListener("click", () => {{
    if (!selectionQuoteText) return;
    const text = selectionQuoteText;
    // 選択解除は引用より先に行う。あとから removeAllRanges を呼ぶと
    // 入力欄のカーソルが先頭へ戻ってしまう（Chrome）
    window.getSelection()?.removeAllRanges();
    hideSelectionQuote();
    appendQuoteToInput(text);
  }});
  chat.addEventListener("scroll", hideSelectionQuote);
  window.addEventListener("resize", hideSelectionQuote);
  function renderMessages(messages, activity, question, auth) {{
    activity = activity || ""; question = question || null; auth = auth || "";
    generationStatus.hidden = !activity || !!question || !!auth;
    if (generationDetail.textContent !== activity) {{
      generationDetail.textContent = activity;
      generationDetail.title = activity;
    }}
    // 作業ラベルだけの更新では会話を再描画せず、選択中の文章やスクロールを保つ。
    const serialized = JSON.stringify([messages, !!activity, question, auth]);
    if (serialized === lastMessages) return;
    const firstLoad = !lastMessages;
    // 新着で全メッセージを再描画しても、上を読んでいる間は現在位置を維持する。
    const shouldFollow = firstLoad || followChat;
    const savedScrollTop = chat.scrollTop;
    followChat = shouldFollow;
    lastMessages = serialized; hideSelectionQuote(); chat.replaceChildren();
    conversationSearchMatches = [];
    if (!messages.length && !activity && !question && !auth) {{
      const empty = document.createElement("div"); empty.className = "chat-empty";
      empty.textContent = "まだ会話はありません"; chat.append(empty);
      if (conversationSearchInput.value) selectConversationSearchMatch(-1, false);
      updateJumpLatest();
      return;
    }}
    const lastItem = messages[messages.length - 1];
    const collapsible = [];
    for (const item of messages) {{
      const row = document.createElement("div");
      row.className = "message " + item.role + (item.pending ? " pending" : "");
      if (item.origin) {{
        // 予約実行や他セッションからの中継はあなたの発言ではないので、吹き出しにせず
        // 出どころの見出しと1行目だけを出し、タップで全文を開く。
        row.className = "message auto";
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        const label = document.createElement("span"); label.className = "auto-label";
        label.textContent = item.origin;
        const first = document.createElement("span"); first.className = "auto-first";
        first.textContent = item.text.split("\n").find(line => line.trim()) || "";
        summary.append(label, first);
        const body = document.createElement("div"); body.className = "bubble";
        renderMessageBody(body, item.text);
        // 新着で再描画しても、開いたものは開いたままにする（長文の展開と同じ扱い）
        const openKey = "auto|" + item.text.length + "|" + item.text.slice(0, 80);
        details.open = expandedBubbles.has(openKey);
        details.addEventListener("toggle", () => {{
          if (details.open) expandedBubbles.add(openKey); else expandedBubbles.delete(openKey);
        }});
        details.append(summary, body); row.append(details); chat.append(row);
        continue;
      }}
      const bubble = document.createElement("div"); bubble.className = "bubble";
      renderMessageBody(bubble, item.text);
      if (item.role === "user" && !document.body.classList.contains("readonly")) {{
        // Esc で止めたあとの編集用に、タップで文面を入力欄へ戻せるようにする
        bubble.title = "タップで入力欄にコピーして編集";
        bubble.addEventListener("click", event => {{
          if (event.target.closest("a, button, img, code.copyable")) return;
          input.value = item.text; syncInput(); input.focus();
          status.textContent = "前のメッセージを入力欄に入れました。編集して送信できます";
          statusMessageUntil = Date.now() + 5000;
        }});
      }}
      row.append(bubble); chat.append(row);
      // 最新の回答は読みに来た本文なので畳まない。それ以外の長文は折りたたみ候補。
      // キーは内容ベースにする。履歴APIは末尾300件だけ返すため、位置（index）を
      // 使うと新着のたびにずれて、展開した吹き出しが畳み直されてしまう
      const key = item.role + "|" + item.text.length + "|"
        + item.text.slice(0, 80) + item.text.slice(-80);
      if (item === lastItem && item.role === "assistant") {{
        // 全文で見せた回答は、新着で「最新」でなくなっても畳み直さない。
        // Set はページを開き直すと空になるので、再訪時は畳まれた状態に戻る
        expandedBubbles.add(key);
      }} else if (!bubble.querySelector(".pdf-card, .video-card")) {{
        collapsible.push({{row, bubble, key}});
      }}
    }}
    finishInlineImages();
    // スキル展開や長い貼り付けで縦に伸びすぎないよう、高さ超過分だけ畳む
    //（先に全件測ってから畳み、reflow が往復しないようにする）
    const heights = collapsible.map(entry => {{
      // あとから入る文中の画像は数えない。画像が出た発言が次の新着で急に畳まれるため。
      let height = entry.bubble.scrollHeight;
      for (const slot of entry.bubble.querySelectorAll(".inline-images")) height -= slot.offsetHeight;
      return height;
    }});
    collapsible.forEach((entry, i) => {{
      if (heights[i] <= 520) return;
      const toggle = document.createElement("button");
      toggle.type = "button"; toggle.className = "expand-toggle";
      const setLabel = collapsed => {{
        toggle.textContent = collapsed ? "▾ 全文を表示" : "▴ 折りたたむ";
      }};
      const collapsed = !expandedBubbles.has(entry.key);
      if (collapsed) entry.bubble.classList.add("collapsed");
      setLabel(collapsed);
      toggle.addEventListener("click", () => {{
        const nowCollapsed = entry.bubble.classList.toggle("collapsed");
        setLabel(nowCollapsed);
        if (nowCollapsed) {{
          expandedBubbles.delete(entry.key);
          entry.row.scrollIntoView({{block: "nearest"}});
        }} else {{
          expandedBubbles.add(entry.key);
        }}
      }});
      entry.row.append(toggle);
    }});
    if (auth) {{
      const row = document.createElement("div"); row.className = "message assistant auth";
      const bubble = document.createElement("div"); bubble.className = "bubble";
      renderMarkdown(bubble, auth); row.append(bubble); chat.append(row);
    }}
    if (question) {{
      const panel = document.createElement("div"); panel.className = "message question";
      const title = document.createElement("p"); title.className = "question-title";
      title.textContent = question.question; panel.append(title);
      if (question.custom) {{
        if (question.custom_prompt && question.custom_prompt !== question.question) {{
          const guide = document.createElement("p");
          guide.className = "question-custom-guide";
          guide.textContent = question.custom_prompt; panel.append(guide);
        }}
        const custom = document.createElement("textarea");
        custom.className = "question-custom"; custom.placeholder = "自由入力";
        const submit = document.createElement("button");
        submit.type = "button"; submit.className = "question-submit";
        submit.textContent = "入力して送信"; submit.disabled = true;
        custom.addEventListener("input", () => {{
          submit.disabled = !custom.value.trim();
        }});
        submit.addEventListener("click", async () => {{
          const text = custom.value.trim();
          if (!text) return;
          submit.disabled = true;
          try {{
            await post("/api/sessions/" + encodeURIComponent(session) + "/answer", {{text}});
            loadChat();
          }} catch (error) {{
            submit.disabled = false; status.textContent = error.message;
          }}
        }});
        panel.append(custom, submit);
        requestAnimationFrame(() => custom.focus());
      }} else {{
        // 複数選択の質問はタップで選び、まとめて送信する
        const picked = new Set();
        const submit = document.createElement("button");
        for (const choice of question.choices) {{
          const button = document.createElement("button"); button.type = "button";
          button.className = "choice";
          const label = document.createElement("strong");
          label.textContent = choice.number + ". " + choice.label; button.append(label);
          if (choice.description) {{
            const detail = document.createElement("small");
            detail.textContent = choice.description; button.append(detail);
          }}
          if (question.multi) {{
            button.setAttribute("aria-pressed", "false");
            button.addEventListener("click", () => {{
              const on = !picked.has(choice);
              if (on) picked.add(choice); else picked.delete(choice);
              button.setAttribute("aria-pressed", on ? "true" : "false");
              submit.disabled = picked.size === 0;
            }});
          }} else {{
            button.addEventListener("click", () => answerQuestion([choice]));
          }}
          panel.append(button);
        }}
        if (question.multi) {{
          submit.type = "button"; submit.className = "question-submit";
          submit.textContent = "選択して送信"; submit.disabled = true;
          submit.addEventListener("click", () => answerQuestion(
            question.choices.filter(choice => picked.has(choice))));
          panel.append(submit);
        }}
      }}
      chat.append(panel);
    }}
    requestAnimationFrame(() => {{
      chat.scrollTop = shouldFollow ? chat.scrollHeight : savedScrollTop;
      lastChatScrollTop = chat.scrollTop;
      updateJumpLatest();
      if (!conversationSearch.hidden && conversationSearchInput.value) {{
        updateConversationSearch(false);
      }}
    }});
  }}
  async function answerQuestion(choices) {{
    if (!choices.length) return;
    const labels = choices.map(choice => choice.label).join("」「");
    if (!await askConfirm("「" + labels + "」を選択しますか？")) return;
    try {{
      await post("/api/sessions/" + encodeURIComponent(session) + "/answer",
                 {{number: choices.map(choice => choice.number).join(",")}});
      loadChat();
    }} catch (error) {{ status.textContent = error.message; }}
  }}
  let chatRequest = null;
  const loadChat = singleFlight(async () => {{
    if (globalSearchLanding && lastMessages) return;
    const searching = globalSearchLanding;
    chatRequest = new AbortController();
    try {{
      const transcriptUrl = "/api/sessions/" + encodeURIComponent(session) + "/transcript"
        + (globalSearchLanding
          ? "?search=" + encodeURIComponent(initialConversationSearch) : "");
      const {{response, data}} = await pollJson(transcriptUrl, chatRequest);
      if (searching !== globalSearchLanding) return;
      if (!response.ok) throw new Error(data.error || "会話履歴を取得できませんでした");
      serverMessages = data.messages || [];
      if (data.boot && data.boot !== bootId) {{ location.reload(); return; }}
      serverActivity = data.activity || "";
      serverQueued = data.queued || [];
      serverQuestion = data.question || null;
      serverAuth = data.auth || "";
      const update = data.cli_update;
      cliUpdate.hidden = !update;
      cliUpdateLabel.textContent = update?.label || "";
      cliUpdateMessage.textContent = update?.message || "";
      cliUpdateDetail.textContent = update?.detail || "";
      cliUpdateRestart.hidden = update?.state !== "restart"
        || !document.querySelector('#header-actions [data-restart="keep"]');
      if (modelBadge && data.model && data.model !== modelBadge.textContent) {{
        modelBadge.textContent = data.model;
      }}
      if (ctxBadge) {{
        if (data.context === null || data.context === undefined) {{
          ctxBadge.hidden = true;
        }} else {{
          ctxBadge.hidden = false;
          ctxBadge.textContent = data.context + "%";
          ctxBadge.classList.toggle("ctx-warn", data.context >= 70 && data.context < 90);
          ctxBadge.classList.toggle("ctx-high", data.context >= 90);
        }}
      }}
      refreshHeaderLinks(data.artifacts || []);
      renderMessages(withPending(serverMessages, serverQueued), serverActivity, serverQuestion, serverAuth);
      if (update) generationStatus.hidden = true;
      if (Date.now() >= statusMessageUntil) status.textContent = "接続中";
    }} catch (error) {{
      if (searching !== globalSearchLanding) return;
      generationStatus.hidden = true;
      status.textContent = error.message;
      if (!lastMessages) {{
        // 一度も描画できていないと「会話を読み込み中...」が残り続けるので、
        // エラー本文に置き換える。復旧すれば次のポーリングで通常描画に戻る。
        const failed = document.createElement("div");
        failed.className = "chat-empty";
        failed.textContent = error.message;
        chat.replaceChildren(failed);
      }}
    }}
  }});
  // セッション中に作成したPR・issueのリンクバー（ヘッダー直下）
  const artifactsBar = document.getElementById("artifacts");
  function renderArtifacts(items) {{
    if (!artifactsBar) return;
    const key = JSON.stringify(items);
    if (key === artifactsBar.dataset.key) return;
    artifactsBar.dataset.key = key;
    artifactsBar.replaceChildren(...items.map(item => {{
      const link = document.createElement("a");
      link.href = item.url;
      link.target = "_blank";
      link.rel = "noopener";
      link.className = "art art-" + item.kind + (item.state ? " art-" + item.state : "");
      link.textContent = (item.kind === "pr" ? "PR " : "Issue ") + item.repo + "#" + item.number;
      link.title = item.title || "";
      return link;
    }}));
  }}
  let headerLinksKey = "";
  let headerLinksChecked = 0;
  let headerLinksLoading = false;
  async function refreshHeaderLinks(artifacts = []) {{
    const key = JSON.stringify(artifacts.filter(item => item.kind === "pr"));
    if (headerLinksLoading || (key === headerLinksKey && Date.now() - headerLinksChecked < 60000)) return;
    headerLinksLoading = true;
    try {{
      const response = await fetch("/api/sessions/" + encodeURIComponent(session) + "/links",
        {{signal: AbortSignal.timeout(55000)}});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      renderArtifacts(data.items || []);
      headerLinksKey = key;
      headerLinksChecked = Date.now();
    }} catch {{ /* 接続失敗時も表示済みリンクを残す */ }}
    finally {{ headerLinksLoading = false; }}
  }}
  refreshHeaderLinks();
  setInterval(() => refreshHeaderLinks(), 60000);
  const modelBadge = document.querySelector("header .model");
  const ctxBadge = document.getElementById("ctx");
  const modelModal = document.getElementById("model-modal");
  const modelButton = document.getElementById("model");
  if (modelButton) {{
    const closeModels = () => {{ modelModal.hidden = true; }};
    modelButton.addEventListener("click", () => {{ modelModal.hidden = false; }});
    document.getElementById("model-cancel").addEventListener("click", closeModels);
    modelModal.addEventListener("click", event => {{ if (event.target === modelModal) closeModels(); }});
    document.querySelectorAll(".model-choice").forEach(choice =>
      choice.addEventListener("click", async () => {{
        closeModels();
        if (!await askConfirm("実行中の処理を終了し、モデルを " + choice.dataset.model +
                              " に変えて同じ会話をresumeしますか？")) return;
        status.textContent = "モデルを変更して再起動中...";
        statusMessageUntil = Date.now() + 5000;
        showNavLoading("モデルを変更して再起動中...");
        try {{
          const data = await post("/api/sessions/" + encodeURIComponent(session) + "/model",
                                  {{model: choice.dataset.model}});
          navigateTo("/terminal?session=" + encodeURIComponent(data.session),
                     "セッションを読み込み中...");
        }} catch (error) {{
          hideNavLoading();
          status.textContent = error.message;
          statusMessageUntil = Date.now() + 5000;
        }}
      }})
    );
  }}
  function askConfirm(message) {{
    return new Promise(resolve => {{
      const modal = document.getElementById("confirm-modal"); modal.hidden = false;
      document.getElementById("confirm-message").textContent = message;
      const finish = value => {{ modal.hidden = true; resolve(value); }};
      document.getElementById("confirm-ok").onclick = () => finish(true);
      document.getElementById("confirm-cancel").onclick = () => finish(false);
    }});
  }}
  async function post(path, params) {{
    const response = await fetch(path, {{method: "POST", headers: {{"Content-Type": "application/x-www-form-urlencoded"}}, body: new URLSearchParams(params)}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "操作に失敗しました");
    return data;
  }}
  async function uploadImage(file) {{
    if (file.size > 15 * 1024 * 1024) throw new Error("画像は15MBまでです");
    status.textContent = "画像をアップロード中...";
    const name = file.name || "";
    const imageType = file.type || (
      /\.jpe?g$/i.test(name) ? "image/jpeg"
      : /\.png$/i.test(name) ? "image/png"
      : /\.gif$/i.test(name) ? "image/gif"
      : /\.webp$/i.test(name) ? "image/webp"
      : "application/octet-stream"
    );
    const response = await fetch(
      "/api/sessions/" + encodeURIComponent(session) + "/image",
      {{method: "POST", headers: {{"Content-Type": imageType}}, body: file}}
    );
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "画像のアップロードに失敗しました");
    const prefix = input.value && !input.value.endsWith("\n") ? "\n" : "";
    input.value += prefix + "添付画像: " + data.path + "\n";
    syncInput(); input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    input.scrollTop = input.scrollHeight;
  }}
  async function uploadFile(file) {{
    // 画像は既存のサムネイル表示に乗せる。それ以外はパスに変換して入力欄へ入れる
    if ((file.type || "").startsWith("image/") || /\.(?:png|jpe?g|gif|webp)$/i.test(file.name || ""))
      return uploadImage(file);
    if (file.size > 1024 * 1024 * 1024) throw new Error("ファイルは1GBまでです");
    status.textContent = "ファイルをアップロード中...";
    // 動画は数百MBになるので、fetch ではなく XHR で送って進み具合を出す
    const data = await new Promise((resolve, reject) => {{
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/sessions/" + encodeURIComponent(session) + "/file");
      xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
      xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name || ""));
      xhr.upload.onprogress = event => {{
        if (event.lengthComputable && event.total > 1024 * 1024)
          status.textContent = "ファイルをアップロード中... " + Math.floor(event.loaded / event.total * 100) + "%";
      }};
      xhr.onload = () => {{
        let body = {{}};
        try {{ body = JSON.parse(xhr.responseText); }} catch (error) {{}}
        if (xhr.status >= 200 && xhr.status < 300) resolve(body);
        else reject(new Error(body.error || "ファイルのアップロードに失敗しました"));
      }};
      xhr.onerror = () => reject(new Error("ファイルのアップロードに失敗しました"));
      xhr.send(file);
    }});
    const prefix = input.value && !input.value.endsWith("\n") ? "\n" : "";
    input.value += prefix + "添付ファイル: " + data.path + "\n";
    syncInput(); input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    input.scrollTop = input.scrollHeight;
  }}
  async function uploadFiles(files) {{
    let uploaded = 0;
    statusMessageUntil = Number.POSITIVE_INFINITY;
    try {{
      for (const file of files) {{ await uploadFile(file); uploaded++; }}
      status.textContent = uploaded === 1 ? "ファイルを添付しました" : uploaded + "件を添付しました";
    }} catch (error) {{
      status.textContent = uploaded
        ? uploaded + "件を添付しました（残りは失敗: " + error.message + "）"
        : error.message;
    }}
    statusMessageUntil = Date.now() + 5000;
  }}
  // スマホには D&D もクリップボード貼り付けもないので、📎 から選ばせる。
  const filePicker = document.getElementById("file-picker");
  document.getElementById("attach").addEventListener("click", () => filePicker.click());
  filePicker.addEventListener("change", async () => {{
    const files = Array.from(filePicker.files || []);
    filePicker.value = "";  // 同じファイルを続けて選び直せるようにする
    if (files.length) await uploadFiles(files);
  }});
  function draggedFiles(dataTransfer) {{
    const items = Array.from(dataTransfer?.items || [])
      .filter(item => item.kind === "file")
      .map(item => item.getAsFile()).filter(Boolean);
    return items.length ? items : Array.from(dataTransfer?.files || []);
  }}
  document.addEventListener("dragover", event => {{
    const types = Array.from(event.dataTransfer?.types || []);
    if (types.some(type => type.toLowerCase() === "files") ||
        Array.from(event.dataTransfer?.items || []).some(item => item.kind === "file"))
      event.preventDefault();
  }});
  document.addEventListener("drop", async event => {{
    const files = draggedFiles(event.dataTransfer);
    if (!files.length) return;
    event.preventDefault();
    if (document.body.classList.contains("readonly")) return;
    await uploadFiles(files);
  }});
  const refresh = singleFlight(async () => {{
    if (showingHistory) return;
    try {{
      const {{response, data}} = await pollJson("/api/sessions/" + encodeURIComponent(session) + "/screen");
      if (!response.ok) throw new Error(data.error || "取得に失敗しました");
      if (data.output !== lastOutput) {{
        const firstLoad = !lastOutput;
        lastOutput = data.output; screen.textContent = data.output;
        if (firstLoad || followOutput) scrollToLatest();
      }}
      if (Date.now() >= statusMessageUntil) status.textContent = "接続中";
    }} catch (error) {{ status.textContent = error.message; }}
  }});
  const menuToggle = document.getElementById("menu-toggle");
  const headerActions = document.getElementById("header-actions");
  menuToggle.addEventListener("click", () => headerActions.classList.toggle("open"));
  // メニュー外タップで閉じる。メニュー内ボタンのクリックもバブリングで届くので実行後に自動で閉じる
  document.addEventListener("click", event => {{
    if (menuToggle.contains(event.target)) return;
    headerActions.classList.remove("open");
  }});
  document.getElementById("history").addEventListener("click", async event => {{
    const historyButton = event.currentTarget;
    if (document.body.classList.contains("review-open")) {{
      closeConversationSearch();
      document.body.classList.remove("review-open");
      document.body.classList.add("review-closed");
      reviewToggle.querySelector(".label").textContent = "差分";
      reviewToggle.querySelector(".icon").textContent = "±";
      reviewToggle.title = reviewDiffLabel;
      showingHistory = false; historyButton.querySelector(".label").textContent = "チャット";
      historyButton.querySelector(".icon").textContent = "💬";
      chat.hidden = true; screen.hidden = false;
      lastOutput = ""; await refresh(); return;
    }}
    if (showingHistory) {{
      closeConversationSearch();
      showingHistory = false; historyButton.querySelector(".label").textContent = "チャット";
      historyButton.querySelector(".icon").textContent = "💬";
      chat.hidden = true; screen.hidden = false;
      lastOutput = ""; await refresh(); return;
    }}
    showingHistory = true; historyButton.querySelector(".label").textContent = "ターミナル";
    historyButton.querySelector(".icon").textContent = "▤";
    screen.hidden = true; chat.hidden = false; await loadChat();
  }});
  async function sendText(sent) {{
    followOutput = true;
    const result = await post("/api/sessions/" + encodeURIComponent(session) + "/input", {{text: sent, enter: "1"}});
    {{
      if (showingHistory) {{
        followChat = true;
        // 送信した吹き出しをその場で出し、ログに現れるまで短い間隔で見に行く。
        pendingMessages.push({{
          text: sent, since: Date.now(),
          // 先に積んだ分が確定したあと、自分の番でログの発言数がここに届く。
          threshold: userCount(serverMessages) + pendingMessages.length + 1,
        }});
        renderMessages(withPending(serverMessages, serverQueued), serverActivity, serverQuestion);
        // 反映されるまでの数秒だけ細かく見に行き、あとは通常のポーリングに任せる。
        const boostUntil = Date.now() + 20000;
        stopPendingTimer();
        pendingTimer = setInterval(() => {{
          if (!pendingMessages.length || Date.now() > boostUntil) {{
            stopPendingTimer(); return;
          }}
          loadChat.poll();
        }}, 300);
        loadChat();
      }}
      else {{ await refresh(); scrollToLatest(); }}
      if (result.message) {{
        status.textContent = result.message;
        statusMessageUntil = Date.now() + 5000;
      }}
    }}
  }}
  document.getElementById("send").addEventListener("click", async () => {{
    if (!input.value) return;
    const sent = input.value; input.value = ""; syncInput();
    try {{ await sendText(sent); }}
    catch (error) {{ input.value = sent; syncInput(); status.textContent = error.message; }}
  }});
  const enterButton = document.getElementById("enter");
  // pointerdown の preventDefault でテキストボックスのフォーカスを奪わない。
  // 入力中に押されたら TUI へ送らず改行を挿入する（スマホには Shift+Enter がないため）
  enterButton.addEventListener("pointerdown", event => event.preventDefault());
  enterButton.addEventListener("click", () => {{
    if (document.activeElement === input) {{
      input.setRangeText("\n", input.selectionStart, input.selectionEnd, "end");
      syncInput();
      return;
    }}
    post("/api/sessions/" + encodeURIComponent(session) + "/key", {{key: "Enter"}}).then(refresh).catch(e => status.textContent = e.message);
  }});
  document.querySelectorAll("[data-key]").forEach(button => button.addEventListener("click", () => post("/api/sessions/" + encodeURIComponent(session) + "/key", {{key: button.dataset.key}}).then(refresh).catch(e => status.textContent = e.message)));
  document.getElementById("kill").addEventListener("click", async () => {{
    if (!await askConfirm("このセッションを終了しますか？リンクされたGitワークツリーで作業中の場合は、ワークツリーも削除します。")) return;
    const killPath = "/api/sessions/" + encodeURIComponent(session) + "/kill";
    const kill = async mode => {{
      showNavLoading("セッションを終了中...");
      const response = await fetch(killPath, {{method: "POST", headers: {{"Content-Type": "application/x-www-form-urlencoded"}}, body: new URLSearchParams({{worktree: mode}})}});
      const data = await response.json();
      if (response.ok) return null;
      hideNavLoading();
      if (response.status === 409 && data.dirty_worktree) return data;
      throw new Error(data.error || "操作に失敗しました");
    }};
    try {{
      const dirty = await kill("auto");
      if (dirty) {{
        const shown = dirty.changes.join("\n");
        const more = dirty.change_count > dirty.changes.length ? "\n…ほか" + (dirty.change_count - dirty.changes.length) + "件" : "";
        const detail = "ワークツリーに未コミットの変更が" + dirty.change_count + "件残っています。\n\n" + shown + more;
        if (await askConfirm(detail + "\n\n変更を破棄してワークツリーごと削除しますか？")) {{
          if (await kill("force")) return;
        }} else if (await askConfirm("ワークツリーは残して、セッションだけ終了しますか？")) {{
          if (await kill("keep")) return;
        }} else return;
      }}
      navigateTo("/", "セッション一覧を読み込み中...");
    }}
    catch (error) {{ hideNavLoading(); status.textContent = error.message; }}
  }});
  document.querySelectorAll("[data-restart]").forEach(button => button.addEventListener("click", async () => {{
    const bypass = button.dataset.restart === "bypass";
    if (!await askConfirm(bypass
      ? "実行中の処理を終了し、権限バイパスで同じ会話をresumeしますか？"
      : "実行中の処理を終了し、同じ会話をresumeしますか？")) return;
    status.textContent = "セッションを再起動中...";
    showNavLoading("セッションを再起動中...");
    try {{
      const data = await post(
        "/api/sessions/" + encodeURIComponent(session) + "/restart",
        bypass ? {{bypass: "1"}} : {{}}
      );
      navigateTo("/terminal?session=" + encodeURIComponent(data.session),
                 "セッションを読み込み中...");
    }} catch (error) {{ hideNavLoading(); status.textContent = error.message; }}
  }}));
  const handoff = document.getElementById("handoff");
  if (handoff) handoff.addEventListener("click", async () => {{
    const target = handoff.dataset.target;
    if (!await askConfirm("この会話と作業状況を " + target + " に引き継ぎますか？")) return;
    status.textContent = target + " へ引き継ぎ中...";
    showNavLoading(target + " へ引き継ぎ中...");
    try {{
      const data = await post("/api/sessions/" + encodeURIComponent(session) + "/handoff", {{}});
      navigateTo("/terminal?session=" + encodeURIComponent(data.session),
                 "セッションを読み込み中...");
    }} catch (error) {{ hideNavLoading(); status.textContent = error.message; }}
  }});
  input.addEventListener("keydown", event => {{
    if (event.key === "Escape" && !event.isComposing) {{
      event.preventDefault();
      post("/api/sessions/" + encodeURIComponent(session) + "/key", {{key: "Escape"}})
        .then(refresh).catch(e => status.textContent = e.message);
      return;
    }}
    // タッチ端末はソフトウェアキーボードにShiftがないため、Enterは改行のまま
    // 残し、送信は送信ボタンのみとする
    if (matchMedia("(pointer: coarse)").matches) return;
    if (!event.shiftKey && event.key === "Enter" && !event.isComposing) {{
      event.preventDefault(); document.getElementById("send").click();
    }}
  }});
  input.addEventListener("paste", async event => {{
    const images = Array.from(event.clipboardData?.items || [])
      .filter(item => item.kind === "file" && item.type.startsWith("image/"))
      .map(item => item.getAsFile()).filter(Boolean);
    if (!images.length) return;
    event.preventDefault();
    await uploadFiles(images);
  }});
  if (initialConversationSearch) openConversationSearch(initialConversationSearch);
  loadChat(); setInterval(() => showingHistory ? loadChat.poll() : refresh.poll(), 1000);
  if (!document.body.classList.contains("readonly")) input.focus();
</script></body></html>"""


# Chatwork 連携が有効なときだけ /new に差し込む受信箱パネル
CHATWORK_PANEL = """<section class="launcher-panel" id="inbox-panel">
<div class="cw-head"><button class="cw-set" id="inbox-back" type="button">‹ プロンプトへ戻る</button><button class="cw-refresh" id="cw-refresh" type="button">🔄 更新</button></div>
<h2>Chatwork 受信箱</h2>
<h2>自分宛てメンション</h2>
<div id="cw-mentions" class="cw-empty">タブを開くと読み込みます</div>
<h2>ルームから探す</h2>
<div id="cw-rooms" class="cw-empty">タブを開くと読み込みます</div>
<div id="cw-room-messages"></div></section>"""


# 設定画面のプロジェクト行。static/settings.js が JS 側で組み立てる行と
# 同じ形にする。翻訳を当ててから値を差し込み、利用者が付けた表示名や
# パスが翻訳対象にならないようにする。
SETTINGS_PROJECT_ROW = (
    '<div class="project-setting-row" data-project-row>'
    '<input name="{prefix}_label" value="{label}" '
    'placeholder="表示名" aria-label="表示名">'
    '<input name="{prefix}_path" value="{path}" '
    'placeholder="~/projects/my-app" aria-label="プロジェクトのパス">'
    '<button type="button" class="remove-row" data-remove-row '
    'aria-label="削除" title="削除">×</button></div>'
)


def _settings_project_rows(config, key, prefix, language="ja"):
    items = config.get(key) or []
    if not isinstance(items, list):
        items = []
    row_template = localize_source(SETTINGS_PROJECT_ROW, language)
    rows = []
    for item in items or [{}]:
        if not isinstance(item, dict):
            continue
        rows.append(
            row_template.format(
                prefix=prefix,
                label=html.escape(str(item.get("label", "")), quote=True),
                path=html.escape(str(item.get("path", "")), quote=True),
            )
        )
    if not rows:
        return _settings_project_rows({key: [{}]}, key, prefix, language)
    return "".join(rows)


def render_settings(language="ja"):
    config = load_config()
    chatwork = config.get("chatwork") or {}
    if not isinstance(chatwork, dict):
        chatwork = {}

    def value(name, default=""):
        raw = config.get(name, default)
        return html.escape("" if raw is None else str(raw), quote=True)

    def lines(name, default=()):
        raw = config.get(name, default)
        if not isinstance(raw, list):
            raw = default
        return html.escape("\n".join(str(item) for item in raw))

    diff_open = config.get("diff_open", config.get("pr_diff_open", "never"))
    classifier = config.get("wait_classifier_model", "sonnet")
    return localize_source(load_template("settings.html"), language).format(
        language=language,
        favicon_version=urllib.parse.quote(VERSION),
        static_version=urllib.parse.quote(BOOT_ID),
        sidebar_css=SIDEBAR_CSS,
        sidebar_js=localize_source(SIDEBAR_JS, language),
        sidebar_heading=sidebar_heading_html(language, settings_active=True),
        sessions_sidebar=build_sidebar(None, language),
        language_switch=language_switch_html(language),
        boot_json=json.dumps(BOOT_ID),
        config_path=html.escape(CONFIG_PATH),
        restore_checked=(
            " checked" if config.get("restore_sessions", True) is not False else ""
        ),
        diff_never_selected=" selected" if diff_open == "never" else "",
        diff_auto_selected=" selected" if diff_open == "auto" else "",
        diff_always_selected=" selected" if diff_open == "always" else "",
        classifier_haiku_selected=" selected" if classifier == "haiku" else "",
        classifier_sonnet_selected=" selected" if classifier == "sonnet" else "",
        project_bases=lines("project_bases"),
        pinned_rows=_settings_project_rows(config, "pinned", "pinned", language),
        extra_rows=_settings_project_rows(config, "extra_projects", "extra", language),
        recent_dirs=lines("recent_dirs"),
        usage_command=value("usage_command"),
        chatwork_account_id=html.escape(
            "" if chatwork.get("account_id") is None else str(chatwork["account_id"]),
            quote=True,
        ),
        chatwork_token_path=html.escape(
            str(chatwork.get("token_path", "~/.chatwork-token")), quote=True
        ),
        port=value("port", 8787),
        data_dir=value("data_dir", "~/.local/share/agent-deck"),
        claude_bin=value("claude_bin"),
        codex_bin=value("codex_bin"),
        tmux_bin=value("tmux_bin"),
        gh_bin=value("gh_bin"),
        allowed_networks=lines("allowed_networks", DEFAULT_ALLOWED_NETWORKS),
    )


def highlight_html(text, query):
    """HTMLエスケープした文字列に、検索語の最初の一致だけ <mark> を付ける。"""
    if not query:
        return html.escape(text)
    index = text.casefold().find(query.casefold())
    if index < 0:
        return html.escape(text)
    end = index + len(query)
    return (
        f"{html.escape(text[:index])}<mark>{html.escape(text[index:end])}</mark>"
        f"{html.escape(text[end:])}"
    )


def render_resume_item(item, language="ja", query=""):
    """再開一覧の1件を描画する。検索中は一致箇所の抜粋も添える。"""
    # 削除済みworktreeの会話は、起動時に作り直すことを先に伝える
    restore_note = (
        f'<small class="resume-restore">🌱 '
        f"{translate('worktreeを作り直して再開します', language)}</small>"
        if item.get("restorable")
        else ""
    )
    snippets = "".join(
        f'<small class="resume-snippet" title="'
        f"{html.escape(translate('あなた', language) if hit['role'] == 'user' else item['tool'])}"
        f'">{highlight_html(hit["snippet"], query)}</small>'
        for hit in item.get("hits") or ()
    )
    meta = f"{html.escape(short_path(item['cwd']))} · {item['tool']} · {item['label']}"
    active_session = item.get("active_session")
    if active_session:
        # 実行中のセッションは二重起動せず、検索語付きでそのセッションを開く
        href = "/terminal?" + urllib.parse.urlencode(
            {"session": active_session, "search": query}
            if query
            else {"session": active_session}
        )
        return (
            f'<a class="proj resume-active" href="{html.escape(href, quote=True)}"'
            f' data-resume-id="{html.escape(item["id"])}">'
            f'<span class="resume-summary">▶️ {html.escape(item["summary"])}</span>'
            f'<small>{meta} · <span class="resume-state">'
            f"{translate('起動中', language)}</span></small>"
            f"{snippets}"
            f'<small class="resume-id">ID: {html.escape(item["id"])}</small></a>'
        )
    search_field = (
        f'<input type="hidden" name="search" value="{html.escape(query, quote=True)}">'
        if query
        else ""
    )
    return (
        f'<form class="launch" method="post" action="/launch" data-resume="1"'
        f' data-resume-id="{html.escape(item["id"])}">'
        f'<input type="hidden" name="dir" value="{html.escape(item["cwd"])}">'
        f'<input type="hidden" name="tool" value="{item["tool"]}">'
        f'<input type="hidden" name="resume" value="{item["id"]}">'
        f"{search_field}"
        f'<button class="proj" type="submit">'
        f'<span class="resume-summary">🕘 {html.escape(item["summary"])}</span>'
        f"<small>{meta}</small>"
        f"{restore_note}"
        f"{snippets}"
        f'<small class="resume-id">ID: {html.escape(item["id"])}</small>'
        f"</button></form>"
    )


def render_resume_items(language="ja", query=""):
    """再開タブを開いたときだけログを走査し、会話一覧を描画する。

    query があれば直近の会話ではなく、実行中・終了済みを含む全会話を本文で検索した
    結果を描画する。検索時はすべてのグループを開いた状態にする。
    """
    items = search_conversations(query) if query else recent_conversations()
    resume_groups = {}
    group_dirs = {}
    for item in items:
        cwd = item["cwd"]
        if cwd not in group_dirs:
            group_dirs[cwd] = resume_group_dir(cwd)
        resume_groups.setdefault(group_dirs[cwd], []).append(item)
    rendered_groups = []
    for index, (group_dir, group_items) in enumerate(resume_groups.items()):
        forms = [render_resume_item(item, language, query) for item in group_items]
        opened = " open" if query or index == 0 else ""
        rendered_groups.append(
            f'<details class="resume-group"{opened}>'
            f"<summary>📁 {html.escape(short_path(group_dir))} "
            f"<small>({item_count(len(group_items), language)})</small></summary>"
            f'<div class="resume-grid">{"".join(forms)}</div></details>'
        )
    empty = "一致する会話はありません" if query else "再開できる会話が見つかりません"
    return (
        "\n".join(rendered_groups)
        or f'<div class="cw-empty">{translate(empty, language)}</div>'
    ), len(items)


def render(message="", view="new", language="ja", embedded=False, focus_dir=""):
    # view は旧・一覧ページ時代の名残。呼び出し側の互換のため残している。
    del view
    buttons = "\n".join(
        f'<form class="launch" method="post" action="/launch">'
        f'<input type="hidden" name="dir" value="{html.escape(path)}">'
        f'<button class="proj" type="submit">🚀 {html.escape(name)}</button></form>'
        for name, path in PINNED
    )
    other_projects = list_other_projects()
    options = "\n".join(
        f'<option value="{html.escape(path)}">{html.escape(name)}</option>'
        for name, path in other_projects
    )
    github_projects = list(dict.fromkeys([*PINNED, *other_projects]))
    focus_dir = (focus_dir or "").strip()
    if focus_dir and focus_dir not in (path for _, path in github_projects):
        github_projects.insert(0, (os.path.basename(focus_dir.rstrip("/")), focus_dir))
    github_project_options = "\n".join(
        f'<option value="{html.escape(path)}"'
        f"{' selected' if path == focus_dir else ''}>{html.escape(name)}</option>"
        for name, path in github_projects
    )
    # サイドバーのプロジェクトツリーの「＋」から来たときは、そのプロジェクトの
    # 起動ボタンを先頭に大きく出す。
    if focus_dir:
        focus_name = os.path.basename(focus_dir.rstrip("/")) or focus_dir
        buttons = (
            '<form class="launch project-focus" method="post" action="/launch">'
            f'<input type="hidden" name="dir" value="{html.escape(focus_dir)}">'
            f'<button class="proj" type="submit" title="{html.escape(focus_dir)}">'
            f"🚀 {html.escape(focus_name)}</button></form>\n{buttons}"
        )
    inbox_prompt_button = (
        f'<button class="cw-set" id="inbox-open" type="button">'
        f"{translate('📥 受信箱から選ぶ', language)}</button>"
        if CW_ENABLED
        else ""
    )

    def model_radios(tool):
        return "\n".join(
            f'<label><input type="radio" name="model-{tool}" value="{v}"'
            f"{' checked' if v == 'default' else ''}><span>"
            f"{translate(label, language)}</span></label>"
            for v, label in models_for_tool(tool, cached=True)
        )

    return localize_source(load_template(NEW_PAGE_TEMPLATE), language).format(
        language=language,
        base_target='<base target="_top">' if embedded else "",
        body_class="embedded" if embedded else "",
        favicon_version=urllib.parse.quote(VERSION),
        static_version=urllib.parse.quote(BOOT_ID),
        message=message,
        buttons=buttons,
        options=options,
        github_project_options=github_project_options,
        models_claude=model_radios("claude"),
        models_codex=model_radios("codex"),
        inbox_prompt_button=inbox_prompt_button,
        chatwork_panel=localize_source(CHATWORK_PANEL, language) if CW_ENABLED else "",
    )


class Handler(BaseHTTPRequestHandler):
    def _language(self):
        if hasattr(self, "_resolved_language"):
            return self._resolved_language
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(getattr(self, "path", "")).query
        ).get("lang", [""])[0]
        headers = getattr(self, "headers", {})
        self._resolved_language = preferred_language(
            query,
            headers.get("Cookie", ""),
            headers.get("Accept-Language", ""),
        )
        self._language_was_selected = bool(normalize_language(query))
        return self._resolved_language

    def _language_headers(self):
        language = self._language()
        self.send_header("Content-Language", language)
        self.send_header("Vary", "Accept-Language, Cookie")
        if getattr(self, "_language_was_selected", False):
            self.send_header(
                "Set-Cookie",
                f"agent_deck_language={language}; Path=/; Max-Age=31536000; SameSite=Lax",
            )

    def _deny(self):
        self.send_response(403)
        self.end_headers()
        self.wfile.write(b"forbidden")

    def _page(self, body: str, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._language_headers()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _session_missing(self):
        error, status = session_missing()
        return self._json({"error": error}, status)

    def _json(self, body, status=200):
        language = self._language()
        if isinstance(body, dict):
            body = {
                key: (
                    translate_error(value, language)
                    if key == "error" and isinstance(value, str)
                    else translate(value, language)
                    if key in {"message", "activity"} and isinstance(value, str)
                    else value
                )
                for key, value in body.items()
            }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._language_headers()
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _tool_icon(self, tool):
        data = TOOL_ICONS.get(tool)
        if not data:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _static_file(self, name):
        """許可した拡張子のフロントエンド資産を配信する。"""
        path = os.path.realpath(os.path.join(STATIC_DIR, name))
        extension = os.path.splitext(path)[1].lower()
        content_types = {
            ".css": "text/css; charset=utf-8",
            ".ico": "image/x-icon",
            ".js": "text/javascript; charset=utf-8",
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".webmanifest": "application/manifest+json; charset=utf-8",
        }
        if not path.startswith(STATIC_DIR + os.sep) or extension not in content_types:
            return self._json({"error": "静的ファイルが見つかりません"}, 404)
        try:
            with open(path, "rb") as source:
                data = source.read()
        except OSError:
            return self._json({"error": "静的ファイルが見つかりません"}, 404)
        if extension == ".js":
            content = data.decode("utf-8")
            data = localize_source(content, self._language()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_types[extension])
        self._language_headers()
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def _chatwork_error(self, exc):
        if isinstance(exc, urllib.error.HTTPError):
            message = f"Chatwork API エラー (HTTP {exc.code})"
        elif isinstance(exc, FileNotFoundError):
            message = "Chatwork token が見つかりません"
        else:
            message = "Chatwork の取得に失敗しました"
        return self._json({"error": message}, 502)

    def do_GET(self):
        started = time.monotonic()
        try:
            self._handle_get()
        finally:
            elapsed = time.monotonic() - started
            path = urllib.parse.urlparse(self.path).path
            if elapsed > SLOW_REQUEST_SECONDS and path.startswith("/api/"):
                # 応答が止まったときの追跡用。検索語が入るクエリは残さない
                print(
                    f"[slow] {time.strftime('%Y-%m-%d %H:%M:%S')} {path} "
                    f"took {elapsed:.1f}s threads={threading.active_count()}",
                    file=sys.stderr,
                    flush=True,
                )

    def _handle_get(self):
        if not client_allowed(self.client_address[0]):
            return self._deny()
        parsed = urllib.parse.urlparse(self.path)
        language = self._language()
        app_assets = {
            "/favicon.svg": "favicon.svg",
            "/favicon.ico": "favicon.ico",
            "/apple-touch-icon.png": "apple-touch-icon.png",
            "/site.webmanifest": "site.webmanifest",
        }
        if parsed.path in app_assets:
            return self._static_file(app_assets[parsed.path])
        static_match = re.fullmatch(r"/static/([A-Za-z0-9_.-]+)", parsed.path)
        if static_match:
            return self._static_file(static_match.group(1))
        icon_match = re.fullmatch(r"/tool-icon/([a-z]+)\.png", parsed.path)
        if icon_match:
            return self._tool_icon(icon_match.group(1))
        if parsed.path == "/api/launcher-models":
            return self._json(
                {
                    "models": [
                        {"value": value, "label": translate(label, language)}
                        for value, label in models_for_tool("codex")
                    ]
                }
            )
        if parsed.path == "/api/recent-conversations":
            query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
            if query and len(query) < 2:
                return self._json(
                    {"error": "検索文字列は2文字以上入力してください"}, 400
                )
            if len(query) > 200:
                return self._json({"error": "検索文字列は200文字までです"}, 400)
            try:
                fragment, count = render_resume_items(language, query)
                return self._json({"html": fragment, "count": count, "query": query})
            except FileNotFoundError:
                return self._json({"error": "rgコマンドが見つかりません"}, 503)
            except subprocess.TimeoutExpired:
                return self._json({"error": "会話の検索がタイムアウトしました"}, 504)
            except RuntimeError as exc:
                return self._json({"error": str(exc)}, 500)
            except (OSError, subprocess.SubprocessError):
                return self._json({"error": "会話の取得に失敗しました"}, 500)
        if parsed.path == "/api/conversation-search":
            query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
            if len(query) < 2:
                return self._json(
                    {"error": "検索文字列は2文字以上入力してください"}, 400
                )
            if len(query) > 200:
                return self._json({"error": "検索文字列は200文字までです"}, 400)
            try:
                return self._json(
                    {"items": search_conversations(query), "query": query}
                )
            except FileNotFoundError:
                return self._json({"error": "rgコマンドが見つかりません"}, 503)
            except subprocess.TimeoutExpired:
                return self._json({"error": "会話の検索がタイムアウトしました"}, 504)
            except (OSError, RuntimeError) as exc:
                return self._json({"error": str(exc)}, 500)
        if parsed.path == "/new":
            new_qs = urllib.parse.parse_qs(parsed.query)
            embedded = new_qs.get("embedded") == ["1"]
            return self._page(
                render(
                    view="new",
                    language=language,
                    embedded=embedded,
                    focus_dir=new_qs.get("dir", [""])[0][:1024],
                )
            )
        if parsed.path == "/settings":
            return self._page(render_settings(language))
        if parsed.path in {"/", "/sessions", "/decisions"}:
            # デフォルトはセッション一覧。PCは右ペインで選択か新規起動を促し、
            # SPは一覧のみを全画面表示する。0件でもランチャーへ自動遷移しない。
            # /decisions は同じ画面で判断待ちだけを全幅で出す（SPで件数が多いとき用）。
            decisions = parsed.path == "/decisions"
            return self._page(
                localize_source(LIST_PAGE, language).format(
                    language=language,
                    page_title=translate(
                        "判断待ち" if decisions else "セッション一覧", language
                    ),
                    body_class="decisions-view" if decisions else "",
                    favicon_version=urllib.parse.quote(VERSION),
                    sidebar_heading=sidebar_heading_html(language),
                    sessions_sidebar=build_sidebar(None, language),
                    boot_json=json.dumps(BOOT_ID),
                    sidebar_css=SIDEBAR_CSS,
                    sidebar_js=localize_source(SIDEBAR_JS, language),
                )
            )
        if parsed.path == "/terminal":
            terminal_qs = urllib.parse.parse_qs(parsed.query)
            session = terminal_qs.get("session", [""])[0]
            initial_search = terminal_qs.get("search", [""])[0][:200]
            diff_open = "always" if terminal_qs.get("review") == ["1"] else DIFF_OPEN
            if not valid_session(session):
                error, status = session_missing()
                message = translate(error, language)
                return self._page(
                    render(
                        f'<div class="msg err">❌ {message}</div>', language=language
                    ),
                    status,
                )
            item = next(item for item in managed_sessions() if item["name"] == session)
            model = model_label(item.get("model", ""), item["tool"])
            choices = switchable_models(item["tool"])
            if choices:
                badge = (
                    '<button type="button" class="model" id="model">'
                    f"{html.escape(model) or translate('モデル', language)}</button>"
                )
            else:
                badge = (
                    f'<span class="model">{html.escape(model)}</span>' if model else ""
                )
            return self._page(
                localize_source(TERMINAL_PAGE, language).format(
                    language=language,
                    favicon_version=urllib.parse.quote(VERSION),
                    title=html.escape(f"{item['tool']} - {item['name']}"),
                    tool_html=tool_label(item["tool"]),
                    cwd=html.escape(short_path(item["cwd"])),
                    cwd_full=html.escape(item["cwd"]),
                    model_badge=badge,
                    context_badge=context_badge_html(item.get("context")),
                    model_choices="".join(
                        f'<button type="button" class="model-choice" data-model="{html.escape(value)}">'
                        f"{html.escape(translate(label, language))}</button>"
                        for value, label in models_for_tool(item["tool"])
                        if value in choices
                    ),
                    session_json=json.dumps(session),
                    search_json=json.dumps(initial_search),
                    boot_json=json.dumps(BOOT_ID),
                    diff_open_json=json.dumps(diff_open),
                    pr_selector_json=json.dumps(session_pr_selector(item)),
                    upload_prefix_alt=UPLOAD_PREFIX_ALT_JS,
                    note_json=json.dumps(item.get("note", "")),
                    pinned_json=json.dumps(bool(item.get("pinned"))),
                    sidebar_heading=sidebar_heading_html(language),
                    pin_button="",
                    note_button=(
                        '<button type="button" class="note-button" id="note" title="'
                        f'{html.escape(item.get("note") or translate("メモを追加", language))}">'
                        f'<span class="label">{translate("メモ", language)}</span>'
                        '<span class="icon">📝</span>'
                        f'<span class="menu-label">'
                        f"{translate('📝 メモを編集', language)}</span></button>"
                    ),
                    sessions_sidebar=build_sidebar(session, language),
                    sidebar_css=SIDEBAR_CSS,
                    sidebar_js=localize_source(SIDEBAR_JS, language),
                    restart_button=(
                        (
                            '<button type="button" data-restart="keep">'
                            f'<span class="label">{translate("再起動", language)}</span>'
                            '<span class="icon">↻</span>'
                            f'<span class="menu-label">↻ '
                            f"{translate('セッションを再起動', language)}</span></button>"
                            if item["session_id"]
                            else ""
                        )
                        + (
                            f'<button type="button" id="handoff" data-target="'
                            f'{"Codex" if item["tool"] == "claude" else "Claude"}">'
                            f'<span class="label">→ {"Codex" if item["tool"] == "claude" else "Claude"}</span>'
                            '<span class="icon">⇄</span>'
                            f'<span class="menu-label">⇄ '
                            f"{translate('切り替え先', language)}: "
                            f"{'Codex' if item['tool'] == 'claude' else 'Claude'}"
                            "</span></button>"
                            if item["tool"] in TOOLS
                            else ""
                        )
                        + (
                            '<button type="button" class="warn" data-restart="bypass">'
                            f'<span class="label">{translate("⚠️ バイパス", language)}</span>'
                            '<span class="icon">⚠️</span>'
                            f'<span class="menu-label">⚠️ '
                            f"{translate('バイパスで再起動', language)}</span></button>"
                            if item["session_id"]
                            else ""
                        )
                    ),
                    body_class=(
                        ' class="review-closed"'
                        if diff_open != "always"
                        else ' class="review-open"'
                    ),
                    artifacts_html=artifact_links(session_pr_artifacts(item)),
                )
            )
        if parsed.path == "/api/usage":
            data = usage_data() or {"providers": []}
            return self._json(localize_usage_data(data, language))
        if parsed.path == "/api/review-requests":
            try:
                return self._json({"items": github_review_requests()})
            except FileNotFoundError:
                return self._json({"error": "gh CLIが見つかりません"}, 503)
            except subprocess.TimeoutExpired:
                return self._json(
                    {"error": "GitHubからの取得がタイムアウトしました"}, 504
                )
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        if parsed.path == "/api/pull-request":
            selector = urllib.parse.parse_qs(parsed.query).get("pr", [""])[0]
            try:
                return self._json(pull_request_target(selector))
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            except LookupError as exc:
                return self._json({"error": str(exc)}, 404)
            except FileNotFoundError:
                return self._json({"error": "gh CLIが見つかりません"}, 503)
            except subprocess.TimeoutExpired:
                return self._json(
                    {"error": "GitHubからの取得がタイムアウトしました"}, 504
                )
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        if parsed.path == "/api/github-item":
            query = urllib.parse.parse_qs(parsed.query)
            raw_dir = query.get("dir", [""])[0]
            path, error = validate_dir(raw_dir)
            if error:
                return self._json({"error": error}, 400)
            try:
                return self._json(
                    github_work_item_target(
                        path,
                        query.get("kind", [""])[0],
                        query.get("target", [""])[0],
                    )
                )
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            except LookupError as exc:
                return self._json({"error": str(exc)}, 404)
            except FileNotFoundError:
                return self._json({"error": "ghまたはgit CLIが見つかりません"}, 503)
            except subprocess.TimeoutExpired:
                return self._json(
                    {"error": "GitHubからの取得がタイムアウトしました"}, 504
                )
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        if parsed.path == "/api/version":
            return self._json(latest_release())
        if parsed.path == "/api/local-image":
            image_path = urllib.parse.parse_qs(parsed.query).get("path", [""])[0]
            return self._local_image(image_path)
        if parsed.path == "/api/sidebar":
            items = []
            entries, list_error = session_list()
            states, list_error = sidebar_states(entries, list_error)
            for entry in entries:
                status_text, status_class, decision = states[entry["name"]]
                items.append(
                    {
                        "name": entry["name"],
                        "tool": entry["tool"],
                        "tool_icon": (
                            f"/tool-icon/{entry['tool']}.png"
                            if entry["tool"] in TOOL_ICONS
                            else ""
                        ),
                        "dir": dir_label(entry["cwd"]),
                        "project": project_dir(entry["cwd"]) or entry["cwd"],
                        "worktree": worktree_label(entry["cwd"]),
                        "status": translate(status_text, language),
                        "status_class": status_class,
                        "context": entry.get("context"),
                        "summary": entry["summary"],
                        "last_message": entry["last_message"],
                        "note": entry.get("note", ""),
                        "pinned": bool(entry.get("pinned")),
                        "position": session_position(entry),
                        "github_item": entry.get("github_item", {}),
                        "artifacts": entry.get("artifacts", []),
                        "decision": decision,
                    }
                )
            body = {"items": items, "boot": BOOT_ID}
            if list_error:
                # items は前回の一覧。最新ではないことを呼び出し側へ伝える。
                body["list_error"] = list_error
            return self._json(body)
        links_match = re.fullmatch(
            r"/api/sessions/(agent-[A-Za-z0-9_.-]+)/links", parsed.path
        )
        if links_match:
            item = next(
                (
                    entry
                    for entry in managed_sessions()
                    if entry["name"] == links_match[1]
                ),
                None,
            )
            if not item:
                return self._session_missing()
            try:
                return self._json({"items": session_pr_links(item)})
            except (
                ValueError,
                LookupError,
                RuntimeError,
                OSError,
                subprocess.SubprocessError,
            ) as exc:
                return self._json({"error": str(exc)}, 502)
        diff_match = re.fullmatch(
            r"/api/sessions/(agent-[A-Za-z0-9_.-]+)/diff", parsed.path
        )
        if diff_match:
            session = diff_match.group(1)
            item = next(
                (entry for entry in managed_sessions() if entry["name"] == session),
                None,
            )
            cwd = item.get("cwd", "") if item else ""
            if not cwd:
                return self._session_missing()
            try:
                return self._json(session_directory_diff(item))
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            except LookupError as exc:
                return self._json({"error": str(exc), "not_found": True}, 404)
            except FileNotFoundError:
                return self._json({"error": "gitコマンドが見つかりません"}, 503)
            except subprocess.TimeoutExpired:
                return self._json({"error": "Git差分の取得がタイムアウトしました"}, 504)
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        if parsed.path.startswith("/uploads/"):
            return self._upload_file(parsed.path)
        match = re.fullmatch(
            r"/api/sessions/(agent-[A-Za-z0-9_.-]+)/(screen|transcript)", parsed.path
        )
        if match:
            session, view = match.groups()
            item = next(
                (entry for entry in managed_sessions() if entry["name"] == session),
                None,
            )
            if not item:
                return self._session_missing()
            try:
                if view == "transcript":
                    cli_update = session_update_status(session, item["tool"])
                    if cli_update:
                        cli_update = {
                            key: translate(value, language)
                            if key in {"label", "message"}
                            else value
                            for key, value in cli_update.items()
                        }
                    if not item["log_path"]:
                        # 起動直後はJSONLがまだ無いが、MCP承認や信頼確認などの
                        # 起動時ダイアログはこの段階で出る。画面から拾った選択肢
                        # だけでも返し、チャット画面から回答できるようにする。
                        return self._json(
                            {
                                "messages": [],
                                "cli_update": cli_update,
                                "queued": [],
                                "question": pending_question(session, item["tool"]),
                                "auth": pending_shell_auth(session, item["tool"]),
                                "boot": BOOT_ID,
                                "model": model_label(
                                    item.get("model", ""), item["tool"]
                                ),
                                "context": item.get("context"),
                                "activity": session_activity(session, "", item["tool"]),
                                "output": "",
                                "artifacts": [],
                            }
                        )
                    history_paths = item.get("history_paths") or ()
                    transcript_query = urllib.parse.parse_qs(parsed.query).get(
                        "search", [""]
                    )[0][:200]
                    latest_messages = session_messages(
                        item["log_path"], item["tool"], history=history_paths
                    )
                    messages = (
                        session_messages_around_matches(
                            item["log_path"],
                            item["tool"],
                            transcript_query,
                            history_paths,
                        )
                        if transcript_query
                        else latest_messages
                    )
                    return self._json(
                        {
                            "messages": messages,
                            "cli_update": cli_update,
                            "queued": queued_inputs(item["log_path"]),
                            "question": pending_question(session, item["tool"]),
                            "auth": pending_shell_auth(session, item["tool"]),
                            "boot": BOOT_ID,
                            "model": model_label(item.get("model", ""), item["tool"]),
                            "context": item.get("context"),
                            "activity": session_activity(
                                session, item["log_path"], item["tool"]
                            ),
                            "output": session_transcript(latest_messages, item["tool"]),
                            "artifacts": session_artifacts(
                                item["log_path"], item["tool"]
                            ),
                        }
                    )
                return self._json({"output": capture_session(session)})
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        if (
            parsed.path == "/api/mentions"
            or parsed.path == "/api/rooms"
            or re.fullmatch(r"/api/rooms/(\d+)/messages", parsed.path)
        ):
            if not CW_ENABLED:
                return self._json({"error": "Chatwork連携が設定されていません"}, 404)
        if parsed.path == "/api/mentions":
            try:
                force = urllib.parse.parse_qs(parsed.query).get("refresh") == ["1"]
                cache = refresh_chatwork(force=force)
                return self._json(
                    {"items": recent_mentions(cache), "errors": cache.get("errors", [])}
                )
            except Exception as exc:
                return self._chatwork_error(exc)
        if parsed.path == "/api/rooms":
            try:
                force = urllib.parse.parse_qs(parsed.query).get("refresh") == ["1"]
                cache = refresh_chatwork(force=force)
                rooms = [
                    {
                        "room_id": room.get("room_id"),
                        "name": room.get("name", ""),
                        "last_update_time": room_updated_at(room),
                    }
                    for room in cache.get("rooms", [])
                ]
                return self._json({"items": rooms})
            except Exception as exc:
                return self._chatwork_error(exc)
        match = re.fullmatch(r"/api/rooms/(\d+)/messages", parsed.path)
        if match:
            try:
                room_id = match.group(1)
                with CW_LOCK:
                    cache = load_cw_cache()
                    room = next(
                        (
                            r
                            for r in cache.get("rooms", [])
                            if str(r.get("room_id")) == room_id
                        ),
                        {"room_id": int(room_id), "name": ""},
                    )
                    messages = cw_get(f"/rooms/{room_id}/messages?force=1")
                    items = [
                        message_item(message, room)
                        for message in messages[-CW_MESSAGE_LIMIT:]
                    ]
                    cache.setdefault("messages", {})[room_id] = items
                    save_cw_cache(cache)
                return self._json({"items": list(reversed(items))})
            except Exception as exc:
                return self._chatwork_error(exc)
        if self.path.startswith("/launch"):
            # ショートカット用: GET /launch?dir=...&go=1 でも起動可能
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("go") == ["1"] and qs.get("dir"):
                return self._launch(
                    qs["dir"][0],
                    qs.get("model", ["default"])[0],
                    qs.get("tool", ["claude"])[0],
                    qs.get("prompt", [""])[0],
                    qs.get("bypass", ["0"])[0],
                    qs.get("resume", [""])[0],
                    qs.get("pull_request", [""])[0],
                    qs.get("github_kind", [""])[0],
                    qs.get("github_target", [""])[0],
                )
            return self._page(render(view="new", language=language), 200)
        self._page(render(view="sessions", language=language))

    def do_POST(self):
        if not client_allowed(self.client_address[0]):
            return self._deny()
        length = int(self.headers.get("Content-Length", 0))
        file_match = re.fullmatch(
            r"/api/(?:sessions/(agent-[A-Za-z0-9_.-]+)|launch)/file", self.path
        )
        if file_match:
            # 動画など大きいファイルは本文を読み込まずにディスクへ流す
            return self._receive_file(file_match.group(1) or "launch", length)
        if length > 16 * 1024 * 1024:
            return self._json({"error": "送信データが大きすぎます"}, 413)
        body = self.rfile.read(length)
        if self.path == "/api/launch/image":
            # 起動前なのでセッション別ディレクトリではなく launch 用に保存する。
            # 24時間経過後の掃除は save_uploaded_image 内の cleanup_uploads に任せる。
            try:
                path = save_uploaded_image(
                    body, self.headers.get("Content-Type", ""), "launch"
                )
                return self._json({"ok": True, "path": path})
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            except OSError as exc:
                return self._json({"error": f"画像を保存できませんでした: {exc}"}, 500)
        image_match = re.fullmatch(
            r"/api/sessions/(agent-[A-Za-z0-9_.-]+)/image", self.path
        )
        if image_match:
            session = image_match.group(1)
            if not valid_session(session):
                return self._session_missing()
            try:
                path = save_uploaded_image(
                    body, self.headers.get("Content-Type", ""), session
                )
                return self._json({"ok": True, "path": path})
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            except OSError as exc:
                return self._json({"error": f"画像を保存できませんでした: {exc}"}, 500)
        try:
            qs = urllib.parse.parse_qs(body.decode("utf-8"))
        except UnicodeDecodeError:
            return self._json({"error": "送信データを読み取れませんでした"}, 400)
        if self.path == "/api/local-images":
            return self._json(previewable_images(qs.get("path", [])))
        viewed_match = re.fullmatch(
            r"/api/sessions/(agent-[A-Za-z0-9_.-]+)/viewed", self.path
        )
        if viewed_match:
            if self.headers.get("X-Agent-Deck-Request") != "viewed":
                return self._json({"error": "差分画面から操作してください"}, 403)
            item = next(
                (
                    entry
                    for entry in managed_sessions()
                    if entry["name"] == viewed_match[1]
                ),
                None,
            )
            if not item:
                return self._session_missing()
            viewed = qs.get("viewed", [""])[0]
            if viewed not in {"0", "1"}:
                return self._json({"error": "Viewedの指定が不正です"}, 400)
            try:
                return self._json(
                    set_pr_file_viewed(
                        item,
                        qs.get("path", [""])[0],
                        viewed == "1",
                        qs.get("head", [""])[0],
                        qs.get("base", [""])[0],
                        qs.get("pr", [""])[0],
                    )
                )
            except ValueError as exc:
                return self._json({"error": str(exc)}, 409)
            except LookupError as exc:
                return self._json({"error": str(exc)}, 404)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                return self._json({"error": str(exc)}, 502)
        if self.path == "/api/settings":
            if self.headers.get("X-Agent-Deck-Request") != "settings":
                return self._json({"error": "設定画面から操作してください"}, 403)
            try:
                save_config(settings_config_from_form(qs))
                self._json({"ok": True, "message": "設定を保存しました"})
                timer = threading.Timer(0.5, restart_server)
                timer.daemon = True
                timer.start()
                return
            except (OSError, ValueError) as exc:
                return self._json({"error": str(exc)}, 400)
        if self.path == "/api/update":
            try:
                version = qs.get("version", [""])[0]
                release = latest_release(force=True)
                if not release["available"] or version != release["latest"]:
                    return self._json({"error": "利用できるReleaseではありません"}, 400)
                install_release(version)
                self._json({"ok": True, "version": version})
                # レスポンスをブラウザへ返してから、更新後のコードで再起動する。
                timer = threading.Timer(0.5, restart_server)
                timer.daemon = True
                timer.start()
                return
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        match = re.fullmatch(
            r"/api/sessions/(agent-[A-Za-z0-9_.-]+)/(input|key|kill|restart|handoff|answer|model|note|pin|position|pull-request|decision)",
            self.path,
        )
        if match:
            session, action = match.groups()
            if not valid_session(session):
                return self._session_missing()
            try:
                if action == "input":
                    value = qs.get("text", [""])[0]
                    if len(value) > 20000:
                        return self._json(
                            {"error": "入力が長すぎます（20000文字まで）"}, 400
                        )
                    message = send_session_text(
                        session, value, qs.get("enter", ["1"])[0] == "1"
                    )
                    return self._json({"ok": True, "message": message})
                elif action == "note":
                    value = qs.get("note", [""])[0].strip()
                    if len(value) > 1000:
                        return self._json(
                            {"error": "メモが長すぎます（1000文字まで）"}, 400
                        )
                    # 空文字も明示的に保存し、既存メモを削除できるようにする。
                    result = (
                        tmux_run("set-option", "-t", session, "@launcher_note", value)
                        if value
                        else tmux_run(
                            "set-option", "-u", "-t", session, "@launcher_note"
                        )
                    )
                    if result.returncode != 0:
                        raise RuntimeError(
                            result.stderr.strip() or "メモを保存できませんでした"
                        )
                    update_registered_session(session, note=value)
                    invalidate_session_cache()
                    return self._json({"ok": True, "note": value})
                elif action == "decision":
                    # 判断待ち一覧の「済」。次の発言までは要対応から外す。
                    item = next(
                        item for item in managed_sessions() if item["name"] == session
                    )
                    dismiss_decision(item.get("log_path", ""))
                    invalidate_session_cache()
                    return self._json({"ok": True})
                elif action == "pin":
                    pinned = qs.get("pinned", ["0"])[0] == "1"
                    position = "top" if pinned else "normal"
                    result = tmux_run(
                        "set-option", "-t", session, "@launcher_position", position
                    )
                    if result.returncode != 0:
                        raise RuntimeError(
                            result.stderr.strip() or "ピン留めを変更できませんでした"
                        )
                    legacy = (
                        tmux_run("set-option", "-t", session, "@launcher_pinned", "1")
                        if pinned
                        else tmux_run(
                            "set-option", "-u", "-t", session, "@launcher_pinned"
                        )
                    )
                    if legacy.returncode != 0:
                        raise RuntimeError(
                            legacy.stderr.strip() or "ピン留めを変更できませんでした"
                        )
                    update_registered_session(session, position=position)
                    invalidate_session_cache()
                    return self._json({"ok": True, "pinned": pinned})
                elif action == "position":
                    position = qs.get("position", [""])[0]
                    if position not in SESSION_POSITIONS:
                        return self._json({"error": "並び位置の指定が不正です"}, 400)
                    result = tmux_run(
                        "set-option", "-t", session, "@launcher_position", position
                    )
                    if result.returncode != 0:
                        raise RuntimeError(
                            result.stderr.strip() or "並び位置を変更できませんでした"
                        )
                    legacy = (
                        tmux_run("set-option", "-t", session, "@launcher_pinned", "1")
                        if position == "top"
                        else tmux_run(
                            "set-option", "-u", "-t", session, "@launcher_pinned"
                        )
                    )
                    if legacy.returncode != 0:
                        raise RuntimeError(
                            legacy.stderr.strip() or "並び位置を変更できませんでした"
                        )
                    update_registered_session(session, position=position)
                    invalidate_session_cache()
                    return self._json({"ok": True, "position": position})
                elif action == "pull-request":
                    value = qs.get("pr", [""])[0].strip()
                    if value:
                        value = normalize_pr_selector(value)
                    result = (
                        tmux_run(
                            "set-option",
                            "-t",
                            session,
                            "@launcher_pull_request",
                            value,
                        )
                        if value
                        else tmux_run(
                            "set-option",
                            "-u",
                            "-t",
                            session,
                            "@launcher_pull_request",
                        )
                    )
                    if result.returncode != 0:
                        raise RuntimeError(
                            result.stderr.strip() or "PRの紐づけを変更できませんでした"
                        )
                    update_registered_session(session, pull_request=value)
                    invalidate_session_cache()
                    return self._json({"ok": True, "pull_request": value})
                elif action == "model":
                    value = qs.get("model", [""])[0]
                    item = next(
                        item for item in managed_sessions() if item["name"] == session
                    )
                    if value not in switchable_models(item["tool"]):
                        return self._json({"error": "指定できないモデルです"}, 400)
                    if not item["session_id"]:
                        return self._json(
                            {"error": "resumeできる会話IDが見つかりません"}, 400
                        )
                    # /model <名前> の打ち込みはグローバルデフォルトまで書き換えてしまう
                    # （saved as your default for new sessions）ため、--model 付きの
                    # resume 再起動でセッション限定の切り替えにする。
                    new_session = self._restart_session(
                        session,
                        item,
                        bool(item.get("bypass")),
                        ["--model", value],
                    )
                    # ログに新しいモデルが現れるのは次の応答時なので、それまでの
                    # 表示用に送信時刻とセットで覚えておく。
                    tmux_run(
                        "set-option",
                        "-t",
                        new_session,
                        "@launcher_model",
                        f"{value} {time.time():.3f}",
                    )
                    tmux_run(
                        "set-option",
                        "-t",
                        new_session,
                        "@launcher_restore_model",
                        value,
                    )
                    update_registered_session(new_session, model=value)
                    return self._json(
                        {
                            "ok": True,
                            "model": model_label(value, item["tool"]),
                            "session": new_session,
                        }
                    )
                elif action == "answer":
                    text = qs.get("text", [""])[0].strip()
                    if text:
                        if len(text) > 20000:
                            return self._json(
                                {"error": "入力が長すぎます（20000文字まで）"}, 400
                            )
                        if (
                            parse_custom_answer_screen(
                                capture_session(session).splitlines()
                            )
                            is None
                        ):
                            return self._json(
                                {"error": "自由入力待ちではありません"}, 409
                            )
                        send_custom_answer_text(session, text)
                        return self._json({"ok": True})
                    # 複数選択の質問は "1,3" のようにカンマ区切りで届く。
                    number = qs.get("number", [""])[0]
                    if not re.fullmatch(r"[1-9yn]|[1-9](,[1-9])*", number):
                        return self._json({"error": "選択番号が不正です"}, 400)
                    # メニュー版の TUI は数字/文字キーで即確定する。プレーン版
                    # （Select with numbers [1-N] / Enter y/n:）は Enter が
                    # 要るので、
                    # プロンプトが残っていたら追送する。
                    result = tmux_run("send-keys", "-t", session, number)
                    if result.returncode != 0:
                        raise RuntimeError(
                            result.stderr.strip() or "キーを送信できませんでした"
                        )
                    time.sleep(0.5)
                    screen = capture_session(session)
                    if (
                        "Select with numbers [" in screen
                        or "Enter selection [" in screen
                        or "Enter selections" in screen
                        or "Enter y/n" in screen
                        or "enter to submit" in screen.lower()
                        or (
                            "enter continue" in screen.lower()
                            and parse_codex_question_screen(screen) is not None
                        )
                    ):
                        tmux_run("send-keys", "-t", session, "Enter")
                elif action == "key":
                    key = qs.get("key", [""])[0]
                    if key not in {
                        "Enter",
                        "Escape",
                        "C-c",
                        "Up",
                        "Down",
                        "Left",
                        "Right",
                    }:
                        return self._json({"error": "許可されていないキーです"}, 400)
                    result = tmux_run("send-keys", "-t", session, key)
                    if result.returncode != 0:
                        raise RuntimeError(
                            result.stderr.strip() or "キーを送信できませんでした"
                        )
                elif action == "kill":
                    items = managed_sessions()
                    item = next(item for item in items if item["name"] == session)
                    mode = qs.get("worktree", ["auto"])[0]
                    if mode not in {"auto", "force", "keep"}:
                        return self._json({"error": "worktree の指定が不正です"}, 400)
                    try:
                        worktree_removed = terminate_session(session, item["cwd"], mode)
                    except DirtyWorktreeError as exc:
                        return self._json(
                            {
                                "error": str(exc),
                                "dirty_worktree": True,
                                "path": exc.path,
                                "changes": exc.changes[:20],
                                "change_count": len(exc.changes),
                            },
                            409,
                        )
                    return self._json(
                        {
                            "ok": True,
                            "worktree_removed": worktree_removed,
                        }
                    )
                elif action == "handoff":
                    item = next(
                        item for item in managed_sessions() if item["name"] == session
                    )
                    new_session = self._handoff_session(session, item)
                    return self._json({"ok": True, "session": new_session})
                else:
                    item = next(
                        item for item in managed_sessions() if item["name"] == session
                    )
                    if not item["session_id"] or item["tool"] not in TOOLS:
                        return self._json(
                            {"error": "resumeできる会話IDが見つかりません"}, 400
                        )
                    # 指定がなければ元の権限モードのまま resume する
                    bypass = item.get("bypass") or qs.get("bypass", ["0"])[0] == "1"
                    new_session = self._restart_session(session, item, bypass)
                    return self._json({"ok": True, "session": new_session})
                return self._json({"ok": True})
            except Exception as exc:
                return self._json({"error": str(exc)}, 500)
        if self.path == "/launch":
            return self._launch(
                qs.get("dir", [""])[0],
                qs.get("model", ["default"])[0],
                qs.get("tool", ["claude"])[0],
                qs.get("prompt", [""])[0],
                qs.get("bypass", ["0"])[0],
                qs.get("resume", [""])[0],
                qs.get("pull_request", [""])[0],
                qs.get("github_kind", [""])[0],
                qs.get("github_target", [""])[0],
                qs.get("search", [""])[0],
            )
        self._page(render(language=self._language()), 404)

    def _receive_file(self, session, length):
        """添付ファイルを受け取り、保存先パスを返す。session が launch なら起動前の添付。"""
        if session != "launch" and not valid_session(session):
            return self._session_missing()
        if length > MAX_FILE_UPLOAD_BYTES:
            # 本文を読まずに返すので、同じ接続は使い回させない
            self.close_connection = True
            return self._json({"error": "ファイルは1GBまでです"}, 413)
        try:
            filename = urllib.parse.unquote(self.headers.get("X-Filename", ""))
            path = save_uploaded_file(self.rfile, filename, session, length)
            return self._json({"ok": True, "path": path})
        except ValueError as exc:
            self.close_connection = True
            return self._json({"error": str(exc)}, 400)
        except OSError as exc:
            self.close_connection = True
            return self._json({"error": f"ファイルを保存できませんでした: {exc}"}, 500)

    def _upload_file(self, url_path):
        """アップロード済みファイルをサムネイル/プレビュー用に配信する。"""
        inline_types = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".pdf": "application/pdf",
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".mov": "video/quicktime",
            ".webm": "video/webm",
        }
        # テキスト系はスクリプト実行され得ない text/plain 固定でインライン表示する
        text_types = {
            ".json",
            ".txt",
            ".md",
            ".log",
            ".csv",
            ".tsv",
            ".xml",
            ".yaml",
            ".yml",
            ".toml",
            ".ini",
            ".diff",
            ".patch",
        }
        rel = urllib.parse.unquote(url_path[len("/uploads/") :])
        path = os.path.realpath(os.path.join(UPLOAD_DIR, rel))
        if not path.startswith(UPLOAD_DIR + "/") or not os.path.isfile(path):
            return self._json({"error": "ファイルが見つかりません"}, 404)
        extension = os.path.splitext(path)[1].lower()
        attachment = False
        content_type = inline_types.get(extension)
        if not content_type:
            if extension in text_types:
                content_type = "text/plain; charset=utf-8"
            else:
                content_type = "application/octet-stream"
                attachment = True
        try:
            size = os.path.getsize(path)
        except OSError:
            return self._json({"error": "ファイルを読み込めませんでした"}, 500)
        # 動画の再生（特に iOS Safari）は Range リクエストが前提なので部分配信する
        start, end = 0, size - 1
        partial = False
        range_header = self.headers.get("Range", "") if self.headers else ""
        range_match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if range_match and size and any(range_match.groups()):
            first, last = range_match.groups()
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            else:
                start = max(size - int(last), 0)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            partial = True
        try:
            source = open(path, "rb")
        except OSError:
            return self._json({"error": "ファイルを読み込めませんでした"}, 500)
        with source:
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if attachment:
                quoted = urllib.parse.quote(os.path.basename(path))
                self.send_header(
                    "Content-Disposition", f"attachment; filename*=UTF-8''{quoted}"
                )
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            source.seek(start)
            remaining = end - start + 1
            try:
                while remaining > 0:
                    chunk = source.read(min(UPLOAD_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                # 動画のシークで再生側が接続を切るのは通常動作
                pass

    def _local_image(self, path):
        """会話内の Markdown で参照されたローカル画像をインライン配信する。"""
        try:
            resolved, content_type = find_local_image(path)
            with open(resolved, "rb") as source:
                data = source.read()
        except (FileNotFoundError, OSError):
            return self._json({"error": "画像が見つかりません"}, 404)
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        keep_temp_image(resolved, data)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _restart_session(self, session, item, bypass, extra_args=()):
        """セッションを終了し、同じ会話を resume で立ち上げ直して新セッション名を返す。"""
        tmux_run("send-keys", "-t", session, "C-c")
        time.sleep(0.2)
        result = tmux_run("kill-session", "-t", session)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "終了できませんでした")
        cmd = [*TOOLS[item["tool"]], item["cwd"]]
        cmd += (
            ["--resume", item["session_id"]]
            if item["tool"] == "claude"
            else ["resume", item["session_id"]]
        )
        cmd += list(extra_args)
        restore_model = argv_model(extra_args) or item.get("restore_model", "")
        if restore_model and restore_model != "default" and not argv_model(extra_args):
            cmd += ["--model", restore_model]
        if bypass:
            cmd += BYPASS_FLAGS[item["tool"]]
        resumed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
            env={**os.environ},
        )
        if resumed.returncode != 0:
            detail = (resumed.stderr or resumed.stdout or "").strip()
            raise RuntimeError(detail or "resumeに失敗しました")
        new_session = launcher_session_name(resumed.stdout)
        if not new_session:
            raise RuntimeError("再起動したセッション名を取得できませんでした")
        set_session_metadata(
            new_session,
            item["summary"],
            item["session_id"],
            bypass,
            item.get("note", ""),
            bool(item.get("pinned")),
            item.get("pull_request", ""),
            session_position(item),
            restore_model,
            thread_history=item.get("thread_history") or (),
            github_item=item.get("github_item"),
        )
        forget_registered_session(session)
        upsert_registered_session(
            {
                **item,
                "name": new_session,
                "bypass": bypass,
                "restore_model": restore_model,
            }
        )
        invalidate_session_cache()
        return new_session

    def _handoff_session(self, session, item):
        """会話記録を渡して、同じ cwd で反対側のツールを起動する。"""
        target = "codex" if item["tool"] == "claude" else "claude"
        handoff_path = save_handoff(item)
        prompt = (
            f"{item['tool']} からこのセッションを引き継いでください。"
            f"まず引き継ぎ資料 `{handoff_path}` を読み、現在の作業ツリーと git status を確認してください。"
            "会話中の依頼、決定事項、未完了作業を把握してから、その続きに着手してください。"
            "不明点は推測せず、必要な場合だけユーザーへ確認してください。"
        )
        cmd = [*TOOLS[target], item["cwd"]]
        if item.get("bypass"):
            cmd += BYPASS_FLAGS[target]
        cmd.append(prompt)
        started_at = time.time()
        launched = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
            env={**os.environ},
        )
        if launched.returncode != 0:
            detail = (launched.stderr or launched.stdout or "").strip()
            raise RuntimeError(detail or f"{target} の起動に失敗しました")
        new_session = launcher_session_name(launched.stdout)
        if not new_session:
            raise RuntimeError("引き継ぎ先のセッション名を取得できませんでした")
        session_id = wait_for_new_session_id(target, item["cwd"], started_at)
        set_session_metadata(
            new_session,
            item.get("summary") or prompt,
            session_id,
            bool(item.get("bypass")),
            item.get("note", ""),
            bool(item.get("pinned")),
            item.get("pull_request", ""),
            session_position(item),
            github_item=item.get("github_item"),
        )
        result = tmux_run("kill-session", "-t", session)
        if result.returncode != 0:
            tmux_run("kill-session", "-t", new_session)
            raise RuntimeError(
                result.stderr.strip() or "引き継ぎ元を終了できませんでした"
            )
        forget_registered_session(session)
        upsert_registered_session(
            {
                **item,
                "name": new_session,
                "tool": target,
                "session_id": session_id,
                "summary": item.get("summary") or prompt,
                "restore_model": "",
                "model": "",
            }
        )
        invalidate_session_cache()
        return new_session

    def _launch(
        self,
        raw_dir: str,
        model: str = "default",
        tool: str = "claude",
        prompt: str = "",
        bypass: str = "0",
        resume: str = "",
        pull_request: str = "",
        github_kind: str = "",
        github_target: str = "",
        search: str = "",
    ):
        language = self._language()

        def launch_page(error):
            message = (
                f'<div class="msg err">❌ '
                f"{html.escape(translate_error(error, language))}</div>"
            )
            return self._page(render(message, "new", language))

        path, err = validate_dir(raw_dir)
        if err and resume:
            # 終了時に消したIssue / PR用worktreeは、同じ場所へ作り直して再開する
            path, err = restore_and_validate_dir(raw_dir)
        if err:
            return launch_page(err)
        if tool not in TOOLS:
            return launch_page("不正なツール指定です")
        if model not in {v for v, _ in models_for_tool(tool)}:
            return launch_page("不正なモデル指定です")
        if bypass not in {"0", "1"}:
            return launch_page("不正な権限指定です")
        resume_log = ""
        if resume:
            if not re.fullmatch(r"[0-9a-f-]{36}", resume):
                return launch_page("再開する会話の指定が不正です")
            resume_log = conversation_log_path(tool, path, resume)
            if not resume_log:
                # 会話途中で cwd を移動すると、一覧が送った cwd と
                # JSONLの保存先が食い違うことがある。IDで横断検索する。
                resume_log = find_log_by_id(tool, resume)
            if not resume_log:
                return launch_page("再開する会話が見つかりません")
            if tool == "claude":
                # ログが保持する最新 cwd で再開する。記録があるIssue / PR用
                # worktreeは作り直し、それ以外の消えた場所には起動しない。
                resume_cwd = claude_session_cwd(resume_log)
                if resume_cwd and os.path.realpath(resume_cwd) != path:
                    path, err = validate_dir(resume_cwd)
                    if err:
                        path, err = restore_and_validate_dir(resume_cwd)
                    if err:
                        return launch_page(
                            f"会話の作業ディレクトリを使用できません: {err}"
                        )
        skip_permissions = bypass == "1"
        try:
            pull_request = normalize_pr_selector(pull_request)
        except ValueError as exc:
            return launch_page(str(exc))
        if pull_request:
            # レビュー起動では対象PRを別途書き出すため、通常起動用の入力欄は引き継がない。
            prompt = ""
            # PRのheadをチェックアウトした専用worktreeで起動し、
            # レビュー画面の差分がPRの変更内容と一致するようにする。
            try:
                path = pull_request_worktree(pull_request_target(pull_request))
            except (LookupError, RuntimeError, ValueError) as exc:
                return launch_page(str(exc))
        github_item = resume_github_item(path, resume) if resume else {}
        if github_target:
            if resume or pull_request:
                return launch_page("Issue / PR指定は新規の通常起動でのみ使用できます")
            try:
                target = github_work_item_target(path, github_kind, github_target)
                path = github_work_item_worktree(target)
                github_item = github_item_metadata(target)
            except FileNotFoundError:
                return launch_page("ghまたはgit CLIが見つかりません")
            except subprocess.TimeoutExpired:
                return launch_page("GitHubまたはGitの処理がタイムアウトしました")
            except (LookupError, RuntimeError, ValueError) as exc:
                return launch_page(str(exc))
            target_instruction = (
                "以下の GitHub Issue に対応してください。"
                if target["kind"] == "issue"
                else "以下の GitHub Pull Request に対応してください。"
            )
            target_prompt = (
                f"{translate(target_instruction, language)}\n{target['url']}"
            )
            prompt = target_prompt + (
                f"\n\n{translate('追加の指示:', language)}\n{prompt.strip()}"
                if prompt.strip()
                else ""
            )
        prompt = prompt.strip()
        if len(prompt) > 8000:
            return launch_page("プロンプトが長すぎます（8000文字まで）")
        search = search.strip()[:200]
        launch_lock = RESUME_LAUNCH_LOCK if resume else contextlib.nullcontext()
        with launch_lock:
            if resume:
                # 既に開いている会話は二重に resume せず、そのセッションへ移動する。
                running = live_conversation_session(tool, resume)
                if running:
                    return self._redirect(
                        "/terminal?session=" + urllib.parse.quote(running)
                    )
            cmd = [*TOOLS[tool], path]
            if resume:
                cmd += ["--resume", resume] if tool == "claude" else ["resume", resume]
            if model != "default":
                cmd += ["--model", model]
            if skip_permissions:
                cmd += BYPASS_FLAGS[tool]
            if prompt:
                cmd.append(prompt)
            started_at = time.time()
            try:
                r = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ},
                )
            except subprocess.TimeoutExpired:
                return launch_page("タイムアウトしました")
            if r.returncode == 0:
                session_name = launcher_session_name(r.stdout)
                if resume:
                    # 再開時は会話IDが分かっているので探索せず、元の要約を引き継ぐ
                    summary = log_meta(resume_log, tool).get("summary", "")
                    set_session_metadata(
                        session_name,
                        summary,
                        resume,
                        skip_permissions,
                        pull_request=pull_request,
                        model=model,
                        github_item=github_item,
                    )
                    session_id = resume
                else:
                    session_id = wait_for_new_session_id(tool, path, started_at)
                    set_session_metadata(
                        session_name,
                        prompt,
                        session_id,
                        skip_permissions,
                        pull_request=pull_request,
                        model=model,
                        github_item=github_item,
                    )
                if session_name:
                    upsert_registered_session(
                        {
                            "name": session_name,
                            "tool": tool,
                            "cwd": path,
                            "session_id": session_id,
                            "summary": summary if resume else prompt,
                            "note": "",
                            "position": "normal",
                            "pull_request": pull_request,
                            "github_item": github_item,
                            "bypass": skip_permissions,
                            "restore_model": model,
                        }
                    )
                    invalidate_session_cache()
                    return self._redirect(
                        "/terminal?session="
                        + urllib.parse.quote(session_name)
                        + ("&review=1" if pull_request else "")
                        + ("&search=" + urllib.parse.quote(search) if search else "")
                    )
                detail = translate(
                    "起動したセッション名を取得できませんでした", language
                )
            else:
                detail = (r.stderr or r.stdout or "").strip()
            return launch_page(f"失敗: {detail}")

    def log_message(self, fmt, *args):
        pass  # launchd のログを汚さない


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Agent Deck — AI コーディング CLI の Web ランチャー & セッションマネージャ"
    )
    parser.add_argument(
        "--port",
        type=int,
        help="待ち受けポート（省略時: AGENT_DECK_PORT か設定ファイルの port、既定 8787）",
    )
    cli_args = parser.parse_args()
    if cli_args.port:
        PORT = cli_args.port
    os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
    try:
        registered = register_live_sessions_for_restore()
        if registered:
            print(
                f"[registry] 起動中の{registered}件を復元対象として保存しました",
                file=sys.stderr,
                flush=True,
            )
        restore_report = restore_registered_sessions()
    except Exception as exc:
        # 復元データの問題でWeb UIそのものが起動不能にならないようにする。
        restore_report = {"restored": [], "failed": []}
        print(f"[restore] 復元処理に失敗しました: {exc}", file=sys.stderr, flush=True)
    if restore_report["restored"]:
        print(
            f"[restore] {len(restore_report['restored'])}件のセッションを復元しました",
            file=sys.stderr,
            flush=True,
        )
    for failure in restore_report["failed"]:
        print(
            f"[restore] {failure['name']}: {failure['error']}",
            file=sys.stderr,
            flush=True,
        )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
