"""Run GitHub operations only as the local bot in the Linux BB instance."""
import fcntl
import hashlib
import json
import os
import platform
import pwd
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import budget
import settings

CONFIG = settings.load()
BB, GH, RUNTIME = CONFIG["bb"], CONFIG["github"], CONFIG["runtime"]
SERVER, HOST = BB["server_id"], BB["host_id"]
HOME, DATA_DIR = BB["home"], Path(BB["data_dir"])
LOGIN, USER_ID = GH["login"], GH["user_id"]
NAME, EMAIL = CONFIG["git"]["name"], CONFIG["git"]["email"]
BRANCH_PREFIX = GH["branch_prefix"]
SKIP_LABELS = {label.casefold() for label in GH["skip_labels"]}
ASSIGNERS = {name.removeprefix("@").casefold() for name in GH["assigner_allowlist"]}

# BB can inject a personal GH_TOKEN, Git helper, URL rewrites and author.
# Pass only the bot's environment to gh, Git and their children.
ENV = dict(HOME=HOME, PATH=RUNTIME["path"], LANG="C.UTF-8", GH_HOST="github.com",
           GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GIT_TERMINAL_PROMPT="0",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
           GIT_AUTHOR_NAME=NAME, GIT_AUTHOR_EMAIL=EMAIL,
           GIT_COMMITTER_NAME=NAME, GIT_COMMITTER_EMAIL=EMAIL)
AUTH = {}
GIT = ("git", "-c", "credential.helper=", "-c",
       "credential.https://github.com.helper=!gh auth git-credential")


def require(condition, reason):
    if not condition:
        raise SystemExit(reason)


def command_env(cmd):
    # Keep credentials out of local Git operations, including commit hooks.
    if cmd[0] == "gh":
        return ENV | AUTH
    if cmd[:len(GIT)] == GIT:
        args = cmd[len(GIT):]
        if args[0] == "-C":
            args = args[2:]
        if args[0] in ("fetch", "push", "ls-remote"):
            return ENV | AUTH
    return ENV


def read(*cmd, payload=None):
    return subprocess.check_output(cmd, env=command_env(cmd), text=True, input=payload, timeout=RUNTIME["request_timeout"]).strip()


def guard(diagnostic):
    require(platform.system() == "Linux" and pwd.getpwuid(os.getuid()).pw_name == BB["system_user"]
            and (DATA_DIR / "host-id").read_text().strip() == HOST,
            "Проверь настроенный Linux-хост и системного пользователя.")
    context = json.loads(subprocess.check_output(["bb", "status", "--json"], timeout=RUNTIME["bb_timeout"]))
    require(context.get("serverId") == SERVER and context.get("dataDir") == str(DATA_DIR),
            "Другой экземпляр BB.")
    thread = context.get("thread")
    if thread or not diagnostic or os.getenv("BB_THREAD_ID"):
        require(thread and thread.get("id") and (thread.get("environment") or {}).get("hostId") == HOST,
                "Нужен тред с окружением на настроенном хосте BB.")
    authenticate()
    return thread["id"] if thread else None


def authenticate():
    AUTH.clear()
    try:
        token = read("gh", "auth", "token", "--hostname", "github.com", "--user", LOGIN)
    except subprocess.CalledProcessError:
        raise SystemExit(f"Проверь авторизацию {LOGIN} в gh и поддержку gh auth token --user.") from None
    require(token, f"gh не вернул токен для {LOGIN}.")
    user = json.loads(subprocess.check_output(
        ("gh", "api", "--hostname", "github.com", "user"), env=dict(ENV, GH_TOKEN=token),
        text=True, timeout=RUNTIME["request_timeout"]))
    require((user.get("login"), user.get("id")) == (LOGIN, USER_ID),
            "Локальная авторизация gh не соответствует боту. Операция отменена.")
    AUTH["GH_TOKEN"] = token


def execute(*cmd):
    raise SystemExit(subprocess.run(cmd, env=command_env(cmd)).returncode)


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.chmod(0o600)
    tmp.replace(path)


def remember_pause(thread, repo, number):
    # Only an automation's own task thread can request a continuation.
    project = os.getenv("BB_PROJECT_ID", "")
    if not re.fullmatch(r"proj_[a-zA-Z0-9_-]+", project):
        return
    path = Path(CONFIG["automation"]["state_dir"]) / f"{project}.json"
    if not path.is_file():
        return
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(path.read_text())
        if (state["repo"] == repo and state["threads"].get(number) == thread
                and number in state["seen"]):
            state.setdefault("paused", {})[number] = thread
            save(path, state)


