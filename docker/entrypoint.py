#!/usr/bin/env python3
"""Container entrypoint for the Home Assistant add-on.

An add-on gets one persistent directory, /data, and a brand new image on every
upgrade. So there are four jobs before the assistant can say a word:

  options   turn /data/options.json into the environment assistant/config.py
            expects, which on the VPS comes from the systemd EnvironmentFile
  seed      copy the image's code onto /data/paia, keeping every
            directory that holds state (memory, routines, models, ...), and
            take in memory and routines dropped under the share's import/
  own       code owned by root and unwritable; state owned by `assistant`
  drop      run the assistant as `assistant`, never as root

Why the code is *copied* onto the volume instead of staying in the image with
the mutable directories symlinked in: assistant/policy.py canonicalises every
path with os.path.realpath before deciding, so a symlink pointing out of the
assistant's root collapses to a path outside it and every single write is
refused. ASSISTANT_ROOT has to be one real directory tree.

That copy also has to preserve the property the systemd unit gets from
ReadOnlyPaths: the process running the model cannot rewrite the code, the
identity files, or what runs next boot. Here the filesystem does it by
ownership -- the tree is root-owned and mode 0444/0555, and only the
directories the policy allows writes into belong to `assistant`.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

SRC = Path(os.environ.get("ASSISTANT_SRC", "/opt/paia-src"))
# Empty templates for the owner's instance: briefs, wiki skeleton, disabled
# routines. The real ones are never in the image (see .dockerignore).
DEFAULTS = SRC / "defaults"
ROOT = Path(os.environ.get("ASSISTANT_ROOT", "/data/paia"))
DATA = Path("/data")
OPTIONS = DATA / "options.json"
HOME = Path(os.environ.get("HOME", "/data/home"))
# `addon_config: rw` in addon/config.yaml, which the supervisor mounts here and
# surfaces to the owner as /addon_configs/<slug> in the file editor and over Samba.
# It is how context/ stays theirs: the briefs are editable without rebuilding the
# image, and are copied in read-only at every start.
CONFIG = Path("/config")
USER = "assistant"

# Seeded on first boot and never overwritten afterwards: this is state, and an
# upgrade that replaced it would throw away the memory, the routines the owner
# enabled and the skills the assistant wrote. New entries the image ships --
# a routine added upstream, a new skill -- do appear, because seeding is per
# child: what exists is left alone, what is missing is copied in.
KEEP = (
    "memory",
    "routines",
    "inbox",
    "state",
    "models",
    "scripts/proposals",
    ".claude/skills",
)

# Inside KEEP, but what the image ships here wins at every start. A skill in
# the repo is the owner's method, versioned in git: seeding it only when missing
# meant an edit to a skill already on the volume -- coach's SKILL.md, say --
# never reached the running assistant. The cost: an edit the assistant made
# on the volume to a skill the image also ships is overwritten on restart.
# Its own skills, which the image does not ship, are kept.
SHIPPED_WIN = (".claude/skills",)

# Owned by `assistant` and writable. The first four are the process's own
# state; the last three are the only paths assistant/policy.py lets the model
# write, and they are listed there as _WRITE_ROOTS.
WRITABLE = KEEP

# Owned by `assistant` but only one level deep, so the CLI can drop a file
# beside the code without being able to modify any of it.
OPEN_DIRS = (".", ".claude")

# option name in /data/options.json -> environment variable in .env.example
OPTION_ENV = {
    "claude_oauth_token": "CLAUDE_CODE_OAUTH_TOKEN",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "openrouter_search_model": "OPENROUTER_SEARCH_MODEL",
    "openrouter_images": "OPENROUTER_IMAGES",
    "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
    "telegram_allowed_user_ids": "TELEGRAM_ALLOWED_USER_IDS",
    "model": "ASSISTANT_MODEL",
    "owner_name": "OWNER_NAME",
    "owner_language": "OWNER_LANGUAGE",
    "skills": "ASSISTANT_SKILLS",
    "drive_allowed_folders": "DRIVE_ALLOWED_FOLDERS",
    "drive_write_folders": "DRIVE_WRITE_FOLDERS",
    "web_fetch_allowed_domains": "WEB_FETCH_ALLOWED_DOMAINS",
    "scraper_url": "SCRAPER_URL",
    "scraper_token": "SCRAPER_TOKEN",
    "google_client_id": "GOOGLE_OAUTH_CLIENT_ID",
    "google_client_secret": "GOOGLE_OAUTH_CLIENT_SECRET",
    "intervals_api_key": "INTERVALS_API_KEY",
    "intervals_athlete_id": "INTERVALS_ATHLETE_ID",
    "hrv_cutover_date": "HRV_CUTOVER_DATE",
    "whisper_model": "WHISPER_MODEL",
    "whisper_language": "WHISPER_LANGUAGE",
    "recall_embed": "RECALL_EMBED",
    "smtp_host": "SMTP_HOST",
    "smtp_port": "SMTP_PORT",
    "smtp_user": "SMTP_USER",
    "smtp_password": "SMTP_PASSWORD",
    "smtp_from": "SMTP_FROM",
    "smtp_to": "SMTP_TO",
    "mail_to": "MAIL_TO",
    "smtp_tls": "SMTP_TLS",
}

_stopping = False


def log(message: str) -> None:
    print(f"[entrypoint] {message}", flush=True)


# -- options ---------------------------------------------------------------


def _flatten(value: object) -> str | None:
    """One option value as the environment wants it, or None to leave it out.

    Absent and empty are the same thing here: assistant/config.py treats an
    empty GWS_BIN or DRIVE_ALLOWED_FOLDERS as a deliberate choice, and an
    option the user never filled in should not look like one.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, list):
        joined = ",".join(str(v).strip() for v in value if str(v).strip())
        return joined or None
    text = str(value).strip()
    return text or None


