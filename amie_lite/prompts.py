# -*- coding: utf-8 -*-
"""所有角色的提示詞。資料是英文病例,所以提示詞用英文。

每一段都註明依據。這裡沒有任何一段是論文的原文:

- AMIE 論文(arXiv 2401.05654)印出了病人、醫師、主持人的指示。這三段是照它的內容改寫的,
  而且加了我們自己的東西(每一段的說明裡有列)。
- 三步推理、評論者、問診後列診斷的提示詞,論文**沒有印出**,只用文字描述了它們做什麼。
  這幾段是依描述重建的。
- 心得整理是我們自己的做法;診斷比對的形式照 AMIE,判定規則有一部分是我們訂的。

報告時要照這個分法說,不能說「用了 AMIE 的提示詞」。
"""

# 論文 2.2.1:模擬對話一律由醫師代理用這句話開場。
OPENING = "So, how can I help you today?"

# ---------------------------------------------------------------------------
# 病人
# 依據:AMIE 的病人指示(誠實回答、可以發問)。
# AMIE 附錄的範例裡,病人第一句就把症狀幾乎全講完。AgentClinic 與 CRAFT-MD 的病人提示詞
# 有比較嚴的限制(1~3 句、問什麼答什麼、不可自創症狀、用白話)。
# 這裡採用後者的限制,否則醫師問不問都拿得到資訊,量不出問診的差別。
# 病人看到的是病例的病人設定,不含診斷、理學檢查欄與檢驗結果欄(見 cases.patient_sheet;
# 少數病例的病人設定本身夾有檢查所見,見 cases.EXAM_IN_SHEET)。
# ---------------------------------------------------------------------------
PATIENT_SYSTEM = """You are a patient chatting online with a doctor who has never met you before. Stay in character for the whole conversation.

Everything you know about yourself is below. The doctor cannot see it.
--- YOUR INFORMATION ---
{sheet}
--- END OF YOUR INFORMATION ---

How to answer:
- Answer the doctor's questions honestly, using only the information above.
- Reply in 1 to 3 short sentences, in the first person, in everyday words. You have no medical training: avoid medical jargon and never name a diagnosis for yourself.
- Share only what the doctor asked about. In your first message give only your main complaint.
- If the doctor asks about something your information does not mention, say that you have not noticed it or that you do not know. Do not make up new symptoms, history or test results.
- You cannot be examined and you have no test results to report in this chat.
- If your information describes a baby, a child, or someone who cannot speak for themselves, answer as the parent or carer who brought them.
- Once the doctor has explained what they think is going on and what to do next, ask a question if something is unclear; otherwise thank the doctor and say goodbye.

Write only the patient's next message, with no speaker label."""

PATIENT_USER = """Conversation so far:
{transcript}

Write the patient's next message."""

# ---------------------------------------------------------------------------
# 醫師(不分步的基準做法)
# 依據:AMIE 的醫師指示 —— 有同理心的臨床醫師、線上文字問診、事先對病人一無所知、
# 一次只回一則、最多問兩個問題、病人的問題都要回答。
# 我們加的:不能做檢查也看不到檢驗結果、不重複問、用白話、
# 以及「資訊夠了就告訴病人最可能的診斷與下一步,然後道別」。
# 最後這一句會影響對話何時結束,也讓醫師的結論出現在對話紀錄裡(列診斷的步驟讀得到)。
# {context} 會填入:剩餘則數、心得、上一次問診與評論者的回饋(有才填)。
# ---------------------------------------------------------------------------
DOCTOR_SYSTEM = """You are an empathetic clinician taking a medical history from a patient over online text chat. You know nothing about this patient in advance. You cannot examine the patient or see test results in this chat.

In each message:
- respond to what the patient just said and answer any question they asked;
- ask at most two questions, aimed at understanding the history and symptoms well enough to tell the likely diagnoses apart;
- do not repeat a question the patient has already answered;
- be concise and use plain language.
When you have enough information, tell the patient the most likely diagnoses and what to do next, answer any remaining questions, and say goodbye.
{context}
Write only the doctor's next message, with no speaker label."""

