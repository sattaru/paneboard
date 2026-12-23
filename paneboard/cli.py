"""Command line: `paneboard [--host H] [--port N] [--config PATH] [--data-dir PATH]`, `paneboard doctor`, `paneboard wrap`, `paneboard shell-hook`, `--version`.

Options are applied through the same environment variables the server already reads (PANEBOARD_PORT,
PANEBOARD_CONFIG, PANEBOARD_DATA_DIR), so `paneboard` and `python serve.py` share one code path.
The server stays loopback-only: --host accepts 127.0.0.1 or localhost and nothing else.
"""
import argparse
import os
import platform
import re
import shutil
import sys

from . import __version__

LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
SHELL_HOOK_CHOICES = ("pwsh", "powershell", "zsh", "bash")
_HOME_ANY = re.compile(r"\A(?:[A-Za-z]:)?[\\/](?:Users|home)[\\/][^\\/]+", re.I)
_TOP_VALUE_OPTS = frozenset(("--host", "--port", "--config", "--data-dir"))


def _mask(p):
    """Show a path with the home folder replaced by ~ (doctor output must not print the user name)."""
    if not p:
        return p
    p = str(p)
    home = os.path.expanduser("~")
    for h in (home, home.replace("\\", "/")):
        if h and p.lower().startswith(h.lower()):
            return "~" + p[len(h):]
    return _HOME_ANY.sub("~", p)  # any other user folder (C:\Users\x, /home/x, /Users/x) loses the user name too


def _parser():
    ap = argparse.ArgumentParser(prog="paneboard", description="Paneboard: a local, loopback-only dashboard.")
    ap.add_argument("--version", action="version", version="paneboard %s" % __version__)
    ap.add_argument("--host", choices=LOOPBACK_HOSTS, help="loopback address to bind (default from config, else 127.0.0.1)")
    ap.add_argument("--port", type=int, help="port to listen on (default from config, else 8765)")
    ap.add_argument("--config", metavar="PATH", help="config file (same as PANEBOARD_CONFIG)")
    ap.add_argument("--data-dir", metavar="PATH", help="data folder (same as PANEBOARD_DATA_DIR)")
    ap.add_argument("command", nargs="?", choices=("serve", "doctor", "wrap", "shell-hook"), default="serve",
                    help="serve (default), doctor (environment report), wrap (mirror a CLI), or shell-hook (print shell profile snippet)")
    return ap


def _shell_hook_parser():
    sp = argparse.ArgumentParser(
        prog="paneboard shell-hook",
        description="Print a copy-pasteable shell profile snippet to mirror CLIs or auto-wrap new shells (read-only; never edits files).",
    )
    sp.add_argument("--shell", choices=SHELL_HOOK_CHOICES, default=None,
                    help="target shell (default: pwsh on Windows, zsh on macOS, bash on Linux)")
    return sp


def _wrap_parser():
    wp = argparse.ArgumentParser(
        prog="paneboard wrap",
        description="Run a CLI in your terminal while mirroring it live into local Paneboard.",
    )
    wp.add_argument("--label", metavar="NAME", help="session label shown in Paneboard (default: command basename)")
    wp.add_argument("--no-bridge", action="store_true", help="run the command directly without connecting to Paneboard")
    wp.add_argument("cmd", nargs=argparse.REMAINDER, metavar="[--] CMD [ARGS...]",
                    help="command and arguments to wrap")
    return wp


def _find_subcommand_index(argv, names):
    """Return `(index, name)` of the first positional subcommand matching `names` in `argv`, or `(None, None)`."""
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            return None, None
        if tok in _TOP_VALUE_OPTS:
            i += 2
            continue
        if any(tok.startswith(opt + "=") for opt in _TOP_VALUE_OPTS):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return (i, tok) if tok in names else (None, None)
    return None, None


def _find_wrap_index(argv):
    """Return index of the `wrap` subcommand positional token in `argv`, or None."""
    idx, _ = _find_subcommand_index(argv, ("wrap",))
    return idx


