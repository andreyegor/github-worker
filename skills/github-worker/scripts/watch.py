"""BB script automation. Observe GitHub first, then dispatch only actionable changes."""
import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import budget
import worker as w
from worker import items, save

AUTOMATION = w.CONFIG["automation"]


def pull_status(signals, pr, reviews, ci_version):
    status = "draft" if pr.get("draft") else "ready"
    decisions = {}
    for review in reviews:
        user = review.get("user") or {}
        if (user.get("type") == "User" and user.get("id") not in (None, w.USER_ID)
                and not review.get("performed_via_github_app")
                and review.get("state") in {"APPROVED", "CHANGES_REQUESTED"}):
            decisions[user["id"]] = review
    if decisions:
        states = sorted(r["state"] for r in decisions.values())
        if status == "ready" and "CHANGES_REQUESTED" not in states:
            # Wake the agent even for a repeated approval without a body.
            for review in decisions.values():
                key = f"approval {pr['number']} {int(review['id'])}"
                signals[key] = f"{pr['head']['sha']} {w.body_version(review)} {ci_version}"
        status += " " + ",".join(states)
    return status


def discussion(signals, api, target, reviews=None):
    general = items(f"{api}/issues/{target}/comments")
    groups = {"comment": general}
    if reviews is not None:
        groups["inline"] = items(f"{api}/pulls/{target}/comments")
        groups["review"] = reviews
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


def checks(signals, api, pr):
    sha = pr["head"]["sha"]
    base = f"{api}/commits/{sha}"
    completed = []
    ready = True
    for check in items(f"{base}/check-runs?filter=latest", ".check_runs[]"):
        if check["conclusion"] not in {"success", "neutral", "skipped"}:
            ready = False
        else:
            completed.append(("check", check["id"]))
        if check["conclusion"] in {"failure", "timed_out", "startup_failure"}:
            signals[f"check {pr['number']} {check['id']}"] = sha
    # The statuses endpoint orders each context newest first.
    seen = set()
    for status in items(f"{base}/statuses"):
        if status["context"] in seen:
            continue
        if status["state"] != "success":
            ready = False
        else:
            completed.append(("status", status["id"]))
        if status["state"] in {"failure", "error"}:
            signals[f"status {pr['number']} {status['id']}"] = sha
        seen.add(status["context"])
    # A full CI run can finish between two polls.
    return w.body_version({"body": json.dumps(sorted(completed))}) if ready else "waiting"


def graphql(query, **variables):
    data = json.loads(w.read("gh", "api", "graphql", "--input", "-",
                             payload=json.dumps({"query": query, "variables": variables})))
    w.require(not data.get("errors"), "Не удалось проверить карточки GitHub Projects.")
    return data["data"]


def assigned_drafts(repo):
    project = w.GH["draft_project"]
    cursor = None
    found = []
    while True:
        board = graphql("""
        query($id: ID!, $cursor: String) {
          node(id: $id) { ... on ProjectV2 {
            closed
            repositories(first: 100) { nodes { id nameWithOwner } }
            items(first: 100, after: $cursor, query: "is:draft") {
              pageInfo { hasNextPage endCursor }
              nodes { id isArchived content { ... on DraftIssue {
                creator { login }
                assignees(first: 100) { nodes { databaseId } }
              } } }
            }
          } }
        }""", id=project["id"], cursor=cursor)["node"]
        w.require(board and not board["closed"], "Доска черновиков недоступна.")
        target = next((r["id"] for r in board["repositories"]["nodes"]
                       if r["nameWithOwner"].casefold() == repo.casefold()), None)
        w.require(target, "Доска черновиков не связана с репозиторием.")
        for item in board["items"]["nodes"]:
            draft = item["content"] or {}
            creator = (draft.get("creator") or {}).get("login")
            if (not item["isArchived"] and w.trusted_creator(creator)
                    and any(a["databaseId"] == w.USER_ID for a in draft["assignees"]["nodes"])):
                found.append({"item": item["id"], "creator": creator, "repository": target})
        page = board["items"]["pageInfo"]
        if not page["hasNextPage"]:
            return found
        cursor = page["endCursor"]


