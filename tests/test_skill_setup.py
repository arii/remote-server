import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class SkillSetupTests(unittest.TestCase):
    def test_linker_rejects_missing_source_or_skill_file(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            source = home / "skills"
            skill = source / "incomplete"
            env = {**os.environ, "HOME": scratch, "AGENT_SKILLS_SOURCE": str(source)}
            command = ["bash", "scripts/setup-agent-skills.sh"]

            missing = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(f"skill source directory not found: {source}", missing.stderr)

            skill.mkdir(parents=True)
            incomplete = subprocess.run(
                command, env=env, capture_output=True, text=True
            )
            self.assertNotEqual(incomplete.returncode, 0)
            self.assertIn(
                f"skill file not found: {skill / 'SKILL.md'}", incomplete.stderr
            )
            self.assertFalse((home / ".claude").exists())

    def test_verifier_rejects_missing_or_unreadable_lock(self):
        with tempfile.TemporaryDirectory() as scratch:
            lock = Path(scratch) / "skills-lock.json"
            command = ["bash", "scripts/verify-skills.sh", "--lock", lock]

            missing = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(f"skill lock not found: {lock}", missing.stderr)

            lock.write_text("{", encoding="utf-8")
            invalid = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn(f"cannot read skill lock: {lock}", invalid.stderr)

    def test_linker_replaces_hello_links_with_the_same_skill_in_each_client(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            source = home / "provisioned"
            source.mkdir()
            skill = Path(".agents/skills/boomtick").resolve()
            (source / "boomtick").symlink_to(skill)
            client_dirs = [
                home / ".gemini/config/skills",
                home / ".pi/agent/skills",
                home / ".config/muse/skills",
            ]
            for client in client_dirs:
                client.mkdir(parents=True)
                (client / "boomtick").symlink_to(
                    "/srv/repos/hello/.agents/skills/boomtick"
                )
                (client / "retired").symlink_to(
                    "/srv/repos/hello/.agents/skills/retired"
                )
                (client / "personal").symlink_to(skill)
            env = {
                **os.environ,
                "TARGET_HOME": str(home),
                "AGENT_SKILLS_SOURCE": str(source),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "PI_CODING_AGENT_DIR": str(home / ".pi/agent"),
            }
            subprocess.run(
                ["bash", "scripts/setup-agent-skills.sh"], env=env, check=True
            )
            for client in client_dirs:
                self.assertEqual(
                    (client / "boomtick/SKILL.md").resolve(), skill / "SKILL.md"
                )
                self.assertFalse((client / "retired").is_symlink())
                self.assertEqual((client / "personal").readlink(), skill)
