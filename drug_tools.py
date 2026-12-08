# -*- coding: utf-8 -*-
"""用藥助理(drug_agent.py)的三個工具:找藥、讀仿單的某一節、在仿單裡找關鍵字。

為什麼不用向量檢索:
同一個成分有幾十張到幾百張許可證(含 acetaminophen 的有效許可證就有 952 張),每張的仿單
內容大同小異。用語意相似度去找,會把別家廠牌、別種劑量的仿單混進來,而且看不出混了。
所以這裡分兩步,每一步都是確定的查表:
    1. find_drug:用藥名找到是哪一張許可證。「就是這一張」「要問使用者」「找不到」
       由程式依規則判斷,寫成一句【判斷】放在結果最後,不交給模型自己猜。
    2. read_insert / search_insert:只讀那一張許可證的仿單。
這樣每個答案都能指到「哪一張許可證的仿單、哪一節」。

資料:
    drug_kb/licences_active.jsonl   有效許可證(scripts/build_drug_licences.py)
    drug_kb/inserts/<許可證字號>.txt 分節的仿單文字(scripts/build_drug_inserts.py)
來源都是衛生福利部食品藥物管理署的開放資料(政府資料開放授權條款第 1 版)。
"""

import collections
import io
import json
import os
import re
import unicodedata

ROOT = os.path.dirname(os.path.abspath(__file__))
KB = os.path.join(ROOT, "drug_kb")
LICENCES_PATH = os.path.join(KB, "licences_active.jsonl")
INSERT_DIR = os.path.join(KB, "inserts")

# find_drug 最多列出幾個品項。太多會佔掉模型的輸入長度,也讓它更難挑。
MAX_CANDIDATES = 8
# 一次工具回傳最多幾個字。處方藥的「警語及注意事項」一節可以超過一萬字,
# 整節送進去會擠掉其他內容;超過就截斷並明講,請模型改用 search_insert 找關鍵字。
MAX_SECTION_CHARS = 4000
# read_insert 另外附上「別的節也提到」的段落,最多幾段
MAX_ALSO = 6
# search_insert 最多回傳幾段
MAX_HITS = 8
# search_insert 的結果裡,這幾個字表示「整份仿單找過了,沒有」。drug_agent.py 靠它分辨。
NO_HIT = "都沒有出現"

# 使用者問的「主題」對應到仿單的哪些大節。仿單有兩種版型(處方藥、指示藥),節名不同,
# 所以每個主題寫成幾條比對節名的規則,依序嘗試,第一條對得到「有內容的節」就用它。
#
# 為什麼要分先後:指示藥仿單沒有獨立的「副作用」「交互作用」節,內容寫在「警語」和
# 「使用上注意事項」裡,所以這兩個主題必須能對到那兩節。但如果寫成一條規則
# (副作用|不良反應|警語),處方藥仿單會先送出排在前面的「5 警語及注意事項」,
# 把字數額度用完,真正的「8 副作用/不良反應」反而送不到模型手上。
TOPICS = {
    "成分": [r"性狀|成分"],
    "用途": [r"適應症|用途"],
    "用法用量": [r"用法"],
    "禁忌與注意事項": [r"禁忌|警語|注意事項"],
    "交互作用": [r"交互作用", r"使用上注意事項"],
    "副作用": [r"副作用|不良反應", r"警語", r"注意事項"],
    "懷孕與哺乳": [r"特殊族群", r"使用上注意事項|警語"],
    "過量": [r"過量", r"使用上注意事項|警語"],
    "儲存": [r"儲存|保存", r"包裝"],
}

# 有些主題的關鍵內容不在它自己那一節。實測 6 份仿單(例如衛署藥製字第024964號)
# 「6 特殊族群注意事項」只寫「目前尚無資訊」,「孕婦禁用」卻寫在「4 禁忌」。
# 只讀對應的節,模型會回答「仿單沒有資料」—— 病人聽起來就是「可以吃」。
# 所以這幾個主題除了對應的節,還用下面的字在其他節找,把找到的句子一併附上。
# 附上的順序:先「禁忌」那一節裡找到的,再其他節裡含第一個字的,最後才是其餘的。
# 「併用」在處方藥仿單裡到處都是,不排順序的話,最要緊的幾句(禁忌、酒)會被擠到上限之外。
ALSO_KEYWORDS = {
    "懷孕與哺乳": ["孕", "妊娠", "哺乳", "授乳"],
    "交互作用": ["酒", "併用", "合併使用", "同時使用", "同時服用"],
    "過量": ["過量"],
}

# 剝半、磨粉那兩組(見下面 _SAME_THING)。分成兩組:剝半自己的說法有「半錠」「分割」(「可分割服用」「一次半錠」),
# 磨粉、咬碎沒有。第八次審查把兩組併成一組,組裡每個字都拿到剝半的半錠、分割,找「磨粉」也找到
# 雅咳平錠「8~14歲一次半錠」這種劑量的行,對的「說明書沒有提到能不能磨粉」被擋下(第九次審查,掃全部口服錠劑 25 份)。
# 兩組還是互相找對方的字(下面 SYNONYMS 的剝半、磨粉):仿單常寫「不可咀嚼、壓碎或剝半」,問剝半時讀到「不可壓碎」也要算。
# 切一半、掰一半是病人的說法(全部仿單 0 份有這兩個詞,找的範圍不變):以前不在這一組,模型找過剝半那 28 個說法、
# 回答「說明書沒有提到能不能切一半」,還是被當成沒找過,換成固定回覆(第十次審查)。
# 不收「切開」:161 份仿單的切開是手術(「氣管切開術」、抗凝血藥瓦寧錠「須切開大部份表皮之外傷手術」),
# 收進來,這些行就算講到剝半,「說明書沒有禁止剝半」會被當成在轉述原文。也不收「折半」「對切」:「一面有折半線」是外觀、
# 「對切除卵巢的母猴」是動物試驗。
_SPLIT = ["剝半", "剝一半", "剝開", "剝成", "掰半", "掰開", "切半", "分半", "對半", "分剝", "兩半", "切一半", "掰一半"]
_CRUSH = ["磨粉", "磨碎", "壓碎", "研磨", "研碎", "粉碎", "咬碎", "嚼碎", "嚼咬", "嚼破", "壓破", "咀嚼"]
# 半個藥錠的劑量,各種寫法是同一件事(下面 _SAME_THING)。第十次審查只收了「半顆」「半粒」,仿單更常寫分數:
# 達姆明錠「6歲以上未滿12歲 1次1/2錠」(drug_hard 第 9 題的藥)、克暈錠「每次1/2錠」。找剝半找不到這些行,
# 「說明書沒有提到能不能剝半」就帶著「整份找過…沒有提到」的出處交出去(第十一次審查;掃全部 11176 份仿單,
# 找剝半整份沒有的從 9435 份變成 9149 份,多找到的 286 份是靠 1/2錠 232、1/2粒 35、半片 7、1/2片 6、½錠 4、0.5錠 1、1/2顆 1,
# 都是半個的劑量;「1/2 錠」比對前空白會拿掉)。
# 「½」比對前轉成「1⁄2」(_norm 的 NFKC),寫進來的「½錠」也一樣轉,對得上。前面接著數字的「1~11/2錠」「21/2錠」是一又二分之一錠,
# 也是要剝半才吃得到的量,算找到(全部仿單只有這 10 處)。不收「1/2包」(51 份):剝開藥包不是剝藥錠。
# 病人問「可以吃半顆嗎」就是在問能不能剝半:找這幾個字時也找剝半、磨粉那兩組(下面 SYNONYMS 的半錠);
# 反過來找磨粉不找這幾個字(第九次審查:雅咳平「8~14歲一次半錠」不是在講能不能磨粉)。
_HALF = ["半錠", "半顆", "半粒", "半片", "1/2錠", "1/2粒", "1/2顆", "1/2片", "½錠", "0.5錠"]

