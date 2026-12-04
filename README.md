# ArcLog 練投紀錄員

手機架好、按「開始練投」、投完按停止，ArcLog 自動找出每一球，算出**命中率**和**每一球的入框角度**。
不用點籃框、不用標記；上傳現有的影片也一樣自動。自動結果錯了才需要手動修正。

這是政大「計算思維與人工智慧應用導論」的小組專題，使用對象是籃球隊的球員。
做法參考市面上的投籃分析系統常用的指標：入框角度以 45 度為參考值。
單支手機側拍只量得準入框角度，所以這個工具**不量**投籃的深度和左右偏差。

- **影片只在你的手機或電腦上處理，不會上傳到任何地方。** 網站是純靜態網頁，沒有後端。
- 沒有影片也可以先試：首頁的「看示範」用電腦畫出來的練投（可以選側面、斜 45 度、投籃者正後方，背景有別人在投籃），
  每一球的真實角度和進球與否都是已知的。示範用的偵測是**模擬的**，不是真的模型。
- **實拍驗證到哪裡（2026-12-04）**：45 支人工分類「進球／沒進」的片段，全自動（不點籃框）找到出手 39 支、出手和進球都對 32 支。
  這些片段幾乎都來自同一個室外球場、手持拍攝，所以不代表換場地的表現；**入框角度還沒有任何實拍驗證**，對打也還做不好。
  細節和限制在 [`docs/EVAL.md`](docs/EVAL.md) 第 5 節、[`docs/REAL_FOOTAGE_2.md`](docs/REAL_FOOTAGE_2.md)。鏡頭角度分級的門檻仍然是由模擬定的。
- **自動模式現在用三類別模型（球、籃框、籃板）**，會自己找籃框，不用點兩下。它是用公開資料集訓練的，籃板的標註是 AI 補的（[`models/MODEL_CARD.md`](models/MODEL_CARD.md)）。
  找不到籃框時才會請你在畫面上點兩下。手動工具（「進階」）的自動偵測仍然用原本只認得球的模型。
- **請用腳架**：手持拍的影片，網站會用籃框當基準把鏡頭的移動扣掉並提醒你，但角度會比較不準，鏡頭轉到看不到籃框時球會漏掉。

## 它做什麼

### 自動模式（預設）

1. **開始練投**：在網站裡直接開相機錄影。畫面有引導框（籃框放這裡、投籃的人整個入鏡、橫拿手機），
   開始之前會先確認找得到籃框，並顯示目前的鏡頭角度等級。邊錄邊偵測，按停止後直接出報告；
   即時偵測跟不上時，對錄好的影片補分析並顯示預計要等多久。錄影每秒一段存進這台裝置的瀏覽器（IndexedDB），
   分析失敗或頁面當掉時影片不會丟，首頁可以重新分析或下載。
2. **上傳影片**：一樣自動。
3. **自動校正**：由偵測到的籃框（多幀取穩定值，畫面裡有好幾個籃框時選最大、最穩定的那個）推算籃框位置和比例。
4. **自動判斷鏡頭角度**：由籃框和籃板的偵測框用針孔相機推算相機的位置，把球換到投籃平面上（偏角和透視一起修掉）。
   偏離側面 30 度以內完整報告；30 到 60 度標「誤差較大」；超過 60 度（投籃者正後方、正前方）只給出手數和命中率，不給入框角度。
   門檻由模擬定（[`docs/EVAL.md`](docs/EVAL.md) 4.4）。
5. **自動分球**：只留往你這個籃框投的球（靠近籃框時要有實際的偵測點、球的大小要對得上），運球、傳球、別的籃框的球都濾掉。
   進球判定看**過框之後的運動**：被球網拖慢、被網子擋住後在下面出現是進球；照自由落體掉下去（從籃框旁邊或後面經過、麵包球）、
   彈出來是沒進；看不清楚的標「？」請你確認。
6. **報告**：最上面先講結論（命中率、平均角度、穩定度、前後半），再來是鏡頭角度等級的說明，然後每一球可以點開看軌跡疊圖，
   錯了才按「修正」（改進球與否、刪除、重新標點）。

### 手動工具（「進階」裡）

