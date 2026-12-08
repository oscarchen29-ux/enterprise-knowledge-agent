# -*- coding: utf-8 -*-
"""問診流程、自我對弈、執行程式、診斷比對與報表的測試。全部用假模型,不需要連線。

最重要的一組是「誰看得到什麼」:只要正確診斷流到醫師那一側,量出來的正確率就沒有意義,
而且程式不會報錯。所以這裡把每一次呼叫模型時送出去的文字都檢查一遍。

    python -m unittest discover -s amie_lite/tests -t .
"""

import csv
import json
import os
import tempfile
import unittest

from amie_lite import cases as C
from amie_lite import dialogue as D
from amie_lite import judge as J
from amie_lite import llm as L
from amie_lite import prompts, report, run, score, selfplay as S
from amie_lite.fake import make_fake, scripted

ALL = C.load()
CASE = ALL[0]   # Myasthenia gravis;檢驗結果裡有 Acetylcholine 受體抗體
TEST_CASES = C.load(split=C.SPLIT_TEST)
DEV_CASES = C.load(split=C.SPLIT_DEV)

DOCTOR_SIDE = (L.ROLE_DOCTOR, L.ROLE_ANALYSE, L.ROLE_DRAFT, L.ROLE_REFINE, L.ROLE_MODERATOR, L.ROLE_DDX)


def sent_text(call: dict) -> str:
    return call["system"] + "\n" + "\n".join(m["content"] for m in call["messages"])


class TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def path(self, name):
        return os.path.join(self.dir.name, name)

    def approve(self, lessons_path):
        with open(lessons_path, encoding="utf-8") as handle:
            saved = json.load(handle)
        saved["approved"] = True
        with open(lessons_path, "w", encoding="utf-8") as handle:
            json.dump(saved, handle)
        return saved


class WhoSeesWhatTest(unittest.TestCase):
    def test_patient_sees_only_the_patient_block(self):
        llm = make_fake()
        D.consult(llm, CASE, D.DoctorConfig())
        patient_calls = [c for c in llm.calls if c["role"] == L.ROLE_PATIENT]
        self.assertTrue(patient_calls)
        for call in patient_calls:
            text = sent_text(call)
            self.assertIn("35-year-old female", text)
            self.assertNotIn("myasthenia", text.lower())
            self.assertNotIn("Acetylcholine", text)           # 檢驗結果欄
            self.assertNotIn("ptosis", text.lower())          # 理學檢查欄
            self.assertNotIn("Correct_Diagnosis", text)

    def test_doctor_side_never_sees_the_case_file_or_the_diagnosis(self):
        for mode in D.MODES:
            for case in ALL[:25]:
                llm = make_fake()
                result = D.consult(llm, case, D.DoctorConfig(mode=mode))
                D.elicit_ddx(llm, result.turns)
                for call in llm.calls:
                    if call["role"] in DOCTOR_SIDE:
                        text = sent_text(call)
                        self.assertNotIn("YOUR INFORMATION", text, (case.id, call["role"]))
                        self.assertFalse(score.mentions(text, case.diagnosis), (case.id, call["role"]))

    def test_doctor_knows_nothing_before_the_patient_speaks(self):
        llm = make_fake()
        D.consult(llm, CASE, D.DoctorConfig())
        first = next(c for c in llm.calls if c["role"] == L.ROLE_DOCTOR)
        self.assertNotIn(CASE.objective, sent_text(first))

    def test_patient_never_sees_the_doctors_private_notes(self):
        llm = make_fake()
        D.consult(llm, CASE, D.DoctorConfig(mode=D.MODE_COT))
        for call in llm.calls:
            if call["role"] in (L.ROLE_PATIENT, L.ROLE_MODERATOR, L.ROLE_DDX):
                self.assertNotIn("PATIENT SUMMARY", sent_text(call))


class ConsultTest(unittest.TestCase):
    def test_doctor_opens_with_the_fixed_line_and_patient_answers(self):
        result = D.consult(make_fake(), CASE, D.DoctorConfig())
        self.assertEqual((result.turns[0].speaker, result.turns[0].text), (D.DOCTOR, prompts.OPENING))
        self.assertEqual(result.turns[1].speaker, D.PATIENT)
        speakers = [t.speaker for t in result.turns]
        self.assertTrue(all(a != b for a, b in zip(speakers, speakers[1:])), "雙方必須輪流說話")

    def test_plain_uses_one_call_per_turn_and_cot_uses_three(self):
        plain, cot = make_fake(), make_fake()
        a = D.consult(plain, CASE, D.DoctorConfig(mode=D.MODE_PLAIN))
        b = D.consult(cot, CASE, D.DoctorConfig(mode=D.MODE_COT))
        self.assertEqual(plain.usage()[L.ROLE_DOCTOR]["calls"], a.doctor_turns)
        for role in (L.ROLE_ANALYSE, L.ROLE_DRAFT, L.ROLE_REFINE):
            self.assertEqual(cot.usage()[role]["calls"], b.doctor_turns)
        self.assertNotIn(L.ROLE_DOCTOR, cot.usage())

    def test_cot_sends_only_the_refined_text_and_keeps_the_notes(self):
        def handler(role, system, messages):
            if role == L.ROLE_ANALYSE:
                return "1. PATIENT SUMMARY: secret working note"
            if role == L.ROLE_DRAFT:
                return "DRAFT TEXT?"
            if role == L.ROLE_REFINE:
                assert "secret working note" in messages[0]["content"]
                assert "DRAFT TEXT?" in messages[0]["content"]
                return "REFINED TEXT?"
            return scripted()(role, system, messages)

        result = D.consult(L.FakeLLM(handler), CASE, D.DoctorConfig(mode=D.MODE_COT), max_turns=2)
        doctor = [t for t in result.turns if t.speaker == D.DOCTOR][1]
        self.assertEqual(doctor.text, "REFINED TEXT?")
        self.assertEqual(doctor.notes, {"analysis": "1. PATIENT SUMMARY: secret working note",
                                        "draft": "DRAFT TEXT?"})
        self.assertNotIn("secret", D.render(result.turns))

    def test_turn_limit_and_final_message_notice(self):
        # 這個醫師到最後一則還在發問、不道別,所以對話只會因為達到上限而停。
        def handler(role, system, messages):
            if role == L.ROLE_DOCTOR:
                return "And anything else?"
            if role == L.ROLE_PATIENT:
                return "Sometimes it gets worse at night."
            return scripted()(role, system, messages)

        llm = L.FakeLLM(handler)
        result = D.consult(llm, CASE, D.DoctorConfig(), max_turns=3)
        self.assertEqual((result.doctor_turns, result.ended_by), (3, "limit"))
        self.assertNotIn(L.ROLE_MODERATOR, llm.usage())
        doctor_calls = [c for c in llm.calls if c["role"] == L.ROLE_DOCTOR]
        self.assertIn("You have sent 0 of at most 3", doctor_calls[0]["system"])
        self.assertNotIn("final message", doctor_calls[1]["system"])
        self.assertIn("final message", doctor_calls[2]["system"])
        self.assertEqual(result.turns[-1].speaker, D.PATIENT)

    def test_moderator_is_not_asked_during_history_taking(self):
        llm = make_fake(questions=3)
        result = D.consult(llm, CASE, D.DoctorConfig())
        self.assertEqual(result.ended_by, "moderator")
        self.assertEqual(llm.usage()[L.ROLE_MODERATOR]["calls"], 1)

    def test_moderator_is_asked_when_the_patient_signals_the_end_without_saying_bye(self):
        # 醫師用問句收尾、病人說沒問題了但沒道別:AMIE 的規則下這時已經結束。
        turns = [D.Turn(D.DOCTOR, "This is most likely X. Rest and a referral. Do you have any other questions?"),
                 D.Turn(D.PATIENT, "No, that is all clear. Thank you, doctor.")]
        self.assertTrue(D.may_have_ended(turns))
        self.assertTrue(D.has_ended(L.FakeLLM(lambda *a: "Yes"), turns))
        self.assertFalse(D.may_have_ended([D.Turn(D.DOCTOR, "How long has it lasted?"),
                                           D.Turn(D.PATIENT, "About a week.")]))

    def test_moderator_answer_parsing(self):
        turns = [D.Turn(D.DOCTOR, "Take care."), D.Turn(D.PATIENT, "Bye.")]
        for answer, expected in (("Yes.", True), ("**Yes**", True), ("Answer: Yes", True), ("Yes, it has.", True),
                                 ("No", False), ("Not yet", False), ("Yesterday", False), ("no. Yes maybe", False)):
            llm = L.FakeLLM(lambda role, system, messages, a=answer: a)
            self.assertEqual(D.has_ended(llm, turns), expected, answer)

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ValueError):
            D.doctor_reply(make_fake(), D.DoctorConfig(mode="magic"), [D.Turn(D.DOCTOR, "Hi?")], 0, 5)