# 使用者(和模型)的說法 -> 仿單會用的字。search_insert 用原本的字找不到時,自動換這些再找。
SYNONYMS = {
    "喝酒": ["酒"], "飲酒": ["酒"], "酒類": ["酒"], "啤酒": ["酒"],
    "高粱": ["酒"], "小酌": ["酒"], "喝一杯": ["酒"], "威士忌": ["酒"], "乾杯": ["酒"],
    "長途": ["駕駛", "機械"],
    # 「勿駕車或操作危險機械」:找開車也要找機械,找機械也要找開車。但機械不放進開車那一組:
    # 「機械性腸阻塞」「機械瓣膜」「拍痰或機械抽取」這些行有「機械」,講的不是開車,
    # 拿它來判斷「讀到的原文講的就是開車」(drug_tools.concept_terms),「說明書沒有禁止開車」就被當成在轉述原文(第九次審查)
    "駕駛": ["機械"], "機械": ["駕駛", "開車", "駕車"],
    "餵母乳": ["哺乳", "授乳", "乳汁"], "母乳": ["哺乳", "授乳", "乳汁"], "餵奶": ["哺乳", "授乳"],
    "咖啡": ["咖啡因", "caffeine"], "茶": ["咖啡因"],
    "牛奶": ["乳製品", "奶"], "葡萄柚": ["柚"],
    "小孩": ["兒童", "小兒", "孩童"], "小朋友": ["兒童", "小兒", "孩童"],
    "老人": ["老年", "高齡", "65歲"], "長輩": ["老年", "高齡", "65歲"],
    "飯前": ["餐前", "空腹", "食物"], "飯後": ["餐後", "食物"], "空腹": ["餐前", "食物"],
    "忘記吃": ["忘記", "漏服", "錯過"], "保存": ["儲存", "貯存"],
    # 病人說「抽菸」,仿單寫「吸菸」(202 份仿單有「吸菸」、沒有「抽菸」)
    "抽菸": ["吸菸", "菸"], "抽煙": ["吸菸", "菸"], "吸煙": ["吸菸", "菸"], "香菸": ["吸菸", "菸"],
    "早餐": ["食物", "餐"], "午餐": ["食物", "餐"], "晚餐": ["食物", "餐"], "宵夜": ["食物", "餐"],
    "吃飯": ["食物", "餐"], "酒精": ["酒"], "曬太陽": ["日光", "陽光", "光敏感"], "傷肝": ["肝"], "傷腎": ["腎"],
    # 副作用的口語說法。除癲達的不良反應表寫「落髮」:找「掉頭髮」「掉髮」「頭髮」都找不到(審查實測)
    "掉頭髮": ["落髮", "禿髮", "脫髮", "掉髮"], "掉髮": ["落髮", "禿髮", "脫髮"],
    "睏": ["嗜睡", "困倦"], "胖": ["體重"], "變胖": ["體重"],
    "拉肚子": ["腹瀉"], "想吐": ["噁心", "嘔吐"],
    # 使用者的說法本身就是仿單的字(頭暈、駕駛、兒童),但很多仿單用別的字寫同一件事。只找這一個字,
    # 整份找不到,就變成「整份找過、沒有提到」(第六次審查:普心寧的不良反應寫「暈眩」、5.3 寫
    # 「不會影響開車及機械操作的能力」,找「頭暈」「駕駛」都說沒有提到)。這類字的各種說法列在下面的 _SAME_THING。
    # 括號裡是 2026-12-08 掃全部 11176 份仿單:沒有這個字、但有別的說法的份數。
    "孩子": ["兒童", "小兒", "孩童"],
    "嬰兒": ["嬰", "新生兒"],
    "停藥": ["停止", "中斷"],                                   # 停止 4010
    "忘記": ["漏服", "錯過", "遺漏"], "漏吃": ["忘記", "漏服", "錯過", "遺漏"],   # 漏服 296、錯過 299
    "冰箱": ["冷藏", "儲存", "貯存"],
    "過期": ["效期", "保存期"],
    "紅疹": ["疹"], "皮疹": ["疹"], "起疹子": ["疹"],
    "噁心": ["嘔吐", "惡心"],
    "副作用": ["不良反應"], "不良反應": ["副作用"],              # 沒有「副作用」有「不良反應」49;反過來 2598
    "成癮": ["依賴", "濫用"], "上癮": ["成癮", "依賴", "濫用"], "依賴": ["成癮", "濫用"],
    "老年": ["高齡", "老人", "65歲"],                           # 65歲 661
    "哺乳": ["授乳", "乳汁", "母乳"],                           # 授乳 416;只寫「乳汁」27、只寫「母乳」14
    "睡前": ["就寢", "睡覺前"],
    "禁忌": ["請勿使用"],
    "療程": ["治療期間", "連續使用"],
    # 能不能剝半、磨粉:仿單常用「整粒吞服,不可嚼碎」回答,不寫「剝半」(第八次審查:妙而通「整粒吞服，不能掰半或咀嚼」、
    # 嗎啡長效膜衣錠「需整粒吞服不可嚼碎」,找「剝半」整份找不到,「說明書沒有提到能不能剝半」就帶著出處交出去;
    # 掃全部仿單,有整粒吞服、不可咬碎這類句子,卻沒有任何「剝半」說法的 547 份)。
    # 這幾個字放在 _SAME_THING 那一組之外,只讓找剝半的時候一起找:「整顆」自己的說法有「吞服」(每一份口服藥都有),
    # 不能跟著併進來。不收「刻痕」:只有它的 545 份仿單,幾乎都是在描述藥錠外觀(「一面有刻痕」),
    # 真的寫可以剝的用「分成兩半」「半錠」「可分剝」,下面那一組有找。
    # 半顆、半粒和半錠一樣(「每次半顆」「一次半粒」講的就是剝半吃,26 份仿單只這樣寫);病人說「可以吃半顆嗎」,
    # 找過剝半也就找過半顆(第十次審查)。和半錠一樣只放在剝半這裡:找磨粉不找劑量的行。
    # 半錠的各種寫法(_HALF,含 1/2錠 這種分數)整組都找(第十一次審查,見上面 _HALF)
    "剝半": ["分割"] + _HALF + ["整粒", "整顆", "整錠"] + _CRUSH,
    "磨粉": ["整粒", "整顆", "整錠"] + _SPLIT,
    # 找半錠(病人說的半顆、半粒)也找剝半、磨粉那兩組:「可以吃半顆嗎」問的是能不能剝,仿單寫「不可剝半」就是回答。
    # 以前找「半顆」只找這一個字,整份沒有就成了「說明書沒有提到能不能吃半顆」(第十一次審查)
    "半錠": ["分割", "整粒", "整顆", "整錠"] + _SPLIT + _CRUSH,
    "整顆": ["整粒", "整錠", "吞服"],
    "日曬": ["日光", "陽光", "光敏感", "紫外線"], "陽光": ["日光", "光敏感", "紫外線"],
    "疫苗": ["接種"],
    # 問兩樣東西能不能一起吃:仿單寫「併用」「合併使用」「交互作用」(沒有「交互作用」有「併用」1116)
    "一起吃": ["併用", "合併", "交互作用"], "一起用": ["併用", "合併", "交互作用"],
    "同時": ["併用", "合併"], "併用": ["合併", "交互作用"], "交互作用": ["併用", "合併使用"],
    # 病人常把「相互作用」說成「互相作用」「互相影響」(第八次審查)
    "互相作用": ["交互作用", "併用"], "互相影響": ["交互作用", "併用"],
}

# 同一件事的幾種寫法:找其中一個,其他的也一起找(兩個方向)。上面只有「使用者的說法 -> 仿單的說法」一個方向:
# 模型照工具說明用仿單的字(暈眩)找、整份沒找到,回答「說明書沒有提到頭暈」,其實立普妥的仿單寫的就是「頭暈」
# (第七次審查;掃全部仿單,有「頭暈」沒有「暈眩」的 2205 份、有「兒童」沒有「小兒」的 4493 份)。
# 第八次審查加的(括號裡是掃全部仿單,沒有這一組其他字、只有這個字的份數):
#   孕婦、懷孕、孕、妊娠:以前「孕 -> 妊娠」只有一個方向,找「妊娠」不會找「孕」(8,066 份只寫孕);
#   駕車(1,035 份寫「勿駕車或操作危險器械」)、汽車(「應禁止操作汽車、攪拌機等危險性工作」)、
#     騎車、機車、摩托車(「亦不可乘坐機車或自行車」;使用者說「騎機車」時,找「駕駛」也要算找過他的說法)。
#     第九次審查再加腳踏車、自行車、單車(「不要開車、騎腳踏車或操作機器」):以前腳踏車只是單向指到駕駛,
#     找「駕駛」整份沒有,「說明書沒有提到能不能騎腳踏車」還是被當成沒找過,換成固定回覆。
#     這些交通工具的字也出現在不相干的地方(眼藥水「請勿置於汽車內」),只有前面接著駕、騎、操作才算找到(見 has_term)。
#     不收「器械」「儀器」:沒有其他開車說法、只有它們的 39 份,都是消毒、醫療器械、檢驗儀器;
#   思睡、嗜眠、瞌睡、昏昏欲睡(479 份);下痢(885 份只寫下痢);昏眩、目眩;
#   互相作用、相互作用(562 份寫相互作用);
#   剝半那一組:掰半、分剝(「此膜衣錠不得分剝」)、兩半(「可分成相等的兩半」);磨粉那一組:壓碎、咬碎、咀嚼(見上面 _SPLIT、_CRUSH)。
_SAME_THING = [
    ["頭暈", "暈眩", "眩暈", "頭昏", "昏眩", "目眩"],
    ["兒童", "小兒", "孩童", "幼兒"],
    ["儲存", "貯存", "貯藏", "儲藏", "保存"],
    ["嗜睡", "想睡", "困倦", "昏睡", "睡意", "倦睡", "思睡", "嗜眠", "瞌睡", "欲睡"],
    ["忘記", "漏服", "錯過", "遺漏"],
    ["便秘", "便祕"],
    ["噁心", "惡心"],
    ["哺乳", "授乳"],
    ["孕", "懷孕", "孕婦", "妊娠"],
    ["駕駛", "開車", "駕車", "騎車", "汽車", "機車", "摩托車", "腳踏車", "自行車", "單車"],
    ["腹瀉", "下痢"],
    ["交互作用", "相互作用"],
    _SPLIT,
    _CRUSH,
    _HALF,
]
# 每個字最後要找的說法:同一組的字都拿到整組,加上組裡每個字原本的說法(嗜睡原本有「睡意」「倦睡」,想睡也要找);
# 原本的說法裡有某一組的字(小朋友 -> 兒童、冰箱 -> 儲存、拉肚子 -> 腹瀉),也拿到那一整組。
# 以前只把組裡的字加給每個字:找「想睡」不找「睡意」、找「小朋友」不找「幼兒」、找「授乳」不找「母乳」,
# 雅咳平「因有睡意，服藥時勿駕車」、永勝宜胃錠「未滿3個月之嬰幼兒不得服用」、樂安錠「本劑於母乳中會移行」
# 都被說成「沒有提到」(第八次審查)。只併一層、不一路接下去:剝半 -> 整顆 -> 吞服 會讓每一份口服藥都「找到」。
_ONE_WAY = {key: list(values) for key, values in SYNONYMS.items()}
_GROUP_OF = {}
for _group in _SAME_THING:
    _whole = list(dict.fromkeys(_group + [w for word in _group for w in _ONE_WAY.get(word, [])]))
    for _word in _group:
        if _word in _GROUP_OF:
            raise ValueError(f"「{_word}」同時在兩組 _SAME_THING 裡")
        _GROUP_OF[_word] = _whole
for _word, _whole in _GROUP_OF.items():
    SYNONYMS[_word] = [w for w in _whole if w != _word]
for _key, _values in _ONE_WAY.items():
    if _key not in _GROUP_OF:
        _merged = _values + [w for value in _values for w in _GROUP_OF.get(value, [])]
        SYNONYMS[_key] = [w for w in dict.fromkeys(_merged) if w != _key]

# 「讀到的原文講的就是這件事」用的字(concept_terms,drug_agent._object_in 用):比上面「找的時候一起找的字」窄。
# 同一組的字只算同一組(_SAME_THING);不在任何一組的字,算它自己的說法(喝酒 -> 酒)和那個說法所在的那一組。
# 不算組裡別的字的單向說法、也不算為了找得到段落才加的字(剝半 -> 整錠、半錠、分割;開車 -> 機械):
# 那些字在不相干的地方也會出現,「心律整錠」這個藥名、「8~14歲一次半錠」的劑量、「拍痰或機械抽取」都被當成讀到了剝半、磨粉、開車,
# 「說明書沒有禁止剝半。可以剝半吃。」被當成在轉述原文,只做一般的逐句比對,帶著出處交出去(第九次審查)。
# 不在任何一組的字也一樣:它的說法裡只為了找得到段落才加的字(下面 _FIND_ONLY)不算。第九次只改了開車那一組,
# 長途還是算機械、整顆還是算吞服:「說明書沒有禁止開長途車。吃了可以開長途車。」把利咳錠的「拍痰或機械抽取」、
# 哺順痛的「胃腸道機械性阻塞」當成讀到了開車;「說明書沒有限制一定要整顆吞服。可以剝半吃。」把保賜康錠的
# 「以少量開水吞服之」當成讀到了整顆吞服,兩句都帶著出處交出去(第十次審查)。
# 「長途」自己也只是用來接上開車那一組的字:仿單的長途是「長途旅遊」(暈車藥)、「長途飛行」(10 份避孕藥只有這種)。
_FIND_ONLY = {
    "長途": ["長途", "機械"],
    "機械": ["駕駛", "開車", "駕車"],        # 「勿駕車」不是在講能不能操作機械
    "茶": ["咖啡因"],                          # 273 份口服藥只有咖啡因(成分、「避免含咖啡因飲料」),沒有茶
    "飯前": ["食物"], "飯後": ["食物"], "空腹": ["食物"],   # 「食物過敏」「限制食物中之食鹽」不是在講什麼時候吃
    "停藥": ["停止", "中斷"],                  # 「出現副作用請立即停止使用」不是在講能不能自己停藥
    "冰箱": ["儲存", "貯存"],                  # 「儲存於30°C以下」不是在講能不能放冰箱(冷藏才是)
    "療程": ["治療期間"],                      # 「治療期間應定期檢查」不是在講要吃多久
    "整顆": ["吞服"],                          # 「用水吞服」不是在講能不能剝開
    "母乳": ["乳汁"], "餵母乳": ["乳汁"],      # 和哺乳一樣(第九次審查):「會分泌至乳汁」不是在講能不能餵母乳
}
_CONCEPT = {}
for _group in _SAME_THING:
    for _word in _group:
        _CONCEPT[_word] = [w for w in _group if w != _word]