def convert_drafts(repo, path):
    converted = {}
    log = json.loads(path.read_text()) if path.exists() else {}
    # Recover a successful conversion even when the response was lost.
    if "pending" in log:
        entry = log["pending"]
        item = graphql("""
        query($id: ID!) { node(id: $id) { ... on ProjectV2Item {
          type content { ... on Issue { id number repository { id } } }
        } } }""", id=entry["item"])["node"]
        if item and item["type"] == "ISSUE" and item["content"]["repository"]["id"] == entry["repository"]:
            log[item["content"]["id"]] = entry
            converted[str(item["content"]["number"])] = item["content"]["id"]
        del log["pending"]
        save(path, log)
    # Collect every page before mutating the filtered list.
    drafts = assigned_drafts(repo)
    if drafts and budget.subscription(w.CONFIG)["blocked"]:
        return converted
    for entry in drafts:
        log["pending"] = entry
        save(path, log)
        result = graphql("""
        mutation($item: ID!, $repository: ID!) {
          convertProjectV2DraftIssueItemToIssue(input: {itemId: $item, repositoryId: $repository}) {
            item { content { ... on Issue { id number } } }
          }
        }""", item=entry["item"], repository=entry["repository"])
        issue = result["convertProjectV2DraftIssueItemToIssue"]["item"]["content"]
        converted[str(issue["number"])] = issue["id"]
        log[issue["id"]] = log.pop("pending")
        save(path, log)
        print(f"{repo} #{issue['number']} · Черновик преобразован в issue")
    return converted


def observe_issue(current, api, issue):
    if not w.eligible(api, issue):
        return
    n = str(issue["number"])
    # updated_at also changes on our own replies and unrelated label changes.
    current[n] = {"issue": w.body_version({"body": issue["title"] + "\n" + (issue.get("body") or "")})}
    if issue.get("comments") and not issue.get("locked"):
        discussion(current[n], api, n)


def check_converted(repo, current, converted):
    api = f"repos/{repo}"
    # GitHub can lag on the assignee filter or assignment events after conversion.
    for delay in (0, 2, 5):
        missing = converted.keys() - current.keys()
        if not missing:
            break
        if delay:
            time.sleep(delay)
        for n in missing:
            try:
                issue = json.loads(w.read("gh", "api", f"{api}/issues/{n}"))
                if issue["node_id"] == converted[n] and str(issue["number"]) == n:
                    observe_issue(current, api, issue)
            except (subprocess.SubprocessError, OSError, ValueError):
                continue
    for n in converted.keys() - current.keys():
        print(f"{repo} #{n} · Не удалось подтвердить доступ к новой issue. Повтор при следующем опросе.")


def snapshot(repo):
    api = f"repos/{repo}"
    issues = items(f"{api}/issues?state=open&assignee={w.LOGIN}")
    current = {}
    for issue in issues:
        observe_issue(current, api, issue)
    if current:
        for pr in items(f"{api}/pulls?state=open"):
            match = re.fullmatch(rf"{re.escape(w.BRANCH_PREFIX)}([1-9][0-9]*)", pr["head"]["ref"])
            if (not match or match[1] not in current or pr["state"] != "open"
                    or pr["user"]["id"] != w.USER_ID or not pr["head"]["repo"]
                    or pr["head"]["repo"]["id"] != pr["base"]["repo"]["id"]):
                continue
            signals = current[match[1]]
            reviews = items(f"{api}/pulls/{pr['number']}/reviews")
            ci_version = checks(signals, api, pr)
            signals[f"pr {pr['number']}"] = pull_status(signals, pr, reviews, ci_version)
            if not pr.get("locked"):
                discussion(signals, api, pr["number"], reviews)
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


def closed_pulls(repo, before, current):
    # A missing PR may have been closed, merged or moved to another issue.
    for n in before.keys() & current.keys():
        for key, status in before[n].items():
            if not key.startswith("pr ") or key in current[n] or status in ("closed", "merged"):
                continue
            number = int(key.split()[1])
            pr = json.loads(w.read("gh", "api", f"repos/{repo}/pulls/{number}"))
            if (pr["state"] == "closed" and pr["user"]["id"] == w.USER_ID
                    and pr["head"]["ref"] == f"{w.BRANCH_PREFIX}{n}"
                    and pr["head"]["repo"] and pr["head"]["repo"]["id"] == pr["base"]["repo"]["id"]):
                current[n][key] = "merged" if pr["merged_at"] else "closed"


def changes(before, current):
    for n in sorted(current, key=int):
        if n not in before:
            pulls = sorted(f"{k} {v}" for k, v in current[n].items() if k.startswith("pr "))
            yield n, ["assigned", *pulls]
        else:
            events = sorted(f"{k} {v}" if k.startswith("pr ") else k
                            for k, v in current[n].items() if before[n].get(k) != v)
            if events:
                yield n, events


