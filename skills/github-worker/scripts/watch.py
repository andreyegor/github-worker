"""BB script automation. Observe GitHub first, then dispatch only actionable changes."""
import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import budget
import worker as w
from worker import items, save

AUTOMATION = w.CONFIG["automation"]


def discussion(signals, api, target, pr=False):
    general = items(f"{api}/issues/{target}/comments")
    groups = {"comment": general}
    if pr:
        groups["inline"] = items(f"{api}/pulls/{target}/comments")
        groups["review"] = items(f"{api}/pulls/{target}/reviews")
    # Ignore edits to an already answered revision and comments by bots.
    answered = set()
    for entries in groups.values():
        for entry in entries:
            if (entry.get("user") or {}).get("id") == w.USER_ID:
                answered.update(re.findall(r"<!-- github-worker:([a-z]+:\d+:[a-f0-9]+) -->",
                                           entry.get("body") or ""))
    for kind, entries in groups.items():
        for entry in entries:
            if not w.human_comment(entry) or entry.get("state") in {"PENDING", "DISMISSED"}:
                continue
            version = w.body_version(entry)
            if f"{kind}:{entry['id']}:{version}" not in answered:
                signals[f"{kind} {target} {int(entry['id'])}"] = version


def failures(signals, api, pr):
    sha = pr["head"]["sha"]
    base = f"{api}/commits/{sha}"
    for check in items(f"{base}/check-runs?filter=latest", ".check_runs[]"):
        if check["conclusion"] in {"failure", "timed_out", "startup_failure"}:
            signals[f"check {pr['number']} {check['id']}"] = sha
    # The statuses endpoint orders each context newest first.
    seen = set()
    for status in items(f"{base}/statuses"):
        if status["context"] not in seen and status["state"] in {"failure", "error"}:
            signals[f"status {pr['number']} {status['id']}"] = sha
        seen.add(status["context"])


def snapshot(repo):
    api = f"repos/{repo}"
    issues = items(f"{api}/issues?state=open&assignee={w.LOGIN}")
    current = {}
    for issue in issues:
        if w.eligible(api, issue):
            n = str(issue["number"])
            # updated_at also changes on our own replies and unrelated label changes.
            current[n] = {"issue": w.body_version({"body": issue["title"] + "\n" + (issue.get("body") or "")})}
            if issue.get("comments") and not issue.get("locked"):
                discussion(current[n], api, n)
    if current:
        for pr in items(f"{api}/pulls?state=open"):
            match = re.fullmatch(rf"{re.escape(w.BRANCH_PREFIX)}([1-9][0-9]*)", pr["head"]["ref"])
            if (not match or match[1] not in current or pr["state"] != "open"
                    or pr["user"]["id"] != w.USER_ID or not pr["head"]["repo"]
                    or pr["head"]["repo"]["id"] != pr["base"]["repo"]["id"]):
                continue
            signals = current[match[1]]
            if not pr.get("locked"):
                discussion(signals, api, pr["number"], pr=True)
            failures(signals, api, pr)
    return current


def bb(*args, message=None):
    raw = subprocess.check_output(["bb", *args, "--json"], input=message, text=True, timeout=w.RUNTIME["bb_timeout"])
    return json.loads(raw)


def verify_project(project, repo):
    w.validate_repo(repo)
    w.require(re.fullmatch(r"proj_[a-zA-Z0-9_-]+", project), "Нужен ID проекта BB.")
    config = bb("project", "show", project)
    url = (config.get("gitRemoteUrl") or "").lower().removesuffix(".git")
    w.require(config["id"] == project and any(s["hostId"] == w.HOST for s in config["sources"])
              and url in {prefix + repo.lower() for prefix in
                          ("https://github.com/", "git@github.com:", "ssh://git@github.com/")},
              "Выбери проект этого репозитория с рабочей папкой на настроенном хосте BB.")


def changes(before, current):
    for n in sorted(current, key=int):
        if n not in before:
            yield n, ["assigned"]
        else:
            events = sorted(k for k, v in current[n].items() if before[n].get(k) != v)
            if events:
                yield n, events


