"""Unit tests for the deterministic word-search grid fill algorithm.

Run:  python examples/puzzle-gen/tests/test_grid.py
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from puzzle_gen.grid import WordSearchGrid, generate_grid  # noqa: E402


class WordPlacementTests(unittest.TestCase):
    def test_placed_words_actually_appear_in_grid(self):
        words = ["ROSE", "TULIP", "GARDEN", "SOIL", "MULCH"]
        rng = random.Random(42)
        grid = generate_grid(words, 13, rng)
        self.assertEqual(grid.unplaced, [])
        for placement in grid.placements:
            letters = "".join(grid.cells[r][c] for r, c in placement.cells())
            self.assertEqual(letters, placement.word)

    def test_all_cells_filled_no_blanks_left(self):
        rng = random.Random(1)
        grid = generate_grid(["ROSE", "TULIP"], 10, rng)
        for row in grid.cells:
            for cell in row:
                self.assertIsNotNone(cell)
                self.assertEqual(len(cell), 1)
                self.assertTrue(cell.isalpha())

    def test_placement_stays_in_bounds(self):
        rng = random.Random(7)
        grid = generate_grid(["STRAWBERRY", "HYDRANGEA", "OAK"], 11, rng)
        for placement in grid.placements:
            for r, c in placement.cells():
                self.assertTrue(0 <= r < grid.size)
                self.assertTrue(0 <= c < grid.size)

    def test_intersecting_words_agree_on_shared_letters(self):
        # ROSE and OAK both contain 'O' -- force a scenario where overlap
        # compatibility actually gets exercised by using a small grid and
        # a word list with genuine letter overlap.
        rng = random.Random(99)
        grid = generate_grid(["ROSE", "OAK", "SOIL", "MOSS"], 8, rng)
        for placement in grid.placements:
            letters = "".join(grid.cells[r][c] for r, c in placement.cells())
            self.assertEqual(letters, placement.word)

    def test_word_longer_than_grid_is_skipped_not_fatal(self):
        rng = random.Random(3)
        grid = generate_grid(["THISWORDISDEFINITELYTOOLONG", "ROSE"], 10, rng)
        self.assertIn("THISWORDISDEFINITELYTOOLONG", grid.unplaced)
        rose_placed = any(p.word == "ROSE" for p in grid.placements)
        self.assertTrue(rose_placed)

    def test_same_seed_is_byte_identical(self):
        words = ["ROSE", "TULIP", "GARDEN", "SOIL", "MULCH", "HOE", "RAKE"]
        grid_a = generate_grid(words, 13, random.Random(2026))
        grid_b = generate_grid(words, 13, random.Random(2026))
        self.assertEqual(grid_a.cells, grid_b.cells)
        self.assertEqual(
            [(p.word, p.row, p.col, p.d_row, p.d_col) for p in grid_a.placements],
            [(p.word, p.row, p.col, p.d_row, p.d_col) for p in grid_b.placements],
        )

    def test_different_seed_differs(self):
        words = ["ROSE", "TULIP", "GARDEN", "SOIL", "MULCH", "HOE", "RAKE"]
        grid_a = generate_grid(words, 13, random.Random(1))
        grid_b = generate_grid(words, 13, random.Random(2))
        self.assertNotEqual(grid_a.cells, grid_b.cells)

    def test_grid_too_small_raises(self):
        with self.assertRaises(ValueError):
            WordSearchGrid(2, random.Random(0))

    def test_solution_mask_matches_placements(self):
        rng = random.Random(5)
        grid = generate_grid(["ROSE", "TULIP", "SOIL"], 10, rng)
        mask = grid.solution_mask()
        marked = sum(1 for row in mask for cell in row if cell)
        expected = sum(len(p.word) for p in grid.placements)
        # Overlaps mean marked cells <= sum of word lengths.
        self.assertLessEqual(marked, expected)
        self.assertGreater(marked, 0)


if __name__ == "__main__":
    unittest.main()
