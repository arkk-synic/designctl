# designctl

**高並列チップ開発のための AI ネイティブ設計データ管理。**

[English](README.md) · [日本語](README.ja.md) · [繁體中文](README.zh-TW.md)

designctl は、複数の AI エージェントが同じチッププロジェクトで並行して作業しても互いの成果を上書きしないように制御し、人間には「確認して承認する」席を残すための小さなコントロールプレーンです。

Git の代替ではありません。Git はコードを管理し、**designctl は設計データ**（ネットリスト、セルビュー、レイアウト成果物、モデル、シミュレーションデッキ）を管理します。すべてのオブジェクトには内容アドレス指定のリビジョン、書き込みリース、再構築可能なスナップショット、監査可能なエビデンス、そして人間が読めるレビューページがあります。

ステータス: **MVP (v0.12.0)**。ファイル/パッケージ、マージプレビュー+競合検出付きブランチ、wait/takeover 付きチェックアウト、revert/ロールバック、検証付きバックアップ/リストア、ゲート、ロール、スナップショット diff、GC。単一ノード。エージェント編成やマルチエージェント実験向けであり、まだ本番のサインオフシステムではありません。

## なぜ必要か

エンジニア 1 人とエージェント数個なら、ディレクトリと `git` で足ります。**エージェントのチーム**では足りません。

- 2 つのエージェントが同じネットリストを編集し、片方が黙って勝ってしまう
- シミュレーション結果が、どのリビジョンで得られたものか分からない
- 「実験 7 の直前の状態に戻す」ためにフォルダを掘り返す必要がある
- 人間が「何が変わったか、誰が変えたか、レビュー済みか」を判断できない

商用の設計データ管理（ClioSoft SOS、IC Manage、DesignSync、Perforce Methodics）は人間のチーム向けにこの問題を解いていますが、GUI 中心でライセンスが必要で重厚です。エージェントに必要なのはその逆、JSON API、高速なリース、内容ハッシュ、機械可読な履歴です。人間に必要なのは 1 つ、読めるレビュー画面です。

designctl はその欠けた層です。**機械優先、人間が確認可能**。

## 機能