def tick(path, project, repo):
    state = json.loads(path.read_text()) if path.exists() else None
    if state is not None:
        w.require(state["repo"] == repo, "Для этого проекта сохранён другой репозиторий.")
    current = snapshot(repo)
    if state is None:
        save(path, {"repo": repo, "seen": current, "threads": {}})
        return

    # Keep undispatched changes pending, including those arriving while the owner is busy.
    before = state["seen"]
    pending = dict(changes(before, current))
    paused = state.get("paused", {})
    for n in list(paused):
        if n not in current or paused[n] != state["threads"].get(n):
            del paused[n]
        else:
            pending.setdefault(n, []).append("resume")
    state["seen"] = {n: (before[n] if n in pending else current[n])
                     for n in current if n in before}
    unavailable = []
    subscription = None
    for n, events in sorted(pending.items(), key=lambda pair: pair[1] == ["assigned"]):
        if n in state.get("sending", {}):
            continue
        thread = state["threads"].get(n)
        if thread:
            rows = bb("thread", "list", "--project", project, "--machine", w.HOST,
                      "--thread", thread, "--include-hidden")
            if len(rows) != 1 or rows[0]["id"] != thread or rows[0]["archivedAt"]:
                unavailable.append(n)
                continue
            if rows[0]["status"] not in {"idle", "error"}:
                continue

        # Check only actionable changes, before marking a delivery in progress.
        if subscription is None:
            subscription = budget.subscription(w.CONFIG)
        if subscription["blocked"]:
            break
        if thread and budget.tokens(w.CONFIG, thread)["blocked"]:
            continue

        message = (f"Используй скилл github-worker в режиме работы только для {repo} issue #{n}. "
                   f"События Automations: {', '.join(events)}. Сверь их актуальность в GitHub. "
                   "Ответь по существу на новые вопросы и замечания. Если нужны изменения кода, "
                   "доведи задачу до PR или обнови его. Не переключайся на другие задачи.")
        # BB spawn/tell have no idempotency key. A lost acknowledgement must not cause a second run.
        state.setdefault("sending", {})[n] = current[n]
        save(path, state)
        if thread:
            result = bb("thread", "tell", thread, "--mode", "queue", "--message-file", "-", message=message)
            w.require(result["delivery"] in {"sent", "queued"}, "BB не подтвердил доставку.")
        else:
            result = bb("thread", "spawn", "--project", project, "--machine", w.HOST,
                        "--new-environment", "worktree", "--provider", AUTOMATION["provider"],
                        "--permission-mode", AUTOMATION["permission_mode"],
                        "--title", f"github-worker {repo} #{n}", "--prompt-file", "-", message=message)
            state["threads"][n] = result["id"]
        del state["sending"][n]
        paused.pop(n, None)
        state["seen"][n] = current[n]
        save(path, state)
        print(f"{repo} #{n} → {state['threads'][n]}")
        return
    if state["seen"] != before:
        save(path, state)
    if state.get("sending"):
        raise SystemExit("Проверь незавершённую отправку BB для задач " + ", ".join(state["sending"]))
    if unavailable:
        raise SystemExit("Недоступны треды BB для задач " + ", ".join(unavailable))


def automation_plan(project, repo):
    """Build the command for review. Only the operator can enable polling."""
    script = w.DATA_DIR / "skills/github-worker/scripts/watch.py"
    command = shlex.join([sys.executable, "-IB", str(script), "--run", repo])
    return shlex.join(["bb", "automation", "create", "--project", project,
                       "--name", f"github-worker {repo}", "--cron", AUTOMATION["cron"],
                       "--timezone", AUTOMATION["timezone"], "--timeout", AUTOMATION["timeout"],
                       "--working-directory", "automation-storage", "--interpreter", "sh",
                       "--script", "exec " + command, "--json"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", metavar="OWNER/REPO")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="Print the setup command without running it")
    mode.add_argument("--run", action="store_true", help="Only for a BB script automation")
    args = parser.parse_args()
    w.guard(True)
    project = os.getenv("BB_PROJECT_ID", "")
    verify_project(project, args.repo)
    if args.plan:
        print(automation_plan(project, args.repo))
        return
    if not args.run:
        print(f"{args.repo} · доступных задач {len(snapshot(args.repo))}")
        return
    w.require(os.getenv("BB_AUTOMATION_ID") and os.getenv("BB_AUTOMATION_RUN_ID")
              and not os.getenv("BB_THREAD_ID"), "Нужен запуск из BB Automations.")
    os.umask(0o077)
    directory = Path(AUTOMATION["state_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{project}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tick(directory / f"{project}.json", project, args.repo)


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Опрос остановлен ({type(error).__name__}). Проверь журнал BB.") from None
