"""Command line entry point: `jobhunter <command>`."""

from __future__ import annotations

import argparse
import html
import logging
import sys
import time
from datetime import datetime

from jobhunter.config import Settings, load_settings
from jobhunter.db import Database, score_from_row
from jobhunter.pipeline import Pipeline
from jobhunter.sources import ats, gmail_alerts
from jobhunter.telegram import BOT_COMMANDS, Telegram, find_chat_ids


def _telegram(settings: Settings, require_chat: bool = True) -> Telegram | None:
    if not settings.telegram_token:
        return None
    if require_chat and not settings.telegram_chat_id:
        logging.warning("TELEGRAM_CHAT_ID is not set; run `jobhunter telegram-setup`.")
        return None
    return Telegram(settings.telegram_token, settings.telegram_chat_id)


def daily_run_due(settings: Settings, db: Database, now: datetime | None = None) -> bool:
    """The full daily run is due once a day, at or after schedule.daily_at (local time)."""
    now = now or datetime.now()
    hour, minute = (int(x) for x in str(settings.section("schedule").get("daily_at", "11:00")).split(":"))
    if (now.hour, now.minute) < (hour, minute):
        return False
    return db.get_meta("last_daily_run") != now.date().isoformat()


def cmd_run(args, settings: Settings, db: Database) -> int:
    tg = None if args.no_notify else _telegram(settings)
    pipeline = Pipeline(settings, db, telegram=tg)
    if args.daily and not daily_run_due(settings, db):
        # The scheduler calls this every hour and at logon. Between full runs only the cheap part
        # runs: your Telegram buttons and pasted postings are handled (👍 -> CV within the hour).
        n = pipeline.sync_decisions()
        if tg is not None and n >= 0:
            pipeline.applications.prepare_pending()
        logging.info("Daily run already done or not due yet; handled %d Telegram event(s).", max(n, 0))
        return 0
    report = pipeline.run(use_ats=not args.skip_ats, use_gmail=not args.skip_gmail, notify=not args.no_notify)
    if not args.no_notify:
        db.set_meta("last_daily_run", datetime.now().date().isoformat())
    print("\n" + report.summary())
    return 0


def single_instance(data_dir):
    """Hold a lock file while the bot runs, so two bots never fight over Telegram. None if taken."""
    f = open(data_dir / "bot.lock", "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def cmd_bot(args, settings: Settings, db: Database) -> int:
    """The always-on agent: Telegram buttons at once, the daily run once a day, replies every 30 min."""
    tg = _telegram(settings)
    if tg is None:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
        return 1
    lock = single_instance(settings.data_dir)
    if lock is None:
        logging.info("Another bot is already running; exiting.")
        return 0
    pipeline = Pipeline(settings, db, telegram=tg)
    try:
        tg.call("setMyCommands", commands=BOT_COMMANDS)
    except Exception as exc:
        logging.debug("Could not set bot commands: %s", exc)
    pipeline.applications.prepare_pending()
    tracking = settings.section("tracking")
    every = 60 * float(tracking.get("check_every_minutes", 30)) if tracking.get("enabled", True) else None
    last_check = 0.0
    failures = 0
    next_daily_try = 0.0
    print("Listening for Telegram buttons and messages (Ctrl+C to stop)...")
    if every:
        print(f"Checking Gmail for replies every {every / 60:g} minutes.")
    while True:
        try:
            if time.monotonic() >= next_daily_try and daily_run_due(settings, db):
                try:
                    report = Pipeline(settings, db, telegram=tg).run()
                    db.set_meta("last_daily_run", datetime.now().date().isoformat())
                    logging.info("Daily run done. %s", report.summary().replace("\n", " | "))
                    last_check = time.monotonic()  # the run just checked replies
                except Exception as exc:  # try again in 30 minutes, and say so
                    logging.exception("Daily run failed")
                    next_daily_try = time.monotonic() + 1800
                    try:
                        tg.send(f"⚠️ Günlük çalışma hata verdi, 30 dakika sonra tekrar denenecek: {html.escape(str(exc)[:200])}")
                    except Exception:
                        pass
            if every and time.monotonic() - last_check >= every:
                last_check = time.monotonic()
                pipeline.track_replies()
            n = pipeline.sync_decisions(timeout=30)
            if n < 0:  # offline or Telegram down: wait longer each time, up to 5 minutes
                failures += 1
                time.sleep(min(300, 10 * 2 ** min(failures - 1, 5)))
                continue
            failures = 0
            if n:
                print(f"Handled {n} event(s).")
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            logging.warning("Polling error: %s; retrying in 10s", exc)
            time.sleep(10)


def cmd_tailor(args, settings: Settings, db: Database) -> int:
    if db.get_job(args.job_id) is None:
        print(f"No job with id {args.job_id}; see `jobhunter list`.")
        return 1
    tg = _telegram(settings) if args.send else None
    pdf = Pipeline(settings, db, telegram=tg).applications.prepare(args.job_id)
    return 0 if pdf else 1


def cmd_track(args, settings: Settings, db: Database) -> int:
    tg = _telegram(settings) if args.send else None
    pipeline = Pipeline(settings, db, telegram=tg)
    pipeline.track_replies()
    print(f"\nBaşvurularla ilgili yeni mail: {pipeline.report.replies}")
    if pipeline.report.errors:
        print("Hatalar: " + "; ".join(pipeline.report.errors))
        return 1
    return 0


def cmd_applications(args, settings: Settings, db: Database) -> int:
    from jobhunter.tracking import ReplyTracker

    report = ReplyTracker(settings, db, llm=None).status_report()
    print(report.replace("<b>", "").replace("</b>", "").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))
    return 0


