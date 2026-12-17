#!/usr/bin/env python3
"""
Dedicated Curses Color Palette Module:
  - Uses strictly Cyan, Yellow, Blue, and Magenta on the terminal's default background (-1).
  - Excludes black, white, grey, red, and green.
  - Applies A_BOLD on Blue so standard files remain crisp and legible on dark terminals.
"""

import curses

CP_CYAN = 1
CP_YELLOW = 2
CP_BLUE = 3
CP_MAGENTA = 4


class ThemeColors:
    def __init__(self):
        self._ready = False

    def init(self):
        if self._ready:
            return
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLUE
            curses.init_pair(CP_CYAN, curses.COLOR_CYAN, bg)
            curses.init_pair(CP_YELLOW, curses.COLOR_YELLOW, bg)
            curses.init_pair(CP_BLUE, curses.COLOR_BLUE, bg)
            curses.init_pair(CP_MAGENTA, curses.COLOR_MAGENTA, bg)
        self._ready = True

    def attr(self, pair_id: int, extra: int = 0) -> int:
        self.init()
        if curses.has_colors():
            return curses.color_pair(pair_id) | extra
        return extra

    def cyan(self, extra: int = 0) -> int:
        return self.attr(CP_CYAN, extra)

    def yellow(self, extra: int = 0) -> int:
        return self.attr(CP_YELLOW, extra)

    def blue(self, extra: int = 0) -> int:
        # A_BOLD turns dark ANSI blue into bright/light blue on modern terminals
        return self.attr(CP_BLUE, extra | curses.A_BOLD)

    def magenta(self, extra: int = 0) -> int:
        return self.attr(CP_MAGENTA, extra)

    def for_log_line(self, line: str) -> int:
        if "[FAILED]" in line or "error" in line.lower():
            return self.magenta(curses.A_BOLD)
        if "[ABORTED]" in line or "[COLLISION RENAMED]" in line:
            return self.yellow()
        if "[VERIFIED=True]" in line or "connected" in line.lower():
            return self.cyan()
        return self.blue()
