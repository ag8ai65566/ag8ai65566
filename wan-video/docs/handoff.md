# 交接文件：wan-video 從頭到現在（寫於 2026-12-18）

這份是寫給**接手的 Claude 對話**的（使用者也看得懂）。之前的開發都在 Claude 的雲端對話裡做，
2026-12-18 使用者決定改用**本機模式**的新對話繼續。雲端對話裡的紀錄新對話看不到，
所以該知道的事都整理在這裡。每次都要遵守的規則在 [`../CLAUDE.md`](../CLAUDE.md)。

---

## 最新狀態（2026-12-18 第四輪：漫畫 → 動畫、圖生影片改善）

使用者說：「都去做完，然後我想像中的是把漫畫變成像是動畫那種效果，不是只是讓紙上的人物做正在動作的一點點延伸，
當然一般的圖片變成三五秒影片那種功能還是要有，查能達到這兩個 approach 最好的方法並放上去」。

- **盤點報告第 4～16 項全部修完**（第 4～7 項在 f9bd059，第 8～15 項和第 16 項在這一輪）。
- **研究結論**（2026-12-18 查的，研究 agent 的報告摘要）：
  - 上色：SDXL 動漫底模＋ControlNet Union Promax 線稿模式是現有模型就做得到的最好做法；參考圖上色
    （FLUX.2 klein 9B LoRA 約 18.7GB、非商用授權；MangaNinja 是 SD1.5、CC BY-NC）一致性更好但慢很多，沒做。
  - 去字：專用偵測器 `ogkalu/comic-text-and-bubble-detector`（ONNX 168MB，Apache-2.0）比 VLM 準很多
    （MangaVQA 論文：沒微調的 Qwen2.5-VL 找漫畫字綜合分數 0.9%）。這輪先用自己寫的對話框偵測；
    同一天補上了偵測器（見下面「補做」）。
  - 補動作：ToonCrafter 解析度太低（512×320）、ToonComposer 要 57GB，都不值得；改用 Wan 2.2 首尾幀（核心節點）。
  - 動漫專用影片模型：AnimeGen-I2V（Wan 2.2 微調，Apache-2.0，Q4 GGUF 約 19.3GB，**非官方轉檔**）、
    Index-AniSora V3.2（fp8 約 30GB）。**沒有下載、沒有加進目錄**，要不要試問使用者。
  - 圖生影片：開放模型裡 MiniMax H3 排行最高（已裝）；Wan 2.2 fp8＋lightx2v 4 步在 3080 上比 Q4 快。
    動作太小的主因是提詞不具體 → 做了「AI 幫我寫動作」。
- **新東西**：
  - `app/anime.py`：找對話框（亮的封閉區域、裡面有 ≥5 個排成行的小洞、大小相近）、塗掉、轉黑底白線線稿
    （比周圍暗才算線、去掉孤立小點、格框和留白處不留線）、放進 1344×768。
  - `mangaread.prompt(anime=True)`：多問每個角色的配色（`colors` → 角色表的 `costume`）、每格 `flow`、要完整的動作。
    `settle_flows()`：只有下一顆角色完全相同才保留首尾幀。
  - 短劇鏡頭多兩個欄位：`flow`（結束幀用下一顆採用的關鍵幀）、`guide`（staging 裡的線稿檔）。
    `_keyframe_payload` 遇到有 `guide` 的鏡頭改成 ControlNet 重畫（`_anime_redraw`：強度 0.8、end 0.7、preprocess none）。
  - Wan 2.2 14B（fp8/Q8/Q4）支援首尾幀（`WanFirstLastFrameToVideo`），首尾幀預設路線改成 `wan22-14b-q4`；
    動畫專案兩條路線都用已安裝的 Wan（fp8 優先）。
  - 新端點：`/api/drama/{id}/shot/{sid}/keyframe`、`.../video`（單顆生成改由伺服器組請求）、
    `/api/drama/{id}/accept-first`（使用者按了才採用第一張）、`/api/motion/suggest`（AI 幫我寫動作）。
  - `comfy_client.explain`：帶檔名的 OSError 不再說成「沒裝 ComfyUI」。
  - `app/requirements.txt` 加了 `scipy`。
- **3080 實測**（自己生成的四格測試頁 `page1.png`，不是別人的作品，沒進版控）：讀頁 90 秒、拿掉 5 個對話框；
  四格重畫成彩色 16:9（第一版線稿把暗背景變成白塊、格框被畫出來，改過後四格都正常）；
  Wan fp8 圖生影片 3 秒 321 秒（人物真的轉身）；首尾幀 321 秒（停在下一顆畫面上；兩張圖差太多時中間是閃光 →
  才加了角色相同的限制）；AI 幫我寫動作約 60～75 秒。`tests/schema_core.json` 的 `WanFirstLastFrameToVideo`
  換成真的 ComfyUI 匯出的。

### 第四輪補做（使用者說「還有沒做好的或沒查好的就現在執行」）

- **對話框偵測模型**（可選，卡片上有「下載偵測模型」按鈕，`POST /api/anime/detector/download`）：
  `ogkalu/comic-text-and-bubble-detector` 的 `detector.onnx`（168,481,531 B，revision 16e8a62，Apache-2.0，
  RT-DETR v2；三類：0 對話框、1 框裡的字、2 框外的字）放 `models/detectors/comic-text/`，onnxruntime 在 CPU 上跑。
  **要一格一格丟**：整頁丟進去時找不到第 4 格的「ガキィン！」，單格找得到（0.58、0.45 兩個框）。
  `anime.detect()` → `anime.from_marks()`：對話框取框內最大的亮區（補洞），字的框整塊塗掉；
  狀聲字數「合併後有幾處」，不是框數。偵測器壞掉就退回內建的找法，問題寫進讀取結果。
  已經放進使用者的安裝資料夾（跟按鈕下載的位置一樣）。
- **整集實際跑完**（3080、Wan 2.2 fp8）：四格重畫各約 12 秒、四顆 3 秒影片各約 310～335 秒、
  「③ 接成一支影片」4 秒 → 12.35 秒、1920×1080、24fps、4 顆鏡頭。依「角色相同才接」，這頁四格都沒有用首尾幀（正確）。
- **發現並修好**：同一個武士在全身格沒有鬍子、近景格有八字鬍 —— 角色表只記了顏色。`ANIME_CHARACTER` 改成也記
  鬍子、疤、眼鏡、髮型、體型，規則要模型看「畫得最大的那格」。重讀後角色表有 `facial hair, beard`，兩格重畫都有鬍子。
  角色性別還是模型猜的（第 2 格的忍者被畫成女性）。
- **介面**：首頁捷徑改成「漫畫變動畫」；兩種做法的圓鈕回到文字左邊；勾「結束幀用下一顆的關鍵幀」後
  生結束幀的按鈕會跟著消失。
- **找不到合法的真漫畫來測**：「ブラックジャックによろしく」2012-09-15 起開放二次利用，但原本的下載點已經沒有了；
  Commons 只有封面和「畫漫畫的插圖」。**真正掃描的漫畫還是沒測過**，請使用者用自己的漫畫試。
- AnimeGen-I2V（約 19.3GB，非官方轉檔）沒下載 —— 下一輪使用者改問「目前最好的是哪個」，見下面。

### 第五輪（使用者問「目前最好的模型是啥 用那個」）

- **查的結果**（2026-12-18）：Artificial Analysis 開放權重圖生影片排行（AA-Video-I2V v2.1，有聲版）
  第一名 **MiniMax H3**（Elo 1133），第二 Hyperflow H3（H3 的 8 步 LoRA／壓縮版，1119），第三 Pika H3 Flex（1112），
  再來才是 LTX-2.5（914）。Wan 2.7 **沒有開放權重**（只有 API；Wan-AI 在 Hugging Face 上最新還是 2.2）。
  動畫專用的只有 Index-AniSora V3.2（bilibili，Wan 2.2 微調，Apache-2.0，2025-09，有 QuantStack 的 GGUF），
  沒有獨立排行，**沒下載**，當備案。
