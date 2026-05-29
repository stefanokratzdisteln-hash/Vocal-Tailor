"""
背单词助手 MVP — FastAPI 后端 (v3)
=================================
设计转向: 释义以"用户自带"为主, 词典只做音标兜底 (查不到不影响使用)。
数据流: 导入(md/txt/xlsx/docx) -> 灵活解析(单词+释义) -> 补音标 -> 卡片
音频:  /audio  有道真人发音(多源)优先 -> 失败降级 edge-tts 合成 -> 磁盘缓存
"""
import io
import re
import sqlite3
import asyncio
import urllib.request
from pathlib import Path

from fastapi import FastAPI, UploadFile, File
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="背单词助手 MVP")
BASE = Path(__file__).parent
CACHE = BASE / "cache"
CACHE.mkdir(exist_ok=True)
DB = BASE / "ecdict.db"

# ---------------------------------------------------------------------------
# 词典层 —— 优先查 ECDICT (77 万词); 没建库时降级到内置 mini 词典(够跑 demo)。
# 释义仍以"用户自带"为主, 词典只在用户没给释义时兜底。
# ---------------------------------------------------------------------------
MINI_DICT = {
    "ephemeral":  {"phonetic": "ɪˈfemərəl",  "pos": "adj.", "trans": "短暂的；转瞬即逝的"},
    "ubiquitous": {"phonetic": "juːˈbɪkwɪtəs","pos": "adj.", "trans": "无处不在的"},
    "meticulous": {"phonetic": "məˈtɪkjələs", "pos": "adj.", "trans": "一丝不苟的"},
    "resilient":  {"phonetic": "rɪˈzɪliənt",  "pos": "adj.", "trans": "有韧性的"},
    "candid":     {"phonetic": "ˈkændɪd",     "pos": "adj.", "trans": "坦率的"},
}

# 进程内复用一个只读连接 (check_same_thread=False 供 FastAPI 多线程查询)
_con = None
if DB.exists():
    _con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, check_same_thread=False)

# ---------------------------------------------------------------------------
# 收藏库 —— 可写 SQLite (favorites.db), 存用户在卡片右上角点星收藏的词。
# 与只读的 ecdict.db 分开: 一个查词典, 一个存用户数据, 职责清晰。
# 收藏的卡片信息整张存下来(word/trans/phonetic/pos/formula), 这样 /favorites
# 页面无需再查任何词库即可直接渲染, 也不怕原词库文件丢失。
# ---------------------------------------------------------------------------
FAV_DB = BASE / "favorites.db"
_fav = sqlite3.connect(FAV_DB, check_same_thread=False)
_fav.execute("""
    CREATE TABLE IF NOT EXISTS favorites (
        word      TEXT PRIMARY KEY,   -- 小写键, 同词只收一次
        display   TEXT,               -- 原始大小写的展示词
        trans     TEXT,
        phonetic  TEXT,
        pos       TEXT,
        formula   TEXT,
        added_at  INTEGER             -- Unix 时间戳, 收藏夹按此倒序(新的在前)
    )
""")
_fav.commit()