class CleanTest(unittest.TestCase):
    def test_strips_own_label(self):
        self.assertEqual(D.clean("Doctor: How long?", D.DOCTOR), "How long?")
        self.assertEqual(D.clean("**Patient:** About a week.", D.PATIENT), "About a week.")

    def test_cuts_off_when_the_model_writes_the_other_side_too(self):
        self.assertEqual(D.clean("How long has it lasted?\nPatient: A week.\nDoctor: I see.", D.DOCTOR),
                         "How long has it lasted?")
        self.assertEqual(D.clean("Any cough? Patient: Yes. Doctor: ok", D.DOCTOR), "Any cough?")

    def test_takes_own_part_when_the_model_first_speaks_for_the_other_side(self):
        # 病人代理先替醫師編了一個問題再回答:要留的是病人自己的話,不是那個編出來的問題。
        self.assertEqual(D.clean("Doctor: Any fever?\nPatient: No fever at all.", D.PATIENT), "No fever at all.")

    def test_a_long_run_of_blank_lines_is_fast(self):
        import time
        started = time.perf_counter()
        text = D.clean("Here is my answer." + " \n" * 3000 + "It started last week.", D.PATIENT)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertEqual(text, "Here is my answer. It started last week.")

    def test_collapses_newlines_and_never_returns_empty(self):
        self.assertEqual(D.clean("First line.\n\nSecond line.", D.DOCTOR), "First line. Second line.")
        self.assertEqual(D.clean("Doctor:", D.DOCTOR), "Doctor:")
        self.assertEqual(D.clean("My doctor: said rest", D.PATIENT), "My doctor: said rest")


class DdxTest(unittest.TestCase):
    def test_same_prompt_whatever_the_doctor_config(self):
        llm = make_fake()
        cfg = D.DoctorConfig(mode=D.MODE_COT, lessons=("Ask about onset.",), previous="Doctor: x", feedback="Do better.")
        result = D.consult(llm, CASE, cfg, max_turns=2)
        D.elicit_ddx(llm, result.turns)
        ddx_call = next(c for c in llm.calls if c["role"] == L.ROLE_DDX)
        self.assertEqual(ddx_call["system"], prompts.DDX_SYSTEM)
        self.assertNotIn("Ask about onset.", sent_text(ddx_call))
        self.assertNotIn("Do better.", sent_text(ddx_call))

    def test_keeps_the_short_list_when_the_retry_fails(self):
        answers = iter(["1. Asthma"])

        def handler(role, system, messages):
            return next(answers, "")

        items, raw = D.elicit_ddx(L.FakeLLM(handler), [D.Turn(D.DOCTOR, "Hi?"), D.Turn(D.PATIENT, "Cough.")])
        self.assertEqual(items, ["Asthma"])

    def test_trimmed_replies_are_marked(self):
        def handler(role, system, messages):
            if role == L.ROLE_PATIENT:
                return "It hurts.\nDoctor: How long has it hurt and where exactly?\nPatient: A week."
            return scripted()(role, system, messages)

        result = D.consult(L.FakeLLM(handler), CASE, D.DoctorConfig(), max_turns=2)
        patient = result.turns[1]
        self.assertEqual(patient.text, "It hurts.")
        self.assertTrue(patient.notes.get("trimmed"))
        self.assertFalse(result.turns[0].notes.get("trimmed"))

    def test_retries_once_when_the_list_cannot_be_read(self):
        answers = iter(["I am not sure.", "1. Asthma\n2. COPD\n3. Pneumonia"])
        llm = L.FakeLLM(lambda role, system, messages: next(answers))
        items, raw = D.elicit_ddx(llm, [D.Turn(D.DOCTOR, "Hi?"), D.Turn(D.PATIENT, "Cough.")])
        self.assertEqual(items, ["Asthma", "COPD", "Pneumonia"])
        self.assertEqual(len(llm.calls), 2)
        self.assertIn("could not be read", llm.calls[1]["messages"][0]["content"])


