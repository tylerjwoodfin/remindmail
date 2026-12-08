"""`rmm --save` output: only "Email sent." for now, only "Done." when filed (TJW-458)."""

import unittest
from unittest.mock import MagicMock, patch

from remind.query_manager import QueryManager
from remind.reminder import Reminder


class _RecordingCabinet:
    def __init__(self):
        self.logs = []

    def log(self, message, **kwargs):
        self.logs.append((message, kwargs))

    def get(self, *args, **kwargs):
        return None


class _FakeMail:
    def send(self, *args, **kwargs):
        return True


class SaveOutputTests(unittest.TestCase):
    def setUp(self):
        self.cabinet = _RecordingCabinet()
        manager = MagicMock()
        manager.cabinet = self.cabinet
        manager.mail = _FakeMail()
        manager.remind_path_file = "/tmp/remindmail.yml"
        self.query = QueryManager(manager)

    def _printed(self, mock_print) -> list[str]:
        return [str(call.args[0].value) for call in mock_print.call_args_list]

    @patch("remind.query_manager.print_formatted_text")
    def test_save_now_does_not_print_done_or_echo_title(self, mock_print):
        self.query.wizard_manual_reminder(title="test", save=True)

        self.assertFalse(any("Done." in text for text in self._printed(mock_print)))
        title_logs = [kw for msg, kw in self.cabinet.logs if msg == "test"]
        self.assertEqual(len(title_logs), 1)
        self.assertTrue(title_logs[0]["is_quiet"])

    @patch.object(Reminder, "write_to_file")
    @patch("remind.query_manager.print_formatted_text")
    def test_save_later_prints_done(self, mock_print, mock_write):
        self.query.wizard_manual_reminder(title="test", when="tomorrow", save=True)

        mock_write.assert_called_once()
        self.assertTrue(any("Done." in text for text in self._printed(mock_print)))


if __name__ == "__main__":
    unittest.main()
