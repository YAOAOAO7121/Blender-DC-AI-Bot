"""
AI 模型呼叫：本地模型（Ollama）與 Gemini API

messages 格式：[{"role": "user" 或 "assistant", "content": "..."}]
"""
import asyncio
import contextvars
import json
import logging
import os
import re
import time

import httpx
from google import genai
from google.genai import types

import monitor

log = logging.getLogger("bot.llm")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
LOCAL_MODEL = os.getenv("LOCAL_MODEL", "qwen2.5:3b")
# 會「思考」、但可以關掉思考的模型（qwen3 混合版等）。instruct 版本來就不思考，不用加 /no_think
THINKING_MODEL = (any(k in LOCAL_MODEL.lower() for k in ("qwen3", "deepseek-r1", "magistral"))
                  and "instruct" not in LOCAL_MODEL.lower())
# 建議的本地模型（不思考的 instruct 版）：新版 Ollama 的 qwen3:4b 已換成「只會思考」的 Thinking-2507，關不掉
SUGGESTED_INSTRUCT = "qwen3:4b-instruct-2507-q4_K_M"
LOCAL_CTX = int(os.getenv("LOCAL_CTX", "4096"))          # 4GB 顯卡建議 4096
GEMINI_MODEL = os.getenv("MODEL", "gemini-3.8-flash")
GEMINI_RETRIES = int(os.getenv("GEMINI_RETRIES", "3"))   # Gemini 忙線（503/429）時最多試幾次
GEMINI_FALLBACK = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()  # 選填：主模型一直忙線時，最後改用這個模型試一次
GEMINI_TIMEOUT = float(os.getenv("GEMINI_TIMEOUT", "90"))  # 每次呼叫 Gemini 最多等幾秒；逾時就交給本地模型

_gemini = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# 本地模型（例如 Qwen）有時會冒出簡體字，有裝 opencc 就自動轉成台灣繁體
try:
    from opencc import OpenCC
    _s2tw = OpenCC("s2twp").convert
except Exception:
    _s2tw = None


# ───────────── 每題的總期限（P1-2）─────────────
# bot.py 回答一題前 set_deadline(秒)；這題裡每次呼叫模型的等待時間 = min(原本的設定, 總期限剩下的時間)，
# 剩下不到 DEADLINE_MARGIN 秒就直接丟 DeadlineExceeded，不再開始新的呼叫或重試
DEADLINE_MARGIN = 0.5
_deadline = contextvars.ContextVar("deadline", default=None)   # time.monotonic() 的截止時間；None = 沒有期限


class DeadlineExceeded(RuntimeError):
    """這題的總期限到了（呼叫端看到要回「這題我要查久一點」，不是一般的錯誤）"""


def set_deadline(seconds):
    return _deadline.set(time.monotonic() + seconds)


def clear_deadline(token):
    _deadline.reset(token)


def time_left():
    """總期限還剩幾秒；沒有期限回傳 None"""
    end = _deadline.get()
    return None if end is None else end - time.monotonic()


def deadline_passed():
    left = time_left()
    return left is not None and left <= DEADLINE_MARGIN


def stage_timeout(cap):
    """這個階段最多能等幾秒：原本的設定和總期限剩餘時間取較小的"""
    left = time_left()
    if left is None:
        return cap
    if left <= DEADLINE_MARGIN:
        raise DeadlineExceeded("這題的回答時間用完了")
    return min(cap, left - DEADLINE_MARGIN)


# ───────────── 本地模型的 context 長度（P1-6）─────────────
# LOCAL_CTX（預設 4096）要裝下：語氣檔＋規則＋最多 2 段課程資料＋最近 6 則對話＋輸出。
# 超過時 Ollama 會默默從最前面截掉（連 system prompt 都可能被截），所以送出前先估算、超過就裁：
#   最舊的對話 → （呼叫端）第 2 段課程資料；system prompt 和這次的問題絕不裁
LOCAL_NUM_PREDICT = 700   # 本地模型回答最多輸出幾個 token
PROMPT_MARGIN = 100       # 估算有誤差，留一點餘裕
_WIDE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef]")   # 中日文字、全形標點
last_usage = {}           # 最近一次本地模型呼叫的 token 數（給測試和除錯看）


def estimate_tokens(text):
    """粗估 token 數（偏保守）：中文字和全形標點一個字算 1 token，其他字元 3 個算 1 token"""
    text = text or ""
    wide = len(_WIDE.findall(text))
    return wide + (len(text) - wide) // 3 + 1


