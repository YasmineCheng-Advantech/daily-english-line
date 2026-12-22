"""每日單字推播主程式（多語言）。

用 --lang 決定推哪一種語言，預設 en：

    python push.py            # 等同 --lang en
    python push.py --lang vi

流程：
1. 讀 data/{lang}/words.json（單字庫）與 data/history.json（推播紀錄，靠 lang 欄位區分語言）
2. 決定這次的「關聯模式」；英文是主題 / 字根字首 / 相似字 / 反義字四種輪替，
   越南文標籤較少，統一依 topic 分組
3. 依模式挑出彼此相關、且該語言尚未推播過的字組成一組；
   英文每組 5 個字裡混入到期的複習字（間隔複習，見 pick_reviews），新字 1~2 個，
   英文推播還會做成一段語音（scripts/build_podcast.py），由 scripts/send_line.py 跟文字一起送到 LINE
4. 單字庫用完時：英文退回呼叫 Gemini 生成（極少數情況）；越南文則重新循環
5. append 5 筆進 data/history.json（每筆都帶 lang）
6. 用 LINE_CHANNEL_ID + LINE_CHANNEL_SECRET 換一個短期 access token，
   把 5 個字交給 formatters.format_message 排版後推播到 LINE
   （若未設定 LINE 金鑰，僅在本機印出結果方便測試）
"""

import argparse
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

from formatters import format_message, format_push_en

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HISTORY_PATH = DATA_DIR / "history.json"
DOCS_HISTORY_PATH = BASE_DIR / "docs" / "history.json"
NOTES_PATH = BASE_DIR / "notes.json"

SUPPORTED_LANGS = ["en", "vi"]


def words_path(lang: str) -> Path:
    return DATA_DIR / lang / "words.json"


GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

# LINE 相關的環境變數刻意不在這裡讀，改在 get_line_access_token() / push_line() 內部讀。
# 這樣 --dry-run 這種「只排版不發送」的路徑，結構上就不會碰到任何金鑰。

# GitHub Actions 會帶 github.event_name（schedule / workflow_dispatch）進來。
# 手動觸發（workflow_dispatch）視為「使用者想加推一組」，略過「一天一次」的防重複保護；
# 排程觸發（schedule）維持保證一天一次、不重複。本機執行沒帶這個變數時當作排程。
PUSH_TRIGGER = os.environ.get("PUSH_TRIGGER", "").strip()
IS_MANUAL_PUSH = PUSH_TRIGGER == "workflow_dispatch"
TRIGGER_LABEL = "manual" if IS_MANUAL_PUSH else ("schedule" if PUSH_TRIGGER == "schedule" else "local")

GEMINI_MODEL = os.environ.get("GEMINI_TEXT_MODEL", "gemini-flash-latest")
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
)
LINE_TOKEN_URL = "https://api.line.me/v2/oauth/accessToken"

REQUIRED_KEYS = {"word", "pos", "meaning", "example"}
CLUSTER_SIZE = 5
CLUSTER_MODES = ["theme", "root", "synonym", "antonym"]
# 英文的間隔複習設定（見 README「間隔複習與每日語音」）
# 每組固定 5 個字：先排「到期的複習字」，剩下的位置給新字（至少 1 個、最多 2 個），
# 還有空位就從「間隔複習上線前推過、還沒複習過的舊字」補。
EN_NEW_MIN = 1
EN_NEW_MAX = 2
# 新字推出後，分別在 1、3、7、21 天後複習（每次都是從上一次出現那天起算）。
# 每個字總共複習 4 次；4 次之後視為已熟悉，不再排進複習。
# 次數刻意不多：每天約 1~2 個新字 × 4 次複習 ≈ 每天 4 個複習位置，剛好排得下，複習不會越積越多。
REVIEW_INTERVALS = [1, 3, 7, 21]
# 越南文的標籤只有 topic，沒有字根/相似字/反義字，所以不做模式輪替
VI_CLUSTER_MODES = ["topic"]


