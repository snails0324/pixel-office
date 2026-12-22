# 三方像素辦公室 · Pixel Office

把 **Claude Code、Codex（ChatGPT）、Gemini（Antigravity）** 和你本機的 **Ollama** 模型變成一間像素風辦公室：
每個模型是一個小人，正在工作、思考、閒聊或休息，一眼就看得到；還能在對話框裡讓它們**依額度與強項分工合作**，或**互相辯論**。

| 完整頁 | 浮動迷你視窗（置頂） |
|---|---|
| ![完整頁](docs/images/full.png) | ![迷你視窗](docs/images/mini.png) |

*(截圖為示範模式的假資料)*

## 功能

- **即時狀態**：讀各家 CLI 自己的紀錄檔（唯讀），顯示誰在工作、在做什麼、剛完成什麼。
- **剩餘額度**：Claude / Codex 的 5 小時與每週用量、Gemini 的剩餘比例，卡片上直接顯示可用度。
- **多模型對話框**：一則訊息交給 Claude Code 當指揮，強制至少一個其他模型真的參與；
  「合作」依強項 × 額度分工，「對抗」讓各家獨立作答後互相挑錯，最後附裁決表。可一鍵用 Claude Code 終端機接續該對話。
- **本地模型**：在 ⚙ 裡把 Ollama 模型加成同事（最多 3 位），可以直接派任務；只有被選的本地模型才參與分工。
- **預設模型切換**：改 Codex / Claude Code 的預設模型（寫入前自動備份、驗證格式）。
- **浮動迷你視窗**：Windows 上是置頂小視窗；閒聊、完成提醒（🔔，預設關）、明暗主題、示範模式。
- **只用訂閱登入**：不需要也不會使用任何 API key。

## 需求

