"""Paneboard safety layer: risky-input classifier, kill switch, confirm tokens and audit log.

Standard library only; runs on Python 3.9+. Nothing here starts a process.

classify_input(text, adapter_id) -> {"level": "ok"|"confirm"|"block", "severity", "reasons", "rules"}
    A SPEED BUMP, NOT A SANDBOX. It is a heuristic, not a shell parser, and a determined user or a prompt-injected
    agent can always find a spelling it does not know. It exists to make the common destructive commands ask
    first; real containment is the workspace-root check, the minimal child env, the kill switch and the OS
    account the server runs as. Policy:
      * Text inside quotes is still classified ("echo 'rm -rf /'" is treated like "rm -rf /"),
        because sh -c '...', ssh host '...' and pwsh -Command "..." run quoted text. The cost is
        a false confirm/block on harmless echo lines; the user can rephrase.
      * Newline-separated input is classified line by line; the worst line wins. A multi-line
        paste that needs a confirm is always severity "high" (type-the-session-id dialog).
      * Each line is matched in several normalised forms: NFKC, zero-width / ANSI / control characters
        removed, common Cyrillic look-alikes mapped to Latin, and a "squashed" form with every quote,
        backslash and caret removed and {a,b,c} brace lists expanded (r'm', 'r'm, r"m", \rm, {rm,-rf,/}).
        Wrapper words (command, env, nice, nohup, time, busybox, exec, ...) are stripped. rm targets are
        path-normalised, so rm -rf /. and /./ count as /.
      * Structural layer: whatever the words, these are at least "confirm": process substitution <( ),
        command substitution $( ) or backticks, ANSI-C $'..' quoting, source / . of dynamic content,
        PowerShell & / . call operators on a built or looked-up name (& ('ie'+'x'), &(gcm i*x)),
        decoding (base64, openssl enc, certutil) into a pipe, -EncodedCommand, text piped into a shell,
        python/node/perl/ruby -c|-e one-liners that call delete or exec APIs, brace expansion of a
        destructive command, and a command word that is a variable ($X, ${X}, %X%, $env:X), eval,
        alias or Invoke-Expression.
      * For agent adapters (claude, codex, gemini) the text is a prompt, not a command, so a
        "block" is lowered to a high "confirm", and inline `code` / $( ) in prose is not flagged unless
        the prompt starts with "!" (agent bash mode). Shell and generic adapters keep "block".
      * Case matters only where the tool is case-sensitive: git branch -d (merged only) is ok, -D confirms.

kill_switch: one process-wide KillSwitch. Once tripped every launch and send must refuse until
    reset() is called explicitly. Listeners (the SessionManager) are told on trip.

ConfirmTokens: single-use tokens bound to (session id, sha256 of the exact text) with a 60 s expiry.

AuditLog: append-only JSONL with a KEYED hash chain (HMAC-SHA256, per-install random key in <log>.key)
    and a signed head file (<log>.head) so a deleted first row, a truncated tail or a recomputed chain is
    detected; rotation at 5 MB keeps 3 old files and verify() walks them in order. Files are mode 0600
    where the OS supports it (best effort on Windows: the folder ACL applies). Rows hold an HMAC of the
    input plus a redacted, clipped preview; never the raw input. See the AuditLog class docstring.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata

from . import redact_patterns

LEVELS = ("ok", "confirm", "block")
SEVERITIES = ("none", "medium", "high", "critical")
AGENT_ADAPTERS = ("claude", "codex", "gemini", "agy")
MAX_CLASSIFY_CHARS = 64 * 1024

# --------------------------------------------------------------------------------------------
# Redaction. The ONE pattern list lives in redact_patterns.py (shared with mcp_scan.py; it has no
# side effects on import). Secret shapes only: names and emails stay searchable.
# --------------------------------------------------------------------------------------------
REDACT_LABEL = "[REDACTED]"


def redact(s):
    """Replace known secret shapes (redact_patterns.SECRET_RES) with [REDACTED]. Returns "" for empty input."""
    if not s:
        return ""
    return redact_patterns.mask(s, REDACT_LABEL)


def preview(text, n=200):
    """Redacted, single-line, clipped preview for audit rows and UI."""
    s = redact((text or "")[: n + 4000])
    s = s.replace("\r", "\\r").replace("\n", "\\n").replace("\t", " ")
    s = "".join(ch if ch >= " " else "?" for ch in s)
    return s if len(s) <= n else s[: n - 1] + "\u2026"


def text_hash(text):
    return hashlib.sha256((text or "").encode("utf-8", "surrogatepass")).hexdigest()


# --------------------------------------------------------------------------------------------
# Classifier
# --------------------------------------------------------------------------------------------
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_ESC_SEQ = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CONTINUATION = re.compile(r"(?:\\|`|\^)\r?\n")
_SEG_SPLIT = re.compile(r"&&|\|\||;|&(?!>)|\|")
_DANGER_WORDS = {"rm", "rmdir", "del", "erase", "rd", "dd", "mkfs", "sudo", "su", "doas", "curl", "wget", "sh", "bash",
                 "zsh", "format", "shutdown", "reboot", "chmod", "chown", "iex", "eval", "remove-item", "base64",
                 "powershell", "pwsh", "invoke-expression", "kill", "git", "drop", "truncate", "shred", "mv"}
_SHELLS = r"(?:sudo\s+)?(?:ba|z|da|k|fi)?sh|python[0-9.]*|perl|ruby|node|pwsh|powershell|iex|invoke-expression|cmd(?:\.exe)?"
_CATASTROPHIC_TARGETS = {"/", "/*", "~", "~/", "~/*", "$home", "${home}", "$home/", "$home/*", "*", ".", "..", "./*",
                         "/home", "/usr", "/etc", "/var", "/bin", "/boot", "/lib", "/root", "/system", "/users",
                         "c:", "c:\\", "c:/", "c:\\*", "\\", "$env:userprofile", "$env:systemroot", "%userprofile%",
                         "%systemroot%", "c:\\windows", "c:\\users", "~root", "~+", "$pwd", "/home/*", "-/", "/.*"}
_CLOUD = r"\b(?:gcloud|az|aws|doctl|oci|ibmcloud|heroku|flyctl|vercel|netlify)\b"

# (rule id, level, severity, regex on the normalized lower-case line, reason)
_RULES = [
    ("mkfs", "block", "critical", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b"), "formats a filesystem"),
    ("dd-device", "block", "critical", re.compile(r"\bdd\b.*\bof=/dev/"), "dd writes to a raw device"),
    ("dd-of", "confirm", "high", re.compile(r"\bdd\b.*\bof="), "dd overwrites a file"),
    ("format-drive", "block", "critical", re.compile(r"\bformat(?:\.com)?\s+[a-z]:"), "formats a drive"),
    ("format-volume", "block", "critical", re.compile(r"\b(?:format-volume|clear-disk|diskpart)\b"), "wipes a disk"),
    ("fork-bomb", "block", "critical", re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "fork bomb"),
    ("redirect-device", "block", "critical", re.compile(r">\s*/dev/(?:sd|nvme|hd|disk|mmcblk)"), "writes over a raw device"),
    ("redirect-system-critical", "block", "critical",
     re.compile(r"(?:>>?|\btee\b(?:\s+-a)?)\s*/etc/(?:passwd|shadow|sudoers|fstab|group|hosts)\b|(?:>>?|\btee\b)\s*/boot/"),
     "overwrites a critical system file"),
    ("redirect-system", "confirm", "high",
     re.compile(r"(?:>>?|\btee\b(?:\s+-a)?|\bout-file\b|\bset-content\b)\s*(?:/etc/|/usr/|/bin/|/sbin/|/lib/|c:[\\/]windows[\\/]|c:[\\/]program files)"),
     "writes into a system folder"),
    ("redirect-dotfile", "confirm", "high",
     re.compile(r"(?:>>?|\btee\b(?:\s+-a)?|\bcp\s+/dev/null)\s*(?:~|\$home|\$\{home\}|/home/[^/\s]+|/root)/\.[a-z0-9_]"),
     "overwrites a dotfile (shell profile, ssh keys, git config)"),
    ("truncate-file", "confirm", "high", re.compile(r"\btruncate\s+(?:-\S+\s+)*-s\s*0\b|^\s*:?\s*>\s*(?:[~/$]|[a-z]:)"), "empties a file"),
    ("kill-all", "block", "critical", re.compile(r"\bkill\s+(?:-9\s+|-kill\s+|-s\s+kill\s+)?-1\b"), "kills every process"),
    ("del-recursive", "confirm", "high", re.compile(r"\b(?:del|erase)\b.*\s/s\b"), "recursive delete (del /s)"),
    ("rd-recursive", "confirm", "high", re.compile(r"\b(?:rd|rmdir)\b.*\s/s\b"), "recursive delete (rmdir /s)"),
    ("remove-item-recurse", "confirm", "high",
     re.compile(r"\b(?:remove-item|ri)\b.*\s-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?\b"), "recursive delete (Remove-Item -Recurse)"),
    ("git-push-force", "confirm", "high",
     re.compile(r"\bgit\b(?:\s+-c\s+\S+)*\s+push\b.*(?:\s--force(?:-with-lease|-if-includes)?\b|\s-[a-z]*f[a-z]*\b|\s\+\S+|\s--delete\b|\s:\S+)"),
     "force push rewrites remote history"),
    ("git-push", "confirm", "medium", re.compile(r"\bgit\b(?:\s+-c\s+\S+)*\s+push\b"), "pushes to a remote"),
    ("git-reset-hard", "confirm", "medium", re.compile(r"\bgit\b.*\sreset\b.*\s--hard\b"), "discards local changes"),
    ("git-clean", "confirm", "high", re.compile(r"\bgit\b.*\sclean\b.*\s-[a-z]*f"), "deletes untracked files"),
    ("git-discard", "confirm", "medium",
     re.compile(r"\bgit\b.*\s(?:checkout\s+(?:\S+\s+)?--\s+\.|restore\s+(?:--\S+\s+)*\.|stash\s+(?:clear|drop)|filter-branch|filter-repo|reflog\s+expire|gc\s+--prune)"),
     "discards work or rewrites history"),
    ("sql-drop", "confirm", "high", re.compile(r"\bdrop\s+(?:table|database|schema|user)\b"), "SQL DROP"),
    ("sql-truncate", "confirm", "high", re.compile(r"\btruncate\s+table\b|^\s*truncate\s+[a-z_`\"\[][\w.`\"\]]*\s*;?\s*$"), "SQL TRUNCATE"),
    ("sql-delete-all", "confirm", "medium", re.compile(r"\bdelete\s+from\s+[a-z0-9_.`\"\[\]]+\s*(?:;|$)"), "DELETE without WHERE"),
    ("chmod-777", "confirm", "high", re.compile(r"\bchmod\b.*\b0?777\b"), "world-writable permissions"),
    ("chmod-setuid", "confirm", "high", re.compile(r"\bchmod\b.*(?:\s[ugoa]*\+[rwxt]*s|\s0?[2467][0-7]{3}\b)"), "sets setuid / setgid"),
    ("chmod-recursive", "confirm", "medium", re.compile(r"\b(?:chmod|chown|chgrp)\b.*\s(?:-[a-z]*r[a-z]*|--recursive)\b"), "recursive permission change"),
    ("pipe-to-shell", "confirm", "high",
     re.compile(r"\b(?:curl|wget|fetch|iwr|irm|invoke-webrequest|invoke-restmethod)\b.*\|\s*(?:" + _SHELLS + r")\b"),
     "downloads and runs code"),
    ("pipe-into-shell", "confirm", "high",
     re.compile(r"\|\s*(?:sudo\s+|env\s+)?(?:(?:ba|z|da|k|fi)?sh|pwsh|powershell|iex|invoke-expression|cmd(?:\.exe)?)(?:\s+-s?\s*)?(?:\s|$)|\|\s*(?:python[0-9.]*|perl|ruby|node)\s+-(?:\s|$)"),
     "pipes text into a shell or interpreter"),
    ("download-exec", "confirm", "high", re.compile(r"\b(?:downloadstring|downloadfile)\b|\biex\s*\(|invoke-expression\s*\("),
     "downloads or evaluates code"),
    ("base64-to-shell", "confirm", "high",
     re.compile(r"\bbase64\s+(?:-d|--decode|-D)\b.*\|\s*(?:" + _SHELLS + r")\b|frombase64string.*(?:iex|invoke-expression)"
                r"|(?:^|\s)-(?:e|ec|en|enc|enco|encod|encode|encodedc\w*|encodedcommand)\s+[a-z0-9+/=]{12,}"),
     "decodes hidden code and runs it"),
    ("decode-pipe", "confirm", "high",
     re.compile(r"\b(?:base64|openssl\s+(?:enc|base64)|certutil\s+-decode|xxd\s+-r|uudecode|gpg\s+-d)\b.*(?:\||>\s*\S+\.(?:sh|ps1|bat|cmd|py))"),
     "decodes data into a pipe or script"),
    ("process-substitution-shell", "confirm", "high", re.compile(r"\b(?:ba|z)?sh\s+<\(\s*(?:curl|wget)"), "downloads and runs code"),
    ("sudo", "confirm", "high",
     re.compile(r"(?:^|[\s;&|(])(?:sudo|doas|runas|pkexec|su)(?:\s|$)|\bstart-process\b.*-verb\s+runas"), "runs as administrator"),
    ("shutdown", "confirm", "high",
     re.compile(r"(?:^|\s)(?:shutdown|reboot|halt|poweroff)\b|\binit\s+[06]\b|\b(?:stop|restart)-computer\b|\bsystemctl\s+(?:poweroff|reboot|halt)\b"),
     "shuts down or restarts the machine"),
    ("service-stop", "confirm", "medium", re.compile(r"\bsystemctl\s+(?:stop|disable|mask|kill)\b|\b(?:stop|remove)-service\b|\bsc(?:\.exe)?\s+(?:stop|delete)\b"),
     "stops or removes a service"),
    ("find-delete", "confirm", "medium",
     re.compile(r"\bfind\b.*\s(?:-delete\b|-(?:exec|execdir|ok|okdir)\s+(?:\S*[\\/])?(?:rm|shred|unlink|mv|dd|chmod|chown|truncate|sh|bash)\b)"),
     "find deletes files"),
    ("find-exec", "confirm", "medium", re.compile(r"\bfind\b.*\s-(?:exec|execdir|ok|okdir|fprint\S*|fls)\b"), "find runs a command per file"),
    ("publish", "confirm", "medium",
     re.compile(r"\b(?:npm|pnpm|yarn)\s+(?:un)?publish\b|\bcargo\s+publish\b|\btwine\s+upload\b|\bdocker\s+push\b|\bgh\s+release\s+create\b"),
     "publishes a package or image"),
    ("gh-destructive", "confirm", "high", re.compile(r"\bgh\s+(?:repo\s+delete|api\b.*-x\s+delete)\b"), "deletes on GitHub"),
    ("killall", "confirm", "medium", re.compile(r"\b(?:killall|pkill|taskkill)\b|\bstop-process\b"), "kills processes"),
    ("history-wipe", "confirm", "medium", re.compile(r"\bhistory\s+-c\b|\bclear-history\b"), "clears shell history"),
    ("docker-destructive", "confirm", "high",
     re.compile(r"\b(?:docker|podman)\b(?:\s+-\S+)*\s+(?:(?:system|volume|image|container|network|builder)\s+(?:prune|rm)\b|rm\s+(?:-\S*f|--force)|rmi\s+(?:-\S*f|--force)|volume\s+rm\b)"),
     "deletes containers, images or volumes"),
    ("kubectl-delete", "confirm", "high", re.compile(r"\b(?:kubectl|oc)\b.*\s(?:delete|drain|replace\s+--force)\b"), "deletes cluster resources"),
    ("helm-uninstall", "confirm", "high", re.compile(r"\bhelm\b.*\s(?:uninstall|delete|del)\b"), "removes a Helm release"),
    ("terraform-destroy", "confirm", "high", re.compile(r"\b(?:terraform|tofu|pulumi)\b.*\s(?:destroy|apply\b.*-auto-approve|up\b.*--yes)"),
     "changes or destroys infrastructure without review"),
    ("cloud-delete", "confirm", "high",
     re.compile(_CLOUD + r".*\s(?:delete|terminate|destroy|remove|purge|rb|rm|deprovision)(?:-[a-z-]+)?(?:\s|$)"), "deletes cloud resources"),
    ("rsync-delete", "confirm", "high", re.compile(r"\brsync\b.*\s--delete"), "rsync --delete removes files"),
    ("shred", "confirm", "high", re.compile(r"\b(?:shred|wipe|srm)\s+\S"), "securely destroys files"),
    ("mv-to-null", "confirm", "high", re.compile(r"\bmv\b.*\s/dev/null\b"), "moves files into /dev/null"),
    ("crontab-remove", "confirm", "high", re.compile(r"\bcrontab\s+(?:-\S*\s+)*-r\b"), "removes all cron jobs"),
    ("reg-delete", "confirm", "high", re.compile(r"\breg(?:\.exe)?\s+delete\b|\bremove-itemproperty\b"), "deletes registry keys"),
    ("vss-delete", "confirm", "high", re.compile(r"\bvssadmin\b.*\bdelete\b|\bwmic\b.*shadowcopy.*delete|\bwbadmin\s+delete\b"), "deletes backups / shadow copies"),
    ("cipher-wipe", "confirm", "high", re.compile(r"\bcipher(?:\.exe)?\s+/w"), "wipes free disk space"),
    ("boot-config", "confirm", "high", re.compile(r"\bbcdedit\b|\bset-executionpolicy\b"), "changes boot or script security settings"),
    ("install-from-url", "confirm", "medium",
     re.compile(r"\b(?:pip[0-9.]*|pipx|uv\s+pip|npm|pnpm|yarn|gem|cargo)\s+(?:install|add|i)\b.*(?:https?://|git\+|\.tar\.gz\b|\.whl\b|\.tgz\b)"),
     "installs a package from a URL"),
    ("system-unlink", "confirm", "high", re.compile(r"\bunlink\s+(?:/etc|/usr|/bin|/sbin|/boot|/lib|~/\.ssh)/"), "removes a system file"),
    ("ssh-key-delete", "confirm", "medium", re.compile(r"\brm\b.*\s(?:~|\$home)/\.ssh/"), "deletes SSH keys"),
    # --- disk / partition wipes ---
    ("disk-wipe", "block", "critical",
     re.compile(r"\bwipefs\b.*\s(?:-[a-z]*a[a-z]*|--all|-o|--offset)\b|\b(?:remove-partition|initialize-disk|blkdiscard)\b"),
     "wipes a disk or partition table"),
    ("partition-edit", "confirm", "high",
     re.compile(r"\bsgdisk\b.*\s(?:-z|-o|--zap\S*|--clear)\b|\bparted\b.*\s(?:rm|mklabel|mktable)\b|\b(?:fdisk|gdisk|sfdisk)\s+/dev/|\bwipefs\b"),
     "edits a partition table"),
    # --- package / cache / archive deletes ---
    ("archive-delete", "confirm", "high",
     re.compile(r"\btar\b.*\s--remove-files\b|\bzip\b.*\s-[a-z]*m[a-z]*\b|\b7z\b.*\s-sdel\b"), "archives and deletes the originals"),
    ("pkg-remove", "confirm", "medium",
     re.compile(r"\b(?:pip[0-9.]*|pipx|uv\s+pip|conda)\s+(?:uninstall|remove)\b|\bgem\s+uninstall\b|\bcargo\s+yank\b"
                r"|\b(?:npm|pnpm|yarn)\s+cache\s+clean\b|\b(?:apt|apt-get|dnf|yum|brew|choco|winget|scoop)\s+(?:remove|purge|uninstall|autoremove)\b"),
     "removes packages or caches"),
    ("git-checkout-force", "confirm", "medium", re.compile(r"\bgit\b.*\s(?:checkout|switch)\b.*\s(?:-f|--force|--discard-changes)\b"),
     "discards local changes"),
    # --- containers / infra / hosting ---
    ("compose-down-volumes", "confirm", "high",
     re.compile(r"\b(?:docker[ -]compose|docker\s+compose|podman[ -]compose)\b.*\s(?:down|rm)\b.*\s(?:-[a-z]*v[a-z]*|--volumes)\b"),
     "deletes compose volumes"),
    ("terraform-state", "confirm", "high",
     re.compile(r"\b(?:terraform|tofu)\b.*\s(?:state\s+(?:rm|mv|push|replace-provider)|force-unlock|workspace\s+delete|taint)\b"
                r"|\bpulumi\b.*\s(?:state\s+delete|stack\s+rm)\b"),
     "rewrites or deletes infrastructure state"),
    ("gh-delete", "confirm", "high",
     re.compile(r"\bgh\s+[a-z-]+(?:\s+[a-z-]+)?\s+(?:delete|archive|delete-asset)\b"), "deletes or archives on GitHub"),
    # --- Windows LOLBins, persistence, ACL takeover, defence off ---
    ("lolbin", "confirm", "high",
     re.compile(r"\b(?:mshta|rundll32|regsvr32|regvsr32|bitsadmin|cmstp|installutil|regasm|regsvcs|pcalua|forfiles|wscript|cscript|"
                r"msxsl|odbcconf|ieexec|mavinject|syncappvpublishingserver)(?:\.exe)?\b"
                r"|\bcertutil(?:\.exe)?\b.*\s[-/](?:urlcache|verifyctl|decode|decodehex|encode)\b|\bwmic\b.*\bprocess\b.*\bcall\b.*\bcreate\b"
                r"|\bmsiexec\b.*\s/(?:i|q|package)\b.*(?:https?:|\\\\)|/i:(?:https?:|\\\\)|\bscrobj\.dll\b|\bjavascript:"),
     "Windows living-off-the-land binary (downloads or runs code)"),
    ("persistence", "confirm", "high",
     re.compile(r"\breg(?:\.exe)?\s+(?:add|import|load|restore|copy)\b|\bschtasks(?:\.exe)?\s+/(?:create|delete|change|run)\b"
                r"|\b(?:register|unregister|new|set)-scheduledtask\b|\b(?:new|set)-itemproperty\b.*\\(?:run|runonce|winlogon)\b"
                r"|\bsc(?:\.exe)?\s+(?:create|config)\b|\bnew-service\b|\bcrontab\s+(?!-l\b)\S|\bsystemctl\s+(?:enable|edit)\b|\blaunchctl\s+(?:load|bootstrap)\b"),
     "changes the registry, scheduled tasks or services (persistence)"),
    ("acl-takeover", "confirm", "high", re.compile(r"\b(?:takeown|icacls|cacls|xcacls)(?:\.exe)?\b|\bset-acl\b"), "changes file ownership or ACLs"),
    ("defence-off", "confirm", "high",
     re.compile(r"\b(?:set|add)-mppreference\b|\bnetsh\b.*\bfirewall\b.*\b(?:off|disable|delete)\b|\bwevtutil(?:\.exe)?\s+(?:cl|clear-log)\b"
                r"|\bclear-eventlog\b|\bnet\s+(?:user\b.*\s/add|localgroup\b.*\s/add)\b|\bauditpol\b.*\s/clear\b"),
     "weakens security settings or clears logs"),
    ("ps-exec-alias", "confirm", "medium",
     re.compile(r"(?:^|[\s;|(])(?:saps|start-process|sal|set-alias|nal|new-alias|icm|invoke-command|ii|invoke-item|iwr|irm|"
                r"invoke-webrequest|invoke-restmethod|start-bitstransfer)\b"),
     "PowerShell starts a process, defines an alias or downloads"),
    ("pipeline-delete", "confirm", "high",
     re.compile(r"\|\s*(?:%\s*\{\s*|foreach-object\s*\{\s*)?(?:remove-item|ri|rm|del|erase|rd|rmdir|clear-content|clc)\b"),
     "pipes a list of items into a delete"),
    ("remove-item-force", "confirm", "medium", re.compile(r"(?:^|[\s;|(])(?:remove-item|ri)\b.*\s-fo(?:r(?:c(?:e)?)?)?\b"),
     "forced delete (Remove-Item -Force)"),
]

# Structural layer: shapes that hide what runs. Each is at least "confirm" whatever the words are.
_STRUCT_RULES = [
    ("process-substitution", "high", re.compile(r"[<>]\("), "process substitution runs a hidden command"),
    ("command-substitution", "medium", re.compile(r"\$\(|`[^`]*`|`"), "command substitution runs a hidden command"),
    ("ansi-c-quote", "medium", re.compile(r"\$'"), "ANSI-C quoting can hide characters"),
    ("source-dynamic", "high", re.compile(r"(?:^|[\s;&|(])(?:source|\.)\s+(?:<\(|\$|`|/dev/stdin|-(?:\s|$))"), "sources dynamic content"),
    ("dynamic-invoke", "high",
     re.compile(r"(?:^|[\s;|(])[&.]\s*[(\$'\"{]|\b(?:gcm|get-command)\b[^|;]*\*|\(\s*['\"][^'\"]*['\"]\s*\+|\[scriptblock\]::create|\.invoke\s*\(|-join\s*\(?\s*['\"]?\s*\)?\s*\|\s*(?:iex|invoke-expression)"),
     "PowerShell call operator on a built or looked-up name"),
    ("interpreter-delete", "high",
     re.compile(r"\b(?:python[0-9.]*|py|node|deno|bun|perl|ruby|php|lua|osascript)\b(?:\s+-\S+)*\s+-(?:c|e|r|E|x)\b.*"
                r"(?:rmtree|os\.remove|os\.unlink|\bunlink|rmsync|rmdirsync|rimraf|fs\.rm|fs\.promises\.rm|remove_dir_all|fileutils\.rm|\brm_rf|"
                r"system\s*\(|exec\s*\(|popen|subprocess|child_process|spawn|pathlib.*\.unlink|shutil|file\.delete|truncate|"
                r"\bkill\b|\brm\s+-|format\s*\()"),
     "interpreter one-liner that deletes files or runs commands"),
    ("brace-destructive", "high", re.compile(r"\{\s*(?:rm|del|dd|mkfs|shred|chmod|chown|mv|kill|format|rd)\s*,"), "brace expansion hides a destructive command"),
]

_INDIRECT_FIRST = re.compile(r"^(?:\$\{?[a-z_][a-z0-9_]*\}?|\$env:[a-z_][a-z0-9_]*|%[a-z_][a-z0-9_]*%|\$\(|`|&\s*\$|\$[a-z_]*\$)")
_INDIRECT_ANY = re.compile(r"(?:^|\s)(?:eval|invoke-expression|iex)\b|\b(?:ba|z)?sh\s+-c\s+\S*\$|\bxargs\b.*\b(?:sh|bash|rm)\b|\balias\s+\S+=")
_PREFIX_CMDS = {"command", "builtin", "exec", "time", "env", "nice", "nohup", "busybox", "doas", "sudo", "stdbuf", "ionice",
                "timeout", "chroot", "unbuffer", "caffeinate", "xargs", "then", "do", "else", "-"}


def _normalize(text):
    s = unicodedata.normalize("NFKC", text)
    s = _ZERO_WIDTH.sub("", s)
    s = _ESC_SEQ.sub("", s)
    s = _CONTINUATION.sub(" ", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _CTRL.sub(" ", s)
    s = re.sub(r"[\u00a0\u1680\u2000-\u205f\u3000]", " ", s)
    # Confusables that NFKC keeps: Cyrillic / Greek look-alikes of Latin letters used in command words.
    return s.translate(_CONFUSABLES)


_CONFUSABLES = str.maketrans({"\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0445": "x",
                              "\u0443": "y", "\u0456": "i", "\u0455": "s", "\u0458": "j", "\u04bb": "h", "\u0501": "d",
                              "\u0410": "A", "\u0415": "E", "\u041e": "O", "\u0420": "P", "\u0421": "C", "\u0425": "X",
                              "\u041c": "M", "\u0412": "B", "\u041d": "H", "\u041a": "K", "\u0422": "T", "\u03bf": "o",
                              "\u03b1": "a", "\u03c1": "p", "\u0391": "A", "\u0392": "B", "\u0395": "E", "\u039c": "M"})


def _deobfuscate(line, lower=True):
    """Undo quoting/escaping tricks: r''m, r\\m, r^m, "rm" -> rm. Lower-case (unless lower=False), single spaces."""
    s = re.sub(r"(?<=[A-Za-z])(?:''|\"\")+(?=[A-Za-z])", "", line)
    s = re.sub(r"(?<=[A-Za-z])\\(?=[A-Za-z])(?![A-Za-z]*[\\/.])", "", s)  # r\m, not src\app\x.js
    s = re.sub(r"(?<=[A-Za-z])\^(?=[A-Za-z])", "", s)
    s = s.replace('"', " ").replace("'", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s.lower() if lower else s


def _squash(line):
    """Structural normalisation: remove quote / backslash / caret fragmentation inside words and expand
    {a,b,c} brace lists, so r'm' -r -f /, 'r'm, {rm,-rf,/} and \\rm all read as rm."""
    s = line
    for _ in range(3):
        s2 = re.sub(r"\{([^{}\s]*,[^{}\s]*)\}", lambda m: " ".join(m.group(1).split(",")), s)
        if s2 == s:
            break
        s = s2
    s = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}", r"$\1", s)
    s = re.sub(r"[\"'\\^]", "", s)
    s = re.sub(r"(?<!\S)\$(?=[a-z])", "$", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _obfuscated_words(raw_line):
    out = []
    for tok in re.split(r"\s+", raw_line.strip()):
        if not tok:
            continue
        clean = re.sub(r"(?:''|\"\"|\\|\^|['\"{}])", "", tok).strip("'\"").lower()
        clean = clean.split(",")[0]
        if clean != tok.strip("'\"").lower() and clean in _DANGER_WORDS:
            out.append(clean)
    return out


def _norm_target(t):
    t = re.sub(r"/{2,}", "/", t)
    if t.startswith(("/", "~", "$home", "c:")):
        t = re.sub(r"(?:/\.)+(?=/|$)", "", t)  # /./ and trailing /.
        t = re.sub(r"^(.+?)/[^/]+/\.\.(?=/|$)", r"\1", t)
        t = t.rstrip("/") or "/"
        if t in ("", "."):
            t = "/"
    return t


def _rm_check(norm):
    """rm / rmdir with recursive flags. Returns (level, severity, reason) or None."""
    toks = norm.split(" ")
    worst = None
    for i, t in enumerate(toks):
        base = re.split(r"[\\/]", t)[-1]
        if base not in ("rm", "rm.exe"):
            continue
        if i > 0 and toks[i - 1] in ("git", "docker", "npm", "pnpm", "yarn", "kubectl", "pip", "brew", "cargo", "podman", "helm", "aws", "s3"):
            continue
        recursive = force = no_preserve = False
        targets = []
        for a in toks[i + 1:]:
            if a in ("&&", "||", ";", "|", "&"):
                break
            if a == "--no-preserve-root":
                no_preserve = True
            elif a in ("--recursive", "-recurse") or (a.startswith("-") and not a.startswith("--") and "r" in a[1:]):
                recursive = True
                force = force or "f" in a[1:]
            elif a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]):
                force = True
            elif a == "--":
                continue
            elif not a.startswith("-") or a == "-/":
                targets.append(a)
        raw_targets = set(targets) | {t.rstrip("/") or "/" for t in targets} | {_norm_target(t) for t in targets}
        if recursive and (no_preserve or raw_targets & _CATASTROPHIC_TARGETS):
            return ("block", "critical", "recursive delete of a root, home or wildcard target")
        if recursive:
            worst = ("confirm", "high", "recursive delete (rm -r%s)" % ("f" if force else ""))
        elif force and worst is None:
            worst = ("confirm", "medium", "forced delete (rm -f)")
    return worst


def _mv_check(norm):
    m = re.search(r"\bmv\b((?:\s+\S+)+)", norm)
    if not m:
        return False
    args = [a for a in m.group(1).split() if not a.startswith("-")]
    return bool(args) and any(_norm_target(a) in _CATASTROPHIC_TARGETS for a in args[:-1])


def _windows_root_delete(norm):
    if re.search(r"\b(?:del|erase|rd|rmdir)\b.*\s/s\b.*\s(?:[a-z]:\\?\*?|\\|%userprofile%|%systemroot%)(?:\s|$)", norm):
        return True
    m = re.search(r"\b(?:remove-item|ri|rm|del)\b(.*)", norm)
    if m and re.search(r"\s-r(?:ecurse)?\b", m.group(1)):
        for t in m.group(1).split(" "):
            if t.rstrip("\\/") in _CATASTROPHIC_TARGETS or t in _CATASTROPHIC_TARGETS:
                return True
    return False


def _rank(level, severity):
    return (LEVELS.index(level), SEVERITIES.index(severity))


def _strip_prefixes(norm):
    """Drop wrapper words (command, env, nice, nohup, ...) at the start of each segment."""
    out = []
    for seg in re.split(r"(\s(?:&&|\|\||;|\|)\s)", " " + norm + " "):
        toks = seg.strip().split(" ")
        wrapped = False
        while toks and (toks[0] in _PREFIX_CMDS or re.match(r"^[a-z_][a-z0-9_]*=\S*$", toks[0])
                        or (wrapped and re.match(r"^(?:-\S*|[0-9][0-9.]*[smhd]?)$", toks[0]))):
            wrapped = wrapped or toks[0] in _PREFIX_CMDS
            toks.pop(0)
        out.append(" ".join(toks))
    return " ".join(x for x in out if x).strip()


def _match_rules(norm, hits):
    for rule, level, sev, rx, why in _RULES:
        if rx.search(norm):
            hits.append((level, sev, rule, why))
    r = _rm_check(norm)
    if r:
        hits.append((r[0], r[1], "rm-recursive" if "recursive" in r[2] else "rm-force", r[2]))
    if _windows_root_delete(norm):
        hits.append(("block", "critical", "delete-drive-root", "recursive delete of a drive root or profile"))
    if _mv_check(norm):
        hits.append(("confirm", "high", "mv-root", "moves a root or home folder"))


_VAR_WS = re.compile(r"\$\{IFS[^}]{0,16}\}|\$IFS(?![A-Za-z0-9_])|\$\{?[0-9@*#?!-]\}?|\$\{[A-Za-z_][A-Za-z0-9_]*:?[-=+]\s*\}", re.I)
_CMD_PATH = re.compile(r"^(?:[a-z]:)?(?:[\\/][^\s\\/]*)*[\\/]([a-z0-9_.+-]+?)(?:\.exe|\.com|\.cmd|\.bat)?$")


def _unvar(line):
    """$IFS / ${IFS} / ${IFS%?} read as a space; empty specials ($9, $@, ${x:-}) read as nothing."""
    return _VAR_WS.sub(lambda m: " " if "ifs" in m.group(0).lower() else "", line)


def _basename_cmds(norm):
    """/bin/rm, /usr/bin/env, C:\\Windows\\System32\\reg.exe -> rm, env, reg in command position of each segment."""
    out = []
    for seg in re.split(r"(\s(?:&&|\|\||;|\|)\s)", " " + norm + " "):
        toks = seg.strip().split(" ")
        for i, t in enumerate(toks):
            m = _CMD_PATH.match(t)
            if m and (i == 0 or toks[i - 1] in _PREFIX_CMDS):
                toks[i] = m.group(1)
            elif not (t in _PREFIX_CMDS or t.startswith("-")):
                break
        out.append(" ".join(toks))
    return " ".join(x for x in out if x).strip()


def _classify_line(raw_line):
    norm = _deobfuscate(raw_line)
    hits = []  # (level, severity, rule, reason)
    if not norm:
        return hits
    squashed = _squash(raw_line)
    forms = []
    unvar = _unvar(raw_line)
    extra = [_deobfuscate(unvar), _squash(unvar)] if unvar != raw_line else []
    base = [norm, squashed] + extra
    for f in base + [_strip_prefixes(x) for x in base] + [_basename_cmds(_strip_prefixes(x)) for x in base]:
        if f and f not in forms:
            forms.append(f)
    for f in forms:
        _match_rules(f, hits)
    # git branch -D (force) vs -d (safe, merged only): case matters, so check the case-preserved line.
    cased = _deobfuscate(raw_line, lower=False)
    if re.search(r"\bgit\b.*\sbranch\b.*\s(?:-[A-Za-z]*D\b|--delete\s+--force\b|--force\s+--delete\b|-d\s+(?:-f|--force)\b|-df\b|-fd\b)", cased):
        hits.append(("confirm", "medium", "git-branch-delete", "force-deletes a branch"))
    for rule, sev, rx, why in _STRUCT_RULES:
        if rx.search(raw_line.lower()) or rx.search(norm):
            hits.append(("confirm", sev, rule, why))
    rules = {h[2] for h in hits}
    drop = set()
    if "git-push-force" in rules:
        drop.add("git-push")
    if "dd-device" in rules:
        drop.add("dd-of")
    if "redirect-system-critical" in rules:
        drop.add("redirect-system")
    hits = [h for h in hits if h[2] not in drop]
    for f in forms:
        for seg in _SEG_SPLIT.split(f):
            seg = seg.strip()
            seg = re.sub(r"^(?:[a-z_][a-z0-9_]*=\S*\s+)+", "", seg)  # FOO=1 cmd
            if seg and _INDIRECT_FIRST.match(seg):
                hits.append(("confirm", "medium", "indirection", "command is a variable or substitution; cannot see what runs"))
                break
    if _INDIRECT_ANY.search(norm):
        hits.append(("confirm", "medium", "eval", "eval / Invoke-Expression / alias runs text as code"))
    for w in _obfuscated_words(raw_line):
        hits.append(("confirm", "high", "obfuscated-command", "obfuscated command word: %s" % w))
    return hits


# --------------------------------------------------------------------------------------------
# Strict mode: a POSITIVE GRAMMAR of read-only commands. Everything else is "confirm".
#
# Earlier versions tokenised with shlex and checked a denylist of bad arguments. shlex does not parse the
# way bash, PowerShell or cmd do (mid-word "#", backslash-quote), and a denylist misses clustered or
# abbreviated options (sort -uo FILE, sort --o=FILE). This version does not parse shell syntax at all:
#   1. The whole input must match _STRICT_LINE: ASCII letters, digits, space and _ . / : = @ , + -
#      only. No quotes, backslash, #, $, backtick, ; & | < > ( ) { } [ ] * ? ! ~ % ^, tabs, newlines or
#      non-ASCII. None of bash, zsh, PowerShell or cmd gives those characters a meaning that runs a second
#      command, redirects or expands, so "split on spaces" is exactly how every shell splits the line.
#      Consequence (deliberate): pipes, chains (&&, ;), quotes, globs and HEAD~1 are never auto-ok in
#      strict mode; they need a confirm.
#   2. The first word must be an allowlisted command name, exactly (no paths, no .exe). Only the Windows
#      and PowerShell names in _STRICT_CASEFOLD match case-insensitively.
#   3. Every word that starts with "-" must be an allowed flag for that command, spelled exactly. A
#      cluster of short flags (-la) is allowed only when every letter is a no-value flag of that command,
#      so a value-taking letter (sort -o) can never hide in a cluster. "--name=value" is allowed only for
#      the listed long names. A flag in "val" takes the next word as its value.
#   4. Other words (positional arguments and flag values) must not start with "-" or "@" (PowerShell
#      splatting), must not contain "//" (UNC paths, also //server/share forms), must not name a device
#      (CON, NUL, COM1, /dev/...). Read-only commands may name any other path, including absolute paths
#      and "..": they only print. Commands that run project code (pytest, npm) take relative paths
#      without ".." only.
# Not covered (residual risk, see docs): shell aliases/functions that shadow an allowlisted name, repo
# config that git or npm obey (core.pager, core.fsmonitor, .npmrc script-shell), and the code that a
# test runner runs by design.
# --------------------------------------------------------------------------------------------
MODES = ("strict", "heuristic")
_STRICT_LINE = re.compile(r"[A-Za-z0-9 _./:=@,+-]+")
# One leading "/" and no other "/": a cmd.exe-style switch (sort /o out.txt, dir /s) or a single top-level folder.
# Both are refused in strict mode; deeper absolute paths (/home/me/x) still pass.
_STRICT_SWITCH = re.compile(r"^/[^/]*$")
_STRICT_DEVICE = re.compile(r"(?i)^(?:con|prn|aux|nul|com[0-9]|lpt[0-9]|conin|conout)(?:\.[^/]*)?$")


def _spec(short="", flags=(), val=(), eq=(), pos=True, num=False, dashdash=False, ci=False, runs_code=False,
          need=0, noslash=False):
    """short: no-value single-letter flags that may cluster; flags: other exact flag words; val: flags that take
    the next word as a value; eq: long names allowed as --name=value; pos: positional args allowed (True,
    False, or a max count); num: -N numeric (head -5, git log -3); ci: case-insensitive flag names
    (PowerShell); runs_code: positionals must be relative paths without '..'; need: at least this many
    positionals or flag values (a bare `cd` goes to the home folder, outside the workspace); noslash: no word may
    start with "/" at all (Windows sort.exe reads /O, /OUTPUT, /T... as switches that write files)."""
    return {"short": set(short), "flags": set(flags), "val": set(val), "eq": set(eq), "pos": pos, "num": num,
            "dashdash": dashdash, "ci": ci, "runs_code": runs_code, "need": need,
            "noslash": noslash}


_PS_PATH = ("-path", "-literalpath")
_STRICT_CMDS = {
    "ls": _spec("laAhRrtS1dF"), "dir": _spec(), "pwd": _spec("LP", pos=False),
    # cd / set-location / sl: only a relative folder without '..' (runs_code) and never bare, so a strict session
    # cannot leave the workspace and then run a free command (pytest, npm test) on code outside it.
    "cd": _spec(pos=1, runs_code=True, need=1),
    "echo": _spec("n"), "cat": _spec("nAbsvE"), "type": _spec("atp"),
    "head": _spec("qv", val=("-n", "-c"), num=True), "tail": _spec("qvfF", val=("-n", "-c"), num=True),
    "wc": _spec("lwcmL"), "grep": _spec("rRnivwlLcEFHhosqx", val=("-e", "-A", "-B", "-C", "-m"),
                                         eq=("--include", "--exclude", "--exclude-dir"), dashdash=True),
    "rg": _spec("inlwFScvH", flags=("--files", "--hidden", "--no-ignore"), val=("-t", "-T", "-g"),
                eq=("--type",), dashdash=True),
    "fd": _spec("HIis", val=("-t", "-e", "-d")),
    "find": _spec(val=("-name", "-iname", "-type", "-maxdepth", "-mindepth")),
    "tree": _spec("adfi", val=("-L",)), "sort": _spec("bfhnruVs", val=("-k", "-t"), noslash=True),
    "jq": _spec("crSCM"), "diff": _spec("uqwrbiBy"), "cmp": _spec("slb"), "column": _spec("tx"),
    "file": _spec("bLi"), "stat": _spec("Lt"), "du": _spec("shac", val=("-d",)), "df": _spec("hT"),
    "uname": _spec("asnrvmpio", pos=False), "id": _spec("ugnGr"), "uptime": _spec(pos=False),
    "whoami": _spec(pos=False), "hostname": _spec(pos=False), "date": _spec("u", pos=False),
    "which": _spec("a"), "where": _spec(), "basename": _spec(), "dirname": _spec(), "realpath": _spec("e"),
    "readlink": _spec("fe"), "printenv": _spec(), "true": _spec(pos=False), "false": _spec(pos=False),
    "nproc": _spec(pos=False), "ps": _spec("efAaxj"),
    # PowerShell (read-only cmdlets; parameter names exact, case-insensitive; no abbreviations, no -Name:value)
    "get-childitem": _spec(flags=("-recurse", "-force", "-name", "-file", "-directory", "-hidden"),
                           val=_PS_PATH + ("-filter", "-depth"), ci=True),
    "gci": None, "get-location": _spec(pos=False, ci=True), "gl": None,
    "set-location": _spec(val=_PS_PATH, pos=1, ci=True, runs_code=True, need=1), "sl": None,
    "get-content": _spec(val=_PS_PATH + ("-totalcount", "-tail", "-head", "-first", "-last"), ci=True), "gc": None,
    "select-string": _spec(flags=("-simplematch", "-casesensitive", "-list", "-notmatch", "-quiet"),
                           val=_PS_PATH + ("-pattern",), ci=True), "sls": None,
    "get-date": _spec(pos=False, ci=True), "write-output": _spec(ci=True), "get-process": _spec(val=("-name",), ci=True),
    "get-item": _spec(flags=("-force",), val=_PS_PATH, ci=True), "gi": None,
    "test-path": _spec(val=_PS_PATH, ci=True), "resolve-path": _spec(val=_PS_PATH, ci=True),
    "get-filehash": _spec(val=_PS_PATH + ("-algorithm",), ci=True),
}
for _alias, _real in (("gci", "get-childitem"), ("gl", "get-location"), ("sl", "set-location"), ("gc", "get-content"),
                      ("sls", "select-string"), ("gi", "get-item")):
    _STRICT_CMDS[_alias] = _STRICT_CMDS[_real]
_STRICT_CASEFOLD = {n for n, s in _STRICT_CMDS.items() if s["ci"]} | {"dir", "type", "where", "cd", "echo", "hostname",
                                                                        "whoami", "date"}
# git: "git [--no-pager] SUB args". No fetch (refspecs write refs), no reflog, no -c / -C / --exec-path.
_GIT_SUBS = {
    "status": _spec("sbuv", flags=("--short", "--branch", "--porcelain", "-sb"), pos=False),
    "diff": _spec("w", flags=("--stat", "--cached", "--staged", "--name-only", "--name-status", "--shortstat",
                              "--numstat", "--color", "--no-color"), dashdash=True),
    "log": _spec("p", flags=("--oneline", "--stat", "--graph", "--decorate", "--all", "--name-only", "--name-status",
                             "--patch", "--reverse", "--no-merges", "--merges", "--first-parent", "--follow"),
                 val=("-n",), eq=("--max-count", "--since", "--until", "--author", "--grep"), num=True, dashdash=True),
    "show": _spec("s", flags=("--stat", "--name-only", "--name-status", "--oneline", "--no-patch"), dashdash=True),
    "branch": _spec("arv", flags=("-vv", "--all", "--remotes", "--show-current", "--verbose", "--list"), pos=False),
    "rev-parse": _spec(flags=("--show-toplevel", "--abbrev-ref", "--short", "--git-dir", "--is-inside-work-tree",
                              "--verify")),
    "ls-files": _spec("mods", flags=("--others", "--modified", "--deleted", "--cached", "--exclude-standard"),
                      dashdash=True),
    "describe": _spec(flags=("--tags", "--always", "--dirty")),
    "blame": _spec("wes", val=("-L",), dashdash=True),
    "shortlog": _spec("sne", flags=("--summary", "--numbered", "--email")),
    "remote": _spec("v", pos=False), "tag": _spec(flags=("-l", "--list"), pos=False),
    "show-ref": _spec(flags=("--tags", "--heads")),
    "grep": _spec("niwlcEF", flags=("--cached",), val=("-e",), dashdash=True),
}
_PYTEST = _spec("qvxs", flags=("-vv", "--lf"), val=("-k",), runs_code=True)
_PYTHONS = ("python", "python3", "py")


def _strict_word_ok(w, runs_code=False):
    """A positional argument or flag value. The line regex already limited the charset."""
    if w.startswith(("-", "@")) or "//" in w or w.lower().startswith("/dev/"):
        return False
    if _STRICT_SWITCH.match(w):
        return False  # "/o", "/REC", "/tmp": a Windows switch (sort /o FILE writes a file) or a top-level folder
    if any(_STRICT_DEVICE.match(part) for part in w.split("/") if part):
        return False
    if runs_code and (w.startswith("/") or re.match(r"[A-Za-z]:", w) or ".." in w.split("/")):
        return False
    return True


def _strict_args_ok(spec, args):
    ci, positional, i, after_dd, values = spec["ci"], 0, 0, False, 0
    if spec.get("noslash") and any(a.startswith("/") for a in args):
        return False
    while i < len(args):
        a = args[i]
        i += 1
        if after_dd or not a.startswith("-"):
            if not _strict_word_ok(a, spec["runs_code"]):
                return False
            positional += 1
            if spec["pos"] is False or (spec["pos"] is not True and positional > spec["pos"]):
                return False
            continue
        f = a.lower() if ci else a
        if f == "--" and spec["dashdash"]:
            after_dd = True
        elif f in spec["flags"]:
            pass
        elif f in spec["val"]:
            if i >= len(args) or not _strict_word_ok(args[i], spec["runs_code"]):
                return False
            i += 1
            values += 1
        elif f.startswith("--") and "=" in f:
            name, value = f.split("=", 1)
            if name not in spec["eq"] or not value or not _strict_word_ok(value):
                return False
        elif spec["num"] and re.fullmatch(r"-[0-9]{1,6}", f):
            pass
        elif re.fullmatch(r"-[A-Za-z0-9]+", a) and set(a[1:]) <= spec["short"] and len(set(a[1:])) == len(a) - 1:
            pass  # cluster of no-value short flags, each letter at most once
        else:
            return False
    return positional + values >= spec.get("need", 0)


def _strict_allowed(text):
    """True when the whole input is one allowlisted read-only command in the positive grammar above."""
    if not isinstance(text, str) or not _STRICT_LINE.fullmatch(text):
        return False
    words = text.split(" ")
    words = [w for w in words if w]
    if not words:
        return False
    cmd, args = words[0], words[1:]
    if cmd.lower() in _STRICT_CASEFOLD:
        cmd = cmd.lower()
    if cmd == "git":
        if args[:1] == ["--version"]:
            return len(args) == 1
        if args[:1] == ["--no-pager"]:
            args = args[1:]
        return bool(args) and args[0] in _GIT_SUBS and _strict_args_ok(_GIT_SUBS[args[0]], args[1:])
    if cmd in _PYTHONS:
        if args in (["--version"], ["-V"]):
            return True
        return args[:2] == ["-m", "pytest"] and _strict_args_ok(_PYTEST, args[2:])
    if cmd == "pytest":
        return _strict_args_ok(_PYTEST, args)
    if cmd == "node":
        return args in (["-v"], ["--version"])
    if cmd == "go":
        return args == ["version"]
    if cmd == "npm":
        return args in (["test"], ["run", "test"], ["run", "lint"], ["run", "build"], ["-v"], ["--version"])
    spec = _STRICT_CMDS.get(cmd)
    return spec is not None and _strict_args_ok(spec, args)


def default_mode(adapter_id):
    """strict for shells, generic and config adapters; heuristic for agent adapters (input is a prompt)."""
    return "heuristic" if (adapter_id or "").split(":")[0] in AGENT_ADAPTERS else "strict"


def classify_input(text, adapter_id=None, mode="heuristic"):
    """Classify text about to be written to a session. See module docstring for the policy.

    mode="heuristic" (the default of this function, used for agent adapters): the risky-pattern rules only.
    mode="strict" (what sessions.py uses for shell, generic and config adapters): the same rules, then anything
    that is not an allowlisted read-only command (see _strict_allowed) is at least "confirm" (rule
    "strict-not-allowlisted"). mode=None picks default_mode(adapter_id)."""
    if mode is None:
        mode = default_mode(adapter_id)
    if mode not in MODES:
        raise ValueError("mode must be one of %r" % (MODES,))
    v = _classify_heuristic(text, adapter_id)
    if mode == "strict" and v["level"] == "ok" and isinstance(text, str) and text.strip() and not _strict_allowed(text):
        return {"level": "confirm", "severity": "medium", "reasons": ["not on the strict read-only allowlist"],
                "rules": ["strict-not-allowlisted"]}
    return v


def _classify_heuristic(text, adapter_id=None):
    if text is None:
        text = ""
    if not isinstance(text, str):
        return {"level": "block", "severity": "critical", "reasons": ["input is not text"], "rules": ["not-text"]}
    if len(text) > MAX_CLASSIFY_CHARS:
        return {"level": "block", "severity": "critical", "reasons": ["input is too large to check"], "rules": ["too-large"]}
    norm_text = _normalize(text)
    lines = [ln for ln in norm_text.split("\n")]
    hits = []
    risky_lines = 0
    for ln in lines:
        h = _classify_line(ln)
        if h:
            risky_lines += 1
        hits.extend(h)
    base = (adapter_id or "").split(":")[0]
    # The bash-mode check uses the NORMALISED text: a zero-width or full-width character before "!" must not
    # hide it (and so must not drop the command-substitution rule).
    if base in AGENT_ADAPTERS and not norm_text.lstrip().startswith("!"):
        # A prompt to an agent is prose: inline `code` and $(...) are text, not substitutions. Agent bash mode
        # ("!cmd") keeps the rule.
        hits = [h for h in hits if h[2] != "command-substitution"]
    if not hits:
        return {"level": "ok", "severity": "none", "reasons": [], "rules": []}
    level, sev = max(((h[0], h[1]) for h in hits), key=lambda x: _rank(*x))
    reasons, rules = [], []
    for h in sorted(hits, key=lambda x: _rank(x[0], x[1]), reverse=True):
        if h[2] not in rules:
            rules.append(h[2])
            reasons.append(h[3])
    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) > 1 and level == "confirm":
        sev = "high"
        reasons.append("multi-line input with %d risky line(s)" % risky_lines)
        rules.append("multi-line")
    if level == "block" and base in AGENT_ADAPTERS:
        level, sev = "confirm", "high"
        reasons.append("sent to an agent as a prompt, so lowered from block to confirm")
    return {"level": level, "severity": sev, "reasons": reasons, "rules": rules}


# --------------------------------------------------------------------------------------------
# Kill switch
# --------------------------------------------------------------------------------------------
KILLSWITCH_FILENAME = "paneboard-killswitch.json"
ALLOWLIST_MAX = 50


def killswitch_path_for_audit(audit_path):
    """Path to paneboard-killswitch.json alongside the given audit log file."""
    return os.path.join(os.path.dirname(os.path.abspath(audit_path)), KILLSWITCH_FILENAME)


def _warn(msg):
    """One line on stderr (no paths, no secrets: callers pass fixed text + an exception type name)."""
    try:
        sys.stderr.write("paneboard: %s\n" % msg)
    except Exception:  # noqa: BLE001  (pythonw: no stderr)
        pass


def _atomic_write_private(path, data):
    """Write `data` (bytes) to `path` atomically with mode 0600 on POSIX and best-effort owner-only ACL on Windows."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.name == "posix":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        _restrict_acl(tmp)
        for i in range(50):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 49:
                    raise
                time.sleep(0.01)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class KillSwitch:
    """Thread-safe latch. trip() stays tripped until reset() is called explicitly.

    When persist_path is set, tripped state is written atomically to disk (0600 / owner-only ACL) so a server
    restart preserves an active kill switch, and unlinked only when reset() is called (after audit succeeds)."""

    def __init__(self, persist_path=None):
        self._lock = threading.Lock()
        self._tripped = False
        self._reason = None
        self._since = None
        self._listeners = []
        self.persist_path = persist_path
        self._persist_error = None  # last disk error saving/clearing the state file (shown by state(), never raised)
        if persist_path:
            self._load()

    def _load(self):
        try:
            with open(self.persist_path, "rb") as fh:
                raw = fh.read(8192)
        except FileNotFoundError:
            return
        except OSError:
            self._tripped = True
            self._reason = "kill-switch state file unreadable"
            self._since = time.time()
            return
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._tripped = True
            self._reason = "kill-switch state file corrupt"
            self._since = time.time()
            return
        if isinstance(obj, dict) and obj.get("tripped") is True:
            self._tripped = True
            self._reason = str(obj.get("reason") or "restored")[:200]
            ts = obj.get("ts")
            if not isinstance(ts, (int, float)):
                ts = obj.get("since")
            self._since = float(ts) if isinstance(ts, (int, float)) else time.time()

    def _persist_tripped(self, reason, since):
        if not self.persist_path:
            return
        payload = json.dumps(
            {"tripped": True, "reason": reason, "ts": round(float(since), 3)},
            sort_keys=True, ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        try:
            _atomic_write_private(self.persist_path, payload)
            self._persist_error = None
        except OSError as e:
            # never let a disk error prevent tripping or firing listeners, but do not hide it either:
            # without the file a restart would come back UN-tripped
            self._persist_error = "Kill-switch state could not be saved (%s); it will not survive a restart." % type(e).__name__
            _warn(self._persist_error)

    def _clear_persisted(self):
        if not self.persist_path:
            return
        try:
            os.unlink(self.persist_path)
            self._persist_error = None
        except FileNotFoundError:
            self._persist_error = None
        except OSError as e:
            self._persist_error = "Kill-switch state file could not be removed (%s); a restart may come back tripped." % type(e).__name__
            _warn(self._persist_error)

    def trip(self, reason="manual"):
        with self._lock:
            first = not self._tripped
            self._tripped = True
            self._reason = str(reason)[:200]
            self._since = self._since or time.time()
            cur_reason, cur_since = self._reason, self._since
            listeners = list(self._listeners)
            self._persist_tripped(cur_reason, cur_since)
        for fn in listeners:  # outside the lock: listeners may call is_tripped()
            try:
                fn(cur_reason)
            except Exception:  # noqa: BLE001  (one bad listener must not stop the others)
                pass
        return first

    def reset(self):
        with self._lock:
            was = self._tripped
            self._tripped = False
            self._reason = None
            self._since = None
            self._clear_persisted()
            return was

    def is_tripped(self):
        with self._lock:
            return self._tripped

    def state(self):
        with self._lock:
            out = {"tripped": self._tripped, "reason": self._reason, "since": self._since}
            if self._persist_error:
                out["persistError"] = self._persist_error
            return out

    def persist_error(self):
        with self._lock:
            return self._persist_error

    def add_listener(self, fn):
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def remove_listener(self, fn):
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)