def retry_request(thread):
    """Return a failed request to retry, '' to wait, or None for an unrelated error."""
    row = bb("thread", "show", thread)["thread"]
    failed = row.get("failedTurn") or {}
    if row["status"] != "error" or row.get("queuedMessageCount") or failed.get("retryQueued"):
        return ""
    request = failed.get("turnRequestId")
    if not request or not w.CONFIG["budget"]["subscription"]["resume_after_reset"]:
        return None
    diagnostic = bb("provider-retry", "explain", thread).get("diagnostic") or {}
    decision = diagnostic.get("decision") or {}
    if diagnostic.get("requestId") != request:
        return None
    if decision.get("kind") == "retry":
        return ""
    if decision.get("kind") != "decline" or decision.get("reason") != "beyond-maximum-wait":
        return None
    # BB owns scheduled retries. Only cover a confirmed reset beyond its wait limit.
    availability = diagnostic.get("availability") or {}
    if availability.get("kind") == "blocked":
        reset = availability.get("retryAt")
    else:
        events = budget.query(w.CONFIG, "thread", "log", thread, "--all")
        latest = max((e for e in events if e["type"] == "provider/rateLimits/updated"),
                     key=lambda e: e["seq"], default={})
        limits = latest.get("data", {}).get("rateLimits") or {}
        if limits.get("kind") != "subscription-window" or limits.get("status") != "blocked":
            return ""
        windows = limits.get("windows") or []
        blocked = [item for item in windows if item.get("status") == "blocked"]
        reset = max((item["resetsAtMs"] for item in blocked or windows
                     if type(item.get("resetsAtMs")) is int), default=None)
    return request if type(reset) is int and 0 < reset <= time.time() * 1000 else ""


def finish_thread(project, repo, number, thread):
    details = bb("thread", "show", thread)
    row, env = details["thread"], details["environment"]
    if row["status"] not in {"idle", "error"} or row.get("queuedMessageCount"):
        return None
    w.require(row["id"] == thread and row["projectId"] == project and not row["archivedAt"]
              and env and row["environmentId"] == env["id"] and env["projectId"] == project
              and env["hostId"] == w.HOST and env["managed"] and env["isWorktree"]
              and Path(env["path"]).is_absolute(), "Проверь рабочую папку BB для задачи.")
    return w.locked_finish(repo, number, Path(env["path"]))


