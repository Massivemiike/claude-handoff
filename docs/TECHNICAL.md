# Claude Handoff 2.6: technical notes

Moves Claude desktop app **Code tab** conversations between accounts on one PC, and
between PCs through a zip file. For a quick start see the [README](../README.md); for
step-by-step use see [HOWTO.md](../HOWTO.md). This page covers how it works underneath.

Claude Handoff is an independent tool. It is not made or endorsed by Anthropic.

Up to version 2.2 this tool was called Claudely. Nothing else changed with the name:
zips made by Claudely import as before, and the first time Claude Handoff starts it moves
the old settings folder (`%USERPROFILE%\.claudely`: nicknames, log, undo records) to
`%USERPROFILE%\.claude-handoff`. If that folder cannot be moved, it stays in use where it is.

## Files

| File | Purpose |
|---|---|
| `ClaudeHandoff.exe` | The whole program in one file. No Python needed. Built by `build_exe.cmd` and published on the Releases page; it is not kept in the repository. |
| `HOWTO.md` | Full instructions to share with it. |
| `claude_handoff.py` | The source. Runs directly with Python 3.9+ (`ClaudeHandoff.cmd` launches it). |
| `build_exe.cmd` | Rebuilds `ClaudeHandoff.exe` from `claude_handoff.py` after a change (needs Python; downloads PyInstaller the first time). |
| `claude-handoff.ico`, `version_info.txt` | Icon and file properties used by the build. |

`ClaudeHandoff.exe` is not code-signed, so Windows SmartScreen may warn the first time it runs
on a PC (**More info** > **Run anyway**), and some antivirus tools are wary of
single-file Python programs. It takes a second or two to start because it unpacks itself
to a temporary folder first.

## How the desktop app stores a conversation

