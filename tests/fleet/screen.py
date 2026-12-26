"""What a terminal shows of the bytes written to it, as far as pf uses one: lines that wrap, and a cursor that moves
back to redraw them."""

import re

_PART = re.compile(r"\x1b\[(\d*)([A-Za-z])|(\r)|(\n)|(.)", re.DOTALL)


class Screen:
    """lines: every line so far, also those a real terminal has scrolled away."""

    def __init__(self, columns):
        self.columns, self.lines, self.row, self.column = columns, [""], 0, 0

    def feed(self, text):
        for number, command, back, newline, char in _PART.findall(text):
            if command == "A":
                self.row = max(self.row - int(number or 1), 0)
            elif command == "K" and number == "2":
                self.lines[self.row] = ""
            elif command:
                # Not J, which erases downwards: tmux may keep a copy of what it erases.
                assert command == "m", f"unknown terminal command {command}"
            elif back:
                self.column = 0
            elif newline:
                self._down()
            elif char:
                if self.column == self.columns:
                    self._down()
                line = self.lines[self.row].ljust(self.column)
                self.lines[self.row] = line[: self.column] + char + line[self.column + 1 :]
                self.column += 1

    def _down(self):
        self.row, self.column = self.row + 1, 0
        if self.row == len(self.lines):
            self.lines.append("")

    def resize(self, columns):
        """Narrower lines wrap again, as in the terminals people use."""
        lines, self.columns = [], columns
        for number, line in enumerate(self.lines):
            if number == self.row:
                self.row = len(lines)
            lines += [line[i : i + columns] for i in range(0, max(len(line), 1), columns)]
        self.lines = lines

    def text(self):
        return "\n".join(line.rstrip() for line in self.lines).rstrip()