# ---------------------------------------------------------------------------
# 词库本 —— 多本制。每导入一个词库存一条(自增 id), 支持历史单词本列表/切换/删除。
# 另用 settings 表存"当前在学哪一本"的指针, 主页加载时恢复到它。
# 兼容: 仍保留 /session/* 接口, 内部映射到"当前本", 前端无需大改。
# ---------------------------------------------------------------------------
_fav.execute("""
    CREATE TABLE IF NOT EXISTS decks (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        name       TEXT,                -- 词库名(导入的文件名)
        cards      TEXT,                -- 整本词库的 JSON
        idx        INTEGER,             -- 学到第几张(0 基)
        created_at INTEGER,             -- 首次导入时间
        updated_at INTEGER              -- 最近学习时间(历史列表按此倒序)
    )
""")
_fav.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
""")
_fav.commit()


def _current_deck_id():
    row = _fav.execute("SELECT value FROM settings WHERE key='current_deck'").fetchone()
    return int(row[0]) if row and row[0] else None


def _set_current_deck(did):
    _fav.execute(
        "INSERT INTO settings (key, value) VALUES ('current_deck', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(did) if did is not None else "",),
    )
    _fav.commit()


def _clean_trans(raw: str) -> str:
    """精简 ECDICT 释义供背单词显示。
    原始如 'n. 水, 雨水, 海水, 水位, 水面\\n[化] 水' -> 'n. 水, 雨水'
    规则: 只取第一行(去掉 [化][医][计] 等附注行); 多义项最多留前2个。
    """
    if not raw:
        return ""
    # 取第一行非附注内容
    lines = [ln.strip() for ln in raw.split("\n") if ln.strip()]
    main = ""
    for ln in lines:
        if not ln.startswith("["):       # 跳过 [化]/[医]/[计] 等
            main = ln
            break
    if not main:
        main = lines[0] if lines else raw
    # 拆词性前缀(n./adj./vt. 等)
    m = re.match(r"^([a-z]+\.)\s*(.*)$", main)
    pos_prefix, body = (m.group(1) + " ", m.group(2)) if m else ("", main)
    # 多义项(中文逗号分隔)最多留前2个
    senses = re.split(r"[,，]", body)
    body = "，".join(s.strip() for s in senses[:2] if s.strip())
    return (pos_prefix + body).strip()


def dict_lookup(word: str) -> dict:
    """查音标/词性/释义。优先 ECDICT 库, 没库则查 mini 词典。"""
    w = word.strip().lower()
    if _con is not None:
        row = _con.execute(
            "SELECT phonetic, translation, pos FROM ecdict WHERE word=?", (w,)
        ).fetchone()
        if row:
            return {"phonetic": row[0] or "", "trans": _clean_trans(row[1] or ""), "pos": row[2] or ""}
        return {}
    return MINI_DICT.get(w, {})


# ---------------------------------------------------------------------------
# 解析层 —— 灵活拆分 "单词 + 释义"
# ---------------------------------------------------------------------------
# 分隔符: = : | 制表符 中/英文逗号 多个空格。也支持"英文后紧跟中文"。
_SEP = re.compile(r"\s*[=:：|，,\t]\s*|\s{2,}")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD_HEAD = re.compile(r"^[A-Za-z][A-Za-z\s\-'.]*")


def split_line(line: str):
    """把一行拆成 (word, trans)。解析不出单词则返回 None。

    规则(按优先级):
      1) 命中显式分隔符 -> 左边是词, 右边是释义
      2) 否则在第一个中文字符处切开 -> 'hydrogen氢气' / 'hydrogen 氢气'
      3) 否则整行当作单词, 无释义
    """
    line = line.strip()
    if not line or line.startswith("#"):
        return None

    # 1) 显式分隔符
    m = _SEP.search(line)
    if m and _WORD_HEAD.match(line[:m.start()]):
        word = line[:m.start()].strip()
        trans = line[m.end():].strip()
        if word:
            return word, trans

    # 2) 英文 + 中文 (中间可有空格也可没有)
    cjk = _CJK.search(line)
    if cjk and _WORD_HEAD.match(line[:cjk.start()]):
        word = line[:cjk.start()].strip()
        trans = line[cjk.start():].strip()
        if word:
            return word, trans

    # 3) 纯单词(可能带空格的词组), 取行首英文片段
    wm = _WORD_HEAD.match(line)
    if wm:
        word = wm.group().strip()
        if word:
            return word, ""
    return None


def parse_text(text: str):
    """解析纯文本/markdown。优先识别 Markdown 表格, 否则逐行解析。"""
    # 1) 先试 Markdown 表格(| 分隔, 含表头)
    table = _parse_md_table(text)
    if table:
        return table

    # 2) 逐行通用解析
    # 去 markdown 列表符号/加粗/反引号
    text = re.sub(r"^[\s\-\*\+]+", "", text, flags=re.MULTILINE)
    text = text.replace("**", "").replace("`", "")
    out = []
    for line in text.splitlines():
        # 跳过 Markdown 表格残留行(| 开头)和分隔行
        if line.strip().startswith("|"):
            continue
        r = split_line(line)
        if r:
            out.append(r)
    return out


def _find_col(header, *keywords):
    """在表头里按关键词【优先级】找列号: 先用第1个关键词扫所有列, 命中即返回;
    没有再用第2个... 这样更specific的关键词(如'化合物中文')先于泛词('中文')。
    找不到返回 -1。"""
    hl = [(h or "").lower() for h in header]
    for k in keywords:
        for i, h in enumerate(hl):
            if k in h:
                return i
    return -1


def parse_xlsx(data: bytes):
    """xlsx 智能解析:
    - 若首行是表头(含 name/symbol/compound/formula 等), 按列名映射:
        英文名列 -> 元素名卡; 化合物名列 -> 化合物卡; 化学式列 -> 进释义
      每个元素名会重复多行, 靠上层去重只留一张。
    - 否则退回通用: A列单词 B列释义。
    """
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []

    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    is_table = _looks_like_header(header)

    out = []
    if is_table:
        # 按列名定位(列序可变也能认)
        c_eng = _find_col(header, "english name", "name")
        c_sym = _find_col(header, "symbol")
        c_comp = _find_col(header, "compound")
        c_formula = _find_col(header, "formula", "chemical")
        # name 可能同时匹配 compound name, 修正: english name 优先, compound 单独认
        if c_eng == c_comp and c_comp != -1:
            c_eng = _find_col(header, "english")

        def cell(row, i):
            if i < 0 or i >= len(row) or row[i] is None:
                return ""
            return str(row[i]).strip()

        for row in rows[1:]:
            if not row:
                continue
            eng = cell(row, c_eng)
            sym = cell(row, c_sym)
            comp = cell(row, c_comp)
            formula = cell(row, c_formula)
            # 元素英文名 -> 一张卡(释义放符号, 中文待 ECDICT 补); 重复行靠去重处理
            if eng and re.match(r"^[A-Za-z]", eng):
                out.append((eng, sym))
            # 化合物名 -> 一张卡(化学式进释义)
            if comp and re.match(r"^[A-Za-z]", comp):
                out.append((comp, formula))
        return out

    # —— 非化学表: 通用 A列词 / B列释义 ——
    for row in rows:
        if not row or not row[0] or not isinstance(row[0], str):
            continue
        a = row[0].strip()
        if not re.match(r"^[A-Za-z]", a):
            continue
        b = (row[1].strip() if len(row) > 1 and isinstance(row[1], str) else "")
        if b:
            out.append((a, b))
        else:
            r = split_line(a)
            if r:
                out.append(r)
    return out


def _split_compounds(text: str):
    """从化合物列拆出多个 (英文名, 化学式)。
    输入如: 'Water (H₂O), Ammonia (NH₃), Beryllium Hydroxide (Be(OH)₂)'
    输出: [('Water','H₂O'), ('Ammonia','NH₃'), ('Beryllium Hydroxide','Be(OH)₂')]
    没有 '名称(化学式)' 结构的整句描述(如 'Helium is a noble gas...') 返回 []。
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        # 跳过项与项之间的分隔符和空白 (, ， ; ； 及空格)
        while i < n and text[i] in " \t,，;；、":
            i += 1
        # 找一段英文名称 + 紧跟的 '('
        m = re.match(r"([A-Za-z][A-Za-z0-9\s\-']*?)\s*\(", text[i:])
        if not m:
            break
        name = m.group(1).strip()
        # 从 '(' 开始做括号配平, 提取完整化学式(支持嵌套括号)
        start = i + m.end() - 1          # 指向 '('
        depth, j = 0, start
        while j < n:
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        formula = text[start + 1:j].strip()
        if name and re.match(r"^[A-Za-z]", name):
            out.append((name, formula))
        i = j + 1                        # 跳过这一项, 继续
    return out


