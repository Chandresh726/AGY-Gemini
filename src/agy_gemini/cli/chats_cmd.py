"""Gemini web UI chat cleanup commands (``agy-gemini chats``)."""

from __future__ import annotations

import sys

from agy_gemini.cli._args import parse_args
from agy_gemini.core import accounts, config
from agy_gemini.runtime import chats


def _drain_chats_foreground(*, max_items: int = 100, force: bool = False, account_id: str = "") -> int:
    kwargs: dict = {
        "max_items": max_items,
        "force": force,
        "on_item": lambda cid, ok, status: print(f"  {cid}: {'ok' if ok else 'failed'} ({status})", flush=True),
    }
    if account_id:
        kwargs["account_id"] = account_id
    summary = chats.drain_delete_queue(**kwargs)
    print(
        f"Deleted {summary['deleted']}, already gone {summary['already_gone']}, "
        f"failed {summary['failed']}, dropped {summary['dropped']}, remaining {summary['remaining']}."
    )
    if summary.get("yielded"):
        print("Paused (active turn, open-tab limit, or Google verification active); remaining items stay queued.")
    return 0


def _finish_drain(
    *,
    max_items: int,
    background: bool,
    force: bool = False,
    fail_if_not_started: bool = True,
    account_id: str = "",
) -> int:
    if background:
        started = (
            chats.spawn_drain_background(max_items=max_items, account_id=account_id)
            if account_id
            else chats.spawn_drain_background(max_items=max_items)
        )
        if started:
            print("Started background cleanup worker.")
            return 0
        print(
            "Could not start background cleanup worker."
            if fail_if_not_started
            else "Queue is empty or worker could not start."
        )
        return 1 if fail_if_not_started else 0
    return _drain_chats_foreground(max_items=max_items, force=force, account_id=account_id)


def _resolve_account_filter(raw: str | None) -> tuple[str, int | None]:
    if not raw:
        return "", None
    ctx = accounts.find_account(raw)
    if ctx is None:
        print(f"agy-gemini chats: unknown account {raw!r}", file=sys.stderr)
        return "", 2
    return ctx.id, None


def _item_matches_account(item: dict, account_id: str) -> bool:
    if not account_id:
        return True
    return chats.item_account_id(item) == account_id


