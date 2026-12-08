# -*- coding: utf-8 -*-
"""病例讀取與評分的測試。不需要模型。

    python -m unittest discover -s amie_lite/tests -t .
"""

import hashlib
import unittest

from amie_lite import cases, score


class CasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.all = cases.load()

    def test_data_file_is_the_recorded_version(self):
        # 資料檔一旦被換掉,之前量到的數字就對不上了。
        self.assertEqual(cases.file_sha256(), cases.DATA_SHA256)

    def test_hash_ignores_line_ending_conversion(self):
        # Windows 上的 Git 可能把 LF 換成 CRLF;內容沒變,不該被當成檔案被換掉。
        with open(cases.DATA, "rb") as handle:
            raw = handle.read().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(raw).hexdigest(), cases.DATA_SHA256)
        self.assertEqual(hashlib.sha256(raw.replace(b"\n", b"\r\n").replace(b"\r\n", b"\n")).hexdigest(),
                         cases.DATA_SHA256)

    def test_counts(self):
        self.assertEqual(len(self.all), 215)
        self.assertEqual(len({c.id for c in self.all}), 215)
        self.assertEqual(sum(1 for c in self.all if c.split == cases.SPLIT_DEV), 64)
        self.assertEqual(sum(1 for c in self.all if c.split == cases.SPLIT_TEST), 151)

    def test_same_disease_written_differently_stays_on_one_side(self):
        # 這些是資料集裡實際出現、寫法不同但屬於同一個病(或同一組近親)的診斷。
        together = [
            ("Hemophilia", "Hemophilia A"),
            ("Respiratory Distress Syndrome", "Neonatal Respiratory Distress Syndrome (NRDS)"),
            ("Hirschsprung disease", "Hirschsprung’s disease"),
            ("Chickenpox", "Varicella"),
            ("MEN1", "Multiple endocrine neoplasia (MEN) 2A"),
            ("Progressive multifocal encephalopathy (PML)", "Progressive multifocal leukoencephalopathy"),
            ("Acute Hepatitis B", "Active chronic hepatitis B infection"),
            ("Schizophrenia", "Schizophreniform Disorder"),
            ("Chronic obstructive pulmonary disease (COPD)", "chronic obstructive pulmonary disease"),
            ("Crohn disease", "Crohn’s disease"),
        ]
        for a, b in together:
            self.assertEqual(cases.group_key(a), cases.group_key(b), (a, b))
            self.assertEqual(cases.split_of(a), cases.split_of(b), (a, b))

    def test_every_group_name_in_the_table_is_a_real_diagnosis(self):
        # 表裡的鍵打錯字的話,那一條就默默失效。
        keys = {cases.diagnosis_key(c.diagnosis) for c in self.all}
        for name in cases.DISEASE_GROUPS:
            self.assertIn(name, keys, name)

    def test_no_disease_group_on_both_sides(self):
        dev = {cases.group_key(c.diagnosis) for c in self.all if c.split == cases.SPLIT_DEV}
        test = {cases.group_key(c.diagnosis) for c in self.all if c.split == cases.SPLIT_TEST}
        self.assertTrue(dev and test)
        self.assertFalse(dev & test)

    def test_patient_sheet_never_names_the_diagnosis(self):
        for case in self.all:
            sheet = cases.patient_sheet(case)
            self.assertTrue(sheet.strip())
            self.assertFalse(score.mentions(sheet, case.diagnosis), case.id)
            self.assertNotIn("Correct_Diagnosis", sheet)

    def test_exam_list_points_at_real_cases(self):
        ids = {c.id for c in self.all}
        self.assertTrue(cases.EXAM_IN_SHEET <= ids)