def _looks_like_header(cells):
    """判断是否表头行: 含常见列名关键词(中英文)。"""
    joined = " ".join(cells).lower()
    keys = (
        # 英文
        "symbol", "name", "compound", "element", "formula", "chemical", "english",
        # 中文
        "释义", "单词", "中文", "音标", "符号", "化学式", "化合物", "元素",
        "英文", "名称", "序数", "原子",
    )
    return any(k in joined for k in keys)


def _emit_from_columns(header, data_rows):
    """通用列映射: 从表头找出 英文词列 / 中文列 / 化学式列, 逐行产出卡片。
    核心规则: 必须能配出"英文单词", 否则该行丢弃。
    中文释义: 表内自带中文优先 + 化学式括注; 元素本身(无英文)不背。
    返回 [(word, extra)] , extra 是预拼好的释义(中文+化学式)或化学式。
    """
    # 找各列(关键词匹配, 中英文都认)
    c_eng = _find_col(header, "english name", "compound english", "英文名称", "英文")
    if c_eng < 0:
        c_eng = _find_col(header, "english")
    # 没有"英文名称"列时, 退而求其次找含 name 但非中文的列
    c_zh = _find_col(header, "化合物中文", "中文名称", "中文", "compound name")
    c_formula = _find_col(header, "化学式", "formula", "chemical")

    out = []
    for row in data_rows:
        cells = [str(c).strip() if c is not None else "" for c in row]

        def g(i):
            return cells[i] if 0 <= i < len(cells) else ""

        eng = g(c_eng)
        zh = g(c_zh)
        formula = g(c_formula)

        # 核心规则: 配不出英文单词就丢弃
        if not eng or not re.match(r"^[A-Za-z]", eng):
            continue

        # 释义: 自带中文 + 化学式括注; 没中文则只化学式
        if zh and formula:
            extra = f"{zh} ({formula})"
        elif zh:
            extra = zh
        elif formula:
            extra = formula
        else:
            extra = ""
        out.append((eng, extra))
    return out


