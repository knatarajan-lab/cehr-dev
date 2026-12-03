#!/usr/bin/env python3
"""Run whitelisted commands on a listed server over ssh, and read only logs and metrics.

The only way the plugin reaches a server. A job's output goes to a log file on the server
and is never returned, and a file is read only when its folder and its name are both
listed in ~/.config/cehr-dev/servers.json. `du` gives only the total size of a listed
folder. Every ssh call and every refusal is appended
to ~/.config/cehr-dev/audit.jsonl. Python 3.8+, standard library only.
"""
import argparse
import datetime
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
from shlex import quote

FOLDER = os.path.expanduser("~/.config/cehr-dev")
CONFIG, AUDIT = os.path.join(FOLDER, "servers.json"), os.path.join(FOLDER, "audit.jsonl")
# the jobs these repositories may run on every listed server; `run` in the user's file adds more
MODULES = ["cehrgpt.runners.hf_cehrgpt_pretrain_runner", "cehrgpt.runners.hf_cehrgpt_finetune_runner",
           "cehrgpt.tools.linear_prob.compute_cehrgpt_features", "cehrgpt.tools.linear_prob.train_with_cehrgpt_features",
           "cehrgpt.time_to_event.time_to_event_prediction", "cehrgpt.generation.generate_batch_hf_gpt_sequence",
           "cehrgpt.generation.cehrgpt_conditional_generation"]
RUN = {"cehrgpt": [f"python -m {m}" for m in MODULES] + ["bash scripts/run_linear_prob.sh"]}
# the hierarchical model goes through the launcher; the probe fit and the original model do not
RUN["cehrgpt-turbo"] = ([f"python -m cehrgpt_turbo.run {m}" for m in MODULES] + RUN["cehrgpt"]
                        + ["python scripts/build_phenotypes.py"])
# a list entry that is only an interpreter or launcher, or ends in a bare `scripts/` or `cehrgpt.`: it allows nothing
CATCH_ALL = re.compile(r"^(uv run ?)?(\S*/)?(python[\d.]*|bash|sh|zsh|torchrun|)( -\S+)*( cehrgpt_turbo\.run| \S*[./])?$")
# cehrgpt_turbo.run options without a value; the others are written --name=value before the module
TURBO_FLAGS = {"--group_summary_token", "--remove_duplicates", "--one_shot_decoder", "--one_shot_isolated",
               "--train_one_shot_only", "--one_shot_generation"}
READ_NAMES = ["*.log", "trainer_state.json", "metrics.json", "*_metrics.json", "all_results.json",
              "train_results.json", "eval_results.json"]
# folders whose total size `du` may report; a `size_names` list in the user's file replaces it
SIZE_NAMES = ["*features_with_label", "*dataset_prepared*"]
PROBE = ('printf "home=%s\\n" "$HOME"; for d in ' + " ".join(RUN) + '; do [ -d "$HOME/$d/.git" ] && '
         'printf "repo=%s venv=%s\\n" "$d" "$(for v in .venv venv; do [ -f "$HOME/$d/$v/bin/activate" ] && echo $v && break; done)"; done; true')
# never readable, whatever the list says
DATA_SUFFIXES = (".parquet", ".arrow", ".feather", ".pkl", ".pickle", ".npy", ".npz", ".pt",
                 ".pth", ".bin", ".safetensors", ".h5", ".hdf5", ".db", ".sqlite", ".jsonl")
NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
BRANCH = re.compile(r"^[A-Za-z0-9._/][A-Za-z0-9._/-]{0,99}$")
SAFE_ARG = re.compile(r"^[A-Za-z0-9_./:,=@%+-]+$")
STATUS = ("nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total --format=csv; "
          "free -g; df -h; uptime; ps -eo user,pid,etime,pcpu,rss,args --sort=-rss | head -25 | cut -c1-200")
