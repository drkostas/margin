# margin

margin publishes the markdown files of your repositories to a self-hosted [Outline](https://github.com/outline/outline) wiki, and brings every comment you leave there back to an AI agent such as Claude Code. You read your docs in a browser or on your phone, select a sentence and comment on it, and the agent answers in the thread and changes the file.

Each repository becomes one Outline collection. Folders become parent documents, and a folder's `README.md` is that folder's page.

## What it does

- **Publishes changes as small patches.** A comment in Outline is attached to a piece of text. Replacing a whole document through Outline's API removes every one of those attachments, so margin never does that. It works out the smallest changes, applies them one at a time, and checks each result against what it expected.
- **Publishes the pictures a file shows.** A local image referenced by a relative path (`![The settings page](shots/settings.png)`) is uploaded once as an attachment of its document, so everyone who can read the document sees it. The file keeps its relative path. A changed picture counts as a changed file.
- **Makes the links between your files work.** A link to another published file by its path (`[the plan](../plans/next.md)`, a folder, or a file of another repository margin publishes) leads to that file's document in Outline, and a `#section` to its heading. The file keeps its path. A page that names a file which is published later is published again by itself once that file has a document. A link to a file margin does not publish stays as it is, and margin names it once.
- **Never settles a disagreement by "newest wins".** margin keeps both sides' text from the last sync. If only the file changed, it patches Outline. If someone edited the document in Outline, or both changed, it leaves both alone and reports the document. It finds such an edit on each catch-up poll, and again before it publishes the document, from the time Outline last saved it and who saved it.
- **Collects comments two ways.** Outline sends a signed webhook for each new comment. A catch-up poll every few minutes finds anything the webhook missed, for example while the machine was asleep. Once an hour it also asks which threads are resolved, because a resolve makes no new comment that the poll would find. A comment that arrives both ways is recorded once.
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
```

When `[notify]` has no command, margin prints each batch.

`[check]` names a program that reads a file's text on standard input before margin sends it, for example one that looks for passwords and keys. Exit 0 publishes the file. Exit 3 keeps it back. margin then tells the file's route what the program printed, leaves the document as it was, and publishes every other file as always. Any other end means that nobody read the text. margin publishes the file, says so once to the check's route, and reads the file again as soon as the program answers. The program is started once for each new version of a file, so a pass in which nothing changed starts nothing.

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

## Limits

- A comment attached to text that the agent then rewrites loses its attachment. The thread stays, with no highlighted text. margin keeps its patches small so that this happens only to text that really changed.
- Outline re-parses a whole list or quote when a patch has to cross into the next block. Comments inside that block lose their attachment the same way. New content at the end of a document is appended and touches nothing.
- Edits made in Outline are reported, not copied back to the file. That direction is planned.

## Licence

MIT