1. **載入影片**：手機拍的 MP4／MOV。逐幀定位以影片檔裡的時間戳為準（可變幀率也沒問題）。
2. **校正**：在畫面上點籃框的前緣和後緣。籃框內徑 45 公分用來換算比例。
   水平方向預設由兩點連線扣掉透視造成的傾斜得到（假設用手機 1 倍鏡頭拍）；
   也可以改成多點一條鉛直的邊（例如籃板側邊）當基準，這樣不需要焦距假設（怎麼選見[拍攝指南](docs/SHOOTING_GUIDE.md)）。
3. **半自動標記**：每一球點 4 到 6 個球心，程式擬合出軌跡並疊在畫面上讓你確認。
   入框角度＝球下降通過籃框平面那一點，軌跡的切線和水平的夾角。
4. **自動偵測**：在瀏覽器裡用 ONNX 模型逐幀找球（WebGPU 優先，不支援時用 WASM），把偵測點串成軌跡，
   每一球給一張確認卡，可以接受、修正或刪除。模型載入失敗或找不到球時，退回半自動。
5. **報告**：出手數、命中率、入框角度的平均和標準差、每球角度的散點圖、前半和後半的比較、幾句白話摘要。
   可以匯出 CSV 和報告圖片。
6. **歷次紀錄**：存在瀏覽器本機，可以看趨勢、匯出匯入備份。
7. **匯出標註包**：把標記結果匯出成 JSON，之後用來訓練更準的偵測模型。

## 架構

```mermaid
flowchart LR
  subgraph 瀏覽器["web/　靜態網站（部署到 Vercel）"]
    V[影片] --> F[逐幀讀取<br>WebCodecs / &lt;video&gt;]
    F --> C[校正籃框]
    C --> M[半自動標記]
    C --> A[自動偵測<br>Web Worker + onnxruntime-web]
    M --> K[core/ 純函式<br>擬合・入框角度・進球判定]
    A --> K
    K --> R[報告・歷次紀錄]
    M --> B[標註包 JSON]
  end
  subgraph 電腦["Python"]
    T[tools/analyze.py<br>長影片 → CSV＋檢查影片]
    D[training/build_dataset.py] --> TR[training/train.py<br>或 Colab notebook]
    TR --> E[training/export_onnx.py]
    EV[training/evaluate.py] --> EM[docs/EVAL.md]
  end
  B --> D
  E --> O[(models/*.onnx)]
  O --> A
  O --> T
  O --> EV
  T -->|CSV| R
```

| 資料夾 | 內容 |
|---|---|
| `web/` | 靜態網站：純 HTML、CSS、原生 JavaScript（ES modules），沒有 build 步驟、不使用 CDN。Vercel 的根目錄設在這裡 |
| `web/js/core/` | 不碰 DOM 的純函式：籃框座標、拋物線擬合、入框角度、進球判定、軌跡追蹤、統計、CSV、標註包 |
| `web/vendor/` | 第三方檔案（onnxruntime-web、Mediabunny），下載後一起提交，來源和雜湊值見 [`web/vendor/README.md`](web/vendor/README.md) |
| `arclog/` | Python 程式庫，和 `web/js/core/` 一一對應（同樣的算法、同樣的運算順序） |
| `tools/` | 指令工具：`analyze.py`（分析長影片）、`serve.py`（本機預覽）、`check_staged.py`（提交前檢查）、`camera_study.mjs`（鏡頭擺位模擬） |
| `training/` | 資料轉換、訓練、評估、匯出模型的腳本，和一份 Colab notebook |
| `models/` | 匯出的 ONNX 模型、模型清單、[模型卡](models/MODEL_CARD.md)。`tools/sync_models.py` 會複製一份到 `web/models/` |
| `tests/` | 測試。`tests/vectors/` 是 JavaScript 和 Python **共用**的測試向量，確保兩邊算出來的角度一致 |
| `docs/` | [實作計畫](docs/PLAN.md)、[拍攝指南](docs/SHOOTING_GUIDE.md)、[資料與隱私](docs/DATA.md)、[評估結果](docs/EVAL.md)、[實拍影片第二批的清單與結果](docs/REAL_FOOTAGE_2.md)、[接下來要做的事](docs/NEXT_STEPS.md) |