# torchrun options that may come before a listed `-m` module
TORCHRUN = ["nproc_per_node", "nnodes", "master_port", "standalone"]
GITHUB = re.compile(r"^(https://github\.com/|git@github\.com:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# exits 4 unless the folder's files are those of commit {head}: every tracked file is hashed again with a fresh
# index, the job's script is one of them, and no other Python file may sit where an import would find it
SAME_CODE = r"""( cd {path} && export GIT_NO_REPLACE_OBJECTS=1 GIT_INDEX_FILE="$(mktemp -u)" || exit 4
trap 'rm -f "$GIT_INDEX_FILE" "$GIT_INDEX_FILE.names"' EXIT
g() {{ git --git-dir=.git --work-tree=. -c core.fsmonitor=false -c core.sparseCheckout=false "$@"; }}
[ "$(g rev-parse HEAD)" = {head} ] && g read-tree {head} && g update-index --refresh && g ls-files > "$GIT_INDEX_FILE.names" || exit 4
[ -z {script} ] || grep -qxF -e {script} "$GIT_INDEX_FILE.names" || {{ echo {script}: not in the commit; exit 4; }}
code() {{ find -L "$@" \( -name '*.py' -o -name '*.pyc' -o -name '*.so' \) ! -path '*/__pycache__/*' 2>/dev/null; }}
! {{ code . -maxdepth 1; find -L . -mindepth 2 -maxdepth 2 -name '__init__.*' 2>/dev/null; code {folders}; }} |
sed 's|^\./||' | grep -vxF -f "$GIT_INDEX_FILE.names" | sed 's|$|: not in the commit|' | grep . ) ||
{{ echo 'not started: the code in '{path}' is not commit {head}'; exit 4; }}
"""
GIT = {"status": "status --short --branch", "fetch": "fetch", "pull": "pull --ff-only"}


def audit(**fields):
    """Append one line to the user's audit file."""
    os.makedirs(FOLDER, exist_ok=True)
    entry = {"time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
             "cwd": os.getcwd(), "argv": sys.argv[1:], **fields}
    with os.fdopen(os.open(AUDIT, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
        f.write(json.dumps(entry) + "\n")


def fail(message):
    audit(outcome="refused", reason=message)
    sys.exit(f"refused: {message}")


def ssh(host, remote):
    audit(outcome="sent", host=host, remote=remote)  # before it runs: no record, no command
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote],
                       capture_output=True, text=True, errors="replace")
    out = (r.stdout + r.stderr)[:20000]
    audit(outcome="finished", host=host, exit=r.returncode, output_chars=len(out))
    return r.returncode, out


def proposal(host, read_roots):
    """The default entry for a new server, from where the known repositories are on it."""
    rc, out = ssh(host, PROBE)
    home = next((line[5:] for line in out.splitlines() if line.startswith("home=")), "")
    if rc or not home.startswith("/"):
        fail(f"cannot reach {host} or read its home folder: {out.strip()[:200]}")
    repos = {}
    for line in out.splitlines():
        found = dict(word.split("=", 1) for word in line.split() if "=" in word)
        name, venv = found.get("repo"), found.get("venv")
        if name in RUN:
            repos[name] = {"path": f"{home}/{name}",
                           "setup": f"source {venv}/bin/activate" if venv in (".venv", "venv") else "true"}
    if not repos:
        fail(f"none of {list(RUN)} found in {home} on {host}; the user writes this entry by hand")
    if any(not root.startswith("/") or ".." in root for root in read_roots):
        fail("--read-root takes absolute folders")
    return {"repos": repos, "log_dir": f"{home}/cc_logs", "read_roots": [f"{home}/cc_logs"] + read_roots,
            "deny_parts": ["dataset_prepared", "patient_sequence"],
            "env": ["CUDA_VISIBLE_DEVICES", "HF_HOME", "PYTHONPATH"]}


def check_path(cfg, server, path):
    """Refuse unless the file is inside a listed folder and has a listed name."""
    path = posixpath.normpath(path)
    if not any(path.startswith(root.rstrip("/") + "/") for root in server.get("read_roots", [])):
        fail(f"{path} is not inside a readable folder: {server.get('read_roots', [])}")
    for part in path.split("/"):
        if any(fnmatch.fnmatch(part, pattern) for pattern in server.get("deny_parts", [])):
            fail(f"{path}: '{part}' is on the deny list")
    name = posixpath.basename(path)
    if name.lower().endswith(DATA_SUFFIXES):
        fail(f"{name} is a data file; data files are never read")
    if not any(fnmatch.fnmatch(name, pattern) for pattern in cfg.get("read_names", [])):
        fail(f"{name} is not a readable file name: {cfg.get('read_names', [])}")
    return path


def kind(name, repo):
    """Which known repository this is, by its name or its folder."""
    return next((k for k in (name, posixpath.basename(repo["path"].rstrip("/"))) if k in RUN), None)


def jobs(name, repo):
    """What a repository may run: the fixed jobs if it is a known one, and the user's own."""
    return RUN.get(kind(name, repo), []) + repo.get("run", [])


def repository(server, name):
    """The repository a job or git command works in; a server may list several."""
    repos = server.get("repos", {})
    if name is None and len(repos) == 1:
        name = next(iter(repos))
    if name not in repos:
        fail(f"choose a listed repository with --repo: {', '.join(repos) or 'none listed'}")
    repos[name]["run"] = jobs(name, repos[name])  # in memory only
    return repos[name]


def plain_command(words):
    """A command as the list spells it: without -u, torchrun and its options, or the turbo launcher's options."""
    rest = words[1:]
    if words[0] == "torchrun":
        while rest and rest[0].startswith("--") and rest[0][2:].split("=")[0].replace("-", "_") in TORCHRUN:
            rest = rest[1:]
    elif words[0] != "python":
        return " ".join(words)
    elif rest[:1] == ["-u"]:
        rest = rest[1:]
    if rest[:2] == ["-m", "cehrgpt_turbo.run"]:
        options = rest[2:]
        while options and options[0].startswith("--") and ("=" in options[0] or options[0] in TURBO_FLAGS):
            options = options[1:]
        rest = rest[:2] + options
    return " ".join(["python", *rest])


def listed(command, entry):
    """Whether a list entry names this job; arguments may follow it."""
    entry = entry.strip().replace("python -u ", "python ")
    return not CATCH_ALL.search(entry) and f"{command} ".startswith(f"{entry} ")


def job_code(server, repo):
    """The repositories whose code a job may run: its own and, for cehrgpt-turbo, the listed cehrgpt checkout."""
    kinds = [(kind(name, r), r) for name, r in server.get("repos", {}).items()]
    turbo = any(r is repo and k == "cehrgpt-turbo" for k, r in kinds)
    return [repo] + [r for k, r in kinds if turbo and k == "cehrgpt"]


def job_script(words):
    """The script file a job runs, or an empty string for a module."""
    plain = plain_command(words).split()
    if plain[1:2] == ["-m"]:
        return ""
    return next((w for w in plain if w.endswith((".py", ".sh"))), plain[1] if plain[0] in ("bash", "sh") and plain[1:] else "")


def code_check(host, server, repo, words):
    """Shell lines that stop a start unless the code on the server is the tip of a branch on GitHub."""
    job, lines = job_script(words), ""
    for r in job_code(server, repo):
        url = r.get("github", "")
        if not GITHUB.match(url):
            fail(f"{r['path']} has no `github` address to check its code against; see references/setup.md")
        # asked from this machine, so nothing on the server can change the answer
        tips = subprocess.run(["git", "ls-remote", "--heads", url], capture_output=True, text=True, cwd="/",
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if tips.returncode:
            fail(f"cannot read the branches of {url}: {tips.stderr.strip()[:200]}")
        head = (ssh(host, f"git -C {quote(r['path'])} rev-parse HEAD")[1].split() or [""])[0]  # warnings may follow
        if head not in [line.split()[0] for line in tips.stdout.splitlines()]:
            fail(f"{r['path']} is at {head[:60]}, which is not the latest commit of any branch of {url}")
        # turbo's run_linear_prob.sh runs the one of cehrgpt
        script = job if r is repo or job == "scripts/run_linear_prob.sh" else ""
        if script:
            script = posixpath.relpath(posixpath.join(r["path"], script), r["path"])
        # python also imports from its script's folder
        folders = ["src"] + ([posixpath.dirname(script) or "."] if script.endswith(".py") else [])
        lines += SAME_CODE.format(path=quote(r["path"]), head=head, script=quote(script), folders=" ".join(map(quote, folders)))
    return lines


def job_command(server, repo, env, words):
    """The shell line of a job: only listed commands, plain arguments, listed variables."""
    if not any(listed(plain_command(words), entry) for entry in repo.get("run", [])):
        hint = f"; before -m, torchrun takes only --{', --'.join(TORCHRUN)}" if words[0] == "torchrun" else ""
        hint += "; cehrgpt_turbo.run options are written --name=value" if "cehrgpt_turbo.run" in words else ""
        fail(f"'{' '.join(words)}' is not a listed command: {repo.get('run', [])}; an entry must spell out one job{hint}")
    for word in words:
        if not SAFE_ARG.match(word) or ".." in word:
            fail(f"argument '{word}' is not allowed (quotes, spaces, shell syntax, or '..')")
    for item in env:
        if "=" not in item or item.split("=")[0] not in server.get("env", []) or not SAFE_ARG.match(item):
            fail(f"variable '{item}' is not allowed; listed variables: {server.get('env', [])}")
        roots = [r["path"].rstrip("/") + end for r in job_code(server, repo) for end in ("", "/src")]
        name, value = item.split("=", 1)
        if name in ("PYTHONPATH", "CEHRGPT_HOME") and any(p.rstrip("/") not in roots for p in value.split(":")):
            fail(f"{name} may only name checked code: {roots}")
    # cehrgpt-turbo finds cehrgpt's scripts through CEHRGPT_HOME: always the checked folder
    home = [f"CEHRGPT_HOME={quote(r['path'])}" for r in job_code(server, repo)[1:2]]
    return " ".join(env + home + words)


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    p = {name: sub.add_parser(name) for name in ("status", "jobs", "start", "stop", "git", "tail", "du", "propose", "accept")}
    for parser in p.values():
        parser.add_argument("server")
    for name in ("start", "stop"):
        p[name].add_argument("name")
    for name in ("start", "git"):
        p[name].add_argument("--repo")
    p["start"].add_argument("--env", action="append", default=[], metavar="KEY=VALUE")
    p["start"].add_argument("command", nargs="+", help="after --")
    p["git"].add_argument("what", choices=[*GIT, "checkout"])
    p["git"].add_argument("branch", nargs="?")
    for name in ("tail", "du"):
        p[name].add_argument("path")
    p["tail"].add_argument("-n", type=int, default=50)
    for name in ("propose", "accept"):
        p[name].add_argument("--read-root", action="append", default=[], help="another folder of logs and metrics")
        p[name].add_argument("--code", action="append", default=[], nargs=2, metavar=("REPO", "URL"),
                             help="the GitHub address a repository's code must match")
    return ap.parse_args()


def set_up_server(args, cfg, host):
    """`propose` shows the entry of a new server, or a listed one with --code added; `accept` also writes it."""
    before = cfg["servers"].get(host)
    if before and (args.read_root or not args.code):
        fail(f"'{host}' is already listed; only --code can be added, the rest is the user's to change")
    entry = {**before, "repos": dict(before["repos"])} if before else proposal(host, args.read_root)
    for name, url in args.code:
        if name not in entry["repos"] or not GITHUB.match(url):
            fail(f"--code takes a repository of {list(entry['repos'])} and its GitHub address")
        if "github" in entry["repos"][name]:
            fail(f"'{name}' already has its GitHub address; only the user changes it")
        entry["repos"][name] = {**entry["repos"][name], "github": url}
    if args.action == "accept":
        audit(outcome="server entry written", host=host, before=before, entry=entry)
        cfg["servers"][host] = entry
        with os.fdopen(os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(cfg, f, indent=2)
    print(json.dumps({host: entry}, indent=2))
    for name, repo in entry["repos"].items():
        print(f"{name} may run: {[job for job in jobs(name, repo) if not CATCH_ALL.search(job.strip())]}")


def remote_command(args, cfg, server, host):
    """The shell line a request runs on the server, after every check."""
    if args.action in ("start", "stop") and not NAME.match(args.name):
        fail("job name: letters, digits, _ and - only")
    if args.action == "status":
        return STATUS
    # a server without tmux: the job is its own process group, its number is in <log_dir>/<name>.pid
    pids = quote(server["log_dir"])
    if args.action == "jobs":
        return ("{ tmux ls 2>/dev/null; for f in " + pids + "/*.pid; do [ -e \"$f\" ] && kill -0 \"$(cat \"$f\")\" 2>/dev/null && "
                "echo \"cc-$(basename \"$f\" .pid): running without tmux\"; done; } | grep . || echo 'no tmux sessions'")
    if args.action == "stop":
        pid = f"{pids}/{args.name}.pid"
        return (f"{{ tmux kill-session -t cc-{args.name} 2>/dev/null || "
                f"{{ kill -- -\"$(cat {pid})\" && rm -f {pid}; }}; }} && echo stopped cc-{args.name}")
    if args.action == "start":
        repo = repository(server, args.repo)
        log = quote(check_path(cfg, server, posixpath.join(server["log_dir"], f"{args.name}.log")))
        job = f"{repo.get('setup', 'true')}; {job_command(server, repo, args.env, args.command)} > {log} 2>&1; echo exit=$? >> {log}"
        return (code_check(host, server, repo, args.command) + f"[ ! -e {log} ] || {{ echo 'log exists, pick another name'; exit 3; }}; "
                f"mkdir -p {quote(server['log_dir'])} && cd {quote(repo['path'])} && "
                f"if command -v tmux >/dev/null; then tmux new-session -d -s cc-{args.name} {quote(job)}; else "
                f"setsid bash -c {quote(f'echo $$ > {pids}/{args.name}.pid; {job}; rm -f {pids}/{args.name}.pid')} "
                f">/dev/null 2>&1 </dev/null & fi && echo started cc-{args.name}, log {log}")
    if args.action == "git":
        if args.what == "checkout" and not (args.branch and BRANCH.match(args.branch)):
            fail("checkout needs a plain branch name")
        return f"git -C {quote(repository(server, args.repo)['path'])} " + (
            f"checkout {quote(args.branch)}" if args.what == "checkout" else GIT[args.what])
    if args.action == "du":
        if not (args.path.startswith("/") and SAFE_ARG.match(args.path)) or ".." in args.path:
            fail("du takes a plain absolute folder")
        names = " -o ".join(f"-name {quote(n)}" for n in cfg.get("size_names", SIZE_NAMES))
        # one total per listed folder: no file is opened and no file name comes back
        return f"find -H {quote(args.path)} -maxdepth 4 -type d \\( {names} \\) -prune -exec du -sh {{}} +"
    rc, real = ssh(host, f"realpath -e -- {quote(check_path(cfg, server, args.path))}")
    if rc:
        fail(f"{args.path} does not exist on {host}")
    # checked again where it really points: a symlink must not lead to data
    return f"tail -n {max(1, min(args.n, 300))} -- {quote(check_path(cfg, server, real.splitlines()[0]))} | cut -c1-400"


def main():
    args = parse_args()
    host, cfg = args.server, {"read_names": READ_NAMES, "servers": {}}
    if os.path.exists(CONFIG):
        with open(CONFIG) as f:
            cfg = json.load(f)
    server = cfg["servers"].get(host)
    if args.action in ("propose", "accept"):
        return set_up_server(args, cfg, host)
    if not server:
        fail(f"'{host}' is not a listed server (listed: {', '.join(cfg['servers']) or 'none'}). "
             f"Offer the user `propose {host}`; see references/setup.md")
    rc, out = ssh(host, remote_command(args, cfg, server, host))
    print(out.rstrip())
    sys.exit(rc)


if __name__ == "__main__":
    main()
