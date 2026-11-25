"""Tests du hook de contexte (plugins/scripts/context-hook.py).

Le bloc « Recent Activity » s'ecrit dans CLAUDE.local.md (jamais dans CLAUDE.md) ;
un ancien bloc est retire de CLAUDE.md. Aucun acces a une base, aucun reseau :
la source des entrees est simulee, tout se passe dans un dossier temporaire.
Le script teste peut etre remplace par la variable CONTEXT_HOOK_PATH (mutants).
"""

import asyncio
import builtins
import importlib.util
import json
import os
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

DEFAULT_HOOK = Path(__file__).resolve().parent.parent / "plugins" / "scripts" / "context-hook.py"
HOOK_PATH = Path(os.environ.get("CONTEXT_HOOK_PATH", DEFAULT_HOOK))
HOOKS_JSON = Path(__file__).resolve().parent.parent / "plugins" / "hooks" / "hooks.json"

NEW = "claude-memory-local-context"
OLD = "mcp-claude-mem-local-context"


def fake_memories(n=2):
    return [
        {
            "id": f"abcdef01-0000-0000-0000-00000000000{i}",
            "summary": f"entree numero {i}",
            "category": "decision",
            "created_at": datetime(2026, 11, 25, 10, i),
            "importance_score": 0.5,
            "content_length": 400,
        }
        for i in range(n)
    ]


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    home = root / "home"
    proj = home / "proj"
    proj.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PG_PASSWORD", "x")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(proj))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(root / "gitconfig-vide"))
    # ni .env reel, ni base, ni reseau
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)

    def no_net(*a, **k):
        raise AssertionError("acces reseau interdit dans ces tests")

    monkeypatch.setattr(socket.socket, "connect", no_net)
    return type("Sandbox", (), {"root": root, "home": home, "proj": proj})()


def load_hook():
    name = f"context_hook_under_test_{id(object())}"
    spec = importlib.util.spec_from_file_location(name, HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)

    import asyncpg

    async def no_db(*a, **k):
        raise AssertionError("connexion a la base interdite dans ces tests")

    asyncpg.connect = no_db
    return mod


@pytest.fixture
def hook(sandbox, monkeypatch):
    mod = load_hook()
    state = {"memories": fake_memories()}

    async def fake_get(project_path):
        return state["memories"]

    monkeypatch.setattr(mod, "get_memories_for_project", fake_get)
    mod._state = state
    return mod


def run_hook(hook, sandbox, capsys, action="session-start", monkeypatch=None):
    """Lance main() ; verifie au passage qu'aucune ecriture ne sort de la sandbox."""
    writes = []
    real_open = builtins.open
    real_makedirs = os.makedirs

    def spy_open(file, mode="r", *a, **k):
        if any(c in mode for c in "wax+") and isinstance(file, (str, bytes, os.PathLike)):
            writes.append(os.path.realpath(file))
        return real_open(file, mode, *a, **k)

    def spy_makedirs(name, *a, **k):
        writes.append(os.path.realpath(name))
        return real_makedirs(name, *a, **k)

    builtins.open = spy_open
    os.makedirs = spy_makedirs
    old_argv = sys.argv
    sys.argv = ["context-hook.py", action]
    try:
        asyncio.run(hook.main())
    finally:
        builtins.open = real_open
        os.makedirs = real_makedirs
        sys.argv = old_argv
    for w in writes:
        assert w.startswith(str(sandbox.root)), f"ecriture hors du dossier temporaire : {w}"
    out = capsys.readouterr().out
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def block(tag, body="corps"):
    return f"<{tag}>\n# Recent Activity\n\n{body}\n</{tag}>"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def init_repo_with_claude_md(proj, content: bytes):
    git(proj, "init", "-q")
    (proj / "CLAUDE.md").write_bytes(content)
    git(proj, "add", "CLAUDE.md")
    git(proj, "commit", "-q", "-m", "init")


