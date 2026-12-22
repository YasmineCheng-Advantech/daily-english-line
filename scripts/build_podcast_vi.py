"""把最近一次越南文推播的單字做成一段入門語音（約 3~4 分鐘）。

給越南文還在起步的人聽：不放新聞、不放對話，只教當天的 5 個字，重點是「聽清楚、跟著唸」。

每一集的結構：
1. 開場（中文）：今天幾個字、主題
2. 每個字：
   中文「第 N 個」→ 越南文慢慢唸一次 → 留空白跟著唸 → 再唸一次 → 留空白再跟著唸 → 中文意思
   → 中文「例句」→ 越南文例句（慢）→ 留空白 → 例句的中文意思
3. 最後複習：只唸越南文，留空白讓你先想意思，再說中文
4. 結尾

語音：edge-tts（免費、不需要金鑰）。中文用台灣華語的聲音；越南文用北部腔的聲音，放慢速度。

用法：
    python3 scripts/build_podcast_vi.py --out build/podcast-vi               # 用最近一次越南文推播
    python3 scripts/build_podcast_vi.py --out build/podcast-vi --script-only # 只印出腳本
    python3 scripts/build_podcast_vi.py --out build/podcast-vi --tts silent  # 不呼叫語音服務，測流程

產出：
    {out}/vi-{episode_id}.m4a   音檔
    {out}/vi-{episode_id}.json  這一集的資訊（長度等，給 send_line.py 用）
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_podcast import (  # noqa: E402
    HISTORY_PATH,
    TTSError,
    WAV_OUT,
    audio_duration,
    concat_wavs,
    episode_id_for,
    make_silence,
    run_ffmpeg,
)

VOICES = {
    "zh": ("zh-TW-HsiaoChenNeural", "-5%"),  # 中文說明
    "vi": ("vi-VN-HoaiMyNeural", "-25%"),  # 越南文單字（放慢）
    "vi2": ("vi-VN-NamMinhNeural", "-20%"),  # 越南文例句（換一個聲音，也稍微放慢）
}
CHINESE_NUMBERS = "一二三四五六七八九十"


def latest_vi_push(history: list[dict], pushed_at: str | None = None) -> list[dict]:
    vi = [h for h in history if h.get("lang") == "vi" and h.get("pushed_at")]
    if not vi:
        return []
    target = pushed_at or max(h["pushed_at"] for h in vi)
    return [h for h in vi if h["pushed_at"] == target]


def repeat_pause(text: str, base: float = 1.5, per_word: float = 0.5) -> dict:
    """留給聽的人跟著唸的空白：越南文一個音節算一個字。"""
    return {"pause": round(base + per_word * len(text.split()), 1)}


def build_segments(words: list[dict]) -> list[dict]:
    seg: list[dict] = []

    def zh(text: str) -> None:
        seg.append({"voice": "zh", "text": text})

    topic = words[0].get("cluster_key") if words else None
    intro = f"今天的越南文，有 {len(words)} 個字"
    intro += f"，主題是{topic}。" if topic else "。"
    intro += "聽到越南文的時候，試著跟著唸出來。"
    zh(intro)
    seg.append({"pause": 0.8})

    for i, w in enumerate(words, start=1):
        num = CHINESE_NUMBERS[i - 1] if i <= len(CHINESE_NUMBERS) else str(i)
        zh(f"第{num}個。")
        seg.append({"voice": "vi", "text": w["word"]})
        seg.append(repeat_pause(w["word"]))
        seg.append({"voice": "vi", "text": w["word"]})
        seg.append(repeat_pause(w["word"]))
        zh(f"意思是：{w['meaning']}。")
        if w.get("example") and w.get("example_zh"):
            zh("例句。")
            seg.append({"voice": "vi2", "text": w["example"]})
            seg.append(repeat_pause(w["example"], base=1.5, per_word=0.45))
            zh(w["example_zh"])
        seg.append({"pause": 1.2})

    zh("最後複習一次。聽到越南文，先想想是什麼意思。")
    seg.append({"pause": 0.6})
    for w in words:
        seg.append({"voice": "vi", "text": w["word"]})
        seg.append({"pause": 2.5})
        zh(w["meaning"])
        seg.append({"pause": 0.8})

    zh("今天就到這裡，明天見！")
    seg.append({"voice": "vi", "text": "Hẹn gặp lại!"})
    return seg


# ---------------------------------------------------------------------------
# 語音合成
# ---------------------------------------------------------------------------


def edge_line(text: str, voice_key: str, out_wav: Path) -> None:
    try:
        import edge_tts
    except ImportError as e:
        raise TTSError("沒有安裝 edge-tts") from e
    voice, rate = VOICES[voice_key]
    with tempfile.TemporaryDirectory() as tmp:
        mp3 = Path(tmp) / "line.mp3"
        # edge-tts 偶爾會被中途斷線，等一下重試通常就好
        for attempt in range(4):
            try:
                asyncio.run(edge_tts.Communicate(text, voice, rate=rate).save(str(mp3)))
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 3:
                    raise TTSError(f"edge-tts 失敗（{voice}）：{e}") from e
                print(f"[warn] edge-tts 第 {attempt + 1} 次失敗，{5 * (attempt + 1)} 秒後重試：{e}")
                time.sleep(5 * (attempt + 1))
        run_ffmpeg(["-i", str(mp3), *WAV_OUT, str(out_wav)])


def silent_line(text: str, voice_key: str, out_wav: Path) -> None:
    make_silence(max(0.8, len(text) * (0.25 if voice_key == "zh" else 0.08)), out_wav)


def main() -> None:
    parser = argparse.ArgumentParser(description="把最近一次越南文推播做成一段入門語音")
    parser.add_argument("--out", required=True, help="輸出資料夾")
    parser.add_argument("--pushed-at", help="指定哪一次推播（預設最近一次）")
    parser.add_argument("--script-only", action="store_true", help="只印出腳本，不產生語音")
    parser.add_argument("--tts", default="edge", choices=["edge", "silent"], help="silent 是不呼叫語音服務的測試用無聲版本")
    args = parser.parse_args()

    history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    words = latest_vi_push(history, args.pushed_at)
    if not words:
        print("[error] 找不到越南文推播紀錄。")
        sys.exit(1)
    pushed_at = words[0]["pushed_at"]
    episode_id = "vi-" + episode_id_for(pushed_at)
    segments = build_segments(words)

    print(f"[info] 越南文第 {episode_id} 集：{len(words)} 個字")
    for s in segments:
        print(f"  ({s['pause']} 秒空白)" if "pause" in s else f"  [{s['voice']}] {s['text']}")
    if args.script_only:
        return

    render = edge_line if args.tts == "edge" else silent_line
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        parts = []
        for i, s in enumerate(segments):
            wav = Path(tmp) / f"{i:03d}.wav"
            if "pause" in s:
                make_silence(s["pause"], wav)
            else:
                render(s["text"], s["voice"], wav)
                # 每句後面留一點自然的停頓
                gap = Path(tmp) / f"{i:03d}-gap.wav"
                make_silence(0.35, gap)
                parts.append(wav)
                wav = gap
            parts.append(wav)
        audio = out_dir / f"{episode_id}.m4a"
        concat_wavs(parts, audio, extra=["-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1", "-movflags", "+faststart"])

    duration = audio_duration(audio)
    meta = {
        "id": episode_id,
        "pushed_at": pushed_at,
        "title": f"{pushed_at[:10]}｜越南文：" + "、".join(w["word"] for w in words),
        "file": audio.name,
        "bytes": audio.stat().st_size,
        "duration_ms": int(duration * 1000),
        "tts": [args.tts],
        "words": [w["word"] for w in words],
        "news": None,
    }
    (out_dir / f"{episode_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[info] 完成：{audio}（{duration:.0f} 秒）")


if __name__ == "__main__":
    main()
