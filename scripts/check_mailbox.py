"""Check that JobRadar can read your job-alert mailbox (read-only).

python scripts/check_mailbox.py

Prints only counts (emails and job links per sender). It never prints your password,
email contents or addresses, and it does not change anything in the mailbox or database.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.core.config import get_settings  # noqa: E402
from backend.app.services.email_alerts import MailboxError, MailboxReader  # noqa: E402


def main() -> int:
    settings = get_settings()
    if not settings.mail_configured:
        print("Mailbox not configured. Set MAIL_ADDRESS and MAIL_APP_PASSWORD in your .env file.")
        print("See docs/13-running-locally.md, section 'Job-alert emails (Gmail)'.")
        return 1
    try:
        result = MailboxReader(settings).scan()
    except MailboxError as exc:
        print(f"FAILED: {exc}")
        return 1
    print(
        f"Connected OK. Looked at {result.emails_scanned} alert email(s) from the last "
        f"{settings.mail_lookback_days} days."
    )
    for domain, (emails, links) in sorted(result.per_sender.items()):
        print(f"  {domain:<14} {emails:>3} email(s), {links:>3} job link(s)")
    print(f"Total distinct job links: {len(result.jobs)}")
    if not result.jobs:
        print("No job links found. Create job alerts on the portals (delivered to this mailbox),")
        print("or check MAIL_ALERT_SENDERS / MAIL_LOOKBACK_DAYS.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