def build_env() -> dict[str, str]:
    options: dict = {}
    if OPTIONS.is_file():
        try:
            options = json.loads(OPTIONS.read_text())
        except (OSError, ValueError) as exc:
            raise SystemExit(f"cannot read {OPTIONS}: {exc}")
    else:
        log(f"{OPTIONS} not found -- falling back to the process environment")

    env = {
        "PATH": os.environ.get("PATH", "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(HOME),
        "ASSISTANT_ROOT": str(ROOT),
        "PYTHONUNBUFFERED": "1",
        # A bare name resolves through PATH, which the child does inherit, but
        # being explicit here is what .env.example asks for on a server.
        "GWS_BIN": "/usr/local/bin/gws",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": os.environ.get("TZ", "UTC"),
    }
    if CONFIG.is_dir():
        # /accept writes accepted briefs here (assistant/proposals.py); the
        # supervisor syncs them into the read-only context/ the model reads.
        env["ASSISTANT_CONTEXT_TARGET"] = str(CONFIG / "context")
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY",
                 "TELEGRAM_BOT_TOKEN",
                 "TELEGRAM_ALLOWED_USER_IDS", "ASSISTANT_MODEL", "ASSISTANT_SKILLS"):
        if os.environ.get(name):
            env[name] = os.environ[name]

    for option, variable in OPTION_ENV.items():
        flat = _flatten(options.get(option))
        if flat is not None:
            env[variable] = flat

    _apply_llm(options, env)

    # Both credential types set is the failure .env.example warns about:
    # ANTHROPIC_API_KEY wins and a stale one silently shadows a good token.
    if env.get("ANTHROPIC_API_KEY") and env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        raise SystemExit(
            "both anthropic_api_key and claude_oauth_token are set. They are "
            "different credential types and the API key takes precedence, so "
            "leave exactly one of them filled in."
        )
    claude = env.get("ANTHROPIC_API_KEY") or env.get("CLAUDE_CODE_OAUTH_TOKEN")
    # The OpenRouter key picks the other brain outright (assistant/config.py),
    # so a Claude credential beside it would sit unused and look like it
    # mattered. One brain, one credential.
    if claude and env.get("OPENROUTER_API_KEY"):
        raise SystemExit(
            "both a Claude credential and openrouter_api_key are set. The "
            "OpenRouter key switches the assistant to OpenRouter, so leave "
            "exactly one kind filled in."
        )
    if not claude and not env.get("OPENROUTER_API_KEY"):
        raise SystemExit(
            "no model credential. Pick llm_provider and fill in llm_credential: "
            "claude_subscription (`claude setup-token`, sk-ant-oat...), "
            "anthropic_api (console.anthropic.com, sk-ant-api...), or "
            "openrouter (openrouter.ai, sk-or-..., with an OpenRouter slug in model)."
        )
    # Checked here rather than left to assistant/config.py: _require() there
    # raises inside the supervised child, which would restart on a five second
    # loop and bury the reason in the log.
    if not env.get("TELEGRAM_BOT_TOKEN"):
        raise SystemExit("option 'telegram_bot_token' is empty and the add-on "
                         "cannot start without it")
    # Empty is fine: the assistant opens pairing and prints its code in the
    # Log tab (assistant/pairing.py). Filled in, every entry must be an id.
    for raw in env.get("TELEGRAM_ALLOWED_USER_IDS", "").split(","):
        if raw.strip() and not raw.strip().isdigit():
            raise SystemExit(
                f"telegram_allowed_user_ids: '{raw.strip()}' is not a numeric "
                "Telegram user id. Leave the list empty to pair from the chat "
                "with the code the Log tab shows."
            )
    # The Google client for /google (assistant/google_login.py): both or
    # neither, and the id in the shape Google prints, because a pasted
    # project number or a secret in the id field otherwise surfaces only as a
    # Google error page on the owner's phone.
    google_id = env.get("GOOGLE_OAUTH_CLIENT_ID", "")
    if bool(google_id) != bool(env.get("GOOGLE_OAUTH_CLIENT_SECRET")):
        raise SystemExit("google_client_id and google_client_secret go together: "
                         "fill in both, or neither.")
    if google_id and not google_id.endswith(".apps.googleusercontent.com"):
        raise SystemExit("google_client_id should end in .apps.googleusercontent.com: "
                         "copy the Client ID of the Desktop client, not the project id.")
    # assistant/config.py makes the same check, but inside the supervised
    # child, where it would restart every five seconds instead of saying why.
    if env.get("OPENROUTER_API_KEY") and "/" not in env.get("ASSISTANT_MODEL", ""):
        raise SystemExit(
            f"model is '{env.get('ASSISTANT_MODEL', '')}', which is not an "
            "OpenRouter slug. With OpenRouter set model to vendor/model-name, "
            "e.g. deepseek/deepseek-chat."
        )
    return env


