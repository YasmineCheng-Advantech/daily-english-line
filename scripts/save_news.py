"""檢查並存下今天的商業新聞短報導，給每日語音的新聞段用。

每天早上由排程的 Claude 工作階段執行：Claude 先上網查一則當天的真實商業新聞，
用自己的話寫成英文短報導（JSON 草稿），再用這支程式檢查格式、存到 claude/news-feed 分支。
08:17 的 daily.yml 會從那個分支讀 news/latest.json，交給 build_podcast.py 唸出來。

草稿格式（JSON）：
    {
      "date": "2026-12-21",              # 台灣日期
      "headline": "...",                 # 英文標題，一句話
      "summary_zh": "...",               # 用中文講這則新聞的重點，1~2 句
      "key_terms": [                     # 4~6 個聽的人可能不懂的字，每個都要出現在報導裡
        {"term": "capacity", "meaning_zh": "產能"}
      ],
      "paragraphs": [                    # 報導分成 3~6 段，每段附中文意思（語音會一段英文接一段中文）
        {"en": "...", "zh": "..."}
      ],
      "source_name": "Reuters",          # 主要參考的報導來源
      "source_url": "https://..."        # 那篇報導的網址
    }
    英文全文（brief）由 paragraphs 的英文接起來，合計 120~230 個字。

用法：
    python3 scripts/save_news.py draft.json            # 只檢查
    python3 scripts/save_news.py draft.json --push     # 檢查後存到 claude/news-feed 分支並 push
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

BRANCH = "claude/news-feed"
REQUIRED = ("date", "headline", "brief", "source_name", "source_url")
MIN_WORDS, MAX_WORDS = 120, 230
MIN_TERMS, MAX_TERMS = 4, 6
MIN_PARAS, MAX_PARAS = 3, 6
CJK = re.compile(r"[\u4e00-\u9fff]")


def clean(text) -> str:
    return " ".join(str(text or "").split())


def normalize(draft: dict) -> dict:
    """整理空白，並由 paragraphs 的英文組出 brief。"""
    paragraphs = [
        {"en": clean(p.get("en")), "zh": clean(p.get("zh"))} for p in draft.get("paragraphs") or [] if isinstance(p, dict)
    ]
    terms = [
        {"term": clean(t.get("term")), "meaning_zh": clean(t.get("meaning_zh"))}
        for t in draft.get("key_terms") or []
        if isinstance(t, dict)
    ]
    news = {k: clean(draft.get(k)) for k in ("date", "headline", "source_name", "source_url", "summary_zh")}
    news["brief"] = " ".join(p["en"] for p in paragraphs) if paragraphs else clean(draft.get("brief"))
    news["key_terms"] = terms
    news["paragraphs"] = paragraphs
    return news


def validate(news: dict) -> list[str]:
    errors = []
    for k in REQUIRED:
        if not str(news.get(k, "")).strip():
            errors.append(f"缺少欄位 {k}")
    if errors:
        return errors
    try:
        date.fromisoformat(news["date"])
    except ValueError:
        errors.append("date 要是 YYYY-MM-DD")
    words = len(news["brief"].split())
    if not MIN_WORDS <= words <= MAX_WORDS:
        errors.append(f"brief 有 {words} 個字，要在 {MIN_WORDS}~{MAX_WORDS} 之間")
    if not re.match(r"^https://\S+$", news["source_url"]):
        errors.append("source_url 要是 https 網址")
    if CJK.search(news["headline"] + news["brief"]):
        errors.append("headline 和英文段落要是英文")

    if not CJK.search(news.get("summary_zh", "")):
        errors.append("summary_zh 要用中文寫 1~2 句重點")

    paras = news.get("paragraphs") or []
    if not MIN_PARAS <= len(paras) <= MAX_PARAS:
        errors.append(f"paragraphs 有 {len(paras)} 段，要 {MIN_PARAS}~{MAX_PARAS} 段")
    for i, p in enumerate(paras, start=1):
        if not p["en"]:
            errors.append(f"第 {i} 段缺少英文 en")
        if not CJK.search(p["zh"]):
            errors.append(f"第 {i} 段的 zh 要是中文意思")

    terms = news.get("key_terms") or []
    if not MIN_TERMS <= len(terms) <= MAX_TERMS:
        errors.append(f"key_terms 有 {len(terms)} 個，要 {MIN_TERMS}~{MAX_TERMS} 個")
    brief_lower = news["brief"].lower()
    for t in terms:
        if not t["term"] or not CJK.search(t["meaning_zh"]):
            errors.append(f"關鍵字 {t['term'] or '(空白)'} 要有英文 term 和中文 meaning_zh")
        elif t["term"].lower() not in brief_lower:
            errors.append(f"關鍵字「{t['term']}」沒有出現在英文段落裡（要用文中的寫法）")
    return errors


def git(*args: str, cwd: str | Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def push_to_branch(news: dict, repo: Path) -> None:
    """把新聞寫進 claude/news-feed 分支（只放 news/ 資料夾），commit 後 push。"""
    with tempfile.TemporaryDirectory() as tmp:
        wt = Path(tmp) / "feed"
        exists = subprocess.run(
            ["git", "ls-remote", "--exit-code", "--heads", "origin", BRANCH], cwd=repo, capture_output=True
        ).returncode == 0
        if exists:
            git("fetch", "origin", BRANCH, cwd=repo)
            git("worktree", "add", "--detach", str(wt), "FETCH_HEAD", cwd=repo)
        else:
            git("worktree", "add", "--detach", str(wt), cwd=repo)
            git("checkout", "--orphan", "news-feed-tmp", cwd=wt)
            git("rm", "-rf", "--quiet", ".", cwd=wt)
        try:
            folder = wt / "news"
            folder.mkdir(exist_ok=True)
            body = json.dumps(news, ensure_ascii=False, indent=2) + "\n"
            (folder / f"{news['date']}.json").write_text(body, encoding="utf-8")
            (folder / "latest.json").write_text(body, encoding="utf-8")
            git("add", "news", cwd=wt)
            if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=wt).returncode == 0:
                print("[info] 新聞沒有變動，不用 push")
                return
            git("commit", "-m", f"news: {news['date']} {news['headline'][:60]}", cwd=wt)
            git("push", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=wt)
            print(f"[info] 已存到 {BRANCH}：news/{news['date']}.json")
        finally:
            git("worktree", "remove", "--force", str(wt), cwd=repo)
            subprocess.run(["git", "branch", "-D", "news-feed-tmp"], cwd=repo, capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="檢查並存下今天的商業新聞短報導")
    parser.add_argument("draft", help="新聞草稿 JSON 檔")
    parser.add_argument("--push", action="store_true", help=f"檢查通過後存到 {BRANCH} 分支並 push")
    args = parser.parse_args()

    news = normalize(json.loads(Path(args.draft).read_text(encoding="utf-8")))
    errors = validate(news)
    if errors:
        print("[error] 新聞草稿有問題：\n- " + "\n- ".join(errors))
        sys.exit(1)
    print(f"[info] 檢查通過：{news['headline']}（{len(news['brief'].split())} 個字）")
    if args.push:
        push_to_branch(news, Path(__file__).resolve().parent.parent)


if __name__ == "__main__":
    main()
