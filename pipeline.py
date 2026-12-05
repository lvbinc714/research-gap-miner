"""分析流水线：PDF 解析、去重、证据抽取与校验、主题聚类、缺口、选题、导出。

只使用 Python 标准库；PDF 文本由 tools/pdftext.swift（PDFKit）提取。
"""
import json
import os
import re
import shutil
import subprocess
import traceback
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher

import db
import llm

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PDFTEXT_SRC = os.path.join(BASE_DIR, "tools", "pdftext.swift")
PDFTEXT_BIN = os.path.join(BASE_DIR, "build", "pdftext")
DEMO_DATA_PATH = os.path.join(BASE_DIR, "sample", "demo_data.json")

FIELD_KEYS = ("rq", "method", "sample", "conclusion", "limitation")
FIELD_LABELS = llm.FIELD_LABELS
GAP_TYPE_ORDER = ("conflict", "method", "sample", "mechanism")
GAP_TYPE_LABELS = llm.GAP_TYPE_LABELS
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_BATCH_BYTES = 500 * 1024 * 1024
MAX_PAGES = 300
MIN_FILES = 31
MAX_FILES = 60
try:
    PARSE_TIMEOUT = max(0.01, float(os.environ.get("PARSE_TIMEOUT", "120")))
except (TypeError, ValueError):
    PARSE_TIMEOUT = 120.0
MAX_GAPS_PER_TYPE = 5
MAX_GAPS_TOTAL = 20
MAX_TOPICS = 5