def check_budget(thread, repo=None, number=None):
    usage = {"subscription": budget.subscription(CONFIG), "tokens": budget.tokens(CONFIG, thread)}
    blocked = any(item["blocked"] for item in usage.values())
    if blocked or repo is None:
        print(json.dumps(usage))
    if blocked:
        if repo and number:
            remember_pause(thread, repo, number)
            if usage["tokens"]["status"] == "limit" and CONFIG["budget"]["tokens"]["on_limit"] == "draft_pr":
                raise SystemExit("Исчерпан бюджет токенов. Заверши только публикацию через worker finish по инструкции.")
        raise SystemExit("Пауза по бюджету. Проверь расход и доступность счётчиков BB.")


def validate_repo(repo):
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+", repo)
            and repo.split("/")[1] not in {".", ".."},
            "Нужен репозиторий в формате OWNER/REPO.")


def draft_log(repo):
    project = GH["draft_project"]
    if project and project["repo"].casefold() == repo.casefold():
        return Path(CONFIG["automation"]["state_dir"]) / f"drafts-{project['id']}.json"


def trusted_creator(login):
    # Projects exposes the draft creator but no assignment history.
    return bool(login) and (not ASSIGNERS or login.casefold() in ASSIGNERS or login.casefold() == LOGIN.casefold())


def eligible(api, issue):
    if ("pull_request" in issue or issue["state"] != "open"
            or not any(a["id"] == USER_ID for a in issue["assignees"])
            or any(label["name"].casefold() in SKIP_LABELS for label in issue["labels"])):
        return False
    if not ASSIGNERS:
        return True

    # The current assignees do not identify who assigned them. A later
    # reassignment supersedes any earlier permission, even on another page.
    history = items(f"{api}/issues/{issue['number']}/events",
                    '.[] | select(.event == "assigned" or .event == "unassigned")')
    latest = max((e for e in history if (e.get("assignee") or {}).get("id") == USER_ID),
                 key=lambda e: (e["created_at"], e["id"]), default=None)
    if not latest or latest["event"] != "assigned":
        return False
    assigner = latest.get("assigner") or {}
    if assigner.get("id") == USER_ID:
        if (issue.get("user") or {}).get("id") != USER_ID:
            return False
        # GitHub also attributes converted drafts to the bot. Keep their
        # original creator checks and wait for pending conversion recovery.
        log = draft_log(api.removeprefix("repos/"))
        entries = json.loads(log.read_text()) if log and log.exists() else {}
        record = entries.get(issue.get("node_id"))
        if record is None:
            return "pending" not in entries
        return (trusted_creator(record["creator"])
                and latest["created_at"] == issue.get("created_at")
                and sum((e.get("assignee") or {}).get("id") == USER_ID for e in history) == 1)
    return (assigner.get("type") == "User" and assigner.get("id") not in (None, USER_ID)
            and (assigner.get("login") or "").casefold() in ASSIGNERS)


def require_eligible(api, number):
    issue = json.loads(read("gh", "api", f"{api}/issues/{number}"))
    require(eligible(api, issue), "Задача недоступна. Проверь статус, метки и кто назначил бота.")
    return issue


def board(api, number, move):
    issue = require_eligible(api, number)
    query = """
    query($id: ID!) {
      node(id: $id) { ... on Issue {
        projectItems(first: 100) { nodes {
          id isArchived
          project {
            id title closed
            field(name: "Status") { ... on ProjectV2SingleSelectField {
              id options { id name description }
            } }
          }
          status: fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { optionId name }
          }
        } }
      } }
    }"""
    data = json.loads(read("gh", "api", "graphql", "-f", f"query={query}", "-f", f"id={issue['node_id']}"))
    cards = [c for c in data["data"]["node"]["projectItems"]["nodes"]
             if c and not c["isArchived"] and c.get("project") and not c["project"]["closed"]
             and (c["project"].get("field") or {}).get("options")]
    if not move:
        print(json.dumps(cards, ensure_ascii=False))
        return
    item, before, after = move
    card = next((c for c in cards if c["id"] == item), None)
    require(card, "У задачи нет такой активной карточки.")
    field = card["project"]["field"]
    current = (card["status"] or {}).get("optionId") or "-"
    require(current == before, "Статус изменился. Перечитай доску.")
    require(any(o["id"] == after for o in field["options"]), "Нет такого статуса на доске.")
    if current != after:
        print(read("gh", "project", "item-edit", "--project-id", card["project"]["id"],
                   "--id", item, "--field-id", field["id"], "--single-select-option-id", after))


