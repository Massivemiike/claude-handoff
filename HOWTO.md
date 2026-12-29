# Claude Handoff: keep a Claude Code desktop chat going on another account or another PC

Claude Handoff moves conversations from the **Code tab** of the Claude desktop app

- to another account you are signed in to on the same PC, or
- to another PC, using a zip file you carry across.

Nothing is uploaded anywhere and your sign-in details are never touched.

Claude Handoff is an independent tool. It is not made or endorsed by Anthropic.
If you used it under its earlier name, Claudely: delete the old `Claudely.exe` and use
`ClaudeHandoff.exe` instead. Your nicknames, undo records and old zips all still work.

## What you need

- Windows with the Claude desktop app.
- `ClaudeHandoff.exe`. That one file is the whole program: nothing to install, no Python needed.
  Put a copy on every PC you want to move conversations between.

The first time you run it, Windows may show "Windows protected your PC" because the
file is not signed by a publisher. Click **More info**, then **Run anyway**.

## One-time setup (each PC)

1. Sign in to **each** of your accounts in the Claude desktop app once, and start
   one Code-tab session in each. This is what makes the account show up in Claude Handoff.
2. Double-click `ClaudeHandoff.exe`.
3. Pick an account in each dropdown and click **Name this account...** to give it a
   name you recognise (Work, Personal, ...).

---

## Before every move: have Claude write down what it knows

In Claude Handoff click **Copy 'before you switch' prompt**, paste it into the conversation and
let Claude finish. It saves your preferences, decisions, gotchas and testing routine to memory and
writes `HANDOFF.md` in the project folder. Both travel with a move. A move goes to one account at a time.
After the move, start the new session with:
"Read HANDOFF.md, the testing record and your memory first, then run the tests to confirm everything works before continuing."

### The testing record

On every copy, export and import (with **Memory, instructions and skills** left ticked),
Claude Handoff also reads the conversations for the test and check commands that were run, looks
at the project folder for test settings, and saves a short note, `testing-handoff.md`, in the
project's memory: the suites, the commands, how often and when they ran and how they last went.
It is worked out from history, so it can miss things or list a command that no longer exists.
The test files themselves are **not** in the zip: they travel with your project, through git or a
copy of the folder.

---

## A. Switch accounts on the same PC

Memory, instructions and skills are stored once per Windows user, so both accounts already
see them. Only the conversation has to be copied.

1. In Claude, run the prompt above and let the reply finish.
2. Open Claude Handoff.
3. **Copy from**: the account you are on now (marked `SIGNED IN NOW`).
4. **Copy to**: the account you want to continue on.
5. Click **Select latest**, or click the conversations you want (Ctrl+click for several).
6. Click **Copy selected to target** and confirm.
7. In Claude, sign out and sign in with the other account.
8. Open the Code tab. The conversation is in the sidebar. Open it and carry on.

To go back later, do the same with the dropdowns swapped (the **Swap** button).

---

## B. Move to another PC

### On the PC you are leaving

Run the 'before you switch' prompt first. Then:

1. Open Claude Handoff and select the conversations you want to take.
2. Click **Export to zip...**
3. Choose what to export: the selected conversations, everything in this account,
   or everything in every account.
4. Leave **Memory, instructions and skills Claude learned from** ticked, click **Save zip...**
   and save the file.
5. Carry the zip to the other PC (USB stick, network share, cloud drive).
6. Move the **project files** separately (git clone, or copy the folder). The zip
   holds the conversation, not your code.

### On the PC you are moving to

1. Quit Claude completely (tray icon > Quit).
2. Open Claude Handoff and click **Import from zip...**, then pick the zip.
3. **Step 1** - tick the conversations to import (all are selected to begin with).
4. **Step 2** - click the one account that should get them. To add another, import again.
5. **Step 3** - check where each project folder is on this PC. Claude Handoff guesses;
   to fix a row, select it and click **Change folder for the selected row...**
   A folder marked "Will be created (empty)" does not exist yet: either point the
   row at the real folder, or let Claude Handoff create it and put the project there after.
6. Optional: click **Preview (change nothing)** to see what would happen.
7. Click **Import** and confirm. Read the log: it lists plugins to install and files to move by hand.
8. Start Claude, sign in to the account you picked, open the Code tab.

---

## The progress window