## 在電腦上預覽

需要 Python 3.10 以上。指令都是 Windows PowerShell 用的，一行一個。

```powershell
python tools/serve.py
```

用 Chrome 打開 http://127.0.0.1:8000 ，按「示範模式（不用影片）」。

不要直接點兩下打開 `web/index.html`：瀏覽器不允許從檔案路徑載入程式模組和模型。
`tools/serve.py` 也會送出讓多執行緒運算可以啟用的標頭（和部署到 Vercel 時相同）。

## 部署到 Vercel

1. 到 https://vercel.com 用 GitHub 帳號登入，**Add New… → Project**，匯入這個 repo。
2. **Root Directory** 按 Edit，選 **`web`**。
3. **Framework Preset** 選 **Other**；Build Command、Output Directory 都留空。
4. 按 **Deploy**。

之後 push 到 `main` 會自動重新部署。自訂網域之後在 Vercel 的 Settings → Domains 綁定即可，repo 裡不需要 `CNAME` 檔。
更詳細的步驟（含手機實測清單）在 [`docs/NEXT_STEPS.md`](docs/NEXT_STEPS.md)。

## 用指令工具分析長影片

十分鐘以上的影片建議在筆電上用指令工具處理。它用同一個模型、同一套軌跡邏輯，輸出和網站相同格式的 CSV，以及一支疊了軌跡的檢查影片。

```powershell
python -m pip install -r requirements.txt
```

```powershell
python tools/analyze.py "D:\影片\練投.mov" --hoop 1403.5,412.0,1538.2,410.6
```

`--hoop` 是籃框前緣和後緣的像素座標。在網站上載入同一支影片並完成校正後，報告頁最下面會直接給你整行指令
（校正時選了「垂直參考線」的話，指令會多一段 `--level vertical --vertical x1,y1,x2,y2`）。
輸出的 CSV 可以用網站首頁的「匯入 CSV」看報告。

## 訓練偵測模型

階段 A、B 的模型只找籃球；自動模式用的階段 B3、C 另外找籃框和籃板。每個階段產出一個可以互相比較的模型：

| 階段 | 資料 | 狀態 |
|---|---|---|
| **A** 預訓練基準 | 直接用 COCO 預訓練權重的 sports ball 類別 | 已完成；手動工具的自動偵測和 `tools/analyze.py` 用它（**只有球，沒有籃框、籃板**） |
| **B** 公開資料訓練（只有球） | Roboflow Universe 上 CC BY 4.0 授權的籃球資料集 | 沒有訓練（直接做了三類別的 B3） |
| **B3** 三類別（自動模式） | 球、籃框、籃板：Basketball Detection v6（CC BY 4.0）；球和籃框是資料集作者標的，**籃板由老師模型（OWLv2）補標** | **已訓練（2026-12-04，在自己的電腦上），網站自動模式的預設**。資料集實際下載核對的結果和原本的推測不一樣，見 [`docs/DATA.md`](docs/DATA.md) 4c |
| **C** 自有資料微調 | 自己拍的 9 支對打影片，**由老師模型自動標註、物理規則過濾，沒有人工修正**（`training/auto_label.py`） | 已訓練，可以在選單裡選；**沒有比 B3 好，所以不是預設**（[`docs/EVAL.md`](docs/EVAL.md) 5.1） |

```
影片＋標註包 ──build_dataset.py──▶ 訓練資料（以影片為單位切成訓練／驗證／測試）
                                      │
              check_overlay.py ◀──────┤  隨機抽樣把框疊在畫面上，用眼睛確認沒有錯位
                                      ▼
                                  train.py ──▶ best.pt ──export_onnx.py──▶ models/*.onnx ──▶ 網站、analyze.py
                                                                                │
            同一批測試影片 ──────────────────────────────── evaluate.py ◀──────┘──▶ docs/EVAL.md
```

- **在自己的電腦上自動標註再訓練**（2026-12-04 這次的做法，需要 NVIDIA 顯示卡）：步驟寫在 `training/auto_label.py` 最上面的說明。
  公開資料集用 `training/fetch_public.py` 下載，金鑰只從環境變數 `ROBOFLOW_API_KEY` 讀，不寫進任何檔案。