def estimate_prompt(system_prompt, messages):
    return estimate_tokens(system_prompt) + sum(estimate_tokens(m["content"]) + 4 for m in messages) + 4


def prompt_budget(num_predict, ctx=None):
    """prompt 最多能用幾個 token：num_ctx 扣掉輸出和餘裕"""
    return (ctx or LOCAL_CTX) - num_predict - PROMPT_MARGIN


def fits_local(system_prompt, messages, num_predict=LOCAL_NUM_PREDICT):
    return estimate_prompt(system_prompt, messages) <= prompt_budget(num_predict)


def fit_history(system_prompt, messages, num_predict):
    """估算超過 prompt_budget 時，從最舊的對話開始裁；最後一則（這次的問題）絕不裁"""
    msgs = list(messages)
    budget = prompt_budget(num_predict)
    while len(msgs) > 1 and estimate_prompt(system_prompt, msgs) > budget:
        msgs.pop(0)
    while len(msgs) > 1 and msgs[0]["role"] != "user":   # 裁完的開頭是機器人的回答 → 也拿掉，從學生的話開始
        msgs.pop(0)
    return msgs


def to_traditional(text):
    return _s2tw(text) if _s2tw else text


async def _ollama(system_prompt, messages, temperature, num_predict, timeout):
    timeout = stage_timeout(timeout)
    recent = messages[-6:]
    msgs = fit_history(system_prompt, recent, num_predict)
    estimate = estimate_prompt(system_prompt, msgs)
    if len(msgs) < len(recent):
        log.info(f"[本地模型] prompt 太長，裁掉最舊的 {len(recent) - len(msgs)} 則對話（估計 {estimate} tokens）")
    if estimate > prompt_budget(num_predict):
        log.warning(f"[本地模型] 只留這次的問題還是太長（估計 {estimate} tokens，上限 {prompt_budget(num_predict)}），"
                    "Ollama 可能會截掉前面的內容")
    payload = {
        "model": LOCAL_MODEL,
        "messages": [{"role": "system", "content": system_prompt}] + msgs,
        "stream": False,
        "options": {"num_ctx": LOCAL_CTX, "temperature": temperature, "num_predict": num_predict},
    }
    if THINKING_MODEL:
        payload["think"] = False     # qwen3 這類模型預設會先「思考」很久，教學回答不需要
        # 舊版 Ollama 不認得 think 參數 → 再用 qwen3 的開關「/no_think」保險一次
        msgs = payload["messages"]
        if msgs and msgs[-1]["role"] == "user" and "/no_think" not in msgs[-1]["content"]:
            msgs[-1] = {**msgs[-1], "content": msgs[-1]["content"] + " /no_think"}
    async with httpx.AsyncClient(timeout=timeout) as c:
        try:
            r = await c.post(f"{OLLAMA_URL}/api/chat", json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:   # Ollama 沒開或掛了 → 通知管理頻道
            monitor.alerts.ollama_down(f"{OLLAMA_URL} {e!r}")
            raise
        r.raise_for_status()
        data = r.json()
        used = data.get("prompt_eval_count")
        last_usage.clear()
        last_usage.update(prompt=used, estimate=estimate, output=data.get("eval_count"), num_ctx=LOCAL_CTX)
        if used:   # Ollama 回報的實際 prompt token 數（命中快取時可能只算新的部分）
            log.info(f"[本地模型] prompt {used} tokens（num_ctx {LOCAL_CTX} 的 {used / LOCAL_CTX:.0%}，估計 {estimate}），"
                     f"輸出 {data.get('eval_count')} tokens")
            if used > LOCAL_CTX - num_predict:
                log.warning(f"[本地模型] prompt {used} tokens 超過 num_ctx - 輸出上限（{LOCAL_CTX - num_predict}），"
                            "回答可能被截斷；考慮調高 LOCAL_CTX 或縮短語氣檔")
        return strip_thinking(data["message"]["content"])


def strip_thinking(text):
    """去掉模型的思考過程。只會思考的模型（例如 qwen3 thinking 版）關不掉思考，
    輸出會是「思考內容…</think>答案」，甚至沒有開頭的 <think>"""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    elif "<think>" in text:            # 想到一半就被截斷，沒有答案
        text = ""
    return text.strip()


def looks_like_thinking(text):
    """沒有標籤、但內容明顯是在自言自語推理（「首先，學生的問題是…」「我需要根據…」）"""
    head = text[:200]
    return bool(re.search(r"^(首先|好的?，|嗯|Okay|Let me|我需要|用户|用戶)", text.strip())) and \
        any(k in head for k in ("學生的問題", "学生的问题", "我需要", "用户", "the user"))


async def local_chat(system_prompt, messages, timeout=180):
    """呼叫筆電上的 Ollama。失敗會丟出例外，由呼叫端決定要不要改用 Gemini
    溫度調低（0.1）讓小模型少自由發揮、多照資料講"""
    text = await _ollama(system_prompt, messages, 0.1, LOCAL_NUM_PREDICT, timeout)
    if not text:
        raise RuntimeError("本地模型沒有回傳內容")
    if looks_like_thinking(text):
        # 這個模型會把思考過程直接當答案吐出來 → 丟掉，讓呼叫端改用 Gemini
        raise RuntimeError(f"本地模型 {LOCAL_MODEL} 輸出的是思考過程，不是答案（建議換成 {SUGGESTED_INSTRUCT}）")
    return to_traditional(text)


KEYWORD_STOP = {"blender", "keyword", "keywords", "question", "english", "search", "answer"}


async def local_keywords(question, timeout=60):
    """請本地模型把學生的問題轉成英文搜尋關鍵字（Blender 的英文資料多很多）
    小模型常常亂回（把題目裡的數字抄回來、輸出思考過程），檢查不過就丟出例外，讓呼叫端改用問題裡的英文術語"""
    prompt = ("把下面這個 Blender 問題翻成英文網路搜尋關鍵字。只輸出一行英文單字或術語，用空白隔開，"
              "不要句子、不要解釋、不要中文。\n"
              "範例：模型怎麼左右對稱編輯 → edit mode mirror symmetry modeling\n\n"
              "問題：" + question)
    text = await _ollama("你只輸出英文搜尋關鍵字。", [{"role": "user", "content": prompt}], 0, 40, timeout)
    if looks_like_thinking(text):
        raise RuntimeError("本地模型輸出的是思考過程，不是關鍵字")
    line = next((l for l in text.splitlines() if l.strip()), "")
    line = line.rsplit("→", 1)[-1]                       # 模型照抄範例格式「問題 → 關鍵字」時只取箭頭後面
    words = [w for w in re.sub(r"[^A-Za-z0-9+\- ]", " ", line).split() if re.search(r"[A-Za-z]{2}", w)]
    if len([w for w in words if w.lower() not in KEYWORD_STOP]) < 2:
        raise RuntimeError(f"本地模型產生的關鍵字不能用：{text[:40]!r}")
    return " ".join(words[:10])


async def local_selftest(timeout=120):
    """啟動時試答一題，確認本地模型會直接回答，不會把思考過程當答案。回傳 (正常嗎, 說明)"""
    try:
        text = await _ollama("你是 Blender 助教，用一句繁體中文回答。",
                             [{"role": "user", "content": "Blender 復原上一步的快捷鍵是什麼？"}], 0, 120, timeout)
    except Exception as e:
        return False, f"試答失敗：{e!r}"[:150]
    if not text:
        return False, "沒有回傳答案（通常是只會思考的模型，答案還沒寫就被截斷）"
    if looks_like_thinking(text):
        return False, f"輸出的是思考過程：{text[:40]!r}"
    return True, to_traditional(text)[:40]


JUDGE_SYSTEM = "你是資料審核員，只會回答「能」或「不能」，不做任何解釋。"


async def local_judge(question, context, timeout=60):
    """請本地模型判斷：這些課程資料能不能直接回答這個問題。回傳 True / False
    （模型回了看不懂的東西時回傳 True，交給搜尋分數決定）"""
    prompt = (f"【課程資料】\n{context}\n\n【學生的問題】\n{question}\n\n"
              "上面的課程資料，有沒有包含回答這個問題所需的具體內容？\n"
              "資料只是提到相關名詞、但沒有講到問題真正問的東西 → 回答「不能」。\n"
              "只回答「能」或「不能」。")
    text = to_traditional(await _ollama(JUDGE_SYSTEM, [{"role": "user", "content": prompt}], 0, 5, timeout))
    log.info(f"[本地模型判斷] 資料能否回答：{text!r}")
    return not text.startswith(("不", "否", "no", "No"))


async def local_available():
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(f"{OLLAMA_URL}/api/tags")
            names = [m["name"] for m in r.json().get("models", [])]
            return LOCAL_MODEL in names or f"{LOCAL_MODEL}:latest" in names, names
    except Exception:
        return False, []


async def _gemini_call(model, contents, config):
    """呼叫一次 Gemini，超過 GEMINI_TIMEOUT 秒沒回應就放棄。
    google-genai 預設沒有等待上限，Gemini 偶爾會「完全不回」，不設上限會一直卡住，
    呼叫端的本地模型備援也永遠輪不到（卡住不算失敗）"""
    limit = stage_timeout(GEMINI_TIMEOUT)
    monitor.stats.incr("gemini_calls")
    try:
        return await asyncio.wait_for(
            _gemini.aio.models.generate_content(model=model, contents=contents, config=config),
            limit)
    except asyncio.TimeoutError:
        monitor.stats.incr("gemini_failed")
        log.warning(f"[Gemini] {model} 等了 {limit:.0f} 秒沒有回應，放棄這次（改用備案）")
        if deadline_passed():
            raise DeadlineExceeded(f"Gemini 等到這題的總期限都沒回應（{limit:.0f} 秒）") from None
        raise RuntimeError(f"Gemini 逾時（{limit:.0f} 秒）") from None
    except Exception:
        monitor.stats.incr("gemini_failed")
        raise


async def _gemini_generate(contents, config):
    """呼叫 Gemini（含重試）；最後還是失敗就記一次「連續失敗」，連續 3 次會通知管理頻道"""
    try:
        resp = await _gemini_retry(contents, config)
    except DeadlineExceeded:
        raise   # 這題的時間用完，不算 Gemini 本身失敗（逾時另外通知）
    except Exception as e:
        monitor.alerts.gemini_failed(e)
        raise
    monitor.alerts.gemini_ok()
    return resp


async def _gemini_retry(contents, config):
    """呼叫 Gemini；遇到忙線、額度暫滿這類暫時性錯誤會等一下再重試。
    逾時不重試，直接丟出例外，讓呼叫端改用本地模型（再等一次通常也一樣卡）"""
    delay = 2
    for attempt in range(1, GEMINI_RETRIES + 1):
        try:
            return await _gemini_call(GEMINI_MODEL, contents, config)
        except Exception as e:
            msg = str(e)
            if msg.startswith("Gemini 逾時") or isinstance(e, DeadlineExceeded):
                raise
            temporary = any(k in msg for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED",
                                               "500", "INTERNAL", "overloaded", "high demand"))
            if temporary and attempt == GEMINI_RETRIES and GEMINI_FALLBACK:
                log.warning(f"[Gemini] {GEMINI_MODEL} 一直忙線，改用備用模型 {GEMINI_FALLBACK}")
                return await _gemini_call(GEMINI_FALLBACK, contents, config)
            if not temporary or attempt == GEMINI_RETRIES:
                raise
            left = time_left()
            if left is not None and delay >= left - DEADLINE_MARGIN:
                raise   # 等完再試也趕不上這題的期限 → 不等了，交給呼叫端
            log.warning(f"[Gemini] 暫時無法使用（{msg[:30]}…），{delay} 秒後重試（{attempt}/{GEMINI_RETRIES - 1}）")
            await asyncio.sleep(delay)
            delay *= 3