def _parse_md_table(text: str):
    """识别并解析 Markdown 表格(| 分隔)。返回 [(word, extra)] 或 []。"""
    lines = text.splitlines()
    # 收集所有表格行(以 | 开头或含多个 |)
    table_lines = [ln for ln in lines if ln.strip().startswith("|") and ln.count("|") >= 2]
    if len(table_lines) < 2:
        return []

    def cells_of(ln):
        # 去掉首尾 | 再按 | 切
        parts = ln.strip().strip("|").split("|")
        return [p.strip() for p in parts]

    header = cells_of(table_lines[0])
    if not _looks_like_header(header):
        return []

    data_rows = []
    for ln in table_lines[1:]:
        c = cells_of(ln)
        # 跳过分隔行 |---|---|
        if all(set(x) <= set("-: ") for x in c):
            continue
        data_rows.append(c)

    return _emit_from_columns(header, data_rows)


def parse_docx(data: bytes):
    """docx 智能解析:
    - 段落(标题/说明) 一律略去, 不当单词
    - 表格: 跳过表头行; 数据行里
        * 第2列(英文名) -> 一个词, 释义暂空(后续 ECDICT 补)
        * 第3列(化合物) -> 拆成多个 '名称(化学式)', 每个名称一个词, 化学式进释义
      若表格结构不符合(不是3列化学表), 退回通用逐格解析。
    """
    import docx
    doc = docx.Document(io.BytesIO(data))
    out = []

    for table in doc.tables:
        rows = table.rows
        if not rows:
            continue
        # 判断是否"化学元素表"结构: >=3列 且 首行像表头
        first_cells = [c.text.strip() for c in rows[0].cells]
        is_chem = len(first_cells) >= 3 and _looks_like_header(first_cells)

        for ri, row in enumerate(rows):
            cells = [c.text.strip() for c in row.cells]
            if ri == 0 and _looks_like_header(cells):
                continue  # 跳过列名行

            if is_chem and len(cells) >= 3:
                eng = cells[1].strip()         # 第2列: 元素英文名
                comp = cells[2].strip()        # 第3列: 化合物
                sym = cells[0].strip()         # 第1列: 元素符号(进释义)
                # 元素名本身做一张卡, 释义先放符号, 中文待 ECDICT 补
                if eng and re.match(r"^[A-Za-z]", eng):
                    out.append((eng, sym))     # 如 ('Hydrogen','H')
                # 化合物列拆多词
                for name, formula in _split_compounds(comp):
                    out.append((name, formula))  # 如 ('Water','H₂O')
            else:
                # 非化学表: 通用处理(两列=词|释义, 否则逐格 split)
                if len(cells) >= 2 and re.match(r"^[A-Za-z]", cells[0]) and cells[1]:
                    out.append((cells[0], cells[1]))
                else:
                    for cell in cells:
                        r = split_line(cell)
                        if r:
                            out.append(r)
    return out


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@app.post("/import")
async def import_words(file: UploadFile = File(...)):
    raw = await file.read()
    name = (file.filename or "").lower()

    if name.endswith(".xlsx"):
        pairs = parse_xlsx(raw)
    elif name.endswith(".docx"):
        pairs = parse_docx(raw)
    else:  # .txt / .md / 其它纯文本
        pairs = parse_text(raw.decode("utf-8", errors="ignore"))

    # 去重保序; 同词后出现的释义不覆盖先出现的
    seen, cards = set(), []
    for word, extra in pairs:
        k = word.lower()
        if k in seen:
            continue
        seen.add(k)

        extra = (extra or "").strip()
        has_cjk = bool(re.search(r"[\u4e00-\u9fff]", extra))
        # 从 extra 里抽出化学式(括号内, 或整体就是化学式)供前端/翻译用
        formula = ""
        if extra:
            mp = re.search(r"\(([^)]*[A-Za-z0-9][^)]*)\)", extra)
            if mp:
                formula = mp.group(1).strip()
            elif not has_cjk:
                formula = extra          # extra 整体就是化学式/符号

        if has_cjk:
            # 解析层已自带中文释义(如 md 的 '氧化钪 (Sc₂O₃)') -> 直接信任, 不查词典覆盖
            info = dict_lookup(word)     # 仍查音标
            cards.append({
                "word": word, "trans": extra,
                "phonetic": info.get("phonetic", ""), "pos": info.get("pos", ""),
                "formula": formula, "has_zh": True,
            })
        else:
            # extra 是化学式/符号/空 -> 用 ECDICT 中文兜底, 化学式作括注
            info = dict_lookup(word)
            zh = info.get("trans", "")
            if zh and extra:
                trans = f"{zh} ({extra})"     # 水 (H₂O)
            elif zh:
                trans = zh
            elif extra:
                trans = extra                 # 没中文 -> 化学式/符号兜底
            else:
                trans = ""
            cards.append({
                "word": word, "trans": trans,
                "phonetic": info.get("phonetic", ""), "pos": info.get("pos", ""),
                "formula": formula, "has_zh": bool(zh),
            })
    return JSONResponse({"count": len(cards), "cards": cards})