def human_comment(item):
    user = item.get("user") or {}
    return (user.get("type") == "User" and user.get("id") not in (None, USER_ID)
            and user.get("login", "").casefold() != LOGIN.casefold() and not user.get("login", "").endswith("[bot]")
            and not item.get("performed_via_github_app") and bool((item.get("body") or "").strip()))


def body_version(item):
    return hashlib.sha256((item.get("body") or "").strip().encode()).hexdigest()[:16]


def items(path, selector=".[]"):
    sep = "&" if "?" in path else "?"
    lines = read("gh", "api", "--paginate", path + sep + "per_page=100",
                 "--jq", selector + " | @json")
    return [json.loads(line) for line in lines.splitlines()]


def reply(api, number, target, kind, source_id, body):
    issue = require_eligible(api, number)
    require(target != number or not issue.get("locked"),
            "Ответ на эту задачу недоступен.")
    if target != number:
        pr = json.loads(read("gh", "api", f"{api}/pulls/{target}"))
        require(pr["state"] == "open" and not pr["locked"] and pr["user"]["id"] == USER_ID
                and pr["head"]["ref"] == f"{BRANCH_PREFIX}{number}"
                and pr["head"]["repo"] and pr["head"]["repo"]["id"] == pr["base"]["repo"]["id"],
                "Нужен открытый PR бота из ветки этой задачи в том же репозитории.")

    # Scope the source and duplicate check to this issue, PR or review thread.
    dest = f"{api}/pulls/{target}/comments" if kind == "inline" else f"{api}/issues/{target}/comments"
    replies = items(dest)
    sources = items(f"{api}/pulls/{target}/reviews") if kind == "review" else replies
    source = next((c for c in sources if str(c["id"]) == source_id), None)
    require(source and human_comment(source) and source.get("state") not in {"PENDING", "DISMISSED"},
            "Нужен опубликованный комментарий человека в этом обсуждении.")
    marker = f"<!-- github-worker:{kind}:{source_id}:{body_version(source)} -->"
    for existing in replies:
        if (existing.get("user") or {}).get("id") == USER_ID and marker in (existing.get("body") or ""):
            print("Ответ уже опубликован", existing["html_url"])
            return
    if kind == "inline":
        root = source.get("in_reply_to_id") or source["id"]
        dest += f"/{root}/replies"
    else:
        body = f"[↪ {source['user']['login']}]({source['html_url']})\n\n{body}"
    body += "\n\n" + marker
    require(len(body.encode()) <= 65536, "Слишком длинный ответ.")
    print(read("gh", "api", "--method", "POST", dest, "--input", "-", "--jq", ".html_url",
               payload=json.dumps({"body": body})))


def git_url(repo, git):
    url = f"https://github.com/{repo}.git"
    keys = read(*git, "config", "--name-only", "--list").lower().splitlines()
    require(not any(k.endswith((".pushinsteadof", ".extraheader")) for k in keys),
            "Git задаёт отдельный адрес отправки или HTTP-заголовки. Проверь локальный конфиг.")
    require(read(*git, "ls-remote", "--get-url", url) == url,
            "Git перенаправляет URL репозитория.")
    return url


def check_branch(repo, branch, git):
    remote = read(*git, "remote", "get-url", "origin").lower().removesuffix(".git")
    require(remote in {prefix + repo.lower() for prefix in
                       ("https://github.com/", "git@github.com:", "ssh://git@github.com/")}
            and read(*git, "branch", "--show-current") == branch,
            f"Проверь origin и ветку {branch}.")


def task_prs(repo, branch):
    prs = json.loads(read("gh", "pr", "list", "-R", repo, "--state", "all", "--head", branch,
                          "--json", "number,state,author,isCrossRepository,headRefOid,headRefName,baseRefName,body,url"))
    require(not prs or (len(prs) == 1 and prs[0]["state"] == "OPEN"
                        and not prs[0]["isCrossRepository"] and prs[0]["author"]["login"] == LOGIN
                        and prs[0].get("headRefName", branch) == branch),
            "Проверь историю PR. Новая публикация для этой ветки заблокирована.")
    return prs