- **H3 本來就裝在使用者電腦上**，所以「用那個」＝「漫畫 → 動畫」改成裝了 H3 就用 H3（`ANIME_VIDEO` 的第一個），
  沒裝才用 Wan 2.2。已存在的專案不會自動換，路線在短劇第 0 步改。
- **3080 實測**（同一頁四格的關鍵幀、同樣的動作提詞，1344×768、3 秒＝73 幀、6 步、加速 LoRA）：
  第一顆 593 秒（含載入），之後 444～682 秒；系統記憶體最高約 31GB（32GB 的電腦）。Wan fp8（832×480、49 幀）約 320 秒。
  H3 的鏡頭會推近、會甩，表情變化大，**有聲音**（整集平均 -21 dB；Wan 版靜音）。內容沒人聽過。
- **H3 會自己剪接**：沒加說明時第 2 顆一半時間在拍空的樹幹，第 4 顆中間換構圖、換角色，首尾幀在第 38 幀直接跳到近景
  （相鄰幀差異 55）。`server.ONE_TAKE`：短劇鏡頭走 H3 時在提詞後面加「一個鏡頭拍到底…」（首尾幀用另一句）。
  加了之後第 2 顆忍者一直在畫面裡、首尾幀變成快速推近；第 4 顆（關鍵幀本身很抽象）角色還是會變樣。Wan 不加（它沒剪過）。
- **首尾幀走 H3 實跑過**：第一幀↔開始圖差 3.7、最後一幀↔結束圖差 3.8（開始圖↔結束圖是 60）。
- **沒驗證到**：H3 生的聲音內容（沒辦法聽）；H3 跑 5 秒以上的長鏡頭；記憶體只有 16GB 的電腦（H3 大概跑不動）。

### 第六輪（2026-12-19：反推加「整句描述」和 PixAI Tagger）

使用者先問 Qwen4（決定**先不裝，等官方支援**，見 memory），再問「現在有辦法很準確的看圖反推 prompt 了嗎」。
查的結論：帶參數的圖讀得出原本的提詞；沒帶的圖**任何工具都找不回原提詞**，只能描述。
當時的缺口是反推只吐 danbooru 標籤，但 14 個底模裡 9 個（`tag_style="natural"`）是吃句子的。使用者說「兩步都做」：

- **整句描述**（`POST /api/reverse/natural`，`reverse.natural_prompt`／`natural_from`）：
  - 用已經裝好的 Qwen3.5 9B（`mangaread.READERS`），走本機 ComfyUI 的 TextGenerateV2，跟「AI 幫我寫動作」共用 `_MOTION_LOCK`。
  - 年齡兩道：寫之前 WD 看圖、也檢查使用者給的標籤提示（`_age_gate`）；寫出來再跑 `mangaread.blocked_words`。
    `baby blue`／`baby doll` 先換成 `pale blue`／`babydoll`，不然會誤擋。
  - `_reader_or_400`、`_age_gate`、`_ask_reader` 是從 `motion_suggest` 抽出來的，兩個端點共用。
  - 前端：標籤卡片下面多一張「整句描述」卡片；勾著「用這段描述」時，`inspectPrompt()` 讓「套用」和「自動逼近」都從描述開始。
    吃句子的底模選著時卡片有框線；用描述套用時不會把底模換成動漫（吃標籤）的。
- **自動逼近**：`Run.natural`（伺服器用 `model.tag_style == "natural"` 設）。`approach.refine(natural=True)` 不拆描述，
  缺的東西用白話接在後面（`Also x, y.`，去掉 `\(` 跳脫），多的放負面提詞但不放描述裡已經有的詞。
  每輪之間**不再叫 Qwen 重寫**（每次佔顯示卡一分鐘），這點寫在頁面上。
- **PixAI Tagger v1.0**（`pixai-labs/pixai-tagger-v1.0`，revision `9fe10add`，Apache-2.0，1,945,425,796 bytes）：
  - **不執行倉庫附的 `tagger_pipeline.py`**（要 `trust_remote_code`＋timm）。讀過全文（沒有網路、檔案存取）後，
    在 `app/pixai.py` 用純 PyTorch 重寫：ViTDet（窗口注意力＋第 7/15/23/31 層全域、2D RoPE 插值、平鋪的絕對位置）＋注意力池化＋線性層，
    `load_state_dict(strict=True)` 只讀 safetensors 權重。398 個張量的名字和形狀跟官方檔逐一對過。
  - **想用官方程式對照輸出時，自動模式的安全檢查擋掉了「執行下載來的程式」**，所以沒有跟官方實作逐值比對。
    改做的驗證：同一張圖在顯示卡 bf16 和 CPU fp32 上結果一致（最大差 0.007，超過門檻的 25 個標籤完全相同）；
    ComfyUI 的 example.png 得到 blonde_hair、1girl、pink_dress、animal_ears、blue_eyes、sky、grass… 很合理。
  - **年齡檢查永遠是 WD**：PixAI 的詞彙裡只有 `BLOCKED_TAGS` 18 個的 6 個。`tags.installed()` 只有在有 WD 時才算 PixAI 可用，
    而且 WD 排前面（`installed()[0]` 就是檢查用的）。選 PixAI 時，看圖猜設定、找相近 LoRA、比對、自動逼近都另外用 WD 檢查（`_blocked_by`），
    WD 跑不起來就連標籤和配方都不給。比對（`/api/reverse/compare`）原本沒有檢查原圖，這輪也補上了。
  - 它的「畫風」類有 `kedama_milk`、`toraishi_666`，`tags.describe` 用 `kaloscope.WITHHELD` 先拿掉。
  - 門檻用它自己校正過的（general 0.17、character 0.27、copyright 0.24、style 0.15）；`describe` 的門檻參數不給就用該模型的。
    `tags.vector` 只取 general＋character，兩種模型的「像不像」意思一樣。
  - **跟 WD EVA02 比**（使用者自己 17 張有 ComfyUI 提詞的圖，361 個提詞標籤當答案）：各自門檻下抓到 65.7% 對 59.6%
    （PixAI 每張多列約 2 個標籤），各自前 25 名 47.1% 對 44.9%。比較好但差不多，所以**沒有標推薦**，說明裡寫實際數字。
  - 速度（3080）：熱機後一張 0.14 秒；CPU fp32 約 20 秒。**第一次要讀 2GB 的檔**：E 槽是傳統硬碟（ST16000NE000），
    被 Qwen3.5 擠出檔案快取後要約 66 秒，快取裡只要約 8 秒。閒置 20 秒退出顯示卡、10 分鐘退出記憶體。
- **實測**（開發版直接呼叫，接使用者電腦的 ComfyUI 0.49.0）：WD EVA02 和 PixAI 的看圖猜設定都正常、年齡檢查有跑；
  Qwen3.5 對 example.png 寫出 135 字的描述，94 秒（含載入），內容對（畫風、金髮、眨眼、動物耳朵、粉紅洋裝、張開手、天空草地、全身正面）。
