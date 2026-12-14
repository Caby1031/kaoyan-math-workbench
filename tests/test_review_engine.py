"""复习算法与掌握状态流转单元测试（Python 标准库 unittest，无 IO）。"""

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import review_engine as engine  # noqa: E402


class TestConstants(unittest.TestCase):
    def test_interval_table(self):
        self.assertEqual(engine.REVIEW_INTERVALS, (1, 2, 4, 7, 15, 30))
        self.assertEqual(engine.MAX_STAGE, 6)

    def test_valid_results(self):
        self.assertEqual(engine.VALID_RESULTS, ("again", "hard", "good", "easy"))

    def test_mastery_statuses(self):
        self.assertEqual(engine.MASTERY_STATUSES, ("unmastered", "reviewing", "mastered"))


class TestAgain(unittest.TestCase):
    """仍不会：任何阶梯立刻重置为 0、未掌握、次日复查。"""

    def test_again_from_every_stage(self):
        base = date(2026, 12, 13)
        for stage in range(0, 7):
            for consecutive in (0, 1, 3, 9):
                with self.subTest(stage=stage, consecutive=consecutive):
                    result = engine.compute_next_review(stage, consecutive, "again", base)
                    self.assertEqual(result["new_stage"], 0)
                    self.assertEqual(result["new_consecutive"], 0)
                    self.assertEqual(result["new_status"], "unmastered")
                    self.assertEqual(result["interval_days"], 1)
                    self.assertEqual(result["next_review_date"], "2026-12-14")

    def test_again_after_mastered_resets(self):
        base = date(2026, 1, 1)
        result = engine.compute_next_review(6, 5, "again", base)
        self.assertEqual(result["new_status"], "unmastered")
        self.assertEqual(result["new_stage"], 0)
        self.assertEqual(result["next_review_date"], (base + timedelta(days=1)).isoformat())


class TestHard(unittest.TestCase):
    """模糊：阶梯不低于 1，连续正确清零，间隔减半（下限 1 天）。"""

    def test_hard_stage_and_interval(self):
        base = date(2026, 12, 13)
        expected = {
            0: (1, 1),
            1: (1, 1),
            2: (2, 1),
            3: (3, 2),
            4: (4, 3),
            5: (5, 7),
            6: (6, 15),
        }
        for stage, (want_stage, want_interval) in expected.items():
            with self.subTest(stage=stage):
                result = engine.compute_next_review(stage, 4, "hard", base)
                self.assertEqual(result["new_stage"], want_stage)
                self.assertEqual(result["interval_days"], want_interval)
                self.assertEqual(result["new_consecutive"], 0)
                self.assertEqual(result["new_status"], "reviewing")
                self.assertEqual(
                    result["next_review_date"], (base + timedelta(days=want_interval)).isoformat()
                )

    def test_hard_never_promotes_to_mastered(self):
        for stage in range(0, 7):
            result = engine.compute_next_review(stage, 9, "hard", date(2026, 5, 1))
            self.assertEqual(result["new_status"], "reviewing")


class TestGood(unittest.TestCase):
    """独立做出：阶梯 +1（封顶 6），连续正确 +1，达阈值晋升已掌握。"""

    def test_good_stage_progression_and_intervals(self):
        base = date(2026, 12, 13)
        expected = {0: (1, 1), 1: (2, 2), 2: (3, 4), 3: (4, 7), 4: (5, 15), 5: (6, 30), 6: (6, 30)}
        for stage, (want_stage, want_interval) in expected.items():
            with self.subTest(stage=stage):
                result = engine.compute_next_review(stage, 0, "good", base)
                self.assertEqual(result["new_stage"], want_stage)
                self.assertEqual(result["interval_days"], want_interval)
                self.assertEqual(result["new_consecutive"], 1)
                self.assertEqual(
                    result["next_review_date"], (base + timedelta(days=want_interval)).isoformat()
                )

    def test_good_stage_cap_at_six(self):
        result = engine.compute_next_review(6, 0, "good", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 6)
        self.assertEqual(result["interval_days"], 30)

    def test_good_three_consecutive_promotes_mastered(self):
        base = date(2026, 12, 13)
        stage, consecutive, status = 0, 0, "unmastered"
        statuses = []
        for _ in range(3):
            result = engine.compute_next_review(stage, consecutive, "good", base)
            stage = result["new_stage"]
            consecutive = result["new_consecutive"]
            status = result["new_status"]
            statuses.append(status)
        self.assertEqual(statuses, ["reviewing", "reviewing", "mastered"])
        self.assertEqual(stage, 3)
        self.assertEqual(consecutive, 3)

    def test_good_stage_four_is_mastered_even_with_low_consecutive(self):
        result = engine.compute_next_review(3, 0, "good", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 4)
        self.assertEqual(result["new_consecutive"], 1)
        self.assertEqual(result["new_status"], "mastered")

    def test_good_consecutive_threshold_at_low_stage(self):
        result = engine.compute_next_review(0, 2, "good", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 1)
        self.assertEqual(result["new_consecutive"], 3)
        self.assertEqual(result["new_status"], "mastered")


class TestEasy(unittest.TestCase):
    """秒杀：至少跳到阶梯 4，直接判定已掌握。"""

    def test_easy_stage_and_interval(self):
        base = date(2026, 12, 13)
        expected = {0: (4, 7), 1: (4, 7), 2: (4, 7), 3: (5, 15), 4: (6, 30), 5: (6, 30), 6: (6, 30)}
        for stage, (want_stage, want_interval) in expected.items():
            with self.subTest(stage=stage):
                result = engine.compute_next_review(stage, 0, "easy", base)
                self.assertEqual(result["new_stage"], want_stage)
                self.assertEqual(result["interval_days"], want_interval)
                self.assertEqual(result["new_status"], "mastered")
                self.assertEqual(result["new_consecutive"], 1)
                self.assertEqual(
                    result["next_review_date"], (base + timedelta(days=want_interval)).isoformat()
                )

    def test_easy_always_mastered(self):
        for stage in range(0, 7):
            result = engine.compute_next_review(stage, 0, "easy", date(2026, 3, 1))
            self.assertEqual(result["new_status"], "mastered")
            self.assertGreaterEqual(result["new_stage"], 4)


