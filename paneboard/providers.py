"""One capability table for the agent CLIs Paneboard can recognise as terminals.

Standard library only; pure data. `external_terminals` derives its agent entries from
this table. Matching is on the exact normalised process image name (see
`external_terminals.normalize_proc_name`), never on substrings or prefixes, and never
on command-line arguments.

Fields:
  key            stable id
  label          shown in the UI
  commands       exact lowercase process image names, without `.exe`
  kind           always "agent"
  transcriptRoots  informational: where the CLI keeps transcripts (may be empty)
  canResume / canSteer  informational capability flags
  skillsDir      informational: the CLI's skills folder (may be empty)
  weak           optional; the name could be an ordinary executable, so the process
                 is listed only when it runs inside a shell tab (not under an editor,
                 browser or node/python helper alone)
"""

PROVIDERS = (
    # Transcript readers exist for Claude Code, Codex and agy; the rest are terminal detection only.
    {"key": "claude", "label": "Claude Code", "commands": ("claude",), "kind": "agent",
     "transcriptRoots": ("~/.claude/projects",), "canResume": True, "canSteer": True,
     "skillsDir": "~/.claude/skills"},
    {"key": "codex", "label": "Codex", "commands": ("codex",), "kind": "agent",
     "transcriptRoots": ("~/.codex/sessions",), "canResume": True, "canSteer": True,
     "skillsDir": ""},
    {"key": "gemini", "label": "Gemini CLI", "commands": ("gemini",), "kind": "agent",
     "transcriptRoots": ("~/.gemini/tmp",), "canResume": False, "canSteer": True,
     "skillsDir": ""},
    {"key": "agy", "label": "agy", "commands": ("agy",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": True, "skillsDir": ""},
    # Detection only.
    {"key": "copilot", "label": "GitHub Copilot CLI", "commands": ("copilot",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": ""},
    {"key": "opencode", "label": "OpenCode", "commands": ("opencode",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": ""},
    {"key": "kiro", "label": "Kiro", "commands": ("kiro-cli",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": ""},
    {"key": "qwen", "label": "Qwen Code", "commands": ("qwen",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": ""},
    {"key": "droid", "label": "Factory Droid", "commands": ("droid",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": "", "weak": True},
    {"key": "amp", "label": "Amp", "commands": ("amp",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": "", "weak": True},
    {"key": "grok", "label": "Grok", "commands": ("grok",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": ""},
    {"key": "cursor-agent", "label": "Cursor Agent", "commands": ("cursor-agent",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": ""},
    {"key": "kimi", "label": "Kimi", "commands": ("kimi",), "kind": "agent",
     "transcriptRoots": (), "canResume": False, "canSteer": False, "skillsDir": "", "weak": True},
)


def agent_commands():
    """Return {command: (label, 'agent')} for every provider command."""
    return {cmd: (p["label"], p["kind"]) for p in PROVIDERS for cmd in p["commands"]}


def weak_commands():
    """Return the frozenset of commands whose provider is flagged weak."""
    return frozenset(cmd for p in PROVIDERS if p.get("weak") for cmd in p["commands"])