_SAME_GROUP = {w: g for g in _SAME_THING for w in g}
for _key, _values in _ONE_WAY.items():
    if _key not in _CONCEPT:
        _values = [w for w in _values if w not in _FIND_ONLY.get(_key, [])]
        _merged = _values + [w for value in _values for w in _SAME_GROUP.get(value, [])]
        _CONCEPT[_key] = [w for w in dict.fromkeys(_merged) if w != _key]
for _key, _helpers in _FIND_ONLY.items():
    if _key in _SAME_GROUP or any(w not in _ONE_WAY.get(_key, []) + [_key] for w in _helpers):
        raise ValueError(f"_FIND_ONLY「{_key}」:只能列 SYNONYMS 裡不在 _SAME_THING 的字自己的說法")

# 仿單常用的短字。模型給的關鍵字裡含有這些字時,這些字也一起找(見 search_terms)。
CORE_WORDS = ["酒", "咖啡", "茶", "牛奶", "乳製品", "葡萄柚", "果汁", "孕", "妊娠", "哺乳", "授乳",
              "駕駛", "機械", "兒童", "小兒", "老年", "過量", "食物", "空腹", "儲存", "冷藏"]

# 仿單裡「這一節沒有資料」的寫法。只有這種句子的節當成沒有內容。
# 實際的寫法很雜(2026-12-03 掃過全部仿單):「目前尚無資訊。」「⽬前尚無資訊」(康熙部首的⽬)、
# 「「目前尚無資訊」」「【目前尚無資訊】」、行尾夾著看不見的 ﻿、「(依文獻記載)：目前尚無資訊。」、
# 「不適用。」「無資料」「NA」。比對前先用 _placeholder_text 把這些外殼拿掉。
_PLACEHOLDER = re.compile(
    r"^(目前|本品|現階段)?(尚無|暫無|並無|無|沒有)(相關|此類|此項|足夠)?(的)?(資訊|資料|內容)?$"
    r"|^(不適用|尚未建立|未知|na|n/a)$|^\(本節沒有文字內容\)$")


def _placeholder_text(line: str) -> str:
    text = unicodedata.normalize("NFKC", line).replace("﻿", "").strip().lower()
    text = re.sub(r"^\(依文獻記載\)\s*[::]?\s*", "", text)
    text = text.strip("「」『』【】[]\"'“” ").rstrip("。.")
    return text.strip("「」『』【】[]\"'“” ")

# 使用者常把劑量和藥名連著講(「除癲達300毫克」),但許可證品名是「除癲達膜衣錠300毫克」,
# 中間隔著劑型,整串去比會查不到。所以把劑量拆出來:用藥名找,再用劑量挑。
_DOSE = re.compile(r"\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)*\s*(?:毫克|公絲|微克|公克|毫升|mg|mcg|ml|g|%|iu)?")

# 使用者會把自己看到的劑型接在藥名後面(「普拿疼錠」「除癲達藥水」),許可證品名卻是
# 「普拿疼膜衣錠」「除癲達口服懸浮液」。左邊是使用者會說的字,右邊是許可證的劑型或品名裡該有的字。
# 用法:整串找不到時,把結尾的劑型字拿掉再找,並只留下劑型相符的品項。
_FORMS = [
    (("眼藥水", "眼藥膏", "眼藥"), "眼"),
    (("膜衣錠", "糖衣錠", "錠劑", "藥丸", "藥片", "錠", "tablets", "tablet", "tabs", "tab"), "錠"),
    (("軟膠囊", "膠囊", "capsules", "capsule", "caps", "cap"), "膠囊"),
    (("注射液", "注射劑", "注射", "針劑", "針", "injection", "inj"), "注射"),
    (("藥水", "糖漿", "口服液", "內服液", "懸浮液", "syrup", "solution", "suspension"), "液|糖漿|懸"),
    (("藥膏", "軟膏", "乳膏", "凝膠", "cream", "ointment", "gel"), "膏|凝膠|乳膠"),
    (("藥布", "貼布", "貼片", "patch"), "布|貼"),
    (("噴劑", "噴霧", "spray"), "噴"),
    (("栓劑", "塞劑"), "栓"),
    (("顆粒", "藥粉", "散劑"), "顆粒|散|粉"),
]

# 品名裡標廠牌用的引號:「"生達" 普除痛錠」。使用者不會說廠牌,比對前要拿掉。
_QUOTE_CHARS = "\"“”〝〞'‶「」『』"
_QUOTED = re.compile(r'["“”〝〞\'‶][^"“”〝〞\'‶]{0,15}["“”〝〞\'‶]')

# 主成分名稱裡的鹽類與形容詞。同一個成分在不同許可證寫法不同:
# 「OSELTAMIVIR」和「OSELTAMIVIR PHOSPHATE」、「QUETIAPINE (AS FUMARATE)」和「QUETIAPINE FUMARATE」。
# 判斷「幾個品項是不是同一個成分」時,這些字不算。
_SALT_WORDS = set((
    "hcl hydrochloride dihydrochloride hbr hydrobromide sodium potassium calcium magnesium "
    "phosphate sulfate sulphate fumarate maleate besylate besilate mesylate mesilate tartrate "
    "citrate acetate succinate nitrate bromide chloride diethylamine anhydrous monohydrate "
    "dihydrate trihydrate hemihydrate hydrate fine coated dense powder micronized granules base"
).split())

# 品名開頭到第一個劑型字(或數字、括號)之前的那一段,當成「藥名」。只給 mentioned() 用。
_NAME_END = re.compile(
    r"膜衣|糖衣|腸溶|持續|緩釋|長效|口溶|咀嚼|發泡|口含|舌下|錠|膠囊|軟膠|顆粒|細粒|散|粉|口服|內服"
    r"|懸浮|懸液|糖漿|溶液|注射|凍晶|針|乳膏|軟膏|藥膏|油膏|凝膠|乳膠|乳液|洗劑|貼片|貼布|藥布"
    r"|噴霧|噴液|噴劑|吸入|滴劑|眼藥|點眼|眼用|點耳|點鼻|栓劑|塞劑|液|水|膏|丸|片|劑|\d|[(\[%]")

_LICENCES = None
_HAS_INSERT = None
_BRANDS = None


def _norm(text: str) -> str:
    """比對用的正規化:全形轉半形、轉小寫、去掉空白。

    許可證資料的品名常用全形數字(「除癲達口服懸浮液６%」),使用者打的是半形;
    英文品名是大寫,使用者常打小寫。不正規化就會查不到。
    """
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def _clean(text: str) -> str:
    """正規化,再拿掉引號(保留引號裡的字)。"""
    return _norm(text).translate({ord(c): None for c in _QUOTE_CHARS})


def _without_maker(text: str) -> str:
    """拿掉引號和引號裡的廠牌:「"生達" 普除痛錠」->「普除痛錠」。"""
    text = _QUOTED.sub("", unicodedata.normalize("NFKC", text or ""))
    return _clean(re.sub(r"\((r|tm)\)|®|™", "", text, flags=re.I))


# 拿掉鹽類之後只剩下這些字的,表示這個成分本身就是一種鹽(碳酸鈣、氫氧化鎂),
# 不能再拿掉「鈣」「鎂」,否則碳酸鈣、碳酸鎂、碳酸鈉都會變成同一個「carbonate」。
_ANION_WORDS = set((
    "carbonate bicarbonate hydroxide oxide gluconate lactate iodide fluoride citrate phosphate sulfate "
    "sulphate acetate chloride bromide nitrate dibasic monobasic tribasic hydrogen dihydrogen"
).split())


def _ingredient_key(item: str) -> str:
    text = re.sub(r"\([^)]*\)?", " ", unicodedata.normalize("NFKC", item)).lower()
    words = re.findall(r"[a-z0-9\-]+", text)
    core = [w for w in words if w not in _SALT_WORDS]
    if not core or all(w in _ANION_WORDS for w in core):
        core = words
    return "".join(core)


def _load():
    global _LICENCES, _HAS_INSERT
    if _LICENCES is None:
        with io.open(LICENCES_PATH, encoding="utf-8") as f:
            _LICENCES = [json.loads(line) for line in f]
        for row in _LICENCES:
            # 每個名字留兩種寫法:含廠牌的、不含廠牌的。使用者兩種都可能說。
            row["_names"] = [_clean(row.get("中文品名")), _without_maker(row.get("中文品名")),
                             _clean(row.get("英文品名")), _without_maker(row.get("英文品名"))]
            row["_digits"] = _norm(row.get("中文品名")) + " " + _norm(row.get("英文品名"))
            items = [x.strip() for x in (row.get("主成分略述") or "").split(";;") if x.strip()]
            row["_ing"] = [_norm(x) for x in items]
            # 沒有列成分的許可證(2,652 張,多是原料藥)不能彼此算成「成分相同」:用許可證字號當成分
            row["_ingset"] = frozenset(_ingredient_key(x) for x in items) or frozenset([row["許可證字號"]])
            zh = _without_maker(row.get("中文品名"))
            end = _NAME_END.search(zh)
            row["_core"] = zh[:end.start()] if end else zh
        _HAS_INSERT = set()
        if os.path.isdir(INSERT_DIR):
            _HAS_INSERT = {name[:-4] for name in os.listdir(INSERT_DIR) if name.endswith(".txt")}
    return _LICENCES, _HAS_INSERT


def _ingredients(row: dict) -> str:
    """許可證資料的主成分用「;;」分隔,而且同一個成分常重複列出(複方的每一顆各列一次)。
    去掉重複、保留原順序,模型和人都比較好讀。"""
    seen = []
    for item in (row.get("主成分略述") or "").split(";;"):
        item = item.strip()
        if item and item not in seen:
            seen.append(item)
    return "、".join(seen) or "(未列)"


def _split_form(key: str):
    """「普拿疼錠」->(「普拿疼」, 「錠」)。結尾不是劑型字就回傳 None。"""
    best = None
    for words, pattern in _FORMS:
        for word in words:
            if key.endswith(word) and len(key) - len(word) >= 2 and (best is None or len(word) > len(best[2])):
                best = (key[:-len(word)], pattern, word)
    return best


def _match(key: str, licences, has_insert) -> list[dict]:
    hits = []
    for row in licences:
        by_name = any(key in name for name in row["_names"])
        by_ingredient = any(key in item for item in row["_ing"])
        if not (by_name or by_ingredient):
            continue
        hits.append({
            "row": row,
            "by_name": by_name,
            # 品名(或成分名)是以這幾個字「開頭」的,才算使用者說的就是它。
            # 只是中間含這幾個字的不算:說「瀉藥」不等於「大正止瀉藥錠」。
            "starts": any(name.startswith(key) for name in row["_names"])
                      or any(item.startswith(key) for item in row["_ing"]),
            "missing": row["許可證字號"] not in has_insert,
        })
    return hits


_UNIT = r"(?:毫克|公絲|微克|公克|毫升|mg|mcg|μg|ml|g|%)?"


def _dose_fits(row: dict, doses: list[str]) -> bool:
    """使用者說的每一個劑量都要在品名裡,而且要整個對上:
    說 5 不能對到「7.5」或「50」;說「5/160」不能對到「5/80」。
    複方的劑量要整組比(「10/10」對「10毫克/10毫克」):拆成單一數字分開比,
    「10/10」裡的兩個 10 都會對到「5毫克/10毫克」裡同一個 10。"""
    for dose in doses:
        parts = [re.escape(p) for p in dose.split("/")]
        pattern = r"(?<![\d.])" + (_UNIT + r"/").join(parts) + r"(?!\d|\.\d)"
        if not re.search(pattern, row["_digits"]):
            return False
    return True


