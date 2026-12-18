# Eeveeのモジュール設計

[ドキュメント一覧](README.md) · [起動から観測まで](#起動から観測まで) · [試行の保存と作業領域](#試行の保存と作業領域) · [変更時に確認する境界](#変更時に確認する境界)

Eeveeは、通常のCodex・Claude Codeセッションに研究の役割を与え、仮説、実験結果、承認、成果物をプロジェクトごとに管理する。

[研究設計](research.md) に、解法の地図と仮説を同じ木で読み、観測を次の判断に使う流れをまとめた。

| 層 | 実装 | 責務 |
|---|---|---|
| 起動と接続 | [cli.py](../eevee/cli.py)、[transport.py](../eevee/transport.py) | プロジェクトのサービスを起動し、通常のネイティブCLIにMCPとセッションフックを渡す |
| 会話と操作 | [run_bridge.py](../eevee/run_bridge.py)、[run_service.py](../eevee/run_service.py) | MCPのツールとフック、Unixソケット上のローカルHTTP API、会話と研究の紐付け |
| ネイティブセッション | [agents](../eevee/agents/) | App Serverのstdio JSON-RPC、Claude Agent SDK、再開・中断・追加指示・承認応答の共通契約 |
| 研究 | [research](../eevee/research/) | 研究と試行の状態遷移、仮説木、観測の集約、停滞と重複の検知、SQLiteへの保存 |
| 評価 | [evaluation](../eevee/evaluation/) | スナップショットと入力のハッシュ、開発コマンドの採点、固定候補の保持評価 |
| 研究ビューアー | [viewer](../eevee/viewer/) | 別プロセスでSQLiteと成果物を読み取り、ローカルのブラウザに研究Wiki・仮説木・試行・履歴を表示する |

## 起動から観測まで

1. `eevee run` が利用者のプロジェクトを選び、ローカルの研究サービスに接続する。ネイティブフックがInterfaceの会話IDをサービスへ登録する。
2. InterfaceのMCP操作を受け、サービスが研究を開始する。Coordinatorは基準と観測を読み、仮説の登録、比較、委譲、優先度の記録をMCPで行う。
3. 研究エンジンが保存済みの成果物をExecutorの作業コピーに展開する。Executorは実験計画を同じ研究内で共有し、関連する試行を確認してネイティブのツールで作業する。エンジンは調査報告と提出候補を区別し、候補に対応する評価結果を記録する。
4. Coordinatorが `review_attempt` で試行ごとの知見と疑う点を記録し、次の実験を選ぶ。条件を指定していない研究の報告は途中経過として保存する。同じ研究を再開すると、SQLiteの記録、保存済み成果物、ネイティブのセッションIDを使う。セッションが開けない場合は保存した知見からCoordinatorを再構成する。
5. 保持セットを使う場合は利用者が候補を固定し、プロジェクト外の評価バンドルとともに `eevee run --finalize` を実行する。予測と採点は別プロセスで実行し、データと採点器のハッシュを評価契約に記録する。

### 仮説を一つ検証するときの通信

登録済みの仮説を選び、結果を次の比較に反映するまでを示す。図中のツール名は [MCP の定義](../eevee/run_bridge.py) に対応する。研究サービスには [実行エンジン](../eevee/research/engine.py) によるセッションの起動と結果の保存も含めた。

```mermaid
sequenceDiagram
    participant I as Interface
    participant C as Coordinator
    participant S as 研究サービス
    participant E as Executor
    C->>S: hypothesis_compare
    S-->>C: 仮説、未検討の案、進行中の仕事
    C->>S: hypothesis_run（選択理由と根拠）
    S->>E: 依頼内容と作業コピーを渡す
    E->>S: experiment_plan（実験計画）
    S-->>E: 並行中の計画の差分と類似試行
    opt 作業中の担当に関係する方針変更
        I->>S: research_steer（指示と宛先）
        S->>S: 原文、指示番号、宛先を保存
        S->>C: 方針変更を通知
        S->>E: 対象の担当に指示を送信
        E-->>S: directions_ack（受領した指示番号）
        I->>S: research_status
        S-->>I: 担当ごとの配信・受領状況
    end
    E->>E: 実装と検証
    E-->>S: 報告と成果物
    opt 評価設定あり
        S->>S: 保存した候補を独立に評価
    end
    S-->>C: 報告と観測
    C->>S: review_attempt（知見、疑問、次の一手）
    opt 他の仮説の前提も変化
        C->>S: strategy_update（地図の該当箇所を改訂）
    end
    C->>S: hypothesis_compare
```

類似する計画があっても、自動的には却下しない。Executor は検証条件を変えたり、意図的に追試する理由を計画に残したりできる。実行に失敗した場合も Coordinator が[何が未判定かを記録する](research.md#revision)。

## CodexとClaude Codeの併用

- `run.provider` と `run.model` はInterfaceとCoordinatorに使う。追加の `run.secondary` にサブのプロバイダー、モデル、依頼割合を保存する。指定のないモデルは、各プロバイダーのネイティブセッションから取得できた既定値を `run.resolved_models` に保存する。
- [routing.py](../eevee/research/routing.py) は、保存済みの担当件数から次のExecutorを決める。通常は次の1件を含めた目標件数とサブへの発注数の差が1件に達したらサブに割り当てる。新しい解法や独立調査は0.5件で先に回せる。継続実験では差が−0.5件以上1.5件未満なら元の担当を優先する。修復とアブレーションでは元の担当を維持する。割合0は通常の依頼をすべてメインに、1はすべてサブに割り当てる。
- 担当と割り当て理由は委任のトランザクションで保存する。未送信の依頼も集計し、同一の `request_id` による再送や再開で再抽選しない。実行時は担当に対応するネイティブセッションを開き、モデルや承認の適用先を分ける。固定成果物の再採点にはExecutorを割り当てない。
- `delegate(purpose="strategy_review")` では、サブのExecutorが調査報告を返す。相談は通常の委任1件で、追加の常駐セッションは作らない。提案は観測の版に結び付け、Coordinatorが `review_attempt` と `strategy_update.decisions[].proposals` で判断を残す。ビューアーはその履歴から提案ごとの最新の判断を表示する。

## 承認と計算資源

- [permissions.py](../eevee/agents/permissions.py) はCodexの審査先と研究の `secondary.permission_mode` から、サブのClaude Codeに渡す権限モードを選ぶ。個々の審査はClaude自身が行う。[run_bridge.py](../eevee/run_bridge.py) はMCPのフォームを送る前にPydanticが生成するトップレベルの `title` を除き、入力欄のタイトルと必須項目を保持する。フォームへの未回答を拒否や許可に変換しない。
- [compute.py](../eevee/research/compute.py) は研究ごとに先着順で `run.compute_slots` 枠を割り当てる。通常の委任は取得まで `queued` のまま待ち、`workload=light` で開始したExecutorは必要なときに `compute_slot` で取得する。対象はMCPセッションに紐付いた試行に固定する。再取得は順番を維持し、セッション終了や例外時は自動で解放する。
- 基準測定、開発評価、追試は同じ枠を使う。採点済みの結果を再利用する場合は枠を消費しない。待ち時間は採点時間に含めない。台帳には割り当て条件と未送信の試行を保存する。実行中の枠はサービスのメモリで管理し、`research_status` と `tree_read(view="live")` で取得できる。

## 試行の保存と作業領域

- [artifacts.py](../eevee/evaluation/artifacts.py) はファイルの内容をSHA-256で識別し、パスと権限を含むマニフェストを保存する。評価、再開、差分表示の基準はこのID。変更のないデータは再書き込みを省き、保存済みオブジェクトの整合性を確認する。[copies.py](../eevee/evaluation/copies.py) はmacOSの `clonefile`、Linuxの `FICLONE`、通常の独立コピーを使い分ける。作業ファイルと保存物のハードリンクは作らない。
- [history.py](../eevee/research/history.py) は保存したファイルからコードの履歴を組み立てる。研究ごとに `refs/heads/<研究ID>/baseline` と `refs/heads/<研究ID>/<試行ID>` をEevee専用のローカルGitに作る。親コミットは試行の `parent` から選ぶ。既存の研究では、最初に使う過去のスナップショットを起点として取り込む。Gitがない場合も成果物と観測は保存できる。
- Executorは作業コピー内の独立したGitに一時的なHEADとインデックスを持つ。Gitの `objects/info/alternates` でEeveeの履歴を参照し、試行のたびに履歴を複製する必要をなくす。既存のGit設定やフィルターによる変換を避けるため、展開時はスナップショットから実ファイルを復元し、`git read-tree` でインデックスだけを作る。採点用コピーにGit管理情報を渡さない。
- [workspaces.py](../eevee/research/workspaces.py) はサービスが今回作ったディレクトリを識別する。Executorの保存成功を台帳に記録してから作業コピーを回収する。保存失敗時は `retained_workspace` を記録する。採点用は例外や中断でも回収する。既存の作業場所や作業中に別のディレクトリへ置き換えられたパスには削除処理を行わない。

## 変更時に確認する境界

- [interaction.py](../eevee/research/interaction.py) は研究単位の対話モード、相談間隔、回答待ちを扱う。Interfaceの `research_start` はPlanを既定とし、モード指定のない旧サービスリクエストと既存の研究はAutoとして扱う。Interfaceだけが `research_mode` でモードを変え、`research_steer` で相談への返答や追加指示を渡す。通常の権限確認は引き続き `research_review` が扱う。
- Coordinatorの `consult_user` は、現在の対話設定の版と照合してから相談を保存する。`run.interaction` には現在の設定、直近の相談、未回答の質問を持たせる。相談と返答はSQLiteの `consultation` レコードに残し、研究の更新とイベントを同時に書き込む。`research_watch` がイベントを拾い、`research_status(detail=true)` から全履歴を取得できる。
- 待機ループはExecutorの終了、Interfaceからの指示、次の相談時刻で起きる。Planと明示的なレビュー待ちは発注時にも検査する。既存のExecutorを止めず、モード切替自体を試行数や追加指示に数えない。質問に仮説IDがある場合はその枝の発注を保留する。進捗報告は回答を待たない。

- [context.py](../eevee/research/context.py) は保存済みの証拠から研究の概要を作る。仮説の親と試行のコードの出発点を区別する。[briefs.py](../eevee/research/briefs.py) は判断用メッセージと研究用MCPの表示を担当する。研究の記録、Interfaceの `research_status`、ビューアーはこの表示から独立している。
- `DecisionFeed` はCoordinatorの会話ごとに、前回の判断に渡した内容と即時配信を確認した指示番号をメモリに保持する。配信の応答とターン終了が重なった場合は、配信の成否を待ってから差分を作る。モード変更の版と指示番号は別に扱う。即時配信の失敗時には判断ループから原文を送る。
- 探索の共通手順はCoordinatorの固定プロンプトに置く。判断時は新しい観測、全分野と解法の投資量、未解決の警告、変更された計画や仮説を渡す。表示範囲外の変更を取りこぼさないよう、解法と仮説は一覧全体で差分を取る。会話の圧縮や判断のやり直しでは配信記録を保持し、研究の再開時に新しい起点を作る。ツールの読み取りでは起点は進まない。
- [directions.py](../eevee/research/directions.py) は `run.notes` の位置を1から始まる指示番号として扱う。Coordinatorだけが `directions_update` で明示した番号を除外・復帰できる。判断の理由、有効な番号、復元用の方針要約 `policy` を `direction_review` に記録し、同じトランザクションで研究に最新版を反映する。`previous` が古い更新は拒否し、`through` より後の追加指示は未整理のまま残す。試行を発注した時点の `user_revision` は原文の累計件数を使う。
- [compaction.py](../eevee/research/compaction.py) はCoordinatorの応答が終わり、Executorを待つ時点で現在の使用率と未処理の仕事を確認する。Codexでは直近の `last.totalTokens` と `modelContextWindow`、Claude Codeでは `get_context_usage()` の `totalTokens` と `maxTokens` を使う。75%以上で一度依頼し、使用率が下がるまで繰り返さない。Codexの `thread/compact/start` はターン終了まで、Claude Codeの `/compact` は結果まで待つ。圧縮の通知を受けた場合や失敗で履歴が不確かになった場合は、次の判断で地図、判断の再検討条件、進行中の仕事、方針を復元する。圧縮の使用量はCoordinatorに含める。
- 会話圧縮後の方針は、確認済みの指示に対する最新の `policy` を使う。旧形式では、有効な指示だけを扱った範囲の整理理由を利用する。未確認の指示や、撤回・復帰を含んで要約を使えない範囲については有効な原文を渡す。`tree_read(view="directions", revision=N)` は指示1件の原文と状態を返す。0は研究の目的と計画を返す。
- `tree_read` は枝、試行、Wiki索引を同じ `offset` でページ分けする。`view="live"` は進行状況、`view="decision"` は現在の指示と戦略、`view="directions"` は追加指示の原文の履歴、`view="wiki"` は索引または個別記事を返す。`tree_read(detail=true)` で全記録を取得できる。`hypothesis_evidence` と `research_evidence` は `attempt_id` で単一試行の原文、`include_history=true` で過去の要約も取得できる。
- `hypothesis_compare` は比較対象全体で見積もりの優劣を判定してから、仮説と選択肢をページ分けする。明示した仮説と見積もり対象はページ外でも返す。複数の仮説が引用する同一試行の要約は応答内で一度だけ載せ、残りを試行IDで参照する。`detail=true` で比較対象と関連する証拠の詳細を返す。選択肢一覧の続きは `options.next_offset` を使う。
- [usage.py](../eevee/research/usage.py) は研究と担当とネイティブセッションの組ごとに `records` の `agent_usage` を更新する。Codexのスレッド累計は上書きし、Claudeの応答ごとの使用量は加算する。入力、キャッシュ作成、再利用、出力を分けて記録する。使用量の変化は観測の版や投資順位に影響しない。
- [solution_map.py](../eevee/research/solution_map.py) は `strategy_change` の履歴から研究分野と解法を仮説木の上位ノードとして復元する。地図上の主所属は `placements`、発想の由来は `origin_id`、コードの起点は試行の `parent` で区別する。関連リンクは投資量に加算しない。
- [wiki.py](../eevee/research/wiki.py) は同じノードIDから地図と詳細ページを組み立て、MCPとビューアーに返す。本文は `strategy_update.pages` で改訂する。問題・分野・解法の `hypothesis_summarize` もこの経路を使う。旧要約の根拠の版が不明ならそのまま表示する。
- ページの `takeaway` は地図、仮説木、Coordinator、Executorで共有する。`markdown` は判断の根拠を説明する。本文の差し替え時に見立てが省略された場合、旧版の見立ては引き継がない。過去の本文に追記したことを確認できる場合は直近の追記を表示し、全文と各版も残す。
- [evidence.py](../eevee/research/evidence.py) は観測、レビュー、計画、ページを版つきで参照し、現行版との差分を求める。観測とレビューは訂正時に旧本文を保存する。ある判断が確認した版は他の判断に波及しない。
- [strategy.py](../eevee/research/strategy.py) は投資、未検討案、共通前提や見直しの契機を提示する。Coordinatorが委任を選ぶと、判断の本文を `strategy_change.decisions` に、試行をその版への参照とともに同一トランザクションで保存する。複数の委任で同じ `decision_id` と `decision_version` を使える。同じ送信を再試行する際は `request_id` を再利用する。
- [engine.py](../eevee/research/engine.py) が未送信を保存し、Executorの起動前に実行中を記録する。サービスの中断後は明示的な再開時に未送信分の指示や引用を再確認する。実行の有無を判別できない仕事は `unknown` として残す。
- [prompts.py](../eevee/research/prompts.py) はExecutorの応答全文を残しつつ、JSON単体または説明文に続くコードブロックから報告を読み取る。複数のブロックに提出区分がある場合は最後の明示的な提出を採用する。通常の実験では依頼時の `deliverable` より `submitted` を優先し、`candidate` のみを開発評価に回す。`report` の知見や次の提案も試行IDに紐付け、Coordinatorが次の仮説を選ぶ際に参照できる。
- [executor_feed.py](../eevee/research/executor_feed.py) はExecutorごとに起動時の指示番号、送信した計画、確認待ちの指示を管理する。発注時の `user_revision` と起動時の `started_user_revision` を区別する。指示と宛先を同じトランザクションで保存し、実行中の各セッションには順序を守って送る。ネイティブの受付と担当本人の `directions_ack` を別々に記録し、直接配信できなかった指示はMCPの応答で補う。配信状態は `executor_delivery` に保存する。
- [plans.py](../eevee/research/plans.py) は進行中の仕事と過去の類似試行を全件から検索する。Executorの `experiment_plan` と `experiment_plans` は照合後に自分の前回の一覧との差分を作る。同じ内容の照合先は `intent_ref` で計画と関連付ける。`known_revisions` で比較元を指定し、`detail=true` で一覧全体を取り直せる。計画の書き込みと受領確認は自分の試行に限る。類似度による自動却下はしない。
- Executorの初期入力と通常の証拠照会は保存した記録から必要な項目を選ぶ。実際の方法とレビューが揃った先行試行では、予定していた手法の代わりに実際の方法を示し、条件、前提、入力、疑いと次の検証を残す。発想を先に求める場合は、既存の地図・選択理由・根拠を最初の計画公開への応答に移す。原文を読むツールは常に利用できる。
- [開発評価](../eevee/evaluation/development.py)は研究サービスが保存済みの候補のコピーで実行する。CLI が選んだ実行方式をチャネルから研究の `evaluation.runner` に保存し、追試や再開でも維持する。新規研究の既定は `local`。旧台帳で実行方式がない場合は `codex-sandbox` を使う。[保持評価](../eevee/evaluation/holdout.py)は開発評価の設定にかかわらず予測プロセスを隔離する。
- 開発採点の時間制限は新規研究では指定がなければ `null` として保存する。旧台帳でキー自体がない場合は当時の300秒として評価契約を照合する。
- `agents/session.py` が各プロバイダーの共通契約。プロバイダー固有の起動設定と応答形式は各アダプターに置く。研究方針は `research/prompts.py` とCoordinatorの判断が担う。
- [research/selection.py](../eevee/research/selection.py) は直接の改善幅・確度と任意の `decision_value`（結果が後続の判断に与える価値）から優先候補を示す。旧版の `cost` と `expected_cost` は比較に使わない。比較とCoordinatorの再判断では、提出済みの異なる成果物、Executorが報告した手法、調査や承認の待ち状況を研究記録から復元する。見積もりは比較時だけ使い、選択理由、対案、見直し条件を既存の判断記録に残す。最良値の履歴には同じ評価条件の結果を使う。
- 開発評価は実行方式、コマンド、比較方向、タイムアウト、保護入力を評価契約に紐付ける。`codex-sandbox` の場合は実行方式をハッシュの入力から省き、旧台帳の評価契約と照合できるようにする。
- `.eevee/service/runs.sqlite3`、スナップショット、MCPツール名、子プロセスが起動する `eevee.run_bridge` と `eevee.run_service` は既存の会話と研究を引き継ぐための境界。
- プロジェクト、評価器、評価用データは利用者が用意する。テストでは一時ディレクトリで小さな作業コピーと評価契約を作る。