Export, import and undo show a progress window with a percentage bar, how much has been
done, the speed, and roughly how long is left. The percentage also shows on the taskbar
button, and the main window stays responsive while it runs.

- **Cancel** stops the job. A cancelled export leaves no zip behind. A cancelled import
  keeps the conversations it had finished; **Undo last change** removes them.
- "Finishing" is the last step of an export: Claude Handoff waits until everything is really on
  the drive, then reads the zip back to check it. On a USB stick this can take a few
  minutes with the bar just moving side to side. Do not unplug the drive until Claude Handoff
  says "Export complete", and then eject the drive from the taskbar first.
- While a job runs, Claude Handoff keeps the PC awake. Leave the laptop lid open.

### Large exports to a USB stick

- Many USB sticks are formatted **FAT32**, which cannot hold a single file over 4 GB.
  Claude Handoff warns you when an export might pass that. Reformat the stick as **exFAT**
  (this erases it), or export fewer conversations per zip.
- The zip is usually much smaller than the size shown "before compression", but not always:
  saved images and other already-compressed files do not shrink.
- Turning off "Sub-agent logs and saved tool outputs" makes the export much smaller.
  The conversations still open and continue; only the detail inside sub-agent steps is left out.

## If something goes wrong

- **An error message appears.** It says what happened in plain words (drive full, drive
  removed, file too large for the drive). Nothing half-finished is left behind: an export
  that fails leaves no zip, and an import can be removed with **Undo last change**.
- **Claude Handoff closes or the PC restarts in the middle of a job.** Start Claude Handoff again. It
  tells you which job was interrupted and how far it got, removes the unfinished file, and
  **Undo last change** removes whatever an interrupted import had already written. Then
  run the job again.
- **"Claude Handoff is already running."** Only one copy runs at a time. Look for it on the taskbar.
- **A conversation was "NOT exported because it could not be read".** Another program had
  its file locked. Close Claude on that PC and export that conversation again.
- **It keeps happening.** Press **Open log folder** and send the files in it
  (`claude-handoff.log`, `crash.log`, and `running.json` if present) to whoever gave you
  Claude Handoff. They record what the program was doing, not the content of your conversations
  (conversation titles and folder names do appear).

## Reading the lists

Main window, column "In target account":

| It says | Meaning |
|---|---|
| Not in target | The other account does not have this conversation yet |
| Target is older | The other account has an out-of-date copy; copy again to refresh |
| Up to date | Nothing to do |
| Target is NEWER | You continued it on the other account; copy in the other direction |

Import window, column "Compared with this PC":

| It says | Meaning |
|---|---|
| New on this PC | Will be added |
| Zip is newer | This PC has an older version; it will be updated |
| Same as this PC | Already here; only missing sidebar entries are added |
| This PC is NEWER | You continued it here; by default this PC's version is kept |

"If a conversation is already on this PC" lets you change that default: keep the
newer one, never replace, always replace, or import it as a separate copy.

## Tips

- Copy or import **first**, open Claude on that account **second**. If Claude is already
  signed in to the account you are adding to, quit it completely before you start.
- **Undo last change** reverses the most recent copy or import. Anything Claude has
  changed since then is left alone.
- Try one conversation first and check it opens before moving many.
- The first message after a move uses more of your quota than usual, because the whole
  conversation is re-read.
- Connectors are per account. A connector only the old account had is not available
  after the move.
- The zip contains everything said in those conversations, including file contents and
  any secrets that appeared, plus your memory notes and instructions. Treat it as private.
- Settings, sign-in details, `.env` and key files are never put in the zip. Set those up
  again by hand.
- Where your own file on the new PC differs, look for `*.from-handoff.md` beside it and merge
  what you want. A newer memory note or `HANDOFF.md` replaces an older one (**Undo last change**
  restores it).
- Memory that your claude.ai account keeps (from chats) is on Anthropic's servers, not on this
  PC, so Claude Handoff cannot take it. Move it by hand in the Claude app: **Settings > Your
  Claude > Export memory**, then import it in the other account. Import is experimental, and an
  organization can turn export off.
- Only Code-tab conversations stored on the PC can be moved. Regular chats, Cowork tasks
  and cloud sessions stay with the account they were made on.

## If no accounts are listed

Sign in to the desktop app, start one Code-tab session, then click **Rescan**.