class LlmTest(unittest.TestCase):
    def test_empty_reply_is_retried_with_a_different_seed(self):
        class Provider:
            num_ctx = 1000

            def __init__(self):
                self.options = {"temperature": 0.0, "seed": 7}
                self.seeds = []

            def generate(self, messages, tools=None):
                self.seeds.append(self.options["seed"])
                return {"content": "" if len(self.seeds) == 1 else "hello", "prompt_tokens": 950}

        provider = Provider()
        llm = L.LLM(provider)
        self.assertEqual(llm.ask(L.ROLE_DOCTOR, "sys", [{"role": "user", "content": "x"}]), "hello")
        self.assertEqual(provider.seeds, [7, 8])
        self.assertEqual(provider.options, {"temperature": 0.0, "seed": 7})   # 試完改回來
        self.assertEqual([c["retried"] for c in llm.calls], [False, True])
        self.assertEqual(llm.near_limit_count(), 2)            # 950 >= 1000 的九成

    def test_retry_raises_temperature_and_restores_it_even_on_error(self):
        class Flaky:
            def __init__(self):
                self.options = {"temperature": 0.0, "seed": 3}
                self.seen = []

            def generate(self, messages, tools=None):
                self.seen.append(dict(self.options))
                if len(self.seen) == 1:
                    return {"content": ""}
                raise ConnectionError("down")

        provider = Flaky()
        with self.assertRaises(ConnectionError):
            L.LLM(provider).ask(L.ROLE_DOCTOR, "sys", [])
        self.assertEqual(provider.seen[1]["temperature"], L.RETRY_TEMPERATURE)
        self.assertEqual(provider.options, {"temperature": 0.0, "seed": 3})

    def test_read_choice(self):
        self.assertTrue(L.read_choice("Answer: Yes", ("yes",), ("no",)))
        self.assertFalse(L.read_choice("No, not yet. Yes or no: no", ("yes",), ("no",)))
        self.assertIsNone(L.read_choice("Unclear.", ("yes",), ("no",)))

    def test_gives_up_after_repeated_empty_replies(self):
        class Silent:
            options = {"seed": 0}

            def generate(self, messages, tools=None):
                return {"content": "   "}

        with self.assertRaises(L.EmptyReply):
            L.LLM(Silent()).ask(L.ROLE_DOCTOR, "sys", [])


class SelfPlayTest(unittest.TestCase):
    def test_critic_sees_the_truth_only_when_told_to(self):
        turns = [D.Turn(D.DOCTOR, "Hi?"), D.Turn(D.PATIENT, "Double vision.")]
        seeing, blind = make_fake(), make_fake()
        S.critique(seeing, CASE, turns, sees_truth=True)
        S.critique(blind, CASE, turns, sees_truth=False)
        self.assertIn("Myasthenia gravis", seeing.calls[0]["system"])
        self.assertNotIn("Myasthenia", blind.calls[0]["system"])
        self.assertIn("towards the most likely diagnosis", blind.calls[0]["system"])

    def test_replay_gives_the_doctor_the_feedback_and_the_earlier_talk(self):
        llm = make_fake()
        cfg = D.DoctorConfig(mode=D.MODE_PLAIN)
        first = D.consult(llm, CASE, cfg, max_turns=3)
        mark = len(llm.calls)
        second = S.replay(llm, CASE, cfg, first, "ASK ABOUT FATIGUE", max_turns=3)
        doctor_calls = [c for c in llm.calls[mark:] if c["role"] == L.ROLE_DOCTOR]
        self.assertTrue(doctor_calls)
        for call in doctor_calls:
            self.assertIn("ASK ABOUT FATIGUE", call["system"])
            self.assertIn(D.render(first.turns), call["system"])
        # 重來是「從頭開始」:新的對話裡不帶上一輪的內容。
        self.assertEqual(second.turns[0].text, prompts.OPENING)
        for call in llm.calls[mark:]:
            if call["role"] == L.ROLE_PATIENT:
                self.assertNotIn("ASK ABOUT FATIGUE", sent_text(call))

    def test_lessons_reach_the_doctor(self):
        llm = make_fake()
        D.consult(llm, CASE, D.DoctorConfig(lessons=("Ask about onset first.",)), max_turns=2)
        doctor = next(c for c in llm.calls if c["role"] == L.ROLE_DOCTOR)
        self.assertIn("- Ask about onset first.", doctor["system"])

    def test_distil_batches_then_merges(self):
        llm = make_fake()
        lessons = S.distil(llm, [f"feedback {i}" for i in range(25)], limit=10, batch=10)
        self.assertEqual(len(llm.calls), 4)   # 三批加一次合併
        self.assertEqual(lessons, ["Ask how long each symptom has been present.", "Ask one question at a time."])
        self.assertEqual(S.distil(make_fake(), []), [])

    def test_merge_step_is_told_what_it_is_merging(self):
        llm = make_fake()
        S.distil(llm, [f"feedback {i}" for i in range(25)], limit=10, batch=10)
        merge = llm.calls[-1]["system"]
        self.assertIn("3 lists of lessons", merge)
        self.assertIn("25 consultations in total", merge)

    def test_distil_does_not_ask_the_model_to_summarise_nothing(self):
        llm = L.FakeLLM(lambda role, system, messages: "I cannot comply.")
        self.assertEqual(S.distil(llm, [f"feedback {i}" for i in range(25)], batch=10), [])
        self.assertEqual(len(llm.calls), 3)   # 三批都讀不出心得,就不做合併那一次

    def test_lessons_that_name_a_diagnosis_are_dropped(self):
        keep = ["Ask about what makes symptoms better or worse.",
                "In men over 50 ask about urinary symptoms.",
                "Ask parents what they consider normal for the child."]
        leak = ["In a young woman with double vision think of myasthenia gravis.",
                "Ask about fatigable weakness early (e.g. myasthenia gravis).",
                "When a boy has an affected maternal uncle, ask about bleeding (hemophilia A).",
                "Rigidity after a new antipsychotic deserves questions about Parkinson's disease.",
                "Always consider COPD in smokers."]
        kept, removed = S.drop_leaky(keep + leak, ALL)
        self.assertEqual(kept, keep)
        self.assertEqual([r["lesson"] for r in removed], leak)
        self.assertIn("Myasthenia gravis", removed[0]["names"])

    def test_parse_lessons(self):
        self.assertEqual(S.parse_lessons("Here:\n- One.\n* **Two.**\n3. Three.\nnot a lesson"),
                         ["One.", "Two.", "Three."])


