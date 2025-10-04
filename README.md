# tts-batch

Google Cloud Text-to-Speech を使ってテキストファイルからナレーション音声を一括生成するための CLI ツールです。

## 前提条件
- 対象プロジェクトへアクセス権を持つ gcloud CLI 426 以上
- `gcloud auth application-default login` による Application Default Credentials (ADC)
- Python 3.10 以上

### gcloud 設定の分離推奨
```sh
gcloud config configurations create tts-batch --no-activate
# 作業時のみアクティブ化
gcloud config configurations activate tts-batch
gcloud --configuration tts-batch auth login
gcloud --configuration tts-batch auth application-default login
```
この構成ではデフォルトプロジェクトを設定せず、すべてのコマンドで `--project PROJECT_ID` を明示的に指定してください。

## インストール手順
```sh
python -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## 使い方
```sh
python -m tts_batch \
  --project my-gcp-project \
  --input-dir ./text \
  --output-dir ./audio \
  --output-format wav \
  --voice en-US-Neural2-C \
  --language-code en-US
```

### 主なフラグ
- `--dry-run` : API 呼び出しなしで処理予定の一覧を表示
- `--speaking-rate`, `--pitch` : 話速やピッチを調整
- `--effects-profile-id` : ハードウェア向けプリセットを適用（複数指定可）
- `--max-chars` : 入力テキストを防御的に最大文字数で切り詰め
- `--overwrite` : 既存ファイルを上書き

## リポジトリ構成
- `requirements.txt` : Python 依存関係
- `tts_batch/` : CLI 実装（`python -m tts_batch` で呼び出し）

## 補足
- 音声合成の課金は `--project` で指定したプロジェクトに発生し、内部では `quota_project_id` に転送されます。
- テキストファイルは既定で UTF-8 を想定しています。必要に応じて `--encoding` で変更してください。
