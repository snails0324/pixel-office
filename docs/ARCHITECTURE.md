# 架構說明

```
┌──────────── 瀏覽器（Edge/Chrome app 視窗或一般分頁）────────────┐
│ pixel_office.html  像素場景 · 狀態卡 · 額度 · 對話框 · 設定        │
└───────────────┬──────────────────────────────────────────────┘
                │ fetch /api/*（輪詢，只連 127.0.0.1）
┌───────────────▼──────────────────────────────────────────────┐
│ office_server.py  ThreadingHTTPServer，Host/Origin 檢查         │
│  ├─ 狀態：讀 ~/.claude/projects、~/.codex/sessions、           │
│  │        ~/.gemini/antigravity-cli、ledger.jsonl（唯讀）       │
│  ├─ 額度：orchestration/scripts/roster.py（快取 10 秒）          │
│  ├─ 本地任務：Ollama HTTP 串流（127.0.0.1:11434）                │
│  ├─ 設定：office_config.json、切換預設模型（備份 + 驗證後原子寫入）│
│  └─ 對話：chat_bridge.py ──► claude -p --output-format stream-json│
│                                └─► codex exec / agy -p / local.py│
└──────────────────────────────────────────────────────────────┘
float_office.py：啟動（或沿用）伺服器 → 開 app 視窗 → Windows 上設為置頂 →
                 視窗關掉後，用 /api/lifecycle 確認沒人在用才關伺服器
```

## 元件

| 檔案 | 責任 |
|---|---|
| `app/office_server.py` | 所有 API；把各 CLI 的紀錄檔解析成「工作中 / 思考中 / 閒置 / 完成」狀態與人話描述。解析結果依檔案 stat 快取 |
| `app/chat_bridge.py` | 每則訊息啟動一個 `claude -p` 子程序，附加系統提示要求走多模型分工；以 `--resume` 延續對話；同時只跑一個 |
| `app/accounts.py` | 用 `claude auth status`、`codex login status`、`agy usage` 的結束碼判斷是否登入（不讀帳號資料）；伺服器與 install.py 共用 |
| `app/float_office.py` | 跨平台啟動器；Windows 用 Win32 API 置頂與透明度 |
| `app/pixel_office.html` | 單檔前端，Canvas 320×200、30fps 上限、背景離屏快取；`?mini=1` 迷你版、`?demo=1` 示範資料 |
| `orchestration/` | Claude Code skill：分工規則（SKILL.md）、`roster.py` 額度與強項、`local.py` 只准用已啟用的 Ollama 模型、`ledger.py` 帳本摘要 |
| `install.py` | 健檢、建立設定檔、安裝 skill、Windows 桌面捷徑 |

## API

| 方法 | 路徑 | 用途 |
|---|---|---|
| GET | `/` | 前端頁面 |
| GET | `/api/state?view=full\|mini` | 所有同事的狀態與最近完成紀錄 |
| GET | `/api/roster` | 各家額度、強項、分工建議 |
| GET | `/api/models` | 可選模型、目前預設、本地同事、Ollama 狀態 |
| GET | `/api/health` | 哪些 CLI 找得到、設定檔位置 |
| GET | `/api/accounts[?refresh=1]` | 各家 CLI 安裝 / 登入狀態（`ok` `missing` `logged_out` `unknown`，快取 60 秒） |
| GET | `/api/lifecycle` | 完整頁 / 對話 / 本地任務是否仍在使用（給啟動器判斷能否關伺服器） |
| POST | `/api/switch` | 切換 Codex / Claude 預設模型（先備份） |
| POST | `/api/local/add` `remove` `switch` | 管理本地同事 |
| POST | `/api/local/<id>/task` `stop` | 派任務 / 停止（stop 需帶 `task_id`） |
| GET | `/api/local/<id>/answer?task=` | 下載完整的本地回答 |
| POST | `/api/chat` | 開始多模型對話 `{message, mode: coop\|debate, models, session_id?}` |
| GET | `/api/chat/<id>?since=n` | 取得對話事件（增量） |
| POST | `/api/chat/<id>/stop` | 停止對話（連同子程序） |
| POST | `/api/chat/open-cli` | 在新終端機用 `claude --resume` 接續 |
| POST | `/api/open-full` | 迷你視窗要開完整頁（啟動器給 30 秒交接時間） |

所有 POST 需要同源的 `Origin`；所有請求的 `Host` 必須是 127.0.0.1 / localhost。

## 對話框如何強制多模型

1. 伺服器檢查勾選的模型（至少一個 Claude 以外的模型；本地模型必須已啟用；`app/accounts.py` 確認 Claude 與被選的雲端模型已安裝、未被確認為登出——無法確認時不擋）。
2. `chat_bridge` 把 `orchestration/scripts/*.py` 複製到工作資料夾的 `.office_tools/`，避免路徑含空白或使用者名稱。
3. 以 `--append-system-prompt` 規定：先跑 roster、只能用被選的模型、其他模型必須真的被呼叫、附分工表（對抗模式另附爭點裁決表）。
4. `--allowedTools` 只放行讀寫檔、`codex exec`、`agy`、`.office_tools` 下的腳本等，不允許任意 shell。
5. stream-json 事件轉成前端的文字 / 工具 / 結果事件；沒收到 `result` 就結束視為「可能不完整」。

## 設定與資料位置

| 路徑 | 內容 |
|---|---|
| `~/.claude/orchestration/office_config.json` | 個人設定（見 README） |
| `~/.claude/orchestration/ledger.jsonl` | 外部通道執行帳本 |
| `~/.claude/orchestration/claude_usage.json` | Claude 即時用量快取（探測或對話框的 `rate_limit_event` 寫入） |
| `~/.claude/orchestration/codex_usage.json` | Codex 即時用量快取（`codex app-server` 的 `account/rateLimits/read`，不花額度） |
| `~/PixelOffice/workspace/` | 對話框的工作資料夾（可在設定改） |
| Windows `%LOCALAPPDATA%\PixelOffice\edge-profile` | 迷你視窗專用的瀏覽器設定檔 |
| macOS `~/Library/Application Support/PixelOffice/` · Linux `~/.cache/pixel-office/` | 同上 |

## 跨平台狀態

| 功能 | Windows | macOS | Linux |
|---|---|---|---|
| 伺服器 / 完整頁 / 對話框 | ✔ | ✔ | ✔ |
| 迷你 app 視窗 | ✔ 置頂、透明度 | ✔ 不置頂 | ✔ 不置頂 |
| 「🖥 Claude Code」開終端機 | cmd | Terminal.app | x-terminal-emulator / gnome-terminal / konsole / xterm |
| 停止對話連同子程序 | taskkill /T | 行程群組 SIGTERM | 行程群組 SIGTERM |

macOS / Linux 的路徑已實作但尚未在實機驗證，歡迎回報問題。
