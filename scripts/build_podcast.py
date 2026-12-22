"""把最近一次英文推播的單字做成一集 Podcast（約 3~5 分鐘，以開會情境為主）。

每一集的結構：
1. 開場：今天有幾個新字、幾個複習字
2. 今天的字：每個字唸單字、中文意思、例句；自己記的字另外唸出聽到的原句和出處
3. 今日新聞：每天早上排程的 Claude 工作階段上網查一則真實的科技／半導體新聞，用自己的話寫成
   150~200 字的英文短報導（存在 claude/news-feed 分支的 news/latest.json）。沒有當天或前一天的
   新聞就跳過這段。新聞段的順序：
   a. 先用中文講這則新聞的重點，再介紹 4~5 個新聞裡的關鍵字（英文＋中文）
   b. 第一次：一段英文接一句中文意思（edge-tts）
   c. 第二次：整篇英文從頭念到尾，不配中文（Gemini 語音，失敗時改用 edge-tts）
   舊格式的新聞（沒有中文重點和分段翻譯）只念一次英文。
4. 模擬會議對話：兩個人（Alex、Mia）用今天的字討論這則新聞（腳本由 Gemini 寫）
5. 跟著說（shadowing）：2~3 句實用的開會句型，每句後面留空白讓你跟著唸
6. 結尾

語音：旁白和對話用 edge-tts（免費、不需要金鑰）；新聞段先試 Gemini 語音（單人），
它的免費額度少又不穩定，所以只用在這一段，失敗就改回 edge-tts。
Gemini 寫不出對話腳本時，那一集就沒有對話。

用法：
    python3 scripts/build_podcast.py --out build/podcast             # 用最近一次英文推播
    python3 scripts/build_podcast.py --out build/podcast --script-only  # 只印出腳本，不產生語音
    python3 scripts/build_podcast.py --out build/podcast --tts silent   # 不呼叫語音服務，用無聲片段測流程
    python3 scripts/build_podcast.py --out build/podcast --news out/news.json  # 加上今日新聞

產出：
    {out}/{episode_id}.m4a   音檔（AAC；LINE 的語音訊息支援 m4a）
    {out}/{episode_id}.json  這一集的資訊（標題、說明、長度、單字），給 publish_podcast.py 更新節目資訊用
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
HISTORY_PATH = BASE_DIR / "data" / "history.json"
WORDS_PATH = BASE_DIR / "data" / "en" / "words.json"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_TEXT_MODEL = os.environ.get("GEMINI_TEXT_MODEL", "gemini-flash-latest")
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

SAMPLE_RATE = 24000
# 主持人用一個聲音；會議對話的兩個人各用一個聲音
# edge-tts 的 Multilingual 聲音可以直接唸夾雜中文的句子
EDGE_VOICES = {
    "Host": "en-US-AvaMultilingualNeural",
    "News": "en-US-BrianMultilingualNeural",
    "Reader": "en-US-BrianMultilingualNeural",  # 新聞第一次分段念（和主持人的中文穿插）
    "Alex": "en-US-AndrewMultilingualNeural",
    "Mia": "en-US-EmmaMultilingualNeural",
}
EDGE_RATE = "-8%"  # 稍微放慢，比較好聽懂

# 新聞段用 Gemini 語音唸；依序嘗試這些模型
GEMINI_TTS_MODELS = [
    m.strip()
    for m in os.environ.get("GEMINI_TTS_MODELS", "gemini-3.8-flash-tts,gemini-3.1-flash-tts-preview").split(",")
    if m.strip()
]
GEMINI_TTS_VOICE = os.environ.get("GEMINI_TTS_VOICE", "Charon")


# ---------------------------------------------------------------------------
# 讀資料
# ---------------------------------------------------------------------------


def norm(w: str) -> str:
    return w.strip().lower()


def latest_push(history: list[dict], pushed_at: str | None = None) -> list[dict]:
    """取出最近一次（或指定 pushed_at 那一次）英文推播的那一組字。"""
    en = [h for h in history if h.get("lang", "en") == "en" and h.get("pushed_at")]
    if not en:
        return []
    target = pushed_at or max(h["pushed_at"] for h in en)
    return [h for h in en if h["pushed_at"] == target]


def episode_id_for(pushed_at: str) -> str:
    # "2026-12-21 08:17:03.123456" -> "2026-12-21-0817"
    return pushed_at[:10] + "-" + pushed_at[11:16].replace(":", "")


def split_items(group: list[dict], words_index: dict) -> tuple[list[dict], list[dict]]:
    """分成新字與複習字，並補上單字庫裡的完整資料（個人紀錄的字用推播時那一筆）。"""
    new, review = [], []
    for h in group:
        item = {k: h.get(k, "") for k in ("word", "pos", "meaning", "example")}
        if h.get("source") != "note" and norm(h["word"]) in words_index:
            bank = words_index[norm(h["word"])]
            item.update({k: bank.get(k, item[k]) for k in ("pos", "meaning", "example")})
        for k in ("heard", "note_source", "note_time"):
            if h.get(k):
                item[k] = h[k]
        (review if h.get("kind") == "review" else new).append(item)
    return new, review


def load_news(path: str | None, episode_date: str) -> dict | None:
    """讀今日新聞（claude/news-feed 分支的 news/latest.json）。

    只用當天或前一天的新聞；格式不對或太舊就回傳 None，該集跳過新聞段。
    """
    if not path or not Path(path).exists():
        return None
    try:
        news = json.loads(Path(path).read_text(encoding="utf-8"))
        from datetime import date

        age = (date.fromisoformat(episode_date) - date.fromisoformat(news["date"])).days
        if not 0 <= age <= 1:
            print(f"[warn] 新聞日期 {news['date']} 不是今天或昨天，跳過新聞段")
            return None
        if not (news.get("headline") and news.get("brief")):
            return None
        news["brief"] = " ".join(str(news["brief"]).split())
        # 中文重點、關鍵字、分段翻譯是後來加的欄位，舊的新聞檔沒有
        news["summary_zh"] = str(news.get("summary_zh", "")).strip()
        news["key_terms"] = [
            t for t in news.get("key_terms") or [] if str(t.get("term", "")).strip() and str(t.get("meaning_zh", "")).strip()
        ]
        news["paragraphs"] = [
            p for p in news.get("paragraphs") or [] if str(p.get("en", "")).strip() and str(p.get("zh", "")).strip()
        ]
        return news
    except (ValueError, KeyError, TypeError) as e:
        print(f"[warn] 新聞檔讀不懂，跳過新聞段：{e}")
        return None


# ---------------------------------------------------------------------------
# 腳本
# ---------------------------------------------------------------------------


# Gemini 的文字模型偶爾會 503（忙碌）或逾時，所以依序換模型、每個模型重試幾次
GEMINI_TEXT_FALLBACKS = ["gemini-flash-lite-latest", "gemini-2.5-flash-lite"]


def call_gemini_text(prompt: str) -> str | None:
    if not GEMINI_API_KEY:
        return None
    for model in [GEMINI_TEXT_MODEL, *GEMINI_TEXT_FALLBACKS]:
        for attempt in range(3):
            try:
                resp = requests.post(
                    f"{GEMINI_BASE}/{model}:generateContent",
                    params={"key": GEMINI_API_KEY},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json"},
                    },
                    timeout=90,
                )
                if resp.status_code == 404:
                    print(f"[warn] Gemini 模型 {model} 不存在，換下一個")
                    break
                resp.raise_for_status()
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text.startswith("```"):
                    text = text.strip("`")
                    if text.lower().startswith("json"):
                        text = text[4:]
                return text.strip()
            except Exception as e:  # noqa: BLE001
                print(f"[warn] Gemini 寫對話腳本失敗（{model}，第 {attempt + 1} 次）：{e}")
                time.sleep(5 * (attempt + 1))
    return None


def generate_dialogue(new: list[dict], review: list[dict], news: dict | None = None) -> tuple[list[dict], list[str]]:
    """請 Gemini 用今天的字寫一段會議對話，加上 2~3 句可以跟著唸的開會句型。

    有今日新聞時，對話是兩個同事討論這則新聞對公司的影響。
    失敗時回傳 ([], [])，該集就只有單字和例句。
    """
    targets = [w["word"] for w in new + review]
    topic = ""
    if news:
        topic = (
            "In the meeting they discuss this news story and what it could mean for their company "
            "(stick to the facts in the story; do not invent new facts about real companies):\n"
            f"Headline: {news['headline']}\nStory: {news['brief']}\n"
        )
    prompt = (
        "You write short listening practice for a Taiwanese professional who will soon join "
        "meetings with overseas colleagues (upper-intermediate English).\n"
        "Write a realistic work meeting between two colleagues, Alex and Mia, that naturally uses "
        f"ALL of these words or phrases (inflections allowed): {json.dumps(targets, ensure_ascii=False)}.\n"
        + topic +
        "Rules: 8 to 12 lines in total, alternating speakers, each line at most 30 words, "
        "natural spoken meeting English (clarifying, agreeing, pushing back, summarizing next steps). "
        "Then pick 3 reusable meeting sentences from the dialogue that the listener can repeat aloud: "
        "each must be a complete sentence of 6 to 14 words (not a fragment), useful in any meeting.\n"
        'Return ONLY JSON, no markdown: {"dialogue": [{"speaker": "Alex", "text": "..."}], '
        '"phrases": ["...", "...", "..."]}'
    )
    text = call_gemini_text(prompt)
    if not text:
        return [], []
    try:
        data = json.loads(text)
        dialogue = [
            {"speaker": d["speaker"], "text": " ".join(str(d["text"]).split())}
            for d in data.get("dialogue", [])
            if d.get("speaker") in ("Alex", "Mia") and str(d.get("text", "")).strip()
        ]
        phrases = [" ".join(str(p).split()) for p in data.get("phrases", []) if len(str(p).split()) >= 5][:3]
        if len(dialogue) < 4:
            return [], []
        return dialogue, phrases
    except (ValueError, KeyError, TypeError) as e:
        print(f"[warn] 對話腳本格式不對：{e}")
        return [], []


def build_segments(
    new: list[dict], review: list[dict], dialogue: list[dict], phrases: list[str], news: dict | None = None
) -> list[dict]:
    """組出整集的段落。

    每個段落是 {"speaker": "Host"/"News"/"Alex"/"Mia", "text": ...} 或 {"pause": 秒數}。
    相鄰的同類段落（主持人旁白、或整段對話）會合併成一次語音合成。
    """
    seg: list[dict] = []

    def host(text: str) -> None:
        seg.append({"speaker": "Host", "text": text})

    host(
        "Welcome to your daily business English. "
        f"今天有 {len(new)} 個新字，和 {len(review)} 個複習字。"
        "Listen first, then try saying the phrases out loud with me."
    )
    seg.append({"pause": 0.8})

    for i, w in enumerate(new, start=1):
        line = f"New word {i}: {w['word']}. {w['word']}. 意思是：{w['meaning']}。 For example: {w['example']}"
        if w.get("heard"):
            where = w.get("note_source") or "a video you watched"
            where = where.strip("「」《》")
            line += f" You noted this word from {where}. Here's what you heard: {w['heard']}"
        host(line)
        seg.append({"pause": 1.0})

    if review:
        host("Now, a quick review. Try to recall the meaning before I say it.")
        for w in review:
            line = f"{w['word']}... 意思是：{w['meaning']}。 {w['example']}"
            if w.get("heard"):
                line += f" Remember, you heard: {w['heard']}"
            host(line)
            seg.append({"pause": 0.6})

    if news:
        seg.extend(news_segments(news))

    if dialogue:
        if news:
            host("Now, Alex and Mia talk about this news in a meeting. Listen for today's words.")
        else:
            host("Now let's hear these words in a meeting. Alex and Mia are discussing a project.")
        seg.append({"pause": 0.6})
        for d in dialogue:
            seg.append({"speaker": d["speaker"], "text": d["text"]})
        seg.append({"pause": 1.0})

    if not phrases:
        # 沒有對話腳本時，拿新字的例句當跟讀句
        phrases = [w["example"] for w in new[:2]]
    if phrases:
        host("Your turn. Repeat each sentence after me, out loud if you can.")
        for p in phrases:
            host(p)
            # 留給聽的人跟著唸的時間：大約是句子長度的 1.3 倍
            seg.append({"pause": round(1.5 + 0.45 * len(p.split()), 1), "keep": True})

    host("That's it for today. 明天見！See you tomorrow.")
    return seg


def news_segments(news: dict) -> list[dict]:
    """新聞段：中文重點 → 關鍵字 → 分段英文配中文 → 整篇英文再聽一次。

    舊格式（沒有分段翻譯）就只念一次英文。
    """
    seg: list[dict] = []

    def host(text: str) -> None:
        seg.append({"speaker": "Host", "text": text})

    full = f"{news['headline']}. {news['brief']}"
    if not news.get("paragraphs"):
        host(
            "Next, today's business news. Listen for the main point first. "
            "這段新聞是根據真實報導、用簡單的英文重新寫的。"
        )
        seg.append({"pause": 0.8})
        seg.append({"speaker": "News", "text": full})
        seg.append({"pause": 1.0})
        return seg

    intro = "Next, today's tech news. 這段新聞是根據真實報導、用簡單的英文重新寫的。"
    if news.get("summary_zh"):
        intro += f"先用中文說重點：{news['summary_zh']}"
    host(intro)
    if news.get("key_terms"):
        host("Here are some key words you'll hear in this story. 先認識幾個新聞裡的關鍵字。")
        for t in news["key_terms"]:
            host(f"{t['term']}. 意思是：{t['meaning_zh']}。")
    host("First, let's go through the story part by part. 每一段英文後面，我會說中文意思。")
    for p in news["paragraphs"]:
        seg.append({"speaker": "Reader", "text": p["en"]})
        host(p["zh"])
    host("Now, listen to the whole story again, in English only. 這次不配中文，試著聽懂整篇。")
    seg.append({"pause": 0.8})
    seg.append({"speaker": "News", "text": full})
    seg.append({"pause": 1.0})
    return seg


def group_segments(seg: list[dict]) -> list[dict]:
    """把相鄰的旁白合併、相鄰的對話合併，減少語音合成的呼叫次數。

    只有「跟著說」後面的空白（標了 keep）會真的切開段落；其他短暫停頓會被拿掉，
    讓整段旁白可以一次合成（Gemini 語音的免費額度很少，呼叫次數越少越好）。

    回傳 [{"kind": "host", "lines": [...]}, {"kind": "dialogue", "lines": [...]}, {"kind": "pause", "seconds": x}]
    """
    groups: list[dict] = []
    for s in seg:
        if "pause" in s:
            if s.get("keep"):
                groups.append({"kind": "pause", "seconds": s["pause"]})
            continue
        kind = {"Host": "host", "Reader": "host", "News": "news"}.get(s["speaker"], "dialogue")
        if groups and groups[-1]["kind"] == kind:
            groups[-1]["lines"].append(s)
        else:
            groups.append({"kind": kind, "lines": [s]})
    return groups


# ---------------------------------------------------------------------------
# 語音合成
# ---------------------------------------------------------------------------


class TTSError(Exception):
    pass


def edge_tts_render(group: dict, out_wav: Path) -> None:
    try:
        import edge_tts
    except ImportError as e:
        raise TTSError("沒有安裝 edge-tts") from e

    async def render_line(text: str, voice: str, path: Path) -> None:
        await edge_tts.Communicate(text, voice, rate=EDGE_RATE).save(str(path))

    with tempfile.TemporaryDirectory() as tmp:
        parts = []
        for i, line in enumerate(group["lines"]):
            mp3 = Path(tmp) / f"{i}.mp3"
            # edge-tts 偶爾會被中途斷線（close code 1006），等一下重試通常就好
            for attempt in range(4):
                try:
                    asyncio.run(render_line(line["text"], EDGE_VOICES[line["speaker"]], mp3))
                    break
                except Exception as e:  # noqa: BLE001
                    if attempt == 3:
                        raise TTSError(f"edge-tts 失敗：{e}") from e
                    print(f"[warn] edge-tts 第 {attempt + 1} 次失敗，{5 * (attempt + 1)} 秒後重試：{e}")
                    time.sleep(5 * (attempt + 1))
            wav = Path(tmp) / f"{i}.wav"
            run_ffmpeg(["-i", str(mp3), *WAV_OUT, str(wav)])
            parts.append(wav)
            gap = Path(tmp) / f"{i}-gap.wav"
            make_silence(0.35 if group["kind"] == "dialogue" else 0.5, gap)
            parts.append(gap)
        concat_wavs(parts, out_wav)


def gemini_tts_render(group: dict, out_wav: Path) -> None:
    """用 Gemini 語音模型（單人）唸一段文字。只用在新聞段。"""
    if not GEMINI_API_KEY:
        raise TTSError("沒有 GEMINI_API_KEY")
    import base64

    text = " ".join(l["text"] for l in group["lines"])
    prompt = (
        "Read this business news story aloud like a calm, clear news anchor, "
        "at a slightly slower pace than usual for English learners:\n\n" + text
    )
    errors = []
    for model in GEMINI_TTS_MODELS:
        try:
            resp = requests.post(
                f"{GEMINI_BASE}/{model}:generateContent",
                params={"key": GEMINI_API_KEY},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": GEMINI_TTS_VOICE}}},
                    },
                },
                timeout=180,
            )
            if resp.status_code != 200:
                errors.append(f"{model} 回應 {resp.status_code}：{resp.text[:200]}")
                continue
            part = resp.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
            pcm = base64.b64decode(part["data"])
            rate = SAMPLE_RATE
            mime = part.get("mimeType", "")
            if "rate=" in mime:
                rate = int(mime.split("rate=")[1].split(";")[0])
            run_ffmpeg(["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0", *WAV_OUT, str(out_wav)], stdin=pcm)
            dur = audio_duration(out_wav)
            # 防呆：語音長度和字數差太多（例如模型唸到失控），就不要用
            words = len(text.split())
            if not words / 4.0 <= dur <= words / 1.2:
                errors.append(f"{model} 的語音長度不合理（{words} 字、{dur:.0f} 秒）")
                continue
            return
        except (requests.RequestException, KeyError, IndexError, ValueError, subprocess.CalledProcessError) as e:
            errors.append(f"{model}：{e}")
    raise TTSError("Gemini 語音失敗：" + "；".join(errors))


def silent_render(group: dict, out_wav: Path) -> None:
    """測試用：不呼叫任何語音服務，依字數產生等長的無聲片段。"""
    words = sum(len(l["text"].split()) for l in group["lines"])
    make_silence(max(1.0, words * 0.35), out_wav)


ENGINES = {"edge": edge_tts_render, "gemini": gemini_tts_render, "silent": silent_render}


def render_group(group: dict, out_wav: Path, engines: list[str], failed: set[str], used: set[str]) -> None:
    """依序嘗試語音引擎；某個引擎失敗過一次，這一集後面就不再用它（避免一直等逾時）。"""
    errors = []
    for name in engines:
        if name in failed:
            continue
        try:
            ENGINES[name](group, out_wav)
            used.add(name)
            group["engine"] = name
            return
        except TTSError as e:
            errors.append(str(e))
            failed.add(name)
            print(f"[warn] {e}；改用下一個語音引擎")
    raise TTSError("所有語音引擎都失敗：" + "；".join(errors))


# ---------------------------------------------------------------------------
# ffmpeg
# ---------------------------------------------------------------------------

WAV_OUT = ["-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le"]


def run_ffmpeg(args: list[str], stdin: bytes | None = None) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", *args],
        input=stdin,
        check=True,
    )


def make_silence(seconds: float, out_wav: Path) -> None:
    run_ffmpeg(
        ["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono", "-t", f"{seconds:.2f}", *WAV_OUT, str(out_wav)]
    )


def concat_wavs(parts: list[Path], out: Path, extra: list[str] | None = None) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        for p in parts:
            f.write(f"file '{p.resolve()}'\n")
        listing = f.name
    try:
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", listing, *(extra or WAV_OUT), str(out)])
    finally:
        os.unlink(listing)


def audio_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(out.stdout.strip())


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def describe(new: list[dict], review: list[dict], has_dialogue: bool, news: dict | None = None) -> str:
    lines = ["今日新字："]
    lines += [f"・{w['word']}（{w['pos']}）{w['meaning']}" for w in new]
    if review:
        lines.append("複習：")
        lines += [f"・{w['word']}：{w['meaning']}" for w in review]
    if news:
        lines.append(f"今日新聞：{news['headline']}")
    if has_dialogue:
        lines.append("本集包含用這些字的模擬會議對話，和跟著說的開會句型。")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="把最近一次英文推播做成一集 Podcast")
    parser.add_argument("--out", required=True, help="輸出資料夾")
    parser.add_argument("--pushed-at", help="指定哪一次推播（預設最近一次）")
    parser.add_argument("--script-only", action="store_true", help="只印出腳本，不產生語音")
    parser.add_argument(
        "--tts",
        default="edge",
        help="語音引擎的嘗試順序，逗號分隔：edge、silent（silent 是不呼叫語音服務的測試用無聲版本）",
    )
    parser.add_argument("--news", help="今日新聞 JSON（claude/news-feed 分支的 news/latest.json）")
    parser.add_argument(
        "--news-tts",
        default="gemini,edge",
        help="新聞段語音引擎的嘗試順序（預設先 Gemini 語音，失敗改 edge-tts）",
    )
    args = parser.parse_args()

    history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    group = latest_push(history, args.pushed_at)
    if not group:
        print("[error] 找不到英文推播紀錄。")
        sys.exit(1)
    pushed_at = group[0]["pushed_at"]
    episode_id = episode_id_for(pushed_at)

    words = json.loads(WORDS_PATH.read_text(encoding="utf-8"))
    new, review = split_items(group, {norm(w["word"]): w for w in words})
    news = load_news(args.news, pushed_at[:10])
    dialogue, phrases = generate_dialogue(new, review, news)
    segments = build_segments(new, review, dialogue, phrases, news)

    print(
        f"[info] 第 {episode_id} 集：新字 {len(new)}、複習 {len(review)}、"
        f"新聞 {'有' if news else '無'}、對話 {len(dialogue)} 句"
    )
    for s in segments:
        print(f"  ({s['pause']} 秒空白)" if "pause" in s else f"  {s['speaker']}: {s['text']}")
    if args.script_only:
        return

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = [e.strip() for e in args.tts.split(",") if e.strip()]
    news_engines = [e.strip() for e in args.news_tts.split(",") if e.strip()]
    if "silent" in engines:
        news_engines = engines  # 測試時新聞段也不呼叫語音服務
    failed: set[str] = set()
    used: set[str] = set()
    with tempfile.TemporaryDirectory() as tmp:
        parts = []
        for i, g in enumerate(group_segments(segments)):
            wav = Path(tmp) / f"{i:03d}.wav"
            if g["kind"] == "pause":
                make_silence(g["seconds"], wav)
            else:
                render_group(g, wav, news_engines if g["kind"] == "news" else engines, failed, used)
                words_in = sum(len(l["text"].split()) for l in g["lines"])
                print(f"[info] 段落 {i}（{g['kind']}，{words_in} 個字，{g['engine']}）：{audio_duration(wav):.1f} 秒")
            parts.append(wav)
        audio = out_dir / f"{episode_id}.m4a"
        concat_wavs(parts, audio, extra=["-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1", "-movflags", "+faststart"])

    duration = audio_duration(audio)
    meta = {
        "id": episode_id,
        "pushed_at": pushed_at,
        "title": f"{pushed_at[:10]}｜" + "、".join(w["word"] for w in new),
        "description": describe(new, review, bool(dialogue), news),
        "file": audio.name,
        "bytes": audio.stat().st_size,
        "duration_ms": int(duration * 1000),
        "tts": sorted(used),
        "words": [w["word"] for w in new],
        "review": [w["word"] for w in review],
        "news": (
            {
                k: news.get(k, "")
                for k in ("date", "headline", "source_name", "source_url", "summary_zh", "key_terms", "paragraphs")
            }
            if news
            else None
        ),
    }
    (out_dir / f"{episode_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[info] 完成：{audio}（{duration:.0f} 秒，語音：{', '.join(meta['tts'])}）")


if __name__ == "__main__":
    main()
