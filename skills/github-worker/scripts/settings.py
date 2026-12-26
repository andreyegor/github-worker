"""Read the private settings from the checkout, never from a target project."""
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = ROOT / "config.json"


def load(path=CONFIG_PATH):
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        schema = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"Проверь {path} и config.example.json ({type(error).__name__}).") from None

    def check(value, example, key):
        if type(value) is not type(example):
            raise SystemExit(f"Неверный тип поля {key}.")
        if isinstance(example, dict):
            if value.keys() != example.keys():
                raise SystemExit(f"Сверь набор полей {key} с config.example.json.")
            for name in example:
                check(value[name], example[name], f"{key}.{name}")
        elif isinstance(example, list):
            for item in value:
                check(item, example[0] if example else "", key)
        elif isinstance(example, str) and (not value.strip() or any(c in value for c in "\n\r\0")):
            raise SystemExit(f"Проверь значение {key}.")
        elif type(example) is int and value <= 0:
            raise SystemExit(f"Ожидается положительное число в {key}.")

    # Existing installations accepted assignments from everyone.
    if isinstance(config, dict) and isinstance(config.get("github"), dict):
        config["github"].setdefault("assigner_allowlist", [])
    check(config, schema, "config")
    bb, gh, automation = config["bb"], config["github"], config["automation"]
    for folder in (bb["home"], bb["data_dir"], automation["state_dir"], *config["runtime"]["path"].split(":")):
        if not Path(folder).is_absolute():
            raise SystemExit("Пути в конфигурации должны быть абсолютными.")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", gh["login"]):
        raise SystemExit("Проверь github.login.")
    if any(not re.fullmatch(r"@?[a-zA-Z0-9][a-zA-Z0-9_-]*", name) for name in gh["assigner_allowlist"]):
        raise SystemExit("В github.assigner_allowlist нужны логины GitHub.")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_/-]*", gh["branch_prefix"]) or "//" in gh["branch_prefix"]:
        raise SystemExit("Проверь github.branch_prefix.")
    author = config["git"]
    if (not re.fullmatch(r"[^<>\s@]+@[^<>\s@]+", author["email"])
            or any(c in author["name"] for c in "<>") or author["name"] != author["name"].strip()):
        raise SystemExit("Проверь git.name и git.email.")
    if automation["permission_mode"] not in {"auto", "accept-edits"}:
        raise SystemExit("Поддерживаются режимы auto и accept-edits.")
    if config["budget"]["subscription"]["max_used_percent"] > 100:
        raise SystemExit("Укажи budget.subscription.max_used_percent от 1 до 100.")
    if config["budget"]["on_unavailable"] not in {"pause", "allow"}:
        raise SystemExit("Укажи pause или allow в budget.on_unavailable.")
    try:
        ZoneInfo(automation["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise SystemExit("Проверь часовой пояс automation.timezone.") from None
    return config