class PipelineError(Exception):
    def __init__(self, code, message, http_status=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details


# ---------------------------------------------------------------------------
# PDFKit 辅助程序
# ---------------------------------------------------------------------------

def ensure_pdftext():
    if os.path.exists(PDFTEXT_BIN) and (
        not os.path.exists(PDFTEXT_SRC) or os.path.getmtime(PDFTEXT_BIN) >= os.path.getmtime(PDFTEXT_SRC)
    ):
        return PDFTEXT_BIN
    os.makedirs(os.path.dirname(PDFTEXT_BIN), exist_ok=True)
    proc = subprocess.run(
        ["swiftc", "-O", PDFTEXT_SRC, "-o", PDFTEXT_BIN],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode != 0 or not os.path.exists(PDFTEXT_BIN):
        raise PipelineError(
            "PDFTEXT_BUILD_FAILED",
            "PDF 解析辅助程序编译失败：%s" % (proc.stderr or "").strip()[:800],
            500,
        )
    return PDFTEXT_BIN


def _pdf_error_message(code, raw_message):
    mapping = {
        "encrypted": ("文件加密，无法解析", "解除密码保护后重试"),
        "cannot_open": ("PDF 损坏或格式不受支持", "检查文件能否用 PDF 阅读器打开；重试或替换文件"),
        "no_text": ("未检测到可提取文本（可能是扫描件）", "提供可提取文本的 PDF 后重试"),
        "too_many_pages": ("PDF 超过 300 页", "拆分 PDF 或替换为 300 页以内的文件"),
        "no_pages": ("PDF 没有页面", "检查文件是否完整；重试或替换文件"),
        "timeout": ("解析超时（>120 秒）", "检查文件大小；重试或替换文件"),
    }
    return mapping.get(code, (raw_message or "PDF 解析失败", "检查文件后重试"))


def parse_pdf(file_path):
    """调用 PDFKit 辅助程序；返回 {ok, pages, page_count, metadata} 或 {ok:False,error,suggestion}。"""
    try:
        ensure_pdftext()
    except PipelineError as exc:
        return {"ok": False, "error": exc.message, "suggestion": "请联系管理员检查 Swift/PDFKit 环境", "code": exc.code}
    try:
        proc = subprocess.run(
            [PDFTEXT_BIN, file_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=PARSE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        message, suggestion = _pdf_error_message("timeout", "")
        return {"ok": False, "error": message, "suggestion": suggestion, "code": "timeout"}
    except OSError as exc:
        return {"ok": False, "error": "无法启动 PDF 解析器：%s" % exc, "suggestion": "检查运行环境", "code": "spawn_failed"}
    raw = proc.stdout.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(raw)
    except ValueError:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        return {
            "ok": False,
            "error": "PDF 解析器输出异常：%s" % (stderr[:300] or "无法读取文件"),
            "suggestion": "检查文件是否损坏；重试或替换文件",
            "code": "bad_output",
        }
    if "error" in payload:
        code = (payload.get("error") or {}).get("code") or "unknown"
        raw_message = (payload.get("error") or {}).get("message") or ""
        message, suggestion = _pdf_error_message(code, raw_message)
        return {"ok": False, "error": message, "suggestion": suggestion, "code": code}
    pages = []
    for item in payload.get("pages") or []:
        try:
            page_index = int(item.get("page"))
        except (TypeError, ValueError):
            continue
        pages.append({"page_index": page_index, "text": item.get("text") or "", "printed_page": ""})
    pages.sort(key=lambda p: p["page_index"])
    if not pages:
        message, suggestion = _pdf_error_message("no_text", "")
        return {"ok": False, "error": message, "suggestion": suggestion, "code": "no_text"}
    return {
        "ok": True,
        "pages": pages,
        "page_count": int(payload.get("page_count") or len(pages)),
        "metadata": payload.get("metadata") or {},
    }


MOJIBAKE_SEQUENCE_RE = re.compile(
    r"Ã[\u0080-¿]|Â[\u0080-¿]|â€|æ[\u0080-¿–—]|"
    r"ä[\u0080-¿]|ç[\u0080-¿]|å[\u0080-¿]|è[\u0080-¿]|"
    r"é[\u0080-¿]|ð[\u0080-¿]|�"
)


def detect_garbled_text(pages):
    """乱码启发式：替换字符、典型 UTF-8→Latin-1 mojibake 序列、Latin-1 密度。"""
    text = "\n".join((page.get("text") or "") for page in pages)
    if not text.strip():
        return False, "无可检测文本", {"replacement": 0, "sequences": 0, "latin1": 0, "chars": 0}
    replacement = text.count("�")
    sequences = len(MOJIBAKE_SEQUENCE_RE.findall(text))
    latin1 = len(re.findall(r"[¡-ÿ]", text))
    chars = len(text)
    density = latin1 / max(1, chars)
    flag = replacement > 0 or sequences >= 3 or (latin1 >= 8 and density >= 0.05)
    note = "疑似乱码：替换字符 %d，mojibake 序列 %d，Latin-1 字符 %d/%d" % (
        replacement, sequences, latin1, chars
    )
    return flag, note, {
        "replacement": replacement, "sequences": sequences, "latin1": latin1, "chars": chars,
    }


# ---------------------------------------------------------------------------
# 成本计量（token/费用）
# ---------------------------------------------------------------------------

def _meter_from_batch(batch):
    meter = llm.UsageMeter()
    meter.prompt_tokens = int((batch or {}).get("prompt_tokens") or 0)
    meter.completion_tokens = int((batch or {}).get("completion_tokens") or 0)
    meter.calls = int((batch or {}).get("llm_calls") or 0)
    return meter


def _save_usage(conn, batch_id, meter):
    prices = llm.get_cost_config()
    cost = meter.cost(prices)
    budget = prices["budget_cny"]
    hit = 1 if cost >= budget else 0
    db.update_batch(
        conn, batch_id,
        prompt_tokens=meter.prompt_tokens,
        completion_tokens=meter.completion_tokens,
        llm_calls=meter.calls,
        cost_cny=cost,
        cost_limit_cny=budget,
        cost_limit_hit=hit,
    )
    return cost, budget, hit


def _cost_stop_text(cost, budget):
    return (
        "COST_LIMIT：本批累计估算费用 ¥%.4f 已达到/超过预算 ¥%.2f，已停止后续模型调用；"
        "已完成结果保留。可提高 LLM_BUDGET_CNY 或配置实际单价后重试。"
        % (cost, budget)
    )


# ---------------------------------------------------------------------------
# 引文规范化与运行时校验
# ---------------------------------------------------------------------------

def normalize_with_map(text):
    """返回 (规范化文本, 规范化字符到原文下标的映射)。

    规则：NFKC、英文 casefold、空白折叠、软连字符去除、换行连字符合并。
    """
    source = text or ""
    out = []
    mapping = []
    pending_space = False
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch in ("­", "​", "﻿"):
            i += 1
            continue
        if ch in ("-", "‐", "‑"):
            j = i + 1
            while j < n and source[j] in (" ", "\t", "\r"):
                j += 1
            if j < n and source[j] == "\n":
                i = j + 1
                continue
        if ch.isspace():
            pending_space = True
            i += 1
            continue
        if pending_space:
            if out and out[-1] != " ":
                out.append(" ")
                mapping.append(max(0, i - 1))
            pending_space = False
        expanded = unicodedata.normalize("NFKC", ch)
        for piece in expanded:
            if piece.isspace():
                if out and out[-1] != " ":
                    out.append(" ")
                    mapping.append(i)
            else:
                for folded in piece.casefold():
                    out.append(folded)
                    mapping.append(i)
        i += 1
    if out and out[-1] == " ":
        out.pop()
        mapping.pop()
    return "".join(out), mapping


def normalize_text(text):
    return normalize_with_map(text)[0]


def paragraph_index_for(page_text, start):
    if start is None:
        return None
    return len(re.findall(r"\n\s*\n", (page_text or "")[:start])) + 1


def verify_quote(pages, quote, claimed_page):
    """校验引文是否为所声称页面（或自该页起的跨页拼接）的连续子串。"""
    page_map = {}
    for page in pages:
        try:
            page_map[int(page["page_index"])] = page.get("text") or ""
        except (TypeError, ValueError):
            continue
    try:
        claimed = int(claimed_page)
    except (TypeError, ValueError):
        claimed = 1
    result = {
        "verified": False,
        "page_start": claimed,
        "page_end": claimed,
        "start": None,
        "end": None,
        "paragraph": None,
    }
    if claimed not in page_map or not (quote or "").strip():
        return result
    page_text = page_map[claimed]
    page_norm, mapping = normalize_with_map(page_text)
    quote_norm = normalize_text(quote).strip()
    if len(quote_norm) >= 2:
        index = page_norm.find(quote_norm)
        if index >= 0:
            start = mapping[index]
            end = mapping[index + len(quote_norm) - 1] + 1
            result.update({
                "verified": True,
                "start": start,
                "end": end,
                "paragraph": paragraph_index_for(page_text, start),
            })
            return result
        # 跨页：以声称页为起点，允许拼接后续 1-2 页；尝试无分隔与空白分隔
        for extra in (1, 2):
            end_page = claimed + extra
            if end_page not in page_map:
                break
            raw_parts = [page_map[p] for p in range(claimed, end_page + 1) if p in page_map]
            for separator in ("", "\n", " "):
                combined_norm, _ = normalize_with_map(separator.join(raw_parts))
                if quote_norm in combined_norm:
                    result.update({"verified": True, "page_end": end_page})
                    return result
    return result


# ---------------------------------------------------------------------------
# 元数据与去重
# ---------------------------------------------------------------------------

DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s<>\"'”’）)】，,;；]+", re.I)
YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")
CJK_RE = re.compile(r"[㐀-鿿]")

_MONTH_YEAR_TITLE_RE = re.compile(
    r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*[-–]?\s*\d{4}$", re.I
)
_JUNK_TITLE_EXACT = {
    "标题", "题目", "作者", "摘要", "abstract", "keywords", "关键词", "目录", "contents",
    "nber working paper series", "working paper", "working paper series", "untitled", "document",
}
_JUNK_AUTHOR_EXACT = {"sowise", "administrator", "user", "author", "作者"}
YEAR_IN_FILENAME_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def _looks_like_junk_author(text):
    cleaned = " ".join((text or "").split()).strip()
    if len(cleaned) < 2 or len(cleaned) > 60:
        return True
    if cleaned.lower() in _JUNK_AUTHOR_EXACT:
        return True
    if re.fullmatch(r"[\d\s.,;:/()\-]+", cleaned):
        return True
    if re.search(r"@|https?://|microsoft|adobe|sowise|administrator", cleaned, re.I):
        return True
    if re.search(r"摘\s*要|关\s*键\s*词|abstract|keywords|作者简介|通讯作者|内容提要|提\s*要|引\s*言", cleaned, re.I):
        return True
    if re.search(r"[：:]", cleaned):
        return True
    if re.search(r"(本文|研究|数据|结果表明|发现|基于|分析|考察|影响|机制|使用|样本|变量|模型|估计|学院|大学|研究所)", cleaned):
        return True
    if re.match(r"^[（(]", cleaned):
        return True
    if "。" in cleaned or "；" in cleaned:
        return True
    return False


_NAME_CHARS = r"[㐀-鿿](?:\s?[㐀-鿿]){1,3}"
_AUTHOR_PREFIX_RE = re.compile(
    r"^((?:%s)(?:\s*[、,，]\s*(?:%s)){1,3}|(?:%s)等)\s*[：:]\s*(.+)$"
    % (_NAME_CHARS, _NAME_CHARS, _NAME_CHARS)
)


def _strip_title_author_prefix(text):
    cleaned = " ".join((text or "").split()).strip()
    match = _AUTHOR_PREFIX_RE.match(cleaned)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return "", cleaned


def _looks_like_junk_title(text):
    cleaned = " ".join((text or "").split()).strip()
    if not (8 <= len(cleaned) <= 220):
        return True
    if cleaned.lower() in _JUNK_TITLE_EXACT:
        return True
    if re.match(r"^(摘\s*要|关\s*键\s*词|abstract|keywords)", cleaned, re.I):
        return True
    if _MONTH_YEAR_TITLE_RE.match(cleaned):
        return True
    if re.match(r"^\d{4}\s*[年./-]\s*\d{1,2}\s*(月|日)?$", cleaned):
        return True
    if re.search(r"年第\s*\d+\s*[期卷]", cleaned) or re.match(r"^第?\s*\d+\s*[卷期]", cleaned):
        return True
    if re.match(r"^(vol\.?|volume)\s*\d+", cleaned, re.I):
        return True
    if re.match(r"^(microsoft\s+word|untitled|document\s*\d*)\b", cleaned, re.I):
        return True
    if re.match(r"^[\d\s.,;:/()\-–—]+$", cleaned):
        return True
    if re.match(r"^\[?第\s*\d+\s*页\]?$", cleaned):
        return True
    if not re.search(r"[㐀-鿿A-Za-z]", cleaned):
        return True
    if len(re.findall(r"[㐀-鿿A-Za-z]", cleaned)) < 6:
        return True
    return False


def is_meaningful_title(title):
    """用于自动去重的标题质量门槛，避免日期/期刊页眉造成的误合并。"""
    if _looks_like_junk_title(title):
        return False
    return len(normalize_title_for_dedupe(title)) >= 12


def _filename_title(filename):
    stem = re.sub(r"\.pdf$", "", filename or "", flags=re.I)
    stem = re.sub(r"^[A-Za-z]{1,4}\d{1,4}[_\-\s]+", "", stem)
    stem = stem.replace("_", " ").strip()
    return stem[:250] if stem else (filename or "未命名文献")


def extract_metadata(filename, pages, pdf_metadata, mtime):
    first_page = (pages[0].get("text") if pages else "") or ""
    head = "\n".join((p.get("text") or "")[:4000] for p in pages[:3])
    doi_match = DOI_RE.search(head)
    doi = doi_match.group(0).rstrip(".,;，。；") if doi_match else ""
    title = ""
    authors = ""
    metadata = pdf_metadata or {}
    if isinstance(metadata.get("title"), str):
        candidate = " ".join(metadata["title"].split())[:250]
        prefix, candidate = _strip_title_author_prefix(candidate)
        if prefix and not authors:
            authors = prefix
        if not _looks_like_junk_title(candidate):
            title = candidate
    if isinstance(metadata.get("author"), str):
        candidate = " ".join(metadata["author"].split())[:200]
        if not _looks_like_junk_author(candidate):
            authors = candidate
    lines = []
    for line in first_page.splitlines():
        cleaned = " ".join(line.split()).strip().lstrip("·•")
        prefix, cleaned = _strip_title_author_prefix(cleaned)
        if prefix and not authors:
            authors = prefix
        if _looks_like_junk_title(cleaned):
            continue
        if re.match(r"^(doi|https?://|www\.|issn|isbn|vol\.?|no\.?|第\s*\d+\s*卷|收稿|作者简介|中图分类号|基金项目|通讯作者)", cleaned, re.I):
            continue
        if re.search(r"年第\s*\d+\s*[期卷]", cleaned):
            continue
        lines.append(cleaned)
        if len(lines) >= 10:
            break
    if not title:
        if lines:
            title = lines[0]
            if title.endswith(("：", ":")) and len(lines) > 1 and len(lines[1]) <= 100:
                title = title[:-1].strip() + "：" + lines[1]
        else:
            title = _filename_title(filename)
    if not authors:
        for candidate in lines[1:5]:
            if len(candidate) > 60 or _looks_like_junk_author(candidate):
                continue
            if title and title_similarity(candidate, title) >= 0.8:
                continue
            if "等" in candidate or re.search(r"[，,、]", candidate) or re.match(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z.]+)+(?:,| and)", candidate):
                authors = candidate
                break
    if not title or _looks_like_junk_title(title):
        title = _filename_title(filename)
    year = None
    year_matches = YEAR_IN_FILENAME_RE.findall(filename or "")
    if year_matches:
        year = int(year_matches[-1])
    else:
        current_year = datetime.now().year
        match = re.search(r"\b((?:19|20)\d{2})\s*年", head[:2000])
        if match and 1950 <= int(match.group(1)) <= current_year + 1:
            year = int(match.group(1))
        else:
            for match in YEAR_RE.finditer(head[:2000]):
                candidate = int(match.group(0))
                if 1950 <= candidate <= current_year + 1:
                    year = candidate
                    break
    cjk = len(CJK_RE.findall(head))
    latin = len(re.findall(r"[A-Za-z]", head))
    language = "中文" if cjk >= max(20, latin * 0.15) else "英文"
    return {
        "title": title or _filename_title(filename),
        "authors": authors,
        "year": year,
        "language": language,
        "doi": doi,
        "text_chars": sum(len(p.get("text") or "") for p in pages),
    }


def normalize_doi(doi):
    return re.sub(r"[\s.]+$", "", (doi or "").strip().lower())


def normalize_title_for_dedupe(title):
    normalized = unicodedata.normalize("NFKC", title or "").casefold()
    return re.sub(r"[\W_]+", "", normalized, flags=re.UNICODE)


def title_similarity(a, b):
    a_norm, b_norm = normalize_title_for_dedupe(a), normalize_title_for_dedupe(b)
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm:
        return 1.0
    return SequenceMatcher(None, a_norm, b_norm).ratio()


def dedupe_papers(parsed_papers):
    """DOI → 标题相似度 → 文件名主干+大小；保留最新（年份→mtime）。返回重复对列表。"""
    ordered = sorted(
        parsed_papers,
        key=lambda p: ((p.get("year") or 0), p.get("mtime") or 0),
        reverse=True,
    )
    kept = []
    pairs = []
    for paper in ordered:
        duplicate_of = None
        for existing in kept:
            if paper.get("doi") and existing.get("doi") and normalize_doi(paper["doi"]) == normalize_doi(existing["doi"]):
                duplicate_of = existing
                break
            if is_meaningful_title(paper.get("title")) and is_meaningful_title(existing.get("title")) \
                    and title_similarity(paper.get("title"), existing.get("title")) >= 0.95:
                duplicate_of = existing
                break
            stem = re.sub(r"\.pdf$", "", paper.get("original_name") or "", flags=re.I).strip().lower()
            existing_stem = re.sub(r"\.pdf$", "", existing.get("original_name") or "", flags=re.I).strip().lower()
            if stem and stem == existing_stem and int(paper.get("size_bytes") or 0) == int(existing.get("size_bytes") or 0):
                duplicate_of = existing
                break
        if duplicate_of is not None:
            pairs.append((duplicate_of, paper))
        else:
            kept.append(paper)
    return pairs


# ---------------------------------------------------------------------------
# 主题聚类（基础规则聚类）
# ---------------------------------------------------------------------------

THEME_RULES = (
    ("工资与收入", ("工资", "薪资", "收入", "wage", "income", "pay", "earnings")),
    ("收入分配", ("收入份额", "劳动收入份额", "收入差距", "分配", "labor share", "inequality")),
    ("技能结构", ("技能", "skill", "人力资本", "技能溢价", "技能结构")),
    ("就业与岗位", ("就业", "岗位", "招聘", "劳动力需求", "employment", "job", "vacanc", "hiring", "labor demand")),
    ("性别差异", ("性别", "女性", "gender", "female", "sex")),
    ("健康与劳动", ("健康", "职业伤害", "生命健康", "health", "injury")),
    ("区域差异", ("区域", "地区", "城市", "县域", "region", "city", "province")),
    ("教育与暴露", ("教育", "高校", "专业", "暴露", "exposure", "education", "college")),
    ("生产率与企业", ("生产率", "企业", "productivity", "firm", "enterprise")),
)


def cluster_theme(paper, evidence_values):
    text = " ".join([
        paper.get("title") or "",
        paper.get("filename") or "",
        " ".join(evidence_values or []),
    ]).lower()
    best_name = "其他"
    best_score = 0
    for name, keywords in THEME_RULES:
        score = sum(text.count(keyword.lower()) for keyword in keywords)
        if score > best_score:
            best_name = name
            best_score = score
    return best_name


def build_themes(conn, batch_id, papers, evidence):
    by_paper = {}
    for ev in evidence:
        by_paper.setdefault(ev["paper_id"], []).append(ev.get("value") or "")
    groups = {}
    for paper in papers:
        theme = cluster_theme(paper, by_paper.get(paper["id"]))
        groups.setdefault(theme, []).append(paper["id"])
    conn.execute("DELETE FROM themes WHERE batch_id=?", (batch_id,))
    for name, paper_ids in groups.items():
        conn.execute(
            "INSERT INTO themes (id, batch_id, name, paper_ids) VALUES (?,?,?,?)",
            (db.new_id("t"), batch_id, name, json.dumps(paper_ids, ensure_ascii=False)),
        )
    conn.commit()
    return groups


# ---------------------------------------------------------------------------
# 页面选择
# ---------------------------------------------------------------------------

PAGE_KEYWORDS = (
    "摘要", "研究问题", "方法", "模型", "样本", "数据", "结论", "发现", "局限", "不足",
    "abstract", "method", "sample", "data", "result", "conclusion", "limitation", "discussion",
)


def select_pages_for_extraction(pages, max_pages=10, max_chars=45000):
    """检索式选页：首页 + 关键词页 + 末页；记录实际送入页数（analyzed_pages）。"""
    if len(pages) <= 2 and sum(len(p.get("text") or "") for p in pages) <= max_chars:
        return pages
    ranked = []
    for order, page in enumerate(pages):
        text = page.get("text") or ""
        score = sum(text.lower().count(keyword) for keyword in PAGE_KEYWORDS)
        ranked.append((score, order, page))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    chosen = {}
    for score, order, page in ranked:
        if len(chosen) >= max_pages:
            break
        if score <= 0 and order not in (0, len(pages) - 1):
            continue
        chosen[order] = page
    for order in (0, 1, len(pages) - 2, len(pages) - 1):
        if 0 <= order < len(pages) and len(chosen) < max_pages:
            chosen[order] = pages[order]
    selected = []
    total = 0
    for order in sorted(chosen):
        page = dict(chosen[order])
        text = page.get("text") or ""
        remaining = max_chars - total
        if remaining <= 800:
            break
        if len(text) > min(8000, remaining):
            text = text[:min(8000, remaining)]
        total += len(text)
        page["text"] = text
        selected.append(page)
    return selected or pages[:1]


# ---------------------------------------------------------------------------
# 抽取与存储
# ---------------------------------------------------------------------------

def _pages_db_to_dicts(pages):
    return [{"page_index": int(p["page_index"]), "text": p.get("text") or ""} for p in pages]


def _mark_extract_failed(conn, paper, error, analyzed_pages):
    """E-25：抽取失败必须持久化到 papers（失败清单/覆盖/retry 依赖此状态）。"""
    conn.execute("DELETE FROM evidence WHERE paper_id=?", (paper["id"],))
    conn.execute(
        "UPDATE papers SET analyzed_pages=?, parse_status='failed', error=? WHERE id=?",
        (analyzed_pages, error, paper["id"]),
    )
    conn.commit()
    return "failed", error, analyzed_pages


def _extract_and_store(conn, paper, mode, meter=None):
    """对单篇抽取证据并写库；返回 (status, error_message, analyzed_pages)。"""
    page_rows = db.list_pages(conn, paper["id"])
    pages = _pages_db_to_dicts(page_rows)
    if not pages:
        return _mark_extract_failed(conn, paper, "没有可用的页面文本", 0)
    selected = pages if mode == "mock" else select_pages_for_extraction(pages)
    try:
        if mode == "mock":
            extracted = llm.mock_extract_evidence(paper, selected, meter=meter)
        else:
            extracted = llm.real_extract_evidence(paper, selected, meter=meter)
    except llm.LLMError as exc:
        return _mark_extract_failed(conn, paper, "证据抽取失败：%s" % exc.message, len(selected))
    except Exception as exc:
        return _mark_extract_failed(conn, paper, "证据抽取异常：%s" % exc, len(selected))
    if not isinstance(extracted, dict):
        return _mark_extract_failed(conn, paper, "证据抽取失败：模型输出格式错误", len(selected))
    conn.execute("DELETE FROM evidence WHERE paper_id=?", (paper["id"],))
    field_count = 0
    missing = []
    now = db.utcnow()
    page_map = {p["page_index"]: p for p in pages}
    for field in FIELD_KEYS:
        data = extracted.get(field)
        if not isinstance(data, dict):
            missing.append(FIELD_LABELS[field])
            continue
        quote = (data.get("quote") or "").strip()
        if not quote:
            missing.append(FIELD_LABELS[field])
            continue
        value = (data.get("value") or "").strip() or quote
        try:
            claimed_page = int(data.get("page") or 1)
        except (TypeError, ValueError):
            claimed_page = 1
        if claimed_page < 1:
            claimed_page = 1
        verification = verify_quote(pages, quote, claimed_page)
        status = "verified" if verification["verified"] else "unverified"
        if paper.get("text_quality") == "garbled":
            status = "unverified"
        paragraph = data.get("paragraph")
        if verification["verified"]:
            paragraph = verification.get("paragraph") or paragraph
        conn.execute(
            "INSERT INTO evidence (id, batch_id, paper_id, field, value, quote, page_index, page_end, "
            "printed_page, paragraph_index, verification_status, edited, edit_history, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                db.new_id("e"), paper["batch_id"], paper["id"], field, value, quote,
                claimed_page, verification.get("page_end") or claimed_page,
                (page_map.get(claimed_page) or {}).get("printed_page") or "",
                paragraph, status, 0, "[]", now,
            ),
        )
        field_count += 1
    conn.commit()
    if field_count == 0:
        conn.execute(
            "UPDATE papers SET analyzed_pages=?, parse_status='failed', error=? WHERE id=?",
            (len(selected), "证据抽取失败：未获得有效字段", paper["id"]),
        )
        conn.commit()
        return "failed", "证据抽取失败：未获得有效字段", len(selected)
    if missing:
        error = "部分字段缺失：%s" % "、".join(missing)
        parse_status = "partial"
    else:
        error = ""
        parse_status = "success"
    conn.execute(
        "UPDATE papers SET analyzed_pages=?, parse_status=?, error=? WHERE id=?",
        (len(selected), parse_status, error, paper["id"]),
    )
    conn.commit()
    return parse_status, error, len(selected)


# ---------------------------------------------------------------------------
# 缺口规范化
# ---------------------------------------------------------------------------

def _normalize_gap_type(value):
    return llm.GAP_TYPE_ALIASES.get((value or "").strip())


def finalize_gaps(raw_gaps, papers, evidence):
    """过滤无证据/不满足冲突条件的候选，合并相似项，执行 5/类、20/总上限。"""
    ev_map = {ev["id"]: ev for ev in evidence if ev.get("verification_status") == "verified"}
    paper_map = {p["id"]: p for p in papers}
    merged = []
    for item in raw_gaps or []:
        if not isinstance(item, dict):
            continue
        gap_type = _normalize_gap_type(item.get("type"))
        if not gap_type:
            continue
        evidence_ids = []
        for eid in item.get("evidence_ids") or []:
            ev = ev_map.get(eid)
            if ev and ev["id"] not in evidence_ids:
                evidence_ids.append(ev["id"])
        if not evidence_ids:
            continue
        paper_ids = []
        for pid in item.get("paper_ids") or []:
            if pid in paper_map and pid not in paper_ids:
                paper_ids.append(pid)
        for eid in evidence_ids:
            pid = ev_map[eid]["paper_id"]
            if pid not in paper_ids:
                paper_ids.append(pid)
        if gap_type == "conflict":
            evidence_papers = {ev_map[eid]["paper_id"] for eid in evidence_ids}
            if len(evidence_papers) < 2 or len(evidence_ids) < 2:
                continue
        title = (item.get("title") or "").strip()[:160]
        description = (item.get("description") or "").strip()
        why_gap = (item.get("why_gap") or "").strip()
        if not title:
            continue
        novelty = item.get("novelty_risk")
        if novelty not in ("new", "repeat", "uncertain"):
            novelty = "uncertain"
        sufficiency = "insufficient" if item.get("sufficiency") == "insufficient" else "sufficient"
        candidate = {
            "type": gap_type,
            "title": title,
            "description": description or title,
            "paper_ids": paper_ids,
            "evidence_ids": evidence_ids,
            "why_gap": why_gap or "需人工复核：模型未提供详细说明。",
            "novelty_risk": novelty,
            "sufficiency": sufficiency,
            "topic_template": "",
        }
        title_norm = normalize_title_for_dedupe(title)
        merged_flag = False
        for existing in merged:
            if existing["type"] != gap_type:
                continue
            existing_set, new_set = set(existing["evidence_ids"]), set(evidence_ids)
            union = existing_set | new_set
            overlap = len(existing_set & new_set) / max(1, len(union))
            if normalize_title_for_dedupe(existing["title"]) == title_norm or overlap >= 0.5:
                for eid in evidence_ids:
                    if eid not in existing["evidence_ids"]:
                        existing["evidence_ids"].append(eid)
                for pid in paper_ids:
                    if pid not in existing["paper_ids"]:
                        existing["paper_ids"].append(pid)
                if sufficiency == "insufficient":
                    existing["sufficiency"] = "insufficient"
                merged_flag = True
                break
        if not merged_flag:
            merged.append(candidate)
    selected = []
    counts = {gap_type: 0 for gap_type in GAP_TYPE_ORDER}
    for gap_type in GAP_TYPE_ORDER:
        for gap in merged:
            if gap["type"] != gap_type:
                continue
            if counts[gap_type] >= MAX_GAPS_PER_TYPE:
                continue
            if len(selected) >= MAX_GAPS_TOTAL:
                break
            selected.append(gap)
            counts[gap_type] += 1
    return selected


# ---------------------------------------------------------------------------
# 分析主流程
# ---------------------------------------------------------------------------

def _append_warning(existing, message):
    existing = (existing or "").strip()
    if not message:
        return existing
    if not existing:
        return message
    if message in existing:
        return existing
    return existing + "；" + message


def _cancel_if_requested(conn, batch_id):
    row = db.fetchone(conn, "SELECT canceled FROM batches WHERE id=?", (batch_id,))
    return bool(row and row["canceled"])


def _finish_cancel(conn, batch_id):
    db.update_batch(
        conn, batch_id,
        status="failed", stage="已取消", current_file="",
        canceled=1,
        error="已取消：已完成结果保留；可重新分析或重试失败文件。",
    )


def analyze_batch(batch_id):
    """后台分析：解析 → 去重 → 证据 → 校验 → 主题 → 缺口。"""
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch or batch.get("demo"):
            return
        mode = llm.get_config()["mode"]
        prices = llm.get_cost_config()
        budget = prices["budget_cny"]
        meter = _meter_from_batch(batch)
        spent = meter.cost(prices)
        if spent >= budget:
            db.update_batch(
                conn, batch_id, status="failed", stage="成本超限", progress=0,
                error=_cost_stop_text(spent, budget), cost_limit_cny=budget, cost_limit_hit=1,
                prompt_tokens=meter.prompt_tokens, completion_tokens=meter.completion_tokens,
                llm_calls=meter.calls, cost_cny=spent,
            )
            return
        db.update_batch(
            conn, batch_id,
            status="parsing", stage="解析 PDF", progress=1, current_file="",
            error="", warning="", canceled=0, confirmed_at="",
            llm_mode=mode, llm_model=llm.get_config()["model"] or mode,
            cost_limit_cny=budget, cost_limit_hit=0,
        )
        # 旧缺口/选题保留为 stale；证据、页面、主题重算
        now = db.utcnow()
        conn.execute("UPDATE gaps SET status='stale', updated_at=? WHERE batch_id=? AND status!='stale'", (now, batch_id))
        conn.execute("UPDATE topics SET status='stale', updated_at=? WHERE batch_id=? AND status!='stale'", (now, batch_id))
        conn.execute("DELETE FROM evidence WHERE batch_id=?", (batch_id,))
        conn.execute("DELETE FROM themes WHERE batch_id=?", (batch_id,))
        conn.execute(
            "DELETE FROM pages WHERE paper_id IN (SELECT id FROM papers WHERE batch_id=?)", (batch_id,)
        )
        conn.execute(
            "UPDATE papers SET parse_status='pending', error='', duplicate_of='', analyzed_pages=0, "
            "page_count=0, text_chars=0, doi='', text_quality='ok', quality_note='' WHERE batch_id=?",
            (batch_id,),
        )
        conn.commit()
        papers = db.list_papers(conn, batch_id)
        total = len(papers)
        parse_failed = 0
        for index, paper in enumerate(papers):
            if _cancel_if_requested(conn, batch_id):
                _finish_cancel(conn, batch_id)
                return
            db.update_batch(
                conn, batch_id,
                current_file=paper["original_name"],
                progress=round(2 + (index / max(1, total)) * 30, 1),
            )
            parsed = parse_pdf(paper["file_path"])
            if not parsed["ok"]:
                parse_failed += 1
                error = parsed["error"]
                if parsed.get("suggestion"):
                    error += "（建议：%s）" % parsed["suggestion"]
                conn.execute(
                    "UPDATE papers SET parse_status='failed', error=? WHERE id=?",
                    (error, paper["id"]),
                )
                conn.commit()
                continue
            meta = extract_metadata(
                paper["original_name"], parsed["pages"], parsed.get("metadata"), paper.get("mtime") or 0
            )
            garbled, quality_note, _quality_stats = detect_garbled_text(parsed["pages"])
            quality = "garbled" if garbled else "ok"
            conn.execute("DELETE FROM pages WHERE paper_id=?", (paper["id"],))
            for page in parsed["pages"]:
                conn.execute(
                    "INSERT OR REPLACE INTO pages (paper_id, page_index, text, printed_page) VALUES (?,?,?,?)",
                    (paper["id"], page["page_index"], page["text"], page.get("printed_page") or ""),
                )
            conn.execute(
                "UPDATE papers SET title=?, authors=?, year=?, language=?, page_count=?, doi=?, "
                "text_chars=?, parse_status='success', error='', text_quality=?, quality_note=? WHERE id=?",
                (
                    meta["title"], meta["authors"], meta["year"], meta["language"],
                    parsed["page_count"], meta["doi"], meta["text_chars"], quality, quality_note,
                    paper["id"],
                ),
            )
            conn.commit()
        # 去重
        db.update_batch(conn, batch_id, stage="去重", progress=35, current_file="")
        papers = db.list_papers(conn, batch_id)
        parsed_papers = [p for p in papers if p.get("parse_status") == "success"]
        pairs = dedupe_papers(parsed_papers)
        for kept, duplicate in pairs:
            error = "重复于：%s" % (kept.get("title") or kept.get("original_name"))
            conn.execute(
                "UPDATE papers SET parse_status='duplicate', duplicate_of=?, error=? WHERE id=?",
                (kept["id"], error, duplicate["id"]),
            )
        conn.commit()
        papers = db.list_papers(conn, batch_id)
        coverage = db.coverage_for_papers(papers)
        warning = ""
        failure_rate = coverage["failed"] / max(1, coverage["valid"])
        if failure_rate > 0.5:
            db.update_batch(
                conn, batch_id,
                status="failed", stage="解析失败率过高", progress=40,
                uploaded=coverage["uploaded"], valid=coverage["valid"],
                unique_count=coverage["unique"], analyzed=coverage["analyzed"],
                failed=coverage["failed"], duplicate=coverage["duplicate"],
                current_file="",
                error="解析失败率超过 50%%（%d/%d），已停止分析。请修复或替换失败文件后重试。"
                      % (coverage["failed"], coverage["valid"]),
            )
            return
        if failure_rate > 0.2:
            warning = "解析失败率超过 20%%（%d/%d），结果可能不完整。" % (
                coverage["failed"], coverage["valid"]
            )
        garbled_papers = [p for p in papers if p.get("text_quality") == "garbled"]
        if garbled_papers:
            warning = _append_warning(
                warning,
                "检测到疑似乱码文献 %d 篇；相关证据已标记 unverified，不进入确定结论。"
                % len(garbled_papers),
            )
        db.update_batch(
            conn, batch_id,
            status="extracting", stage="抽取证据", progress=40,
            uploaded=coverage["uploaded"], valid=coverage["valid"],
            unique_count=coverage["unique"], failed=coverage["failed"],
            duplicate=coverage["duplicate"], warning=warning,
        )
        targets = [p for p in papers if p.get("parse_status") == "success"]
        if not targets:
            db.update_batch(
                conn, batch_id,
                status="failed", stage="无可用文献", progress=92,
                error="没有可分析的有效文献（全部失败或重复）。",
            )
            return
        for index, paper in enumerate(targets):
            if _cancel_if_requested(conn, batch_id):
                _finish_cancel(conn, batch_id)
                return
            db.update_batch(
                conn, batch_id,
                current_file=paper["original_name"],
                progress=round(40 + (index / max(1, len(targets))) * 48, 1),
            )
            extract_status, extract_error, extract_pages = _extract_and_store(conn, paper, mode, meter=meter)
            if extract_status == "failed":
                # 幂等兜底：确保失败状态/错误在 papers 表可见，且不被计入 analyzed
                _mark_extract_failed(conn, paper, extract_error, extract_pages)
            cost, budget, hit = _save_usage(conn, batch_id, meter)
            if hit:
                papers_now = db.list_papers(conn, batch_id)
                coverage_now = db.coverage_for_papers(papers_now)
                db.update_batch(
                    conn, batch_id, status="failed", stage="成本超限（COST_LIMIT）",
                    current_file="", progress=min(92, 40 + (index / max(1, len(targets))) * 48),
                    uploaded=coverage_now["uploaded"], valid=coverage_now["valid"],
                    unique_count=coverage_now["unique"], analyzed=coverage_now["analyzed"],
                    failed=coverage_now["failed"], duplicate=coverage_now["duplicate"],
                    error=_cost_stop_text(cost, budget),
                )
                return
        papers = db.list_papers(conn, batch_id)
        coverage = db.coverage_for_papers(papers)
        if coverage["analyzed"] == 0:
            db.update_batch(
                conn, batch_id,
                status="failed", stage="证据抽取失败", progress=92,
                uploaded=coverage["uploaded"], valid=coverage["valid"],
                unique_count=coverage["unique"], analyzed=0,
                failed=coverage["failed"], duplicate=coverage["duplicate"],
                error="所有可解析文献的证据抽取均失败，请检查模型配置/网络后重试。",
            )
            return
        # 主题聚类
        db.update_batch(
            conn, batch_id, stage="主题聚类", progress=90,
            uploaded=coverage["uploaded"], valid=coverage["valid"],
            unique_count=coverage["unique"], analyzed=coverage["analyzed"],
            failed=coverage["failed"], duplicate=coverage["duplicate"],
        )
        analyzed_papers = [p for p in papers if p.get("parse_status") in ("success", "partial")]
        all_evidence = db.list_evidence(conn, batch_id)
        build_themes(conn, batch_id, analyzed_papers, all_evidence)
        # 缺口
        db.update_batch(conn, batch_id, stage="识别四类缺口", progress=94, current_file="")
        verified_evidence = [ev for ev in all_evidence if ev.get("verification_status") == "verified"]
        try:
            if mode == "mock":
                if os.environ.get("MOCK_GAPS") == "0":
                    raw_gaps = []
                else:
                    raw_gaps = llm.mock_generate_gaps(analyzed_papers, verified_evidence, meter=meter)
            else:
                raw_gaps = llm.real_generate_gaps(
                    analyzed_papers, verified_evidence, batch.get("mode") or "", meter=meter
                )
        except llm.LLMError as exc:
            db.update_batch(
                conn, batch_id, status="failed", stage="缺口生成失败", progress=95,
                current_file="", error="缺口生成失败：%s（证据已保留，可重试分析）" % exc.message,
            )
            return
        cost, budget, hit = _save_usage(conn, batch_id, meter)
        cost_limit_error = _cost_stop_text(cost, budget) if hit else ""
        gaps = finalize_gaps(raw_gaps, analyzed_papers, verified_evidence)
        for order, gap in enumerate(gaps):
            conn.execute(
                "INSERT INTO gaps (id, batch_id, type, title, description, paper_ids, evidence_ids, "
                "why_gap, novelty_risk, sufficiency, status, sort_order, topic_template, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    db.new_id("g"), batch_id, gap["type"], gap["title"], gap["description"],
                    json.dumps(gap["paper_ids"], ensure_ascii=False),
                    json.dumps(gap["evidence_ids"], ensure_ascii=False),
                    gap["why_gap"], gap["novelty_risk"], gap["sufficiency"], "pending", order,
                    gap.get("topic_template") or "", db.utcnow(),
                ),
            )
        conn.commit()
        if not gaps:
            warning = _append_warning(warning, "本批未发现候选缺口（四类均评估，允许为 0，未凑类生成）。")
        if cost_limit_error:
            warning = _append_warning(warning, cost_limit_error)
        db.update_batch(
            conn, batch_id,
            status="failed" if cost_limit_error else "ready",
            stage="成本超限（COST_LIMIT）" if cost_limit_error else "完成",
            progress=100, current_file="",
            uploaded=coverage["uploaded"], valid=coverage["valid"],
            unique_count=coverage["unique"], analyzed=coverage["analyzed"],
            failed=coverage["failed"], duplicate=coverage["duplicate"],
            warning=warning, error=cost_limit_error,
            cost_cny=cost, cost_limit_cny=budget, cost_limit_hit=1 if cost_limit_error else 0,
        )
    except Exception as exc:
        traceback.print_exc()
        try:
            db.update_batch(
                conn, batch_id,
                status="failed", stage="分析异常", current_file="",
                error="分析异常：%s" % str(exc)[:500],
            )
        except Exception:
            pass
    finally:
        db.close_quietly(conn)