def load_json(path: Path, default):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: Path, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def today_taiwan() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def now_taiwan_iso() -> str:
    """這次推播的時間戳（台灣時間），同一次推播的 5 個字共用，用來分辨同一天的不同組推播。

    帶到微秒，確保同一秒內的連續推播也有唯一的 pushed_at（否則會被誤當成同一組、
    模式輪替也會算錯）。網頁顯示時只取到分鐘即可。
    """
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S.%f")


def push_instance_count(history: list[dict]) -> int:
    """歷史上總共推播過幾「組」。

    新資料每筆有 pushed_at（同一組共用），舊資料沒有就用 date 當代表（過去是一天一組）。
    用來讓關聯模式「每推一組就輪替」，而不是「每天才輪替」。
    """
    return len({h.get("pushed_at") or h["date"] for h in history})


def norm(w: str) -> str:
    return w.strip().lower()


def entries_for_lang(history: list[dict], lang: str) -> list[dict]:
    """只取該語言的推播紀錄。

    早期資料（多語言化之前）沒有 lang 欄位，一律視為英文。
    """
    return [h for h in history if h.get("lang", "en") == lang]


def history_key(entry: dict, lang: str) -> str | None:
    """紀錄在「推過沒」比對時的識別值。

    英文單字庫沒有 id，從一開始就是拿單字本身比對，沿用；
    越南文每筆都有 id，用 id 比對（同一個字可能有不同語境的多筆）。
    """
    if lang == "vi":
        return entry.get("id")
    word = entry.get("word")
    return norm(word) if word else None


def root_key(root: str | None) -> str | None:
    """字根標籤只比對詞綴本身（括號前的部分），忽略中文解釋文字的出入。

    例如 "-ary (性質)" 和 "-ary (與…有關)" 視為同一個字根，
    這樣即使不同批次生成時解釋寫法不一致，也還是能湊成同一組。
    """
    if not root:
        return None
    return root.split("(")[0].strip().lower()


def theme_key(theme: str | None) -> str | None:
    """主題標籤正規化：大小寫、空白、連字號的差異都視為同一個主題。

    主題清單是開放式的（不限定在 PROMPT_TEMPLATE.md 建議的清單裡），
    不同批次/不同 LLM 可能會用 "media" 或 "Media Industry" 這種寫法上的差異，
    正規化後才能穩定湊成同一組。
    """
    if not theme:
        return None
    return theme.strip().lower().replace("-", "_").replace(" ", "_")


# ---------------------------------------------------------------------------
# 單字庫聚類挑選
# ---------------------------------------------------------------------------


def determine_mode(history: list[dict]) -> str:
    # 依「已推播組數」輪替，這樣同一天多推幾組也會換不同關聯模式
    return CLUSTER_MODES[push_instance_count(history) % len(CLUSTER_MODES)]


def fill_cluster(
    cluster: list[dict], available: list[dict], prefer_theme: str | None, size: int = CLUSTER_SIZE
) -> list[dict]:
    have = {w["word"] for w in cluster}
    pool = [w for w in available if w["word"] not in have]
    prefer_key = theme_key(prefer_theme)
    if prefer_key:
        pool.sort(key=lambda w: 0 if theme_key(w.get("theme")) == prefer_key else 1)
    for w in pool:
        if len(cluster) >= size:
            break
        cluster.append(w)
    return cluster


