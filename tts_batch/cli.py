"""Command line interface for batch Google Cloud Text-to-Speech synthesis."""

# NOTE: このモジュールは CLI から大量のテキストファイルを処理するバッチ処理を担う。
# Google Cloud Text-to-Speech API の呼び出しとファイル入出力を統括するため、
# 再試行やドライランなど実運用で必要となる周辺機能を実装している。

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from google.api_core.exceptions import GoogleAPICallError
from google.cloud import texttospeech

LOGGER = logging.getLogger(__name__)

_AUDIO_FORMATS = {
    "wav": (texttospeech.AudioEncoding.LINEAR16, ".wav"),
    "ogg": (texttospeech.AudioEncoding.OGG_OPUS, ".ogg"),
}


@dataclass
class RunResult:
    """各種カウントを集約するための軽量コンテナ。"""

    # バッチ処理が長時間に及ぶ場合でも最後に統計値をまとめて表示できるようにする。
    success: int = 0
    skipped: int = 0
    failed: int = 0

    def register_success(self) -> None:
        self.success += 1

    def register_skip(self) -> None:
        self.skipped += 1

    def register_failure(self) -> None:
        self.failed += 1


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """CLI 引数の定義と検証を担当。"""

    # --project は必須で、ADC を使った認証でも課金先を明示できるようにしている。
    # 各種制御パラメータはデフォルト値を用意しつつ、不正値が渡された際には即座に
    # エラーを出して使用者に修正を促す。
    parser = argparse.ArgumentParser(
        description="Google Cloud Text-to-Speech を使ってテキストから音声ファイルを一括生成します",
    )
    parser.add_argument(
        "--project",
        required=True,
        help="課金対象となる Google Cloud プロジェクト ID（quota_project_id に転送）",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path("./text"),
        help="テキストファイルを格納したディレクトリ",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("./audio"),
        help="生成した音声ファイルを書き出すディレクトリ",
    )
    parser.add_argument(
        "--pattern",
        default="*.txt",
        help="処理対象とするテキストの glob パターン（--input-dir 基準）",
    )
    parser.add_argument(
        "--output-format",
        choices=sorted(_AUDIO_FORMATS.keys()),
        default="wav",
        help="生成する音声フォーマット",
    )
    parser.add_argument(
        "--language-code",
        default="en-US",
        help="使用する音声の言語コード",
    )
    parser.add_argument(
        "--voice",
        default="en-US-Neural2-C",
        help="利用する音声名（言語コードとの互換性が必要）",
    )
    parser.add_argument(
        "--speaking-rate",
        type=float,
        default=1.0,
        help="話速。1.0 が標準速度",
    )
    parser.add_argument(
        "--pitch",
        type=float,
        default=0.0,
        help="ピッチ補正（半音単位、-20.0 ～ 20.0）",
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=None,
        help="サンプルレート（Hz）。例: 24000",
    )
    parser.add_argument(
        "--effects-profile-id",
        action="append",
        default=[],
        help="適用するエフェクトプロファイル ID（複数指定可）",
    )
    parser.add_argument(
        "--encoding",
        default="utf-8",
        help="テキストファイルのエンコード（既定: utf-8）",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=5000,
        help="リクエストあたりの最大文字数。超過分は切り詰め",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="API 再試行の最大回数",
    )
    parser.add_argument(
        "--initial-backoff",
        type=float,
        default=1.0,
        help="再試行の初期待機秒数",
    )
    parser.add_argument(
        "--backoff-multiplier",
        type=float,
        default=2.0,
        help="再試行ごとに遅延を増やす倍率",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="合成リクエストのタイムアウト秒数",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="API を呼び出さず、処理予定のみを表示",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="既存の音声ファイルを上書き",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="最初の失敗で処理を中断",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="デバッグログを有効化",
    )

    args = parser.parse_args(argv)
    if args.max_chars is not None and args.max_chars <= 0:
        parser.error("--max-chars must be positive when provided")
    if args.max_retries < 0:
        parser.error("--max-retries must be zero or positive")
    if args.initial_backoff <= 0:
        parser.error("--initial-backoff must be greater than zero")
    if args.backoff_multiplier < 1:
        parser.error("--backoff-multiplier must be >= 1")
    if args.timeout <= 0:
        parser.error("--timeout must be greater than zero")
    return args