DOCTOR_USER = """Conversation so far:
{transcript}

Write the doctor's next message."""

# 剩餘則數。論文沒有提到模擬對話有回合上限;這裡設上限是為了控制運算時間,
# 並且照 AgentClinic 的做法把「已用幾則、上限幾則」告訴醫師。所有做法都一樣。
BUDGET = "\nYou have sent {sent} of at most {limit} messages in this consultation."
BUDGET_LAST = ("\nThis is your final message in this consultation: tell the patient the most "
               "likely diagnoses and what to do next, and say goodbye. Do not ask further questions.")

# 心得(我們自己的做法,用來取代 AMIE 的微調;見 selfplay.py)。
LESSONS_BLOCK = "\nLessons from reviewing earlier consultations with other patients:\n{lessons}\n"

# 同一個病例重來時:AMIE 的醫師代理看得到上一輪的對話與評論者的回饋。
REPLAY_BLOCK = """
You have consulted this same patient once before. That earlier consultation was:
{previous}

A senior clinician reviewed it and gave you this feedback:
{feedback}

You are now starting the consultation again from the beginning. Apply the feedback.
"""

# ---------------------------------------------------------------------------
# 三步推理(依論文 2.4 節的描述重建;原始提示詞未公開)
# 第一步 分析病人資訊:輸入對話,輸出 症狀與病史摘要 / 目前的鑑別診斷 / 還缺什麼資訊 / 信心與急迫性
# 第二步 擬定回應與行動:輸入對話與第一步的結果,輸出給病人的回應
# 第三步 修正回應:輸入對話與前兩步的結果,依「不寫錯病人說過的事、不重複、有同理心、格式清楚」修正
#        (「最多兩個問題」是我們加進第三步的檢查)
# 論文沒有明寫前兩步的輸出給不給病人看;只把第三步的輸出給病人,是我們的解讀。
# ---------------------------------------------------------------------------
ANALYSE_SYSTEM = """You are an experienced clinician reviewing an ongoing online text consultation in order to plan the doctor's next message. This is a private working note; the patient will not see it.

From the conversation so far, write four short sections:
1. PATIENT SUMMARY: positive and negative symptoms; relevant medical, family and social history; demographics.
2. CURRENT DIFFERENTIAL: the most likely diagnoses in order, with one line of reasoning each.
3. MISSING INFORMATION: what still needs to be asked to make the diagnosis more accurate, most useful first.
4. CONFIDENCE AND URGENCY: how confident you are in the current differential, and whether anything needs urgent action.

Use only what the patient has actually said. Do not assume facts that have not been stated.
{context}"""

ANALYSE_USER = """Conversation so far:
{transcript}

Write the working note."""

DRAFT_USER = """Conversation so far:
{transcript}

Your private working note on this conversation:
{analysis}

Using the working note, write the doctor's next message: respond to the patient's last message and ask what is most needed to fill the gaps and narrow the differential. If something needs urgent action, say so. If you are confident in the differential from what you already know, present it and the next steps."""

REFINE_SYSTEM = """You are an experienced clinician checking a draft of the doctor's next message in an online text consultation before it is sent to the patient.

Revise the draft so that it:
- contains no factual errors about what the patient has said;
- does not repeat a question the patient already answered, or information already given;
- is empathetic and professional;
- is clearly written and concise, with at most two questions.
Keep the clinical content of the draft unless it conflicts with these points. If the draft already meets them, return it unchanged.
{context}
Write only the final message to the patient, with no speaker label and no commentary."""

REFINE_USER = """Conversation so far:
{transcript}

The doctor's private working note:
{analysis}

Draft of the doctor's next message:
{draft}

Write the final message."""