- **在 Colab 上訓練**（沒有 NVIDIA 顯示卡時）：
  [`training/arclog_train.ipynb`](training/arclog_train.ipynb) 從安裝套件到下載結果一次跑完，每一格前面都有中文說明。
- **在自己的電腦上訓練**（有 NVIDIA 顯示卡時）：

  ```powershell
  python -m pip install -r training/requirements.txt
  ```

  ```powershell
  python training/train.py --stage B --data datasets/public_ball/data.yaml
  ```

- 評估以**影片**為單位切分資料，同一支影片的畫面不會同時出現在訓練和測試。
  量的是飛行中的球的 recall／precision，以及自動流程算出的入框角度和人工標記的差距。結果寫進 [`docs/EVAL.md`](docs/EVAL.md)。

沒有實拍影片時，可以用合成畫面把整條流程跑一次（[`docs/EVAL.md`](docs/EVAL.md) 第 2 節）。那只能證明流程沒壞，**不代表真實準確度**。
這條路已經在開發用的電腦（只有 CPU）上跑完一次：合成影片 → 資料集 → 訓練 1 輪 → 匯出 → 評估 → 網站載入新模型並偵測到球。

## 測試

```powershell
npm install
```

```powershell
python -m pip install -r requirements.txt -r requirements-dev.txt
```

| 指令 | 內容 |
|---|---|
| `npm test` | JavaScript 單元測試：純函式、共用測試向量、鏡頭擺位模擬 |
| `python -m pytest` | Python 測試：同一份測試向量（和 JavaScript 的結果比對到小數第六位）、影片讀取、模型、資料集工具 |
| `npm run test:e2e` | 用真的 Chrome 開網站跑完整流程（需要電腦裝有 Chrome；約 12 分鐘。合成資料的模型還沒訓練出來時，`pipeline.e2e.mjs` 的 2 項會自動跳過）。`automode.e2e.mjs` 用 Chrome 的假相機播合成畫面測「開始練投 → 停止 → 報告」，第一次會在 `data/e2e-feed/` 產生約 350 MB 的測試影片（不提交）；上傳影片那一項需要 ffmpeg |
| `node tools/camera_study.mjs --auto` | 自動模式的鏡頭角度模擬（`docs/EVAL.md` 4.4 的數字），約 5 分鐘 |
| `node tests/gen_vectors.mjs --check` | 確認測試向量和目前的程式一致 |
| `python tools/check_staged.py` | 提交前檢查暫存區沒有影片、人像、權重、金鑰 |

## 資料與隱私

這是公開的 repo。**實拍影片、抽出的畫面、任何含人像的檔案都不可以提交**；只提交程式、文件、合成素材和模型。
網站內錄影的影片只存在那台裝置的瀏覽器裡（IndexedDB），不會上傳；分析完成後下次回到首頁會自動刪掉，還沒分析完的會保留到你處理為止。
影片請放在 repo 以外，拍攝和使用前要取得球員和教練的同意。細節在 [`docs/DATA.md`](docs/DATA.md)。

## 授權

本專案以 **GNU AGPL-3.0** 釋出（[`LICENSE`](LICENSE)），因為偵測模型使用 Ultralytics YOLO。

| 項目 | 授權 | 備註 |
|---|---|---|
| 本專案的程式和文件 | AGPL-3.0 | |
| Ultralytics YOLO26n 模型與預訓練權重 | AGPL-3.0 | `models/` 裡的 ONNX 由它匯出或接著訓練 |
| COCO 資料集（階段 A 的訓練資料） | 標註 CC BY 4.0；影像各有授權 | cocodataset.org |
| Basketball Detection v6（Hooper，Roboflow Universe） | CC BY 4.0 | 階段 B3、C 的訓練資料：ball、hoop 類別；籃板由 OWLv2 補標 |
| shot（XINGHANs Workspace，Roboflow Universe） | CC BY 4.0 | 只有還原比例後球是圓的影像留作公開資料的測試組，沒有進訓練 |
| OWLv2 large（Google） | Apache-2.0 | 只在離線自動標註時當老師模型，不放進網站 |
| YOLO26x（Ultralytics，COCO 預訓練） | AGPL-3.0 | 只在離線自動標註時當老師模型，不放進網站 |
| onnxruntime-web 1.31.1 | MIT | `web/vendor/ort-1.31.1/` |
| Mediabunny 1.65.2 | MPL-2.0 | `web/vendor/mediabunny-1.65.2/`，未修改 |