# 使用者說的是「一類藥」,不是某一個藥。資料裡剛好有品名以這幾個字開頭的產品
# (「止痛藥錠300毫克」「胃藥錠」「痔瘡藥膏」「"信東" 人工淚液」),不能因此判定就是它。
# 用廠商家數分不出來(「止痛藥」開頭的只有一家),所以用字面判斷:以「藥」「劑」結尾的,
# 以及下面這幾個常見的統稱。
_CLASS_WORDS = {"人工淚液", "眼藥水", "鈣片", "維他命", "維生素", "綜合維他命", "感冒糖漿", "咳嗽糖漿",
                "胃散", "酸痛貼布", "痠痛貼布", "酸痛藥布", "痠痛藥布", "退燒藥水", "止咳糖漿", "化痰藥"}


def _is_class_word(key: str) -> bool:
    if key in _CLASS_WORDS or re.fullmatch(r"(維他命|維生素)[a-z0-9]*", key):
        return True
    return len(key) <= 6 and key.endswith(("藥", "劑")) and not key.isascii()


def _label(hit: dict) -> str:
    return f"{hit['row']['中文品名']}({hit['row']['許可證字號']})"


_UNIT_DOSE = re.compile(r"\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)*\s*(?:毫克|公絲|微克|公克|毫升|mg|mcg|ml|g|%)", re.I)


def lookup(name: str) -> dict:
    """find_drug 的本體。除了給模型看的文字(text),還回傳程式判斷的結果,給 drug_agent.py 用:

        kind    read        就是這一張(或這幾張成分、劑型相同),可以直接讀 pick 的仿單
                unreadable  知道是哪一張,但仿單只有掃描檔
                ask         分不出是哪一個,要問使用者(reason 說明原因)
                notfound    找不到
        reason  different   找到的品項成分或劑型不同
                loose       沒有品名以這幾個字開頭的藥,只有品名中間含這幾個字的
                dose        這個藥名沒有使用者說的那個劑量
        names   可以列給使用者看的品名

    模型有時會把使用者整句話當成藥名傳進來(實測:「衛格維他命感冒錠,5歲小孩一次吃幾顆」)。
    整串找不到時,從句子裡挑出藥名再找一次,見 _from_sentence。
    """
    if not isinstance(name, str):
        # 模型偶爾傳數字或清單進來(實測過 {"name": 300}),不能讓整輪對話當掉
        name = " ".join(map(str, name)) if isinstance(name, (list, tuple)) else str(name or "")
    info = _lookup_one(name)
    if info["kind"] == "notfound" or info["reason"] in ("loose", "class"):
        better = _from_sentence(name)
        if better is not None:
            return better
    return info


def _from_sentence(text: str):
    """從一句話裡挑出藥名再找。找到可以用的結果才回傳,否則回傳 None(沿用原本的結果)。

    依序試:
      1. 句子裡含有完整的許可證品名(「衛格維他命感冒錠」),取最長的那個
      2. 句子裡含有藥名(mentioned(),「立普妥」),再接上句子裡帶單位的劑量(「20毫克」)
      3. 用標點把句子切開,一段一段找
    只在挑出藥名之後還剩下至少 3 個字時才用(那才像一句話)。
    否則「咳嗽藥水」會被拆成「咳嗽藥」加「水」,又被當成某個藥。
    """
    licences, _ = _load()
    clean = _clean(text)
    candidates = []
    names = set()
    for row in licences:
        for zh in row["_names"][:2]:
            if len(zh) >= 4 and zh in clean and len(clean) - len(zh) >= 3:
                names.add(zh)
    # 用句子裡出現的那一段字去找(不是用某一張許可證的完整品名):同一段字可能是好幾家廠商的品名
    # (「感冒糖漿」),要讓 _lookup_one 照常判斷要不要問。原本用的是「最後看到的那一家」的完整品名,
    # 結果「小孩感冒糖漿一次喝幾毫升」直接判定是「"福元" 感冒糖漿」。
    candidates += sorted(names, key=len, reverse=True)[:1]
    doses = " ".join(_UNIT_DOSE.findall(unicodedata.normalize("NFKC", text or "")))
    for brand in sorted(mentioned(text), key=len, reverse=True)[:1]:
        if len(clean) - len(brand) >= 3:
            candidates.append(f"{brand} {doses}".strip())
    candidates += [piece for piece in re.split(r"[,，、。？?！!；;：:]+", text or "")
                   if len(_clean(piece)) >= 2 and _clean(piece) != clean]
    fallback = None
    for candidate in candidates:
        info = _lookup_one(candidate)
        if info["kind"] == "notfound":
            continue
        info["text"] = f"(「{text}」裡的藥名是「{candidate}」,用它來找)\n" + info["text"]
        if info["reason"] not in ("loose", "class"):
            return info
        fallback = fallback or info
    return fallback


def _lookup_one(name: str) -> dict:
    licences, has_insert = _load()
    info = {"kind": "notfound", "reason": "", "query": (name or "").strip(), "key": "", "doses": [],
            "pick": None, "pick_name": "", "names": [], "total": 0, "licences": [], "candidates": [], "text": ""}
    full = _clean(name)
    if len(full) < 2:
        info["text"] = "【判斷:找不到】請提供至少兩個字的藥名。"
        return info

    # 依序用三種寫法去找,前一種找不到才用下一種:
    #   1. 使用者說的整串(「普拿疼肌立12小時鎮痛乳膠」這種品名本身就帶數字)
    #   2. 拿掉劑量(「除癲達300毫克」->「除癲達」,300 留著等一下挑品項)
    #   3. 再拿掉結尾的劑型字(「普拿疼錠」->「普拿疼」,只留劑型有「錠」的品項)
    # 原本找不到時是從後面一個字一個字去掉再找,結果「高血壓藥」被砍成「高血」,
    # 對到「高血奇錠」,還判定「使用者說的就是它」。現在不這樣做,找不到就是找不到。
    attempts = [(full, [], None, "")]
    # 一組劑量是一個單位:「5/160」是一組,不拆成 5 和 160
    doses = re.findall(r"\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)*", full)
    bare = _DOSE.sub("", full) if doses else full
    if doses and len(bare) >= 2:
        attempts.append((bare, doses, None, ""))
    else:
        bare, doses = full, []
    form = _split_form(bare)
    if form:
        attempts.append((form[0], doses, form[1], form[2]))
    chosen = None
    for attempt in attempts:
        found = _match(attempt[0], licences, has_insert)
        if not found:
            continue
        starts = any(h["starts"] for h in found)
        if chosen is None:
            chosen = (attempt, found)
            if starts:
                break
        elif starts and attempt[2] is None:
            # 整串只對到別的品名的「中間」(「脈優5毫克」對到「脂脈優5毫克/10毫克」),
            # 拿掉劑量後卻有品名以它開頭(「脈優錠5毫克」):後者才是使用者說的。
            chosen = (attempt, found)
            break
    (key, doses, form_pattern, form_word), hits = chosen or (attempts[-1], [])
    info["key"], info["doses"] = key, doses
    if not hits:
        info["text"] = (f"許可證資料裡找不到品名或成分含「{name}」的藥品。\n"
                        "【判斷:找不到】可能是藥名打錯,或使用者說的是俗稱、藥的種類(例如「高血壓藥」)。"
                        "不要猜是哪個藥。請使用者看藥袋或藥盒上印的完整藥名。")
        return info

    # pool:使用者說的可能是哪些品項。一步一步縮小。
    pool = [h for h in hits if h["starts"]]
    note = []
    if key != full:
        note.append(f"許可證品名沒有完整的「{name}」,改用「{key}」去找")
    reason = ""
    # 使用者打的正好是某個品項的完整品名(照著藥袋打的,例如「庫魯化錠」),就是那一個
    # (「人工淚液」這種常見統稱除外:剛好有一家的品名就叫這四個字,但使用者說的多半是別家的)
    exact = [h for h in pool if full in h["row"]["_names"][:2]] if full not in _CLASS_WORDS else []
    if exact:
        pool = exact
        note.append(f"「{name}」正好是完整品名")
    if not pool:
        reason = "loose"
    elif exact:
        pass
    elif _is_class_word(key):
        # 說的是一類藥(「止痛藥」「胃藥」「維他命C」),不是某一個藥
        reason = "class"
    elif (not key.isascii() and all(h["row"]["_core"] != key for h in pool)
          and any(h["by_name"] and not h["starts"] for h in hits)):
        # 說的只是某些品名的「開頭」,而別的品名中間也有這幾個字:
        # 「伏冒」是一般人對「普拿疼伏冒」的叫法,卻剛好是另一家「伏冒能綜合感冒膠囊」的開頭。
        reason = "loose"
    if not reason and form_pattern:
        fits = [h for h in pool if re.search(form_pattern, h["row"]["劑型"] + h["row"]["中文品名"])]
        if fits:
            pool = fits
            note.append(f"只留劑型是「{form_word}」的品項")
        else:
            # 使用者說了劑型(「脈優藥水」),但這個藥沒有這種劑型。原本是不理會劑型、照樣讀錠劑的仿單。
            reason = "form"
    if not reason and doses:
        fits = [h for h in pool if _dose_fits(h["row"], doses)]
        if fits:
            pool = fits
            note.append(f"只留品名含 {'、'.join(doses)} 的品項")
        else:
            # 沒有這個劑量。品名裡沒寫劑量的品項(「庫魯化錠」)也不能直接當成是它:
            # 原本會這樣做,結果「庫魯化2000毫克」直接讀了「庫魯化錠」。列出來請使用者自己對。
            reason = "dose"

    def order(hit):
        return (not hit["by_name"], hit["missing"], len(hit["row"]["中文品名"]))

    pool.sort(key=order)
    chosen = {id(h) for h in pool}
    rest = sorted((h for h in hits if id(h) not in chosen), key=lambda h: (not h["starts"],) + order(h))
    shown = (pool + rest)[:MAX_CANDIDATES]

    lines = [f"品名或成分含「{key}」的有效許可證共 {len(hits)} 張"
             + (f"({';'.join(note)})" if note else "")
             + (f",以下列出前 {len(shown)} 張:" if len(hits) > len(shown) else ":")]
    for hit in shown:
        row = hit["row"]
        lines.append(
            f"- 許可證字號:{row['許可證字號']}|中文品名:{row['中文品名']}|英文品名:{row['英文品名']}"
            f"|主成分:{_ingredients(row)}|劑型:{row['劑型']}|類別:{row['藥品類別']}"
            f"|仿單:{'讀不到(沒有文字版)' if hit['missing'] else '可以讀'}"
        )
    if len(hits) > len(shown):
        lines.append("沒列出的品項還有很多。如果上面沒有使用者說的那個,請用更完整的藥名再找一次。")

    # 「要用哪一張、還是要問使用者」由程式判斷,寫成一句明確的指示放在結果最後。
    # 原本只把候選品項列出來讓模型自己決定,實測同一個問題它有時直接用對的那一張,
    # 有時明明只有一張品名含 300,卻反問使用者是哪一種。規則是明確的,不需要交給模型:
    #   1. 只剩一張                              -> 就是它
    #   2. 剩下的幾張主成分和劑型都相同(只差劑量或包裝) -> 讀第一張讀得到仿單的,並告知使用者
    #   3. 主成分或劑型不同                        -> 一定要問使用者,不能挑
    # 第 2 條要連劑型都相同:同一個藥名的錠劑和注射劑、陰道栓劑和口服膠囊,用法完全不同,
    # 仿單也不同,不能因為成分一樣就隨便讀一張。
    ask_tail = ("現在不要讀仿單、也不要回答藥品內容。請使用者說明是哪一個品項,"
                "或請他看藥袋、藥盒上印的完整藥名;使用者回答之後,用他說的完整藥名重新呼叫 find_drug。")
    info["total"] = len(pool) or len(hits)
    info["names"] = [h["row"]["中文品名"] for h in (pool or shown)][:MAX_CANDIDATES]
    # 全部候選的許可證(不截斷)。drug_agent.py 用它判斷「要問」的藥其實前面已經確定過了:
    # 前一句問「除癲達300毫克」,這一句說「除癲達吃了會想睡嗎」,不必再問是哪一種。
    info["candidates"] = [h["row"]["許可證字號"] for h in (pool or shown)]
    if reason in ("loose", "class", "dose", "form"):
        info.update(kind="ask", reason=reason)
    if reason == "loose":
        verdict = (f"【判斷:要問使用者】「{key}」不是哪一個藥的完整名字:上面的品項只是品名的開頭或中間"
                   f"含這幾個字,不一定是使用者說的藥。" + ask_tail)
    elif reason == "class":
        verdict = (f"【判斷:要問使用者】「{key}」是一類藥的統稱,不是某一個藥的名字。"
                   "上面的品項只是品名剛好用了這幾個字。" + ask_tail)
    elif reason == "form":
        verdict = (f"【判斷:要問使用者】「{key}」沒有「{form_word}」這種劑型(有哪些劑型見上面)。"
                   "不要改讀別種劑型的仿單。" + ask_tail)
    elif reason == "dose":
        verdict = (f"【判斷:要問使用者】品名以「{key}」開頭的品項裡,沒有 {'、'.join(doses)} 這個劑量"
                   "(有哪些劑量見上面的品名)。不要自己挑一個相近的。" + ask_tail)
    else:
        same = (len({h["row"]["_ingset"] for h in pool}) == 1
                and len({h["row"]["劑型"] for h in pool}) == 1)
        readable = [h for h in pool if not h["missing"]]
        if len(pool) > 1 and not same:
            info.update(kind="ask", reason="different")
            verdict = ("【判斷:要問使用者】這些品項的主成分或劑型不同,從藥名分不出使用者指的是哪一個。"
                       + ask_tail)
        elif not readable:
            info.update(kind="unreadable", pick_name=pool[0]["row"]["中文品名"])
            verdict = (f"【判斷:讀不到】使用者說的是 {_label(pool[0])},但它沒有文字版的仿單,讀不到。"
                       "請告訴使用者這個藥的說明書目前讀不到,請他詢問藥師。不要改讀別的品項。")
        else:
            pick = readable[0]
            info.update(kind="read", pick=pick["row"]["許可證字號"], pick_name=pick["row"]["中文品名"],
                        licences=[h["row"]["許可證字號"] for h in readable])
            if len(pool) == 1:
                verdict = (f"【判斷:直接讀】使用者說的就是 {_label(pick)}。不需要再問使用者,"
                           f"直接用許可證字號 {info['pick']} 讀仿單。")
            else:
                verdict = (f"【判斷:直接讀】這 {len(pool)} 個品項主成分和劑型都相同,只差劑量或包裝。"
                           f"不需要再問使用者,直接用許可證字號 {info['pick']} 讀 {_label(pick)} 的仿單,"
                           "回答時告訴使用者你查的是這一個品項。")
    lines.append(verdict)
    info["text"] = "\n".join(lines)
    return info


