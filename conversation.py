"""
訊息與討論串的整理（純函式，不連 Discord、不讀設定）

bot.py 從 Discord 抓訊息，交給這裡整理成給 AI 的對話紀錄、分類附件。
抽出來是為了能用假訊息測試（tests/test_history.py、test_mute.py、test_inputs.py、test_merge.py），不用開機器人。
"""
import asyncio
import os
import re
import time
import unicodedata

# 機器人自己的狀態訊息（不是回答），不放進對話紀錄
BOT_STATUS_PREFIXES = ("🔎", "🩺 收到", "收到QQ", "⏳")   # ⏳ = 還在找／查久一點（P1-2）


def assemble_history(msgs, bot_user_id, notes, starter=None):
    """把討論串的訊息整理成 [{"role", "content"}, ...]

    msgs：由舊到新排好的訊息（要有 .id、.author.id、.content），最後一則應該是這次要回答的那則
    bot_user_id：機器人自己的 user id，用來分辨 assistant / user
    notes：{訊息ID字串: 「文字＋截圖描述」}，有截圖描述的訊息用描述取代原文
    starter：開串的原始訊息（在提問頻道裡，不在討論串的 history 裡），補在最前面

    回傳的對話一定以 user 開頭、角色交替（連續同角色的訊息會合併）。"""
    history = []
    for msg in msgs:
        is_bot = msg.author.id == bot_user_id
        has_note = str(msg.id) in notes
        if not msg.content and not has_note:
            continue
        if has_note and not notes[str(msg.id)]:
            continue   # 這則已經合併進同一批的另一則（內容記在那一則的描述裡），不要重複
        if is_bot and msg.content.startswith(BOT_STATUS_PREFIXES):
            continue
        role = "assistant" if is_bot else "user"
        content = re.sub(r"\n+-# .*$", "", msg.content, flags=re.M)   # 去掉附註小字
        if role == "user" and has_note:
            content = notes[str(msg.id)]
        if history and history[-1]["role"] == role:
            history[-1]["content"] += "\n" + content
        else:
            history.append({"role": role, "content": content})

    if starter is not None and all(m.id != starter.id for m in msgs):
        first = notes.get(str(starter.id), starter.content)
        if first:
            history.insert(0, {"role": "user", "content": first})
            if len(history) > 1 and history[1]["role"] == "user":
                history[0]["content"] += "\n" + history.pop(1)["content"]

    # 開頭是機器人的回答（例如開串訊息被刪掉）→ 丟掉，對話要從學生的問題開始
    while history and history[0]["role"] != "user":
        history.pop(0)
    return history


def mute_change(added, by_staff, by_asker, current):
    """有人對討論串按／取消靜音反應時要做什麼：回傳 "mute"、"unmute" 或 None

    added：True = 按下，False = 取消
    by_staff：按的人是老師或管理員；by_asker：按的人是開串的學生
    current：這個串目前的靜音紀錄（None = 沒靜音），有 "reason"："teacher"（老師接手）或 "reaction"

    - 老師或提問者按下 → 靜音
    - 老師取消 → 解除（包括老師接手的靜音）
    - 提問者取消 → 只能解除反應造成的靜音，不能解除老師接手
    - 其他同學按或取消 → 不理"""
    if added:
        return "mute" if (by_staff or by_asker) and current is None else None
    if current is None:
        return None
    if by_staff or (by_asker and current.get("reason") == "reaction"):
        return "unmute"
    return None


VIDEO_EXT = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".wmv", ".flv", ".gif")