# llm_provider -> the one variable its credential lands in, and the prefix
# that credential carries. Anthropic's two share `sk-ant-`, so the full
# prefix is what tells a subscription token from a metered key.
LLM_PROVIDERS = {
    "claude_subscription": ("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat"),
    "anthropic_api": ("ANTHROPIC_API_KEY", "sk-ant-api"),
    "openrouter": ("OPENROUTER_API_KEY", "sk-or-"),
}
_LEGACY_CREDENTIALS = ("claude_oauth_token", "anthropic_api_key", "openrouter_api_key")


def _apply_llm(options: dict, env: dict[str, str]) -> None:
    """Map llm_provider + llm_credential onto exactly one variable.

    The pair counts only once llm_credential is filled in. The Supervisor
    merges new defaults into saved options, so an install from before the
    pair arrives here with llm_provider set and no credential -- that is the
    legacy path, and the three old fields keep working untouched.
    """
    credential = _flatten(options.get("llm_credential"))
    if credential is None:
        return
    provider = _flatten(options.get("llm_provider"))
    if provider not in LLM_PROVIDERS:
        raise SystemExit(
            f"llm_provider is '{provider or ''}'. Pick one of: "
            f"{', '.join(LLM_PROVIDERS)}."
        )
    legacy = [name for name in _LEGACY_CREDENTIALS if _flatten(options.get(name))]
    if legacy:
        raise SystemExit(
            f"llm_credential is filled in and so is {', '.join(legacy)}. "
            "llm_credential replaces the old fields: empty them and keep one."
        )
    variable, prefix = LLM_PROVIDERS[provider]
    if not credential.startswith(prefix):
        owner = next((name for name, (_, p) in LLM_PROVIDERS.items()
                      if credential.startswith(p)), None)
        hint = (f"It looks like a credential for {owner}: set llm_provider to {owner}."
                if owner else f"A {provider} credential starts with {prefix}.")
        raise SystemExit(f"llm_credential does not match llm_provider {provider}. {hint}")
    # The process environment may still carry a credential of another kind;
    # the options say which one this install uses.
    for other, _ in LLM_PROVIDERS.values():
        env.pop(other, None)
    env[variable] = credential