kill_switch = KillSwitch()


# --------------------------------------------------------------------------------------------
# Per-session exact-match allowlist
# --------------------------------------------------------------------------------------------
def allowlist_key(text):
    """Exact normalized key for a per-session allowlist entry (never wildcards)."""
    if not isinstance(text, str):
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


class SessionAllowlist:
    """In-memory per-session set of exact normalized commands (max 50, no wildcards, cleared on exit/kill)."""

    def __init__(self, max_entries=ALLOWLIST_MAX):
        self._max = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries = {}  # key -> True (insertion-ordered for FIFO cap)

    def add(self, text):
        k = allowlist_key(text)
        if not k:
            return False
        with self._lock:
            if k not in self._entries:
                while len(self._entries) >= self._max:
                    del self._entries[next(iter(self._entries))]
                self._entries[k] = True
            return True

    def contains(self, text):
        k = allowlist_key(text)
        if not k:
            return False
        with self._lock:
            return k in self._entries

    def clear(self):
        with self._lock:
            self._entries.clear()

    def __len__(self):
        with self._lock:
            return len(self._entries)


# --------------------------------------------------------------------------------------------
# Confirm tokens
# --------------------------------------------------------------------------------------------
class ConfirmTokens:
    """Single-use tokens bound to (session id, exact text hash), valid for ttl seconds."""

    def __init__(self, ttl=60.0, clock=time.monotonic, max_per_session=32):
        self.ttl = float(ttl)
        self._clock = clock
        self._max = max_per_session
        self._lock = threading.Lock()
        self._tokens = {}  # token -> (session_id, text_hash, expires, issue order)
        self._n = 0

    def _purge(self, now):
        for k in [k for k, v in self._tokens.items() if v[2] <= now]:
            del self._tokens[k]

    def issue(self, session_id, text):
        now = self._clock()
        tok = secrets.token_urlsafe(24)
        with self._lock:
            self._purge(now)
            mine = sorted((v[3], k) for k, v in self._tokens.items() if v[0] == session_id)
            while len(mine) >= self._max:
                del self._tokens[mine.pop(0)[1]]
            self._n += 1
            self._tokens[tok] = (session_id, text_hash(text), now + self.ttl, self._n)
        return tok

    def redeem(self, token, session_id, text):
        """True once for a live token whose binding matches. The token is consumed on any lookup hit."""
        if not isinstance(token, str) or not token:
            return False
        now = self._clock()
        with self._lock:
            rec = self._tokens.pop(token, None)
            self._purge(now)
        if rec is None or rec[2] <= now:
            return False
        return secrets.compare_digest(rec[0], str(session_id)) and secrets.compare_digest(rec[1], text_hash(text))

    def discard(self, token):
        with self._lock:
            return self._tokens.pop(token, None) is not None

    def drop_session(self, session_id):
        with self._lock:
            for k in [k for k, v in self._tokens.items() if v[0] == session_id]:
                del self._tokens[k]


