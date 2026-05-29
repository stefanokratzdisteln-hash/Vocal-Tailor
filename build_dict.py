"""
build_dict.py —— 一次性脚本：把 ECDICT 的 ecdict.csv 导入 SQLite
================================================================
用法:
  1. 从 https://github.com/skywind3000/ECDICT 下载 ecdict.csv，放到本目录
     (或直接: curl -L https://raw.githubusercontent.com/skywind3000/ECDICT/master/ecdict.csv -o ecdict.csv)
  2. python build_dict.py
  3. 生成 ecdict.db，之后 app.py 自动使用，本脚本和 csv 都可删除/移走

只取我们需要的 5 列(word/phonetic/translation/pos/frq)，流式插入，不吃内存。
"""
import csv
import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).parent
CSV = BASE / "ecdict.csv"
DB = BASE / "ecdict.db"

# csv 单字段可能很大(长释义)，放开限制
csv.field_size_limit(min(sys.maxsize, 2**31 - 1))


def build():
    if not CSV.exists():
        print(f"找不到 {CSV.name}。请先下载 ecdict.csv 放到本目录。")
        sys.exit(1)

    if DB.exists():
        DB.unlink()

    con = sqlite3.connect(DB)
    cur = con.cursor()
    # word 用小写键, 主键即索引, 查询 O(log n)
    cur.execute("""
        CREATE TABLE ecdict (
            word      TEXT PRIMARY KEY,
            phonetic  TEXT,
            translation TEXT,
            pos       TEXT,
            frq       INTEGER
        )
    """)

    n, batch = 0, []
    with open(CSV, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            w = (row.get("word") or "").strip()
            if not w:
                continue
            try:
                frq = int(row.get("frq") or 0)
            except ValueError:
                frq = 0
            # translation 里的 \n 是字面量, 转成真换行便于前端显示
            trans = (row.get("translation") or "").replace("\\n", "\n").strip()
            batch.append((
                w.lower(),
                (row.get("phonetic") or "").strip(),
                trans,
                (row.get("pos") or "").strip(),
                frq,
            ))
            if len(batch) >= 5000:
                cur.executemany(
                    "INSERT OR IGNORE INTO ecdict VALUES (?,?,?,?,?)", batch)
                n += len(batch)
                batch.clear()
                print(f"\r已导入 {n} 词...", end="", flush=True)
    if batch:
        cur.executemany(
            "INSERT OR IGNORE INTO ecdict VALUES (?,?,?,?,?)", batch)
        n += len(batch)

    con.commit()
    con.close()
    size_mb = DB.stat().st_size / 1024 / 1024
    print(f"\r完成：导入 {n} 词，生成 {DB.name}（{size_mb:.0f} MB）")


if __name__ == "__main__":
    build()