class RunTest(TempDir):
    def test_consult_writes_meta_then_one_record_per_case_and_resumes(self):
        out = self.path("a.jsonl")
        run.main(["--dry-run", "consult", "--doctor", "plain", "--limit", "3", "--out", out])
        records = run.read_records(out)
        self.assertEqual([r["type"] for r in records], ["meta", "case", "case", "case"])
        self.assertTrue(all(r["split"] == C.SPLIT_TEST for r in records[1:]))
        self.assertEqual(len(records[1]["ddx"]), 10)
        self.assertIn(L.ROLE_PATIENT, records[1]["usage"])
        run.main(["--dry-run", "consult", "--doctor", "plain", "--limit", "5", "--out", out])
        ids = [r["case_id"] for r in run.read_records(out)[1:]]
        self.assertEqual(len(ids), 5)
        self.assertEqual(len(set(ids)), 5)

    def test_dry_run_flag_works_after_the_command_too(self):
        out = self.path("a.jsonl")
        run.main(["consult", "--limit", "1", "--out", out, "--dry-run"])
        self.assertEqual(run.read_records(out)[0]["model"], {"model": "fake"})

    def test_refuses_to_mix_settings_in_one_file(self):
        out = self.path("a.jsonl")
        run.main(["--dry-run", "consult", "--doctor", "plain", "--limit", "1", "--out", out])
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--doctor", "cot", "--limit", "1", "--out", out])

    def test_a_half_written_last_line_is_dropped_and_the_case_is_rerun(self):
        out = self.path("a.jsonl")
        run.main(["--dry-run", "consult", "--limit", "2", "--out", out])
        with open(out, "rb") as handle:
            data = handle.read()
        with open(out, "wb") as handle:
            handle.write(data[:-200])           # 模擬寫到一半被中斷
        self.assertEqual(len(run.read_records(out)), 2)       # meta 加一個完整的病例
        run.main(["--dry-run", "consult", "--limit", "2", "--out", out])
        records = run.read_records(out)
        self.assertEqual([r["type"] for r in records], ["meta", "case", "case"])
        self.assertEqual(len({r["case_id"] for r in records[1:]}), 2)

    def test_a_cut_inside_a_chinese_character_is_handled_like_any_broken_line(self):
        out = self.path("a.jsonl")
        run.main(["--dry-run", "consult", "--limit", "1", "--out", out])
        with open(out, "ab") as handle:
            handle.write('{"type": "error", "case_id": "ac-001", "error": "連線'.encode("utf-8")[:-1])
        self.assertEqual(len(run.read_records(out)), 2)
        run.main(["--dry-run", "consult", "--limit", "2", "--out", out])
        self.assertEqual([r["type"] for r in run.read_records(out)], ["meta", "case", "case"])

    def test_a_broken_line_in_the_middle_stops_without_deleting_anything(self):
        out = self.path("a.jsonl")
        run.main(["--dry-run", "consult", "--limit", "2", "--out", out])
        with open(out, encoding="utf-8") as handle:
            lines = handle.readlines()
        lines.insert(2, '{"type": "case", "case_id"\n')
        with open(out, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--limit", "3", "--out", out])
        with open(out, encoding="utf-8") as handle:
            self.assertEqual(handle.readlines(), lines)

    def test_another_kind_of_file_given_as_out_is_left_alone(self):
        for content in ('{\n  "lessons": ["a"]\n}\n', "id,gold\n1,x\n", "# notes\n"):
            path = self.path("not_a_run_file.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
            with self.assertRaises(SystemExit):
                run.main(["--dry-run", "consult", "--limit", "1", "--out", path])
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), content)

    def test_selfplay_then_lessons_then_consult_with_lessons(self):
        play, lessons, out = self.path("play.jsonl"), self.path("sub/lessons.json"), self.path("b.jsonl")
        run.main(["--dry-run", "selfplay", "--doctor", "plain", "--limit", "2", "--out", play])
        records = run.read_records(play)
        self.assertTrue(records[0]["config"]["critic_sees_truth"])
        self.assertTrue(all(r["split"] == C.SPLIT_DEV for r in records[1:]))
        record = records[1]
        self.assertTrue({"first", "feedback", "second"} <= set(record))
        # 第一次與重來各記各的用量;評論者那一次只算在整筆紀錄上。
        self.assertNotIn(L.ROLE_CRITIC, record["first"]["usage"])
        self.assertNotIn(L.ROLE_CRITIC, record["second"]["usage"])
        self.assertEqual(record["usage"][L.ROLE_CRITIC]["calls"], 1)
        self.assertEqual(record["first"]["usage"][L.ROLE_DDX]["calls"], 1)

        run.main(["--dry-run", "lessons", "--from", play, "--out", lessons])
        with open(lessons, encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertEqual((saved["n_feedback"], saved["approved"]), (2, False))
        self.assertEqual(len(saved["case_ids"]), 2)
        # 還沒有人確認過:不能用。
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--lessons", lessons, "--limit", "1", "--out", out])
        self.assertFalse(os.path.exists(out))
        saved = self.approve(lessons)
        run.main(["--dry-run", "consult", "--lessons", lessons, "--limit", "1", "--out", out])
        meta = run.read_records(out)[0]
        self.assertEqual(meta["config"]["lessons"], saved["lessons"])
        self.assertTrue(meta["config"]["lessons_sha256"])

    def write_lessons(self, lessons, approved=True, case_ids=None, data_sha256=C.DATA_SHA256, bom=False):
        path = self.path("hand.json")
        payload = {"lessons": lessons, "approved": approved, "data_sha256": data_sha256,
                   "case_ids": case_ids if case_ids is not None else [c.id for c in DEV_CASES[:3]]}
        with open(path, "w", encoding="utf-8-sig" if bom else "utf-8") as handle:
            json.dump(payload, handle)
        return path

    def consult_with(self, path, *extra):
        out = self.path("c.jsonl")
        run.main(["--dry-run", "consult", "--lessons", path, "--limit", "1", "--out", out, *extra])
        return run.read_records(out)[0]

    def test_lessons_must_come_from_dev_cases_of_this_data_file(self):
        good = self.write_lessons(["Ask about onset."])
        self.assertEqual(self.consult_with(good)["config"]["lessons"], ["Ask about onset."])
        for bad in (self.write_lessons(["Ask about onset."], case_ids=[TEST_CASES[0].id]),
                    self.write_lessons(["Ask about onset."], case_ids=[]),
                    self.write_lessons(["Ask about onset."], data_sha256="something else")):
            with self.assertRaises(SystemExit):
                self.consult_with(bad)

    def test_lessons_file_shape_is_checked(self):
        for bad in (["", " "], ["Ask about onset.", "  "], "Ask about onset."):
            with self.assertRaises(SystemExit):
                self.consult_with(self.write_lessons(bad))
        path = self.path("broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"lessons": ["a"], "approved": true,,}')
        with self.assertRaises(SystemExit):
            self.consult_with(path)

    def test_lessons_file_saved_with_a_bom_is_accepted(self):
        # 用記事本或 PowerShell 手動改 "approved" 之後,檔案常會帶 BOM。
        self.assertTrue(self.consult_with(self.write_lessons(["Ask about onset."], bom=True)))

    def test_lessons_cannot_be_used_on_the_cases_they_came_from(self):
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--lessons", self.write_lessons(["Ask about onset."]),
                      "--split", "dev", "--out", self.path("c.jsonl")])

    def test_empty_lessons_file_is_an_error_not_a_silent_baseline(self):
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--lessons", self.write_lessons([]), "--out", self.path("c.jsonl")])
        # 連 --split dev 的檢查也不能因為清單是空的就略過
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--lessons", self.write_lessons([]), "--split", "dev",
                      "--out", self.path("c.jsonl")])

    def test_approved_lessons_are_still_screened_for_diagnosis_names(self):
        path = self.write_lessons(["Ask about bleeding in boys (hemophilia A)."])
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "consult", "--lessons", path, "--out", self.path("c.jsonl")])

    def test_lessons_command_writes_nothing_when_no_lesson_survives(self):
        play, out = self.path("play.jsonl"), self.path("l.json")
        run.main(["--dry-run", "selfplay", "--doctor", "plain", "--limit", "1", "--out", play])
        llm = L.FakeLLM(lambda role, system, messages: "Lesson one: ask about onset.")
        args = run.build_parser().parse_args(["lessons", "--from", play, "--out", out])
        with self.assertRaises(SystemExit):
            run.cmd_lessons(args, llm)
        self.assertFalse(os.path.exists(out))

    def test_lessons_refuse_feedback_from_test_cases_whatever_the_record_says(self):
        play = self.path("play.jsonl")
        test_case = TEST_CASES[0]
        with open(play, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "meta"}) + "\n")
            handle.write(json.dumps({"type": "selfplay", "case_id": test_case.id, "split": C.SPLIT_DEV,
                                     "gold": test_case.diagnosis, "feedback": "x"}) + "\n")
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "lessons", "--from", play, "--out", self.path("l.json")])
        # 紀錄裡的 gold 換成開發用的診斷也騙不過:依病例編號查病例檔
        with open(play, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "meta"}) + "\n")
            handle.write(json.dumps({"type": "selfplay", "case_id": test_case.id, "split": C.SPLIT_DEV,
                                     "gold": DEV_CASES[0].diagnosis, "feedback": "x"}) + "\n")
        with self.assertRaises(SystemExit):
            run.main(["--dry-run", "lessons", "--from", play, "--out", self.path("l.json")])

    def test_one_failing_case_does_not_stop_the_batch_and_keeps_its_gold(self):
        todo = TEST_CASES[:3]
        out = self.path("d.jsonl")

        def work(case):
            if case.id == todo[1].id:
                raise L.EmptyReply("boom")
            return {"type": "case"}

        run._loop(make_fake(), todo, set(), out, work)
        records = run.read_records(out)
        self.assertEqual([(r["type"], r["case_id"]) for r in records],
                         [("case", todo[0].id), ("error", todo[1].id), ("case", todo[2].id)])
        self.assertEqual(records[1]["gold"], todo[1].diagnosis)

    def test_a_lost_connection_waits_and_retries_the_same_case_instead_of_failing_it(self):
        class Provider:
            base_url = "http://127.0.0.1:9"
            options = {}

        llm = make_fake()
        llm.provider = Provider()
        todo = TEST_CASES[:2]
        out = self.path("d.jsonl")
        attempts = []

        def work(case):
            attempts.append(case.id)
            if len(attempts) == 1:
                raise ConnectionResetError("tunnel dropped")
            return {"type": "case"}

        waits = []
        original = run.wait_for_server
        run.wait_for_server = lambda llm: waits.append(1)
        try:
            run._loop(llm, todo, set(), out, work)
        finally:
            run.wait_for_server = original
        self.assertEqual(waits, [1])
        self.assertEqual(attempts, [todo[0].id, todo[0].id, todo[1].id])
        self.assertEqual([r["type"] for r in run.read_records(out)], ["case", "case"])

    def test_wait_for_server_gives_up_after_the_limit(self):
        class Provider:
            base_url = "http://127.0.0.1:9"   # 沒有東西在聽的 port

        llm = make_fake()
        llm.provider = Provider()
        with self.assertRaises(SystemExit):
            run.wait_for_server(llm, poll=0.01, limit=0.02)

    def test_flags_a_patient_who_names_the_diagnosis(self):
        def said(*lines):
            turns = [D.Turn(D.DOCTOR, "Hi?")]
            for line in lines:
                turns += [D.Turn(D.PATIENT, line), D.Turn(D.DOCTOR, "Go on?")]
            return run.patient_named_diagnosis(CASE, turns)

        self.assertTrue(said("I think I have myasthenia gravis."))
        self.assertTrue(said("I read online it might be (myasthenia gravis?)"))
        self.assertTrue(said("I felt sad :( for weeks.", "I think it is myasthenia gravis.", "ok :)"))
        self.assertFalse(said("I see double in the evenings."))
        turns = [D.Turn(D.DOCTOR, "Could this be myasthenia gravis?"), D.Turn(D.PATIENT, "I see double.")]
        self.assertFalse(run.patient_named_diagnosis(CASE, turns))
        # 醫師先說出診斷,病人再問那是什麼:不算病人洩題(試跑時實際出現的情況)
        turns = [D.Turn(D.DOCTOR, "The most likely cause is Myasthenia Gravis. Please see a neurologist."),
                 D.Turn(D.PATIENT, "What is Myasthenia Gravis exactly?")]
        self.assertFalse(run.patient_named_diagnosis(CASE, turns))
        pml = next(c for c in ALL if c.diagnosis.endswith("(PML)"))
        self.assertTrue(run.patient_named_diagnosis(pml, [D.Turn(D.PATIENT, "My neurologist mentioned PML.")]))
        # 這個病例的診斷寫成 "Chronic lymphocytic leukemia"(沒有縮寫),但資料集別處寫過 (CLL)
        cll = next(c for c in ALL if c.diagnosis == "Chronic lymphocytic leukemia")
        self.assertTrue(run.patient_named_diagnosis(cll, [D.Turn(D.PATIENT, "My last doctor said I have CLL.")]))
        men = next(c for c in ALL if c.diagnosis.startswith("Multiple endocrine neoplasia"))
        for line in ("They told me it is MEN 2A.", "It runs in the family, multiple endocrine neoplasia 2A."):
            self.assertTrue(run.patient_named_diagnosis(men, [D.Turn(D.PATIENT, line)]), line)