def retry_failed(batch_id, paper_id=None):
    """重试失败文件（仅 parse_status=failed）。后台线程执行。"""
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch or batch.get("demo"):
            return
        if paper_id:
            paper = db.get_paper(conn, paper_id)
            if not paper or paper["batch_id"] != batch_id or paper["parse_status"] != "failed":
                db.update_batch(conn, batch_id, status="ready", error="没有可重试的失败文件。")
                return
            targets = [paper]
        else:
            targets = [p for p in db.list_papers(conn, batch_id) if p.get("parse_status") == "failed"]
        if not targets:
            db.update_batch(conn, batch_id, status="ready")
            return
        mode = llm.get_config()["mode"]
        prices = llm.get_cost_config()
        budget = prices["budget_cny"]
        meter = _meter_from_batch(batch)
        spent = meter.cost(prices)
        if spent >= budget:
            db.update_batch(
                conn, batch_id, status="failed", stage="成本超限", progress=0,
                error=_cost_stop_text(spent, budget), cost_limit_cny=budget, cost_limit_hit=1,
            )
            return
        db.update_batch(
            conn, batch_id, status="extracting", stage="重试失败文件", progress=10,
            canceled=0, error="", confirmed_at="", llm_mode=mode,
            llm_model=llm.get_config()["model"] or mode, cost_limit_cny=budget,
        )
        for index, paper in enumerate(targets):
            if _cancel_if_requested(conn, batch_id):
                _finish_cancel(conn, batch_id)
                return
            db.update_batch(
                conn, batch_id, current_file=paper["original_name"],
                progress=round(10 + (index / max(1, len(targets))) * 75, 1),
            )
            conn.execute("DELETE FROM pages WHERE paper_id=?", (paper["id"],))
            conn.execute("DELETE FROM evidence WHERE paper_id=?", (paper["id"],))
            conn.execute(
                "UPDATE papers SET parse_status='pending', error='', analyzed_pages=0, "
                "text_quality='ok', quality_note='' WHERE id=?",
                (paper["id"],),
            )
            conn.commit()
            parsed = parse_pdf(paper["file_path"])
            if not parsed["ok"]:
                error = parsed["error"]
                if parsed.get("suggestion"):
                    error += "（建议：%s）" % parsed["suggestion"]
                conn.execute(
                    "UPDATE papers SET parse_status='failed', error=? WHERE id=?",
                    (error, paper["id"]),
                )
                conn.commit()
                continue
            meta = extract_metadata(
                paper["original_name"], parsed["pages"], parsed.get("metadata"), paper.get("mtime") or 0
            )
            garbled, quality_note, _stats = detect_garbled_text(parsed["pages"])
            quality = "garbled" if garbled else "ok"
            for page in parsed["pages"]:
                conn.execute(
                    "INSERT OR REPLACE INTO pages (paper_id, page_index, text, printed_page) VALUES (?,?,?,?)",
                    (paper["id"], page["page_index"], page["text"], page.get("printed_page") or ""),
                )
            conn.execute(
                "UPDATE papers SET title=?, authors=?, year=?, language=?, page_count=?, doi=?, "
                "text_chars=?, parse_status='success', error='', text_quality=?, quality_note=? WHERE id=?",
                (
                    meta["title"], meta["authors"], meta["year"], meta["language"],
                    parsed["page_count"], meta["doi"], meta["text_chars"], quality, quality_note,
                    paper["id"],
                ),
            )
            conn.commit()
            refreshed = db.get_paper(conn, paper["id"])
            extract_status, extract_error, extract_pages = _extract_and_store(
                conn, refreshed, mode, meter=meter
            )
            if extract_status == "failed":
                _mark_extract_failed(conn, refreshed, extract_error, extract_pages)
            cost, budget, hit = _save_usage(conn, batch_id, meter)
            if hit:
                papers_now = db.list_papers(conn, batch_id)
                coverage_now = db.coverage_for_papers(papers_now)
                db.update_batch(
                    conn, batch_id, status="failed", stage="成本超限（COST_LIMIT）",
                    current_file="", progress=95,
                    uploaded=coverage_now["uploaded"], valid=coverage_now["valid"],
                    unique_count=coverage_now["unique"], analyzed=coverage_now["analyzed"],
                    failed=coverage_now["failed"], duplicate=coverage_now["duplicate"],
                    error=_cost_stop_text(cost, budget),
                )
                return
        papers = db.list_papers(conn, batch_id)
        coverage = db.coverage_for_papers(papers)
        warning = _append_warning(
            batch.get("warning") or "",
            "已重试失败文件；新证据已写入。如需把新证据纳入缺口，请重新分析本批次。",
        )
        target_ids = {p["id"] for p in targets}
        if any(p.get("text_quality") == "garbled" for p in papers if p["id"] in target_ids):
            warning = _append_warning(warning, "重试文件中检测到疑似乱码；相关证据已标记 unverified。")
        status = "ready" if coverage["analyzed"] > 0 else "failed"
        error = "" if status == "ready" else "重试后仍没有可分析的有效文献。"
        db.update_batch(
            conn, batch_id,
            status=status, stage="完成" if status == "ready" else "重试失败",
            progress=100, current_file="",
            uploaded=coverage["uploaded"], valid=coverage["valid"],
            unique_count=coverage["unique"], analyzed=coverage["analyzed"],
            failed=coverage["failed"], duplicate=coverage["duplicate"],
            warning=warning, error=error,
            cost_cny=meter.cost(prices), cost_limit_cny=budget,
            cost_limit_hit=1 if meter.cost(prices) >= budget else 0,
        )
    except Exception as exc:
        traceback.print_exc()
        try:
            db.update_batch(conn, batch_id, status="failed", stage="重试异常",
                            error="重试异常：%s" % str(exc)[:500])
        except Exception:
            pass
    finally:
        db.close_quietly(conn)


