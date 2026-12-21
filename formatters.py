"""各語言的推播訊息排版。

push.py 只負責挑字與寫紀錄，「長什麼樣子」全部集中在這裡，
之後要加泰文等新語言，只要在 FORMATTERS 註冊一個新的 formatter 就好。

對外只有一個進入點：

    format_message(lang, items, meta) -> str

- `lang`  語言碼（"en" / "vi"）
- `items` 這次要推的一組單字（list[dict]，元素就是 data/{lang}/words.json 裡的原始物件）
- `meta`  這組的關聯資訊，目前有 {"cluster_mode": str, "cluster_key": str | None}
"""


MODE_LABELS_EN = {
    "theme": "主題",
    "root": "字根字首字尾",
    "synonym": "相似字",
    "antonym": "反義字",
    "random": "精選",
    "note": "你自己記的字",
}

MODE_LABELS_VI = {
    "topic": "主題",
    "random": "精選",
}


def format_message_en(items: list[dict], meta: dict) -> str:
    label = MODE_LABELS_EN.get(meta.get("cluster_mode"), "精選")
    key = meta.get("cluster_key")

    header = f"📘 今日 {len(items)} 個商用英文單字（關聯：{label}"
    header += f" - {key}）" if key else "）"

    lines = [header, ""]
    for i, w in enumerate(items, start=1):
        lines.append(f"{i}. {w['word']} ({w['pos']})")
        lines.append(f"   意思：{w['meaning']}")
        lines.append(f"   例句：{w['example']}")
        lines.append("")
    return "\n".join(lines).rstrip()


def format_message_vi(items: list[dict], meta: dict) -> str:
    """越南文排版：比英文多一行羅馬拼音，例句附拼音與中文，最後帶文法點。

    越南文的難處在「看得懂字也唸不出來」，所以拼音跟聲調提醒要放在顯眼位置。
    """
    label = MODE_LABELS_VI.get(meta.get("cluster_mode"), "精選")
    key = meta.get("cluster_key")

    header = f"🇻🇳 今日 {len(items)} 個越南文（{label}"
    header += f"：{key}）" if key else "）"

    lines = [header, ""]
    for i, w in enumerate(items, start=1):
        lines.append(f"{i}. {w['text']}")
        lines.append(f"   唸法：{w['romanization']}")
        lines.append(f"   意思：{w['meaning_zh']}")
        if w.get("tone_note"):
            lines.append(f"   發音提醒：{w['tone_note']}")
        lines.append(f"   例句：{w['example']}")
        if w.get("example_rom"):
            lines.append(f"         （{w['example_rom']}）")
        lines.append(f"         {w['example_zh']}")
        if w.get("grammar_point"):
            lines.append(f"   文法：{w['grammar_point']}")
        lines.append("")
    return "\n".join(lines).rstrip()


# ---------------------------------------------------------------------------
# 英文：新字 + 複習（搭配每天的語音）
# ---------------------------------------------------------------------------


def _word_lines(i: int, w: dict) -> list[str]:
    lines = [
        f"{i}. {w['word']} ({w['pos']})",
        f"   意思：{w['meaning']}",
        f"   例句：{w['example']}",
    ]
    if w.get("heard"):
        lines.append(f"   🎧 你聽到的原句：{w['heard']}")
    # 只有個人紀錄的項目會帶 note_source 這個 key（可能是空字串）
    if "note_source" in w:
        where = w.get("note_source") or ""
        when = f"（{w['note_time']}）" if w.get("note_time") else ""
        lines.append(f"   📝 你在{where}{when}記下的字" if where else f"   📝 你自己記下的字{when}")
        if w.get("note_link"):
            lines.append(f"   {w['note_link']}")
    return lines


def format_push_en(new_items: list[dict], reviews: list[dict], meta: dict, with_audio: bool = False) -> str:
    """英文推播：今天的新字（完整）+ 複習字（只列意思，提醒用）。

    with_audio=True 時，開頭提示下一則是今天的語音（實際語音由 scripts/send_line.py 接在後面送出）。
    """
    label = MODE_LABELS_EN.get(meta.get("cluster_mode"), "精選")
    key = meta.get("cluster_key")
    lines = []
    if with_audio:
        lines += ["🎧 今天的英文語音在下一則，通勤時聽：單字、模擬會議對話、跟著說。", ""]
    header = f"📘 今日新字 {len(new_items)} 個（關聯：{label}"
    header += f" - {key}）" if key else "）"
    lines += [header, ""]
    for i, w in enumerate(new_items, start=1):
        lines += _word_lines(i, w) + [""]
    if reviews:
        lines.append("🔁 複習（語音裡也會再聽到）" if with_audio else "🔁 複習")
        lines += [f"・{w['word']}：{w['meaning']}" for w in reviews]
    return "\n".join(lines).rstrip()


FORMATTERS = {
    "en": format_message_en,
    "vi": format_message_vi,
}


def format_message(lang: str, items: list[dict], meta: dict | None = None) -> str:
    formatter = FORMATTERS.get(lang)
    if formatter is None:
        raise ValueError(f"沒有對應 {lang} 的排版器，請在 formatters.FORMATTERS 註冊")
    return formatter(items, meta or {})
