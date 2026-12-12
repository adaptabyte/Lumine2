"""Custom games: play any PC game by naming it, its program and its controls.

Built-in games are prompt files in prompts/games/. A custom game is a JSON
file in <client>/games/ (kept out of git), for example games/hollow_knight_2_en.json:

    {"name": "Hollow Knight", "process_name": "hollow_knight.exe",
     "instruction": "Explore Hallownest",
     "controls": "Movement\\nMove left: Left\\nMove right: Right\\nJump: Z"}

Its system prompt is prompts/templates/game.en.txt with <game_name> and
<controls> filled in, the same layout as the built-in English prompts, so it
pairs with the English mode endings. The file name (without .json) is the
game's name for --game and must end in _en.
"""

import json
import re

from lumine2_client.model.action_protocol import FORMAT_MAPPING
from lumine2_client.paths import CLIENT_ROOT, PROMPT_ROOT

USER_GAME_ROOT = CLIENT_ROOT / "games"
TEMPLATE_PATH = PROMPT_ROOT / "templates" / "game.en.txt"
FIELDS = {"name", "process_name", "instruction", "controls", "handoff_release_keys"}
MAX_NAME = 80
MAX_CONTROLS = 8000
MAX_INSTRUCTION = 600
_SLUG = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*_en\Z")
# Aliases the parser accepts but the prompts never list.
_ALIASES = {"Escape", "LALT", "LCTRL", "LSHIFT"}
KEY_NAMES = [name for name in FORMAT_MAPPING if name not in _ALIASES]
_KEYS_BY_CASE = {name.casefold(): name for name in KEY_NAMES}


def list_user_games():
    if not USER_GAME_ROOT.is_dir():
        return []
    return sorted((path.stem for path in USER_GAME_ROOT.glob("*.json") if _SLUG.match(path.stem)),
                  key=str.casefold)


def is_user_game(game):
    return bool(game and _SLUG.match(game)) and (USER_GAME_ROOT / f"{game}.json").is_file()


def validate_game(data, where="custom game"):
    """Return a clean copy of a custom game, or raise ValueError."""
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be a JSON object")
    unknown = set(data) - FIELDS
    if unknown:
        raise ValueError(f"{where} has unknown settings: {', '.join(sorted(unknown))}")
    text = {}
    for field, limit, required in (("name", MAX_NAME, True), ("controls", MAX_CONTROLS, True),
                                   ("process_name", 260, False), ("instruction", MAX_INSTRUCTION, False)):
        value = data.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{where}: {field} must be text")
        value = (value or "").strip()
        if required and not value:
            raise ValueError(f"{where}: {field} is required")
        if len(value) > limit:
            raise ValueError(f"{where}: {field} is longer than {limit} characters")
        if value:
            text[field] = value
    if "\n" in text["name"] or "\n" in text.get("process_name", ""):
        raise ValueError(f"{where}: name and process_name must be one line")
    keys = data.get("handoff_release_keys")
    if keys is not None:
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ValueError(f"{where}: handoff_release_keys must be a list of key names")
        text["handoff_release_keys"] = keys
    return text


def load_user_game(game):
    path = USER_GAME_ROOT / f"{game}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Custom game is not valid JSON: {path}: {exc}") from exc
    return validate_game(data, where=str(path))


def user_game_prompt(game):
    """The shared game prompt for a custom game (before the mode ending)."""
    data = load_user_game(game)
    template = TEMPLATE_PATH.read_text(encoding="utf-8-sig")
    return template.replace("<game_name>", data["name"]).replace("<controls>", data["controls"]).rstrip()


def key_tokens(value):
    """Key-like tokens on the right of "Action: keys", without notes in brackets."""
    value = re.sub(r"\([^)]*\)", " ", value)
    return [token for token in value.split() if token.casefold() not in {"+", "or", "and", "then"}]


def movement_keys(controls):
    """Keys of "Move ..." lines: released between steps, like WASD in the built-in games."""
    keys = []
    for line in controls.splitlines():
        action, sep, value = line.partition(":")
        action = action.strip().casefold()
        if not sep or not action.startswith("move") or any(word in action for word in ("selection", "cursor", "menu")):
            continue
        for token in key_tokens(value):
            name = _KEYS_BY_CASE.get(token.casefold())
            if name and name not in keys and name not in {"LB", "RB", "MB"}:
                keys.append(name)
    return keys


def user_game_settings(game):
    """The config.json-style settings of a custom game ({} for built-in games)."""
    if not is_user_game(game):
        return {}
    data = load_user_game(game)
    settings = {key: data[key] for key in ("instruction", "process_name") if key in data}
    keys = data.get("handoff_release_keys") or movement_keys(data["controls"])
    if keys:
        settings["handoff_release_keys"] = list(keys)
    return settings


def new_game_name(display_name, taken):
    """A file name for a new custom game, e.g. "Hollow Knight" -> hollow_knight_en."""
    base = re.sub(r"[^a-z0-9]+", "_", display_name.casefold()).strip("_")[:40].strip("_") or "game"
    game, number = f"{base}_en", 2
    while game in taken:
        game, number = f"{base}_{number}_en", number + 1
    return game


def save_user_game(data, *, game=None, taken=()):
    """Create (game=None) or replace a custom game; return its name."""
    clean = validate_game(data)
    if game is None:
        game = new_game_name(clean["name"], set(taken) | set(list_user_games()))
    elif not is_user_game(game):
        raise ValueError(f"No custom game {game!r}")
    USER_GAME_ROOT.mkdir(parents=True, exist_ok=True)
    path = USER_GAME_ROOT / f"{game}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return game


def delete_user_game(game):
    if not is_user_game(game):
        raise ValueError(f"No custom game {game!r}")
    (USER_GAME_ROOT / f"{game}.json").unlink()


def builtin_game_details(prompt_text):
    """Name and controls of a built-in English prompt, to start a custom copy."""
    match = re.search(r"\*\*Current Game\*\*\s*\n(.+?)\n\s*\n\*\*Basic Controls for the Current Game\*\*\s*\n(.*)\Z",
                      prompt_text.strip(), flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    return {"name": match.group(1).strip(), "controls": match.group(2).strip()}
