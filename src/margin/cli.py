"""margin: publish repo markdown to Outline and bring comments back to an agent.

    margin sync [REPO...] [--full]     publish changed files (all repos when none named)
    margin serve                       webhook receiver + catch-up poll + batching + periodic sync
    margin webhook                     create Outline's webhook subscription if it is missing
    margin status                      documents that need attention, and comments waiting
    margin reply COMMENT_ID TEXT       answer in the comment's thread, as the configured user
    margin resolve COMMENT_ID          mark the thread resolved
    margin thread COMMENT_ID           print a whole thread with its quoted text
    margin link FILE...                publish these files now and print a Markdown link to each
    margin setup-claude                install the skill, Outline's MCP and its tool denials
"""
from __future__ import annotations

import argparse
import os
import json
import sys
import time

from . import batch
from .check import TextCheck
from .config import DEFAULT_PATH, load, locate
from .folder import Folder, compare
from .inbox import EVENTS, Inbox, log, route_for, routed_now, serve
from .outline import UNREACHABLE, Outline, comment_text, pin_host, unreachable
from .store import Store
from .sync import Syncer


def connect(cfg):
    if cfg.pin_ip_command and not cfg.api_url:
        from urllib.parse import urlparse
        pin_host(urlparse(cfg.url).hostname, cfg.run(cfg.pin_ip_command).split()[0])
    return Outline(cfg.api_url or cfg.url, cfg.api_key(), public_url=cfg.url)


def ensure_webhook(cfg, o: Outline) -> str:
    """Webhook subscriptions need an admin. The agent's own key is a member's, on purpose, so the
    admin key is used for this one call only and never kept on the client."""
    if not (cfg.webhook_url and cfg.secret_command):
        return "no webhook configured; the catch-up poll is the only path"
    if not cfg.admin_key_command:
        return "no admin_key_command; create the webhook once as an admin (margin webhook)"
    admin = Outline(cfg.api_url or cfg.url, cfg.run(cfg.admin_key_command), public_url=cfg.url)
    w = admin.ensure_webhook("margin", cfg.webhook_url, cfg.secret(), EVENTS)
    return f"webhook {w['id']} -> {w['url']} ({', '.join(w.get('events') or [])})"


def thread_of(o: Outline, comment_id: str) -> tuple[dict, list[dict]]:
    c = o.comment(comment_id)
    root = o.comment(c["parentCommentId"]) if c.get("parentCommentId") else c
    rows = [x for x in o.comments(document_id=root["documentId"])
            if x["id"] == root["id"] or x.get("parentCommentId") == root["id"]]
    return root, sorted(rows, key=lambda x: x["createdAt"])


#: how far back `status` looks when saying what reached a chat. A day covers "was I told about this
#: today" without turning the line into a history, which is what the question is actually asking.
DELIVERED_WINDOW_S = 24 * 3600


def main(argv: list[str] | None = None) -> int:
    """Run one command. An Outline that cannot be reached is one line and exit 1, never a traceback."""
    try:
        return run(argv)
    except UNREACHABLE as e:
        print(f"margin stopped: {unreachable(e)}.", file=sys.stderr)
        return 1


