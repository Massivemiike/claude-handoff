<h1 align="center">Claude Handoff</h1>

<p align="center">
  <b>Pick up a Claude Code desktop conversation on another account or another PC, right where you left it.</b>
</p>

<p align="center">
  <img alt="For Windows" src="https://img.shields.io/badge/platform-Windows-0b5cad">
  <img alt="One file, nothing to install" src="https://img.shields.io/badge/install-none%2C%20one%20file-2e7d32">
  <img alt="Runs entirely on your PC" src="https://img.shields.io/badge/runs-100%25%20local-555555">
</p>

<p align="center">
  <img src="docs/screenshot-main.png" alt="Claude Handoff main window: pick an account to copy from, an account to copy to, and the conversations to move" width="860">
</p>

The Claude desktop app keeps each account's **Code tab** sidebar separate. When you switch
accounts, or move to a new PC, your conversations do not come with you.

Claude Handoff moves them, one account at a time:

- **Between accounts on one PC.** Hit a usage limit on one account, copy the conversation
  to another, sign in there and keep going with the full history.
- **Between PCs.** Export to a zip, carry it over, import it. Folder paths are rewritten
  so each conversation opens against the right project folder on the new machine.

Nothing is uploaded anywhere. Sign-in details are never read, copied or exported.

> Claude Handoff is an independent tool. It is not made or endorsed by Anthropic.

## Get it

Download `ClaudeHandoff.exe` from the
[Releases page](https://github.com/Massivemiike/claude-handoff/releases) and double-click it.
That one file is the whole program: nothing to install, and Python is not needed.

Windows may show "Windows protected your PC" the first time, because the file is not
signed by a publisher. Click **More info**, then **Run anyway**.

**One-time setup:** sign in to each of your accounts in the Claude desktop app once and
start one Code-tab session in each, so the account shows up in the list. Use
**Name this account...** to label them (Work, Personal, ...).

## Switch accounts on the same PC

Memory, instructions and skills are shared by all accounts on a PC, so only the conversation moves.

1. Open Claude Handoff. Set **Copy from** to the account you are on and **Copy to** to the
   one you want to continue on.
2. Click **Select latest**, then **Copy selected to target**.
3. In Claude, sign in with the other account and open the Code tab. The conversation is
   in the sidebar.

## Move to another PC

**On the PC you are leaving**

1. Click **Copy 'before you switch' prompt**, paste it into the conversation and let Claude save what it learned.
2. Select the conversations and click **Export to zip...**
3. Save the zip and carry it across (USB stick, network share, cloud drive).

**On the PC you are moving to**

1. Quit Claude (tray icon > Quit).
2. Open Claude Handoff, click **Import from zip...** and pick the zip.
3. Pick the account that should get the conversations, check the project folders, and
   click **Import**.
4. Start Claude and open the Code tab.

The zip holds the conversations and what Claude learned while working on them: project
memory, `CLAUDE.md` files, rules, skills, commands, agents and `HANDOFF.md`, plus a testing
record: which test and check commands were routine, worked out from the conversations, so the new
session knows to run them. It does not hold
your code or test files (use git or copy the folder), settings or credentials, or memory that a claude.ai
account keeps on Anthropic's servers. See [the details](docs/TECHNICAL.md#what-export-puts-in-the-zip).

<p align="center">
  <img src="docs/screenshot-progress.png" alt="Progress window showing percentage, amount done, speed and time left" width="460">
</p>

## Built to be safe with your work

| | |
|---|---|
| **Undo** | Everything it changes is backed up first. **Undo last change** reverses the latest copy or import, even one cut short by a crash or a power cut. |
| **Verified** | Every file is checksummed. An export is read back and checked before it gets its name; a damaged file in a zip is never put in place. |
| **Big exports** | Multi-gigabyte exports stream with flat memory use behind a progress window with a percentage bar, speed, time left and Cancel. |
| **Preview** | **Preview (change nothing)** shows exactly what an import would do. |
| **Repeatable** | Importing the same zip twice changes nothing. Newer conversations are never overwritten by older ones unless you ask. |
| **Private** | Runs entirely on your PC. No network access, no telemetry, no credentials touched. |

## Good to know

- A zip contains the full conversations, including any file contents, command output and
  secrets that appeared in them, and your private notes. Treat it as private.
- Quit Claude before importing into the account it is signed in to.
- Many USB sticks are formatted FAT32, which cannot hold a file over 4 GB. Claude Handoff
  warns you before a large export; reformat the stick as exFAT or export in batches.
- It works with the Claude desktop app's Code tab on Windows. The storage layout is not a
  public format, so a future app update could require an update to this tool.

## Run from source

Python 3.9 or later, standard library only:

```powershell
python claude_handoff.py
```

Command-line use (`--list`, `--export`, `--import`, `--undo`, ...) is shown by:

```powershell
python claude_handoff.py --help
```

`build_exe.cmd` rebuilds `ClaudeHandoff.exe` with PyInstaller. The exe is Windows-only. The
script knows where the desktop app keeps its data on macOS and Linux, but it has only been
tested on Windows 11.

## More

- [HOWTO.md](HOWTO.md): the full step-by-step guide, written to be shared with other users.
- [docs/TECHNICAL.md](docs/TECHNICAL.md): how the desktop app stores conversations, what
  is in a zip, what import rewrites, reliability measures and the command line.

## License

[MIT](LICENSE). Free to use, change and share, with no warranty.
