# designctl

**為高併發晶片開發打造的 AI 原生設計資料管理系統。**

[English](README.md) · [日本語](README.ja.md) · [繁體中文](README.zh-TW.md)

designctl 是一個小型控制平面：讓多個 AI 代理能同時在同一個晶片專案上並行工作、不會互相覆蓋成果，同時保留一個「給人審查與核准」的位置。

它不是 Git 的替代品。Git 管理程式碼，**designctl 管理設計資料**：netlist、cellview、layout 產物、模型、模擬 deck。每個物件都有內容尋址的版本、寫入租約、可重建的快照、可稽核的證據，以及人類可讀的審查頁面。

狀態：**MVP (v0.12.0)**。檔案/套件、合併預覽+衝突偵測的分支、含 wait/takeover 的 checkout、revert/回滾、含驗證的備份/還原、門檻、角色、快照 diff、GC。單節點。適合代理編排與早期多代理實驗；還不是生產級簽核系統。

## 為什麼需要

一位工程師加幾個代理，用目錄和 `git` 就夠了。**一群代理**就不夠：

- 兩個代理同時改同一份 netlist，其中一個悄悄勝出；
- 引用了一個模擬結果，卻不知道是哪個版本產生的；
- 「回到實驗 7 之前」只能翻資料夾；
- 人看不出「改了什麼、誰改的、有沒有被審查」。

商業設計資料管理（ClioSoft SOS、IC Manage、DesignSync、Perforce Methodics）是為人類團隊解決這些問題的，但以 GUI 為主、要授權、很重。代理需要的是相反的東西：JSON API、快速租約、內容雜湊、機器可讀的歷史。人只需要一件事：看得懂的審查畫面。

designctl 就是補上的這一層：**機器優先、人可檢查**。

## 功能

| 能力 | 說明 |
|---|---|
| 專案 / block / 物件 | 把晶片專案整理成 block 與受版本控制的物件（任意路徑） |
| **套件（package）** | 把 cellview/多檔案物件當成單一物件原子檢入/檢出；快照、diff、restore 以成員為單位 |
| **回歸門檻（gate）** | 專案門檻命令必須在 checkin 前通過；快照晉升可要求最新一次通過 |
| 版本 | 每次 checkin 產生不可變的內容尋址版本（sha256） |
| **寫入租約** | 以 (object, branch) 為單位，一個寫者；TTL 租約；第二個寫者得到 409（含持有者/到期）；可用 `wait_seconds` 阻塞等待 |
| **租約接管** | 管理員可從停止/卡住的代理接管租約（稽核、記錄原持有者） |
| **合併預覽** | `merge/preview` 在寫入前回報 fast-forward 或衝突與 3-way diff |
| **唯讀 checkout** | `mode=read` 不取鎖即可展開；審查者/平行讀取不阻塞寫者 |
| **批量 checkout** | `paths=[...]` 一次鎖多個物件；衝突時全部回退 |
| **指定版本 checkout** | `rev=N` 展開任一歷史版本（檢視或重做） |
| **未變更 checkin** | 內容相同時釋放租約、不產生新版本 |
| **樂觀 checkin** | `checkin` 必須帶 `base_rev`；版本已前進就 `409`，不會無聲覆蓋 |
| **快照** | 不可變的 `path -> revision` manifest；restore 重建目錄並逐一驗證 sha256 |
| **PDK 選項掃描** | `pdk scan` 從 LEF/tech/model 提出金屬層/切割層/電容候選，附 file:line 證據（使用前需確認） |
| **Gate 製程要求** | Gate 可要求製程版本/代號/選項/角點；不符的 check-in 回 409 |
| **定時備份與通知** | `contrib/designctl-backup.*`：每小時、含驗證、保留份數（可鏡像）；gate 失敗/製程不符/合併衝突/簽核會產生通知（`GET /notifications`，可 webhook） |
| **唯讀 PDK 註冊表** | PDK 由 admin 一次性登錄（root、關鍵檔+sha256、版本、允許選項：金屬層/MIM 電容等）；設計者與代理只能使用 |
| **專案綁定製程（PDK）** | 每個專案绑定自己的製程/PDK（名稱、版本、路徑、角點）；sim 版本與快照會標記所用製程 |
| **類比庫分類** | 可定義 `circuit` / `tb` / `sim` 庫；sim 版本以 `refs` 釘住所用的 circuit/tb 版本 |
| **變更註記（Markdown）** | 每個版本可附 Markdown 註記（問題/需求/改動/原因/驗證），可依版本查詢、審查頁顯示 |
| **證據** | 把模擬/驗證結果掛到 ticket 與版本上 |
| **機器上下文** | `GET /context` 回傳精簡狀態包（物件、租約、快照、證據）給 LLM |
| **人類審查** | `/review?project=...` HTML 頁面：變更、快照、簽核；`POST /signoff` 記錄核准 |
| **角色化 token** | `admin / writer / reviewer / reader`；代理寫入、人類審查/簽核、觀察者唯讀 |
| **分支** | 從 main 開分支；分支各自擁有 head、checkout、版本、快照，與 main 並行 |
| **衝突偵測合併** | 只有分支變更時 fast-forward；兩邊都改同一物件時回報衝突（可用 `strategy=source`） |
| **租約續期** | `POST /lease/renew` 讓長時間任務延長 TTL |
| **revert / 回滾** | `revert` 把單一物件退回舊版本（產生新版本）；`rollback` 把專案退回快照（commit/checkout） |
| **快照 diff** | 比較兩個快照（物件/套件/成員）的差異 |
| **儲存 GC** | 未被引用的 blob 回收（dry-run/apply） |
| **稽核 + 狀態** | 所有寫入記錄；`GET /status` 回報數量/租約/容量 |
| **無授權、無守護進程動物園** | 一個 Python 3.9+ 進程、SQLite、本地檔案；筆電可跑 |