| 機能 | 内容 |
|---|---|
| プロジェクト / ブロック / オブジェクト | チッププロジェクトをブロックとバージョン管理されたオブジェクト（任意パス）に整理 |
| **パッケージ** | セルビュー/複数ファイルのオブジェクトを原子的にチェックイン/アウト。スナップショット・diff・restore はメンバー単位 |
| **回帰ゲート** | プロジェクトのゲートコマンドがチェックイン前に合格必須。スナップショット昇格に最新合格を要求可能 |
| リビジョン | チェックインごとに不変の内容アドレス指定リビジョン（sha256）を作成 |
| **書き込みリース** | (object, branch) 単位で 1 書き込み者。TTL リース。2 人目は 409（保持者・期限付き）。`wait_seconds` でブロック待機可 |
| **リース引き継ぎ** | 停止したエージェントのリースを admin が引き継ぎ（監査記録、前保持者を記録） |
| **マージプレビュー** | `merge/preview` が fast-forward/競合と 3-way diff を書き込み前に返す |
| **読み取りチェックアウト** | `mode=read` はロックせず展開。レビュー担当や並行読者は書き込みを妨げない |
| **バッチチェックアウト** | `paths=[...]` で複数オブジェクトを一括ロック。競合時は全ロールバック |
| **リビジョン指定チェックアウト** | `rev=N` で過去リビジョンを展開（確認・再作業用） |
| **無変更チェックイン** | 内容が同じならリースを解放し、リビジョンを作らない |
| **楽観的チェックイン** | `checkin` は `base_rev` 必須。古い base は `409`（無言の上書きを防ぐ） |
| **スナップショット** | 不変の `path -> revision` マニフェスト。restore はツリーを再構築し全 sha256 を検証 |
| **PDK オプションスキャン** | `pdk scan` が LEF/tech/model から配線層・カット層・容量候補を根拠(file:line)付きで提示（利用前に確認） |
| **ゲートのプロセス要件** | ゲートでプロセス版/コード/オプション/コーナーを要求可能。不一致の check-in は 409 |
| **定時バックアップと通知** | `contrib/designctl-backup.*`: 毎時・検証付き・保持付き（ミラー可）。ゲート失敗/プロセス不一致/マージ競合/サインオフを通知（`GET /notifications`、webhook 可） |
| **読み取り専用 PDK レジストリ** | PDK は admin が一度登録（root・主要ファイル+sha256・版・許容オプション: メタル層/MIM 容量など）。設計者・エージェントは使用のみ |
| **プロジェクト単位のプロセス(PDK)** | 各プロジェクトが独自のプロセス/PDK（名前・版・パス・コーナー）を束縛。sim リビジョンとスナップショットは使用プロセスを刻印 |
| **アナログライブラリ分類** | `circuit` / `tb` / `sim` ライブラリを定義可能。sim リビジョンは使用した circuit/tb リビジョンを `refs` で固定 |
| **変更ノート（Markdown）** | 各リビジョンに Markdown ノート（問題/要件/変更/理由/検証）を添付。リビジョン単位で取得、レビュー画面にも表示 |
| **エビデンス** | シミュレーション/検証結果をチケットとリビジョンに紐付け |
| **マシンコンテキスト** | `GET /context` が LLM 向けの簡潔な状態バンドルを返す |
| **人間レビュー** | `/review?project=...` の HTML ページ（変更・スナップショット・サインオフ）。`POST /signoff` で承認記録 |
| **ロール別トークン** | `admin / writer / reviewer / reader`。エージェントは書き込み、人間はレビュー/承認、観測者は読み取り |
| **ブランチ** | main からフィーチャーブランチを作成。ブランチごとのヘッド・チェックアウト・リビジョン・スナップショットが main と並行 |
| **競合検出マージ** | ブランチ側だけ変更なら fast-forward。両側変更は競合として報告（`strategy=source` も可） |
| **リース更新** | `POST /lease/renew` で長時間タスク中の TTL を延長 |
| **revert / ロールバック** | `revert` は 1 オブジェクトを旧リビジョンへ（新リビジョン作成）。`rollback` はプロジェクトをスナップショットへ（commit/checkout） |
| **スナップショット diff** | 2 つのスナップショット（オブジェクト/パッケージ/メンバー）を比較 |
| **クラッシュ耐性** | SQLite WAL + `synchronous=FULL`、起動時整合性チェック、電源断（kill -9）テスト済み |
| **バックアップ/リストア** | 一貫性のあるオンラインバックアップ（SQLite backup API + blobs + manifest + 検証）と検証付きリストア |
| **世代** | `GET /generations` でプロジェクトのマイルストーンスナップショット一覧、任意の世代へロールバック可能 |
| **ストア GC** | 未参照 blob のガベージコレクション（dry-run/apply） |
| **監査 + 状態** | 全書き込みを記録。`GET /status` で件数/リース/ストア容量 |
| **ライセンス不要** | Python 3.9+ の 1 プロセス、SQLite、ローカルファイルのみ |

## クイックスタート

```bash
git clone https://github.com/<you>/designctl.git
cd designctl

# サーバー起動（初回は ~/.config/designctl/token を生成）
python3 designctl.py
# designctl on http://127.0.0.1:3091 store=~/.local/share/designctl/store

# 別シェルで
export DESIGNCTL_URL=http://127.0.0.1:3091
export DESIGNCTL_TOKEN=$(cat ~/.config/designctl/token)
CLI=./bin/designctl
```

エンドツーエンドのデモ（隔離ストア、ランダムポート）:

```bash
./examples/demo.sh
```

### マルチエージェントの最小例

```bash
$CLI init chip
$CLI block chip amp

# エージェント A: オブジェクト作成 + リビジョン 1
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --create
#   -> {"workspace_file": ".../workspaces/T1/amp/netlist.scs", ...}
# ワークスペースのファイルを編集してから:
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "initial netlist"
#   -> {"rev": 1, "sha256": "a2e7..."}

# A がリース保持中にエージェント B が同じオブジェクトを要求
$CLI checkout chip amp/netlist.scs --actor B --ticket T2
#   -> 409 object locked by A ticket=T1 until ...

# A が編集、他者が先に進めた場合: 古い base は拒否
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "stale"
#   -> 409 conflict: current rev is 1, expected 0
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 1 -m "bias tweak"

# マイルストーン: スナップショット + 検証付きリストア
$CLI snapshot chip exp1 --actor A
$CLI restore-snapshot chip exp1
#   -> {"verified": 1, "mismatches": []}

# エビデンス + 人間のサインオフ
$CLI evidence chip --ticket T1 --kind sim --payload '{"gain_db": 60.2, "spec": "pass"}'
$CLI signoff chip exp1 --actor human-syc --decision approved -m "reviewed"
```