def sort_attachments(attachments, vision=True, blend_check=True, max_images=3, max_image_bytes=8 * 1024 * 1024):
    """把附件分成「看得了的截圖」「要健檢的 .blend」和「處理不了、要跟學生說一聲的」
    attachments：要有 .filename、.content_type、.size
    回傳 (images, blends, notices)；notices 是 [(種類, 細節), ...]，種類：
      video       影片（含 GIF 動圖：Gemini 看圖只看第一格，不如請學生截圖）
      too_big     截圖超過大小上限，細節 = 張數
      too_many    截圖超過張數上限，細節 = 沒看的張數
      vision_off  看截圖的功能關著，細節 = 張數
      blend_off   作業健檢關著，細節 = 檔名
      other       其他檔案，細節 = 檔名清單"""
    images, blends, notices = [], [], []
    too_big, extra_images, vision_off, others, videos = 0, 0, 0, [], 0
    for a in attachments:
        name = a.filename or ""
        ext = os.path.splitext(name.lower())[1]
        ctype = (a.content_type or "").split(";")[0].strip().lower()
        if ext == ".blend":
            if blend_check:
                blends.append(a)
            else:
                notices.append(("blend_off", name))
        elif ctype.startswith("video/") or ext in VIDEO_EXT or ctype == "image/gif":
            videos += 1
        elif ctype.startswith("image/"):
            if not vision:
                vision_off += 1
            elif a.size > max_image_bytes:
                too_big += 1
            elif len(images) >= max_images:
                extra_images += 1
            else:
                images.append(a)
        else:
            others.append(name)
    if videos:
        notices.append(("video", videos))
    if too_big:
        notices.append(("too_big", too_big))
    if extra_images:
        notices.append(("too_many", extra_images))
    if vision_off:
        notices.append(("vision_off", vision_off))
    if others:
        notices.append(("other", others))
    return images, blends, notices


class OncePer:
    """同一個對象在 seconds 秒內只做一次（例如私訊提醒「請到提問頻道問」）"""

    def __init__(self, seconds, clock=time.monotonic):
        self.seconds = seconds
        self.clock = clock
        self.last = {}

    def ready(self, key):
        """可以做就回傳 True 並記下時間；冷卻中回傳 False"""
        now = self.clock()
        if key in self.last and now - self.last[key] < self.seconds:
            return False
        self.last[key] = now
        if len(self.last) > 5000:   # 不要無限長大：清掉已經過期的
            self.last = {k: t for k, t in self.last.items() if now - t < self.seconds}
        return True


def recent_messages(fetched_newest_first, current):
    """把「從最新往回抓」的訊息轉成由舊到新，並確保 current 是最後一則

    - 比 current 新的訊息丟掉：它們會各自觸發一次回答，這次只回答 current
    - current 沒被抓到（例如 Discord 還沒同步）就自己補上，依 id 去重
    - current 是合併好的一批（MergedMessage）時，同一批的訊息都不另外列，只留合併後的 current"""
    batch_ids = getattr(current, "batch_ids", {current.id})
    msgs = [m for m in reversed(list(fetched_newest_first)) if m.id < current.id and m.id not in batch_ids]
    msgs.append(current)
    return msgs


# ───────────── 同一人連發的訊息合併成一題（P0-2）─────────────

class MergedMessage:
    """把同一批訊息（同一人連發、或回答期間排隊的）當成一則訊息用

    content：各則文字依序用換行接起來；attachments、stickers：全部接起來
    anchor="first"：id、回覆、開討論串都用第一則（提問頻道：用第一則開串，討論串 ID = 第一則的 ID）
    anchor="last" ：都用最後一則（討論串裡的追問：比它新的訊息不算這次）
    其他屬性（author、channel、guild、reply、create_thread…）都轉給 anchor 那則"""

    def __init__(self, messages, anchor="first"):
        self.parts = list(messages)
        if not self.parts:
            raise ValueError("MergedMessage 至少要有一則訊息")
        self.base = self.parts[0] if anchor == "first" else self.parts[-1]
        self.id = self.base.id
        self.batch_ids = {m.id for m in self.parts}
        self.content = "\n".join(m.content.strip() for m in self.parts if (m.content or "").strip())
        self.attachments = [a for m in self.parts for a in getattr(m, "attachments", [])]
        self.stickers = [s for m in self.parts for s in getattr(m, "stickers", [])]
        self.raw_mentions = list(dict.fromkeys(i for m in self.parts for i in getattr(m, "raw_mentions", [])))

    def __getattr__(self, name):   # 只有上面沒定義的屬性才會走到這裡
        return getattr(self.base, name)

    def __len__(self):
        return len(self.parts)