def pick_cluster(words: list[dict], used_words: set[str], mode: str, size: int = CLUSTER_SIZE):
    index = {norm(w["word"]): w for w in words}
    available = [w for w in words if norm(w["word"]) not in used_words]
    if not available:
        return None, (None, None)

    shuffled = available[:]
    random.shuffle(shuffled)

    if mode == "theme":
        for seed in shuffled:
            key = theme_key(seed.get("theme"))
            if not key:
                continue
            group = [w for w in available if theme_key(w.get("theme")) == key]
            if group:
                cluster = fill_cluster(group[:size], available, seed.get("theme"), size)
                return cluster, ("theme", seed.get("theme"))

    elif mode == "root":
        for seed in shuffled:
            key = root_key(seed.get("root"))
            if not key:
                continue
            group = [w for w in available if root_key(w.get("root")) == key]
            if group:
                cluster = fill_cluster(group[:size], available, seed.get("theme"), size)
                return cluster, ("root", seed.get("root"))

    elif mode == "synonym":
        for seed in shuffled:
            related = [
                index[norm(s)]
                for s in seed.get("synonyms", [])
                if norm(s) in index and norm(s) not in used_words
            ]
            group = [seed] + [w for w in related if w["word"] != seed["word"]]
            if len(group) >= 2:
                cluster = fill_cluster(group[:size], available, seed.get("theme"), size)
                return cluster, ("synonym", seed["word"])

    elif mode == "antonym":
        for seed in shuffled:
            related = [
                index[norm(s)]
                for s in seed.get("antonyms", [])
                if norm(s) in index and norm(s) not in used_words
            ]
            group = [seed] + [w for w in related if w["word"] != seed["word"]]
            if len(group) >= 2:
                cluster = fill_cluster(group[:size], available, seed.get("theme"), size)
                return cluster, ("antonym", seed["word"])

    # 找不到符合當天模式的關聯組合（例如標籤資料不足），退回隨機挑選但仍優先同主題
    seed = shuffled[0]
    cluster = fill_cluster([seed], available, seed.get("theme"), size)
    return cluster, ("random", None)


# ---------------------------------------------------------------------------
# 英文間隔複習
# ---------------------------------------------------------------------------


def parse_date(date_str: str):
    return datetime.strptime(date_str, "%Y-%m-%d").date()


def pick_reviews(lang_history: list[dict], today: str, limit: int) -> list[dict]:
    """挑出今天到期的複習字，最多 limit 個，最早到期的排前面。

    只有 kind == "new" 推出的字才會排進間隔複習；每複習一次會在 history 留一筆
    kind == "review"、review_stage == 第幾次 的紀錄，下次到期日從「最後一次出現那天」
    加上 REVIEW_INTERVALS[已複習次數] 算出來。今天已經出現過的字不會再排。

    回傳 [{"word": 原字, "stage": 這是第幾次複習（0 起算）, "due": 到期日}]。
    """
    today_d = parse_date(today)
    state: dict[str, dict] = {}
    for h in lang_history:
        key = norm(h.get("word") or "")
        if not key:
            continue
        kind = h.get("kind")
        if kind == "new":
            state[key] = {"word": h["word"], "stage": 0, "last": h["date"]}
        elif kind == "review" and isinstance(h.get("review_stage"), int) and key in state:
            state[key]["stage"] = h["review_stage"] + 1
            state[key]["last"] = h["date"]

    due = []
    for info in state.values():
        if info["last"] == today or info["stage"] >= len(REVIEW_INTERVALS):
            continue
        due_d = parse_date(info["last"]) + timedelta(days=REVIEW_INTERVALS[info["stage"]])
        if due_d <= today_d:
            due.append({"word": info["word"], "stage": info["stage"], "due": due_d.isoformat()})
    due.sort(key=lambda d: (d["due"], d["word"]))
    return due[:limit]


def pick_legacy_reviews(lang_history: list[dict], today: str, exclude: set[str], limit: int) -> list[dict]:
    """間隔複習上線前推過的舊字（沒有 kind 欄位），還沒拿出來複習過的，最近推的優先。

    舊字只當作補位用的「一次性回顧」，不排進後續的間隔複習，否則 800 多個舊字
    會一次全部到期、把每天的複習位置塞爆。
    """
    if limit <= 0:
        return []
    reviewed = {norm(h["word"]) for h in lang_history if h.get("kind") == "review" and h.get("word")}
    seen_today = {norm(h["word"]) for h in lang_history if h["date"] == today and h.get("word")}
    picked, picked_keys = [], set()
    for h in reversed(lang_history):
        key = norm(h.get("word") or "")
        if not key or "kind" in h or key in reviewed or key in seen_today:
            continue
        if key in exclude or key in picked_keys:
            continue
        picked.append({"word": h["word"], "stage": "legacy", "due": h["date"]})
        picked_keys.add(key)
        if len(picked) >= limit:
            break
    return picked