class TestNormalization(unittest.TestCase):
    def test_negative_stage_clamped_to_zero(self):
        result = engine.compute_next_review(-5, 0, "good", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 1)

    def test_overflow_stage_clamped_to_max(self):
        result = engine.compute_next_review(99, 0, "good", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 6)
        self.assertEqual(result["interval_days"], 30)

    def test_string_stage_accepted(self):
        result = engine.compute_next_review("3", "2", "good", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 4)
        self.assertEqual(result["new_consecutive"], 3)

    def test_negative_consecutive_clamped(self):
        result = engine.compute_next_review(0, -8, "good", date(2026, 12, 13))
        self.assertEqual(result["new_consecutive"], 1)

    def test_invalid_stage_falls_back_to_zero(self):
        result = engine.compute_next_review("abc", None, "again", date(2026, 12, 13))
        self.assertEqual(result["new_stage"], 0)


class TestInvalidResult(unittest.TestCase):
    def test_invalid_results_raise_value_error(self):
        for bad in ("bogus", "", "GOOD", "Again", None, 3):
            with self.subTest(result=bad):
                with self.assertRaises(ValueError):
                    engine.compute_next_review(0, 0, bad, date(2026, 12, 13))

    def test_error_message_is_chinese(self):
        with self.assertRaises(ValueError) as ctx:
            engine.compute_next_review(0, 0, "nope", date(2026, 12, 13))
        self.assertIn("非法", str(ctx.exception))


class TestPreview(unittest.TestCase):
    def test_preview_returns_all_four_options(self):
        base = date(2026, 12, 13)
        preview = engine.preview_review_options(2, 1, base)
        self.assertEqual(set(preview), set(engine.VALID_RESULTS))
        for result in engine.VALID_RESULTS:
            option = preview[result]
            self.assertIn("interval_days", option)
            self.assertIn("next_review_date", option)
            self.assertEqual(option, engine.compute_next_review(2, 1, result, base))

    def test_preview_intervals_match_stage_table(self):
        preview = engine.preview_review_options(0, 0, date(2026, 12, 13))
        self.assertEqual(preview["again"]["interval_days"], 1)
        self.assertEqual(preview["hard"]["interval_days"], 1)
        self.assertEqual(preview["good"]["interval_days"], 1)
        self.assertEqual(preview["easy"]["interval_days"], 7)

    def test_preview_accepts_iso_string_date(self):
        preview = engine.preview_review_options(1, 0, "2026-12-13")
        self.assertEqual(preview["good"]["next_review_date"], "2026-12-15")


class TestDefaultsAndManualStatus(unittest.TestCase):
    def test_default_next_review_immediate(self):
        self.assertEqual(engine.default_next_review_date(date(2026, 12, 13), True), "2026-12-13")

    def test_default_next_review_tomorrow(self):
        self.assertEqual(engine.default_next_review_date(date(2026, 12, 13), False), "2026-12-14")

    def test_manual_unmastered_resets(self):
        result = engine.apply_manual_mastery("unmastered", 5, 4, None, date(2026, 12, 13))
        self.assertEqual(result["review_stage"], 0)
        self.assertEqual(result["consecutive_correct"], 0)
        self.assertEqual(result["next_review_date"], "2026-12-13")

    def test_manual_reviewing_floor_stage_one(self):
        result = engine.apply_manual_mastery("reviewing", 0, 0, None, date(2026, 12, 13))
        self.assertEqual(result["review_stage"], 1)
        self.assertIsNone(result["next_review_date"])
        kept = engine.apply_manual_mastery("reviewing", 3, 2, None, date(2026, 12, 13))
        self.assertEqual(kept["review_stage"], 3)
        self.assertEqual(kept["consecutive_correct"], 2)

    def test_manual_mastered_floor_stage_four_and_fifteen_days(self):
        result = engine.apply_manual_mastery("mastered", 1, 0, None, date(2026, 12, 13))
        self.assertEqual(result["review_stage"], 4)
        self.assertEqual(result["next_review_date"], "2026-12-28")
        higher = engine.apply_manual_mastery("mastered", 6, 3, None, date(2026, 12, 13))
        self.assertEqual(higher["review_stage"], 6)

    def test_manual_explicit_date_is_preserved(self):
        for status in engine.MASTERY_STATUSES:
            with self.subTest(status=status):
                result = engine.apply_manual_mastery(status, 2, 1, "2027-01-05", date(2026, 12, 13))
                self.assertEqual(result["next_review_date"], "2027-01-05")

    def test_manual_invalid_status_raises(self):
        with self.assertRaises(ValueError):
            engine.apply_manual_mastery("unknown", 0, 0, None, date(2026, 12, 13))


class TestDateInjection(unittest.TestCase):
    def test_review_date_drives_next_date(self):
        for iso in ("2026-01-01", "2026-02-28", "2026-12-31"):
            base = date.fromisoformat(iso)
            result = engine.compute_next_review(2, 0, "good", base)
            self.assertEqual(result["next_review_date"], (base + timedelta(days=4)).isoformat())

    def test_leap_day_rollover(self):
        result = engine.compute_next_review(3, 0, "good", date(2028, 2, 28))
        self.assertEqual(result["next_review_date"], "2028-03-06")


if __name__ == "__main__":
    unittest.main(verbosity=2)