def configure_logging(verbose: bool) -> None:
    """ログ設定を一元化。"""

    # バッチ処理では標準出力に進捗が流れるため、INFO レベルを基本とし
    # トラブルシューティング時のみ --verbose で DEBUG を出力する。
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s [%(levelname)s] %(message)s")


def discover_text_files(base: Path, pattern: str) -> List[Path]:
    """入力ディレクトリから対象テキストを列挙する。"""

    # glob による検索で対象ファイルを決め打ちし、順序を安定させるためソートする。
    if not base.exists():
        raise FileNotFoundError(f"入力ディレクトリが見つかりません: {base}")
    files = sorted(p for p in base.glob(pattern) if p.is_file())
    return files


def read_text(path: Path, encoding: str, max_chars: Optional[int]) -> Tuple[str, bool]:
    """テキストファイルを読み込み、必要に応じて文字数を制限する。"""

    content = path.read_text(encoding=encoding)
    truncated = False
    if max_chars is not None and len(content) > max_chars:
        LOGGER.warning(
            "文字数上限を超えているため切り詰めます: %s (%d -> %d 文字)",
            path,
            len(content),
            max_chars,
        )
        content = content[:max_chars]
        truncated = True
    return content, truncated


def build_client(project_id: str) -> texttospeech.TextToSpeechClient:
    """quota_project_id に --project を割り当てたクライアントを生成。"""

    return texttospeech.TextToSpeechClient(client_options={"quota_project_id": project_id})


def build_voice(args: argparse.Namespace) -> texttospeech.VoiceSelectionParams:
    """合成する音声の種類（話者・言語）をラップする。"""

    return texttospeech.VoiceSelectionParams(
        language_code=args.language_code,
        name=args.voice or None,
    )


def build_audio_config(args: argparse.Namespace) -> texttospeech.AudioConfig:
    """出力音声のフォーマットや話速をまとめる。"""

    # Google Cloud の AudioConfig に直接マップする形で辞書を構築する。
    encoding_enum, _ = _AUDIO_FORMATS[args.output_format]
    config_kwargs = {
        "audio_encoding": encoding_enum,
        "speaking_rate": args.speaking_rate,
        "pitch": args.pitch,
    }
    if args.sample_rate is not None:
        config_kwargs["sample_rate_hertz"] = args.sample_rate
    if args.effects_profile_id:
        config_kwargs["effects_profile_id"] = args.effects_profile_id
    return texttospeech.AudioConfig(**config_kwargs)


def synthesize(
    client: texttospeech.TextToSpeechClient,
    text: str,
    voice: texttospeech.VoiceSelectionParams,
    audio_config: texttospeech.AudioConfig,
    timeout: float,
    max_retries: int,
    backoff_settings: Tuple[float, float],
) -> bytes:
    """API 呼び出し処理。一時的な失敗には指数バックオフで再試行する。"""

    attempt = 0
    delay = backoff_settings[0]
    multiplier = backoff_settings[1]
    while True:
        try:
            response = client.synthesize_speech(
                request={
                    "input": {"text": text},
                    "voice": voice,
                    "audio_config": audio_config,
                },
                timeout=timeout,
            )
            return response.audio_content
        except GoogleAPICallError as exc:  # API-specific error
            attempt += 1
            if attempt > max_retries:
                raise
            LOGGER.warning(
                "API エラー (%s)。%.1f 秒後に再試行します（%d/%d 回目）",
                exc.message,
                delay,
                attempt,
                max_retries,
            )
        except Exception as exc:  # generic error
            attempt += 1
            if attempt > max_retries:
                raise
            LOGGER.warning(
                "想定外のエラー %r。%.1f 秒後に再試行します（%d/%d 回目）",
                exc,
                delay,
                attempt,
                max_retries,
            )
        time.sleep(delay)
        delay *= multiplier


