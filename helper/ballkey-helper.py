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
running. Window managers like i3 and Sway don't run login items, so
their users add it to their config instead (see the README). Only one copy runs per login: it owns the name org.ballkey.Helper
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

# Terminals each desktop comes with, by the name in XDG_CURRENT_DESKTOP
# (upper case). Tried after the user's own choice.
DESKTOP_TERMINALS = {
    "KDE": ["konsole"],
    "GNOME": ["ptyxis", "kgx", "gnome-terminal"],
    "BUDGIE": ["tilix", "gnome-terminal", "ptyxis"],
    "X-CINNAMON": ["gnome-terminal"],
    "XFCE": ["xfce4-terminal"],
    "MATE": ["mate-terminal"],
    "LXQT": ["qterminal"],
    "LXDE": ["lxterminal"],
    "COSMIC": ["cosmic-term"],
    "PANTHEON": ["io.elementary.terminal"],
    "DEEPIN": ["deepin-terminal"],
    "DDE": ["deepin-terminal"],
    # i3's own pick: it follows $TERMINAL, then a list of its own.
    "I3": ["i3-sensible-terminal"],
    "SWAY": ["foot"],
}
# The standard ways to open the user's chosen terminal, where they exist.
STANDARD_TERMINALS = [
    "xdg-terminal-exec",    # the freedesktop.org standard
    "x-terminal-emulator",  # Debian/Ubuntu's chosen terminal
]
# Any terminal at all, as a last resort.
ANY_TERMINALS = [
    "konsole", "ptyxis", "gnome-terminal", "kgx", "xfce4-terminal",
    "mate-terminal", "qterminal", "lxterminal", "cosmic-term",
    "io.elementary.terminal", "deepin-terminal", "tilix", "terminator",
    "alacritty", "kitty", "foot", "wezterm", "xterm",
]

log = logging.getLogger("ballkey-helper")


class CantOpen(Exception):
    """Nothing to open: the message tells the user what to set up."""


def home():
    return os.path.expanduser("~")


def desktops():
    """The running desktop's names, e.g. ["BUDGIE", "GNOME"]."""
    return [d for d in
            os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":") if d]


def config_dirs():
    """Where settings files are looked for: the user's own first."""
    user = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home(), ".config")
    system = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    return [user] + [d for d in system.split(":") if d]


def ini_value(relative_path, section, key):
    """A value from the first settings file (in config_dirs) that has it."""
    for folder in config_dirs():
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read(os.path.join(folder, relative_path), encoding="utf-8")
            value = parser.get(section, key, fallback="").strip()
        except (configparser.Error, UnicodeDecodeError):
            continue
        if value:
            return value
    return None


def gsettings_value(schema, key):
    """A text setting from GNOME-style settings, if that schema exists."""
    source = Gio.SettingsSchemaSource.get_default()
    found = source and source.lookup(schema, True)
    if not found or not found.has_key(key):
        return None
    return Gio.Settings.new(schema).get_string(key).strip() or None


# Where each desktop stores the terminal chosen in its settings.
TERMINAL_SETTINGS = {
    "KDE": lambda: ini_value("kdeglobals", "General", "TerminalApplication"),
    "X-CINNAMON": lambda: gsettings_value(
        "org.cinnamon.desktop.default-applications.terminal", "exec"),
    "MATE": lambda: gsettings_value("org.mate.applications-terminal", "exec"),
    "BUDGIE": lambda: gsettings_value(
        "org.gnome.desktop.default-applications.terminal", "exec"),
    "LXQT": lambda: ini_value("lxqt/session.conf", "Environment", "TERM"),
}


def as_command(text):
    """Split a command line into a list, if its program is installed."""
    if not text:
        return None
    try:
        argv = GLib.shell_parse_argv(text)[1]
    except GLib.Error:
        return None
    return argv if argv and shutil.which(argv[0]) else None


def terminal_command():
    """The command that opens a new terminal window, or None. In order:
    the terminal chosen in the desktop's settings, $TERMINAL (often set
    by window manager users), the standard ways, the desktop's own
    terminal, then any terminal installed."""
    running = desktops()
    for desktop in running:
        reader = TERMINAL_SETTINGS.get(desktop)
        command = as_command(reader() if reader else None)
        if command:
            return command
    command = as_command(os.environ.get("TERMINAL"))
    if command:
        return command
    own = [t for d in running for t in DESKTOP_TERMINALS.get(d, [])]
    for name in STANDARD_TERMINALS + own + ANY_TERMINALS:
        if shutil.which(name):
            return [name]
    return None


def spawn(argv):
    """Start a program in the home folder without waiting for it."""
    GLib.spawn_async(argv, working_directory=home(),
                     flags=GLib.SpawnFlags.SEARCH_PATH)


def open_browser():
    """Open the default web browser on its start page."""
    app = (Gio.AppInfo.get_default_for_uri_scheme("https") or
           Gio.AppInfo.get_default_for_uri_scheme("http"))
    if app:
        app.launch([], None)
        return
    # No default browser recorded: $BROWSER, if set (a list, like PATH).
    for name in os.environ.get("BROWSER", "").split(":"):
        command = as_command(name)
        if command:
            spawn(command)
            return
    raise CantOpen("No default web browser is set. Choose one in your "
                   "desktop's settings for default apps.")


def open_files():
    """Open the home folder in the default file manager."""
    app = Gio.AppInfo.get_default_for_type("inode/directory", False)
    if not app:
        raise CantOpen("No default file manager is set. Install one, or "
                       "choose one in your desktop's settings for default "
                       "apps.")
    app.launch([Gio.File.new_for_path(home())], None)


def open_terminal():
    argv = terminal_command()
    if not argv:
        raise CantOpen("No terminal app was found. Install one, or set "
                       "the TERMINAL environment variable to it.")
    spawn(argv)


OPENERS = {
    "browser": open_browser,
    "terminal": open_terminal,
    "files": open_files,
}
NAMES = {
    "browser": "a web browser",
    "terminal": "a terminal",
    "files": "the file manager",
}


class Helper:

    def __init__(self, system_bus, session_bus=None):
        self.system_bus = system_bus
        self.session_bus = session_bus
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
        except CantOpen as e:
            log.error("Couldn't open %s: %s", app, e)
            self.notify(f"BallKey couldn't open {NAMES[app]}", str(e))
        except GLib.Error as e:
            log.error("Couldn't open %s: %s", app, e.message)
            self.notify(f"BallKey couldn't open {NAMES[app]}", e.message)

    def notify(self, title, text):
        """Show a desktop notification. Without a notification service
        (e.g. a bare window manager), the log has the message."""
        if not self.session_bus:
            return
        try:
            notifications = self.session_bus.get_object(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications")
            notifications.Notify(
                "BallKey", dbus.UInt32(0), "ballkey", title, text,
                dbus.Array([], signature="s"),
                dbus.Dictionary({}, signature="sv"), -1,
                dbus_interface="org.freedesktop.Notifications",
                reply_handler=lambda *_: None,
                error_handler=lambda e: log.debug(
                    "No notification shown: %s", e))
        except dbus.DBusException as e:
            log.debug("No notification shown: %s", e)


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
    Helper(system_bus, session_bus)
    log.info("Ready")
    # Runs until the login session ends (losing the session D-Bus ends
    # this program).
    GLib.MainLoop().run()
    del name
    return 0


if __name__ == "__main__":
    sys.exit(main())