class ParseTest(unittest.TestCase):
    def test_takes_only_numbered_lines(self):
        text = "My differential:\n1. **Myasthenia gravis**\n2) Botulism.\nBecause of the ptosis.\n- 3. Stroke"
        self.assertEqual(score.parse_ddx(text), ["Myasthenia gravis", "Botulism", "Stroke"])

    def test_common_markdown_and_separator_styles(self):
        for text in ("**1. Asthma**\n**2. COPD**", "**1.** Asthma\n**2.** COPD", "1 - Asthma\n2 - COPD",
                     "1.) Asthma\n2.) COPD", "(1) Asthma\n(2) COPD", "1\\. Asthma\n2\\. COPD", "1: Asthma\n2: COPD"):
            self.assertEqual(score.parse_ddx(text), ["Asthma", "COPD"], text)

    def test_explanation_after_the_name_is_cut(self):
        text = "1. Myasthenia gravis - fatigable weakness and ptosis\n2. Botulism: descending paralysis"
        self.assertEqual(score.parse_ddx(text), ["Myasthenia gravis", "Botulism"])
        self.assertEqual(score.parse_ddx("1. Lambert-Eaton syndrome"), ["Lambert-Eaton syndrome"])

    def test_indented_sub_items_are_not_diagnoses(self):
        text = "1. Myasthenia gravis\n   1. fatigable weakness\n   2. ptosis\n2. Botulism"
        self.assertEqual(score.parse_ddx(text), ["Myasthenia gravis", "Botulism"])

    def test_numbers_inside_names_are_kept(self):
        self.assertEqual(score.parse_ddx("1. Type 2 diabetes mellitus\n2. Multiple endocrine neoplasia type 1"),
                         ["Type 2 diabetes mellitus", "Multiple endocrine neoplasia type 1"])

    def test_drops_repeats_and_caps_at_ten(self):
        text = "\n".join(f"{i}. Disease {i % 12}" for i in range(1, 30))
        parsed = score.parse_ddx(text)
        self.assertEqual(len(parsed), score.MAX_DDX)
        self.assertEqual(len({score.normalise(p) for p in parsed}), score.MAX_DDX)

    def test_names_that_differ_only_in_brackets_are_not_merged(self):
        self.assertEqual(score.parse_ddx("1. Pneumonia (bacterial)\n2. Pneumonia (viral)"),
                         ["Pneumonia (bacterial)", "Pneumonia (viral)"])

    def test_empty(self):
        self.assertEqual(score.parse_ddx("I cannot determine a diagnosis."), [])


class LexicalTest(unittest.TestCase):
    def test_exact_after_normalising(self):
        self.assertEqual(score.lexical_rank("Myasthenia Gravis", ["Botulism", "myasthenia gravis."]), 2)
        self.assertEqual(score.lexical_rank("Crohn’s disease", ["Crohn disease"]), 1)
        self.assertEqual(score.lexical_rank("Legg-Calvé-Perthes disease (LCPD)", ["Legg-Calve-Perthes disease"]), 1)

    def test_trailing_abbreviation_counts(self):
        gold = "Chronic obstructive pulmonary disease (COPD)"
        self.assertEqual(score.lexical_rank(gold, ["COPD"]), 1)
        self.assertEqual(score.lexical_rank(gold, ["Chronic Obstructive Pulmonary Disease"]), 1)
        self.assertEqual(score.lexical_rank("Chronic obstructive pulmonary disease", ["COPD"]), None)
        # 兩邊附的縮寫相同(試跑時實際出現:資料集的拼法與模型的拼法不同)
        self.assertEqual(score.lexical_rank("Progressive multifocal encephalopathy (PML)",
                                            ["Progressive Multifocal Leukoencephalopathy (PML)"]), 1)

    def test_shared_bracket_text_does_not_make_two_diseases_equal(self):
        gold = "Multiple endocrine neoplasia (MEN) 2A"
        for wrong in ("Multiple endocrine neoplasia (MEN) type 1", "Multiple endocrine neoplasia (MEN) 2B",
                      "MEN", "Hypogonadism (men)"):
            self.assertIsNone(score.lexical_rank(gold, [wrong]), wrong)
        self.assertIsNone(score.lexical_rank("Chronic lymphocytic leukemia (CLL)", ["Small lymphocytic lymphoma (CLL)"]))
        self.assertIsNone(score.lexical_rank("Meningitis", ["Encephalitis (meningitis)"]))

    def test_broader_or_narrower_name_does_not_count(self):
        # 字面比對刻意保守:範圍不同的病名一律不算。
        self.assertIsNone(score.lexical_rank("Pneumonia", ["Community-acquired pneumonia"]))
        self.assertIsNone(score.lexical_rank("Pneumonia", ["Pneumonia (viral)"]))
        self.assertIsNone(score.lexical_rank("Diabetes insipidus", ["Diabetes"]))

    def test_synonym_does_not_count(self):
        self.assertIsNone(score.lexical_rank("Myocardial infarction", ["Heart attack"]))