def _cache_path(word: str, accent: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", word.lower())
    return CACHE / f"{safe}_{accent}.mp3"


# 完整浏览器请求头, 降低被反爬拦截的概率
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0.0.0 Safari/537.36"),
    "Referer": "https://www.youdao.com/",
    "Accept": "*/*",
}

# edge-tts 语音: 英音 Sonia / 美音 Aria (都是高质量神经网络女声)
_TTS_VOICE = {"uk": "en-GB-SoniaNeural", "us": "en-US-AriaNeural"}


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers=_HEADERS)
    return urllib.request.urlopen(req, timeout=8).read()


def _youdao_sources(word: str, accent: str):
    """有道真人发音的候选 URL(按优先级)。任一成功即用。"""
    q = urllib.request.quote(word)
    t = "1" if accent == "uk" else "2"          # 有道: 1英 2美
    yield f"https://dict.youdao.com/dictvoice?audio={q}&type={t}"
    yield f"http://dict.youdao.com/dictvoice?audio={q}&type={t}"
    yield f"https://dict.youdao.com/dictvoice?type={t}&audio={q}"


def _try_youdao(word: str, accent: str):
    """试有道各源, 成功返回 mp3 bytes, 全失败返回 None。"""
    for url in _youdao_sources(word, accent):
        try:
            data = _fetch(url)
            if data and len(data) > 200:    # 太小八成是错误页
                return data
        except Exception:
            continue
    return None