# ---------------------------------------------------------------------------
# 重复组：默认保留最新；用户可切换保留版本
# ---------------------------------------------------------------------------

def _locate_quote_any_page(pages, quote):
    if not pages or not (quote or "").strip():
        return None
    for page in pages:
        result = verify_quote([page], quote, page["page_index"])
        if result["verified"]:
            return result
    for page in pages:
        result = verify_quote(pages, quote, page["page_index"])
        if result["verified"]:
            return result
    return None


def duplicate_groups(conn, batch_id):
    papers = db.list_papers(conn, batch_id)
    paper_map = {p["id"]: p for p in papers}
    evidence_counts = {}
    for ev in db.list_evidence(conn, batch_id):
        evidence_counts[ev["paper_id"]] = evidence_counts.get(ev["paper_id"], 0) + 1

    def root_of(paper):
        seen = set()
        current = paper
        while current.get("duplicate_of") and current["duplicate_of"] in paper_map:
            if current["id"] in seen:
                break
            seen.add(current["id"])
            current = paper_map[current["duplicate_of"]]
        return current["id"]

    grouped = {}
    for paper in papers:
        if paper.get("parse_status") == "failed":
            continue
        keeper_id = root_of(paper)
        grouped.setdefault(keeper_id, []).append(paper)
    result = []
    for keeper_id, members in grouped.items():
        if len(members) < 2:
            continue
        keeper = paper_map.get(keeper_id)
        if not keeper:
            continue
        recommended = max(
            members,
            key=lambda p: (
                int(p.get("year") or 0), float(p.get("mtime") or 0),
                int(p.get("page_count") or 0), int(p.get("size_bytes") or 0),
            ),
        )
        result.append({
            "group_id": keeper_id,
            "keeper_id": keeper_id,
            "recommended_id": recommended["id"],
            "members": [
                {
                    "id": p["id"],
                    "filename": p.get("original_name") or p.get("filename"),
                    "title": p.get("title") or "",
                    "authors": p.get("authors") or "",
                    "year": p.get("year"),
                    "size_bytes": p.get("size_bytes") or 0,
                    "page_count": p.get("page_count") or 0,
                    "parse_status": p.get("parse_status"),
                    "is_keeper": p["id"] == keeper_id,
                    "has_evidence": evidence_counts.get(p["id"], 0) > 0,
                    "evidence_count": evidence_counts.get(p["id"], 0),
                }
                for p in members
            ],
        })
    result.sort(key=lambda g: (g["members"][0].get("year") or 0), reverse=True)
    return result