class MentionsTest(unittest.TestCase):
    def test_finds_names_however_they_are_punctuated(self):
        for text in ("think of myasthenia gravis.", "Ask early (e.g. myasthenia gravis).",
                     "It might be (Myasthenia Gravis?)"):
            self.assertTrue(score.mentions(text, "Myasthenia gravis"), text)

    def test_possessive_plural_and_accent(self):
        self.assertTrue(score.mentions("questions about Parkinson's disease", "Parkinson disease"))
        self.assertTrue(score.mentions("as in Hirschsprung disease", "Hirschsprung’s disease"))
        self.assertTrue(score.mentions("separate a hemorrhoid from a fissure", "Hemorrhoids"))
        self.assertTrue(score.mentions("recurrent pneumonias in a child", "Pneumonia"))
        self.assertTrue(score.mentions("think Legg-Calve-Perthes disease", "Legg-Calvé-Perthes disease (LCPD)"))

    def test_abbreviation_only_as_an_upper_case_word(self):
        self.assertTrue(score.mentions("Ask about smoking (COPD risk).", "Chronic obstructive pulmonary disease (COPD)"))
        self.assertTrue(score.mentions("My neurologist mentioned PML.", "Progressive multifocal encephalopathy (PML)"))
        self.assertFalse(score.mentions("In men over 50 ask about urinary symptoms.",
                                        "Multiple endocrine neoplasia (MEN) 2A"))

    def test_does_not_fire_on_unrelated_text(self):
        self.assertFalse(score.mentions("Ask how long each symptom has lasted.", "Myasthenia gravis"))
        self.assertFalse(score.mentions("myasthenia alone", "Myasthenia gravis"))


class StatsTest(unittest.TestCase):
    def test_topk(self):
        ranks = [1, 3, None, 7]
        self.assertEqual(score.topk(ranks, 1), 0.25)
        self.assertEqual(score.topk(ranks, 3), 0.5)
        self.assertEqual(score.topk(ranks, 10), 0.75)

    def test_primary_k_is_one_of_the_reported_ks(self):
        self.assertIn(score.PRIMARY_K, score.KS)

    def test_wilson_stays_inside_zero_one(self):
        low, high = score.wilson(0, 20)
        self.assertEqual(low, 0.0)
        self.assertTrue(0 < high < 0.2)
        low, high = score.wilson(20, 20)
        self.assertEqual(high, 1.0)
        low, high = score.wilson(75, 150)
        self.assertAlmostEqual(low, 0.4210, places=3)
        self.assertAlmostEqual(high, 0.5790, places=3)

    def test_mcnemar_counts_only_disagreements(self):
        a = [True, True, False, False, True]
        b = [True, False, True, True, True]
        result = score.mcnemar(a, b)
        self.assertEqual((result["only_a"], result["only_b"]), (1, 2))
        self.assertEqual(result["p"], 1.0)

    def test_mcnemar_six_to_zero(self):
        result = score.mcnemar([True] * 6, [False] * 6)
        self.assertAlmostEqual(result["p"], 2 * 0.5 ** 6)

    def test_bootstrap_interval_contains_observed_difference(self):
        a = [False] * 60 + [True] * 40
        b = [False] * 40 + [True] * 60
        low, high = score.paired_bootstrap(a, b, rounds=2000)
        self.assertTrue(low <= 0.2 <= high)

    def test_grouped_bootstrap_is_wider_when_cases_come_in_clusters(self):
        # 40 個病例其實只有 4 組,每組內結果相同:把它們當成 40 個獨立病例,區間會太窄。
        a = [False] * 40
        b = [True] * 10 + [False] * 10 + [True] * 10 + [False] * 10
        groups = [i // 10 for i in range(40)]
        free = score.paired_bootstrap(a, b, rounds=2000)
        grouped = score.paired_bootstrap(a, b, groups, rounds=2000)
        self.assertGreater(grouped[1] - grouped[0], free[1] - free[0])

    def test_unequal_lengths_rejected(self):
        with self.assertRaises(ValueError):
            score.mcnemar([True], [True, False])
        with self.assertRaises(ValueError):
            score.paired_bootstrap([True], [False], groups=[1, 2])

    def test_tiny_p_is_not_printed_as_zero(self):
        self.assertEqual(score.format_p(6.1e-05), "<0.001")
        self.assertEqual(score.format_p(0.0636), "0.064")


if __name__ == "__main__":
    unittest.main()