def ensure_output_dir(path: Path) -> None:
    """出力用ディレクトリを必要に応じて作成する。"""

    path.mkdir(parents=True, exist_ok=True)


def determine_output_path(input_path: Path, output_dir: Path, extension: str) -> Path:
    """入力ファイル名から出力ファイルパスを決定する。"""

    return output_dir / (input_path.stem + extension)


def process_file(
    path: Path,
    args: argparse.Namespace,
    client: texttospeech.TextToSpeechClient,
    voice: texttospeech.VoiceSelectionParams,
    audio_config: texttospeech.AudioConfig,
    result: RunResult,
) -> None:
    """単一ファイルの合成処理を実行。"""

    # 読み込み → バリデーション → API 呼び出し → 書き込みまでを直線的にまとめ、
    # ステップごとの失敗をログとカウンタで可視化している。
    # fail-fast モード時は例外を再送出し、上位ループを中断させる。
    audio_encoding_enum, extension = _AUDIO_FORMATS[args.output_format]

    try:
        text, truncated = read_text(path, args.encoding, args.max_chars)
    except Exception as exc:  # noqa: BLE001
        result.register_failure()
        LOGGER.error("ファイル読込に失敗しました: %s (%s)", path, exc)
        if args.fail_fast:
            raise
        return

    if not text.strip():
        LOGGER.info("空ファイルのためスキップ: %s", path)
        result.register_skip()
        return

    output_path = determine_output_path(path, args.output_dir, extension)
    if output_path.exists() and not args.overwrite:
        LOGGER.info("出力が既に存在するためスキップ: %s", output_path)
        result.register_skip()
        return

    if args.dry_run:
        LOGGER.info("[DRY RUN] 合成予定: %s -> %s (%s)", path, output_path, audio_encoding_enum.name)
        result.register_success()
        return

    try:
        audio_content = synthesize(
            client=client,
            text=text,
            voice=voice,
            audio_config=audio_config,
            timeout=args.timeout,
            max_retries=args.max_retries,
            backoff_settings=(args.initial_backoff, args.backoff_multiplier),
        )
    except Exception as exc:  # noqa: BLE001
        result.register_failure()
        LOGGER.error("音声合成に失敗しました: %s (%s)", path, exc)
        if args.fail_fast:
            raise
        return

    try:
        output_path.write_bytes(audio_content)
        LOGGER.info(
            "書き込み完了: %s (%d バイト)%s",
            output_path,
            len(audio_content),
            " [入力を切り詰め]" if truncated else "",
        )
        result.register_success()
    except Exception as exc:  # noqa: BLE001
        result.register_failure()
        LOGGER.error("ファイル書き込みに失敗しました: %s (%s)", output_path, exc)
        if args.fail_fast:
            raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI のエントリーポイント。全体の実行フローを管理する。"""

    args = parse_args(argv)
    configure_logging(args.verbose)

    try:
        files = discover_text_files(args.input_dir, args.pattern)
    except FileNotFoundError as exc:
        LOGGER.error("%s", exc)
        return 2

    if not files:
        LOGGER.error(
            "条件に合致するテキストファイルが見つかりません: ディレクトリ %s / パターン '%s'",
            args.input_dir,
            args.pattern,
        )
        return 3

    ensure_output_dir(args.output_dir)

    try:
        client = build_client(args.project)
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Text-to-Speech クライアントの初期化に失敗しました: %s", exc)
        return 4

    voice = build_voice(args)
    audio_config = build_audio_config(args)

    LOGGER.info("処理対象ファイル数: %d（入力ディレクトリ: %s）", len(files), args.input_dir)

    result = RunResult()
    for file_path in files:
        try:
            process_file(file_path, args, client, voice, audio_config, result)
        except Exception:
            LOGGER.debug("fail-fast フラグにより処理を中断します")
            break

    LOGGER.info(
        "処理完了: 成功 %d 件 / スキップ %d 件 / 失敗 %d 件",
        result.success,
        result.skipped,
        result.failed,
    )

    return 0 if result.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