## 快速開始

```bash
git clone https://github.com/<you>/designctl.git
cd designctl

# 啟動伺服器（首次會建立 token 於 ~/.config/designctl/token）
python3 designctl.py
# designctl on http://127.0.0.1:3091 store=~/.local/share/designctl/store

# 另一個終端
export DESIGNCTL_URL=http://127.0.0.1:3091
export DESIGNCTL_TOKEN=$(cat ~/.config/designctl/token)
CLI=./bin/designctl
```

端到端示範（隔離儲存、隨機埠）：

```bash
./examples/demo.sh
```

### 多代理最小範例

```bash
$CLI init chip
$CLI block chip amp

# 代理 A：建立物件並 checkin 版本 1
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --create
#   -> {"workspace_file": ".../workspaces/T1/amp/netlist.scs", ...}
# 編輯工作區檔案後：
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "initial netlist"
#   -> {"rev": 1, "sha256": "a2e7..."}

# A 仍持有租約時，代理 B 要求同一物件
$CLI checkout chip amp/netlist.scs --actor B --ticket T2
#   -> 409 object locked by A ticket=T1 until ...

# A 編輯期間版本被推進：舊 base 被拒
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "stale"
#   -> 409 conflict: current rev is 1, expected 0
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 1 -m "bias tweak"

# 里程碑：快照 + 驗證式還原
$CLI snapshot chip exp1 --actor A
$CLI restore-snapshot chip exp1
#   -> {"verified": 1, "mismatches": []}

# 證據 + 人類簽核
$CLI evidence chip --ticket T1 --kind sim --payload '{"gain_db": 60.2, "spec": "pass"}'
$CLI signoff chip exp1 --actor human-syc --decision approved -m "reviewed"
```

人類審查頁：`http://127.0.0.1:3091/review?project=chip`。

## 並行模型

1. **寫入前先取租約**。`checkout` 取得 TTL 租約（預設 900 秒）；第二個寫者得到 `409`，直到租約釋放、續租或到期。
2. **帶 base 才能 checkin**。`checkin` 攜帶 `base_rev`；物件已前進就 `409`，代理必須重新讀取再試。
3. **用快照，而不是「複製整個資料夾」**。快照是遞迴的 `path -> {rev, sha256}` manifest；`restore` 重建到目錄並逐一驗證 blob 雜湊。
4. **內容尋址 blob**。相同內容只存一份；版本不可變；還原可驗證。
5. **證據是資料，不是文章**。結果（模擬、DRC/LVS 日誌、量測）是掛在 ticket + 專案上的 JSON 證據；審查看證據，不看代理的自述。
6. **全量稽核**。所有寫入都經伺服器記錄。

## 套件與門檻

**套件**是以目錄表示的單一設計物件（一個 cellview 是多個檔案的集合）。checkin 會原子地快照所有成員，checkout 會展開成員，diff 列出新增/刪除/修改的成員，restore 逐一驗證成員雜湊。