async def _try_edge_tts(word: str, accent: str):
    """降级: 用 edge-tts 合成。成功返回 mp3 bytes, 失败返回 None。"""
    try:
        import edge_tts
        voice = _TTS_VOICE.get(accent, _TTS_VOICE["uk"])
        comm = edge_tts.Communicate(word, voice)
        buf = b""
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                buf += chunk["data"]
        return buf or None
    except Exception:
        return None


async def _get_audio(word: str, accent: str):
    """统一获取: 缓存 -> 有道真人音 -> edge-tts 合成。
    返回 (bytes, source)。source ∈ {cache, youdao, edge-tts, None}。"""
    cp = _cache_path(word, accent)
    if cp.exists() and cp.stat().st_size > 0:
        return cp.read_bytes(), "cache"

    # 1) 有道真人音优先 (阻塞 IO, 丢线程池避免卡住事件循环)
    data = await asyncio.to_thread(_try_youdao, word, accent)
    if data:
        cp.write_bytes(data)
        return data, "youdao"

    # 2) 降级 edge-tts 合成
    data = await _try_edge_tts(word, accent)
    if data:
        cp.write_bytes(data)
        return data, "edge-tts"

    return None, None


@app.get("/audio")
async def audio(word: str, accent: str = "uk"):
    """有道真人音优先, 失败降级 edge-tts 合成, 结果均缓存。"""
    data, source = await _get_audio(word, accent)
    if data:
        # 把音源放进响应头, 前端/调试可见(真人音还是合成)
        return StreamingResponse(
            io.BytesIO(data),
            media_type="audio/mpeg",
            headers={"X-Audio-Source": source},
        )
    return JSONResponse({"error": "有道与 edge-tts 均失败"}, status_code=502)


@app.get("/audio_test")
async def audio_test(word: str = "hello"):
    """诊断端点: 浏览器访问 /audio_test 查看有道各源 + edge-tts 是否可用。"""
    results = []
    for url in _youdao_sources(word, "uk"):
        try:
            data = _fetch(url)
            ok = bool(data and len(data) > 200)
            results.append({"source": "youdao", "url": url, "ok": ok, "bytes": len(data)})
        except Exception as e:
            results.append({"source": "youdao", "url": url, "ok": False, "error": str(e)})
    # 测 edge-tts
    tts = await _try_edge_tts(word, "uk")
    results.append({"source": "edge-tts", "ok": bool(tts), "bytes": len(tts) if tts else 0})
    return JSONResponse({"word": word, "sources": results})


@app.get("/translate")
def translate(word: str):
    """联网翻译(用户手动触发)。查有道翻译网页接口取中文。
    成功返回 {zh: '...'}; 失败返回 502。"""
    import json
    q = urllib.request.quote(word)
    # 有道翻译的轻量 suggest 接口, 返回 json
    url = f"https://dict.youdao.com/suggest?num=1&doctype=json&q={q}"
    try:
        data = _fetch(url)
        obj = json.loads(data.decode("utf-8", errors="ignore"))
        entries = obj.get("data", {}).get("entries", [])
        if entries:
            explain = entries[0].get("explain", "").strip()
            if explain:
                return JSONResponse({"word": word, "zh": _clean_trans(explain)})
        return JSONResponse({"word": word, "zh": ""}, status_code=502)
    except Exception as e:
        return JSONResponse({"word": word, "error": str(e)}, status_code=502)