# -- seeding ---------------------------------------------------------------


def _copy(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=False)
    else:
        shutil.copy2(src, dst)


def _seed_children(src: Path, dst: Path) -> None:
    """Fill in what is missing, touch nothing that is already there."""
    dst.mkdir(parents=True, exist_ok=True)
    if not src.is_dir():
        return
    for child in sorted(src.iterdir()):
        target = dst / child.name
        if not target.exists():
            _copy(child, target)


def _sync(src: Path, dst: Path, rel: str = "") -> None:
    if rel in SHIPPED_WIN:
        # Each skill the image ships is replaced whole; skills only on the
        # volume -- the ones the assistant wrote -- are left alone.
        dst.mkdir(parents=True, exist_ok=True)
        for child in sorted(src.iterdir()):
            _sync(child, dst / child.name, f"{rel}/{child.name}")
        return
    if rel in KEEP:
        _seed_children(src, dst)
        return
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        names = {c.name for c in src.iterdir()}
        # Anything the image no longer ships goes, so an upgrade that deletes
        # a module does not leave it behind to be imported.
        for stale in dst.iterdir():
            if stale.name in names:
                continue
            if f"{rel}/{stale.name}".lstrip("/") in KEEP:
                continue
            if stale.is_dir() and not stale.is_symlink():
                shutil.rmtree(stale, ignore_errors=True)
            else:
                stale.unlink(missing_ok=True)
        for child in sorted(src.iterdir()):
            _sync(child, dst / child.name, f"{rel}/{child.name}".lstrip("/"))
        return
    if dst.is_dir() and not dst.is_symlink():
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copy2(src, dst)


def seed() -> None:
    if not SRC.is_dir():
        raise SystemExit(f"no source tree at {SRC}")
    log(f"seeding {ROOT} from {SRC}")
    ROOT.mkdir(parents=True, exist_ok=True)
    for entry in sorted(SRC.iterdir()):
        if entry.name == "defaults":
            continue
        _sync(entry, ROOT / entry.name, entry.name)
    for rel in KEEP:
        (ROOT / rel).mkdir(parents=True, exist_ok=True)
    # memory/raw is deliberately not in the image (see .dockerignore) and the
    # transport expects it to exist.
    (ROOT / "memory" / "raw").mkdir(parents=True, exist_ok=True)
    # The image carries no one's memory or routines, only the empty shapes in
    # defaults/. Per file and only when missing, like the rest of KEEP: a page
    # the owner already has is theirs, a page a new release adds shows up.
    for rel in ("memory/wiki", "routines"):
        _seed_children(DEFAULTS / rel, ROOT / rel)
    _seed_briefs()


def _seed_briefs() -> None:
    """Let context/ be edited from outside the image.

    ROT.md is explicit that context/ is the owner's and the assistant only applies
    it -- but inside a container the image is the assistant's, so a brief they
    cannot edit without a rebuild is a brief they do not own. The add-on
    config share is the way out: the image seeds it once, and from then on
    what is in there is what the assistant reads.
    """
    if not CONFIG.is_dir():
        # Outside Home Assistant there is no share to edit them in: the
        # template briefs are all there is, re-seeded at every start.
        _seed_children(DEFAULTS / "context", ROOT / "context")
        return
    briefs = CONFIG / "context"
    if not briefs.exists():
        log(f"seeding {briefs} with the template briefs from the image")
        _copy(DEFAULTS / "context", briefs)
    _sync(briefs, ROOT / "context", "context")


