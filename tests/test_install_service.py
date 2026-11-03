import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))

import install_service as installer


TEMPLATE = """[Unit]
Description=Remove single-exe torrents grabbed by Sonarr

[Service]
Type=oneshot
ExecStart=@PYTHON@ @SCRIPT@ --once
"""


class RenderTests(unittest.TestCase):
    def test_user_unit_fills_paths_and_names_no_account(self) -> None:
        rendered = installer.render_service(
            TEMPLATE,
            "/usr/bin/python3",
            "/opt/remover/sonarr_exe_remover.py",
            None,
            None,
        )
        self.assertIn("ExecStart=/usr/bin/python3 /opt/remover/sonarr_exe_remover.py --once", rendered)
        self.assertNotIn("@PYTHON@", rendered)
        self.assertNotIn("@SCRIPT@", rendered)
        self.assertNotIn("/path/to/", rendered)
        self.assertNotRegex(rendered, r"(?m)^(User|Group)=")

    def test_system_unit_adds_the_account_and_group(self) -> None:
        rendered = installer.render_service(
            TEMPLATE,
            "/usr/bin/python3",
            "/opt/remover/sonarr_exe_remover.py",
            "tv",
            "media",
        )
        self.assertIn("User=tv\nGroup=media\n", rendered)
        self.assertIn("/opt/remover/sonarr_exe_remover.py --once", rendered)

    def test_quotes_a_path_that_has_spaces(self) -> None:
        rendered = installer.render_service(
            TEMPLATE,
            "/usr/bin/python3",
            "/opt/program files/sonarr_exe_remover.py",
            None,
            None,
        )
        self.assertIn('"/opt/program files/sonarr_exe_remover.py"', rendered)

    def test_rejects_a_leftover_placeholder(self) -> None:
        with self.assertRaises(RuntimeError):
            installer.render_service(
                TEMPLATE + "Environment=@DATA_DIR@\n",
                "/usr/bin/python3",
                "/opt/remover/sonarr_exe_remover.py",
                None,
                None,
            )

    def test_refuses_root_as_the_service_account(self) -> None:
        with self.assertRaises(RuntimeError):
            installer.account_for_system_unit(None, "root")
        self.assertEqual(installer.account_for_system_unit("tv", "root"), "tv")

    def test_scope_follows_root_unless_a_user_unit_is_requested(self) -> None:
        self.assertEqual(installer.resolve_scope(0, False, False), "system")
        self.assertEqual(installer.resolve_scope(0, False, True), "user")
        self.assertEqual(installer.resolve_scope(1000, False, False), "user")
        with self.assertRaises(RuntimeError):
            installer.resolve_scope(1000, True, True)


class CronTests(unittest.TestCase):
    def test_drops_only_the_remover_line(self) -> None:
        crontab = "\n".join(
            [
                "*/5 * * * * /usr/bin/python3 /opt/remover/sonarr_exe_remover.py --once",
                "@daily /usr/bin/echo keep",
                "",
            ]
        )
        self.assertEqual(installer.cron_without_remover(crontab), "@daily /usr/bin/echo keep\n")

    def test_empty_when_the_remover_was_the_only_entry(self) -> None:
        crontab = "*/5 * * * * python3 /opt/remover/sonarr_exe_remover.py --once\n"
        self.assertEqual(installer.cron_without_remover(crontab), "")


class TemplateTests(unittest.TestCase):
    def test_checked_in_units_have_no_account_or_home_path(self) -> None:
        service = (installer.DEPLOY_DIR / installer.SERVICE_NAME).read_text()
        timer = (installer.DEPLOY_DIR / installer.TIMER_NAME).read_text()
        self.assertIn("@PYTHON@", service)
        self.assertIn("@SCRIPT@", service)
        self.assertNotIn("/home/", service)
        self.assertNotIn("/path/to/", service)
        self.assertNotRegex(service, r"(?m)^(User|Group)=")
        self.assertNotIn("@", timer)
        self.assertNotIn("/home/", timer)
        self.assertNotRegex(timer, r"(?m)^(User|Group)=")
        self.assertIn("*:0/5", timer)
        rendered = installer.render_service(
            service,
            "/usr/bin/python3",
            "/opt/remover/sonarr_exe_remover.py",
            "tv",
            "media",
        )
        self.assertIn("User=tv\nGroup=media\n", rendered)
        self.assertNotIn("@", rendered)

    def test_refuses_to_write_the_rendered_unit_inside_the_repository(self) -> None:
        self.assertTrue(installer.inside_repository(installer.DEPLOY_DIR / "unit.service", installer.REPO_ROOT))
        self.assertFalse(installer.inside_repository(Path("/etc/systemd/system"), installer.REPO_ROOT))


if __name__ == "__main__":
    unittest.main()