```bash
$CLI checkout chip amp/cv/amp_sch --actor A --ticket T1 --create --kind package
$CLI checkin  chip amp/cv/amp_sch --actor A --ticket T1 --base 0 -m "cellview v1"
$CLI diff     chip amp/cv/amp_sch --a 1 --b 2
$CLI snapshot chip cellview-v1 --actor A
$CLI restore-snapshot  chip cellview-v1
```

**門檻**是 checkin 前執行的專案命令，必須輸出一行 JSON：`{"pass": true|false, "metrics": {...}}`。結果存為 `gate` 證據；未通過就不會產生新版本。快照晉升可要求「最後一次變更後有通過紀錄」。

```bash
$CLI gate set chip --command 'python3 scripts/regress.py' --actor human
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 3 -m "fix"
$CLI snapshot chip milestone-2 --actor A --require-gate
```

## PDK 選項掃描

註冊前可掃描 PDK，取得重要選項與證據：

```bash
designctl pdk scan /home/syc/pdk/tsmc180bcd_gen2
```

回傳金屬層、切割層、電容候選與 file:line 證據（啟發式，註冊時由人確認）。

## Gate 製程要求

```bash
designctl gate set chip --command "run_regression.sh" \
  --require-version v1p6b --require-process-code T18BCD \
  --require-option metal_stack=1P6M --require-option mim_cap=MIM_2fF \
  --require-corners tt,ff,ss
```

不符的 check-in 回 `409 process check failed` 並產生通知。只給 `require`（command 空）也可，作為純製程守門。

## 定時備份與通知

```bash
systemctl --user enable --now designctl-backup.timer
designctl notifications --project chip --since 1796900000
```

設定 `DESIGNCTL_WEBHOOK` 時以 JSON POST 通知並記錄配送狀態。備份 env：`DESIGNCTL_BACKUP_ROOT` / `DESIGNCTL_BACKUP_KEEP` / `DESIGNCTL_BACKUP_MIRROR`。

## PDK 是唯讀、需確認的輸入

PDK **不可透過 designctl 修改**，也不是任何人都能登錄。

- `pdk register` 僅 **admin**：名稱（製程代號）、版本、root、關鍵檔案（記錄 sha256）、允許的 **選項**（金屬層、MIM 電容…）。
- 專案製程必須明示**版本**並選擇選項（非法值被拒）。例：`metal_stack=1P6M`、`mim_cap=MIM_2fF`。
- `process set` 僅 **admin**，並記錄 `confirmed_by`/`confirmed_at`（明確確認「本專案用此 PDK 版本+選項」）。
- 登錄後 PDK 檔案若被改動，會以 **sha256 漂移**偵測，重新確認前 check-in 回 409；刻意覆寫需 `force_pdk` + 變更註記說明。
- PDK 檔案本身不入庫，只記路徑與雜湊。

```bash
designctl pdk register tsmc180bcd_gen2 v1p6b --root /home/syc/pdk/tsmc180bcd_gen2 \
  --files=/home/syc/pdk/.../c018.scs \
  --option metal_stack=1P5M,1P6M --option mim_cap=MIM_1fF,MIM_2fF
designctl process set chip --name tsmc180bcd_gen2 --version v1p6b \
  --process-code T18BCD --option metal_stack=1P6M --option mim_cap=MIM_2fF --corners tt,ff,ss
designctl process get chip
```

## 專案綁定製程（PDK）

製程是**專案級**而非全域：`proj_a` 用 tsmc180bcd_gen2，`proj_b` 可用另一 PDK 或另一版本。绑定是專案屬性；每個 sim 版本與快照都會帶上當時的製程。

```bash
designctl process set chip --name tsmc180bcd_gen2 --version v1p6b \
  --pdk /home/syc/pdk/tsmc180bcd_gen2 --corners tt,ff,ss
designctl process get chip
```

- `checkin` 會把專案製程寫入版本（可用明確 `process` 覆寫），`note` 可查。
- `snapshot` 捕捉製程，`manifest?snapshot=` 會回傳。
- 修改製程只影響**新版本**，歷史保留每版當時的製程。
- 模型檔存在時記錄 `models_sha256` 作為溯源。

## 類比庫結構：circuit / tb / sim

類比開發依 **circuit ← tb ← sim** 單向依賴分成三個庫：