# ---------------------------------------------------------------------------
# 收藏 API —— 点星收藏 / 取消 / 查询状态 / 拉全部
# 前端在卡片右上角点五角星 -> POST /favorite 存库; 再点 -> DELETE 取消。
# /favorites 页面 -> GET /favorites/list 读全部渲染集卡墙。
# ---------------------------------------------------------------------------
import time
from fastapi import Body


@app.post("/favorite")
def add_favorite(card: dict = Body(...)):
    """收藏一张卡。card 至少含 word, 其余字段(trans/phonetic/pos/formula)可选。
    整张卡存下来, 收藏夹页面无需再查词库。已存在则更新内容(释义可能后补了翻译)。"""
    word = (card.get("word") or "").strip()
    if not word:
        return JSONResponse({"error": "word 不能为空"}, status_code=400)
    key = word.lower()
    _fav.execute(
        """INSERT INTO favorites (word, display, trans, phonetic, pos, formula, added_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(word) DO UPDATE SET
             display=excluded.display, trans=excluded.trans,
             phonetic=excluded.phonetic, pos=excluded.pos, formula=excluded.formula""",
        (key, word, card.get("trans", ""), card.get("phonetic", ""),
         card.get("pos", ""), card.get("formula", ""), int(time.time())),
    )
    _fav.commit()
    return JSONResponse({"ok": True, "word": word, "favorited": True})


@app.delete("/favorite")
def remove_favorite(word: str):
    """取消收藏。"""
    _fav.execute("DELETE FROM favorites WHERE word=?", (word.strip().lower(),))
    _fav.commit()
    return JSONResponse({"ok": True, "word": word, "favorited": False})


@app.get("/favorite/status")
def favorite_status(word: str):
    """查单个词是否已收藏(渲染卡片时点亮星星用)。"""
    row = _fav.execute(
        "SELECT 1 FROM favorites WHERE word=?", (word.strip().lower(),)
    ).fetchone()
    return JSONResponse({"word": word, "favorited": bool(row)})


@app.get("/favorite/list")
def favorite_list():
    """拉全部收藏, 新收藏的在前(added_at 倒序), 供收藏夹页面渲染。"""
    rows = _fav.execute(
        """SELECT display, trans, phonetic, pos, formula
           FROM favorites ORDER BY added_at DESC"""
    ).fetchall()
    cards = [
        {"word": r[0], "trans": r[1], "phonetic": r[2], "pos": r[3],
         "formula": r[4], "has_zh": bool(re.search(r"[\u4e00-\u9fff]", r[1] or ""))}
        for r in rows
    ]
    return JSONResponse({"count": len(cards), "cards": cards})


@app.get("/favorites")
def favorites_page():
    """收藏夹页面(集卡墙)。同一服务下的独立网页, 侧边栏点击跳转到这里。"""
    return FileResponse(BASE / "static" / "favorites.html")


# ---------------------------------------------------------------------------
# 词库本 API —— 多本制。
#   /session/save  保存当前本(导入新本时新建; 已有当前本则更新进度)
#   /session/load  恢复当前本(主页加载时)
#   /session       清当前指针(点"新建单词本"回导入界面, 不删除历史)
#   /decks         历史列表 / 切换某本为当前 / 删除某本
# ---------------------------------------------------------------------------
import json as _json


def _deck_brief(row):
    """decks 行 -> 列表用的摘要(不含完整 cards, 省流量)。"""
    did, name, cards_json, idx, created, updated = row
    cards = _json.loads(cards_json or "[]")
    return {
        "id": did, "name": name, "total": len(cards),
        "idx": idx or 0, "created_at": created, "updated_at": updated,
    }