- **標籤 vs 整句描述，實際生圖比過**（使用者說「好，去比」「下載並再比一次」；腳本在當時的暫存資料夾，沒進 repo）：
  - 原圖 8 張：Lustify 生的寫實照 4 張、使用者自己的 NoobAI 圖 4 張。不看原圖的參數，只用 app 反推出來的 WD 標籤
    和 Qwen3.5 整句描述（標籤當提示），在同一個底模、同尺寸、種子 101／202 重畫，跟原圖比。
  - 分數：SigLIP so400m 影像向量的 cosine（用 ComfyUI 已有的 `clip_vision/sigclip_vision_patch14_384`，跟兩邊都無關），
    另外記了 app 自己的 `approach.overall`（內容分是 WD 打的，偏向標籤那邊）。
  - **Z-Image Turbo**：寫實 0.808 → **0.867**（4 張贏 3），動漫原圖 0.733 → **0.848**（4 張全贏）。
    標籤會讓 Z-Image 畫成黑髮亞洲人、把動漫圖畫成真人 cosplay（標籤裡沒有「插畫」）；描述把髮色、粗針織毛衣、衣服上的字都畫對了。
  - **Lustify**（SDXL 底，CLIP 一次只讀約 75 個 token）：0.859 對 0.824，差不多。**NoobAI**：0.910 對 0.838，標籤 4 張全贏，
    描述會讓角色跑掉（NoobAI 靠角色標籤認人）。所以「吃句子的底模用描述、吃標籤的用標籤」的設計是對的。
  - 兩個底模上描述都輸在老漁夫那張：規則「不准提年齡」讓描述沒寫 old，重畫成 35～50 歲。
    **之後改成可以寫 middle-aged／elderly／old man，但不准猜更小的年紀**（不寫數字、young、teen、girl、boy）。
    這些詞不會被 `mangaread.blocked_words` 擋（測試有檢查），年齡兩道檢查沒變。
  - 速度：Z-Image 在 3080（`--lowvram`）換一段新提詞約 100 秒（Qwen 4B 讀提詞要搬進顯卡），同提詞再生一張 15～25 秒。
    Z-Image 是這次下載的（20.7GB，三個檔案大小跟 HF 一致），已經在使用者的 `E:\wan-video\ComfyUI\models`。
  - 樣本小（8 張 × 2 個種子），寫實原圖不是真照片；數字看方向就好。
- **沒驗證到**：MOSS／Kromoss／Juggernaut 上沒比；自動逼近在吃句子的模型上整個迴圈沒實跑過
  （只有假 ComfyUI 的測試）；頁面上的新卡片沒在真瀏覽器裡點過（只有 `ui_smoke.js` 和 JS 語法檢查）；PixAI 沒有跟官方程式逐值比對。

## 第三輪（2026-12-18：漫畫 → 影片）

- **安裝資料夾已經搬到 `E:\wan-video`**。`C:\anim\wan-video` 現在是指到它的 junction，
  `%LOCALAPPDATA%\wan-video-launcher.txt` 也改成 `E:\wan-video`。捷徑不用重做。
- **新功能：漫畫 → 影片**（短劇分頁「做一段影片」下面那張卡）。使用者問「丟幾張漫畫，讓開放模型自己思考變成影片做得到嗎」，
  回答「可以做一半」之後說「好, 去做」。
  - 程式：`app/mangaread.py`（切格、在頁面上畫紅色編號、提示詞、解析模型回答、年齡檢查、轉成短劇鏡頭），
    `server.py` 的 `/api/manga*`（`_manga_run` 分三段：先檢查每一格 → 再讀每一頁 → 最後才存），
    `comfy_client.texts()`（從 history 拿 `PreviewAny` 的文字輸出）。
  - 模型：**Qwen3.5 9B w4a8**（`text_encoders/qwen3.5_9b_w4a8_gptq.safetensors`，7,343,591,088 bytes，Apache 2.0），
    跑在 ComfyUI 0.49 內建的 `TextGenerateV2` 節點。圖照官方範本 `llm_qwen3_5_text_gen.json`。
    使用者電腦上已經下載好、sha256 對過。
  - **年齡界線三道**：每一格先過 WD tagger（沒裝就拒絕讀）→ 模型的 `minor` 欄位 → 描述掃 `BLOCKED_TAGS`＋中文詞。
    任何一道觸發就整份停止，**什麼都不存**（關鍵幀、專案都不留）。
  - **在 RTX 3080 上實測過**：用 NoobAI 生的四格 SFW 測試頁（成年武士和女忍者，日文直排對話框）。
    冷啟動 70 秒、熱的 8-12 秒一頁，顯存用到約 9GB。格子順序（右到左）、台詞、狀聲字全對，角色前後一致。
    完整後端跑一次（27 秒）建出 4 顆鏡頭的專案，健康度 0 個 BLOCK。
  - **沒測過**：真正的漫畫（網點、密集對話框、跨頁、彩色條漫）、瀏覽器裡實際點這張卡、
    20 頁那麼多一次讀、讀到一半按停止。
- **順手抓到並修好一個舊 bug：短劇「整集」的影片階段每一顆都會失敗。**
  `_queue_video` 把 `/api/generate` 當一般函式呼叫，沒給的參數拿到的是 FastAPI 的 `Form("")` 物件，
  `lightning.lower()` 就丟錯。從 105b42b（2026-09）就壞了，因為沒有測試跑過這條路。
  現在用 `_form_defaults()` 把每個 `Form` 預設換成真正的值，`test_manga_read` 裡有回歸測試。
  （`server.py` 裡有一個端點叫 `inspect`，所以標準函式庫的 inspect 是用 `pyinspect` 這個名字匯入的。）
- **測試**：`tests/schema_core.json` 加了 `TextGenerateV2`、`PreviewAny`（從使用者的 ComfyUI 讀的）；
  `fake_comfy.py` 會回 `PreviewAny` 的文字（`text_reply`）、有 `/free`；新測試 `test_manga_read`。
  PowerShell 測試改成跟 `update.bat` 一樣帶 `-ExecutionPolicy Bypass`
  （從 Bash 跑測試時 Windows 預設的 Restricted 會擋，之前是從 PowerShell 工具跑才剛好過）。
- **介面改版**（使用者說「全面改善現有的 UI 介面」）：
  - 版面改成**左側欄＋主內容**：側欄有分組的分頁（開始／創作／素材與角色／系統，每個都有 SVG 圖示）、
    「在哪裡跑」開關、四行狀態（ComfyUI、顯卡、工作佇列、已裝模型）。視窗窄於 1020px 時側欄變成頂端一排。
  - 新的**首頁**分頁（`tab-home`，預設打開）：八張「今天想做什麼」卡片（點了會切到對的分頁並捲到那個功能）、
    「電腦準備好了沒」檢查表（缺的項目有「去下載」）、最近作品。每頁上方有標題和一句說明（`TABINFO`）。
  - 分頁記在網址 `#t=<分頁>`，重新整理後回到同一頁；上下左右鍵都能在分頁間移動。
  - 設計變數重整（顏色、圓角、陰影、動畫曲線）放在 `<style>` 最後面一段覆蓋，舊規則和它們的註解沒動。
  - 修了一個從頭就有的 CSS 錯：`font:600 15px inherit` 不是合法的 CSS，整條被瀏覽器丟掉，按鈕一直是 13.3px 的 Arial。
  - 首頁 HTML 回應加了 `Cache-Control: no-cache`，更新後不會拿到舊頁面。
  - `tests/ui_smoke.js` 加了首頁和側欄狀態的檢查；假 `document` 補了 `documentElement`
    （`boot()` 一開始就會丟錯，以前測試在錯誤回報之前就結束了，所以沒發現）。
  - 文字修正：短劇說明裡的「這台機器沒有 GPU」、角色包說明裡的「這個容器沒有 GPU」、
    MiniMax H3 說明的「沒有實跑驗證過／10GB 跑不動」（自我檢測已經在 3080 上跑過圖生影片；首尾幀還沒跑過）。
  - **沒做的**：各分頁內部的內容（9,500 行裡大部分）沒有重排，只吃到新的顏色、字型和按鈕樣式；內容裡的 emoji 圖示也還在。