| 庫 | 內容 |
|---|---|
| `circuit` | 電路圖、版圖、symbol、抽取檢視、設計網表 |
| `tb` | testbench、stimulus、負載、checker |
| `sim` | 模擬 deck/角點設定；每個 sim 版本以 `refs` 固定所用的 circuit/tb 版本 |

```bash
designctl library create chip circuit --kind circuit
designctl library create chip tb --kind tb
designctl library create chip sim --kind sim
designctl checkin chip sim/amp/tt_27c_ac --actor C --ticket T3 --base 0 \
  -m "ac tt 27C" --ref amp/amp_sch@7 --ref tb/amp/ac_tb@3
```

完整布局：[examples/analog-layout.md](examples/analog-layout.md)。`manifest --library` 可過濾，`note` 可查 refs。

## 變更註記（Markdown）

版本不只是雜湊值：checkin 時可附結構化 Markdown 註記，審查者可在 `/review` 或依版本查閱。

```bash
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 3 \
  -m "bias tweak" --note-file notes/bias-tweak-r4.md
$CLI note chip amp/netlist.scs 4
$CLI history chip amp/netlist.scs --notes
```

範本：[examples/change-note-template.md](examples/change-note-template.md)（問題/需求/改動/原因/驗證/風險）。
註記上限 64 KiB，存於 store，審查頁以轉義方式顯示。`revert`、`rollback`、`merge` 也接受 `--note-file`。

## 兩個代理同時要同一個檔案

| 情況 | 系統行為 | 處理方式 |
|---|---|---|
| 同一分支、同一物件同時寫 | 第二個寫入 checkout 得到 409（持有者/ticket/到期） | `--wait N` 等待、改用唯讀 checkout、或給第二個代理一個分支 |
| 一個檔案分給兩個代理 | 同一路徑不支援（租約序列化） | 依物件/block 分工（建議）；不得已時每個代理一個分支，之後合併 |
| 兩個分支合併 | `merge/preview` 顯示 fast-forward 或衝突（含 3-way diff）；真正合併遇衝突回 409 且不寫入 | 看 diff、revert/rollback 一邊、重新套用，或明確 `strategy=source` |
| 持有租約的代理掛掉 | 其他人等到 TTL 到期 | 管理員 `lease takeover`（記錄原因）後繼續 |

```bash
designctl checkout chip amp/netlist.scs --actor B --ticket T2 --wait 120
designctl merge chip feature-x --target main --preview
designctl lease takeover chip amp/netlist.scs --actor B --ticket T2 -m "agent A dead"
```

## 耐久性與災難復原

- **斷電 / 硬崩潰**：SQLite WAL + `synchronous=FULL`，啟動時 `PRAGMA quick_check`。kill -9 後儲存仍一致，下次啟動重放 WAL。`GET /verify` 回報完整性、引用 blob 與抽樣雜湊。
- **備份**：`designctl backup --to <dir>` 不停機一致性備份（SQLite backup API + blobs + manifest + 驗證）。
- **誤刪 / 磁碟遺失**：`designctl restore --from <backup> --to <store> [--force]` 還原到新目錄並驗證後再啟服務。
- **回滾到指定代次**：每個 snapshot 就是一個代次。`designctl generations <project>` 列出；`rollback <project> <snapshot> --mode commit` 把專案（或 `--branch` 分支）回到該代次（產生新版本並稽核）；單一物件用 `revert`。
- **誤編輯/誤 checkin**：revert / rollback；歷史不重寫，因此永遠可恢復。

建議：每次 snapshot 後立即 backup；大批代理工作前先 backup。

## 角色與 token

token 檔案可以是單一 token（admin 模式）或多角色的 JSON：

```json
{"tokens": [
  {"token": "...", "name": "agent-A", "roles": ["writer"]},
  {"token": "...", "name": "human-reviewer", "roles": ["reviewer"]},
  {"token": "...", "name": "observer", "roles": ["reader"]}
]}
```

| 角色 | 能力 |
|---|---|
| `admin` | 全部（含門檻設定、GC） |
| `writer` | checkout/checkin、快照、證據、manifest、restore（代理） |
| `reviewer` | 讀取 + `POST /signoff`（人類） |
| `reader` | 唯讀（觀察者、CI） |

代理用 `writer`，人類用 `reviewer`，讓「代理實作、人類簽核」從承諾變成強制。

