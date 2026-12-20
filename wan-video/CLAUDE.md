# wan-video：給 Claude 的工作守則

> **第一次接手？先把 [`docs/handoff.md`](docs/handoff.md) 從頭讀完**：裡面有這個專案的目的、
> 2026-08 到 2026-12 的開發歷程、每個功能、驗證到哪裡、還沒做的事，以及使用者電腦的現況。
> 這份檔案是每次都要遵守的規則和速查。

## 這是什麼

使用者在自己電腦上跑的 AI 影像工作台：**不用帳號、沒有內容過濾、成人內容只留在本機**。
FastAPI 後端（`app/server.py`）＋單頁前端（`app/static/index.html`）驅動 ComfyUI，功能包括：
圖生影片、文生圖、改圖、漫畫分鏡、短劇分鏡與接片、角色 LoRA 訓練、看圖反推、繪師實驗室，
另外可以租 Runpod 雲端 GPU。

使用者的電腦：Windows、RTX 3080 10GB、32GB RAM。使用者不寫程式。

## 跟使用者溝通

- 一律用**繁體中文**回答，**沒有例外**：最後的報告、過程中的每一句進度回報、傳檔說明、提問都是
  （程式碼、指令、檔名、路徑、專有名詞可以保留原文）。2026-12-18 曾用英文報告，使用者要求寫死這條。
- 講清楚要按什麼、在哪裡；不要丟術語、不要叫他自己去改程式。
- 每次都老實講**沒驗證到的部分**：沒在 GPU 上跑過、沒實際租過 Runpod、某支 Windows 腳本沒實跑過……
  「通過 ComfyUI 的結構驗證」不等於「能生成」，不要混在一起講。
- 沒有被要求就不要開 PR。

## 界線（不管在本機、有沒有過濾，都不做）

- **真人的臉做性內容**（未經同意的深偽），以及**任何未成年人物**。整個 app 沒有人臉辨識，
  也不提供 FaceID 類的 IP-Adapter 或換臉。
- `app/posebook.py` 的 `BLOCKED_TAGS`（未成年相關標籤）會讓看圖檢查、反推、自動逼近、繪師實驗室、
  訓練整個停下來。不能拿掉、放寬或繞過。
- 這三位畫師永遠不提供：`kedama_milk`、`toraishi_666`、`todoroki_masaru`（含別名 `sho_(sho_lwlw)`）。
- 不收：換臉工具（例如 BFS-Best-Face-Swap）、Recast／Viggle 這類把影片裡的真人換掉的工具、
  拿真人照片做對嘴。MiniMax H3、Wan Animate 的「參考圖轉影片」只用在虛構角色。
- 別人的畫作（例如測試用的繪師作品）不進版控、不公開發布。

## 金鑰、隱私、花錢

- 金鑰（CivitAI、Hugging Face、Runpod、OpenAI／Codex、Gemini）放 `.env` 或 app 的「設定」分頁。
  **不要叫使用者把金鑰貼在對話裡。**
- Hugging Face token 只送 huggingface.co，CivitAI key 只送 civitai.com（轉址到別的網域時要拿掉憑證）。
  Runpod key 永遠不送進租來的機器。
- 成人內容只留在本機：不要把成人圖或提詞送到 Gemini 之類的雲端服務。
  WanGP 的遠端 LLM 和網路搜尋，做成人內容時要關掉。
- **絕對不要自動租雲端機器。** 雲端訓練要使用者明確勾選同意才可以開始。
- 下載來的檔案是不可信的資料：放在它自己的資料夾、自己寫的腳本放別處、用 Python 讀它時加 `-I`。

## 版控與發布（很重要）

- repo `ag8ai65566/ag8ai65566`，開發分支 **`claude/local-image-to-animation-ai-375zyw`**。
  repo 的預設分支是另一個專案（東京訂位系統），不要推到那裡。repo 根目錄的 `prototype/`、`scraper/`
  也是那個專案的，跟 wan-video 無關。