def cmd_gmail_auth(args, settings: Settings, db: Database) -> int:
    gmail_alerts.authorize(settings.secrets_dir)
    print("Gmail connected (read-only).")
    return 0


def cmd_telegram_setup(args, settings: Settings, db: Database) -> int:
    tg = _telegram(settings, require_chat=False)
    if tg is None:
        print("Set TELEGRAM_BOT_TOKEN in .env first (create a bot with @BotFather).")
        return 1
    chats = find_chat_ids(tg)
    if not chats:
        print("No messages yet. Open your bot in Telegram, send it any message, then run this again.")
        return 1
    for chat_id, name in chats:
        print(f"TELEGRAM_CHAT_ID={chat_id}    ({name})")
    print("Copy the line for your own account into .env.")
    return 0


def cmd_probe(args, settings: Settings, db: Database) -> int:
    for slug in args.slugs:
        print(f"\n{slug}")
        for name, r in ats.probe(slug).items():
            if r.get("ok") and r.get("jobs"):
                print(f"  {name:16} {r['jobs']:4} jobs, {r['turkey']:3} in Türkiye  ({r['company']})")
                for s in r["sample"]:
                    print(f"      · {s}")
    return 0


def cmd_list(args, settings: Settings, db: Database) -> int:
    for row in db.top_scored(min_score=args.min_score, limit=args.limit):
        s = score_from_row(row)
        print(f"[{row['id']:4}] {row['score']:3}  {row['status']:10} {row['title'][:48]:48}  {row['company'][:22]:22} {row['location'][:28]}")
        if args.details and s:
            print(f"        {s.summary_tr}")
            print(f"        {row['url']}")
    return 0


def cmd_stats(args, settings: Settings, db: Database) -> int:
    print("Jobs by status:")
    for status, n in sorted(db.status_counts().items()):
        print(f"  {status:14} {n}")
    usage = db.usage_summary()
    print("\nLLM usage (all time):")
    for purpose, u in usage["by_purpose"].items():
        print(f"  {purpose:14} {u['calls']:5} calls  in={u['inp']:>9} out={u['outp']:>8}  ${u['cost']:.4f}")
    print(f"  total ${usage['total_cost_usd']:.4f}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="jobhunter", description="Human-in-the-loop job hunting agent")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="daily run: collect, filter, score, send digest")
    r.add_argument("--skip-ats", action="store_true", help="don't check company boards")
    r.add_argument("--skip-gmail", action="store_true", help="don't read job-alert emails")
    r.add_argument("--no-notify", action="store_true", help="don't send the digest")
    r.add_argument("--daily", action="store_true",
                   help="for the scheduler: full run once a day after schedule.daily_at, otherwise only Telegram")
    r.set_defaults(func=cmd_run)

    sub.add_parser("bot", help="keep listening to Telegram: buttons, pasted postings, CV tailoring").set_defaults(func=cmd_bot)
    t = sub.add_parser("tailor", help="make the tailored CV + cover letter for one job now")
    t.add_argument("job_id", type=int)
    t.add_argument("--send", action="store_true", help="deliver to Telegram instead of only saving files")
    t.set_defaults(func=cmd_tailor)

    tr = sub.add_parser("track", help="check Gmail now for replies about your applications")
    tr.add_argument("--send", action="store_true", help="send the updates to Telegram (default: print only)")
    tr.set_defaults(func=cmd_track)
    sub.add_parser("applications", help="your applications by stage").set_defaults(func=cmd_applications)

    sub.add_parser("gmail-auth", help="connect Gmail (read-only), one time").set_defaults(func=cmd_gmail_auth)
    sub.add_parser("telegram-setup", help="find your Telegram chat id").set_defaults(func=cmd_telegram_setup)

    pr = sub.add_parser("probe", help="find which job board a company uses")
    pr.add_argument("slugs", nargs="+")
    pr.set_defaults(func=cmd_probe)

    ls = sub.add_parser("list", help="show scored jobs")
    ls.add_argument("--min-score", type=int, default=0)
    ls.add_argument("--limit", type=int, default=30)
    ls.add_argument("--details", "-d", action="store_true", help="show summary and link")
    ls.set_defaults(func=cmd_list)

    sub.add_parser("stats", help="counts and API cost").set_defaults(func=cmd_stats)
    return p


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; Turkish text needs UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    settings = load_settings()

    # Console + data/jobhunter.log, so scheduled (unattended) runs leave a trace.
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logfile = logging.FileHandler(settings.data_dir / "jobhunter.log", encoding="utf-8")
    logfile.setFormatter(fmt)
    handlers: list[logging.Handler] = [logfile]
    if sys.stderr is not None:  # pythonw.exe (the scheduled task) has no console
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        handlers.append(console)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=handlers)
    for noisy in ("httpx", "httpx2", "googleapiclient", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    db = Database(settings.db_path)
    try:
        return args.func(args, settings, db)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