def _briefs_mtime() -> float:
    """Newest change under the share's context/, 0 when there is none."""
    briefs = CONFIG / "context"
    if not briefs.is_dir():
        return 0.0
    stamps = [briefs.stat().st_mtime]
    stamps += [p.stat().st_mtime for p in briefs.rglob("*") if not p.is_symlink()]
    return max(stamps)


def sync_briefs_if_changed(last: float) -> float:
    """Bring context/ in line with the share when the share moved.

    Two writers reach the share while the assistant runs: the owner, over
    Samba or an editor, and /accept, which writes a brief the owner accepted
    in chat. Either way the model reads ROOT/context, which stays root-owned
    and read-only, so the copy happens here, as root, and the mode is put
    back. Without this, a brief edit waited for a restart.
    """
    stamp = _briefs_mtime()
    if stamp <= last:
        return last
    _sync(CONFIG / "context", ROOT / "context", "context")
    _walk(ROOT / "context", 0, 0, dir_mode=0o555, file_mode=0o444)
    log("context/ synced from the share")
    return stamp


# What the owner may hand in through the share. Everything else under import/
# is left there and named in the log: code and identity come from the image,
# briefs from context/, and the share is not a back door to either.
IMPORTABLE = ("memory/wiki", "memory/raw", "routines")


def import_state() -> None:
    """Move an existing instance's memory and routines onto the volume, once.

    /data is out of the share's reach on purpose, so a migration from a laptop
    or the VPS lands in the config folder under import/ instead. Files overwrite
    what is on the volume -- this is the owner replacing the empty skeleton --
    and import/ is removed afterwards, so personal data does not stay on a
    share anything on the LAN can read, and the next start does not import
    the same snapshot over newer memory.

    Only regular `.md` files are taken. A symlink is skipped: the share is
    writable from outside, and one pointing at /data/options.json would copy
    the tokens into the wiki, where the model reads.
    """
    inbox = CONFIG / "import"
    if not inbox.is_dir() or inbox.is_symlink():
        return
    log(f"importing state from {inbox}")
    for rel in IMPORTABLE:
        src = inbox / rel
        if not src.is_dir() or src.is_symlink():
            continue
        dst = ROOT / rel
        dst.mkdir(parents=True, exist_ok=True)
        count = 0
        for child in sorted(src.iterdir()):
            if child.is_symlink() or not child.is_file() or child.suffix != ".md" or child.name.startswith("."):
                log(f"  skipped {child.relative_to(inbox)}")
                continue
            target = dst / child.name
            if target.is_symlink() or target.is_dir():
                log(f"  skipped {child.relative_to(inbox)}: target is not a file")
                continue
            shutil.copyfile(child, target)
            count += 1
        log(f"  {rel}: {count} files")
    leftovers = sorted(
        str(p.relative_to(inbox))
        for p in inbox.rglob("*")
        if p.is_file() and not any(p.relative_to(inbox).as_posix().startswith(r + "/") for r in IMPORTABLE)
    )
    for path in leftovers:
        log(f"  dropped {path}: only {', '.join(IMPORTABLE)} are imported")
    shutil.rmtree(inbox)
    log(f"removed {inbox}")


# -- ownership -------------------------------------------------------------


def _walk(path: Path, uid: int, gid: int, dir_mode: int, file_mode: int) -> None:
    if path.is_symlink():
        return
    os.chown(path, uid, gid)
    if path.is_dir():
        os.chmod(path, dir_mode)
        for child in path.iterdir():
            _walk(child, uid, gid, dir_mode, file_mode)
    else:
        os.chmod(path, file_mode)


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    """Ownership only, modes untouched -- HOME holds executables."""
    if path.is_symlink() or not path.exists():
        return
    os.chown(path, uid, gid)
    if path.is_dir():
        for child in path.iterdir():
            _chown_tree(child, uid, gid)


