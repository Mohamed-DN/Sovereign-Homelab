#!/usr/bin/env python3
"""Tests of the tools that keep this repository honest. Run: python3 -m unittest discover -s scripts/tests"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HOME = "HOME_NET=10.20.30\nOWNER_PC=desk\nDUCKDNS_NAME=myhouse\nDOMAIN=house.example.net\n"


class ForMyHome(unittest.TestCase):
    def run_it(self, env: str, folder: Path):
        file = folder / "home.env"
        file.write_text(env, encoding="utf-8")
        return subprocess.run([sys.executable, ROOT / "scripts/for-my-home.py", file, folder / "out"],
                              capture_output=True, text=True)

    def test_copy_holds_real_values_and_no_examples(self):
        with tempfile.TemporaryDirectory() as folder:
            result = self.run_it(HOME, Path(folder))
            self.assertEqual(result.returncode, 0, result.stderr)
            out = Path(folder) / "out"
            conf = (out / "scripts/direct-ports.conf.example").read_text()
            self.assertIn("allow 10.20.30.11", conf)
            self.assertNotIn("192.0.2.", conf)
            self.assertTrue(os.access(out / "deploy.sh", os.X_OK))
            self.assertFalse((out / "home.env").exists())

    def test_lists_turn_invented_numbers_and_names_into_real_ones(self):
        lists = "ADDRESSES=11:7\nGUESTS=801:301,802:302\nNAMES=pbs-main>pbs-attic\n"
        with tempfile.TemporaryDirectory() as folder:
            result = self.run_it(HOME + lists, Path(folder))
            self.assertEqual(result.returncode, 0, result.stderr)
            out = Path(folder) / "out/scripts"
            self.assertIn("allow 10.20.30.7 ", (out / "direct-ports.conf.example").read_text())
            self.assertTrue((out / "lxc302/sovereign-kuma-firewall.service").is_file())
            audit = (out / "sovereign-live-audit.ps1").read_text()
            self.assertIn(r"10\.20\.30\.7", audit)
            self.assertIn("pbs-attic", audit)
            for example in ("exec 801", "LXC802", "pbs-main"):
                self.assertNotIn(example, audit)

    def test_refuses_a_wrong_or_missing_value(self):
        for env in (HOME.replace("10.20.30", "10.20.300"), HOME.replace("OWNER_PC=desk\n", ""),
                    HOME.replace("myhouse", "my;house"), HOME + "GUESTS=801\n"):
            with self.subTest(env=env), tempfile.TemporaryDirectory() as folder:
                self.assertNotEqual(self.run_it(env, Path(folder)).returncode, 0)
                self.assertFalse((Path(folder) / "out").exists())

    def test_refuses_a_folder_in_use(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "out").mkdir()
            (Path(folder) / "out/mine").write_text("keep")
            self.assertNotEqual(self.run_it(HOME, Path(folder)).returncode, 0)
            self.assertEqual((Path(folder) / "out/mine").read_text(), "keep")


class CheckPublic(unittest.TestCase):
    def setUp(self):
        self.kinds = lambda text: [kind for _, kind in load("check-public").findings(text)]

    def test_finds(self):
        # put together here, so that this file does not trip the check itself
        for kind, text in {
            "private key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
            "GitHub token": "ghp_" + "a1B2" * 9,
            "home address": "http://192.168" + ".1.50:81",
            "network address of a device": "100.64" + ".0.7",
            "personal mail address": "jane.roe" + "@gmail.com",
            "name of a Windows PC": "DESKTOP-" + "AB12CD3",
            "dynamic DNS name": "vpn.realhouse" + ".duckdns.org",
            "Telegram token": "123456789:" + "Ab3_x" * 7,
        }.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.kinds(text), [kind])

    def test_leaves_examples_alone(self):
        for text in ("192.0.2.11", "owner@example.com", "you@gmail.com", "vpn.yourdomain.duckdns.org",
                     "https://www.duckdns.org/update", "100.64.0.0/10"):
            with self.subTest(text=text):
                self.assertEqual(self.kinds(text), [])


class Catalog(unittest.TestCase):
    def test_list_stacks_and_page_agree(self):
        result = subprocess.run([sys.executable, ROOT / "scripts/catalog.py", "check"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
