"""
檢查紀錄檔、告警與每日統計（P1-9）

不用開 Discord、不花 Gemini 額度：
  python -X utf8 tests/test_monitor.py

1. monitor.Alerts（同類 30 分鐘一次、Gemini 連續 3 次失敗）、DailyStats、每日摘要文字（不需要 .env）
2. log_setup：寫進 logs/bot.log、「重啟」後之前的紀錄還在、超過大小會換檔（寫在暫存資料夾）
3. Ollama 連不上 → 管理頻道收到告警（需要 .env；把 Ollama 網址指到沒人用的 port，不需要關掉真的 Ollama）
"""
import asyncio
import datetime
import logging
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import log_setup
import monitor

FAILED = []


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def fresh_alerts(clock):
    a = monitor.Alerts(cooldown=1800, clock=clock)
    sent = []

    async def sender(text):
        sent.append(text)

    a.sender = sender
    return a, sent


def test_alerts():
    print("── 告警 ──")
    now = [0.0]

    async def scenario():
        a, sent = fresh_alerts(lambda: now[0])
        a.ollama_down("連不上")
        a.ollama_down("又連不上")
        await asyncio.sleep(0)
        r = {"同類第二次不發": len(sent) == 1}
        now[0] += 1801
        a.ollama_down("30 分鐘後還是連不上")
        await asyncio.sleep(0)
        r["超過 30 分鐘再發一次"] = len(sent) == 2
        sent.clear()
        a.gemini_failed("503")
        a.gemini_failed("503")
        await asyncio.sleep(0)
        r["Gemini 失敗 2 次 → 還不告警"] = sent == []
        a.gemini_ok()
        a.gemini_failed("503")
        a.gemini_failed("503")
        await asyncio.sleep(0)
        r["中間成功一次 → 重新計算"] = sent == []
        a.gemini_failed("429 RESOURCE_EXHAUSTED")
        await asyncio.sleep(0)
        r["連續 3 次 → 告警，內容有最後的錯誤"] = len(sent) == 1 and "429" in sent[0] and "連續失敗 3 次" in sent[0]
        a.gemini_failed("429")
        await asyncio.sleep(0)
        r["第 4 次（30 分鐘內）→ 不重複發"] = len(sent) == 1
        a.alert("ollama", "不同類的告警")
        a.alert("quota", "熔斷")
        await asyncio.sleep(0)
        r["不同類各自計時"] = len(sent) == 2 and "熔斷" in sent[-1]

        async def broken(text):
            raise RuntimeError("頻道不見了")

        a.sender = broken
        a.alert("new", "送不出去")
        await asyncio.sleep(0.01)
        r["發告警失敗不會讓機器人出錯"] = True
        return r

    for name, ok in asyncio.run(scenario()).items():
        check(name, ok)

    a, sent = fresh_alerts(lambda: 0.0)
    check("沒有事件迴圈時只記 log、不會出錯", a.alert("x", "命令列") is True and sent == [])


def test_stats():
    print("── 每日統計 ──")
    tz = monitor.TZ
    clock = [datetime.datetime(2026, 12, 3, 23, 59, tzinfo=tz)]
    path = os.path.join(tempfile.mkdtemp(), "daily_stats.json")
    s = monitor.DailyStats(path, keep_days=3, now=lambda: clock[0])
    s.incr("answered")
    s.incr("answered")
    s.incr("web")
    check("同一天累加", s.get() == {"answered": 2, "web": 1})
    s2 = monitor.DailyStats(path, keep_days=3, now=lambda: clock[0])
    check("重開（重新讀檔）數字還在", s2.get() == {"answered": 2, "web": 1})
    clock[0] = datetime.datetime(2026, 12, 4, 0, 1, tzinfo=tz)
    s.incr("answered")
    check("台北時間過午夜 → 新的一天從 0 開始", s.get() == {"answered": 1} and s.get("2026-12-03")["answered"] == 2)
    for d in range(5, 9):
        clock[0] = datetime.datetime(2026, 12, d, 12, tzinfo=tz)
        s.incr("answered")
    check("只留最近 3 天", sorted(s.data) == ["2026-12-06", "2026-12-07", "2026-12-08"], sorted(s.data))
    utc_late = datetime.datetime(2026, 12, 3, 17, 30, tzinfo=datetime.timezone.utc)   # 台北 12/4 01:30
    check("日期用台北時間算", monitor.today(utc_late.astimezone(tz)) == "2026-12-04")

    text = monitor.format_report("2026-12-03", {"answered": 20, "web": 5, "failed": 1, "gemini_calls": 30,
                                                "gemini_failed": 2, "thumbs_down": 3, "homework": 4})
    check("摘要有題數、失敗、上網比例、Gemini、👎、作業健檢",
          all(k in text for k in ("12/03", "回答 20 題", "失敗 1 題", "佔 25%", "Gemini 呼叫 30 次", "失敗 2 次",
                                  "👎 3 個", "作業健檢 4 份")), text)
    check("沒有題目時比例顯示 —", "佔 —" in monitor.format_report("2026-12-03", {}))

    at = lambda h, m: datetime.datetime(2026, 12, 3, h, m, tzinfo=tz)
    check("21:00 → 22 點還有 1 小時", monitor.seconds_until(22, at(21, 0)) == 3600)
    check("22:00 整 → 算明天", monitor.seconds_until(22, at(22, 0)) == 24 * 3600)
    check("23:30 → 明天 22 點", monitor.seconds_until(22, at(23, 30)) == 22.5 * 3600)