def own(uid: int, gid: int) -> None:
    """Give the filesystem the same shape the systemd unit enforces.

    Code, identity and rules: root, read-only. State: `assistant`. The process
    that runs the model is not root, so no tool call and no injected
    instruction can rewrite what the assistant is or what it runs next boot --
    even if assistant/policy.py were bypassed entirely.
    """
    _walk(ROOT, 0, 0, dir_mode=0o555, file_mode=0o444)
    for rel in OPEN_DIRS:
        directory = ROOT / rel
        if directory.is_dir():
            os.chown(directory, uid, gid)
            os.chmod(directory, 0o755)
    for rel in WRITABLE:
        directory = ROOT / rel
        if directory.exists():
            _walk(directory, uid, gid, dir_mode=0o750, file_mode=0o640)
    # The share's briefs belong to the process so /accept can write them.
    # The model still cannot: policy treats any path outside ROOT as secret,
    # and ROOT/context -- what it reads -- stays root's.
    if (CONFIG / "context").is_dir():
        _walk(CONFIG / "context", uid, gid, dir_mode=0o750, file_mode=0o640)
    HOME.mkdir(parents=True, exist_ok=True)
    os.chmod(HOME, 0o700)
    # Anything root left behind here -- an `npm` or a `gws auth login` run
    # through `docker exec` without dropping to this account first -- makes the
    # next start fail with EACCES somewhere unhelpful. Heal it rather than
    # explain it.
    _chown_tree(HOME, uid, gid)


# -- running ---------------------------------------------------------------


def _demote(uid: int, gid: int):
    def apply() -> None:
        os.setgid(gid)
        os.initgroups(USER, gid)
        os.setuid(uid)
        os.umask(0o027)
    return apply


def spawn(argv: list[str], env: dict[str, str], uid: int, gid: int) -> subprocess.Popen:
    return subprocess.Popen(
        argv,
        cwd=str(ROOT),
        env=env,
        preexec_fn=_demote(uid, gid),  # noqa: PLW1509 - single-threaded parent
        stdin=subprocess.DEVNULL,
    )


def install_claude_mem(env: dict[str, str], uid: int, gid: int) -> None:
    """One-shot, on the first boot of a fresh volume.

    claude-mem is what .claude/settings.json enables; installing it writes the
    plugin and its store under HOME, which lives on /data. A failure here is
    logged and survived: the wiki and the raw log are the memory tiers ROT.md
    calls authoritative, and both work without it.
    """
    marker = HOME / ".claude-mem-installed"
    if marker.exists():
        return
    log("installing claude-mem (first boot on this volume)")
    try:
        result = subprocess.run(
            ["claude-mem", "install"],
            cwd=str(ROOT), env=env, preexec_fn=_demote(uid, gid),
            stdin=subprocess.DEVNULL, timeout=600,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"claude-mem install failed: {exc} -- continuing without it")
        return
    if result.returncode != 0:
        log(f"claude-mem install exited {result.returncode} -- continuing without it")
        return
    marker.touch()
    os.chown(marker, uid, gid)


def _env_lines(path: Path, key: str, value: str | None) -> None:
    """Set or drop one KEY=value line, keeping every other line as it was."""
    lines = path.read_text().splitlines() if path.is_file() else []
    kept = [line for line in lines if not line.startswith(f"{key}=")]
    if value is not None:
        kept.append(f"{key}={value}")
    if kept == lines:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in kept))
    os.chmod(path, 0o600)


def _ours(credentials: Path) -> bool:
    """A credentials file this entrypoint wrote: a bare token, no refresh token.

    One a real `claude` login left behind carries a refreshToken and is left
    alone -- it is a better credential than anything written here.
    """
    try:
        oauth = json.loads(credentials.read_text()).get("claudeAiOauth") or {}
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(oauth, dict) and "refreshToken" not in oauth