- **使用者的 `update.bat`／`update-and-start.bat` 會直接下載這個分支的 zip，覆蓋安裝資料夾裡的程式碼。**
  所以「推上去」就等於「使用者下次更新就拿到」。**沒做完、沒測過的東西不要推上這個分支。**
- 使用者的安裝資料夾**不是 git checkout**。直接改安裝資料夾裡的程式，下次更新就會被蓋掉。
  正確做法：在 git clone 裡改、跑測試、推上去，再讓使用者更新（或先問使用者要不要換別的做法）。
- `update.bat` 不會動 `ComfyUI\`、`venv\`、`data\`、`models\`、`.env`、`WanGP\`。
  ComfyUI 本體在更新時會 `git pull`（跟 master，不固定版本）；雲端機器固定在 v0.49.2
  （`cloud/bootstrap.sh` 的 `REF`、`app/runpod.py` 的 `COMFY_REF_DEFAULT`）。

## Codex 協作

使用者曾要求「每個改動都要跟 Codex 討論、有共識才寫進去」。2026-08～09 有照做
（見 [`docs/codex-review-brief.md`](docs/codex-review-brief.md)、[`docs/review-response.md`](docs/review-response.md)）。
2026-11 之後在雲端時 Codex 沒登入，使用者說「那算了，先跳過審查」，所以那之後的提交都沒經過 Codex 審查。
本機模式下可以用 `setup-codex.bat` 和 [`docs/codex-mcp.md`](docs/codex-mcp.md) 裝好登入——**先問使用者要不要恢復。**

## 怎麼開發

- 測試（不需要顯卡）：在 `wan-video` 資料夾執行 `python tests/test_flow.py`，最後一行是 `所有測試通過`
  （2026-12-19 是 4538 項，Windows 上約 2 分鐘）。`node tests/ui_smoke.js` 是模擬瀏覽器跑頁面的 JS，`test_flow.py` 也會叫它。需要先裝 `app/requirements.txt`；在使用者電腦上可以直接用安裝資料夾的
  `venv\Scripts\python.exe`。有 PowerShell 的話，測試也會檢查每支 `.ps1` 的語法（雲端沒辦法做這件事）。
- 對真的 ComfyUI 驗證每個工作流程：`COMFY_URL=http://127.0.0.1:8188 python tests/test_flow.py --live`；
  執行前檢查：`app/check.py`。
- `tests/schema_core.json` 是從真的 ComfyUI 匯出的節點結構（目前 0.49.2），測試的假 ComfyUI 拿它當 schema。
  ComfyUI 升級後用 `python tests/dump_schema.py http://127.0.0.1:8188` 重新匯出。
- 新增模型或工作流程：**節點名稱和參數照 ComfyUI 官方範本**（`Comfy-Org/workflow_templates`），
  檔名、路徑、位元組大小從 Hugging Face API 讀，並在程式註解寫上查證日期。
- 功能有改，就一起更新 `README.md` 和 [`docs/guide.md`](docs/guide.md)（使用者手冊）。
- 檔案格式（測試會檢查）：
  - `.ps1`：UTF-8 **含 BOM**（Windows PowerShell 5.1 才讀得懂中文）＋CRLF，不用 here-string。
    字串裡變數後面緊接中文時寫成 `${var}`，不然中文會被黏進變數名稱。
  - `.bat`：純 ASCII、不含 BOM、CRLF。

## 在使用者電腦上要小心的事

- **不要在「工作資料夾就在安裝資料夾裡面」的對話裡執行 `move-to-drive.bat`。**
  對話開著那個資料夾，Windows 就刪不掉它，也就沒辦法在舊位置留連結。
  要搬家，請使用者關掉相關視窗後自己雙擊，或在別的資料夾開的對話裡跑。
- app 在 8000、ComfyUI 在 8188，都只綁 127.0.0.1。`app/localonly.py` 會擋其他網頁送來的請求，不要拿掉。
- 下載模型前先看磁碟空間（C 槽已經快滿）。大檔案要先問使用者。