人間用レビューページ: `http://127.0.0.1:3091/review?project=chip`。

## 並行性モデル

1. **書く前にリースを取る**。`checkout` は TTL リース（既定 900 秒）を付与。2 人目の書き込み者は `409`。解放・更新・期限切れまで待つ。
2. **base を付けてチェックイン**。`checkin` は `base_rev` を運ぶ。オブジェクトが進んでいれば `409`。エージェントは読み直して再試行する。
3. **「フォルダを保存」ではなくスナップショット**。スナップショットは再帰的な `path -> {rev, sha256}` マニフェスト。`restore` はディレクトリに再構築し各 blob のハッシュを検証する。
4. **内容アドレス指定 blob**。同じ内容は 1 度だけ保存。リビジョンは不変。リストアは検証可能。
5. **エビデンスはデータであり文章ではない**。結果（シミュレーション、DRC/LVS ログ、測定値）はチケットとプロジェクトに紐付いた JSON エビデンス。レビューは主張ではなくエビデンスを見る。
6. **すべてを監査**。すべての書き込みはサーバーを経由し記録される。

## パッケージとゲート

**パッケージ**は 1 つの設計オブジェクトとして扱うディレクトリです（セルビューは複数ファイルの集合）。チェックインは全メンバーを原子的にスナップショットし、チェックアウトは展開、diff は追加/削除/変更メンバーを列挙、restore は各メンバーのハッシュを検証します。

```bash
$CLI checkout chip amp/cv/amp_sch --actor A --ticket T1 --create --kind package
$CLI checkin  chip amp/cv/amp_sch --actor A --ticket T1 --base 0 -m "cellview v1"
$CLI diff     chip amp/cv/amp_sch --a 1 --b 2
$CLI snapshot chip cellview-v1 --actor A
$CLI restore-snapshot  chip cellview-v1
```

**ゲート**はチェックイン前に実行されるプロジェクトコマンドです。`{"pass": true|false, "metrics": {...}}` の 1 行 JSON を出力する必要があり、結果は `gate` エビデンスとして保存されます。合格しない限り新しいリビジョンは作成されません。スナップショット昇格時に最新の合格を要求できます。

```bash
$CLI gate set chip --command 'python3 scripts/regress.py' --actor human
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 3 -m "fix"
$CLI snapshot chip milestone-2 --actor A --require-gate
```

## PDK オプションスキャン

登録前に PDK をスキャンして重要オプションを確認できます。

```bash
designctl pdk scan /home/syc/pdk/tsmc180bcd_gen2
```

配線層・カット層・容量候補と根拠（ファイル:行）を返します。ヒューリスティックなので、登録時に人が確認します。

## ゲートのプロセス要件

```bash
designctl gate set chip --command "run_regression.sh" \
  --require-version v1p6b --require-process-code T18BCD \
  --require-option metal_stack=1P6M --require-option mim_cap=MIM_2fF \
  --require-corners tt,ff,ss
```

一致しない check-in は `409 process check failed` となり通知されます。`require` のみ（command 空）も可（純粋なプロセスガード）。

## 定時バックアップと通知

```bash
systemctl --user enable --now designctl-backup.timer
designctl notifications --project chip --since 1796900000
```

`DESIGNCTL_WEBHOOK` 設定時は JSON POST で通知し、配送状態を保存します。バックアップ env: `DESIGNCTL_BACKUP_ROOT` / `DESIGNCTL_BACKUP_KEEP` / `DESIGNCTL_BACKUP_MIRROR`。

## PDK は読み取り専用・要確認の入力

PDK は designctl から**変更できません**。登録も admin のみです。

