"""Secret shapes shared by safety.redact (audit log, terminal output) and mcp_scan (config masking).

Standard library only, no side effects on import: compiled regexes and two tiny helpers.
Secret shapes only. Names and emails are NOT secrets here and stay searchable.

Each entry of SECRET_RES is (regex, value_group). value_group None means "the whole match is the
secret"; an int means "only that group is the secret" (the key name / flag before it stays visible).
"""
import re

# Lookbehind instead of \b so "xxxxAKIA..." and "srv-sk-ant-..." still match, but "task-abc" does not.
# JSON-escaped text carries a literal backslash + n/t/r before the next word ("\\nghp_..."): that "n" is a separator, not
# part of the word, so a backslash-n/t/r before the secret also counts as a boundary.
_NB = r"(?:(?<![A-Za-z0-9])|(?<=\\[ntr]))"
_BB = r"(?:\b|(?<=\\[ntr]))"

# Values after a secret-sounding key name that are not secrets (see the KEY=value entry of SECRET_RES).
_VEND = r"(?=[\s\"',;&]|\Z)"
_NUM = r"[-+]?\d[\d.,_]*"
_BENIGN = (r"(?:true|false|null|none|nil|yes|no|on|off|undefined)" + _VEND +
           r"|(?:/|~[/\\]|\.{1,2}[/\\]|[A-Za-z]:[/\\])[^\s\"',;&]*" + _VEND)
# Whole-word tests used by sessions.py before it holds a streamed KEY=value value back.
BENIGN_VALUE = re.compile(r"(?i)(?:" + _BENIGN + r")\Z")
BENIGN_NUMBER = re.compile(_NUM + r"\Z")

