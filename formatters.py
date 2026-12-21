"""各語言的推播訊息排版。

push.py 只負責挑字與寫紀錄，「長什麼樣子」全部集中在這裡，
之後要加泰文等新語言，只要在 FORMATTERS 註冊一個新的 formatter 就好。

對外只有一個進入點：

    format_message(lang, items, meta) -> str

- `lang`  語言碼（"en" / "vi"）
- `items` 這次要推的一組單字（list[dict]，元素就是 data/{lang}/words.json 裡的原始物件）
- `meta`  這組的關聯資訊，目前有 {"cluster_mode": str, "cluster_key": str | None}
"""

import re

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
# 英文：複習小考 + 答案 + 新字（間隔複習上線後的格式）
# ---------------------------------------------------------------------------

BLANK = "_____"
# 片語裡代表「任何人/任何事」的佔位字，例句裡會換成真的受詞（keep someone in the loop → keep me in the loop）
PLACEHOLDER_TOKENS = {"someone", "somebody", "sb", "sth", "something", "one's", "oneself"}


def _token_pattern(token: str) -> str:
    """單一個字的比對樣式，允許字尾變化（negotiate → negotiated、supply → supplies）。"""
    if token.lower() in PLACEHOLDER_TOKENS:
        return r"[\w']+"
    stem = token[:-1] if len(token) > 3 and token[-1].lower() in "ey" else token
    return re.escape(stem) + r"\w*"


def blank_example(example: str, word: str) -> str | None:
    """把例句裡的目標字挖空，找不到（例如例句用了不規則變化）就回傳 None。"""
    if not example or not word:
        return None
    exact = re.compile(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", re.IGNORECASE)
    if exact.search(example):
        return exact.sub(BLANK, example, count=1)
    tokens = word.split()
    loose = re.compile(
        r"(?<![\w-])" + r"\s+".join(_token_pattern(t) for t in tokens) + r"(?![\w-])",
        re.IGNORECASE,
    )
    if loose.search(example):
        return loose.sub(BLANK, example, count=1)
    return None


def letter_hint(word: str) -> str:
    """首字母提示：negotiate → n________；片語每個字都給首字母。"""
    parts = []
    for token in word.split():
        if token.lower() in PLACEHOLDER_TOKENS:
            parts.append(token)
        else:
            parts.append(token[0] + "_" * (len(token) - 1))
    return " ".join(parts)


def plan_quiz(reviews: list[dict]) -> list[dict]:
    """決定每個複習字的題型，回傳 [{"item", "stage", "quiz_type", "cloze"}]。

    題型交替出現，避免每天長得一樣、看久了就自動略過：
    - "cloze"：給中文意思 + 挖空例句 + 首字母，回想英文（較難，提取練習效果最好）
    - "meaning"：給英文單字 + 例句，回想中文意思（較簡單）
    例句挖不了空的字一律出 "meaning"。
    """
    planned = []
    for i, r in enumerate(reviews):
        item = r["item"]
        # 有自己聽到的原句就優先用原句出題，回到當初的情境比較好回想
        cloze = blank_example(item.get("heard", ""), item["word"]) or blank_example(
            item.get("example", ""), item["word"]
        )
        quiz_type = "cloze" if (i % 2 == 0 and cloze) else "meaning"
        planned.append({**r, "quiz_type": quiz_type, "cloze": cloze if quiz_type == "cloze" else None})
    return planned


def _quiz_lines(i: int, q: dict) -> list[str]:
    item = q["item"]
    if q["quiz_type"] == "cloze":
        return [
            f"{i}.【想英文】{item['meaning']}（{item['pos']}）",
            f"   {q['cloze']}",
            f"   提示：{letter_hint(item['word'])}",
        ]
    return [
        f"{i}.【想中文】{item['word']}（{item['pos']}）",
        f"   {item.get('heard') or item['example']}",
    ]


def _word_lines(i: int, w: dict) -> list[str]:
    lines = [
        f"{i}. {w['word']} ({w['pos']})",
        f"   意思：{w['meaning']}",
        f"   例句：{w['example']}",
    ]
    # 個人紀錄的字附上當初在哪裡遇到的，回到原本的情境比較好回想
    # 只有個人紀錄的項目會帶 note_source 這個 key（可能是空字串）
    if w.get("heard"):
        lines.append(f"   🎧 你聽到的原句：{w['heard']}")
    if "note_source" in w:
        where = w.get("note_source") or ""
        when = f"（{w['note_time']}）" if w.get("note_time") else ""
        lines.append(f"   📝 你在{where}{when}記下的字" if where else f"   📝 你自己記下的字{when}")
        if w.get("note_link"):
            lines.append(f"   {w['note_link']}")
    return lines


def format_review_push_en(new_items: list[dict], quiz: list[dict], meta: dict) -> list[str]:
    """英文推播（含複習）排成 LINE 訊息清單。

    有複習字時分兩則訊息：第一則只有題目，第二則才是答案和今天的新字，
    讓人先回想、再看答案（提取練習）。沒有複習字時就只有新字一則。
    """
    label = MODE_LABELS_EN.get(meta.get("cluster_mode"), "精選")
    key = meta.get("cluster_key")
    new_header = f"📘 今日新字 {len(new_items)} 個（關聯：{label}"
    new_header += f" - {key}）" if key else "）"

    new_lines = [new_header, ""]
    for i, w in enumerate(new_items, start=1):
        new_lines += _word_lines(i, w) + [""]
    if new_items:
        new_lines.append(f"✍️ 小挑戰：用「{new_items[0]['word']}」寫一句跟你工作有關的句子。")

    if not quiz:
        return ["\n".join(new_lines).rstrip()]

    quiz_msg = [f"🧠 複習小考（{len(quiz)} 題）", "先在心裡想出答案，再看下一則訊息對答案 👇", ""]
    for i, q in enumerate(quiz, start=1):
        quiz_msg += _quiz_lines(i, q) + [""]

    answer_msg = ["✅ 複習答案", ""]
    for i, q in enumerate(quiz, start=1):
        answer_msg += _word_lines(i, q["item"]) + [""]
    answer_msg += ["—" * 10, ""] + new_lines

    return ["\n".join(quiz_msg).rstrip(), "\n".join(answer_msg).rstrip()]


FORMATTERS = {
    "en": format_message_en,
    "vi": format_message_vi,
}


def format_message(lang: str, items: list[dict], meta: dict | None = None) -> str:
    formatter = FORMATTERS.get(lang)
    if formatter is None:
        raise ValueError(f"沒有對應 {lang} 的排版器，請在 formatters.FORMATTERS 註冊")
    return formatter(items, meta or {})