NOTE_SOURCE_LABELS = {
    "youtube": "「YouTube 影片」",
    "podcast": "「Podcast」",
    "shorts": "「短影音」",
    "other": "",
}


def parse_timestamp(ts: str | None) -> int | None:
    """把「12:34」「1:02:03」「754」轉成秒數；格式看不懂就回傳 None。"""
    if not ts:
        return None
    parts = ts.strip().replace("：", ":").split(":")
    if not all(p.strip().isdigit() for p in parts) or len(parts) > 3:
        return None
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + int(p)
    return seconds


def link_with_time(link: str, ts: str | None) -> str:
    """YouTube 連結加上 t=秒數，點開直接跳到聽到那個字的地方；其他網站維持原連結。"""
    seconds = parse_timestamp(ts)
    if not link or seconds is None:
        return link
    parsed = urlparse(link)
    host = parsed.netloc.lower()
    is_youtube = host.endswith("youtu.be") or (
        host.endswith("youtube.com") and (parsed.path == "/watch" or parsed.path.startswith("/live/"))
    )
    if not is_youtube:
        return link
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "t"]
    query.append(("t", f"{seconds}s"))
    return urlunparse(parsed._replace(query=urlencode(query)))


def note_source_label(note: dict) -> str:
    """個人紀錄的來源顯示文字：有來源名稱用名稱，沒有就用來源類型。"""
    name = (note.get("source_name") or "").strip()
    if name:
        return f"《{name}》"
    return NOTE_SOURCE_LABELS.get(note.get("source_type") or "", "")


def pick_note_words(notes: list[dict], lang_history: list[dict], limit: int) -> list[dict]:
    """挑出還沒推播過的個人紀錄（已補齊資訊的），最早記的優先，最多 limit 個。

    自己在影片/Podcast 裡遇到的字最值得記，所以優先當「今日新字」推出，
    之後跟其他新字一樣排進間隔複習。還沒補齊意思/例句的字（enriched == False）先跳過，
    等 enrich_notes.py 補好再推。
    """
    if limit <= 0:
        return []
    pushed = {
        norm(h["word"])
        for h in lang_history
        if h.get("word") and (h.get("source") == "note" or h.get("kind") == "new")
    }
    candidates = [
        n
        for n in notes
        if n.get("enriched") and n.get("word") and n.get("meaning") and n.get("example")
        and norm(n["word"]) not in pushed
    ]
    candidates.sort(key=lambda n: n.get("date_added") or "")
    picked, keys = [], set()
    for n in candidates:
        if norm(n["word"]) in keys:
            continue
        keys.add(norm(n["word"]))
        picked.append(
            {
                "word": n["word"],
                "pos": n.get("pos") or "",
                "meaning": n["meaning"],
                "example": n["example"],
                "note_source": note_source_label(n),
                "note_link": link_with_time((n.get("link") or "").strip(), n.get("timestamp")),
                "note_time": (n.get("timestamp") or "").strip(),
                "heard": (n.get("sentence") or "").strip(),
            }
        )
        if len(picked) >= limit:
            break
    return picked


def resolve_review_item(review: dict, words_index: dict, lang_history: list[dict]) -> dict:
    """複習字用單字庫裡的完整資料；單字庫沒有（例如 Gemini 生成的字）就用推播紀錄裡的那筆。"""
    key = norm(review["word"])
    note_entry = next(
        (h for h in reversed(lang_history) if h.get("source") == "note" and norm(h.get("word") or "") == key),
        None,
    )
    # 個人紀錄的字用當初推播時的內容（你自己記的版本），並帶上來源
    if note_entry:
        return {
            k: note_entry.get(k, "")
            for k in ("word", "pos", "meaning", "example", "note_source", "note_link", "note_time", "heard")
        }
    if key in words_index:
        return words_index[key]
    for h in reversed(lang_history):
        if norm(h.get("word") or "") == key:
            return {k: h.get(k, "") for k in ("word", "pos", "meaning", "example")}
    return {"word": review["word"], "pos": "", "meaning": "", "example": ""}


