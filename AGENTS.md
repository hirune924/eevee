# Python開発

- Python環境と依存関係は `uv` で管理します。依存を変更したら `pyproject.toml` と `uv.lock` を揃えます。
- 起動は `uv run eevee`、テストは `uv run --locked python -m unittest discover -s tests`。Claude Codeで研究する場合は `uv run` に `--extra claude` を付けます。

# Eeveeの設計

- 通常のCodexまたはClaude CodeをInterface、Coordinator、Executorに使います。Interfaceは会話、Coordinatorは仮説と実験の選択、Executorは個別の作業を担当します。
- `eevee/agents` はネイティブセッションと権限、`eevee/research` は研究のライフサイクルと仮説木、`eevee/evaluation` は成果物と採点を担当します。
- 研究は利用者が指定した作業プロジェクト上で行います。研究の記録は各プロジェクトの `.eevee/service/` に保存します。既存の研究ID、保存先、MCPのツール名を考慮して変更してください。
- 新規研究や再実行の依頼には、利用者が明示した探索条件を反映します。試行数・枝数・探索時間の上限や終了条件を、過去の検証用設定から引き継いだり、作業担当の判断で追加したりしないでください。
- 研究の起動文には利用者の目的を忠実に渡します。手法、情報源、Web検索、ライブラリの導入、編集可能なファイル、計算資源、採点時間を担当者の判断で制限しません。「同じ条件」で再実行する際も、以前に担当者が加えた制約は引き継ぎません。採点の整合性や保持データの保護と、解法を調べるための情報収集を区別します。実際の権限や利用者が指定したルールは尊重します。

[モジュール設計](docs/architecture.md)
