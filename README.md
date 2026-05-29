# Vocab Tailor

> Developed by Kratzdisteln

自定义词库的背单词助手。导入词库 → 显示释义 + 音标 → 卡片翻看 + 在线发音，
带收藏夹、历史单词本与学习进度持久化。

## 快速开始

```bash
# 1. 克隆并安装依赖
pip install -r requirements.txt

# 2. （可选但推荐）生成离线词典 ecdict.db —— 见下方「离线词典」一节
#    不生成也能跑：程序会自动降级到内置 5 词 demo 词典

# 3. 启动
uvicorn app:app --reload --port 8000
```

打开 http://127.0.0.1:8000

> 首次运行会在项目目录自动创建 `favorites.db`，用于存收藏、历史单词本和学习进度。
> 这是本地用户数据，已被 `.gitignore` 排除，不会进入仓库。

## 功能

- **灵活导入** —— `.txt` / `.md` / `.xlsx` / `.docx`，分隔符随意，详见下方词库格式。
- **卡片翻看** —— 正面单词 + 音标 + 发音，背面释义；空格翻面，← 上一个 / → 记住了。
- **在线发音** —— 有道真人音优先，失败自动降级 edge-tts 合成，结果磁盘缓存，英/美音可切。
- **收藏夹** —— 卡片右上角点五角星收藏；`/favorites` 页面以集卡墙展示，可取消收藏。
- **历史单词本** —— 每导入一本词库自动存档，可在侧边栏「历史单词本」里切换、重命名、删除；
  学习进度自动保存，下次打开恢复到上次那张卡。

## 词库格式（灵活，怎么写都认）

每行一个词，`单词 释义`，分隔符随意：

```
hydrogen 氢气          hydrogen = 氢气      hydrogen: 氢气
hydrogen | 氢气        hydrogen，氢气       hydrogen氢气（连写也行）
carbon dioxide 二氧化碳（带空格的词组也支持）
hydrogen              （只写单词，释义/音标自动从 ECDICT 补全）
```

- 释义**以你自己写的为主**；不写才用 ECDICT 词典兜底。
- 支持 `.txt` / `.md` / `.xlsx`（A列词 B列释义）/ `.docx`（段落或双列表格）。
- 注释行用 `#` 开头，会被跳过。

## 离线词典 ECDICT

`ecdict.db` 是 77 万词的离线词典（音标 + 释义 + 词性），给没带释义的词兜底。
因体积较大（约 60MB），**不随仓库分发**，需本地生成一次：

```bash
# 1. 下载词典 csv（约 63MB）
curl -L https://raw.githubusercontent.com/skywind3000/ECDICT/master/ecdict.csv -o ecdict.csv
# 2. 导入成 SQLite（跑一次，约 1 分钟）
python build_dict.py
# 3. 生成 ecdict.db 后，ecdict.csv 可删除
```

没有 `ecdict.db` 时程序自动降级到内置的 5 词 demo 词典，仍可正常运行——
只是「只写单词、不写释义」的词无法自动补全释义和音标。

词典数据来自 [skywind3000/ECDICT](https://github.com/skywind3000/ECDICT)（MIT / 见其仓库）。

## 发音（双音源 + 降级）

点喇叭发音，英/美音可切。音源策略：

1. **有道真人发音**（优先）—— 音质接近真人。
2. **edge-tts 合成**（降级）—— 有道失败时自动用微软神经网络语音合成，需联网一次。
3. **磁盘缓存** —— 两种音源的结果都存进 `cache/`，第二次本地秒开、断网也能播。

加速：渲染卡片时预取当前 + 下一张音频，翻页即播。

**诊断**：发音异常时，浏览器访问 `http://127.0.0.1:8000/audio_test?word=hello`
可查看有道各源和 edge-tts 的连通情况。

**关于音源合规**：有道 dictvoice 是非官方公开接口，自己学习用没问题；
若将来商业化 / 上架，建议全量改用 edge-tts（免费可商用）或正规授权音源，
避免版权风险。响应头 `X-Audio-Source` 会标明每次发音的实际来源。

## 架构（为后续演进设计）

前后端分离。后端纯 API（FastAPI），前端纯静态页。可直接演进到：
本地网页 → 部署上线 → Tauri 套壳桌面 → Capacitor 打包手机 App，核心一份不变。

```
app.py
├─ 词典层   dict_lookup()        查 ecdict.db（无库则降级 mini 词典）
├─ 解析层   split_line / parse_text / parse_xlsx / parse_docx
└─ API      /import  /audio  /favorite*  /session*  /decks*
build_dict.py                    一次性：ecdict.csv → ecdict.db
static/index.html                主页：导入 + 卡片学习 + 侧边栏 + 历史单词本
static/favorites.html            收藏夹集卡墙页面

favorites.db （运行时生成，不入库）
├─ favorites   收藏的词
├─ decks       历史单词本（每本词库 + 进度）
└─ settings    当前正在学的词库指针
```