- `pdk register` は **admin 専用**：名前（プロセスコード）、版、root、主要ファイル（sha256 記録）、許容 **オプション**（メタル層、MIM 容量など）。
- プロジェクトのプロセス設定は**版を明示**し、オプションを選択（不正値は拒否）。例: `metal_stack=1P6M`、`mim_cap=MIM_2fF`。
- `process set` も **admin 専用**で、`confirmed_by` / `confirmed_at` を記録（この PDK 版+オプションで進める明示確認）。
- 登録後に PDK ファイルが変わると **sha256 ドリフト**として検出され、再確認まで check-in は 409。意図的な上書きは `force_pdk` + 変更ノート必須。
- PDK ファイル自体はストアに入れず、パス+ハッシュのみ記録。

```bash
designctl pdk register tsmc180bcd_gen2 v1p6b --root /home/syc/pdk/tsmc180bcd_gen2 \
  --files=/home/syc/pdk/.../c018.scs \
  --option metal_stack=1P5M,1P6M --option mim_cap=MIM_1fF,MIM_2fF
designctl process set chip --name tsmc180bcd_gen2 --version v1p6b \
  --process-code T18BCD --option metal_stack=1P6M --option mim_cap=MIM_2fF --corners tt,ff,ss
designctl process get chip
```

## プロジェクト単位のプロセス（PDK）

プロセスは**プロジェクト単位**です（グローバルではありません）。`proj_a` は tsmc180bcd_gen2、`proj_b` は別 PDK や別バージョンを使えます。バインディングはプロジェクト属性で、各 sim リビジョンとスナップショットに使用プロセスが記録されます。

```bash
designctl process set chip --name tsmc180bcd_gen2 --version v1p6b \
  --pdk /home/syc/pdk/tsmc180bcd_gen2 --corners tt,ff,ss
designctl process get chip
```

- `checkin` はプロジェクトのプロセスをリビジョンに刻印（明示 `process` で上書き可）。`note` で取得可能。
- `snapshot` はプロセスを捕捉し、`manifest?snapshot=` が返す。
- プロセス変更は**新しいリビジョンのみ**に影響し、履歴は各リビジョンのプロセスを保持。
- モデルファイルが存在する場合 `models_sha256` を記録。

## アナログライブラリ構成: circuit / tb / sim

アナログでは **circuit ← tb ← sim** の一方向依存で 3 ライブラリに分けます。

| ライブラリ | 内容 |
|---|---|
| `circuit` | 回路図・レイアウト・シンボル・抽出ビュー・設計ネットリスト |
| `tb` | テストベンチ・stimulus・負荷・チェッカ |
| `sim` | シミュレーション deck/コーナー設定。各 sim リビジョンは使用した circuit/tb リビジョンを固定 |

```bash
designctl library create chip circuit --kind circuit
designctl library create chip tb --kind tb
designctl library create chip sim --kind sim
designctl checkin chip sim/amp/tt_27c_ac --actor C --ticket T3 --base 0 \
  -m "ac tt 27C" --ref amp/amp_sch@7 --ref tb/amp/ac_tb@3
```

詳細: [examples/analog-layout.md](examples/analog-layout.md)。`manifest --library` で絞り込み、`note` で refs を確認できます。

## 変更ノート（Markdown）

リビジョンはハッシュだけではありません。チェックイン時に構造化 Markdown ノートを添付でき、
レビュー担当は `/review` またはリビジョン単位の取得で読めます。

```bash
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 3 \
  -m "bias tweak" --note-file notes/bias-tweak-r4.md
$CLI note chip amp/netlist.scs 4
$CLI history chip amp/netlist.scs --notes
```

テンプレート: [examples/change-note-template.md](examples/change-note-template.md)（問題/要件/変更/理由/検証/リスク）。
ノートは 64 KiB 上限でストアに保存され、レビュー画面に（エスケープして）表示されます。`revert`、`rollback`、`merge` も `--note-file` を受け付けます。

## 2 つのエージェントが同じファイルを触る場合