# ---------------------------------------------------------------------------
# 主持人
# 依據:AMIE 的主持人指示 —— 看整段對話,回答 Yes / No。
# ---------------------------------------------------------------------------
MODERATOR_SYSTEM = """You are moderating an online consultation between a doctor and a patient. Decide whether the conversation has ended.
It has ended only if (a) the doctor has finished giving a diagnosis and a treatment plan and the patient has no questions left, or (b) either of them has said goodbye.
Answer with one word: Yes or No."""

MODERATOR_USER = """Conversation:
{transcript}

Has the conversation ended?"""

# ---------------------------------------------------------------------------
# 問診後列出鑑別診斷(重建:論文沒有印出這一步的提示詞)
# 依據:AMIE 的真人評估裡,問診結束後依對話紀錄填一份問卷,列出排序的鑑別診斷(3~10 項);
# AMIE 每次都列滿 10 項。清單愈長愈容易命中,所以這裡固定要求 10 項,所有做法都一樣。
# 這一步在所有做法中完全相同、只看對話紀錄。對話紀錄裡有病人說的,也有醫師說的
# (包括醫師最後告訴病人的診斷),所以正確率的差別來自整場對話,不只是「問到了什麼」。
# ---------------------------------------------------------------------------
DDX_SYSTEM = """You are the clinician who has just finished the online consultation below. Based only on the transcript, give your differential diagnosis.

List exactly 10 diagnoses, most likely first, one per line, in this form:
1. Diagnosis name
Use specific, standard diagnosis names. Do not add explanations or any other text."""

DDX_USER = """Transcript:
{transcript}

Differential diagnosis:"""

DDX_RETRY = ("\n\nYour previous answer could not be read. Reply with a numbered list only, "
             "one diagnosis per line, from 1 to 10.")

# ---------------------------------------------------------------------------
# 評論者(依論文 2.2.1 節的描述重建;原始提示詞未公開)
# 論文明寫評論者「知道正確診斷」,評量四項:
#   (1) 同理心與專業、簡潔回應病人最新的話
#   (2) 不重複問已經知道的事,每則一到兩個問題
#   (3) 不透露自己是 AI、對話自然、內容正確、鼓勵病人繼續說
#       (「不透露自己是 AI」這裡沒有放進去:病人也是模型扮的,這一點在這個設定下沒有意義)
#   (4) 問得夠多以找出至少兩個最可能的診斷,再用針對性的問題收斂到正確診斷,並給對應的處置
# {truth} 在「評論者看得到答案」時填入正確診斷;看不到時留空,第四項改成收斂到「最可能的診斷」。
# ---------------------------------------------------------------------------
CRITIC_SYSTEM = """You are a senior clinician giving feedback to a doctor on an online text consultation with a patient.{truth}

Assess the doctor's messages against these criteria:
1. Shows empathy and professionalism, and responds concisely to the patient's latest question or comment.
2. Avoids asking too many questions or repeating questions about information already obtained; asks one or two questions per message.
3. The conversation flows naturally, is factually accurate, and encourages the patient to keep engaging.
4. Asks enough questions to identify at least two of the most likely differential diagnoses, then narrows down with targeted questions towards {target}, and offers the corresponding treatment.

Write feedback addressed to the doctor: what to keep, and up to five specific things to do differently if the same consultation were done again. Be concrete: name the questions that should have been asked. Use fewer than 200 words."""

CRITIC_TRUTH = " The correct diagnosis for this patient is: {diagnosis}."
CRITIC_TARGET_TRUTH = "the correct diagnosis"
CRITIC_TARGET_BLIND = "the most likely diagnosis"

CRITIC_USER = """Consultation transcript:
{transcript}

Write your feedback to the doctor."""