@app.post("/session/save")
def session_save(payload: dict = Body(...)):
    """保存当前词库+进度。
    - new=True 或当前无指针 -> 新建一本(导入新词库时)
    - 否则更新当前本的进度(翻页时)"""
    cards = payload.get("cards") or []
    name = payload.get("name") or "未命名词库"
    idx = int(payload.get("idx") or 0)
    new = bool(payload.get("new"))
    now = int(time.time())
    cards_json = _json.dumps(cards, ensure_ascii=False)

    did = _current_deck_id()
    if new or did is None:
        cur = _fav.execute(
            "INSERT INTO decks (name, cards, idx, created_at, updated_at) VALUES (?,?,?,?,?)",
            (name, cards_json, idx, now, now),
        )
        did = cur.lastrowid
        _set_current_deck(did)
    else:
        # 只更新进度(name/cards 不变, 避免翻页时反复写大 JSON 也可, 这里一并存简单)
        _fav.execute(
            "UPDATE decks SET idx=?, updated_at=? WHERE id=?",
            (idx, now, did),
        )
    _fav.commit()
    return JSONResponse({"ok": True, "deck_id": did})


@app.get("/session/load")
def session_load():
    """读当前本。没有则 has=False(显示导入界面)。"""
    did = _current_deck_id()
    if did is None:
        return JSONResponse({"has": False})
    row = _fav.execute(
        "SELECT name, cards, idx FROM decks WHERE id=?", (did,)
    ).fetchone()
    if not row:
        _set_current_deck(None)
        return JSONResponse({"has": False})
    return JSONResponse({
        "has": True, "deck_id": did, "name": row[0],
        "cards": _json.loads(row[1] or "[]"), "idx": row[2] or 0,
    })


@app.delete("/session")
def session_clear():
    """清当前指针(回导入界面)。不删历史本——它还在"历史单词本"里。"""
    _set_current_deck(None)
    return JSONResponse({"ok": True})


@app.get("/decks")
def decks_list():
    """历史单词本列表, 最近学习的在前。"""
    rows = _fav.execute(
        """SELECT id, name, cards, idx, created_at, updated_at
           FROM decks ORDER BY updated_at DESC"""
    ).fetchall()
    return JSONResponse({
        "current": _current_deck_id(),
        "decks": [_deck_brief(r) for r in rows],
    })


@app.post("/decks/switch")
def decks_switch(payload: dict = Body(...)):
    """切换到某本(设为当前)。前端随后调 /session/load 恢复。"""
    did = int(payload.get("id"))
    row = _fav.execute("SELECT id FROM decks WHERE id=?", (did,)).fetchone()
    if not row:
        return JSONResponse({"error": "词库本不存在"}, status_code=404)
    _set_current_deck(did)
    return JSONResponse({"ok": True, "deck_id": did})


@app.post("/decks/rename")
def decks_rename(payload: dict = Body(...)):
    """重命名某本词库。空名或全空格则拒绝。"""
    did = int(payload.get("id"))
    name = (payload.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "名称不能为空"}, status_code=400)
    row = _fav.execute("SELECT id FROM decks WHERE id=?", (did,)).fetchone()
    if not row:
        return JSONResponse({"error": "词库本不存在"}, status_code=404)
    _fav.execute("UPDATE decks SET name=? WHERE id=?", (name, did))
    _fav.commit()
    return JSONResponse({"ok": True, "id": did, "name": name})


@app.delete("/decks/{did}")
def decks_delete(did: int):
    """删除某本历史。若删的是当前本, 清空当前指针。"""
    _fav.execute("DELETE FROM decks WHERE id=?", (did,))
    if _current_deck_id() == did:
        _set_current_deck(None)
    _fav.commit()
    return JSONResponse({"ok": True})


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