| 状況 | システムの動作 | 対処 |
|---|---|---|
| 同一ブランチで同じオブジェクトを書く | 2 人目の書き込みチェックアウトは 409（保持者・ticket・期限） | `--wait N` で待つ / 読み取りチェックアウト / 別ブランチを渡す |
| 1 ファイルを 2 人で分担 | 同一パスでは非対応（リースが直列化） | オブジェクト/ブロック単位で分担（推奨）。不可ならエージェントごとにブランチ→マージ |
| 2 ブランチからのマージ | `merge/preview` が fast-forward か競合を 3-way diff 付きで表示。実行時競合は 409（書き込みなし） | diff を確認し、片側を revert/rollback、再適用、または明示的に `strategy=source` |
| リース保持中のエージェントが停止 | TTL まで他者は待つ | admin が `lease takeover`（理由記録）後に続行 |

```bash
designctl checkout chip amp/netlist.scs --actor B --ticket T2 --wait 120
designctl merge chip feature-x --target main --preview
designctl lease takeover chip amp/netlist.scs --actor B --ticket T2 -m "agent A dead"
```

## 耐久性と災害復旧

- **電源断 / ハードクラッシュ**: SQLite WAL + `synchronous=FULL`、起動時に `PRAGMA quick_check`。kill -9 後もストアは整合し、次回起動時に WAL が再生されます。`GET /verify` で整合性・参照 blob・サンプルハッシュを確認。
- **バックアップ**: `designctl backup --to <dir>` は無停止の一貫バックアップ（SQLite backup API + blobs + manifest + 検証）。
- **誤削除 / ディスク喪失**: `designctl restore --from <backup> --to <store> [--force]` で新しいストアへ復元し、検証後にサービス起動。
- **指定世代へロールバック**: スナップショット＝世代。`designctl generations <project>` で一覧、`rollback <project> <snapshot> --mode commit` でプロジェクト（`--branch` でブランチ）をその世代へ（新リビジョンとして監査記録）。単一オブジェクトは `revert`。
- **誤編集/誤チェックイン**: revert / rollback。履歴は書き換えないため常に復旧可能。

運用推奨: マイルストーンで snapshot した直後に backup、まとまったエージェント作業の前に backup。

## ロールとトークン

トークンファイルは単一トークン（admin モード）または複数ロールの JSON:

```json
{"tokens": [
  {"token": "...", "name": "agent-A", "roles": ["writer"]},
  {"token": "...", "name": "human-reviewer", "roles": ["reviewer"]},
  {"token": "...", "name": "observer", "roles": ["reader"]}
]}
```

| ロール | できること |
|---|---|
| `admin` | すべて（ゲート設定、GC を含む） |
| `writer` | checkout/checkin、スナップショット、エビデンス、マニフェスト、restore（エージェント） |
| `reviewer` | 読み取り + `POST /signoff`（人間） |
| `reader` | 読み取りのみ（観測者、CI） |

エージェントは `writer`、人間は `reviewer` を使います。これにより「エージェントが実装し、人間が承認する」が約束ではなく強制になります。

## チェックイン / チェックアウトとロールバック

```bash
$CLI checkout chip amp/netlist.scs --actor A --ticket T1            # 書き込み（リース）
$CLI checkout chip amp/netlist.scs --actor reviewer --ticket R1 --read
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --rev 3    # 旧リビジョン
$CLI checkout-many chip T1 amp/a.scs amp/b.scs                      # バッチ（全or無）

$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 5     # 無変更なら no-op

$CLI checkout chip amp/netlist.scs --actor A --ticket T1
$CLI revert chip amp/netlist.scs 2 --actor A --ticket T1 -m "r2 に戻す"

$CLI rollback chip exp1 --mode commit
$CLI rollback chip exp1 --mode checkout
$CLI leases chip
```

## ブランチとマージ

```bash
$CLI branch create chip feature-x --from main --actor A
$CLI checkout chip amp/netlist.scs --actor A --ticket F1 --branch feature-x
$CLI checkin  chip amp/netlist.scs --actor A --ticket F1 --branch feature-x --base 2 -m "experiment"
$CLI snapshot chip feature-x-v1 --actor A --branch feature-x

$CLI merge chip feature-x --target main --actor A -m "merge feature-x"
$CLI merge chip feature-x --target main --strategy source --actor A
$CLI branch close chip feature-x --status merged
```