def tick(path, project, repo):
    state = json.loads(path.read_text()) if path.exists() else None
    if state is not None:
        w.require(state["repo"] == repo, "Для этого проекта сохранён другой репозиторий.")
    converted = {}
    drafts = w.draft_log(repo)
    if state is not None and drafts:
        try:
            converted = convert_drafts(repo, drafts)
        except (SystemExit, OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            print(f"{repo} · Проверь опрос черновиков GitHub Projects.", file=sys.stderr)
    current = snapshot(repo)
    if converted:
        check_converted(repo, current, converted)
    if state is None:
        save(path, {"repo": repo, "seen": current, "pr_tracking": True, "threads": {}, "checking": {}})
        return

    # Keep changes pending until BB confirms delivery or queueing.
    original = json.dumps(state, sort_keys=True)
    before = state["seen"]
    if not state.get("pr_tracking"):
        # Seed existing PRs silently when upgrading a saved inventory.
        for n in before.keys() & current.keys():
            before[n].update((k, v) for k, v in current[n].items() if k.startswith("pr "))
        state["pr_tracking"] = True
    closed_pulls(repo, before, current)
    pending = dict(changes(before, current))
    paused = state.get("paused", {})
    for n in list(paused):
        if n not in current or paused[n] != state["threads"].get(n):
            del paused[n]
        elif w.CONFIG["budget"]["subscription"]["resume_after_reset"]:
            pending.setdefault(n, []).append("resume")
    state["seen"] = {n: (before[n] if n in pending else current[n])
                     for n in current if n in before}
    # The final model reply may cross the threshold after the last worker command.
    checking = state.setdefault("checking", dict(state["threads"]))
    for n in list(checking):
        if n not in current or checking[n] != state["threads"].get(n):
            del checking[n]
        else:
            pending.setdefault(n, [])
    rule = w.CONFIG["budget"]["tokens"]
    unavailable = []
    subscription = None
    delivered = False
    for n, events in sorted(pending.items(), key=lambda pair: "assigned" in pair[1]):
        if n in state.get("sending", {}):
            continue
        thread = state["threads"].get(n)
        retry = None
        if thread:
            key = [thread, rule["limit"], rule["include_cached_input"]]
            if rule["enabled"] and state.get("finished", {}).get(n) == key:
                continue
            rows = bb("thread", "list", "--project", project, "--machine", w.HOST,
                      "--thread", thread, "--include-hidden")
            if len(rows) != 1 or rows[0]["id"] != thread or rows[0]["archivedAt"]:
                unavailable.append(n)
                continue
            status = rows[0]["status"]
            # Queue GitHub events during a turn, but defer final accounting and recovery.
            if status == "active":
                if not events or events == ["resume"]:
                    continue
            elif status not in {"idle", "error"}:
                continue
            usage = budget.tokens(w.CONFIG, thread)
            if usage["status"] == "limit" and rule["on_limit"] == "draft_pr":
                if status == "active":
                    continue
                try:
                    result = finish_thread(project, repo, n, thread)
                except (SystemExit, OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
                    unavailable.append(n)
                    continue
                if result is not None:
                    state.setdefault("finished", {})[n] = key
                    checking.pop(n, None)
                    paused.pop(n, None)
                    save(path, state)
                    print(f"{repo} #{n} · Исчерпан бюджет токенов. {result}")
                continue
            if usage["blocked"]:
                continue
            if status == "error":
                retry = retry_request(thread)
                if retry == "":
                    continue
            if not events and not retry:
                checking.pop(n, None)
                continue

        # Check only actionable changes, before marking a delivery in progress.
        if subscription is None:
            subscription = budget.subscription(w.CONFIG)
        if subscription["blocked"]:
            continue
        if retry:
            result = bb("thread", "retry", thread, "--turn", retry)
            w.require(result["ok"] and result["delivery"] in {"sent", "queued"}, "BB не подтвердил повтор.")
            checking[n] = thread
            paused.pop(n, None)
            save(path, state)
            delivered = True
            print(f"{repo} #{n} · Продолжение после сброса подписки")
            continue
        if not events:
            continue

        message = (f"Используй скилл github-worker в режиме работы только для {repo} issue #{n}. "
                   f"События Automations: {', '.join(events)}. Сверь их актуальность в GitHub. "
                   "Не переключайся на другие задачи.")
        if any(event.startswith("pr ") for event in events):
            message += (" Сверь каждый указанный PR через worker pr view по номеру, включая закрытые и слитые PR. Обнови Status "
                        "существующей карточки issue через worker board по правилам канбана.")
        approvals = [key for key in current[n] if key.startswith("approval ")]
        if approvals:
            message += (f" Актуальные аппрувы: {', '.join(approvals)}. Перечитай раздел «Слияние после "
                        "аппрува» в установленном github-worker/SKILL.md. Разбери текст ревью и построчные "
                        "замечания, внеси нужные правки и сам выполни слияние после проверок по инструкции.")
        elif all(event.startswith("pr ") for event in events):
            message += " Не меняй код, не создавай и не изменяй PR."
        if any(not event.startswith(("pr ", "approval ")) for event in events):
            message += (" Ответь по существу на новые вопросы и замечания. Если нужны изменения кода, "
                        "доведи задачу до PR или обнови его.")
        # BB spawn/tell have no idempotency key. A lost acknowledgement must not cause a second run.
        state.setdefault("sending", {})[n] = current[n]
        save(path, state)
        if thread:
            result = bb("thread", "tell", thread, "--mode", "queue", "--message-file", "-", message=message)
            w.require(result["delivery"] in {"sent", "queued"}, "BB не подтвердил доставку.")
        else:
            model_args = []
            if AUTOMATION["model"]:
                model_args.extend(["--model", AUTOMATION["model"]])
            if AUTOMATION["effort"]:
                model_args.extend(["--reasoning-level", AUTOMATION["effort"]])
            result = bb("thread", "spawn", "--project", project, "--machine", w.HOST,
                        "--new-environment", "worktree", "--provider", AUTOMATION["provider"],
                        *model_args, "--permission-mode", AUTOMATION["permission_mode"],
                        "--title", f"github-worker {repo} #{n}", "--prompt-file", "-", message=message)
            state["threads"][n] = result["id"]
        del state["sending"][n]
        paused.pop(n, None)
        checking[n] = state["threads"][n]
        state.get("finished", {}).pop(n, None)
        state["seen"][n] = current[n]
        save(path, state)
        delivered = True
        print(f"{repo} #{n} → {state['threads'][n]}")
    if json.dumps(state, sort_keys=True) != original:
        save(path, state)
    if delivered:
        return
    if state.get("sending"):
        raise SystemExit("Проверь незавершённую отправку BB для задач " + ", ".join(state["sending"]))
    if unavailable:
        raise SystemExit("Проверь треды BB и публикацию для задач " + ", ".join(unavailable))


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
        if w.draft_log(args.repo):
            print(f"Назначенных черновиков: {len(assigned_drafts(args.repo))}")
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