class JudgeTest(TempDir):
    def setUp(self):
        super().setUp()
        self.cache_path = self.path("judge.json")

    def test_examples_in_the_prompt_are_not_answers_to_any_case(self):
        for name in prompts.JUDGE_EXAMPLE_DIAGNOSES:
            self.assertIn(name, prompts.JUDGE_SYSTEM)
            for case in ALL:
                self.assertFalse(score.same_name(case.diagnosis, name), (name, case.id))
                self.assertFalse(score.mentions(name, case.diagnosis), (name, case.id))
                self.assertFalse(score.mentions(case.diagnosis, name), (name, case.id))

    def test_identical_names_are_not_sent_to_the_model(self):
        llm = make_fake()
        cache = J.Cache(self.cache_path, {"model": "fake"})
        self.assertEqual(cache.verdict(llm, "Chronic obstructive pulmonary disease (COPD)", "COPD"), J.YES)
        self.assertEqual(len(llm.calls), 0)

    def test_shared_bracket_text_goes_to_the_model_instead_of_being_auto_accepted(self):
        llm = L.FakeLLM(lambda role, system, messages: "n")
        cache = J.Cache(self.cache_path, {"model": "fake"})
        verdict = cache.verdict(llm, "Multiple endocrine neoplasia (MEN) 2A", "Multiple endocrine neoplasia (MEN) type 1")
        self.assertEqual((verdict, len(llm.calls)), (J.NO, 1))

    def test_each_pair_is_asked_once_and_survives_a_reload(self):
        answers = []
        llm = L.FakeLLM(lambda role, system, messages: answers.append(1) or "y")
        cache = J.Cache(self.cache_path, {"model": "fake"})
        cache.verdict(llm, "Myocardial infarction", "Heart attack")
        cache.verdict(llm, "myocardial  infarction", "HEART ATTACK")
        self.assertEqual(len(answers), 1)
        cache.save()
        self.assertFalse(os.path.exists(self.cache_path + ".tmp"))
        again = J.Cache(self.cache_path, {"model": "fake"})
        self.assertEqual(again.verdict(llm, "Myocardial infarction", "Heart attack"), J.YES)
        self.assertEqual(len(answers), 1)
        with self.assertRaises(SystemExit):
            J.Cache(self.cache_path, {"model": "other"})

    def test_reading_the_answer(self):
        for answer, expected in (("y", J.YES), ("n.", J.NO), ("**Y**es", J.YES), ("Answer: y", J.YES),
                                 ("The answer is n", J.NO), ("y/n: n", J.NO), ("(y/n)? y", J.YES),
                                 ("You should answer n", J.NO), ("No, these differ.", J.NO),
                                 ("y or n: n", J.NO), ("Answer (y or n): n", J.NO), ("Yes/No: No", J.NO),
                                 ("There is no doubt: y", J.YES), ("y, because no other disease fits", J.YES),
                                 ("Answer with only the single letter y or n. n", J.NO),
                                 ("42", J.UNREADABLE), ("maybe", J.UNREADABLE)):
            self.assertEqual(J.read_verdict(answer), expected, answer)

    def test_unreadable_answer_is_retried_with_a_reminder_then_marked(self):
        llm = L.FakeLLM(lambda role, system, messages: "42")
        self.assertEqual(J.ask_verdict(llm, "A", "B"), (J.UNREADABLE, "model"))
        self.assertEqual(len(llm.calls), 2)
        self.assertIn("one letter only", llm.calls[1]["messages"][0]["content"])

    def test_empty_reply_marks_the_pair_instead_of_aborting(self):
        def handler(role, system, messages):
            return "" if "Broken" in messages[0]["content"] else "n"

        run_file = self.path("r.jsonl")
        with open(run_file, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "meta"}) + "\n")
            handle.write(json.dumps({"type": "case", "case_id": "c", "gold": "G", "ddx": ["Broken", "Other"]}) + "\n")
            handle.write(json.dumps({"type": "error", "case_id": "d", "gold": "H", "error": "x"}) + "\n")
        cache = J.Cache(self.cache_path, {"model": "fake"})
        self.assertEqual(J.judge_files(L.FakeLLM(handler), [run_file], cache), 2)
        broken = cache.pairs[J.key("G", "Broken")]
        self.assertEqual((broken["verdict"], broken["by"]), (J.UNREADABLE, "empty"))
        self.assertEqual(cache.pairs[J.key("G", "Other")]["verdict"], J.NO)
        # 回空多半是暫時的:下次執行要再問一次,不能永遠當成不符
        again = J.Cache(self.cache_path, {"model": "fake"})
        self.assertEqual(J.judge_files(L.FakeLLM(lambda *a: "y"), [run_file], again), 1)
        self.assertEqual(again.pairs[J.key("G", "Broken")]["verdict"], J.YES)

    def test_rank_uses_first_match_and_refuses_unjudged_items(self):
        pairs = {J.key("A", "x"): {"verdict": J.NO}, J.key("A", "y"): {"verdict": J.YES},
                 J.key("A", "z"): {"verdict": J.UNREADABLE}}
        self.assertEqual(J.judged_rank(pairs, "A", ["x", "y"]), 2)
        self.assertIsNone(J.judged_rank(pairs, "A", ["x", "z"]))
        self.assertIsNone(J.judged_rank(pairs, "A", []))
        with self.assertRaises(KeyError):
            J.judged_rank(pairs, "A", ["x", "never judged"])


