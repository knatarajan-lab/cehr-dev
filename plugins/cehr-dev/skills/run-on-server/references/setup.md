# Setting up run-on-server

The server list is `~/.config/cehr-dev/servers.json`, on your machine and in no
repository. Until a server is listed, nothing can run on it and the agent cannot ssh
anywhere.

## The quick way

Ask the agent to set up a server by its ssh alias. It runs `propose <alias>`, which looks
on the server for the `cehrgpt` and `cehrgpt-turbo` folders in your home folder and shows
you the entry it would write. When you say yes it runs `accept <alias>`.

For a server you already listed, the same two commands replace catch-all entries
(`bash scripts/`, `python -m cehrgpt.` and the like), which no longer allow anything, with
the fixed jobs. Jobs you named yourself stay, and so does everything else in the entry. The audit file keeps the
entry as it was before.

The default entry allows a fixed set of jobs of those repositories (`MODULES` and `RUN` in
`scripts/remote.py`: training, features, probing, prediction, generation), logs in
`~/cc_logs` on the server, and the reading of logs and metrics there. Give more folders
to read with `--read-root`. The agent cannot allow any other command this way: for that,
edit the file yourself, with `servers-template.json` as the reference.

## Which code may run

A job starts only if its checkout is the latest commit of a branch you trust, so each
repository needs its GitHub address and those branches. Tell the agent the branches, and
it adds them to the proposal:

    propose <alias> --code cehrgpt https://github.com/<owner>/cehrgpt main,<branch>

This can be set once per repository. After that, only you change it, in the file.

The address is asked from your machine, so `git ls-remote <address>` must work there
without a password prompt. Before each job the server hashes every tracked file again and
refuses a changed or missing one, and any `.py`, `.pyc` or `.so` file that is not in the
commit and sits in the repository's top folder, in `src/`, or beside the Python script
being run. An extra package in the top folder counts too. Logs, configs, shell scripts
and output folders do not matter. `PYTHONPATH` may only name the checked repositories or
their `src` folder.

## Turning the guard off

If you do not want any of this, run this yourself; the agent is blocked from doing it:

    mkdir -p ~/.config/cehr-dev && touch ~/.config/cehr-dev/declined

With that file and no server list, the hook stands down and direct ssh works as before.

## The fields

| Field | Meaning |
|---|---|
| `read_names` | File names that may be read, as patterns. Anything else is refused. |
| `size_names` | Optional. Names of folders whose total size `du` may report, as patterns. Left out, it is `*features_with_label` and `*dataset_prepared*`. Only totals come back, never file names. |
| server key | The ssh alias from `~/.ssh/config`. Only listed servers can be reached. |
| `repos` | The repositories on the server, each under a name you choose. Add one entry per repository. With more than one, `start` and `git` take `--repo <name>`. |
| `path` | The repository folder. Its jobs start there; `git` runs there. |
| `setup` | Run before every job of that repository, for example to activate its environment. |
| `run` | The commands a job may be, each with any arguments after it. `python -m` also covers `python -u -m` and `torchrun`. Each entry names one job. One that does not, such as `bash scripts/`, `python -m cehrgpt.` or `python -m cehrgpt_turbo.run` with no module after it, is ignored. |
| `github` | The repository's address, `https://github.com/<owner>/<name>` or `git@github.com:<owner>/<name>`. Without it nothing starts. |
| `branches` | The branches whose latest commit may run. Without them nothing starts. List only branches whose commits you review. |
| `log_dir` | Where a started job writes `<name>.log`. Must be inside a `read_roots` folder. |
| `read_roots` | Folders whose logs and metrics may be read. Absolute paths. |
| `deny_parts` | Names of folders that hold nothing but data and are never entered for reading. Keep it short: a results folder that also holds a metrics file should stay readable, since data files in it are refused by type anyway. It does not limit which folders a job may work on. |
| `env` | Variables that `start --env` may set. |

Data formats (parquet, arrow, pickle, numpy, model weights, jsonl) are never readable,
whatever `read_names` says. A csv is readable only if you list a pattern for it; do not
list one that could match per-patient output.

## The audit file

`~/.config/cehr-dev/audit.jsonl` gets one line for every ssh call the script makes
(the exact remote command, then its exit code and how many characters came back), every
request it refused with the reason, and every direct ssh or edit the hook blocked. Each
line has the time and the folder the agent was working in. The output itself is not
stored. The file is yours: the hook stops the agent from editing it, and nothing ever
trims it.

## What this does and does not guarantee

- The script checks every command and path against this file, and follows symlinks
  before reading.
- The plugin's hook blocks every direct `ssh`, `scp` and `sftp`, and `rsync` to a
  host, whatever the server, and blocks edits to this folder. It blocks by default,
  before any server is listed.
- The hook also reads the Python code a command runs, inline or in the script it names,
  and blocks it if it starts ssh. It does not follow imports or read other languages,
  and it does not stop `git` from reaching a server over ssh.
- Both run on your machine and match text, so they stop mistakes, not a determined
  bypass. Two stronger layers are yours to add:
  - Permission rules in `~/.claude/settings.json`, which Claude Code enforces itself:
    `"permissions": {"deny": ["Bash(ssh <alias>:*)", "Bash(scp:*)", "Bash(rsync:*)"]}`
  - An account on the server that cannot read the patient data folders. This is the
    only layer that holds whatever happens on your machine.
- The code check compares with GitHub, so it does not catch bad code that was pushed to a
  branch you listed. Protect those branches and review what goes in. It also does not look
  at installed packages (including a cehrgpt that was installed with pip instead of from
  the checkout), at `__pycache__`, or at git filters set up on the server.
- A job you allow can write anything to its log. Keep `run` to commands whose logs you
  would be comfortable reading aloud.