def test_log_file():
    print("── 紀錄檔 ──")
    root = logging.getLogger()
    saved = list(root.handlers), root.level

    def reset():
        for h in list(root.handlers):
            if h not in saved[0]:
                h.close()
                root.removeHandler(h)
        root._blender_bot_setup = False

    path = os.path.join(tempfile.mkdtemp(), "logs", "bot.log")
    try:
        log_setup.setup(log_file=path, console=False)
        log_setup.setup(log_file=path, console=False)   # 重複呼叫不應該重複寫
        logging.getLogger("bot").warning("第一次啟動的紀錄")
        logging.getLogger("httpx").info("套件的 INFO 不記")
        reset()   # 模擬機器人結束、自動重啟
        log_setup.setup(log_file=path, console=False)
        logging.getLogger("bot.llm").info("第二次啟動的紀錄")
        reset()
        text = open(path, encoding="utf-8").read()
        check("重啟後之前的紀錄還在", "第一次啟動的紀錄" in text and "第二次啟動的紀錄" in text, text)
        check("重複呼叫 setup 不會每行寫兩次", text.count("第一次啟動的紀錄") == 1)
        check("其他套件的 INFO 不記", "套件的 INFO" not in text)
        check("有日期時間、等級、來源", "WARNING" in text and "bot.llm" in text and "20" in text[:4])

        small = os.path.join(tempfile.mkdtemp(), "bot.log")
        log_setup.setup(log_file=small, max_bytes=2000, backups=2, console=False)
        for i in range(200):
            logging.getLogger("bot").info(f"第 {i} 行，填一些字讓檔案變大")
        reset()
        files = sorted(os.listdir(os.path.dirname(small)))
        check("超過大小會換檔，只留指定份數", files == ["bot.log", "bot.log.1", "bot.log.2"], files)
    finally:
        reset()
        root.setLevel(saved[1])


def test_ollama_alert():
    print("── Ollama 連不上 → 告警 ──")
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，略過這部分）")
        return
    from dotenv import load_dotenv
    load_dotenv()
    import llm

    monitor.stats = monitor.DailyStats(os.path.join(tempfile.mkdtemp(), "daily_stats.json"))
    a, sent = fresh_alerts(lambda: 0.0)
    monitor.alerts = a
    llm.OLLAMA_URL = "http://127.0.0.1:9"   # 沒有人在聽的 port，等同 Ollama 沒開

    async def ask_twice():
        errors = []
        for _ in range(2):
            try:
                await llm.local_judge("布林運算怎麼用", "（資料）", timeout=10)
            except Exception as e:
                errors.append(e)
        await asyncio.sleep(0.05)
        return errors

    errors = asyncio.run(ask_twice())
    check("本地模型呼叫照樣丟出例外（呼叫端才會改用 Gemini）", len(errors) == 2)
    check("管理頻道收到 1 則告警（第二次在 30 分鐘內不重複）", len(sent) == 1 and "Ollama" in sent[0], sent)


if __name__ == "__main__":
    test_alerts()
    test_stats()
    test_log_file()
    test_ollama_alert()
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