def keep_duplicate(batch_id, paper_id):
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch:
            raise PipelineError("BAD_STATE", "批次不存在。", 404)
        target = db.get_paper(conn, paper_id)
        if not target or target["batch_id"] != batch_id:
            raise PipelineError("BAD_STATE", "文献不存在或不属于该批次。", 404)
        papers = db.list_papers(conn, batch_id)
        paper_map = {p["id"]: p for p in papers}
        keeper_id = target.get("duplicate_of") or target["id"]
        if keeper_id not in paper_map:
            raise PipelineError("BAD_STATE", "重复组数据不一致，无法切换。", 400)
        member_ids = {keeper_id, target["id"]}
        member_ids |= {
            p["id"] for p in papers if p.get("duplicate_of") in (keeper_id, target["id"])
        }
        member_ids.discard("")
        if len(member_ids) < 2:
            raise PipelineError("BAD_STATE", "该文献不属于重复组。", 400)
        if target["id"] == keeper_id and not target.get("duplicate_of"):
            return {
                "changed": False,
                "keeper_id": keeper_id,
                "groups": duplicate_groups(conn, batch_id),
                "affected_gaps": 0,
                "affected_topics": 0,
            }
        old_keeper = paper_map.get(keeper_id)
        members = [paper_map[pid] for pid in member_ids if pid in paper_map]
        target_pages = db.list_pages(conn, target["id"])
        target_page_dicts = _pages_db_to_dicts(target_pages)
        target_quality = target.get("text_quality") or "ok"

        source_evidence = [
            ev for ev in db.list_evidence(conn, batch_id)
            if ev["paper_id"] in member_ids
        ]
        target_existing = {
            ev["field"]: ev for ev in source_evidence if ev["paper_id"] == target["id"]
        }
        field_to_target = {field: ev["id"] for field, ev in target_existing.items()}
        evidence_map = {}

        for ev in source_evidence:
            if ev["paper_id"] == target["id"]:
                evidence_map[ev["id"]] = ev["id"]
                continue
            field = ev["field"]
            if field in field_to_target:
                evidence_map[ev["id"]] = field_to_target[field]
                continue
            verification = _locate_quote_any_page(target_page_dicts, ev.get("quote") or "")
            if verification is not None:
                page_index = verification["page_start"]
                status = "verified" if verification["verified"] else "unverified"
                if target_quality == "garbled" or ev.get("verification_status") == "user_edited":
                    status = "user_edited" if ev.get("verification_status") == "user_edited" else "unverified"
                paragraph = verification.get("paragraph")
                evidence_id = db.new_id("e")
                conn.execute(
                    "INSERT INTO evidence (id, batch_id, paper_id, field, value, quote, page_index, page_end, "
                    "printed_page, paragraph_index, verification_status, edited, edit_history, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        evidence_id, batch_id, target["id"], field, ev.get("value") or "",
                        ev.get("quote") or "", page_index,
                        verification.get("page_end") or page_index,
                        ev.get("printed_page") or "", paragraph, status,
                        1 if ev.get("verification_status") == "user_edited" else 0, "[]", db.utcnow(),
                    ),
                )
                field_to_target[field] = evidence_id
                evidence_map[ev["id"]] = evidence_id
            else:
                evidence_map[ev["id"]] = None

        now = db.utcnow()
        # 非保留版本统一标记 duplicate；保留版本恢复 success/partial
        for member in members:
            if member["id"] == target["id"]:
                parse_status = "success" if target_pages else "partial"
                error = "" if target_pages else "该版本没有可用的解析文本/证据，请重新分析。"
                analyzed_pages = int((old_keeper or {}).get("analyzed_pages") or 0) if target_pages else 0
                conn.execute(
                    "UPDATE papers SET parse_status=?, duplicate_of='', error=?, analyzed_pages=? WHERE id=?",
                    (parse_status, error, analyzed_pages, target["id"]),
                )
            else:
                error = "重复于：%s" % (target.get("title") or target.get("original_name"))
                conn.execute(
                    "UPDATE papers SET parse_status='duplicate', duplicate_of=?, error=?, analyzed_pages=0 WHERE id=?",
                    (target["id"], error, member["id"]),
                )

        affected_gaps = 0
        changed_gap_ids = set()
        for gap in db.list_gaps(conn, batch_id):
            old_ids = gap.get("evidence_ids") or []
            overlap = bool(set(old_ids) & set(evidence_map)) or bool(set(gap.get("paper_ids") or []) & member_ids)
            if not overlap:
                continue
            new_evidence = []
            changed = False
            for eid in old_ids:
                if eid in evidence_map:
                    replacement = evidence_map[eid]
                    if replacement and replacement not in new_evidence:
                        new_evidence.append(replacement)
                    changed = True
                else:
                    new_evidence.append(eid)
            new_papers = []
            for pid in gap.get("paper_ids") or []:
                replacement = target["id"] if pid in member_ids else pid
                if replacement not in new_papers:
                    new_papers.append(replacement)
            if changed or new_papers != (gap.get("paper_ids") or []):
                status = gap["status"] if gap["status"] in ("stale", "rejected") else "needs_review"
                conn.execute(
                    "UPDATE gaps SET evidence_ids=?, paper_ids=?, status=?, updated_at=? WHERE id=?",
                    (json.dumps(new_evidence, ensure_ascii=False), json.dumps(new_papers, ensure_ascii=False),
                     status, now, gap["id"]),
                )
                if status == "needs_review":
                    affected_gaps += 1
                    changed_gap_ids.add(gap["id"])

        affected_topics = 0
        for topic in db.list_topics(conn, batch_id):
            old_ids = topic.get("evidence_ids") or []
            gap_overlap = bool(set(topic.get("gap_ids") or []) & changed_gap_ids)
            overlap = bool(set(old_ids) & set(evidence_map)) or gap_overlap
            if not overlap:
                continue
            new_evidence = []
            changed = False
            for eid in old_ids:
                if eid in evidence_map:
                    replacement = evidence_map[eid]
                    if replacement and replacement not in new_evidence:
                        new_evidence.append(replacement)
                    changed = True
                else:
                    new_evidence.append(eid)
            if changed or gap_overlap:
                status = topic["status"] if topic["status"] in ("stale", "rejected") else "needs_review"
                conn.execute(
                    "UPDATE topics SET evidence_ids=?, status=?, updated_at=? WHERE id=?",
                    (json.dumps(new_evidence, ensure_ascii=False), status, now, topic["id"]),
                )
                if status == "needs_review":
                    affected_topics += 1

        # 非保留版本的旧证据删除，避免矩阵/统计重复计数
        for member in members:
            if member["id"] != target["id"]:
                conn.execute("DELETE FROM evidence WHERE paper_id=?", (member["id"],))
        conn.commit()

        papers_after = db.list_papers(conn, batch_id)
        coverage = db.coverage_for_papers(papers_after)
        analyzed_papers = [p for p in papers_after if p.get("parse_status") in ("success", "partial")]
        all_evidence = db.list_evidence(conn, batch_id)
        build_themes(conn, batch_id, analyzed_papers, all_evidence)
        warning = _append_warning(
            batch.get("warning") or "",
            "已切换重复组保留版本：%s → %s；依赖缺口/选题已标记需复核。"
            % ((old_keeper or {}).get("original_name") or keeper_id, target.get("original_name") or target["id"]),
        )
        db.update_batch(
            conn, batch_id,
            uploaded=coverage["uploaded"], valid=coverage["valid"],
            unique_count=coverage["unique"], analyzed=coverage["analyzed"],
            failed=coverage["failed"], duplicate=coverage["duplicate"],
            warning=warning, confirmed_at="", updated_at=now,
        )
        conn.commit()
        return {
            "changed": True,
            "keeper_id": target["id"],
            "previous_keeper_id": keeper_id,
            "groups": duplicate_groups(conn, batch_id),
            "affected_gaps": affected_gaps,
            "affected_topics": affected_topics,
            "evidence_copied": sum(1 for value in evidence_map.values() if value),
            "warning": warning,
        }
    finally:
        db.close_quietly(conn)


# ---------------------------------------------------------------------------
# 选题生成
# ---------------------------------------------------------------------------