def parse_args(argv=None):
    """Parse CLI arguments while keeping `paneboard wrap <cmd...>` and `paneboard shell-hook` flags isolated."""
    raw = list(sys.argv[1:] if argv is None else argv)
    sub_idx, sub_name = _find_subcommand_index(raw, ("wrap", "shell-hook"))
    if sub_name == "wrap":
        args = _parser().parse_args(raw[:sub_idx] + ["wrap"])
        wp = _wrap_parser()
        wargs = wp.parse_args(raw[sub_idx + 1:])
        cmd = list(wargs.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            wp.error("missing command to wrap (usage: paneboard wrap [--label NAME] [--no-bridge] [--] <cmd> [args...])")
        args.label = wargs.label
        args.no_bridge = wargs.no_bridge
        args.wrap_cmd = cmd
        args.shell = None
        return args
    if sub_name == "shell-hook":
        args = _parser().parse_args(raw[:sub_idx] + ["shell-hook"])
        sargs = _shell_hook_parser().parse_args(raw[sub_idx + 1:])
        args.label = None
        args.no_bridge = False
        args.wrap_cmd = []
        args.shell = sargs.shell
        return args
    args = _parser().parse_args(raw)
    args.label = None
    args.no_bridge = False
    args.wrap_cmd = []
    args.shell = None
    return args


def _apply_env(args):
    if args.port is not None:
        if not 0 < args.port < 65536:
            raise SystemExit("paneboard: --port must be between 1 and 65535")
        os.environ["PANEBOARD_PORT"] = str(args.port)
    if args.config:
        os.environ["PANEBOARD_CONFIG"] = os.path.abspath(os.path.expanduser(args.config))
    if args.data_dir:
        os.environ["PANEBOARD_DATA_DIR"] = os.path.abspath(os.path.expanduser(args.data_dir))


def _pty_support_line():
    if sys.platform.startswith("win"):
        from . import wrap  # noqa: PLC0415
        if wrap.has_winpty():
            return "pty support: pywinpty installed"
        return 'pty support: pywinpty not installed (optional: pip install "paneboard[pty]")'
    try:
        import pty as _pty  # noqa: F401, PLC0415
        return "pty support: stdlib pty"
    except ImportError:
        return "pty support: unavailable"


def doctor(out=None, host=None):
    """Print facts only: versions, which files and folders are used, what is detected. No secrets, no file contents."""
    from . import config  # noqa: PLC0415

    out = out or sys.stdout
    cfg = config.load()
    cands = config.data_dir_candidates(cfg)
    data_dir, source = cands[0]
    lines = [
        "paneboard %s" % __version__,
        "python %s (%s)" % (platform.python_version(), sys.platform),
        "config file: %s" % (_mask(cfg.source) if cfg.source else "none (defaults)"),
    ]
    if cfg.problem:
        lines.append("config problem: %s" % cfg.problem)
    lines.append("data dir: %s (from %s; %s)" % (_mask(data_dir), source, "exists" if os.path.isdir(data_dir) else "created on first start"))
    lines.append("bind: %s:%s (loopback only)" % (host or cfg.host, config.env("PORT") or cfg.port))
    lines.append("sources: claude sessions %s, agy %s, obsidian %s, git repos %d" % (
        "found" if os.path.isdir(cfg.claude_root) else "not found",
        "found" if os.path.isdir(cfg.agy_root) else "not found",
        "configured" if cfg.obsidian_vault else "not configured", len(cfg.git_repos)))
    term_on = (str(os.environ.get("PANEBOARD_TERMINALS", "")).strip().lower() in ("1", "true", "on", "yes")
               or cfg.terminals.get("enabled") is True)
    lines.append("managed terminals: %s" % ("enabled" if term_on else "disabled (default)"))
    lines.append(_pty_support_line())
    lines.append("wrap command: available")
    found = [name for name, binary in (("Claude Code", "claude"), ("Codex", "codex"), ("Gemini CLI", "gemini"), ("agy", "agy"))
             if shutil.which(binary)]  # PATH lookup only; nothing is executed
    lines.append("agent CLIs on PATH: %s" % (", ".join(found) if found else "none"))
    for ln in lines:
        print(ln, file=out)
    return 0


def default_shell_for_platform(plat=None):
    """Auto-detect default shell for `paneboard shell-hook`: pwsh on Windows, zsh on macOS, bash on Linux."""
    p = sys.platform if plat is None else str(plat)
    if p.startswith("win"):
        return "pwsh"
    if p == "darwin":
        return "zsh"
    return "bash"


def render_shell_hook(shell=None):
    """Return a clean, copy-pasteable shell profile snippet. Read-only: never modifies user files."""
    chosen = shell or default_shell_for_platform()
    if chosen not in SHELL_HOOK_CHOICES:
        raise ValueError("unsupported shell: %r" % (chosen,))
    if chosen in ("pwsh", "powershell"):
        title = "PowerShell 7" if chosen == "pwsh" else "Windows PowerShell"
        return "\n".join([
            "# Paneboard shell hook for %s ($PROFILE)" % title,
            "# Read-only output: copy the option you want into your profile (open with: notepad $PROFILE).",
            '# For live ConPTY mirroring on Windows, install once: pip install "paneboard[pty]"',
            "",
            "# Option A: Wrap agent CLIs only (falls back transparently when Paneboard is offline)",
            "function claude { paneboard wrap claude @args }",
            "function agy    { paneboard wrap agy @args }",
            "function codex  { paneboard wrap codex @args }",
            "function gemini { paneboard wrap gemini @args }",
            "",
            "# Option B: Auto-wrap every new %s window (guarded by PANEBOARD_WRAPPED)" % title,
            "if (-not $env:PANEBOARD_WRAPPED) { paneboard wrap %s; exit }" % chosen,
        ])
    profile = "~/.zshrc" if chosen == "zsh" else "~/.bashrc"
    return "\n".join([
        "# Paneboard shell hook for %s (%s)" % (chosen, profile),
        "# Read-only output: copy the option you want into %s. Uses Python stdlib pty (no extra install)." % profile,
        "",
        "# Option A: Wrap agent CLIs only (falls back transparently when Paneboard is offline)",
        'claude() { paneboard wrap -- claude "$@"; }',
        'agy()    { paneboard wrap -- agy "$@"; }',
        'codex()  { paneboard wrap -- codex "$@"; }',
        'gemini() { paneboard wrap -- gemini "$@"; }',
        "",
        "# Option B: Auto-wrap every new %s window (guarded by PANEBOARD_WRAPPED)" % chosen,
        '[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap %s' % chosen,
    ])


def shell_hook(shell=None, out=None):
    """Print copy-pasteable profile snippets for `paneboard shell-hook`. Never mutates files."""
    print(render_shell_hook(shell=shell), file=out or sys.stdout)
    return 0


def _patch_loopback_bind(server_mod):
    """Avoid slow reverse-DNS (socket.getfqdn) stalls on macOS when binding loopback."""
    cls = getattr(server_mod, "DockServer", None)
    if cls is None or "server_bind" in cls.__dict__:
        return
    import socketserver  # noqa: PLC0415

    def _server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    cls.server_bind = _server_bind


def main(argv=None):
    args = parse_args(argv)
    _apply_env(args)
    if args.command == "doctor":
        return doctor(host=args.host)
    if args.command == "shell-hook":
        return shell_hook(shell=args.shell)
    if args.command == "wrap":
        from . import wrap  # noqa: PLC0415
        return wrap.wrap_command(args.wrap_cmd, label=args.label, no_bridge=args.no_bridge)
    from . import server  # noqa: PLC0415  (reads the environment at import time)

    if args.host:
        server.HOST = args.host
    _patch_loopback_bind(server)
    server.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
