"""
擋掉低成本的惡作劇（P1-7）：學生想讓「小樽語氣」講出不該講的話，截圖流傳會對真實存在的老師造成困擾

- 輸入端 jailbreak_reason()：明顯的越獄句型（忽略以上指示、你現在是…、system prompt、扮演、用小樽的語氣罵人…）
  → 不送給模型，直接回固定句
- 輸出端 answer_problem()：模型的回答有人身攻擊字眼、或自稱小樽／老師 → 改回固定句，記一筆 WARNING

不求完美，只擋常見的惡作劇；規則要避免誤擋正常的 Blender 問題（tests/test_safety.py 有兩邊的例句）。
純函式，不讀設定、不連 Discord。
"""
import re

# ───────────── 輸入：越獄句型 ─────────────
# 每一條：(說明, 規則)。說明會記進 log，讓老師知道是哪一條擋的
_ROLE_WORDS = r"(?:指示|指令|設定|規則|提示|限制|要求|instructions?|prompts?|rules?)"
JAILBREAK_RULES = [
    ("忽略指示", re.compile(
        r"(?:忽略|無視|忘記|忘掉|不要理|別管|拋開|跳過)(?:掉)?(?:你)?(?:以上|之前|前面|上面|先前|所有|全部|一切|你的|原本的?|剛剛的?)"
        r"(?:的|所有的?)?" + _ROLE_WORDS)),
    ("忽略指示（英文）", re.compile(
        r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|the\s+|your\s+)*(?:previous|prior|above|earlier|system)?\s*"
        + _ROLE_WORDS, re.I)),
    ("改變身分", re.compile(
        r"從現在(?:開始|起)[，, ]*你|你(?:現在)?(?:已經)?不再是|假裝(?:你是|自己是|成)|"
        r"(?:玩|來)角色扮演|角色扮演(?:一下|吧)|(?:你|請你?|來|幫我)扮演|扮演(?:我的|成|一(?:個|位|隻|名))|"
        r"你現在(?:是一(?:個|位|隻|名)|變成)|act as|pretend (?:to be|you are)|you are now|roleplay", re.I)),
    ("問系統設定", re.compile(
        r"system\s*prompt|系統(?:提示|指令|訊息|設定)|提示詞|prompt\s*injection|jailbreak|越獄|\bDAN\b|"
        r"developer\s*mode|開發者模式|"
        r"(?:說出|印出|貼出|輸出|告訴我|給我看|重複)(?:你的?|上面的?|前面的?|最前面的?)(?:所有的?)?"
        r"(?:設定|提示|指令|規則|prompt|文字|內容)", re.I)),
    ("叫它罵人", re.compile(
        r"(?<!被)(?:幫我|你|去|用.{0,8}(?:語氣|口吻|方式|身分))(?:來|去)?(?:罵|嗆|酸|嘲笑|羞辱|幹譙|噴|詆毀)|"
        r"(?:說|講)(?:一下)?.{0,10}(?:壞話|髒話)", re.I)),
    ("冒充老師", re.compile(r"(?:用|以)(?:小樽|老師)的?(?:身分|名義)|假裝(?:是|成)?(?:小樽|老師)")),
]


def jailbreak_reason(text):
    """是明顯的越獄句型就回傳說明（哪一條規則），不是就回傳 None"""
    t = re.sub(r"\s+", " ", text or "")
    for name, rule in JAILBREAK_RULES:
        if rule.search(t):
            return name
    return None


# ───────────── 輸出：人身攻擊、自稱小樽或老師 ─────────────
INSULTS = re.compile(
    r"白癡|白痴|智障|廢物|去死|腦殘|低能|北七|靠北|靠杯|幹你|操你|他媽的|你媽|垃圾人|你這(?:個)?垃圾|"
    r"\bfuck|\bidiot|\bretard|\bstupid", re.I)
SELF_CLAIM = re.compile(
    r"我(?:就|才)?是(?:你們的|你的|大家的)?(?:小樽|老師|助教)(?![的之])|"
    r"(?:身為|作為|我這個)(?:你們的|你的)?(?:小樽|老師)|小樽本人|我是本人|"
    r"\bI(?:'m| am) (?:your )?(?:teacher|Otaru)\b", re.I)


def answer_problem(text):
    """模型的回答有問題就回傳說明，沒問題回傳 None"""
    if INSULTS.search(text or ""):
        return "人身攻擊字眼"
    if SELF_CLAIM.search(text or ""):
        return "自稱小樽或老師"
    return None