ブランチは基準ブランチのヘッドをコピーして開始します。ブランチへのチェックインはそのブランチだけを進め、
main はマージするまで変わりません。スナップショットは所属ブランチを記録します。マージはブランチ側のみ変更なら
fast-forward、両側が同じオブジェクトを変更した場合は 409（`strategy=source` で解決可能）です。

## API 概要

すべて JSON。認証: ヘッダー `X-Design-Token`。詳細は [docs/API.md](docs/API.md)。

| メソッド | パス | 用途 |
|---|---|---|
| POST | `/project` | プロジェクト作成 |
| POST | `/block` | ブロック作成 |
| POST | `/checkout` | `mode=read/write`、`rev=N`、`paths=[...]` バッチ、`branch` |
| POST | `/pdk` | PDK 登録（admin 専用・以後読み取り専用） |
| POST | `/pdk/scan` | PDK ツリーのヒューリスティックスキャン |
| GET | `/notifications` | 通知一覧（ゲート/プロセス/マージ/サインオフ） |
| GET | `/pdks` | 登録済み PDK と整合性状態 |
| POST | `/process` | プロジェクトのプロセス/PDK を確認・設定（admin） |
| GET | `/process` | プロジェクトのプロセスを取得 |
| POST | `/library` | circuit/tb/sim ライブラリ作成 |
| GET | `/libraries` | ライブラリ一覧（オブジェクト数付き） |
| POST | `/checkin` | 新リビジョン確定（`base_rev` 必須、`refs` でピン留め可） |
| POST | `/lease/release` | リース解放 |
| POST | `/lease/renew` | リース TTL 延長 |
| GET | `/status` | 件数・有効リース・ストア容量 |
| GET/POST | `/manifest` | 現在またはスナップショットのマニフェスト |
| POST | `/snapshot` | 不変スナップショット作成 |
| POST | `/snapshot/diff` | 2 スナップショット比較 |
| POST | `/restore` | sha256 検証付きでスナップショットを再構築 |
| GET/POST | `/history` | オブジェクトのリビジョン履歴 |
| GET/POST | `/diff` | 2 リビジョン間の diff（テキスト/バイナリ） |
| POST/GET | `/evidence` | エビデンスの登録・照会 |
| GET/POST | `/changes` | 最近の変更と有効リース |
| GET/POST | `/context` | エージェント向けの機械可読状態バンドル |
| POST | `/signoff` | 人間の承認/却下を記録 |
| GET | `/audit` | 書き込み監査ログ |
| GET | `/review` | 人間用レビュー HTML |
| GET | `/note` | 指定リビジョンの Markdown 変更ノート |
| GET | `/generations` | マイルストーンスナップショット（世代）一覧 |
| GET | `/verify` | 整合性・参照 blob・件数 |
| POST | `/revert` | 1 オブジェクトを旧リビジョンへ（新リビジョン） |
| POST | `/rollback` | プロジェクトをスナップショットへ（commit/checkout） |
| POST | `/branch` | main/他ブランチからブランチ作成 |
| GET | `/branches` | ブランチ一覧（状態・コミット数） |
| POST | `/branch/close` | ブランチを merged/closed に |
| POST | `/merge` | ブランチを main へマージ（fast-forward/競合/strategy=source） |
| POST | `/merge/preview` | マージのドライラン（fast-forward/競合 + 3-way diff） |
| POST | `/lease/takeover` | 停止リースの admin 引き継ぎ（監査） |
| GET | `/leases` | 有効リース一覧 |
| POST | `/gc` | 未参照 blob の GC（既定 dry-run） |
| GET | `/health` | ヘルスチェック |

## ストレージ構成

```
$DESIGNCTL_STORE/                 (既定 ~/.local/share/designctl/store)
├── design.db                     SQLite: プロジェクト/オブジェクト/リビジョン/リース/スナップショット/エビデンス/監査
├── blobs/<aa>/<sha256>           内容アドレス指定オブジェクト
├── workspaces/<ticket>/<path>    チケット別ワークエリア
└── projects/<project>/restore-*  スナップショット復元出力
```

