# margin

margin publishes the markdown files of your repositories to a self-hosted [Outline](https://github.com/outline/outline) wiki, and brings every comment you leave there back to an AI agent such as Claude Code. You read your docs in a browser or on your phone, select a sentence and comment on it, and the agent answers in the thread and changes the file.

Each repository becomes one Outline collection. Folders become parent documents, and a folder's `README.md` is that folder's page.

## What it does

- **Publishes changes as small patches.** A comment in Outline is attached to a piece of text. Replacing a whole document through Outline's API removes every one of those attachments, so margin never does that. It works out the smallest changes, applies them one at a time, and checks each result against what it expected.
- **Publishes the pictures a file shows.** A local image referenced by a relative path (`![The settings page](shots/settings.png)`) is uploaded once as an attachment of its document, so everyone who can read the document sees it. The file keeps its relative path. A changed picture counts as a changed file.
- **Makes the links between your files work.** A link to another published file by its path (`[the plan](../plans/next.md)`, a folder, or a file of another repository margin publishes) leads to that file's document in Outline, and a `#section` to its heading. The file keeps its path. A page that names a file which is published later is published again by itself once that file has a document. A link to a file margin does not publish stays as it is, and margin names it once.
- **Never settles a disagreement by "newest wins".** margin keeps both sides' text from the last sync. If only the file changed, it patches Outline. If someone edited the document in Outline, or both changed, it leaves both alone and reports the document. It finds such an edit on each catch-up poll, and again before it publishes the document, from the time Outline last saved it and who saved it.
- **Collects comments two ways.** Outline sends a signed webhook for each new comment. A catch-up poll every few minutes finds anything the webhook missed, for example while the machine was asleep. Once an hour it also asks which threads are resolved, because a resolve makes no new comment that the poll would find. A comment that arrives both ways is recorded once.
- **Keeps every comment in its own list, and knows its place in the file.** A comment's place is carried through each change of the file. It is not searched for again, so a comment whose words were rewritten says that it has no sure place, and never moves to the same words somewhere else.
- **Works with a notes app too.** margin can copy chosen files into a folder that a notes app such as Obsidian shows, with the conversations on them. A comment written there joins the same list and Outline, and the answer comes back to the folder. See [Comments in a notes app](#comments-in-a-notes-app).
- **Sends comments in batches.** A burst of comments becomes one message. A batch is delivered after a quiet period (3 minutes by default), never later than a cap after its first comment (15 minutes), and at once when a comment mentions the agent's user.
- **Keeps the agent out of its own inbox.** Comments written by the agent's user are never recorded, so its replies cannot wake it.

## Install

```bash
pip install margin
```

margin needs Python 3.11 or newer and has no dependencies outside the standard library. You also need an Outline server that you can reach, with two users, yourself and the agent. [`examples/outline`](examples/outline) has a Docker Compose setup for Outline, Redis and a small sign-in provider.

## Configure

margin reads `~/.config/margin/config.toml`. Secrets are never written in it. Each secret is the output of a command, for example a password manager or the macOS keychain.

```toml
[outline]
url = "https://docs.example.com"
api_key_command = ["pass", "outline/agent-api-key"]      # the agent's key, a normal member
admin_key_command = ["pass", "outline/admin-api-key"]    # used only to create the webhook
api_url = "http://127.0.0.1:3100"                        # optional: where margin sends its calls, when Outline runs on this machine. Links use url.

[intake]
listen = "127.0.0.1:8771"
webhook_url = "http://host.docker.internal:8771/outline" # the address Outline posts to
secret_command = ["pass", "outline/webhook-secret"]
poll_seconds = 600

[batch]
quiet_seconds = 180
cap_seconds = 900

[notify]
command = ["my-notifier", "{route}"]     # receives each batch as JSON on stdin; {text}, {repo} and {repo_path} are filled in
fallback_route = "triage"                # optional: where a batch goes when the notifier refuses its route

[check]
command = ["claude-ops", "secret-lines"] # optional: a program that reads each text before it is published
route = "triage"                         # optional: who is told when that program cannot run, default the fallback route

[sync]
walk_seconds = 900                       # how often `margin serve` looks for new files; 0 looks on every pass
slow_walk_seconds = 5                    # a longer walk names its largest folders, once a day

[[repo]]
name = "my-project"                      # the Outline collection
path = "~/code/my-project"
exclude = ["vendor/**"]
route = "my-project"                     # passed to the notifier as {route}
joined = ["changelog.d"]                 # optional: folders whose files are published as one page together
```

When `[notify]` has no command, margin prints each batch.

`[check]` names a program that reads a file's text on standard input before margin sends it, for example one that looks for passwords and keys. Exit 0 publishes the file. Exit 3 keeps it back. margin then tells the file's route what the program printed, leaves the document as it was, and publishes every other file as always. Any other end means that nobody read the text. margin publishes the file, says so once to the check's route, and reads the file again as soon as the program answers. The program is started once for each new version of a file, so a pass in which nothing changed starts nothing.

A folder in `joined` is one page. The page has the text of the folder's README.md, if there is one, and then every other markdown file in the folder, in the order of the file names. It fits a folder of many small files that people read as one, for example a change log with one file for each entry. Files in folders below it are pages of their own, as usual. When `[check]` keeps one of the files back, the page is published without it. This also holds for a file that is on the page already. If a later edit makes the check keep it back, its text leaves the page until the file passes again, and a comment on that text then has no place on the page. A file that so far is only in a git worktree joins the page when it reaches the main folder. A joined page has no copy in a `[[folder]]`, because no single file stands behind it.

Outline refuses to send webhooks to private addresses. If margin runs on the same machine as an Outline container, add the container's host gateway address to Outline's `ALLOWED_PRIVATE_IP_ADDRESSES` setting.

## Use

```bash
margin sync                  # publish what changed, in every configured repo
margin sync my-project --full
margin serve                 # webhook receiver, catch-up poll, batching, and a sync of changed files every minute
margin status                # documents that need attention, comments waiting
margin reply <comment-id> "Changed to five minutes, see the Lifetime section."
margin resolve <comment-id>
margin thread <comment-id>
margin link docs/plan.md     # publish these files now and print a Markdown link to each
margin setup-claude          # link the skill, register Outline's MCP, deny its destructive tools
margin setup-claude --no-mcp # the same without registering the MCP server, which every session would start
```

A batch looks like this.

```text
2 new comment(s) in Outline.

### Cache design
my-project/docs/cache.md  https://docs.example.com/doc/cache-design-pbS4AcgGK0
- [393bdced-...] Alex on "least recently used first":
  Please also say what happens when memory is full.
- [819aea0e-...] Alex on "The cache holds entries":
  Is ten minutes measured from write or from last read?
```

The notifier also receives every comment as structured JSON, with the document's title, link and repository path.

## Comments in a notes app

```toml
[[folder]]
path = "~/notes-copies"                  # margin writes copies of the files here, with their pictures
pages = ["my-project/docs/*"]            # which published files, by repo name and path; * also crosses folders
conversations = true                     # and every other page with a comment, from its first comment on
key_command = ["pass", "outline/my-key"] # the Outline key of the person who writes comments in this folder
```

margin writes the copies and reads the comments, and a small addition in the notes app shows and writes them. No two programs write the same file, so a folder that a phone and a computer keep in step has no conflicts.

| File | Written by | What it holds |
|---|---|---|
| `<repo>/<path>.md` | margin | a copy of the file. When somebody changes the copy itself, margin leaves it alone and says so. |
| `Comments/new/<id>.json` | the notes app, once | one comment. margin takes the file away when the page shows it. |
| `Comments/pages/<repo>/<path>.md.json` | margin | every conversation on that file, each with its place in the copy, or with `"sure": false` |
| `Comments/not-taken.json` | margin | the files in `new` that margin could not take, and why. They stay where they are. |

A new comment looks like this. The words are the exact text of the copy, `start` counts as JavaScript counts, and `of` is the SHA-256 of the copy the person read. [`margin/folder.py`](src/margin/folder.py) names every field.

```json
{"id": "5b0c6f0e-6d0f-4c58-9f0e-2f4b7a3f1c55", "page": "my-project/docs/cache.md",
 "words": "least recently used first", "before": "Entries leave ", "after": ".", "start": 212,
 "of": "9f86d0…", "text": "Please also say what happens when memory is full.", "written": "2026-01-05T09:30:00+01:00"}
```

The id is chosen in the notes app and stays the same everywhere, also in Outline. `margin folders` prints what stands in each folder, and compares margin's list of comments with Outline's.

## Limits

- A comment attached to text that the agent then rewrites loses its attachment. The thread stays, with no highlighted text. margin keeps its patches small so that this happens only to text that really changed.
- Outline re-parses a whole list or quote when a patch has to cross into the next block. Comments inside that block lose their attachment the same way. New content at the end of a document is appended and touches nothing.
- Edits made in Outline are reported, not copied back to the file. That direction is planned.

## Related projects

- [claude-ops](https://github.com/drkostas/claude-ops) finds, starts and messages Claude Code chats, for people who run many of them on one machine.

## Licence

MIT