## Check-in / Check-out 與回滾

```bash
$CLI checkout chip amp/netlist.scs --actor A --ticket T1            # 寫入（租約）
$CLI checkout chip amp/netlist.scs --actor reviewer --ticket R1 --read
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --rev 3    # 舊版本
$CLI checkout-many chip T1 amp/a.scs amp/b.scs                      # 批量（全有或全無）

$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 5     # 未變更則 no-op

$CLI checkout chip amp/netlist.scs --actor A --ticket T1
$CLI revert chip amp/netlist.scs 2 --actor A --ticket T1 -m "退回 r2"

$CLI rollback chip exp1 --mode commit
$CLI rollback chip exp1 --mode checkout
$CLI leases chip
```

## 分支與合併

```bash
$CLI branch create chip feature-x --from main --actor A
$CLI checkout chip amp/netlist.scs --actor A --ticket F1 --branch feature-x
$CLI checkin  chip amp/netlist.scs --actor A --ticket F1 --branch feature-x --base 2 -m "experiment"
$CLI snapshot chip feature-x-v1 --actor A --branch feature-x

$CLI merge chip feature-x --target main --actor A -m "merge feature-x"
$CLI merge chip feature-x --target main --strategy source --actor A
$CLI branch close chip feature-x --status merged
```

分支會從基準分支的 head 複製開始；分支上的 checkin 只推進該分支，main 在合併前不受影響。
快照會記錄所屬分支。合併時若只有分支變更則 fast-forward；兩邊都改同一物件則 409，
除非指定 `strategy=source`。

## API 概覽

全部 JSON；認證標頭 `X-Design-Token`。完整參考：[docs/API.md](docs/API.md)。

| 方法 | 路徑 | 用途 |
|---|---|---|
| POST | `/project` | 建立專案 |
| POST | `/block` | 建立 block |
| POST | `/checkout` | `mode=read/write`、`rev=N`、`paths=[...]` 批量、`branch` |
| POST | `/pdk` | 登錄 PDK（admin 專用，之後唯讀） |
| POST | `/pdk/scan` | PDK 目錄啟發式掃描 |
| GET | `/notifications` | 通知列表（gate/製程/合併/簽核） |
| GET | `/pdks` | 列出已登錄 PDK 與完整性 |
| POST | `/process` | 確認/設定專案製程（admin） |
| GET | `/process` | 讀取專案製程 |
| POST | `/library` | 建立 circuit/tb/sim 庫 |
| GET | `/libraries` | 列出庫與物件數 |
| POST | `/checkin` | 提交新版本（必須帶 `base_rev`，可用 `refs` 釘版本） |
| POST | `/lease/release` | 釋放租約 |
| POST | `/lease/renew` | 延長租約 TTL |
| GET | `/status` | 數量/活躍租約/儲存容量 |
| GET/POST | `/manifest` | 目前或快照 manifest |
| POST | `/snapshot` | 建立不可變快照 |
| POST | `/snapshot/diff` | 比較兩個快照 |
| POST | `/restore` | 依快照重建並驗證 sha256 |
| GET/POST | `/history` | 物件版本歷史 |
| GET/POST | `/diff` | 兩版本 diff（文字/二進位） |
| POST/GET | `/evidence` | 寫入/查詢證據 |
| GET/POST | `/changes` | 近期變更 + 活躍租約 |
| GET/POST | `/context` | 給代理的機器可讀狀態包 |
| POST | `/signoff` | 記錄人類核准/駁回 |
| GET | `/audit` | 寫入稽核軌跡 |
| GET | `/review` | 人類審查 HTML |
| GET | `/note` | 查詢指定版本的 Markdown 變更註記 |
| GET | `/generations` | 里程碑快照（代次）列表 |
| GET | `/verify` | 完整性 + 引用 blob + 數量 |
| POST | `/revert` | 單一物件退回舊版本（產生新版本） |
| POST | `/rollback` | 專案退回快照（commit/checkout） |
| POST | `/branch` | 從 main/其他分支建立分支 |
| GET | `/branches` | 分支列表（狀態、已提交物件數） |
| POST | `/branch/close` | 分支標記 merged/closed |
| POST | `/merge` | 分支合併到 main（fast-forward/衝突/strategy=source） |
| POST | `/merge/preview` | 合併 dry-run（fast-forward/衝突 + 3-way diff） |
| POST | `/lease/takeover` | 管理員接管停滯租約（稽核） |
| GET | `/leases` | 活躍租約列表 |
| POST | `/gc` | 未被引用 blob 回收（預設 dry-run） |
| GET | `/health` | 健康檢查 |