def find_drug(name: str) -> str:
    """用藥名(中文品名、英文品名或成分名)找許可證。"""
    return lookup(name)["text"]


def _brands() -> dict:
    """藥名 -> 這個藥名的許可證字號。只給 mentioned() 用。

    藥名取品名開頭到劑型字之前的那一段(「普拿疼膜衣錠」->「普拿疼」),以及它 3 個字以上的開頭。
    怎麼分辨「藥名」和「一般的詞」:看有幾家廠商用它。「普拿疼」只有一家,是藥名;
    「感冒」開頭的品名有 36 家廠商,是一般的詞。超過五家的不收(門檻不能太低:「普拿疼」因為公司改名、換代理商,在資料裡就算成四家)。
    兩個字的也不收:「痛風」「平安」「活力」都是只有一家廠商在用的品名開頭,但更常是一般的詞。
    """
    global _BRANDS
    if _BRANDS is None:
        licences, _ = _load()
        makers = collections.defaultdict(set)
        owners = collections.defaultdict(set)
        for row in licences:
            zh = _without_maker(row.get("中文品名"))
            end = _NAME_END.search(zh)
            core = zh[:end.start()] if end else zh
            keys = [core[:n] for n in range(3, min(len(core), 12) + 1)]
            # 英文取第一個字(「Panadol Migraine Tablets」->「panadol」)
            english = _QUOTED.sub("", unicodedata.normalize("NFKC", row.get("英文品名") or "")).lower()
            word = re.match(r"\s*([a-z]{4,})(?![a-z])", english)
            if word:
                keys.append(word.group(1))
            for key in keys:
                makers[key].add(row.get("申請商名稱"))
                owners[key].add(row["許可證字號"])
        _BRANDS = {key: owners[key] for key in makers if len(makers[key]) <= 5}
    return _BRANDS


def mentioned(text: str) -> dict:
    """一段話裡提到了哪些藥名。回傳 {藥名: 許可證字號的集合}。

    drug_agent.py 用它做最後一道檢查:使用者問的是一個還沒查過仿單的藥,
    模型卻沒有去查就回答,那個回答不能交給使用者。
    這只是保險,抓不到全部(俗稱、打錯字、兩個字的藥名都抓不到),也會把少數一般的詞當成藥名;
    當成藥名的後果只是多要求模型查一次,所以寧可多抓。
    """
    brands = _brands()
    found = {}
    clean = _clean(text)
    i = 0
    while i < len(clean):
        for n in range(min(12, len(clean) - i), 2, -1):
            piece = clean[i:i + n]
            if piece in brands and not piece.isascii():
                found[piece] = brands[piece]
                i += n - 1
                break
        i += 1
    for word in re.findall(r"[a-z]{4,}", unicodedata.normalize("NFKC", text or "").lower()):
        if word in brands:
            found[word] = brands[word]
        elif word in _ingredient_words():
            # 英文成分名(「acetaminophen」)也是在說某一類藥。用很多家的藥都有,所以不在 brands 裡。
            found[word] = _ingredient_words()[word]
    return {name: licences for name, licences in found.items() if not _not_drug_word(name)}


# 品名開頭剛好是這些詞的藥很少,所以會被當成藥名;但病人說這些詞時,說的是身體、疾病或飲食。
# 實測「我有甲狀腺亢進,可以吃除癲達嗎」被當成問了兩個藥,程式要求兩個都讀,結果回「還沒每個藥都讀到」。
NOT_DRUG_WORDS = {"甲狀腺", "高血壓", "低血壓", "糖尿病", "膽固醇", "尿酸", "偏頭痛", "胃潰瘍", "氣喘",
                  "過敏性", "心臟病", "腎臟病", "肝臟病", "腸胃炎", "便秘", "失眠"}


def _not_drug_word(word: str) -> bool:
    """這個詞是病人問的事(咖啡因、葡萄柚)或身體、疾病,不是藥名。"""
    word = _norm(word)
    topic = {_norm(w) for key, values in SYNONYMS.items() for w in [key] + values}
    topic |= {_norm(w) for w in CORE_WORDS} | {_norm(w) for w in NOT_DRUG_WORDS}
    return word in topic


_INGREDIENT_WORDS = None


def _ingredient_words() -> dict:
    """英文成分名 -> 含這個成分的許可證字號。只收 6 個字母以上、不是鹽類的字。"""
    global _INGREDIENT_WORDS
    if _INGREDIENT_WORDS is None:
        licences, _ = _load()
        words = collections.defaultdict(set)
        for row in licences:
            for item in row["_ing"]:
                for word in re.findall(r"[a-z]{6,}", item):
                    if word not in _SALT_WORDS and word not in _ANION_WORDS:
                        words[word].add(row["許可證字號"])
        _INGREDIENT_WORDS = dict(words)
    return _INGREDIENT_WORDS


def drug_words(licences) -> set[str]:
    """這幾張許可證的藥「會被怎麼稱呼」:中文藥名、英文品名的第一個字、英文成分名。

    drug_agent.py 用來判斷:問兩個藥能不能一起吃時,在 A 藥的仿單裡找 B 藥的名字,算是找過使用者問的事。
    """
    licences = set(licences or [])
    rows, _ = _load()
    words = set()
    for row in rows:
        if row["許可證字號"] not in licences:
            continue
        if row["_core"]:
            words.add(row["_core"])
        english = re.match(r"\s*([a-z]{4,})", _QUOTED.sub("", unicodedata.normalize("NFKC", row.get("英文品名") or "")).lower())
        if english:
            words.add(english.group(1))
        for item in row["_ing"]:
            words.update(w for w in re.findall(r"[a-z]{6,}", item) if w not in _SALT_WORDS)
    return words


_INGREDIENT_TOKENS = None


def ingredient_word(word: str) -> bool:
    """word 是不是某一張許可證(哪一張都可以)主成分裡的一個英文字:「Clopidogrel」「levocetirizine」「atorvastatin」。
    _ingredient_words 的字是拿掉空格後的整串(「clopidogrelhydrogensulfate」),單獨的成分名不在裡面:
    31b 寫「保栓通（Clopidogrel）的說明書沒有提到…」,括號裡的成分名以前不算藥名,自成一小段被當成多說的話,
    正確的回答換成固定回覆(第十次審查)。"""
    global _INGREDIENT_TOKENS
    if _INGREDIENT_TOKENS is None:
        rows, _ = _load()
        _INGREDIENT_TOKENS = {w for row in rows for w in re.findall(
            r"[a-z]{4,}", unicodedata.normalize("NFKC", row.get("主成分略述") or "").lower())}
    return unicodedata.normalize("NFKC", word or "").lower() in _INGREDIENT_TOKENS


def ingredient_names(licences) -> list[str]:
    """這幾張許可證的英文成分名,拿掉鹽類:「AMLODIPINE BESYLATE」-> amlodipine、
    「ATORVASTATIN CALCIUM (2:1) TRIHYDRATE」-> atorvastatin。複方每個成分一個。

    仿單寫到別的藥,多半用成分名:立普妥的仿單在藥物動力學的表裡寫「Amlodipine 10毫克」,不寫「脈優」。
    drug_agent.py 判斷「A 藥的仿單沒有提到 B 藥」有沒有根據、程式自己在 A 藥的仿單找 B 藥時用。
    (drug_words 的成分名是拿掉空格後的整串「amlodipinebesylate」,拿來比對可以,拿來搜仿單找不到。)
    """
    licences = set(licences or [])
    rows, _ = _load()
    names = []
    for row in rows:
        if row["許可證字號"] not in licences:
            continue
        for item in (row.get("主成分略述") or "").split(";;"):
            words = [w for w in re.findall(r"[a-z]{5,}", unicodedata.normalize("NFKC", item).lower())
                     if w not in _SALT_WORDS and w not in _ANION_WORDS]
            if words:
                names.append(words[0])
    return list(dict.fromkeys(names))


