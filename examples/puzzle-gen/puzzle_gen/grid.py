"""Deterministic word-search grid fill algorithm.

Given a word list and a grid size, places every word that can fit along one
of the 8 compass directions (forward and backward, straight and diagonal),
then fills the remaining cells with random letters. All randomness is drawn
from a caller-supplied random.Random instance, so the whole process is
reproducible given the same seed and the same call sequence.

Placement is exhaustive-random rather than retry-random: for each word we
enumerate every in-bounds (row, col, direction) candidate, shuffle that list
with the caller's RNG, and take the first candidate whose cells are
compatible with letters already placed (an overlap is fine as long as the
letters agree). That guarantees a word is placed whenever *any* valid slot
exists, instead of occasionally missing a word just because random sampling
got unlucky within a retry budget.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# (delta_row, delta_col) for all 8 directions a word can run in.
DIRECTIONS: tuple[tuple[int, int], ...] = (
    (0, 1), (0, -1),
    (1, 0), (-1, 0),
    (1, 1), (1, -1),
    (-1, 1), (-1, -1),
)


@dataclass(frozen=True)
class Placement:
    """Where one word ended up in the grid."""

    word: str
    row: int
    col: int
    d_row: int
    d_col: int

    def cells(self) -> list[tuple[int, int]]:
        return [
            (self.row + i * self.d_row, self.col + i * self.d_col)
            for i in range(len(self.word))
        ]


class WordSearchGrid:
    """A single word-search puzzle grid under construction."""

    def __init__(self, size: int, rng: random.Random):
        if size < 3:
            raise ValueError("grid size must be at least 3")
        self.size = size
        self.rng = rng
        self.cells: list[list[str | None]] = [[None] * size for _ in range(size)]
        self.placements: list[Placement] = []
        self.unplaced: list[str] = []

    def _candidates(self, word: str) -> list[tuple[int, int, int, int]]:
        n = len(word)
        size = self.size
        out: list[tuple[int, int, int, int]] = []
        for d_row, d_col in DIRECTIONS:
            for row in range(size):
                end_row = row + (n - 1) * d_row
                if not (0 <= end_row < size):
                    continue
                for col in range(size):
                    end_col = col + (n - 1) * d_col
                    if 0 <= end_col < size:
                        out.append((row, col, d_row, d_col))
        return out

    def _fits(self, word: str, row: int, col: int, d_row: int, d_col: int) -> bool:
        for i, ch in enumerate(word):
            existing = self.cells[row + i * d_row][col + i * d_col]
            if existing is not None and existing != ch:
                return False
        return True

    def place_word(self, word: str) -> bool:
        """Try to place ``word``. Returns True if placed, False if it had to
        be skipped (recorded in ``self.unplaced``)."""
        word = word.upper()
        if len(word) > self.size:
            self.unplaced.append(word)
            return False
        candidates = self._candidates(word)
        self.rng.shuffle(candidates)
        for row, col, d_row, d_col in candidates:
            if self._fits(word, row, col, d_row, d_col):
                for i, ch in enumerate(word):
                    self.cells[row + i * d_row][col + i * d_col] = ch
                self.placements.append(Placement(word, row, col, d_row, d_col))
                return True
        self.unplaced.append(word)
        return False

    def fill_blanks(self) -> None:
        for r in range(self.size):
            for c in range(self.size):
                if self.cells[r][c] is None:
                    self.cells[r][c] = self.rng.choice(ALPHABET)

    def solution_mask(self) -> list[list[bool]]:
        """True for every cell that is part of some placed word."""
        mask = [[False] * self.size for _ in range(self.size)]
        for placement in self.placements:
            for r, c in placement.cells():
                mask[r][c] = True
        return mask


def generate_grid(words: list[str], size: int, rng: random.Random) -> WordSearchGrid:
    """Build one filled word-search grid for ``words``.

    Words are attempted longest-first (ties broken alphabetically, both
    deterministic) since long words are the hardest to place and should get
    first pick of the grid while it is still empty.
    """
    grid = WordSearchGrid(size, rng)
    for word in sorted(words, key=lambda w: (-len(w), w)):
        grid.place_word(word)
    grid.fill_blanks()
    return grid
