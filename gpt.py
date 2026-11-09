"""ChatGPT accounts for the gpt-* route: a second login that takes over when the
first has used its whole quota.

Each account is one claude-code-proxy sidecar with its own login (the sidecar
holds exactly one, in the directory `CCP_CONFIG_DIR` names). The sidecar every
install already has, on `CCPROXY_GPT_UPSTREAM`, is the first account. More are
added with `ccproxy --gpt-add <name>`, which starts a second sidecar beside it
and signs it in, and are kept in `<data dir>/gpt/accounts.json`.
`CCPROXY_GPT_UPSTREAMS` (comma-separated URLs, in order) replaces the list.

Failover, not rotation. Accounts have a priority: the first one serves every
turn for as long as it can. Only the sidecar's own "usage limit reached"
refusal (HTTP 429 with `x-should-retry: false`, always sent before any content
reaches the client) takes an account out, and only until the reset time the
sidecar reports. A plain rate limit, an overload or a 5xx changes nothing. The
moment the first account's window reopens, turns go back to it.

Standard library only, like kimi.py: the launcher imports it for the add command.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

NAME_SHAPE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
FIRST_PORT = 18765
# A usage-limit window can be hours or days off. The reset the sidecar reports
# is used, but never trusted for longer than this: a refused probe costs one
# request and is retried on the next account at once, while an account blocked
# for days that was in fact restored (plan upgrade, a reading gone stale) would
# sit idle.
MAX_BLOCK = float(os.environ.get("CCPROXY_GPT_MAX_BLOCK", "1800"))
MIN_BLOCK = 30.0
# When the refusal carries no reset time.
DEFAULT_BLOCK = 600.0


def usage_limit(status, headers, text=""):
    """Seconds until the account's window reopens when this response is the
    sidecar's usage-limit refusal, else None.

    Measured on the sidecar's source (providers/codex/mod.rs usage_limit_response):
    429, `x-should-retry: false` (sent for nothing else), the reset as an epoch
    in `anthropic-ratelimit-unified-reset`, and no `retry-after`."""
    if status != 429:
        return None
    h = {str(k).lower(): v for k, v in dict(headers or {}).items()}
    if (str(h.get("x-should-retry", "")).lower() != "false"
            and "usage limit" not in (text or "").lower()):
        return None
    try:
        seconds = float(h["anthropic-ratelimit-unified-reset"]) - time.time()
    except (KeyError, TypeError, ValueError):
        seconds = DEFAULT_BLOCK
    return min(max(seconds, MIN_BLOCK), MAX_BLOCK)


# --- accounts ----------------------------------------------------------------

def accounts_path(data_dir):
    return os.path.join(data_dir, "gpt", "accounts.json")


def _read(data_dir):
    try:
        with open(accounts_path(data_dir), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return [a for a in data if isinstance(a, dict)
            and NAME_SHAPE.match(str(a.get("name", "")))
            and isinstance(a.get("port"), int)] if isinstance(data, list) else []


def _write(data_dir, entries):
    path = accounts_path(data_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".accounts.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_accounts(data_dir, primary_url):
    """[{'name', 'url'}] in priority order: the primary sidecar, then the added
    ones in the order they were added."""
    env = os.environ.get("CCPROXY_GPT_UPSTREAMS", "")
    if env.strip():
        urls = [u.strip().rstrip("/") for u in env.split(",") if u.strip()]
        return [{"name": "main" if i == 0 else f"gpt{i + 1}", "url": u}
                for i, u in enumerate(urls)]
    out = [{"name": "main", "url": primary_url.rstrip("/")}]
    for entry in _read(data_dir):
        out.append({"name": entry["name"],
                    "url": f"http://127.0.0.1:{entry['port']}"})
    return out


def signature(data_dir):
    if os.environ.get("CCPROXY_GPT_UPSTREAMS", "").strip():
        return ("env", os.environ["CCPROXY_GPT_UPSTREAMS"])
    try:
        return os.path.getmtime(accounts_path(data_dir))
    except OSError:
        return None


class Pool:
    """The accounts in priority order, and which of them are spent.

    `claim` hands out the first that is not blocked: while the first can serve,
    it serves everything. Blocks survive a rescan of the list."""

    def __init__(self, data_dir, primary_url, rescan_every=30.0):
        self.data_dir = data_dir
        # A string, or a function returning it (read at each look, so the
        # setting of the running process is the one used).
        self.primary = primary_url if callable(primary_url) else (lambda: primary_url)
        self.rescan_every = rescan_every
        self.lock = threading.Lock()
        self.accounts = []
        self.scanned_at = 0.0
        self.sig = object()

    def _rescan(self, now):
        primary = self.primary()
        changed = primary != getattr(self, "primary_seen", None)
        self.primary_seen = primary
        if (self.accounts and not changed
                and now - self.scanned_at < self.rescan_every):
            return
        self.scanned_at = now
        sig = (signature(self.data_dir), primary)
        if sig == self.sig and self.accounts:
            return
        self.sig = sig
        known = {a["url"]: a for a in self.accounts}
        merged = []
        for f in load_accounts(self.data_dir, primary):
            a = known.get(f["url"])
            if a is None:
                a = {**f, "blocked_until": 0.0}
            else:
                a["name"] = f["name"]
            merged.append(a)
        self.accounts = merged

    def snapshot(self):
        with self.lock:
            self._rescan(time.time())
            return list(self.accounts)

    def claim(self, avoid=()):
        """(account, None), or (None, seconds until one is free)."""
        now = time.time()
        with self.lock:
            self._rescan(now)
            for a in self.accounts:
                if a["blocked_until"] <= now and a["url"] not in avoid:
                    return a, None
            if not self.accounts:
                return None, None
            return None, max(1.0, min(a["blocked_until"]
                                      for a in self.accounts) - now)

    def block(self, acct, seconds):
        with self.lock:
            until = time.time() + seconds
            if until > acct["blocked_until"]:
                acct["blocked_until"] = until
        print(f"ccproxy: GPT account {acct['name']} is out of quota; turns go "
              f"to the next one for {seconds:.0f}s", flush=True)

    def status(self):
        """For the dashboard and --gpt-list: name, and for how long blocked."""
        now = time.time()
        with self.lock:
            self._rescan(now)
            return [{"name": a["name"], "url": a["url"],
                     "blocked_for": max(0, round(a["blocked_until"] - now))}
                    for a in self.accounts]


# --- ccproxy --gpt-add / --gpt-list / --gpt-remove ----------------------------

def sidecar_binary():
    return (shutil.which("claude-code-proxy")
            or os.path.expanduser("~/.local/bin/claude-code-proxy"))


def config_dir(data_dir, name):
    return os.path.join(data_dir, "gpt", name)


def unit_name(name):
    return f"claude-code-proxy-{name}.service"


def unit_path(name):
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user", unit_name(name))


def render_unit(binary, port, cfg):
    """The packaged unit (sidecar/claude-code-proxy.service) for another port and
    another login directory."""
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "sidecar", "claude-code-proxy.service"),
              encoding="utf-8") as fh:
        text = fh.read()
    text = text.replace("@BIN@", binary).replace("@PORT@", str(port))
    text = text.replace("Description=claude-code-proxy sidecar:",
                        f"Description=claude-code-proxy sidecar (second ChatGPT login {port}):")
    return text.replace("[Service]\n", f"[Service]\nEnvironment=CCP_CONFIG_DIR={cfg}\n", 1)


def _auth_account(binary, cfg):
    """The account id the sidecar on `cfg` is signed in to, or None."""
    env = dict(os.environ)
    if cfg:
        env["CCP_CONFIG_DIR"] = cfg
    done = subprocess.run([binary, "codex", "auth", "status"], env=env,
                          check=False, capture_output=True, text=True)
    match = re.search(r"Account:\s*(\S+)", done.stdout or "")
    return match.group(1) if done.returncode == 0 and match else None


def _has_own_login(cfg):
    return os.path.isfile(os.path.join(cfg, "codex", "auth.json"))


def add(data_dir, name, primary_url, device=False):
    name = (name or "").strip().lower() or "gpt2"
    if not NAME_SHAPE.match(name) or name == "main":
        print("ccproxy: an account name is lowercase letters, digits and "
              "dashes, and not 'main'", file=sys.stderr)
        return 2
    binary = sidecar_binary()
    if not os.path.isfile(binary):
        print(f"ccproxy: no sidecar at {binary}: run `python3 install.py --gpt`",
              file=sys.stderr)
        return 1
    entries = _read(data_dir)
    if any(e["name"] == name for e in entries):
        print(f"ccproxy: GPT account {name} already exists "
              f"(ccproxy --gpt-remove {name} first)", file=sys.stderr)
        return 1
    systemd = sys.platform.startswith("linux") and shutil.which("systemctl")
    first_port = int(primary_url.rsplit(":", 1)[-1]) if primary_url.rsplit(":", 1)[-1].isdigit() else FIRST_PORT
    port = max([first_port] + [e["port"] for e in entries]) + 1
    cfg = config_dir(data_dir, name)
    os.makedirs(cfg, mode=0o700, exist_ok=True)
    env = dict(os.environ, CCP_CONFIG_DIR=cfg)
    print(f"ccproxy: sign in to the ChatGPT account that should come second "
          f"({name}). "
          + ("A code is shown to enter on the ChatGPT page." if device else
             "A browser opens (`--device` for a code instead, on a machine "
             "without one)."), flush=True)
    if subprocess.run([binary, "codex", "auth", "device" if device else "login"], env=env,
                      check=False).returncode != 0:
        print("ccproxy: sign-in failed; nothing was added", file=sys.stderr)
        return 1
    mine, main = _auth_account(binary, cfg), _auth_account(binary, None)
    if not _has_own_login(cfg) or mine is None:
        print("ccproxy: the sidecar did not save a login of its own; nothing "
              "was added", file=sys.stderr)
        return 1
    if main is not None and mine == main:
        print("ccproxy: that is the same ChatGPT account as the first one; a "
              "second account is the point, so nothing was added. Sign in to "
              "another account.", file=sys.stderr)
        return 1
    entries.append({"name": name, "port": port, "config_dir": cfg})
    _write(data_dir, entries)
    if systemd:
        unit = unit_path(name)
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        with open(unit, "w", encoding="utf-8") as fh:
            fh.write(render_unit(binary, port, cfg))
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        done = subprocess.run(["systemctl", "--user", "enable", "--now",
                               unit_name(name)], check=False)
        if done.returncode != 0:
            print(f"ccproxy: could not start {unit_name(name)}; start the sidecar "
                  f"yourself:\n  CCP_CONFIG_DIR={cfg} CCP_BIND_ADDRESS=127.0.0.1 "
                  f"CCP_CODEX_SERVER_COMPACTION=1 {binary} serve --no-monitor "
                  f"--port {port}", file=sys.stderr)
            return 1
    else:
        print(f"ccproxy: no systemd here. Run the second sidecar yourself:\n"
              f"  CCP_CONFIG_DIR={cfg} CCP_BIND_ADDRESS=127.0.0.1 "
              f"CCP_CODEX_SERVER_COMPACTION=1 {binary} serve --no-monitor "
              f"--port {port}")
    print(f"ccproxy: GPT account {name} added (port {port}). It takes over when "
          f"the first account is out of quota, and gives back as soon as that "
          f"one is reset. The service picks it up within 30 seconds.")
    return 0


def list_accounts(data_dir, primary_url):
    binary = sidecar_binary()
    rows = load_accounts(data_dir, primary_url)
    entries = {e["name"]: e for e in _read(data_dir)}
    for i, a in enumerate(rows, 1):
        cfg = entries.get(a["name"], {}).get("config_dir")
        who = _auth_account(binary, cfg) if os.path.isfile(binary) else None
        try:
            with urllib.request.urlopen(a["url"] + "/health", timeout=2):
                up = "up"
        except urllib.error.HTTPError:
            up = "up"
        except (urllib.error.URLError, OSError):
            up = "down"
        print(f"{i}. {a['name']:<10} {a['url']:<26} sidecar {up:<5} "
              f"login {who or 'none'}")
    if len(rows) == 1:
        print("one account: add a second with `ccproxy --gpt-add <name>`")
    return 0


def remove(data_dir, name):
    entries = _read(data_dir)
    keep = [e for e in entries if e["name"] != name]
    if len(keep) == len(entries):
        print(f"ccproxy: no GPT account named {name}", file=sys.stderr)
        return 1
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now",
                        unit_name(name)], check=False, capture_output=True)
        try:
            os.unlink(unit_path(name))
        except OSError:
            pass
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    _write(data_dir, keep)
    print(f"ccproxy: GPT account {name} removed from the failover; its login "
          f"is kept in {config_dir(data_dir, name)} (delete it to sign out)")
    return 0


def main(flag, rest, data_dir, primary_url):
    """`ccproxy --gpt-add [name]`, `--gpt-list`, `--gpt-remove name`."""
    if flag == "--gpt-add":
        names = [a for a in rest if a != "--device"]
        return add(data_dir, names[0] if names else None, primary_url,
                   device="--device" in rest)
    if flag == "--gpt-list":
        return list_accounts(data_dir, primary_url)
    if flag == "--gpt-remove":
        if not rest:
            print("usage: ccproxy --gpt-remove <name>", file=sys.stderr)
            return 2
        return remove(data_dir, rest[0])
    return 2
