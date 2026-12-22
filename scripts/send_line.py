"""把 push.py --defer-send 存下來的訊息送到 LINE；有語音的話接在後面一起送。

用法（由 GitHub Actions 呼叫）：
    python3 scripts/send_line.py --messages out/messages.json \
        --audio-url https://github.com/.../releases/download/audio-2026-12/2026-12-21-0817.m4a \
        --audio-meta out/podcast/2026-12-21-0817.json

沒有給 --audio-url（例如語音產生失敗）時，只送文字，並在文字最後註明今天沒有語音。
這一集有今日新聞時，語音後面再送一則新聞文字：中文重點、關鍵字、英文全文和逐段中文翻譯、原文連結，
聽不懂的地方可以對照著看。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from push import push_line  # noqa: E402

NO_AUDIO_NOTE = "\n\n（今天的語音產生失敗，只有文字版。）"


LINE_TEXT_LIMIT = 5000  # LINE 文字訊息的字數上限


def news_message(news: dict | None) -> str | None:
    """今日新聞的文字版（一則獨立訊息）。舊格式的新聞沒有翻譯，就只列標題和連結。"""
    if not news or not news.get("headline"):
        return None
    lines = [f"📰 今日新聞（語音裡用簡單英文重寫）\n{news['headline']}"]
    if news.get("summary_zh"):
        lines.append(f"重點：{news['summary_zh']}")
    if news.get("key_terms"):
        lines.append("關鍵字：\n" + "\n".join(f"・{t['term']}：{t['meaning_zh']}" for t in news["key_terms"]))
    if news.get("paragraphs"):
        lines.append("全文與翻譯：\n" + "\n\n".join(f"{p['en']}\n→ {p['zh']}" for p in news["paragraphs"]))
    if news.get("source_url"):
        lines.append(f"原文（{news.get('source_name') or '來源'}）：{news['source_url']}")
    text = "\n\n".join(lines)
    if len(text) > LINE_TEXT_LIMIT:
        text = text[: LINE_TEXT_LIMIT - 20] + "…（太長，後面省略）"
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description="把推播訊息（和語音）送到 LINE")
    parser.add_argument("--messages", required=True, help="push.py --defer-send 寫出的 JSON 檔")
    parser.add_argument("--audio-url", help="語音檔的公開網址（https）")
    parser.add_argument("--audio-meta", help="build_podcast.py 寫出的這一集資訊（取長度）")
    args = parser.parse_args()

    messages = json.loads(Path(args.messages).read_text(encoding="utf-8"))["messages"]

    meta = {}
    if args.audio_url and args.audio_meta and Path(args.audio_meta).exists():
        meta = json.loads(Path(args.audio_meta).read_text(encoding="utf-8"))
    audio_ms = meta.get("duration_ms")

    if args.audio_url and audio_ms:
        messages.append({"type": "audio", "originalContentUrl": args.audio_url, "duration": int(audio_ms)})
        news_text = news_message(meta.get("news"))
        if news_text:
            messages.append(news_text)
    else:
        print("[warn] 沒有語音，只送文字")
        messages[-1] = messages[-1] + NO_AUDIO_NOTE

    push_line(messages)


if __name__ == "__main__":
    main()