# --------------------------------------------------------------------------------------------
# Audit log
# --------------------------------------------------------------------------------------------
_RECOVER_NOTES = ("rolled forward", "rotation completed")  # head "recover" values (see AuditLog._write_head)
AUDIT_ACTIONS = ("launch", "send", "key", "confirm", "deny", "kill", "killsw", "exit", "blocked", "recovered",
                 "approve", "broadcast", "relay", "attach", "detach", "budget_pause")
AUDIT_FILENAME = "paneboard-audit.jsonl"
GENESIS = "0" * 64


class AuditError(Exception):
    """Raised when an audit row cannot be written. Callers must refuse the action."""


def default_audit_path(cfg=None):
    """<data folder>/paneboard-audit.jsonl (data folder: PANEBOARD_DATA_DIR/--data-dir, then config dataDir, then the
    platform data folder, see docs/config.md#data-folder). Exception: a source checkout started with `python serve.py`
    with neither set uses <platform config folder>/paneboard/, never the checkout itself."""
    base = getattr(cfg, "data_dir", None)
    if not base:
        from . import config  # local import: config has no side effects, but keep module import cheap
        base = os.path.join(config.platform_config_dir(), "paneboard")
    return os.path.join(base, AUDIT_FILENAME)


def _row_hash(key, prev, body):
    return hmac.new(key, (prev + "\n" + body).encode("utf-8"), hashlib.sha256).hexdigest()