def _finalize_topics(raw_topics, accepted_gaps, evidence):
    gap_map = {gap["id"]: gap for gap in accepted_gaps}
    ev_map = {ev["id"]: ev for ev in evidence if ev.get("verification_status") == "verified"}
    result = []
    seen_titles = set()
    for item in raw_topics or []:
        if not isinstance(item, dict):
            continue
        gap_ids = [gid for gid in item.get("gap_ids") or [] if gid in gap_map]
        if not gap_ids:
            continue
        allowed_evidence = set()
        for gid in gap_ids:
            for eid in gap_map[gid].get("evidence_ids") or []:
                if eid in ev_map:
                    allowed_evidence.add(eid)
        evidence_ids = [eid for eid in item.get("evidence_ids") or [] if eid in allowed_evidence]
        if not evidence_ids:
            evidence_ids = list(allowed_evidence)
        if not evidence_ids:
            continue
        title = (item.get("title") or "").strip()[:200]
        if not title:
            continue
        title_norm = normalize_title_for_dedupe(title)
        merged = False
        for existing in result:
            existing_evidence = set(existing["evidence_ids"])
            new_evidence = set(evidence_ids)
            evidence_union = existing_evidence | new_evidence
            evidence_overlap = len(existing_evidence & new_evidence) / max(1, len(evidence_union))
            gap_overlap = bool(set(existing["gap_ids"]) & set(gap_ids))
            same_title = existing["title_norm"] == title_norm
            similar_title = title_similarity(existing["title"], title) >= 0.85
            shorter = min(len(existing["title_norm"]), len(title_norm))
            title_contains = shorter >= 8 and (
                existing["title_norm"] in title_norm or title_norm in existing["title_norm"]
            )
            if same_title or title_contains or (similar_title and (gap_overlap or evidence_overlap >= 0.5)):
                for gid in gap_ids:
                    if gid not in existing["gap_ids"]:
                        existing["gap_ids"].append(gid)
                for eid in evidence_ids:
                    if eid not in existing["evidence_ids"] and len(existing["evidence_ids"]) < 8:
                        existing["evidence_ids"].append(eid)
                merged = True
                break
        if merged or title_norm in seen_titles:
            continue
        seen_titles.add(title_norm)
        result.append({
            "title": title,
            "title_norm": title_norm,
            "research_question": (item.get("research_question") or "").strip()
            or "需人工补充：该选题的研究问题尚未填写。",
            "gap_ids": gap_ids,
            "evidence_ids": evidence_ids[:8],
            "method_clues": (item.get("method_clues") or "").strip() or "需在开题时补充方法与识别策略",
            "data_clues": (item.get("data_clues") or "").strip() or "需在开题时补充数据来源",
            "feasibility": (item.get("feasibility") or "").strip() or "需评估数据可获取性",
            "risks": (item.get("risks") or "").strip() or "需评估外部效度与测量误差",
            "difference_from_existing": (item.get("difference_from_existing") or "").strip()
            or "需补充与已有研究的差异说明",
        })
        if len(result) >= MAX_TOPICS:
            break

    def strength(topic):
        papers = set()
        for eid in topic["evidence_ids"]:
            ev = ev_map.get(eid)
            if ev:
                papers.add(ev.get("paper_id"))
        return (len(topic["evidence_ids"]), len(papers), len(topic["gap_ids"]))

    result.sort(key=strength, reverse=True)
    for topic in result:
        topic.pop("title_norm", None)
    return result


def generate_topics(batch_id):
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch:
            raise PipelineError("BAD_STATE", "批次不存在。", 404)
        accepted_gaps = [g for g in db.list_gaps(conn, batch_id) if g["status"] == "accepted"]
        if not accepted_gaps:
            raise PipelineError("BAD_STATE", "没有已采纳缺口，无法生成选题；请先在缺口页采纳至少 1 条。")
        all_evidence = db.list_evidence(conn, batch_id)
        papers = db.list_papers(conn, batch_id)
        verified_evidence = [ev for ev in all_evidence if ev.get("verification_status") == "verified"]
        ev_map = {ev["id"]: ev for ev in verified_evidence}
        paper_map = {p["id"]: p for p in papers}
        eligible_gaps = []
        skipped = []
        for gap in accepted_gaps:
            if any(eid in ev_map for eid in gap.get("evidence_ids") or []):
                eligible_gaps.append(gap)
            else:
                skipped.append(gap)
        if os.environ.get("MOCK_TOPIC_FAIL") == "1" and (
            batch.get("llm_mode") == "mock" or llm.get_config()["mode"] == "mock"
        ) and not batch.get("demo"):
            raise PipelineError(
                "BAD_STATE",
                "选题生成失败：MOCK_TOPIC_FAIL=1（mock 注入；已采纳缺口保留，可重试）",
                502,
            )
        prices = llm.get_cost_config()
        budget = prices["budget_cny"]
        meter = _meter_from_batch(batch)
        spent = meter.cost(prices)
        if spent >= budget:
            raise PipelineError("COST_LIMIT", _cost_stop_text(spent, budget), 402)
        now = db.utcnow()
        conn.execute(
            "UPDATE topics SET status='stale', updated_at=? WHERE batch_id=? AND status!='stale'",
            (now, batch_id),
        )
        conn.commit()
        raw_topics = []
        if eligible_gaps:
            if batch.get("demo"):
                for gap in eligible_gaps:
                    template = {}
                    if gap.get("topic_template"):
                        try:
                            template = json.loads(gap["topic_template"])
                        except ValueError:
                            template = {}
                    if template:
                        raw_topics.append({
                            "title": template.get("title") or gap["title"],
                            "research_question": template.get("question") or template.get("research_question") or "",
                            "gap_ids": [gap["id"]],
                            "evidence_ids": [
                                eid for eid in gap.get("evidence_ids") or [] if eid in ev_map
                            ],
                            "method_clues": template.get("methodClues") or template.get("method_clues") or "",
                            "data_clues": template.get("dataClues") or template.get("data_clues") or "",
                            "feasibility": template.get("feasibility") or "",
                            "risks": template.get("risks") or "",
                            "difference_from_existing": template.get("difference") or template.get("difference_from_existing") or "",
                        })
                if not raw_topics:
                    raw_topics = llm.mock_generate_topics(eligible_gaps, ev_map, paper_map, meter=meter)
            elif batch.get("llm_mode") == "mock" or llm.get_config()["mode"] == "mock":
                raw_topics = llm.mock_generate_topics(eligible_gaps, ev_map, paper_map, meter=meter)
            else:
                try:
                    raw_topics = llm.real_generate_topics(
                        eligible_gaps, verified_evidence, papers, batch.get("mode") or "", meter=meter
                    )
                except llm.LLMError as exc:
                    raise PipelineError("BAD_STATE", "选题生成失败：%s（已采纳缺口保留，可重试）" % exc.message, 502)
        cost_warning = ""
        if meter.calls:
            cost, budget, hit = _save_usage(conn, batch_id, meter)
            if hit:
                cost_warning = _cost_stop_text(cost, budget)
                db.update_batch(
                    conn, batch_id,
                    warning=_append_warning(batch.get("warning") or "", cost_warning),
                )
        topics = _finalize_topics(raw_topics, accepted_gaps, verified_evidence)
        for order, topic in enumerate(topics):
            conn.execute(
                "INSERT INTO topics (id, batch_id, title, research_question, gap_ids, evidence_ids, "
                "method_clues, data_clues, feasibility, risks, difference_from_existing, status, "
                "sort_order, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    db.new_id("t"), batch_id, topic["title"], topic["research_question"],
                    json.dumps(topic["gap_ids"], ensure_ascii=False),
                    json.dumps(topic["evidence_ids"], ensure_ascii=False),
                    topic["method_clues"], topic["data_clues"], topic["feasibility"],
                    topic["risks"], topic["difference_from_existing"], "pending", order, db.utcnow(),
                ),
            )
        conn.execute("UPDATE batches SET confirmed_at='', updated_at=? WHERE id=?", (db.utcnow(), batch_id))
        conn.commit()
        warning_parts = []
        if skipped:
            warning_parts.append("有 %d 个已采纳缺口缺少 verified 证据，未生成选题。" % len(skipped))
        if cost_warning:
            warning_parts.append(cost_warning)
        return {
            "topics": db.list_topics(conn, batch_id),
            "generated": len(topics),
            "below_target": len(accepted_gaps) < 3 or len(topics) < 3,
            "skipped_gaps": len(skipped),
            "warning": " ".join(warning_parts),
            "cost_limit_hit": bool(cost_warning),
        }
    finally:
        db.close_quietly(conn)


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------

