#!/usr/bin/env python3
"""
Dedicated TUI Animation Module:
  - Provides Braille spinner frames and stateful frame advancement
    for directory loading and active file transfers.
"""

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
IDLE_GLYPH = "●"


class SpinnerAnimator:
    def __init__(self, frames: tuple[str, ...] = SPINNER_FRAMES, idle_glyph: str = IDLE_GLYPH):
        self.frames = frames
        self.idle_glyph = idle_glyph
        self._idx = 0

    def next_frame(self) -> str:
        frame = self.frames[self._idx % len(self.frames)]
        self._idx += 1
        return frame

    def current(self, active: bool) -> str:
        return self.next_frame() if active else self.idle_glyph

    def reset(self):
        self._idx = 0