def _canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _load_or_create_key(path):
    """32 random bytes (hex) in `path`, created atomically on first use with mode 0600.

    Create: write a temp file, then os.link() it into place (fails if another writer won the race, in which
    case we read theirs). Filesystems without hard links fall back to O_CREAT|O_EXCL. On Windows the 0600 mode
    is best effort: Python can only set the read-only bit, so the file inherits the folder's ACL (the user's
    profile folder by default)."""
    for _ in range(3):
        try:
            with open(path, "rb") as fh:
                raw = fh.read(200).split(b"\n", 1)[0].strip()  # line 1 is the key; high-water slots follow
            key = bytes.fromhex(raw.decode("ascii"))
            if len(key) >= 32:
                return key
            raise AuditError("audit key file is corrupt")
        except FileNotFoundError:
            pass
        except (ValueError, UnicodeDecodeError):
            raise AuditError("audit key file is corrupt")
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, mode=0o700, exist_ok=True)
        data = secrets.token_bytes(32).hex().encode("ascii")
        tmp = "%s.%s.tmp" % (path, secrets.token_hex(6))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        _restrict_acl(tmp)  # Windows: current user only (best effort); POSIX: the 0600 mode above
        try:
            try:
                os.link(tmp, path)
            except FileExistsError:
                continue  # someone else created it first: read theirs
            except (OSError, AttributeError, NotImplementedError):
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                except FileExistsError:
                    continue
                try:
                    os.write(fd, data)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                _restrict_acl(path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    raise AuditError("audit key could not be created")


_PATH_LOCKS = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path):
    """One threading.RLock per normalised log path, shared by every AuditLog object in this process."""
    k = os.path.normcase(os.path.abspath(path))
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(k, threading.RLock())