- **每個工作用自己的 ComfyUI clientId**（`comfy_client.run`）：以前整個 app 共用一個。ComfyUI 一個 id 只留一條連線，
  第二條會頂掉第一條，被頂掉的那條還回 ping 卻收不到事件，工作就永遠等下去。讀漫畫是直接呼叫 ComfyUI、不經過 worker，
  所以「影片在跑時讀漫畫」會踩到。這是讀 ComfyUI 的 `server.py` 找到的，**沒有實際重現過**。
- **進度條不再倒退**：Wan 2.2 14B 有兩個取樣器（高雜訊、低雜訊），各自回報 0–100%，
  以前進度條跑到 85% 會掉回 0 再跑一次（3080 實測時看到）。`server._Stages` 把每個取樣器算成總取樣的一段，
  影片和圖片（高解析修復也是兩段）都套用，而且只會往前。
- **偶發失敗**：`test_settings_and_updates` 的「a behind checkout fast-forwards」在 Windows 上偶爾會
  `Permission denied` 寫不進 `.git/objects`（防毒掃描鎖檔），單獨重跑就過。

## 第一個本機對話做完的事（2026-12-18 深夜）

先看這段，下面第 0～7 節是寫給第一個本機對話的，部分已經做完。

- **開發 clone**：`E:\ag8ai65566`，分支 `claude/local-image-to-animation-ai-375zyw`。
- ~~安裝資料夾還在 `C:\anim\wan-video`，還沒搬~~：後來搬了，見上面第三輪。當時的情況：
  - 沒有 `E:\wan-video`，舊位置也不是 junction。
  - 搬家要使用者自己關掉 app 和 ComfyUI 的黑色視窗，再雙擊 `move-to-drive.bat`。
- **捷徑做好了**：桌面和開始功能表都有「wan-video 更新並啟動」。
  - 目標是 `C:\Windows\System32\cmd.exe /c "C:\anim\wan-video\update-and-start.bat"`，圖示是 `C:\anim\wan-video\wan-video.ico`。
  - 使用者要自己按右鍵釘到工作列（Windows 11 在「顯示其他選項」裡）。
  - 搬家後舊路徑透過 junction 照樣能用，捷徑不用重做。
- **安裝資料夾的 venv 升級了**（不是 git 管的東西，更新不會蓋掉）：
  - pip 23.2.1 → 26.3.1。這台有 **Norton 攔截 HTTPS**，舊 pip 的憑證檢查會失敗；新 pip 改用 Windows 憑證庫就過了。
  - PyTorch 2.13.0+cu126 → **2.14.1+cu130**（torchvision、torchaudio 也換成 cu130）。
    原因：ComfyUI 0.49 的 comfy_kitchen 要 cu130，會跳警告。換完警告消失。
  - ~~`setup-windows.ps1` 還是裝 cu126／cu128~~：2026-12-18 第二輪改了，見下面「第二輪」。
- **Windows 上第一次跑完整測試**：4161 項全部通過，約 1 分鐘。為了在 Windows 上能跑，修了這些（都是測試本身的問題）：
  - Python 的 `truncate()` 在 Windows 會真的寫零。假模型檔因此吃掉 118GB、測試跑 14 分鐘。改成稀疏檔＋`SetEndOfFile`。
  - 假 ffmpeg／git 改用 `.cmd`，讀檔一律指定 UTF-8，路徑比對改用 `Path`。
  - 「續傳」測試的假伺服器要先送完資料再斷線。
- **本機自我檢測做好了**（P0），在設定分頁。程式在 `app/selftest.py`，端點在 `server.py` 的 `/api/selftest`。
- **自我檢測抓到一個真的 bug，已修**：
  - 影片工作一開始載模型，`server.py` 的 `node_started` 讀還不存在的 `record._progress` 就丟錯。
  - 結果是**每一支本機影片**都在一開始被標成 `detached`（「這個 app 等不下去了…」），進度條不動。
    靠每 15 秒一次的 reattach 才把成品撿回來，所以影片還是會出現。
  - 測試沒抓到，是因為假 ComfyUI 從來不送「現在跑到哪個節點」。現在 `tests/fake_comfy.py` 會照真的 ComfyUI 那樣送。

### GPU 實測結果（RTX 3080 10GB、32GB RAM、ComfyUI 0.49.0、PyTorch 2.14.1+cu130）

`COMFY_ARGS=--lowvram`（使用者原本的設定），每一項開始前先 `/free` 清空顯存，所以時間包含載入模型。
圖片和影片分兩輪跑；影片那一輪用的是畫出來的 832×480 測試圖。顯存是整張卡的已用量。
記憶體是整台電腦的已用量，背景有使用者其他的程式。

| 模型 | 內容 | 秒 | 顯存最多 | 記憶體最多 |
| --- | --- | --- | --- | --- |
| Illustrious XL | 1024×1024，28 步 | 16.9 | 8.4GB | 24.4GB |
| Pony V6 XL | 1024×1024，25 步 | 13.4 | 8.9GB | 24.6GB |
| LUSTIFY v9 | 832×1216，30 步 | 18.1 | 9.8GB | 25.7GB |
| NoobAI-XL v1.1 | 832×1216，28 步 | 32.8 | 9.7GB | 25.7GB |
| HunyuanVideo 1.5 480p | 832×480，25 幀，20 步 | 94.7 | 9.8GB | 29.3GB |
| HunyuanVideo 1.5 720p | 同上（最小檔位） | 88.2 | 9.8GB | 23.4GB |
| Wan 2.2 14B Q4 | 832×480，17 幀，4 步 | 52.5 | 9.4GB | 30.9GB |
| Wan 2.2 14B fp8 | 832×480，17 幀，4 步 | 28.5 | 8.9GB | 29.8GB |
| MiniMax H3 | 960×544，39 幀，6 步，有聲音 | 46.0 | 9.7GB | 29.8GB |

- 9 個全部成功。每個輸出都用 ffprobe 看過幀數、也抽一格看過畫面，沒有全黑或壞掉的。
- 影片時記憶體用到 29～31GB（總共 31.7GB），**系統記憶體是 10GB 卡跑影片的瓶頸**，背景開著別的東西會很慢。
- H3 的長度會被拉到 17n+5 幀，所以「1 秒」實際上是 39 幀（約 1.6 秒）。自我檢測的說明已改成寫實際幀數。
- 原本的測試提詞只寫 `1girl`，NoobAI 生出半裸的圖。跑完之後改了：提詞明確寫成人、穿毛衣，
  負面提詞在模型自己的預設後面加上 `nsfw, nude, … child, loli`。**新提詞還沒在 GPU 上跑過**（時間應該不受影響）。

### 第二輪（2026-12-18 白天，使用者說「兩個都改」）

- **顯存建議改成配合 Dynamic VRAM**（`server.py` 的「VRAM advice」段）：
  - 從 ComfyUI 的 git 歷史查到：Dynamic VRAM 從 **0.16.0** 起在 NVIDIA 上預設開著（#12658，2026-02-28），
    `--lowvram` 的說明在 0.22.0 改成「沒有作用」。還要 PyTorch 2.8 以上。
  - `gpu_info()` 現在多回傳 `comfy_args`（ComfyUI 自己的 argv，去掉 --listen／--port）、`torch_version`、
    `dynamic_vram`：`on`／`flag`（被參數關掉）／`old`（ComfyUI 或 PyTorch 太舊）／`unknown`（AMD、沒有 CUDA、版本讀不懂）。
  - `on`：不建議任何參數（也絕不建議 `--novram`）。`flag`：叫使用者到設定分頁拿掉那個參數。
    `old`、`unknown`：照舊建議 `--lowvram`／`--novram`。建議文字改成指向「設定」分頁，不再叫人改 `.env`。
  - 看不出來的只有一件事：comfy-aimdo 有沒有真的載入成功（失敗時 ComfyUI 會在自己的視窗印警告）。
  - `envfile.py` 的說明、README、guide、faq、windows-tutorial、`.env.example`、`Dockerfile.comfy` 都改了。
