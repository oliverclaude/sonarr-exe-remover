#!/usr/bin/env python3
"""Install the 5-minute timer, filling in this machine's paths and account.

The unit in git only has placeholders. The account, group, interpreter, and
script path are written into the systemd directory on this machine, never
back into the repository.
"""

from __future__ import annotations

import argparse
import grp
import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy"
SERVICE_NAME = "sonarr-exe-remover.service"
TIMER_NAME = "sonarr-exe-remover.timer"
PLACEHOLDER = re.compile(r"@[A-Z0-9_]+@")
SAFE_ACCOUNT = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")


def quote_exec(value: str) -> str:
    if not value or "\n" in value or "\r" in value:
        raise RuntimeError("Refusing an empty or multi-line unit value")
    if re.fullmatch(r"[A-Za-z0-9_./:+-]+", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_service(template: str, python: str, script: str, user: str | None, group: str | None) -> str:
    """Fill in the interpreter and script. Add User and Group only for a system unit."""
    if (user is None) != (group is None):
        raise RuntimeError("A system unit needs both an account and a group")
    if user is not None and (not SAFE_ACCOUNT.fullmatch(user) or not SAFE_ACCOUNT.fullmatch(group or "")):
        raise RuntimeError("Refusing an unusual account or group name")
    rendered = template.replace("@PYTHON@", quote_exec(python)).replace("@SCRIPT@", quote_exec(script))
    leftover = PLACEHOLDER.findall(rendered)
    if leftover:
        raise RuntimeError(f"Service template still has placeholders: {', '.join(leftover)}")
    if user is None:
        if re.search(r"(?m)^(User|Group)=", rendered):
            raise RuntimeError("Service template must not name an account")
        return rendered if rendered.endswith("\n") else rendered + "\n"
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered.replace("[Service]\n", f"[Service]\nUser={user}\nGroup={group}\n", 1)


def cron_without_remover(crontab: str) -> str:
    kept = [line for line in crontab.splitlines() if "sonarr_exe_remover.py" not in line]
    if not any(line.strip() for line in kept):
        return ""
    return "\n".join(kept).rstrip() + "\n"


def inside_repository(path: Path, repo: Path) -> bool:
    try:
        path.resolve().relative_to(repo.resolve())
    except ValueError:
        return False
    return True


def resolve_scope(euid: int, system: bool, user_unit: bool) -> str:
    if system and user_unit:
        raise RuntimeError("Choose either a system unit or a user unit")
    if system or (euid == 0 and not user_unit):
        return "system"
    return "user"


def account_for_system_unit(account: str | None, owner: str) -> str:
    chosen = account or owner
    if not SAFE_ACCOUNT.fullmatch(chosen):
        raise RuntimeError("Refusing an unusual account name")
    if chosen == "root":
        raise RuntimeError("Refusing to run the service as root; pass --account")
    return chosen


def primary_group(account: str) -> str:
    try:
        record = pwd.getpwnam(account)
    except KeyError as exc:
        raise RuntimeError(f"No such account: {account}") from exc
    return grp.getgrgid(record.pw_gid).gr_name


def linger_enabled(account: str) -> bool:
    result = subprocess.run(
        ["loginctl", "show-user", account, "-p", "Linger", "--value"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "yes"


def destination_dir(scope: str, account: str) -> Path:
    if scope == "system":
        return Path("/etc/systemd/system")
    return Path(pwd.getpwnam(account).pw_dir) / ".config" / "systemd" / "user"


def _systemctl(scope: str, *args: str) -> None:
    command = ["systemctl", "--user", *args] if scope == "user" else ["systemctl", *args]
    subprocess.run(command, check=True)


def _clear_remover_cron(account: str, system: bool) -> None:
    command = ["crontab", "-u", account, "-l"] if system else ["crontab", "-l"]
    listed = subprocess.run(command, check=False, capture_output=True, text=True)
    if listed.returncode != 0:
        return
    replacement = cron_without_remover(listed.stdout)
    if replacement == listed.stdout or (replacement == "" and listed.stdout.strip() == ""):
        return
    if replacement == "":
        remove = ["crontab", "-u", account, "-r"] if system else ["crontab", "-r"]
        subprocess.run(remove, check=True)
        return
    install = ["crontab", "-u", account, "-"] if system else ["crontab", "-"]
    subprocess.run(install, input=replacement, text=True, check=True)


def install(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the single-exe remover timer on this machine.")
    parser.add_argument("--system", action="store_true", help="Install a system unit. Requires root.")
    parser.add_argument("--user-unit", action="store_true", help="Install a user unit even when run as root.")
    parser.add_argument("--account", help="Account for a system unit. Defaults to the owner of the script.")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be installed. Change nothing.")
    parser.add_argument(
        "--enable",
        action="store_true",
        help="Enable the timer even when it will not start at boot, and remove this program's crontab entry.",
    )
    args = parser.parse_args(argv)

    script = REPO_ROOT / "sonarr_exe_remover.py"
    if not script.is_file():
        raise RuntimeError(f"Cannot find {script.name} next to deploy/")
    python = sys.executable
    if not python or not Path(python).is_file():
        raise RuntimeError("Cannot find this Python interpreter")

    scope = resolve_scope(os.geteuid(), args.system, args.user_unit)
    owner = pwd.getpwuid(script.stat().st_uid).pw_name
    if scope == "system":
        if os.geteuid() != 0 and not args.dry_run:
            raise RuntimeError("A system unit has to be installed as root")
        account = account_for_system_unit(args.account, owner)
        user, group = account, primary_group(account)
    else:
        if args.account and args.account != owner and args.account != pwd.getpwuid(os.geteuid()).pw_name:
            raise RuntimeError("A user unit runs as the current account; use --system to choose another")
        account = pwd.getpwuid(os.geteuid()).pw_name
        user = group = None

    template = (DEPLOY_DIR / SERVICE_NAME).read_text()
    timer = (DEPLOY_DIR / TIMER_NAME).read_text()
    if PLACEHOLDER.search(timer) or re.search(r"(?m)^(User|Group)=", timer):
        raise RuntimeError("Timer template must not contain an account or a placeholder")
    rendered = render_service(template, python, str(script), user, group)
    dest = destination_dir(scope, account)
    if inside_repository(dest, REPO_ROOT):
        raise RuntimeError("Refusing to write the installed unit inside the repository")

    persists = scope == "system" or linger_enabled(account)
    enable = persists or args.enable
    if args.dry_run:
        print(f"scope: {scope}")
        print(f"enable: {str(enable).lower()}")
        print(f"drop-crontab: {str(enable).lower()}")
        print(rendered, end="" if rendered.endswith("\n") else "\n")
        print(timer, end="" if timer.endswith("\n") else "\n")
        return 0

    dest.mkdir(parents=True, exist_ok=True)
    (dest / SERVICE_NAME).write_text(rendered)
    (dest / TIMER_NAME).write_text(timer)
    if not enable:
        print("Wrote the unit but did not enable it. Linger is off, so the existing crontab timer was left in place.")
        return 0

    runtime = Path(f"/run/user/{os.getuid()}")
    if scope == "user" and runtime.is_dir():
        os.environ.setdefault("XDG_RUNTIME_DIR", str(runtime))
    _systemctl(scope, "daemon-reload")
    _systemctl(scope, "enable", "--now", TIMER_NAME)
    _clear_remover_cron(account, scope == "system")
    print("Enabled the 5-minute timer.")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return install(argv)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
