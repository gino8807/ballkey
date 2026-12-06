#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Checks which terminal the helper opens on each desktop, by imitating
the desktop (its name, settings and installed terminals), and that the
user is told when nothing can be opened. Opens nothing for real.

Run:  python3 tests/test-helper.py
"""

import importlib.util
import logging
import os
import shutil
import tempfile
import unittest
from unittest import mock

import dbus

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "helper", os.path.join(HERE, "..", "helper", "ballkey-helper.py"))
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

NO_SETTINGS = {name: (lambda: None) for name in helper.TERMINAL_SETTINGS}


def desktop(name, installed, settings=None, env=None, config_home=None):
    """Imitate a desktop: XDG_CURRENT_DESKTOP, the programs installed,
    the terminal chosen in its settings, and other environment."""
    environ = {"XDG_CURRENT_DESKTOP": name, "HOME": tempfile.gettempdir(),
               "XDG_CONFIG_HOME": config_home or "/nonexistent",
               "XDG_CONFIG_DIRS": "/nonexistent"}
    environ.update(env or {})
    readers = dict(NO_SETTINGS)
    for key, value in (settings or {}).items():
        readers[key] = lambda value=value: value
    return [
        mock.patch.dict(os.environ, environ, clear=True),
        mock.patch.object(helper.shutil, "which",
                          lambda p: f"/usr/bin/{p}" if p in installed
                          else None),
        mock.patch.dict(helper.TERMINAL_SETTINGS, readers),
    ]


def terminal_on(*args, **kwargs):
    patches = desktop(*args, **kwargs)
    for p in patches:
        p.start()
    try:
        return helper.terminal_command()
    finally:
        for p in reversed(patches):
            p.stop()


class TerminalTest(unittest.TestCase):

    def test_kde_uses_konsole(self):
        self.assertEqual(terminal_on("KDE", {"konsole", "xterm"}),
                         ["konsole"])

    def test_kde_setting_wins(self):
        self.assertEqual(terminal_on("KDE", {"konsole", "kitty"},
                                     settings={"KDE": "kitty"}), ["kitty"])

    def test_gnome_prefers_ptyxis(self):
        self.assertEqual(terminal_on("GNOME", {"gnome-terminal", "ptyxis"}),
                         ["ptyxis"])

    def test_cinnamon_setting(self):
        self.assertEqual(
            terminal_on("X-Cinnamon", {"gnome-terminal", "tilix", "konsole"},
                        settings={"X-CINNAMON": "tilix"}), ["tilix"])

    def test_cinnamon_setting_not_installed_falls_back(self):
        # The setting names a terminal that isn't installed: Cinnamon's
        # own terminal, not just any (konsole comes first in that list).
        self.assertEqual(
            terminal_on("X-Cinnamon", {"gnome-terminal", "konsole"},
                        settings={"X-CINNAMON": "tilix"}),
            ["gnome-terminal"])

    def test_mate_setting_with_options(self):
        self.assertEqual(
            terminal_on("MATE", {"mate-terminal", "kitty"},
                        settings={"MATE": "kitty --single-instance"}),
            ["kitty", "--single-instance"])

    def test_budgie_setting_then_its_own(self):
        self.assertEqual(
            terminal_on("Budgie:GNOME", {"ptyxis", "tilix"},
                        settings={"BUDGIE": "gnome-terminal"}), ["tilix"])
        self.assertEqual(
            terminal_on("Budgie:GNOME", {"ptyxis", "tilix", "gnome-terminal"},
                        settings={"BUDGIE": "gnome-terminal"}),
            ["gnome-terminal"])

    def test_xfce(self):
        self.assertEqual(terminal_on("XFCE", {"xfce4-terminal", "xterm"}),
                         ["xfce4-terminal"])

    def test_cosmic(self):
        self.assertEqual(terminal_on("COSMIC", {"cosmic-term", "xterm"}),
                         ["cosmic-term"])

    def test_pantheon(self):
        self.assertEqual(
            terminal_on("Pantheon", {"io.elementary.terminal", "xterm"}),
            ["io.elementary.terminal"])

    def test_deepin(self):
        for name in ("Deepin", "DDE"):
            self.assertEqual(terminal_on(name, {"deepin-terminal", "xterm"}),
                             ["deepin-terminal"])

    def test_i3_uses_its_own_pick(self):
        self.assertEqual(terminal_on("i3", {"i3-sensible-terminal", "xterm"}),
                         ["i3-sensible-terminal"])

    def test_terminal_variable(self):
        self.assertEqual(
            terminal_on("i3", {"i3-sensible-terminal", "alacritty"},
                        env={"TERMINAL": "alacritty"}), ["alacritty"])
        self.assertEqual(terminal_on("sway", {"foot", "kitty"},
                                     env={"TERMINAL": "kitty"}), ["kitty"])

    def test_standard_way_before_desktop_default(self):
        self.assertEqual(
            terminal_on("GNOME", {"xdg-terminal-exec", "ptyxis"}),
            ["xdg-terminal-exec"])

    def test_unknown_desktop_uses_any_terminal(self):
        self.assertEqual(terminal_on("", {"xterm"}), ["xterm"])

    def test_nothing_installed(self):
        self.assertIsNone(terminal_on("KDE", set()))

    def test_real_kde_settings_file(self):
        with tempfile.TemporaryDirectory() as config:
            with open(os.path.join(config, "kdeglobals"), "w") as f:
                f.write("[General]\nTerminalApplication=kitty -1\n")
            patches = desktop("KDE", {"konsole", "kitty"},
                              config_home=config)
            patches.pop()  # read the real settings file
            for p in patches:
                p.start()
            try:
                self.assertEqual(helper.terminal_command(), ["kitty", "-1"])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_real_lxqt_settings_file(self):
        with tempfile.TemporaryDirectory() as config:
            os.mkdir(os.path.join(config, "lxqt"))
            with open(os.path.join(config, "lxqt", "session.conf"), "w") as f:
                f.write("[General]\nleave_confirmation=true\n\n"
                        "[Environment]\nTERM=xfce4-terminal\n")
            patches = desktop("LXQt", {"qterminal", "xfce4-terminal"},
                              config_home=config)
            patches.pop()
            for p in patches:
                p.start()
            try:
                self.assertEqual(helper.terminal_command(),
                                 ["xfce4-terminal"])
            finally:
                for p in reversed(patches):
                    p.stop()


class FakeSystemBus:
    def add_signal_receiver(self, *args, **kwargs):
        pass

    def get_object(self, *args):
        raise dbus.DBusException("no logind here")


class CantOpenTest(unittest.TestCase):
    """When nothing can be opened, the user gets a notification."""

    def launch(self, app, installed=()):
        h = helper.Helper(FakeSystemBus())
        shown = []
        h.notify = lambda title, text: shown.append((title, text))
        patches = desktop("i3", set(installed))
        patches += [
            mock.patch.object(helper.Gio.AppInfo, "get_default_for_uri_scheme",
                              lambda scheme: None),
            mock.patch.object(helper.Gio.AppInfo, "get_default_for_type",
                              lambda *args: None),
        ]
        spawned = []
        patches.append(mock.patch.object(helper, "spawn", spawned.append))
        for p in patches:
            p.start()
        try:
            h.on_launch(app)
        finally:
            for p in reversed(patches):
                p.stop()
        return shown, spawned

    def test_no_terminal(self):
        shown, spawned = self.launch("terminal")
        self.assertEqual(spawned, [])
        self.assertEqual(shown[0][0], "BallKey couldn't open a terminal")

    def test_no_browser(self):
        shown, _ = self.launch("browser")
        self.assertIn("No default web browser", shown[0][1])

    def test_no_file_manager(self):
        shown, _ = self.launch("files")
        self.assertIn("No default file manager", shown[0][1])

    def test_terminal_found_no_notification(self):
        shown, spawned = self.launch("terminal", {"i3-sensible-terminal"})
        self.assertEqual(shown, [])
        self.assertEqual(spawned, [["i3-sensible-terminal"]])

    def test_unknown_app_ignored(self):
        shown, spawned = self.launch("rm -rf /")
        self.assertEqual((shown, spawned), ([], []))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