def insert_text(licence: str) -> str:
    """整份仿單的內文(找不到就是空字串)。drug_agent.py 判斷「找的字是不是另一個藥的名字」時用。"""
    resolved = _resolve_licence(licence)
    if resolved is None:
        return ""
    _, sections = _read_insert(resolved)
    return "\n".join(content for _, content in sections)


def _resolve_licence(licence: str) -> str | None:
    """模型抄許可證字號時偶爾會抄錯格式(多空白、全形半形不同)。正規化後再比一次。"""
    _, has_insert = _load()
    licence = str(licence or "")
    if licence in has_insert:
        return licence
    key = _norm(licence)
    for candidate in has_insert:
        if _norm(candidate) == key:
            return candidate
    return None


def _read_insert(licence: str):
    """回傳(品名, [(大節標題, 內文)])。"""
    with io.open(os.path.join(INSERT_DIR, f"{licence}.txt"), encoding="utf-8") as f:
        text = f.read()
    name = re.search(r"^中文品名:(.*)$", text, re.M)
    body = text.split("【仿單內容】", 1)[1]
    sections = []
    for block in re.split(r"^## ", body, flags=re.M)[1:]:
        title, _, content = block.partition("\n")
        sections.append((title.strip(), content.strip()))
    return (name.group(1).strip() if name else ""), sections


def _no_insert(licence: str) -> str:
    licences, _ = _load()
    if any(row["許可證字號"] == licence for row in licences):
        return (f"{licence} 有許可證,但它沒有文字版的仿單,目前讀不到。"
                "請如實告訴使用者這個藥的說明書目前讀不到,並請他詢問藥師。不要用其他藥的仿單代替。")
    return f"找不到許可證字號「{licence}」。請先用 find_drug 找到正確的許可證字號,再照抄過來。"


def _is_content_heading(lines: list[str], i: int) -> bool:
    """「### 」開頭的這一行,其實是內文。

    轉檔時把「x.y 文字」排成兩格的列都當成小節標題。有些仿單整節都這樣排,每一條禁忌就是一個
    「小節標題」,底下沒有內文(「### 4.1 服用本劑時請勿飲酒」「### 4.2 重症肌無力」)。
    把它們當標題略過,整節就被誤判成「沒有內容」:實測 561 份仿單、716 節(其中 261 節是禁忌)。
    判斷:底下沒有內文,而且這一行不是短短的標題(像句子、或含勿、禁、不、應、請)。
    """
    following = next((line for line in lines[i + 1:] if line.strip()), "")
    if following and not following.startswith("### "):
        return False
    text = re.sub(r"^\d+(\.\d+)*\s*", "", lines[i][4:])
    return len(text) > 8 or bool(re.search(r"[。,，、;；]|勿|禁|不|應|請|孕|酒", text))


def _is_blank(content: str) -> bool:
    """這一節是不是只有小節標題和「目前尚無資訊」這類句子。"""
    lines = content.split("\n")
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        if line.startswith("### "):
            if _is_content_heading(lines, i):
                return False
            continue
        if not _PLACEHOLDER.match(_placeholder_text(line)):
            return False
    return True


