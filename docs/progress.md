# ArchitectAI 作業進捗（2026-12-02 更新）

新しいセッションで続きから再開するためのメモ。秘密の値は書かない。

## 今の状況
- 作業中: Issue #4（ハンドオフ二重実行時の409エラー文と画面状態のずれ）。ブランチ `fix/handoff-409-state-sync`。バックエンド（エラー文を実際の状態に、メッセージ保存を状態チェックの後ろへ）と画面（409のとき最新状態を取り直す）を修正済み。pytest 22本成功・`npm run build` 成功。push・PR・画面確認はこれから
- Issue #2・#5（テストのログイン準備）・#7（CI）は `main` に反映済み
- コンテナ3つ（frontend:4500 / backend:8000 / db）は Docker Desktop が動いていれば稼働

## 終わったこと（ロードマップのグループA〜C）
- A: ログイン機能
  - alembic（DBの変更履歴を管理する道具）導入。起動時の `create_all()` は廃止し、手動で `docker exec architectai-backend alembic upgrade head` を実行する運用
  - usersテーブル、パスワードは bcrypt で保存（passlib は古くて動かないため不採用）、JWT（ログイン済みの証明書）24時間有効
  - 全APIにログイン必須。他人のプロジェクトは404で見えない
  - フロントにログイン・新規登録画面、トークン切れ時はエラー表示のあとログイン画面へ
- B: Terraform出力対応（`/export?output_format=terraform`、画面にラジオボタン）。python-hcl2 と CDKTF は不適のため不採用、Jinja2テンプレート方式
- C: README に「設計判断」セクション追加、技術構成表・セットアップ手順を更新
- 全部 `main` に反映・push済み（`f109467` → `1ce34d3` → `e538e8f` → `b5ebc01`）

## 残っている課題
1. **Ollama は修復済み**（0.35.1、トレイアプリで起動、モデル `gemma4:e4b-it-q4_K_M`。docker-compose の `OLLAMA_MODEL` と一致）。ただし CPU のみで遅い（約8.5〜8.8 トークン/秒）ので、チャットの応答は時間がかかる。ヒアリングチャットの実機確認は未実施
2. パスワードリセット・メール確認は未実装（意図的）。新規登録は誰でも可能なので、外部公開するなら招待制やレート制限が必要
3. 「管理者のローカル自動ログイン」は作らない方針（外部公開すると誰でも管理者になれる危険があるため）
4. フロントの Docker イメージは本番ビルド方式（`app/` のバインドマウントなし）。コード変更のたびに `docker compose build frontend` が必要
5. 将来機能: 過去プロジェクトの曖昧検索（DB変更あり。実装前に方針の相談が必要）、複数セッション、Claude API直結
6. CORS（別サイトからのアクセス許可）は `http://localhost:4500` だけ（`backend/app/main.py`）。Cloudflare Tunnel・Tailscale Funnel の公開アドレスには未対応。実物を見せる前に `https://architect-ai.taild15be6.ts.net` を許可先に追加する（別のIssueで行う）
7. 追加済み: CLAUDE.md、docs/spec.md、`.git/hooks/pre-commit`（`.env` の commit を止める。git管理外なので新しいPCでは入れ直しが必要）。試験結果（一時フォルダの偽リポジトリで確認、後で削除）: `.env` を含む commit は止まった、`.env.example` のみの commit は通った
8. Tailscale Funnel（インターネット公開）は 2026-11-15 に停止済み（`tailscale funnel reset`。公開設定は空）。公開していた2つの入口はどちらも 4500番（フロント）向きだった。再公開するときは設定のやり直しが必要。実物を見せる前に CORS の許可先追加（課題6）を行うこと。常時公開はしない方針なので、新規登録の制限は当面不要（常時公開に変えるなら必要）
9. このリポジトリの `.claude/` 配下は未追跡のまま。it-news-app で `.claude/settings.local.json` に秘密のキーが入って公開された事故があったため、**追跡しないこと**

10. 構成案ができたあとに操作すると「[HTTP 409] CLAUDE_REVIEW から PROPOSED への状態遷移は許可されていません」と出る（2026-11-29 発見。Issue #2 とは別件、未対応） → Issue #4 で対応中（修正済み・PR前）
11. チャット欄にAIの返事が表示されない（2026-11-29 発見。Issue #2 とは別件、未対応。原因は未調査） #4 の範囲外。別途調査

## 次にやること
0. Issue #4: push（承認後）→ PR → Checks が緑になったらユーザーがマージ。その前にユーザーがブラウザで確認（別タブで同じセッションを開き、片方でハンドオフ作成→もう片方で同じボタン→エラー表示のあと状態が CLAUDE_REVIEW に更新されること。`docker compose build backend frontend` が必要）
1. ヒアリング〜構成案〜確定の一連を実機確認（Ollama は修復済み。遅さに注意）
2. ロードマップの次: グループD〜Gは it-news-app 側の作業（このリポジトリは基本待ち）
3. 実物を見せる場合: 事前に CORS の許可先へ Funnel のURLを追加し、手で公開して、見せ終わったら止める。常時公開に変える場合は、新規登録の制限・パスワードリセットを検討

## 作業ルール（このプロジェクト）
- コミット前にブランチ確認、`git add` はファイル名指定（`-A` は使わない）、push は承認後
- DBを消す操作は禁止（`docker compose down -v` を使わない）
- 同じエラーを2回直しても解決しなければ止めて報告

## テストの実行方法（Issue #5 で整備、2026-12-02）
- PCに pytest は無いので、使い捨ての Docker コンテナで実行する（backend は読み取り専用でマウント）:
  ```
  docker run --rm -v "<リポジトリの絶対パス>/backend:/src:ro" -e JWT_SECRET_KEY=dummy-for-test python:3.12-slim bash -c "cp -r /src /app && cd /app && pip install -q -r requirements-dev.txt && python -m pytest -q"
  ```
- 開発用の部品（pytest・pytest-asyncio）は `backend/requirements-dev.txt` に分けた（本番の requirements.txt は変えない）。PRごとの自動テストは `.github/workflows/backend-tests.yml`（GitHub Actions、Issue #7）
- conftest.py: `anon_client`＝ログインなし、`client`＝ログイン済み（本物の register→login を通す）。鍵はテスト専用のダミー
- 結果: 21本すべて成功（既存19＋認証の有無2。test_auth_setup.py）

## 追加の残課題（2026-12-02）
- CI導入は Issue #7 で完了（PRごとに pytest が自動実行される）
- `backend/requirements.txt;C` は中身が空のフォルダだったので削除済み（2026-12-02）
- 開発用の依存の分離は #7 で実施
- `npm run lint` は ESLint の設定ファイルが無く、実行すると設定の質問で止まる（2026-12-02 確認）。導入は別Issueで提案する