| 項目 | 必要？ | 說明 |
|---|---|---|
| Python 3.11+ | 必要 | 只用標準函式庫，**不需要 pip install** |
| Edge / Chrome / Chromium | 建議 | 開成小視窗；沒有的話用預設瀏覽器 |
| [Claude Code](https://claude.com/claude-code) | 對話框必要 | `npm install -g @anthropic-ai/claude-code`，執行 `claude` 登入 |
| [Codex CLI](https://github.com/openai/codex) | 選用 | `npm install -g @openai/codex`，`codex login`（ChatGPT 帳號） |
| Google Antigravity（`agy` 指令） | 選用 | 安裝並登入後 `agy` 要能在終端機執行 |
| [Ollama](https://ollama.com) | 選用 | 本地免費模型，例如 `ollama pull qwen3:8b` |

裝了幾個就顯示幾個；沒裝的模型只是不參與，不會壞掉。

## 快速開始

```bash
git clone https://github.com/snails0324/pixel-office.git
```

```bash
cd pixel-office
```

```bash
python install.py
```

`install.py` 會檢查環境（缺什麼、怎麼裝都會列出來）、建立個人設定檔、詢問要不要安裝 orchestration skill 和桌面捷徑。
只想檢查、不寫任何檔案：`python install.py --check`。

然後啟動：

- **Windows**：雙擊 `start.bat`（或桌面的「像素辦公室」捷徑）→ 右下角出現置頂的迷你辦公室。
- **macOS / Linux**：`./start.sh`（不支援置頂）。
- **只要網頁**：`python app/office_server.py`，再開 <http://127.0.0.1:8765>。

沒有任何模型 CLI 也可以先看看：開 <http://127.0.0.1:8765/?demo=1>，或在頁面上按「示範模式」。

### 只有部分帳號？

不需要三家都有。登入要本人在瀏覽器完成，程式不會代登；`install.py` 偵測到「已安裝但沒登入」時會問你要不要現在登入，答應就幫你開登入頁。

| 你有的 | 能用的功能 |
|---|---|
| 只有 Claude（Pro / Max） | 像素畫面、額度、對話框（搭配本地 Ollama 模型當第二位成員） |
| Claude + ChatGPT（Plus / Pro） | 再加上 Codex 寫程式、產圖、第二意見 |
| Claude + Google 帳號 | 再加上 Gemini 研究、即時資料、長文件 |
| 沒有 Claude | 像素畫面、額度、本地模型派工都能用；對話框需要 Claude Code 當指揮，無法使用 |
| 什麼都沒有 | `?demo=1` 示範模式 |

對話框打開時會檢查每一家：沒安裝或沒登入的模型會變灰、不能勾選，並顯示要執行的指令（例如 `codex login`）；
登入完按「重新檢查」就能用。各家登入指令：`claude auth login`、`codex login`、`agy login`。

### 第一次上手

1. 迷你視窗左上「🌐 完整頁」打開大畫面；點小人看它的詳細狀態。
2. 「📊 額度」看各家剩多少。
3. 「💬 多模型對話」：勾選要參與的模型、選「合作」或「對抗」、輸入需求。過程中每個工具呼叫都會列出來；
   按「🖥 Claude Code」可以在終端機裡接續同一段對話。
4. 「⚙」：新增本地 Ollama 同事、切換 Codex / Claude 的預設模型。

## 設定

個人設定放在 `~/.claude/orchestration/office_config.json`（`install.py` 會建立；範本 [config/office_config.example.json](config/office_config.example.json)）：

```json
{
  "local_agents": [],
  "models": { "codex": "", "gemini": "" },
  "workspace": "",
  "claude_usage_probe_minutes": 10,
  "codex_usage_probe_minutes": 10
}
```

| 欄位 | 說明 |
|---|---|
| `local_agents` | 在 ⚙ 裡新增的本地同事，通常不用手改 |
| `models.codex` | 對話框派工給 Codex 時用的模型；空白 = 用 `~/.codex/config.toml` 的預設 |
| `models.gemini` | 派工給 Gemini（`agy --model`）的模型；空白 = 用 agy 自己的預設 |
| `workspace` | 對話框的工作資料夾；空白 = `~/PixelOffice/workspace` |
| `auto_shutdown_minutes` | 迷你視窗關掉後，沒有任何辦公室頁面多久就自動關伺服器（預設 0 = 不關，一直執行；Edge 會讓背景分頁睡眠，設太短會誤關） |
| `disabled_models` | 停用的雲端模型，例如 `["codex"]`：辦公室不再讀它（狀態、額度、登入），對話框與 orchestration 也不派工作給它。在 ⚙ 模型設定按「停用 / 重新啟用」即可 |
| `codex_usage_probe_minutes` | 多久即時讀一次 Codex 用量（預設 10 分鐘；走 `codex app-server` 查詢，不呼叫模型、不花額度；最長 180 分鐘，0 = 關閉） |
| `claude_usage_probe_minutes` | 多久即時讀一次 Claude 用量（預設 10 分鐘，每次約 1k token、用 haiku；0 = 關閉，只用 Claude Code 自己的舊快取） |

環境變數：`OFFICE_PORT`（預設 8765）、`OFFICE_CONFIG`（設定檔位置）、`OLLAMA_HOST`、`OFFICE_HOME`（測試用的假家目錄）。

浮動視窗參數：`start.bat --corner tl --opacity 0.9 --no-top --port 8766`（`python app/float_office.py --help` 看全部）。

## 安全與隱私

- 伺服器**只綁 127.0.0.1**，並檢查 Host / Origin 標頭，其他網頁無法呼叫它。
- 讀取各 CLI 的紀錄檔都是唯讀；只有你按下「切換預設模型」時才會改 `~/.codex/config.toml` 或 `~/.claude/settings.json`，且一律先備份。
- 對話框會把你的訊息與 brief 交給你選的雲端模型（Anthropic / OpenAI / Google）。不要貼機密；對話框一定經過 Claude；資料不能出本機時，改用本地同事卡片直接派任務給 Ollama。
- 不使用 API key；如果環境裡有 `OPENAI_API_KEY` 等變數，`install.py` 會提醒你。

## 專案結構

```
app/
  office_server.py    本機 HTTP 伺服器：讀狀態、額度、本地任務、設定 API
  accounts.py         各家 CLI 安裝 / 登入狀態檢查
  chat_bridge.py      對話框 ↔ Claude Code 無頭模式（claude -p --output-format stream-json）
  float_office.py     浮動視窗啟動器（Windows 置頂；macOS/Linux 一般視窗）
  pixel_office.html   前端：320×200 像素場景 + 面板，單一檔案、無外部相依
orchestration/        Claude Code skill：多模型分工規則 + roster.py / local.py / ledger.py
config/               設定範本
tests/                unittest（python -m unittest discover -s tests）
docs/                 架構說明、開發會議紀錄、截圖
install.py            安裝與健檢
start.bat / start.sh  啟動
```

更多細節見 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。這個版本的許多改進來自三個模型輪流提案、投票的開發會議，完整過程在 [docs/會議紀錄.md](docs/會議紀錄.md)。

## 開發

```bash
python -m unittest discover -s tests
```

測試用 `OFFICE_HOME` 指向暫存的假家目錄，不會讀寫你真正的設定。

## 疑難排解

| 狀況 | 處理 |
|---|---|
| 連接埠被占用 | `start.bat --port 8766`，或先關掉舊的辦公室 |
| 對話框顯示「找不到 claude 指令」 | 安裝 Claude Code，並確認終端機能執行 `claude` |
| 對話框裡某個模型是灰的 | 滑鼠移上去看原因；依提示安裝或登入後按「重新檢查」 |
| Codex / Gemini 一直是閒置 | 確認 `codex login status`、`agy` 可以執行；它們要真的跑過才有紀錄 |
| 本地模型加不進去 | 先開 Ollama，並至少 `ollama pull` 一個聊天模型 |
| 關掉迷你視窗後伺服器還在 | 完整頁或對話還在使用時會繼續跑；都沒在用約 1 分鐘後自動結束 |

---

## English (short)

Pixel Office turns Claude Code, Codex (ChatGPT sign-in), Gemini (Antigravity `agy`) and local Ollama models into a
pixel-art office: live status, remaining quota, and a chat box that makes Claude Code orchestrate the other models
(cooperative or debate mode). Subscription sign-ins only — no API keys.

Requirements: Python 3.11+ (stdlib only). Optional: Claude Code, Codex CLI, `agy`, Ollama, a Chromium browser.

```bash
git clone https://github.com/snails0324/pixel-office.git && cd pixel-office && python install.py
```

Start with `start.bat` (Windows, always-on-top mini window) or `./start.sh` (macOS/Linux), or run
`python app/office_server.py` and open <http://127.0.0.1:8765> (`?demo=1` for demo data). The UI is in Traditional Chinese.

License: MIT.
