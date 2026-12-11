#!/usr/bin/env python3
"""Report which packages were changed by the automated weekly update and reboot.

Looks up the current boot time, collects every DNF transaction in the
lookback window, and emails a summary of the package changes. It also
warns when the server did not reboot in the window, or when packages were
changed after the reboot (i.e. updates are waiting for a reboot).

Run it as root, either right after boot, e.g. in root's crontab:

    @reboot sleep 300 && /path/to/list_preproc_updates.py --to you@example.com

or as a weekly cron job some time after the scheduled reboot.

Works with both dnf4 and dnf5 and is requires Python 3.7+.
"""

import argparse
import datetime
import os
import re
import smtplib
import socket
import subprocess
import sys
from collections import OrderedDict
from email.message import EmailMessage

# Environment for subprocesses: force untranslated, parseable output
CMD_ENV = dict(os.environ, LC_ALL="C", LANG="C")

# Matches "YYYY-MM-DD HH:MM" with optional seconds, as printed by
# `dnf history list` in both dnf4 and dnf5
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)")

# Package actions as printed in `dnf history info` (dnf4 and dnf5)
NEW_ACTIONS = ("Upgrade", "Downgrade", "Install", "Dep-Install", "Reinstall")
OLD_ACTIONS = ("Upgraded", "Downgraded", "Replaced", "Reinstalled")
REMOVE_ACTIONS = ("Erase", "Remove", "Removed", "Obsoleted")
KNOWN_ACTIONS = NEW_ACTIONS + OLD_ACTIONS + REMOVE_ACTIONS + ("Obsoleting",)


def run(cmd):
    """Run a command and return its stdout. Raise RuntimeError on failure."""
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=CMD_ENV,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command '{' '.join(cmd)}' failed with exit code "
            f"{proc.returncode}:\n{proc.stderr.strip()}"
        )
    return proc.stdout


def parse_date(text):
    fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.datetime.strptime(text, fmt)


def get_boot_time():
    """Return the time of the current boot as a naive local datetime."""
    return parse_date(run(["uptime", "-s"]).strip())


def get_transactions():
    """Return a list of (id, datetime) for all DNF transactions."""
    output = run(["dnf", "history", "list"])
    transactions = []
    for line in output.splitlines():
        id_match = re.match(r"\s*(\d+)\s", line)
        date_match = DATE_RE.search(line)
        if id_match and date_match:
            transactions.append(
                (int(id_match.group(1)), parse_date(date_match.group(1)))
            )
    return transactions


def split_nevra(nevra):
    """Split 'name-[epoch:]version-release.arch' into (name, arch, evr)."""
    try:
        name, version, rel_arch = nevra.rsplit("-", 2)
        release, arch = rel_arch.rsplit(".", 1)
    except ValueError:
        return nevra, "", ""
    return name, arch, f"{version}-{release}"


def get_transaction_changes(tid):
    """Return (changes, raw_output) for a transaction.

    changes is a list of (action, package) tuples, where package is the
    full NEVRA as printed by dnf.
    """
    output = run(["dnf", "history", "info", str(tid)])
    changes = []
    in_packages = False
    for line in output.splitlines():
        if re.match(r"\s*Packages altered", line, re.IGNORECASE):
            in_packages = True
            continue
        if not in_packages:
            continue
        # A new non-indented section header ends the package list
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            break
        # dnf4 may prefix problem packages with "**"
        tokens = line.replace("**", " ").split()
        if len(tokens) >= 2 and tokens[0] in KNOWN_ACTIONS:
            changes.append((tokens[0], tokens[1]))
    return changes, output


def summarise_changes(changes):
    """Group changes into upgrades/downgrades, installs, removals and other.

    Upgrade/downgrade lines are paired with the replaced package so they
    can be shown as 'name.arch: old -> new'.
    """
    old_versions = {}
    for action, pkg in changes:
        if action in OLD_ACTIONS:
            name, arch, evr = split_nevra(pkg)
            old_versions[(name, arch)] = evr

    summary = OrderedDict(
        [
            ("Upgraded", []),
            ("Downgraded", []),
            ("Installed", []),
            ("Reinstalled", []),
            ("Removed", []),
        ]
    )
    for action, pkg in changes:
        name, arch, evr = split_nevra(pkg)
        if action in ("Upgrade", "Downgrade"):
            old = old_versions.get((name, arch), "?")
            summary[action + "d"].append(f"{name}.{arch}: {old} -> {evr}")
        elif action in ("Install", "Dep-Install"):
            summary["Installed"].append(pkg)
        elif action == "Reinstall":
            summary["Reinstalled"].append(pkg)
        elif action in REMOVE_ACTIONS:
            summary["Removed"].append(pkg)
    return summary


