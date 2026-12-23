# Security policy

## Reporting a vulnerability

Please report it privately through GitHub: the repository's **Security** tab →
[**Report a vulnerability**](https://github.com/daaain/claude-code-log/security/advisories/new).
Don't open a public issue or pull request for something you believe is exploitable.

Include the version (`claude-code-log --version`), what you observed, and how to reproduce it. A
small transcript that triggers it helps most, with anything private removed.

## What counts

A transcript is full of text nobody vetted (web pages, command output, files from other people),
and transcripts get shared. So claude-code-log treats a transcript's content, ids and paths as
untrusted, along with the names of the files and directories it comes in. We want to know about any
way for them to:

- **run script** in a generated HTML page, or put live HTML into the Markdown output
- **run a command**, or add options to one, from the CLI or the TUI
- **write, move or delete files** outside the places the tool is meant to write

We also want to know about any way for **another website** to read the archive, or change anything,
while `claude-code-log serve` is running.

A generated page shows what the transcript holds, secrets included. That is what it is for, so
check a page before you share it.

## Supported versions

Only the latest release on [PyPI](https://pypi.org/project/claude-code-log/) receives fixes.