# ---------------------------------------------------------------------------
# 越南文挑選（標籤只有 topic，不做模式輪替）
# ---------------------------------------------------------------------------


def fill_cluster_vi(cluster: list[dict], available: list[dict], prefer_topic: str | None) -> list[dict]:
    have = {w["id"] for w in cluster}
    pool = [w for w in available if w["id"] not in have]
    prefer_key = theme_key(prefer_topic)
    if prefer_key:
        pool.sort(key=lambda w: 0 if theme_key(w.get("topic")) == prefer_key else 1)
    for w in pool:
        if len(cluster) >= CLUSTER_SIZE:
            break
        cluster.append(w)
    return cluster


def pick_cluster_vi(words: list[dict], used_keys: set[str]):
    """挑一組同 topic 的越南文，湊不滿 5 個就用其他 topic 補齊。"""
    available = [w for w in words if w["id"] not in used_keys]
    if not available:
        return None, (None, None)

    shuffled = available[:]
    random.shuffle(shuffled)

    for seed in shuffled:
        key = theme_key(seed.get("topic"))
        if not key:
            continue
        group = [w for w in available if theme_key(w.get("topic")) == key]
        if group:
            cluster = fill_cluster_vi(group[:CLUSTER_SIZE], available, seed.get("topic"))
            return cluster, ("topic", seed.get("topic"))

    seed = shuffled[0]
    cluster = fill_cluster_vi([seed], available, seed.get("topic"))
    return cluster, ("random", None)


# ---------------------------------------------------------------------------
# Gemini 備援（單字庫完全用完時才會觸發）
# ---------------------------------------------------------------------------


def generate_cluster_with_gemini(used_words: set[str]):
    if not GEMINI_API_KEY:
        return None

    prompt = (
        "你是商用英文教材編輯。請生成 5 個「中階到中高階」程度、彼此主題相關的商用英文單字或片語"
        "（不要過於基礎，例如不要 meeting、email 這類簡單字），"
        "且不可以是以下已經使用過的單字："
        + ", ".join(sorted(used_words))
        + "。"
        "只回傳一個 JSON 陣列，不要加任何說明文字或 markdown 標記，陣列中每個物件格式為："
        '{"word": "英文單字", "pos": "詞性縮寫，如 n./v./adj./adv./phr.", '
        '"meaning": "繁體中文意思（簡短）", "example": "一句英文商用情境例句", '
        '"theme": "這 5 個字共通的主題（英文 slug）"}'
    )

    try:
        resp = requests.post(
            GEMINI_URL,
            params={"key": GEMINI_API_KEY},
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=30,
        )
        resp.raise_for_status()
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()

        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
            text = text.strip()

        cluster = json.loads(text)
        cluster = [w for w in cluster if REQUIRED_KEYS.issubset(w.keys())]
        cluster = [w for w in cluster if norm(w["word"]) not in used_words]

        if not cluster:
            return None
        theme = cluster[0].get("theme")
        return cluster[:CLUSTER_SIZE], ("theme", theme)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] Gemini 生成失敗: {e}")
        return None


# ---------------------------------------------------------------------------
# LINE 推播
# ---------------------------------------------------------------------------