def format_transactions(title, transactions):
    """Return (report lines, number of changed packages) for transactions."""
    lines = [title, "=" * len(title)]
    if not transactions:
        lines.append("None.")
        return lines, 0

    total = 0
    for tid, when in transactions:
        lines.append("")
        lines.append(f"Transaction {tid} ({when})")
        changes, raw = get_transaction_changes(tid)
        summary = summarise_changes(changes)
        n_changed = sum(len(pkgs) for pkgs in summary.values())
        total += n_changed
        if n_changed == 0:
            # Parsing failed or output format changed: include it verbatim
            lines.append("Could not parse the package list, raw dnf output:")
            lines.extend("    " + l for l in raw.splitlines())
            continue
        for category, pkgs in summary.items():
            if pkgs:
                lines.append(f"  {category} ({len(pkgs)}):")
                lines.extend("    " + p for p in sorted(pkgs))
    return lines, total


def build_report(days):
    host = socket.getfqdn()
    now = datetime.datetime.now()
    window_start = now - datetime.timedelta(days=days)
    boot_time = get_boot_time()
    rebooted = boot_time >= window_start

    transactions = [t for t in get_transactions() if t[1] >= window_start]
    transactions.sort()
    before_boot = [t for t in transactions if t[1] < boot_time]
    after_boot = [t for t in transactions if t[1] >= boot_time]

    lines = [
        f"Host:            {host}",
        f"Report time:     {now:%Y-%m-%d %H:%M:%S}",
        f"Last boot:       {boot_time}",
        f"Running kernel:  {run(['uname', '-r']).strip()}",
        f"Lookback window: {days:g} days (since {window_start:%Y-%m-%d %H:%M:%S})",
        "",
    ]

    if rebooted:
        section, n_applied = format_transactions(
            "Package changes before the last reboot", before_boot
        )
        lines.extend(section)
        lines.append("")
    else:
        n_applied = 0
        lines.append(f"WARNING: the server has not rebooted in the last {days:g} days.")
        lines.append("")

    pending_title = (
        "Package changes after the last reboot (not active until next reboot)"
        if rebooted
        else "Package changes in the window (not active until next reboot)"
    )
    section, n_pending = format_transactions(pending_title, after_boot)
    lines.extend(section)

    # Base the subject on transactions, not only parsed packages, so that a
    # transaction whose output could not be parsed is never reported as
    # "no updates".
    def describe(n_packages, transactions):
        if n_packages:
            return f"{n_packages} package change(s)"
        return f"{len(transactions)} transaction(s)"

    if rebooted and before_boot:
        subject = (
            f"{host}: rebooted {boot_time:%Y-%m-%d %H:%M}, "
            f"{describe(n_applied, before_boot)}"
        )
    elif rebooted:
        subject = f"{host}: rebooted {boot_time:%Y-%m-%d %H:%M}, no package updates"
    elif after_boot:
        subject = f"WARNING {host}: {describe(n_pending, after_boot)} but no reboot"
    else:
        subject = f"WARNING {host}: no reboot and no package updates in {days:g} days"
    if rebooted and after_boot:
        subject += f" ({describe(n_pending, after_boot)} pending reboot)"

    return subject, "\n".join(lines) + "\n"


def send_email(subject, body, sender, recipients, smtp_host):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    with smtplib.SMTP(smtp_host) as smtp:
        smtp.send_message(msg)


def append_log(path, subject, body):
    with open(path, "a") as fh:
        fh.write("#" * 79 + "\n")
        fh.write(subject + "\n\n")
        fh.write(body + "\n")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Email a report of the package updates made before the last reboot."
    )
    parser.add_argument("--to", nargs="+", required=True, help="Email recipient(s)")
    parser.add_argument(
        "--from",
        dest="sender",
        default="TACA@scilifelab.se",
        help="Sender address (default: TACA@scilifelab.se)",
    )
    parser.add_argument(
        "--smtp", default="localhost", help="SMTP server (default: localhost)"
    )
    parser.add_argument(
        "--days",
        type=float,
        default=7,
        help="How many days back to look for reboots and transactions (default: 7)",
    )
    parser.add_argument("--log-file", help="Also append each report to this file")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the report instead of emailing it",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    try:
        subject, body = build_report(args.days)
    except Exception as e:  # noqa: BLE001 - report any failure by email
        subject = f"ERROR {socket.getfqdn()}: could not build the update report"
        body = f"The update report script failed:\n\n{type(e).__name__}: {e}\n"

    if args.log_file:
        append_log(args.log_file, subject, body)

    if args.dry_run:
        print(subject)
        print()
        print(body)
        return

    send_email(subject, body, args.sender, args.to, args.smtp)


if __name__ == "__main__":
    sys.exit(main())
