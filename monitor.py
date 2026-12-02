"""
告警與每日統計（P1-9）

- alerts：出狀況時發訊息到管理頻道（ALERT_CHANNEL_ID），同一類 30 分鐘內只發一次；每次都會記進 log
    · Gemini 連續失敗 3 次
    · Ollama 連不上
    · 之後的額度熔斷（P0-5）也用 alerts.alert() 發
- stats：每天的題數、失敗數、Gemini 呼叫數…存在 daily_stats.json（重開機器人不會歸零），
  每天 DAILY_REPORT_HOUR 點在管理頻道發摘要

不 import bot（llm.py 也要用）。真正送 Discord 訊息的函式由 bot.py 在上線時設定（alerts.sender）。
"""
import asyncio
import datetime
import json
import logging
import os
import time

from conversation import OncePer

log = logging.getLogger("bot.monitor")
BASE = os.path.dirname(os.path.abspath(__file__))
TZ = datetime.timezone(datetime.timedelta(hours=8), "台北")   # 台灣沒有日光節約，固定 UTC+8
GEMINI_FAIL_ALERT = 3        # Gemini 連續失敗幾次就告警
ALERT_COOLDOWN = 30 * 60     # 同一類告警幾秒內只發一次


def today(now=None):
    return (now or datetime.datetime.now(TZ)).strftime("%Y-%m-%d")


class Alerts:
    def __init__(self, cooldown=ALERT_COOLDOWN, clock=time.monotonic):
        self.sender = None                     # async def send(text)：bot.py 上線後設定；沒設就只記 log
        self.once = OncePer(cooldown, clock)
        self.gemini_streak = 0
        self._tasks = set()                    # 留著 task 的參照，免得還沒送完就被回收

    def alert(self, kind, text):
        """記一筆 WARNING；同一類（kind）在冷卻時間外才真的發到管理頻道。回傳這次有沒有要發"""
        log.warning(f"[告警] {text}")
        if not self.once.ready(kind):
            return False
        if self.sender is not None:
            try:
                task = asyncio.get_running_loop().create_task(self._send(f"🚨 {text}"))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            except RuntimeError:   # 沒有在跑的事件迴圈（例如命令列測試）→ 只記 log
                pass
        return True

    async def _send(self, text):
        try:
            await self.sender(text)
        except Exception as e:
            log.warning(f"[告警] 發到管理頻道失敗：{e!r}")

    def gemini_ok(self):
        self.gemini_streak = 0

    def gemini_failed(self, err):
        self.gemini_streak += 1
        if self.gemini_streak >= GEMINI_FAIL_ALERT:
            self.alert("gemini", f"Gemini 已經連續失敗 {self.gemini_streak} 次（最後一次：{str(err)[:150]}）。"
                                 "可能是額度用完、金鑰失效或 Google 那邊忙線，這段時間會盡量改用本地模型回答")

    def ollama_down(self, err):
        self.alert("ollama", f"本地模型（Ollama）連不上：{str(err)[:150]}。"
                             "請確認老師電腦的 Ollama 有開；這段時間會改用 Gemini 回答（比較花額度）")


STAT_NAMES = ("answered", "failed", "timeout", "blocked", "web", "gemini_calls", "gemini_failed", "thumbs_down", "homework")


class DailyStats:
    """{日期: {項目: 次數}} 存成 JSON；只留最近 keep_days 天"""

    def __init__(self, path, keep_days=14, now=lambda: datetime.datetime.now(TZ)):
        self.path = path
        self.keep_days = keep_days
        self.now = now
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def incr(self, name, n=1):
        day = today(self.now())
        counts = self.data.setdefault(day, {})
        counts[name] = counts.get(name, 0) + n
        for old in sorted(self.data)[:-self.keep_days]:
            del self.data[old]
        self.save()

    def get(self, day=None):
        return dict(self.data.get(day or today(self.now()), {}))

    def save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning(f"[統計] {os.path.basename(self.path)} 存檔失敗：{e}")


def format_report(day, s):
    """每日摘要的文字（純函式）"""
    answered = s.get("answered", 0)
    web = s.get("web", 0)
    ratio = f"{web / answered:.0%}" if answered else "—"
    lines = [
        f"📊 **今日摘要（{day[5:].replace('-', '/')}）**",
        f"- 回答 {answered} 題，失敗 {s.get('failed', 0)} 題"
        + (f"（其中超過時間 {s['timeout']} 題）" if s.get("timeout") else ""),
        f"- 上網查詢 {web} 題（佔 {ratio}）",
        f"- Gemini 呼叫 {s.get('gemini_calls', 0)} 次，失敗 {s.get('gemini_failed', 0)} 次",
        f"- 👎 {s.get('thumbs_down', 0)} 個",
    ]
    if s.get("blocked"):
        lines.append(f"- 擋下 {s['blocked']} 則（越獄句型或不當回答，詳情看 logs/bot.log 的 [擋下]）")
    if s.get("homework"):
        lines.append(f"- 作業健檢 {s['homework']} 份")
    return "\n".join(lines)


def seconds_until(hour, now=None):
    """到下一個「台北時間 hour 點整」還有幾秒（現在剛好過了就算明天）"""
    now = now or datetime.datetime.now(TZ)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return (target - now).total_seconds()


alerts = Alerts()
stats = DailyStats(os.path.join(BASE, "daily_stats.json"))