def finish(repo, number, path, staged=False):
    """Publish a bounded handoff after a confirmed token limit. Never stage files here."""
    api = f"repos/{repo}"
    branch = f"{BRANCH_PREFIX}{number}"
    git = (*GIT, "-C", str(path))
    require_eligible(api, number)
    prs = task_prs(repo, branch)
    pr = prs[0] if prs else None
    marker = "<!-- github-worker:tokens-exhausted -->"
    notice = CONFIG["budget"]["tokens"]["notice"] + "\n\n" + marker
    if pr:
        dest = f"{api}/issues/{pr['number']}/comments"
        if marker in (pr.get("body") or "") or any(
                (c.get("user") or {}).get("id") == USER_ID and marker in (c.get("body") or "")
                for c in items(dest)):
            return pr["url"]

    url = git_url(repo, git)
    check_branch(repo, branch, git)
    base = pr["baseRefName"] if pr else read("gh", "api", api, "--jq", ".default_branch")
    base_ref, ref = "refs/heads/" + base, "refs/heads/" + branch
    read(*git, "check-ref-format", base_ref)
    require(base != branch, "Ветка задачи совпадает с базовой.")
    refs = {name: sha for sha, name in (line.split() for line in
            read(*git, "ls-remote", "--heads", url, base_ref, ref).splitlines())}
    published = refs.get(ref)
    require(base_ref in refs and (not pr or published == pr["headRefOid"]), "Проверь базу и вершину PR.")
    read(*git, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", url, base_ref)
    if staged:
        read(*git, "diff", "--cached", "--check")
        if read(*git, "diff", "--cached", "--name-only"):
            read(*git, "commit", "-m", f"Save partial progress for #{number}")
    head = read(*git, "rev-parse", "HEAD")
    base_sha = refs[base_ref]
    if published and published != head:
        require(read(*git, "merge-base", published, head) == published, "Удалённая ветка изменилась.")
    if not pr or published != head:
        history = read(*git, "log", "--format=%an%n%ae%n%cn%n%ce", f"{published if pr else base_sha}..{head}").splitlines()
        require(history == [NAME, EMAIL, NAME, EMAIL] * (len(history) // 4),
                "В ветке обнаружены посторонние коммиты.")
    if not pr and not read(*git, "diff", "--name-only", f"{base_sha}...{head}"):
        return "Нет подготовленных изменений для PR. Локальные файлы сохранены."
    if published != head:
        require_eligible(api, number)
        read(*git, "push", "--no-follow-tags", "--no-recurse-submodules", url, f"{head}:{ref}")
    require(read(*git, "ls-remote", "--heads", url, ref).split()[:1] == [head],
            "Опубликованная ветка изменилась.")
    require_eligible(api, number)
    if pr:
        payload = {"body": notice}
    else:
        dest = f"{api}/pulls"
        payload = {"draft": True, "base": base, "head": branch, "title": f"Незавершённая работа по #{number}",
                   "body": f"Refs #{number}\n\n{notice}"}
    return read("gh", "api", "--method", "POST", dest, "--input", "-", "--jq", ".html_url",
                payload=json.dumps(payload))


def locked_finish(repo, number, path, staged=False):
    with (DATA_DIR / "skills/github-worker/SKILL.md").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return finish(repo, number, path, staged)


def main(args):
    thread = guard(args in (["check"], ["budget"]))
    if args == ["check"]:
        print(json.dumps({"login": LOGIN, "branch_prefix": BRANCH_PREFIX, "skip_labels": GH["skip_labels"]}))
        return
    if args == ["budget"]:
        return check_budget(thread)
    require(len(args) >= 2, "Ожидается OWNER/REPO и команда.")
    repo, action, *rest = args
    validate_repo(repo)
    api = f"repos/{repo}"
    if thread and rest and action in {"eligible", "board", "reply", "commit", "push", "open"}:
        check_budget(thread, repo, rest[0])
    if action == "eligible" and len(rest) == 1 and re.fullmatch("[1-9][0-9]*", rest[0]):
        require_eligible(api, rest[0])
        print(f"Задача #{rest[0]} доступна.")
        return
    if action == "board":
        require(len(rest) in (1, 4) and re.fullmatch("[1-9][0-9]*", rest[0]),
                "Ожидается board N [ITEM_ID CURRENT_OPTION_ID NEW_OPTION_ID].")
        return board(api, rest[0], rest[1:])
    if action == "queue" and not rest:
        issues = items(f"{api}/issues?state=open&assignee={LOGIN}")
        print(json.dumps([{"number": i["number"], "title": i["title"], "url": i["html_url"]}
                          for i in issues if eligible(api, i)], ensure_ascii=False))
        return
    if action == "reply":
        require(len(rest) == 4 and all(re.fullmatch("[1-9][0-9]*", rest[i]) for i in (0, 1, 3))
                and (rest[2] == "comment" or (rest[0] != rest[1] and rest[2] in {"inline", "review"})),
                "Ожидается reply ISSUE TARGET comment|inline|review COMMENT_ID.")
        body = sys.stdin.read().strip()
        require(body and "<!-- github-worker:" not in body, "Нужен текст ответа без служебной метки.")
        # All thread-local copies share one lock on the installed skill.
        with (DATA_DIR / "skills/github-worker/SKILL.md").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return reply(api, *rest, body)
    if action == "finish":
        require(rest and re.fullmatch("[1-9][0-9]*", rest[0]) and rest[1:] in ([], ["--staged"]),
                "Ожидается finish N [--staged].")
        require(CONFIG["budget"]["tokens"]["on_limit"] == "draft_pr"
                and budget.tokens(CONFIG, thread)["status"] == "limit", "Лимит токенов не подтверждён.")
        print(locked_finish(repo, rest[0], Path.cwd(), staged=bool(rest[1:])))
        return
    if action == "repo":
        execute("gh", "repo", "view", repo, "--json", "nameWithOwner,defaultBranchRef,viewerPermission")
    if rest and (action, rest[0]) in {("issue", "list"), ("issue", "view"), ("pr", "view"),
                                     ("pr", "list"), ("pr", "checks"), ("run", "view")}:
        require(not any(a.startswith(("-R", "--repo")) or "://" in a for a in rest),
                "Репозиторий задаётся первым аргументом.")
        execute("gh", action, *rest, "-R", repo)
    if action == "reviews" and len(rest) == 1 and rest[0].isdigit():
        execute("gh", "api", "--paginate", f"{api}/pulls/{rest[0]}/comments")

    url = git_url(repo, GIT)
    if action == "branches" and not rest:
        execute(*GIT, "ls-remote", "--heads", url, f"refs/heads/{BRANCH_PREFIX}*")
    if action == "fetch" and len(rest) == 1:
        ref = "refs/heads/" + rest[0]
        read(*GIT, "check-ref-format", ref)
        execute(*GIT, "fetch", "--no-tags", url, ref)

    require(action in ("commit", "push", "open") and len(rest) == (3 if action == "open" else 1)
            and re.fullmatch("[1-9][0-9]*", rest[0]), "Ожидается commit N, push N или open N BASE TITLE.")
    number = rest[0]
    branch = f"{BRANCH_PREFIX}{number}"
    check_branch(repo, branch, GIT)
    require_eligible(api, number)
    prs = task_prs(repo, branch)
    require(action != "open" or not prs, "PR для этой ветки уже открыт.")
    if action == "commit":
        execute(*GIT, "commit", "--file=-")
    require(read(*GIT, "log", "-1", "--format=%an%n%ae%n%cn%n%ce").splitlines() == [NAME, EMAIL, NAME, EMAIL],
            "Автор или коммитер HEAD не соответствует настройкам Git.")
    ref = f"refs/heads/{branch}"
    published = read(*GIT, "ls-remote", "--heads", url, ref).split()[:1]
    if action == "push":
        require(not prs or published == [prs[0]["headRefOid"]], "Состояние ветки и PR расходится.")
        execute(*GIT, "push", "--no-follow-tags", "--no-recurse-submodules", url, "HEAD:" + ref)
    require(published == [read(*GIT, "rev-parse", "HEAD")],
            "Опубликованная ветка не совпадает с HEAD.")
    execute("gh", "pr", "create", "-R", repo, "--head", branch, "--base", rest[1],
            "--title", rest[2], "--body-file", "-")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Операция остановлена ({type(error).__name__}).") from None