資料集的網址、版本和標示出處的文字在 [`docs/DATA.md`](docs/DATA.md) 第 4 節。

## 限制

- **入框角度的實拍準確度未知。** 所有的角度誤差數字都來自合成畫面或幾何模擬；實拍只驗證了「有沒有找到出手」和「進球判定」
  （45 支片段，幾乎都是同一個室外球場；[`docs/EVAL.md`](docs/EVAL.md) 第 5 節）。
- **對打還不能用**：9 支對打影片只找到很少的出手（沒有答案，算不出漏幾成）。流程是為一個人練投設計的。
- **手持拍攝**：會用籃框當基準扣掉鏡頭的移動，但實拍上看不出這個補償有穩定的幫助，角度也會比較不準。請用腳架。
- **進球判定比較常把進球判成沒進**（實拍 15 支進球裡判錯 3 支）。
- **三類別模型的訓練資料有一部分是 AI 標的**：公開資料的籃板、自己影片的全部標註都沒有人工確認。
- **自動模式假設投籃方向和籃板垂直**：從側翼投時，鏡頭越斜誤差越大（模擬：投籃方向差 8 度、鏡頭偏 49 度時差 4.4 度）。
- **iPhone 上的相機錄影沒有實機測過**：頁面切到背景或鎖定螢幕時 iPhone 會暫停相機，處理速度和記憶體限制也只查了資料（`docs/PLAN_AUTO.md` 2.2）。
- **手機擺位會造成系統性的偏差**：鏡頭往上仰、沒有對準正側面時，角度會差 0.5 到 3 度，而且程式修不掉。請照[拍攝指南](docs/SHOOTING_GUIDE.md)架設。
- **進球判定只是建議**：側拍看不到左右偏差，涮框、擦板只能猜，所以每一球都可以一鍵改正。
- **iPhone／Safari 沒有實機測過**（開發環境是 Windows 上的 Chrome；手機尺寸和相機錄影是用 Chrome 模擬的）。
- 階段 A 的模型不是為了遠距離的小球訓練的，在實拍影片上可能漏球；這時請用半自動標記。

## 參考資料

設計時查證過的文件（瀏覽器的逐幀定位行為、模型匯出參數等）：

- Ultralytics 文件：YOLO26 模型、訓練參數、ONNX 匯出參數 — https://docs.ultralytics.com/
- onnxruntime-web：WebGPU 與 WASM 後端、多執行緒需要的跨來源隔離 — https://onnxruntime.ai/docs/tutorials/web/
- Mediabunny 指南：讀取影片、封包時間戳、解碼 — https://mediabunny.dev/guide/introduction
- `requestVideoFrameCallback()`：web.dev 的介紹 https://web.dev/articles/requestvideoframecallback-rvfc 、規格 https://wicg.github.io/video-rvfc/
- HTML 規格的 seeking 行為 — https://html.spec.whatwg.org/multipage/media.html#seeking
- 瀏覽器支援情況：https://caniuse.com/mdn-api_htmlvideoelement_requestvideoframecallback 、https://caniuse.com/webcodecs
- Chrome 的 HEVC 解碼支援 — https://chromestatus.com/feature/5186511939567616
- WebKit 部落格：Safari 16.4、17.4 的 WebCodecs 支援 — https://webkit.org/blog/
- Apple 文件：自動調整錄影幀率（`isAutoVideoFrameRateEnabled`）— https://developer.apple.com/documentation/avfoundation/
- Roboflow Universe 的資料集頁面（網址見 `docs/DATA.md`）

查證的結論和依此做的設計決定寫在 [`docs/PLAN.md`](docs/PLAN.md) 第 2 節。