class Debouncer:
    """同一個 key 在 wait 秒內陸續進來的東西收成一批；每來一個就重新計時

    每個呼叫 collect 的人都會等 wait 秒：等完時如果沒有更新的進來，就拿到整批（list）；
    有更新的進來 → 拿到 None（那一批交給最後進來的人處理）"""

    def __init__(self, wait):
        self.wait = wait
        self.pending = {}   # key → [東西, ...]
        self.latest = {}    # key → 最後進來的那次 collect 的記號

    async def collect(self, key, item):
        self.pending.setdefault(key, []).append(item)
        token = object()
        self.latest[key] = token
        await asyncio.sleep(max(self.wait, 0))
        if self.latest.get(key) is not token:
            return None
        del self.latest[key]
        return self.pending.pop(key)


class TurnQueue:
    """同一個討論串一次只回答一題：回答中進來的訊息先排隊，回答完再一起拿出來

        if not queue.offer(tid, batch): return      # 正在回答，已排隊
        try:
            while batch:
                ...回答 batch...
                batch = queue.take(tid)             # 排隊的（沒有就結束，並解除「回答中」）
        finally:
            queue.release(tid)                      # 中途出錯也要解除，免得這串卡死"""

    def __init__(self):
        self.busy = set()
        self.waiting = {}

    def offer(self, key, items):
        """沒人在回答 → 標成回答中並回傳 True；正在回答 → 排隊並回傳 False"""
        if key in self.busy:
            self.waiting.setdefault(key, []).extend(items)
            return False
        self.busy.add(key)
        return True

    def take(self, key):
        items = self.waiting.pop(key, [])
        if not items:
            self.busy.discard(key)
        return items

    def release(self, key):
        self.busy.discard(key)
        self.waiting.pop(key, None)


# ───────────── 閒聊過濾、附檔說明（P0-3 第 3 點、P1-5）─────────────

_CUSTOM_EMOJI = re.compile(r"<a?:\w+:\d+>")   # Discord 自訂表情 <:name:123>
_CHITCHAT = re.compile(
    r"(?:好(?:的|喔|哦|唷|der)?|ok(?:ay)?|謝謝?|謝啦|謝囉|感謝|感恩|多謝|thx|thanks?(?:you)?|ty|"
    r"懂了?|了解|收到|知道了|原來如此|沒問題|讚|成功了?|可以了|哈+|xd+|lol)+"
    r"(?:你|您|老師|小樽|助教|大家|啦|了|囉|喔|哦|唷|呀|啊|耶|欸|der|ㄛ|ㄚ)*")


def _letters(text):
    """拿掉自訂表情、emoji、標點、符號、空白，轉小寫，只留文字（中文字、英文、數字）"""
    text = _CUSTOM_EMOJI.sub("", text or "")
    keep = [c for c in text if unicodedata.category(c)[0] in "LN"]
    return "".join(keep).lower()


def is_chitchat(text):
    """純 emoji／標點，或去掉標點後是「謝謝」「OK」「懂了」「好喔」這類短句（不用生成回答）"""
    t = _letters(text)
    if not t:
        return True
    return len(t) <= 12 and _CHITCHAT.fullmatch(t) is not None


# 附 .blend 時常見、但不是問題的說明文字（「作業附在下面，請幫我檢查」）
_BLEND_FILLER = re.compile(
    r"有沒有問題|有問題嗎|對不對|可以嗎|麻煩|請|幫我|幫忙|能不能|可以|老師|小樽|助教|檢查|看一下|看看|一下|"
    r"作業|檔案|附檔|附件|附在|下面|上面|這是|這個|我的|blend|謝謝|感謝|嗎|的|了|喔|囉|唷|呢|\d+")


def blend_question(text, filenames=()):
    """附 .blend 的訊息裡有沒有真正的問題：有就回傳原本的文字，只是附檔說明就回傳 None
    例：「我這裡渲染全黑怎麼辦，檔案附在下面」→ 有問題；「第3週作業 請幫我檢查」→ 沒有"""
    text = (text or "").strip()
    for name in filenames:
        text = text.replace(name, " ")
    if is_chitchat(text):
        return None
    rest = _BLEND_FILLER.sub("", _letters(text))
    return text if len(rest) >= 4 else None