| What | Where | Per account? |
|---|---|---|
| Transcript (all messages and tool calls) | `%USERPROFILE%\.claude\projects\<project>\<id>.jsonl` | No, shared by every account on this Windows user |
| Sub-agent logs, saved tool outputs | `%USERPROFILE%\.claude\projects\<project>\<id>\` | No |
| Project memory | `%USERPROFILE%\.claude\projects\<project>\memory\` (`<project>` is the git repository root when there is one) | No |
| Your instructions, rules, skills and so on | `%USERPROFILE%\.claude\` | No |
| Sidebar record (title, folder, model, which transcript to resume) | `%LOCALAPPDATA%\Claude-Data\claude_*\claude-code-sessions\<account-id>\<org-id>\local_<id>.json` | **Yes** |

`<project>` is the working folder's path with every character that is not a letter or
digit replaced by `-`.

- **Between accounts on one PC** only the sidebar record has to be copied; both accounts
  then point at the same transcript, memory and instructions. The log says so after a copy.
- **Between PCs** everything in the table has to travel, and every folder path inside the
  record and the transcript has to be rewritten for the new PC.

**Leftover folders.** When you switch accounts, the app can create the new organization's
folder under the *old* account id a moment before it learns the new one. That folder looks
like a second organization of the old account, but the app never reads it, so conversations
written there never appear. Claude Handoff spots these (the same organization id under several
accounts, where another account is the one actually using it), labels them
`LEFTOVER FOLDER`, leaves them out of `--to all`, and warns before writing into one.

Claude Handoff never reads or copies sign-in tokens or credentials.

## What export puts in the zip

```
claudely-export.json                     manifest: sessions, folders, SHA-256 of every file
sessions/<sessionId>/record.json         sidebar record
sessions/<sessionId>/<cliId>.jsonl       transcript(s), including earlier ones the session refers to
sessions/<sessionId>/<cliId>/...         sub-agent logs and tool outputs (optional)
memory/<n>/...                           project memory (optional)
context/user/...                         your own instructions, skills and so on (optional)
context/project/<n>/...                  the same kind of files from inside each project (optional)
testing/<n>.json                         testing record of each project (optional)
```

The last four are what Claude learned or was told. `--no-memory`, or unticking the box, leaves
them all out. `CLAUDE_CONFIG_DIR` is honoured in place of `~/.claude`.

| Where | What is taken |
|---|---|
| `~/.claude` | `CLAUDE.md`, `rules/`, `skills/`, `commands/`, `agents/`, `output-styles/`, `workflows/`, `agent-memory/`, `plans/` |
| Project folder | `HANDOFF.md`, `CLAUDE.md`, `CLAUDE.local.md`, `.claude/CLAUDE.md`, `.claude/{rules,skills,commands,agents,output-styles,workflows,agent-memory,agent-memory-local}/` |
| Subfolders, four levels down | The same, except `HANDOFF.md`. Dependency, build and `.git` folders and worktrees are not searched |
| Repository root | The same from the root itself, when the conversation was in a subfolder or worktree |
| Memory | The project's folder, the repository root's, and those of its subfolders and worktrees. If `autoMemoryDirectory` is set in the settings, that folder's `.md` files instead (only that one value is read) |

The manifest also lists the names of installed plugins (names only; import says which are
missing) and files pulled in with `@path` from outside the project and `~/.claude`. Those files
are **not** copied; the export and import logs name them so you can move them by hand.

**Never exported or imported:** `.credentials.json`, `settings.json`, `settings.local.json`,
`.mcp.json`, hooks files and plugin folders, `.env*`, key and certificate files, and files or
folders named like credentials, secrets or tokens (a note such as `token_use.md` still
travels). Links and junctions are not followed. The export log counts what was left out. This
goes by file name: a secret written inside a note or a skill is not detected.

**Not included:** project files other than those above, rewind checkpoints
(`~/.claude/file-history`), prompt history, tasks and to-do lists, and anything a claude.ai
account keeps on Anthropic's servers, such as account memory: that is not on this disk. The
zip can hold private notes, so treat it as private.

## What import does

1. Checks the zip before touching anything: format, every file name (no path tricks),
   sizes, and a SHA-256 for each file as it is read. A damaged conversation is skipped
   and reported; the others still import.
2. Maps each original working folder to a folder on this PC. Guesses the same path under
   your home folder; you can change any of them. Missing folders are created empty.
3. Rewrites paths: every path field in the sidebar record, and every `"cwd"` value in the
   transcripts (Windows form and Git Bash `/c/...` form). No other byte of a transcript changes.
4. Files the transcript under the project name Claude Code expects for the new folder.
5. Writes a sidebar record into each account you picked, using that account's connectors.
6. Places memory, under the repository root if the folder here is in one. New notes are added.
   Where a note differs, the more recently changed one wins and the replaced one is backed up.
   Zips from 2.4 and earlier carry no dates: the local note stays and the incoming one is saved
   as `<name>.from-handoff.md`, with a line in `MEMORY.md`. `MEMORY.md` gains only the lines it lacks.
7. Places instructions and skills: missing files are added, yours are never overwritten,
   except `HANDOFF.md`: the more recently changed one wins and the replaced one is backed up
   (with no date in the zip, yours stays and the incoming one is saved beside it). A
   differing `CLAUDE.md` or plan is saved beside yours as `*.from-handoff.md`.
   Inside `rules`, `skills`, `commands`, `agents`, `output-styles` and `workflows` an extra file
   would be loaded twice, so yours is kept and the log names it.

A move goes to one account at a time.

## The testing record

`testing-handoff.md` in the project's memory folder, with one line in `MEMORY.md`. A copy between
accounts writes it directly; an export puts it in the zip without changing the exporting PC; an
import places it with folders remapped (for a zip made before 2.6, it is worked out from the
zip's transcripts).

- **From transcripts** (sub-agent logs included): Bash and PowerShell calls that run a test,
  lint, type check or build tool, or a script named like a test. Only the program being run
  counts, not words in a commit message or a search. Commands built from shell variables and
  scratch-folder checks are left out. For each: folder, runs, last run, and last result
  (`passed` or `failed` only where the output says so).
  Single-file and filtered runs are counted under one general command per runner and folder,
  with up to three examples; every runner gets a place before any gets a second.
- **From the project folder:** test-like `package.json` scripts, test settings files, test
  folders with file counts and CI workflows that run tests.
- **Secrets:** values that look like secrets are masked, and a command that cannot be made safe
  is left out. This is pattern matching, so treat the note as private like the rest.
- **Merging:** by command and folder, keeping the highest run count per conversation, so
  repeating a move changes nothing. At most 40 commands. Lines added outside the generated block
  are kept; edits inside it are replaced.
- Test files are not in the zip; they travel with the project (git or a folder copy). If no tests
  are found nothing is written, and a failure here is logged without stopping the move. **Undo
  last change** removes it like any other file. `--no-memory` leaves it out.

Conflict choices when a conversation is already on the PC: keep the newer one (default),
never replace, always replace, or import as a separate copy with new ids.

## Long operations

Export, import and undo run on a background thread, so the window never freezes. A progress
window shows a percentage bar, bytes done of the total, speed, elapsed time and an estimate
of the time left; the percentage is also in the window title, so it shows on the taskbar.

- Files are streamed into and out of the zip a megabyte at a time, so a multi-gigabyte
  export does not need that much memory. Entries of 1 GB or more are written in Zip64 form.
- **Cancel** asks for confirmation, then stops within about a second. A cancelled export
  deletes its partial file. A cancelled import keeps what it had finished and records it
  for undo.
- Before an export starts, Claude Handoff warns if the destination is FAT32 and the export could
  pass that format's 4 GB file limit, or if free space looks too low. A full drive, a FAT32
  limit and a removed drive are reported in plain words.
- A side file that cannot be read during export (locked or deleted meanwhile) is left out
  and named in the log; the export carries on.
- Import streams too: each file goes from the zip to disk a megabyte at a time, and folder
  paths inside transcripts are rewritten a block of lines at a time.

## Reliability

Version 2.0 read every file whole into memory and did the work on the window's own thread:
one 1.5 GB file took 3.1 GB of memory (measured), and the window looked hung. 2.1 and 2.2
remove both, and 2.2 adds the following.

- **Memory stays flat.** The same 1.5 GB file now takes about 40 MB, on export and import.
- **Long paths.** Transcript folders are named after the whole project path, so files in
  them often pass Windows' 260-character limit, which most PCs still enforce. Claude Handoff
  reads and writes those folders in the long-path form (`\\?\C:\...`).
- **Busy files are retried.** Antivirus and the search indexer briefly hold files that
  were just written; renames and deletes are retried for a few seconds instead of failing.
- **A finished zip is a good zip.** The export is flushed to the drive itself, read back
  and checked, and only then given its real name. Until then it is `<name>.zip.part`.
- **A transcript Claude is still writing** is cut at its last complete line; nothing
  appended during the export is read.
- **One bad conversation does not sink an export.** If a transcript cannot be read it is
  skipped, named in the log and in the final message, and the rest is exported.
- **A damaged file in a zip** fails that one conversation on import; the file is never put
  in place. Imports are refused up front when the disk cannot hold them.
- **An interrupted import can still be undone.** Every change is noted on disk before it is
  made (`backups\<time>\journal.jsonl`), so after a crash or power cut the next start turns
  those notes into a normal undo record and removes leftover temporary files.
- **Windows is kept awake** while a job runs.
- **One copy at a time.** A second Claude Handoff will not start (or, from the command line, will
  not write) while one is running; read-only commands still work.
- **No silent failures.** Errors in the window, in the worker and anywhere else are written
  to the log with a traceback and shown in a message box.

### If it ever stops unexpectedly

Everything needed to find out why is in `%USERPROFILE%\.claude-handoff` (**Open log folder**):

| File | Holds |
|---|---|
| `claude-handoff.log` | Every action, with version, Windows version and free memory at start, `START`/`END` for each job, and any error with its traceback. Rolls over at 2 MB. |
| `running.json` | Exists only while a job runs: what it is, and every few seconds how far it has got and how much memory is in use. If it is still there at the next start, the last run died; Claude Handoff then reports the job and its last known state, and removes an unfinished `.part` file. |
| `crash.log` | Written only if the program crashes hard (a fault in a library rather than an error). Normally empty. |

If the note shows memory free near zero, the PC ran out of memory. If the log simply stops
with no error and `crash.log` is empty, something outside the program ended it: antivirus,
the drive being pulled, or Windows itself. Windows' own record of that is in Event Viewer >
Windows Logs > Application (look for ClaudeHandoff.exe).

The single-file exe unpacks its libraries to a temporary folder when it starts. Everything
it needs is loaded at start, so a temp-folder clean-up during a long job cannot break it.

## Safety

- Every write is atomic and verified, and anything replaced is backed up first under
  `%USERPROFILE%\.claude-handoff\backups\<time>\`.
- **Undo last change** reverses the latest copy or import. A file Claude has changed since
  is left alone rather than rolled back.
- Importing the same zip twice changes nothing.
- A log of everything Claude Handoff did is kept in `%USERPROFILE%\.claude-handoff\claude-handoff.log`.
- Quit Claude before writing into the account it is signed in to; a running app does not
  notice new records and can overwrite them.

## Command line

```
python claude_handoff.py --list
python claude_handoff.py --copy latest --from current --to Personal [--dry-run]
python claude_handoff.py --export out.zip [--from Work] [--sessions latest|all|ID,ID] [--no-extras] [--no-memory]
python claude_handoff.py --inspect out.zip
python claude_handoff.py --testing-report SESSION_ID    # print the testing record; writes nothing
python claude_handoff.py --import out.zip --to Work [--map "OLD=NEW"] [--on-conflict newest|skip|replace|copy] [--dry-run]
python claude_handoff.py --undo
```

Accounts are given as a nickname, `current` (the signed-in account), or the first characters
of an account id. `--import` takes exactly one account in `--to`.

The same options work with the exe (`.\ClaudeHandoff.exe --list`). Because it is a windowed
program, PowerShell does not wait for it and the output lands after the next prompt; add
`| Out-Host` to make PowerShell wait:

```
.\ClaudeHandoff.exe --list | Out-Host
```

## Limits

- Tested on Windows. macOS and Linux data folders are detected and path rewriting handles
  them, but a real transfer to or from those systems has not been tried.
- File paths quoted inside message text are not rewritten, only the working-folder fields.
- A conversation started in one of the app's own scratch folders is given a new folder
  under `Claude Handoff Imports` in your home folder on the new PC.
- `ClaudeHandoff.exe` is Windows-only (64-bit). On macOS or Linux run `claude_handoff.py` with Python 3.9+ and tkinter.
