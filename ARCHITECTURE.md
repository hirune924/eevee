# Eeveeのモジュール設計

Eeveeは、通常のCodex・Claude Codeセッションに研究の役割を与え、仮説、実験結果、承認、成果物をプロジェクトごとに管理する。

| 層 | 実装 | 責務 |
|---|---|---|
| 起動と接続 | [cli.py](eevee/cli.py)、[transport.py](eevee/transport.py) | プロジェクトのサービスを起動し、通常のネイティブCLIにMCPとセッションフックを渡す |
| 会話と操作 | [run_bridge.py](eevee/run_bridge.py)、[run_service.py](eevee/run_service.py) | MCPのツールとフック、Unixソケット上のローカルHTTP API、会話と研究の紐付け |
| ネイティブセッション | [agents](eevee/agents/) | App Serverのstdio JSON-RPC、Claude Agent SDK、再開・中断・追加指示・承認応答の共通契約 |
| 研究 | [research](eevee/research/) | 研究と試行の状態遷移、仮説木、観測の集約、停滞と重複の検知、SQLiteへの保存 |
| 評価 | [evaluation](eevee/evaluation/) | スナップショットと入力のハッシュ、開発コマンドの採点、固定候補の保持評価 |

## 起動から観測まで

1. `eevee run` が利用者のプロジェクトを選び、ローカルの研究サービスに接続する。ネイティブフックがInterfaceの会話IDをサービスへ登録する。
2. InterfaceのMCP操作を受け、サービスが研究を開始する。Coordinatorは基準と観測を読み、仮説の登録、比較、委譲、枝刈りをMCPで行う。
3. 研究エンジンが保存済みの成果物をExecutorの作業コピーに展開する。Executorはネイティブのツールで作業し、エンジンは候補と指定された評価コマンドの結果を記録する。
4. Coordinatorが観測を見て次の実験や終了を判断する。同じ研究を再開すると、SQLiteの記録、保存済み成果物、ネイティブのセッションIDを使う。セッションが開けない場合は保存した知見からCoordinatorを再構成する。
5. 保持セットを使う場合は利用者が候補を固定し、プロジェクト外の評価バンドルとともに `eevee run --finalize` を実行する。予測と採点は別プロセスで実行し、データと採点器のハッシュを評価契約に記録する。

## 変更時に確認する境界

- `agents/session.py` が各プロバイダーの共通契約。プロバイダー固有の起動設定と応答形式は各アダプターに置く。研究方針は `research/prompts.py` とCoordinatorの判断が担う。
- 開発評価はコマンド、比較方向、タイムアウト、保護入力を評価契約に紐付ける。ハッシュの組み立て方と観測フィールドは、旧ランとの照合にも使う。
- `.eevee/service/runs.sqlite3`、スナップショット、MCPツール名、子プロセスが起動する `eevee.run_bridge` と `eevee.run_service` は既存の会話と研究を引き継ぐための境界。
- プロジェクト、評価器、評価用データは利用者が用意する。テストでは一時ディレクトリで小さな作業コピーと評価契約を作る。
