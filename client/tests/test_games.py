"""Custom games: games/<name>.json with a name, program and controls."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lumine2_client import cli, config, games
from lumine2_client.model.action_protocol import canonical_key

CONTROLS = """Movement
Move left: Left
Move right: Right
Jump (hold to jump higher): Z

Menus
Move selection: Up Down Left Right
Confirm: Enter"""


class CustomGameTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.object(games, "USER_GAME_ROOT", Path(self.directory.name) / "games")
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self, **fields):
        data = {"name": "Test Platformer", "controls": CONTROLS, **fields}
        return games.save_user_game(data, taken=cli.list_games())

    def test_saved_game_is_listed_and_named_after_its_title(self):
        game = self.save()
        self.assertEqual(game, "test_platformer_en")
        self.assertIn(game, cli.list_games())
        self.assertEqual(self.save(), "test_platformer_2_en")

    def test_name_never_shadows_a_builtin_game(self):
        game = games.save_user_game({"name": "Hollow Knight", "controls": CONTROLS}, taken=cli.list_games())
        self.assertNotEqual(game, "hollow_knight_en")
        self.assertEqual(cli.list_games().count("hollow_knight_en"), 1)

    def test_prompt_fills_the_shared_template_for_both_modes(self):
        game = self.save()
        for mode in ("reasoning", "instant"):
            with self.subTest(mode=mode), redirect_stdout(io.StringIO()):
                template = cli.load_prompt(game, mode)
                prompt = cli.build_system_prompt(template, "reach the castle", history_rounds=15)
            self.assertIn("**Current Game**\nTest Platformer\n", prompt)
            self.assertIn("Move right: Right", prompt)
            self.assertIn("reach the castle", prompt)
            for placeholder in ("<game_name>", "<controls>", "<instruction>", "<history_rounds>"):
                self.assertNotIn(placeholder, prompt)

    def test_builtin_english_prompt_and_template_share_the_preamble(self):
        builtin = (cli.GAME_ROOT / "genshin_impact_en.txt").read_text(encoding="utf-8-sig")
        template = games.TEMPLATE_PATH.read_text(encoding="utf-8-sig")
        self.assertEqual(builtin.split("**Current Game**")[0], template.split("**Current Game**")[0])
        details = games.builtin_game_details(builtin)
        self.assertEqual(details["name"], "Genshin Impact")
        self.assertIn("Move forward: W", details["controls"])

    def test_config_uses_the_games_program_task_and_movement_keys(self):
        game = self.save(process_name="Platformer.exe", instruction="Reach the castle")
        args = cli.parse_args(["--game", game])
        with redirect_stdout(io.StringIO()):
            config.apply_config(args, cli.list_games())
        self.assertEqual(args.process_name, "Platformer.exe")
        self.assertEqual(args.instruction, "Reach the castle")
        # Movement keys are released between steps; menu "Move selection" keys are not.
        self.assertEqual(set(args.handoff_release_keys), {canonical_key("Left"), canonical_key("Right")})

    def test_command_line_still_wins(self):
        game = self.save(process_name="Platformer.exe", instruction="Reach the castle")
        args = cli.parse_args(["--game", game, "--instruction", "override", "--process-name", "Other.exe"])
        with redirect_stdout(io.StringIO()):
            config.apply_config(args, cli.list_games())
        self.assertEqual((args.instruction, args.process_name), ("override", "Other.exe"))

    def test_invalid_games_are_refused(self):
        for data, message in (({"name": "", "controls": CONTROLS}, "name is required"),
                              ({"name": "X", "controls": " "}, "controls is required"),
                              ({"name": "A\nB", "controls": CONTROLS}, "one line"),
                              ({"name": "X", "controls": CONTROLS, "extra": 1}, "unknown settings")):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, message):
                games.save_user_game(data)
        self.assertEqual(games.list_user_games(), [])

    def test_edit_and_delete(self):
        game = self.save()
        games.save_user_game({"name": "Renamed", "controls": "Jump: Space"}, game=game)
        self.assertEqual(games.load_user_game(game)["name"], "Renamed")
        self.assertEqual(game, "test_platformer_en")  # the file keeps its name
        games.delete_user_game(game)
        self.assertNotIn(game, cli.list_games())
        with self.assertRaises(ValueError):
            games.delete_user_game(game)

    def test_hand_written_file_is_read(self):
        games.USER_GAME_ROOT.mkdir(parents=True)
        (games.USER_GAME_ROOT / "my_game_en.json").write_text(
            json.dumps({"name": "My Game", "controls": "Jump: Space", "handoff_release_keys": ["a", "d"]}),
            encoding="utf-8")
        (games.USER_GAME_ROOT / "Not A Slug.json").write_text("{}", encoding="utf-8")
        self.assertEqual(games.list_user_games(), ["my_game_en"])
        args = cli.parse_args(["--game", "my_game_en"])
        with redirect_stdout(io.StringIO()):
            config.apply_config(args, cli.list_games())
        self.assertEqual(set(args.handoff_release_keys), {canonical_key("A"), canonical_key("D")})

    def test_movement_keys(self):
        self.assertEqual(games.movement_keys("Move forward / left / back / right: W A S D\nMove cursor: Mouse"),
                         ["W", "A", "S", "D"])
        self.assertEqual(games.movement_keys("Move left (hold): left\nMove right: Right or D"), ["Left", "Right", "D"])


class EditedPromptTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.object(games, "USER_GAME_ROOT", Path(self.directory.name) / "games")
        patcher.start()
        self.addCleanup(patcher.stop)

    def load(self, game, mode="reasoning"):
        output = io.StringIO()
        with redirect_stdout(output):
            template = cli.load_prompt(game, mode)
        return template, output.getvalue()

    def test_edited_prompt_replaces_the_builtin_one_until_restored(self):
        original, _ = self.load("genshin_impact_en")
        edited = games.original_game_prompt("genshin_impact_en")[0] + "\n\n**Tips**\n- Never open the Wish screen."
        self.assertTrue(games.save_edited_prompt("genshin_impact_en", edited.replace("\n", "\r\n")))
        template, printed = self.load("genshin_impact_en")
        self.assertIn("- Never open the Wish screen.\n\n**Operating mode**", template)
        self.assertIn("(edited)", printed)
        self.assertNotIn("\r", template)
        prompt = cli.build_system_prompt(template, "Find the Statue of the Seven", history_rounds=15)
        self.assertIn("Find the Statue of the Seven", prompt)
        games.delete_edited_prompt("genshin_impact_en")
        self.assertEqual(self.load("genshin_impact_en")[0], original)

    def test_saving_the_original_text_removes_the_edit(self):
        text, _ = games.original_game_prompt("genshin_impact_cn")
        games.save_edited_prompt("genshin_impact_cn", text + "\n额外提示")
        self.assertTrue(games.has_edited_prompt("genshin_impact_cn"))
        self.assertFalse(games.save_edited_prompt("genshin_impact_cn", "\n" + text + "\n\n"))
        self.assertFalse(games.has_edited_prompt("genshin_impact_cn"))

    def test_invalid_prompts_are_refused(self):
        for text in ("", "  \n ", None, "x" * (games.MAX_PROMPT + 1)):
            with self.subTest(text=text if text is None else len(text)), self.assertRaises(ValueError):
                games.save_edited_prompt("genshin_impact_en", text)
        with self.assertRaises(ValueError):
            games.edited_prompt_path("../config")
        with self.assertRaises(ValueError):
            games.save_edited_prompt("no_such_game_en", "text")

    def test_custom_game_prompt_is_edited_and_deleted_with_the_game(self):
        game = games.save_user_game({"name": "Test Platformer", "controls": CONTROLS}, taken=cli.list_games())
        text, path = games.original_game_prompt(game)
        self.assertIn("Test Platformer", text)
        self.assertEqual(path.suffix, ".json")
        games.save_edited_prompt(game, text + "\n\n**Tips**\n- Dash through spikes.")
        self.assertIn("Dash through spikes", self.load(game, "instant")[0])
        games.delete_user_game(game)
        self.assertFalse(games.has_edited_prompt(game))


class HollowKnightTests(unittest.TestCase):
    def test_builtin_hollow_knight(self):
        self.assertIn("hollow_knight_en", cli.list_games())
        args = cli.parse_args(["--game", "hollow_knight_en"])
        with redirect_stdout(io.StringIO()):
            config.apply_config(args, cli.list_games())
        self.assertEqual(args.process_name, "hollow_knight.exe")
        self.assertEqual(set(args.handoff_release_keys), {canonical_key("Left"), canonical_key("Right")})
        details = games.builtin_game_details((cli.GAME_ROOT / "hollow_knight_en.txt").read_text(encoding="utf-8"))
        self.assertEqual(details["name"], "Hollow Knight")
        # Every key the prompt names is one the model can press.
        for line in details["controls"].splitlines():
            action, sep, value = line.partition(":")
            if sep and len(action) <= 60 and len(value) <= 60:
                for token in games.key_tokens(value):
                    with self.subTest(line=line):
                        self.assertIn(token, games.KEY_NAMES)


if __name__ == "__main__":
    unittest.main()