def _md(value):
    """导出 Markdown 清洗：转义 HTML、行首/全部 #、表格竖线、链接/代码标记，折叠换行。"""
    text = str(value if value is not None else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\t" or ord(ch) >= 32)
    text = text.replace("\\", "\\\\")
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace("|", "\\|")
    text = text.replace("`", "\\`")
    text = text.replace("#", "\\#")
    text = text.replace("[", "\\[").replace("]", "\\]")
    text = re.sub(r"\s*\n\s*", " ", text)
    return text.strip()


def _field_text(fields, field):
    ev = fields.get(field)
    if not ev:
        return "（未抽取）"
    value = (ev.get("value") or "").strip() or (ev.get("quote") or "").strip() or "（未抽取）"
    value = _md(value)
    if ev.get("verification_status") == "unverified":
        value += "（unverified，待核验）"
    elif ev.get("verification_status") == "user_edited":
        value += "（user_edited，人工编辑，不作为 AI 证据）"
    return value


def _evidence_location(ev):
    page = "第 %s 页" % ev.get("page_index")
    if ev.get("page_end") and int(ev["page_end"]) != int(ev.get("page_index") or 0):
        page = "第 %s–%s 页" % (ev.get("page_index"), ev.get("page_end"))
    paragraph = ""
    if ev.get("paragraph_index"):
        paragraph = "，第 %s 段" % ev["paragraph_index"]
    if ev.get("printed_page"):
        paragraph += "，印刷页 %s" % _md(ev["printed_page"])
    return page + paragraph


def _evidence_block(ev, prefix="  - "):
    status = ev.get("verification_status") or "unverified"
    quality = "；文本质量：疑似乱码（不作为确定结论）" if ev.get("text_quality") == "garbled" else ""
    return (
        "%s文件：%s；标题：%s；作者/年份：%s / %s；位置：%s；状态：%s%s；引文：“%s”"
        % (
            prefix, _md(ev.get("original_name") or ev.get("filename") or "（未知文件）"),
            _md(ev.get("paper_title") or "（未知标题）"), _md(ev.get("authors") or "未知"),
            _md(ev.get("year") or "未知"), _evidence_location(ev), status, quality, _md(ev.get("quote") or ""),
        )
    )


def _suggestion_for_error(error):
    text = error or ""
    if "加密" in text:
        return "解除密码保护后重试"
    if "扫描" in text or "可提取文本" in text:
        return "提供可提取文本的 PDF"
    if "超时" in text:
        return "检查文件大小后重试"
    if "300 页" in text:
        return "拆分或替换为 300 页以内的 PDF"
    if "请求" in text or "模型" in text or "LLM" in text:
        return "检查模型配置/网络后重试"
    return "检查文件能否正常打开；重试或替换"


def build_markdown(conn, batch):
    batch_id = batch["id"]
    papers = db.list_papers(conn, batch_id)
    all_evidence = db.list_evidence(conn, batch_id)
    gaps = db.list_gaps(conn, batch_id)
    topics = db.list_topics(conn, batch_id)
    accepted_gaps = [g for g in gaps if g["status"] == "accepted"]
    accepted_topics = [t for t in topics if t["status"] == "accepted"]
    review_gaps = [g for g in gaps if g["status"] == "needs_review"]
    review_topics = [t for t in topics if t["status"] == "needs_review"]
    if not accepted_gaps:
        raise PipelineError("EXPORT_EMPTY", "没有已采纳缺口，无法导出。请先采纳至少 1 条缺口并确认定稿。", 400)
    coverage = db.coverage_for_papers(papers)
    evidence_by_id = {ev["id"]: ev for ev in all_evidence}
    evidence_by_paper_field = {}
    for ev in all_evidence:
        evidence_by_paper_field.setdefault(ev["paper_id"], {})[ev["field"]] = ev
    paper_by_id = {p["id"]: p for p in papers}
    gate_labels = {"quick": "快速模式", "fine": "精细模式"}
    if batch.get("demo"):
        engine = "演示模式（内置示例数据；不解析正文、不调用模型）"
    elif batch.get("llm_mode") == "mock":
        engine = "mock 模式（确定性测试替身，非真实模型）"
    else:
        engine = "真实模型：%s（temperature=0）" % _md(batch.get("llm_model") or "未记录")
    garbled_papers = [p for p in papers if p.get("text_quality") == "garbled"]
    cost = float(batch.get("cost_cny") or 0)
    budget = float(batch.get("cost_limit_cny") or 0)
    cost_mode = "估算" if batch.get("llm_mode") in ("mock", "demo") else "按 usage 与配置单价估算"
    cost_line = "- 成本%s：¥%.4f / 预算 ¥%.2f（输入 %d / 输出 %d tokens，%d 次模型调用）" % (
        cost_mode, cost, budget, int(batch.get("prompt_tokens") or 0),
        int(batch.get("completion_tokens") or 0), int(batch.get("llm_calls") or 0),
    )
    if batch.get("demo"):
        cost_line = "- 成本：演示数据，不调用模型，不计费。"

    lines = []
    lines.append("# 研究缺口与选题报告")
    lines.append("")
    lines.append("> 本报告由「研究缺口挖掘助手」MVP 生成。**AI 生成，需人工核验。**")
    lines.append("> 缺口新颖性仅相对于本批 %d 篇唯一文献，不构成全网查新；请自行完成最终文献检索与查新。" % coverage["unique"])
    if batch.get("demo"):
        lines.append("> **演示批次**：数据为内置示例，不解析用户 PDF、不调用模型，不能替代真实文献分析。")
    lines.append("")
    lines.append("## 批次信息")
    lines.append("")
    lines.append("- 批次 ID：%s" % batch_id)
    lines.append("- 生成时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 工作模式：%s" % gate_labels.get(batch.get("mode"), batch.get("mode") or "未记录"))
    lines.append("- 分析引擎：%s" % engine)
    lines.append(cost_line)
    if batch.get("cost_limit_hit"):
        lines.append("- **COST_LIMIT**：本批累计费用已达到/超过预算，后续模型调用已停止。")
    if batch.get("warning"):
        lines.append("- 批次提示：%s" % _md(batch["warning"]))
    lines.append("")
    lines.append("## 覆盖统计")
    lines.append("")
    lines.append("- 上传：%d 篇" % coverage["uploaded"])
    lines.append("- 有效 PDF：%d 篇" % coverage["valid"])
    lines.append("- 唯一文献：%d 篇" % coverage["unique"])
    lines.append("- 已分析：%d 篇" % coverage["analyzed"])
    lines.append("- 失败：%d 篇" % coverage["failed"])
    lines.append("- 重复：%d 篇" % coverage["duplicate"])
    analyzed_papers = [p for p in papers if p.get("parse_status") in ("success", "partial")]
    total_pages = sum(int(p.get("page_count") or 0) for p in analyzed_papers)
    analyzed_pages = sum(int(p.get("analyzed_pages") or 0) for p in analyzed_papers)
    partial_count = sum(1 for p in analyzed_papers if p.get("parse_status") == "partial")
    lines.append("- 页面覆盖：已送入分析 %d / 总页数 %d（强制披露，无静默截断）" % (analyzed_pages, total_pages))
    lines.append("- 部分字段缺失文献：%d 篇" % partial_count)
    lines.append("- 疑似乱码文献：%d 篇（相关证据按 unverified 标注）" % len(garbled_papers))
    lines.append("")
    if analyzed_papers:
        lines.append("| 文献 | 解析页数 / 总页数 |")
        lines.append("| --- | --- |")
        for paper in analyzed_papers:
            quality = "（疑似乱码）" if paper.get("text_quality") == "garbled" else ""
            lines.append("| %s%s | %s / %s |" % (
                _md(paper.get("title") or paper.get("original_name") or ""), quality,
                paper.get("analyzed_pages") or 0,
                paper.get("page_count") or 0,
            ))
        lines.append("")
    if garbled_papers:
        lines.append("## 文本质量标记")
        lines.append("")
        lines.append("- 以下文献检测到疑似乱码；原文保留，但相关证据已标记 unverified，不进入确定结论。")
        for paper in garbled_papers:
            lines.append("- %s：%s" % (
                _md(paper.get("original_name") or paper.get("filename")),
                _md(paper.get("quality_note") or "疑似乱码"),
            ))
        lines.append("")
    lines.append("## 已采纳研究缺口")
    lines.append("")
    if not accepted_gaps:
        lines.append("（未采纳缺口）")
        lines.append("")
    for gap_type in GAP_TYPE_ORDER:
        items = [g for g in accepted_gaps if g["type"] == gap_type]
        candidates = [g for g in gaps if g["type"] == gap_type and g["status"] != "stale"]
        lines.append("### %s" % GAP_TYPE_LABELS[gap_type])
        lines.append("")
        if not items:
            if not candidates:
                lines.append("本批未发现该类缺口（允许为 0，未凑类生成）。")
            else:
                lines.append("本批未采纳该类缺口。")
            lines.append("")
            continue
        for gap in items:
            lines.append("#### %s" % _md(gap["title"]))
            lines.append("")
            lines.append("- 缺口描述：%s" % _md(gap.get("description") or "（未填写）"))
            lines.append("- 为什么是缺口：%s" % _md(gap.get("why_gap") or "（未填写）"))
            novelty_map = {"new": "新", "repeat": "可能重复", "uncertain": "不确定"}
            lines.append("- 新颖性/重复风险：%s（仅相对本批文献）" % novelty_map.get(gap.get("novelty_risk"), "不确定"))
            lines.append("- 证据充足性：%s" % ("充足" if gap.get("sufficiency") == "sufficient" else "不足（不支撑确定结论）"))
            involved = []
            for pid in gap.get("paper_ids") or []:
                paper = paper_by_id.get(pid)
                if paper:
                    involved.append(paper.get("title") or paper.get("original_name") or pid)
            lines.append("- 涉及文献：%s" % _md("；".join(involved) or "（无）"))
            partial_involved = [
                (paper_by_id[pid].get("title") or paper_by_id[pid].get("original_name") or pid)
                for pid in gap.get("paper_ids") or []
                if pid in paper_by_id and paper_by_id[pid].get("parse_status") == "partial"
            ]
            if partial_involved:
                lines.append("- 降级提示（E-14）：涉及部分字段缺失文献：%s；缺口可用性需人工复核。"
                             % _md("；".join(partial_involved)))
            verified_ids = []
            unverified_evs = []
            for eid in gap.get("evidence_ids") or []:
                ev = evidence_by_id.get(eid)
                if not ev:
                    continue
                if ev.get("verification_status") == "verified":
                    verified_ids.append(ev)
                else:
                    unverified_evs.append(ev)
            lines.append("- 支撑证据（verified）：")
            if verified_ids:
                for ev in verified_ids:
                    lines.append(_evidence_block(ev))
            else:
                lines.append("  - 无 verified 证据：该缺口不支撑确定结论，需人工复核。")
            if unverified_evs:
                lines.append("- 待核验线索（unverified/user_edited，不支撑确定结论）：")
                for ev in unverified_evs:
                    lines.append(_evidence_block(ev))
            lines.append("")
    lines.append("## 已采纳选题建议")
    lines.append("")
    if not accepted_topics:
        lines.append("（未定稿选题：本报告仅包含缺口清单。）")
        lines.append("")
    else:
        if len(accepted_topics) < 3:
            lines.append("> 说明：已采纳选题 %d 个，低于目标 3–5；已按确认结果导出。" % len(accepted_topics))
            lines.append("")
        for index, topic in enumerate(accepted_topics, 1):
            lines.append("### %d. %s" % (index, _md(topic["title"])))
            lines.append("")
            lines.append("- 研究问题：%s" % _md(topic.get("research_question") or "（未填写）"))
            gap_titles = [g["title"] for g in accepted_gaps if g["id"] in (topic.get("gap_ids") or [])]
            lines.append("- 对应缺口：%s" % _md("；".join(gap_titles) or "（未关联）"))
            lines.append("- 方法与数据线索：%s；%s" % (
                _md(topic.get("method_clues") or "（未填写）"), _md(topic.get("data_clues") or "（未填写）")))
            lines.append("- 可行性与风险：%s；%s" % (
                _md(topic.get("feasibility") or "（未填写）"), _md(topic.get("risks") or "（未填写）")))
            lines.append("- 与已有研究区别：%s" % _md(topic.get("difference_from_existing") or "（未填写）"))
            topic_partial = []
            topic_paper_ids = set()
            for eid in topic.get("evidence_ids") or []:
                ev = evidence_by_id.get(eid)
                if ev:
                    topic_paper_ids.add(ev["paper_id"])
            for gid in topic.get("gap_ids") or []:
                gap_obj = next((g for g in accepted_gaps if g["id"] == gid), None)
                if gap_obj:
                    topic_paper_ids.update(gap_obj.get("paper_ids") or [])
            for pid in topic_paper_ids:
                paper = paper_by_id.get(pid)
                if paper and paper.get("parse_status") == "partial":
                    topic_partial.append(paper.get("title") or paper.get("original_name") or pid)
            if topic_partial:
                lines.append("- 降级提示（E-14）：涉及部分字段缺失文献：%s；选题依据需人工复核。"
                             % _md("；".join(topic_partial)))
            lines.append("- 证据：")
            evidence_lines = 0
            for eid in topic.get("evidence_ids") or []:
                ev = evidence_by_id.get(eid)
                if not ev or ev.get("verification_status") != "verified":
                    continue
                lines.append(_evidence_block(ev))
                evidence_lines += 1
            if not evidence_lines:
                lines.append("  - 无 verified 证据：该选题需人工复核。")
            lines.append("")
    if review_gaps or review_topics:
        lines.append("## 待复核附录（needs_review，不进入确定结论）")
        lines.append("")
        for gap in review_gaps:
            lines.append("- 缺口（需复核）：%s — %s" % (_md(gap["title"]), _md(gap.get("description") or "")))
        for topic in review_topics:
            lines.append("- 选题（需复核）：%s — %s" % (_md(topic["title"]), _md(topic.get("research_question") or "")))
        lines.append("")
    lines.append("## 证据矩阵摘要")
    lines.append("")
    lines.append("> 文献 × 五字段；括号内为校验状态。unverified/user_edited 不支撑确定结论。")
    lines.append("")
    if not analyzed_papers:
        lines.append("（无已分析文献）")
    else:
        for paper in analyzed_papers:
            fields = evidence_by_paper_field.get(paper["id"], {})
            quality_marks = (
                ("［疑似乱码：证据不作为确定结论］" if paper.get("text_quality") == "garbled" else "")
                + ("［部分字段缺失］" if paper.get("parse_status") == "partial" else "")
            )
            lines.append("- **%s**（%s，%s；%s）%s：" % (
                _md(paper.get("title") or paper.get("original_name") or "未命名"),
                _md(paper.get("authors") or "作者未知"),
                _md(paper.get("year") or "年份未知"),
                _md(paper.get("original_name") or ""),
                quality_marks,
            ))
            for field in FIELD_KEYS:
                ev = fields.get(field)
                status = ""
                if ev:
                    status = "［%s］" % ev.get("verification_status", "unverified")
                lines.append("  - %s：%s%s" % (
                    FIELD_LABELS[field], _field_text(fields, field), status))
            if not fields:
                lines.append("  - （未抽取到证据）")
    lines.append("")
    lines.append("## 失败与重复清单")
    lines.append("")
    failures = [p for p in papers if p.get("parse_status") == "failed"]
    duplicates = [p for p in papers if p.get("parse_status") == "duplicate"]
    lines.append("### 失败文件")
    lines.append("")
    if not failures:
        lines.append("（无）")
    else:
        for paper in failures:
            lines.append("- %s：%s；建议处理：%s" % (
                _md(paper.get("original_name")), _md(paper.get("error") or "解析失败"),
                _md(_suggestion_for_error(paper.get("error"))),
            ))
    lines.append("")
    lines.append("### 重复对（默认保留最新，用户可切换保留版本；重复项不重复计入分析）")
    lines.append("")
    if not duplicates:
        lines.append("（无）")
    else:
        for paper in duplicates:
            kept = paper_by_id.get(paper.get("duplicate_of"))
            lines.append("- %s → 重复于：%s" % (
                _md(paper.get("original_name")),
                _md((kept.get("title") or kept.get("original_name")) if kept else "（未知）"),
            ))
    lines.append("")
    verified_count = sum(1 for ev in all_evidence if ev.get("verification_status") == "verified")
    unverified_count = sum(1 for ev in all_evidence if ev.get("verification_status") == "unverified")
    edited_count = sum(1 for ev in all_evidence if ev.get("verification_status") == "user_edited")
    lines.append("## 证据校验统计")
    lines.append("")
    lines.append("- 证据总数：%d" % len(all_evidence))
    lines.append("- verified：%d；unverified：%d；user_edited：%d" % (verified_count, unverified_count, edited_count))
    lines.append("- 导出只将 verified 证据列为确定结论的支撑；unverified 仅列作待核验线索；user_edited 不作为 AI 证据。")
    lines.append("")
    lines.append("## 学术诚信与新颖性声明")
    lines.append("")
    lines.append("- 本工具输出为 AI 生成的研究辅助材料，必须由用户人工核验；不得直接作为论文结论。")
    lines.append("- 缺口「新颖性」仅相对于本批 %d 篇文献的覆盖范围，不构成全网查新，也不代表学术价值判断。" % coverage["unique"])
    lines.append("- 证据引文与页码以 PDF 页序号（1-based）为准；印刷页码仅作参考。")
    lines.append("- 未通过运行时校验（unverified）的引文只能作为待核验线索；用户编辑（user_edited）不作为 AI 证据。")
    lines.append("- 本报告不包含联网检索结果，未接入 CNKI/WoS 等数据库。")
    lines.append("")
    return "\n".join(lines)


def export_markdown(batch_id):
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch:
            raise PipelineError("BAD_STATE", "批次不存在。", 404)
        if not batch.get("confirmed_at"):
            raise PipelineError("BAD_STATE", "请先确认定稿后再导出。", 409)
        markdown = build_markdown(conn, batch)
        os.makedirs(os.path.join(db.DATA_DIR, "exports"), exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = "研究缺口与选题报告_%s.md" % batch_id
        path = os.path.join(db.DATA_DIR, "exports", "%s_%s.md" % (batch_id, timestamp))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(markdown)
        export_id = db.insert_export(conn, batch_id, path)
        return {
            "markdown": markdown,
            "path": path,
            "filename": filename,
            "export_id": export_id,
        }
    finally:
        db.close_quietly(conn)


# ---------------------------------------------------------------------------
# 结果内搜索
# ---------------------------------------------------------------------------

def search_batch(batch_id, query):
    q = (query or "").strip().casefold()
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch:
            raise PipelineError("BAD_STATE", "批次不存在。", 404)
        if not q:
            return {"query": query or "", "gaps": [], "topics": [], "evidence": [], "counts": {"gaps": 0, "topics": 0, "evidence": 0}}
        gaps = []
        for gap in db.list_gaps(conn, batch_id):
            haystack = " ".join([gap.get("title") or "", gap.get("description") or "", gap.get("why_gap") or ""]).casefold()
            if q in haystack:
                gaps.append(gap)
        topics = []
        for topic in db.list_topics(conn, batch_id):
            haystack = " ".join([
                topic.get("title") or "", topic.get("research_question") or "",
                topic.get("method_clues") or "", topic.get("data_clues") or "",
            ]).casefold()
            if q in haystack:
                topics.append(topic)
        evidence = []
        for ev in db.list_evidence(conn, batch_id):
            haystack = " ".join([
                ev.get("value") or "", ev.get("quote") or "", ev.get("paper_title") or "",
                ev.get("filename") or "",
            ]).casefold()
            if q in haystack:
                evidence.append(ev)
        return {
            "query": query,
            "gaps": gaps[:50],
            "topics": topics[:50],
            "evidence": evidence[:50],
            "counts": {"gaps": len(gaps), "topics": len(topics), "evidence": len(evidence)},
        }
    finally:
        db.close_quietly(conn)


# ---------------------------------------------------------------------------
# 演示批次
# ---------------------------------------------------------------------------

def _demo_page_text(paper, page_index, quotes):
    lines = [
        "（演示页：内置示例文本，不解析用户 PDF）",
        "%s（%s，%s）" % (paper.get("title") or "", paper.get("authors") or "", paper.get("year") or ""),
        "第 %d 页" % page_index,
    ]
    if quotes:
        lines.append("本页相关原文摘录：")
        lines.extend(quotes)
    else:
        lines.append("本页为演示占位文本，用于展示原文页定位；本页未包含待核验引文。")
    lines.append("本文围绕人工智能、技术变革与劳动力市场的关系展开分析，以下为演示用背景段落。")
    lines.append("……（其余正文为演示占位，不读取任何用户文件）……")
    return "\n\n".join(lines)


def load_demo_batch(batch_id):
    conn = db.connect()
    try:
        batch = db.get_batch(conn, batch_id)
        if not batch:
            raise PipelineError("BAD_STATE", "演示批次不存在。", 404)
        try:
            with open(DEMO_DATA_PATH, "r", encoding="utf-8") as handle:
                demo = json.load(handle)
        except (OSError, ValueError) as exc:
            raise PipelineError("DEMO_DATA_MISSING", "演示数据不可用：%s" % exc, 500)
        records = demo.get("papers") or []
        if not records:
            raise PipelineError("DEMO_DATA_MISSING", "演示数据为空。", 500)
        pid_map = {record.get("ref") or record.get("id"): db.new_id("p") for record in records}
        paper_by_ref = {record.get("ref") or record.get("id"): record for record in records}
        success_papers = []
        duplicate_count = 0
        failed_count = 0
        for record in records:
            ref = record.get("ref") or record.get("id")
            status = record.get("status") or "success"
            kept_ref = record.get("duplicate_of")
            duplicate_of = pid_map.get(kept_ref) or ""
            error = record.get("error") or ""
            if status == "duplicate":
                duplicate_count += 1
                kept = paper_by_ref.get(kept_ref) or {}
                error = error or ("重复于：%s" % (kept.get("title") or kept_ref or "另一文献"))
            if status == "failed":
                failed_count += 1
            title = record.get("title") or record.get("filename") or ref
            conn.execute(
                "INSERT INTO papers (id, batch_id, filename, original_name, title, authors, year, language, "
                "page_count, analyzed_pages, parse_status, error, duplicate_of, size_bytes, doi, file_path, "
                "mtime, text_chars) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    pid_map[ref], batch_id, record.get("filename") or title,
                    record.get("filename") or title, title,
                    record.get("authors") or "", record.get("year"),
                    record.get("language") or "中文",
                    int(record.get("page_count") or 0), 0, status, error, duplicate_of,
                    int(record.get("size_bytes") or 0), record.get("doi") or "", "",
                    0.0, 0,
                ),
            )
            if status == "success":
                success_papers.append((record, pid_map[ref]))
        conn.commit()
        evidence_by_ref = {}
        themes_map = {}
        for record, paper_id in success_papers:
            themes_map.setdefault(record.get("theme") or "其他", []).append(paper_id)
            fields = record.get("fields") or {}
            pages = {}
            for field in FIELD_KEYS:
                data = fields.get(field)
                if not isinstance(data, dict):
                    continue
                try:
                    page_index = int(data.get("page") or 1)
                except (TypeError, ValueError):
                    page_index = 1
                page_index = max(1, page_index)
                pages.setdefault(page_index, [])
                if data.get("verified", True) and (data.get("quote") or "").strip():
                    pages[page_index].append((data.get("quote") or "").strip())
            page_count = int(record.get("page_count") or (max(pages) if pages else 0) or 1)
            page_count = max(page_count, max(pages) if pages else 0, 1)
            conn.execute(
                "UPDATE papers SET page_count=? WHERE id=?",
                (page_count, paper_id),
            )
            db_pages = []
            for page_index in sorted(pages):
                text = _demo_page_text(record, page_index, pages[page_index])
                db_pages.append({"page_index": page_index, "text": text, "printed_page": ""})
                conn.execute(
                    "INSERT OR REPLACE INTO pages (paper_id, page_index, text, printed_page) VALUES (?,?,?,?)",
                    (paper_id, page_index, text, ""),
                )
            analyzed_pages = len(db_pages)
            conn.execute(
                "UPDATE papers SET analyzed_pages=? WHERE id=?",
                (analyzed_pages, paper_id),
            )
            conn.commit()
            for field in FIELD_KEYS:
                data = fields.get(field)
                if not isinstance(data, dict):
                    continue
                quote = (data.get("quote") or "").strip()
                if not quote:
                    continue
                try:
                    claimed_page = int(data.get("page") or 1)
                except (TypeError, ValueError):
                    claimed_page = 1
                verification = verify_quote(db_pages, quote, claimed_page)
                allow_verified = data.get("verified", True) is not False
                status = "verified" if (allow_verified and verification["verified"]) else "unverified"
                value = (data.get("value") or "").strip() or quote
                paragraph = data.get("paragraph")
                if verification["verified"]:
                    paragraph = verification.get("paragraph") or paragraph
                evidence_id = db.new_id("e")
                evidence_by_ref[(record.get("ref") or record.get("id"), field)] = evidence_id
                conn.execute(
                    "INSERT INTO evidence (id, batch_id, paper_id, field, value, quote, page_index, page_end, "
                    "printed_page, paragraph_index, verification_status, edited, edit_history, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        evidence_id, batch_id, paper_id, field, value, quote, claimed_page,
                        verification.get("page_end") or claimed_page, "",
                        paragraph, status, 0, "[]", db.utcnow(),
                    ),
                )
            conn.commit()
        for theme_name, paper_ids in themes_map.items():
            conn.execute(
                "INSERT INTO themes (id, batch_id, name, paper_ids) VALUES (?,?,?,?)",
                (db.new_id("t"), batch_id, theme_name, json.dumps(paper_ids, ensure_ascii=False)),
            )
        evidence_verified = {}
        for (ref, field), eid in evidence_by_ref.items():
            row = db.get_evidence(conn, eid)
            evidence_verified[eid] = bool(row and row.get("verification_status") == "verified")
        for order, gap in enumerate(demo.get("gaps") or []):
            paper_ids = [pid_map[ref] for ref in gap.get("paper_refs") or [] if ref in pid_map]
            evidence_ids = [
                evidence_by_ref.get((ref, field))
                for ref, field in (gap.get("evidence_refs") or [])
                if evidence_by_ref.get((ref, field))
            ]
            if not paper_ids or not evidence_ids:
                continue
            if gap.get("type") == "conflict":
                conflict_papers = set()
                for eid in evidence_ids:
                    ev = db.get_evidence(conn, eid)
                    if ev:
                        conflict_papers.add(ev["paper_id"])
                if len(conflict_papers) < 2:
                    continue
            sufficiency = gap.get("sufficiency") or "sufficient"
            if not any(evidence_verified.get(eid) for eid in evidence_ids):
                sufficiency = "insufficient"
            conn.execute(
                "INSERT INTO gaps (id, batch_id, type, title, description, paper_ids, evidence_ids, "
                "why_gap, novelty_risk, sufficiency, status, sort_order, topic_template, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    db.new_id("g"), batch_id, gap.get("type"), gap.get("title") or "",
                    gap.get("description") or "", json.dumps(paper_ids, ensure_ascii=False),
                    json.dumps(evidence_ids, ensure_ascii=False), gap.get("why_gap") or "",
                    gap.get("novelty_risk") or "uncertain", sufficiency, "pending", order,
                    json.dumps(gap.get("topic") or {}, ensure_ascii=False), db.utcnow(),
                ),
            )
        conn.commit()
        coverage = db.coverage_for_papers(db.list_papers(conn, batch_id))
        total = len(records)
        db.update_batch(
            conn, batch_id,
            status="ready", stage="演示批次就绪", progress=100, current_file="",
            uploaded=total, valid=total, unique_count=coverage["unique"],
            analyzed=coverage["analyzed"], failed=failed_count, duplicate=duplicate_count,
            error="", warning="演示数据：32 条内置示例，不解析正文、不调用模型；缺口新颖性仅相对于本批示例文献。",
            demo=1, llm_mode="demo", llm_model="内置示例数据",
            prompt_tokens=0, completion_tokens=0, llm_calls=0, cost_cny=0,
            cost_limit_cny=llm.get_cost_config()["budget_cny"], cost_limit_hit=0,
        )
        return db.get_batch(conn, batch_id)
    finally:
        db.close_quietly(conn)