- **安裝程式**（`setup-windows.ps1`、`setup-linux.sh`）：
  - 顯卡是 Turing 以後（compute capability 7.5+）且驅動 580 以上 → **cu130**；50 系列驅動不夠 → cu128；
    其他 → cu126。Turing 以後但驅動太舊會叫使用者更新驅動再重跑。
    （CUDA 13.x 要 580 以上的驅動，是 NVIDIA 的 CUDA 13 release notes 寫的，2026-12-18 查證。）
  - venv 裡已經有別的 CUDA 版的 torch 時，先 `pip uninstall` 再裝，不然 pip 會留著舊的。
  - `COMFY_ARGS` 一律留空（原本 12GB 以下寫 `--lowvram`、20GB 以下寫 `--normalvram`）。
  - Windows：**舊 pip 在 Norton 底下更新失敗時，結束代碼還是 0**（實測）。所以改成看更新後的 pip 版本，
    低於 24.2 就用 `curl.exe`（走 Windows 憑證庫）下載新 pip、比對 PyPI 給的 sha256、從檔案安裝。
    在這台電腦上用 Python 3.12.0 附的 pip 23.2.1 實測過：成功升到 26.3.1，之後能正常下載。
  - 版本選擇那段在測試裡用假的 `nvidia-smi` 跑 8 種顯卡／驅動組合。
  - **沒實測的**：整支安裝腳本從頭跑一次、真的把 cu126 換成 cu130 的那一步（要下載 2～3GB）、Linux 版（只做了語法檢查）。
- 完整測試 **4229 項全部通過**（Windows，57 秒）。順便修了「在 Windows 上連跑兩次，第二次一開始就當掉」：
  git 測試留下的物件檔是唯讀的，清 `tests/.tmp` 時刪不掉。現在用 `remove_tree()` 先拿掉唯讀再刪。
- 已知、還沒修：測試會把假的 0KB 成品和紀錄寫進 `config.OUTPUT_DIR` 的預設位置（`wan-video/data/outputs`），
  只有自我檢測那段有隔離。在開發 clone 裡跑沒關係；**不要在安裝資料夾裡跑 `tests/test_flow.py`**，會弄髒使用者的素材庫。
- 使用者自己的 `.env` 還是 `COMFY_ARGS=--lowvram`。新版 ComfyUI 會忽略它，沒有動。
- **沒做**：拿掉 `--lowvram` 之後在 GPU 上重新量時間（上一輪被別的程式干擾）。照原始碼它本來就沒作用，時間應該一樣。

### Dynamic VRAM 和 `--lowvram`（P0 第二項；第一輪查的，第二輪已照這個改完）

- **看 ComfyUI 0.49.0 的原始碼**（`comfy/cli_args.py`、`comfy/model_management.py`）：
  - `--lowvram` 的說明就寫著「dynamic vram 開著時沒有作用」。程式裡 LOW_VRAM 和 NORMAL_VRAM 走同一條路，
    Dynamic VRAM（aimdo）開著時，載入位置也不看這個設定。
  - 會關掉 Dynamic VRAM 的是 `--novram`、`--highvram`、`--gpu-only`、`--cpu`、`--disable-dynamic-vram`。
    **`--normalvram` 不會**，之前「據說會」是錯的。
  - GGUF（Wan Q4）不走 Dynamic VRAM，還是舊的「部分載入」。
- **所以 app 現在的建議有問題**：模型分頁在顯存不到建議值 45% 時建議 `--novram`（`server.py` 的兩處 `flags = ...`），
  這會**關掉** Dynamic VRAM。README、guide、faq、windows-tutorial、`.env.example`、`envfile.py` 的說明，
  以及 `setup-windows.ps1`（10GB 卡寫 `--lowvram`）都還是舊說法。~~還沒改，要先問使用者。~~ 第二輪改完了。
- 實測比較沒做成：拿掉 `--lowvram` 重跑那一輪，圖片時間一樣（15～17 秒）。
  但跑影片時使用者另一個對話的 Blender／mmd-restage 算圖同時在用顯卡和記憶體，
  記憶體只剩 1GB、一直在用分頁檔（Wan Q4 從 52 秒變 860 秒），所以那一輪的數字不能拿來比，已中止。
  要比的話，等機器上沒有別的 GPU 工作時再跑。

---

## 0. 接手後先做這幾件事

1. **確認資料夾**：
   - 你現在開在哪裡？是 git clone，還是使用者的安裝資料夾？
   - 開發要在 git clone 的 `claude/local-image-to-animation-ai-375zyw` 分支上做。沒有 clone 就問使用者要放哪
     （C 槽快滿，建議放 E 槽），再 `git clone https://github.com/ag8ai65566/ag8ai65566`，
     然後 `git checkout claude/local-image-to-animation-ai-375zyw`。
2. **找到使用者的安裝資料夾**：
   - `%LOCALAPPDATA%\wan-video-launcher.txt` 裡那一行就是 `update-and-start.bat` 記住的位置。
   - 沒有這個檔案的話，常見位置是 `C:\anim\wan-video`、`C:\anim`、`E:\wan-video`、`E:\anim`。
3. **確認搬家做了沒**（第 2 節）。使用者 2026-12-18 說「更新好了」，但還沒確認 `move-to-drive.bat` 跑了沒。
4. **在 Windows 上跑一次測試**：`venv\Scripts\python.exe tests\test_flow.py`。
   這是 PowerShell 腳本**第一次真的被檢查語法**，雲端一直沒辦法做。
5. **問使用者**接下來要先做什麼，例如：
   - 釘啟動檔（第 2 節）。
   - 恢復 Codex 審查（見 `CLAUDE.md`）。
   - 第 7 節的 P0「本機自我檢測」：第一次在 GPU 上真的生成。

---

## 1. 目的與使用者

- **目的**：在使用者自己的電腦上做 AI 圖片和影片。
  - 不用帳號，不經過任何服務的內容審查。
  - 動漫和寫實都要，**包含成人內容**。
  - 顯卡不夠時可以租雲端 GPU（Runpod），但成人內容和金鑰的處理要守規矩（`CLAUDE.md`）。
- **使用者**：
  - 不寫程式，用中文溝通（回覆用繁體中文）。
  - 遇到限制會不耐煩，所以要直接、具體地講「按哪裡、會看到什麼」。
  - 會要求「全面檢查、找最新的、查社群」：做研究時要對照 Hugging Face、CivitAI、ComfyUI 的更新紀錄，並寫上查證日期。
- **使用者的興趣**：
  - 圖生短影片、動漫角色（含 Hololive）、漫畫分鏡、AI 短劇。
  - 角色 LoRA。
  - 找出某張圖用了哪些畫師風格，並把它混出來。
- **硬體**：Windows、RTX 3080 10GB、32GB RAM。很多新模型在 10GB 上要量化或把權重放到記憶體，
  所以每個模型都要寫清楚 10GB 跑不跑得動。

---

## 2. 使用者電腦的現況（2026-12-18）

- **C 槽快滿**。已經做了 `move-to-drive.bat`（commit 5aaa72c）把整個安裝資料夾搬到 E 槽：
  1. 先完整複製，逐檔核對大小。
  2. 問使用者要不要刪舊的，按 Y 才刪。
  3. 刪完在舊位置留一個目錄連結（junction），舊路徑照樣能用。
  4. 同時更新 `%LOCALAPPDATA%\wan-video-launcher.txt`。
  5. 最後問要不要清 pip／uv 快取、要不要把 Hugging Face 快取也搬過去。

  **使用者已經更新，但還沒確認搬了沒。** 檢查方法：
  - 看記憶檔：`E:\...` 開頭表示已複製並核對完成。
  - 看 E 槽有沒有同名資料夾。
  - 看舊位置是不是 junction：`dir` 會顯示 `<JUNCTION>`。

  這支腳本**還沒在 Windows 上實跑過**。出錯的話，紀錄在 `%TEMP%\anim-move.log`。
