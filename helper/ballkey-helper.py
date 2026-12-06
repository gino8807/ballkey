#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""BallKey helper: opens apps when a button asks for it.

The BallKey daemon runs as root, outside the desktop, so it can't open
windows on the user's screen. When a button is set to "Open browser",
"Open terminal" or "Open file manager", the daemon sends a Launch signal
on the system D-Bus, and this helper, running as the user in their
desktop session, opens the app.

It starts by itself at login (packaging/ballkey-helper.desktop in
/etc/xdg/autostart); the settings app also starts it if it isn't
running. Only one copy runs per login: it owns the name org.ballkey.Helper
on the session D-Bus. It only ever opens these three apps, so the
signal can't make it run anything else.

When several people are logged in at once, only the helper in the
session that is on screen opens anything.
"""

import configparser
import logging
import os
import shutil
import sys

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

DAEMON_BUS_NAME = "org.ballkey.Daemon"
DAEMON_PATH = "/org/ballkey/Daemon"
DAEMON_INTERFACE = "org.ballkey.Daemon"
HELPER_BUS_NAME = "org.ballkey.Helper"

# Terminals to try, after the user's own choice, in this order. Each is
# the command that opens a new terminal window.
TERMINALS = [
    "xdg-terminal-exec",   # the standard way, where the desktop has it
    "x-terminal-emulator", # Debian/Ubuntu's chosen terminal
    "konsole", "ptyxis", "gnome-terminal", "kgx", "xfce4-terminal",
    "mate-terminal", "lxterminal", "qterminal", "tilix", "terminator",
    "alacritty", "kitty", "foot", "wezterm", "xterm",
]
# The desktop's own terminal, tried before the list above.
DESKTOP_TERMINALS = {
    "KDE": ["konsole"],
    "GNOME": ["ptyxis", "kgx", "gnome-terminal"],
    "XFCE": ["xfce4-terminal"],
    "MATE": ["mate-terminal"],
    "LXQT": ["qterminal"],
    "LXDE": ["lxterminal"],
}

log = logging.getLogger("ballkey-helper")


def home():
    return os.path.expanduser("~")


def kde_terminal():
    """The terminal chosen in KDE's System Settings, if any."""
    path = os.path.join(os.environ.get("XDG_CONFIG_HOME") or
                        os.path.join(home(), ".config"), "kdeglobals")
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
        command = parser.get("General", "TerminalApplication",
                             fallback="").strip()
    except (configparser.Error, UnicodeDecodeError):
        return None
    if not command:
        return None
    try:
        argv = GLib.shell_parse_argv(command)[1]
    except GLib.Error:
        return None
    return argv if shutil.which(argv[0]) else None


def terminal_command():
    """The command that opens a new terminal window, or None."""
    choice = kde_terminal()
    if choice:
        return choice
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    candidates = [t for d in desktops for t in DESKTOP_TERMINALS.get(d, [])]
    # The standard ways first, then the desktop's own, then any.
    for name in TERMINALS[:2] + candidates + TERMINALS[2:]:
        if shutil.which(name):
            return [name]
    return None


def spawn(argv):
    """Start a program in the home folder without waiting for it."""
    GLib.spawn_async(argv, working_directory=home(),
                     flags=GLib.SpawnFlags.SEARCH_PATH)


def open_browser():
    """Open the default web browser on its start page."""
    app = Gio.AppInfo.get_default_for_uri_scheme("https")
    if app:
        app.launch([], None)
    elif shutil.which("xdg-open"):
        # No default browser recorded: let xdg-open pick one.
        spawn(["xdg-open", "about:blank"])
    else:
        log.error("No default web browser found")


def open_files():
    """Open the home folder in the default file manager."""
    Gio.AppInfo.launch_default_for_uri(
        Gio.File.new_for_path(home()).get_uri(), None)


def open_terminal():
    argv = terminal_command()
    if argv:
        spawn(argv)
    else:
        log.error("No terminal app found")


OPENERS = {
    "browser": open_browser,
    "terminal": open_terminal,
    "files": open_files,
}


class Helper:

    def __init__(self, system_bus):
        self.system_bus = system_bus
        system_bus.add_signal_receiver(
            self.on_launch, signal_name="Launch",
            dbus_interface=DAEMON_INTERFACE, bus_name=DAEMON_BUS_NAME,
            path=DAEMON_PATH)

    def session_on_screen(self):
        """Whether this login is the one on screen (not, e.g., another
        user's session in the background). If unsure, yes."""
        try:
            session = self.system_bus.get_object(
                "org.freedesktop.login1", "/org/freedesktop/login1/session/auto")
            return bool(session.Get(
                "org.freedesktop.login1.Session", "Active",
                dbus_interface=dbus.PROPERTIES_IFACE))
        except dbus.DBusException as e:
            log.debug("Can't ask logind whether this session is on screen: "
                      "%s", e)
            return True

    def on_launch(self, app):
        opener = OPENERS.get(str(app))
        if not opener:
            log.warning("Ignoring request to open unknown app %r", app)
            return
        if not self.session_on_screen():
            return
        log.info("Opening %s", app)
        try:
            opener()
        except GLib.Error as e:
            log.error("Couldn't open %s: %s", app, e.message)


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(name)s: %(levelname)s: %(message)s")
    DBusGMainLoop(set_as_default=True)
    try:
        session_bus = dbus.SessionBus()
        system_bus = dbus.SystemBus()
    except dbus.DBusException as e:
        log.error("D-Bus unavailable: %s", e)
        return 1
    # One helper per login. If one is already running, leave it to it.
    try:
        name = dbus.service.BusName(HELPER_BUS_NAME, session_bus,
                                    do_not_queue=True)
    except dbus.exceptions.NameExistsException:
        log.info("Already running")
        return 0
    Helper(system_bus)
    log.info("Ready")
    # Runs until the login session ends (losing the session D-Bus ends
    # this program).
    GLib.MainLoop().run()
    del name
    return 0


if __name__ == "__main__":
    sys.exit(main())
