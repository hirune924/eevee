# Python開発

- Python環境と依存関係は `uv` で管理します。依存を変更したら `pyproject.toml` と `uv.lock` を揃えます。
- 起動は `uv run eevee`、テストは `uv run --locked python -m unittest discover -s tests`。Claude Codeで研究する場合は `uv run` に `--extra claude` を付けます。

# Eeveeの設計

- 通常のCodexまたはClaude CodeをInterface、Coordinator、Executorに使います。Interfaceは会話、Coordinatorは仮説と実験の選択、Executorは個別の作業を担当します。
- `eevee/agents` はネイティブセッションと権限、`eevee/research` は研究のライフサイクルと仮説木、`eevee/evaluation` は成果物と採点を担当します。
- 研究は利用者が指定した作業プロジェクト上で行います。研究の記録は各プロジェクトの `.eevee/service/` に保存します。既存の研究ID、保存先、MCPのツール名を考慮して変更してください。

[モジュール設計](ARCHITECTURE.md)