SECRET_RES = [
    # PEM private keys and PGP private key blocks ("-----BEGIN PGP PRIVATE KEY BLOCK-----"); public keys stay.
    (re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S), None),
    (re.compile(_NB + r"(?:sk|rk|pk)[-_](?:ant-|live_|test_|proj-)?[A-Za-z0-9_-]{12,}"), None),
    (re.compile(_NB + r"sk-[A-Za-z0-9_-]{8,}"), None),
    (re.compile(_NB + r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}|" + _NB + r"github_pat_[A-Za-z0-9_]{8,}"), None),
    (re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"), None),
    (re.compile(_NB + r"xox[abprse]-[A-Za-z0-9-]{6,}"), None),
    (re.compile(_NB + r"xapp-[A-Za-z0-9-]{8,}"), None),
    (re.compile(_NB + r"AIza[0-9A-Za-z_-]{30,}"), None),
    (re.compile(_NB + r"hf_[A-Za-z0-9]{30,}"), None),
    (re.compile(_NB + r"glpat-[A-Za-z0-9_-]{16,}"), None),
    (re.compile(_NB + r"npm_[A-Za-z0-9]{30,}"), None),
    (re.compile(_NB + r"pypi-[A-Za-z0-9_-]{16,}"), None),
    (re.compile(_NB + r"(?:whsec|rk_live|sk_live|tok_live)_[A-Za-z0-9]{8,}"), None),
    (re.compile(_NB + r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), None),
    # Atlassian API tokens (ATATT3x...)
    (re.compile(_NB + r"ATATT3[A-Za-z0-9_=-]{20,}"), None),
    # SendGrid API keys: SG.<22>.<43>
    (re.compile(_NB + r"SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"), None),
    # DigitalOcean personal / OAuth / refresh tokens
    (re.compile(_NB + r"do[opr]_v1_[a-f0-9]{64}(?![A-Za-z0-9])"), None),
    # Grafana service account tokens: glsa_<32>_<8 hex>
    (re.compile(_NB + r"glsa_[A-Za-z0-9]{32}_[A-Fa-f0-9]{8}(?![A-Za-z0-9])"), None),
    # Slack incoming webhook URLs: the T.../B.../secret path is the credential (the host stays visible)
    (re.compile(r"(?i)(hooks\.slack\.com/services/)(T[A-Z0-9]{6,15}/B[A-Z0-9]{6,15}/[A-Za-z0-9]{16,64})"), 2),
    # Azure storage connection strings: AccountKey=<base64>
    (re.compile(r"(?i)" + _BB + r"(AccountKey\s{0,4}=\s{0,4})([A-Za-z0-9+/]{16,}={0,2})"), 2),
    (re.compile(r"(?i)" + _BB + r"(bearer\s{1,32})([A-Za-z0-9._~+/=-]{8,})"), 2),
    (re.compile(r"(?i)" + _BB + r"(authorization\s{0,32}:\s{0,32}(?:basic|token|digest|bearer)?\s{0,32})([A-Za-z0-9._~+/=-]{8,})"), 2),
    # URL userinfo password: scheme://user:PASSWORD@host, also an empty user (redis://:PASSWORD@host)
    (re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{0,31}://[^/\s:@]{0,256}:)([^@\s/]{1,512})(?=@)"), 2),
    # curl -u user:PASSWORD / --user=user:PASSWORD (the user name stays; "-u user" alone has no secret)
    (re.compile(r"(?i)\bcurl\b(?:(?!\bcurl\b)[^\n]){0,400}?(?<!\S)(?:-u\s{0,8}|--user(?:\s{1,8}|=))([\"']?[^\s:\"']{0,256}:)([^\s\"']+)"), 2),
    # ... and the quoted form, where the password may hold spaces: curl -u "user:pa ss" / --user='user:pa ss'
    (re.compile(r"(?i)\bcurl\b(?:(?!\bcurl\b)[^\n]){0,400}?(?<!\S)(?:-u\s{0,8}|--user(?:\s{1,8}|=))(\"[^:\"\n]{0,256}:)([^\"\n]{1,512})"), 2),
    (re.compile(r"(?i)\bcurl\b(?:(?!\bcurl\b)[^\n]){0,400}?(?<!\S)(?:-u\s{0,8}|--user(?:\s{1,8}|=))('[^:'\n]{0,256}:)([^'\n]{1,512})"), 2),
    # mysql -pSECRET / mysqldump -pSECRET / sshpass -p SECRET (the -p<pw> style)
    (re.compile(r"(?i)\b(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b(?:(?!\b(?:mysql|mariadb))[^\n]){0,400}?(?<!\S)(-p)([^\s\"']+|\"[^\"\n]*\"|'[^'\n]*')"), 2),
    (re.compile(r"(?i)\bsshpass\s+(-p\s*)([^\s\"']+|\"[^\"\n]*\"|'[^'\n]*')"), 2),
    # --password x / --token=x / -api-key x
    (re.compile(r"(?i)(--?(?:password|passwd|token|api-?key|secret|auth-token|access-token|client-secret)(?:\s+|=))(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"']+)"), 2),
    # --private-key VALUE: masked unless the value is a key FILE path (--private-key ~/.ssh/id_ed25519 stays readable)
    (re.compile(r"(?i)(--?private-key(?:\s+|=))(?![\"']?(?:/|~[/\\]|\.{1,2}[/\\]|[A-Za-z]:[/\\]))(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"']+)"), 2),
    # KEY=value / key: value where the key name says secret
    # Starts AT the secret word (no unbounded name prefix before it) and every quantifier before the value is
    # bounded, so the scan stays linear on adversarial input (see tests/test_safety.py ReDoS budget test).
    # The value is not masked when it is a boolean / null word or a path (api_key_found: false, PWD=/c/Repo), or a
    # plain number after a token-count name (tokens: 1234, max_tokens=4096). A number after password / secret stays masked.
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|(?P<tk>token))[A-Za-z0-9_.-]{0,64})"
                r"([\"']?\s{0,16}[=:]\s{0,16})(?!(?(tk)" + _NUM + r"|(?!))" + _VEND + r"|" + _BENIGN + r")"
                r"(\"[^\"\n]*\"|'[^'\n]*'|(?:[^\s\"',;&\\]|\\(?![ntr]))+)"), 4),
]

# Text that starts a secret but may not be complete yet (used to hold a streamed partial word back).
AWS_KEY_PREFIXES = ("AKIA", "ASIA")
SECRET_PREFIX = re.compile(
    _NB + r"(?:(?:ghp|gho|ghu|ghs|ghr)_|github_pat_|sk-|(?:sk|rk|pk)_|xox[abprse]-|xapp-|hf_|glpat-|npm_|pypi-|whsec_|eyJ|ATATT3"
    r"|SG\.|do[opr]_v1_|glsa_)"
    r"|(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{0,16}\Z|" + _NB + r"AIza|-----BEGIN"
    r"|(?i:(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token)[A-Za-z0-9_.-]{0,64}\s{0,16}[=:])")

# Words after which the next word is a secret (so "Bearer" + " xyz" split across reads is still caught).
SECRET_LEAD = re.compile(
    r"(?i)(?:\bbearer|\bauthorization\s*:(?:\s*(?:basic|token|digest|bearer))?|(?<!\S)--?(?:password|passwd|token|api-?key|secret|auth-token|access-token|private-key)"
    r"|\bsshpass\s+-p|(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token)[A-Za-z0-9_.-]{0,64}\s{0,16}[=:])\s*\Z")


def secret_spans(s):
    """Sorted, merged (start, end) spans of secret text in s (value spans only for keyed patterns)."""
    spans = []
    for rx, grp in SECRET_RES:
        for m in rx.finditer(s):
            a, b = (m.span(grp) if grp else m.span())
            if b > a:
                spans.append((a, b))
    spans.sort()
    out = []
    for a, b in spans:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def mask(s, label, start=0):
    """s[start:] with every secret span replaced by label. A span that begins before start (already shown)
    still masks the part after start."""
    out, pos = [], start
    for a, b in secret_spans(s):
        if b <= start:
            continue
        a = max(a, start)
        out.append(s[pos:a])
        out.append(label)
        pos = b
    out.append(s[pos:])
    return "".join(out)