def get_line_access_token() -> str | None:
    """用 Channel ID + Channel Secret 換一個短期（30 天）channel access token。

    比起在 LINE Developers Console 手動 Issue 長效 token，這個方式完全靠 API，
    每次執行都重新換發，永遠不會過期失效，也不用手動更新。
    """
    channel_id = os.environ.get("LINE_CHANNEL_ID")
    channel_secret = os.environ.get("LINE_CHANNEL_SECRET")
    if not channel_id or not channel_secret:
        return None

    try:
        resp = requests.post(
            LINE_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "client_credentials",
                "client_id": channel_id,
                "client_secret": channel_secret,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["access_token"]
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 換取 LINE access token 失敗: {e}")
        return None


def make_history_entry(item: dict, lang: str, base: dict, tail: dict) -> dict:
    """把單字庫項目轉成一筆 history 紀錄（base 在前、tail 在後，維持既有欄位順序）。

    回顧網頁（docs/index.html）是靠 word / pos / meaning / example 四個欄位渲染卡片的，
    所以越南文也要填這四個欄位（用 text / type / meaning_zh / example 對應），
    否則新推的越南文在網頁上會變成空白卡。拼音等越南文專屬欄位另外附在後面。
    """
    if lang == "vi":
        return {
            **base,
            "id": item["id"],
            "word": item["text"],
            "pos": item.get("type", ""),
            "meaning": item["meaning_zh"],
            "example": item["example"],
            **tail,
            "romanization": item.get("romanization", ""),
            "example_rom": item.get("example_rom", ""),
            "example_zh": item.get("example_zh", ""),
            "grammar_point": item.get("grammar_point", ""),
        }
    return {
        **base,
        "word": item["word"],
        "pos": item["pos"],
        "meaning": item["meaning"],
        "example": item["example"],
        **tail,
    }


def pick_listening_reminder(history: list[dict]):
    """從個人紀錄裡挑一個「有連結的來源」提醒回去重聽，每天輪流換一個。

    以「不重複的來源」為單位（同一支影片記了很多字算一個），依推播天數輪替，
    這樣每天提醒不同的舊來源，做聽力複習。沒有任何帶連結的個人紀錄時回傳 None。
    """
    notes = load_json(NOTES_PATH, [])
    sources = {}  # link -> {name, count}
    for n in notes:
        link = (n.get("link") or "").strip()
        if not link:
            continue
        entry = sources.setdefault(link, {"name": n.get("source_name") or "", "count": 0})
        entry["count"] += 1

    if not sources:
        return None

    ordered = sorted(sources.items(), key=lambda kv: kv[0])
    day_count = len({h["date"] for h in history})
    link, info = ordered[day_count % len(ordered)]
    return {"link": link, "name": info["name"], "count": info["count"]}


def append_listening_reminder(message: str, reminder: dict | None) -> str:
    if not reminder:
        return message
    name = reminder["name"] or "之前記過單字的影片"
    return (
        message
        + "\n\n🎧 聽力複習：回去聽聽\n"
        + f"{name}（你從這裡記過 {reminder['count']} 個字）\n"
        + reminder["link"]
    )


def to_line_message(m: str | dict) -> dict:
    return {"type": "text", "text": m} if isinstance(m, str) else m


def push_line(messages: str | dict | list) -> None:
    """推播到 LINE。可以傳一則或多則（最多 5 則），同一次 API 呼叫送出。

    每一則可以是文字（str），或已經組好的 LINE 訊息物件（dict，例如語音訊息）。
    """
    if isinstance(messages, (str, dict)):
        messages = [messages]
    printable = "\n\n=== 下一則訊息 ===\n\n".join(
        m if isinstance(m, str) else json.dumps(m, ensure_ascii=False) for m in messages
    )
    line_user_id = os.environ.get("LINE_USER_ID")
    if not line_user_id:
        print("[info] 尚未設定 LINE_USER_ID，略過推播（本機測試模式）")
        print(printable)
        return

    access_token = get_line_access_token()
    if not access_token:
        print("[info] 尚未設定 LINE 金鑰或換取 token 失敗，略過推播（本機測試模式）")
        print(printable)
        return

    resp = requests.post(
        "https://api.line.me/v2/bot/message/push",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
        json={"to": line_user_id, "messages": [to_line_message(m) for m in messages[:5]]},
        timeout=15,
    )
    resp.raise_for_status()
    print("[info] LINE 推播成功")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="每日單字 LINE 推播（多語言）")
    parser.add_argument(
        "--lang",
        choices=SUPPORTED_LANGS,
        default="en",
        help="要推播的語言（預設 en）",
    )
    parser.add_argument(
        "--defer-send",
        metavar="PATH",
        help="寫入紀錄後先不發送 LINE，把訊息存到這個 JSON 檔（之後由 scripts/send_line.py 加上語音一起送）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只印出排版後的推播內容，不寫入 history、不發送 LINE",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    lang = args.lang

    words = load_json(words_path(lang), [])
    if not words:
        rel = words_path(lang).relative_to(BASE_DIR)
        print(f"[error] {rel} 不存在或是空的，請先建立 {lang} 的單字庫。")
        sys.exit(1)

    history = load_json(HISTORY_PATH, [])
    # 各語言各自算「推過沒」與模式輪替，推了英文不會影響越南文的進度
    lang_history = entries_for_lang(history, lang)
    used_keys = {k for k in (history_key(h, lang) for h in lang_history) if k}

    date_str = today_taiwan()
    # 排程觸發：保證一天一次，若今天該語言已經有「排程推播」就略過
    #（避免 cron 偶發重複觸發時重複推）。
    # 手動觸發（workflow_dispatch）：使用者主動加推，不受此限，每次都會推一組新的字。
    if not IS_MANUAL_PUSH:
        scheduled_today = any(
            h["date"] == date_str and h.get("trigger", "schedule") == "schedule"
            for h in lang_history
        )
        if scheduled_today:
            print(f"[info] {date_str} 今日 {lang} 排程推播已完成，略過重複執行。")
            return

    source = "bank"

    if lang == "vi":
        cluster, (cluster_mode, cluster_key) = pick_cluster_vi(words, used_keys)
        if not cluster:
            # 越南文單字庫小，用完就從頭再循環一輪（不呼叫 Gemini）
            print("[info] 越南文單字庫已整輪推播過，重新循環。")
            cluster, (cluster_mode, cluster_key) = pick_cluster_vi(words, set())
            source = "bank-recycled"
    else:
        # 先排到期的複習字，剩下的位置給新字（EN_NEW_MIN ~ EN_NEW_MAX 個），還有空位再補舊字回顧
        due = pick_reviews(lang_history, date_str, CLUSTER_SIZE - EN_NEW_MIN)
        new_count = min(EN_NEW_MAX, CLUSTER_SIZE - len(due))

        # 自己從影片/Podcast 記的字優先當新字，剩下的新字位置才從單字庫挑
        note_words = pick_note_words(load_json(NOTES_PATH, []), lang_history, new_count)
        bank_count = new_count - len(note_words)
        bank_used = used_keys | {norm(n["word"]) for n in note_words}

        cluster, (cluster_mode, cluster_key) = [], ("note", None)
        if bank_count > 0:
            mode = determine_mode(lang_history)
            cluster, (cluster_mode, cluster_key) = pick_cluster(words, bank_used, mode, bank_count)

            if not cluster or len(cluster) < bank_count:
                gemini_result = generate_cluster_with_gemini(bank_used)
                if gemini_result:
                    cluster, (cluster_mode, cluster_key) = gemini_result
                    cluster = cluster[:bank_count]
                    source = "gemini"
        cluster = cluster or []

        exclude = {norm(r["word"]) for r in due} | {norm(w["word"]) for w in cluster + note_words}
        legacy = pick_legacy_reviews(
            lang_history, date_str, exclude, CLUSTER_SIZE - len(due) - len(cluster) - len(note_words)
        )
        words_index = {norm(w["word"]): w for w in words}
        reviews = [
            {**r, "item": resolve_review_item(r, words_index, lang_history)} for r in due + legacy
        ]

    if not cluster and not (lang == "en" and note_words):
        print("[error] 單字庫已用完且 Gemini 生成失敗，請補充 data/en/words.json 或檢查 API 金鑰。")
        sys.exit(1)

    pushed_at = now_taiwan_iso()
    base = {
        "date": date_str,
        "pushed_at": pushed_at,
        "trigger": TRIGGER_LABEL,
        "lang": lang,
    }
    tail = {
        "source": source,
        "cluster_mode": cluster_mode,
        "cluster_key": cluster_key,
    }
    if lang == "vi":
        new_entries = [make_history_entry(w, lang, base, tail) for w in cluster]
    else:
        # 新字在前、複習在後：網頁以每組第一筆的 cluster_mode 當標題，要顯示新字的關聯
        new_entries = [make_history_entry(w, lang, base, {**tail, "kind": "new"}) for w in cluster]
        new_entries += [
            make_history_entry(
                n,
                lang,
                base,
                {
                    "source": "note",
                    "cluster_mode": "note",
                    "cluster_key": None,
                    "kind": "new",
                    "note_source": n["note_source"],
                    "note_link": n["note_link"],
                    "note_time": n["note_time"],
                    "heard": n["heard"],
                },
            )
            for n in note_words
        ]
        new_entries += [
            make_history_entry(
                r["item"],
                lang,
                base,
                {
                    "source": "review",
                    "cluster_mode": "review",
                    "cluster_key": None,
                    "kind": "review",
                    "review_stage": r["stage"],
                    # 個人紀錄的字複習時，語音裡要能再唸一次原句和出處
                    **{k: r["item"][k] for k in ("heard", "note_source") if r["item"].get(k)},
                },
            )
            for r in reviews
        ]

    words_summary = "、".join(w["text"] if lang == "vi" else w["word"] for w in cluster) or "（無）"
    if lang == "en" and note_words:
        words_summary += "；個人紀錄：" + "、".join(n["word"] for n in note_words)
    if lang == "en" and reviews:
        words_summary += "；複習：" + "、".join(r["item"]["word"] for r in reviews)
    action = "選出（dry-run）" if args.dry_run else "推播"
    print(
        f"[info] {action} {lang} 單字組（來源: {source}, 觸發: {TRIGGER_LABEL}, "
        f"模式: {cluster_mode}/{cluster_key}）: {words_summary}"
    )

    meta = {"cluster_mode": cluster_mode, "cluster_key": cluster_key}
    if lang == "en":
        messages = [
            format_push_en(cluster + note_words, [r["item"] for r in reviews], meta, with_audio=bool(args.defer_send))
        ]
        # 聽力複習提醒來自英文的個人單字紀錄（notes.json），只在英文推播帶上，接在最後一則。
        # 它的輪替是看「含這次在內」的推播天數，所以要用 history + new_entries 算，
        # dry-run 才會印出跟實際推播一字不差的內容。
        messages[-1] = append_listening_reminder(
            messages[-1], pick_listening_reminder(entries_for_lang(history + new_entries, lang))
        )
    else:
        messages = [format_message(lang, cluster, meta)]
        if args.defer_send:
            messages[0] = "🎧 今天的越南文語音在下一則，跟著唸幾次就好。\n\n" + messages[0]

    if args.dry_run:
        print("[dry-run] 以下為排版結果，不會寫入 history，也不會發送 LINE：")
        for i, m in enumerate(messages, start=1):
            print("-" * 20 + f" 第 {i} 則 " + "-" * 20)
            print(m)
        print("-" * 50)
        return

    history.extend(new_entries)
    save_json(HISTORY_PATH, history)
    save_json(DOCS_HISTORY_PATH, history)  # docs/ 是 GitHub Pages 實際發布的內容，需同步一份

    if args.defer_send:
        # 先不發送：交給 scripts/send_line.py，等語音做好之後跟語音一起送
        Path(args.defer_send).parent.mkdir(parents=True, exist_ok=True)
        save_json(Path(args.defer_send), {"messages": messages})
        print(f"[info] 訊息已寫到 {args.defer_send}，等語音做好再一起發送")
        return

    push_line(messages)


if __name__ == "__main__":
    main()