## 儲存結構

```
$DESIGNCTL_STORE/                 (預設 ~/.local/share/designctl/store)
├── design.db                     SQLite：專案/物件/版本/租約/快照/證據/稽核
├── blobs/<aa>/<sha256>           內容尋址物件
├── workspaces/<ticket>/<path>    每張 ticket 的工作區
└── projects/<project>/restore-*  快照還原輸出
```

環境變數：`DESIGNCTL_STORE`、`DESIGNCTL_TOKEN_FILE`、`DESIGNCTL_TOKEN`、`DESIGNCTL_HOST`、`DESIGNCTL_PORT`。

## 人類工作流

- 開 `/review?project=<name>` 看變更、快照、簽核。
- 用 `POST /signoff`（或 `designctl signoff`）核准里程碑；代理不能自簽。
- 手動檢查/還原/diff 用同一套 CLI，不需要 GUI 客戶端。
- 稽核軌跡只可追加，透過 `GET /audit` 取得。

## 設計原則

1. **機器優先**：每個操作都是 JSON 呼叫或輸出 JSON 的 CLI；網頁只是唯讀審查面。
2. **人負責審查，不負責操作**：人看變更與證據並簽核，不需要照顧 checkout。
3. **單一真相**：manifest 是權威；代理的私有記憶不是。
4. **租約 + base 版本**：並行寫入用預防、偵測、拒絕，而不是無聲合併。
5. **一切可重現**：版本與快照都是內容尋址且可驗證。
6. **證據優先於主張**：驗收看附加的、機器可檢核的證據。

## 狀態與限制

- v0 是**檔案級**；Virtuoso cellview 是多檔案物件，套件級交易在路線圖中。
- 單節點、SQLite、token 認證；尚無 RBAC、多站點快取、複寫。
- 尚無分支/合併：線性版本 + 快照。
- 不是 Git 替代品：程式碼/腳本用 Git，設計資料用 designctl，以 ticket/版本 id 關聯。
- 不要對外網開放連接埠；必要時放在有認證的閘道後面。

## 路線圖

1. ~~cellview/套件物件 + 多檔案交易~~ (v0.2)
2. Virtuoso/OA 感知的套件自動辨識（依 cellview 結構自動找成員）
3. ~~分支與合併（fast-forward + 衝突）~~ (v0.5)
4. ~~合併預覽、租約 wait/takeover（同檔競爭）~~ (v0.7)
5. ~~每個版本的 Markdown 變更註記~~ (v0.8)
6. ~~circuit/tb/sim 庫分類與 sim refs~~ (v0.9)
7. ~~專案綁定製程（PDK）標記~~ (v0.10)
8. ~~唯讀 PDK 註冊表、選項驗證、漂移偵測~~ (v0.11)
9. ~~PDK 選項掃描、gate 製程要求、定時備份+通知~~ (v0.12)
4. ~~備份/還原/驗證與代次回滾~~ (v0.6)
5. 3-way diff 與合併策略
6. ~~check-in/out 模式、revert 與快照回滾~~ (v0.4)
4. ~~回歸門檻：checkin 觸發驗證，通過才能晉升~~ (v0.2)
5. ~~RBAC（admin/writer/reviewer/reader token）~~ (v0.3)
6. 通知（聊天/郵件）用於簽核與阻塞
7. 多節點儲存 + 定期 GC

## 整合

- **代理**：見 [docs/AGENT-INTEGRATION.md](docs/AGENT-INTEGRATION.md)，有建議的 ticket 工作流與可直接貼上的提示詞。
- **EDA 流程**：把模擬/驗證指標以證據寫入（`POST /evidence`），綁定產生它們的版本。
- **CI**：用 `GET /manifest` 鎖定精確設計狀態，用 `POST /signoff` 做人類關卡。

## 貢獻

歡迎 Issue 與 Pull Request。先跑測試：

```bash
python3 tests/test_designctl.py
```

本專案刻意保持精簡：只用標準庫、無建置步驟、一個伺服器檔 + 一個 CLI。除非有強烈理由，請維持這個原則。

## 授權

MIT — 見 [LICENSE](LICENSE)。
