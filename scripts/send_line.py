"""把 push.py --defer-send 存下來的訊息送到 LINE；有語音的話接在後面一起送。

用法（由 GitHub Actions 呼叫）：
    python3 scripts/send_line.py --messages out/messages.json \
        --audio-url https://github.com/.../releases/download/audio-2026-12/2026-12-21-0817.m4a \
        --audio-meta out/podcast/2026-12-21-0817.json

沒有給 --audio-url（例如語音產生失敗）時，只送文字，並在文字最後註明今天沒有語音。
這一集有今日新聞時，文字最後會附上新聞標題和原文連結，想看原文可以點進去。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from push import push_line  # noqa: E402

NO_AUDIO_NOTE = "\n\n（今天的語音產生失敗，只有文字版。）"


def news_note(news: dict | None) -> str:
    if not news or not news.get("headline"):
        return ""
    note = f"\n\n📰 今日新聞（語音裡用簡單英文重寫）：\n{news['headline']}"
    if news.get("source_url"):
        source = news.get("source_name") or "原文"
        note += f"\n{source}：{news['source_url']}"
    return note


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
        messages[-1] = messages[-1] + news_note(meta.get("news"))
        messages.append({"type": "audio", "originalContentUrl": args.audio_url, "duration": int(audio_ms)})
    else:
        print("[warn] 沒有語音，只送文字")
        messages[-1] = messages[-1] + NO_AUDIO_NOTE

    push_line(messages)


if __name__ == "__main__":
    main()