def _contents(messages):
    return [types.Content(role="model" if m["role"] == "assistant" else "user",
                          parts=[types.Part(text=m["content"])]) for m in messages]


async def gemini_chat(system_prompt, messages):
    resp = await _gemini_generate(
        _contents(messages),
        types.GenerateContentConfig(system_instruction=system_prompt),
    )
    return resp.text or "（沒有產生回答，請換個方式再問一次）"


async def gemini_json(system_prompt, messages):
    """要求 Gemini 回傳 JSON，解析失敗時回傳 None"""
    resp = await _gemini_generate(
        _contents(messages),
        types.GenerateContentConfig(system_instruction=system_prompt,
                                    response_mime_type="application/json"),
    )
    return _parse_json(resp.text)


async def gemini_vision_json(system_prompt, text, images):
    """讓 Gemini 看圖片（截圖）並回傳 JSON。images = [(圖片bytes, "image/png"), ...]"""
    parts = [types.Part.from_bytes(data=d, mime_type=m) for d, m in images] + [types.Part(text=text)]
    resp = await _gemini_generate(
        [types.Content(role="user", parts=parts)],
        types.GenerateContentConfig(system_instruction=system_prompt,
                                    response_mime_type="application/json"),
    )
    return _parse_json(resp.text)


def _parse_json(text):
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
    return None