def cmd_chats(argv: list[str]) -> int:
    sub = argv[0] if argv and not argv[0].startswith("-") else "status"
    rest = argv[1:] if argv and not argv[0].startswith("-") else argv
    if sub in ("status", "list"):
        args = parse_args(
            "agy-gemini chats status",
            rest,
            lambda p: p.add_argument("--account", default=None, help="filter to a specific account ID or email"),
        )
        if isinstance(args, int):
            return args
        acct_id, err_rc = _resolve_account_filter(args.account)
        if err_rc is not None:
            return err_rc
        q_all = chats.read_queue()
        failed_all = chats.read_failed()
        q = {cid: item for cid, item in q_all.items() if _item_matches_account(item, acct_id)} if acct_id else q_all
        failed = {cid: item for cid, item in failed_all.items() if _item_matches_account(item, acct_id)} if acct_id else failed_all
        ttl = config.chat_ttl_hours()
        multi = accounts.is_multi_account()
        acct_header = f"Account filter: {acct_id}\n" if acct_id else ""
        tracked_suffix = " (all accounts)" if acct_id else ""
        print(
            f"{acct_header}"
            f"Auto-delete:   {'on' if config.auto_delete_chats_enabled() else 'off'} (AGY_GEMINI_AUTO_DELETE_CHATS)\n"
            f"Idle chat TTL: {f'{ttl:g}h' if ttl > 0 else 'disabled'} (AGY_GEMINI_CHAT_TTL_HOURS)\n"
            f"Tracked chats: {len(chats.tracked_session_chats())} across local sessions{tracked_suffix}\n"
            f"Delete queue:  {len(q)} pending ({config.DELETE_QUEUE_FILE})\n"
            f"Failed chats:  {len(failed)} dead-lettered ({config.DELETE_FAILED_FILE})"
        )
        if q:
            print()
            for cid, item in sorted(q.items(), key=lambda kv: float((kv[1] or {}).get("queued_at") or 0))[:20]:
                attempts = int(item.get("attempts") or 0)
                aid_tag = f" @{chats.item_account_id(item)}" if multi else ""
                print(
                    f"  {cid}{aid_tag}  [{item.get('reason') or '-'}]"
                    f"{f' (retries={attempts})' if attempts else ''}  {item.get('url', '')}"
                )
            if len(q) > 20:
                print(f"  ... and {len(q) - 20} more")
        if failed:
            print("\nDead-lettered (run 'agy-gemini chats retry' to re-queue):")
            for cid, item in sorted(failed.items(), key=lambda kv: float((kv[1] or {}).get("failed_at") or 0))[:10]:
                err = item.get("last_error") or "-"
                aid_tag = f" @{chats.item_account_id(item)}" if multi else ""
                print(f"  {cid}{aid_tag}  [{err}]  {item.get('url', '')}")
            if len(failed) > 10:
                print(f"  ... and {len(failed) - 10} more")
        return 0
    if sub == "clean":
        args = parse_args(
            "agy-gemini chats clean",
            rest,
            lambda p: (
                p.add_argument("--all", dest="include_all", action="store_true"),
                p.add_argument("--older-than", type=float, default=None),
                p.add_argument("--dry-run", action="store_true"),
                p.add_argument("--no-drain", action="store_true"),
                p.add_argument("--background", action="store_true"),
                p.add_argument("--max-items", type=int, default=100),
                p.add_argument("--account", default=None, help="drain only chats belonging to this account"),
            ),
        )
        if isinstance(args, int):
            return args
        acct_id, err_rc = _resolve_account_filter(args.account)
        if err_rc is not None:
            return err_rc
        res = chats.enqueue_stale_sessions(
            ttl_hours=args.older_than,
            include_all=args.include_all,
            dry_run=args.dry_run,
            reason="manual",
        )
        if args.dry_run:
            print(
                f"Would enqueue {res['queued']} chat(s) from {res['sessions_scanned']} session(s) "
                f"(skipped active: {res['skipped_active']})."
            )
            return 0
        pending = chats.pending_count(account_id=acct_id) if acct_id else chats.pending_count()
        scope_lbl = f" for '{acct_id}'" if acct_id else ""
        print(
            f"Enqueued {res['queued']} chat(s) from {res['sessions_scanned']} session(s) "
            f"(skipped active: {res['skipped_active']}; queue total{scope_lbl}: {pending})."
        )
        if args.no_drain or pending == 0:
            return 0
        return _finish_drain(max_items=args.max_items, background=args.background, account_id=acct_id)
    if sub == "drain":
        args = parse_args(
            "agy-gemini chats drain",
            rest,
            lambda p: (
                p.add_argument("--max-items", type=int, default=100),
                p.add_argument("--background", action="store_true"),
                p.add_argument("--force", action="store_true"),
                p.add_argument("--account", default=None, help="drain only chats belonging to this account"),
            ),
        )
        if isinstance(args, int):
            return args
        acct_id, err_rc = _resolve_account_filter(args.account)
        if err_rc is not None:
            return err_rc
        return _finish_drain(
            max_items=args.max_items,
            background=args.background,
            force=args.force,
            fail_if_not_started=False,
            account_id=acct_id,
        )
    if sub == "retry":
        args = parse_args(
            "agy-gemini chats retry",
            rest,
            lambda p: (
                p.add_argument("--no-drain", action="store_true"),
                p.add_argument("--background", action="store_true"),
                p.add_argument("--force", action="store_true"),
                p.add_argument("--max-items", type=int, default=100),
                p.add_argument("--account", default=None, help="retry only failed chats for this account"),
            ),
        )
        if isinstance(args, int):
            return args
        acct_id, err_rc = _resolve_account_filter(args.account)
        if err_rc is not None:
            return err_rc
        moved = chats.requeue_failed(account_id=acct_id) if acct_id else chats.requeue_failed()
        pending = chats.pending_count(account_id=acct_id) if acct_id else chats.pending_count()
        scope_lbl = f" for '{acct_id}'" if acct_id else ""
        print(f"Re-queued {moved} failed chat(s) (queue total{scope_lbl}: {pending}).")
        if args.no_drain or pending == 0:
            return 0
        return _finish_drain(max_items=args.max_items, background=args.background, force=args.force, account_id=acct_id)
    print("usage: agy-gemini chats [status|clean|drain|retry] [options]", file=sys.stderr)
    return 2