- **啟動檔**：使用者要「把啟動檔釘起來」，一直沒做成，因為雲端碰不到他的電腦。
  2026-12-18 把 `update-and-start.bat` 傳進對話讓使用者下載放桌面，不確定他放了沒。
  - Windows 不讓程式自己釘到工作列，`.bat` 也不能直接釘。
  - 做法：建一個捷徑，目標設 `%ComSpec% /c "<路徑>\update-and-start.bat"`，放桌面和開始功能表。
    之後使用者對它按右鍵 →「釘選到工作列」。
  - 本機模式下可以用 PowerShell 的 `WScript.Shell` 幫他建好這個捷徑。
- **更新方式**：`update-and-start.bat` 的選單是：
  - `1` 更新後啟動
  - `2` 只啟動
  - `3` 只更新
  - `4` WanGP

  更新會下載開發分支的 zip（見 `CLAUDE.md`「版控與發布」）。
- **已裝的生圖模型（2026-12-19 本機模式看到的）**：安裝資料夾在 `E:\wan-video`（E 槽是 16TB 傳統硬碟），
  有 Illustrious-XL v0.1、NoobAI-XL v1.1、Lustify、Pony V6，2026-12-19 加了 **Z-Image Turbo**（20.7GB）。
  看圖分析：WD EVA02、PixAI v1.0；讀圖寫字：Qwen3.5 9B。
- **Remote Control**：使用者的電腦（Windows）在 Remote Control 清單裡有幾個別的資料夾，
  但沒有一個能給雲端對話用，所以雲端對話一直碰不到他的電腦。使用者覺得雲端限制太多，改用本機模式。

---

## 3. 架構

```
wan-video/
  app/                 FastAPI 後端（Python）
    server.py          所有 API、工作佇列、分頁背後的邏輯（約 6200 行）
    static/index.html  整個前端（單一檔案，約 9300 行，原生 JS）
    images.py          圖片底模目錄＋建 ComfyUI 圖（文生圖、圖生圖、ControlNet、IP-Adapter、改圖）
    workflow.py        影片模型的 ComfyUI 圖（Wan 2.2、Hunyuan 1.5、LTX、MiniMax H3…）
    registry.py        可下載的模型目錄（檔名、repo、大小都從 HF API 讀）
    comfy_client.py    ComfyUI HTTP＋websocket 用戶端；validate() 送出前用 /object_info 檢查每個節點和檔名
    runpod.py          租 Runpod GPU、開機、送工作、關機（REST API v2）
    其他               每個模組第一行 docstring 都寫了它做什麼（見下表）
  cloud/               租來的機器上跑的東西：bootstrap.sh（裝固定版 ComfyUI＋三個節點套件）、
                       agent.py（缺檔上傳、狀態）、gate.py（只認開機時產生的憑證）
  tests/               test_flow.py（主測試，約 11000 行）＋假的 ComfyUI／Runpod／CivitAI／訓練器
                       schema_core.json（真的 ComfyUI 0.49.2 匯出的節點結構）、dump_schema.py
                       browser_check.js、ui_smoke.js（選用，Playwright 跑前端）
  *.bat / *.ps1        Windows：install、start、update、update-and-start、move-to-drive、wangp、setup-codex
  docs/                使用手冊與各功能教程（guide.md 是總手冊）
  .env                 （使用者電腦上）MODEL、LORAS、COMFY_ARGS、CIVITAI_API_KEY、HF_TOKEN、RUNPOD_API_KEY…
```

