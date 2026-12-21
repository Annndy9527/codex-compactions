"""Exercise portable startup choices and task validation without changing Windows settings."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import follow


class FollowTests(unittest.TestCase):
    def setUp(self):
        self.command = self.enterContext(patch.object(follow, "system_command"))
        self.message = self.enterContext(patch.object(follow.ctypes.windll.user32, "MessageBoxW"))
        self.manual = self.enterContext(patch.object(follow, "MANUAL"))
        self.manual.is_file.return_value = False
        self.enterContext(patch.object(follow, "EXE", Path("测试 & Example") / "CodexCompactions.exe"))
        self.enterContext(patch.object(follow, "current_sid", return_value="test-owner"))

    def test_definition_is_interactive_event_only(self):
        root = follow.ET.fromstring(follow.definition("test-owner"))
        ns = {"": follow.SCHEMA}
        self.assertEqual(root.findtext("Principals/Principal/LogonType", "", ns), "InteractiveToken")
        self.assertEqual(root.findtext("Principals/Principal/RunLevel", "", ns), "LeastPrivilege")
        self.assertEqual(root.findtext("Actions/Exec/Command", "", ns), str(follow.EXE))
        self.assertEqual(root.findtext("Actions/Exec/Arguments", "", ns), "--background")
        self.assertEqual(len(root.find("Triggers", ns)), 1)
        self.assertEqual(root.findtext("Triggers/EventTrigger/Subscription", "", ns), follow.SUBSCRIPTION)
        self.assertEqual(root.findtext("Triggers/EventTrigger/Delay", "", ns), "PT2S")

    def test_first_launch_requires_an_explicit_yes(self):
        with patch.object(follow, "status", return_value="missing"), \
             patch.object(follow, "install") as install, \
             patch.object(follow, "remember_manual") as remember:
            self.message.return_value = 7
            self.assertFalse(follow.configure(initial=True))
            install.assert_not_called()
            remember.assert_called_once()
            self.message.return_value = 6
            self.assertTrue(follow.configure(initial=True))
            install.assert_called_once()

    def test_manual_preference_suppresses_prompt_but_menu_can_reenable(self):
        self.manual.is_file.return_value = True
        self.assertFalse(follow.configure(initial=True))
        self.command.assert_not_called()
        self.message.assert_not_called()
        with patch.object(follow, "status", return_value="missing"), \
             patch.object(follow, "install") as install:
            self.message.return_value = 6
            self.assertTrue(follow.configure())
            install.assert_called_once()

    def test_enabled_task_is_silent_on_start_and_can_be_removed_from_menu(self):
        self.command.return_value = SimpleNamespace(returncode=0, stdout=follow.definition("test-owner"))
        self.assertTrue(follow.configure(initial=True))
        self.message.assert_not_called()
        with patch.object(follow, "remove") as remove:
            self.message.return_value = 7
            self.assertTrue(follow.configure())
            remove.assert_not_called()
            self.message.return_value = 6
            self.assertFalse(follow.configure())
            remove.assert_called_once()

    def test_task_with_different_owner_path_source_or_privilege_is_preserved(self):
        original = follow.definition("test-owner").decode("utf-16")
        for before, after in (("test-owner", "another-owner"), ("CodexCompactions.exe", "Other.exe"),
                              (follow.SOURCE, "unrelated"), ("--background", "--other"),
                              ("LeastPrivilege", "HighestAvailable"),
                              ("</Actions>", "<Exec/></Actions>")):
            with self.subTest(before=before):
                self.command.reset_mock()
                altered = original.replace(before, after).encode("utf-16")
                self.command.return_value = SimpleNamespace(returncode=0, stdout=altered)
                with self.assertRaises(follow.FollowError):
                    follow.remove()
                self.command.assert_called_once()
                self.assertIn("/Query", self.command.call_args.args)

    def test_access_failure_is_not_treated_as_missing(self):
        self.command.return_value = SimpleNamespace(returncode=5)
        with self.assertRaises(follow.FollowError):
            follow.install()
        self.command.assert_called_once()
        self.assertIn("/Query", self.command.call_args.args)


if __name__ == "__main__":
    unittest.main()
