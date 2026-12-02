# 開発ガイド

## 情報の置き場所

依頼で指定された仕様を優先する。既存機能の意図は、テスト・コードコメント・コミットログから確認する。

- コード: 処理の手順
- テスト: 満たすべき振る舞い。振る舞いを変えるときは同じ変更でテストも直す
- コードコメント: コードから読めない判断、特に採らなかった方法とその理由
- コミット本文: 問題と変更理由
- [README.md](README.md)・[.env.example](.env.example): 運用で手を動かすときに必要な事実（起動、Discord 側の準備、環境変数、手で対応すること、外部に出るもの）。これらに影響する変更では同じ変更で更新する

仕様書や設計文書は置かない。

## プロジェクト固有の制約

- 運用者は開発者本人の一人だけで、他のサーバーへの導入は想定しない。汎用化のための設定項目、他者向けの導入手順や説明は足さない。運用者の操作が必要な失敗は、README の「手で対応すること」に書く。
- 単一 guild 運用。コマンド登録先は `GUILD_ID`。
- feature 間の相互 import を禁止する。`db.py` が feature から import できるのは `models.py` のみ。`db.py`・feature の `models.py`・`ctfteam/campaign.py`・`alpacahack/service.py`・`tts/service.py`・`tts/voicevox.py`・`podman.py` は Discord 非依存とし、`ctfteam/discord_ops.py` は DB 非依存とする。[静的検証](tests/test_architecture.py)で確認する。
- 全 SQL は `db.py` の `Database` に集約する。`BotRuntime` は Settings と Database のみ保持し、外部 API クライアントは各 cog で生成する。
- async 処理からの同期 DB・HTTP 呼び出しは `asyncio.to_thread` に委譲する。
- 副作用の順序は、失敗したときに守りたい状態で決める（例: 募集は Discord リソースを作ってから DB に記録し、保存前に失敗したら作ったものを削除する。sudo は剥奪対象を失わないよう DB 記録を先に確定する）。
- 状態を持つ定期処理では DB の更新を確定してから通知し、状態遷移に成功した呼び出しだけが通知する。削除・終了処理の `discord.NotFound` は成功扱いにする。送信失敗で状態を巻き戻さない。
- 定期ループは ready 後に動かし、cog の unload で cancel する。1 回分の例外はログに残して次回へ進む。時刻指定のループは `__init__` で `change_interval(time=...)` を `start()` より前に呼ぶ（`before_loop` で切り替えると初回の即時実行が残り、再起動時に二重通知になる）。
- 権限判定のロールは ID で照合する。`/ctfteam open` が任意の名前のロールを作って配るため、ロール名は偽造できる。
- ユーザー入力を含む送信は `AllowedMentions.none()` にし、監査通知に入れるユーザー入力には `sanitize_audit_text` をかける。
- スキーマを変えるときは `_SCHEMA_DDL` を更新し、`CURRENT_SCHEMA_VERSION` を 1 増やして `_MIGRATIONS` に N → N+1 を追加する。新規 DB、旧 DB からの移行、同じ移行の再実行をテストする。
- 新しい cog は `setup` を定義し、`DEFAULT_EXTENSIONS` に登録する。
- `create_bot` の `extra_extensions` / `message_content` は、開発者本人の別プロジェクトが ctfbot をライブラリとして使うための口。リポジトリ内の利用がなくても維持する。

## 書き方

コードは英語、Discord に送る文面は日本語。内部例外や外部データ欠落時の代替値は例外とする。dataclass は `frozen=True, slots=True` を標準とする。lint・型チェックの設定は [pyproject.toml](pyproject.toml) を参照する。

- 関数名の接頭辞で意味を揃える。`parse_*` は入力の正規化（不正なら例外）、`require_*` は必須オブジェクトを具体型で返す（不在・型違いは例外）、`find_*` は不在なら `None`、`resolve_*` は cache → fetch など複数経路で解決、`ensure_*` は業務上の事前条件の確認。
- optional ID の `0` は Settings と DB decoder の入口で `None` に揃え、内部は `is None` で判定する。状態で必須フィールドが変わる型は状態別 dataclass の union にし、DB decoder で整合性を検証して、壊れた行は `RepositoryError` にする。
- 例外は、`ServiceError` をユーザーに表示する業務エラー、`RepositoryError` を DB 障害、`ConfigurationError` を起動拒否に使う。複数段の業務検証は `ServiceError` を送出して cog で応答に変換する。`ExternalAPIError` は `ServiceError` の派生なので先に捕捉し、内部メッセージはログへ、機能ごとの失敗文面をユーザーへ返す。
- 標準出力のログでは、ユーザー・チャンネル・ロール・guild を `helpers.py` の `format_log_*` で `name(id)` 形式にする。

## 検証

`uv sync` で開発環境を用意する。コード変更では以下を通す。README・.env.example のみの変更では、リンク・参照・記載内容を確認すればよい。

```bash
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run ty check
uv run -m unittest discover -s tests -q
```

ローカルテストは一時 DB とモックを使う。変更に起因する失敗の修正と再検証まで進める。bot は起動しない。実際の Discord 動作確認は運用者本人が行う。