def old_hook_append(path: Path, tag: str):
    """Reproduit a l'identique l'ecriture de l'ancienne version (CLAUDE.md)."""
    text = path.read_text(encoding="utf-8")
    path.write_text(text.rstrip() + "\n\n" + block(tag) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- point 1


def test_bloc_ecrit_dans_claude_local_md_pas_dans_claude_md(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.md").write_bytes(b"# Projet\n")
    res = run_hook(hook, sandbox, capsys)
    local = (sandbox.proj / "CLAUDE.local.md").read_text(encoding="utf-8")
    assert local.startswith(f"<{NEW}>\n")
    assert local.rstrip("\n").endswith(f"</{NEW}>")
    assert f"<{OLD}>" not in local
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == b"# Projet\n"
    assert res[-1]["status"] == "updated" and res[-1]["memories_count"] == 2


def test_texte_existant_conserve_a_l_octet_pres_bloc_en_pied(hook, sandbox, capsys):
    prefix = b"# Notes \xc3\xa0 la main\n\n  ligne avec espaces  \n\n"
    (sandbox.proj / "CLAUDE.local.md").write_bytes(prefix)
    run_hook(hook, sandbox, capsys)
    data = (sandbox.proj / "CLAUDE.local.md").read_bytes()
    assert data.startswith(prefix)
    tail = data[len(prefix):].decode()
    assert tail.startswith(f"<{NEW}>") and tail.endswith(f"</{NEW}>\n")


def test_fichier_sans_saut_de_ligne_final(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.local.md").write_bytes(b"sans fin")
    run_hook(hook, sandbox, capsys)
    data = (sandbox.proj / "CLAUDE.local.md").read_bytes()
    assert data.startswith(b"sans fin\n")
    assert data.decode().count(f"<{NEW}>") == 1


def test_fins_de_ligne_crlf_conservees(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.local.md").write_bytes(b"a\r\nb\r\n")
    run_hook(hook, sandbox, capsys)
    data = (sandbox.proj / "CLAUDE.local.md").read_bytes()
    assert data.startswith(b"a\r\nb\r\n")
    assert b"\n" not in data.replace(b"\r\n", b"")  # aucun LF seul introduit


def test_bloc_deja_present_remplace_sans_doublon_et_stable(hook, sandbox, capsys):
    path = sandbox.proj / "CLAUDE.local.md"
    path.write_bytes(b"debut\n\n" + block(NEW, "perime").encode() + b"\n")
    run_hook(hook, sandbox, capsys)
    first = path.read_bytes()
    assert first.decode().count(f"<{NEW}>") == 1 and b"perime" not in first
    assert first.startswith(b"debut\n\n")
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    run_hook(hook, sandbox, capsys)
    assert path.read_bytes() == first
    assert path.stat().st_mtime_ns == 1_000_000_000  # rien reecrit si identique


def test_bloc_au_milieu_remplace_texte_apres_conserve(hook, sandbox, capsys):
    path = sandbox.proj / "CLAUDE.local.md"
    path.write_bytes(b"avant\n\n" + block(NEW, "perime").encode() + b"\n\napres\n")
    run_hook(hook, sandbox, capsys)
    data = path.read_bytes()
    assert data.startswith(b"avant\n\n<" + NEW.encode())
    assert data.endswith(b"</" + NEW.encode() + b">\n\napres\n")
    assert data.decode().count(f"<{NEW}>") == 1


# ---------------------------------------------------------------- point 2


def test_exclusion_git_une_seule_fois_sans_toucher_gitignore(hook, sandbox, capsys):
    git(sandbox.proj, "init", "-q")
    (sandbox.proj / ".gitignore").write_bytes(b"venv/\n")
    exclude = sandbox.proj / ".git" / "info" / "exclude"
    before = exclude.read_bytes() if exclude.exists() else b""
    run_hook(hook, sandbox, capsys)
    run_hook(hook, sandbox, capsys)
    lines = exclude.read_text().splitlines()
    assert lines.count("CLAUDE.local.md") == 1
    assert exclude.read_bytes().startswith(before)
    assert (sandbox.proj / ".gitignore").read_bytes() == b"venv/\n"
    assert git(sandbox.proj, "status", "--short").strip() == "?? .gitignore"


def test_repertoire_sans_git_aucun_dossier_git_cree(hook, sandbox, capsys):
    run_hook(hook, sandbox, capsys)
    assert (sandbox.proj / "CLAUDE.local.md").exists()
    assert not (sandbox.proj / ".git").exists()


# ---------------------------------------------------------------- point 3


@pytest.mark.parametrize("tag", [OLD, NEW])
def test_migration_retour_a_head_a_l_octet_pres(hook, sandbox, capsys, tag):
    init_repo_with_claude_md(sandbox.proj, b"# Constitution\n\nregle 1\n\nderniere ligne\n")
    old_hook_append(sandbox.proj / "CLAUDE.md", tag)
    assert git(sandbox.proj, "status", "--short").strip() == "M CLAUDE.md"
    run_hook(hook, sandbox, capsys)
    assert git(sandbox.proj, "status", "--short").strip() == "?? CLAUDE.local.md" or \
        git(sandbox.proj, "status", "--short").strip() == ""
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == b"# Constitution\n\nregle 1\n\nderniere ligne\n"
    git(sandbox.proj, "diff", "--exit-code", "--", "CLAUDE.md")


def test_migration_les_deux_balises_a_la_fois(hook, sandbox, capsys):
    init_repo_with_claude_md(sandbox.proj, b"# C\n\ntexte\n")
    old_hook_append(sandbox.proj / "CLAUDE.md", OLD)
    old_hook_append(sandbox.proj / "CLAUDE.md", NEW)
    run_hook(hook, sandbox, capsys)
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == b"# C\n\ntexte\n"
    assert git(sandbox.proj, "status", "--short").strip() in ("", "?? CLAUDE.local.md")


@pytest.mark.parametrize("head", [b"# C\n\ntexte", b"# C\n\ntexte\n\n\n", b"# C\n"])
def test_migration_fin_de_fichier_exacte(hook, sandbox, capsys, head):
    init_repo_with_claude_md(sandbox.proj, head)
    old_hook_append(sandbox.proj / "CLAUDE.md", OLD)
    run_hook(hook, sandbox, capsys)
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == head
    assert git(sandbox.proj, "diff", "--stat", "--", "CLAUDE.md").strip() == ""


def test_migration_sans_depot_git_fin_de_fichier_standard(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.md").write_bytes(b"# C\n\ntexte\n")
    old_hook_append(sandbox.proj / "CLAUDE.md", OLD)
    run_hook(hook, sandbox, capsys)
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == b"# C\n\ntexte\n"


def test_migration_bloc_au_milieu_texte_apres_conserve(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.md").write_bytes(
        b"A\n\n" + block(OLD).encode() + b"\n\nB\n\n" + block(NEW).encode() + b"\n\nC\n"
    )
    run_hook(hook, sandbox, capsys)
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == b"A\n\nB\n\nC\n"


def test_migration_texte_hors_balises_jamais_touche(hook, sandbox, capsys):
    content = "# Télé → café\r\n  indent  \r\n\r\n".encode()
    (sandbox.proj / "CLAUDE.md").write_bytes(content + block(OLD).encode() + b"\n")
    run_hook(hook, sandbox, capsys)
    data = (sandbox.proj / "CLAUDE.md").read_bytes()
    assert data.startswith(content.rstrip(b"\r\n")) and b"<" + OLD.encode() not in data


def test_claude_md_sans_bloc_jamais_reecrit(hook, sandbox, capsys):
    path = sandbox.proj / "CLAUDE.md"
    path.write_bytes(b"# C\n\ntexte sans bloc")
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    run_hook(hook, sandbox, capsys)
    assert path.read_bytes() == b"# C\n\ntexte sans bloc"
    assert path.stat().st_mtime_ns == 1_000_000_000


def test_migration_meme_sans_entrees(hook, sandbox, capsys):
    path = sandbox.proj / "CLAUDE.md"
    path.write_bytes(b"# C\n\n" + block(OLD).encode() + b"\n")
    hook._state["memories"] = []
    res = run_hook(hook, sandbox, capsys)
    assert res[-1]["status"] == "no_memories"
    assert path.read_bytes() == b"# C\n"
    assert not (sandbox.proj / "CLAUDE.local.md").exists()


# ---------------------------------------------------------------- point 4


def test_claude_md_jamais_cree(hook, sandbox, capsys):
    run_hook(hook, sandbox, capsys)
    assert not (sandbox.proj / "CLAUDE.md").exists()
    assert (sandbox.proj / "CLAUDE.local.md").exists()


def test_claude_md_jamais_complete(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.md").write_bytes(b"# Projet\n")
    for action in ("session-start", "post-tool", "stop"):
        run_hook(hook, sandbox, capsys, action)
    assert (sandbox.proj / "CLAUDE.md").read_bytes() == b"# Projet\n"


# ---------------------------------------------------------------- point 5


@pytest.mark.parametrize("action", ["session-start", "post-tool", "stop"])
def test_contrat_de_sortie_des_modes(hook, sandbox, capsys, action):
    res = run_hook(hook, sandbox, capsys, action)
    assert res[-1] == {"directory": str(sandbox.proj), "memories_count": 2, "status": "updated"}


def test_action_inconnue_sortie_en_erreur(hook, sandbox, capsys):
    with pytest.raises(SystemExit) as exc:
        run_hook(hook, sandbox, capsys, "nimporte")
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["type"] == "usage"


def test_echec_d_ecriture_silencieux(hook, sandbox, capsys):
    (sandbox.proj / "CLAUDE.local.md").mkdir()  # ecriture impossible
    res = run_hook(hook, sandbox, capsys)  # ne doit pas lever
    assert res[-1]["status"] == "error"
    assert not (sandbox.proj / "CLAUDE.md").exists()


def test_chemin_hors_zones_autorisees_refuse(hook, sandbox, capsys, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/usr")
    res = run_hook(hook, sandbox, capsys)
    assert res[-1]["status"] == "error"


# ---------------------------------------------------------------- point 6


def test_hooks_json_appelle_la_version_suivie():
    data = json.loads(HOOKS_JSON.read_text())
    cmds = [h["command"] for ev in data["hooks"].values() for g in ev for h in g["hooks"]]
    ctx = [c for c in cmds if "context-hook.py" in c]
    assert len(ctx) == 3 and all("/plugins/scripts/context-hook.py" in c for c in ctx)


# ---------------------------------------------------------------- nombre d'entrees


class _FakeConn:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    async def close(self):
        pass


def _query_with_limit(sandbox, monkeypatch, value):
    """Lance la vraie requete sur une connexion simulee ; rend (sql, args)."""
    import asyncpg

    mod = load_hook()
    conn = _FakeConn()

    async def fake_connect(*a, **k):
        return conn

    monkeypatch.setattr(asyncpg, "connect", fake_connect)
    if value is None:
        monkeypatch.delenv("CLAUDE_MEMORY_CONTEXT_LIMIT", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_MEMORY_CONTEXT_LIMIT", value)
    asyncio.run(mod.get_memories_for_project(str(sandbox.proj)))
    assert len(conn.calls) == 1
    return conn.calls[0]


def _limit_arg(call):
    sql, args = call
    assert "LIMIT $3" in sql and "LIMIT 7" not in sql and "LIMIT 30" not in sql  # jamais en texte
    assert len(args) == 3 and type(args[2]) is int
    return args[2]


def test_limite_par_defaut_7(sandbox, monkeypatch):
    assert _limit_arg(_query_with_limit(sandbox, monkeypatch, None)) == 7


@pytest.mark.parametrize("value,expected", [("1", 1), ("12", 12), ("30", 30), ("50", 50)])
def test_limite_variable_valide(sandbox, monkeypatch, value, expected):
    assert _limit_arg(_query_with_limit(sandbox, monkeypatch, value)) == expected


@pytest.mark.parametrize("value", ["abc", "", "   ", "7.5", "1e2", "0x10", "12; DROP TABLE memories", "7 OR 1=1"])
def test_limite_variable_invalide_retombe_sur_7(sandbox, monkeypatch, value):
    assert _limit_arg(_query_with_limit(sandbox, monkeypatch, value)) == 7


@pytest.mark.parametrize("value", ["0", "-1", "-30", "51", "100", "99999999999999999999"])
def test_limite_hors_bornes_retombe_sur_7(sandbox, monkeypatch, value):
    assert _limit_arg(_query_with_limit(sandbox, monkeypatch, value)) == 7