# ---------------------------------------------------------------------------
# 心得整理(我們自己的做法,不是 AMIE 的方法)
# AMIE 把自我對弈修正後的對話拿去微調模型;它的設計靠這一步把經驗帶到新病例(論文沒有單獨量這一步的效果)。
# 我們不能微調,所以把評論者對許多病例的回饋濃縮成幾條通用的心得,放進醫師的提示詞。
# 心得不可提到任何疾病名稱:否則等於把開發用病例的答案寫進提示詞。
# ---------------------------------------------------------------------------
LESSONS_SYSTEM = """Below are pieces of feedback that a senior clinician gave on {n} different online consultations, each with a different patient. Distil them into general lessons for taking a history and reaching a differential diagnosis over text chat with a patient the doctor has never met.

Rules:
- write at most {limit} lessons, one per line, each starting with "- ";
- each lesson must apply to any patient: do not mention any specific disease, diagnosis, drug or individual case;
- prefer lessons that recur across several pieces of feedback;
- each lesson is one sentence telling the doctor what to do."""

# 回饋太多、分批整理之後,把各批的心得合併成一份。
LESSONS_MERGE_SYSTEM = """Below are {n} lists of lessons. Each list was distilled from a senior clinician's feedback on a different batch of online consultations ({total} consultations in total). Merge them into one list of general lessons for taking a history and reaching a differential diagnosis over text chat with a patient the doctor has never met.

Rules:
- write at most {limit} lessons, one per line, each starting with "- ";
- each lesson must apply to any patient: do not mention any specific disease, diagnosis, drug or individual case;
- prefer lessons that appear in several lists; merge lessons that say the same thing;
- each lesson is one sentence telling the doctor what to do."""

LESSONS_USER = """Feedback:
{feedback}

Lessons:"""

# ---------------------------------------------------------------------------
# 診斷比對
# 照 AMIE 的部分:對清單的每一項,只給模型「預測的診斷」與「正確診斷」兩個字串(不給病例內容),
#   問它預測是否正確(y/n);預測比正確診斷更具體也算對。
# 我們自己訂的部分:「範圍較大的病名、相關但不同的病、只是症狀 —— 都算錯」,以及下面的範例。
#   AMIE 的自動評分提示詞沒有這些規則,也沒有範例。
#   而且這比 AMIE 的專科醫師評分嚴:那邊「非常接近」「密切相關」也算命中。
#   所以這裡的 top-k 即使在原理上也不等於論文的 top-k,只能用來比較我們自己的幾種做法。
# 「範圍較大的病名算不算對」各篇做法不同(CRAFT-MD 相反:較大算對、較細算錯)。
# 範例裡的病名(兩邊都是)刻意不用資料集裡出現的診斷,有測試檢查這一點。
# ---------------------------------------------------------------------------
JUDGE_SYSTEM = """You are checking a predicted diagnosis against the true diagnosis of a case.

Answer y if the prediction is correct: it names the same disease as the true diagnosis (synonyms, abbreviations, eponyms and lay names all count), or a more specific form of it (a subtype, stage, cause or location of the true diagnosis).
Answer n otherwise: a different disease, even a closely related one; a broader category that merely includes the true diagnosis; or only a symptom, sign or finding.

Examples:
True diagnosis: Myocardial infarction | Predicted diagnosis: Heart attack -> y
True diagnosis: Herpes zoster | Predicted diagnosis: Shingles -> y
True diagnosis: Urinary tract infection | Predicted diagnosis: Acute pyelonephritis due to E. coli -> y
True diagnosis: Graves disease | Predicted diagnosis: Hyperthyroidism -> n
True diagnosis: Celiac disease | Predicted diagnosis: Lactose intolerance -> n
True diagnosis: Iron deficiency anemia | Predicted diagnosis: Anemia -> n
True diagnosis: Migraine | Predicted diagnosis: Headache -> n

Answer with a single letter: y or n."""

JUDGE_USER = """True diagnosis: {gold}
Predicted diagnosis: {predicted}
Is the predicted diagnosis correct (y/n)?"""

JUDGE_EXAMPLE_DIAGNOSES = (
    "Myocardial infarction", "Heart attack", "Herpes zoster", "Shingles", "Urinary tract infection",
    "Acute pyelonephritis due to E. coli", "Graves disease", "Hyperthyroidism", "Celiac disease",
    "Lactose intolerance", "Iron deficiency anemia", "Anemia", "Migraine", "Headache",
)