執行時的樣子：
- `start-windows.ps1` 開兩個黑色視窗：ComfyUI（127.0.0.1:8188）和 app（127.0.0.1:8000），瀏覽器開 8000。
- 本機用安裝資料夾裡的 ComfyUI；雲端模式時，工作送到租來的機器（經過 gate 的憑證）。
- 成品在 `data\outputs\`，模型在 `ComfyUI\models\`。

`app/` 每個模組一句話：

| 模組 | 做什麼 |
| --- | --- |
| approach.py | 自動逼近：生圖、評分、修正，一輪一輪逼近原圖 |
| artistlab.py | 繪師實驗室：一次試一大批畫師標籤、自動混合找最像的畫風 |
| artists.py | 畫師標籤清單：每個底模的寫法、這個模型聽不聽得懂 |
| assemble.py | 把一集裡採用的鏡頭接成一支影片 |
| charpacks.py | 角色包：一支 LoRA 的整組角色，一鍵出提詞 |
| check.py | 執行前檢查：ComfyUI、節點、模型檔、每個工作流程 |
| civitai.py | CivitAI 瀏覽與 LoRA 下載 |
| claims.py | app 對使用者講的每一句「事實」，以及它的依據 |
| comfyboot.py | 找到並啟動這台電腦的 ComfyUI |
| comics.py | 漫畫頁：格子版型、合成、對白框 |
| config.py | 從環境變數讀設定（見 `.env.example`） |
| controlnets.py | ControlNet 目錄（SDXL 系＋Anima 的 LLLite，分 family） |
| downloader.py | 模型下載，可續傳、先檢查磁碟空間 |
| envfile.py | 讀寫 `.env` |
| experiments.py | 固定 seed 掃參數、盲測比較 |
| hfhub.py | 貼 Hugging Face 網址、挑檔案下載 |
| inspect_image.py | 看圖猜設定（檔案裡的中繼資料＋看圖） |
| kaloscope.py | 畫風向量：這張圖像哪些畫師、兩個畫風有多像 |
| library.py | 工作紀錄與成品管理 |
| localonly.py | 只有 app 自己的頁面能下指令（擋跨站請求、DNS rebinding） |
| naiweights.py | 把 NovelAI 的權重語法換成 ComfyUI 認得的 |
| pagelayout.py | 從現成的漫畫頁找出格子 |
| posebook.py | 動作／姿勢提詞庫（含 `BLOCKED_TAGS`） |
| promptbook.py | 匯入使用者自己的提詞範例並可搜尋 |
| promptdoctor.py | 生成前的提詞健康檢查 |
| promptmerge.py | 把畫風配方併進提詞而不弄壞原本的 |
| prompts.py | ComfyUI 文字框本身做不到的提詞小技巧 |
| quicktags.py | 常用標籤快選，附知名度 |
| refnames.py | Hololive 成員中文名 → 角色 |
| refs.py | 官方參考圖庫：分角色、一鍵當來源圖或構圖參考 |
| reverse.py | 反推：一張圖 → 照著做會最像的配方 |
| runner.py | 一鍵排完一整集的鏡頭 |
| selftest.py | 本機自我檢測：每個已下載的模型真的生一次，記時間、顯存、記憶體 |
| shortdrama.py | 短劇：分鏡表、每顆鏡頭要生什麼、哪裡有問題 |
| sources.py | 只知道檔名時，判斷模型檔從哪來 |
| styles.py | 畫風配方（渲染、光線、構圖組合） |
| tags.py | 看圖猜 danbooru 標籤 |
| training.py | 角色 LoRA 訓練：資料集規劃、檢查、產生設定檔 |
| updates.py | 發現有新版本（LoRA、模型） |
| upscalers.py | GAN 放大模型 |
| wangp.py | WanGP（另一個 app）的安裝與啟動 |
| watcher.py | 拖檔案模式：inbox 進、outputs 出 |
| wfimport.py | 執行使用者匯出的 ComfyUI 工作流程 |

---

## 4. 功能總覽（首頁＋九個功能分頁）

詳細用法在 [`guide.md`](guide.md)，下面是每個分頁有什麼、核心邏輯在哪。

- **影片**（`workflow.py`）：
  - 圖＋指令 → 幾秒影片，模型有 Wan 2.2 I2V（fp8／Q8／Q4／5B）、HunyuanVideo 1.5、LTX-2.5、MiniMax H3。
  - 首尾幀、補幀（RIFE／FILM）、放大。
  - 最下面是 WanGP「自動導演」，它是另一個 app，由 `wangp-windows.ps1` 安裝。
- **圖片**（`images.py`）：
  - 底模：SDXL 系（NoobAI、Illustrious、Pony、Juggernaut、LUSTIFY、BigLust、CyberRealistic Pony、epiCRealism XL、SDXL）、
    Z-Image Turbo、Anima、MOSS-Image、Kromoss、Qwen-Image 2.1 Edit。
  - ControlNet：SDXL 系＋Anima 的 LLLite，選單只列跟底模同一家的。
  - IP-Adapter：只限 SDXL，是不用訓練的一次性 LoRA。
  - 高解析重繪、放大、LoRA、角色包、畫風配方、畫師清單、提詞權重（Ctrl+↑↓）、提詞健康度。
  - 同一頁還有：
    - 漫畫分鏡（`comics.py`）：全彩，可照現成的一頁換角色重畫，這只能用 SDXL。
    - 看圖猜設定／反推（`inspect_image.py`、`reverse.py`）：讀 NovelAI、A1111、CivitAI 的中繼資料，
      看圖猜標籤，「照這樣做會最像」的配方，自動逼近。
    - 繪師實驗室（`artistlab.py`、`kaloscope.py`）。
- **素材庫**（`library.py`、`experiments.py`）：所有成品，以及固定 seed 的參數實驗。
- **提詞庫**（`posebook.py`、`promptbook.py`）：動作／姿勢庫，以及匯入使用者自己的範例。
- **短劇**（`shortdrama.py`、`runner.py`、`assemble.py`）：
  - 快速入口：上傳圖 → 選模型 → 打指令 → 生成。
  - 整集流程：分鏡表 → 每顆鏡頭的關鍵幀和影片 → 批次生成 → 接成一支，每顆鏡頭可以掛音檔。
- **訓練角色**（`training.py`）：
  - 從「我有一些圖」到可以直接執行的 kohya 等訓練設定。
  - 雲端訓練：在 Runpod 上用 kohya sd-scripts 訓練，再抓回本機。要勾同意才會開始。
- **LoRA**（`civitai.py`、`updates.py`）：搜尋並安裝 CivitAI 的 LoRA 和底模、檢查更新。
- **模型**（`registry.py`、`downloader.py`、`hfhub.py`）：
  - 下載影片模型、放大、補幀、ControlNet、看圖分析模型。
  - 也能貼 Hugging Face 網址匯入。gated 的倉庫要先在網站上按同意。
- **設定**：
  - 金鑰（存進 `.env`）、ComfyUI 參數、一鍵更新 ComfyUI。
  - 雲端 GPU 卡片：頁首有「在哪裡跑：本機／雲端」的開關。

另外還有拖檔案批次模式（`watcher.py`），以及執行使用者匯出的 ComfyUI 工作流程（`wfimport.py`）。

---

## 5. 開發歷程

細節請看 `git log`，每個 commit 訊息都寫了原因和查證方式。下面是主線：

- **2026-07**：repo 一開始是**東京餐廳訂位系統**（`prototype/`、`scraper/`），它是另一個專案，也是 repo 的預設分支。
- **2026-08-13～17　wan-video 誕生**：
  - Wan 2.2 圖生影片、模型選單與 app 內下載、Windows 教學。
  - 修好 PowerShell 5.1 讀不懂腳本的問題（因此有 BOM＋CRLF 規則）。
  - 文生圖、成品庫、CivitAI LoRA 瀏覽。
  - `update.bat`，後來改成「全有全無」，不會更新到一半。
  - 漫畫分鏡、看圖猜設定、提詞庫、角色包、畫師風格、NoobAI。
  - UI/UX 檢查、Codex 安裝腳本、姿勢庫、提詞權重。
- **2026-08-23**：
  - 官方參考圖庫、實驗模式（固定 seed、內容雜湊、盲測）、風格靈感庫、提詞合併與健康度。
  - **Codex 嚴格審查兩輪**（`docs/codex-review-brief.md`、`docs/review-response.md`、`docs/review-round2.md`），
    還用實測推翻了自己的一個說法。
- **2026-09-05～09**：
  - LTX-2.5（gated 下載）。
  - **短劇分頁**：先研究，再做分鏡、生成、接片、配音檔，跟 Codex 討論三輪。
  - 寫實真人線（底模、攝影配方）、角色 LoRA 訓練分頁。
  - MiniMax H3、Hugging Face 貼網址、匯入官方工作流程。
  - 一連串穩定性修正：ComfyUI 忙的時候被誤判斷線、進度卡在 100%……
- **2026-11-12～13**：
  - **雲端 GPU**：Runpod v2、agent、開機腳本、驗證門。
  - **反推**（圖 → 配方）、Z-Image Turbo、Anima、自動逼近、IP-Adapter、Qwen-Image Edit、雲端訓練 LoRA。
- **2026-11-25～27**：
  - **繪師實驗室**、`update-and-start.bat`、WanGP。
  - 一輪安全／可靠性檢查：`localonly.py` 擋跨站請求、下載前檢查空間、讀 NovelAI 和 CivitAI 的中繼資料。
  - 總手冊 `guide.md`。
  - **畫師辨識的實測**（f6bf47c，細節在 [`artist-id-test.md`](artist-id-test.md)）：
    - Kaloscope 3.0 用的是它沒看過的 492 張圖，涵蓋 60 位畫師。
    - 一張圖第一名就猜對 69%，三張 81%，五張 84%。
    - AI 生成的圖裡，提詞上的畫師只有 5% 出現在前五名。換句話說，AI 圖認不出它用的畫師標籤，這點要老實講。
    - 另外試過「AI 圖對照庫」，前五名 54%，**還沒做進 app**。
- **2026-12-18**：
  - 研究報告「專案升級盤點 2026-12」，是使用者的私人 Claude artifact：
    https://claude.ai/artifact/Dr2E8gi9Jnc5Z46fVqzsVe 。重點整理在第 7 節。
  - `move-to-drive.bat`（5aaa72c）。
  - **圖片升級**（a69f910）：
    - 新增 MOSS-Image、Kromoss。
    - Anima 改成 `@畫師` 寫法，加上 Anima 自己的 ControlNet-LLLite，ControlNet 依底模分家。
    - 雲端固定版本和測試用的節點結構升到 ComfyUI 0.49.2。
  - 同一天，使用者決定改用本機模式的新對話接手。

---

## 6. 驗證到哪裡（老實版）

**有做到的：**
- `tests/test_flow.py`：4096 項全部通過（2026-12-18，雲端 Linux）。
  涵蓋 API、工作流程、下載續傳、假 Runpod 規格檢查、腳本格式、前端接線等。
- 真的 ComfyUI 的**結構驗證**（送 `/prompt` 讓 ComfyUI 自己檢查，模型檔是空的佔位檔）：
  - 早期 0.33.0：154 種影片／圖片組合。
  - 0.45.0：Z-Image、Anima、Qwen Edit、IP-Adapter 等。
  - 0.49.2：MOSS-Image、Kromoss、Anima＋LLLite，以及 Z-Image、Anima、Illustrious＋SDXL ControlNet、
    Qwen Edit＋參考圖、存影片節點。
- 雲端開機腳本在 CPU 上實跑過：
  - 0.45.0 時：缺檔 → 上傳 → ComfyUI 看得到 → 經驗證門跑完。
  - 0.49.2 時：開機、三個節點套件載入、沒帶憑證被擋（401）、經驗證門跑完。

**沒做到的：**
- ~~沒有任何紀錄顯示這個專案的工作流程在 GPU 上真的生成過~~：2026-12-18 用自我檢測在使用者的
  RTX 3080 上跑過 9 個模型，全部成功（見最上面「最新狀態」）。只測了最小尺寸、最短長度、預設設定；
  LoRA、放大、補幀、更長的影片、其他底模還沒在 GPU 上跑過。
  （另外，使用者的素材庫裡有 2026-08 左右的 NoobAI 圖和 Wan Q4 影片，表示那時就生成過，只是沒有記錄下來。）
- 沒有實際租過 Runpod。
- `move-to-drive.ps1`、WanGP 的 Windows 腳本沒在 Windows 上跑過。
  雲端也沒辦法檢查 PowerShell 語法，因為自動模式的安全檢查不讓執行下載來的 pwsh。
  `install`、`start`、`update` 使用者實際用過。
- 10GB 跑不跑得動，多半是依檔案大小推算的。
- Anima 的「線稿」「塗鴉」兩支 LLLite 沒有官方範本，前處理該選哪個沒核對過。
- 各模型的成人內容能力：
  - Anima 有分級標籤。
  - MOSS-Image 官方負面提詞有 `nsfw`，這裡拿掉了。
  - 其他多半沒有公開資料，也沒實測。

---

## 7. 待辦（依 2026-12-18 的盤點報告，已完成的劃掉）

> **2026-12-18 第三輪的全面檢查在 [`review-2026-12-18.md`](review-2026-12-18.md)**：16 個程式弱點（素材庫超過 2000 筆會刪檔、
> 整集短劇 job id 遺失、worker 存檔失敗就死掉……）、可以加的模型（去字、上色、角色一致、動畫影片模型、配音）、
> 介面還沒做完的部分。**第 1～16 項都已修**（細節見該檔「已修」一節；第 16 項漫畫的字由「漫畫 → 動畫」處理，沒有框的狀聲字要下載對話框偵測模型才拿得掉）。

**P0 先做：**
- ~~**本機自我檢測**：一鍵讓每個已下載的模型生一張小圖或一秒影片，回報成功與否、耗時、顯存。~~
  2026-12-18 做好並實跑過，結果在最上面「最新狀態」。
- ~~ComfyUI 升到 0.49.x~~（雲端已固定 0.49.2，本機更新時會 git pull）。
- ~~**顯存建議改成 Dynamic VRAM**~~：2026-12-18 第二輪改完（見「最新狀態」的「第二輪」）。
  ComfyUI 0.16 起 NVIDIA 預設開著，放不下的權重自動從記憶體串流。
  - ~~據說 `--normalvram` 會關掉它~~：查過原始碼，不會；會關掉的是 `--novram` 等。
  - 還沒做：沒有其他 GPU 工作時，拿掉 `--lowvram` 實測一輪，確認時間一樣。
- Anima 升級包：
  - ~~LLLite~~、~~繪師實驗室認得 `@` 寫法~~。
  - **Anima-2.9B 沒做**：它的文字編碼器要作者自己的 ComfyUI 節點，核心 ComfyUI 只支援 0.6B。
    要不要裝那個自訂節點，問使用者。
- **影片路線改版**：
  - 社群已從 Wan 2.2 轉到 MiniMax H3：近 30 天新 LoRA 277 比 12。
  - H3 改成雲端預設，加社群量化、Turbo LoRA、長鏡頭；Wan 2.2 留作本機路線。
  - 更正 README 裡「Wan 2.2 的 NSFW 生態最完整」。

**P1 接著做：**
- ~~MOSS-Image／Kromoss~~。
- **Kaloscope Style Adapter**：在 MOSS／Krea 2 上直接用參考圖決定畫風，不用一組一組試畫師。
- **短劇聲音**：
  - ACE Music 配樂（ComfyUI 0.49 原生支援）。
  - 一個能在頁面上直接用的配音，含台灣腔，例如 BreezyVoice。
  - LTX-2.5 用聲音生對嘴鏡頭。
- 影片放大（FlashVSR 當預設、SeedVR2 當高品質）、BiRefNet v2 去背、去閃爍。
- **本機 LLM**（Qwen4-35B-A3B 或 Gemma 4）負責提詞、反推、劇本，取代送雲端的步驟，成人內容就不用出門。
  （反推的整句描述 2026-12-19 先用已裝的 Qwen3.5 9B 做了；Qwen4 使用者決定等 ComfyUI／Comfy-Org 官方支援再加。）

**P2 有空再做：**
- 「官方範本執行器」：讓 LTX-2.3、Wan S2V／Animate、Qwen3-TTS、CosyVoice 3 這些「只下載」的模型能直接跑。
- FLUX 3 klein（本機改圖、多張參考）、Krea 2、Ideogram 4.6、MiniMax H3 Image（雲端）。
- 訓練分頁加 H3、Anima、MOSS、Krea 2 的預設。
- 下載加速（hf_xet 多連線）、模型分頁的「社群最近在用什麼」、~~新的標籤器~~（2026-12-19 加了 PixAI v1.0）。
- 把「AI 圖對照庫」（前五名 54%）做進 app。

報告裡的數字（LoRA 數、檔案大小、顯存）是 2026-12-18 查的，做之前要重新查證。

---

## 8. 做過的決定和原因

- **Anima 的 ControlNet**：用核心 ComfyUI 0.49 的 `ModelPatchLoader`＋`AnimaLLLiteApply`，照官方範本：
  - 萬用 v2 先 Canny（0.17／0.45）再反白。
  - 強度上限 2。
  - LLLite 掛在載入模型之後、LoRA 之前。
  - 漫畫模式只能用 SDXL 的 ControlNet。
- **MOSS-Image**：照官方範本，25 步、CFG 2.5、er_sde。官方負面提詞的 `nsfw` 拿掉。
  Kromoss 的 8 步 LoRA 是實驗性的。
- **畫師辨識**：結果要照實測講（第 5 節），不要誇大。
- **IP-Adapter**：只給 SDXL，不提供 FaceID。
- **雲端**：成人內容會經過使用者自己租的機器，這點寫在 README 的隱私段落。
  金鑰只送各自的網域，Runpod key 不進機器。
- 雲端對話裡安全檢查擋掉的事，**本機也不要繞過**：
  - 用鏡像站讀 X／Twitter。
  - 執行下載來的外部程式碼。
- 研究報告**刻意不收**換臉、真人替換、真人對嘴（見 `CLAUDE.md` 界線）。

---

## 9. 文件地圖

| 檔案 | 內容 |
| --- | --- |
| `README.md` | 總覽：模型、硬體、安裝、每個功能、界線、出問題時 |
| `docs/guide.md` | 使用手冊：從安裝到每個分頁，給使用者看的 |
| `docs/start-here.md` | 給完全新手：底模、LoRA、畫風配方是什麼 |
| `docs/windows-tutorial.md` | Windows 安裝每一步 |
| `docs/faq.md` | 常見問題（金鑰、ComfyUI 更新、LoRA 共存…） |
| `docs/video-models.md` | 影片模型與 gated 下載 |
| `docs/short-drama.md` | 短劇做法與研究 |
| `docs/photoreal.md` | 寫實真人線與角色訓練 |
| `docs/artists.md`、`docs/artist-id-test.md` | 畫師清單；畫師辨識實測 |
| `docs/experiments.md`、`docs/style-library.md`、`docs/pose-library.md`、`docs/prompt-weights.md` | 各功能教程 |
| `docs/reference-art.md`、`docs/character-packs.md`、`docs/comic-restage.md` | 參考圖、角色包、漫畫重畫 |
| `docs/codex-mcp.md`、`docs/codex-review-brief.md`、`docs/review-*.md`、`docs/spec-review.md`、`docs/refs-review.md` | Codex 設定與歷次審查紀錄 |