def _clip(line: str, key: str, limit: int) -> str:
    """把一行截到 limit 個字以內,但一定留住關鍵字所在的那一段。"""
    if len(line) <= limit:
        return line
    at = _norm(line).find(key) if key else -1
    # _norm 會去掉空白,位置只是大約;往前多留一點
    start = max(0, min(at, len(line)) - limit // 2) if at >= 0 else 0
    piece = line[start:start + limit]
    return ("…" if start else "") + piece + ("…" if start + limit < len(line) else "")


# 含有使用者問的那個字、意思卻不相干的詞。找「茶」不算找到「兒茶酚胺」:脈優的仿單只有「兒茶酚胺」,
# 找「茶」卻「找到」一處,正確的「說明書沒有提到喝茶」被擋掉;反過來「說明書沒有禁止配茶,可以配茶喝」
# 被當成在轉述讀到的原文,帶著出處交出去(第八次審查。掃全部仿單:只靠這些詞「找到」茶的 233 份、酒 166 份、菸 103 份)。
# 不收「避孕」:「治療期間應採取有效避孕措施」是在講懷孕的風險,問懷孕時要算找到。
# 不收「兒茶素」:那是茶葉的成分。
UNRELATED_WORDS = ["兒茶酚", "茶鹼", "茶匙", "茶色", "茶苯", "茶樹",          # 兒茶酚胺、茶鹼(藥)、一茶匙、茶色尿/茶色玻璃瓶、茶樹精油
                   "酒石", "酒渣", "酒精棉", "酒精擦拭", "酒精消毒",          # 酒石酸鹽、酒渣鼻、注射前的消毒
                   "菸鹼",                                                  # 菸鹼酸、菸鹼醯胺(維生素)、菸鹼性受體
                   # 剝半、磨粉那兩組的字出現在不相干的詞裡(第九次審查):遲發性運動困難「噘嘴及咀嚼動作」(7 份)、
                   # 「頰-舌咀嚼症狀」(2 份)、不良反應表的「咀嚼困難」「咀嚼障礙」、「粉碎性骨折」(14 份)、
                   # 藥名「心律整錠」(5 份:心律整錠自己賦形劑那一行、腎上腺素注射筆的「例如心律整錠等β阻斷劑」)、
                   # 「對半衰期無影響」「對半乳糖血症」「對半夜安全性」(14 份)。
                   # 穩舒眠、心律整錠問能不能剝半,整份只有這些行「找到」,對的「說明書沒有提到能不能剝半」被擋下。
                   "咀嚼動作", "舌咀嚼", "咀嚼困難", "咀嚼障礙", "粉碎性", "心律整錠", "對半衰", "對半乳", "對半夜"]

# 交通工具的字只有前面接著駕、騎、操作這類動作時,講的才是開車(第九次審查)。第八次審查把汽車、機車併進開車那一組,
# 眼藥水「請勿置於汽車內或暖氣器具附近」、咳嗽藥「油煙及汽機車、工廠排放之廢氣」、防蚊液「油漆表面(包括汽車)」、
# 洗眼液「機車族」都被當成找到開車:對的「說明書沒有提到能不能開車」被擋下,「說明書沒有禁止開車,可以開車」反而被當成轉述原文。
# 掃全部仿單:找開車只靠這種行「找到」的 24 份;只靠交通工具的字、真的在講開車的 5 份
# (阿片酊「應禁止操作汽車」、復鬱平「病人操作危險機器，包括汽車時」)照常算。
_VEHICLES = ("汽車", "機車", "摩托車", "腳踏車", "自行車", "單車")
_VEHICLE_USE = re.compile(r"駕|騎|操作|操縱|從事|乘坐|開(?=汽車|機車|摩托車|自行車|腳踏車|單車)")


def has_term(text: str, term: str) -> bool:
    """term 有沒有出現在 text 裡(兩個都要先 _norm)。出現在不相干的詞裡(找「茶」碰到「兒茶酚胺」)不算;
    term 本身就是那個詞、或比它長(找「茶鹼」),照常算。交通工具的字要前面有駕、騎、操作才算(見 _VEHICLE_USE)。"""
    if not term or term not in text:
        return False
    for word in UNRELATED_WORDS:
        if term != word and term in word and word in text:
            text = text.replace(word, "\x00")
    if term in _VEHICLES:
        return any(_VEHICLE_USE.search(text[max(0, at.start() - 12):at.end()])
                   for at in re.finditer(re.escape(term), text))
    return term in text


def _passages(sections, keys: list[str], skip=(), brief: bool = False):
    """在仿單裡找關鍵字,回傳 [(所在的節, 段落文字)]。

    一處 = 含關鍵字的那一行,前後各帶一行。相鄰或重疊的幾處接成一段
    (例如小標題「[酒精]」和它下一行的內文都含關鍵字),否則第二段會只剩不含關鍵字的尾巴。
    含關鍵字的行完整保留(太長才截,截的時候留住關鍵字);前後帶的行只留 200 字。
    節名本身含關鍵字時(找「禁忌」,有一節就叫「4 禁忌」),回傳那一節的開頭。
    brief=True(read_insert 附帶的句子用):只要含關鍵字的那一行,不帶前後行,也不看節名。
    """
    def plain(line):
        return line[4:] if line.startswith("### ") else line

    found = []
    for title, content in sections:
        if title in skip:
            continue
        lines = content.split("\n")
        if not brief and any(key in _norm(title) for key in keys):
            head, size = [], 0
            for line in lines:
                if size + len(line) > 600 and head:
                    break
                head.append(_clip(plain(line), "", 600))
                size += len(line)
            more = f"\n(這一節共 {len(content)} 字,以上是開頭。要讀整節請用 read_insert。)" if len(head) < len(lines) else ""
            found.append((title, "\n".join(head) + more))
            continue
        groups = []   # [開始行, 結束行, {含關鍵字的行: 關鍵字}, 小節標題, {引出清單的行}]
        sub = ""
        for i, line in enumerate(lines):
            if line.startswith("### "):
                sub = line[4:]
            key = next((k for k in keys if has_term(_norm(line), k)), None)
            if key is None:
                continue
            start, end = max(i - 1, 0), min(i + 1, len(lines) - 1)
            lead = set()
            if brief:
                start = end = i
                if line.startswith("- "):
                    # 只給一行時,清單的一項也要帶引出它的那句話:實測「- 與強效 CYP3A4 抑制劑併用(見第 7 節);」
                    # 單獨出現,看不到上面的「不建議在以下情形下使用 NURTEC:」
                    lead = _list_lead(lines, i)
            elif line.startswith("### "):
                start, end = i, min(i + 3, len(lines) - 1)   # 小節標題:帶後面幾行,不帶前一行
            elif line.startswith("- "):
                # 清單裡的一項:這一項是什麼意思,要看引出這個清單的那句話,不是看前後行。
                # 實測找「葡萄柚」:那一項「- 某些在葡萄柚汁中的flavonoids」屬於「會增加 felodipine 血中濃度」
                # 的清單,原本帶出的下一行卻是下一個清單的標題「導致felodipine血中濃度降低的交互作用」,
                # 模型照著講成「葡萄柚汁會讓濃度降低」,意思整個相反。
                lead = _list_lead(lines, i)
                if end > i and _list_ends_after(lines, i):
                    end = i   # 清單到這裡結束,下一行是下一段的標題,不帶
            if groups and start <= groups[-1][1] + 1:
                groups[-1][1] = max(groups[-1][1], end)
                groups[-1][2][i] = key
                groups[-1][4] |= lead
            else:
                groups.append([start, end, {i: key}, "" if line.startswith("### ") else sub, lead])
        for start, end, marks, sub, lead in groups:
            head = sorted(j for j in lead if j < start)
            # 引出清單的句子很長時留結尾:「…並且符合下列任一情況時,應停用 REVOLADE:」這半句在最後面
            # brief 的引言標成「〔上一句〕」(read_insert 靠它分出哪幾行是引言)。
            # 「…」只在真的截短時加:drug_check 靠它判斷引言開頭的數字是不是被切掉一半(「…~150 mg」原文是 50~150)
            text = "\n".join((BRIEF_LEAD + _clip_end(plain(lines[j]), 60)) if brief
                             else _clip_end(plain(lines[j]), 200) for j in head)
            if head and head[-1] + 1 < start and not brief:
                text += "\n…"
            body = "\n".join(_clip(plain(lines[i]), marks[i], 300 if brief else 1000) if i in marks
                             else _clip(plain(lines[i]), "", 200) for i in range(start, end + 1))
            found.append((title + (f" > {sub}" if sub else ""), (text + "\n" + body) if text else body))
    return found


BRIEF_LEAD = "〔上一句〕"


def _clip_end(line: str, limit: int) -> str:
    return line if len(line) <= limit else "…" + line[-limit:]


# 轉檔後各種寫法的清單項目、表格列、圖片記號:「-X」「• 」「o 」「1.」「1)」「1、」「(1)」「a.」「一、」「①」「|」「[此處…]」。
# 這些行接在清單後面時,是清單的子項目或內容,不是下一段的標題。
_ITEM_LINE = re.compile(r"\s*(?:[-*•．‧・·◎※●○■□◆◇★☆▪➢>|\[【]|o\s|[0-9０-９]{1,2}[.)、．）](?![0-9])"
                        r"|[(（][0-9０-９一二三四五六七八九十a-zA-Z]{1,2}[)）]|[a-zA-Z][.)]\s|[一二三四五六七八九十]+[、．.]|[①-⑳])")
# 回頭講上面那個清單的句子(「如果上述任何情況下適用,可調整…劑量」):屬於這個清單
_BACK_TO_LIST = re.compile(r"(?:如果|若|如)?(?:有)?(?:上述|以上|上列|前述|這些|此類|這類|如上)")
# 引出清單的句子
_INTRO = re.compile(r"[：:]\s*$|下列|如下|例如|包括")


def _heading_like(line: str) -> bool:
    """短短一行、沒有句號(「導致felodipine血中濃度降低的交互作用」),或以冒號結尾、引出下一個清單的句子。"""
    text = line.strip()
    if re.search(r"[：:]$", text):
        return True
    return len(_norm(text)) <= 40 and not re.search(r"[。．.!！?？；;，,、)）」』\]】]$", text)


def _list_ends_after(lines: list[str], i: int) -> bool:
    """第 i 行是清單的一項:下一行是不是下一段的標題(要拿掉,不要接在這一項底下)。

    只拿掉像標題的下一行:短短一句沒有句號、或以冒號結尾引出另一個清單的句子(前面有編號、符號也一樣)。
    其餘的下一行照舊帶出來 —— 審查時實測,只要不是「- 」就拿掉,會拿掉這一項自己的內文
    (「- 老年人」底下那一段、「- 兒童:」底下那一句)、子項目、表格、接著沒講完的半句,
    以及「如果上述任何情況下適用…」這種回頭講清單的句子:語料裡 1,144 行內容因此不見,其中 302 行有安全相關的字。"""
    if i + 1 >= len(lines):
        return False
    hit, nxt = lines[i].rstrip(), lines[i + 1].strip()
    if re.search(r"[：:，,、及與和或(（]$", hit):
        return False   # 這一項還沒講完,或底下是它的子項目(「- 在下列情況應密切觀察兒童48小時:」)
    if lines[i + 1].startswith("### "):
        return True    # 下一個小節
    if (not nxt or lines[i + 1].startswith("- ") or nxt.startswith(("|", "[", "【")) or re.match(r"[、，,；;)）]", nxt)
            or _BACK_TO_LIST.match(nxt)):
        return False   # 同一個清單的下一項、表格、圖片記號、接著上一行沒講完的話、回頭講這個清單的句子
    # 「2. 有下列情形者,使用前請洽醫師診治」「● 當抗雄性素使用治療…」:編號、符號後面是標題,一樣是下一段
    if not _heading_like(_ITEM_LINE.sub("", nxt, count=1) if _ITEM_LINE.match(nxt) else nxt):
        return False   # 完整的句子:這一項的內文,或接在清單後面的說明
    # 短短的標籤(「- 老年人」「- 抗生素」),而且不是接在一連串項目後面:下一行短句多半是它的內文
    label = len(_norm(hit)) <= 30 and not re.search(r"[。．.!！?？；;]$", hit)
    if label and not re.search(r"[：:]$", nxt) and not (i > 0 and lines[i - 1].startswith("- ")):
        return False
    return True


def _list_lead(lines: list[str], i: int) -> set[int]:
    """第 i 行是清單的一項(「- 」開頭):回傳引出這個清單的那一兩行的行號。
    清單上面那一行只是「例如:」「包括:」這種短句時,再往上帶一行(真正說明這個清單的那句話)。

    往上找的時候:
    - 轉檔把巢狀清單攤平成一層,上一層的項目(「- 在缺乏特別的評估下,下列病人不應使用保諾錠:」)也是「- 」開頭。
      遇到以冒號結尾、底下直接接著「- 」的項目,它就是引出這一項的那句話,停在那裡。
      審查實測原本會越過它、找到外層清單的「5.1.5 謹慎使用」,「不應使用」變成「謹慎使用」。
    - 「- 標籤」「內文」一項一項交錯的清單(「- 肝功能損害者」「目前尚未研究…不建議…」「- 老年人」),
      上一行是上一項的內文,不是引出清單的句子,要跳過一對一對的「標籤、內文」往上找。
    - 「(依文獻記載)」這種註記跳過;表格列、回頭講上一個清單的句子(「上方列出的藥物應謹慎使用」)不當作引言。"""
    def body(line: str) -> bool:
        # 上一項的內文:完整的句子。短短沒有句號的(「併用時應小心者」)、以冒號結尾的,是下一個清單的標題,不是內文
        return bool(line.strip()) and not line.startswith("### ") and not _heading_like(line)

    def labelled(line: str) -> bool:
        # 「- 酒精:對部分病人而言…」:前面是標籤、冒號後面還有內容
        return bool(re.match(r"-\s*[^：:。]{1,25}[：:]\s*\S", line))

    hit = lines[i]
    alternating = i >= 2 and not lines[i - 1].startswith("- ") and lines[i - 2].startswith("- ") and body(lines[i - 1])
    crossed_label = False
    j = i
    while j > 0:
        above = lines[j - 1]
        if above.startswith("- "):
            # 以冒號結尾、底下直接接著「- 」項目的,是上一層;底下接的是內文的,是「- 兒童:」這種標籤。
            # 攤平之後分不出子清單在哪裡結束,所以只在像子項目的時候才算:緊接在它下面、或是短短一項;
            # 自己也以冒號結尾的、和它一樣寫成「標籤:內容」的,是同一層的另一項
            # (實測「- CYP3A4 抑制劑:…包括:」底下幾項之後的「- 酒精:…」不是 CYP3A4 抑制劑)。
            if re.search(r"[：:]\s*$", above) and lines[j].startswith("- "):
                if (not crossed_label and not re.search(r"[：:]\s*$", hit) and not (labelled(above) and labelled(hit))
                        and (j == i or all(len(_norm(lines[x])) <= 40 for x in range(j, i + 1)))):
                    return {j - 1}
                # 分不出這一項屬於哪一層:寧可不給引言,也不要給錯的
                # (實測「- 酒精:…」往上越過「- CYP3A4 抑制劑:…」會接到「誘導劑…例如:」;
                #  Amisulpride 禁忌裡「- 嚴重腎功能不全者」往上會接到「- 與下列可能誘發torsade de pointes的藥物併用:」,
                #  中間隔著一句長長的「已知有或懷疑有泌乳激素相關腫瘤的病人…」,子清單其實早就結束了)
                return set()
            if j < i and labelled(above):
                crossed_label = True
            j -= 1
            continue
        if alternating and j >= 2 and lines[j - 2].startswith("- ") and body(above):
            j -= 1
            continue
        break
    k = j - 1
    if k >= 0 and re.fullmatch(r"\s*[(（][^()（）]{0,12}[)）]\s*[：:]?\s*", lines[k]):
        k -= 1   # 「(依文獻記載)」
    if k < 0 or lines[k].startswith(("- ", "|")) or re.search(r"上方|上述|上列|前述|以上(?:列出|所列)", lines[k]):
        return set()
    if alternating and not (lines[k].startswith("### ") or re.search(r"[：:]\s*$", lines[k])):
        # 交錯的清單,內文常常不只一行,停下來的那一行多半是更上面一項的內文,不是引言:寧可不帶
        return set()
    lead = {k}
    short = lines[k].strip()
    if (len(_norm(short)) <= 6 and re.search(r"[：:]$|例如|如下|包括|^如", short) and k >= 1
            and not lines[k - 1].startswith(("- ", "|"))):
        lead.add(k - 1)
    return lead


# 小節標題含這些字的,底下列的是「不可以用」的情形(指示藥仿單是「3.1 有下列情形者,請勿使用」)
_BAN_HEADING = re.compile(r"禁忌|請勿|勿使用|不可使用|不得使用|不能使用|禁用|不宜使用")


def _bans(sections, keys: list[str]):
    """列在「禁忌」節,或「請勿使用」這類小節底下,而且含關鍵字的那幾行。回傳 [(所在的節, 那一行)]。"""
    found = []
    for title, content in sections:
        sub = ""
        for line in content.split("\n"):
            if line.startswith("### "):
                sub = line[4:]
                # 禁忌一節裡寫成小節標題的條目(「### 4.2 孕婦」)本身就是禁忌,也要算
                key = next((k for k in keys if has_term(_norm(sub), k)), None) if "禁忌" in title else None
                if key:
                    found.append((title, _clip(sub, key, 300)))
                continue
            if not ("禁忌" in title or _BAN_HEADING.search(sub)):
                continue
            key = next((k for k in keys if has_term(_norm(line), k)), None)
            if key:
                found.append((title + (f" > {sub}" if sub else ""), _clip(line, key, 300)))
    return found


def read_insert(licence: str, topic: str) -> str:
    """讀某一張許可證的仿單裡,和某個主題有關的大節。"""
    resolved = _resolve_licence(licence)
    if resolved is None:
        return _no_insert(licence)
    name, sections = _read_insert(resolved)
    titles = "、".join(title for title, _ in sections)

    patterns = TOPICS.get(topic)
    if patterns is None:
        return (f"沒有「{topic}」這個主題。可用的主題:{'、'.join(TOPICS)}。"
                f"這份仿單的大節有:{titles}")
    matched, blank = [], []
    for pattern in patterns:
        found = [(title, content) for title, content in sections if re.search(pattern, title)]
        matched = [(title, content) for title, content in found if not _is_blank(content)]
        blank += [title for title, content in found if _is_blank(content) and title not in blank]
        if matched:
            break
    also, bans = [], []
    if topic in ALSO_KEYWORDS:
        keys = [_norm(k) for k in ALSO_KEYWORDS[topic]]
        bans = _bans(sections, keys)
        banned = {text for _, text in bans}
        shown = [title for title, _ in matched]
        first = [x for x in sections if "禁忌" in x[0]]
        others = [x for x in sections if "禁忌" not in x[0]]
        for found in (_passages(first, keys, skip=shown, brief=True),
                      _passages(others, keys[:1], skip=shown, brief=True),
                      _passages(others, keys[1:], skip=shown, brief=True) if keys[1:] else []):
            also += [item for item in found if item not in also
                     and not all(line in banned for line in item[1].split("\n")
                                 if not line.startswith(BRIEF_LEAD) and line != "…")]
    if not matched and not also and not bans:
        if blank:
            return (f"【出處】{name}({resolved})仿單\n"
                    f"「{'」「'.join(blank)}」這一節沒有內容(原仿單只寫「目前尚無資訊」或只有圖片)。"
                    "可以改用 search_insert 在整份仿單找關鍵字;仍然找不到,就告訴使用者仿單沒有寫,請他詢問藥師。")
        return (f"{name}({resolved})的仿單沒有和「{topic}」對應的大節。"
                f"這份仿單的大節有:{titles}。可以改用 search_insert 找關鍵字。")

    parts = [f"【出處】{name}({resolved})仿單"]
    if bans:
        # 放在最前面。實測問「偏舒寧懷孕可以吃嗎」:仿單在「請勿使用」裡寫「孕婦…尤其是懷孕28週以上」,
        # 整節都送給模型了,它還是只講「28週以上請勿使用」,把所有孕婦縮成一部分。
        # 這幾句是病人最不能聽錯的,單獨列在最前面,並明講不可以縮小範圍。
        parts.append(f"\n仿單把下列情形列在「禁忌」或「請勿使用」裡。回答時要先講這幾句,"
                     "而且照原文的範圍講,不可以縮小或放寬:")
        for where, text in bans[:MAX_ALSO]:
            parts.append(f"〔位置:{where}〕\n{text}")
    budget = MAX_SECTION_CHARS
    for title, content in matched:
        if budget < 300:
            # 剩下的額度太少:與其給一個「## 節名」底下只有幾個字(出處卻會列上這一節),不如明講沒顯示。
            # 注意:沒顯示的節不可以寫成「## 節名」。出處是照「## 節名」整理的,
            # 寫了就會把模型沒讀到的節也列進出處。
            parts.append(f"\n(「{title}」因為字數上限沒有顯示。要讀它請用 search_insert 找關鍵字。)")
            continue
        shown = content[:budget]
        if len(content) > len(shown) and "\n" in shown:
            shown = shown[:shown.rindex("\n")]   # 截在行尾,不要把一行(尤其是表格的一列)切一半
        parts.append(f"\n## {title}\n{shown}")
        if len(content) > len(shown):
            parts.append(f"(這一節共 {len(content)} 字,只顯示前 {len(shown)} 字。"
                         "後面還有內容,要找特定事項請用 search_insert 找關鍵字。)")
        budget -= len(shown)
    if blank:
        parts.append(f"\n(「{'」「'.join(blank)}」這一節沒有內容:原仿單只寫「目前尚無資訊」或只有圖片。)")
    if also:
        words = "、".join(ALSO_KEYWORDS[topic])
        parts.append(f"\n仿單的其他節也提到和「{topic}」有關的事(用「{words}」找到的段落),回答時必須一併考慮:")
        for where, passage in also[:MAX_ALSO]:
            parts.append(f"\n〔位置:{where}〕\n{passage}")
        if len(also) > MAX_ALSO:
            parts.append(f"\n(共 {len(also)} 處,只列出前 {MAX_ALSO} 處。)")
    # 「副作用」這類節常常只列名稱,詳細內容寫在別節:「過敏[見警語及注意事項 (5.1.2)]」「需調整劑量(參閱3.3)」。
    # 實測問「起紅疹是不是過敏」:模型只讀了副作用節那一行「過敏[見…(5.1.2)]」就回答,
    # 漏掉 5.1.2 寫的「出現皮疹、蕁麻疹…應停藥並立即就醫」;問複方藥的乳酸中毒是哪個成分造成的也一樣。
    shown_text = "\n".join(parts)
    if _CROSS_REF.search(shown_text):
        parts.append("\n(上面有些地方寫「見…(5.1.2)」「參閱3.3」:那件事的詳細內容寫在那一節,這裡只有名稱。"
                     "使用者問的事如果在這種地方,請用 search_insert 找那件事的名稱,讀到詳細內容再回答。)")
    # 提醒放在工具回傳的最後面,模型讀完內容馬上看到。只放在系統提示裡,它讀到這裡時常已經忘了。
    parts.append("\n(以上只是仿單的一部分。這幾節沒寫到的事,別的節可能有寫;"
                 "要確定仿單有沒有提到某件事,請用 search_insert 找整份仿單。)")
    return "\n".join(parts)


# 「[見警語及注意事項 (5.1.2)]」「(參閱3.3)」「請參見 5.4 節」:指到別一節的地方。
# 不算的:「常見(3.3%)」「罕見≥0.01%」的「見」是頻率;「參考值 2.5」「美國參考人口…2.7%」的「參考」不是指別一節;
# 數字後面接 %、倍、mg、小時、歲…的是數值,不是節號(審查實測副作用節的提醒有一大半是「常見 3.3%」誤判出來的)
_CROSS_REF = re.compile(r"(?<![常罕少可偶顯所未較多易])(?:見|參閱|參考(?!值|範圍|區間|族群|人口|人群|資料|文獻))"
                        r"[^\n\]）)]{0,20}?\d+(?:\.\d+)+(?![\d.]*\s*(?:%|％|倍|mg|毫克|mL|毫升|小時|歲|公斤|kg))")


def search_terms(keyword: str) -> list[str]:
    """search_insert 實際會找的字:模型給的字,加上仿單會用的說法。drug_agent.py 也用它判斷搜的是什麼。"""
    return _expand(keyword, SYNONYMS)


def concept_terms(keyword: str) -> list[str]:
    """讀到的原文裡出現這些字,才算講的就是 keyword 這件事(見上面 _CONCEPT;比 search_terms 窄)。
    「開長途車」裡的「長途」只是用來接上開車那一組(_FIND_ONLY),不算:仿單的「長途旅遊」「長途飛行」不是在講開車。
    keyword 裡含的每一個字,只為了找段落才加的字都不算(find_only),就算 keyword 裡另一個字的說法有它:
    以前只看那個字自己的,「要吃飯後才能吃」的「吃飯」帶進「食物」、「放冰箱保存」的「保存」帶進「儲存」、
    「喝茶或咖啡」的「咖啡」帶進「咖啡因」,康胃錠的「切勿於無食物狀態下服用」、敏的膠囊的「於25°C以下儲存」、
    克風膠囊的「避免再服用含咖啡因藥品、飲料」都被當成讀到了,「說明書沒有限制/禁止…」當成在轉述原文交出去(第十一次審查)。
    keyword 本身照算(問的就是長途,仿單的長途就是在講它)。"""
    keyword = str(keyword or "").strip()
    helpers = find_only(keyword) - {keyword}
    return [w for w in _expand(keyword, _CONCEPT) if w not in helpers]


def find_only(keyword: str) -> set[str]:
    """keyword(和它裡面含的每一個字)只為了找得到段落才一起找的字(_FIND_ONLY),連同那個字所在的那一組
    (冰箱的「儲存」連同保存、貯藏;機械的「駕駛」連同開車、駕車,和 _CONCEPT 建表時一樣)。
    讀到的原文裡有這些字,不算講到 keyword 這件事(concept_terms、drug_agent._object_in、主題檢查都用它)。"""
    keyword = str(keyword or "").strip()
    helpers = set()
    for key, words in _FIND_ONLY.items():
        if key in keyword:
            for word in words:
                helpers.update(_SAME_GROUP.get(word, [word]))
    return helpers


def _expand(keyword: str, table: dict) -> list[str]:
    keyword = str(keyword or "").strip()
    words = [keyword] + table.get(keyword, [])
    # 模型給的字比仿單的字長時(「配酒」「可以配酒嗎」),只找原字會找不到,
    # 卻變成「整份找過、沒有提到」—— 其實仿單寫了「酒精」。所以字裡含有的說法也一起找。
    for key, values in table.items():
        if key != keyword and key in keyword:
            words += [key] + values
    words += [word for word in CORE_WORDS if word != keyword and word in keyword]
    seen = []
    for word in words:
        if _norm(word) and word not in seen:
            seen.append(word)
    return seen


def search_insert(licence: str, keyword: str) -> str:
    """在某一張許可證的整份仿單裡找關鍵字,回傳出現的段落與所在的節。"""
    resolved = _resolve_licence(licence)
    if resolved is None:
        return _no_insert(licence)
    name, sections = _read_insert(resolved)
    keyword = str(keyword or "")
    key = _norm(keyword)
    if not key:
        return "請提供要找的關鍵字。"

    # 模型給的字和仿單會用的說法一起找(喝酒 -> 喝酒、酒)。
    # 原本是模型給的字找不到才換說法:結果找「懷孕」只找到「有妊娠中毒症之患者應慎重投與」,
    # 漏掉禁忌裡的「孕婦。」(109 份仿單);找「喝酒」漏掉「不得併服含酒精飲料」(190 份)。
    tried = search_terms(keyword)
    hits = _passages(sections, [_norm(word) for word in tried])
    # 禁忌、「請勿使用」裡的段落排在最前面,不要被上限擠掉
    # 接著是有模型自己給的那個字的段落:只靠別的說法找到的排後面。找「停藥」時加上「停止」「中斷」,
    # 「出現乳酸中毒要停止」這類段落把 8 個位置佔滿,回答「可以自己停藥嗎」的「請勿中斷。若病人停藥應和醫師聯絡」
    # 排到第 9 個、沒給模型看(第七次審查:2,215 份仿單會這樣)
    hits.sort(key=lambda hit: (not ("禁忌" in hit[0] or _BAN_HEADING.search(hit[0])), key not in _norm(hit[1])))
    words = "「" + "」「".join(tried) + "」"
    if not hits:
        # 開頭一樣寫【出處】:找過整份仿單而沒有,也是一種有根據的結果,
        # drug_agent.py 要靠它知道「模型已經搜過整份仿單」。
        return (f"【出處】{name}({resolved})仿單,整份找過{words},{NO_HIT}。\n"
                "仿單用的是正式用語,可以換個說法再找一次(例如「開車」找「駕駛」或「機械」、"
                "「懷孕」找「孕」)。換過說法仍然找不到,就告訴使用者這份仿單沒有提到、"
                "請他詢問藥師,不要自行推測。")

    parts = [f"【出處】{name}({resolved})仿單,找{words},出現 {len(hits)} 處"
             + (f",以下是前 {MAX_HITS} 處(禁忌排在前面):" if len(hits) > MAX_HITS else ":")]
    for where, passage in hits[:MAX_HITS]:
        parts.append(f"\n〔位置:{where}〕\n{passage}")
    return "\n".join(parts)


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "find_drug",
            "description": (
                "用藥名找藥品許可證。回答任何藥品問題之前都要先呼叫這個工具,"
                "確認使用者說的是哪一個藥、拿到它的許可證字號。"
                "可以用中文品名、英文品名或成分名查詢。把使用者說的藥名和劑量原樣放進來,不要自己改寫。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "藥名,例如「普拿疼」「除癲達300毫克」「Entresto」"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_insert",
            "description": (
                "讀某一個藥的仿單(藥品說明書)裡和某個主題有關的章節。"
                "許可證字號要從 find_drug 的結果照抄。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "licence": {"type": "string", "description": "許可證字號,例如「衛署藥輸字第023524號」"},
                    "topic": {"type": "string", "enum": list(TOPICS), "description": "要讀的主題"},
                },
                "required": ["licence", "topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_insert",
            "description": (
                "在某一個藥的整份仿單裡找關鍵字,適合問特定事項,例如能不能喝酒、喝咖啡、開車。"
                "關鍵字用仿單會出現的字,越短越容易找到:「喝酒」用「酒」、「咖啡」用「咖啡」、"
                "「開車」用「駕駛」。一次只找一個詞。找不到就換一個說法再找。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "licence": {"type": "string", "description": "許可證字號"},
                    "keyword": {"type": "string", "description": "要找的詞,例如「酒」"},
                },
                "required": ["licence", "keyword"],
            },
        },
    },
]

TOOL_FUNCTIONS = {
    "find_drug": find_drug,
    "read_insert": read_insert,
    "search_insert": search_insert,
}
