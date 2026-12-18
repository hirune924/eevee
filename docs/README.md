# Eevee documentation

[English quickstart](../README.md#quickstart) · [日本語のクイックスタート](../README.ja.md#クイックスタート)

The guides and design notes below are in Japanese.

## [利用ガイド](usage.md)

- [起動と権限](usage.md#起動と権限) · [言語設定](usage.md#言語設定) · [Codex と Claude Code の併用](usage.md#codexとclaude-codeの併用)
- [対話モード](usage.md#対話モード) · [一時停止と再開](usage.md#一時停止と再開) · [研究ビューアー](usage.md#研究ビューアー)
- [仮説の選択と検証](usage.md#仮説の選択と検証) · [開発中の評価](usage.md#開発中の評価) · [再検証と最終評価](usage.md#再検証と最終評価)
- [長期探索のコンテキスト](usage.md#長期探索のコンテキスト) · [指示の宛先と受領確認](usage.md#実行中のexecutorに方針を伝える) · [Executorが確認する情報](usage.md#executorが確認する情報)
- [コードの履歴と作業コピー](usage.md#コードの履歴と作業コピー)

## 設計と開発

| 文書 | 内容 |
| --- | --- |
| [研究設計](research.md) | 解法の地図と仮説木の関係、[次の実験の選び方](research.md#decision)、[結果を受けて見直す範囲](research.md#revision) |
| [モジュール設計](architecture.md) | [エージェント間の通信](architecture.md#仮説を一つ検証するときの通信)、[試行の保存と作業領域](architecture.md#試行の保存と作業領域)、実装を変更するときの注意点 |
| [ロードマップ](roadmap.md) | 実装済みの機能と、比較検証で分かった今後の課題 |

## 設計の経緯

| 段階 | 記録 |
| --- | --- |
| P4 | [研究設計の見直し](history/design-review.md)で参照したプロジェクト、検証結果、採用を見送った案 |
| P3.9 | [探索戦略](history/research-strategy.md)に解法の地図を導入した経緯 |
| P0〜P3 | [探索ループの実装計画](history/search-plan.md)と各段階の検証項目 |