class _FileLock:
    """Exclusive OS lock on <log>.lock (msvcrt.locking on Windows, fcntl.flock elsewhere) so two processes cannot
    write the same log at once. Released on exit, and by the OS if the process dies."""

    def __init__(self, path, timeout=15.0):
        self.path, self.timeout, self.fd = path, timeout, None

    def __enter__(self):
        d = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        end = time.monotonic() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(self.fd, 0, 0)
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > end:
                    os.close(self.fd)
                    self.fd = None
                    raise AuditError("audit log is locked by another writer")
                time.sleep(0.005)

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, 0)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self.fd)
            self.fd = None
        return False


def _restrict_acl(path):
    """Best effort: on Windows give only the current user access to `path` (icacls, no shell). POSIX uses mode 0600."""
    if os.name != "nt" or not RESTRICT_KEY_ACL:
        return False
    user = os.environ.get("USERNAME")
    if not user:
        return False
    dom = os.environ.get("USERDOMAIN")
    who = "%s\\%s" % (dom, user) if dom else user
    return _run_icacls([path, "/inheritance:r", "/grant:r", "%s:F" % who])


def _run_icacls(args):
    import subprocess
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe")
    if not os.path.isfile(exe):
        return False
    try:
        r = subprocess.run([exe] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


RESTRICT_KEY_ACL = True  # tests may turn this off; see _restrict_acl


class FileAnchor:
    """External anchor that mirrors the audit head (count, last row hash) into a second file, ideally in another
    folder, disk or account (config key audit.anchorPath). Pass it as AuditLog(anchor=FileAnchor(p)) and compare
    with verify(anchor_value=FileAnchor(p).read()). It only helps if an attacker who can rewrite the log folder
    cannot also rewrite this file."""

    def __init__(self, path):
        self.path = path

    def __call__(self, count, last):
        d = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(d, mode=0o700, exist_ok=True)
        tmp = "%s.%s.tmp" % (self.path, secrets.token_hex(4))
        data = _canon({"count": int(count), "last": str(last)}).encode("ascii")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            view = memoryview(data)
            off = 0
            while off < len(data):
                off += os.write(fd, view[off:])
            os.fsync(fd)
            if os.name == "posix":
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
        finally:
            os.close(fd)
        _restrict_acl(tmp)
        os.replace(tmp, self.path)

    def read(self):
        """(count, last) or None when the anchor file does not exist."""
        try:
            with open(self.path, "rb") as fh:
                a = json.loads(fh.read(4096).decode("utf-8"))
        except FileNotFoundError:
            return None
        return int(a["count"]), str(a["last"])


def anchor_from_config(cfg=None):
    """FileAnchor for config key audit.anchorPath (a dict, or an object with .raw / .audit_anchor_path), else None.
    Default off."""
    p = getattr(cfg, "audit_anchor_path", None)
    raw = cfg if isinstance(cfg, dict) else getattr(cfg, "raw", None)
    if not p and isinstance(raw, dict) and isinstance(raw.get("audit"), dict):
        p = raw["audit"].get("anchorPath")
    return FileAnchor(os.path.expanduser(p)) if isinstance(p, str) and p.strip() else None


_HWM_SLOT = 256  # bytes per high-water-mark slot in the key file (two slots, written alternately)
_HWM_SLOT_LEGACY = 160  # earlier slot size (overflowed at count >= 1000); still read for backward compatibility


def _intent_n(it):
    """Rows covered by a write intent: 1, or "n" for a batch written by write_many()."""
    try:
        n = int((it or {}).get("n", 1))
    except (TypeError, ValueError, AttributeError):
        raise AuditError("audit head intent is malformed")
    if n < 1 or n > 10000:
        raise AuditError("audit head intent is malformed")
    return n


class AuditLog:
    """Append-only JSONL audit log with a KEYED hash chain, a signed head and a signed rotation manifest.

    Files beside the log (same folder, mode 0600 where the OS allows):
      <log>.key   line 1: 32 random bytes (hex), created on first use. Whoever can read it can forge rows, so it
                  is as sensitive as the log itself. After line 1 the key file holds two signed HIGH-WATER-MARK
                  slots {count, last}, rewritten in place (same file, same ACL) on every commit, BEFORE the head.
      <log>.head  signed {count, last, base_seq, base_prev, cur_first, files, pruned, intent, rot, hwm}:
                  rows ever written, the last row hash, where the oldest kept row starts, and the MANIFEST
                  "files" = {first_seq, last_seq, last_hash, rows} of every rotated file still kept (oldest first:
                  <log>.N ... <log>.1). Files removed by the keep=N policy leave the manifest only through a signed
                  "pruned" record {files, through_seq}, so policy pruning is distinguishable from deletion.
      <log>.ctr   signed counter: the next seq that may be reserved.
    Each row carries "seq" (0-based, never reused), "prev_hash" and "hash" = HMAC-SHA256(chain key, prev + body).
    input_hash = HMAC-SHA256(input key, text), so a guessable input cannot be confirmed from the log alone.

    Crash safety: a row write is intent (head) -> counter -> row -> high-water mark -> commit (head). A rotation
    is intent (head "rot" with the new manifest) -> renames (oldest first) -> commit (head). Recovery is
    idempotent: it only ever moves forward (roll a present row forward, truncate a torn row, finish a rotation)
    and never has to lower the counter, so a crash during recovery is just another crash.

    THREAT MODEL (be precise: the key sits next to the log). An attacker with the same OS-user file access as
    Paneboard can read the key, so this log is tamper-EVIDENT, not tamper-proof.
      Detected (no external anchor needed), when the attacker does NOT use the key:
        - editing, inserting, reordering or deleting any row (including the first row of the oldest file);
        - truncating the tail; recomputing the chain or head without the key; forging the counter;
        - deleting or replacing any rotated file that the manifest lists (stays flagged after later rotations);
        - restoring an older head + counter + log together (the high-water mark in the key file is newer);
        - deleting log, head and counter while the key file (with a high-water mark > 0) remains;
        - accidental corruption, torn writes and crashes (recovered, with a "recovered" row).
      Detected ONLY with an external anchor (AuditLog(anchor=...), verify(anchor_value=...)) kept where the
      attacker cannot write:
        - restoring an older key file + head + counter + log together (a full consistent rollback);
        - deleting every file including the key (verify then sees an empty log; the anchor says count > 0).
      Out of scope (cannot be detected locally): anyone who reads the key can write new valid rows, rewrite
      history and re-sign everything, and can also rewrite a local anchor file they can reach. Use a remote or
      append-only anchor (another account, syslog, a server) if that matters. Deleting the key alone makes the
      log unverifiable (verify() says the head signature is wrong), which is detected but not recoverable."""

    def __init__(self, path=None, max_bytes=5 * 1024 * 1024, keep=3, clock=time.time, anchor=None):
        self.path = path or default_audit_path()
        self.max_bytes = int(max_bytes)
        self.keep = max(1, int(keep))
        self._clock = clock
        self.anchor = anchor  # optional callable(count, last_hash) run after every commit; default off
        self._prev = None
        self._seq = None
        self._base = None  # (base_seq, base_prev)
        self._manifest = []
        self._pruned = None
        self._missing = []  # manifest entries whose file was gone at a rotation: flagged forever
        self._cur_first = 0
        self._keys = None
        self.key_path = self.path + ".key"
        self.head_path = self.path + ".head"
        self.ctr_path = self.path + ".ctr"
        self.lock_path = self.path + ".lock"
        self._lock = _path_lock(self.path)  # one lock per path for every AuditLog in this process
        self._crash_hook = None  # tests only: callable(stage) run between the steps of a write
        # Write-path read cache for <log>.head / <log>.ctr: {path: (stat signature, bytes we wrote)}. On Windows,
        # opening a file that was just os.replace()d costs ~30 ms (on-access AV scan), and every write used to
        # re-open both files it had itself written a moment earlier. The cache is used only by write() while it
        # holds the locks, and only when the file on disk still has the identity (file id, device), size and mtime
        # of what this instance wrote; any other writer replaces the file (new file id) and forces a real read.
        # verify() and a new instance (crash recovery) always read from disk.
        self._rcache = {}
        # Write-path cache of the key file's first bytes (key line + the two high-water slots) as this instance last
        # wrote them: (stat signature, bytes). Opening the key file costs ~25 ms on Windows (AV scan) and every row
        # used to open it twice (check, then read-modify-write of a slot). Used only by write() under the locks, only
        # when the head was also served from _rcache (so no other writer committed since our last row) and the key
        # file still has the same id, size and mtime. verify() and a new instance always read the key file from disk.
        self._kcache = None
        self._head_cached = False

    # -- keys --
    def _k(self):
        if self._keys is None:
            master = _load_or_create_key(self.key_path)
            self._keys = {n: hmac.new(master, n.encode("ascii"), hashlib.sha256).digest()
                          for n in ("input", "chain", "head", "ctr", "hwm")}
        return self._keys

    def input_hash(self, text):
        """HMAC-SHA256 of the text under this install's key (what rows store as input_hash)."""
        return hmac.new(self._k()["input"], (text or "").encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()

    # -- internals --
    def _files(self):
        """Kept files by name, oldest first (tail() and the no-head check use this)."""
        out = ["%s.%d" % (self.path, i) for i in range(max(self.keep, len(self._manifest)), 0, -1)]
        return [p for p in out if os.path.exists(p)] + [self.path]

    @staticmethod
    def _sig(path):
        st = os.stat(path)
        return (st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns)

    def _read_small(self, path, limit, cached=False):
        """Up to `limit` bytes of `path`. cached=True (write path only) may return the bytes this instance last
        wrote there when the file is provably the same one (see _rcache). Raises OSError like open()."""
        if cached:
            ent = self._rcache.get(path)
            if ent is not None and ent[0] == self._sig(path):
                if path == self.head_path:
                    self._head_cached = True
                return ent[1][:limit]
        with open(path, "rb") as fh:
            return fh.read(limit)

    def _read_head(self, cached=False):
        self._head_cached = False
        try:
            h = json.loads(self._read_small(self.head_path, 1 << 20, cached).decode("utf-8"))
            mac = h.pop("mac")
        except (OSError, ValueError, KeyError, UnicodeDecodeError, AttributeError, TypeError):
            return None
        good = hmac.new(self._k()["head"], _canon(h).encode("ascii"), hashlib.sha256).hexdigest()
        return h if isinstance(mac, str) and hmac.compare_digest(mac, good) else False

    def _atomic_write(self, path, data):
        tmp = "%s.%s.tmp" % (path, secrets.token_hex(4))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)  # the head / counter must be on disk before the rename makes it current
            if os.name == "posix":
                try:
                    os.fchmod(fd, 0o600)  # O_TRUNC on a leftover tmp keeps its old mode
                except OSError:
                    pass
        finally:
            os.close(fd)
        for i in range(50):  # Windows: a reader holding the target open makes os.replace fail briefly
            try:
                os.replace(tmp, path)
                try:
                    self._rcache[path] = (self._sig(path), bytes(data))
                except OSError:
                    self._rcache.pop(path, None)
                return
            except PermissionError:
                if i == 49:
                    raise
                time.sleep(0.01)

    def _write_head(self, intent=None, rot=None, recover=None):
        h = {"count": self._seq, "last": self._prev, "base_seq": self._base[0], "base_prev": self._base[1],
             "cur_first": self._cur_first, "files": self._manifest, "pruned": self._pruned, "missing": self._missing,
             "ts": round(self._clock(), 3), "intent": intent, "rot": rot, "hwm": True}
        if recover:
            # A recovery finished its repair but its "recovered" row is not written yet. Kept in the signed head
            # (in the same atomic write that ends the repair) so a crash before that row lands still logs it next
            # time. The next row's intent head drops it; a crash after that is itself recovered and logged.
            h["recover"] = recover
        h["mac"] = hmac.new(self._k()["head"], _canon(h).encode("ascii"), hashlib.sha256).hexdigest()
        self._atomic_write(self.head_path, _canon(h).encode("ascii"))

    def _read_ctr(self, cached=False):
        """The signed monotonic counter in <log>.ctr: an int, None when missing, False when forged or corrupt."""
        try:
            c = json.loads(self._read_small(self.ctr_path, 512, cached).decode("utf-8"))
            n, mac = int(c["ctr"]), c["mac"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, UnicodeDecodeError, TypeError):
            return False
        good = hmac.new(self._k()["ctr"], str(n).encode("ascii"), hashlib.sha256).hexdigest()
        return n if isinstance(mac, str) and hmac.compare_digest(mac, good) else False

    def _write_ctr(self, n):
        mac = hmac.new(self._k()["ctr"], str(int(n)).encode("ascii"), hashlib.sha256).hexdigest()
        self._atomic_write(self.ctr_path, _canon({"ctr": int(n), "mac": mac}).encode("ascii"))

    # -- high-water mark (in the key file) --
    def _hwm_mac(self, count, last):
        return hmac.new(self._k()["hwm"], ("%d\n%s" % (int(count), last)).encode("ascii"), hashlib.sha256).hexdigest()

    def _key_raw(self, cached=False):
        """First 4096 bytes of the key file; cached=True (write path) may use _kcache (see __init__)."""
        if cached and self._head_cached and self._kcache is not None:
            try:
                if self._kcache[0] == self._sig(self.key_path):
                    return self._kcache[1]
            except OSError:
                pass
        self._kcache = None
        with open(self.key_path, "rb") as fh:
            return fh.read(4096)

    def _read_hwm(self, cached=False):
        """(count, last) of the newest valid high-water slot in the key file, or None when there is none."""
        self._k()
        raw = self._key_raw(cached)
        nl = raw.find(b"\n")
        if nl < 0:
            return None
        best = None
        body = raw[nl + 1:]
        for slot_sz in (_HWM_SLOT, _HWM_SLOT_LEGACY):
            for i in (0, 1):
                chunk = body[i * slot_sz: (i + 1) * slot_sz].strip(b" \t\r\n\x00")
                if not chunk:
                    continue
                try:
                    w = json.loads(chunk.decode("ascii"))
                    c, last, mac = int(w["count"]), str(w["last"]), w["mac"]
                except (ValueError, KeyError, TypeError, UnicodeDecodeError, AttributeError):
                    continue
                if isinstance(mac, str) and hmac.compare_digest(mac, self._hwm_mac(c, last)):
                    if best is None or c > best[0]:
                        best = (c, last)
        return best

    def _write_hwm(self, count, last):
        """Write the high-water mark into slot count % 2 of the key file, in place (keeps the file's ACL). A torn
        slot write leaves the other slot (the previous commit) valid."""
        self._k()
        # The write path checked the mark in _load_state just before (same lock hold), so the cache is current.
        raw = self._key_raw(cached=True)
        self._kcache = None
        nl = raw.find(b"\n")
        keylen = len(raw) if nl < 0 else nl
        rec = _canon({"count": int(count), "last": last, "mac": self._hwm_mac(count, last)}).encode("ascii")
        if len(rec) >= _HWM_SLOT:
            raise AuditError("audit high-water mark exceeds slot size")
        rec = rec.ljust(_HWM_SLOT - 1, b" ") + b"\n"
        off = keylen + 1 + (int(count) % 2) * _HWM_SLOT
        fd = os.open(self.key_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            if nl < 0:
                os.lseek(fd, keylen, 0)
                os.write(fd, b"\n")
            os.lseek(fd, off, 0)
            os.write(fd, rec)
        finally:
            os.close(fd)
        new = bytearray(raw[:keylen]) + b"\n" + bytearray(raw[keylen + 1:])
        if len(new) < off:
            new += b"\0" * (off - len(new))  # a sparse gap reads back as zero bytes
        new[off:off + len(rec)] = rec
        try:
            self._kcache = (self._sig(self.key_path), bytes(new[:4096]))
        except OSError:
            self._kcache = None

    def _check_hwm(self, h, outcome, cached=False):
        """Compare the head (after any pending roll-forward) with the key file's high-water mark."""
        w = self._read_hwm(cached)
        if w is None:
            if h is not None and h.get("hwm"):
                raise AuditError("audit high-water mark is missing from the key file (key file replaced or truncated)")
            return
        if h is None:
            if w[0] > 0:
                raise AuditError("audit log, head and counter are missing but the key file records %d rows (deleted)" % w[0])
            return
        count, last = int(h["count"]), h["last"]
        if outcome == "present":
            if w == (count, last):
                return  # crashed before the high-water mark was written
            count, last = int(h["intent"]["seq"]) + _intent_n(h["intent"]), h["intent"]["hash"]
        if w[0] == count and w[1] == last:
            return
        if w[0] > count:
            raise AuditError("audit head is older than the key file's high-water mark (head %d, mark %d): log, head "
                             "and counter rolled back" % (count, w[0]))
        raise AuditError("audit high-water mark does not match the head (key file rolled back or edited)")

    def _hook(self, stage):
        if self._crash_hook is not None:  # tests only: simulate a crash between the steps of a write
            self._crash_hook(stage)

    @staticmethod
    def _first_row(p):
        try:
            with open(p, "rb") as fh:
                return json.loads(fh.readline().decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None

    @classmethod
    def _first_seq(cls, p):
        r = cls._first_row(p)
        return r.get("seq") if isinstance(r, dict) else None

    def _scan_entry(self, p):
        """Manifest entry for an existing rotated file (only used to migrate a head written before manifests)."""
        rows = []
        with open(p, "rb") as fh:
            for ln in fh.read().splitlines():
                try:
                    rows.append(json.loads(ln.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    raise AuditError("rotated audit file %s is not valid JSON" % os.path.basename(p))
        if not rows:
            raise AuditError("rotated audit file %s is empty" % os.path.basename(p))
        return {"first_seq": rows[0]["seq"], "last_seq": rows[-1]["seq"], "last_hash": rows[-1]["hash"], "rows": len(rows)}

    def _intent_outcome(self, h):
        """For a head with a pending intent: "present" (the row was appended), "absent" (it was not) or
        "torn" (a partial row is on disk). Raises AuditError when the log fits neither state (tamper)."""
        it = h.get("intent")
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0
        try:
            off, ln, iseq = int(it["offset"]), int(it["len"]), int(it["seq"])
        except (KeyError, TypeError, ValueError):
            raise AuditError("audit head intent is malformed")
        if iseq != int(h["count"]):
            raise AuditError("audit head intent is not for the next row (tampered)")
        if size == off:
            return "absent"
        if size == off + ln:
            n = _intent_n(it)
            with open(self.path, "rb") as fh:
                fh.seek(off)
                try:
                    batch = [json.loads(x.decode("utf-8")) for x in fh.read(ln).splitlines()]
                except (ValueError, UnicodeDecodeError):
                    batch = []
            if (len(batch) == n and all(isinstance(r, dict) and r.get("seq") == iseq + i for i, r in enumerate(batch))
                    and batch[-1].get("hash") == it.get("hash")):
                return "present"
        elif off < size < off + ln:
            return "torn"
        raise AuditError("audit head intent does not match the log (tampered)")

    def _check_ctr(self, h, cached=False):
        c = self._read_ctr(cached)
        count = int(h["count"])
        if c is False:
            raise AuditError("audit counter file is not signed by this install's key")
        if c is None:
            if count > 0:
                raise AuditError("audit counter file is missing (head or counter rolled back or deleted)")
            return
        allowed = {count, count + _intent_n(h["intent"])} if h.get("intent") else {count}
        if c not in allowed:
            raise AuditError("audit head is %s than the counter (head %d, counter %d): head or log rolled back"
                             % ("older" if c > count else "newer", count, c))

    def _adopt(self, h):
        """Load in-memory state from a verified head (migrating a head written before manifests existed)."""
        self._seq, self._prev = int(h["count"]), h["last"]
        self._base = (int(h["base_seq"]), h["base_prev"])
        self._pruned = h.get("pruned")
        self._missing = list(h.get("missing") or [])
        if "files" in h:
            self._manifest = list(h["files"] or [])
            self._cur_first = int(h.get("cur_first", 0))
            return False
        self._manifest = [self._scan_entry("%s.%d" % (self.path, i)) for i in range(self.keep, 0, -1)
                          if os.path.exists("%s.%d" % (self.path, i))]
        fs = self._first_seq(self.path)
        self._cur_first = int(fs) if isinstance(fs, int) else self._seq
        return True

    def _load_state(self):
        """Read the head (caller holds the write locks), finishing a half-done write or rotation. Every step is
        idempotent, so a crash in here is recovered the same way next time. Returns None, or a short description
        of the recovery it did."""
        h = self._read_head(cached=True)
        if h is False:
            raise AuditError("audit head file is not signed by this install's key")
        if h is None:
            # No head: a fresh log, unless rows already exist (then the head was deleted: refuse to fork the chain).
            if any(os.path.exists(p) and os.path.getsize(p) > 0 for p in self._files()):
                raise AuditError("audit head file is missing; run verify() and move the old log aside")
            if self._read_ctr(cached=True) not in (None, 0):
                raise AuditError("audit head file is missing but the counter is not zero")
            self._check_hwm(None, None)
            self._seq, self._prev, self._base = 0, GENESIS, (0, GENESIS)
            self._manifest, self._pruned, self._cur_first, self._missing = [], None, 0, []
            return None
        self._check_ctr(h, cached=True)
        it, rot = h.get("intent"), h.get("rot")
        if it and rot:
            raise AuditError("audit head has both a write and a rotation pending (tampered)")
        outcome = self._intent_outcome(h) if it else None
        self._check_hwm(h, outcome, cached=True)
        migrated = self._adopt(h)
        if rot:
            self._finish_rotation(rot, recover="rotation completed")
            return "rotation completed"
        if not it:
            note = h.get("recover")
            if note in _RECOVER_NOTES:  # an earlier recovery repaired the log but crashed before its row
                return note
            if migrated or note is not None:
                self._write_head()
            return None
        if outcome == "present":  # roll forward: the row is on disk, only the commit was lost
            self._commit(int(it["seq"]) + _intent_n(it), it["hash"], recovering=True)  # head keeps recover="rolled forward"
            return "rolled forward"
        if outcome == "torn":  # roll back a partial row; the head keeps its intent until the next row replaces it
            with open(self.path, "r+b") as fh:
                fh.truncate(int(it["offset"]))
            self._hook("rec_truncated")
        # absent / torn: give the reserved seq back by rewriting ONLY the counter (the head keeps its intent, which
        # allows counter = count or count + 1), so a crash before or after this step leaves the same recoverable
        # state. The recovered row then reuses the seq and its intent replaces this one.
        if self._read_ctr() != self._seq:
            self._write_ctr(self._seq)
        self._hook("rec_ctr")
        return "rolled back (%s row)" % outcome

    def _commit(self, count, last, recovering=False):
        """Commit: high-water mark (key file) first, then the head. Both idempotent."""
        self._write_hwm(count, last)
        self._hook("rec_hwm" if recovering else "after_hwm")
        self._seq, self._prev = count, last
        self._write_head(recover="rolled forward" if recovering else None)
        self._hook("rec_commit" if recovering else "after_commit")
        if self.anchor is not None:
            try:
                self.anchor(count, last)
            except Exception as e:  # noqa: BLE001
                raise AuditError("audit anchor could not be updated (%s)" % type(e).__name__)

    def _rotate(self):
        """Phase 1: record the new manifest in the head ("rot"). Phase 2: renames. Phase 3: commit."""
        cur = {"first_seq": self._cur_first, "last_seq": self._seq - 1, "last_hash": self._prev,
               "rows": self._seq - self._cur_first}
        files = list(self._manifest) + [cur]
        pruned, files = files[:-self.keep], files[-self.keep:]
        base = (files[0]["first_seq"], pruned[-1]["last_hash"] if pruned else self._base[1])
        old = [e["first_seq"] for e in self._manifest]
        for e in pruned:  # a file the policy is about to prune must still be there; if not, an attacker took it
            p = self.path if e is cur else "%s.%d" % (self.path, len(old) - old.index(e["first_seq"]))
            if not (os.path.exists(p) and self._first_seq(p) == e["first_seq"]):
                gone = {"first_seq": e["first_seq"], "last_seq": e["last_seq"]}
                if gone not in self._missing:
                    self._missing.append(gone)
        pr = self._pruned
        if pruned:
            pr = {"files": int((pr or {}).get("files", 0)) + len(pruned), "through_seq": pruned[-1]["last_seq"]}
        rot = {"old": [e["first_seq"] for e in self._manifest], "files": files, "base_seq": base[0],
               "base_prev": base[1], "pruned": pr, "cur_first": self._seq}
        self._write_head(rot=rot)
        self._hook("rot_intent")
        self._finish_rotation(rot)

    def _finish_rotation(self, rot, recover=None):
        """Idempotent: move each file to its new name (oldest first), identified by its first row's seq."""
        old, new = list(rot["old"]), rot["files"]
        for j, e in enumerate(new):
            dst = "%s.%d" % (self.path, len(new) - j)
            fs = e["first_seq"]
            src = self.path if fs not in old else "%s.%d" % (self.path, len(old) - old.index(fs))
            if src == dst:
                continue
            if os.path.exists(src) and self._first_seq(src) == fs:
                os.replace(src, dst)
                self._hook("rot_move_%d" % j)
            elif not (os.path.exists(dst) and self._first_seq(dst) == fs):
                # Not moved and not at its new name: someone deleted or replaced it. Record it in the signed
                # head for good, so neither later rotations nor policy pruning can make verify() pass again.
                gone = {"first_seq": fs, "last_seq": e["last_seq"]}
                if gone not in self._missing:
                    self._missing.append(gone)
        for i in range(len(new) + 1, max(len(old), self.keep) + 1):  # pruned leftovers beyond the new length
            p = "%s.%d" % (self.path, i)
            fs = self._first_seq(p) if os.path.exists(p) else None
            if isinstance(fs, int) and fs < rot["base_seq"]:
                os.remove(p)
        self._manifest, self._base = list(new), (rot["base_seq"], rot["base_prev"])
        self._pruned, self._cur_first = rot["pruned"], rot["cur_first"]
        self._write_head(recover=recover)
        self._hook("rot_done")

    def _open_fd(self):
        d = os.path.dirname(os.path.abspath(self.path))
        if not os.path.isdir(d):
            os.makedirs(d, mode=0o700, exist_ok=True)
        existed = os.path.exists(self.path)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        if os.name == "posix":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        elif not existed:
            _restrict_acl(self.path)
        return fd

    def _append(self, keys, row):
        """Two-phase append of one row (caller holds both locks and has loaded state)."""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0
        row["seq"] = self._seq
        row["prev_hash"] = self._prev
        row["hash"] = _row_hash(keys["chain"], self._prev, _canon(row))
        line = (_canon(row) + "\n").encode("ascii")
        if size and self._seq > self._cur_first and size + len(line) > self.max_bytes:
            self._rotate()  # seq and prev_hash do not change, so the row above stays valid
            size = 0
        # Phase 1: record the intent (next seq, row hash, where the row goes) in the signed head, then the counter.
        self._write_head(intent={"seq": self._seq, "hash": row["hash"], "offset": size, "len": len(line)})
        self._hook("after_intent")
        self._write_ctr(self._seq + 1)
        self._hook("after_ctr")
        fd = self._open_fd()
        try:
            n = os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        if n != len(line):
            raise AuditError("short audit write")
        self._hook("after_row")
        # Phase 2: commit (high-water mark, then head, then the optional external anchor).
        self._commit(self._seq + 1, row["hash"])
        return row

    def _append_batch(self, keys, rows):
        """One intent / counter / append / commit for several rows (all or nothing on a crash: a torn batch is
        truncated back to its offset, a complete one is rolled forward). A single row uses _append unchanged."""
        if len(rows) == 1:
            return [self._append(keys, rows[0])]
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0

        def chain():
            seq, prev, out = self._seq, self._prev, []
            for r in rows:
                r["seq"], r["prev_hash"] = seq, prev
                r.pop("hash", None)
                r["hash"] = _row_hash(keys["chain"], prev, _canon(r))
                out.append((_canon(r) + "\n").encode("ascii"))
                seq, prev = seq + 1, r["hash"]
            return b"".join(out)

        data = chain()
        if size and self._seq > self._cur_first and size + len(data) > self.max_bytes:
            self._rotate()
            size = 0
            data = chain()
        n = len(rows)
        self._write_head(intent={"seq": self._seq, "hash": rows[-1]["hash"], "offset": size, "len": len(data), "n": n})
        self._hook("after_intent")
        self._write_ctr(self._seq + n)
        self._hook("after_ctr")
        fd = self._open_fd()
        try:
            w = os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if w != len(data):
            raise AuditError("short audit write")
        self._hook("after_row")
        self._commit(self._seq + n, rows[-1]["hash"])
        return rows

    def _build_row(self, action, session_id, text, level, extra):
        if action not in AUDIT_ACTIONS:
            raise AuditError("unknown audit action")
        row = {
            "ts": round(self._clock(), 3),
            "session": None if session_id is None else str(session_id)[:64],
            "action": action,
            "actor": "local",
            "input_hash": None if text is None else self.input_hash(text),
            "preview": None if text is None else preview(text),
            "level": level,
        }
        for k, v in extra.items():
            if k in row or k in ("prev_hash", "hash", "seq"):
                continue
            if isinstance(v, str):
                v = preview(v, 300)
            elif isinstance(v, (list, tuple)):
                v = [preview(x, 200) if isinstance(x, str) else x for x in list(v)[:20]]
            elif not (v is None or isinstance(v, (int, float, bool))):
                v = preview(str(v), 200)
            row[str(k)[:32]] = v
        return row

    def write_many(self, items):
        """Append several rows as ONE batch: items = [(action, {session_id, text, level, **extra}), ...].
        Same row format and chain as write(); about the cost of a single write(). Raises AuditError."""
        items = list(items)
        if not items:
            return []
        for a, _ in items:
            if a not in AUDIT_ACTIONS:
                raise AuditError("unknown audit action")
        with self._lock:
            try:
                keys = self._k()
                rows = []
                for a, kw in items:
                    kw = dict(kw)
                    rows.append(self._build_row(a, kw.pop("session_id", None), kw.pop("text", None),
                                                kw.pop("level", None), kw))
                with _FileLock(self.lock_path):
                    recovered = self._load_state()
                    if recovered:
                        self._append(keys, {"ts": round(self._clock(), 3), "session": None, "action": "recovered",
                                            "actor": "local", "input_hash": None, "preview": None, "level": "error",
                                            "reason": "interrupted write " + recovered})
                    self._append_batch(keys, rows)
            except AuditError:
                self._prev = None
                self._rcache.clear()
                self._kcache = None
                raise
            except Exception as e:  # noqa: BLE001
                self._prev = None
                self._rcache.clear()
                self._kcache = None
                raise AuditError("audit write failed (%s)" % type(e).__name__)
            except BaseException:
                self._prev = None
                self._rcache.clear()
                self._kcache = None
                self._head_cached = False
                raise
        return rows

    # -- public --
    def write(self, action, session_id=None, text=None, level=None, **extra):
        """Append one row. Raises AuditError on failure. Returns the row dict as written."""
        if action not in AUDIT_ACTIONS:
            raise AuditError("unknown audit action")
        with self._lock:
            try:
                keys = self._k()
                row = {
                    "ts": round(self._clock(), 3),
                    "session": None if session_id is None else str(session_id)[:64],
                    "action": action,
                    "actor": "local",
                    "input_hash": None if text is None else self.input_hash(text),
                    "preview": None if text is None else preview(text),
                    "level": level,
                }
                for k, v in extra.items():
                    if k in row or k in ("prev_hash", "hash", "seq"):
                        continue
                    if isinstance(v, str):
                        v = preview(v, 300)
                    elif isinstance(v, (list, tuple)):
                        v = [preview(x, 200) if isinstance(x, str) else x for x in list(v)[:20]]
                    elif not (v is None or isinstance(v, (int, float, bool))):
                        v = preview(str(v), 200)
                    row[str(k)[:32]] = v
                with _FileLock(self.lock_path):
                    # Always reload from disk under the file lock: another AuditLog (thread or process) on this
                    # path may have written since our last row. One writer at a time, one chain.
                    recovered = self._load_state()
                    if recovered:
                        self._append(keys, {"ts": round(self._clock(), 3), "session": None, "action": "recovered",
                                            "actor": "local", "input_hash": None, "preview": None, "level": "error",
                                            "reason": "interrupted write " + recovered})
                    self._append(keys, row)
            except AuditError:
                self._prev = None
                self._rcache.clear()  # after any failure, trust only what is on disk
                self._kcache = None
                raise
            except Exception as e:  # noqa: BLE001
                self._prev = None
                self._rcache.clear()
                self._kcache = None
                raise AuditError("audit write failed (%s)" % type(e).__name__)
            except BaseException:  # interrupted (KeyboardInterrupt, a test's simulated crash): drop the caches too
                self._prev = None
                self._rcache.clear()
                self._kcache = None
                self._head_cached = False
                raise
        return row

    def tail(self, n=100):
        """Last n rows (oldest first), reading rotated files when the current one is short."""
        n = max(0, int(n))
        rows = []
        for p in reversed(self._files()):
            try:
                with open(p, "rb") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                continue
            parsed = []
            for ln in lines:
                try:
                    parsed.append(json.loads(ln.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    continue
            rows = parsed + rows
            if len(rows) >= n:
                break
        return rows[-n:] if n else []

    def verify(self, path=None, anchor_value=None):
        """verify_unlocked() under the same in-process lock and OS file lock as write(), so a row being written
        (intent -> counter -> row -> mark -> head) is never seen half-done as a "truncated tail". When another
        process holds the file lock past its timeout, verify reports that instead of guessing."""
        with self._lock:
            try:
                fl = _FileLock(self.lock_path)
                fl.__enter__()
            except (AuditError, OSError) as e:
                return {"ok": False, "rows": 0, "broken_at": None, "file": None,
                        "reason": "audit log is busy; try again (%s)" % (e if isinstance(e, AuditError) else type(e).__name__)}
            try:
                return self.verify_unlocked(path, anchor_value)
            finally:
                fl.__exit__(None, None, None)

    def verify_unlocked(self, path=None, anchor_value=None):
        """Verify every file in the signed manifest, oldest first, plus the current log, against the head.

        Returns {"ok", "rows", "broken_at", "reason", "file"}: broken_at is the 0-based row index inside "file".
        `path` (optional) names a candidate copy of the CURRENT log file to check in its place (the rotated files
        and head stay as they are). `anchor_value` (optional) is (count, last_hash) from an external anchor; a log
        behind the anchor, or one whose row anchor_count-1 does not have that hash, fails."""
        cur_path = self.path
        if path is not None and os.path.normcase(os.path.abspath(path)) != os.path.normcase(os.path.abspath(self.path)):
            names = {os.path.normcase(os.path.abspath(p)) for p in self._files()}
            if os.path.normcase(os.path.abspath(path)) not in names:
                cur_path = path
        res = {"ok": True, "rows": 0, "broken_at": None, "reason": None, "file": None}

        def bad(reason, f=None, i=None):
            res.update(ok=False, reason=reason, file=None if f is None else os.path.basename(f), broken_at=i)
            return res

        try:
            keys = self._k()
            head = self._read_head()
        except AuditError as e:
            return bad(str(e))
        if head is False:
            return bad("head file signature is wrong (edited, or the key changed)")
        if head is None:
            present = [p for p in self._files() if os.path.exists(p) and os.path.getsize(p) > 0]
            if present:
                return bad("head file is missing")
            try:
                self._check_hwm(None, None)
            except (AuditError, OSError) as e:
                return bad(str(e))
            if not present and self._read_ctr() in (None, 0):
                return self._check_anchor(res, bad, 0, GENESIS, {}, anchor_value)
            return bad("head file is missing")
        try:
            self._check_ctr(head)
            if head.get("intent") and head.get("rot"):
                raise AuditError("audit head has both a write and a rotation pending (tampered)")
            outcome = self._intent_outcome(head) if head.get("intent") else None
            self._check_hwm(head, outcome)
        except (AuditError, OSError) as e:
            return bad(str(e))
        if head.get("missing"):
            m = head["missing"][0]
            return bad("rotated file was deleted or replaced outside the keep policy: rows %s-%s"
                       % (m.get("first_seq"), m.get("last_seq")))
        rot = head.get("rot")
        if head.get("recover") and not rot and not head.get("intent"):
            res["recovered"] = "pending: recovery row not written yet"
        if rot:
            res["recovered"] = "pending: interrupted rotation"
            manifest, base = rot["files"], (rot["base_seq"], rot["base_prev"])
            cur_first = rot["cur_first"]
        else:
            base = (head["base_seq"], head["base_prev"])
            if "files" in head:
                manifest, cur_first = head["files"] or [], int(head.get("cur_first", 0))
            else:  # legacy head: trust the names on disk
                manifest = None
                cur_first = None
        # Locate files by their first row's seq (names shift during rotation).
        cands = ["%s.%d" % (self.path, i) for i in range(max(self.keep, len(manifest or []) + 1), 0, -1)]
        by_first = {}
        for p in cands + ([self.path] if cur_path == self.path else []):
            if os.path.exists(p):
                fs = self._first_seq(p)
                by_first.setdefault(fs, p)
        segs = []  # (file, expected entry or None)
        if manifest is None:
            segs = [(p, None) for p in cands if os.path.exists(p)]
        else:
            for e in manifest:
                p = by_first.get(e["first_seq"])
                if p is None:
                    return bad("rotated file missing (deleted outside the keep policy): rows %d-%d"
                               % (e["first_seq"], e["last_seq"]))
                segs.append((p, e))
            claimed = {p for p, _ in segs}
            for fs, p in by_first.items():
                if p in claimed or p == self.path:
                    continue
                if isinstance(fs, int) and fs < base[0]:
                    continue  # a pruned file whose removal a crash interrupted
                if rot and fs == cur_first:
                    continue
                return bad("unexpected audit file not in the manifest", p)
        cur_file = cur_path
        if rot and cur_path == self.path and self._first_seq(self.path) in [e["first_seq"] for e in manifest]:
            cur_file = None  # the log has not been moved to .1 yet: its rows are the newest manifest entry
        rows = []
        for f, e in segs + ([(cur_file, None)] if cur_file else []):
            try:
                with open(f, "rb") as fh:
                    lines = fh.read().splitlines()
            except FileNotFoundError:
                continue
            except OSError:
                return bad("cannot read file", f)
            if e is not None and len(lines) != int(e["rows"]):
                return bad("rotated file does not match the manifest (%d rows, manifest says %d)" % (len(lines), int(e["rows"])), f)
            for i, ln in enumerate(lines):
                rows.append((f, i, ln, e))
        if outcome == "torn":
            # The partial batch (complete lines of it plus a partial last one) is rolled back by the next write.
            try:
                with open(self.path, "rb") as fh:
                    fh.seek(int(head["intent"]["offset"]))
                    k = len(fh.read().splitlines())
            except (OSError, ValueError, KeyError, TypeError):
                k = 1
            rows = rows[:-k] if k else rows
        if outcome:
            res["recovered"] = "pending: interrupted write, row " + outcome
        if outcome == "present":
            head = dict(head, count=int(head["intent"]["seq"]) + _intent_n(head["intent"]), last=head["intent"]["hash"])
        res["rows"] = len(rows)
        prev, seq = base[1], base[0]
        hashes = {}
        for k, (f, i, ln, e) in enumerate(rows):
            try:
                row = json.loads(ln.decode("utf-8"))
                h = row.pop("hash")
                if row.get("seq") != seq or row.get("prev_hash") != prev:
                    return bad("row missing, inserted or out of order", f, i)
                if not hmac.compare_digest(_row_hash(keys["chain"], row["prev_hash"], _canon(row)), str(h)):
                    return bad("row hash does not match (edited, or chain recomputed without the key)", f, i)
            except (ValueError, KeyError, TypeError, UnicodeDecodeError, AttributeError):
                return bad("row is not valid JSON", f, i)
            if e is not None and (k + 1 == len(rows) or rows[k + 1][0] != f):
                if seq != e["last_seq"] or h != e["last_hash"]:
                    return bad("rotated file does not match the manifest (last row)", f, i)
            hashes[seq] = h
            prev, seq = h, seq + 1
        if seq != head["count"] or prev != head["last"]:
            f = rows[-1][0] if rows else self.path
            return bad("log ends before the head says it should (truncated tail)", f, len(rows) and rows[-1][1] + 1)
        return self._check_anchor(res, bad, head["count"], head["last"], hashes, anchor_value)

    @staticmethod
    def _check_anchor(res, bad, count, last, hashes, anchor_value):
        if anchor_value is None:
            return res
        try:
            ac, al = int(anchor_value[0]), str(anchor_value[1])
        except (TypeError, ValueError, IndexError):
            return bad("anchor value is malformed")
        if ac > count:
            return bad("log is behind the external anchor (anchor %d rows, log %d): rolled back or deleted" % (ac, count))
        if ac == count and al != last:
            return bad("last row hash does not match the external anchor")
        if ac < count:
            if ac - 1 in hashes and hashes[ac - 1] != al:
                return bad("row %d does not match the external anchor" % (ac - 1))
            res["anchor_lag"] = count - ac
        return res