def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="margin", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_PATH))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sync")
    p.add_argument("repos", nargs="*")
    p.add_argument("--full", action="store_true")
    sub.add_parser("serve")
    sub.add_parser("webhook")
    sub.add_parser("status")
    p = sub.add_parser("reply")
    p.add_argument("comment_id")
    p.add_argument("text")
    p = sub.add_parser("resolve")
    p.add_argument("comment_id")
    p = sub.add_parser("thread")
    p.add_argument("comment_id")
    p = sub.add_parser("link")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("accept-file", help="let the file win a conflict no person made")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("accept-merged",
                       help="publish a file that now carries a person's Outline edit")
    p.add_argument("files", nargs="+")
    p.add_argument("--undo", action="append", default=[],
                   help="text from a part of their edit the person agreed to undo (repeatable)")
    sub.add_parser("folders", help="what stands in each folder, and margin's list of comments beside Outline's")
    p = sub.add_parser("setup-claude", help="wire margin and Outline into Claude Code; safe to run again")
    p.add_argument("--no-mcp", action="store_true",
                   help="do not register Outline's MCP server in ~/.claude.json, where every session starts it")
    sub.add_parser("anchors", help="record where each older comment's passage sits in its document")
    p = sub.add_parser("pinch-check", help="pinch a fold page on an Android phone over adb and judge each pinch")
    p.add_argument("page", help="the fold page (margin fold --html)")
    p.add_argument("--serial", required=True, help="the phone, as adb names it")
    p.add_argument("--package", default="com.brave.browser", help="the phone's Chromium browser")
    p.add_argument("--out", help="the folder for the table, the readings and the recording")
    p.add_argument("--wait-unlock", type=float, default=0.0,
                   help="seconds to wait for the phone to be awake and unlocked (never unlocked for you)")
    p.add_argument("--quiet", action="store_true",
                   help="put the phone in Do Not Disturb for the run, and take it out however the run ends")
    p = sub.add_parser("fold", help="fold a markdown file into five levels of detail, each checked")
    p.add_argument("file")
    p.add_argument("--out", help="write the fold as JSON here")
    p.add_argument("--html", help="write a page to read the fold here")
    p.add_argument("--model", default="sonnet")
    p.add_argument("--judge-model", default="opus")
    a = ap.parse_args(argv)

    if a.cmd == "pinch-check":
        from pathlib import Path as P
        from .pinch_check import run as pinch_run
        return pinch_run(P(a.page).expanduser().resolve(), a.serial, package=a.package,
                         out=P(a.out).expanduser() if a.out else None, wait_unlock=a.wait_unlock, quiet=a.quiet)

    if a.cmd == "fold":
        from functools import partial
        from pathlib import Path as P
        from .fold import ask_claude, ask_judge, fold_file
        cache = P(os.environ.get("MARGIN_FOLD_CACHE", "~/.cache/margin/folds")).expanduser()
        f = fold_file(P(a.file), out=P(a.out) if a.out else None, html_out=P(a.html) if a.html else None,
                      cache=cache, ask=partial(ask_claude, model=a.model),
                      judge=partial(ask_judge, model=a.judge_model))
        c = f["counts"]
        print(f"folded {a.file}: {c['units']} paragraphs, {c['claude']} by Claude, "
              f"{c['author']} kept in the author's words, {c['calls']} calls")
        for s in f["sections"]:
            for u in s["units"]:
                if u["source"] == "author":
                    print(f"  author's words: {u['id']}: {'; '.join(u['refused'])}")
            if s["section"]["source"] == "author":
                print(f"  section in the author's words: {s['id']}: {'; '.join(s['section']['refused'])}")
        return 0

    from pathlib import Path
    cfg = load(Path(a.config).expanduser())
    if a.cmd == "setup-claude":
        from .claude import setup
        for line in setup(cfg, mcp=not a.no_mcp):
            print(line)
        return 0
    o = connect(cfg)
    store = Store(cfg.state)

    def text_check() -> TextCheck | None:
        """The check for one pass (config `[check]`), or None when none is set."""
        return TextCheck(cfg.check_command) if cfg.check_command else None

    def unread(check: TextCheck | None) -> str | None:
        """What to say when the check could not run and files went out without it."""
        if check is None or not check.unread:
            return None
        more = f" and {len(check.unread) - 5} more" if len(check.unread) > 5 else ""
        return (f"The check that reads a text before it is published could not run ({check.down}). So nobody read "
                f"{', '.join(check.unread[:5])}{more}, and every file goes out as if there were no check. margin reads "
                "them as soon as the check runs again.")

    def sync_all(names=(), full=False, quiet=True, walk=True, check=None):
        out = []
        for repo in cfg.repos:
            if names and repo.name not in names:
                continue
            for r in Syncer(o, store, repo, full=full, walk=walk,
                            slow_walk_seconds=cfg.slow_walk_seconds, repos=cfg.repos, check=check).run():
                if not quiet or r.action != "unchanged":
                    out.append((repo.name, r))
        return out

    if a.cmd == "sync":
        unknown = set(a.repos) - {r.name for r in cfg.repos}
        if unknown:
            print(f"unknown repo(s): {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
        check = text_check()
        res = sync_all(a.repos, a.full, check=check)
        if unread(check):
            print(unread(check), file=sys.stderr)
        for repo, r in res:
            print(f"{r.action:18} {repo}/{r.path}" + (f"  ({r.detail})" if r.detail else ""))
        if not res:
            print("nothing changed")
        return 1 if any(r.action in ("error", "cannot-patch", "too-big", "held") for _, r in res) else 0

    if a.cmd == "serve":
        # Outline may still be starting (a 502 from its proxy): wait for it instead of exiting
        o.wait_ready(log=lambda m: print(m, file=sys.stderr, flush=True))
        inbox = Inbox(cfg, o, store)
        try:
            print(ensure_webhook(cfg, o), flush=True)
        except Exception as e:                   # the poll still delivers without the webhook
            print(f"webhook not ensured: {e}", file=sys.stderr, flush=True)

        walked = {"at": None}
        said: dict = {}

        def sync_pass() -> str:
            # ⭐ THE WALK FOR NEW FILES RUNS EVERY walk_seconds, NOT EVERY PASS. One walk of a large tree cost most of
            # a busy loop's time, and every file it finds again is already known. `margin link` publishes a new
            # file at once, and `margin sync` walks, so only a file written without either waits for the next walk.
            now = time.monotonic()
            walk = walked["at"] is None or now - walked["at"] >= cfg.walk_seconds
            if walk:
                walked["at"] = now
            check = text_check()
            for repo, r in sync_all(walk=walk, check=check):
                k = (repo, r.path)
                if r.action in ("conflict", "outline-edited", "cannot-patch", "drift", "too-big") \
                        and said.get(k) == (r.action, r.detail):
                    continue            # still where it was: said once, not on every pass
                said[k] = (r.action, r.detail)
                log(f"sync: {r.action} {repo}/{r.path}" + (f"  ({r.detail})" if r.detail else ""))
                if r.action == "held":
                    inbox.tell_held(cfg.repo(repo), r.path, r.detail or "")
                else:
                    inbox.unsay(f"held:{repo}/{r.path}")
                # a changed text moves its passages, and a rewritten one loses its mark
                row = store.doc(repo, r.path) if r.action in ("patched", "outline-edited") else None
                if row:
                    inbox.place(row["doc_id"])
            # said once for each kind of failure, to whoever looks after the check, since it is no one file's fault. The
            # words are not compared: a program that prints a time or a process number has new ones on every pass
            why = check.kind if check and check.unread else None
            if why and said.get("check") != why:
                log(unread(check), err=True)
                inbox.say("check", cfg.check_route, unread(check))
            if why or (check and check.answered):
                said["check"] = why
            if check and check.answered:
                inbox.unsay("check")            # it works again, so nobody hears later that it cannot run
            return "sync with a walk" if walk else "sync of known files"

        serve(inbox, sync_pass, folders=[Folder(f, cfg, store, inbox) for f in cfg.folders])
        return 0

    if a.cmd == "webhook":
        print(ensure_webhook(cfg, o))
        return 0

    if a.cmd == "status":
        bad = [d for d in store.docs() if d["status"] != "ok"]
        for d in bad:
            print(f"{d['status']:18} {d['repo']}/{d['path']}  {d['detail'] or ''}")
        for k in store.with_prefix("read:"):          # a file kept back that has no document yet
            _version, answer, detail = (k["v"].split(" ", 2) + ["", ""])[:3]
            repo, _, path = k["k"][len("read:"):].partition(":")
            if answer == "held" and store.doc(repo, path) is None:
                print(f"{'held':18} {repo}/{path}  {detail}")
        repos = {r.name: r for r in cfg.repos}
        pend = routed_now(store.pending(), lambda doc: route_for(repos, store, doc))
        wait = batch.due_in(pend, time.time(), cfg.quiet_seconds, cfg.cap_seconds)
        print(f"{len(store.docs())} documents, {len(bad)} need attention, {len(pend)} comment(s) "
              "waiting" + (f", next batch in {int(wait)} s" if wait is not None else ""))
        # \u2b50 AND WHAT ALREADY REACHED SOMEBODY, because the count above cannot say it. It counts
        # what is still queued, so 0 means either that nothing arrived or that everything was handed
        # over, and a reader holding a "N new comment(s)" notification beside a 0 picks the wrong one.
        # Each line is a route, so the question "was this chat told" has an answer in the same output.
        window = DELIVERED_WINDOW_S
        out = store.delivered_since(time.time() - window)
        hours = int(window // 3600)
        if not out:
            print(f"nothing delivered in the last {hours} h")
        for row in out:
            # \u26d4 THE TIME CARRIES ITS OFFSET. A bare time of day is a value whose meaning depends
            # on where it is read, and a reader comparing one against a notification in another zone
            # draws a timeline that is wrong by the difference without anything looking wrong.
            when = time.strftime("%Y-%m-%d %H:%M:%S%z", time.localtime(row["newest"]))
            print(f"delivered to {row['route']}: {row['n']} comment(s), the newest {when}")
        return 0

    if a.cmd == "folders":
        inbox = Inbox(cfg, o, store)
        for f in (Folder(x, cfg, store, inbox) for x in cfg.folders):
            pages = f.pages()
            rows = [r for p in pages.values() for r in store.comments_of(p.doc_id) if not r["parent_id"] and r["anchor"]]
            sure = {k for p in pages.values() for k, r in store.places(p.doc_id).items() if r["start"] is not None}
            waits = [r for r in store.unsent() if r["folder"] == f.name]
            left = [n for n in f._new() if not store.taken(n[:-5].lower())]
            print(f"{f.root}: {len(pages)} page(s), {len(rows)} comment(s) on a passage, {len(rows) - len(sure)} not sure of "
                  f"the place, {len(waits)} not in Outline yet, {len(left)} file(s) not taken")
            for r in waits:
                print(f"  not in Outline yet: {r['kind']} {r['comment_id']}  {r['error'] or ''}".rstrip())
        only_there, only_here, state = compare(o, store)
        print(f"only in Outline {len(only_there)}, only in margin's list {len(only_here)}, "
              f"finished in one and not in the other {len(state)}")
        for what, ids in (("only in Outline", only_there), ("only here", only_here), ("finished in one", state)):
            for i in ids:
                print(f"  {what}: {i}")
        return 0

    if a.cmd == "anchors":
        inbox = Inbox(cfg, o, store)
        done = gone = 0
        for doc_id in dict.fromkeys(r["document_id"] for r in store.without_anchor_before()):
            p, g = inbox.place(doc_id)
            done, gone = done + p, gone + g
        print(f"{done} passage(s) placed, {gone} with no mark left in their document")
        return 0

    if a.cmd == "reply":
        c = o.comment(a.comment_id)
        root = c.get("parentCommentId") or c["id"]
        r = o.reply(c["documentId"], root, a.text)
        print(f"replied in thread {root} as {o.me()['name']}: {r['id']}")
        return 0

    if a.cmd == "resolve":
        c = o.comment(a.comment_id)
        o.resolve(c.get("parentCommentId") or c["id"])
        print("resolved")
        return 0

    if a.cmd == "link":
        from .outline import doc_url
        by_repo: dict = {}
        bad = 0
        for f in a.files:
            hit = locate(cfg, Path(f))
            if not hit:
                print(f"not published: {f} is in no configured repo (nor in a git worktree of "
                      "one). Put it in a repo margin publishes, or add its repo to the config.",
                      file=sys.stderr)
                bad = 1
                continue
            by_repo.setdefault((hit[0].name, hit[2]), (hit[0], []))[1].append(hit[1])
        author = cfg.author()            # the comments on what you link come back to you
        check = text_check()
        for (name, root), (repo, rels) in by_repo.items():
            syncer = Syncer(o, store, repo, repos=cfg.repos, check=check)
            got = {rel: (d, st, det) for rel, d, st, det in syncer.publish_status(rels, root)}
            for rel, (d, _, _) in got.items():
                if d and author:
                    store.put(f"author:{d['id']}", author)
            for rel in rels:
                d, status, detail = got.get(rel, (None, "", ""))
                if d and status == "ok":
                    print(f"[{d['title']}]({doc_url(cfg.url, d)})")
                    nowhere = syncer.links_to_nothing(rel)
                    if nowhere:
                        print(f"  in {rel}, {nowhere}", file=sys.stderr)
                elif d and status == "waiting":
                    print(f"[{d['title']}]({doc_url(cfg.url, d)})")
                    print(f"  {rel} is not on it yet: {detail}", file=sys.stderr)
                elif d:
                    # The document exists but does not say what the file says. A link printed here
                    # read as "published" and a chat reported a section that never reached Outline.
                    # ⭐ which kind it is, so a chat neither stops to ask about an edit nobody made
                    # nor forces its file over one a person did make (2026-10-16)
                    why = (" Nobody edited it: Outline cannot hold a text that long, so margin sent nothing."
                           if status == "too-big" else
                           " Take it out of the file and link it again." if status == "held" else
                           " The other files are published as usual."
                           if status == "error" else
                           " Nobody edited it: margin could not patch it into the file's text. "
                           "`margin accept-file` publishes the file when only margin has edited it."
                           if status in ("cannot-patch", "drift") else
                           " Someone may have edited it in Outline: `margin accept-file` publishes the "
                           "file only if nobody did, and otherwise names who did.")
                    # ⛔ what is on the page is read, never assumed: it said "still has the older text" of a page
                    # that already had most of the change. An error, cannot-patch and drift say it in their detail
                    page = {"too-big": " The document is as it was before.",
                            "conflict": " The document has the text written in Outline, without this change.",
                            "outline-edited": " The document has the text written in Outline.",
                            }.get(status, "")
                    print(f"not published: {name}/{rel} is {status}"
                          + (f" ({detail})" if detail else "")
                          + f".{page} The document: [{d['title']}]({doc_url(cfg.url, d)}).{why}", file=sys.stderr)
                    bad = 1
                elif status in ("too-big", "held"):
                    print(f"not published: {name}/{rel} is {status} ({detail}).", file=sys.stderr)
                    bad = 1
                elif status == "unreachable":
                    print(f"not published: {name}/{rel}. {detail[0].upper()}{detail[1:]}. Link it again.", file=sys.stderr)
                    bad = 1
                elif status == "error":
                    print(f"not published: {name}/{rel}, Outline refused it ({detail}).", file=sys.stderr)
                    bad = 1
                else:
                    print(f"not published: {name}/{rel} is excluded by the repo's include or "
                          "exclude patterns, or is not markdown", file=sys.stderr)
                    bad = 1
        if unread(check):
            print(unread(check), file=sys.stderr)
        return bad

    if a.cmd in ("accept-file", "accept-merged"):
        from .outline import doc_url
        bad, check = 0, text_check()
        for f in a.files:
            hit = locate(cfg, Path(f))
            if not hit:
                print(f"refused: {f} is in no configured repo", file=sys.stderr)
                bad = 1
                continue
            s = Syncer(o, store, hit[0], repos=cfg.repos, check=check)
            if a.cmd == "accept-file":
                r = s.accept_file(hit[1], hit[2])
            else:
                r = s.accept_merged(hit[1], hit[2], tuple(a.undo))
            row = store.doc(hit[0].name, r.path)
            if r.action in ("patched", "unchanged") and row and row["status"] == "ok":
                d = o.document(row["doc_id"])
                print(f"accepted the file: [{d['title']}]({doc_url(cfg.url, d)})")
            else:
                print(f"refused: {hit[0].name}/{hit[1]} ({r.action}"
                      + (f": {r.detail}" if r.detail else "") + ")", file=sys.stderr)
                bad = 1
        if unread(check):
            print(unread(check), file=sys.stderr)
        return bad

    if a.cmd == "thread":
        root, rows = thread_of(o, a.comment_id)
        if root.get("anchorText"):
            print(f'on "{root["anchorText"]}"')
        for x in rows:
            print(f"[{x['id']}] {x['createdBy']['name']}: {comment_text(x.get('data'))}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