def observer_credentials(env: dict[str, str], uid: int, gid: int) -> None:
    """Hand the add-on's Claude credential to claude-mem's observer, every boot.

    The observer does not inherit the bot's environment: claude-mem strips
    ANTHROPIC_API_KEY and CLAUDE_CODE_OAUTH_TOKEN from it on purpose, takes an
    API key only from ~/.claude-mem/.env, and looks for a subscription login
    in ~/.claude/.credentials.json, then the OS keychain (no `secret-tool`
    here). Without one of those it runs `claude` signed out and every
    observation fails with "could not authenticate the observer". Rewritten
    at each start so a changed or rotated credential follows.
    """
    mem_env = HOME / ".claude-mem" / ".env"
    credentials = HOME / ".claude" / ".credentials.json"
    key = env.get("ANTHROPIC_API_KEY")
    token = env.get("CLAUDE_CODE_OAUTH_TOKEN")

    _env_lines(mem_env, "ANTHROPIC_API_KEY", key or None)
    if token and not key:
        if not credentials.exists() or _ours(credentials):
            credentials.parent.mkdir(parents=True, exist_ok=True)
            credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}))
            os.chmod(credentials, 0o600)
    elif credentials.exists() and _ours(credentials):
        credentials.unlink()

    for path in (mem_env, credentials, mem_env.parent, credentials.parent):
        if path.exists():
            os.chown(path, uid, gid)


def _next_distill(hour: int, after: datetime) -> datetime:
    when = after.replace(hour=hour, minute=30, second=0, microsecond=0)
    return when if when > after else when + timedelta(days=1)


def supervise(env: dict[str, str], uid: int, gid: int, distill_hour: int | None) -> int:
    """Restart the assistant if it dies; run the distiller once a night.

    The systemd deploy gets both from the unit and the timer. In a container
    there is one process, so this loop is the unit: Restart=always for the
    assistant, OnCalendar for scripts/distill.py.
    """
    argv = [sys.executable, "-m", "assistant.main"]
    child = spawn(argv, env, uid, gid)
    log(f"assistant started, pid {child.pid}")

    distiller: subprocess.Popen | None = None
    briefs = _briefs_mtime()
    due = _next_distill(distill_hour, datetime.now()) if distill_hour is not None else None
    if due is not None:
        log(f"nightly distillation at {due:%Y-%m-%d %H:%M}")

    while not _stopping:
        time.sleep(2)
        try:
            briefs = sync_briefs_if_changed(briefs)
        except OSError as exc:
            log(f"context/ sync failed: {exc}")
        if child.poll() is not None:
            log(f"assistant exited with {child.returncode}, restarting in 5s")
            time.sleep(5)
            if _stopping:
                break
            child = spawn(argv, env, uid, gid)
            log(f"assistant started, pid {child.pid}")
        if distiller is not None and distiller.poll() is not None:
            log(f"distillation finished with {distiller.returncode}")
            distiller = None
        if due is not None and datetime.now() >= due:
            due = _next_distill(distill_hour, datetime.now())
            if distiller is None:
                log("running scripts/distill.py")
                distiller = spawn(
                    [sys.executable, "scripts/distill.py"], env, uid, gid
                )

    for process in (distiller, child):
        if process is None or process.poll() is not None:
            continue
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
    return 0


def main() -> int:
    global _stopping

    def stop(signum, _frame) -> None:
        global _stopping
        log(f"signal {signum}, shutting down")
        _stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    if os.geteuid() != 0:
        raise SystemExit("entrypoint must start as root: it drops privileges itself")

    env = build_env()
    options: dict = {}
    if OPTIONS.is_file():
        options = json.loads(OPTIONS.read_text())
    account = pwd.getpwnam(USER)

    seed()
    if CONFIG.is_dir():
        import_state()
    own(account.pw_uid, account.pw_gid)
    install_claude_mem(env, account.pw_uid, account.pw_gid)
    observer_credentials(env, account.pw_uid, account.pw_gid)

    hour = options.get("distill_hour")
    distill_hour = int(hour) if isinstance(hour, int) and 0 <= hour <= 23 else None
    if distill_hour is None:
        log("nightly distillation disabled")

    log(f"root={ROOT} user={USER} model={env.get('ASSISTANT_MODEL', 'default')}")
    return supervise(env, account.pw_uid, account.pw_gid, distill_hour)


if __name__ == "__main__":
    sys.exit(main())