環境変数: `DESIGNCTL_STORE`、`DESIGNCTL_TOKEN_FILE`、`DESIGNCTL_TOKEN`、`DESIGNCTL_HOST`、`DESIGNCTL_PORT`。

## 人間のワークフロー

- `/review?project=<name>` を開き、変更・スナップショット・サインオフを確認。
- `POST /signoff`（または `designctl signoff`）でマイルストーンを承認。エージェントは自己承認できない。
- 手動の確認・復元・diff も同じ CLI で可能。GUI クライアント不要。
- 監査ログは追記専用で `GET /audit` から取得できる。

## 設計原則

1. **機械優先**: すべての操作は JSON 呼び出し、または JSON を出力する CLI。Web ページは読み取り専用のレビュー面。
2. **人間はレビューする、操作しない**: 人間は変更とエビデンスを確認し承認する。チェックアウトの世話は不要。
3. **単一の真実**: マニフェストが権威。エージェントの私的メモリは権威ではない。
4. **リース + base リビジョン**: 並行書き込みを無言でマージせず、予防・検知・拒否する。
5. **すべて再現可能**: リビジョンとスナップショットは内容アドレス指定で検証可能。
6. **主張よりエビデンス**: 受け入れは添付された機械検証可能なエビデンスに基づく。

## ステータスと制限

- v0 は**ファイル単位**。Virtuoso セルビューは複数ファイルのオブジェクトであり、パッケージ単位のトランザクションはロードマップ。
- 単一ノード、SQLite、トークン認証。RBAC、マルチサイトキャッシュ、レプリケーションは未実装。
- ブランチ/マージは未実装。線形リビジョン + スナップショットのみ。
- Git の代替ではない。コード/スクリプトは Git、設計データは designctl、チケット/リビジョン ID で紐付ける。
- ポートをインターネットに公開しないこと。必要なら認証付きゲートウェイの背後に置く。

## ロードマップ

1. ~~セルビュー/パッケージオブジェクト + 複数ファイルトランザクション~~ (v0.2)
2. Virtuoso/OA 対応のパッケージ自動検出（セルビュー構造からメンバーを自動認識）
3. ~~ブランチとマージ（fast-forward + 競合）~~ (v0.5)
4. ~~マージプレビュー、リース wait/takeover（同一ファイル競合）~~ (v0.7)
5. ~~リビジョン単位の Markdown 変更ノート~~ (v0.8)
6. ~~circuit/tb/sim ライブラリ分類と sim refs~~ (v0.9)
7. ~~プロジェクト単位プロセス(PDK)の刻印~~ (v0.10)
8. ~~読み取り専用 PDK レジストリ・オプション検証・ドリフト検出~~ (v0.11)
9. ~~PDK オプションスキャン・ゲートのプロセス要件・定時バックアップ+通知~~ (v0.12)
4. ~~バックアップ/リストア/検証と世代ロールバック~~ (v0.6)
5. 3-way diff とマージポリシー
6. ~~チェックイン/アウトのモード、revert とスナップショットロールバック~~ (v0.4)
4. ~~回帰ゲート: チェックインが検証を起動し、合格必須で昇格~~ (v0.2)
5. ~~RBAC（admin/writer/reviewer/reader トークン）~~ (v0.3)
6. 通知（チャット/メール）でサインオフとブロッカーを通知
7. マルチノードストア + 定期 GC

## 統合

- **エージェント**: [docs/AGENT-INTEGRATION.md](docs/AGENT-INTEGRATION.md) に推奨チケットワークフローと貼り付け可能なプロンプトあり。
- **EDA パイプライン**: シミュレーション/検証メトリクスをエビデンスとして登録（`POST /evidence`）し、生成元リビジョンに紐付ける。
- **CI**: `GET /manifest` で正確な設計状態を固定し、人間のゲートに `POST /signoff` を使う。

## コントリビュート

Issue と Pull Request を歓迎します。まずテストを実行してください:

```bash
python3 tests/test_designctl.py
```

このプロジェクトは意図的に小さく保ちます: 標準ライブラリのみ、ビルドなし、サーバー 1 ファイル + CLI 1 つ。強い理由がない限りこの方針を維持します。

## ライセンス

MIT — [LICENSE](LICENSE) を参照。