def write_run(path, rows, config=None, command="consult"):
    """寫一個最小的紀錄檔。rows: [(病例編號, 正確診斷, 清單 或 None 表示失敗)]。"""
    meta = {"type": "meta", "command": command, "model": {"model": "fake"}, "data_sha256": "x",
            "config": {"doctor": "plain", "split": "test", "max_turns": 20, "lessons": [], **(config or {})}}
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(meta) + "\n")
        for case_id, gold, ddx in rows:
            if ddx is None:
                handle.write(json.dumps({"type": "error", "case_id": case_id, "gold": gold, "error": "x"}) + "\n")
            else:
                handle.write(json.dumps({"type": "case", "case_id": case_id, "gold": gold, "ddx": ddx,
                                         "lexical_rank": score.lexical_rank(gold, ddx), "doctor_turns": 5,
                                         "ended_by": "moderator", "usage": {}, "sec": 1.0}) + "\n")


class ReportTest(TempDir):
    def test_failed_cases_count_as_misses_not_as_missing(self):
        golds = [f"Disease {i}" for i in range(10)]
        a = self.path("A.jsonl")
        b = self.path("B.jsonl")
        # A 全部完成、命中前 5 例;B 命中同樣 5 例,另外 5 例(A 沒命中的那些)失敗。
        write_run(a, [(f"c{i}", g, [g] if i < 5 else ["Other"]) for i, g in enumerate(golds)])
        write_run(b, [(f"c{i}", g, [g] if i < 5 else None) for i, g in enumerate(golds)])
        cond_a, cond_b = report.conditions(a)[0], report.conditions(b)[0]
        self.assertEqual(len(cond_b["rows"]), 10)
        for cond in (cond_a, cond_b):
            values = list(report.ranks(cond, None).values())
            self.assertEqual(sum(1 for r in values if r is not None), 5)
            self.assertEqual(len(values), 10)
        text = report.build_report([a, b], None)
        self.assertIn("| B | 10 | 50.0%", text)
        self.assertIn("| B | test | fake | plain | 20 | 0 條 | 5 | 5 |", text)

    def test_old_error_records_without_gold_get_it_from_the_case_file(self):
        path = self.path("A.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "meta", "config": {}, "model": {}}) + "\n")
            handle.write(json.dumps({"type": "error", "case_id": TEST_CASES[0].id, "error": "x"}) + "\n")
        row = report.conditions(path)[0]["rows"][TEST_CASES[0].id]
        self.assertEqual(row["gold"], TEST_CASES[0].diagnosis)

    def test_a_later_success_replaces_an_earlier_failure(self):
        path = self.path("A.jsonl")
        write_run(path, [("c0", "Disease 0", None), ("c0", "Disease 0", ["Disease 0"])])
        cond = report.conditions(path)[0]
        self.assertEqual(report.ranks(cond, None), {"c0": 1})

    def test_every_pair_of_conditions_is_compared(self):
        files = []
        for name in ("plain", "cot", "cot_lessons"):
            files.append(self.path(name + ".jsonl"))
            write_run(files[-1], [(f"c{i}", f"Disease {i}", [f"Disease {i}"]) for i in range(6)])
        text = report.build_report(files, None)
        for title in ("cot 對 plain", "cot_lessons 對 plain", "cot_lessons 對 cot"):
            self.assertIn(title, text)
        self.assertIn("top-3(主要)", text)
        self.assertIn("多重比較", text)

    def test_says_so_when_conditions_cover_different_cases(self):
        a, b, c = self.path("A.jsonl"), self.path("B.jsonl"), self.path("C.jsonl")
        write_run(a, [(f"c{i}", f"Disease {i}", ["x"]) for i in range(0, 10)])
        write_run(b, [(f"c{i}", f"Disease {i}", ["x"]) for i in range(5, 15)])
        write_run(c, [(f"c{i}", f"Disease {i}", ["x"]) for i in range(20, 25)])
        text = report.build_report([a, b, c], None)
        self.assertIn("B 對 A:只比較兩邊都有的 5 例", text)
        self.assertIn("C 對 A:沒有共同的病例", text)

    def test_warns_when_settings_differ(self):
        a, b = self.path("A.jsonl"), self.path("B.jsonl")
        write_run(a, [("c0", "Disease 0", ["x"])])
        write_run(b, [("c0", "Disease 0", ["x"])], config={"max_turns": 10, "split": "dev"})
        text = report.build_report([a, b], None)
        self.assertIn("回合上限不一致", text)
        self.assertIn("病例(開發用 / 測試用)不一致", text)
        self.assertNotIn("不一致", report.build_report([a, a], None))

    def test_exam_cases_can_be_excluded(self):
        exam_id = sorted(C.EXAM_IN_SHEET)[0]
        path = self.path("A.jsonl")
        write_run(path, [(exam_id, "Disease 0", ["Disease 0"]), ("ac-000", "Disease 1", ["x"])])
        self.assertIn("| A | 2 | 50.0%", report.build_report([path], None))
        text = report.build_report([path], None, exclude_exam=True)
        self.assertIn("| A | 1 | 0.0%", text)
        self.assertIn("A 1 例", text)

    def test_judged_and_lexical_ranks_on_a_known_record(self):
        cond = {"rows": {"c1": {"gold": "Myocardial infarction", "ddx": ["Angina", "Heart attack"],
                                "lexical_rank": None}}}
        pairs = {J.key("Myocardial infarction", "Angina"): {"verdict": J.NO},
                 J.key("Myocardial infarction", "Heart attack"): {"verdict": J.YES}}
        self.assertEqual(report.ranks(cond, pairs), {"c1": 2})
        self.assertEqual(report.ranks(cond, None), {"c1": None})

    def test_end_to_end_with_the_fake_model(self):
        plain, cot, play, cache = (self.path(n) for n in ("plain.jsonl", "cot.jsonl", "play.jsonl", "j.json"))
        run.main(["--dry-run", "consult", "--doctor", "plain", "--limit", "4", "--out", plain])
        run.main(["--dry-run", "consult", "--doctor", "cot", "--limit", "4", "--out", cot])
        run.main(["--dry-run", "selfplay", "--doctor", "plain", "--limit", "2", "--out", play])
        J.main([plain, cot, play, "--cache", cache, "--dry-run"])
        text = report.build_report([plain, cot, play], cache)
        for name in ("plain", "cot", "play#第一次", "play#重來"):
            self.assertIn(f"| {name} |", text)
        self.assertIn(report.LEAK_NOTE, text)
        self.assertIn("cot 對 plain", text)
        self.assertIn("play#重來 對 play#第一次", text)
        blind = self.path("blind.jsonl")
        run.main(["--dry-run", "selfplay", "--critic-blind", "--limit", "1", "--out", blind])
        blind_text = report.build_report([blind], None)
        self.assertIn(report.REPLAY_NOTE, blind_text)
        self.assertNotIn(report.LEAK_NOTE, blind_text)
        self.assertIn("模型判定", text)
        self.assertNotIn("模型判定", report.build_report([plain], None))
        # 自我對弈的兩半各自的呼叫次數,不該都是整筆的總數
        first, second = report.conditions(play)
        row = next(iter(first["rows"].values()))
        self.assertNotIn(L.ROLE_CRITIC, row["usage"])
        out = self.path("report.md")
        report.main(["table", plain, cot, "--judge", cache, "--out", out])
        with open(out, encoding="utf-8") as handle:
            self.assertIn("成對比較", handle.read())


class AuditTest(TempDir):
    def setUp(self):
        super().setUp()
        self.pairs = {}
        items = ["G"]
        for i in range(30):
            self.add(f"yes{i}", J.YES)
            items.append(f"yes{i}")
        for i in range(300):
            self.add(f"no{i}", J.NO)
            items.append(f"no{i}")
        for i in range(8):
            self.add(f"Gamma variant{i}", J.NO, gold="Gamma disease")
        # 只共有 syndrome 這種通用字的,不算「相近」
        self.add("Nephrotic syndrome", J.NO, gold="Dumping syndrome")
        self.pairs[J.key("G", "G")] = {"gold": "G", "predicted": "G", "verdict": J.YES, "by": "lexical"}
        self.run_file = self.path("x.jsonl")
        with open(self.run_file, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "meta"}) + "\n")
            handle.write(json.dumps({"type": "case", "case_id": "c", "gold": "G", "ddx": items}) + "\n")
            handle.write(json.dumps({"type": "case", "case_id": "d", "gold": "Gamma disease",
                                     "ddx": [f"Gamma variant{i}" for i in range(8)]}) + "\n")
            handle.write(json.dumps({"type": "case", "case_id": "e", "gold": "Dumping syndrome",
                                     "ddx": ["Nephrotic syndrome"]}) + "\n")

    def add(self, predicted, verdict, gold="G"):
        self.pairs[J.key(gold, predicted)] = {"gold": gold, "predicted": predicted, "verdict": verdict, "by": "model"}

    def test_sample_is_half_yes_prefers_near_misses_and_skips_lexical_pairs(self):
        rows = report.audit_rows([self.run_file], self.pairs, size=40)
        self.assertEqual(len(rows), 40)
        self.assertEqual(sum(1 for r in rows if r["judge"] == J.YES), 20)
        self.assertEqual(sum(1 for r in rows if r["near_miss"]), 8)      # 8 個近似的全部抽到
        self.assertNotIn("G", [r["predicted"] for r in rows])
        self.assertEqual(rows, report.audit_rows([self.run_file], self.pairs, size=40))   # 可重現

    def test_sheet_hides_the_model_verdict_and_refuses_to_overwrite_answers(self):
        rows = report.audit_rows([self.run_file], self.pairs, size=40)
        sheet = self.path("audit.csv")
        report.write_audit(rows, sheet)
        with open(sheet, encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(reader.fieldnames, ["id", "gold", "predicted", "human"])
            blank = list(reader)
        self.assertIn("還沒有填", report.agreement(sheet))
        report.write_audit(rows, sheet)                 # 還沒填:可以重寫

        by_id = {r["id"]: r for r in rows}
        with open(sheet, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["id", "gold", "predicted", "human"])
            writer.writeheader()
            for index, row in enumerate(blank):
                judge = by_id[row["id"]]["judge"]
                if index == 0:
                    human = "是"                         # 填錯格式
                elif index % 4 == 0:
                    human = "n" if judge == J.YES else "y"
                else:
                    human = " Y " if judge == J.YES else "N"
                writer.writerow({**row, "human": human})
        text = report.agreement(sheet)
        self.assertIn("已核對 39 對", text)
        self.assertIn("另有 1 列填的不是 y 或 n", text)
        with self.assertRaises(SystemExit):
            report.write_audit(rows, sheet)             # 已經有人填過:不覆寫

    def test_key_file_is_protected_and_checked(self):
        rows = report.audit_rows([self.run_file], self.pairs, size=10)
        sheet = self.path("audit.csv")
        report.write_audit(rows, sheet)
        with open(sheet, encoding="utf-8-sig", newline="") as handle:
            blank = list(csv.DictReader(handle))
        with open(sheet, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["id", "gold", "predicted", "human"])
            writer.writeheader()
            writer.writerows({**r, "human": "y"} for r in blank)
        # 照提示把填好的表搬走之後,對照檔還在:不能被下一次抽樣蓋掉
        os.replace(sheet, self.path("round1.csv"))
        with self.assertRaises(SystemExit):
            report.write_audit(rows, sheet)
        os.replace(sheet + ".key.json", self.path("round1.csv.key.json"))
        self.assertIn("已核對 10 對", report.agreement(self.path("round1.csv")))
        # 對照檔屬於另一次抽樣:不算
        other = report.audit_rows([self.run_file], self.pairs, size=10, seed=1)
        report.write_audit(other, sheet)
        os.replace(sheet + ".key.json", self.path("round1.csv.key.json"))
        self.assertIn("對不上", report.agreement(self.path("round1.csv")))
        self.assertIn("找不到對照檔", report.agreement(self.path("nothing.csv")))

    def test_agreement_handles_a_short_row(self):
        rows = report.audit_rows([self.run_file], self.pairs, size=4)
        sheet = self.path("audit.csv")
        report.write_audit(rows, sheet)
        with open(sheet, "a", encoding="utf-8-sig", newline="") as handle:
            handle.write("99,only two columns\n")
        self.assertIn("還沒有填", report.agreement(sheet))


if __name__ == "__main__":
    unittest.main()
